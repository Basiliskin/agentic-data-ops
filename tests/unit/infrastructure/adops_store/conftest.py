from pathlib import Path

import duckdb
import pytest

from adops.application.ports import ResolvedConnection, ResolvedDuckDb, ResolvedWarehouse

SENTINEL_PASSWORD = "s3cr3t-adops-store-sentinel"
ADOPS_SCHEMA_EXISTS = "SELECT count(*) FROM information_schema.schemata WHERE schema_name = 'adops'"
UNREACHABLE = ResolvedConnection(
    host="127.0.0.1", port=1, database="warehouse", user="adops", password=SENTINEL_PASSWORD
)


def table_exists(table: str) -> str:
    return (
        "SELECT count(*) FROM information_schema.tables "
        f"WHERE table_schema = 'adops' AND table_name = '{table}'"
    )


class DuckDbWarehouse:
    def __init__(self, project: Path, name: str = "warehouse.duckdb") -> None:
        self.project = project
        self.path = project / name
        self.connection = ResolvedDuckDb(str(self.path))

    def rows(self, query: str, *parameters: object) -> list[tuple]:
        with duckdb.connect(str(self.path)) as connection:
            return connection.execute(query.replace("%s", "?"), list(parameters)).fetchall()

    def execute(self, *statements: str) -> None:
        with duckdb.connect(str(self.path)) as connection:
            for statement in statements:
                connection.execute(statement)


class Warehouses:
    """One real warehouse of either kind, and the facade under test built on it."""

    def __init__(self, kind: str, project: Path, warehouse, facade: type) -> None:
        self.kind = kind
        self.project = project
        self.warehouse = warehouse
        self.facade = facade

    @property
    def connection(self) -> ResolvedWarehouse:
        return self.warehouse.connection

    def store(self, environment: str = "stage"):
        return self.facade(self.project, self.kind, self.connection, environment=environment)

    def rows(self, query: str, *parameters: object) -> list[tuple]:
        return self.warehouse.rows(query, *parameters)


@pytest.fixture(params=["duckdb", "postgres"])
def warehouses(request, tmp_path: Path, facade: type) -> Warehouses:
    if request.param == "duckdb":
        return Warehouses("duckdb", tmp_path, DuckDbWarehouse(tmp_path), facade)
    return Warehouses("postgres", tmp_path, request.getfixturevalue("postgres_warehouse"), facade)


def assert_holds_no_driver_text(error: Exception) -> None:
    assert error.__cause__ is None and error.__context__ is None
    for text in (str(error), repr(error)):
        for leak in (SENTINEL_PASSWORD, "127.0.0.1", "port 1", "OperationalError", ".duckdb"):
            assert leak not in text


def failing_statement(*_):
    raise RuntimeError(f"OperationalError at postgresql://adops:{SENTINEL_PASSWORD}@db/wh")
