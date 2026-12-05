import os
import re
import socket
import sqlite3
import time
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import NoReturn

import duckdb
import mcp_harness
import pytest
import yaml
from conftest import FakeLocks
from mcp.server.fastmcp.exceptions import ToolError
from otel_support import InMemoryEndpoints, metric_points, root_spans, secret_scan
from typer.testing import CliRunner

from adops import __version__
from adops.application.ports import (
    LOADED,
    Clock,
    LoadRecord,
    Orchestrator,
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedWarehouse,
    ReverseSyncRead,
    RunPlan,
    RunResult,
    SchemaSnapshotStore,
    StepReport,
    StepStatus,
    Sync,
    SyncResult,
    Transform,
    TransformResult,
    WarehouseLocked,
    WarehouseUnreachable,
)
from adops.application.run_pipeline import (
    InOrderOrchestrator,
    Segment,
    StepFingerprinting,
    current_fingerprints,
)
from adops.domain.accepted_change_record import AcceptedChangeRecord
from adops.domain.branch_environment import SchemaLayout
from adops.domain.checks import LoadFacts, SourceFacts
from adops.domain.deploy_rerun import DeployState, settings_marker
from adops.domain.environment import PostgresConnection
from adops.domain.errors import PipelineValidationError
from adops.domain.loader import load_pipeline, load_project_settings
from adops.domain.pipeline import SyncStep, SyncTable
from adops.domain.reverse_sync import ReverseSyncStep
from adops.domain.reverse_sync_diff import Diff, Row
from adops.domain.schema_snapshot import TableShape
from adops.domain.transform import DbtTestFacts, DbtTestStatus, TransformStep
from adops.domain.warehouse_identity import warehouse_identity
from adops.infrastructure.clock import SystemClock
from adops.infrastructure.dagster_orchestrator import DagsterOrchestrator, JobCompileError
from adops.infrastructure.dbt_transform import (
    DbtTransform,
    LockedTransform,
    render_duckdb_profile,
    render_postgres_profile,
)
from adops.infrastructure.deploy_state_store import WarehouseDeployStateStore
from adops.infrastructure.dlt_state_folder import IDENTITY_FILE
from adops.infrastructure.dlt_sync import CursorRewind, DltSync, _resource, source_engine
from adops.infrastructure.load_history_store import LOAD_HISTORY_TABLE, WarehouseLoadHistoryStore
from adops.infrastructure.otel_export import OtlpRunTelemetry
from adops.infrastructure.postgres_reverse_sync import PostgresReverseSync
from adops.infrastructure.schema_snapshot_store import WarehouseSnapshotStore
from adops.infrastructure.step_fingerprint_store import ProjectTree, WarehouseFingerprintStore
from adops.infrastructure.warehouse_lock import DEFAULT_LOCK_TIMEOUT, dbt_lock
from adops.interface import cli, mcp_server, run_command
from adops.interface.run_command import ProjectFileError

runner = CliRunner()

REAL_BUILD_SNAPSHOT_STORE = run_command.build_snapshot_store
REAL_BUILD_FINGERPRINT_STORE = run_command.build_fingerprint_store
REAL_BUILD_WAREHOUSE_LOCK = run_command.build_warehouse_lock
REAL_BUILD_DEPLOY_STATE_STORE = run_command.build_deploy_state_store
REAL_BUILD_LOAD_HISTORY_STORE = run_command.build_load_history_store
DEFAULT_LAYOUT = SchemaLayout.default()

SENTINEL = "s3cr3t-run-command-sentinel"

SETTINGS = """
environments:
  dev:
    warehouse: {type: postgres, host: localhost, port: 5433, database: w, user: w,
                password_env: ADOPS_TEST_WAREHOUSE_PASSWORD}
    sources:
      shop: {type: postgres, host: localhost, port: 5432, database: s, user: s,
             password_env: ADOPS_TEST_SHOP_PASSWORD}
"""

PIPELINE = """
name: shop_sync
steps:
  - name: sync_shop
    source: shop
    tables:
      - name: customers
        mode: full_refresh
        primary_key: id
      - name: orders
        mode: incremental
        primary_key: id
        cursor: updated_at
"""

TRANSFORM_STEP = """
  - name: transform_shop
    type: transform
    project: dbt
"""

COLUMNS = {"customers": frozenset({"id"}), "orders": frozenset({"id", "updated_at"})}


@dataclass
class FakeSync:
    missing_tables: set[str] = field(default_factory=set)
    sync_error: Exception | None = None
    sources: list[ResolvedConnection] = field(default_factory=list)
    column_types: dict[str, dict[str, str]] = field(default_factory=dict)
    made_nullable: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)

    def preflight(self, step: SyncStep, source: ResolvedConnection) -> Mapping[str, SourceFacts]:
        self.sources.append(source)
        return {
            table.name: SourceFacts(
                table_exists=table.name not in self.missing_tables,
                columns=COLUMNS[table.name],
                column_types=self.column_types.get(table.name, {}),
            )
            for table in step.tables
        }

    def make_columns_nullable(
        self,
        step: SyncStep,
        table: SyncTable,
        warehouse: ResolvedWarehouse,
        columns: tuple[str, ...],
    ) -> None:
        self.made_nullable.append((table.name, tuple(columns)))

    def sync(
        self, step: SyncStep, source: ResolvedConnection, warehouse: ResolvedConnection
    ) -> SyncResult:
        if self.sync_error is not None:
            raise self.sync_error
        facts = {
            "customers": LoadFacts(0, 20, 0, 0, source_rows=20),
            "orders": LoadFacts(98, 100, 0, 0, cursor_max_before=1, cursor_max_after=2),
        }
        return SyncResult({"customers": 20, "orders": 2}, facts)


@dataclass
class RecordingOrchestrator:
    error: Exception | None = None
    environ: list[dict[str, str]] = field(default_factory=list)

    def execute(self, plan: RunPlan, sync: Sync) -> RunResult:
        self.environ.append(dict(os.environ))
        if self.error is not None:
            raise self.error
        return InOrderOrchestrator().execute(plan, sync)


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "adops.yaml").write_text(SETTINGS)
    (tmp_path / "pipelines").mkdir()
    (tmp_path / "pipelines" / "shop_sync.yaml").write_text(PIPELINE)
    monkeypatch.setenv("ADOPS_TEST_SHOP_PASSWORD", SENTINEL)
    monkeypatch.setenv("ADOPS_TEST_WAREHOUSE_PASSWORD", SENTINEL)
    monkeypatch.delenv("DAGSTER_HOME", raising=False)
    return tmp_path


@pytest.fixture
def sync(monkeypatch):
    fake = FakeSync()
    monkeypatch.setattr(run_command, "build_sync", lambda *_: fake)
    return fake


@dataclass
class InMemorySnapshotStore:
    shapes: dict[tuple[str, str, str], TableShape] = field(default_factory=dict)
    applied: set[str] = field(default_factory=set)

    def load(
        self, warehouse: ResolvedConnection, pipeline: str, source: str, table: str
    ) -> TableShape | None:
        return self.shapes.get((pipeline, source, table))

    def applied_record_ids(self, warehouse: ResolvedConnection) -> frozenset[str]:
        return frozenset(self.applied)

    def save(
        self,
        warehouse: ResolvedConnection,
        pipeline: str,
        source: str,
        table: str,
        shape: TableShape,
        *,
        applied_record_ids: tuple[str, ...] = (),
    ) -> None:
        self.shapes[(pipeline, source, table)] = shape
        self.applied.update(applied_record_ids)


@pytest.fixture(autouse=True)
def snapshot_store(monkeypatch):
    store = InMemorySnapshotStore()
    monkeypatch.setattr(run_command, "build_snapshot_store", lambda *_: store)
    return store


@dataclass
class InMemoryFingerprintStore:
    saved: dict[str, dict[str, str]] = field(default_factory=dict)
    built_for: list[tuple[str, str, ResolvedWarehouse]] = field(default_factory=list)

    def load(self, pipeline: str) -> Mapping[str, str]:
        return dict(self.saved.get(pipeline, {}))

    def save(self, pipeline: str, step: str, fingerprint: str) -> None:
        self.saved.setdefault(pipeline, {})[step] = fingerprint

    def forget(self, pipeline: str, steps: Collection[str]) -> None:
        for step in steps:
            self.saved.get(pipeline, {}).pop(step, None)


@pytest.fixture(autouse=True)
def fingerprint_store(monkeypatch):
    store = InMemoryFingerprintStore()

    def build(
        project_dir: Path, environment: str, kind: str, warehouse: ResolvedWarehouse
    ) -> InMemoryFingerprintStore:
        store.built_for.append((environment, kind, warehouse))
        return store

    monkeypatch.setattr(run_command, "build_fingerprint_store", build)
    return store


@dataclass
class InMemoryLoadHistory:
    records: list[LoadRecord] = field(default_factory=list)
    built_for: list[tuple[str, str, ResolvedWarehouse]] = field(default_factory=list)
    error: Exception | None = None
    locks: object | None = None
    baseline_reads: list[tuple[str, list[int]]] = field(default_factory=list)

    def mark(self, event: str) -> None:
        if self.locks is not None:
            self.locks.mark(event)

    def record(self, records) -> None:
        self.mark("record loads")
        if self.error is not None:
            raise self.error
        self.records += records

    def recent_loaded_rows(self, pipeline: str, step: str, table: str, limit: int) -> list[int]:
        rows = [
            r.rows_loaded
            for r in reversed(self.records)
            if (r.pipeline, r.step, r.table, r.outcome) == (pipeline, step, table, LOADED)
            and not r.backfill
            and r.rows_loaded is not None
        ][:limit]
        self.baseline_reads.append((table, rows))
        return rows


@pytest.fixture(autouse=True)
def load_history(monkeypatch):
    store = InMemoryLoadHistory()

    def build(
        project_dir: Path, environment: str, kind: str, warehouse: ResolvedWarehouse
    ) -> InMemoryLoadHistory:
        store.mark("build load history")
        store.built_for.append((environment, kind, warehouse))
        return store

    monkeypatch.setattr(run_command, "build_load_history_store", build)
    return store


@pytest.fixture(autouse=True)
def lock(locks):
    return locks


@pytest.fixture
def orchestrator(monkeypatch):
    fake = RecordingOrchestrator()
    monkeypatch.setattr(run_command, "build_orchestrator", lambda _: fake)
    return fake


@dataclass
class FakeTransform:
    tests: tuple[DbtTestFacts, ...] = ()
    warehouses: list[ResolvedConnection] = field(default_factory=list)

    def run(self, step: TransformStep, warehouse: ResolvedConnection) -> TransformResult:
        self.warehouses.append(warehouse)
        return TransformResult(tests=self.tests, crashed=False, failed_models=())


def dbt_test(name: str, table: str, status: DbtTestStatus, failures: int) -> DbtTestFacts:
    return DbtTestFacts(f"test.shop.{name}.0", name, table, status, failures)


@pytest.fixture
def transform(project, monkeypatch):
    (project / "pipelines" / "shop_sync.yaml").write_text(PIPELINE + TRANSFORM_STEP)
    fake = FakeTransform()
    monkeypatch.setattr(run_command, "build_transform", lambda project_dir, kind, **_: fake)
    return fake


def invoke(project, *args):
    return runner.invoke(cli.app, ["run", "shop_sync", "--project", str(project), *args])


def assert_clean_failure(result):
    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert SENTINEL not in result.output


@pytest.mark.usefixtures("sync", "orchestrator")
def test_success_prints_steps_rows_and_checks(project):
    result = invoke(project)

    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "step sync_shop: passed — customers 20 rows, orders 2 rows"
    assert "  check customers source_tables_exist: pass" in lines
    assert "  check customers row_count_matches: pass" in lines
    assert "  check orders cursor_not_backwards: pass" in lines
    assert lines[-1] == "Pipeline shop_sync passed in Environment dev."


@pytest.mark.usefixtures("orchestrator")
def test_missing_source_table_fails_its_check_and_names_the_table(project, sync):
    sync.missing_tables.add("customers")

    result = invoke(project)

    assert_clean_failure(result)
    assert "step sync_shop: check_failed" in result.output
    assert "  check customers source_tables_exist: fail" in result.output
    assert "customers: source_tables_exist failed — table not found" in result.output


@pytest.mark.usefixtures("sync", "orchestrator")
def test_dbt_checks_print_in_the_sync_check_line_format(project, transform):
    transform.tests = (
        dbt_test("unique_customers_id", "customers", DbtTestStatus.PASS, 0),
        dbt_test("relationships_orders_customer_id", "orders", DbtTestStatus.FAIL, 1),
    )

    result = invoke(project)

    assert_clean_failure(result)
    lines = result.output.splitlines()
    assert "step sync_shop: passed — customers 20 rows, orders 2 rows" in lines
    assert "step transform_shop: check_failed" in lines
    assert "  check customers unique_customers_id: pass" in lines
    assert "  check orders relationships_orders_customer_id: fail" in lines
    check_lines = [line for line in lines if line.startswith("  check ")]
    assert all(re.match(r"^  check \S+ \S+: (pass|fail)$", line) for line in check_lines)
    assert "orders: dbt test relationships_orders_customer_id failed — 1 failing rows" in (
        result.output
    )
    assert [w.password for w in transform.warehouses] == [SENTINEL]


@pytest.mark.usefixtures("sync", "orchestrator")
def test_passing_transform_step_follows_the_sync_step(project, transform):
    transform.tests = (dbt_test("not_null_customers_id", "customers", DbtTestStatus.PASS, 0),)

    result = invoke(project)

    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines.index("step transform_shop: passed") > lines.index(
        "step sync_shop: passed — customers 20 rows, orders 2 rows"
    )
    assert "  check customers not_null_customers_id: pass" in lines


@pytest.mark.usefixtures("orchestrator")
def test_sync_failure_is_reported_without_the_secret(project, sync):
    sync.sync_error = RuntimeError(f"connection refused for password {SENTINEL}")

    result = invoke(project)

    assert_clean_failure(result)
    assert "step sync_shop: failed" in result.output
    assert "Step sync_shop: RuntimeError: connection refused for password ***" in result.output


@pytest.mark.usefixtures("sync", "orchestrator")
def test_invalid_pipeline_lists_problems(project):
    (project / "pipelines" / "shop_sync.yaml").write_text("name: shop_sync\nsteps: []\n")

    result = invoke(project)

    assert_clean_failure(result)
    assert "steps" in result.output


@pytest.mark.usefixtures("sync", "orchestrator")
def test_unknown_environment_names_the_available_ones(project):
    result = invoke(project, "--env", "prod")

    assert_clean_failure(result)
    assert "environments.prod: no Environment with this name (available: dev)" in result.output


@pytest.mark.usefixtures("sync", "orchestrator")
def test_missing_pipeline_file_is_one_line(project):
    result = runner.invoke(cli.app, ["run", "nope", "--project", str(project)])

    assert_clean_failure(result)
    assert result.output.strip() == "pipelines/nope.yaml: file not found"


@pytest.mark.usefixtures("sync", "orchestrator")
def test_missing_secret_names_the_variable(project, monkeypatch):
    monkeypatch.delenv("ADOPS_TEST_SHOP_PASSWORD")

    result = invoke(project)

    assert_clean_failure(result)
    assert "ADOPS_TEST_SHOP_PASSWORD" in result.output


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (JobCompileError("Pipeline shop_sync: bad name"), "Pipeline shop_sync: bad name"),
        (RuntimeError(f"boom {SENTINEL}"), "unexpected RuntimeError while running shop_sync"),
    ],
)
@pytest.mark.usefixtures("sync")
def test_orchestrator_errors_exit_without_traceback(project, orchestrator, error, expected):
    orchestrator.error = error

    result = invoke(project)

    assert_clean_failure(result)
    assert result.output.strip() == expected


@pytest.mark.usefixtures("orchestrator")
def test_process_environment_wins_over_dotenv(project, sync, monkeypatch):
    (project / ".env").write_text(
        "ADOPS_TEST_SHOP_PASSWORD=from_dotenv\nADOPS_TEST_WAREHOUSE_PASSWORD=from_dotenv\n"
    )
    monkeypatch.setenv("ADOPS_TEST_SHOP_PASSWORD", "from_process")
    monkeypatch.delenv("ADOPS_TEST_WAREHOUSE_PASSWORD")

    result = invoke(project)

    assert result.exit_code == 0, result.output
    assert [source.password for source in sync.sources] == ["from_process"]


@pytest.mark.usefixtures("orchestrator")
def test_dotenv_entries_without_value_are_ignored(project, sync, monkeypatch):
    (project / ".env").write_text("ADOPS_TEST_SHOP_PASSWORD\n")
    monkeypatch.delenv("ADOPS_TEST_SHOP_PASSWORD")

    result = invoke(project)

    assert_clean_failure(result)
    assert "ADOPS_TEST_SHOP_PASSWORD" in result.output


@pytest.mark.usefixtures("sync")
def test_dagster_yaml_scopes_dagster_home_and_dotenv_to_the_run(project, orchestrator):
    (project / "dagster.yaml").write_text("")
    (project / ".env").write_text("ADOPS_TEST_DAGSTER_PG_HOST=from_dotenv\n")
    before = dict(os.environ)

    result = invoke(project)

    assert result.exit_code == 0, result.output
    [during] = orchestrator.environ
    assert during["DAGSTER_HOME"] == str(project.resolve())
    assert during["ADOPS_COMPUTE_LOG_DIR"] == str(project.resolve() / ".adops/dagster/compute_logs")
    assert during["ADOPS_TEST_DAGSTER_PG_HOST"] == "from_dotenv"
    assert dict(os.environ) == before


@pytest.mark.usefixtures("sync")
def test_dagster_home_unset_without_dagster_yaml(project, orchestrator):
    before = dict(os.environ)

    result = invoke(project)

    assert result.exit_code == 0, result.output
    [during] = orchestrator.environ
    assert "DAGSTER_HOME" not in during
    assert "ADOPS_COMPUTE_LOG_DIR" not in during
    assert dict(os.environ) == before


@pytest.mark.usefixtures("sync", "orchestrator")
def test_adops_run_goes_through_run_in_environment_with_the_built_orchestrator(
    project, orchestrator, monkeypatch
):
    calls: list[tuple[object, ...]] = []

    def capture(
        *args: object,
        lock_timeout: float,
        changed: bool,
        telemetry: object,
        rewind: object,
        assistant_run: bool,
        segment: Segment,
    ) -> RunResult:
        calls.append((*args, lock_timeout, changed, telemetry, rewind, assistant_run, segment))
        return RunResult("shop_sync", "dev", ())

    monkeypatch.setattr(run_command, "run_in_environment", capture)

    assert invoke(project).exit_code == 0
    assert calls == [
        (
            project.resolve(),
            "shop_sync",
            "dev",
            orchestrator,
            DEFAULT_LOCK_TIMEOUT,
            False,
            None,
            None,
            False,
            Segment.WHOLE,
        )
    ]


def test_run_passes_the_project_snapshot_store_to_the_pipeline(project, monkeypatch):
    sentinel = InMemorySnapshotStore()
    built_for: list[Path] = []
    received: list[object] = []

    def build(project_dir: Path, environment: str, kind: str) -> InMemorySnapshotStore:
        built_for.append(project_dir)
        return sentinel

    def capture(*args: object, **kwargs: object) -> RunResult:
        received.append(args[5])
        return RunResult("shop_sync", "dev", ())

    monkeypatch.setattr(run_command, "build_snapshot_store", build)
    monkeypatch.setattr(run_command, "run_pipeline", capture)

    assert invoke(project).exit_code == 0
    assert received == [sentinel] and received[0] is sentinel
    assert built_for == [project.resolve()]


