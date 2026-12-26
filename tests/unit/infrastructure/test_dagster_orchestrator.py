import ast
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from dagster import DagsterInstance, DagsterRunStatus

import adops
from adops.application.ports import (
    LoadRecord,
    Orchestrator,
    ResolvedConnection,
    ResolvedWarehouse,
    ReverseSyncRead,
    RunPlan,
    RunResult,
    StepOutcome,
    StepStatus,
    SyncResult,
)
from adops.application.run_pipeline import InOrderOrchestrator, run_pipeline
from adops.domain.checks import LoadFacts, SourceFacts
from adops.domain.heavy_read import HeavyFacts
from adops.domain.pipeline import SyncStep
from adops.domain.reverse_sync import ReverseSyncStep
from adops.domain.reverse_sync_diff import Diff
from adops.domain.schema_snapshot import TableShape
from adops.infrastructure import dagster_orchestrator
from adops.infrastructure.dagster_orchestrator import (
    DagsterOrchestrator,
    JobCompileError,
    compile_job,
)
from adops.infrastructure.dagster_server import RELEASE_TAG
from adops.infrastructure.run_liveness import (
    ENVIRONMENT_TAG,
    LIVENESS_HELD,
    LIVENESS_TAG,
    hold_liveness_lock,
    probe_dead,
)

SOURCE_PASSWORD = "s3cr3t-dagster-source-sentinel"
WAREHOUSE_PASSWORD = "s3cr3t-dagster-warehouse-sentinel"
CURSOR_SENTINEL = "cursor-sentinel-2031"
SENTINELS = (SOURCE_PASSWORD, WAREHOUSE_PASSWORD, CURSOR_SENTINEL)
ENV = {"SHOP_DB_PASSWORD": SOURCE_PASSWORD, "WAREHOUSE_PASSWORD": WAREHOUSE_PASSWORD}
RELEASE = Path("/srv/adops/releases/4f2a9c1")

SETTINGS = """
environments:
  dev:
    warehouse:
      type: postgres
      host: localhost
      port: 5433
      database: warehouse
      user: adops
      password_env: WAREHOUSE_PASSWORD
    sources:
      shop:
        type: postgres
        host: localhost
        port: 5432
        database: shop
        user: shop
        password_env: SHOP_DB_PASSWORD
"""

PIPELINE = """
name: shop
steps:
  - name: customers
    source: shop
    tables:
      - name: customers
        mode: full_refresh
        primary_key: id
  - name: orders
    source: shop
    tables:
      - name: orders
        mode: incremental
        primary_key: id
        cursor: updated_at
      - name: order_items
        mode: full_refresh
        primary_key: id
        skip_checks:
          checks: [row_count_matches]
          reason: the Source table is appended to while it is copied
"""

COLUMNS = {
    "customers": frozenset({"id"}),
    "orders": frozenset({"id", "updated_at"}),
    "order_items": frozenset({"id"}),
}

EXPECTED_CHECKS = {
    "customers.source_tables_exist",
    "customers.source_not_empty",
    "customers.primary_key_unique",
    "customers.primary_key_not_null",
    "customers.row_count_matches",
    "orders.source_tables_exist",
    "orders.source_not_empty",
    "orders.primary_key_unique",
    "orders.primary_key_not_null",
    "orders.no_row_loss",
    "orders.cursor_not_backwards",
    "order_items.source_tables_exist",
    "order_items.source_not_empty",
    "order_items.primary_key_unique",
    "order_items.primary_key_not_null",
    "order_items.row_count_matches",
}


def load(**overrides: object) -> LoadFacts:
    values: dict[str, object] = {
        "warehouse_rows_before": 0,
        "warehouse_rows_after": 3,
        "duplicate_keys": 0,
        "null_keys": 0,
        "source_rows": 3,
    }
    values.update(overrides)
    return LoadFacts(**values)  # type: ignore[arg-type]


