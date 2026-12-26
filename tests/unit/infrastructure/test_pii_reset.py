import hashlib
import hmac
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest
from mongo_fakes import FakeMongo

from adops.application.pii_plan import PiiPlan
from adops.application.ports import ResolvedConnection, ResolvedDuckDb, ResolvedMongo
from adops.application.run_pipeline import SyncFailedError
from adops.domain.pii import PiiTreatment
from adops.domain.pipeline import SyncStep
from adops.domain.schema_snapshot import normalize_column_type
from adops.infrastructure import dlt_sync, pii_reset
from adops.infrastructure.dlt_sync import DltSync
from adops.infrastructure.mongo_cursor import saved_cursor
from adops.infrastructure.mongo_feed import MongoFeed
from adops.infrastructure.pii_reset import ABORTED_FOR_RELOAD
from adops.infrastructure.sql_table_load import _resource
from adops.infrastructure.warehouse_connections import source_engine

SALT = "pepper-for-reset-tests"
MONGO_SOURCE = ResolvedMongo("mongodb://adops:secret@mongo.example/shop", "shop")
FULL_REFRESH = {"name": "orders", "mode": "full_refresh", "primary_key": "id"}
INCREMENTAL = {**FULL_REFRESH, "mode": "incremental", "cursor": "updated_at"}
MONGO_FULL_REFRESH = {"name": "orders", "mode": "full_refresh", "primary_key": "_id"}
MONGO_INCREMENTAL = {**MONGO_FULL_REFRESH, "mode": "incremental", "cursor": "updated_at"}
SOURCE_AMOUNTS = [10, 20, 30]
STAGED = frozenset({"orders"})


def step(table: dict[str, object]) -> SyncStep:
    return SyncStep.model_validate({"name": "orders", "source": "shop", "tables": [table]})


def plan(**columns: str) -> PiiPlan:
    treatments = {
        key.replace("_dot_", "."): PiiTreatment(setting) for key, setting in columns.items()
    }
    return PiiPlan({("orders", "orders"): treatments}, SALT)


def hmac_hex(value: object) -> str:
    return hmac.new(SALT.encode(), str(value).encode(), hashlib.sha256).hexdigest()


@dataclass
class Warehouse:
    kind: str
    connection: ResolvedDuckDb | ResolvedConnection
    rows: Callable[[str], list[tuple]]
    execute: Callable[..., None]

    def column_types(self, table: str, schema: str = "raw_shop") -> dict[str, str]:
        found = self.rows(
            "SELECT column_name, data_type FROM information_schema.columns "
            f"WHERE table_schema = '{schema}' AND table_name = '{table}'"  # noqa: S608
        )
        return {
            name: normalize_column_type(kind) for name, kind in found if not name.startswith("_dlt")
        }

    def tables(self) -> set[tuple[str, str]]:
        found = self.rows("SELECT table_schema, table_name FROM information_schema.tables")
        return {(schema, name) for schema, name in found if schema.startswith("raw_shop")}


def duckdb_warehouse(project: Path) -> Warehouse:
    path = project / "warehouse.duckdb"

    def rows(query: str) -> list[tuple]:
        with duckdb.connect(str(path)) as connection:
            return connection.execute(query).fetchall()

    def execute(*statements: str) -> None:
        with duckdb.connect(str(path)) as connection:
            for statement in statements:
                connection.execute(statement)

    return Warehouse("duckdb", ResolvedDuckDb(str(path)), rows, execute)


@pytest.fixture(params=["duckdb", "postgres"])
def warehouse(request, tmp_path: Path) -> Warehouse:
    if request.param == "duckdb":
        return duckdb_warehouse(tmp_path)
    postgres = request.getfixturevalue("postgres_warehouse")
    return Warehouse("postgres", postgres.connection, postgres.rows, postgres.execute)


