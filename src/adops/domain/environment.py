import re
from collections.abc import Iterator
from typing import Annotated, Any, Literal
from zoneinfo import available_timezones

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    StringConstraints,
    Tag,
    field_validator,
    model_validator,
)

from adops.domain.errors import RuleViolation
from adops.domain.heavy_read import HeavyLimit
from adops.domain.names import IDENTIFIER
from adops.domain.redaction import RedactionRule
from adops.domain.secret_reference import ENV_VAR_NAME, NOT_AN_ENV_VAR_NAME, SecretReference

REQUIRED_ENVIRONMENTS = ("dev",)
STAGE = "stage"
FINGERPRINT_ENVIRONMENTS = frozenset({STAGE, "prod"})
DEFAULT_TIMEZONE = "UTC"


def _literal_secret_problem(key: str, what: str) -> str:
    return (
        f"literal {what} are not allowed; set {key}_env to the name "
        "of the environment variable that holds it"
    )


def _reject_literal_secret(data: Any, key: str, what: str) -> Any:
    if isinstance(data, dict) and key in data:
        raise RuleViolation([((key,), _literal_secret_problem(key, what))])
    return data


class _SqlConnection(BaseModel):
    """Where a SQL database lives; the password is only a Secret Reference."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str = Field(min_length=1)
    port: int = Field(ge=1, le=65535)
    database: str = Field(min_length=1)
    user: str = Field(min_length=1)
    password_env: SecretReference

    @model_validator(mode="before")
    @classmethod
    def _reject_literal_password(cls, data: Any) -> Any:
        return _reject_literal_secret(data, "password", "passwords")

    @property
    def secret_references(self) -> tuple[SecretReference, ...]:
        return (self.password_env,)


class PostgresConnection(_SqlConnection):
    """A Postgres Source, Target or Warehouse."""

    type: Literal["postgres"]


class MySqlConnection(_SqlConnection):
    """A MySQL or MariaDB Source."""

    type: Literal["mysql"]


class MsSqlConnection(_SqlConnection):
    """A SQL Server Source."""

    type: Literal["mssql"]


class MongoDbConnection(BaseModel):
    """A MongoDB Source; the whole connection string is only a Secret Reference."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["mongodb"]
    connection_string_env: SecretReference
    database: str = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _reject_literal_connection_string(cls, data: Any) -> Any:
        return _reject_literal_secret(data, "connection_string", "connection strings")

    @property
    def secret_references(self) -> tuple[SecretReference, ...]:
        return (self.connection_string_env,)


COMMUNITY_SOURCE_TYPE = "airbyte"
EXACT_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
CONNECTOR_NAME = re.compile(r"source-[a-z0-9-]+")
VERSION_MISSING = "needs an exact connector version, like 7.2.4"
VERSION_NOT_EXACT = "must be an exact version like 7.2.4"
CONNECTOR_NOT_A_NAME = "must be an Airbyte connector name like source-faker"
MANIFEST_NOT_IN_PROJECT = "must be a .yaml or .yml file inside the Project, without '..'"
ONE_CONNECTOR_FORM = "set exactly one of connector or manifest"
SECRET_REFERENCE_SUFFIX = "_env"
SECRET_LOOKING_KEYS = frozenset(
    {"password", "secret", "token", "api_key", "client_secret", "access_key"}
)

type ConfigPath = tuple[str | int, ...]


