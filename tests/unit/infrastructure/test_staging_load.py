import base64
import hashlib
import hmac
import re
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import dlt
import duckdb
import pytest
from dlt.destinations.impl.duckdb.sql_client import DuckDbSqlClient
from dlt.destinations.impl.postgres.sql_client import Psycopg2SqlClient
from dlt.load.load import Load
from fakes import FakeLoadBaselineReader

from adops.application.pii_plan import PiiPlan
from adops.application.ports import (
    ResolvedConnection,
    ResolvedDuckDb,
    StepReport,
    StepStatus,
    WarehouseUnreachable,
)
from adops.application.run_pipeline import PlannedStep, SyncFailedError, run_step
from adops.domain.branch_environment import SchemaLayout, branch_environment_name
from adops.domain.checks import CheckName, CheckStatus
from adops.domain.leftover_staging import StagingVerdict, judge_schema
from adops.domain.pii import PiiTreatment
from adops.domain.pipeline import SyncStep
from adops.infrastructure import dlt_sync, staging_load
from adops.infrastructure.adops_store import WarehouseSnapshotStore
from adops.infrastructure.dlt_state_folder import ensure_warehouse_identity
from adops.infrastructure.dlt_sync import DltSync
from adops.infrastructure.sql_table_load import _resource
from adops.infrastructure.staging_load import (
    REPLACE_STRATEGY,
    SWAP_ATTEMPTS,
    open_staging,
    staging_pipeline_name,
    staging_schema,
)
from adops.infrastructure.warehouse_connections import (
    local_state_dir,
    source_engine,
    warehouse_destination,
)

CUSTOMERS = {"name": "customers", "mode": "full_refresh", "primary_key": "id"}
ORDERS = {"name": "orders", "mode": "full_refresh", "primary_key": "id"}
STAGED = frozenset({"customers"})
SALT = "pepper-for-staging-tests"
SECRET = "s3cr3t-staging-sentinel"
STAGING_PIPELINE = staging_pipeline_name("shop", "customers")
COPY = staging_schema(SchemaLayout.default(), "shop", "shop", "customers")
OLD_SHARED = "heavy_shop"


def step(*tables: dict[str, object], name: str = "customers", source: str = "shop") -> SyncStep:
    return SyncStep.model_validate({"name": name, "source": source, "tables": list(tables)})


CUSTOMERS_STEP = step(CUSTOMERS)


class DuckDbWarehouse:
    kind = "duckdb"

    def __init__(self, project: Path) -> None:
        self.path = project / "warehouse.duckdb"
        self.connection = ResolvedDuckDb(str(self.path))

    def rows(self, query: str) -> list[tuple]:
        with duckdb.connect(str(self.path)) as connection:
            return connection.execute(query).fetchall()

    def execute(self, *statements: str) -> None:
        with duckdb.connect(str(self.path)) as connection:
            for statement in statements:
                connection.execute(statement)


class PostgresWarehouse:
    kind = "postgres"

    def __init__(self, warehouse) -> None:
        self.connection = warehouse.connection
        self._warehouse = warehouse

    def rows(self, query: str) -> list[tuple]:
        return self._warehouse.rows(query)

    def execute(self, *statements: str) -> None:
        self._warehouse.execute(*statements)


class Shop:
    """A SQLite Source and a Warehouse of either kind in a temporary Project directory."""

    def __init__(self, project: Path, warehouse) -> None:
        self.project = project
        self.warehouse = warehouse
        self.source_path = project / "shop.db"
        self.source = ResolvedConnection(
            host="", port=0, database=str(self.source_path), user="", password=""
        )
        self.source_execute(
            "CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT)",
            "INSERT INTO customers VALUES (1, 'a@x'), (2, 'b@x'), (3, 'c@x')",
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, amount INTEGER)",
            "INSERT INTO orders VALUES (1, 10), (2, 20)",
        )

    def source_execute(self, *statements: str) -> None:
        with sqlite3.connect(self.source_path) as connection:
            for statement in statements:
                connection.execute(statement)

    def adapter(self, pii: PiiPlan | None = None, **layout: SchemaLayout) -> DltSync:
        return DltSync(
            self.project,
            "shop",
            environment="dev",
            source_kind="sqlite",
            warehouse_kind=self.warehouse.kind,
            pii=pii,
            **layout,
        )

    def light(self, sync_step: SyncStep = CUSTOMERS_STEP):
        return self.adapter().sync(sync_step, self.source, self.warehouse.connection)

    def heavy(self, sync_step: SyncStep = CUSTOMERS_STEP, staged: frozenset[str] = STAGED):
        adapter = self.adapter()
        result = adapter.sync(sync_step, self.source, self.warehouse.connection, staged)
        adapter.swap(sync_step, self.warehouse.connection, staged)
        return result

    def rows(self, query: str) -> list[tuple]:
        return self.warehouse.rows(query)

    def columns(self, schema: str, table: str) -> list[str]:
        found = self.rows(
            "SELECT column_name FROM information_schema.columns "
            f"WHERE table_schema = '{schema}' AND table_name = '{table}' ORDER BY ordinal_position"
        )
        return [name for (name,) in found if not name.startswith("_dlt")]

    def schemas(self) -> set[str]:
        return {
            name for (name,) in self.rows("SELECT schema_name FROM information_schema.schemata")
        }

    def customers(self, schema: str = "raw_shop") -> list[tuple]:
        return sorted(self.rows(f"SELECT id, email FROM {schema}.customers"))

    def staging_folder(self) -> Path:
        return local_state_dir(self.project, "dev") / STAGING_PIPELINE


@pytest.fixture(params=["duckdb", "postgres"])
def shop(request, tmp_path: Path) -> Shop:
    if request.param == "duckdb":
        return Shop(tmp_path, DuckDbWarehouse(tmp_path))
    return Shop(tmp_path, PostgresWarehouse(request.getfixturevalue("postgres_warehouse")))


@pytest.fixture
def postgres_shop(tmp_path: Path, postgres_warehouse) -> Shop:
    return Shop(tmp_path, PostgresWarehouse(postgres_warehouse))


def assert_no_staging_left(shop: Shop) -> None:
    assert not any("heavy_" in name for name in shop.schemas())
    assert not shop.staging_folder().exists()


def test_the_staging_copy_schema_is_private_to_one_pipeline_step_and_source():
    names = [
        staging_schema(SchemaLayout.default(), *key)
        for key in (
            ("shop", "shop", "customers"),
            ("shop", "shop", "orders"),
            ("shop", "crm", "customers"),
            ("shop", "a_b", "c"),
            ("shop", "a", "b_c"),
            ("shop_ab2c7", "shop", "customers"),
        )
    ]

    assert len(set(names)) == len(names)
    assert all(re.fullmatch(r"heavy_shop(_ab2c7)?_[a-z2-7]{5}", name) for name in names)
    assert staging_pipeline_name("shop", "customers") == "adops_shop_customers-heavy"