class SqlShop:
    """A SQLite Source whose orders.amount loads as bigint, into a real Warehouse."""

    def __init__(self, project: Path, warehouse: Warehouse) -> None:
        self.project = project
        self.warehouse = warehouse
        self.source_path = project / "shop.db"
        self.source = ResolvedConnection("", 0, str(self.source_path), "", "")
        self.execute(
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, updated_at INTEGER, amount INTEGER)",
            "INSERT INTO orders VALUES (1, 1, 10), (2, 2, 20), (3, 3, 30)",
        )

    def execute(self, *statements: str) -> None:
        with sqlite3.connect(self.source_path) as connection:
            for statement in statements:
                connection.execute(statement)

    def adapter(self, pii: PiiPlan | None = None) -> DltSync:
        return DltSync(
            self.project,
            "shop",
            environment="dev",
            source_kind="sqlite",
            warehouse_kind=self.warehouse.kind,
            pii=pii,
        )

    def sync(self, table: dict[str, object], pii: PiiPlan | None = None):
        return self.adapter(pii).sync(step(table), self.source, self.warehouse.connection)

    def staged(self, table: dict[str, object], pii: PiiPlan | None = None) -> None:
        adapter, name = self.adapter(pii), frozenset({str(table["name"])})
        adapter.sync(step(table), self.source, self.warehouse.connection, name)
        adapter.swap(step(table), self.warehouse.connection, name)

    def reset(self, table: dict[str, object], tables=("orders",)) -> tuple[str, ...]:
        return self.adapter().drop_tables_for_reload(step(table), tables, self.warehouse.connection)

    def pipeline(self, table: dict[str, object]):
        return self.adapter()._warehouse_pipeline(step(table), self.warehouse.connection)

    def amounts(self) -> list[Any]:
        return [row[0] for row in self.warehouse.rows("SELECT amount FROM raw_shop.orders")]


@pytest.fixture
def shop(tmp_path: Path, warehouse: Warehouse) -> SqlShop:
    return SqlShop(tmp_path, warehouse)


@pytest.mark.parametrize("table", [FULL_REFRESH, INCREMENTAL], ids=["full_refresh", "incremental"])
def test_a_bigint_column_reset_then_hashed_loads_as_text_with_every_old_row_hashed(shop, table):
    shop.sync(table)
    assert shop.warehouse.column_types("orders")["amount"] == "bigint"

    shop.reset(table)
    result = shop.sync(table, plan(amount="hash"))

    assert shop.warehouse.column_types("orders")["amount"] == "varchar"
    assert sorted(shop.amounts()) == sorted(hmac_hex(amount) for amount in SOURCE_AMOUNTS)
    assert result.rows_loaded == {"orders": len(SOURCE_AMOUNTS)}


def test_a_reset_incremental_table_reloads_rows_older_than_its_saved_cursor(shop):
    shop.sync(INCREMENTAL)
    shop.execute("UPDATE orders SET amount = 11 WHERE id = 1")

    shop.reset(INCREMENTAL)
    result = shop.sync(INCREMENTAL, plan(amount="hash"))

    assert result.rows_loaded == {"orders": 3}
    assert result.load_facts["orders"].warehouse_rows_after == 3
    assert hmac_hex(11) in shop.amounts()


def test_a_dropped_column_is_gone_after_the_reset(shop):
    shop.sync(INCREMENTAL)

    shop.reset(INCREMENTAL)
    shop.sync(INCREMENTAL, plan(amount="drop"))

    assert "amount" not in shop.warehouse.column_types("orders")
    assert shop.warehouse.rows("SELECT count(*) FROM raw_shop.orders") == [(3,)]


def test_the_reset_drops_the_staging_copy_of_a_merge_table(shop):
    shop.sync(INCREMENTAL)
    shop.execute("INSERT INTO orders VALUES (4, 4, 40)")
    shop.sync(INCREMENTAL)
    assert ("raw_shop_staging", "orders") in shop.warehouse.tables()

    shop.reset(INCREMENTAL)

    assert ("raw_shop", "orders") not in shop.warehouse.tables()
    assert ("raw_shop_staging", "orders") not in shop.warehouse.tables()


def restored(shop: SqlShop) -> tuple[set[str], list[str]]:
    """The tables and cursor-holding resources dlt restores from the Warehouse alone."""
    shutil.rmtree(shop.project / ".adops")
    pipeline = shop.pipeline(INCREMENTAL)
    pipeline.sync_destination()
    sources = pipeline.state.get("sources", {}).values()
    return set(pipeline.default_schema.tables), [
        name for source in sources for name in source.get("resources", {})
    ]


def test_a_lost_local_folder_does_not_bring_back_the_old_schema_or_cursor(shop):
    shop.sync(INCREMENTAL)
    tables, cursors = restored(shop)
    assert "orders" in tables
    assert cursors == ["orders"]

    shop.reset(INCREMENTAL)
    tables, cursors = restored(shop)

    assert "orders" not in tables
    assert cursors == []
    shop.sync(INCREMENTAL, plan(amount="hash"))
    assert sorted(shop.amounts()) == sorted(hmac_hex(amount) for amount in SOURCE_AMOUNTS)


def test_a_second_reset_changes_nothing(shop):
    shop.sync(INCREMENTAL)
    shop.reset(INCREMENTAL)
    tables = shop.warehouse.tables()

    assert shop.reset(INCREMENTAL) == ()

    assert shop.warehouse.tables() == tables


