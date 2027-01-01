import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from conftest import PostgresWarehouse

from adops.application.environment_warehouse import Opener, SyncRewind
from adops.application.pii_plan import PiiPlan
from adops.application.ports import (
    ResolvedConnection,
    ResolvedDuckDb,
    WarehouseBusy,
    WarehouseLocked,
    WarehouseUnreachable,
)
from adops.domain.branch_environment import SchemaLayout, read_layout
from adops.domain.deploy_rerun import DeployState
from adops.domain.environment import ProjectSettings
from adops.domain.freshness import AlertedState
from adops.domain.loader import load_pipeline
from adops.domain.pii import PiiTreatment
from adops.domain.schema_snapshot import TableShape
from adops.domain.warehouse_identity import warehouse_identity
from adops.infrastructure import environment_warehouse as module
from adops.infrastructure.adops_store import ReadOnlySnapshotStoreError
from adops.infrastructure.community_feed import CommunityFeed
from adops.infrastructure.dbt_transform import PROFILE, DbtTransform, LockedTransform
from adops.infrastructure.dlt_state_folder import IDENTITY_FILE
from adops.infrastructure.dlt_sync import CursorRewind, DltSync
from adops.infrastructure.environment_warehouse import ProjectEnvironmentWarehouse
from adops.infrastructure.warehouse_lock import (
    DEFAULT_LOCK_TIMEOUT,
    HeldLock,
    dbt_lock,
    warehouse_lock_file,
)
from adops.infrastructure.warehouse_schemas import WarehouseSchemaAdmin

WAREHOUSE_PASSWORD = "ADOPS_TEST_EW_WAREHOUSE_PASSWORD"
SHOP = {
    "type": "postgres",
    "host": "unused",
    "port": 5432,
    "database": "s",
    "user": "s",
    "password_env": "ADOPS_TEST_EW_SHOP_PASSWORD",
}
ENVIRONMENTS = ("dev", "stage", "prod")
SYNC_ONLY = """
name: {name}
steps:
  - name: sync_shop
    source: shop
    tables:
      - {{name: customers, mode: full_refresh, primary_key: id}}
"""
TRANSFORM_STEP = """
  - name: transform_shop
    type: transform
    project: dbt
"""
BRANCH_PIPELINE = """
name: shop_sync
steps:
  - name: sync_shop
    source: shop
    tables:
      - {name: customers, mode: full_refresh, primary_key: id}
  - name: push_before
    type: reverse_sync
    model: customer_stats
    target: crm
    target_table: customer_stats
    key: customer_id
    mapping:
      order_count: orders
  - name: transform_first
    type: transform
    project: dbt
  - name: sync_shop_again
    source: shop
    tables:
      - {name: orders, mode: full_refresh, primary_key: id}
  - name: transform_second
    type: transform
    project: dbt
  - name: push_after
    type: reverse_sync
    model: customer_stats
    target: crm
    target_table: customer_stats
    key: customer_id
    mapping:
      order_count: orders
"""
SHAPE = TableShape({"id": "bigint"})
HOLD_FLOCK = (
    "import fcntl, sys; f = open(sys.argv[1], 'ab'); fcntl.flock(f, fcntl.LOCK_EX);"
    " print('locked', flush=True); sys.stdin.read()"
)

FIRST_SEEN = datetime(2026, 1, 1, tzinfo=UTC)


def sync_only(name: str = "shop_sync"):
    return load_pipeline(SYNC_ONLY.format(name=name))


def with_transform(name: str = "shop_sync"):
    return load_pipeline(SYNC_ONLY.format(name=name) + TRANSFORM_STEP)


def duckdb_settings(**paths: str) -> ProjectSettings:
    return ProjectSettings.model_validate(
        {
            "environments": {
                name: {
                    "warehouse": {"type": "duckdb", "path": paths.get(name, f"{name}.duckdb")},
                    "sources": {"shop": SHOP},
                }
                for name in ENVIRONMENTS
            }
        }
    )


def postgres_settings(connection: ResolvedConnection) -> ProjectSettings:
    warehouse = {
        "type": "postgres",
        "host": connection.host,
        "port": connection.port,
        "database": connection.database,
        "user": connection.user,
        "password_env": WAREHOUSE_PASSWORD,
    }
    return ProjectSettings.model_validate(
        {
            "environments": {
                name: {"warehouse": warehouse, "sources": {"shop": SHOP}} for name in ENVIRONMENTS
            }
        }
    )


