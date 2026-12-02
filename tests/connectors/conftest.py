import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import uuid4

import duckdb
import pytest
import sqlalchemy as sa
import yaml
from dialects import mssql, mysql

from adops.application.ports import ResolvedConnection, ResolvedDuckDb, RunResult
from adops.application.run_pipeline import PlannedStep, run_pipeline
from adops.domain.environment import Environment
from adops.domain.loader import load_project_settings
from adops.domain.pipeline import SyncStep
from adops.infrastructure.dlt_sync import DltSync, source_engine
from adops.infrastructure.schema_snapshot_store import WarehouseSnapshotStore

PIPELINE = "shop"
SOURCE = "shop"
PASSWORD_ENV = "SHOP_PASSWORD"

DIALECTS: dict[str, ModuleType] = {"mysql": mysql, "mssql": mssql}
DSN_VARIABLES = {"mysql": "ADOPS_TEST_MYSQL_DSN", "mssql": "ADOPS_TEST_MSSQL_DSN"}
LOCAL_HINTS = {
    "mysql": (
        "`docker run --rm -d -p 53306:3306 -e MYSQL_ROOT_PASSWORD=adops mysql:8.4` and set "
        "ADOPS_TEST_MYSQL_DSN=mysql://root:adops@localhost:53306/mysql"
    ),
    "mssql": (
        "`docker run --rm -d --platform linux/amd64 -p 51433:1433 -e ACCEPT_EULA=Y "
        "-e MSSQL_SA_PASSWORD=Adops-Pass1 mcr.microsoft.com/mssql/server:2022-latest` and set "
        "ADOPS_TEST_MSSQL_DSN=mssql://sa:Adops-Pass1@localhost:51433/master"
    ),
}


@pytest.fixture(params=sorted(DIALECTS), ids=sorted(DIALECTS))
def source_kind(request: pytest.FixtureRequest) -> str:
    kind = request.param
    if not os.environ.get(DSN_VARIABLES[kind]):
        pytest.fail(f"{DSN_VARIABLES[kind]} is not set; start {kind} with {LOCAL_HINTS[kind]}")
    return kind


def _admin_connection(kind: str) -> ResolvedConnection:
    url = sa.make_url(os.environ[DSN_VARIABLES[kind]])
    return ResolvedConnection(
        host=url.host or "localhost",
        port=url.port or DIALECTS[kind].DEFAULT_PORT,
        database=url.database or "",
        user=url.username or "",
        password=url.password or "",
        kind=kind,
    )


def _execute(connection: ResolvedConnection, statements: list[str]) -> None:
    engine = source_engine(connection.kind, connection)
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as session:
            for statement in statements:
                session.exec_driver_sql(statement)
    finally:
        engine.dispose()


@dataclass(frozen=True)
class SourceDatabase:
    """A fresh database of the Source kind; its tables live in the default schema."""

    kind: str
    connection: ResolvedConnection
    dialect: ModuleType

    def execute(self, statements: list[str]) -> None:
        _execute(self.connection, statements)


@pytest.fixture
def source(source_kind: str) -> Iterator[SourceDatabase]:
    admin = _admin_connection(source_kind)
    dialect = DIALECTS[source_kind]
    database = f"adops_{uuid4().hex[:12]}"
    _execute(admin, dialect.create_database(database))
    try:
        yield SourceDatabase(source_kind, replace(admin, database=database), dialect)
    finally:
        _execute(admin, dialect.drop_database(database))


class FixedClock:
    def now(self) -> datetime:
        return datetime(2031, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class ConnectorProject:
    """A Project folder with a DuckDB Warehouse and one Source named shop, run in process."""

    directory: Path
    source: ResolvedConnection

    @property
    def warehouse(self) -> ResolvedDuckDb:
        return ResolvedDuckDb("warehouse.duckdb")

    @property
    def env(self) -> Mapping[str, str]:
        return {PASSWORD_ENV: self.source.password}

    @property
    def settings_text(self) -> str:
        source = {
            "type": self.source.kind,
            "host": self.source.host,
            "port": self.source.port,
            "database": self.source.database,
            "user": self.source.user,
            "password_env": PASSWORD_ENV,
        }
        return yaml.safe_dump(
            {
                "environments": {
                    "dev": {
                        "warehouse": {"type": "duckdb", "path": "warehouse.duckdb"},
                        "sources": {SOURCE: source},
                    }
                }
            }
        )

    @property
    def environment(self) -> Environment:
        return load_project_settings(self.settings_text).environments["dev"]

    def sync(self) -> DltSync:
        return DltSync(self.directory, PIPELINE, environment="dev", warehouse_kind="duckdb")

    def snapshots(self) -> WarehouseSnapshotStore:
        return WarehouseSnapshotStore(self.directory, "duckdb", environment="dev")

    def run(self, *steps: dict[str, Any]) -> RunResult:
        pipeline_text = yaml.safe_dump({"name": PIPELINE, "steps": list(steps)})
        return run_pipeline(
            pipeline_text,
            self.settings_text,
            "dev",
            self.env,
            self.sync(),
            self.snapshots(),
            FixedClock(),
        )

    def planned(self, step: dict[str, Any], source: ResolvedConnection) -> PlannedStep:
        return PlannedStep(
            SyncStep.model_validate(step),
            source,
            self.warehouse,
            PIPELINE,
            self.snapshots(),
            FixedClock(),
        )

    def warehouse_count(self, table: str) -> int:
        path = self.directory / self.warehouse.path
        with duckdb.connect(str(path), read_only=True) as connection:
            row = connection.execute(f"SELECT count(*) FROM raw_{SOURCE}.{table}").fetchone()
        assert row is not None
        return row[0]


@pytest.fixture
def project(tmp_path: Path, source: SourceDatabase) -> ConnectorProject:
    source.execute(source.dialect.create_tables())
    return ConnectorProject(tmp_path, source.connection)
