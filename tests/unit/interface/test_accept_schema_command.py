import re
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fakes import RecordingSync, facts_with_types
from typer.testing import CliRunner

from adops.application.environment_warehouse import Opener
from adops.application.ports import (
    ResolvedConnection,
    ResolvedDuckDb,
    WarehouseLocked,
    WarehouseUnreachable,
)
from adops.domain.checks import SourceFacts
from adops.domain.heavy_read import HeavyFacts
from adops.domain.pii import PiiTreatment
from adops.domain.schema_snapshot import TableShape
from adops.infrastructure import environment_warehouse
from adops.infrastructure.adops_store import WarehouseSnapshotStore
from adops.infrastructure.warehouse_lock import DEFAULT_LOCK_TIMEOUT, warehouse_lock
from adops.interface import accept_schema_command, cli, run_command
from adops.interface.accept_schema_command import RecordExists
from adops.interface.run_command import BRANCH_WITH_ENV, ProjectFileError, load_project_records
from adops.interface.validate_command import validate_project

runner = CliRunner()

SENTINEL = "s3cr3t-accept-command-sentinel"

SETTINGS = """
environments:
  dev:
    warehouse: {type: postgres, host: localhost, port: 5433, database: w, user: w,
                password_env: ADOPS_TEST_WAREHOUSE_PASSWORD}
    sources:
      shop: {type: postgres, host: localhost, port: 5432, database: s, user: s,
             password_env: ADOPS_TEST_SHOP_PASSWORD}
  staging:
    warehouse: {type: postgres, host: staging, port: 5432, database: w, user: w,
                password_env: ADOPS_TEST_WAREHOUSE_PASSWORD}
    sources:
      shop: {type: postgres, host: staging, port: 5432, database: s, user: s,
             password_env: ADOPS_TEST_SHOP_PASSWORD}
"""

PIPELINE = """
name: shop_sync
steps:
  - name: sync_shop
    source: shop
    tables:
      - {name: customers, mode: full_refresh, primary_key: id}
      - {name: orders, mode: incremental, primary_key: id, cursor: updated_at}
"""

ORDERS = {"id": "integer", "amount": "numeric(10,2)", "updated_at": "timestamptz"}
WITH_CUSTOMER_ID = TableShape({**ORDERS, "customer_id": "integer"})

NOW = datetime(2026, 11, 23, 8, 0, 0, tzinfo=UTC)
RECORD_ID = "20261123T080000Z-shop_sync-orders"
RECORD_PATH = f"pipelines/accepted/{RECORD_ID}.yaml"
KEY = ("shop_sync", "shop", "orders")


@dataclass
class InMemorySnapshotStore:
    shapes: dict[tuple[str, str, str], TableShape] = field(default_factory=dict)
    warehouses: list[ResolvedConnection] = field(default_factory=list)
    saved_record_ids: list[str] = field(default_factory=list)
    treatments: dict[tuple[str, str, str], Mapping[str, PiiTreatment]] = field(default_factory=dict)

    def load(
        self, warehouse: ResolvedConnection, pipeline: str, source: str, table: str
    ) -> TableShape | None:
        return self.shapes.get((pipeline, source, table))

    def applied_record_ids(self, warehouse: ResolvedConnection) -> frozenset[str]:
        return frozenset()

    def load_treatments(
        self, warehouse: ResolvedConnection, pipeline: str, source: str, table: str
    ) -> Mapping[str, PiiTreatment] | None:
        return self.treatments.get((pipeline, source, table))

    def save(
        self,
        warehouse: ResolvedConnection,
        pipeline: str,
        source: str,
        table: str,
        shape: TableShape,
        *,
        applied_record_ids: Sequence[str] = (),
        treatments: Mapping[str, PiiTreatment] | None = None,
    ) -> None:
        self.warehouses.append(warehouse)
        self.saved_record_ids.extend(applied_record_ids)
        self.shapes[(pipeline, source, table)] = shape
        self.treatments[(pipeline, source, table)] = dict(treatments or {})


@dataclass(frozen=True)
class FixedClock:
    def now(self) -> datetime:
        return NOW


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(run_command, "build_clock", FixedClock)


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "adops.yaml").write_text(SETTINGS)
    (tmp_path / "pipelines").mkdir()
    (tmp_path / "pipelines" / "shop_sync.yaml").write_text(PIPELINE)
    monkeypatch.setenv("ADOPS_TEST_SHOP_PASSWORD", SENTINEL)
    monkeypatch.setenv("ADOPS_TEST_WAREHOUSE_PASSWORD", SENTINEL)
    return tmp_path


@pytest.fixture
def sync() -> RecordingSync:
    return RecordingSync(
        source_facts={"orders": facts_with_types(ORDERS)},
        fail_sync_of={"sync_shop": AssertionError("accept-schema must not copy data")},
    )


@pytest.fixture
def opened(warehouses, sync):
    warehouses.pieces.sync = sync
    return warehouses