def test_a_reset_of_a_table_never_loaded_changes_nothing(shop):
    before = shop.warehouse.tables()

    assert shop.reset(INCREMENTAL) == ()

    assert shop.warehouse.tables() == before == set()


def test_a_reset_of_a_table_never_loaded_beside_a_loaded_one_leaves_that_one(shop):
    shop.sync(INCREMENTAL)
    tables = shop.warehouse.tables()

    shop.adapter().drop_tables_for_reload(
        step({**INCREMENTAL, "name": "customers"}), ("customers",), shop.warehouse.connection
    )

    assert shop.warehouse.tables() == tables


def leave_a_raw_unfinished_load(shop: SqlShop, table: dict[str, object]) -> None:
    pipeline = shop.pipeline(table)
    engine = source_engine("sqlite", shop.source)
    try:
        pipeline.extract(_resource(engine, step(table).tables[0]))
        pipeline.normalize()
    finally:
        engine.dispose()
    assert pipeline.has_pending_data


def test_an_unfinished_raw_load_is_thrown_away_and_never_loads_after_the_reset(shop):
    shop.sync(INCREMENTAL)
    shop.execute("INSERT INTO orders VALUES (4, 4, 40)")
    leave_a_raw_unfinished_load(shop, INCREMENTAL)

    notes = shop.reset(INCREMENTAL)

    pipeline = shop.pipeline(INCREMENTAL)
    assert notes == (ABORTED_FOR_RELOAD,)
    assert pipeline.list_extracted_load_packages() == []
    assert pipeline.list_normalized_load_packages() == []
    shop.sync(INCREMENTAL, plan(amount="hash"))
    assert sorted(shop.amounts()) == sorted(hmac_hex(a) for a in [*SOURCE_AMOUNTS, 40])


def test_an_unfinished_load_is_thrown_away_whatever_caused_the_reload(shop):
    shop.sync(INCREMENTAL)
    shop.execute("INSERT INTO orders VALUES (4, 4, 40)")
    leave_a_raw_unfinished_load(shop, INCREMENTAL)

    notes = shop.reset(INCREMENTAL)

    assert notes == (
        "Dropped an unfinished load: its table is reloaded from the Source; "
        "the rows will be read again",
    )
    assert shop.pipeline(INCREMENTAL).list_normalized_load_packages() == []
    shop.sync(INCREMENTAL)
    assert sorted(shop.amounts()) == sorted([*SOURCE_AMOUNTS, 40])


def test_no_tables_to_reset_opens_no_pipeline_and_no_warehouse(tmp_path):
    shop = SqlShop(tmp_path, duckdb_warehouse(tmp_path / "missing"))

    assert shop.reset(INCREMENTAL, tables=()) == ()
    assert shop.reset(INCREMENTAL, tables=("customers",)) == ()

    assert not (tmp_path / ".adops").exists()


def test_a_failed_reset_has_a_fixed_message(tmp_path, monkeypatch):
    shop = SqlShop(tmp_path, duckdb_warehouse(tmp_path))

    def fail(pipeline, table):
        raise RuntimeError("driver text with a secret")

    monkeypatch.setattr(dlt_sync, "reset_table", fail)

    with pytest.raises(SyncFailedError) as raised:
        shop.reset(INCREMENTAL)

    assert str(raised.value) == (
        "Pipeline shop, Step orders, table orders: reloading it from the Source failed"
    )


def test_the_reset_module_runs_no_sql_of_its_own():
    text = Path(pii_reset.__file__).read_text()

    assert "execute_sql" not in text
    assert "DROP " not in text


# Tables only a Swap ever filled, which dlt's stored schema does not know


def test_a_swap_only_bigint_column_is_hashed_after_the_reset(shop):
    shop.staged(FULL_REFRESH)
    assert shop.warehouse.column_types("orders")["amount"] == "bigint"

    shop.reset(FULL_REFRESH)
    assert ("raw_shop", "orders") not in shop.warehouse.tables()
    shop.staged(FULL_REFRESH, plan(amount="hash"))

    assert sorted(shop.amounts()) == sorted(hmac_hex(amount) for amount in SOURCE_AMOUNTS)


def test_a_swap_only_dropped_column_is_gone_after_the_reset(shop):
    shop.staged(FULL_REFRESH)

    shop.reset(FULL_REFRESH)
    shop.staged(FULL_REFRESH, plan(amount="drop"))

    assert shop.warehouse.column_types("orders") == {"id": "bigint", "updated_at": "bigint"}
    assert sorted(shop.warehouse.rows("SELECT id, updated_at FROM raw_shop.orders")) == [
        (1, 1),
        (2, 2),
        (3, 3),
    ]