def test_the_staging_copy_schema_is_the_same_in_every_process_and_keeps_the_branch_prefix():
    token = base64.b32encode(hashlib.sha256(b"shop\0customers\0shop").digest()).decode()[:5].lower()
    branch = SchemaLayout.for_branch("br_feature_x")

    assert COPY == f"heavy_shop_{token}"
    assert staging_schema(branch, "shop", "shop", "customers") == f"br_feature_x__{COPY}"


@pytest.mark.parametrize("length", [51, 52, 63])
def test_a_long_source_name_is_cut_so_the_schema_fits_63_bytes(length):
    source = "s" * length

    name = staging_schema(SchemaLayout.default(), source, "shop", "customers")

    assert len(name) == 63
    assert name[:-6] == "heavy_" + "s" * 51
    assert name != staging_schema(SchemaLayout.default(), source + "x", "shop", "customers")


def test_a_heavy_load_waits_in_the_staging_copy_measured_there_until_the_swap(shop):
    shop.light()
    shop.source_execute("INSERT INTO customers VALUES (4, 'd@x'), (5, 'e@x')")
    adapter = shop.adapter()

    result = adapter.sync(CUSTOMERS_STEP, shop.source, shop.warehouse.connection, STAGED)

    facts = result.load_facts["customers"]
    assert (facts.warehouse_rows_before, facts.warehouse_rows_after) == (3, 5)
    assert facts.source_rows == 5
    assert result.rows_loaded == {"customers": 5}
    assert shop.rows("SELECT count(*) FROM raw_shop.customers") == [(3,)]
    assert shop.rows(f"SELECT count(*) FROM {COPY}.customers") == [(5,)]

    adapter.swap(CUSTOMERS_STEP, shop.warehouse.connection, STAGED)

    assert shop.rows("SELECT count(*) FROM raw_shop.customers") == [(5,)]
    assert_no_staging_left(shop)


def test_the_first_ever_heavy_load_creates_the_visible_table_with_the_rows(shop):
    result = shop.heavy()

    assert result.load_facts["customers"].warehouse_rows_before == 0
    assert shop.customers() == [(1, "a@x"), (2, "b@x"), (3, "c@x")]
    assert shop.columns("raw_shop", "customers") == ["id", "email"]
    assert_no_staging_left(shop)


def test_a_source_table_now_empty_empties_the_visible_table_as_a_direct_load_does(shop):
    shop.light()
    shop.source_execute("DELETE FROM customers")

    result = shop.heavy()

    assert result.load_facts["customers"].warehouse_rows_after == 0
    assert shop.customers() == []
    assert_no_staging_left(shop)


def test_an_empty_first_heavy_load_creates_no_visible_table(shop):
    shop.source_execute("DELETE FROM customers")

    shop.heavy()

    assert shop.columns("raw_shop", "customers") == []
    assert_no_staging_left(shop)


def test_a_discard_keeps_yesterdays_rows_and_columns(shop):
    shop.light()
    yesterday = shop.customers()
    shop.source_execute(
        "ALTER TABLE customers ADD COLUMN tier TEXT",
        "UPDATE customers SET email = 'changed', tier = 'gold'",
    )
    adapter = shop.adapter()
    adapter.sync(CUSTOMERS_STEP, shop.source, shop.warehouse.connection, STAGED)

    adapter.discard(CUSTOMERS_STEP, shop.warehouse.connection, STAGED)

    assert shop.customers() == yesterday
    assert shop.columns("raw_shop", "customers") == ["id", "email"]
    assert_no_staging_left(shop)


def test_the_swap_keeps_a_dependent_view_working(shop):
    shop.light()
    shop.warehouse.execute("CREATE VIEW raw_shop.customer_ids AS SELECT id FROM raw_shop.customers")
    shop.source_execute("INSERT INTO customers VALUES (4, 'd@x')")

    shop.heavy()

    assert shop.rows("SELECT count(*) FROM raw_shop.customer_ids") == [(4,)]


def test_the_swap_keeps_the_postgres_table_identity(postgres_shop):
    oid = "SELECT 'raw_shop.customers'::regclass::oid"
    postgres_shop.light()
    before = postgres_shop.rows(oid)

    postgres_shop.heavy()

    assert postgres_shop.rows(oid) == before


def test_a_source_column_added_between_heavy_runs_is_swapped_in_with_its_values(shop):
    shop.heavy()
    shop.source_execute(
        "ALTER TABLE customers ADD COLUMN tier TEXT", "UPDATE customers SET tier = 'gold'"
    )

    shop.heavy()

    assert shop.columns("raw_shop", "customers") == ["id", "email", "tier"]
    assert shop.rows("SELECT DISTINCT tier FROM raw_shop.customers") == [("gold",)]


def test_a_failing_insert_on_the_second_table_rolls_back_the_first(shop):
    both = step(CUSTOMERS, ORDERS, name="customers")
    staged = frozenset({"customers", "orders"})
    shop.light(both)
    yesterday = shop.customers()
    shop.source_execute("UPDATE customers SET email = 'changed'")
    adapter = shop.adapter()
    adapter.sync(both, shop.source, shop.warehouse.connection, staged)
    shop.warehouse.execute(
        f"ALTER TABLE {COPY}.orders ADD COLUMN broken VARCHAR",
        "ALTER TABLE raw_shop.orders ADD COLUMN broken BIGINT",
        f"UPDATE {COPY}.orders SET broken = 'not a number'",
    )

    with pytest.raises(SyncFailedError) as caught:
        adapter.swap(both, shop.warehouse.connection, staged)

    assert str(caught.value) == "Pipeline shop, Step customers: swap failed"
    assert shop.customers() == yesterday


def test_an_unstaged_table_of_the_same_step_loads_straight_into_the_visible_table(shop):
    both = step(CUSTOMERS, ORDERS, name="customers")
    adapter = shop.adapter()

    result = adapter.sync(both, shop.source, shop.warehouse.connection, STAGED)

    assert result.load_facts["orders"].warehouse_rows_after == 2
    assert shop.rows("SELECT count(*) FROM raw_shop.orders") == [(2,)]
    assert shop.columns(COPY, "orders") == []
    assert shop.columns(COPY, "customers") == ["id", "email"]
    adapter.swap(both, shop.warehouse.connection, STAGED)
    assert shop.rows("SELECT count(*) FROM raw_shop.customers") == [(3,)]


ORDER_ITEMS = {**ORDERS, "name": "orders__items"}
ORDER_ITEMS_STEP = step(ORDER_ITEMS, name="items")
NEIGHBOUR_STEP = step({**ORDERS, "name": "orders_items"}, name="neighbour")


