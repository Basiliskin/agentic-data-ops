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
from adops.domain.secret_reference import SecretReference

REQUIRED_ENVIRONMENTS = ("dev",)
STAGE = "stage"
FINGERPRINT_ENVIRONMENTS = frozenset({STAGE, "prod"})
DEFAULT_TIMEZONE = "UTC"


def _reject_literal_secret(data: Any, key: str, what: str) -> Any:
    if isinstance(data, dict) and key in data:
        raise RuleViolation(
            [
                (
                    (key,),
                    f"literal {what} are not allowed; set {key}_env to the name "
                    "of the environment variable that holds it",
                )
            ]
        )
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
    def secret_reference(self) -> SecretReference:
        return self.password_env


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
    def secret_reference(self) -> SecretReference:
        return self.connection_string_env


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

SOURCE_TYPES = ("postgres", "mysql", "mssql", "mongodb")

SourceConnection = Annotated[
    Annotated[PostgresConnection, Tag("postgres")]
    | Annotated[MySqlConnection, Tag("mysql")]
    | Annotated[MsSqlConnection, Tag("mssql")]
    | Annotated[MongoDbConnection, Tag("mongodb")],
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
