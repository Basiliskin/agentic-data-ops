import duckdb
import pytest

from adops.application.ports import ResolvedDuckDb, StepFingerprintStore, WarehouseUnreachable
from adops.domain.branch_environment import first_changed_step
from adops.infrastructure.adops_store import FINGERPRINT_TABLE, WarehouseFingerprintStore
from adops_store.conftest import (
    ADOPS_SCHEMA_EXISTS,
    UNREACHABLE,
    DuckDbWarehouse,
    assert_holds_no_driver_text,
    failing_statement,
    table_exists,
)

TABLE_EXISTS = table_exists(FINGERPRINT_TABLE)


@pytest.fixture
def facade() -> type:
    return WarehouseFingerprintStore


def test_store_implements_the_fingerprint_store_port(tmp_path):
    store = WarehouseFingerprintStore(
        tmp_path, "duckdb", ResolvedDuckDb("wh.duckdb"), environment="stage"
    )

    assert isinstance(store, StepFingerprintStore)


def test_save_then_load_round_trips_in_step_order(warehouses):
    store = warehouses.store()

    for step, fingerprint in [("load_orders", "f1"), ("transform", "f2"), ("checks", "f3")]:
        store.save("shop", step, fingerprint)

    loaded = warehouses.store().load("shop")
    assert list(loaded.items()) == [("load_orders", "f1"), ("transform", "f2"), ("checks", "f3")]


def test_saving_a_step_again_overwrites_its_one_row(warehouses):
    store = warehouses.store()

    store.save("shop", "step", "a")
    store.save("shop", "step", "b")

    assert store.load("shop") == {"step": "b"}
    assert warehouses.rows(
        "SELECT count(*) FROM adops._adops_step_fingerprints WHERE pipeline = %s AND step = %s",
        "shop",
        "step",
    ) == [(1,)]


def test_a_stage_run_with_reordered_steps_loads_them_in_the_new_order(warehouses):
    store = warehouses.store()
    store.save("shop", "a", "1")
    store.save("shop", "b", "2")

    store.save("shop", "b", "2")
    store.save("shop", "a", "1")

    assert list(store.load("shop").items()) == [("b", "2"), ("a", "1")]


def test_pipelines_are_kept_apart(warehouses):
    store = warehouses.store()

    store.save("shop", "load", "shop-fp")
    store.save("crm", "load", "crm-fp")
    store.save("crm", "transform", "crm-tf")

    assert store.load("shop") == {"load": "shop-fp"}
    assert list(store.load("crm").items()) == [("load", "crm-fp"), ("transform", "crm-tf")]
    assert store.load("billing") == {}


def test_forget_deletes_only_the_named_steps_of_one_pipeline(warehouses):
    store = warehouses.store()
    for step in ("x", "y", "z"):
        store.save("p", step, f"{step}-fp")
    store.save("q", "y", "q-fp")

    store.forget("p", ("y", "z"))

    assert store.load("p") == {"x": "x-fp"}
    assert store.load("q") == {"y": "q-fp"}


def replay_run(store: WarehouseFingerprintStore, steps: list[str], passing: int) -> None:
    """As a stage run does: each reached Step forgets itself and later ones, then saves on pass."""
    for index, step in enumerate(steps[: passing + 1]):
        store.forget("shop", steps[index:])
        if index < passing:
            store.save("shop", step, f"{step}-new")


def test_a_run_failing_at_a_step_leaves_the_passed_steps_saved_in_step_order(warehouses):
    store = warehouses.store()
    steps = ["a", "b", "c", "d"]
    for step in steps:
        store.save("shop", step, f"{step}-old")

    replay_run(store, steps, passing=2)

    loaded = store.load("shop")
    assert list(loaded.items()) == [("a", "a-new"), ("b", "b-new")]
    current = [(step, f"{step}-new") for step in steps]
    assert first_changed_step(current, loaded) == 2


def test_a_rerun_keeps_the_rows_of_steps_the_pipeline_no_longer_has(warehouses):
    store = warehouses.store()
    for step in ("removed", "a", "b"):
        store.save("shop", step, f"{step}-old")

    replay_run(store, ["a", "b"], passing=2)

    assert list(store.load("shop").items()) == [
        ("removed", "removed-old"),
        ("a", "a-new"),
        ("b", "b-new"),
    ]


def test_forget_on_an_empty_warehouse_creates_nothing(warehouses):
    warehouses.store().forget("shop", ("load",))

    assert warehouses.rows(TABLE_EXISTS) == [(0,)]
    assert warehouses.rows(ADOPS_SCHEMA_EXISTS) == [(0,)]


def test_quotes_in_values_are_stored_as_values(warehouses):
    store = warehouses.store()

    store.save("sh'op", "st'ep", "f'p")
    store.save("sh'op", "other", "fp")
    store.forget("sh'op", ("st'ep",))

    assert store.load("sh'op") == {"other": "fp"}
    assert store.load("shop") == {}


def test_load_on_an_empty_warehouse_finds_nothing_and_creates_nothing(warehouses):
    assert warehouses.store().load("shop") == {}

    assert warehouses.rows(TABLE_EXISTS) == [(0,)]
    assert warehouses.rows(ADOPS_SCHEMA_EXISTS) == [(0,)]