@pytest.mark.usefixtures("sync", "orchestrator", "snapshot_store")
def test_run_passes_the_built_clock_to_the_pipeline(project, monkeypatch):
    clock = SystemClock()
    received: list[object] = []

    def capture(*args: object, **kwargs: object) -> RunResult:
        received.append(args[6])
        return RunResult("shop_sync", "dev", ())

    monkeypatch.setattr(run_command, "build_clock", lambda: clock)
    monkeypatch.setattr(run_command, "run_pipeline", capture)

    assert invoke(project).exit_code == 0
    assert received == [clock] and received[0] is clock


@pytest.mark.usefixtures("sync", "orchestrator", "snapshot_store")
def test_run_passes_the_transform_built_for_the_project_to_the_pipeline(project, monkeypatch):
    built: list[FakeTransform] = []
    built_for: list[Path] = []
    received: list[object] = []

    def build(project_dir: Path, kind: str, **_: object) -> FakeTransform:
        built_for.append(project_dir)
        built.append(FakeTransform())
        return built[-1]

    def capture(*args: object, **kwargs: object) -> RunResult:
        received.append(args[8])
        return RunResult("shop_sync", "dev", ())

    monkeypatch.setattr(run_command, "build_transform", build)
    monkeypatch.setattr(run_command, "run_pipeline", capture)

    assert invoke(project).exit_code == 0
    assert received == built and received[0] is built[0]
    assert built_for == [project.resolve()]


def test_run_passes_the_reverse_sync_built_for_the_project_to_the_pipeline(project, monkeypatch):
    built: list[FakeReverseSync] = []
    received: list[object] = []

    def build(project_dir: Path, environment: str, kind: str) -> FakeReverseSync:
        assert (project_dir, environment, kind) == (project.resolve(), "dev", "postgres")
        built.append(FakeReverseSync())
        return built[-1]

    def capture(*args: object, **kwargs: object) -> RunResult:
        received.append(args[9])
        return RunResult("shop_sync", "dev", ())

    monkeypatch.setattr(run_command, "build_reverse_sync", build)
    monkeypatch.setattr(run_command, "run_pipeline", capture)

    assert invoke(project).exit_code == 0
    assert len(built) == 1 and received[0] is built[0]


def test_first_run_records_a_snapshot_for_every_table(project, sync, orchestrator, snapshot_store):
    assert invoke(project).exit_code == 0

    assert set(snapshot_store.shapes) == {
        ("shop_sync", "shop", "customers"),
        ("shop_sync", "shop", "orders"),
    }


def test_real_adapters_are_built_for_the_project(tmp_path, monkeypatch):
    monkeypatch.undo()
    sync = run_command.build_sync(tmp_path, "shop_sync", "stage", "postgres")
    orchestrator = run_command.build_orchestrator(tmp_path)
    store = run_command.build_snapshot_store(tmp_path, "stage", "postgres")
    clock = run_command.build_clock()
    transform = run_command.build_transform(tmp_path, "postgres")
    reverse_sync = run_command.build_reverse_sync(tmp_path, "stage", "postgres")

    assert isinstance(reverse_sync, PostgresReverseSync)
    assert vars(reverse_sync) == {
        "_project_dir": tmp_path,
        "_pipelines_dir": tmp_path / ".adops" / "dlt" / "stage",
        "_warehouse_kind": "postgres",
        "_analytics_schema": "analytics",
        "_result_rows": {},
    }
    assert isinstance(transform, LockedTransform)
    assert isinstance(transform, Transform)
    assert transform.timeout == DEFAULT_LOCK_TIMEOUT
    assert isinstance(transform.transform, DbtTransform)
    assert transform.transform.project_root == tmp_path
    assert transform.transform.render_profile is render_postgres_profile
    assert isinstance(sync, DltSync)
    assert isinstance(sync, Sync)
    assert isinstance(orchestrator, DagsterOrchestrator)
    assert orchestrator.release == tmp_path
    assert isinstance(orchestrator, Orchestrator)
    assert isinstance(store, WarehouseSnapshotStore)
    assert isinstance(store, SchemaSnapshotStore)
    assert isinstance(clock, SystemClock)
    assert isinstance(clock, Clock)
    assert vars(store) == {
        "_project": tmp_path,
        "_environment": "stage",
        "_warehouse_kind": "postgres",
        "_layout": SchemaLayout.default(),
        "_read_only": False,
    }
    assert vars(sync) == {
        "_project_dir": tmp_path,
        "_layout": SchemaLayout.default(),
        "_pipelines_dir": tmp_path / ".adops" / "dlt" / "stage",
        "_pipeline": "shop_sync",
        "_source_kind": None,
        "_warehouse_kind": "postgres",
        "_rewind": None,
    }


TWO_KINDS_SETTINGS = """
environments:
  dev:
    warehouse: {type: postgres, host: localhost, port: 5433, database: w, user: w,
                password_env: ADOPS_TEST_WAREHOUSE_PASSWORD}
    sources:
      shop: {type: postgres, host: localhost, port: 5432, database: s, user: s,
             password_env: ADOPS_TEST_SHOP_PASSWORD}
  ci:
    warehouse: {type: duckdb, path: warehouse.duckdb}
    sources:
      shop: {type: postgres, host: localhost, port: 5432, database: s, user: s,
             password_env: ADOPS_TEST_SHOP_PASSWORD}
"""


@pytest.mark.usefixtures("orchestrator")
@pytest.mark.parametrize(("env", "kind"), [("dev", "postgres"), ("ci", "duckdb")])
def test_every_adapter_is_built_for_the_chosen_environments_kind(
    project, sync, snapshot_store, monkeypatch, env, kind
):
    (project / "adops.yaml").write_text(TWO_KINDS_SETTINGS)
    built: list[tuple[str, ...]] = []

    def build_sync(project_dir: Path, pipeline: str, environment: str, kind: str) -> FakeSync:
        built.append(("sync", environment, kind))
        return sync

    def build_store(project_dir: Path, environment: str, kind: str) -> InMemorySnapshotStore:
        built.append(("store", environment, kind))
        return snapshot_store

    def build_transform(project_dir: Path, kind: str, **_: object) -> FakeTransform:
        built.append(("transform", kind))
        return FakeTransform()

    def build_reverse_sync(project_dir: Path, environment: str, kind: str) -> FakeReverseSync:
        built.append(("reverse_sync", environment, kind))
        return FakeReverseSync()

    monkeypatch.setattr(run_command, "build_sync", build_sync)
    monkeypatch.setattr(run_command, "build_snapshot_store", build_store)
    monkeypatch.setattr(run_command, "build_transform", build_transform)
    monkeypatch.setattr(run_command, "build_reverse_sync", build_reverse_sync)

    result = invoke(project, "--env", env)

    assert result.exit_code == 0, result.output
    assert built == [
        ("sync", env, kind),
        ("store", env, kind),
        ("transform", kind),
        ("reverse_sync", env, kind),
    ]


def test_real_adapters_are_built_for_a_duckdb_warehouse(tmp_path):
    sync = run_command.build_sync(tmp_path, "shop_sync", "dev", "duckdb")
    store = REAL_BUILD_SNAPSHOT_STORE(tmp_path, "dev", "duckdb")
    transform = run_command.build_transform(tmp_path, "duckdb")
    reverse_sync = run_command.build_reverse_sync(tmp_path, "dev", "duckdb")

    assert isinstance(reverse_sync, PostgresReverseSync)
    assert vars(reverse_sync)["_warehouse_kind"] == "duckdb"
    assert vars(sync)["_warehouse_kind"] == "duckdb"
    assert vars(store)["_warehouse_kind"] == "duckdb"
    assert isinstance(transform, DbtTransform)
    assert transform.render_profile is render_duckdb_profile


DUCKDB_SETTINGS = """
environments:
  dev:
    warehouse: {{type: duckdb, path: {path}}}
    sources:
      shop: {{type: postgres, host: unused, port: 5432, database: "{source}", user: s,
             password_env: ADOPS_TEST_SHOP_PASSWORD}}
"""

CUSTOMERS_PIPELINE = """
name: shop_sync
steps:
  - name: sync_shop
    source: shop
    tables:
      - {name: customers, mode: full_refresh, primary_key: id}
"""


@pytest.fixture
def duckdb_project(project, monkeypatch):
    """A Project whose Source is a SQLite file and whose dev Warehouse is a DuckDB file."""
    source = project / "shop.db"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT)")
        connection.execute("INSERT INTO customers VALUES (1, 'a@x'), (2, 'b@x'), (3, 'c@x')")
    (project / "pipelines" / "shop_sync.yaml").write_text(CUSTOMERS_PIPELINE)
    kinds: list[str] = []

    def sqlite_source_sync(project_dir: Path, pipeline: str, environment: str, kind: str):
        kinds.append(kind)
        return DltSync(
            project_dir,
            pipeline,
            environment=environment,
            source_kind="sqlite",
            warehouse_kind=kind,
        )

    monkeypatch.setattr(run_command, "build_sync", sqlite_source_sync)
    monkeypatch.setattr(run_command, "build_snapshot_store", REAL_BUILD_SNAPSHOT_STORE)

    def use_warehouse_path(path: str) -> list[str]:
        (project / "adops.yaml").write_text(DUCKDB_SETTINGS.format(path=path, source=source))
        return kinds

    return use_warehouse_path


def test_run_on_duckdb_loads_the_project_warehouse_under_the_real_orchestrator(
    project, duckdb_project
):
    kinds = duckdb_project("warehouse.duckdb")

    result = invoke(project)

    assert result.exit_code == 0, result.output
    assert kinds == ["duckdb"]
    assert "step sync_shop: passed — customers 3 rows" in result.output
    with duckdb.connect(str(project / "warehouse.duckdb"), read_only=True) as connection:
        assert connection.execute("SELECT count(*) FROM raw_shop.customers").fetchone() == (3,)


INCREMENTAL_SHOP_SYNC = """
name: shop_sync
steps:
  - name: sync_shop
    source: shop
    tables:
      - {name: customers, mode: full_refresh, primary_key: id}
      - {name: orders, mode: incremental, primary_key: id, cursor: id}
"""

INCREMENTAL_EVENTS_SYNC = """
name: events_sync
steps:
  - name: sync_events
    source: clicks
    tables:
      - {name: events, mode: incremental, primary_key: id, cursor: id}
"""


CLICKS_SOURCE = """      clicks: {{type: postgres, host: unused, port: 5432, database: "{source}",
               user: s, password_env: ADOPS_TEST_SHOP_PASSWORD}}
"""


def add_source_rows(project: Path, *statements: str) -> None:
    with sqlite3.connect(project / "shop.db") as connection:
        for statement in statements:
            connection.execute(statement)


def warehouse_counts(project: Path, path: str, *tables: str) -> list[int]:
    with duckdb.connect(str(project / path), read_only=True) as connection:
        return [connection.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables]


def unstamp(project: Path) -> None:
    """Make the dev dlt State Folder look like one made before Warehouse identity stamps."""
    (project / ".adops" / "dlt" / "dev" / IDENTITY_FILE).unlink()


def leave_an_unfinished_orders_load(project: Path, warehouse_path: str) -> None:
    """What a run killed after extracting orders, before its load finished, leaves behind."""
    step = load_pipeline(INCREMENTAL_SHOP_SYNC).steps[0]
    adapter = DltSync(
        project, "shop_sync", environment="dev", source_kind="sqlite", warehouse_kind="duckdb"
    )
    pipeline = adapter._warehouse_pipeline(step, ResolvedDuckDb(warehouse_path))
    source = ResolvedConnection("unused", 0, str(project / "shop.db"), "", "")
    engine = source_engine("sqlite", source)
    try:
        pipeline.extract(_resource(engine, step.tables[1]))
        pipeline.normalize()
    finally:
        engine.dispose()
    assert pipeline.has_pending_data


def test_an_upgraded_project_switched_to_a_new_duckdb_file_loads_every_source_row(
    project, duckdb_project
):
    duckdb_project("a.duckdb")
    add_source_rows(
        project,
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER)",
        "INSERT INTO orders VALUES (10, 1), (11, 1), (12, 2)",
        "CREATE TABLE events (id INTEGER PRIMARY KEY, customer_id INTEGER)",
        "INSERT INTO events VALUES (20, 1), (21, 3)",
    )
    (project / "pipelines" / "shop_sync.yaml").write_text(INCREMENTAL_SHOP_SYNC)
    (project / "pipelines" / "events_sync.yaml").write_text(
        INCREMENTAL_EVENTS_SYNC.replace("source: clicks", "source: shop")
    )
    assert invoke_all(project).exit_code == 0
    unstamp(project)
    add_source_rows(project, "INSERT INTO orders VALUES (13, 3)")
    leave_an_unfinished_orders_load(project, "a.duckdb")
    add_source_rows(project, "INSERT INTO orders VALUES (14, 3)")
    duckdb_project("b.duckdb")

    result = invoke_all(project)

    assert result.exit_code == 0, result.output
    assert warehouse_counts(
        project, "b.duckdb", "raw_shop.customers", "raw_shop.orders", "raw_shop.events"
    ) == [3, 5, 2]
    [moved] = list((project / ".adops" / "dlt").glob("dev.moved-*"))
    assert (
        f"Warehouse changed for dev: old dlt state kept at .adops/dlt/{moved.name}; starting fresh"
        in result.output
    )


def test_an_unstamped_folder_moved_aside_for_one_pipeline_keeps_the_others_cursor(
    project, duckdb_project
):
    duckdb_project("warehouse.duckdb")
    clicks = CLICKS_SOURCE.format(source=project / "shop.db")
    (project / "adops.yaml").write_text((project / "adops.yaml").read_text() + clicks)
    add_source_rows(
        project,
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER)",
        "INSERT INTO orders VALUES (10, 1), (11, 1)",
        "CREATE TABLE events (id INTEGER PRIMARY KEY, customer_id INTEGER)",
        "INSERT INTO events VALUES (20, 1), (21, 3)",
    )
    (project / "pipelines" / "shop_sync.yaml").write_text(INCREMENTAL_SHOP_SYNC)
    (project / "pipelines" / "events_sync.yaml").write_text(INCREMENTAL_EVENTS_SYNC)
    assert invoke_all(project).exit_code == 0
    unstamp(project)
    with duckdb.connect(str(project / "warehouse.duckdb")) as connection:
        connection.execute("DROP SCHEMA raw_shop CASCADE")
    add_source_rows(project, "INSERT INTO events VALUES (22, 2)")

    shop = invoke(project)
    events = runner.invoke(cli.app, ["run", "events_sync", "--project", str(project)])

    assert shop.exit_code == 0, shop.output
    assert len(list((project / ".adops" / "dlt").glob("dev.moved-*"))) == 1
    assert events.exit_code == 0, events.output
    assert "events 1 rows" in events.output
    counts = warehouse_counts(
        project,
        "warehouse.duckdb",
        "raw_shop.customers",
        "raw_shop.orders",
        "raw_clicks.events",
        "(SELECT DISTINCT id FROM raw_clicks.events)",
    )
    assert counts == [3, 2, 3, 3]


SOAK_SHOP_SYNC = """
name: shop_sync
steps:
  - name: sync_shop
    source: shop
    tables:
      - {name: customers, mode: full_refresh, primary_key: id}
      - {name: orders, mode: full_refresh, primary_key: id}
  - name: transform_shop
    type: transform
    project: dbt
"""

SOAK_MODELS = {
    "customer_stats": "select c.id as customer_id, count(o.id) as order_count"
    " from {{ source('raw_shop', 'customers') }} c"
    " left join {{ source('raw_shop', 'orders') }} o on o.customer_id = c.id group by c.id",
    "events_per_customer": "select customer_id, count(*) as event_count"
    " from {{ source('raw_shop', 'events') }} group by customer_id",
}


def test_run_all_passes_the_soak_shape_on_a_fresh_duckdb_warehouse_the_first_time(
    project, duckdb_project
):
    duckdb_project("warehouse.duckdb")
    with sqlite3.connect(project / "shop.db") as connection:
        connection.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER)")
        connection.execute("INSERT INTO orders VALUES (10, 1), (11, 1), (12, 2)")
        connection.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, customer_id INTEGER)")
        connection.execute("INSERT INTO events VALUES (20, 1), (21, 3)")
    (project / "pipelines" / "events_sync.yaml").write_text(EVENTS_SYNC)
    (project / "pipelines" / "shop_sync.yaml").write_text(SOAK_SHOP_SYNC)
    write_dbt_sources(project, SHOP_SOURCES_YML)
    (project / "dbt" / "dbt_project.yml").write_text("name: shop\nversion: '1.0'\nprofile: adops\n")
    for name, sql in SOAK_MODELS.items():
        (project / "dbt" / "models" / f"{name}.sql").write_text(sql + "\n")

    result = invoke_all(project)

    assert result.exit_code == 0, result.output
    ran = [line.split(":")[0] for line in step_lines(result) if "earlier try" not in line]
    assert ran == [
        "step sync_events",
        "step sync_shop",
        "step transform_events",
        "step transform_shop",
    ]
    assert "step sync_events: passed in an earlier try" in result.output
    with duckdb.connect(str(project / "warehouse.duckdb"), read_only=True) as connection:
        stats = "SELECT customer_id, order_count FROM analytics.customer_stats ORDER BY 1"
        assert connection.execute(stats).fetchall() == [(1, 2), (2, 1), (3, 0)]
        events = "SELECT count(*) FROM analytics.events_per_customer"
        assert connection.execute(events).fetchone() == (2,)


def test_unopenable_duckdb_file_fails_with_the_dedicated_message(project, duckdb_project):
    duckdb_project("missing/dir/wh.duckdb")

    result = invoke(project)

    assert_clean_failure(result)
    assert "Pipeline shop_sync, Step sync_shop: Warehouse is unreachable" in result.output
    for leaked in ("missing/dir", str(project), "IOException", "unexpected"):
        assert leaked not in result.output
    assert not (project / "missing").exists()


VALUE_SENTINEL = "nonkey-value-sentinel"
TARGET_SENTINEL = "s3cr3t-crm-target-sentinel"

CRM_TARGET = """
    targets:
      crm: {type: postgres, host: crm.internal, port: 5440, database: crm, user: crm_writer,
            password_env: ADOPS_TEST_CRM_PASSWORD}
"""

REVERSE_SETTINGS = f"""
environments:
  dev:
    warehouse: {{type: duckdb, path: dev.duckdb}}
    sources: {{}}{CRM_TARGET}
  stage:
    warehouse: {{type: postgres, host: localhost, port: 5433, database: w, user: w,
                password_env: ADOPS_TEST_WAREHOUSE_PASSWORD}}
    sources: {{}}{CRM_TARGET}
"""


def reverse_pipeline(delete_missing: bool = False) -> str:
    return f"""
name: shop_sync
steps:
  - type: reverse_sync
    name: push_stats
    model: customer_stats
    target: crm
    target_table: customer_stats
    key: customer_id
    mapping: {{order_count: orders, total_amount: total}}
    delete_missing: {str(delete_missing).lower()}
    max_change_share: 1
"""


RESULT_ROWS: tuple[Row, ...] = (
    {"customer_id": 1, "order_count": 3, "total_amount": VALUE_SENTINEL},
    {"customer_id": 2, "order_count": 9, "total_amount": "b"},
    {"customer_id": 3, "order_count": 2, "total_amount": "c"},
)