@pytest.fixture
def store(opened):
    fake = InMemorySnapshotStore()
    opened.pieces.snapshots = fake
    return fake


@pytest.fixture
def real_warehouse(sync, monkeypatch):
    """The real Environment Warehouse, with only the Sync faked."""
    monkeypatch.setattr(environment_warehouse, "DltSync", lambda *_, **__: sync)


def snapshot_store(project: Path, environment: str, *, read_only: bool = False):
    return WarehouseSnapshotStore(project, "duckdb", environment=environment, read_only=read_only)


def invoke(project, *args, pipeline="shop_sync", table="orders"):
    return runner.invoke(
        cli.app, ["accept-schema", pipeline, table, "--project", str(project), *args]
    )


def assert_clean_failure(result):
    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert SENTINEL not in result.output


def record_files(project: Path) -> list[str]:
    return sorted(
        path.relative_to(project).as_posix()
        for path in (project / "pipelines" / "accepted").glob("*.yaml")
    )


@pytest.mark.usefixtures("sync")
def test_success_names_the_table_step_pipeline_and_environment(project, store, opened):
    result = invoke(project)

    assert result.exit_code == 0, result.output
    assert result.output.strip() == (
        "Accepted the current shape of orders (3 columns, Step sync_shop) "
        "for Pipeline shop_sync in Environment dev."
    )
    assert store.shapes == {KEY: TableShape(ORDERS)}
    assert record_files(project) == []
    assert SENTINEL not in result.output
    assert opened.calls == [("dev", None, Opener.PERSON)]
    assert opened.pieces.locks.timeouts == []


def test_success_names_the_columns_made_nullable(project, sync, store):
    store.shapes[KEY] = WITH_CUSTOMER_ID

    result = invoke(project)

    assert result.exit_code == 0, result.output
    assert sync.nullable == [("sync_shop", "orders", ("customer_id",))]
    assert result.output.splitlines()[1] == (
        "These columns are no longer in the Source and may now be NULL in the Warehouse: "
        "customer_id"
    )


def test_dev_writes_one_record_that_loads_and_validates(project, sync, store):
    store.shapes[KEY] = WITH_CUSTOMER_ID

    result = invoke(project)

    assert result.exit_code == 0, result.output
    assert record_files(project) == [RECORD_PATH]
    assert result.output.splitlines()[-1] == (
        f"Wrote accepted-change record {RECORD_PATH} (customer_id dropped). "
        "Commit it so stage and prod accept the change on their next run."
    )
    [record] = load_project_records(project)
    assert (record.id, record.pipeline, record.table) == (RECORD_ID, "shop_sync", "orders")
    assert [change.message for change in record.changes] == ["customer_id dropped"]
    assert validate_project(project, None).problems == []
    assert store.shapes[KEY] == TableShape(ORDERS)
    assert store.saved_record_ids == []


def test_dev_creates_the_missing_accepted_folder(project, sync, store):
    store.shapes[KEY] = WITH_CUSTOMER_ID
    assert not (project / "pipelines" / "accepted").exists()

    assert invoke(project).exit_code == 0

    assert (project / "pipelines" / "accepted").is_dir()
    assert record_files(project) == [RECORD_PATH]


def test_record_path_is_the_projects_even_from_another_folder(
    project, sync, store, tmp_path_factory, monkeypatch
):
    store.shapes[KEY] = WITH_CUSTOMER_ID
    monkeypatch.chdir(tmp_path_factory.mktemp("elsewhere"))

    assert invoke(project).exit_code == 0

    assert record_files(project) == [RECORD_PATH]
    assert not Path("pipelines").exists()


def test_second_run_on_the_same_change_prints_the_existing_record(project, sync, store):
    store.shapes[KEY] = WITH_CUSTOMER_ID
    assert invoke(project).exit_code == 0
    store.shapes[KEY] = WITH_CUSTOMER_ID

    result = invoke(project)

    assert result.exit_code == 0, result.output
    assert record_files(project) == [RECORD_PATH]
    assert result.output.splitlines()[-1] == (
        f"Already accepted by {RECORD_PATH}; no record written."
    )


CLASHING_RECORD = "pipeline: shop_sync\ntable: orders\nchanges:\n- amount dropped\n"


def test_record_name_clash_refuses_and_leaves_dev_unchanged(project, sync, store):
    store.shapes[KEY] = WITH_CUSTOMER_ID
    (project / "pipelines" / "accepted").mkdir()
    (project / RECORD_PATH).write_text(CLASHING_RECORD)

    result = invoke(project)

    assert_clean_failure(result)
    assert result.output.strip() == (
        f"{RECORD_PATH}: a record with this name already exists; nothing accepted"
    )
    assert (project / RECORD_PATH).read_text() == CLASHING_RECORD
    assert store.warehouses == []
    assert store.shapes[KEY] == WITH_CUSTOMER_ID
    assert sync.nullable == []


