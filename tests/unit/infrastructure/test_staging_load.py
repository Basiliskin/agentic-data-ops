import hashlib
import hmac
import sqlite3
from pathlib import Path

import dlt
import duckdb
import pytest

from adops.application.pii_plan import PiiPlan
from adops.application.ports import ResolvedConnection, ResolvedDuckDb, WarehouseUnreachable
from adops.application.run_pipeline import SyncFailedError
from adops.domain.branch_environment import SchemaLayout
from adops.domain.pii import PiiTreatment
from adops.domain.pipeline import SyncStep
from adops.infrastructure.dlt_sync import DltSync
from adops.infrastructure.staging_load import (
    REPLACE_STRATEGY,
    open_staging,
    staging_pipeline_name,
    staging_schema,
)
from adops.infrastructure.warehouse_connections import local_state_dir, warehouse_destination

CUSTOMERS = {"name": "customers", "mode": "full_refresh", "primary_key": "id"}
ORDERS = {"name": "orders", "mode": "full_refresh", "primary_key": "id"}
STAGED = frozenset({"customers"})
SALT = "pepper-for-staging-tests"
SECRET = "s3cr3t-staging-sentinel"
STAGING_PIPELINE = staging_pipeline_name("shop", "customers")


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
    assert not any(name.endswith("heavy_shop") for name in shop.schemas())
    assert not shop.staging_folder().exists()


def test_the_staging_copy_schema_keeps_the_branch_prefix_and_is_never_a_raw_or_staging_name():
    branch = SchemaLayout.for_branch("br_feature_x")

    assert staging_schema(SchemaLayout.default(), "shop") == "heavy_shop"
    assert staging_schema(branch, "shop") == "br_feature_x__heavy_shop"
    assert staging_pipeline_name("shop", "customers") == "adops_shop_customers-heavy"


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
    assert shop.rows("SELECT count(*) FROM heavy_shop.customers") == [(5,)]

    adapter.swap(CUSTOMERS_STEP, shop.warehouse.connection, STAGED)

    assert shop.rows("SELECT count(*) FROM raw_shop.customers") == [(5,)]
    assert_no_staging_left(shop)


def test_the_first_ever_heavy_load_creates_the_visible_table_with_the_rows(shop):
    result = shop.heavy()

    assert result.load_facts["customers"].warehouse_rows_before == 0
    assert shop.customers() == [(1, "a@x"), (2, "b@x"), (3, "c@x")]
    assert shop.columns("raw_shop", "customers") == ["id", "email"]
    assert_no_staging_left(shop)


def test_a_source_table_now_empty_empties_the_visible_table_as_a_light_load_does(shop):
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
        "ALTER TABLE heavy_shop.orders ADD COLUMN broken VARCHAR",
        "ALTER TABLE raw_shop.orders ADD COLUMN broken BIGINT",
        "UPDATE heavy_shop.orders SET broken = 'not a number'",
    )

    with pytest.raises(SyncFailedError) as caught:
        adapter.swap(both, shop.warehouse.connection, staged)

    assert str(caught.value) == "Pipeline shop, Step customers: swap failed"
    assert shop.customers() == yesterday


def test_a_light_table_of_the_same_step_loads_straight_into_the_visible_table(shop):
    both = step(CUSTOMERS, ORDERS, name="customers")
    adapter = shop.adapter()

    result = adapter.sync(both, shop.source, shop.warehouse.connection, STAGED)

    assert result.load_facts["orders"].warehouse_rows_after == 2
    assert shop.rows("SELECT count(*) FROM raw_shop.orders") == [(2,)]
    assert shop.columns("heavy_shop", "orders") == []
    assert shop.columns("heavy_shop", "customers") == ["id", "email"]
    adapter.swap(both, shop.warehouse.connection, STAGED)
    assert shop.rows("SELECT count(*) FROM raw_shop.customers") == [(3,)]


def test_a_staging_copy_left_by_a_killed_run_is_dropped_before_the_next_load(shop):
    shop.adapter().sync(CUSTOMERS_STEP, shop.source, shop.warehouse.connection, STAGED)
    shop.warehouse.execute("ALTER TABLE heavy_shop.customers ADD COLUMN ghost VARCHAR")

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
    killed = open_staging(pipelines_dir, STAGING_PIPELINE, destination, "heavy_shop")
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


def test_clearing_one_steps_copy_keeps_another_steps_copy_in_the_shared_schema(shop):
    orders_step = step(ORDERS, name="orders")
    other = shop.adapter()
    other.sync(orders_step, shop.source, shop.warehouse.connection, frozenset({"orders"}))

    shop.heavy()

    assert shop.rows("SELECT count(*) FROM heavy_shop.orders") == [(2,)]
    assert shop.rows("SELECT DISTINCT schema_name FROM heavy_shop._dlt_loads") == [
        ("adops_shop_orders_heavy",)
    ]
    assert "customers" not in {
        name
        for (name,) in shop.rows(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'heavy_shop'"
        )
    }
    other.swap(orders_step, shop.warehouse.connection, frozenset({"orders"}))
    assert_no_staging_left(shop)


def test_a_branch_loads_into_its_own_prefixed_staging_copy(shop):
    layout = SchemaLayout.for_branch("br_x")
    adapter = shop.adapter(layout=layout)

    adapter.sync(CUSTOMERS_STEP, shop.source, shop.warehouse.connection, STAGED)

    assert "br_x__heavy_shop" in shop.schemas()
    assert "heavy_shop" not in shop.schemas()
    adapter.swap(CUSTOMERS_STEP, shop.warehouse.connection, STAGED)
    assert shop.customers("br_x__raw_shop") == [(1, "a@x"), (2, "b@x"), (3, "c@x")]
    assert not any(name.endswith("heavy_shop") for name in shop.schemas())


def test_a_table_moves_from_heavy_to_light_and_back(shop):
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
    assert shop.rows("SELECT email FROM heavy_shop.customers WHERE id = 1") == [(expected,)]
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