TARGET_ROWS: tuple[Row, ...] = (
    {"customer_id": 1, "orders": 3, "total": VALUE_SENTINEL},
    {"customer_id": 2, "orders": 0, "total": "b"},
    {"customer_id": 4, "orders": 1, "total": VALUE_SENTINEL},
    {"customer_id": 5, "orders": 1, "total": "e"},
)


@dataclass
class FakeReverseSync:
    result_rows: tuple[Row, ...] = RESULT_ROWS
    target_rows: tuple[Row, ...] = TARGET_ROWS
    null_keys: int = 0
    targets: list[ResolvedConnection] = field(default_factory=list)
    applied: list[Diff] = field(default_factory=list)

    def read(
        self, step: ReverseSyncStep, warehouse: ResolvedWarehouse, target: ResolvedConnection
    ) -> ReverseSyncRead:
        self.targets.append(target)
        return ReverseSyncRead(
            result_rows=self.result_rows,
            target_rows=self.target_rows,
            target_table_exists=True,
            missing_target_columns=(),
            duplicate_keys=0,
            null_keys=self.null_keys,
        )

    def apply(self, step: ReverseSyncStep, target: ResolvedConnection, diff: Diff) -> None:
        self.applied.append(diff)


@pytest.fixture
def reverse_sync(project, monkeypatch):
    (project / "adops.yaml").write_text(REVERSE_SETTINGS)
    (project / "pipelines" / "shop_sync.yaml").write_text(reverse_pipeline())
    monkeypatch.setenv("ADOPS_TEST_CRM_PASSWORD", TARGET_SENTINEL)
    fake = FakeReverseSync()
    monkeypatch.setattr(run_command, "build_reverse_sync", lambda *_: fake)
    return fake


def reverse_lines(result) -> list[str]:
    assert result.exit_code == 0, result.output
    for leaked in (VALUE_SENTINEL, TARGET_SENTINEL, SENTINEL, "Diff(", "RowUpdate("):
        assert leaked not in result.output
    return result.output.splitlines()


@pytest.mark.usefixtures("sync", "orchestrator")
def test_dev_prints_a_preview_with_kept_rows_and_writes_nothing(project, reverse_sync):
    lines = reverse_lines(invoke(project))

    assert lines[0] == "step push_stats: passed"
    preview = lines.index(
        "  Preview: would insert 1, would update 1, kept 2 (absent from dbt result)"
    )
    assert lines[preview + 1 :] == [
        "  sample insert keys: 3",
        "  sample update keys: 2 (orders)",
        "  sample kept keys: 4, 5",
        "Pipeline shop_sync passed in Environment dev.",
    ]
    assert not any("wrote" in line or "would delete" in line for line in lines)
    assert reverse_sync.applied == []
    assert reverse_sync.targets[0].password == TARGET_SENTINEL


@pytest.mark.usefixtures("sync", "orchestrator")
def test_dev_preview_names_deletes_when_the_step_deletes_missing_rows(project, reverse_sync):
    (project / "pipelines" / "shop_sync.yaml").write_text(reverse_pipeline(delete_missing=True))

    lines = reverse_lines(invoke(project))

    assert "  Preview: would insert 1, would update 1, would delete 2" in lines
    assert "  sample delete keys: 4, 5" in lines
    assert not any("wrote" in line or "kept" in line for line in lines)
    assert reverse_sync.applied == []


@pytest.mark.usefixtures("sync", "orchestrator")
@pytest.mark.parametrize(
    ("delete_missing", "summary"),
    [
        (True, "  wrote: inserted 1, updated 1, deleted 2"),
        (False, "  wrote: inserted 1, updated 1, kept 2 (absent from dbt result)"),
    ],
)
def test_stage_prints_the_write_summary_and_no_preview(
    project, reverse_sync, delete_missing, summary
):
    (project / "pipelines" / "shop_sync.yaml").write_text(reverse_pipeline(delete_missing))

    lines = reverse_lines(invoke(project, "--env", "stage"))

    assert summary in lines
    assert not any("Preview" in line or "would" in line for line in lines)
    assert len(reverse_sync.applied) == 1
    assert lines[-1] == "Pipeline shop_sync passed in Environment stage."


@pytest.mark.usefixtures("sync", "orchestrator")
def test_stage_run_stopped_by_a_check_prints_neither_wrote_nor_preview(project, reverse_sync):
    reverse_sync.null_keys = 1

    result = invoke(project, "--env", "stage")

    assert_clean_failure(result)
    assert VALUE_SENTINEL not in result.output
    assert not any(word in result.output for word in ("wrote", "Preview", "sample"))
    assert reverse_sync.applied == []


@pytest.mark.usefixtures("sync", "orchestrator")
def test_preview_sample_shows_at_most_five_keys_per_kind(project, reverse_sync):
    reverse_sync.result_rows = tuple(
        {"customer_id": key, "order_count": key, "total_amount": VALUE_SENTINEL}
        for key in range(10, 17)
    )
    reverse_sync.target_rows = ()

    lines = reverse_lines(invoke(project))

    assert "  Preview: would insert 7, would update 0, would delete 0" in lines
    assert "  sample insert keys: 10, 11, 12, 13, 14" in lines
    assert not any(line.startswith(("  sample update", "  sample kept")) for line in lines)


@pytest.mark.usefixtures("sync", "orchestrator")
def test_update_sample_lists_every_changed_column_name_without_values(project, reverse_sync):
    reverse_sync.result_rows = (
        {"customer_id": 1, "order_count": 4, "total_amount": "changed-total"},
        {"customer_id": 2, "order_count": 0, "total_amount": "b"},
    )
    reverse_sync.target_rows = (
        {"customer_id": 1, "orders": 3, "total": VALUE_SENTINEL},
        {"customer_id": 2, "orders": 0, "total": "c"},
    )

    lines = reverse_lines(invoke(project))

    assert "  sample update keys: 1 (orders, total); 2 (total)" in lines
    assert "changed-total" not in "\n".join(lines)


STAGE_SECRET = "S3cr3t-xyz-stage-warehouse"

BRANCH_SETTINGS = f"""
environments:
  dev:
    warehouse: {{type: duckdb, path: dev.duckdb}}
    sources:
      shop: {{type: postgres, host: localhost, port: 5432, database: s, user: s,
             password_env: ADOPS_TEST_SHOP_PASSWORD}}{CRM_TARGET}
  stage:
    warehouse: {{type: postgres, host: stage-warehouse, port: 5434, database: w, user: w,
                password_env: ADOPS_TEST_STAGE_PASSWORD}}
    sources:
      shop: {{type: postgres, host: localhost, port: 5432, database: s, user: s,
             password_env: ADOPS_TEST_SHOP_PASSWORD}}{CRM_TARGET}
"""

REVERSE_STEP = """
  - type: reverse_sync
    name: push_stats
    model: customer_stats
    target: crm
    target_table: customer_stats
    key: customer_id
    mapping: {order_count: orders, total_amount: total}
    max_change_share: 1
"""

BRANCH_PIPELINE = PIPELINE + TRANSFORM_STEP + REVERSE_STEP

SOURCES_YML = """
sources:
  - name: shop
    schema: "{{ var('adops_raw_schema_shop', 'raw_shop') }}"
"""


@dataclass
class BranchBuilds:
    sync: list[tuple[str, str, SchemaLayout]] = field(default_factory=list)
    store: list[tuple[str, str, SchemaLayout]] = field(default_factory=list)
    transform: list[tuple[str, str, Mapping[str, str] | None]] = field(default_factory=list)
    reverse_sync: list[tuple[str, str, str]] = field(default_factory=list)
    transform_waits: list[dict[str, object]] = field(default_factory=list)
    transforms: list[FakeTransform] = field(default_factory=list)
    reverse_syncs: list[FakeReverseSync] = field(default_factory=list)


def stage_fingerprints(project: Path, pipeline_text: str) -> dict[str, str]:
    steps = load_pipeline(pipeline_text).steps
    return dict(current_fingerprints(steps, ProjectTree(project)))


@pytest.fixture
def branch_project(project, sync, orchestrator, snapshot_store, fingerprint_store, monkeypatch):
    (project / "adops.yaml").write_text(BRANCH_SETTINGS)
    (project / "pipelines" / "shop_sync.yaml").write_text(BRANCH_PIPELINE)
    (project / "dbt" / "models").mkdir(parents=True)
    (project / "dbt" / "models" / "sources.yml").write_text(SOURCES_YML)
    (project / "dbt" / "models" / "customer_stats.sql").write_text("select 1 as customer_id\n")
    monkeypatch.setenv("ADOPS_TEST_STAGE_PASSWORD", STAGE_SECRET)
    monkeypatch.setenv("ADOPS_TEST_CRM_PASSWORD", TARGET_SENTINEL)
    builds = BranchBuilds()

    def build_sync(
        project_dir: Path,
        pipeline: str,
        environment: str,
        kind: str,
        *,
        layout: SchemaLayout = DEFAULT_LAYOUT,
    ) -> FakeSync:
        builds.sync.append((environment, kind, layout))
        return sync

    def build_store(
        project_dir: Path,
        environment: str,
        kind: str,
        *,
        layout: SchemaLayout = DEFAULT_LAYOUT,
    ) -> InMemorySnapshotStore:
        builds.store.append((environment, kind, layout))
        return snapshot_store

    def build_transform(
        project_dir: Path,
        kind: str,
        *,
        target_schema: str = "analytics",
        raw_schemas: Mapping[str, str] | None = None,
        **wait: object,
    ) -> FakeTransform:
        builds.transform.append((kind, target_schema, raw_schemas))
        builds.transform_waits.append(wait)
        builds.transforms.append(FakeTransform())
        return builds.transforms[-1]

    def build_reverse_sync(
        project_dir: Path, environment: str, kind: str, *, analytics_schema: str = "analytics"
    ) -> FakeReverseSync:
        builds.reverse_sync.append((environment, kind, analytics_schema))
        builds.reverse_syncs.append(FakeReverseSync())
        return builds.reverse_syncs[-1]

    monkeypatch.setattr(run_command, "build_sync", build_sync)
    monkeypatch.setattr(run_command, "build_snapshot_store", build_store)
    monkeypatch.setattr(run_command, "build_transform", build_transform)
    monkeypatch.setattr(run_command, "build_reverse_sync", build_reverse_sync)
    return builds


def assert_no_secret(result):
    for leaked in (STAGE_SECRET, SENTINEL, TARGET_SENTINEL, "Traceback"):
        assert leaked not in result.output


def stage_ran(project: Path, store: InMemoryFingerprintStore, pipeline_text: str) -> None:
    store.saved["shop_sync"] = stage_fingerprints(project, pipeline_text)


def test_branch_with_a_changed_transform_rebuilds_from_it_reading_stage_raw(
    project, branch_project, fingerprint_store
):
    stage_ran(project, fingerprint_store, BRANCH_PIPELINE)
    stage_saved = dict(fingerprint_store.saved["shop_sync"])
    (project / "dbt" / "models" / "customer_stats.sql").write_text("select 2 as customer_id\n")

    result = invoke(project, "--branch", "feat")

    assert result.exit_code == 0, result.output
    assert_no_secret(result)
    branch = SchemaLayout.for_branch("br_feat")
    assert branch_project.sync == [("br_feat", "postgres", branch)]
    assert branch_project.store == [("br_feat", "postgres", branch)]
    assert branch_project.transform == [("postgres", "br_feat__analytics", {"shop": "raw_shop"})]
    assert branch_project.reverse_sync == [("br_feat", "postgres", "br_feat__analytics")]
    [(store_env, store_kind, store_warehouse)] = fingerprint_store.built_for
    assert (store_env, store_kind) == ("stage", "postgres")
    assert isinstance(store_warehouse, ResolvedConnection)
    assert (store_warehouse.host, store_warehouse.port) == ("stage-warehouse", 5434)
    [transform] = branch_project.transforms
    [warehouse] = transform.warehouses
    assert isinstance(warehouse, ResolvedConnection)
    assert (warehouse.host, warehouse.port) == ("stage-warehouse", 5434)
    assert branch_project.reverse_syncs[0].applied == []
    lines = result.output.splitlines()
    assert lines[0] == "step sync_shop: deferred to stage"
    assert lines[1] == "step transform_shop: passed"
    assert "  Preview: would insert 1, would update 1, kept 2 (absent from dbt result)" in lines
    assert lines[-1] == "Pipeline shop_sync passed in Environment br_feat."
    assert "uses stage" not in result.output
    assert fingerprint_store.saved["shop_sync"] == stage_saved


def test_branch_with_a_changed_sync_reads_its_own_raw_schema_downstream(
    project, branch_project, fingerprint_store
):
    edited = BRANCH_PIPELINE.replace("mode: full_refresh", "mode: incremental\n        cursor: x")
    stage_ran(project, fingerprint_store, edited)

    result = invoke(project, "--branch", "feat")

    assert result.exit_code == 0, result.output
    assert_no_secret(result)
    assert branch_project.sync == [("br_feat", "postgres", SchemaLayout.for_branch("br_feat"))]
    assert branch_project.transform == [
        ("postgres", "br_feat__analytics", {"shop": "br_feat__raw_shop"})
    ]
    assert branch_project.reverse_sync == [("br_feat", "postgres", "br_feat__analytics")]
    assert result.output.splitlines()[0] == (
        "step sync_shop: passed — customers 20 rows, orders 2 rows"
    )
    assert "deferred to stage" not in result.output


def test_branch_with_only_the_reverse_sync_changed_reads_stage_analytics(
    project, branch_project, fingerprint_store
):
    edited = BRANCH_PIPELINE.replace("max_change_share: 1", "max_change_share: 0.5")
    stage_ran(project, fingerprint_store, edited)

    result = invoke(project, "--branch", "feat")

    assert result.exit_code == 0, result.output
    assert branch_project.transform == []
    assert branch_project.reverse_sync == [("br_feat", "postgres", "analytics")]


def test_branch_matching_stage_defers_every_step_and_exits_zero(
    project, branch_project, fingerprint_store, orchestrator
):
    stage_ran(project, fingerprint_store, BRANCH_PIPELINE)

    result = invoke(project, "--branch", "feature/Feat")

    assert result.exit_code == 0, result.output
    assert_no_secret(result)
    assert result.output.splitlines() == [
        "step sync_shop: deferred to stage",
        "step transform_shop: deferred to stage",
        "step push_stats: deferred to stage",
        "Nothing changed since stage's last run; br_feature_feat uses stage.",
        "Pipeline shop_sync passed in Environment br_feature_feat.",
    ]
    assert orchestrator.environ == []
    assert branch_project.transform == [] and branch_project.reverse_sync == []


def test_branch_before_any_stage_run_rebuilds_every_step(
    project, branch_project, fingerprint_store
):
    result = invoke(project, "--branch", "feat")

    assert result.exit_code == 0, result.output
    assert_no_secret(result)
    lines = result.output.splitlines()
    assert [line for line in lines if line.startswith("step ")] == [
        "step sync_shop: passed — customers 20 rows, orders 2 rows",
        "step transform_shop: passed",
        "step push_stats: passed",
    ]
    assert lines[-1] == "Pipeline shop_sync passed in Environment br_feat."
    assert "deferred to stage" not in result.output
    assert branch_project.sync == [("br_feat", "postgres", SchemaLayout.for_branch("br_feat"))]
    assert fingerprint_store.saved == {}
    assert the_run_log(project, "br_feat") == result.output


@pytest.mark.usefixtures("sync", "orchestrator")
def test_branch_without_a_stage_environment_says_so(project):
    result = invoke(project, "--branch", "feat")

    assert_clean_failure(result)
    assert result.output.strip() == (
        "environments.stage: a Branch run needs a stage Environment in adops.yaml, and none is set"
    )


def test_branch_name_without_letters_or_digits_is_rejected(project, branch_project):
    result = invoke(project, "--branch", "///")

    assert_clean_failure(result)
    assert "--branch: the branch name has no letters or digits" in result.output


def test_branch_names_the_missing_stage_warehouse_secret(project, branch_project, monkeypatch):
    monkeypatch.delenv("ADOPS_TEST_STAGE_PASSWORD")

    result = invoke(project, "--branch", "feat")

    assert_clean_failure(result)
    assert "ADOPS_TEST_STAGE_PASSWORD" in result.output


def test_branch_unexpected_error_prints_only_its_type(
    project, branch_project, fingerprint_store, monkeypatch
):
    stage_ran(project, fingerprint_store, BRANCH_PIPELINE)
    (project / "dbt" / "models" / "customer_stats.sql").write_text("select 2 as customer_id\n")

    def explode(*args: object, **kwargs: object) -> FakeTransform:
        raise RuntimeError(f"cannot reach postgres://w:{STAGE_SECRET}@stage-warehouse")

    monkeypatch.setattr(run_command, "build_transform", explode)

    result = invoke(project, "--branch", "feat")

    assert_clean_failure(result)
    assert_no_secret(result)
    assert result.output.strip() == "unexpected RuntimeError while running shop_sync"


@pytest.mark.parametrize("env", ["stage", "dev"])
def test_branch_cannot_be_combined_with_env(project, branch_project, env):
    result = invoke(project, "--env", env, "--branch", "feat")

    assert result.exit_code == 2
    assert "--branch" in result.output and "--env" in result.output
    assert_no_secret(result)
    assert branch_project.sync == []


def test_stage_run_saves_fingerprints_in_step_order(project, branch_project, fingerprint_store):
    result = invoke(project, "--env", "stage")

    assert result.exit_code == 0, result.output
    [(environment, kind, warehouse)] = fingerprint_store.built_for
    assert (environment, kind) == ("stage", "postgres")
    assert isinstance(warehouse, ResolvedConnection) and warehouse.host == "stage-warehouse"
    assert list(fingerprint_store.saved["shop_sync"].items()) == list(
        stage_fingerprints(project, BRANCH_PIPELINE).items()
    )
    assert branch_project.sync == [("stage", "postgres", SchemaLayout.default())]


def test_dev_run_builds_a_fingerprint_store_but_saves_nothing(
    project, branch_project, fingerprint_store
):
    result = invoke(project)

    assert result.exit_code == 0, result.output
    assert [(env, kind) for env, kind, _ in fingerprint_store.built_for] == [("dev", "duckdb")]
    assert fingerprint_store.saved == {}


@pytest.mark.usefixtures("sync", "orchestrator", "snapshot_store")
def test_run_passes_fingerprinting_for_the_project_to_the_pipeline(
    project, fingerprint_store, monkeypatch
):
    received: list[object] = []

    def capture(*args: object, **kwargs: object) -> RunResult:
        received.append(args[10])
        return RunResult("shop_sync", "dev", ())

    monkeypatch.setattr(run_command, "run_pipeline", capture)

    assert invoke(project).exit_code == 0
    [fingerprinting] = received
    assert isinstance(fingerprinting, StepFingerprinting)
    assert fingerprinting.store is fingerprint_store
    assert fingerprinting.files == ProjectTree(project.resolve())