def test_a_swap_only_table_is_dropped_beside_a_table_dlt_knows(shop):
    shop.execute(
        "CREATE TABLE customers (id INTEGER PRIMARY KEY)", "INSERT INTO customers VALUES (7)"
    )
    shop.sync({**FULL_REFRESH, "name": "customers"})
    shop.staged(FULL_REFRESH)

    shop.reset(FULL_REFRESH)

    assert ("raw_shop", "orders") not in shop.warehouse.tables()
    assert shop.warehouse.rows("SELECT id FROM raw_shop.customers") == [(7,)]


def test_a_reload_that_failed_before_is_repaired_by_the_next_one(shop):
    shop.staged(FULL_REFRESH)
    with pytest.raises(SyncFailedError, match="swap failed"):
        shop.staged(FULL_REFRESH, plan(amount="hash"))
    assert sorted(shop.amounts()) == SOURCE_AMOUNTS

    shop.reset(FULL_REFRESH)
    shop.staged(FULL_REFRESH, plan(amount="hash"))

    assert sorted(shop.amounts()) == sorted(hmac_hex(amount) for amount in SOURCE_AMOUNTS)


def test_a_second_reset_of_a_swap_only_table_changes_nothing(shop):
    shop.staged(FULL_REFRESH)
    shop.reset(FULL_REFRESH)
    tables = shop.warehouse.tables()

    assert shop.reset(FULL_REFRESH) == ()

    assert shop.warehouse.tables() == tables


def test_a_swap_only_table_with_a_mixed_case_name_is_dropped(shop):
    lines = {**FULL_REFRESH, "name": "OrderLines"}
    shop.execute(
        "CREATE TABLE OrderLines (id INTEGER PRIMARY KEY)", "INSERT INTO OrderLines VALUES (1)"
    )
    shop.staged(lines)
    assert ("raw_shop", "order_lines") in shop.warehouse.tables()

    shop.reset(lines, tables=("OrderLines",))

    assert ("raw_shop", "order_lines") not in shop.warehouse.tables()


@dataclass
class MongoShop:
    project: Path
    warehouse: Warehouse
    mongo: FakeMongo

    def adapter(self, pii: PiiPlan | None = None) -> DltSync:
        return DltSync(
            self.project,
            "shop",
            environment="dev",
            warehouse_kind=self.warehouse.kind,
            documents=MongoFeed(self.mongo.factory),
            pii=pii,
        )

    def run(self, table: dict[str, object], pii: PiiPlan | None = None):
        adapter = self.adapter(pii)
        adapter.preflight(step(table), MONGO_SOURCE, self.warehouse.connection)
        return adapter.sync(step(table), MONGO_SOURCE, self.warehouse.connection)

    def staged(self, table: dict[str, object], pii: PiiPlan | None = None) -> None:
        adapter = self.adapter(pii)
        adapter.preflight(step(table), MONGO_SOURCE, self.warehouse.connection, STAGED)
        adapter.sync(step(table), MONGO_SOURCE, self.warehouse.connection, STAGED)
        adapter.swap(step(table), self.warehouse.connection, STAGED)

    def reset(self, table: dict[str, object]) -> tuple[str, ...]:
        return self.adapter().drop_tables_for_reload(
            step(table), ("orders",), self.warehouse.connection
        )


@pytest.fixture
def mongo_shop(tmp_path: Path, warehouse: Warehouse) -> MongoShop:
    return MongoShop(tmp_path, warehouse, FakeMongo())


def at(day: int) -> datetime:
    return datetime(2026, 3, day, 12, 0, tzinfo=UTC)


def orders(count: int) -> list[dict[str, Any]]:
    return [
        {"_id": f"o{n}", "updated_at": at(n), "qty": n, "items": [{"sku": f"s{n}", "x": n * 10}]}
        for n in range(1, count + 1)
    ]


