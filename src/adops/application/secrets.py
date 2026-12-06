from collections.abc import Iterable, Mapping, Sequence

from adops.application.ports import (
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedMongo,
    ResolvedSource,
    ResolvedWarehouse,
)
from adops.domain.environment import (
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
    return [connection.secret_reference for connection in connections]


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
    return resolve_connection(connection, secrets)


def resolve_connection(connection: SqlConnection, secrets: Mapping[str, str]) -> ResolvedConnection:
    return ResolvedConnection(
        host=connection.host,
        port=connection.port,
        database=connection.database,
        user=connection.user,
        password=secrets[connection.password_env.name],
        kind=connection.type,
    )