def test_real_adapters_take_branch_schemas(tmp_path, monkeypatch):
    monkeypatch.undo()
    layout = SchemaLayout.for_branch("br_feat")
    warehouse = ResolvedDuckDb("w.duckdb")

    sync = run_command.build_sync(tmp_path, "shop_sync", "br_feat", "duckdb", layout=layout)
    store = REAL_BUILD_SNAPSHOT_STORE(tmp_path, "br_feat", "duckdb", layout=layout)
    transform = run_command.build_transform(
        tmp_path, "duckdb", target_schema=layout.analytics, raw_schemas={"shop": "raw_shop"}
    )
    reverse_sync = run_command.build_reverse_sync(
        tmp_path, "br_feat", "duckdb", analytics_schema=layout.analytics
    )
    fingerprints = REAL_BUILD_FINGERPRINT_STORE(tmp_path, "stage", "duckdb", warehouse)

    assert vars(sync)["_pipelines_dir"] == tmp_path / ".adops" / "dlt" / "br_feat"
    assert vars(sync)["_layout"] == layout
    assert vars(store)["_layout"] == layout
    assert isinstance(transform, DbtTransform)
    assert (transform.target_schema, transform.raw_schemas) == (
        "br_feat__analytics",
        {"shop": "raw_shop"},
    )
    assert vars(reverse_sync)["_analytics_schema"] == "br_feat__analytics"
    assert isinstance(fingerprints, WarehouseFingerprintStore)
    assert vars(fingerprints)["_warehouse"] == warehouse
    assert vars(fingerprints)["_environment"] == "stage"
    assert run_command.build_project_files(tmp_path) == ProjectTree(tmp_path)


def test_step_reverse_syncs_apply_with_the_steps_own_engine():
    engine = FakeReverseSync()
    step = load_pipeline(BRANCH_PIPELINE).steps[2]
    assert isinstance(step, ReverseSyncStep)
    diff = Diff("customer_id", inserts=(), updates=(), deletes=(), kept=(), delete_missing=False)
    target = ResolvedConnection("crm.internal", 5440, "crm", "crm_writer", "unused")

    run_command.StepReverseSyncs({"push_stats": engine}).apply(step, target, diff)

    assert engine.applied == [diff]


ALL_PIPELINES = ("c_pipe", "a_pipe", "b_pipe")


@pytest.fixture
def segment_calls() -> list[tuple[str, Segment]]:
    return []


@pytest.fixture
def run_project_calls(project, monkeypatch, segment_calls):
    for name in ALL_PIPELINES:
        (project / "pipelines" / f"{name}.yaml").write_text(PIPELINE)
    (project / "pipelines" / "shop_sync.yaml").unlink()
    (project / "pipelines" / "README.md").write_text("not a Pipeline")
    (project / "pipelines" / "old.yml").write_text(PIPELINE)
    calls: list[tuple[Path, str, str, str | None]] = []
    failing: set[object] = set()

    def fake_run_project(
        project_dir: Path,
        pipeline: str,
        environment: str,
        branch: str | None = None,
        *,
        changed: bool = False,
        rewind: object = None,
        segment: Segment = Segment.WHOLE,
    ) -> RunResult:
        calls.append((project_dir, pipeline, environment, branch))
        segment_calls.append((pipeline, segment))
        failed = pipeline in failing or (pipeline, segment) in failing
        status = StepStatus.FAILED if failed else StepStatus.PASSED
        return RunResult(pipeline, branch or environment, (StepReport("sync_shop", status),))

    monkeypatch.setattr(run_command, "run_project", fake_run_project)
    return calls, failing


WIDE = {"COLUMNS": "200"}


def invoke_all(project, *args):
    return runner.invoke(cli.app, ["run", "--all", "--project", str(project), *args], env=WIDE)


CRM_SYNC = """
name: NAME
steps:
  - name: sync_crm
    source: crm
    tables:
      - {name: contacts, mode: full_refresh, primary_key: id}
"""

CRM_SOURCES_YML = """
sources:
  - name: crm
    schema: "{{ var('adops_raw_schema_crm', 'raw_crm') }}"
    tables:
      - name: contacts
"""

SHOP_SOURCES_YML = """
sources:
  - name: raw_shop
    schema: "{{ var('adops_raw_schema_shop', 'raw_shop') }}"
    tables:
      - name: customers
      - name: orders
      - name: events
"""

EVENTS_SYNC = """
name: events_sync
steps:
  - name: sync_events
    source: shop
    tables:
      - {name: events, mode: full_refresh, primary_key: id}
  - name: transform_events
    type: transform
    project: dbt
"""

SHOP_SYNC = PIPELINE + TRANSFORM_STEP


def write_dbt_sources(project: Path, text: str, dbt_project: str = "dbt") -> None:
    (project / dbt_project / "models").mkdir(parents=True, exist_ok=True)
    (project / dbt_project / "models" / "sources.yml").write_text(text)


def write_soak_pipelines(project: Path) -> None:
    """events_sync and shop_sync share one dbt project that reads both their tables."""
    for name in ALL_PIPELINES:
        (project / "pipelines" / f"{name}.yaml").unlink(missing_ok=True)
    (project / "pipelines" / "events_sync.yaml").write_text(EVENTS_SYNC)
    (project / "pipelines" / "shop_sync.yaml").write_text(SHOP_SYNC)
    write_dbt_sources(project, SHOP_SOURCES_YML)


def test_run_all_runs_each_pipeline_after_the_ones_it_reads_with_name_order_breaking_ties(
    project, run_project_calls, segment_calls
):
    calls, _ = run_project_calls
    (project / "pipelines" / "a_pipe.yaml").write_text(
        PIPELINE.replace("shop_sync", "a_pipe") + TRANSFORM_STEP
    )
    (project / "pipelines" / "c_pipe.yaml").write_text(CRM_SYNC.replace("NAME", "c_pipe"))
    write_dbt_sources(project, CRM_SOURCES_YML)

    result = invoke_all(project)

    assert result.exit_code == 0, result.output
    assert [pipeline for _, pipeline, _, _ in calls] == ["b_pipe", "c_pipe", "a_pipe"]
    assert {segment for _, segment in segment_calls} == {Segment.WHOLE}
    for name in ("a_pipe", "b_pipe", "c_pipe"):
        assert f"Pipeline {name} passed in Environment dev." in result.output


def test_run_all_with_no_dependencies_keeps_name_order(project, run_project_calls):
    calls, _ = run_project_calls

    result = invoke_all(project)

    assert result.exit_code == 0, result.output
    assert [pipeline for _, pipeline, _, _ in calls] == ["a_pipe", "b_pipe", "c_pipe"]


def test_a_dependency_cycle_loads_every_member_before_any_member_builds(
    project, run_project_calls, segment_calls
):
    write_soak_pipelines(project)
    (project / "pipelines" / "z_crm.yaml").write_text(CRM_SYNC.replace("NAME", "z_crm"))

    result = invoke_all(project)

    assert result.exit_code == 0, result.output
    assert segment_calls == [
        ("events_sync", Segment.LOADS),
        ("shop_sync", Segment.LOADS),
        ("events_sync", Segment.BUILDS),
        ("shop_sync", Segment.BUILDS),
        ("z_crm", Segment.WHOLE),
    ]


def test_a_cycle_member_that_starts_with_its_transform_has_no_loads_part(
    project, run_project_calls, segment_calls
):
    write_soak_pipelines(project)
    transform_first = EVENTS_SYNC.replace(
        "steps:\n", "steps:" + TRANSFORM_STEP.replace("transform_shop", "build_first")
    ).replace("  - name: transform_events\n    type: transform\n    project: dbt\n", "")
    (project / "pipelines" / "events_sync.yaml").write_text(transform_first)

    result = invoke_all(project)

    assert result.exit_code == 0, result.output
    assert segment_calls == [
        ("shop_sync", Segment.LOADS),
        ("events_sync", Segment.BUILDS),
        ("shop_sync", Segment.BUILDS),
    ]


def test_run_all_reads_a_shared_dbt_project_once(project, run_project_calls, monkeypatch):
    write_soak_pipelines(project)
    reads: list[str] = []

    @dataclass
    class CountingTree:
        tree: ProjectTree

        def read_tree(self, relative_dir: str) -> Mapping[str, bytes]:
            reads.append(relative_dir)
            return self.tree.read_tree(relative_dir)

    monkeypatch.setattr(
        run_command, "build_project_files", lambda root: CountingTree(ProjectTree(root))
    )

    assert invoke_all(project).exit_code == 0
    assert reads == ["dbt"]


def test_a_failed_loads_part_stops_before_any_builds_part(
    project, run_project_calls, segment_calls
):
    _, failing = run_project_calls
    write_soak_pipelines(project)
    failing.add(("events_sync", Segment.LOADS))

    result = invoke_all(project)

    assert result.exit_code == 1
    assert segment_calls == [("events_sync", Segment.LOADS)]
    assert "Pipeline events_sync failed in Environment dev." in result.output


def test_run_all_refuses_an_invalid_pipeline_before_running_any(project, run_project_calls):
    calls, _ = run_project_calls
    (project / "pipelines" / "b_pipe.yaml").write_text("name: b_pipe\nsteps: []\n")

    result = invoke_all(project)

    assert result.exit_code == 1
    assert result.output.startswith("pipelines/b_pipe.yaml: steps: List should have at least 1")
    assert calls == []


def test_a_single_pipeline_run_is_one_whole_run(project, run_project_calls, segment_calls):
    write_soak_pipelines(project)

    result = runner.invoke(cli.app, ["run", "events_sync", "--project", str(project)])

    assert result.exit_code == 0, result.output
    assert segment_calls == [("events_sync", Segment.WHOLE)]


def test_run_all_stops_at_the_first_failed_pipeline(project, run_project_calls):
    calls, failing = run_project_calls
    failing.add("b_pipe")

    result = invoke_all(project)

    assert result.exit_code == 1
    assert [pipeline for _, pipeline, _, _ in calls] == ["a_pipe", "b_pipe"]
    passed = result.output.index("Pipeline a_pipe passed in Environment dev.")
    assert passed < result.output.index("Pipeline b_pipe failed in Environment dev.")
    assert "c_pipe" not in result.output


def test_run_all_stops_at_a_pipeline_that_raises(project, run_project_calls, monkeypatch):
    calls, _ = run_project_calls
    fake = run_command.run_project

    def raise_on_b(
        project_dir: Path, pipeline: str, environment: str, branch=None, *, changed=False, **_
    ) -> RunResult:
        if pipeline == "b_pipe":
            calls.append((project_dir, pipeline, environment, branch))
            raise ProjectFileError("pipelines/b_pipe.yaml: file not found")
        return fake(project_dir, pipeline, environment, branch)

    monkeypatch.setattr(run_command, "run_project", raise_on_b)

    result = invoke_all(project)

    assert_clean_failure(result)
    assert "pipelines/b_pipe.yaml: file not found" in result.output
    assert [pipeline for _, pipeline, _, _ in calls] == ["a_pipe", "b_pipe"]


def test_run_all_passes_env_to_every_pipeline(project, run_project_calls):
    calls, _ = run_project_calls

    result = invoke_all(project, "--env", "stage")

    assert result.exit_code == 0, result.output
    assert [(env, branch) for _, _, env, branch in calls] == [("stage", None)] * 3


def test_run_all_passes_branch_to_every_pipeline(project, run_project_calls):
    calls, _ = run_project_calls

    result = invoke_all(project, "--branch", "feat-x")

    assert result.exit_code == 0, result.output
    assert [(env, branch) for _, _, env, branch in calls] == [("dev", "feat-x")] * 3
    assert {project_dir for project_dir, _, _, _ in calls} == {project.resolve()}


def test_run_all_uses_the_single_pipeline_default_environment(project, run_project_calls):
    calls, _ = run_project_calls

    assert invoke_all(project).exit_code == 0
    assert runner.invoke(cli.app, ["run", "a_pipe", "--project", str(project)]).exit_code == 0

    defaults = {(env, branch) for _, _, env, branch in calls}
    assert defaults == {("dev", None)}
    assert len(calls) == 4


def test_run_all_with_a_pipeline_name_is_rejected(project, run_project_calls):
    calls, _ = run_project_calls

    result = runner.invoke(cli.app, ["run", "a_pipe", "--all", "--project", str(project)], env=WIDE)

    assert result.exit_code != 0
    assert "--all" in result.output
    assert "cannot be combined with a Pipeline name" in result.output
    assert calls == []


def test_run_without_a_pipeline_or_all_is_rejected(project, run_project_calls):
    calls, _ = run_project_calls

    result = runner.invoke(cli.app, ["run", "--project", str(project)], env=WIDE)

    assert result.exit_code != 0
    assert "give a Pipeline name, or --all to run every Pipeline" in result.output
    assert "Traceback" not in result.output
    assert calls == []


def test_run_all_with_env_and_branch_keeps_the_conflict_error(project, run_project_calls):
    calls, _ = run_project_calls

    result = invoke_all(project, "--env", "stage", "--branch", "x")

    assert result.exit_code != 0
    assert "cannot be combined with --env" in result.output
    assert calls == []


@pytest.mark.parametrize("folder", ["empty", "missing"])
def test_run_all_without_pipelines_fails_plainly(project, run_project_calls, folder):
    calls, _ = run_project_calls
    for path in (project / "pipelines").iterdir():
        path.unlink()
    if folder == "missing":
        (project / "pipelines").rmdir()

    result = invoke_all(project)

    assert_clean_failure(result)
    assert "No Pipelines in pipelines/" in result.output
    assert calls == []


def test_pipeline_files_are_the_yaml_files_in_name_order(tmp_path):
    (tmp_path / "pipelines").mkdir()
    for name in ("b.yaml", "a_b.yaml", "a.yaml", "c.yml", "notes.md"):
        (tmp_path / "pipelines" / name).write_text("")

    files = run_command.pipeline_files(tmp_path)

    assert [path.name for path in files] == ["a.yaml", "a_b.yaml", "b.yaml"]


STAGE_WAREHOUSE = ResolvedConnection(
    host="stage-warehouse", port=5434, database="w", user="w", password=STAGE_SECRET
)


@dataclass
class MarkingOrchestrator:
    """Marks where the Warehouse work happens relative to the fake lock's entry and exit."""

    locks: object
    error: Exception | None = None

    def execute(self, plan: RunPlan, sync: Sync) -> RunResult:
        self.locks.mark("work")
        if self.error is not None:
            raise self.error
        return InOrderOrchestrator().execute(plan, sync)


@pytest.fixture
def marking(lock, monkeypatch):
    fake = MarkingOrchestrator(lock)
    monkeypatch.setattr(run_command, "build_orchestrator", lambda _: fake)
    return fake


@pytest.fixture
def stage_project(project, monkeypatch):
    (project / "adops.yaml").write_text(BRANCH_SETTINGS)
    monkeypatch.setenv("ADOPS_TEST_STAGE_PASSWORD", STAGE_SECRET)
    return project


@pytest.mark.usefixtures("sync")
def test_a_run_holds_the_lock_on_its_environments_warehouse_around_the_work(
    stage_project, lock, marking
):
    result = invoke(stage_project, "--env", "stage")

    assert result.exit_code == 0, result.output
    assert lock.events == [("enter", "stage"), ("work",), ("exit", "stage")]
    assert lock.warehouses == [STAGE_WAREHOUSE]
    assert lock.pipelines == ["shop_sync"]


@pytest.mark.usefixtures("sync", "orchestrator")
def test_the_lock_is_keyed_by_the_pipelines_yaml_name_not_its_file_name(project, lock):
    (project / "pipelines" / "shop_sync.yaml").rename(project / "pipelines" / "a.yaml")

    result = runner.invoke(cli.app, ["run", "a", "--project", str(project)])

    assert result.exit_code == 0, result.output
    assert lock.pipelines == ["shop_sync"]


@pytest.mark.usefixtures("sync", "orchestrator", "transform")
def test_run_all_takes_one_lock_per_pipeline_under_its_own_name(project, lock):
    write_soak_pipelines(project)
    for name in ALL_PIPELINES:
        pipeline = PIPELINE.replace("name: shop_sync", f"name: {name}")
        (project / "pipelines" / f"{name}.yaml").write_text(pipeline)
    (project / "pipelines" / "shop_sync.yaml").write_text(SHOP_SYNC)
    # FakeSync knows only customers and orders; the cycle needs only two distinct Pipelines.
    (project / "pipelines" / "events_sync.yaml").write_text(
        SHOP_SYNC.replace("name: shop_sync", "name: events_sync")
    )

    result = invoke_all(project)

    assert result.exit_code == 0, result.output
    cycle = ["events_sync", "shop_sync"]
    assert lock.pipelines == [*sorted(ALL_PIPELINES), *cycle, *cycle]
    assert [lock.pipelines.count(name) for name in ALL_PIPELINES] == [1, 1, 1]
    assert [lock.pipelines.count(name) for name in cycle] == [2, 2]


@pytest.mark.usefixtures("sync")
def test_a_failing_run_still_releases_the_lock(stage_project, lock, marking):
    marking.error = RuntimeError(STAGE_SECRET)

    result = invoke(stage_project, "--env", "stage")

    assert_clean_failure(result)
    assert lock.events == [("enter", "stage"), ("work",), ("exit", "stage")]


def test_a_branch_run_locks_stages_warehouse(project, branch_project, fingerprint_store, lock):
    stage_ran(project, fingerprint_store, BRANCH_PIPELINE)
    (project / "dbt" / "models" / "customer_stats.sql").write_text("select 2 as customer_id\n")

    result = invoke(project, "--branch", "feat")

    assert result.exit_code == 0, result.output
    assert lock.events == [("enter", "stage"), ("exit", "stage")]
    assert lock.warehouses == [STAGE_WAREHOUSE]
    assert lock.pipelines == ["shop_sync"]


def test_a_failing_branch_run_still_releases_the_lock(
    project, branch_project, fingerprint_store, lock, monkeypatch
):
    stage_ran(project, fingerprint_store, BRANCH_PIPELINE)
    (project / "dbt" / "models" / "customer_stats.sql").write_text("select 2 as customer_id\n")

    def explode(*args: object, **kwargs: object) -> FakeTransform:
        lock.mark("work")
        raise RuntimeError(STAGE_SECRET)

    monkeypatch.setattr(run_command, "build_transform", explode)

    assert_clean_failure(invoke(project, "--branch", "feat"))
    assert lock.events == [("enter", "stage"), ("work",), ("exit", "stage")]


def test_a_branch_run_reads_stages_fingerprints_inside_the_lock(
    project, branch_project, fingerprint_store, lock, monkeypatch
):
    def load(pipeline: str) -> Mapping[str, str]:
        lock.mark("load fingerprints")
        return {}

    monkeypatch.setattr(fingerprint_store, "load", load)

    assert invoke(project, "--branch", "feat").exit_code == 0
    assert lock.events == [("enter", "stage"), ("load fingerprints",), ("exit", "stage")]


LOCKED_MESSAGE = "Another run is using the stage Warehouse; gave up after 30 minutes."


@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_lock_timeout_is_one_plain_line_and_exit_one(stage_project, lock):
    lock.error = WarehouseLocked("stage", 30 * 60)

    result = invoke(stage_project, "--env", "stage")

    assert_clean_failure(result)
    assert result.output == LOCKED_MESSAGE + "\n"
    for leaked in (STAGE_SECRET, "stage-warehouse", str(stage_project)):
        assert leaked not in result.output


def test_a_branch_lock_timeout_names_stage(project, branch_project, fingerprint_store, lock):
    stage_ran(project, fingerprint_store, BRANCH_PIPELINE)
    lock.error = WarehouseLocked("stage", 30 * 60)

    result = invoke(project, "--branch", "feat")

    assert_clean_failure(result)
    assert result.output == LOCKED_MESSAGE + "\n"


def test_warehouse_locked_is_a_run_error():
    assert WarehouseLocked in run_command.RUN_ERRORS