def identity_of(environment: str) -> str:
    return warehouse_identity(duckdb_settings().environments[environment].warehouse)


@pytest.fixture
def duckdb_opening(tmp_path) -> Callable[..., ProjectEnvironmentWarehouse]:
    def opening(
        environment: str = "stage",
        branch: str | None = None,
        opener: Opener = Opener.PERSON,
        **paths: str,
    ):
        return ProjectEnvironmentWarehouse(
            tmp_path, duckdb_settings(**paths), environment, branch, opener, env={}
        )

    return opening


@pytest.fixture
def postgres_opening(
    tmp_path, postgres_warehouse: PostgresWarehouse
) -> Callable[..., ProjectEnvironmentWarehouse]:
    env = {WAREHOUSE_PASSWORD: postgres_warehouse.connection.password}
    settings = postgres_settings(postgres_warehouse.connection)

    def opening(
        environment: str = "stage", branch: str | None = None, opener: Opener = Opener.PERSON
    ):
        return ProjectEnvironmentWarehouse(tmp_path, settings, environment, branch, opener, env=env)

    return opening


@contextmanager
def flock_held_by_another_process(path: Path) -> Iterator[None]:
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_FLOCK, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"
        yield
    finally:
        holder.kill()
        holder.wait()


def recording(calls: list[tuple], name: str, real: Callable[..., AbstractContextManager]):
    @contextmanager
    def record(*args, **kwargs) -> Iterator:
        calls.append((name, args, kwargs))
        with real(*args, **kwargs) as held:
            calls.append((f"{name} held",))
            yield held

    return record


def test_the_opener_names_a_person_the_server_or_the_assistant(tmp_path):
    assert sorted(o.name for o in Opener) == ["ASSISTANT", "PERSON", "SERVER"]
    opened = ProjectEnvironmentWarehouse(
        tmp_path, duckdb_settings(), "dev", opener=Opener.SERVER, env={}
    )
    assert opened.opener is Opener.SERVER
    assert ProjectEnvironmentWarehouse(tmp_path, duckdb_settings(), "dev", env={}).opener is (
        Opener.PERSON
    )


def test_a_duckdb_run_holds_the_file_lock_and_a_second_run_does_not_wait(duckdb_opening):
    opening = duckdb_opening("stage")
    with opening.for_run(sync_only()) as run:
        assert run.environment == "stage"
        with pytest.raises(WarehouseLocked), opening.for_run(sync_only("other"), 0):
            pass
    with opening.for_run(sync_only(), 0):
        pass


