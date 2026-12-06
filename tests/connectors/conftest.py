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
import yaml
from dialects import mongodb, mssql, mysql

from adops.application.ports import ResolvedDuckDb, ResolvedSource, RunResult
from adops.application.run_pipeline import PlannedStep, run_pipeline
from adops.domain.environment import Environment
from adops.domain.loader import load_project_settings
from adops.domain.pipeline import SyncStep
from adops.infrastructure.adops_store import WarehouseSnapshotStore
from adops.infrastructure.dlt_sync import CursorRewind, DltSync

PIPELINE = "shop"
SOURCE = "shop"

DIALECTS: dict[str, ModuleType] = {"mongodb": mongodb, "mysql": mysql, "mssql": mssql}
SQL_DIALECTS = ["mssql", "mysql"]
DSN_VARIABLES = {
    "mongodb": "ADOPS_TEST_MONGO_DSN",
    "mysql": "ADOPS_TEST_MYSQL_DSN",
    "mssql": "ADOPS_TEST_MSSQL_DSN",
}
LOCAL_HINTS = {
    "mongodb": (
        "`docker run --rm -d -p 57017:27017 mongo:8` and set "
        "ADOPS_TEST_MONGO_DSN=mongodb://localhost:57017"
    ),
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


@dataclass(frozen=True)
class SourceDatabase:
    """A fresh database of the Source kind; its dialect module seeds and changes it."""

    kind: str
    connection: ResolvedSource
    dialect: ModuleType


@pytest.fixture
def source(source_kind: str) -> Iterator[SourceDatabase]:
    dialect = DIALECTS[source_kind]
    admin = dialect.admin_connection(os.environ[DSN_VARIABLES[source_kind]])
    database = f"adops_{uuid4().hex[:12]}"
    dialect.create_database(admin, database)
    try:
        yield SourceDatabase(source_kind, replace(admin, database=database), dialect)
    finally:
        dialect.drop_database(admin, database)


class FixedClock:
    def now(self) -> datetime:
        return datetime(2031, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class ConnectorProject:
    """A Project folder with a DuckDB Warehouse and one Source named shop, run in process."""

    directory: Path
    source: ResolvedSource

    @property
    def warehouse(self) -> ResolvedDuckDb:
        return ResolvedDuckDb("warehouse.duckdb")

    @property
    def dialect(self) -> ModuleType:
        return DIALECTS[self.source.kind]

    @property
    def env(self) -> Mapping[str, str]:
        return self.dialect.source_secrets(self.source)

    @property
    def settings_text(self) -> str:
        source = self.dialect.source_block(self.source)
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

    def sync(self, rewind: CursorRewind | None = None) -> DltSync:
        return DltSync(
            self.directory, PIPELINE, environment="dev", warehouse_kind="duckdb", rewind=rewind
        )

    def snapshots(self) -> WarehouseSnapshotStore:
        return WarehouseSnapshotStore(self.directory, "duckdb", environment="dev")

    def run(self, *steps: dict[str, Any], rewind: CursorRewind | None = None) -> RunResult:
        pipeline_text = yaml.safe_dump({"name": PIPELINE, "steps": list(steps)})
        return run_pipeline(
            pipeline_text,
            self.settings_text,
            "dev",
            self.env,
            self.sync(rewind),
            self.snapshots(),
            FixedClock(),
            backfill_table=None if rewind is None else rewind.table,
        )

    def planned(self, step: dict[str, Any], source: ResolvedSource) -> PlannedStep:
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
    source.dialect.create_tables(source.connection)
    return ConnectorProject(tmp_path, source.connection)