@pytest.fixture
def neighbours(shop) -> Shop:
    """orders__items loaded beside orders_items, a table of its own."""
    shop.source_execute(
        "CREATE TABLE orders__items (id INTEGER PRIMARY KEY, amount INTEGER NOT NULL)",
        "INSERT INTO orders__items VALUES (1, 10), (2, 20)",
        "CREATE TABLE orders_items (id INTEGER PRIMARY KEY, amount INTEGER NOT NULL)",
        "INSERT INTO orders_items VALUES (7, 70), (8, 80), (9, 90), (10, 100)",
    )
    shop.light(ORDER_ITEMS_STEP)
    shop.light(NEIGHBOUR_STEP)
    return shop


def load_order_items(shop: Shop, *, staged: bool):
    if staged:
        return shop.heavy(ORDER_ITEMS_STEP, frozenset({"orders__items"}))
    return shop.light(ORDER_ITEMS_STEP)


def assert_neighbour_untouched(shop: Shop) -> None:
    rows = shop.rows("SELECT id, amount FROM raw_shop.orders_items ORDER BY id")
    assert rows == [(7, 70), (8, 80), (9, 90), (10, 100)]


@pytest.mark.parametrize("staged", [True, False], ids=["staged", "direct"])
def test_a_double_underscore_table_is_refreshed_and_counted_apart_from_its_neighbour(
    neighbours, staged
):
    neighbours.source_execute(
        "UPDATE orders__items SET amount = 11 WHERE id = 1",
        "INSERT INTO orders__items VALUES (3, 30)",
    )

    result = load_order_items(neighbours, staged=staged)

    rows = neighbours.rows("SELECT id, amount FROM raw_shop.orders__items ORDER BY id")
    assert rows == [(1, 11), (2, 20), (3, 30)]
    assert_neighbour_untouched(neighbours)
    facts = result.load_facts["orders__items"]
    assert (facts.warehouse_rows_before, facts.warehouse_rows_after) == (2, 3)
    assert result.rows_loaded == {"orders__items": 3}


@pytest.mark.parametrize("staged", [True, False], ids=["staged", "direct"])
def test_a_retyped_column_is_compared_with_the_double_underscore_table_itself(neighbours, staged):
    neighbours.source_execute(
        "DROP TABLE orders__items",
        "CREATE TABLE orders__items (id INTEGER PRIMARY KEY, amount TEXT NOT NULL)",
        "INSERT INTO orders__items VALUES (1, 'ten')",
    )

    load_order_items(neighbours, staged=staged)

    rows = neighbours.rows("SELECT id, amount, amount__v_text FROM raw_shop.orders__items")
    assert rows == [(1, None, "ten")]
    nullable = neighbours.rows(
        "SELECT table_name, is_nullable FROM information_schema.columns "
        "WHERE table_schema = 'raw_shop' AND column_name = 'amount' ORDER BY table_name"
    )
    assert sorted(nullable) == [("orders__items", "YES"), ("orders_items", "NO")]
    assert_neighbour_untouched(neighbours)


def test_a_reload_drops_the_double_underscore_table_and_not_its_neighbour(neighbours):
    neighbours.adapter().drop_tables_for_reload(
        ORDER_ITEMS_STEP, ["orders__items"], neighbours.warehouse.connection
    )

    assert neighbours.columns("raw_shop", "orders__items") == []
    assert_neighbour_untouched(neighbours)


def test_a_staging_copy_left_by_a_killed_run_is_dropped_before_the_next_load(shop):
    shop.adapter().sync(CUSTOMERS_STEP, shop.source, shop.warehouse.connection, STAGED)
    shop.warehouse.execute(f"ALTER TABLE {COPY}.customers ADD COLUMN ghost VARCHAR")

    shop.heavy()

    assert "ghost" not in shop.columns("raw_shop", "customers")
    assert shop.customers() == [(1, "a@x"), (2, "b@x"), (3, "c@x")]
    assert_no_staging_left(shop)


def test_a_pending_staging_load_left_by_a_killed_run_is_never_replayed(shop):
    shop.light()
    pipelines_dir = local_state_dir(shop.project, "dev")
    destination = warehouse_destination(
        shop.warehouse.kind,
        shop.warehouse.connection,
        shop.project,
        replace_strategy=REPLACE_STRATEGY,
    )
    killed = open_staging(pipelines_dir, STAGING_PIPELINE, destination, COPY)
    stale = dlt.resource([{"id": 99, "email": "stale"}], name="customers")
    killed.extract(stale, write_disposition="replace")
    killed.normalize()
    assert killed.has_pending_data

    shop.heavy()

    assert shop.customers() == [(1, "a@x"), (2, "b@x"), (3, "c@x")]
    assert_no_staging_left(shop)


def test_a_swap_leaves_no_staging_rows_in_the_raw_schemas_dlt_tables(shop):
    shop.heavy()
    shop.light()

    loads = shop.rows("SELECT DISTINCT schema_name FROM raw_shop._dlt_loads")
    versions = shop.rows("SELECT DISTINCT schema_name FROM raw_shop._dlt_version")
    assert loads == versions == [("adops_shop_customers",)]


def test_two_steps_on_one_source_have_separate_copies(shop):
    orders_step = step(ORDERS, name="orders")
    orders_copy = staging_schema(SchemaLayout.default(), "shop", "shop", "orders")
    other = shop.adapter()
    other.sync(orders_step, shop.source, shop.warehouse.connection, frozenset({"orders"}))

    shop.heavy()

    assert COPY not in shop.schemas()
    assert shop.rows(f"SELECT count(*) FROM {orders_copy}.orders") == [(2,)]
    other.swap(orders_step, shop.warehouse.connection, frozenset({"orders"}))
    assert shop.rows("SELECT count(*) FROM raw_shop.orders") == [(2,)]
    assert_no_staging_left(shop)


@pytest.mark.parametrize("branch", [None, "br_x"])
@pytest.mark.parametrize("source", ["shop", "my__shop"])
def test_dlt_creates_exactly_the_schema_adops_computes(shop, branch, source):
    layout = SchemaLayout.default() if branch is None else SchemaLayout.for_branch(branch)
    sync_step = step(CUSTOMERS, source=source)
    adapter = shop.adapter(layout=layout)

    adapter.sync(sync_step, shop.source, shop.warehouse.connection, STAGED)

    hidden = {name for name in shop.schemas() if "heavy_" in name}
    assert hidden == {staging_schema(layout, source, "shop", "customers")}
    adapter.swap(sync_step, shop.warehouse.connection, STAGED)
    assert_no_staging_left(shop)