def test_a_run_waits_thirty_minutes_unless_told_otherwise(duckdb_opening, monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(module, "warehouse_lock", recording(calls, "lock", module.warehouse_lock))

    with duckdb_opening("stage").for_run(sync_only()):
        pass

    [(_, args, kwargs), _] = calls
    assert DEFAULT_LOCK_TIMEOUT == 30 * 60
    assert args[2:] == ("stage", DEFAULT_LOCK_TIMEOUT)
    assert kwargs == {"pipeline": "shop_sync"}


def test_postgres_runs_of_one_pipeline_exclude_each_other_but_not_other_pipelines(
    postgres_opening,
):
    opening = postgres_opening("stage")
    with opening.for_run(sync_only("shop_sync"), 0):
        with pytest.raises(WarehouseLocked), opening.for_run(sync_only("shop_sync"), 0):
            pass
        with opening.for_run(sync_only("crm_sync"), 0) as other:
            assert other.environment == "stage"


def test_a_run_that_does_not_wait_refuses_a_busy_dbt_lock_only_with_a_transform(
    postgres_opening, postgres_warehouse
):
    opening = postgres_opening("stage")
    with dbt_lock(postgres_warehouse.connection, 0, environment="stage"):
        with pytest.raises(WarehouseLocked), opening.for_run(with_transform(), 0):
            pass
        with opening.for_run(sync_only(), 0):
            pass
        with opening.for_run(with_transform(), 1):
            pass
    with opening.for_run(with_transform(), 0):
        pass


def test_the_dbt_lock_is_probed_after_the_pipeline_lock(postgres_opening, monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(
        module, "warehouse_lock", recording(calls, "pipeline", module.warehouse_lock)
    )
    monkeypatch.setattr(module, "dbt_lock", recording(calls, "dbt", module.dbt_lock))

    with postgres_opening("stage").for_run(with_transform(), 0):
        pass

    assert [call[0] for call in calls] == ["pipeline", "pipeline held", "dbt", "dbt held"]
    assert calls[2][1][1:] == (0,)
    assert calls[2][2] == {"environment": "stage"}


def test_a_duckdb_run_never_probes_the_dbt_lock(duckdb_opening, monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(module, "dbt_lock", recording(calls, "dbt", module.dbt_lock))

    with duckdb_opening("stage").for_run(with_transform(), 0):
        pass

    assert calls == []


def test_a_repair_shuts_out_every_pipeline_and_waits_for_every_run(postgres_opening):
    opening = postgres_opening("stage")
    with opening.for_repair(0):
        for name in ("shop_sync", "crm_sync"):
            with pytest.raises(WarehouseLocked), opening.for_run(sync_only(name), 0):
                pass
    with opening.for_run(sync_only("crm_sync"), 0):
        with pytest.raises(WarehouseLocked), opening.for_repair(0):
            pass


def test_a_repair_clears_the_fingerprints_and_deploy_state(postgres_opening):
    opening = postgres_opening("prod")
    with opening.for_run(sync_only()) as run:
        run.fingerprints.save("shop_sync", "sync_shop", "abc")
        assert run.deploy_state is not None
        run.deploy_state.save_marker("marker")

    with opening.for_repair(0) as repair:
        assert repair.environment == "prod"
        assert repair.deploy_state is not None
        repair.fingerprints.clear()
        repair.deploy_state.clear()

    with opening.for_run(sync_only()) as run:
        assert run.fingerprints.load("shop_sync") == {}
        assert run.deploy_state is not None
        assert run.deploy_state.load() == DeployState(None)


def test_a_branch_run_shares_stages_lock_reads_stages_fingerprints_and_keeps_its_own_schema(
    postgres_opening, postgres_warehouse
):
    stage, branch = postgres_opening("stage"), postgres_opening("dev", branch="feature")
    with stage.for_run(sync_only()) as run:
        run.fingerprints.save("shop_sync", "sync_shop", "abc")
        with pytest.raises(WarehouseLocked), branch.for_run(sync_only(), 0):
            pass

    with branch.for_run(sync_only(), 0) as run:
        assert run.environment == "br_feature"
        assert run.layout.adops == "br_feature__adops"
        assert run.deploy_state is None
        assert run.fingerprints.load("shop_sync") == {"sync_shop": "abc"}
        run.fingerprints.save("shop_sync", "sync_shop", "changed")
        run.fingerprints.forget("shop_sync", ["sync_shop"])
        run.fingerprints.clear()
        run.snapshots.save(run.warehouse, "shop_sync", "shop", "customers", SHAPE)

    with stage.for_run(sync_only()) as run:
        assert run.fingerprints.load("shop_sync") == {"sync_shop": "abc"}
    assert postgres_warehouse.rows(
        "SELECT pipeline, table_name FROM br_feature__adops._adops_schema_snapshots"
    ) == [("shop_sync", "customers")]


def schemas_holding(warehouse: PostgresWarehouse, table: str) -> list[str]:
    return [
        schema
        for (schema,) in warehouse.rows(
            "SELECT table_schema FROM information_schema.tables WHERE table_name = %s "
            "ORDER BY table_schema",
            table,
        )
    ]


def test_branch_snapshots_land_in_the_branch_adops_schema_only(
    postgres_opening, postgres_warehouse
):
    with postgres_opening("dev", branch="feature").for_run(sync_only(), 0) as run:
        run.snapshots.save(run.warehouse, "shop_sync", "shop", "customers", SHAPE)

    assert schemas_holding(postgres_warehouse, "_adops_schema_snapshots") == ["br_feature__adops"]
    assert schemas_holding(postgres_warehouse, "_adops_applied_records") == ["br_feature__adops"]


def test_branch_fingerprints_are_read_from_stages_adops_schema(
    postgres_opening, postgres_warehouse
):
    with postgres_opening("stage").for_run(sync_only()) as run:
        run.fingerprints.save("shop_sync", "sync_shop", "abc")

    with postgres_opening("dev", branch="feature").for_run(sync_only(), 0) as run:
        assert run.fingerprints.load("shop_sync") == {"sync_shop": "abc"}

    assert schemas_holding(postgres_warehouse, "_adops_step_fingerprints") == ["adops"]


def test_branch_freshness_records_go_to_the_adops_schema(postgres_opening, postgres_warehouse):
    state = AlertedState("shop_sync", "customers", FIRST_SEEN)
    with postgres_opening("dev", branch="feature").for_read() as read:
        read.alerted_state.save(state)
        assert read.alerted_state.load("shop_sync") == {"customers": state}
        assert read.last_loaded.last_loaded("shop_sync", ["customers"]) == {}

    assert schemas_holding(postgres_warehouse, "_adops_freshness_state") == ["adops"]


def test_a_branch_repair_takes_stages_whole_warehouse_and_has_no_deploy_state(postgres_opening):
    stage, branch = postgres_opening("stage"), postgres_opening("dev", branch="feature")
    with branch.for_repair(0) as repair:
        assert repair.deploy_state is None
        assert repair.environment == "br_feature"
        with pytest.raises(WarehouseLocked), stage.for_run(sync_only(), 0):
            pass


@pytest.mark.parametrize(
    ("environment", "branch", "kept"),
    [("dev", None, False), ("stage", None, True), ("prod", None, True), ("dev", "x", False)],
)
def test_load_records_are_kept_for_stage_and_prod_only(duckdb_opening, environment, branch, kept):
    with duckdb_opening(environment, branch).for_run(sync_only()) as run:
        assert (run.load_history is not None) is kept
        assert (run.load_baseline is not None) is kept


def test_a_read_without_a_lock_file_neither_takes_nor_creates_one(duckdb_opening, tmp_path):
    opening = duckdb_opening("stage")
    lock_file = warehouse_lock_file(tmp_path, "stage.duckdb")

    with opening.for_read() as read:
        assert read.snapshots.load(read.warehouse, "shop_sync", "shop", "customers") is None
        assert read.snapshots.applied_record_ids(read.warehouse) == frozenset()
        with read.hold():
            pass

    assert not lock_file.exists()


def test_a_read_while_another_process_holds_the_lock_is_busy(duckdb_opening, tmp_path):
    opening = duckdb_opening("stage")
    with opening.for_run(sync_only()) as run:
        run.snapshots.save(run.warehouse, "shop_sync", "shop", "customers", SHAPE)

    with (
        flock_held_by_another_process(warehouse_lock_file(tmp_path, "stage.duckdb")),
        opening.for_read() as read,
    ):
        with pytest.raises(WarehouseBusy):
            read.snapshots.load(read.warehouse, "shop_sync", "shop", "customers")
        with pytest.raises(WarehouseBusy):
            read.snapshots.applied_record_ids(read.warehouse)
        with pytest.raises(WarehouseBusy):
            read.snapshots.table_names(read.warehouse, "shop_sync", "shop")
        with pytest.raises(WarehouseBusy):
            read.snapshots.load_treatments(read.warehouse, "shop_sync", "shop", "customers")


def test_each_snapshot_read_tries_the_lock_again(duckdb_opening):
    opening = duckdb_opening("stage")
    with opening.for_run(sync_only()) as run:
        run.snapshots.save(run.warehouse, "shop_sync", "shop", "customers", SHAPE)

    with opening.for_read() as read:
        assert read.snapshots.load(read.warehouse, "shop_sync", "shop", "customers") == SHAPE
        assert read.snapshots.table_names(read.warehouse, "shop_sync", "shop") == {"customers"}
        with opening.for_run(sync_only(), 0), pytest.raises(WarehouseBusy):
            read.snapshots.load(read.warehouse, "shop_sync", "shop", "customers")


def test_each_freshness_record_call_tries_the_lock_again(duckdb_opening):
    opening = duckdb_opening("stage")
    state = AlertedState("shop_sync", "customers", FIRST_SEEN)
    with opening.for_run(sync_only()):
        pass

    with opening.for_read() as read:
        read.alerted_state.save(state)
        assert read.alerted_state.load("shop_sync") == {"customers": state}
        with opening.for_run(sync_only(), 0):
            for call in (
                lambda: read.alerted_state.load("shop_sync"),
                lambda: read.alerted_state.save(state),
                lambda: read.alerted_state.forget("shop_sync", ["customers"]),
                lambda: read.last_loaded.last_loaded("shop_sync", ["customers"]),
            ):
                with pytest.raises(WarehouseBusy):
                    call()
        read.alerted_state.forget("shop_sync", ["customers"])
        assert read.alerted_state.load("shop_sync") == {}


def test_a_read_in_a_fresh_project_makes_the_warehouse_folder_but_no_lock_file(
    duckdb_opening, tmp_path
):
    opening = duckdb_opening("stage", stage="new/stage.duckdb")

    with opening.for_read() as read:
        assert read.alerted_state.load("shop_sync") == {}

    assert (tmp_path / "new").is_dir()
    assert not warehouse_lock_file(tmp_path, "new/stage.duckdb").exists()


def test_only_a_dev_read_may_save_a_snapshot(duckdb_opening):
    with duckdb_opening("stage").for_read() as read, pytest.raises(ReadOnlySnapshotStoreError):
        read.snapshots.save(read.warehouse, "shop_sync", "shop", "customers", SHAPE)

    with duckdb_opening("dev").for_read() as read:
        read.snapshots.save(read.warehouse, "shop_sync", "shop", "customers", SHAPE)
        assert read.snapshots.load(read.warehouse, "shop_sync", "shop", "customers") == SHAPE


def test_a_dev_read_hold_is_busy_while_a_dev_run_holds_the_lock(duckdb_opening):
    opening = duckdb_opening("dev")
    with opening.for_run(sync_only()):
        with opening.for_read() as read, pytest.raises(WarehouseBusy), read.hold():
            pass
    with opening.for_read() as read, read.hold():
        pass


def test_a_postgres_read_takes_no_lock(postgres_opening):
    opening = postgres_opening("stage")
    with opening.for_run(sync_only()) as run:
        run.snapshots.save(run.warehouse, "shop_sync", "shop", "customers", SHAPE)
        with opening.for_read() as read, read.hold():
            assert read.snapshots.load(read.warehouse, "shop_sync", "shop", "customers") == SHAPE
            assert read.last_loaded.last_loaded("shop_sync", ["customers"]) == {}
            assert read.alerted_state.load("shop_sync") == {}


def test_a_warehouse_switch_returns_one_line_naming_the_kept_folder_only(
    duckdb_opening, tmp_path, capsys
):
    with duckdb_opening("dev", dev="first.duckdb").for_run(sync_only()) as run:
        assert run.state_folder_message is None
    state = tmp_path / ".adops" / "dlt" / "dev"
    (state / "cursor.json").write_text("old")

    with duckdb_opening("dev", dev="second.duckdb").for_run(sync_only()) as run:
        message = run.state_folder_message

    [moved] = list(state.parent.glob("dev.moved-*"))
    assert message == (
        f"Warehouse changed for dev: old dlt state kept at .adops/dlt/{moved.name}; starting fresh"
    )
    without_timestamped_folder = message.replace(moved.name, "")
    for leak in ("first", "second", "duckdb", "unused", "5432", str(tmp_path)):
        assert leak not in without_timestamped_folder
    assert (moved / "cursor.json").read_text() == "old"
    assert capsys.readouterr() == ("", "")


def test_an_unstamped_folder_moves_aside_when_the_warehouse_has_none_of_its_tables(
    duckdb_opening, tmp_path
):
    state = tmp_path / ".adops" / "dlt" / "stage"
    state.mkdir(parents=True)

    with duckdb_opening("stage").for_run(sync_only()) as run:
        assert run.state_folder_message is not None

    assert list(state.parent.glob("stage.moved-*"))
    assert (state / IDENTITY_FILE).exists()


def test_an_unreachable_warehouse_during_the_table_probe_keeps_the_unstamped_folder(
    duckdb_opening, tmp_path, monkeypatch
):
    def unreachable(*_):
        raise WarehouseUnreachable()

    monkeypatch.setattr(WarehouseSchemaAdmin, "none_exist", unreachable)
    state = tmp_path / ".adops" / "dlt" / "stage"
    state.mkdir(parents=True)
    (state / "cursor.json").write_text("old")

    with pytest.raises(WarehouseUnreachable), duckdb_opening("stage").for_run(sync_only()):
        pass

    assert (state / "cursor.json").read_text() == "old"
    assert not (state / IDENTITY_FILE).exists()
    assert not list(state.parent.glob("stage.moved-*"))


def test_a_branch_run_never_asks_whether_the_tables_are_absent(duckdb_opening, monkeypatch):
    calls: list[dict] = []
    real = module.ensure_warehouse_identity

    def spy(state_dir, identity, **kwargs):
        calls.append({"state_dir": state_dir.name, **kwargs})
        return real(state_dir, identity, **kwargs)

    monkeypatch.setattr(module, "ensure_warehouse_identity", spy)

    with duckdb_opening("dev", branch="feature").for_run(sync_only()):
        pass

    assert calls == [{"state_dir": "br_feature", "tables_absent": None}]


def built(monkeypatch, name: str) -> list[tuple[tuple, dict]]:
    calls: list[tuple[tuple, dict]] = []
    real = getattr(module, name)

    def build(*args, **kwargs):
        calls.append((args, kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, build)
    return calls


def community_feeds(calls: list[tuple[tuple, dict]]) -> list[Path]:
    """Takes each call's CommunityFeed out of its kwargs and gives the Project folder it reads."""
    feeds = [kwargs.pop("community") for _, kwargs in calls]
    assert all(isinstance(feed, CommunityFeed) for feed in feeds)
    return [feed._project_dir for feed in feeds]


def transform_step(pipeline, name: str):
    return next(step for step in pipeline.steps if step.name == name)


def rendered(transform: DbtTransform, run) -> str:
    return transform.render_profile(PROFILE, run.warehouse, Path("."), transform.target_schema)


def test_a_run_builds_its_sync_for_this_project_environment_and_kind(
    duckdb_opening, tmp_path, monkeypatch
):
    calls = built(monkeypatch, "DltSync")

    with duckdb_opening("prod").for_run(sync_only("shop_sync")) as run:
        sync = run.sync("shop-file")

    assert isinstance(sync, DltSync)
    assert community_feeds(calls) == [tmp_path]
    assert calls == [
        (
            (tmp_path, "shop-file"),
            {
                "environment": "prod",
                "warehouse_kind": "duckdb",
                "layout": SchemaLayout.default(),
                "rewind": None,
                "pii": None,
                "warehouse_identity": identity_of("prod"),
            },
        )
    ]


def test_a_run_builds_its_snapshot_store_for_this_project_environment_and_kind(
    duckdb_opening, tmp_path, monkeypatch
):
    real = module.WarehouseSnapshotStore
    calls = built(monkeypatch, "WarehouseSnapshotStore")

    with duckdb_opening("prod").for_run(sync_only()) as run:
        assert isinstance(run.snapshots, real)

    assert calls == [
        (
            (tmp_path, "duckdb"),
            {"environment": "prod", "layout": SchemaLayout.default(), "read_only": False},
        )
    ]


def test_a_run_builds_its_fingerprint_store_for_this_project_environment_and_warehouse(
    duckdb_opening, tmp_path, monkeypatch
):
    calls = built(monkeypatch, "WarehouseFingerprintStore")

    with duckdb_opening("prod").for_run(sync_only()) as run:
        assert run.fingerprinting.store is run.fingerprints

    assert calls == [((tmp_path, "duckdb", run.warehouse), {"environment": "prod"})]


def test_a_rewind_reaches_the_sync_as_the_cursor_rewind_backfill_builds(
    duckdb_opening, monkeypatch
):
    calls = built(monkeypatch, "DltSync")
    start = datetime(2026, 1, 2, 3, tzinfo=ZoneInfo("Asia/Jerusalem"))

    with duckdb_opening("stage").for_run(sync_only()) as run:
        run.sync("shop_sync", SyncRewind("orders", start))

    assert calls[0][1]["rewind"] == CursorRewind("orders", start)
    assert SyncRewind("orders", start).table == "orders"


def test_the_pii_plan_reaches_the_sync_on_a_normal_and_a_rewind_call(duckdb_opening, monkeypatch):
    calls = built(monkeypatch, "DltSync")
    plan = PiiPlan({("shop_sync", "orders"): {"email": PiiTreatment.HASH}}, "pepper")
    start = datetime(2026, 1, 2, tzinfo=UTC)

    with duckdb_opening("stage").for_run(sync_only()) as run:
        run.sync("shop_sync", pii=plan)
        run.sync("shop_sync", SyncRewind("orders", start), pii=plan)

    assert [kwargs["pii"] for _, kwargs in calls] == [plan, plan]
    assert calls[1][1]["rewind"] == CursorRewind("orders", start)


def test_a_read_builds_a_sync_with_no_rewind(duckdb_opening, tmp_path, monkeypatch):
    calls = built(monkeypatch, "DltSync")

    with duckdb_opening("stage").for_read() as read:
        assert isinstance(read.sync("shop_sync"), DltSync)

    assert community_feeds(calls) == [tmp_path]
    assert calls == [
        (
            (tmp_path, "shop_sync"),
            {
                "environment": "stage",
                "warehouse_kind": "duckdb",
                "layout": SchemaLayout.default(),
                "rewind": None,
                "pii": None,
                "warehouse_identity": identity_of("stage"),
            },
        )
    ]


def test_only_the_assistant_turns_dbt_external_access_off_on_duckdb(duckdb_opening):
    profiles = {}
    for opener in Opener:
        with duckdb_opening("stage", opener=opener).for_run(with_transform()) as run:
            transform = run.transform()
            assert isinstance(transform, DbtTransform)
            profiles[opener] = rendered(transform, run)

    assert "enable_external_access: false" in profiles[Opener.ASSISTANT]
    assert "config_options" not in profiles[Opener.PERSON]
    assert profiles[Opener.SERVER] == profiles[Opener.PERSON]


def test_an_assistant_transform_on_postgres_renders_the_persons_profile(postgres_opening):
    transforms = {}
    for opener in Opener:
        with postgres_opening("stage", opener=opener).for_run(sync_only()) as run:
            transform = run.transform()
            assert isinstance(transform, LockedTransform)
            assert isinstance(transform.transform, DbtTransform)
            transforms[opener] = transform.transform

    renderers = {opener: t.render_profile for opener, t in transforms.items()}
    assert renderers[Opener.ASSISTANT] is renderers[Opener.PERSON] is renderers[Opener.SERVER]


def test_a_duckdb_transform_takes_no_dbt_lock_and_reads_the_default_schemas(duckdb_opening):
    with duckdb_opening("stage").for_run(with_transform(), 5) as run:
        transform = run.transform()

    assert isinstance(transform, DbtTransform)
    assert transform.target_schema == SchemaLayout.default().analytics
    assert transform.raw_schemas == {}


def test_a_postgres_transform_holds_the_dbt_lock_with_the_runs_wait(postgres_opening):
    with postgres_opening("prod").for_run(with_transform(), 7) as run:
        transform = run.transform()

    assert isinstance(transform, LockedTransform)
    assert (transform.environment, transform.timeout) == ("prod", 7)


def test_a_transform_from_a_run_that_does_not_wait_refuses_a_busy_dbt_lock(
    postgres_opening, postgres_warehouse
):
    pipeline = with_transform()
    with postgres_opening("stage").for_run(sync_only(), 0) as run:
        transform = run.transform()
        with dbt_lock(postgres_warehouse.connection, 0, environment="stage"):
            with pytest.raises(WarehouseLocked):
                transform.run(transform_step(pipeline, "transform_shop"), run.warehouse)


def test_a_run_builds_its_reverse_sync_for_this_environment(duckdb_opening, tmp_path, monkeypatch):
    calls = built(monkeypatch, "PostgresReverseSync")

    with duckdb_opening("prod").for_run(sync_only()) as run:
        run.reverse_sync()

    assert calls == [
        (
            (tmp_path,),
            {
                "environment": "prod",
                "warehouse_kind": "duckdb",
                "analytics_schema": SchemaLayout.default().analytics,
            },
        )
    ]


def test_each_branch_transform_writes_the_branch_and_reads_its_own_raw_schemas(
    postgres_opening,
):
    pipeline = load_pipeline(BRANCH_PIPELINE)
    layout = SchemaLayout.for_branch("br_feature")
    reads = read_layout(layout, 1, pipeline.steps)

    with postgres_opening("dev", branch="feature").for_run(pipeline, 4) as run:
        transforms = run.transform(1).by_step

    assert sorted(transforms) == ["transform_first", "transform_second"]
    for name, transform in transforms.items():
        assert (transform.environment, transform.timeout) == ("stage", 4)
        assert transform.transform.target_schema == "br_feature__analytics"
        assert transform.transform.raw_schemas == reads[name].raw
    assert reads["transform_first"].raw != reads["transform_second"].raw


def test_branch_reverse_syncs_read_stages_analytics_until_a_transform_rebuilt_it(
    duckdb_opening, tmp_path, monkeypatch
):
    calls = built(monkeypatch, "PostgresReverseSync")

    with duckdb_opening("dev", branch="feature").for_run(load_pipeline(BRANCH_PIPELINE)) as run:
        reverse_syncs = run.reverse_sync(1).by_step

    assert sorted(reverse_syncs) == ["push_after", "push_before"]
    assert [kwargs for _, kwargs in calls] == [
        {
            "environment": "br_feature",
            "warehouse_kind": "duckdb",
            "analytics_schema": analytics,
        }
        for analytics in (SchemaLayout.default().analytics, "br_feature__analytics")
    ]


def test_a_branch_sync_loads_into_the_branch_schemas(duckdb_opening, monkeypatch):
    calls = built(monkeypatch, "DltSync")

    with duckdb_opening("dev", branch="feature").for_run(sync_only()) as run:
        run.sync("shop_sync")

    assert calls[0][1]["environment"] == "br_feature"
    assert calls[0][1]["layout"] == SchemaLayout.for_branch("br_feature")


def test_a_branch_step_before_the_first_changed_one_gets_no_piece(duckdb_opening):
    pipeline = load_pipeline(BRANCH_PIPELINE)
    with duckdb_opening("dev", branch="feature").for_run(pipeline) as run:
        transform, reverse_sync = run.transform(3), run.reverse_sync(3)
        unchanged = run.transform(None), run.reverse_sync(None)

    assert sorted(transform.by_step) == ["transform_second"]
    assert sorted(reverse_sync.by_step) == ["push_after"]
    with pytest.raises(KeyError):
        transform.run(transform_step(pipeline, "transform_first"), None)
    with pytest.raises(KeyError):
        reverse_sync.read(transform_step(pipeline, "push_before"), None, None)
    with pytest.raises(KeyError):
        reverse_sync.apply(transform_step(pipeline, "push_before"), None, None)
    assert [piece.by_step for piece in unchanged] == [{}, {}]


def test_a_branch_run_hands_out_no_deploy_state_or_load_records(duckdb_opening):
    with duckdb_opening("dev", branch="feature").for_run(sync_only()) as run:
        assert (run.deploy_state, run.load_history, run.load_baseline) == (None, None, None)


def test_a_run_hands_out_its_fingerprinting_over_the_project_files(duckdb_opening, tmp_path):
    (tmp_path / "dbt").mkdir()
    (tmp_path / "dbt" / "model.sql").write_text("select 1")

    with duckdb_opening("stage").for_run(sync_only()) as run:
        assert run.fingerprinting.store is run.fingerprints
        assert run.fingerprinting.files.read_tree(Path("dbt")) == {"model.sql": b"select 1"}


class TreatmentsStore:
    def __init__(self) -> None:
        self.treatments: dict[str, PiiTreatment] | None = None

    def load_treatments(self, warehouse, pipeline, source, table):
        return self.treatments

    def save(self, warehouse, pipeline, source, table, shape, *, applied_record_ids, treatments):
        self.treatments = dict(treatments)


def test_try_lock_snapshots_try_the_lock_once_per_treatments_read_and_pass_saves_through():
    store = TreatmentsStore()
    tries: list[str] = []

    @contextmanager
    def try_lock():
        tries.append("try")
        yield

    snapshots = module._TryLockSnapshots(store, try_lock)
    warehouse = ResolvedDuckDb("stage.duckdb")
    treatments = {"email": PiiTreatment.HASH}

    snapshots.save(warehouse, "shop_sync", "shop", "customers", SHAPE, treatments=treatments)
    read = snapshots.load_treatments(warehouse, "shop_sync", "shop", "customers")

    assert read == treatments
    assert tries == ["try"]


def test_a_runs_step_aside_is_its_run_locks_step_aside(duckdb_opening, monkeypatch):
    stood_aside = nullcontext()

    @contextmanager
    def lock_with_step_aside(*args, **kwargs) -> Iterator[HeldLock]:
        yield HeldLock(lambda: stood_aside, lambda: True)

    monkeypatch.setattr(module, "warehouse_lock", lock_with_step_aside)

    with duckdb_opening("stage").for_run(sync_only()) as run:
        assert run.step_aside() is stood_aside


@pytest.mark.parametrize("held", [True, False])
def test_a_repair_asks_its_own_lock_whether_it_is_held(duckdb_opening, monkeypatch, held):
    @contextmanager
    def lock(*args, **kwargs) -> Iterator[HeldLock]:
        yield HeldLock(nullcontext, lambda: held)

    monkeypatch.setattr(module, "warehouse_lock", lock)

    with duckdb_opening("stage").for_repair(0) as repair:
        assert repair.lock_is_held() is held


def test_a_postgres_run_standing_aside_lets_a_repair_in(postgres_opening):
    opening = postgres_opening("stage")
    # Postgres frees a closed session's lock a moment later, so the run needs time to retake it.
    with opening.for_run(sync_only(), 10) as run:
        with pytest.raises(WarehouseLocked), opening.for_repair(0):
            pass
        with run.step_aside(), opening.for_repair(2) as repair:
            assert repair.environment == "stage"
        with pytest.raises(WarehouseLocked), opening.for_repair(0):
            pass