@pytest.mark.parametrize(
    "table", [MONGO_FULL_REFRESH, MONGO_INCREMENTAL], ids=["full_refresh", "incremental"]
)
def test_a_mongo_main_and_child_column_loaded_as_bigint_are_hashed_after_the_reset(
    mongo_shop, table
):
    mongo_shop.mongo.add("orders", orders(2))
    mongo_shop.run(table)

    mongo_shop.reset(table)
    mongo_shop.mongo.add("orders", orders(2))
    mongo_shop.run(table, plan(qty="hash", orders__items_dot_x="hash"))

    main = mongo_shop.warehouse.column_types("orders")
    child = mongo_shop.warehouse.column_types("orders__items")
    assert main["qty"] == "varchar"
    assert child["x"] == "varchar"
    assert "qty__v_text" not in main
    assert "x__v_text" not in child
    assert sorted(r[0] for r in mongo_shop.warehouse.rows("SELECT qty FROM raw_shop.orders")) == (
        sorted([hmac_hex(1), hmac_hex(2)])
    )
    assert sorted(
        r[0] for r in mongo_shop.warehouse.rows("SELECT x FROM raw_shop.orders__items")
    ) == sorted([hmac_hex(10), hmac_hex(20)])


def test_a_reset_incremental_collection_is_read_from_the_start(mongo_shop):
    collection = mongo_shop.mongo.add("orders", orders(3))
    mongo_shop.run(MONGO_INCREMENTAL)
    pipeline = mongo_shop.adapter()._warehouse_pipeline(
        step(MONGO_INCREMENTAL), mongo_shop.warehouse.connection
    )
    assert saved_cursor(pipeline, step(MONGO_INCREMENTAL).tables[0]) is not None

    mongo_shop.reset(MONGO_INCREMENTAL)
    assert saved_cursor(pipeline, step(MONGO_INCREMENTAL).tables[0]) is None
    result = mongo_shop.run(MONGO_INCREMENTAL, plan(qty="hash"))

    assert result.rows_loaded["orders"] == len(collection.documents)
    assert mongo_shop.warehouse.rows("SELECT count(*) FROM raw_shop.orders") == [(3,)]


def test_a_swap_only_collection_and_its_child_tables_are_dropped_then_loaded_hashed(mongo_shop):
    mongo_shop.mongo.add("orders", orders(2))
    mongo_shop.staged(MONGO_FULL_REFRESH)
    warehouse = mongo_shop.warehouse
    assert warehouse.column_types("orders__items")["x"] == "bigint"

    mongo_shop.reset(MONGO_FULL_REFRESH)

    assert not {("raw_shop", "orders"), ("raw_shop", "orders__items")} & warehouse.tables()
    mongo_shop.staged(MONGO_FULL_REFRESH, plan(qty="hash", orders__items_dot_x="hash"))
    assert sorted(warehouse.rows("SELECT qty FROM raw_shop.orders")) == sorted(
        [(hmac_hex(1),), (hmac_hex(2),)]
    )
    assert sorted(warehouse.rows("SELECT x FROM raw_shop.orders__items")) == sorted(
        [(hmac_hex(10),), (hmac_hex(20),)]
    )


LOOK_ALIKES = {
    "raw_shop.orders__items": "sku text",
    "raw_shop.orders__items__tags": "sku text, _dlt_parent_id text",
    "raw_shop.orders_archive": "sku text, _dlt_parent_id text",
    "raw_shop.orders__notes": "sku text",
    "raw_other.orders": "sku text",
    "raw_other.orders__lines": "sku text, _dlt_parent_id text",
}


def add_look_alikes(warehouse: Warehouse) -> None:
    warehouse.execute("CREATE SCHEMA raw_other")
    for table, columns in LOOK_ALIKES.items():
        warehouse.execute(
            f"CREATE TABLE {table} ({columns})", f"INSERT INTO {table} (sku) VALUES ('{table}')"
        )


def look_alike_rows(warehouse: Warehouse) -> dict[str, list[tuple]]:
    return {table: warehouse.rows(f"SELECT sku FROM {table}") for table in LOOK_ALIKES}


def test_look_alike_tables_keep_their_rows_through_a_swap_and_a_reset(mongo_shop):
    kept = {table: [(table,)] for table in LOOK_ALIKES}
    documents = [{"_id": "o1", "lines": [{"sku": "a"}]}]
    mongo_shop.mongo.add("orders", documents)
    mongo_shop.staged(MONGO_FULL_REFRESH)
    add_look_alikes(mongo_shop.warehouse)

    mongo_shop.mongo.add("orders", [{"_id": "o1", "lines": []}])
    mongo_shop.staged(MONGO_FULL_REFRESH)

    assert mongo_shop.warehouse.rows("SELECT count(*) FROM raw_shop.orders__lines") == [(0,)]
    assert look_alike_rows(mongo_shop.warehouse) == kept

    mongo_shop.reset(MONGO_FULL_REFRESH)

    assert ("raw_shop", "orders") not in mongo_shop.warehouse.tables()
    assert ("raw_shop", "orders__lines") not in mongo_shop.warehouse.tables()
    assert look_alike_rows(mongo_shop.warehouse) == kept