def test_the_longest_schema_name_is_created_whole_on_postgres(postgres_shop):
    source = "s" * 30
    layout = SchemaLayout.for_branch(branch_environment_name("feature/" + "x" * 90, source))
    name = staging_schema(layout, source, "shop", "customers")
    sync_step = step(CUSTOMERS, source=source)
    adapter = postgres_shop.adapter(layout=layout)

    adapter.sync(sync_step, postgres_shop.source, postgres_shop.warehouse.connection, STAGED)

    assert len(name) == 63 and name in postgres_shop.schemas()
    adapter.swap(sync_step, postgres_shop.warehouse.connection, STAGED)
    assert postgres_shop.customers(layout.raw(source)) == [(1, "a@x"), (2, "b@x"), (3, "c@x")]
    assert_no_staging_left(postgres_shop)


# A lost Staging Copy never empties the visible table


def staged_change(shop: Shop, sync_step: SyncStep, staged: frozenset[str]) -> DltSync:
    shop.light(sync_step)
    shop.source_execute("UPDATE customers SET email = 'changed'")
    adapter = shop.adapter()
    adapter.sync(sync_step, shop.source, shop.warehouse.connection, staged)
    return adapter


def assert_swap_fails(shop: Shop, adapter: DltSync, sync_step: SyncStep, staged: frozenset[str]):
    with pytest.raises(SyncFailedError) as caught:
        adapter.swap(sync_step, shop.warehouse.connection, staged)
    assert str(caught.value) == "Pipeline shop, Step customers: swap failed"
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


def test_a_copy_lost_after_a_load_with_rows_fails_the_swap_and_keeps_yesterdays_rows(shop):
    adapter = staged_change(shop, CUSTOMERS_STEP, STAGED)
    shop.warehouse.execute(f"DROP TABLE {COPY}.customers")

    assert_swap_fails(shop, adapter, CUSTOMERS_STEP, STAGED)

    assert shop.customers() == [(1, "a@x"), (2, "b@x"), (3, "c@x")]


def test_a_whole_lost_schema_fails_the_swap_and_keeps_yesterdays_rows(shop):
    adapter = staged_change(shop, CUSTOMERS_STEP, STAGED)
    shop.warehouse.execute(f"DROP SCHEMA {COPY} CASCADE")

    assert_swap_fails(shop, adapter, CUSTOMERS_STEP, STAGED)

    assert shop.customers() == [(1, "a@x"), (2, "b@x"), (3, "c@x")]


def test_a_lost_second_copy_also_keeps_the_first_tables_rows(shop):
    both, staged = step(CUSTOMERS, ORDERS), frozenset({"customers", "orders"})
    adapter = staged_change(shop, both, staged)
    shop.warehouse.execute(f"DROP TABLE {COPY}.orders")

    assert_swap_fails(shop, adapter, both, staged)

    assert shop.customers() == [(1, "a@x"), (2, "b@x"), (3, "c@x")]
    assert shop.rows("SELECT count(*) FROM raw_shop.orders") == [(2,)]


def test_a_lost_copy_of_a_table_dlt_renames_is_noticed_too(shop):
    shop.source_execute(
        "CREATE TABLE OrderLines (id INTEGER PRIMARY KEY)", "INSERT INTO OrderLines VALUES (1)"
    )
    lines = step({**CUSTOMERS, "name": "OrderLines"})
    staged = frozenset({"OrderLines"})
    shop.heavy(lines, staged)
    adapter = shop.adapter()
    adapter.sync(lines, shop.source, shop.warehouse.connection, staged)
    shop.warehouse.execute(f"DROP TABLE {COPY}.order_lines")

    assert_swap_fails(shop, adapter, lines, staged)

    assert shop.rows("SELECT id FROM raw_shop.order_lines") == [(1,)]


# Locks, and which errors are tried again


@pytest.fixture
def statements(monkeypatch) -> list[str]:
    """Every statement sent to the Warehouse, with BEGIN for each transaction opened."""
    sent: list[str] = []

    def record(client: type) -> None:
        execute_sql, begin_transaction = client.execute_sql, client.begin_transaction

        def recording_execute(self, sql, *args, **kwargs):
            sent.append(str(sql))
            return execute_sql(self, sql, *args, **kwargs)

        def recording_begin(self):
            sent.append("BEGIN")
            return begin_transaction(self)

        monkeypatch.setattr(client, "execute_sql", recording_execute)
        monkeypatch.setattr(client, "begin_transaction", recording_begin)

    record(DuckDbSqlClient)
    record(Psycopg2SqlClient)
    return sent


def writes(statements: list[str]) -> list[str]:
    return [sql for sql in statements if not sql.startswith("SELECT")]


def test_a_swap_locks_every_visible_table_first_in_one_fixed_order(postgres_shop, statements):
    children = {"orders": 0, "customers": 0, "orders__items": 0}
    postgres_shop.warehouse.execute(
        "CREATE SCHEMA raw_shop",
        *(f"CREATE TABLE raw_shop.{name} (id BIGINT)" for name in children),
    )
    copy = postgres_shop.adapter()._copy(CUSTOMERS_STEP, postgres_shop.warehouse.connection)

    for tables in (children, dict(reversed(children.items()))):
        statements.clear()
        copy.swap(tables)

        assert writes(statements)[:2] == [
            "BEGIN",
            'LOCK TABLE "raw_shop"."customers", "raw_shop"."orders", "raw_shop"."orders__items" '
            "IN ACCESS EXCLUSIVE MODE",
        ]


@pytest.mark.parametrize("loaded", [["customers"], []], ids=["one-missing", "both-missing"])
def test_a_visible_table_that_does_not_exist_yet_is_not_locked(postgres_shop, statements, loaded):
    both, staged = step(CUSTOMERS, ORDERS), frozenset({"customers", "orders"})
    if loaded:
        postgres_shop.light()
    adapter = postgres_shop.adapter()
    adapter.sync(both, postgres_shop.source, postgres_shop.warehouse.connection, staged)
    statements.clear()

    adapter.swap(both, postgres_shop.warehouse.connection, staged)

    locks = [sql for sql in statements if sql.startswith("LOCK")]
    assert locks == [f'LOCK TABLE "raw_shop"."{name}" IN ACCESS EXCLUSIVE MODE' for name in loaded]
    assert postgres_shop.customers() == [(1, "a@x"), (2, "b@x"), (3, "c@x")]
    assert postgres_shop.rows("SELECT count(*) FROM raw_shop.orders") == [(2,)]


def test_a_duckdb_swap_sends_the_same_statements_as_before(tmp_path, statements):
    shop = Shop(tmp_path, DuckDbWarehouse(tmp_path))
    adapter = staged_change(shop, CUSTOMERS_STEP, STAGED)
    statements.clear()

    adapter.swap(CUSTOMERS_STEP, shop.warehouse.connection, STAGED)

    begin, emptied, inserted, dropped = writes(statements)
    assert (begin, emptied) == ("BEGIN", 'DELETE FROM "raw_shop"."customers"')
    assert inserted.startswith('INSERT INTO "raw_shop"."customers" (')
    assert dropped == f'DROP SCHEMA IF EXISTS "{COPY}" CASCADE'
    assert len(statements) == 6


