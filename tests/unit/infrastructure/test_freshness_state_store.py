from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from adops.application.ports import (
    LOADED,
    AlertedStateStore,
    LastLoadedReader,
    LoadRecord,
    ResolvedConnection,
    ResolvedDuckDb,
    WarehouseUnreachable,
)
from adops.domain.freshness import AlertedState
from adops.infrastructure.freshness_state_store import (
    FRESHNESS_STATE_TABLE,
    WarehouseFreshnessStore,
)
from adops.infrastructure.load_history_store import WarehouseLoadHistoryStore

SENTINEL_PASSWORD = "s3cr3t-freshness-sentinel"
T0 = datetime(2026, 11, 29, 8, 0, tzinfo=UTC)
ADOPS_SCHEMA_EXISTS = "SELECT count(*) FROM information_schema.schemata WHERE schema_name = 'adops'"


def at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def record(
    table: str | None,
    finished: datetime | None,
    *,
    outcome: str = LOADED,
    step_kind: str = "sync",
    pipeline: str = "shop",
) -> LoadRecord:
    started = None if finished is None else finished - timedelta(seconds=30)
    return LoadRecord(
        "run", pipeline, "stage", "step", step_kind, table, outcome, started, finished, 1
    )


class DuckDbWarehouse:
    def __init__(self, project: Path, name: str = "warehouse.duckdb") -> None:
        self.path = project / name
        self.connection = ResolvedDuckDb(str(self.path))

    def rows(self, query: str) -> list[tuple]:
        with duckdb.connect(str(self.path)) as connection:
            return connection.execute(query).fetchall()

    def execute(self, *statements: str) -> None:
        with duckdb.connect(str(self.path)) as connection:
            for statement in statements:
                connection.execute(statement)


class Warehouses:
    def __init__(self, kind: str, project: Path, warehouse) -> None:
        self.kind = kind
        self.project = project
        self.warehouse = warehouse

    def store(self) -> WarehouseFreshnessStore:
        return WarehouseFreshnessStore(
            self.project, self.kind, self.warehouse.connection, environment="stage"
        )

    def record(self, *records: LoadRecord) -> None:
        WarehouseLoadHistoryStore(
            self.project, self.kind, self.warehouse.connection, environment="stage"
        ).record(records)

    def rows(self, query: str) -> list[tuple]:
        return self.warehouse.rows(query)


@pytest.fixture(params=["duckdb", "postgres"])
def warehouses(request, tmp_path: Path) -> Warehouses:
    if request.param == "duckdb":
        return Warehouses("duckdb", tmp_path, DuckDbWarehouse(tmp_path))
    return Warehouses("postgres", tmp_path, request.getfixturevalue("postgres_warehouse"))


def test_store_implements_both_freshness_ports(tmp_path):
    store = WarehouseFreshnessStore(
        tmp_path, "duckdb", ResolvedDuckDb("wh.duckdb"), environment="stage"
    )

    assert isinstance(store, LastLoadedReader)
    assert isinstance(store, AlertedStateStore)


def test_a_warehouse_with_no_tables_has_no_loads_and_no_state_and_gets_none(warehouses):
    store = warehouses.store()

    assert store.last_loaded("shop", ["orders"]) == {}
    assert store.load("shop") == {}
    store.forget("shop", ["orders"])

    assert warehouses.rows(ADOPS_SCHEMA_EXISTS) == [(0,)]


def test_last_loaded_is_the_latest_loaded_sync_finish_per_table(warehouses):
    warehouses.record(
        record("orders", at(1)),
        record("orders", at(3)),
        record("orders", at(2)),
        record("customers", at(1)),
    )

    assert warehouses.store().last_loaded("shop", ["orders", "customers"]) == {
        "orders": at(3),
        "customers": at(1),
    }


def test_last_loaded_ignores_failed_non_sync_other_pipeline_and_unasked_tables(warehouses):
    warehouses.record(
        record("orders", at(1)),
        record("orders", at(5), outcome="failed"),
        record("orders", at(6), outcome="check_failed"),
        record("orders", at(7), step_kind="transform"),
        record("orders", at(8), pipeline="crm"),
        record("orders", None),
        record("events", at(9)),
        record(None, at(9), step_kind="reverse_sync", outcome="passed"),
    )

    assert warehouses.store().last_loaded("shop", ["orders", "never_loaded"]) == {"orders": at(1)}