def test_load_with_the_schema_but_no_table_finds_nothing_and_creates_nothing(warehouses):
    warehouses.warehouse.execute("CREATE SCHEMA adops")

    assert warehouses.store().load("shop") == {}

    assert warehouses.rows(TABLE_EXISTS) == [(0,)]


def test_a_branch_environment_reads_what_stage_saved(warehouses):
    warehouses.store("stage").save("shop", "load", "fp")

    assert warehouses.store("br_feature").load("shop") == {"load": "fp"}


def test_stored_rows_hold_no_connection_details(warehouses):
    warehouses.store().save("shop", "load", "fp")

    rows = warehouses.rows("SELECT * FROM adops._adops_step_fingerprints")
    assert [row[:3] for row in rows] == [("shop", "load", "fp")]
    assert all("://" not in str(value) and "password" not in str(value) for value in rows[0])


def test_clear_forgets_every_pipelines_fingerprints(warehouses):
    store = warehouses.store("prod")
    store.save("shop", "sync_shop", "fp-1")
    store.save("shop", "transform", "fp-2")
    store.save("crm", "sync_crm", "fp-3")

    store.clear()

    assert store.load("shop") == {}
    assert store.load("crm") == {}
    assert warehouses.rows("SELECT count(*) FROM adops._adops_step_fingerprints") == [(0,)]


def test_clear_on_a_warehouse_without_the_adops_schema_creates_nothing(warehouses):
    warehouses.store().clear()

    assert warehouses.rows(ADOPS_SCHEMA_EXISTS) == [(0,)]
    assert warehouses.rows(TABLE_EXISTS) == [(0,)]


def test_clear_with_the_schema_but_no_table_creates_nothing(warehouses):
    warehouses.warehouse.execute("CREATE SCHEMA adops")

    warehouses.store().clear()

    assert warehouses.rows(TABLE_EXISTS) == [(0,)]


def test_clearing_twice_is_safe_and_the_store_keeps_working(warehouses):
    store = warehouses.store()
    store.save("shop", "sync_shop", "fp-1")

    store.clear()
    store.clear()
    assert store.load("shop") == {}

    store.save("shop", "sync_shop", "fp-2")
    assert store.load("shop") == {"sync_shop": "fp-2"}


def test_clear_leaves_another_environments_warehouse_untouched(tmp_path):
    stage_dir = tmp_path / "stage"
    prod_dir = tmp_path / "prod"
    stage_dir.mkdir()
    prod_dir.mkdir()
    stage = DuckDbWarehouse(stage_dir)
    prod = DuckDbWarehouse(prod_dir)
    stage_store = WarehouseFingerprintStore(
        tmp_path, "duckdb", stage.connection, environment="stage"
    )
    prod_store = WarehouseFingerprintStore(tmp_path, "duckdb", prod.connection, environment="prod")
    for store in (stage_store, prod_store):
        store.save("shop", "sync_shop", "fp-1")

    prod_store.clear()

    assert prod_store.load("shop") == {}
    assert stage_store.load("shop") == {"sync_shop": "fp-1"}


def call_store(store: WarehouseFingerprintStore, call: str) -> None:
    if call == "save":
        store.save("shop", "load", "fp")
    elif call == "forget":
        store.forget("shop", ("load",))
    elif call == "clear":
        store.clear()
    else:
        store.load("shop")


@pytest.mark.parametrize("call", ["save", "load", "forget", "clear"])
def test_an_unreachable_postgres_raises_warehouse_unreachable_without_driver_text(tmp_path, call):
    store = WarehouseFingerprintStore(tmp_path, "postgres", UNREACHABLE, environment="stage")

    with pytest.raises(WarehouseUnreachable) as raised:
        call_store(store, call)

    assert_holds_no_driver_text(raised.value)


def test_a_failing_statement_raises_warehouse_unreachable_without_driver_text(
    tmp_path, monkeypatch
):
    warehouse = DuckDbWarehouse(tmp_path)
    store = WarehouseFingerprintStore(tmp_path, "duckdb", warehouse.connection, environment="stage")

    monkeypatch.setattr("adops.infrastructure.adops_store._save_fingerprint", failing_statement)

    with pytest.raises(WarehouseUnreachable) as raised:
        store.save("shop", "load", "fp")

    assert_holds_no_driver_text(raised.value)


@pytest.mark.parametrize("call", ["save", "load", "forget", "clear"])
def test_a_duckdb_file_locked_by_another_process_is_unreachable(
    tmp_path, duckdb_held_by_another_process, call
):
    warehouse = DuckDbWarehouse(tmp_path)
    store = WarehouseFingerprintStore(tmp_path, "duckdb", warehouse.connection, environment="stage")
    store.save("shop", "load", "fp")

    with (
        duckdb_held_by_another_process(warehouse.path),
        pytest.raises(WarehouseUnreachable) as raised,
    ):
        call_store(store, call)

    assert_holds_no_driver_text(raised.value)


def test_save_and_load_release_the_duckdb_file(tmp_path):
    warehouse = DuckDbWarehouse(tmp_path)
    store = WarehouseFingerprintStore(tmp_path, "duckdb", warehouse.connection, environment="stage")

    store.save("shop", "load", "fp")
    store.load("shop")

    with duckdb.connect(str(warehouse.path)) as db:
        db.execute("CREATE TABLE lock_probe (id INTEGER)")