@pytest.mark.usefixtures("sync", "orchestrator")
def test_an_unreachable_warehouse_at_lock_time_fails_the_first_step_retryably(
    stage_project, lock, monkeypatch
):
    lock.error = WarehouseUnreachable()
    (stage_project / "pipelines" / "shop_sync.yaml").write_text(PIPELINE + TRANSFORM_STEP)

    result = run_command.run_project(stage_project, "shop_sync", "stage")

    assert [(step.name, step.status) for step in result.steps] == [
        ("sync_shop", StepStatus.FAILED),
        ("transform_shop", StepStatus.SKIPPED),
    ]
    assert result.steps[0].error == "Pipeline shop_sync, Step sync_shop: Warehouse is unreachable"
    assert result.retryable


def test_an_unreachable_stage_warehouse_fails_a_branch_run_retryably(project, branch_project, lock):
    lock.error = WarehouseUnreachable()

    result = run_command.run_project(project, "shop_sync", "dev", "feat")

    assert result.environment == "br_feat"
    assert result.steps[0].status is StepStatus.FAILED
    assert result.retryable


def test_the_real_warehouse_lock_is_built(tmp_path):
    held = REAL_BUILD_WAREHOUSE_LOCK(ResolvedDuckDb("stage.duckdb"), tmp_path, "stage")

    with held:
        assert (tmp_path / "stage.duckdb.lock").is_file()


@pytest.mark.parametrize("pipeline", [(), ("shop_sync",)])
def test_the_real_warehouse_lock_gets_the_pipeline(tmp_path, monkeypatch, pipeline):
    calls = []
    monkeypatch.setattr(
        run_command, "warehouse_lock", lambda *args, **kwargs: calls.append((args, kwargs))
    )
    warehouse = ResolvedDuckDb("stage.duckdb")

    REAL_BUILD_WAREHOUSE_LOCK(warehouse, tmp_path, "stage", 5, *pipeline)

    assert calls == [
        ((warehouse, tmp_path, "stage", 5), {"pipeline": pipeline[0] if pipeline else None})
    ]


def run_log_texts(project: Path, environment: str = "dev") -> list[str]:
    directory = project / ".adops" / "logs" / environment
    if not directory.exists():
        return []
    return [path.read_text(encoding="utf-8") for path in sorted(directory.iterdir())]


def the_run_log(project: Path, environment: str = "dev") -> str:
    texts = run_log_texts(project, environment)
    assert len(texts) == 1, texts
    return texts[0]


@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_successful_run_logs_exactly_what_the_cli_printed(project):
    result = invoke(project)

    assert result.exit_code == 0, result.output
    assert the_run_log(project) == result.output
    assert result.output.splitlines()[-1] == "Pipeline shop_sync passed in Environment dev."


@pytest.mark.usefixtures("orchestrator")
def test_a_failed_step_logs_exactly_what_the_cli_printed(project, sync):
    sync.sync_error = RuntimeError(f"connection refused for password {SENTINEL}")

    result = invoke(project)

    assert_clean_failure(result)
    log = the_run_log(project)
    assert log == result.output
    assert "Step sync_shop: RuntimeError: connection refused for password ***" in log
    assert log.endswith("Pipeline shop_sync failed in Environment dev.\n")


@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_preview_logs_exactly_what_the_cli_printed(project, reverse_sync):
    result = invoke(project)

    reverse_lines(result)
    log = the_run_log(project)
    assert log == result.output
    assert "  Preview: would insert 1, would update 1, kept 2 (absent from dbt result)\n" in log
    assert TARGET_SENTINEL not in log


@dataclass
class LeakingOrchestrator:
    def execute(self, plan: RunPlan, sync: Sync) -> RunResult:
        error = f"Step sync_shop: password {SENTINEL} rejected"
        failed = StepReport("sync_shop", StepStatus.FAILED, error=error)
        return RunResult(plan.pipeline, plan.environment, (failed,))


@pytest.mark.usefixtures("sync")
def test_a_run_log_masks_every_project_secret_value(project, monkeypatch):
    monkeypatch.setattr(run_command, "build_orchestrator", lambda _: LeakingOrchestrator())

    run_command.run_project(project, "shop_sync", "dev")

    log = the_run_log(project)
    assert SENTINEL not in log
    assert "  Step sync_shop: password *** rejected\n" in log


EARLY_FAILURES = {
    "missing secret": "not set or are empty: ADOPS_TEST_SHOP_PASSWORD",
    "invalid yaml": "(root): not valid YAML (line 2, column 1)",
    "unreachable warehouse": "Pipeline shop_sync, Step sync_shop: Warehouse is unreachable",
    "held lock": "Another run is using the dev Warehouse; gave up after 0 minutes.",
}


@pytest.mark.parametrize("failure", sorted(EARLY_FAILURES))
@pytest.mark.usefixtures("sync", "orchestrator")
def test_an_early_failure_writes_one_run_log_with_the_clean_message(
    project, lock, monkeypatch, failure
):
    if failure == "missing secret":
        monkeypatch.delenv("ADOPS_TEST_SHOP_PASSWORD")
    elif failure == "invalid yaml":
        (project / "adops.yaml").write_text("environments: [dev\n")
    elif failure == "unreachable warehouse":
        lock.error = WarehouseUnreachable()
    else:
        lock.error = WarehouseLocked("dev", 0)

    result = invoke(project)

    assert_clean_failure(result)
    log = the_run_log(project)
    assert log == result.output
    assert EARLY_FAILURES[failure] in log
    assert SENTINEL not in log


@pytest.mark.usefixtures("sync", "orchestrator")
def test_run_all_writes_one_run_log_per_pipeline(project):
    (project / "pipelines" / "shop_sync.yaml").unlink()
    for name in ALL_PIPELINES:
        pipeline = PIPELINE.replace("name: shop_sync", f"name: {name}")
        (project / "pipelines" / f"{name}.yaml").write_text(pipeline)

    result = invoke_all(project)

    assert result.exit_code == 0, result.output
    names = sorted(path.name for path in (project / ".adops" / "logs" / "dev").iterdir())
    assert [name.split("-", 1)[1] for name in names] == sorted(f"{n}.log" for n in ALL_PIPELINES)


def test_a_branch_run_logs_under_its_branch_environment(project, branch_project, fingerprint_store):
    stage_ran(project, fingerprint_store, BRANCH_PIPELINE)

    result = invoke(project, "--branch", "feat")

    assert result.exit_code == 0, result.output
    assert the_run_log(project, "br_feat") == result.output
    assert sorted(path.name for path in (project / ".adops" / "logs").iterdir()) == ["br_feat"]


def test_a_failed_branch_run_logs_under_its_branch_environment(project, branch_project):
    hard_coded = "sources:\n  - name: shop\n    schema: raw_shop\n"
    (project / "dbt" / "models" / "sources.yml").write_text(hard_coded)

    result = invoke(project, "--branch", "feat")

    assert_clean_failure(result)
    assert the_run_log(project, "br_feat") == result.output
    assert sorted(path.name for path in (project / ".adops" / "logs").iterdir()) == ["br_feat"]


@pytest.mark.parametrize(
    "arguments",
    [
        ["run", "../x"],
        ["run", "shop_sync", "--env", "../x"],
        ["run", "shop_sync", "--branch", "///"],
    ],
)
@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_run_with_an_unsafe_name_writes_no_run_log(project, arguments):
    result = runner.invoke(cli.app, [*arguments, "--project", str(project)])

    assert_clean_failure(result)
    assert not (project / ".adops").exists()


@pytest.mark.parametrize("option", ["--env", "--branch"])
@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_run_whose_environment_cannot_be_named_writes_no_run_log(project, option):
    (project / "adops.yaml").write_text("environments: [dev\n")

    result = invoke(project, option, "../x")

    assert_clean_failure(result)
    assert not (project / ".adops").exists()


def failing_writer(*args: object) -> None:
    return None


def raising_writer(*args: object) -> NoReturn:
    raise OSError("disk full")


@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_run_log_that_cannot_be_written_leaves_a_success_unchanged(project, monkeypatch):
    baseline = invoke(project)
    monkeypatch.setattr(run_command, "build_run_log_writer", lambda: failing_writer)

    result = invoke(project)

    assert result.exit_code == 0
    assert result.output == baseline.output


@pytest.mark.parametrize("writer", [failing_writer, raising_writer])
@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_run_log_problem_keeps_the_original_error(project, lock, monkeypatch, writer):
    lock.error = WarehouseLocked("dev", 0)
    baseline = invoke(project)
    monkeypatch.setattr(run_command, "build_run_log_writer", lambda: writer)

    result = invoke(project)
    with pytest.raises(WarehouseLocked) as raised:
        run_command.run_project(project, "shop_sync", "dev")

    assert raised.value is lock.error
    assert (result.exit_code, result.output) == (1, baseline.output)


@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_run_reports_the_name_of_the_run_log_it_wrote(project):
    written: list[str] = []

    run_command.run_project(project, "shop_sync", "dev", run_log_written=written.append)

    assert written == [path.name for path in (project / ".adops" / "logs" / "dev").iterdir()]


@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_failed_run_reports_the_name_of_its_run_log(project, lock):
    lock.error = WarehouseLocked("dev", 0)
    written: list[str] = []

    with pytest.raises(WarehouseLocked):
        run_command.run_project(project, "shop_sync", "dev", run_log_written=written.append)

    assert written == [path.name for path in (project / ".adops" / "logs" / "dev").iterdir()]


@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_failed_run_that_cannot_name_its_run_log_reports_none(project):
    written: list[str] = []

    with pytest.raises(run_command.ProjectFileError):
        run_command.run_project(project, "Shop", "dev", run_log_written=written.append)

    assert written == []


def test_write_run_log_returns_the_written_name(project):
    name = run_command._write_run_log(project, "dev", "shop_sync", ["ok"])

    assert name is not None
    assert (project / ".adops" / "logs" / "dev" / name).read_text() == "ok\n"


def test_write_run_log_returns_none_when_the_write_fails(project, monkeypatch):
    monkeypatch.setattr(run_command, "build_run_log_writer", lambda: failing_writer)

    assert run_command._write_run_log(project, "dev", "shop_sync", ["ok"]) is None


def test_write_run_log_returns_none_when_the_log_is_already_pruned(project, monkeypatch):
    monkeypatch.setattr(
        run_command, "build_run_log_writer", lambda: lambda project, *_: project / "gone.log"
    )

    assert run_command._write_run_log(project, "dev", "shop_sync", ["ok"]) is None


@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_clock_failure_returns_the_run_result_unchanged(project, monkeypatch):
    clocks = iter([SystemClock(), None])
    monkeypatch.setattr(run_command, "build_clock", lambda: next(clocks))

    result = run_command.run_project(project, "shop_sync", "dev")

    assert result.succeeded
    assert run_log_texts(project) == []


def test_a_step_prints_each_applied_record_under_its_status_line():
    passed = StepReport(
        "sync_shop",
        StepStatus.PASSED,
        notes=("Applied accepted-change record r1 in stage",),
    )

    lines = run_command.result_lines(RunResult("shop_sync", "stage", (passed,)))

    assert lines[:2] == [
        "step sync_shop: passed",
        "  Applied accepted-change record r1 in stage",
    ]


def test_a_step_prints_a_dropped_unfinished_load_under_its_status_line():
    note = (
        "Dropped an unfinished load for orders: its tables are not in this Warehouse; "
        "the rows will be read again"
    )
    passed = StepReport("sync_shop", StepStatus.PASSED, notes=(note,))

    lines = run_command.result_lines(RunResult("shop_sync", "stage", (passed,)))

    assert lines[:2] == ["step sync_shop: passed", f"  {note}"]


def test_a_step_that_passed_in_an_earlier_try_says_so():
    earlier = StepReport("sync_shop", StepStatus.PASSED_EARLIER)
    passed = StepReport("transform_shop", StepStatus.PASSED)

    output = run_command.result_output(RunResult("shop_sync", "stage", (earlier, passed)))

    assert [line.text for line in output][:2] == [
        "step sync_shop: passed in an earlier try",
        "step transform_shop: passed",
    ]
    assert not output[0].err


ORDERS_BEFORE = {"id": "bigint", "updated_at": "timestamp", "customer_id": "bigint"}
ORDERS_AFTER = {"id": "bigint", "updated_at": "timestamp"}
ACCEPT_ORDERS_DROP = """
pipeline: shop_sync
table: orders
changes: [customer_id dropped]
"""


def write_record(project: Path, name: str, text: str = ACCEPT_ORDERS_DROP) -> None:
    folder = project / "pipelines" / "accepted"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text)


def test_pipeline_files_ignore_accepted_change_records(project):
    write_record(project, "x.yaml")

    files = run_command.pipeline_files(project)

    assert [path.name for path in files] == ["shop_sync.yaml"]


def test_a_project_without_records_loads_none(project):
    assert run_command.load_project_records(project) == ()


def test_records_load_in_file_name_order_with_the_file_stem_as_id(project):
    write_record(project, "2026-x-orders.yaml")
    write_record(project, "2026-a-orders.yaml")
    write_record(project, "notes.md", "not a record")

    records = run_command.load_project_records(project)

    assert [record.id for record in records] == ["2026-a-orders", "2026-x-orders"]
    assert records[0].pipeline == "shop_sync" and records[0].table == "orders"


def test_a_malformed_record_names_its_file_and_hides_its_values(project):
    text = f"pipeline: shop_sync\ntable: orders\nchanges: [{SENTINEL}]\n"
    write_record(project, "bad.yaml", text)

    with pytest.raises(PipelineValidationError) as raised:
        run_command.load_project_records(project)

    [problem] = raised.value.problems
    assert problem.startswith("pipelines/accepted/bad.yaml: changes[0]:")
    assert SENTINEL not in problem


def test_a_record_file_ending_in_yml_is_refused_by_name(project):
    write_record(project, "r1.yml")

    with pytest.raises(PipelineValidationError) as raised:
        run_command.load_project_records(project)

    assert raised.value.problems == ("pipelines/accepted/r1.yml: a record file must end in .yaml",)


@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_malformed_record_fails_the_run_cleanly(project):
    write_record(project, "bad.yaml", "pipeline: [")

    result = invoke(project)

    assert_clean_failure(result)
    assert result.output.startswith("pipelines/accepted/bad.yaml: ")


def test_a_record_file_leaves_every_step_fingerprint_unchanged(project, branch_project):
    before = stage_fingerprints(project, BRANCH_PIPELINE)

    write_record(project, "r1.yaml")

    assert stage_fingerprints(project, BRANCH_PIPELINE) == before


def test_a_record_file_leaves_an_unchanged_branch_fully_deferred(
    project, branch_project, fingerprint_store
):
    stage_ran(project, fingerprint_store, BRANCH_PIPELINE)
    write_record(project, "r1.yaml")

    result = invoke(project, "--branch", "feat")

    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[:3] == [
        "step sync_shop: deferred to stage",
        "step transform_shop: deferred to stage",
        "step push_stats: deferred to stage",
    ]


def test_records_are_loaded_inside_the_warehouse_lock(project, branch_project, lock, monkeypatch):
    real = run_command.load_project_records

    def marked(project_dir: Path) -> tuple[AcceptedChangeRecord, ...]:
        lock.mark("records")
        return real(project_dir)

    monkeypatch.setattr(run_command, "load_project_records", marked)

    stage = invoke(project, "--env", "stage")

    assert stage.exit_code == 0, stage.output
    assert lock.events == [("enter", "stage"), ("records",), ("exit", "stage")]


def test_branch_records_are_loaded_inside_stages_warehouse_lock(
    project, branch_project, fingerprint_store, lock, monkeypatch
):
    real = run_command.load_project_records

    def marked(project_dir: Path) -> tuple[AcceptedChangeRecord, ...]:
        lock.mark("records")
        return real(project_dir)

    monkeypatch.setattr(run_command, "load_project_records", marked)
    stage_ran(project, fingerprint_store, BRANCH_PIPELINE)

    result = invoke(project, "--branch", "feat")

    assert result.exit_code == 0, result.output
    assert lock.events == [("enter", "stage"), ("records",), ("exit", "stage")]


def test_stage_applies_a_covering_record_once(project, branch_project, sync, snapshot_store):
    sync.column_types = {"orders": ORDERS_BEFORE}
    assert invoke(project, "--env", "stage").exit_code == 0
    sync.column_types = {"orders": ORDERS_AFTER}

    halted = invoke(project, "--env", "stage")

    assert halted.exit_code == 1
    assert "Breaking Change in orders: customer_id dropped" in halted.output
    assert "add an accepted-change record for orders to the PR" in halted.output

    write_record(project, "r1.yaml")
    applied = invoke(project, "--env", "stage")

    assert applied.exit_code == 0, applied.output
    assert "  Applied accepted-change record r1 in stage" in applied.output.splitlines()
    assert sync.made_nullable == [("orders", ("customer_id",))]
    assert snapshot_store.applied == {"r1"}

    again = invoke(project, "--env", "stage")

    assert again.exit_code == 0, again.output
    assert "Applied accepted-change record" not in again.output


def test_a_halted_branch_passes_once_a_covering_record_is_added(
    project, branch_project, sync, fingerprint_store, snapshot_store
):
    edited = BRANCH_PIPELINE.replace("mode: full_refresh", "mode: incremental\n        cursor: x")
    stage_ran(project, fingerprint_store, edited)
    sync.column_types = {"orders": ORDERS_BEFORE}
    assert invoke(project, "--branch", "feat").exit_code == 0
    sync.column_types = {"orders": ORDERS_AFTER}

    halted = invoke(project, "--branch", "feat")

    assert halted.exit_code == 1
    assert "Breaking Change in orders: customer_id dropped" in halted.output

    write_record(project, "r1.yaml")
    passed = invoke(project, "--branch", "feat")

    assert passed.exit_code == 0, passed.output
    assert "  Applied accepted-change record r1 in br_feat" in passed.output.splitlines()
    assert (project / "pipelines" / "shop_sync.yaml").read_text() == BRANCH_PIPELINE


DEPLOY_SETTINGS = (
    BRANCH_SETTINGS
    + """  prod:
    warehouse: {type: postgres, host: prod-warehouse, port: 5435, database: w, user: w,
                password_env: ADOPS_TEST_STAGE_PASSWORD}
    sources:
      shop: {type: postgres, host: localhost, port: 5432, database: s, user: s,
             password_env: ADOPS_TEST_SHOP_PASSWORD}"""
    + CRM_TARGET
)

DEPLOY_PIPELINE = BRANCH_PIPELINE + "schedule: daily at 06:00\n"

DEPLOY_STEPS = ("sync_shop", "transform_shop", "push_stats")


@dataclass
class InMemoryDeployStateStore:
    locks: object
    marker: str | None = None
    seen: dict[str, set[str]] = field(default_factory=dict)
    markers_saved: list[str] = field(default_factory=list)
    built_for: list[tuple[str, str, ResolvedWarehouse]] = field(default_factory=list)
    load_error: Exception | None = None
    save_error: Exception | None = None

    def load(self) -> DeployState:
        self.locks.mark("load deploy state")
        if self.load_error is not None:
            raise self.load_error
        seen = frozenset(record for ids in self.seen.values() for record in ids)
        return DeployState(self.marker, seen)

    def save_seen_records(self, pipeline: str, record_ids) -> None:
        self.seen.setdefault(pipeline, set()).update(record_ids)

    def save_marker(self, marker: str) -> None:
        self.locks.mark("save marker")
        if self.save_error is not None:
            raise self.save_error
        self.marker = marker
        self.markers_saved.append(marker)


@pytest.fixture
def deploy_store(lock, monkeypatch):
    store = InMemoryDeployStateStore(lock)

    def build(
        project_dir: Path, environment: str, kind: str, warehouse: ResolvedWarehouse
    ) -> InMemoryDeployStateStore:
        store.built_for.append((environment, kind, warehouse))
        return store

    monkeypatch.setattr(run_command, "build_deploy_state_store", build)
    return store


