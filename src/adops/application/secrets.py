from collections.abc import Iterable, Mapping, Sequence

from adops.application.ports import (
    ResolvedCommunitySource,
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedMongo,
    ResolvedSource,
    ResolvedWarehouse,
)
from adops.domain.environment import (
    SECRET_REFERENCE_SUFFIX,
    CommunitySourceConnection,
    DuckDbConnection,
    Environment,
    MongoDbConnection,
    PostgresConnection,
    ProjectSettings,
    SourceConnection,
    SqlConnection,
)
from adops.domain.secret_reference import SecretReference


class MissingSecretError(Exception):
    """Secret References whose environment variables are unset or empty; names only."""

    def __init__(self, names: Iterable[str]) -> None:
        self.names = tuple(sorted(set(names)))
        super().__init__(
            "these environment variables are not set or are empty: " + ", ".join(self.names)
        )


def resolve_secret_references(
    env: Mapping[str, str], refs: Iterable[SecretReference]
) -> dict[str, str]:
    """Resolve every reference at once; an empty value counts as missing."""
    names = {ref.name for ref in refs}
    missing = [name for name in names if not env.get(name)]
    if missing:
        raise MissingSecretError(missing)
    return {name: env[name] for name in names}


SET = "set"
MISSING = "missing"


def secret_reference_status(
    env: Mapping[str, str], refs: Iterable[SecretReference]
) -> dict[str, str]:
    """Whether each reference is set, by the rule resolve_secret_references applies; no values."""
    return {ref.name: SET if env.get(ref.name) else MISSING for ref in refs}


REDACTED = "***"


def redact_secret_values(text: str, values: Iterable[str]) -> str:
    """Replace every non-empty value with ***, longest first so no part of a longer one stays."""
    for value in sorted({value for value in values if value}, key=len, reverse=True):
        text = text.replace(value, REDACTED)
    return text


def secret_references(
    warehouse: PostgresConnection | DuckDbConnection,
    sources: Sequence[SourceConnection],
    targets: Sequence[PostgresConnection] = (),
) -> list[SecretReference]:
    connections: list[SourceConnection] = [*sources, *targets]
    if isinstance(warehouse, PostgresConnection):
        connections.insert(0, warehouse)
    return [reference for connection in connections for reference in connection.secret_references]


def own_environment_env(
    settings: ProjectSettings, own_environment: str, env: Mapping[str, str]
) -> dict[str, str]:
    """`env` without the Secret References that only other Environments name.

    A name the own Environment also references stays, and so does every name that is not an
    Environment's Secret Reference (PATH, the alert webhook, OTEL_*, ...).
    """
    own = _reference_names(settings.environments.get(own_environment))
    others = set().union(
        *(
            _reference_names(environment)
            for name, environment in settings.environments.items()
            if name != own_environment
        )
    )
    foreign = others - own
    return {name: value for name, value in env.items() if name not in foreign}


def _reference_names(environment: Environment | None) -> set[str]:
    if environment is None:
        return set()
    references = secret_references(
        environment.warehouse,
        list(environment.sources.values()),
        list(environment.targets.values()),
    )
    return {reference.name for reference in references}


def resolve_warehouse(
    connection: PostgresConnection | DuckDbConnection, secrets: Mapping[str, str]
) -> ResolvedWarehouse:
    if isinstance(connection, DuckDbConnection):
        return ResolvedDuckDb(connection.path)
    return resolve_connection(connection, secrets)


def resolve_source(connection: SourceConnection, secrets: Mapping[str, str]) -> ResolvedSource:
    if isinstance(connection, MongoDbConnection):
        return ResolvedMongo(
            connection_string=secrets[connection.connection_string_env.name],
            database=connection.database,
        )
    if isinstance(connection, CommunitySourceConnection):
        return ResolvedCommunitySource(
            connector=connection.connector,
            manifest=connection.manifest,
            version=connection.version,
            config=_resolved_mapping(connection.config, secrets),
            secrets=tuple(secrets[reference.name] for reference in connection.secret_references),
        )
    return resolve_connection(connection, secrets)


def _resolved_mapping(
    mapping: Mapping[str, object], secrets: Mapping[str, str]
) -> dict[str, object]:
    """`mapping` with each `<key>_env: NAME` replaced by `<key>: value`, at every depth."""
    return dict(_resolved_entry(key, value, secrets) for key, value in mapping.items())


def _resolved_entry(key: str, value: object, secrets: Mapping[str, str]) -> tuple[str, object]:
    if key.endswith(SECRET_REFERENCE_SUFFIX):
        return key.removesuffix(SECRET_REFERENCE_SUFFIX), secrets[str(value)]
    return key, _resolved_item(value, secrets)


def _resolved_item(item: object, secrets: Mapping[str, str]) -> object:
    if isinstance(item, Mapping):
        return _resolved_mapping(item, secrets)
    if isinstance(item, list):
        return [_resolved_item(inner, secrets) for inner in item]
    return item


def resolve_connection(connection: SqlConnection, secrets: Mapping[str, str]) -> ResolvedConnection:
    return ResolvedConnection(
        host=connection.host,
        port=connection.port,
        database=connection.database,
        user=connection.user,
        password=secrets[connection.password_env.name],
        kind=connection.type,
    )