def test_record_exists_is_a_project_file_error():
    assert issubclass(RecordExists, ProjectFileError)


DASHED_PIPELINE = """
name: shop_sync
steps:
  - name: sync_shop
    source: shop
    tables:
      - {name: order-lines, mode: full_refresh, primary_key: id}
"""


def test_non_plain_table_is_refused_and_leaves_dev_unchanged(project, sync, store):
    (project / "pipelines" / "shop_sync.yaml").write_text(DASHED_PIPELINE)
    store.shapes[("shop_sync", "shop", "order-lines")] = WITH_CUSTOMER_ID
    sync.source_facts["order-lines"] = facts_with_types(ORDERS)

    result = invoke(project, table="order-lines")

    assert_clean_failure(result)
    assert result.output.strip() == (
        "order-lines: an accepted-change record needs a plain table name (a-z, 0-9, _)"
    )
    assert store.warehouses == []
    assert sync.nullable == []
    assert record_files(project) == []


def test_non_dev_environment_writes_only_the_record(project, sync, store, opened):
    store.shapes[KEY] = WITH_CUSTOMER_ID

    result = invoke(project, "--env", "staging")

    assert result.exit_code == 0, result.output
    assert result.output.strip() == (
        f"Wrote accepted-change record {RECORD_PATH} (customer_id dropped). "
        "Commit it so stage and prod accept the change on their next run."
    )
    assert record_files(project) == [RECORD_PATH]
    assert opened.calls == [("staging", None, Opener.PERSON)]
    assert opened.pieces.sync_calls == [("shop_sync", None)]
    assert opened.pieces.locks.timeouts == []
    assert store.warehouses == []
    assert store.saved_record_ids == []
    assert store.shapes[KEY] == WITH_CUSTOMER_ID
    assert sync.nullable == []
    assert [source.host for source in sync.sources] == ["staging"]


def test_non_dev_already_covered_writes_nothing(project, sync, store):
    store.shapes[KEY] = WITH_CUSTOMER_ID
    assert invoke(project, "--env", "staging").exit_code == 0

    result = invoke(project, "--env", "staging")

    assert result.exit_code == 0, result.output
    assert result.output.strip() == f"Already accepted by {RECORD_PATH}; no record written."
    assert record_files(project) == [RECORD_PATH]
    assert store.warehouses == []


@pytest.mark.parametrize(
    ("previous", "reason"),
    [
        (None, "no previous snapshot to compare with"),
        (TableShape(ORDERS), "no Breaking Change found"),
    ],
)
def test_non_dev_with_nothing_to_record_says_so(project, sync, store, previous, reason):
    if previous is not None:
        store.shapes[KEY] = previous

    result = invoke(project, "--env", "staging")

    assert result.exit_code == 0, result.output
    assert result.output.strip() == (
        f"Pipeline shop_sync, table orders in Environment staging: {reason}; no record written."
    )
    assert record_files(project) == []
    assert store.warehouses == []
    assert sync.nullable == []


def test_dotenv_supplies_secrets_the_shell_does_not_set(project, sync, store, monkeypatch):
    (project / ".env").write_text("ADOPS_TEST_SHOP_PASSWORD=from_dotenv\n")
    monkeypatch.delenv("ADOPS_TEST_SHOP_PASSWORD")

    assert invoke(project).exit_code == 0
    assert [source.password for source in sync.sources] == ["from_dotenv"]


@pytest.mark.usefixtures("sync", "store")
def test_unknown_table_is_a_validation_error(project):
    result = invoke(project, table="refunds")

    assert_clean_failure(result)
    assert result.output.strip() == "refunds: no Step in Pipeline shop_sync copies it"


@pytest.mark.usefixtures("sync", "store")
def test_unknown_environment_names_the_available_ones(project):
    result = invoke(project, "--env", "prod")

    assert_clean_failure(result)
    assert "available: dev, staging" in result.output


@pytest.mark.usefixtures("sync", "store")
def test_missing_secret_names_the_variable(project, monkeypatch):
    monkeypatch.delenv("ADOPS_TEST_SHOP_PASSWORD")

    result = invoke(project)

    assert_clean_failure(result)
    assert "ADOPS_TEST_SHOP_PASSWORD" in result.output


@pytest.mark.usefixtures("sync", "store")
def test_missing_pipeline_file_is_one_line(project):
    result = invoke(project, pipeline="nope")

    assert_clean_failure(result)
    assert result.output.strip() == "pipelines/nope.yaml: file not found"


@pytest.mark.usefixtures("store")
def test_table_missing_in_source_is_refused(project, opened):
    opened.pieces.sync.source_facts["orders"] = SourceFacts(False, frozenset())

    result = invoke(project)

    assert_clean_failure(result)
    assert result.output.strip() == (
        "Step sync_shop: orders not found in Source shop; nothing accepted"
    )