@dataclass
class RecordingSync:
    load_facts: dict[str, LoadFacts] = field(default_factory=dict)
    fail_preflight_of: dict[str, Exception] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)

    def heavy_facts(self, step, table, source, warehouse) -> HeavyFacts:
        return HeavyFacts(rows=1, bytes=1)

    def preflight(
        self,
        step: SyncStep,
        source: ResolvedConnection,
        warehouse: ResolvedWarehouse,
        batched: frozenset[str] = frozenset(),
    ) -> Mapping[str, SourceFacts]:
        self.calls.append(("preflight", step.name))
        if step.name in self.fail_preflight_of:
            raise self.fail_preflight_of[step.name]
        return {
            t.name: SourceFacts(table_exists=True, columns=COLUMNS[t.name]) for t in step.tables
        }

    def sync(
        self,
        step: SyncStep,
        source: ResolvedConnection,
        warehouse: ResolvedConnection,
        staged: frozenset[str],
    ) -> SyncResult:
        self.calls.append(("sync", step.name))
        facts = {t.name: self.load_facts.get(t.name, load()) for t in step.tables}
        return SyncResult({n: f.warehouse_rows_after for n, f in facts.items()}, facts)

    def swap(
        self, step: SyncStep, warehouse: ResolvedConnection, staged: frozenset[str]
    ) -> tuple[str, ...]:
        self.calls.append(("swap", step.name))
        return ()

    def discard(
        self, step: SyncStep, warehouse: ResolvedConnection, staged: frozenset[str]
    ) -> None:
        self.calls.append(("discard", step.name))


def cursor_facts() -> dict[str, LoadFacts]:
    return {
        "orders": load(
            warehouse_rows_before=3,
            warehouse_rows_after=5,
            cursor_max_before=CURSOR_SENTINEL,
            cursor_max_after=CURSOR_SENTINEL,
        )
    }


@dataclass
class FakeSnapshotStore:
    shapes: dict[tuple[str, str, str], TableShape] = field(default_factory=dict)

    def load(
        self, warehouse: ResolvedConnection, pipeline: str, source: str, table: str
    ) -> TableShape | None:
        return self.shapes.get((pipeline, source, table))

    def load_treatments(
        self, warehouse: ResolvedConnection, pipeline: str, source: str, table: str
    ) -> None:
        return None

    def save(
        self,
        warehouse: ResolvedConnection,
        pipeline: str,
        source: str,
        table: str,
        shape: TableShape,
        *,
        applied_record_ids: Sequence[str] = (),
        treatments: object = None,
    ) -> None:
        self.shapes[(pipeline, source, table)] = shape


class FixedClock:
    def now(self) -> datetime:
        return datetime(2026, 11, 18, tzinfo=UTC)


def run(sync: RecordingSync, orchestrator: Orchestrator | None = None) -> RunResult:
    return run_pipeline(
        PIPELINE,
        SETTINGS,
        "dev",
        ENV,
        sync,
        FakeSnapshotStore(),
        FixedClock(),
        orchestrator or DagsterOrchestrator(RELEASE),
    )


@pytest.fixture(autouse=True)
def dagster_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "dagster_home"
    home.mkdir()
    monkeypatch.setenv("DAGSTER_HOME", str(home))
    return home


def only_run_id() -> str:
    with DagsterInstance.get() as instance:
        (run,) = instance.get_runs()
        return run.run_id


def stored_texts(run_id: str) -> list[str]:
    with DagsterInstance.get() as instance:
        stored = instance.get_run_by_id(run_id)
        assert stored is not None
        return [str(stored.run_config), str(stored.tags)] + [
            str(record) for record in instance.all_logs(run_id)
        ]


def stored_check_metadata(run_id: str) -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    with DagsterInstance.get() as instance:
        records = instance.all_logs(run_id)
    for record in records:
        event = record.dagster_event
        if event is None:
            continue
        if event.is_successful_output:
            metadata = event.step_output_data.metadata
        elif event.is_step_failure and event.step_failure_data.user_failure_data:
            metadata = event.step_failure_data.user_failure_data.metadata
        else:
            continue
        found.update({key: value.value for key, value in metadata.items()})
    return found


@dataclass(frozen=True)
class NamedTask:
    name: str

    def __call__(self, sync: object) -> StepOutcome:
        return StepOutcome((), {})


def test_dagster_orchestrator_is_an_orchestrator():
    assert isinstance(DagsterOrchestrator(RELEASE), Orchestrator)


def test_each_run_is_tagged_with_the_release_folder_it_reads():
    run(RecordingSync())

    with DagsterInstance.get() as instance:
        stored = instance.get_run_by_id(only_run_id())
    assert stored is not None
    assert stored.tags[RELEASE_TAG] == str(RELEASE)


