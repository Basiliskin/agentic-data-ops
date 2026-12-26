import base64
import hashlib
import hmac
import re
import sqlite3
from pathlib import Path

import dlt
import duckdb
import pytest

from adops.application.pii_plan import PiiPlan
from adops.application.ports import ResolvedConnection, ResolvedDuckDb, WarehouseUnreachable
from adops.application.run_pipeline import SyncFailedError
from adops.domain.branch_environment import SchemaLayout, branch_environment_name
from adops.domain.pii import PiiTreatment
from adops.domain.pipeline import SyncStep
from adops.infrastructure import dlt_sync, staging_load
from adops.infrastructure.dlt_sync import DltSync
from adops.infrastructure.sql_table_load import _resource
from adops.infrastructure.staging_load import (
    REPLACE_STRATEGY,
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
        f"ALTER TABLE {COPY}.orders ADD COLUMN broken VARCHAR",
        "ALTER TABLE raw_shop.orders ADD COLUMN broken BIGINT",
        f"UPDATE {COPY}.orders SET broken = 'not a number'",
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
    assert shop.columns(COPY, "orders") == []
    assert shop.columns(COPY, "customers") == ["id", "email"]
    adapter.swap(both, shop.warehouse.connection, STAGED)
    assert shop.rows("SELECT count(*) FROM raw_shop.customers") == [(3,)]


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
        "the Step's next heavy load drops it",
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
        f"Dropped an unfinished load for {tables}: heavy tables load through a Staging Copy; "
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
@pytest.mark.parametrize("name", ["customers", "CustomerList"])
def test_a_leftover_of_a_staged_table_is_dropped_before_the_load_and_never_comes_back(
    shop, name, normalized
):
    shop.source_execute("CREATE TABLE CustomerList AS SELECT * FROM customers")
    sync_step, staged = step({**CUSTOMERS, "name": name}), frozenset({name})
    loaded = "customers" if name == "customers" else "customer_list"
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


def test_a_light_full_refresh_still_finishes_a_leftover(shop):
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