@pytest.mark.usefixtures("store")
def test_unexpected_error_shows_only_its_type(project, sync):
    sync.fail_preflight_of["sync_shop"] = RuntimeError(f"postgresql://u:{SENTINEL}@h/db")

    result = invoke(project)

    assert_clean_failure(result)
    assert result.output.strip() == "unexpected RuntimeError while accepting orders"
    assert "postgresql://" not in result.output


@pytest.mark.usefixtures("store")
def test_dev_reads_and_accepts_through_one_read_opening(project, opened):
    acceptance = accept_schema_command.accept_project_schema(project, "shop_sync", "orders", "dev")

    assert acceptance.accepted is not None
    assert acceptance.accepted.environment == "dev"
    assert opened.calls == [("dev", None, Opener.PERSON)]
    assert opened.pieces.sync_calls == [("shop_sync", None)]
    assert opened.pieces.locks.timeouts == []


DUCKDB_ENVIRONMENT = """
  ci:
    warehouse: {type: duckdb, path: missing/dir/wh.duckdb}
    sources:
      shop: {type: postgres, host: localhost, port: 5432, database: s, user: s,
             password_env: ADOPS_TEST_SHOP_PASSWORD}
"""


def test_ci_writes_only_the_record(project, sync, store, opened):
    (project / "adops.yaml").write_text(SETTINGS + DUCKDB_ENVIRONMENT)
    store.shapes[KEY] = WITH_CUSTOMER_ID

    result = invoke(project, "--env", "ci")

    assert result.exit_code == 0, result.output
    assert record_files(project) == [RECORD_PATH]
    assert opened.calls == [("ci", None, Opener.PERSON)]
    assert store.warehouses == []
    assert sync.nullable == []


@pytest.mark.usefixtures("real_warehouse")
def test_unopenable_duckdb_file_fails_with_the_dedicated_message(project):
    (project / "adops.yaml").write_text(SETTINGS + DUCKDB_ENVIRONMENT)
    (project / "missing" / "dir").mkdir(parents=True)
    (project / "missing" / "dir" / "wh.duckdb").write_text("not a duckdb file")

    result = invoke(project, "--env", "ci")

    assert_clean_failure(result)
    assert result.output.strip() == "Pipeline shop_sync, table orders: Warehouse is unreachable"
    for leaked in ("missing/dir", str(Path.home()), "IOException", "unexpected"):
        assert leaked not in result.output


STAGE_DUCKDB_SETTINGS = """
environments:
  dev:
    warehouse: {type: duckdb, path: dev.duckdb}
    sources:
      shop: {type: postgres, host: localhost, port: 5432, database: s, user: s,
             password_env: ADOPS_TEST_SHOP_PASSWORD}
  stage:
    warehouse: {type: duckdb, path: stage.duckdb}
    sources:
      shop: {type: postgres, host: localhost, port: 5432, database: s, user: s,
             password_env: ADOPS_TEST_SHOP_PASSWORD}
"""


@pytest.mark.usefixtures("real_warehouse")
def test_accept_schema_in_stage_reads_stages_snapshot_and_writes_only_the_record(project, sync):
    (project / "adops.yaml").write_text(STAGE_DUCKDB_SETTINGS)
    stage_shape = TableShape({**ORDERS, "stage_only": "text"})
    for environment, shape in (
        ("dev", TableShape({**ORDERS, "dev_only": "text"})),
        ("stage", stage_shape),
    ):
        snapshot_store(project, environment).save(
            ResolvedDuckDb(str(project / f"{environment}.duckdb")), *KEY, shape
        )
    stage_bytes = (project / "stage.duckdb").read_bytes()

    result = invoke(project, "--env", "stage")

    assert result.exit_code == 0, result.output
    assert record_files(project) == [RECORD_PATH]
    [record] = load_project_records(project)
    assert [change.message for change in record.changes] == ["stage_only dropped"]
    assert sync.nullable == []
    assert not (project / ".adops").exists()
    assert (project / "stage.duckdb").read_bytes() == stage_bytes
    stage = snapshot_store(project, "stage", read_only=True)
    warehouse = ResolvedDuckDb(str(project / "stage.duckdb"))
    assert stage.load(warehouse, *KEY) == stage_shape
    assert stage.applied_record_ids(warehouse) == frozenset()


BUSY = "Pipeline shop_sync, table orders: warehouse busy, try again later"
NOT_BUSY_TEXTS = ("Could not set lock on file", "unreachable", "gave up after 0 minutes")


@pytest.fixture
def stage_duckdb(project, real_warehouse):
    (project / "adops.yaml").write_text(STAGE_DUCKDB_SETTINGS)
    snapshot_store(project, "stage").save(
        ResolvedDuckDb("stage.duckdb"), *KEY, TableShape({**ORDERS, "stage_only": "text"})
    )
    return project


def hold_stage_lock(project: Path):
    return warehouse_lock(ResolvedDuckDb("stage.duckdb"), project, "stage", 0)