@pytest.fixture
def deploy_project(project, branch_project):
    (project / "adops.yaml").write_text(DEPLOY_SETTINGS)
    (project / "pipelines" / "shop_sync.yaml").write_text(DEPLOY_PIPELINE)
    return project


def marker_for(environment: str) -> str:
    return settings_marker(load_project_settings(DEPLOY_SETTINGS), environment)


def deployed(project: Path, fingerprints, deploy_store, environment: str) -> None:
    """As if the last deploy of shop_sync to `environment` passed with today's files."""
    fingerprints.saved["shop_sync"] = stage_fingerprints(project, DEPLOY_PIPELINE)
    deploy_store.marker = marker_for(environment)


def invoke_changed(project, *args):
    return runner.invoke(
        cli.app, ["run", "--all", "--changed", "--project", str(project), *args], env=WIDE
    )


def step_lines(result) -> list[str]:
    return [line for line in result.output.splitlines() if line.startswith("step ")]


def edit_model(project: Path) -> None:
    (project / "dbt" / "models" / "customer_stats.sql").write_text("select 2 as customer_id\n")


def test_changed_without_all_is_refused(project, run_project_calls):
    calls, _ = run_project_calls

    result = runner.invoke(
        cli.app, ["run", "--changed", "--env", "stage", "--project", str(project)], env=WIDE
    )

    assert result.exit_code != 0
    assert "--changed" in result.output and "needs --all" in result.output
    assert "adops run --all --changed --env stage" in result.output
    assert calls == []


def test_changed_with_a_pipeline_name_is_refused(project, run_project_calls):
    calls, _ = run_project_calls

    result = runner.invoke(
        cli.app,
        ["run", "a_pipe", "--all", "--changed", "--env", "stage", "--project", str(project)],
        env=WIDE,
    )

    assert result.exit_code != 0
    assert "--changed" in result.output
    assert "cannot be combined with a Pipeline name" in result.output
    assert "adops run --all --changed --env stage" in result.output
    assert calls == []


def test_changed_with_branch_is_refused(project, run_project_calls):
    calls, _ = run_project_calls

    result = invoke_changed(project, "--branch", "x")

    assert result.exit_code != 0
    assert "--changed" in result.output and "cannot be combined with --branch" in result.output
    assert "adops run --all --changed --env stage" in result.output
    assert calls == []


def test_changed_in_dev_is_refused(project, run_project_calls):
    calls, _ = run_project_calls

    result = invoke_changed(project, "--env", "dev")

    assert result.exit_code != 0
    assert "--changed" in result.output and "cannot be used with --env dev" in result.output
    assert "adops run --all --changed --env stage" in result.output
    assert calls == []


def test_changed_without_env_is_refused_rather_than_running_dev(project, run_project_calls):
    calls, _ = run_project_calls

    result = invoke_changed(project)

    assert result.exit_code != 0
    assert "--changed" in result.output and "needs --env stage or --env prod" in result.output
    assert calls == []


def test_run_help_shows_the_changed_option():
    result = runner.invoke(cli.app, ["run", "--help"], env=WIDE)

    assert result.exit_code == 0
    assert "--changed" in result.output


def test_run_all_without_changed_reruns_every_step_even_when_nothing_changed(
    deploy_project, fingerprint_store, deploy_store
):
    deployed(deploy_project, fingerprint_store, deploy_store, "stage")

    result = invoke_all(deploy_project, "--env", "stage")

    assert result.exit_code == 0, result.output
    assert step_lines(result)[0].startswith("step sync_shop: passed")
    assert "unchanged" not in result.output
    assert deploy_store.built_for == [] and deploy_store.markers_saved == []


def test_run_project_without_changed_reruns_every_step(
    deploy_project, fingerprint_store, deploy_store
):
    deployed(deploy_project, fingerprint_store, deploy_store, "prod")

    result = run_command.run_project(deploy_project, "shop_sync", "prod")

    assert [step.status for step in result.steps] == [StepStatus.PASSED] * 3
    assert deploy_store.built_for == []


def test_an_unchanged_prod_deploy_reruns_nothing_and_logs_what_it_printed(
    deploy_project, fingerprint_store, deploy_store, sync
):
    deployed(deploy_project, fingerprint_store, deploy_store, "prod")

    result = invoke_changed(deploy_project, "--env", "prod")

    assert result.exit_code == 0, result.output
    assert step_lines(result) == [f"step {step}: unchanged in prod" for step in DEPLOY_STEPS]
    assert "Pipeline shop_sync unchanged, nothing rerun in prod." in result.output
    assert "deferred" not in result.output
    assert sync.sources == []
    assert the_run_log(deploy_project, "prod") == result.output
    for environment, kind, warehouse in deploy_store.built_for:
        assert (environment, kind) == ("prod", "postgres")
        assert isinstance(warehouse, ResolvedConnection) and warehouse.host == "prod-warehouse"
    assert len(deploy_store.built_for) == 2


def test_a_changed_model_reruns_from_its_transform_and_logs_what_it_printed(
    deploy_project, fingerprint_store, deploy_store, sync
):
    deployed(deploy_project, fingerprint_store, deploy_store, "stage")
    edit_model(deploy_project)

    result = invoke_changed(deploy_project, "--env", "stage")

    assert result.exit_code == 0, result.output
    assert step_lines(result)[:2] == [
        "step sync_shop: unchanged in stage",
        "step transform_shop: passed",
    ]
    assert step_lines(result)[2].startswith("step push_stats: passed")
    assert "nothing rerun" not in result.output and "deferred" not in result.output
    assert sync.sources == []
    assert the_run_log(deploy_project, "stage") == result.output
    assert fingerprint_store.saved["shop_sync"] == stage_fingerprints(
        deploy_project, DEPLOY_PIPELINE
    )


def test_a_settings_change_reruns_every_step(deploy_project, fingerprint_store, deploy_store):
    deployed(deploy_project, fingerprint_store, deploy_store, "stage")
    deploy_store.marker = marker_for("prod")

    result = invoke_changed(deploy_project, "--env", "stage")

    assert result.exit_code == 0, result.output
    assert [line.split(":")[1].split()[0] for line in step_lines(result)] == ["passed"] * 3
    assert deploy_store.markers_saved == [marker_for("stage")]


def test_the_deploy_plan_is_made_inside_the_lock_and_the_marker_saved_in_a_later_one(
    deploy_project, fingerprint_store, deploy_store, lock
):
    deployed(deploy_project, fingerprint_store, deploy_store, "stage")

    result = invoke_changed(deploy_project, "--env", "stage")

    assert result.exit_code == 0, result.output
    assert lock.events == [
        ("enter", "stage"),
        ("load deploy state",),
        ("exit", "stage"),
        ("enter", "stage"),
        ("save marker",),
        ("exit", "stage"),
    ]
    assert lock.pipelines == ["shop_sync", None]
    assert deploy_store.markers_saved == [marker_for("stage")]


def record(record_id: str, pipeline: str) -> AcceptedChangeRecord:
    return AcceptedChangeRecord(record_id, pipeline, "orders", ())


def test_only_this_pipelines_unseen_records_rerun_it_in_full(
    deploy_project, fingerprint_store, deploy_store, monkeypatch
):
    deployed(deploy_project, fingerprint_store, deploy_store, "stage")
    records = [record("other_pipe_rec", "other_pipe")]
    monkeypatch.setattr(run_command, "load_project_records", lambda _: tuple(records))

    other_only = invoke_changed(deploy_project, "--env", "stage")
    records.append(record("shop_rec", "shop_sync"))
    new_record = invoke_changed(deploy_project, "--env", "stage")
    seen_now = invoke_changed(deploy_project, "--env", "stage")

    assert other_only.exit_code == new_record.exit_code == seen_now.exit_code == 0
    assert step_lines(other_only)[0] == "step sync_shop: unchanged in stage"
    assert step_lines(new_record)[0].startswith("step sync_shop: passed")
    assert deploy_store.seen == {"shop_sync": {"shop_rec"}}
    assert step_lines(seen_now)[0] == "step sync_shop: unchanged in stage"


def test_a_failed_deploy_saves_no_marker_so_the_next_one_reruns_in_full(
    deploy_project, fingerprint_store, deploy_store, sync
):
    deployed(deploy_project, fingerprint_store, deploy_store, "stage")
    deploy_store.marker = "marker-from-old-settings"
    sync.sync_error = RuntimeError("boom")

    failed = invoke_changed(deploy_project, "--env", "stage")
    sync.sync_error = None
    next_deploy = invoke_changed(deploy_project, "--env", "stage")

    assert failed.exit_code == 1
    assert next_deploy.exit_code == 0, next_deploy.output
    assert step_lines(next_deploy)[0].startswith("step sync_shop: passed")
    assert deploy_store.markers_saved == [marker_for("stage")]


def test_a_deploy_failing_at_push_stats_forgets_it_so_the_next_deploy_starts_there(
    deploy_project, fingerprint_store, deploy_store, monkeypatch
):
    deployed(deploy_project, fingerprint_store, deploy_store, "stage")
    deploy_store.seen = {"shop_sync": {"r0"}}
    edit_model(deploy_project)
    current = stage_fingerprints(deploy_project, DEPLOY_PIPELINE)
    monkeypatch.setattr(
        run_command, "build_reverse_sync", lambda *_, **__: FakeReverseSync(null_keys=1)
    )

    failed = invoke_changed(deploy_project, "--env", "stage")

    assert failed.exit_code == 1
    assert list(fingerprint_store.saved["shop_sync"].items()) == [
        ("sync_shop", current["sync_shop"]),
        ("transform_shop", current["transform_shop"]),
    ]
    assert deploy_store.marker == marker_for("stage") and deploy_store.markers_saved == []
    assert deploy_store.seen == {"shop_sync": {"r0"}}

    monkeypatch.setattr(run_command, "build_reverse_sync", lambda *_, **__: FakeReverseSync())
    next_deploy = invoke_changed(deploy_project, "--env", "stage")

    assert next_deploy.exit_code == 0, next_deploy.output
    assert step_lines(next_deploy)[:2] == [
        "step sync_shop: unchanged in stage",
        "step transform_shop: unchanged in stage",
    ]
    assert step_lines(next_deploy)[2].startswith("step push_stats: passed")
    assert fingerprint_store.saved["shop_sync"] == current


def test_a_failed_loads_part_of_a_deploy_saves_no_marker(
    project, run_project_calls, segment_calls, deploy_store, monkeypatch
):
    (project / "adops.yaml").write_text(DEPLOY_SETTINGS)
    monkeypatch.setenv("ADOPS_TEST_STAGE_PASSWORD", STAGE_SECRET)
    _, failing = run_project_calls
    write_soak_pipelines(project)
    failing.add(("shop_sync", Segment.LOADS))

    result = invoke_changed(project, "--env", "stage")

    assert result.exit_code == 1
    assert segment_calls == [("events_sync", Segment.LOADS), ("shop_sync", Segment.LOADS)]
    assert deploy_store.markers_saved == []


REPORT_PIPELINE = """
name: report
steps:
  - name: transform_report
    type: transform
    project: report_dbt
"""


def test_a_deploy_skips_an_unchanged_upstream_and_still_runs_its_dependent(
    deploy_project, fingerprint_store, deploy_store, sync
):
    deployed(deploy_project, fingerprint_store, deploy_store, "stage")
    (deploy_project / "pipelines" / "report.yaml").write_text(REPORT_PIPELINE)
    write_dbt_sources(deploy_project, SHOP_SOURCES_YML, "report_dbt")

    result = invoke_changed(deploy_project, "--env", "stage")

    assert result.exit_code == 0, result.output
    assert step_lines(result) == [
        *(f"step {step}: unchanged in stage" for step in DEPLOY_STEPS),
        "step transform_report: passed",
    ]
    assert "Pipeline shop_sync unchanged, nothing rerun in stage." in result.output
    assert "Pipeline report passed in Environment stage." in result.output
    assert sync.sources == []
    assert deploy_store.markers_saved == [marker_for("stage")]


def test_one_failing_pipeline_of_all_saves_no_marker(project, run_project_calls, deploy_store):
    (project / "adops.yaml").write_text(DEPLOY_SETTINGS)
    calls, failing = run_project_calls
    failing.add("b_pipe")

    result = invoke_changed(project, "--env", "stage")

    assert result.exit_code == 1
    assert [pipeline for _, pipeline, _, _ in calls] == ["a_pipe", "b_pipe"]
    assert deploy_store.markers_saved == []


def test_every_pipeline_passing_saves_the_marker_once(
    project, run_project_calls, deploy_store, monkeypatch
):
    (project / "adops.yaml").write_text(DEPLOY_SETTINGS)
    monkeypatch.setenv("ADOPS_TEST_STAGE_PASSWORD", STAGE_SECRET)
    flags: list[bool] = []
    inner = run_command.run_project

    def recording(project_dir, pipeline, environment, branch=None, *, changed=False, **_):
        flags.append(changed)
        return inner(project_dir, pipeline, environment, branch)

    monkeypatch.setattr(run_command, "run_project", recording)

    result = invoke_changed(project, "--env", "prod")

    assert result.exit_code == 0, result.output
    assert flags == [True, True, True]
    assert deploy_store.markers_saved == [marker_for("prod")]
    [(environment, _, warehouse)] = deploy_store.built_for
    assert environment == "prod" and warehouse.host == "prod-warehouse"


def test_a_marker_save_failure_names_only_the_error_type(
    project, run_project_calls, deploy_store, monkeypatch
):
    (project / "adops.yaml").write_text(DEPLOY_SETTINGS)
    monkeypatch.setenv("ADOPS_TEST_STAGE_PASSWORD", STAGE_SECRET)
    deploy_store.save_error = RuntimeError(f"postgresql://w:{STAGE_SECRET}@prod-warehouse/w")

    result = invoke_changed(project, "--env", "prod")

    assert_clean_failure(result)
    assert "Settings Marker not saved in prod: deploy state store: RuntimeError" in result.output
    assert "the next deploy reruns every Pipeline in full" in result.output
    assert_no_secret(result)


def test_a_marker_save_without_the_warehouse_secret_says_which_is_missing(
    project, run_project_calls, deploy_store, monkeypatch
):
    (project / "adops.yaml").write_text(DEPLOY_SETTINGS)
    monkeypatch.delenv("ADOPS_TEST_STAGE_PASSWORD", raising=False)

    result = invoke_changed(project, "--env", "stage")

    assert_clean_failure(result)
    assert "ADOPS_TEST_STAGE_PASSWORD" in result.output
    assert deploy_store.markers_saved == []


def test_an_unreadable_deploy_state_fails_the_first_step_naming_only_the_error_type(
    deploy_project, fingerprint_store, deploy_store, sync
):
    deployed(deploy_project, fingerprint_store, deploy_store, "stage")
    deploy_store.load_error = RuntimeError(f"postgresql://w:{STAGE_SECRET}@stage-warehouse/w")

    result = invoke_changed(deploy_project, "--env", "stage")

    assert_clean_failure(result)
    assert step_lines(result) == [
        "step sync_shop: failed",
        "step transform_shop: skipped",
        "step push_stats: skipped",
    ]
    assert "  Step sync_shop: deploy state store: RuntimeError" in result.output
    assert_no_secret(result)
    assert the_run_log(deploy_project, "stage") == result.output
    assert sync.sources == [] and deploy_store.markers_saved == []


def test_the_deploy_state_store_lives_in_the_environments_warehouse(tmp_path):
    warehouse = ResolvedDuckDb(path=tmp_path / "prod.duckdb")

    store = REAL_BUILD_DEPLOY_STATE_STORE(tmp_path, "prod", "duckdb", warehouse)

    assert isinstance(store, WarehouseDeployStateStore)
    assert vars(store)["_environment"] == "prod"
    assert vars(store)["_warehouse"] == warehouse


LOAD_RECORD_PROBLEM = "load records could not be saved (WarehouseUnreachable)"


def load_shapes(history: InMemoryLoadHistory) -> list[tuple[str, str | None, str, int | None]]:
    return [(r.step, r.table, r.outcome, r.rows_loaded) for r in history.records]


def test_a_stage_run_records_its_loads_in_the_stage_warehouse(
    project, branch_project, load_history
):
    result = invoke(project, "--env", "stage")

    assert result.exit_code == 0, result.output
    assert load_history.built_for == [("stage", "postgres", STAGE_WAREHOUSE)]
    assert load_shapes(load_history) == [
        ("sync_shop", "customers", LOADED, 20),
        ("sync_shop", "orders", LOADED, 2),
        ("transform_shop", None, "passed", None),
        ("push_stats", None, "passed", None),
    ]
    assert {r.environment for r in load_history.records} == {"stage"}
    assert LOAD_RECORD_PROBLEM not in result.output


def test_a_dev_load_records_nothing(project, branch_project, load_history):
    result = invoke(project)

    assert result.exit_code == 0, result.output
    assert load_history.records == []


def test_a_branch_run_never_builds_a_load_history_store(
    project, branch_project, fingerprint_store, load_history
):
    stage_ran(project, fingerprint_store, BRANCH_PIPELINE)
    edit_model(project)

    result = invoke(project, "--branch", "feat")

    assert result.exit_code == 0, result.output
    assert load_history.built_for == [] and load_history.records == []


@pytest.mark.usefixtures("sync")
def test_load_records_are_built_and_written_inside_the_warehouse_lock(
    stage_project, lock, marking, load_history
):
    load_history.locks = lock

    result = invoke(stage_project, "--env", "stage")

    assert result.exit_code == 0, result.output
    assert lock.events == [
        ("enter", "stage"),
        ("build load history",),
        ("work",),
        ("record loads",),
        ("exit", "stage"),
    ]


def test_a_load_history_failure_changes_no_step_and_logs_one_type_only_line(
    project, branch_project, load_history
):
    working = invoke(project, "--env", "stage")
    load_history.error = WarehouseUnreachable(f"postgresql://w:{STAGE_SECRET}@stage-warehouse/w")

    failing = invoke(project, "--env", "stage")

    assert failing.exit_code == working.exit_code == 0
    assert step_lines(failing) == step_lines(working)
    assert LOAD_RECORD_PROBLEM in failing.output.splitlines()
    assert failing.output.replace(LOAD_RECORD_PROBLEM + "\n", "") == working.output
    assert_no_secret(failing)
    assert failing.output in run_log_texts(project, "stage")


def test_a_load_history_failure_leaves_a_failed_run_failed(
    project, branch_project, sync, load_history
):
    sync.sync_error = RuntimeError("down")
    load_history.error = WarehouseUnreachable()

    result = invoke(project, "--env", "stage")

    assert result.exit_code == 1
    assert LOAD_RECORD_PROBLEM in result.output.splitlines()
    assert result.output.splitlines()[-1] == "Pipeline shop_sync failed in Environment stage."


@pytest.fixture
def pipeline_calls(monkeypatch) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []
    real = run_command.run_pipeline

    def capture(*args, **options):
        calls.append(options)
        return real(*args, **options)

    monkeypatch.setattr(run_command, "run_pipeline", capture)
    return calls


def test_a_stage_run_judges_volumes_against_its_own_load_history(
    project, branch_project, load_history, pipeline_calls
):
    assert invoke(project, "--env", "stage").exit_code == 0
    load_history.baseline_reads.clear()

    result = invoke(project, "--env", "stage")

    assert result.exit_code == 0, result.output
    assert all(
        call["load_baseline"] is call["load_history"] is load_history for call in pipeline_calls
    )
    assert [call["backfill_table"] for call in pipeline_calls] == [None, None]
    assert load_history.built_for == [("stage", "postgres", STAGE_WAREHOUSE)] * 2
    assert load_history.baseline_reads == [("customers", [20]), ("orders", [2])]
    assert "  check orders volume_anomaly: pass" in result.output.splitlines()