def test_a_swap_refused_by_a_data_table_is_not_tried_again(shop, statements):
    adapter = staged_change(shop, CUSTOMERS_STEP, STAGED)
    shop.warehouse.execute("CREATE UNIQUE INDEX one_email ON raw_shop.customers (email)")
    statements.clear()

    assert_swap_fails(shop, adapter, CUSTOMERS_STEP, STAGED)

    assert statements.count("BEGIN") == 1
    assert shop.customers() == [(1, "a@x"), (2, "b@x"), (3, "c@x")]


def test_a_swap_that_clashes_every_time_gives_up_and_keeps_yesterdays_rows(
    postgres_shop, statements
):
    both, staged = step(CUSTOMERS, ORDERS), frozenset({"customers", "orders"})
    adapter = staged_change(postgres_shop, both, staged)
    postgres_shop.warehouse.execute(
        "CREATE FUNCTION raw_shop.clash() RETURNS trigger LANGUAGE plpgsql AS "
        f"$$ BEGIN RAISE EXCEPTION '{SECRET}' USING ERRCODE = 'deadlock_detected'; END $$",
        "CREATE TRIGGER clash BEFORE INSERT ON raw_shop.orders "
        "FOR EACH ROW EXECUTE FUNCTION raw_shop.clash()",
    )
    statements.clear()

    assert_swap_fails(postgres_shop, adapter, both, staged)

    assert statements.count("BEGIN") == SWAP_ATTEMPTS
    assert postgres_shop.customers() == [(1, "a@x"), (2, "b@x"), (3, "c@x")]
    assert postgres_shop.rows("SELECT count(*) FROM raw_shop.orders") == [(2,)]


# Clean-up


def refuse_to_clear(*_args: object) -> None:
    raise RuntimeError(SECRET)


def test_a_clean_up_failing_after_the_swap_is_harmless_and_the_next_load_drops_the_rest(
    shop, monkeypatch
):
    adapter = staged_change(shop, CUSTOMERS_STEP, STAGED)
    with monkeypatch.context() as patched:
        patched.setattr(staging_load, "clear", refuse_to_clear)
        notes = adapter.swap(CUSTOMERS_STEP, shop.warehouse.connection, STAGED)

    assert notes == (
        f"The new rows are visible, but the Staging Copy {COPY} could not be dropped; "
        "the Step's next staged load drops it",
    )
    assert {email for _, email in shop.customers()} == {"changed"}
    assert COPY in shop.schemas()
    assert not shop.staging_folder().exists()
    shop.warehouse.execute(f"ALTER TABLE {COPY}.customers ADD COLUMN ghost VARCHAR")

    shop.heavy()

    assert shop.columns("raw_shop", "customers") == ["id", "email"]
    assert_no_staging_left(shop)


def test_a_clean_up_failing_before_a_load_is_reported(shop, monkeypatch):
    monkeypatch.setattr(staging_load, "clear", refuse_to_clear)

    with pytest.raises(SyncFailedError) as caught:
        shop.adapter().sync(CUSTOMERS_STEP, shop.source, shop.warehouse.connection, STAGED)

    assert str(caught.value) == ("Pipeline shop, Step customers: clearing its Staging Copy failed")


def test_a_staged_load_drops_only_its_own_tables_from_the_old_shared_schema(shop):
    linked = "(id BIGINT, _dlt_parent_id VARCHAR)"
    shop.warehouse.execute(
        f"CREATE SCHEMA {OLD_SHARED}",
        f"CREATE TABLE {OLD_SHARED}.customers (id BIGINT)",
        f"CREATE TABLE {OLD_SHARED}.customers__phones {linked}",
        f"CREATE TABLE {OLD_SHARED}.customers__archive (id BIGINT)",
        f"CREATE TABLE {OLD_SHARED}.orders (id BIGINT)",
        f"CREATE TABLE {OLD_SHARED}.orders__items {linked}",
        f"CREATE TABLE {OLD_SHARED}._dlt_loads (load_id VARCHAR)",
    )

    shop.heavy()

    left = shop.rows(
        f"SELECT table_name FROM information_schema.tables WHERE table_schema = '{OLD_SHARED}'"
    )
    assert {name for (name,) in left} == {
        "customers__archive",
        "orders",
        "orders__items",
        "_dlt_loads",
    }
    assert shop.customers() == [(1, "a@x"), (2, "b@x"), (3, "c@x")]
    assert COPY not in shop.schemas()


def test_a_branch_loads_into_its_own_prefixed_staging_copy(shop):
    layout = SchemaLayout.for_branch("br_x")
    adapter = shop.adapter(layout=layout)

    adapter.sync(CUSTOMERS_STEP, shop.source, shop.warehouse.connection, STAGED)

    assert f"br_x__{COPY}" in shop.schemas()
    assert COPY not in shop.schemas()
    adapter.swap(CUSTOMERS_STEP, shop.warehouse.connection, STAGED)
    assert shop.customers("br_x__raw_shop") == [(1, "a@x"), (2, "b@x"), (3, "c@x")]
    assert_no_staging_left(shop)


def assert_proven_staging_copy(shop: Shop, schema: str, *markers: str) -> None:
    found = shop.rows(f"SELECT DISTINCT schema_name FROM {schema}._dlt_version")
    assert sorted(name for (name,) in found) == sorted(markers)
    assert judge_schema(schema, markers) is StagingVerdict.PROVEN


def test_a_staged_load_leaves_a_marker_that_proves_its_staging_copy(shop):
    shop.adapter().sync(CUSTOMERS_STEP, shop.source, shop.warehouse.connection, STAGED)

    assert_proven_staging_copy(shop, COPY, "adops_shop_customers_heavy")


def test_a_branch_staged_load_leaves_a_marker_that_proves_its_staging_copy(shop):
    adapter = shop.adapter(layout=SchemaLayout.for_branch("br_x"))

    adapter.sync(CUSTOMERS_STEP, shop.source, shop.warehouse.connection, STAGED)

    assert_proven_staging_copy(shop, f"br_x__{COPY}", "adops_shop_customers_heavy")


def test_a_staged_load_killed_once_its_tables_exist_leaves_a_proven_staging_copy(shop, monkeypatch):
    def killed(*_args, **_kwargs):
        raise RuntimeError("killed")

    monkeypatch.setattr(Load, "start_new_jobs", killed)

    with pytest.raises(SyncFailedError):
        shop.adapter().sync(CUSTOMERS_STEP, shop.source, shop.warehouse.connection, STAGED)

    assert shop.rows(f"SELECT count(*) FROM {COPY}.customers") == [(0,)]
    assert shop.rows(f"SELECT count(*) FROM {COPY}._dlt_loads") == [(0,)]
    assert_proven_staging_copy(shop, COPY, "adops_shop_customers_heavy")