def test_compiled_job_has_one_op_per_step_chained_in_pipeline_order():
    plan = RunPlan("shop", "dev", (NamedTask("customers"), NamedTask("orders"), NamedTask("items")))

    job = compile_job(plan, RecordingSync())

    assert job.name == "shop"
    assert job.graph.node_names() == ["customers", "orders", "items"]
    upstream = {
        name: [
            out.node_name
            for out in job.graph.dependency_structure.all_upstream_outputs_from_node(name)
        ]
        for name in job.graph.node_names()
    }
    assert upstream == {"customers": [], "orders": ["customers"], "items": ["orders"]}


@pytest.mark.parametrize(
    ("pipeline", "step", "bad"),
    [
        ("shop", "order-items", "order-items"),
        ("my-shop", "orders", "my-shop"),
        ("shop", "input", "input"),
    ],
)
def test_name_dagster_rejects_is_a_clear_compile_error(pipeline: str, step: str, bad: str):
    plan = RunPlan(pipeline, "dev", (NamedTask(step),))

    with pytest.raises(JobCompileError, match=f'Pipeline {pipeline}: "{bad}" is not a valid name'):
        compile_job(plan, RecordingSync())


def test_healthy_run_passes_every_step_and_is_recorded_in_dagster_home():
    sync = RecordingSync()

    result = run(sync)

    assert result.succeeded
    assert [(s.name, s.status) for s in result.steps] == [
        ("customers", StepStatus.PASSED),
        ("orders", StepStatus.PASSED),
    ]
    assert result.steps[1].rows_loaded == {"orders": 3, "order_items": 3}
    with DagsterInstance.get() as instance:
        (stored,) = instance.get_runs()
    assert stored.job_name == "shop"
    assert stored.status is DagsterRunStatus.SUCCESS


def test_failing_first_step_skips_the_rest_with_the_sanitized_error():
    sync = RecordingSync(fail_preflight_of={"customers": ConnectionError("connection refused")})

    result = run(sync)

    assert sync.calls == [("preflight", "customers")]
    assert [(s.name, s.status) for s in result.steps] == [
        ("customers", StepStatus.FAILED),
        ("orders", StepStatus.SKIPPED),
    ]
    error = result.steps[0].error or ""
    assert error == "Step customers: ConnectionError: connection refused"
    assert "dagster._core" not in error
    assert "Traceback" not in error
    with DagsterInstance.get() as instance:
        (stored,) = instance.get_runs()
    assert stored.status is DagsterRunStatus.FAILURE


def test_failing_run_prints_nothing_but_keeps_its_events(capfd: pytest.CaptureFixture[str]):
    sync = RecordingSync(fail_preflight_of={"customers": ConnectionError("connection refused")})

    run(sync)

    printed = "".join(capfd.readouterr())
    assert " - dagster - " not in printed
    assert "Stack Trace" not in printed
    with DagsterInstance.get() as instance:
        (stored,) = instance.get_runs()
        events = instance.all_logs(stored.run_id)
    assert any(event.dagster_event and event.dagster_event.is_step_failure for event in events)


def test_execute_returns_a_result_instead_of_raising(monkeypatch: pytest.MonkeyPatch):
    seen: list[bool] = []
    original = dagster_orchestrator.JobDefinition.execute_in_process

    def spy(self, *args, **kwargs):
        seen.append(kwargs["raise_on_error"])
        return original(self, *args, **kwargs)

    monkeypatch.setattr(dagster_orchestrator.JobDefinition, "execute_in_process", spy)

    result = run(RecordingSync(fail_preflight_of={"customers": RuntimeError("boom")}))

    assert seen == [False]
    assert not result.succeeded


@pytest.mark.parametrize(
    "fail_preflight_of",
    [{}, {"customers": RuntimeError(f"auth failed for password={SOURCE_PASSWORD}")}],
    ids=["success", "failing-first-step"],
)
def test_no_secret_or_cursor_value_reaches_dagster_storage(
    fail_preflight_of: dict[str, Exception], dagster_home: Path
):
    result = run(RecordingSync(load_facts=cursor_facts(), fail_preflight_of=fail_preflight_of))

    assert result.succeeded is not fail_preflight_of
    run_id = only_run_id()
    texts = stored_texts(run_id) + [str(stored_check_metadata(run_id))]
    files = [path.read_bytes() for path in dagster_home.rglob("*") if path.is_file()]
    assert files
    for secret in SENTINELS:
        assert all(secret not in text for text in texts)
        assert all(secret.encode() not in content for content in files)