def assert_busy(result) -> None:
    assert_clean_failure(result)
    assert result.output.strip() == BUSY
    for text in NOT_BUSY_TEXTS:
        assert text not in result.output


def test_accept_schema_in_stage_while_a_run_holds_the_lock_is_busy(stage_duckdb):
    with hold_stage_lock(stage_duckdb):
        result = invoke(stage_duckdb, "--env", "stage")

    assert_busy(result)
    assert record_files(stage_duckdb) == []


def test_accept_schema_in_stage_while_another_process_holds_the_file_is_busy(
    stage_duckdb, duckdb_held_by_another_process
):
    with duckdb_held_by_another_process(stage_duckdb / "stage.duckdb"):
        result = invoke(stage_duckdb, "--env", "stage")

    assert_busy(result)
    assert not (stage_duckdb / "stage.duckdb.lock").exists()


def test_accept_schema_in_stage_on_a_free_file_creates_no_lock_file(stage_duckdb):
    before = sorted(path.name for path in stage_duckdb.iterdir())

    result = invoke(stage_duckdb, "--env", "stage")

    assert result.exit_code == 0, result.output
    assert sorted(path.name for path in stage_duckdb.iterdir()) == before
    assert record_files(stage_duckdb) == [RECORD_PATH]


def test_accept_schema_in_stage_releases_an_existing_lock_after_reading(stage_duckdb):
    with hold_stage_lock(stage_duckdb):
        pass

    result = invoke(stage_duckdb, "--env", "stage")

    assert result.exit_code == 0, result.output
    with hold_stage_lock(stage_duckdb):
        pass


@pytest.mark.usefixtures("real_warehouse")
@pytest.mark.parametrize(("args", "lock_calls"), [((), 0), (("--env", "stage"), 2)])
def test_only_a_non_dev_accept_schema_tries_the_warehouse_lock(
    project, monkeypatch, args, lock_calls
):
    (project / "adops.yaml").write_text(STAGE_DUCKDB_SETTINGS)
    for environment in ("dev", "stage"):
        snapshot_store(project, environment).save(
            ResolvedDuckDb(f"{environment}.duckdb"), *KEY, TableShape(ORDERS)
        )
        (project / f"{environment}.duckdb.lock").touch()
    calls: list[tuple[str, float]] = []

    @contextmanager
    def build_lock(warehouse, project_dir, environment, timeout):
        calls.append((environment, timeout))
        yield

    monkeypatch.setattr(environment_warehouse, "warehouse_lock", build_lock)

    result = invoke(project, *args)

    assert result.exit_code == 0, result.output
    assert calls == [("stage", 0)] * lock_calls


def test_a_busy_stage_refuses_with_one_line_and_writes_nothing(project, sync, store, opened):
    store.shapes[KEY] = WITH_CUSTOMER_ID
    opened.pieces.busy = True

    result = invoke(project, "--env", "staging")

    assert_clean_failure(result)
    assert result.output.strip() == BUSY
    assert record_files(project) == []
    assert not (project / "pipelines" / "accepted").exists()
    assert store.shapes == {KEY: WITH_CUSTOMER_ID}
    assert store.warehouses == []
    assert sync.sources == []


BRANCH_SETTINGS = (
    SETTINGS
    + """
  stage:
    warehouse: {type: postgres, host: stage-db, port: 5432, database: w, user: w,
                password_env: ADOPS_TEST_WAREHOUSE_PASSWORD}
    sources:
      shop: {type: postgres, host: stage-shop, port: 5432, database: s, user: s,
             password_env: ADOPS_TEST_SHOP_PASSWORD}
"""
)
BRANCH = "br_feat"


@dataclass
class MarkingSnapshotStore(InMemorySnapshotStore):
    locks: object = None

    def save(
        self, warehouse, pipeline, source, table, shape, *, applied_record_ids=(), treatments=None
    ):
        self.locks.mark("save")
        super().save(warehouse, pipeline, source, table, shape, treatments=treatments)


@dataclass
class BranchAdapters:
    sync: RecordingSync
    store: MarkingSnapshotStore
    opened: object


@pytest.fixture
def branch(project, opened, sync, locks):
    (project / "adops.yaml").write_text(BRANCH_SETTINGS)
    adapters = BranchAdapters(sync, MarkingSnapshotStore(locks=locks), opened)
    adapters.store.shapes[KEY] = WITH_CUSTOMER_ID
    opened.pieces.snapshots = adapters.store
    return adapters


def test_branch_saves_its_baseline_while_holding_stages_lock(project, branch, locks):
    result = invoke(project, "--branch", "feat")

    assert result.exit_code == 0, result.output
    assert locks.events == [("enter", "stage"), ("save",), ("exit", "stage")]
    assert locks.timeouts == [DEFAULT_LOCK_TIMEOUT]
    assert locks.pipelines == ["shop_sync"]
    assert [warehouse.host for warehouse in locks.warehouses] == ["stage-db"]
    assert branch.store.shapes == {KEY: TableShape(ORDERS)}


