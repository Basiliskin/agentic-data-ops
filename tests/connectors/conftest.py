import os
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import uuid4

import duckdb
import pytest
import yaml
from dialects import mongodb, mssql, mysql

from adops.application.environment_warehouse import SyncRewind
from adops.application.ports import FreeSpace, ResolvedDuckDb, ResolvedSource, RunResult
from adops.application.run_lifecycle import run_and_record
from adops.application.run_pipeline import InOrderOrchestrator, PlannedStep, run_pipeline
from adops.domain.environment import Environment
from adops.domain.loader import load_project_settings
from adops.domain.pipeline import SyncStep
from adops.infrastructure import dlt_sync
from adops.infrastructure.adops_store import WarehouseSnapshotStore
from adops.infrastructure.dlt_sync import CursorRewind, DltSync
from adops.infrastructure.mongo_batches import BatchedRead
from adops.infrastructure.mongo_feed import MongoFeed
from adops.interface.accept_schema_command import SchemaAcceptance, accept_project_schema
from adops.interface.run_command import run_context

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


PII_SALT_ENV = "SHOP_PII_SALT"
PII_SALT = "placeholder-pii-salt"
BRANCH = "pii-check"
BRANCH_RAW_SCHEMA = f"br_pii_check__raw_{SOURCE}"


@dataclass(frozen=True)
class ProjectOnDisk:
    """A Project folder with dev and stage on DuckDB, run through the same run path as adops run.

    Each run first writes adops.yaml, the Pipeline and .env, so a test changes the Pipeline by
    passing different Steps. stage's Warehouse also holds the Branch's schemas.
    """

    directory: Path
    source: ResolvedSource
    warehouse_files: Mapping[str, str] = field(default_factory=dict)

    @property
    def dialect(self) -> ModuleType:
        return DIALECTS[self.source.kind]

    def warehouse_file(self, environment: str) -> str:
        return self.warehouse_files.get(environment, f"{environment}.duckdb")

    def switched(self, environment: str, warehouse_file: str) -> "ProjectOnDisk":
        """The same Project with `environment` on another DuckDB file: a Warehouse Switch."""
        files = {**self.warehouse_files, environment: warehouse_file}
        return replace(self, warehouse_files=files)

    def write(
        self,
        steps: Sequence[dict[str, Any]],
        *,
        salt: str | None = PII_SALT,
        pii_rules: dict[str, Any] | None = None,
        heavy_limit: dict[str, Any] | None = None,
    ) -> None:
        warehouses = {
            name: {
                "warehouse": {"type": "duckdb", "path": self.warehouse_file(name)},
                "sources": {},
            }
            for name in ("dev", "stage")
        }
        for environment in warehouses.values():
            environment["sources"][SOURCE] = self.dialect.source_block(self.source)
        settings: dict[str, Any] = {"pii_salt_env": PII_SALT_ENV, "environments": warehouses}
        if pii_rules is not None:
            settings["pii_rules"] = pii_rules
        if heavy_limit is not None:
            settings["heavy_limit"] = heavy_limit
        (self.directory / "adops.yaml").write_text(yaml.safe_dump(settings))
        pipelines = self.directory / "pipelines"
        pipelines.mkdir(exist_ok=True)
        pipeline = {"name": PIPELINE, "steps": list(steps)}
        (pipelines / f"{PIPELINE}.yaml").write_text(yaml.safe_dump(pipeline))
        env = dict(self.dialect.source_secrets(self.source))
        if salt is not None:
            env[PII_SALT_ENV] = salt
        (self.directory / ".env").write_text("".join(f"{k}={v}\n" for k, v in env.items()))

    def run(
        self,
        *steps: dict[str, Any],
        environment: str = "dev",
        branch: str | None = None,
        salt: str | None = PII_SALT,
        pii_rules: dict[str, Any] | None = None,
        heavy_limit: dict[str, Any] | None = None,
        rewind: SyncRewind | None = None,
        free_space: FreeSpace | None = None,
    ) -> RunResult:
        self.write(steps, salt=salt, pii_rules=pii_rules, heavy_limit=heavy_limit)
        context = run_context(self.directory, InOrderOrchestrator(), lock_timeout=30)
        if free_space is not None:
            context = replace(context, free_space=free_space)
        return run_and_record(context, PIPELINE, environment, branch, rewind=rewind)

    def accept_in_dev(self, table: str) -> SchemaAcceptance:
        return accept_project_schema(self.directory, PIPELINE, table, "dev")

    def record(self, record_id: str, table: str, *changes: str) -> None:
        folder = self.directory / "pipelines" / "accepted"
        folder.mkdir(parents=True, exist_ok=True)
        record = {"pipeline": PIPELINE, "table": table, "changes": list(changes)}
        (folder / f"{record_id}.yaml").write_text(yaml.safe_dump(record))

    def has_records(self) -> bool:
        return any((self.directory / "pipelines" / "accepted").glob("*.yaml"))

    def query(self, environment: str, sql: str) -> list[tuple[Any, ...]]:
        path = self.directory / self.warehouse_file(environment)
        if not path.exists():
            return []
        with duckdb.connect(str(path), read_only=True) as connection:
            return connection.execute(sql).fetchall()

    def columns(self, environment: str, table: str, schema: str = f"raw_{SOURCE}") -> dict:
        found = self.query(
            environment,
            "SELECT column_name, data_type FROM information_schema.columns"
            f" WHERE table_schema = '{schema}' AND table_name = '{table}'",
        )
        return {name: kind for name, kind in found if not name.startswith("_dlt_")}

    def rows(
        self, environment: str, table: str, *columns: str, schema: str = f"raw_{SOURCE}"
    ) -> list[tuple[Any, ...]]:
        listed = ", ".join(columns)
        return self.query(environment, f"SELECT {listed} FROM {schema}.{table} ORDER BY {listed}")


@pytest.fixture
def project_on_disk(tmp_path: Path, source: SourceDatabase) -> ProjectOnDisk:
    return ProjectOnDisk(tmp_path, source.connection)


@dataclass(frozen=True)
class FixedFreeSpace:
    """Free disk as a fixed number, so a test can make a heavy read too big for the disk."""

    free: int

    def free_bytes(self, warehouse: ResolvedDuckDb, environment: str) -> int:
        return self.free


@pytest.fixture
def mongo_batches(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Heavy collections load in Batches of 2; returns each loaded Batch's size."""
    sizes: list[int] = []
    monkeypatch.setattr(dlt_sync, "MongoFeed", partial(MongoFeed, batch_size=2))
    read = BatchedRead.batches

    def recorded(self: BatchedRead) -> Iterator[list[Any]]:
        for batch in read(self):
            sizes.append(len(batch))
            yield batch

    monkeypatch.setattr(BatchedRead, "batches", recorded)
    return sizes