def test_every_check_result_is_stored_as_op_metadata_on_success():
    run(RecordingSync())

    metadata = stored_check_metadata(only_run_id())

    assert set(metadata) == EXPECTED_CHECKS
    statuses = {key: entry["status"] for key, entry in metadata.items()}
    assert statuses.pop("order_items.row_count_matches") == "skipped"
    assert set(statuses.values()) == {"pass"}
    assert metadata["customers.primary_key_unique"] == {
        "check": "primary_key_unique",
        "table": "customers",
        "status": "pass",
        "message": "customers: primary_key_unique passed",
    }


def test_skipped_check_metadata_carries_its_reason():
    run(RecordingSync())

    entry = stored_check_metadata(only_run_id())["order_items.row_count_matches"]

    assert entry["status"] == "skipped"
    assert "the Source table is appended to while it is copied" in entry["message"]


def test_failed_check_is_stored_and_stops_later_steps():
    sync = RecordingSync(load_facts={"customers": load(duplicate_keys=2)})

    result = run(sync)

    assert [(s.name, s.status) for s in result.steps] == [
        ("customers", StepStatus.CHECK_FAILED),
        ("orders", StepStatus.SKIPPED),
    ]
    assert ("preflight", "orders") not in sync.calls
    metadata = stored_check_metadata(only_run_id())
    assert metadata["customers.primary_key_unique"]["status"] == "fail"
    assert metadata["customers.primary_key_unique"]["message"] == (
        "customers: primary_key_unique failed — 2 duplicate primary key values in the Warehouse"
    )
    assert not any(key.startswith("orders.") for key in metadata)


@pytest.mark.parametrize(
    "make_sync",
    [
        lambda: RecordingSync(load_facts=cursor_facts()),
        lambda: RecordingSync(load_facts={"customers": load(duplicate_keys=2)}),
        lambda: RecordingSync(load_facts={"order_items": load(null_keys=1)}),
        lambda: RecordingSync(fail_preflight_of={"orders": TimeoutError("timed out")}),
    ],
    ids=["healthy", "check-failed-first", "check-failed-last", "sync-failed"],
)
def test_result_matches_the_in_order_orchestrator(make_sync):
    assert run(make_sync()) == run(make_sync(), InOrderOrchestrator())


def test_unexpected_error_fails_the_step_without_its_message(dagster_home: Path):
    sync = RecordingSync(
        load_facts={
            "orders": load(
                warehouse_rows_before=3, cursor_max_before=SOURCE_PASSWORD, cursor_max_after=7
            )
        }
    )

    result = run(sync)

    assert [(s.name, s.status, s.error) for s in result.steps] == [
        ("customers", StepStatus.PASSED, None),
        ("orders", StepStatus.FAILED, "Step orders: unexpected TypeError"),
    ]
    for content in (p.read_bytes() for p in dagster_home.rglob("*") if p.is_file()):
        assert SOURCE_PASSWORD.encode() not in content


TARGET_PASSWORD = "s3cr3t-dagster-target-sentinel"
KEY_SENTINEL = "key-sentinel-4417"

REVERSE_SETTINGS = """
environments:
  dev:
    warehouse:
      type: duckdb
      path: dev.duckdb
    sources: {}
  stage:
    warehouse:
      type: duckdb
      path: stage.duckdb
    sources: {}
    targets:
      crm:
        type: postgres
        host: crm.internal
        port: 5440
        database: crm
        user: crm_writer
        password_env: CRM_TARGET_PASSWORD
"""

REVERSE_PIPELINE = """
name: crm_push
steps:
  - type: reverse_sync
    name: push_stats
    model: customer_stats
    target: crm
    target_table: customer_stats
    key: customer_id
    mapping:
      order_count: orders
"""