def test_branch_accepts_under_stages_lock_with_the_callers_wait(project, branch, locks):
    accepted = accept_schema_command.accept_branch_schema(
        project, "shop_sync", "orders", "feat", lock_timeout=12
    )

    assert accepted.environment == BRANCH
    assert branch.opened.calls == [(BRANCH, "feat", Opener.PERSON)]
    assert locks.events == [("enter", "stage"), ("save",), ("exit", "stage")]
    assert locks.timeouts == [12]
    assert locks.pipelines == ["shop_sync"]


def test_branch_uses_its_opening_and_stages_settings(project, branch):
    result = invoke(project, "--branch", "feat")

    assert result.exit_code == 0, result.output
    assert branch.opened.calls == [(BRANCH, "feat", Opener.PERSON)]
    assert branch.opened.pieces.sync_calls == [("shop_sync", None)]
    assert [source.host for source in branch.sync.sources] == ["stage-shop"]
    assert [warehouse.host for warehouse in branch.store.warehouses] == ["stage-db"]
    assert branch.sync.nullable == [("sync_shop", "orders", ("customer_id",))]
    assert result.output.splitlines() == [
        "Accepted the current shape of orders (3 columns, Step sync_shop) "
        f"for Pipeline shop_sync in Environment {BRANCH}.",
        "These columns are no longer in the Source and may now be NULL in the Warehouse: "
        "customer_id",
    ]
    assert SENTINEL not in result.output


def test_branch_name_is_normalised_like_a_branch_run(project, branch):
    result = invoke(project, "--branch", "Feat/Login")

    assert result.exit_code == 0, result.output
    assert [name for name, _, _ in branch.opened.calls] == ["br_feat_login"]


def test_branch_acceptance_writes_no_record(project, branch, monkeypatch):
    def no_record(*_):
        raise AssertionError("a Branch acceptance must not plan a record")

    monkeypatch.setattr(accept_schema_command, "plan_accepted_record", no_record)

    result = invoke(project, "--branch", "feat")

    assert result.exit_code == 0, result.output
    assert record_files(project) == []
    assert "record" not in result.output


def test_branch_waits_out_a_locked_stage_with_one_plain_line(project, branch, locks):
    locks.error = WarehouseLocked("stage", DEFAULT_LOCK_TIMEOUT)

    result = invoke(project, "--branch", "feat")

    assert_clean_failure(result)
    assert result.output == "Another run is using the stage Warehouse; gave up after 30 minutes.\n"
    assert branch.opened.pieces.sync_calls == []
    assert branch.store.warehouses == []


def test_branch_with_unreachable_warehouse_is_one_line(project, branch, locks):
    branch.sync.fail_preflight_of["sync_shop"] = WarehouseUnreachable()

    result = invoke(project, "--branch", "feat")

    assert_clean_failure(result)
    assert result.output == "Pipeline shop_sync, table orders: Warehouse is unreachable\n"
    assert locks.events == [("enter", "stage"), ("exit", "stage")]


@pytest.mark.usefixtures("sync", "store")
def test_branch_needs_a_stage_environment(project):
    result = invoke(project, "--branch", "feat")

    assert_clean_failure(result)
    assert "environments.stage" in result.output


def _error_text(output: str) -> str:
    return " ".join(re.sub(r"[│╭╮╰╯─]", " ", output).split())


@pytest.mark.usefixtures("branch")
def test_env_with_branch_is_refused_with_runs_message(project):
    result = invoke(project, "--branch", "feat", "--env", "stage")
    run = runner.invoke(
        cli.app,
        ["run", "shop_sync", "--project", str(project), "--branch", "feat", "--env", "stage"],
    )

    assert result.exit_code == run.exit_code == 2
    assert _error_text(BRANCH_WITH_ENV) in _error_text(result.output)
    assert _error_text(BRANCH_WITH_ENV) in _error_text(run.output)
    assert record_files(project) == []


def test_success_names_each_table_reloaded_for_a_pii_change(project, sync, store):
    hashed = PIPELINE.replace("cursor: updated_at}", "cursor: updated_at, pii: {amount: hash}}")
    (project / "pipelines" / "shop_sync.yaml").write_text(hashed)
    store.shapes[KEY] = TableShape(ORDERS)
    sync.reload_notes = ("Dropped an unfinished load: test",)

    result = invoke(project)

    assert result.exit_code == 0, result.output
    assert sync.reloaded == [("sync_shop", ("orders",))]
    assert result.output.splitlines() == [
        "Accepted the current shape of orders (3 columns, Step sync_shop) "
        "for Pipeline shop_sync in Environment dev.",
        "orders: reloaded from the Source because a pii change was accepted",
        "Dropped an unfinished load: test",
        f"Wrote accepted-change record {RECORD_PATH} (amount retyped (numeric(10, 2) -> text)). "
        "Commit it so stage and prod accept the change on their next run.",
    ]