def test_loads_into_the_old_shared_schema_leave_one_proving_marker_per_step(shop):
    destination = warehouse_destination(
        shop.warehouse.kind,
        shop.warehouse.connection,
        shop.project,
        replace_strategy=REPLACE_STRATEGY,
    )
    for name in ("customers", "orders"):
        pipeline = open_staging(
            local_state_dir(shop.project, "dev"),
            staging_pipeline_name("shop", name),
            destination,
            OLD_SHARED,
        )
        pipeline.run(dlt.resource([{"id": 1}], name=name), write_disposition="replace")

    assert_proven_staging_copy(
        shop, OLD_SHARED, "adops_shop_customers_heavy", "adops_shop_orders_heavy"
    )


def test_a_direct_load_of_a_step_named_heavy_does_not_prove_its_raw_schema(shop):
    shop.light(step(CUSTOMERS, name="customers_heavy"))

    markers = [
        name for (name,) in shop.rows("SELECT DISTINCT schema_name FROM raw_shop._dlt_version")
    ]

    assert markers == ["adops_shop_customers_heavy"]
    assert judge_schema("raw_shop", markers) is StagingVerdict.IGNORED


def test_a_table_moves_from_staged_to_direct_loads_and_back(shop):
    shop.heavy()
    shop.source_execute(
        "ALTER TABLE customers ADD COLUMN tier TEXT", "UPDATE customers SET tier = 'gold'"
    )
    shop.heavy()
    shop.source_execute("INSERT INTO customers VALUES (4, 'd@x', 'silver')")

    light = shop.light()

    assert light.load_facts["customers"].warehouse_rows_after == 4
    assert shop.rows("SELECT id, tier FROM raw_shop.customers WHERE id = 4") == [(4, "silver")]
    shop.source_execute(
        "ALTER TABLE customers ADD COLUMN region TEXT", "UPDATE customers SET region = 'eu'"
    )

    heavy = shop.heavy()

    assert heavy.load_facts["customers"].warehouse_rows_after == 4
    assert shop.columns("raw_shop", "customers") == ["id", "email", "tier", "region"]
    assert shop.rows("SELECT count(*) FROM raw_shop.customers WHERE region = 'eu'") == [(4,)]
    assert_no_staging_left(shop)


def test_a_hashed_column_arrives_hashed_in_the_staging_copy(shop):
    pii = PiiPlan({("customers", "customers"): {"email": PiiTreatment("hash")}}, SALT)
    adapter = shop.adapter(pii=pii)

    adapter.sync(CUSTOMERS_STEP, shop.source, shop.warehouse.connection, STAGED)

    expected = hmac.new(SALT.encode(), b"a@x", hashlib.sha256).hexdigest()
    assert shop.rows(f"SELECT email FROM {COPY}.customers WHERE id = 1") == [(expected,)]
    adapter.discard(CUSTOMERS_STEP, shop.warehouse.connection, STAGED)


def test_swap_and_discard_of_tables_this_adapter_never_staged_touch_nothing(shop):
    shop.light()
    adapter = shop.adapter()

    adapter.swap(CUSTOMERS_STEP, shop.warehouse.connection, STAGED)
    adapter.discard(CUSTOMERS_STEP, shop.warehouse.connection, STAGED)

    assert shop.customers() == [(1, "a@x"), (2, "b@x"), (3, "c@x")]


def test_an_unreachable_warehouse_at_step_start_is_reported_as_such(tmp_path):
    shop = Shop(tmp_path, DuckDbWarehouse(tmp_path))
    unreachable = ResolvedConnection(
        host="127.0.0.1", port=1, database="shop", user="shop", password=SECRET
    )
    adapter = DltSync(
        tmp_path, "shop", environment="dev", source_kind="sqlite", warehouse_kind="postgres"
    )

    with pytest.raises(WarehouseUnreachable):
        adapter.sync(CUSTOMERS_STEP, shop.source, unreachable, STAGED)


# An unfinished direct load left by a killed run

PAID_ORDERS = {**ORDERS, "mode": "incremental", "cursor": "amount"}
MIXED_STEP = step(CUSTOMERS, PAID_ORDERS)


def dropped_for_staging(tables: str) -> tuple[str, ...]:
    return (
        f"Dropped an unfinished load for {tables}: staged tables load through a Staging Copy; "
        "the rows will be read again",
    )


def own_pipeline(shop: Shop, sync_step: SyncStep) -> dlt.Pipeline:
    return shop.adapter()._warehouse_pipeline(sync_step, shop.warehouse.connection)


def leave_an_unfinished_direct_load(
    shop: Shop, sync_step: SyncStep, *tables: str, normalized: bool = True
) -> None:
    pipeline = own_pipeline(shop, sync_step)
    engine = source_engine("sqlite", shop.source)
    try:
        pipeline.extract([_resource(engine, t) for t in sync_step.tables if t.name in tables])
        if normalized:
            pipeline.normalize()
    finally:
        engine.dispose()
    assert pipeline.has_pending_data


@pytest.mark.parametrize("normalized", [False, True], ids=["extracted", "normalized"])
@pytest.mark.parametrize(
    ("name", "loaded"),
    [
        ("customers", "customers"),
        ("CustomerList", "customer_list"),
        ("customer__list", "customer__list"),
    ],
)
def test_a_leftover_of_a_staged_table_is_dropped_before_the_load_and_never_comes_back(
    shop, name, loaded, normalized
):
    if name != "customers":
        shop.source_execute(f"CREATE TABLE {name} AS SELECT * FROM customers")
    sync_step, staged = step({**CUSTOMERS, "name": name}), frozenset({name})
    shop.light(sync_step)
    shop.source_execute(f"INSERT INTO {name} VALUES (99, 'ghost')")
    leave_an_unfinished_direct_load(shop, sync_step, name, normalized=normalized)
    shop.source_execute(f"DELETE FROM {name} WHERE id = 99")
    adapter = shop.adapter()

    result = adapter.sync(sync_step, shop.source, shop.warehouse.connection, staged)

    ids = f"SELECT id FROM raw_shop.{loaded} ORDER BY id"
    assert shop.rows(ids) == [(1,), (2,), (3,)]
    assert not own_pipeline(shop, sync_step).has_pending_data
    assert result.notes == dropped_for_staging(loaded)
    adapter.discard(sync_step, shop.warehouse.connection, staged)

    assert shop.light(sync_step).notes == ()
    assert shop.rows(ids) == [(1,), (2,), (3,)]