@dataclass
class KeySentinelReverseSync:
    applied: list[Diff] = field(default_factory=list)

    def read(
        self, step: ReverseSyncStep, warehouse: ResolvedWarehouse, target: ResolvedConnection
    ) -> ReverseSyncRead:
        return ReverseSyncRead(
            result_rows=({"customer_id": KEY_SENTINEL, "order_count": 1},),
            target_rows=(),
            target_table_exists=True,
            missing_target_columns=(),
            duplicate_keys=0,
            null_keys=0,
        )

    def apply(self, step: ReverseSyncStep, target: ResolvedConnection, diff: Diff) -> None:
        self.applied.append(diff)


def test_no_target_password_or_preview_key_reaches_dagster_storage(dagster_home: Path):
    engine = KeySentinelReverseSync()

    result = run_pipeline(
        REVERSE_PIPELINE,
        REVERSE_SETTINGS,
        "stage",
        {"CRM_TARGET_PASSWORD": TARGET_PASSWORD},
        RecordingSync(),
        FakeSnapshotStore(),
        FixedClock(),
        DagsterOrchestrator(RELEASE),
        reverse_sync=engine,
    )

    preview = result.steps[0].preview
    assert result.succeeded and len(engine.applied) == 1
    assert preview is not None and preview.sample.inserts == (KEY_SENTINEL,)
    run_id = only_run_id()
    texts = stored_texts(run_id) + [str(stored_check_metadata(run_id))]
    files = [path.read_bytes() for path in dagster_home.rglob("*") if path.is_file()]
    for sentinel in (TARGET_PASSWORD, KEY_SENTINEL):
        assert all(sentinel not in text for text in texts)
        assert all(sentinel.encode() not in content for content in files)


def test_without_dagster_home_an_ephemeral_instance_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    workdir = tmp_path / "project"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    monkeypatch.delenv("DAGSTER_HOME")
    ephemeral_calls: list[None] = []
    original = dagster_orchestrator.DagsterInstance.ephemeral

    def spy(*args, **kwargs):
        ephemeral_calls.append(None)
        return original(*args, **kwargs)

    monkeypatch.setattr(dagster_orchestrator.DagsterInstance, "ephemeral", spy)

    result = run(RecordingSync())

    assert result.succeeded
    assert ephemeral_calls == [None]
    assert list(workdir.iterdir()) == []


def test_execute_does_not_change_the_environment():
    before = dict(os.environ)

    run(RecordingSync())

    assert dict(os.environ) == before