HASHED_NOTE_PIPELINE = PIPELINE.replace(
    "      - {name: orders, mode: incremental, primary_key: id, cursor: updated_at}\n",
    "      - {name: orders, mode: incremental, primary_key: id, cursor: updated_at,\n"
    "         pii: {note: hash}}\n",
)
WITH_NOTE = {**ORDERS, "note": "text"}


def test_a_branch_accept_lists_a_table_reloaded_for_a_newly_hashed_text_column(project, branch):
    (project / "pipelines" / "shop_sync.yaml").write_text(HASHED_NOTE_PIPELINE)
    branch.sync.source_facts["orders"] = facts_with_types(WITH_NOTE)
    branch.store.shapes[KEY] = TableShape(WITH_NOTE)
    branch.store.treatments[KEY] = {}

    result = invoke(project, "--branch", "feat")

    assert result.exit_code == 0, result.output
    assert branch.sync.reloaded == [("sync_shop", ("orders",))]
    assert result.output.splitlines()[1:] == [
        "orders: reloaded from the Source because a pii change was accepted"
    ]
    assert branch.store.treatments[KEY] == {"note": PiiTreatment.HASH}


@pytest.mark.usefixtures("real_warehouse")
def test_a_stage_accept_of_a_newly_hashed_text_column_writes_nothing(project, sync):
    (project / "adops.yaml").write_text(STAGE_DUCKDB_SETTINGS)
    (project / "pipelines" / "shop_sync.yaml").write_text(HASHED_NOTE_PIPELINE)
    sync.source_facts["orders"] = facts_with_types(WITH_NOTE)
    snapshot_store(project, "stage").save(
        ResolvedDuckDb(str(project / "stage.duckdb")), *KEY, TableShape(WITH_NOTE)
    )
    stage_bytes = (project / "stage.duckdb").read_bytes()

    result = invoke(project, "--env", "stage")

    assert result.exit_code == 0, result.output
    assert sync.reloaded == []
    assert record_files(project) == []
    assert (project / "stage.duckdb").read_bytes() == stage_bytes


HASHED_AMOUNT_PIPELINE = PIPELINE.replace(
    "cursor: updated_at}", "cursor: updated_at, pii: {amount: hash}}"
)
BIG = HeavyFacts(rows=2_000_000, bytes=3_400_000_000, cursor_indexed=True)
REFUSED = (
    "Step sync_shop: Heavy Read refused. Once a person agrees to the read, put the heavy: line "
    "shown on the table in its Pipeline:\n"
    "  orders: 2,000,000 rows and 3.4 GB, limit 1,000,000 rows or 1.0 GB "
    "(reloaded whole because a pii change was accepted); it has no Heavy Approval; "
    "add: heavy: {reason: <why it may be read whole>, approved_at_size: 2000000 rows}\n"
    "Nothing was accepted and no table was changed. "
    "Run accept-schema again once the heavy: line is in place.\n"
)


def test_dev_refuses_an_unapproved_heavy_reload_before_writing_the_record(project, sync, store):
    (project / "pipelines" / "shop_sync.yaml").write_text(HASHED_AMOUNT_PIPELINE)
    store.shapes[KEY] = WITH_CUSTOMER_ID
    sync.heavy["orders"] = BIG

    result = invoke(project)

    assert_clean_failure(result)
    assert result.output == REFUSED
    assert not (project / "pipelines" / "accepted").exists()
    assert sync.nullable == []
    assert sync.reloaded == []
    assert store.warehouses == []
    assert store.shapes == {KEY: WITH_CUSTOMER_ID}
    assert store.treatments == {}


def test_dev_writes_the_record_and_reloads_once_the_heavy_read_is_approved(project, sync, store):
    approved = HASHED_AMOUNT_PIPELINE.replace(
        "pii: {amount: hash}}",
        "pii: {amount: hash},\n         heavy: {reason: small shop, approved_at_size: 2M rows}}",
    )
    (project / "pipelines" / "shop_sync.yaml").write_text(approved)
    store.shapes[KEY] = WITH_CUSTOMER_ID
    sync.heavy["orders"] = BIG

    result = invoke(project)

    assert result.exit_code == 0, result.output
    assert record_files(project) == [RECORD_PATH]
    assert sync.nullable == [("sync_shop", "orders", ("customer_id",))]
    assert sync.reloaded == [("sync_shop", ("orders",))]


def test_a_branch_refuses_an_unapproved_heavy_reload_and_gives_back_stages_lock(
    project, branch, locks
):
    (project / "pipelines" / "shop_sync.yaml").write_text(HASHED_AMOUNT_PIPELINE)
    branch.sync.heavy["orders"] = BIG

    result = invoke(project, "--branch", "feat")

    assert_clean_failure(result)
    assert result.output == REFUSED
    assert locks.events == [("enter", "stage"), ("exit", "stage")]
    assert not (project / "pipelines" / "accepted").exists()
    assert branch.sync.nullable == []
    assert branch.sync.reloaded == []
    assert branch.store.shapes == {KEY: WITH_CUSTOMER_ID}
    assert branch.store.treatments == {}