def test_last_loaded_of_no_tables_is_empty(warehouses):
    warehouses.record(record("orders", at(1)))

    assert warehouses.store().last_loaded("shop", []) == {}


def test_a_saved_state_loads_back(warehouses):
    store = warehouses.store()
    first = AlertedState("shop", "orders", at(0))
    alerted = AlertedState("shop", "customers", at(0), alerted_at=at(7))

    store.save(first)
    store.save(alerted)
    store.save(AlertedState("crm", "orders", at(1)))

    assert warehouses.store().load("shop") == {"orders": first, "customers": alerted}


def test_saving_the_same_table_twice_updates_its_one_row(warehouses):
    store = warehouses.store()

    store.save(AlertedState("shop", "orders", at(0)))
    store.save(AlertedState("shop", "orders", at(0), alerted_at=at(7)))
    store.save(AlertedState("shop", "orders", at(0), alerted_at=None))

    assert store.load("shop") == {"orders": AlertedState("shop", "orders", at(0))}
    assert warehouses.rows(f"SELECT count(*) FROM adops.{FRESHNESS_STATE_TABLE}") == [(1,)]


def test_forget_deletes_only_the_named_tables_of_that_pipeline(warehouses):
    store = warehouses.store()
    for pipeline, table in [("shop", "orders"), ("shop", "customers"), ("crm", "orders")]:
        store.save(AlertedState(pipeline, table, at(0)))

    store.forget("shop", ["orders"])
    store.forget("shop", [])

    assert set(store.load("shop")) == {"customers"}
    assert set(store.load("crm")) == {"orders"}


def test_quotes_in_names_are_stored_as_values(warehouses):
    store = warehouses.store()
    quoted = AlertedState("sh'op", "ord'ers", at(0), alerted_at=at(1))

    store.save(quoted)

    assert store.load("sh'op") == {"ord'ers": quoted}


def test_a_schema_without_the_state_table_has_no_state(warehouses):
    warehouses.record(record("orders", at(1)))

    assert warehouses.store().load("shop") == {}


UNREACHABLE = ResolvedConnection(
    host="127.0.0.1", port=1, database="warehouse", user="adops", password=SENTINEL_PASSWORD
)


def assert_holds_no_driver_text(error: Exception) -> None:
    assert error.__cause__ is None and error.__context__ is None
    for text in (str(error), repr(error)):
        for leak in (SENTINEL_PASSWORD, "127.0.0.1", "port 1", "OperationalError", ".duckdb"):
            assert leak not in text


@pytest.mark.parametrize(
    "call",
    [
        lambda store: store.last_loaded("shop", ["orders"]),
        lambda store: store.load("shop"),
        lambda store: store.save(AlertedState("shop", "orders", T0)),
        lambda store: store.forget("shop", ["orders"]),
    ],
)
def test_an_unreachable_postgres_raises_warehouse_unreachable_without_driver_text(tmp_path, call):
    store = WarehouseFreshnessStore(tmp_path, "postgres", UNREACHABLE, environment="stage")

    with pytest.raises(WarehouseUnreachable) as raised:
        call(store)

    assert_holds_no_driver_text(raised.value)


def test_a_duckdb_file_locked_by_another_process_is_unreachable(
    tmp_path, duckdb_held_by_another_process
):
    warehouse = DuckDbWarehouse(tmp_path)
    store = WarehouseFreshnessStore(tmp_path, "duckdb", warehouse.connection, environment="stage")

    with (
        duckdb_held_by_another_process(warehouse.path),
        pytest.raises(WarehouseUnreachable) as raised,
    ):
        store.load("shop")

    assert_holds_no_driver_text(raised.value)


def test_every_call_releases_the_duckdb_file(tmp_path):
    warehouse = DuckDbWarehouse(tmp_path)
    store = WarehouseFreshnessStore(tmp_path, "duckdb", warehouse.connection, environment="stage")
    calls = [
        lambda: store.save(AlertedState("shop", "orders", T0)),
        lambda: store.load("shop"),
        lambda: store.last_loaded("shop", ["orders"]),
        lambda: store.forget("shop", ["customers"]),
    ]

    for call in calls:
        call()
        warehouse.execute("SELECT 1")

    assert warehouse.rows(f"SELECT count(*) FROM adops.{FRESHNESS_STATE_TABLE}") == [(1,)]