def test_a_dev_run_judges_no_volumes(project, branch_project, load_history, pipeline_calls):
    result = invoke(project)

    assert result.exit_code == 0, result.output
    [options] = pipeline_calls
    assert options["load_baseline"] is None and options["backfill_table"] is None
    assert "volume_anomaly" not in result.output


def test_a_rewound_run_names_its_table_as_the_backfill(
    project, branch_project, sync, orchestrator, load_history, pipeline_calls, monkeypatch
):
    monkeypatch.setattr(run_command, "build_sync", lambda *_, **__: sync)
    rewind = CursorRewind("orders", datetime(2026, 3, 1, tzinfo=UTC))

    result = run_command.run_in_environment(
        project, "shop_sync", "stage", orchestrator, rewind=rewind
    )

    assert all(step.status is StepStatus.PASSED for step in result.steps)
    [options] = pipeline_calls
    assert options["backfill_table"] == "orders"
    assert options["load_baseline"] is load_history
    assert {(r.table, r.backfill) for r in load_history.records if r.step == "sync_shop"} == {
        ("customers", False),
        ("orders", True),
    }


def test_the_load_history_store_lives_in_the_environments_warehouse(tmp_path):
    warehouse = ResolvedDuckDb(path=tmp_path / "prod.duckdb")

    store = REAL_BUILD_LOAD_HISTORY_STORE(tmp_path, "prod", "duckdb", warehouse)

    assert isinstance(store, WarehouseLoadHistoryStore)
    assert vars(store)["_environment"] == "prod"
    assert vars(store)["_warehouse"] == warehouse


SELECT_LOADS = (
    f"SELECT step, table_name, outcome, rows_loaded, started_at IS NOT NULL, "
    f"finished_at >= started_at FROM adops.{LOAD_HISTORY_TABLE}"
)


def test_a_stage_run_on_duckdb_leaves_its_load_records_in_the_warehouse(
    project, duckdb_project, monkeypatch
):
    duckdb_project("stage.duckdb")
    settings = (project / "adops.yaml").read_text()
    stage = settings.split("environments:\n")[1].replace("  dev:", "  stage:")
    (project / "adops.yaml").write_text(settings + stage)
    monkeypatch.setattr(run_command, "build_load_history_store", REAL_BUILD_LOAD_HISTORY_STORE)

    result = invoke(project, "--env", "stage")

    assert result.exit_code == 0, result.output
    with duckdb.connect(str(project / "stage.duckdb"), read_only=True) as connection:
        rows = connection.execute(SELECT_LOADS).fetchall()
    assert rows == [("sync_shop", "customers", LOADED, 3, True, True)]


@pytest.mark.usefixtures("orchestrator")
def test_a_stage_run_on_postgres_leaves_its_load_records_in_the_warehouse(
    project, sync, postgres_warehouse, monkeypatch
):
    warehouse = postgres_warehouse.connection
    (project / "adops.yaml").write_text(
        SETTINGS.replace("  dev:", "  stage:")
        .replace("host: localhost, port: 5433", f"host: {warehouse.host}, port: {warehouse.port}")
        .replace("database: w, user: w", f"database: {warehouse.database}, user: {warehouse.user}")
        + SETTINGS.split("environments:\n")[1]
    )
    monkeypatch.setenv("ADOPS_TEST_WAREHOUSE_PASSWORD", warehouse.password)
    monkeypatch.setattr(run_command, "build_load_history_store", REAL_BUILD_LOAD_HISTORY_STORE)

    result = invoke(project, "--env", "stage")

    assert result.exit_code == 0, result.output
    assert sorted(postgres_warehouse.rows(SELECT_LOADS)) == [
        ("sync_shop", "customers", LOADED, 20, True, True),
        ("sync_shop", "orders", LOADED, 2, True, True),
    ]


OTEL_ENDPOINT = "http://collector.internal:4318"
HEADER_TOKEN = "otel-header-token-sentinel"
OTEL_HEADERS = f"Authorization=Bearer {HEADER_TOKEN},x-tenant=acme"