def paid_orders_after_a_killed_mixed_run(shop: Shop, *left: str):
    shop.light(MIXED_STEP)
    shop.source_execute(
        "INSERT INTO customers VALUES (99, 'ghost')", "INSERT INTO orders VALUES (3, 30)"
    )
    leave_an_unfinished_direct_load(shop, MIXED_STEP, *left)
    shop.source_execute("DELETE FROM customers WHERE id = 99", "INSERT INTO orders VALUES (4, 40)")
    adapter = shop.adapter()
    result = adapter.sync(MIXED_STEP, shop.source, shop.warehouse.connection, STAGED)
    assert shop.customers() == [(1, "a@x"), (2, "b@x"), (3, "c@x")]
    adapter.swap(MIXED_STEP, shop.warehouse.connection, STAGED)
    assert shop.rows("SELECT id FROM raw_shop.orders ORDER BY id") == [(1,), (2,), (3,), (4,)]
    return result


def test_dropping_a_mixed_leftover_reads_its_incremental_rows_again(shop):
    result = paid_orders_after_a_killed_mixed_run(shop, "customers", "orders")

    assert result.notes == dropped_for_staging("customers")
    assert result.rows_loaded["orders"] == 2
    assert result.load_facts["orders"].cursor_max_before == 20
    assert result.load_facts["orders"].cursor_max_after == 40


def test_a_leftover_without_a_staged_table_is_finished_as_before(shop):
    result = paid_orders_after_a_killed_mixed_run(shop, "orders")

    assert result.notes == ()
    assert result.rows_loaded["orders"] == 1
    assert result.load_facts["orders"].cursor_max_before == 30


def test_a_leftover_read_under_other_pii_settings_keeps_its_own_note(shop):
    shop.light()
    leave_an_unfinished_direct_load(shop, CUSTOMERS_STEP, "customers")
    pii = PiiPlan({("customers", "customers"): {"email": PiiTreatment("hash")}}, SALT)

    result = shop.adapter(pii=pii).sync(
        CUSTOMERS_STEP, shop.source, shop.warehouse.connection, STAGED
    )

    (note,) = result.notes
    assert "it was read under different pii: settings" in note


def test_a_direct_full_refresh_still_finishes_a_leftover(shop):
    shop.light()
    leave_an_unfinished_direct_load(shop, CUSTOMERS_STEP, "customers")

    assert shop.light().notes == ()
    assert shop.customers() == [(1, "a@x"), (2, "b@x"), (3, "c@x")]


def test_the_leftover_is_settled_before_the_staging_copy_is_opened(shop, monkeypatch):
    shop.light()
    leave_an_unfinished_direct_load(shop, CUSTOMERS_STEP, "customers")
    order = record_settling(monkeypatch)

    shop.heavy()

    assert order == ["settled", "opened"]


def record_settling(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    order: list[str] = []
    for owner, name, event in (
        (dlt_sync, "_finish_pending_load", "settled"),
        (staging_load, "open_staging", "opened"),
    ):
        original = getattr(owner, name)

        def recorded(*args, original=original, event=event, **kwargs):
            order.append(event)
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, name, recorded)
    return order


def test_a_failure_while_settling_is_reported_without_driver_text(shop, monkeypatch):
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(dlt_sync, "_finish_pending_load", refuse)

    with pytest.raises(SyncFailedError) as caught:
        shop.adapter().sync(CUSTOMERS_STEP, shop.source, shop.warehouse.connection, STAGED)

    assert str(caught.value) == "Pipeline shop, Step customers, table customers: load failed"


# Light tables through a whole Step: measured under the limit, so staged but never batched

INVOICES = {"name": "invoices", "mode": "full_refresh", "primary_key": "id"}
BILLING = step(CUSTOMERS, INVOICES, name="customers")
BOTH_LIGHT = frozenset({"customers", "invoices"})
YESTERDAYS_CUSTOMERS = [(1, "a@x"), (2, "b@x"), (3, "c@x")]
YESTERDAYS_INVOICES = [(1, "2026-01-01"), (2, "2026-01-02")]
CHANGED_CUSTOMERS = "UPDATE customers SET email = 'changed'"
NEW_INVOICE = "INSERT INTO invoices VALUES (7, '2026-02-07 00:00:00')"


class FixedNow:
    def now(self) -> datetime:
        return datetime(2031, 1, 1, tzinfo=UTC)


@pytest.fixture
def light_shop(shop, monkeypatch) -> Shop:
    """SQLite keeps no size statistics, so the size is filled in to make every table light."""
    measured = dlt_sync.measure_table

    def light(*args: object):
        return replace(measured(*args), rows=3, bytes=300)

    monkeypatch.setattr(dlt_sync, "measure_table", light)
    shop.source_execute(
        "CREATE TABLE invoices (id INTEGER, paid_at TIMESTAMP)",
        "INSERT INTO invoices VALUES (1, '2026-01-01 00:00:00'), (2, '2026-01-02 00:00:00')",
    )
    return shop


@pytest.fixture
def table_sets(monkeypatch) -> list[tuple[str, frozenset[str]]]:
    """The batched tables of every preflight and the staged tables of every load and Swap."""
    seen: list[tuple[str, frozenset[str]]] = []
    for name in ("preflight", "sync", "swap"):
        original = getattr(DltSync, name)

        def recorded(self, *args, original=original, name=name):
            seen.append((name, args[-1]))
            return original(self, *args)

        monkeypatch.setattr(DltSync, name, recorded)
    return seen


def run_light(
    shop: Shop, sync_step: SyncStep, adapter: DltSync | None = None, **options: object
) -> StepReport:
    store = WarehouseSnapshotStore(shop.project, shop.warehouse.kind, environment="dev")
    planned = PlannedStep(
        sync_step,
        shop.source,
        shop.warehouse.connection,
        "shop",
        store,
        FixedNow(),
        **options,  # type: ignore[arg-type]
    )
    return run_step(planned, adapter or shop.adapter())


def passed(report: StepReport) -> StepReport:
    assert report.status is StepStatus.PASSED, report.error
    return report


def invoices(shop: Shop) -> list[tuple[int, str]]:
    found = shop.rows("SELECT id, paid_at FROM raw_shop.invoices ORDER BY id")
    return [(id_, f"{paid_at:%Y-%m-%d}") for id_, paid_at in found]