def _config_entries(value: Any, path: ConfigPath = ()) -> Iterator[tuple[ConfigPath, Any]]:
    """Every mapping entry in a config, depth first, in file order, with its path."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield (*path, key), item
            yield from _config_entries(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _config_entries(item, (*path, index))


def _is_reference_key(key: str | int) -> bool:
    return isinstance(key, str) and key.endswith(SECRET_REFERENCE_SUFFIX)


def _is_secret_looking(key: str | int) -> bool:
    if not isinstance(key, str):
        return False
    lowered = key.lower()
    return any(lowered == name or lowered.endswith(f"_{name}") for name in SECRET_LOOKING_KEYS)


def _config_problems(config: Any) -> list[tuple[ConfigPath, str]]:
    problems: list[tuple[ConfigPath, str]] = []
    for path, value in _config_entries(config):
        key = path[-1]
        location = ("config", *path)
        if _is_reference_key(key):
            if not isinstance(value, str) or not re.fullmatch(ENV_VAR_NAME, value):
                problems.append((location, NOT_AN_ENV_VAR_NAME))
        elif _is_secret_looking(key):
            problems.append((location, _literal_secret_problem(str(key), "secrets")))
    return problems


def _version_problem(data: dict[str, Any]) -> str | None:
    if data.get("version") is None:
        return VERSION_MISSING
    version = data["version"]
    if not isinstance(version, str) or not EXACT_VERSION.fullmatch(version):
        return VERSION_NOT_EXACT
    return None


def _manifest_in_project(manifest: Any) -> bool:
    if not isinstance(manifest, str) or not manifest.endswith((".yaml", ".yml")):
        return False
    if manifest.startswith(("/", "\\")) or ":" in manifest:
        return False
    return ".." not in manifest.replace("\\", "/").split("/")


def _connector_problems(data: dict[str, Any]) -> list[tuple[ConfigPath, str]]:
    connector, manifest = data.get("connector"), data.get("manifest")
    if (connector is None) == (manifest is None):
        return [((), ONE_CONNECTOR_FORM)]
    if connector is not None and not (
        isinstance(connector, str) and CONNECTOR_NAME.fullmatch(connector)
    ):
        return [(("connector",), CONNECTOR_NOT_A_NAME)]
    if manifest is not None and not _manifest_in_project(manifest):
        return [(("manifest",), MANIFEST_NOT_IN_PROJECT)]
    return []


class CommunitySourceConnection(BaseModel):
    """A Community Source: an Airbyte registry connector or a YAML-manifest connector, pinned to
    one exact version. `version` is the connector's for `connector` and the Airbyte CDK's for
    `manifest`. Every `config` key ending in `_env` names a Secret Reference."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["airbyte"]
    connector: str | None = None
    manifest: str | None = None
    version: str
    config: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _pinned_and_secret_free(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        problems = _connector_problems(data)
        version_problem = _version_problem(data)
        if version_problem is not None:
            problems.append((("version",), version_problem))
        problems.extend(_config_problems(data.get("config")))
        if problems:
            raise RuleViolation(problems)
        return data

    @property
    def secret_references(self) -> tuple[SecretReference, ...]:
        """Depth first, in the order the keys appear in config."""
        return tuple(
            SecretReference(name=value)
            for path, value in _config_entries(self.config)
            if _is_reference_key(path[-1])
        )


type SqlConnection = PostgresConnection | MySqlConnection | MsSqlConnection


class DuckDbConnection(BaseModel):
    """Where a DuckDB Warehouse file lives; DuckDB has no password, so no Secret Reference."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["duckdb"]
    path: str = Field(min_length=1)


WAREHOUSE_TYPES = ("postgres", "duckdb")


def _connection_type(value: Any) -> str | None:
    tag = value.get("type") if isinstance(value, dict) else getattr(value, "type", None)
    return tag if isinstance(tag, str) else None


WarehouseConnection = Annotated[
    Annotated[PostgresConnection, Tag("postgres")] | Annotated[DuckDbConnection, Tag("duckdb")],
    Discriminator(
        _connection_type,
        custom_error_type="warehouse_type",
        custom_error_message="type must be one of: " + ", ".join(WAREHOUSE_TYPES),
    ),
]

SOURCE_TYPES = ("postgres", "mysql", "mssql", "mongodb", COMMUNITY_SOURCE_TYPE)

SourceConnection = Annotated[
    Annotated[PostgresConnection, Tag("postgres")]
    | Annotated[MySqlConnection, Tag("mysql")]
    | Annotated[MsSqlConnection, Tag("mssql")]
    | Annotated[MongoDbConnection, Tag("mongodb")]
    | Annotated[CommunitySourceConnection, Tag(COMMUNITY_SOURCE_TYPE)],
    Discriminator(
        _connection_type,
        custom_error_type="source_type",
        custom_error_message="type must be one of: " + ", ".join(SOURCE_TYPES),
    ),
]


class Environment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    warehouse: WarehouseConnection
    sources: dict[str, SourceConnection]
    targets: dict[str, PostgresConnection] = Field(default_factory=dict)


EnvironmentName = Annotated[str, StringConstraints(pattern=IDENTIFIER)]


class ProjectSettings(BaseModel):
    """The Project settings file `adops.yaml`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    environments: dict[EnvironmentName, Environment]
    timezone: str = DEFAULT_TIMEZONE
    alert_webhook_env: SecretReference | None = None
    pii_salt_env: SecretReference | None = None
    pii_rules: dict[Annotated[str, StringConstraints(min_length=1)], RedactionRule] | None = None
    heavy_limit: HeavyLimit | None = None

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, name: str) -> str:
        # An exact match: ZoneInfo itself accepts `utc` on a case-insensitive disk like macOS's,
        # which the Linux Server would then reject.
        if name not in available_timezones():
            raise RuleViolation(
                [((), "not a known time zone; use an IANA name such as Europe/Berlin or UTC")]
            )
        return name

    @model_validator(mode="after")
    def _required_environments_present(self) -> "ProjectSettings":
        missing = [name for name in REQUIRED_ENVIRONMENTS if name not in self.environments]
        if missing:
            raise RuleViolation(
                [(("environments", name), "this Environment is required") for name in missing]
            )
        return self