@pytest.fixture
def otel(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_HEADERS", raising=False)
    endpoints = InMemoryEndpoints()
    monkeypatch.setattr(OtlpRunTelemetry, "to_endpoint", endpoints)
    return endpoints


def write_dotenv(project: Path, **values: str) -> None:
    (project / ".env").write_text("".join(f"{name}={value}\n" for name, value in values.items()))


@pytest.mark.parametrize("value", [None, "", "   "])
def test_no_otlp_endpoint_builds_no_exporter(otel, value):
    env = {} if value is None else {"OTEL_EXPORTER_OTLP_ENDPOINT": value}

    assert run_command.build_otel_export(env, "stage") is None
    assert otel.built == []


@pytest.mark.parametrize("environment", ["dev", "br_feat", "qa"])
def test_only_stage_and_prod_build_an_exporter(otel, environment):
    env = {"OTEL_EXPORTER_OTLP_ENDPOINT": OTEL_ENDPOINT}

    assert run_command.build_otel_export(env, environment) is None
    assert otel.built == []


def test_the_exporter_takes_the_endpoint_and_headers(otel):
    env = {"OTEL_EXPORTER_OTLP_ENDPOINT": OTEL_ENDPOINT, "OTEL_EXPORTER_OTLP_HEADERS": OTEL_HEADERS}

    assert isinstance(run_command.build_otel_export(env, "prod"), OtlpRunTelemetry)
    assert otel.built == [
        (OTEL_ENDPOINT, {"authorization": f"Bearer {HEADER_TOKEN}", "x-tenant": "acme"})
    ]


def test_the_real_exporter_is_built_for_the_endpoint():
    built = run_command.build_otel_export({"OTEL_EXPORTER_OTLP_ENDPOINT": OTEL_ENDPOINT}, "stage")

    assert isinstance(built, OtlpRunTelemetry)
    built.shutdown(timeout_seconds=1)


def test_a_stage_run_without_an_endpoint_opens_no_connection(
    project, branch_project, otel, monkeypatch
):
    connects: list[object] = []

    def refuse(self, address):
        connects.append(address)
        raise OSError("no connections in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)

    result = invoke(project, "--env", "stage")

    assert result.exit_code == 0, result.output
    assert otel.built == [] and connects == []


def test_an_endpoint_in_the_project_dotenv_reaches_the_exporter(project, branch_project, otel):
    write_dotenv(
        project, OTEL_EXPORTER_OTLP_ENDPOINT=OTEL_ENDPOINT, OTEL_EXPORTER_OTLP_HEADERS=OTEL_HEADERS
    )

    result = invoke(project, "--env", "stage")

    assert result.exit_code == 0, result.output
    [(endpoint, headers)] = otel.built
    assert endpoint == OTEL_ENDPOINT
    assert headers["authorization"] == f"Bearer {HEADER_TOKEN}"


def test_an_endpoint_in_the_shell_wins_over_dotenv(project, branch_project, otel, monkeypatch):
    write_dotenv(project, OTEL_EXPORTER_OTLP_ENDPOINT="http://from-dotenv:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", OTEL_ENDPOINT)

    assert invoke(project, "--env", "stage").exit_code == 0
    assert [endpoint for endpoint, _ in otel.built] == [OTEL_ENDPOINT]


def test_dev_and_branch_runs_export_nothing_with_the_endpoint_set(
    project, branch_project, fingerprint_store, otel, monkeypatch
):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", OTEL_ENDPOINT)
    stage_ran(project, fingerprint_store, BRANCH_PIPELINE)
    edit_model(project)

    dev = invoke(project)
    branch = invoke(project, "--branch", "feat")

    assert dev.exit_code == branch.exit_code == 0, dev.output + branch.output
    assert otel.built == [] and otel.runs == []


def test_a_stage_run_exports_one_trace_its_metrics_and_its_run_log_lines(
    project, branch_project, load_history, otel, monkeypatch
):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", OTEL_ENDPOINT)

    result = invoke(project, "--env", "stage")

    assert result.exit_code == 0, result.output
    [run] = otel.runs
    [root] = root_spans(run)
    run_id = load_history.records[0].run_id
    assert root.attributes["run_id"] == run_id
    assert {record.run_id for record in load_history.records} == {run_id}
    assert len(run.spans) == 1 + len(load_history.records)
    assert metric_points(run)
    assert [log.log_record.body for log in run.logs] == the_run_log(project, "stage").splitlines()
    for log in run.logs:
        assert log.log_record.attributes["run_id"] == run_id
        assert log.log_record.trace_id == root.context.trace_id


def test_run_all_exports_one_trace_per_pipeline(project, branch_project, otel, monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", OTEL_ENDPOINT)
    other = BRANCH_PIPELINE.replace("name: shop_sync", "name: other_sync", 1)
    (project / "pipelines" / "other_sync.yaml").write_text(other)

    result = invoke_all(project, "--env", "stage")

    assert result.exit_code == 0, result.output
    assert len(otel.built) == len(otel.runs) == 2
    roots = [root for run in otel.runs for root in root_spans(run)]
    assert [root.attributes["pipeline"] for root in roots] == ["other_sync", "shop_sync"]
    assert len({root.attributes["run_id"] for root in roots}) == 2


def test_a_run_that_never_starts_shuts_its_exporter_down_and_exports_nothing(
    stage_project, lock, otel, monkeypatch
):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", OTEL_ENDPOINT)
    lock.error = WarehouseLocked("stage", 0)

    result = invoke(stage_project, "--env", "stage")

    assert result.exit_code == 1
    [run] = otel.runs
    assert run.spans == () and run.logs == () and metric_points(run) == []


def test_an_unexpected_error_still_shuts_the_exporter_down(stage_project, otel, monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", OTEL_ENDPOINT)

    def explode(*_, **__):
        raise RuntimeError(STAGE_SECRET)

    monkeypatch.setattr(run_command, "run_pipeline", explode)

    result = invoke(stage_project, "--env", "stage")

    assert result.exit_code == 1
    assert len(otel.runs) == 1
    assert_no_secret(result)


def closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def normalized_run_log(project: Path) -> str:
    text = the_run_log(project, "stage")
    for path in (project / ".adops" / "logs" / "stage").iterdir():
        path.unlink()
    return text


def test_an_unreachable_collector_changes_no_output_exit_code_or_run_log(
    project, branch_project, sync, monkeypatch
):
    monkeypatch.setattr(run_command, "OTEL_TIMEOUT_SECONDS", 1.0)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    sync.sync_error = RuntimeError(f"password {SENTINEL} rejected")
    without = invoke(project, "--env", "stage")
    without_log = normalized_run_log(project)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", f"http://127.0.0.1:{closed_port()}")

    started = time.monotonic()
    down = invoke(project, "--env", "stage")
    elapsed = time.monotonic() - started

    assert without.exit_code == 1
    assert (down.exit_code, down.output) == (without.exit_code, without.output)
    assert normalized_run_log(project) == without_log
    assert elapsed < 1.0 + 3.0
    assert not re.search(r"otel|telemetry|export", down.output, re.IGNORECASE)


def test_a_failing_log_export_changes_nothing(project, branch_project, otel, monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", OTEL_ENDPOINT)
    working = invoke(project, "--env", "stage")

    def refuse(self, *_):
        raise ConnectionError("collector down")

    monkeypatch.setattr(OtlpRunTelemetry, "export_result_lines", refuse)
    failing = invoke(project, "--env", "stage")

    assert (failing.exit_code, failing.output) == (working.exit_code, working.output)
    assert len(otel.runs) == 2 and otel.runs[1].logs == ()


@dataclass
class EveryValueLeakingOrchestrator:
    def execute(self, plan: RunPlan, sync: Sync) -> RunResult:
        error = f"Step sync_shop: {SENTINEL} / {STAGE_SECRET} / {TARGET_SENTINEL} rejected"
        failed = StepReport("sync_shop", StepStatus.FAILED, error=error)
        return RunResult(plan.pipeline, plan.environment, (failed,))


@pytest.mark.usefixtures("sync")
def test_no_dotenv_secret_or_header_value_reaches_any_exported_signal(
    stage_project, otel, monkeypatch
):
    values = {
        "ADOPS_TEST_SHOP_PASSWORD": SENTINEL,
        "ADOPS_TEST_STAGE_PASSWORD": STAGE_SECRET,
        "ADOPS_TEST_CRM_PASSWORD": TARGET_SENTINEL,
        "OTEL_EXPORTER_OTLP_ENDPOINT": OTEL_ENDPOINT,
        "OTEL_EXPORTER_OTLP_HEADERS": OTEL_HEADERS,
    }
    write_dotenv(stage_project, **values)
    for name in values:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        run_command, "build_orchestrator", lambda _: EveryValueLeakingOrchestrator()
    )

    result = invoke(stage_project, "--env", "stage")

    assert result.exit_code == 1
    [run] = otel.runs
    assert any("*** / *** / *** rejected" in log.log_record.body for log in run.logs)
    secrets = [*values.values(), HEADER_TOKEN, SENTINEL, STAGE_SECRET, TARGET_SENTINEL]
    assert secret_scan(run, secrets) == []


# The dbt Lock: Postgres Transforms wait for it with the run's own lock timeout


@pytest.mark.parametrize(("kind", "wrapped"), [("duckdb", False), ("postgres", True)])
def test_build_transform_wraps_dbt_in_the_dbt_lock_only_on_postgres(tmp_path, kind, wrapped):
    transform = run_command.build_transform(tmp_path, kind, environment="stage", lock_timeout=0)

    if wrapped:
        assert isinstance(transform, LockedTransform)
        assert (transform.environment, transform.timeout) == ("stage", 0)
        transform = transform.transform
    assert type(transform) is DbtTransform
    assert transform.project_root == tmp_path


@dataclass
class DbtLocks:
    """Stands in for build_dbt_lock and writes into the Warehouse lock's event list."""

    locks: FakeLocks
    error: Exception | None = None
    calls: list[tuple[ResolvedWarehouse, str]] = field(default_factory=list)

    @contextmanager
    def build(self, warehouse: ResolvedWarehouse, environment: str) -> Iterator[None]:
        self.calls.append((warehouse, environment))
        if self.error is not None:
            raise self.error
        self.locks.mark("dbt lock taken")
        yield
        self.locks.mark("dbt lock released")


@pytest.fixture
def dbt_locks(locks, monkeypatch) -> DbtLocks:
    fake = DbtLocks(locks)
    monkeypatch.setattr(run_command, "build_dbt_lock", fake.build)
    return fake


@dataclass
class WaitRecordingTransforms:
    locks: FakeLocks
    waits: list[dict[str, object]] = field(default_factory=list)

    def build(self, project_dir: Path, kind: str, **wait: object) -> "WaitRecordingTransforms":
        self.waits.append(wait)
        return self

    def run(self, step: TransformStep, warehouse: ResolvedWarehouse) -> TransformResult:
        self.locks.mark("transform")
        return TransformResult(tests=(), crashed=False, failed_models=())


@pytest.fixture
def transforms(project, locks, monkeypatch) -> WaitRecordingTransforms:
    (project / "pipelines" / "shop_sync.yaml").write_text(PIPELINE + TRANSFORM_STEP)
    fake = WaitRecordingTransforms(locks)
    monkeypatch.setattr(run_command, "build_transform", fake.build)
    return fake


@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_cli_run_gives_the_transform_the_thirty_minute_wait(project, transforms, dbt_locks):
    assert invoke(project).exit_code == 0

    assert transforms.waits == [
        {"environment": "dev", "lock_timeout": 1800, "assistant_run": False}
    ]
    assert dbt_locks.calls == []


@pytest.mark.usefixtures("sync")
def test_a_server_run_gives_the_transform_the_thirty_minute_wait(project, transforms, dbt_locks):
    result = run_command.run_in_environment(project, "shop_sync", "dev", InOrderOrchestrator())

    assert result.succeeded
    assert transforms.waits == [
        {"environment": "dev", "lock_timeout": 1800, "assistant_run": False}
    ]
    assert dbt_locks.calls == []


@pytest.mark.usefixtures("sync", "orchestrator")
def test_an_mcp_run_gives_the_transform_no_wait_and_checks_the_dbt_lock_first(
    project, transforms, dbt_locks, locks
):
    result = mcp_server._guarded_run(project, "shop_sync", "dev", None)

    assert result.succeeded
    assert transforms.waits == [{"environment": "dev", "lock_timeout": 0, "assistant_run": True}]
    [(warehouse, environment)] = dbt_locks.calls
    assert isinstance(warehouse, ResolvedConnection) and environment == "dev"
    assert [event for event in locks.events if event[0] != "build load history"] == [
        ("enter", "dev"),
        ("dbt lock taken",),
        ("dbt lock released",),
        ("transform",),
        ("exit", "dev"),
    ]


@pytest.mark.usefixtures("orchestrator")
def test_an_mcp_run_answers_busy_before_any_sync_when_the_dbt_lock_is_held(
    project, sync, transforms, dbt_locks
):
    dbt_locks.error = WarehouseLocked("dev", 0)

    with pytest.raises(ToolError, match="The dev Warehouse is busy with another run"):
        with mcp_server._sanitized_errors():
            mcp_server._guarded_run(project, "shop_sync", "dev", None)

    assert sync.sources == []
    assert transforms.waits == []


@pytest.mark.usefixtures("sync", "orchestrator")
def test_an_unreachable_warehouse_during_the_dbt_lock_check_fails_the_first_step_as_retryable(
    project, transforms, dbt_locks
):
    dbt_locks.error = WarehouseUnreachable()

    result = run_command.run_project(project, "shop_sync", "dev", lock_timeout=0)

    assert result.steps[0].retryable
    assert "Warehouse is unreachable" in result.steps[0].error


@pytest.mark.usefixtures("sync", "orchestrator")
def test_an_mcp_run_of_a_pipeline_without_a_transform_does_not_check_the_dbt_lock(
    project, dbt_locks
):
    assert mcp_server._guarded_run(project, "shop_sync", "dev", None).succeeded

    assert dbt_locks.calls == []


@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_no_wait_run_on_duckdb_does_not_check_the_dbt_lock(project, transforms, dbt_locks):
    (project / "adops.yaml").write_text(TWO_KINDS_SETTINGS)

    assert run_command.run_project(project, "shop_sync", "ci", lock_timeout=0).succeeded

    assert dbt_locks.calls == []
    assert transforms.waits == [{"environment": "ci", "lock_timeout": 0, "assistant_run": False}]


@pytest.mark.parametrize(("lock_timeout", "checked"), [(1800, False), (0, True)])
def test_a_branch_transform_waits_on_the_dbt_lock_in_stage_with_the_runs_timeout(
    project, branch_project, fingerprint_store, dbt_locks, lock_timeout, checked
):
    stage_ran(project, fingerprint_store, BRANCH_PIPELINE)
    (project / "dbt" / "models" / "customer_stats.sql").write_text("select 2 as customer_id\n")

    run_command.run_project(project, "shop_sync", "dev", "feat", lock_timeout=lock_timeout)

    assert branch_project.transform_waits == [
        {"environment": "stage", "lock_timeout": lock_timeout, "assistant_run": False}
    ]
    assert [environment for _, environment in dbt_locks.calls] == (["stage"] if checked else [])


@pytest.mark.usefixtures("sync", "orchestrator", "dbt_locks")
def test_an_assistant_run_builds_its_transform_with_the_assistant_flag(project, transforms):
    assert run_command.run_project(project, "shop_sync", "dev", assistant_run=True).succeeded

    assert transforms.waits == [{"environment": "dev", "lock_timeout": 1800, "assistant_run": True}]


@pytest.mark.usefixtures("sync", "dbt_locks")
def test_a_server_assistant_run_builds_its_transform_with_the_assistant_flag(project, transforms):
    run_command.run_in_environment(
        project, "shop_sync", "dev", InOrderOrchestrator(), lock_timeout=0, assistant_run=True
    )

    assert transforms.waits == [{"environment": "dev", "lock_timeout": 0, "assistant_run": True}]


@pytest.mark.usefixtures("dbt_locks")
def test_a_branch_assistant_run_builds_its_transform_with_the_assistant_flag(
    project, branch_project, fingerprint_store
):
    stage_ran(project, fingerprint_store, BRANCH_PIPELINE)
    (project / "dbt" / "models" / "customer_stats.sql").write_text("select 2 as customer_id\n")

    run_command.run_project(project, "shop_sync", "dev", "feat", assistant_run=True)

    assert branch_project.transform_waits == [
        {"environment": "stage", "lock_timeout": 1800, "assistant_run": True}
    ]


def test_an_assistant_transform_on_duckdb_renders_external_access_off(tmp_path):
    transform = run_command.build_transform(tmp_path, "duckdb", assistant_run=True)

    profile = transform.render_profile("adops", ResolvedDuckDb("wh.duckdb"), tmp_path)
    target = yaml.safe_load(profile)["adops"]["outputs"]["warehouse"]
    assert target["config_options"] == {"enable_external_access": False}


def test_an_assistant_transform_on_postgres_keeps_its_profile(tmp_path):
    transform = run_command.build_transform(tmp_path, "postgres", assistant_run=True)

    assert isinstance(transform, LockedTransform)
    assert transform.transform.render_profile is render_postgres_profile


class RealDbtLockTransforms:
    """Builds the real LockedTransform, pointed at the test Postgres instead of the Project's."""

    def __init__(self, warehouse: ResolvedConnection) -> None:
        self.warehouse = warehouse
        self.ran: list[str] = []

    def build(self, project_dir: Path, kind: str, **wait) -> "RealDbtLockTransforms":
        self.locked = LockedTransform(
            self, environment=wait["environment"], timeout=wait["lock_timeout"]
        )
        return self

    def run(self, step: TransformStep, warehouse: ResolvedWarehouse) -> TransformResult:
        if warehouse is not self.warehouse:
            return self.locked.run(step, self.warehouse)
        self.ran.append(step.name)
        return TransformResult(tests=(), crashed=False, failed_models=())


@pytest.fixture
def real_dbt_lock(project, postgres_warehouse, monkeypatch) -> RealDbtLockTransforms:
    (project / "pipelines" / "shop_sync.yaml").write_text(PIPELINE + TRANSFORM_STEP)
    real = postgres_warehouse.connection
    fake = RealDbtLockTransforms(real)
    monkeypatch.setattr(run_command, "build_transform", fake.build)
    monkeypatch.setattr(
        run_command,
        "build_dbt_lock",
        lambda warehouse, environment: dbt_lock(real, 0, environment=environment),
    )
    return fake


@pytest.mark.usefixtures("orchestrator")
def test_a_free_dbt_lock_is_released_by_the_check_so_the_runs_transform_gets_it(
    project, sync, real_dbt_lock
):
    result = run_command.run_project(project, "shop_sync", "dev", lock_timeout=0)

    assert result.succeeded, result.steps
    assert real_dbt_lock.ran == ["transform_shop"]


@pytest.mark.usefixtures("orchestrator")
def test_a_held_dbt_lock_on_real_postgres_stops_a_no_wait_run_before_any_sync(
    project, sync, real_dbt_lock
):
    with dbt_lock(real_dbt_lock.warehouse, 0, environment="dev"):
        with pytest.raises(WarehouseLocked):
            run_command.run_project(project, "shop_sync", "dev", lock_timeout=0)

    assert sync.sources == []
    assert real_dbt_lock.ran == []


def test_the_dbt_lock_check_never_waits(postgres_warehouse):
    warehouse = postgres_warehouse.connection

    with run_command.build_dbt_lock(warehouse, "dev"):
        with pytest.raises(WarehouseLocked, match="dev"):
            with run_command.build_dbt_lock(warehouse, "dev"):
                pytest.fail("two dbt Lock holders at once")


DEV_WAREHOUSE_BLOCK = PostgresConnection(
    type="postgres",
    host="localhost",
    port=5433,
    database="w",
    user="w",
    password_env="ADOPS_TEST_WAREHOUSE_PASSWORD",
)
STAGE_WAREHOUSE_BLOCK = PostgresConnection(
    type="postgres",
    host="stage-warehouse",
    port=5434,
    database="w",
    user="w",
    password_env="ADOPS_TEST_STAGE_PASSWORD",
)


class StepRecordingSync(FakeSync):
    def __init__(self, events: list[str]) -> None:
        super().__init__()
        self.events = events

    def preflight(self, step, source):
        self.events.append("step")
        return super().preflight(step, source)


@pytest.fixture
def identity_checks(monkeypatch):
    events: list[str] = []
    checks: list[tuple[Path, str]] = []

    def check(state_dir: Path, identity: str, *, tables_absent=None) -> None:
        events.append("check")
        checks.append((state_dir, identity))

    monkeypatch.setattr(run_command, "ensure_warehouse_identity", check)
    monkeypatch.setattr(run_command, "build_sync", lambda *_, **__: StepRecordingSync(events))
    return events, checks


@pytest.mark.usefixtures("orchestrator")
def test_the_warehouse_identity_is_checked_before_the_first_step(project, identity_checks):
    events, checks = identity_checks

    result = invoke(project)

    assert result.exit_code == 0, result.output
    assert events[0] == "check" and events.count("check") == 1 and "step" in events
    assert checks == [(project / ".adops" / "dlt" / "dev", warehouse_identity(DEV_WAREHOUSE_BLOCK))]


def test_a_server_run_checks_the_warehouse_identity_first(project, identity_checks):
    events, checks = identity_checks

    result = run_command.run_in_environment(project, "shop_sync", "dev", InOrderOrchestrator())

    assert result.succeeded, result.steps
    assert events[0] == "check"
    assert checks[0][0] == project / ".adops" / "dlt" / "dev"


def test_a_branch_folder_is_checked_with_stages_warehouse(project, branch_project, monkeypatch):
    checks: list[tuple[Path, str, object]] = []
    monkeypatch.setattr(
        run_command,
        "ensure_warehouse_identity",
        lambda state_dir, identity, *, tables_absent: checks.append(
            (state_dir, identity, tables_absent)
        ),
    )

    result = invoke(project, "--branch", "feat")

    assert result.exit_code == 0, result.output
    assert checks == [
        (project / ".adops" / "dlt" / "br_feat", warehouse_identity(STAGE_WAREHOUSE_BLOCK), None)
    ]


def test_a_branch_run_adopts_an_unstamped_branch_folder(project, branch_project, monkeypatch):
    def no_probe(*_):
        raise AssertionError("a Branch run probed the Warehouse")

    monkeypatch.setattr(run_command.WarehouseSchemaAdmin, "none_exist", no_probe)
    state = project / ".adops" / "dlt" / "br_feat"
    state.mkdir(parents=True)
    (state / "cursor.json").write_text("branch cursor")

    result = invoke(project, "--branch", "feat")

    assert result.exit_code == 0, result.output
    assert (state / "cursor.json").read_text() == "branch cursor"
    assert (state / IDENTITY_FILE).exists()
    assert list(state.parent.glob("br_feat.moved-*")) == []


@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_warehouse_switch_prints_one_line_with_the_kept_folder_only(project):
    assert invoke(project).exit_code == 0
    state = project / ".adops" / "dlt" / "dev"
    (state / "cursor.json").write_text("old")
    (project / "adops.yaml").write_text(SETTINGS.replace("port: 5433", "port: 6543"))

    result = invoke(project)

    assert result.exit_code == 0, result.output
    switch = [line for line in result.output.splitlines() if line.startswith("Warehouse")]
    [moved] = list(state.parent.glob("dev.moved-*"))
    assert switch == [
        f"Warehouse changed for dev: old dlt state kept at .adops/dlt/{moved.name}; starting fresh"
    ]
    without_timestamped_folder = switch[0].replace(moved.name, "")
    for leak in ("localhost", "5433", "6543", "user", SENTINEL, str(project)):
        assert leak not in without_timestamped_folder
    assert (moved / "cursor.json").read_text() == "old"
    assert not (state / "cursor.json").exists()


@pytest.mark.usefixtures("sync", "orchestrator")
def test_an_unreachable_warehouse_during_the_table_probe_fails_the_run_and_keeps_the_folder(
    project, monkeypatch
):
    def unreachable(*_):
        raise WarehouseUnreachable()

    monkeypatch.setattr(run_command.WarehouseSchemaAdmin, "none_exist", unreachable)
    state = project / ".adops" / "dlt" / "dev"
    state.mkdir(parents=True)
    (state / "cursor.json").write_text("old")

    result = invoke(project)

    assert result.exit_code != 0
    assert "Pipeline shop_sync, Step sync_shop: Warehouse is unreachable" in result.output
    assert (state / "cursor.json").read_text() == "old"
    assert not (state / IDENTITY_FILE).exists()


def test_a_pipeline_without_a_sync_step_never_reaches_the_warehouse_to_probe(project):
    transform_only = load_pipeline(
        "name: build\nsteps:\n  - name: transform_shop\n    type: transform\n    project: dbt\n"
    )
    dev = load_project_settings(SETTINGS).environments["dev"]

    unreachable = ResolvedConnection("127.0.0.1", 1, "w", "w", "unused")

    probe = run_command.raw_tables_absent(project, dev, unreachable, transform_only)

    assert probe() is False


@pytest.mark.usefixtures("sync", "orchestrator")
def test_an_unchanged_warehouse_prints_no_switch_line(project):
    invoke(project)

    result = invoke(project)

    assert result.exit_code == 0, result.output
    assert "Warehouse changed" not in result.output
    assert list((project / ".adops" / "dlt").glob("dev.moved-*")) == []


PIN_CASES = {
    "matching": (f"ARG ADOPS_PACKAGE=adops=={__version__}\n", None),
    "differing": ("ARG ADOPS_PACKAGE=adops==0.0.1\n", "pins adops==0.0.1"),
    "unreadable": ("ARG ADOPS_PACKAGE=/build/adops-0.0.1-py3-none-any.whl\n", "no readable"),
    "missing": ("RUN echo hi\n", "no readable"),
}


def write_dockerfile(project, pin_text):
    (project / "Dockerfile").write_text(f"FROM python:3.12-slim\n{pin_text}")


def warning_lines(result):
    return [line for line in result.stderr.splitlines() if line.startswith("Warning:")]


@pytest.mark.parametrize("case", PIN_CASES)
@pytest.mark.usefixtures("sync", "orchestrator")
def test_run_warns_once_on_stderr_when_the_pin_differs_from_the_installed_adops(project, case):
    pin_text, expected = PIN_CASES[case]
    write_dockerfile(project, pin_text)

    result = invoke(project)

    assert result.exit_code == 0, result.output
    warnings = warning_lines(result)
    if expected is None:
        assert warnings == []
    else:
        assert len(warnings) == 1
        assert expected in warnings[0]
        assert "adops upgrade" in warnings[0]
        assert "Warning" not in result.stdout


@pytest.mark.usefixtures("sync", "orchestrator")
def test_run_all_prints_the_pin_warning_once_for_many_pipelines(project):
    (project / "pipelines" / "other.yaml").write_text(PIPELINE.replace("shop_sync", "other"))
    write_dockerfile(project, PIN_CASES["differing"][0])

    result = runner.invoke(cli.app, ["run", "--all", "--project", str(project)])

    assert len(warning_lines(result)) == 1


@pytest.mark.parametrize("case", PIN_CASES)
def test_run_failure_exit_code_is_unchanged_by_the_pin_warning(tmp_path, case):
    (tmp_path / "pipelines").mkdir()
    write_dockerfile(tmp_path, PIN_CASES[case][0])

    result = runner.invoke(cli.app, ["run", "--all", "--project", str(tmp_path)])

    assert result.exit_code == 1
    assert len(warning_lines(result)) == (0 if PIN_CASES[case][1] is None else 1)


@pytest.mark.usefixtures("sync", "orchestrator")
def test_run_without_a_dockerfile_prints_no_pin_warning(project):
    result = invoke(project)

    assert result.exit_code == 0, result.output
    assert warning_lines(result) == []


# Assistant runs see only their own Environment's Secret References

DEV_NAMES = (
    "ADOPS_MCP_DEV_WAREHOUSE_PASSWORD",
    "ADOPS_MCP_DEV_SHOP_PASSWORD",
    "ADOPS_MCP_DEV_CRM_PASSWORD",
)
STAGE_IN_DOTENV = ("ADOPS_MCP_STAGE_WAREHOUSE_PASSWORD", "ADOPS_MCP_STAGE_CRM_PASSWORD")
STAGE_IN_PARENT = ("ADOPS_MCP_STAGE_SHOP_PASSWORD",)
PROD_IN_DOTENV = ("ADOPS_MCP_PROD_WAREHOUSE_PASSWORD", "ADOPS_MCP_PROD_CRM_PASSWORD")
PROD_IN_PARENT = ("ADOPS_MCP_PROD_SHOP_PASSWORD",)
STAGE_NAMES = (*STAGE_IN_DOTENV, *STAGE_IN_PARENT)
PROD_NAMES = (*PROD_IN_DOTENV, *PROD_IN_PARENT)


def secret_value(name: str) -> str:
    return f"value-of-{name.lower()}"


@dataclass
class RunSight:
    env: list[dict[str, str]] = field(default_factory=list)
    environ: list[dict[str, str]] = field(default_factory=list)
    error: Exception | None = None


@pytest.fixture
def sight(monkeypatch):
    seen = RunSight()
    real_run_pipeline = run_command.run_pipeline

    def watch(*args: object, **kwargs: object) -> RunResult:
        seen.env.append(dict(args[3]))
        seen.environ.append(dict(os.environ))
        if seen.error is not None:
            raise seen.error
        return real_run_pipeline(*args, **kwargs)

    monkeypatch.setattr(run_command, "run_pipeline", watch)
    return seen


@pytest.fixture
def three_environments(project, monkeypatch):
    (project / "adops.yaml").write_text(mcp_harness.SETTINGS)
    (project / "dagster.yaml").write_text("")
    dotenv = [*DEV_NAMES[:1], *STAGE_IN_DOTENV, *PROD_IN_DOTENV]
    (project / ".env").write_text("".join(f"{name}={secret_value(name)}\n" for name in dotenv))
    for name in (*DEV_NAMES[1:], *STAGE_IN_PARENT, *PROD_IN_PARENT):
        monkeypatch.setenv(name, secret_value(name))
    return project


def assert_sees_only(seen: dict[str, str], kept: Sequence[str], hidden: Sequence[str]) -> None:
    for name in kept:
        assert seen[name] == secret_value(name)
    for name in hidden:
        assert name not in seen
    assert not {secret_value(name) for name in hidden} & set(seen.values())


@pytest.mark.usefixtures("orchestrator")
def test_a_dev_assistant_run_cannot_see_stage_or_prod_secrets(three_environments, sync, sight):
    result = run_command.run_project(three_environments, "shop_sync", "dev", assistant_run=True)

    assert result.succeeded
    assert [source.password for source in sync.sources] == [
        secret_value("ADOPS_MCP_DEV_SHOP_PASSWORD")
    ]
    [env], [environ] = sight.env, sight.environ
    assert_sees_only(env, DEV_NAMES, (*STAGE_NAMES, *PROD_NAMES))
    assert_sees_only(environ, DEV_NAMES, (*STAGE_NAMES, *PROD_NAMES))
    assert environ["DAGSTER_HOME"] == str(three_environments.resolve())


@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_dev_assistant_run_without_dagster_yaml_hides_parent_secrets_too(
    three_environments, sight
):
    (three_environments / "dagster.yaml").unlink()

    run_command.run_project(three_environments, "shop_sync", "dev", assistant_run=True)

    [env], [environ] = sight.env, sight.environ
    assert_sees_only(env, DEV_NAMES, (*STAGE_NAMES, *PROD_NAMES))
    assert_sees_only(environ, DEV_NAMES[1:], (*STAGE_IN_PARENT, *PROD_IN_PARENT))


def test_a_branch_assistant_run_keeps_stage_secrets_and_loses_prod_and_dev(
    project, branch_project, sight
):
    (project / "adops.yaml").write_text(mcp_harness.SETTINGS)
    (project / "dagster.yaml").write_text("")
    (project / ".env").write_text(
        "".join(f"{name}={secret_value(name)}\n" for name in (*STAGE_IN_DOTENV, *PROD_IN_DOTENV))
    )
    for name in (*DEV_NAMES, *STAGE_IN_PARENT, *PROD_IN_PARENT):
        os.environ[name] = secret_value(name)
    try:
        result = run_command.run_project(project, "shop_sync", "dev", "feat", assistant_run=True)
    finally:
        for name in (*DEV_NAMES, *STAGE_IN_PARENT, *PROD_IN_PARENT):
            del os.environ[name]

    assert result.succeeded, result
    [env], [environ] = sight.env, sight.environ
    assert_sees_only(env, STAGE_NAMES, (*DEV_NAMES, *PROD_NAMES))
    assert_sees_only(environ, STAGE_NAMES, (*DEV_NAMES, *PROD_NAMES))


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.usefixtures("sync", "orchestrator")
def test_an_assistant_run_restores_the_parent_environment(three_environments, sight, fails):
    if fails:
        sight.error = RuntimeError("step blew up")
    before = dict(os.environ)

    if fails:
        with pytest.raises(RuntimeError):
            run_command.run_project(three_environments, "shop_sync", "dev", assistant_run=True)
    else:
        run_command.run_project(three_environments, "shop_sync", "dev", assistant_run=True)

    assert dict(os.environ) == before
    assert os.environ["ADOPS_MCP_PROD_SHOP_PASSWORD"] == secret_value(
        "ADOPS_MCP_PROD_SHOP_PASSWORD"
    )


def dagster_variables(project: Path) -> dict[str, str]:
    return {
        "DAGSTER_HOME": str(project.resolve()),
        "ADOPS_COMPUTE_LOG_DIR": str(project.resolve() / ".adops/dagster/compute_logs"),
    }


@pytest.mark.usefixtures("sync", "orchestrator")
def test_a_cli_run_still_sees_every_environments_secrets(three_environments, sight):
    before = dict(os.environ)

    run_command.run_project(three_environments, "shop_sync", "dev")

    [env], [environ] = sight.env, sight.environ
    dotenv = run_command.dotenv_values(three_environments / ".env")
    assert env == environ == {**dotenv, **before, **dagster_variables(three_environments)}
    assert_sees_only(env, (*DEV_NAMES, *STAGE_NAMES, *PROD_NAMES), ())
    assert dict(os.environ) == before


@pytest.mark.usefixtures("sync")
def test_a_server_assistant_run_in_environment_filters_its_env(three_environments, sight):
    run_command.run_in_environment(
        three_environments, "shop_sync", "dev", InOrderOrchestrator(), assistant_run=True
    )

    [env] = sight.env
    assert_sees_only(env, DEV_NAMES, (*STAGE_NAMES, *PROD_NAMES))