def test_only_the_dagster_adapter_imports_dagster():
    package = Path(adops.__file__).parent
    importers = set()
    for source in package.rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_text())):
            names = (
                [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            if any(name.split(".")[0] == "dagster" for name in names):
                importers.add(source.relative_to(package).as_posix())

    assert importers == {
        "infrastructure/dagster_orchestrator.py",
        "infrastructure/dagster_server.py",
    }


@dataclass
class TickingClock:
    moment: datetime = datetime(2026, 11, 29, tzinfo=UTC)

    def now(self) -> datetime:
        self.moment += timedelta(seconds=1)
        return self.moment


@dataclass
class KeptLoadHistory:
    records: list[LoadRecord] = field(default_factory=list)

    def record(self, records) -> None:
        self.records += records


def recorded_loads(orchestrator: Orchestrator) -> list[LoadRecord]:
    history = KeptLoadHistory()
    run_pipeline(
        PIPELINE,
        SETTINGS + SETTINGS.split("environments:\n")[1].replace("  dev:\n", "  stage:\n"),
        "stage",
        ENV,
        RecordingSync(),
        FakeSnapshotStore(),
        TickingClock(),
        orchestrator,
        load_history=history,
    )
    return history.records


def test_load_records_are_timed_the_same_under_dagster_and_in_order():
    dagster = recorded_loads(DagsterOrchestrator(RELEASE))
    in_order = recorded_loads(InOrderOrchestrator())

    assert all(r.started_at is not None and r.started_at < r.finished_at for r in dagster)
    assert [replace(r, run_id="") for r in dagster] == [replace(r, run_id="") for r in in_order]
    assert [(r.step, r.table) for r in dagster] == [
        ("customers", "customers"),
        ("orders", "orders"),
        ("orders", "order_items"),
    ]


LIVENESS_SECRET = "s3cr3t-liveness-orchestrator-sentinel"
UNREACHABLE_HOST = "liveness-host.invalid"
UNREACHABLE_DSN = f"postgresql://liveness_user:{LIVENESS_SECRET}@{UNREACHABLE_HOST}:1/liveness_db"


@pytest.fixture
def postgres_dagster(postgres_warehouse, dagster_home: Path) -> str:
    """Dagster run storage in the test Postgres, as on a Server."""
    db = postgres_warehouse.connection
    (dagster_home / "dagster.yaml").write_text(
        "storage:\n  postgres:\n    postgres_db:\n"
        f"      username: {db.user}\n      password: {db.password}\n"
        f"      hostname: {db.host}\n      port: {db.port}\n      db_name: {db.database}\n"
    )
    return postgres_warehouse.dsn


@pytest.fixture
def run_ids(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    made: list[str] = []
    real = dagster_orchestrator.make_new_run_id

    def spy() -> str:
        made.append(real())
        return made[-1]

    monkeypatch.setattr(dagster_orchestrator, "make_new_run_id", spy)
    return made


@dataclass(frozen=True)
class ProbingTask:
    """A Step that, while the run is going, asks whether the run reads as dead."""

    dsn: str
    run_ids: list[str]
    seen: list[bool] = field(default_factory=list)
    name: str = "probe"

    def __call__(self, sync: object) -> StepOutcome:
        with probe_dead(self.dsn, self.run_ids[-1]) as dead:
            self.seen.append(dead)
        return StepOutcome((), {})


def stored_run(run_id: str):
    with DagsterInstance.get() as instance:
        stored = instance.get_run_by_id(run_id)
    assert stored is not None
    return stored


def test_a_run_holds_its_liveness_lock_from_start_until_it_is_finished(
    postgres_dagster: str, run_ids: list[str]
):
    task = ProbingTask(postgres_dagster, run_ids)
    statuses_at_release: list[DagsterRunStatus] = []

    @contextmanager
    def lock_then_report(dsn: str, run_id: str) -> Iterator[None]:
        with hold_liveness_lock(dsn, run_id):
            yield
            statuses_at_release.append(stored_run(run_id).status)

    result = DagsterOrchestrator(RELEASE, lock_then_report).execute(
        RunPlan("shop", "stage", (task,)), RecordingSync()
    )

    (run_id,) = run_ids
    assert result.succeeded
    assert task.seen == [False]
    assert statuses_at_release == [DagsterRunStatus.SUCCESS]
    with probe_dead(postgres_dagster, run_id) as dead:
        assert dead is True
    stored = stored_run(run_id)
    assert stored.run_id == run_id
    assert stored.tags[LIVENESS_TAG] == LIVENESS_HELD
    assert stored.tags[ENVIRONMENT_TAG] == "stage"
    assert stored.tags[RELEASE_TAG] == str(RELEASE)


def test_the_environment_tag_is_the_runs_environment_not_the_servers(
    postgres_dagster: str, run_ids: list[str], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ADOPS_ENVIRONMENT", "prod")

    run(RecordingSync())

    stored = stored_run(run_ids[-1])
    assert stored.tags[ENVIRONMENT_TAG] == "dev"
    assert stored.tags[LIVENESS_TAG] == LIVENESS_HELD


def test_without_postgres_run_storage_the_run_takes_no_liveness_lock():
    opened: list[str] = []

    def never(dsn: str, run_id: str):
        opened.append(run_id)
        raise AssertionError("a liveness lock was opened")

    result = run(RecordingSync(), DagsterOrchestrator(RELEASE, never))

    stored = stored_run(only_run_id())
    assert result.succeeded
    assert opened == []
    assert LIVENESS_TAG not in stored.tags
    assert stored.tags[ENVIRONMENT_TAG] == "dev"


def test_an_unreachable_liveness_database_runs_untagged_and_prints_nothing_secret(
    postgres_dagster: str, run_ids: list[str], capfd: pytest.CaptureFixture[str]
):
    def unreachable(dsn: str, run_id: str):
        return hold_liveness_lock(UNREACHABLE_DSN, run_id)

    result = run(RecordingSync(), DagsterOrchestrator(RELEASE, unreachable))

    stored = stored_run(run_ids[-1])
    assert result.succeeded
    assert LIVENESS_TAG not in stored.tags
    output = "".join(capfd.readouterr())
    for detail in (LIVENESS_SECRET, UNREACHABLE_HOST, "postgresql://"):
        assert detail not in output
        assert detail not in str(stored.tags)