def test_good_light_tables_are_shown_together_by_one_swap(light_shop, table_sets):
    passed(run_light(light_shop, BILLING))
    assert light_shop.customers() == YESTERDAYS_CUSTOMERS
    light_shop.source_execute(CHANGED_CUSTOMERS, NEW_INVOICE)
    table_sets.clear()

    report = passed(run_light(light_shop, BILLING))

    assert table_sets == [("preflight", frozenset()), ("sync", BOTH_LIGHT), ("swap", BOTH_LIGHT)]
    assert report.rows_loaded == {"customers": 3, "invoices": 3}
    assert light_shop.customers() == [(1, "changed"), (2, "changed"), (3, "changed")]
    assert invoices(light_shop) == [*YESTERDAYS_INVOICES, (7, "2026-02-07")]
    assert_no_staging_left(light_shop)


@pytest.mark.parametrize(
    ("source_change", "table_change", "baseline", "failed"),
    [
        ("INSERT INTO invoices VALUES (8, 'not a date')", {}, None, None),
        (NEW_INVOICE, {}, None, CheckName.PRIMARY_KEY_UNIQUE),
        (
            "DELETE FROM invoices WHERE id = 1",
            {"checks": [{"type": "min_rows", "count": 100}]},
            None,
            "min_rows",
        ),
        ("DELETE FROM invoices WHERE id = 1", {}, [5000] * 5, CheckName.VOLUME_ANOMALY),
    ],
    ids=["failed-load", "built-in-check", "declared-check", "volume-check"],
)
def test_a_failing_second_light_table_keeps_yesterdays_rows_in_both(
    light_shop, table_sets, source_change, table_change, baseline, failed
):
    passed(run_light(light_shop, BILLING))
    light_shop.source_execute(CHANGED_CUSTOMERS, NEW_INVOICE, source_change)
    table_sets.clear()
    changed = step(CUSTOMERS, {**INVOICES, **table_change}, name="customers")

    report = run_light(
        light_shop,
        changed,
        load_baseline=baseline and FakeLoadBaselineReader({"invoices": baseline}),
    )

    assert report.status is (StepStatus.FAILED if failed is None else StepStatus.CHECK_FAILED)
    failures = {(c.table, c.check) for c in report.checks if c.status is CheckStatus.FAIL}
    assert failures == (set() if failed is None else {("invoices", failed)})
    assert table_sets == [("preflight", frozenset()), ("sync", BOTH_LIGHT)]
    assert light_shop.customers() == YESTERDAYS_CUSTOMERS
    assert invoices(light_shop) == YESTERDAYS_INVOICES
    assert_no_staging_left(light_shop)


def test_a_breaking_change_in_the_second_light_table_keeps_yesterdays_rows_in_both(
    light_shop, table_sets
):
    passed(run_light(light_shop, BILLING))
    light_shop.source_execute(CHANGED_CUSTOMERS, "ALTER TABLE invoices DROP COLUMN paid_at")
    table_sets.clear()

    report = run_light(light_shop, BILLING)

    assert "Breaking Change in invoices: paid_at dropped" in (report.error or "")
    assert table_sets == [("preflight", frozenset())]
    assert light_shop.customers() == YESTERDAYS_CUSTOMERS
    assert invoices(light_shop) == YESTERDAYS_INVOICES
    assert_no_staging_left(light_shop)


@pytest.mark.parametrize(
    ("skipped", "status", "left"),
    [
        ([], StepStatus.CHECK_FAILED, YESTERDAYS_CUSTOMERS),
        (["source_not_empty"], StepStatus.PASSED, []),
    ],
    ids=["checked", "check-skipped"],
)
def test_a_light_table_now_empty_is_emptied_only_when_the_check_is_skipped(
    light_shop, skipped, status, left
):
    skip = {"skip_checks": {"checks": skipped, "reason": "may be empty"}} if skipped else {}
    table = {**CUSTOMERS, **skip}
    passed(run_light(light_shop, step(table)))
    light_shop.source_execute("DELETE FROM customers")

    report = run_light(light_shop, step(table))

    assert report.status is status, report.error
    assert light_shop.customers() == left
    assert_no_staging_left(light_shop)


@pytest.mark.parametrize("lost_by", ["first-run", "accept-schema"])
def test_the_swap_creates_the_visible_table_of_a_light_run(light_shop, table_sets, lost_by):
    if lost_by == "accept-schema":
        passed(run_light(light_shop, CUSTOMERS_STEP))
        # What accept-schema does in dev to a table that must be read whole again.
        light_shop.adapter().drop_tables_for_reload(
            CUSTOMERS_STEP, ("customers",), light_shop.warehouse.connection
        )
    assert light_shop.columns("raw_shop", "customers") == []
    table_sets.clear()

    passed(run_light(light_shop, CUSTOMERS_STEP))

    assert table_sets == [("preflight", frozenset()), ("sync", STAGED), ("swap", STAGED)]
    assert light_shop.customers() == YESTERDAYS_CUSTOMERS
    assert_no_staging_left(light_shop)


def test_a_light_run_after_a_warehouse_switch_is_swapped_into_the_new_warehouse(
    light_shop, table_sets
):
    state_dir = local_state_dir(light_shop.project, "dev")
    ensure_warehouse_identity(state_dir, "old")
    passed(run_light(light_shop, CUSTOMERS_STEP))
    light_shop.warehouse.execute("DROP SCHEMA raw_shop CASCADE")
    ensure_warehouse_identity(state_dir, "new", tables_absent=lambda: True)
    adapter = DltSync(
        light_shop.project,
        "shop",
        environment="dev",
        source_kind="sqlite",
        warehouse_kind=light_shop.warehouse.kind,
        warehouse_identity="new",
    )
    facts = adapter.heavy_facts(
        CUSTOMERS_STEP,
        CUSTOMERS_STEP.tables[0],
        light_shop.source,
        light_shop.warehouse.connection,
    )
    table_sets.clear()

    passed(run_light(light_shop, CUSTOMERS_STEP, adapter))

    assert facts.warehouse_switched
    assert table_sets == [("preflight", frozenset()), ("sync", STAGED), ("swap", STAGED)]
    assert light_shop.customers() == YESTERDAYS_CUSTOMERS
    assert_no_staging_left(light_shop)


def test_a_staged_light_table_changed_to_incremental_loads_all_rows_then_only_new_ones(
    light_shop, table_sets
):
    passed(run_light(light_shop, CUSTOMERS_STEP))
    light_shop.source_execute("INSERT INTO customers VALUES (4, 'd@x')")
    incremental = step({**CUSTOMERS, "mode": "incremental", "cursor": "id"})
    table_sets.clear()

    first = passed(run_light(light_shop, incremental))
    light_shop.source_execute(
        "UPDATE customers SET email = 'unseen' WHERE id = 1",
        "INSERT INTO customers VALUES (5, 'e@x')",
    )
    passed(run_light(light_shop, incremental))

    assert first.rows_loaded == {"customers": 4}
    assert [tables for _, tables in table_sets] == [frozenset()] * 4
    assert light_shop.customers() == [*YESTERDAYS_CUSTOMERS, (4, "d@x"), (5, "e@x")]