@pytest.mark.parametrize("environment", ["stage", "staging"])
def test_a_read_only_environment_records_an_unapproved_reload_without_measuring_it(
    project, sync, store, environment
):
    (project / "adops.yaml").write_text(BRANCH_SETTINGS)
    (project / "pipelines" / "shop_sync.yaml").write_text(HASHED_AMOUNT_PIPELINE)
    store.shapes[KEY] = WITH_CUSTOMER_ID
    sync.heavy["orders"] = BIG

    result = invoke(project, "--env", environment)

    assert result.exit_code == 0, result.output
    assert record_files(project) == [RECORD_PATH]
    assert sync.events == [("preflight", "sync_shop")]
    assert store.warehouses == []


COMMUNITY_SETTINGS = re.sub(
    r"      shop: \{type: postgres.*?\}\n",
    "      shop: {type: airbyte, connector: source-faker, version: 7.2.4}\n",
    SETTINGS,
    flags=re.DOTALL,
)
FULL_ORDERS = "mode: full_refresh, primary_key: id"
TEXT_KEY_ORDERS = {**ORDERS, "id": "text"}
KEY_RETYPE_LINES = [
    "orders: reloaded from the Source because its primary key was retyped (integer -> text)",
    f"Wrote accepted-change record {RECORD_PATH} (id retyped (integer -> text)). "
    "Commit it so stage and prod accept the change on their next run.",
    "Stage and prod reload orders from the Source when they apply this record, "
    "because its primary key was retyped.",
]


@pytest.fixture
def community_project(project, sync, store):
    (project / "adops.yaml").write_text(COMMUNITY_SETTINGS)
    (project / "pipelines" / "shop_sync.yaml").write_text(
        PIPELINE.replace("mode: incremental, primary_key: id, cursor: updated_at", FULL_ORDERS)
    )
    store.shapes[KEY] = TableShape(ORDERS)
    sync.source_facts["orders"] = facts_with_types(TEXT_KEY_ORDERS)
    return project


def test_a_community_key_retype_is_recorded_before_the_table_is_reloaded(
    community_project, sync, store
):
    record_reload = sync.drop_tables_for_reload
    records_at_reload: list[list[str]] = []

    def drop_tables_for_reload(step, tables, warehouse):
        records_at_reload.append(record_files(community_project))
        return record_reload(step, tables, warehouse)

    sync.drop_tables_for_reload = drop_tables_for_reload

    result = invoke(community_project)

    assert result.exit_code == 0, result.output
    assert records_at_reload == [[RECORD_PATH]]
    assert sync.reloaded == [("sync_shop", ("orders",))]
    assert result.output.splitlines() == [
        "Accepted the current shape of orders (3 columns, Step sync_shop) "
        "for Pipeline shop_sync in Environment dev.",
        *KEY_RETYPE_LINES,
    ]
    assert store.shapes[KEY] == TableShape(TEXT_KEY_ORDERS)


def test_a_covered_community_key_retype_still_reloads_dev_without_the_stage_line(
    community_project, sync, store
):
    assert invoke(community_project).exit_code == 0
    store.shapes[KEY] = TableShape(ORDERS)

    result = invoke(community_project)

    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[1:] == [
        KEY_RETYPE_LINES[0],
        f"Already accepted by {RECORD_PATH}; no record written.",
    ]
    assert sync.reloaded == [("sync_shop", ("orders",))] * 2


def test_a_stage_record_of_a_community_key_retype_says_stage_and_prod_reload(
    community_project, sync, store
):
    result = invoke(community_project, "--env", "staging")

    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == KEY_RETYPE_LINES[1:]
    assert sync.reloaded == []
    assert store.shapes[KEY] == TableShape(ORDERS)


def test_a_community_column_retype_that_is_not_the_key_prints_no_reload(
    community_project, sync, store
):
    sync.source_facts["orders"] = facts_with_types({**ORDERS, "amount": "text"})

    result = invoke(community_project)

    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "Accepted the current shape of orders (3 columns, Step sync_shop) "
        "for Pipeline shop_sync in Environment dev.",
        f"Wrote accepted-change record {RECORD_PATH} (amount retyped (numeric(10, 2) -> text)). "
        "Commit it so stage and prod accept the change on their next run.",
    ]
    assert sync.reloaded == []


def test_a_sql_key_retype_prints_no_reload(project, sync, store):
    store.shapes[KEY] = TableShape(ORDERS)
    sync.source_facts["orders"] = facts_with_types(TEXT_KEY_ORDERS)

    result = invoke(project)

    assert result.exit_code == 0, result.output
    assert "reload" not in result.output
    assert sync.reloaded == []
