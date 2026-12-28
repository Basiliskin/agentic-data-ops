import hashlib
import hmac
import logging
import re
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest
import sqlalchemy as sa
from bson import Decimal128, ObjectId
from dlt.common.destination.exceptions import SchemaUpdateTerminalError
from dlt.pipeline.exceptions import PipelineStepFailed
from mongo_fakes import CAPPED, FakeMongo
from pymongo.errors import (
    AutoReconnect,
    ConnectionFailure,
    OperationFailure,
    ServerSelectionTimeoutError,
)
from sql_recorder import recorded_sql

from adops.application.pii_plan import PiiPlan
from adops.application.ports import (
    ResolvedCommunitySource,
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedMongo,
    SourceUnreachable,
    StepStatus,
    Sync,
    WarehouseUnreachable,
)
from adops.application.run_pipeline import (
    CollectionKindRefusedError,
    DocumentShapeError,
    PlannedStep,
    SourceUnreachableError,
    StepError,
    SyncFailedError,
    WarehouseUnreachableError,
    run_step,
)
from adops.domain.branch_environment import SchemaLayout
from adops.domain.checks import CheckName, CheckStatus
from adops.domain.document_shape import ChildLoadFacts
from adops.domain.environment import DuckDbConnection
from adops.domain.heavy_read import HeavyFacts
from adops.domain.pii import PiiTreatment
from adops.domain.pipeline import SyncStep
from adops.domain.redaction import BUILTIN_RULES, Redaction, RedactionRule, RuleTimedOut, resolve
from adops.domain.schema_snapshot import (
    TableShape,
    find_breaking_changes,
    normalize_column_type,
)
from adops.domain.warehouse_identity import warehouse_identity
from adops.infrastructure import dlt_sync, pending_load, warehouse_connections
from adops.infrastructure.adops_store import WarehouseSnapshotStore
from adops.infrastructure.dlt_state_folder import ensure_warehouse_identity
from adops.infrastructure.dlt_sync import (
    CursorRewind,
    DltSync,
)
from adops.infrastructure.mongo_feed import MongoFeed
from adops.infrastructure.pending_load import SCHEMA_RACE_ATTEMPTS, _run, should_replay
from adops.infrastructure.sql_table_load import _resource
from adops.infrastructure.warehouse_connections import (
    UnknownConnectionKindError,
    _silence_dlt_logger,
    duckdb_file,
    source_engine,
    warehouse_destination,
)

SENTINEL_PASSWORD = "s3cr3t-dlt-sentinel"
SENTINEL_CURSOR = 918273645


def file_connection(path: Path) -> ResolvedConnection:
    return ResolvedConnection(host="", port=0, database=str(path), user="", password="")


def unreachable_postgres(password: str = SENTINEL_PASSWORD) -> ResolvedConnection:
    return ResolvedConnection(
        host="127.0.0.1", port=1, database="shop", user="shop", password=password
    )


def step(*tables: dict[str, object], name: str = "orders") -> SyncStep:
    return SyncStep.model_validate({"name": name, "source": "shop", "tables": list(tables)})


FULL_REFRESH_CUSTOMERS = {"name": "customers", "mode": "full_refresh", "primary_key": "id"}
INCREMENTAL_ORDERS = {
    "name": "orders",
    "mode": "incremental",
    "primary_key": "id",
    "cursor": "updated_at",
}


class Shop:
    """A SQLite Source and a DuckDB Warehouse in a temporary Project directory."""

    def __init__(self, project: Path) -> None:
        self.project = project
        self.source_path = project / "shop.db"
        self.warehouse_path = project / "warehouse.duckdb"
        self.source = file_connection(self.source_path)
        self.warehouse = ResolvedDuckDb(str(self.warehouse_path))
        self.execute(
            "CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT)",
            "INSERT INTO customers VALUES (1, 'a@x'), (2, 'b@x'), (3, 'c@x')",
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, updated_at INTEGER, amount INTEGER)",
            "INSERT INTO orders VALUES (1, 1, 10), (2, 2, 20), (3, 3, 30)",
            "CREATE TABLE empty_orders (id INTEGER PRIMARY KEY, updated_at INTEGER)",
            "CREATE TABLE no_cursor (id INTEGER PRIMARY KEY)",
            "CREATE TABLE internal_notes (id INTEGER PRIMARY KEY, note TEXT)",
            "INSERT INTO internal_notes VALUES (1, 'not for the Warehouse')",
        )

    def execute(self, *statements: str) -> None:
        with sqlite3.connect(self.source_path) as connection:
            for statement in statements:
                connection.execute(statement)

    def source_rows(self, sql: str) -> list[tuple]:
        with sqlite3.connect(self.source_path) as connection:
            return connection.execute(sql).fetchall()

    def warehouse_rows(self, sql: str) -> list[tuple]:
        with duckdb.connect(str(self.warehouse_path)) as connection:
            return connection.execute(sql).fetchall()

    def warehouse_execute(self, *statements: str) -> None:
        with duckdb.connect(str(self.warehouse_path)) as connection:
            for statement in statements:
                connection.execute(statement)

    def adapter(
        self, environment: str = "dev", pii: PiiPlan | None = None, **layout: SchemaLayout
    ) -> DltSync:
        return DltSync(
            self.project,
            "shop",
            environment=environment,
            source_kind="sqlite",
            warehouse_kind="duckdb",
            pii=pii,
            **layout,
        )

    def sync(self, sync_step: SyncStep):
        return self.adapter().sync(sync_step, self.source, self.warehouse)


@pytest.fixture
def shop(tmp_path: Path) -> Shop:
    return Shop(tmp_path)


def test_adapter_implements_the_sync_port(shop):
    assert isinstance(shop.adapter(), Sync)


def test_full_refresh_replaces_the_table_including_deletions_and_updates(shop):
    customers = step(FULL_REFRESH_CUSTOMERS, name="customers")
    shop.sync(customers)
    shop.execute(
        "DELETE FROM customers WHERE id = 1", "UPDATE customers SET email = 'new@x' WHERE id = 2"
    )

    result = shop.sync(customers)

    assert sorted(shop.warehouse_rows("SELECT id, email FROM raw_shop.customers")) == sorted(
        shop.source_rows("SELECT id, email FROM customers")
    )
    assert result.rows_loaded == {"customers": 2}
    assert result.load_facts["customers"].source_rows == 2
    assert result.load_facts["customers"].warehouse_rows_before == 3
    assert result.load_facts["customers"].warehouse_rows_after == 2


@pytest.mark.parametrize("call", ["swap", "discard"])
def test_swap_and_discard_leave_the_warehouse_as_it_was(shop, call):
    customers = step(FULL_REFRESH_CUSTOMERS, name="customers")
    shop.sync(customers)
    schemas = "SELECT schema_name FROM information_schema.schemata ORDER BY 1"
    before = (shop.warehouse_rows("SELECT * FROM raw_shop.customers"), shop.warehouse_rows(schemas))

    getattr(shop.adapter(), call)(customers, shop.warehouse, frozenset({"customers"}))

    after = (shop.warehouse_rows("SELECT * FROM raw_shop.customers"), shop.warehouse_rows(schemas))
    assert after == before


def test_full_refresh_source_row_count_is_measured_on_the_source(shop):
    result = shop.sync(step(FULL_REFRESH_CUSTOMERS, name="customers"))

    [(count,)] = shop.source_rows("SELECT count(*) FROM customers")
    assert result.load_facts["customers"].source_rows == count == 3
    assert result.load_facts["customers"].cursor_max_after is None


def test_only_allowlisted_tables_land_in_the_raw_source_dataset(shop):
    shop.sync(step(FULL_REFRESH_CUSTOMERS, name="customers"))

    tables = shop.warehouse_rows(
        "SELECT table_schema, table_name FROM information_schema.tables "
        "WHERE table_name NOT LIKE '\\_dlt%' ESCAPE '\\'"
    )
    assert tables == [("raw_shop", "customers")]


def test_second_incremental_sync_loads_only_advanced_rows_with_a_fresh_adapter(shop):
    orders = step(INCREMENTAL_ORDERS)
    first = shop.sync(orders)
    shop.execute(
        "INSERT INTO orders VALUES (4, 4, 40)",
        "UPDATE orders SET updated_at = 5, amount = 99 WHERE id = 2",
    )

    second = shop.adapter().sync(orders, shop.source, shop.warehouse)

    assert first.rows_loaded == {"orders": 3}
    assert second.rows_loaded == {"orders": 2}
    assert shop.warehouse_rows("SELECT count(*) FROM raw_shop.orders") == [(4,)]
    assert (
        shop.warehouse_rows("SELECT id FROM raw_shop.orders GROUP BY id HAVING count(*) > 1") == []
    )
    assert shop.warehouse_rows("SELECT amount FROM raw_shop.orders WHERE id = 2") == [(99,)]
    assert (shop.project / ".adops" / "dlt" / "dev" / "adops_shop_orders").is_dir()


def loaded_packages(shop: Shop, pipeline_name: str) -> list[Path]:
    folder = shop.project / ".adops" / "dlt" / "dev" / pipeline_name / "load" / "loaded"
    return sorted(folder.iterdir())


def test_a_finished_load_keeps_no_load_package_on_disk(shop):
    orders = step(INCREMENTAL_ORDERS)
    shop.sync(orders)
    shop.execute("INSERT INTO orders VALUES (4, 4, 40)")

    shop.sync(orders)

    assert loaded_packages(shop, "adops_shop_orders") == []
    assert shop.warehouse_rows("SELECT count(*) FROM raw_shop.orders") == [(4,)]


def test_a_finished_load_also_removes_packages_kept_by_an_older_version(shop):
    orders = step(INCREMENTAL_ORDERS)
    shop.sync(orders)
    kept = shop.project / ".adops" / "dlt" / "dev" / "adops_shop_orders" / "load" / "loaded"
    (kept / "1700000000.0").mkdir()

    shop.sync(orders)

    assert loaded_packages(shop, "adops_shop_orders") == []


def leave_an_unfinished_load(
    shop: Shop, sync_step: SyncStep, adapter: DltSync | None = None, warehouse=None
) -> None:
    """What a run killed after extracting, before its load finished, leaves behind."""
    adapter = adapter or shop.adapter()
    pipeline = adapter._warehouse_pipeline(sync_step, warehouse or shop.warehouse)
    engine = source_engine("sqlite", shop.source)
    try:
        pipeline.extract(_resource(engine, sync_step.tables[0]))
        pipeline.normalize()
    finally:
        engine.dispose()
    assert pipeline.has_pending_data


DROPPED_ORDERS = (
    "Dropped an unfinished load for orders: its tables are not in this Warehouse; "
    "the rows will be read again",
)


def test_an_incremental_sync_after_a_killed_run_loads_its_rows_and_the_new_ones(shop):
    orders = step(INCREMENTAL_ORDERS)
    shop.sync(orders)
    shop.execute("INSERT INTO orders VALUES (4, 4, 40)")
    leave_an_unfinished_load(shop, orders)
    shop.execute("INSERT INTO orders VALUES (5, 5, 50)")

    result = shop.sync(orders)

    assert result.rows_loaded == {"orders": 1}
    assert result.notes == ()
    assert shop.warehouse_rows("SELECT id FROM raw_shop.orders ORDER BY id") == [
        (1,),
        (2,),
        (3,),
        (4,),
        (5,),
    ]
    assert result.load_facts["orders"].warehouse_rows_before == 4
    assert result.load_facts["orders"].cursor_max_after == 5


def test_a_load_pending_across_a_release_switch_is_replayed_when_its_tables_exist(shop):
    orders = step(INCREMENTAL_ORDERS)
    shop.sync(orders)
    shop.execute("INSERT INTO orders VALUES (4, 4, 40)")
    leave_an_unfinished_load(shop, orders)
    release = shop.project / "releases" / "next"
    release.mkdir(parents=True)
    (release / ".adops").symlink_to(shop.project / ".adops")
    shop.execute("INSERT INTO orders VALUES (5, 5, 50)")
    adapter = DltSync(
        release, "shop", environment="dev", source_kind="sqlite", warehouse_kind="duckdb"
    )

    result = adapter.sync(orders, shop.source, shop.warehouse)

    assert result.notes == ()
    assert shop.warehouse_rows("SELECT count(*) FROM raw_shop.orders") == [(5,)]
    assert shop.warehouse_rows(
        "SELECT count(*) FROM (SELECT id FROM raw_shop.orders GROUP BY id HAVING count(*) > 1)"
    ) == [(0,)]


def test_a_load_pending_for_tables_a_new_warehouse_lacks_is_dropped_and_its_rows_read_again(
    shop,
):
    shop_step = step(FULL_REFRESH_CUSTOMERS, INCREMENTAL_ORDERS, name="shop")
    leave_an_unfinished_load(shop, step(INCREMENTAL_ORDERS, name="shop"))
    shop.execute("INSERT INTO orders VALUES (4, 4, 40)")
    shop.warehouse_path = shop.project / "new.duckdb"
    shop.warehouse = ResolvedDuckDb(str(shop.warehouse_path))

    result = shop.sync(shop_step)
    again = shop.sync(shop_step)

    assert result.notes == DROPPED_ORDERS
    assert result.rows_loaded == {"customers": 3, "orders": 4}
    assert again.notes == ()
    assert shop.warehouse_rows("SELECT count(*) FROM raw_shop.customers") == [(3,)]
    assert shop.warehouse_rows("SELECT id FROM raw_shop.orders ORDER BY id") == [
        (1,),
        (2,),
        (3,),
        (4,),
    ]


def test_a_load_pending_whose_only_missing_tables_are_dlt_tables_is_replayed(shop):
    orders = step(INCREMENTAL_ORDERS)
    leave_an_unfinished_load(shop, orders)
    shop.warehouse_execute(
        "CREATE SCHEMA raw_shop",
        "CREATE TABLE raw_shop.orders (id BIGINT, updated_at BIGINT, amount BIGINT, "
        "_dlt_load_id VARCHAR NOT NULL, _dlt_id VARCHAR NOT NULL)",
    )
    shop.execute("INSERT INTO orders VALUES (4, 4, 40)")

    result = shop.sync(orders)

    assert result.notes == ()
    assert result.rows_loaded == {"orders": 1}
    assert shop.warehouse_rows("SELECT id FROM raw_shop.orders ORDER BY id") == [
        (1,),
        (2,),
        (3,),
        (4,),
    ]


def test_an_unreachable_warehouse_during_the_pending_load_check_is_reported_as_such(shop):
    orders = step(INCREMENTAL_ORDERS)
    leave_an_unfinished_load(shop, orders)
    shop.warehouse = ResolvedDuckDb(str(shop.project / "missing" / "warehouse.duckdb"))

    with pytest.raises(WarehouseUnreachable):
        shop.sync(orders)


@pytest.mark.parametrize(
    ("package_tables", "existing", "expected"),
    [
        ({"orders", "_dlt_pipeline_state"}, {"orders", "_dlt_pipeline_state"}, True),
        ({"orders", "customers"}, {"orders"}, False),
        ({"orders", "_dlt_pipeline_state", "_dlt_loads"}, {"orders"}, True),
        (set(), set(), True),
    ],
)
def test_a_pending_load_is_replayed_only_when_every_data_table_exists(
    package_tables, existing, expected
):
    assert should_replay(package_tables, existing) is expected


def duckdb_identity(path: str) -> str:
    return warehouse_identity(DuckDbConnection(type="duckdb", path=path))


def test_a_load_left_by_a_killed_run_does_not_break_the_first_sync_into_a_new_warehouse(shop):
    shop_step = step(FULL_REFRESH_CUSTOMERS, INCREMENTAL_ORDERS, name="shop")
    state_dir = shop.project / ".adops" / "dlt" / "dev"
    ensure_warehouse_identity(state_dir, duckdb_identity("warehouse.duckdb"))
    shop.sync(shop_step)
    shop.execute("INSERT INTO orders VALUES (4, 4, 40)")
    leave_an_unfinished_load(shop, step(INCREMENTAL_ORDERS, name="shop"))
    shop.execute("INSERT INTO orders VALUES (5, 5, 50)")
    shop.warehouse_path = shop.project / "new.duckdb"
    shop.warehouse = ResolvedDuckDb(str(shop.warehouse_path))

    moved = ensure_warehouse_identity(state_dir, duckdb_identity("new.duckdb"))
    result = shop.sync(shop_step)

    assert moved is not None
    assert result.rows_loaded == {"customers": 3, "orders": 5}
    assert shop.warehouse_rows("SELECT count(*) FROM raw_shop.customers") == [(3,)]
    assert shop.warehouse_rows("SELECT count(*) FROM raw_shop.orders") == [(5,)]


def test_a_full_refresh_after_a_killed_run_ends_equal_to_the_source(shop):
    customers = step(FULL_REFRESH_CUSTOMERS, name="customers")
    leave_an_unfinished_load(shop, customers)
    shop.execute("DELETE FROM customers WHERE id = 1")

    result = shop.sync(customers)

    assert result.rows_loaded == {"customers": 2}
    assert sorted(shop.warehouse_rows("SELECT id, email FROM raw_shop.customers")) == sorted(
        shop.source_rows("SELECT id, email FROM customers")
    )


def test_incremental_facts_carry_before_and_after_counts_and_cursor(shop):
    orders = step(INCREMENTAL_ORDERS)
    first = shop.sync(orders).load_facts["orders"]
    shop.execute("INSERT INTO orders VALUES (4, 4, 40)")

    second = shop.sync(orders).load_facts["orders"]

    assert (first.warehouse_rows_before, first.warehouse_rows_after) == (0, 3)
    assert (first.cursor_max_before, first.cursor_max_after) == (None, 3)
    assert second.warehouse_rows_before == first.warehouse_rows_after
    assert second.cursor_max_before == first.cursor_max_after
    assert (second.warehouse_rows_after, second.cursor_max_after) == (4, 4)
    assert second.source_rows is None


def test_empty_source_table_reports_zero_rows_and_no_cursor(shop):
    empty = step({**INCREMENTAL_ORDERS, "name": "empty_orders"})

    preflight = shop.adapter().preflight(empty, shop.source, shop.warehouse)
    assert preflight["empty_orders"].has_rows is False
    result = shop.sync(empty)

    facts = result.load_facts["empty_orders"]
    assert result.rows_loaded == {"empty_orders": 0}
    assert (facts.warehouse_rows_before, facts.cursor_max_before) == (0, None)
    assert (facts.warehouse_rows_after, facts.cursor_max_after) == (0, None)


def test_clean_load_reports_no_duplicate_or_null_keys(shop):
    facts = shop.sync(step(INCREMENTAL_ORDERS)).load_facts["orders"]

    assert (facts.duplicate_keys, facts.null_keys) == (0, 0)


def test_duplicated_key_in_the_warehouse_is_counted(shop):
    orders = step(INCREMENTAL_ORDERS)
    shop.sync(orders)
    shop.warehouse_execute("INSERT INTO raw_shop.orders SELECT * FROM raw_shop.orders WHERE id = 1")

    facts = shop.sync(orders).load_facts["orders"]

    assert (facts.duplicate_keys, facts.null_keys) == (1, 0)


def test_null_key_in_the_warehouse_is_counted_and_not_as_a_duplicate(shop):
    orders = step(INCREMENTAL_ORDERS)
    shop.sync(orders)
    shop.warehouse_execute(
        "ALTER TABLE raw_shop.orders ALTER COLUMN id DROP NOT NULL",
        "INSERT INTO raw_shop.orders SELECT * REPLACE (NULL AS id) FROM raw_shop.orders "
        "WHERE id = 1",
    )

    facts = shop.sync(orders).load_facts["orders"]

    assert (facts.duplicate_keys, facts.null_keys) == (0, 1)


ROW_VALUE = "row-value-sentinel"


def events_table(*checks: dict[str, object]) -> dict[str, object]:
    return {
        "name": "events",
        "mode": "incremental",
        "primary_key": "id",
        "cursor": "id",
        "checks": list(checks),
    }


def with_events(shop: Shop) -> Shop:
    shop.execute(
        "CREATE TABLE events (id INTEGER PRIMARY KEY, status TEXT, priority INTEGER, "
        "happened_at TIMESTAMP, day DATE, note TEXT)",
        "INSERT INTO events VALUES "
        "(1, 'open', 1, '2026-01-01 00:00:00', '2026-01-01', 'a'), "
        "(2, NULL, 2, '2026-01-03 06:00:00', '2026-01-05', NULL), "
        "(3, 'lost', 3, NULL, NULL, 'b'), "
        f"(4, 'it''s', NULL, '2026-01-02 00:00:00', '2026-01-02', '{ROW_VALUE}')",
    )
    return shop


def test_declared_check_facts_are_measured_in_the_warehouse(shop):
    events = events_table(
        {"type": "not_null", "column": "status"},
        {"type": "not_null", "column": "note"},
        {"type": "not_null", "column": "id"},
        {"type": "accepted_values", "column": "status", "values": ["open", "it's"]},
        {"type": "accepted_values", "column": "priority", "values": [1, 2]},
        {"type": "freshness", "column": "happened_at", "max_age_hours": 24},
        {"type": "freshness", "column": "day", "max_age_hours": 24},
        {"type": "min_rows", "count": 1},
    )

    facts = with_events(shop).sync(step(events)).load_facts["events"]

    assert facts.null_counts == {"status": 1, "note": 1, "id": 0}
    assert facts.unexpected_value_counts == {"status": 1, "priority": 1}
    assert facts.newest_values == {
        "happened_at": datetime(2026, 1, 3, 6),
        "day": datetime(2026, 1, 5),
    }


def test_accepted_values_does_not_count_null_as_outside_the_list(shop):
    events = events_table({"type": "accepted_values", "column": "status", "values": ["open"]})

    facts = with_events(shop).sync(step(events)).load_facts["events"]

    # 'lost' and "it's" are outside the list; the NULL status is left to not_null.
    assert facts.unexpected_value_counts == {"status": 2}


def test_freshness_of_a_timestamptz_column_is_time_zone_aware(shop):
    events = step(events_table({"type": "freshness", "column": "happened_at", "max_age_hours": 1}))
    with_events(shop).sync(events)
    shop.warehouse_execute(
        "SET TimeZone = 'UTC'",
        "ALTER TABLE raw_shop.events ALTER happened_at TYPE TIMESTAMPTZ",
    )

    newest = shop.sync(events).load_facts["events"].newest_values["happened_at"]

    assert newest.tzinfo is not None
    assert newest == datetime(2026, 1, 3, 6, tzinfo=UTC)


def test_a_table_without_declared_checks_leaves_the_declared_facts_empty(shop):
    facts = with_events(shop).sync(step(events_table())).load_facts["events"]

    assert (facts.null_counts, facts.unexpected_value_counts, facts.newest_values) == ({}, {}, {})


def test_a_table_never_loaded_reports_no_nulls_and_no_newest_value(shop):
    empty = {
        **INCREMENTAL_ORDERS,
        "name": "empty_orders",
        "checks": [
            {"type": "not_null", "column": "updated_at"},
            {"type": "accepted_values", "column": "updated_at", "values": [1]},
            {"type": "freshness", "column": "updated_at", "max_age_hours": 1},
        ],
    }

    preflight = shop.adapter().preflight(step(empty), shop.source, shop.warehouse)
    assert preflight["empty_orders"].has_rows is False
    facts = shop.sync(step(empty)).load_facts["empty_orders"]

    assert facts.null_counts == {"updated_at": 0}
    assert facts.unexpected_value_counts == {"updated_at": 0}
    assert facts.newest_values == {"updated_at": None}


def test_freshness_of_a_text_column_fails_without_showing_a_value(shop):
    events = events_table({"type": "freshness", "column": "note", "max_age_hours": 1})

    with pytest.raises(SyncFailedError) as raised:
        with_events(shop).sync(step(events))

    assert str(raised.value) == (
        "Pipeline shop, Step orders, table events: "
        "freshness column note holds str values, not timestamps"
    )
    assert ROW_VALUE not in str(raised.value)


def test_preflight_reports_missing_tables_and_columns_without_loading(shop):
    allowlist = step(
        INCREMENTAL_ORDERS,
        {**INCREMENTAL_ORDERS, "name": "no_cursor"},
        {**INCREMENTAL_ORDERS, "name": "refunds"},
    )

    facts = shop.adapter().preflight(allowlist, shop.source, shop.warehouse)

    assert facts["orders"].table_exists
    assert facts["orders"].columns == {"id", "updated_at", "amount"}
    assert facts["no_cursor"].table_exists
    assert "updated_at" not in facts["no_cursor"].columns
    assert not facts["refunds"].table_exists
    assert facts["refunds"].columns == frozenset()
    assert not shop.warehouse_path.exists()
    assert not (shop.project / ".adops").exists()


def test_preflight_asks_for_one_row_in_every_mode_and_never_counts_the_table(shop):
    allowlist = step(
        INCREMENTAL_ORDERS,
        FULL_REFRESH_CUSTOMERS,
        {**INCREMENTAL_ORDERS, "name": "empty_orders"},
        {**FULL_REFRESH_CUSTOMERS, "name": "refunds"},
    )

    with recorded_sql(sa.Engine) as sent:
        facts = shop.adapter().preflight(allowlist, shop.source, shop.warehouse)

    assert {table: f.has_rows for table, f in facts.items()} == {
        "orders": True,
        "customers": True,
        "empty_orders": False,
        "refunds": None,
    }
    assert not [sql for sql in sent if "count(" in sql.lower()]
    reads = [" ".join(sql.split()) for sql in sent if re.search(r"FROM (?!\S*sqlite_)\w", sql)]
    assert reads == [
        f"SELECT 1 FROM {table} LIMIT ? OFFSET ?"
        for table in ("orders", "customers", "empty_orders")
    ]


class NoSnapshots:
    def load(self, *args: object) -> None:
        return None

    def save(self, *args: object, **kwargs: object) -> None:
        pass


class FixedNow:
    def now(self) -> datetime:
        return datetime(2031, 1, 1, tzinfo=UTC)


def run_through_step(shop: Shop, sync_step: SyncStep):
    planned = PlannedStep(sync_step, shop.source, shop.warehouse, "shop", NoSnapshots(), FixedNow())
    return run_step(planned, shop.adapter())


EMPTY_ORDERS_BY_MODE = [
    {**INCREMENTAL_ORDERS, "name": "empty_orders"},
    {**FULL_REFRESH_CUSTOMERS, "name": "empty_orders"},
]


@pytest.mark.parametrize("table", EMPTY_ORDERS_BY_MODE, ids=["incremental", "full_refresh"])
def test_an_empty_source_table_halts_its_step_in_every_mode(shop, table):
    report = run_through_step(shop, step(table))

    assert report.status is StepStatus.CHECK_FAILED
    assert report.error == "Pipeline shop, Step orders, table empty_orders: Source table is empty"
    assert not shop.warehouse_path.exists()


@pytest.mark.parametrize("table", EMPTY_ORDERS_BY_MODE, ids=["incremental", "full_refresh"])
def test_a_skipped_source_not_empty_loads_an_empty_table(shop, table):
    skip = {"checks": ["source_not_empty"], "reason": "filled only at month end"}

    report = run_through_step(shop, step({**table, "skip_checks": skip}))

    assert report.status is StepStatus.PASSED
    assert report.rows_loaded == {"empty_orders": 0}
    (skipped,) = [c for c in report.checks if c.check == CheckName.SOURCE_NOT_EMPTY]
    assert skipped.status is CheckStatus.SKIPPED


@pytest.mark.parametrize(
    "table", [INCREMENTAL_ORDERS, FULL_REFRESH_CUSTOMERS], ids=["incremental", "full_refresh"]
)
def test_a_non_empty_source_table_passes_source_not_empty_in_every_mode(shop, table):
    report = run_through_step(shop, step(table))

    assert report.status is StepStatus.PASSED
    (check,) = [c for c in report.checks if c.check == CheckName.SOURCE_NOT_EMPTY]
    assert check.status is CheckStatus.PASS


def test_preflight_reports_normalized_column_types_compiled_by_the_dialect(shop):
    shop.execute(
        "CREATE TABLE typed (id INTEGER PRIMARY KEY, name VARCHAR(40), price NUMERIC(10,2), "
        "seen_at TIMESTAMP, _dlt_id TEXT)"
    )

    facts = shop.adapter().preflight(
        step({**FULL_REFRESH_CUSTOMERS, "name": "typed"}), shop.source, shop.warehouse
    )

    types = facts["typed"].column_types
    assert types == {
        "id": "integer",
        "name": "varchar(40)",
        "price": "numeric(10, 2)",
        "seen_at": "timestamp",
    }
    assert all(normalize_column_type(kind) == kind for kind in types.values())
    assert set(types) == facts["typed"].columns
    assert "_dlt_id" not in facts["typed"].columns


def test_postgres_timestamptz_keeps_its_time_zone_when_compiled():
    engine = source_engine("postgres", unreachable_postgres())
    compiled = sa.TIMESTAMP(timezone=True).compile(dialect=engine.dialect)

    assert normalize_column_type(compiled) == "timestamptz"


def test_preflight_twice_on_an_unchanged_source_gives_equal_shapes(shop):
    allowlist = step(FULL_REFRESH_CUSTOMERS, INCREMENTAL_ORDERS)

    first = shop.adapter().preflight(allowlist, shop.source, shop.warehouse)
    second = shop.adapter().preflight(allowlist, shop.source, shop.warehouse)

    for table in ("customers", "orders"):
        assert first[table].column_types
        assert TableShape(first[table].column_types) == TableShape(second[table].column_types)
    assert (
        find_breaking_changes(
            TableShape(first["orders"].column_types), TableShape(second["orders"].column_types)
        )
        == ()
    )


def test_sync_of_a_missing_table_fails_with_a_fixed_message(shop):
    with pytest.raises(SyncFailedError) as raised:
        shop.sync(step({**FULL_REFRESH_CUSTOMERS, "name": "refunds"}, name="money"))

    assert str(raised.value) == "Pipeline shop, Step money, table refunds: load failed"
    assert_no_secret(raised.value)


DRIVER_TEXT = (
    "127.0.0.1:1",
    "port 1",
    "OperationalError",
    "psycopg",
    "Failing row contains",
    "Traceback",
)


def assert_no_secret(error: Exception) -> None:
    assert error.__cause__ is None
    assert error.__context__ is None
    for text in (str(error), repr(error)):
        assert SENTINEL_PASSWORD not in text
        assert "postgresql://" not in text
        for driver_text in DRIVER_TEXT:
            assert driver_text not in text


def assert_project_holds_no_secret(project: Path) -> None:
    files = [path for path in project.rglob("*") if path.is_file()]
    assert not [path for path in files if path.name in {"secrets.toml", "config.toml"}]
    assert not [path for path in files if SENTINEL_PASSWORD.encode() in path.read_bytes()]


MONGO_SENTINEL = "S3NTINEL-dlt-mongo"
FIELD_SENTINEL = "field-value-sentinel-7731"
MONGO_SOURCE = ResolvedMongo(f"mongodb://adops:{MONGO_SENTINEL}@mongo.example/shop", "shop")
FULL_REFRESH_DOCUMENTS = {"name": "orders", "mode": "full_refresh", "primary_key": "_id"}
FIRST_ID = ObjectId("65f0c0ffee0000000000000a")
SECOND_ID = ObjectId("65f0c0ffee0000000000000b")
ORDERED_AT = datetime(2026, 3, 1, 12, 30, tzinfo=UTC)


def first_order(**fields: object) -> dict[str, object]:
    return {
        "_id": FIRST_ID,
        "total": Decimal128("12.50"),
        "ordered_at": ORDERED_AT,
        "qty": 3,
        "ratio": 0.25,
        "items": [{"sku": "a", "n": 1}, {"sku": "b", "n": 2}],
        **fields,
    }


def second_order(**fields: object) -> dict[str, object]:
    return {"_id": SECOND_ID, "total": Decimal128("1"), "qty": 1, "items": [{"sku": "c"}], **fields}


@dataclass
class MongoShop:
    """A fake MongoDB Source and a real DuckDB or Postgres Warehouse."""

    project: Path
    kind: str
    warehouse: ResolvedDuckDb | ResolvedConnection
    rows: Callable[[str], list[tuple]]
    mongo: FakeMongo

    def adapter(self, pii: PiiPlan | None = None) -> DltSync:
        return DltSync(
            self.project,
            "shop",
            environment="dev",
            warehouse_kind=self.kind,
            documents=MongoFeed(self.mongo.factory),
            pii=pii,
        )

    def run(self, sync_step: SyncStep, adapter: DltSync | None = None, pii: PiiPlan | None = None):
        adapter = adapter or self.adapter(pii)
        facts = adapter.preflight(sync_step, MONGO_SOURCE, self.warehouse)
        return facts, adapter.sync(sync_step, MONGO_SOURCE, self.warehouse)

    def column_types(self, table: str) -> dict[str, str]:
        found = self.rows(
            "SELECT column_name, data_type FROM information_schema.columns "
            f"WHERE table_schema = 'raw_shop' AND table_name = '{table}'"
        )
        return {
            name: normalize_column_type(kind) for name, kind in found if not name.startswith("_dlt")
        }


def duckdb_rows(path: Path) -> Callable[[str], list[tuple]]:
    def rows(sql: str) -> list[tuple]:
        with duckdb.connect(str(path)) as connection:
            return connection.execute(sql).fetchall()

    return rows


@pytest.fixture
def duckdb_mongo_shop(tmp_path: Path) -> MongoShop:
    path = tmp_path / "warehouse.duckdb"
    return MongoShop(tmp_path, "duckdb", ResolvedDuckDb(str(path)), duckdb_rows(path), FakeMongo())


@pytest.fixture(params=["duckdb", "postgres"])
def mongo_shop(request, tmp_path: Path) -> MongoShop:
    if request.param == "duckdb":
        return request.getfixturevalue("duckdb_mongo_shop")
    postgres = request.getfixturevalue("postgres_warehouse")
    return MongoShop(tmp_path, "postgres", postgres.connection, postgres.rows, FakeMongo())


WAREHOUSE_TYPES = {
    "duckdb": {"text": "varchar", "numeric": "numeric(38, 9)", "timestamp": "timestamptz"},
    "postgres": {"text": "varchar", "numeric": "numeric", "timestamp": "timestamptz"},
}


def test_a_full_refresh_loads_the_main_table_and_its_child_table(mongo_shop):
    mongo_shop.mongo.add("orders", [first_order(), second_order()])

    facts, result = mongo_shop.run(step(FULL_REFRESH_DOCUMENTS))

    types = WAREHOUSE_TYPES[mongo_shop.kind]
    double = "double" if mongo_shop.kind == "duckdb" else "double precision"
    assert facts["orders"].document.child_tables == ("orders__items",)
    assert mongo_shop.column_types("orders") == {
        "_id": types["text"],
        "total": types["numeric"],
        "ordered_at": types["timestamp"],
        "qty": "bigint",
        "ratio": double,
    }
    assert mongo_shop.column_types("orders__items") == {
        "_adops_parent_id": types["text"],
        "_adops_position_1": "bigint",
        "sku": types["text"],
        "n": "bigint",
    }
    assert mongo_shop.rows(
        "SELECT _adops_parent_id, _adops_position_1, sku FROM raw_shop.orders__items ORDER BY 1, 2"
    ) == [(str(FIRST_ID), 0, "a"), (str(FIRST_ID), 1, "b"), (str(SECOND_ID), 0, "c")]
    assert mongo_shop.rows("SELECT total, ordered_at FROM raw_shop.orders ORDER BY _id") == [
        (Decimal("12.5"), ORDERED_AT),
        (Decimal("1"), None),
    ]
    assert result.rows_loaded == {"orders": 2}
    assert result.load_facts["orders"].source_rows == 2
    assert result.load_facts["orders"].warehouse_rows_after == 2
    assert result.child_load_facts == {"orders__items": ChildLoadFacts(3, 0, 0)}


def test_a_second_full_refresh_replaces_the_child_rows(mongo_shop):
    mongo_shop.mongo.add("orders", [first_order(), second_order()])
    mongo_shop.run(step(FULL_REFRESH_DOCUMENTS))
    mongo_shop.mongo.add(
        "orders", [first_order(items=[{"sku": "b", "n": 2}]), second_order(items=[])]
    )

    _, result = mongo_shop.run(step(FULL_REFRESH_DOCUMENTS))

    assert mongo_shop.rows("SELECT _adops_parent_id, sku FROM raw_shop.orders__items") == [
        (str(FIRST_ID), "b")
    ]
    assert result.child_load_facts == {"orders__items": ChildLoadFacts(1, 0, 0)}


def test_a_child_table_with_no_items_left_is_emptied(duckdb_mongo_shop):
    duckdb_mongo_shop.mongo.add("orders", [first_order()])
    duckdb_mongo_shop.run(step(FULL_REFRESH_DOCUMENTS))
    duckdb_mongo_shop.mongo.add("orders", [first_order(items=[])])

    _, result = duckdb_mongo_shop.run(step(FULL_REFRESH_DOCUMENTS))

    assert duckdb_mongo_shop.rows("SELECT count(*) FROM raw_shop.orders__items") == [(0,)]
    assert result.child_load_facts == {}


def test_the_collection_is_read_once_and_the_load_writes_what_preflight_measured(
    duckdb_mongo_shop,
):
    orders = duckdb_mongo_shop.mongo.add("orders", [first_order()])
    adapter = duckdb_mongo_shop.adapter()
    adapter.preflight(step(FULL_REFRESH_DOCUMENTS), MONGO_SOURCE, duckdb_mongo_shop.warehouse)
    orders.documents.append(second_order(total="not a number"))

    result = adapter.sync(step(FULL_REFRESH_DOCUMENTS), MONGO_SOURCE, duckdb_mongo_shop.warehouse)

    assert orders.find_calls == 1
    assert result.rows_loaded == {"orders": 1}
    assert duckdb_mongo_shop.rows("SELECT _id FROM raw_shop.orders") == [(str(FIRST_ID),)]


def test_a_sync_without_its_preflight_fails_without_reading(duckdb_mongo_shop):
    orders = duckdb_mongo_shop.mongo.add("orders", [first_order()])

    with pytest.raises(SyncFailedError) as raised:
        duckdb_mongo_shop.adapter().sync(
            step(FULL_REFRESH_DOCUMENTS), MONGO_SOURCE, duckdb_mongo_shop.warehouse
        )

    assert str(raised.value) == "Pipeline shop, Step orders, table orders: load failed"
    assert orders.find_calls == 0


def test_an_accepted_retype_loads_into_a_variant_column(mongo_shop):
    mongo_shop.mongo.add("orders", [first_order()])
    mongo_shop.run(step(FULL_REFRESH_DOCUMENTS))
    mongo_shop.mongo.add("orders", [first_order(total="12.50")])

    mongo_shop.run(step(FULL_REFRESH_DOCUMENTS))
    mongo_shop.run(step(FULL_REFRESH_DOCUMENTS))

    types = mongo_shop.column_types("orders")
    assert types["total"] == WAREHOUSE_TYPES[mongo_shop.kind]["numeric"]
    assert types["total__v_text"] == WAREHOUSE_TYPES[mongo_shop.kind]["text"]
    assert mongo_shop.rows("SELECT total, total__v_text FROM raw_shop.orders") == [(None, "12.50")]


def test_child_key_counts_are_measured_in_the_warehouse(duckdb_mongo_shop):
    duckdb_mongo_shop.mongo.add(
        "orders",
        [first_order(items=[{"sku": "a"}, {"sku": "a"}, {"n": 1}]), second_order(lines=[{"n": 1}])],
    )
    keyed = {
        **FULL_REFRESH_DOCUMENTS,
        "child_keys": {"orders__items": ["_id", "sku"], "orders__lines": ["sku"]},
    }

    _, result = duckdb_mongo_shop.run(step(keyed))

    assert result.child_load_facts == {
        "orders__items": ChildLoadFacts(rows_written=4, duplicate_keys=1, null_keys=1),
        "orders__lines": ChildLoadFacts(rows_written=1, duplicate_keys=0, null_keys=1),
    }


def mongo_step(planned_step: SyncStep, shop: MongoShop) -> PlannedStep:
    store = WarehouseSnapshotStore(shop.project, shop.kind, environment="dev")
    return PlannedStep(planned_step, MONGO_SOURCE, shop.warehouse, "shop", store, FixedNow())


def test_a_capped_collection_is_refused_through_the_step_before_any_read(duckdb_mongo_shop):
    orders = duckdb_mongo_shop.mongo.add("orders", [first_order()], CAPPED)

    with pytest.raises(CollectionKindRefusedError) as raised:
        mongo_step(step(FULL_REFRESH_DOCUMENTS), duckdb_mongo_shop)(duckdb_mongo_shop.adapter())

    assert str(raised.value) == (
        "Pipeline shop, Step orders, table orders: capped collections cannot be synced"
    )
    assert orders.find_calls == 0
    assert not Path(duckdb_mongo_shop.warehouse.path).exists()


@pytest.mark.parametrize(
    "error",
    [
        ServerSelectionTimeoutError(f"mongo.example:27017 {MONGO_SENTINEL}"),
        ConnectionFailure(f"mongo.example {MONGO_SENTINEL}"),
        AutoReconnect(f"mongo.example {MONGO_SENTINEL}"),
    ],
)
def test_an_unreachable_mongodb_source_fails_the_step_as_source_unreachable(
    duckdb_mongo_shop, error
):
    duckdb_mongo_shop.mongo.add("orders", [first_order()]).find_error = error

    with pytest.raises(SourceUnreachableError) as raised:
        mongo_step(step(FULL_REFRESH_DOCUMENTS), duckdb_mongo_shop)(duckdb_mongo_shop.adapter())

    assert str(raised.value) == "Pipeline shop, Step orders, table orders: Source is unreachable"
    assert MONGO_SENTINEL not in str(raised.value)


def test_a_driver_error_holding_secrets_and_values_becomes_a_fixed_reason(duckdb_mongo_shop):
    duckdb_mongo_shop.mongo.add("orders", [first_order()]).find_error = OperationFailure(
        f"mongodb://adops:{MONGO_SENTINEL}@mongo.example failed on {{total: '{FIELD_SENTINEL}'}}"
    )

    with pytest.raises(SyncFailedError) as raised:
        mongo_step(step(FULL_REFRESH_DOCUMENTS), duckdb_mongo_shop)(duckdb_mongo_shop.adapter())

    text = str(raised.value)
    assert text == "Pipeline shop, Step orders, table orders: preflight failed"
    assert MONGO_SENTINEL not in text and FIELD_SENTINEL not in text
    assert raised.value.__context__ is None


def test_a_pin_misfit_stops_the_step_before_the_warehouse_changes(duckdb_mongo_shop):
    pinned = {**FULL_REFRESH_DOCUMENTS, "columns": {"total": "decimal"}}
    duckdb_mongo_shop.mongo.add("orders", [first_order()])
    first = run_step(mongo_step(step(pinned), duckdb_mongo_shop), duckdb_mongo_shop.adapter())
    assert first.status is StepStatus.PASSED
    duckdb_mongo_shop.mongo.add(
        "orders", [first_order(), second_order(total="abc", note=FIELD_SENTINEL)]
    )

    with pytest.raises(DocumentShapeError) as raised:
        mongo_step(step(pinned), duckdb_mongo_shop)(duckdb_mongo_shop.adapter())

    assert str(raised.value) == (
        f"Step orders: orders.total is pinned numeric but _id {SECOND_ID} has a string there"
    )
    assert FIELD_SENTINEL not in str(raised.value)
    assert duckdb_mongo_shop.rows("SELECT count(*) FROM raw_shop.orders") == [(1,)]
    assert duckdb_mongo_shop.rows("SELECT count(*) FROM raw_shop.orders__items") == [(2,)]


def test_a_mongodb_step_runs_end_to_end_with_child_checks(duckdb_mongo_shop):
    duckdb_mongo_shop.mongo.add("orders", [first_order(), second_order()])

    outcome = run_step(
        mongo_step(step(FULL_REFRESH_DOCUMENTS), duckdb_mongo_shop), duckdb_mongo_shop.adapter()
    )

    assert outcome.status is StepStatus.PASSED
    assert outcome.rows_loaded == {"orders": 2}
    child_checks = {(c.check, c.status) for c in outcome.checks if c.table == "orders__items"}
    assert child_checks == {
        (CheckName.KEY_UNIQUE, CheckStatus.PASS),
        (CheckName.KEY_NOT_NULL, CheckStatus.PASS),
        (CheckName.SOURCE_NOT_EMPTY, CheckStatus.PASS),
        (CheckName.ROWS_MATCH_LIST_ITEMS, CheckStatus.PASS),
    }


def test_preflight_against_an_unreachable_source_names_the_table(shop):
    adapter = DltSync(shop.project, "shop", environment="dev", warehouse_kind="duckdb")

    with pytest.raises(SourceUnreachable) as raised:
        adapter.preflight(step(INCREMENTAL_ORDERS), unreachable_postgres(), shop.warehouse)

    assert raised.value.table == "orders"
    assert_no_secret(raised.value)


def sql_heavy_facts(shop: Shop, table: dict[str, object], adapter: DltSync | None = None):
    sync_step = step(table)
    adapter = adapter or shop.adapter()
    return adapter.heavy_facts(sync_step, sync_step.tables[0], shop.source, shop.warehouse)


def test_a_full_refresh_table_is_only_sized_and_reads_no_saved_cursor(shop):
    facts = sql_heavy_facts(shop, FULL_REFRESH_CUSTOMERS)

    assert facts == HeavyFacts()
    assert not shop.warehouse_path.exists()


def test_a_first_incremental_run_has_no_saved_cursor(shop):
    facts = sql_heavy_facts(shop, INCREMENTAL_ORDERS)

    assert facts == HeavyFacts(cursor_indexed=False, saved_cursor=False)


def test_a_sql_cursor_run_counts_from_the_saved_cursor_when_the_cursor_is_indexed(shop):
    shop.sync(step(INCREMENTAL_ORDERS))
    shop.execute(
        "CREATE INDEX orders_updated_at ON orders (updated_at)",
        "INSERT INTO orders VALUES (4, 4, 40), (5, 5, 50)",
    )

    facts = sql_heavy_facts(shop, INCREMENTAL_ORDERS)

    assert facts == HeavyFacts(None, None, True, True, 3)


def test_a_sql_backfill_measures_from_its_rewind_start(shop, monkeypatch):
    shop.sync(step(INCREMENTAL_ORDERS))
    measured: list[tuple] = []
    monkeypatch.setattr(
        dlt_sync, "measure_table", lambda *args: measured.append(args[2:]) or HeavyFacts()
    )
    start = datetime(2020, 1, 1, tzinfo=UTC)
    adapter = DltSync(
        shop.project,
        "shop",
        environment="dev",
        source_kind="sqlite",
        warehouse_kind="duckdb",
        rewind=CursorRewind("orders", start),
    )

    sql_heavy_facts(shop, INCREMENTAL_ORDERS, adapter)

    assert measured == [(3, start)]


CURRENT_WAREHOUSE = "2" * 64


class MeasuredMongo(MongoFeed):
    def heavy_facts(self, table, source, saved, start) -> HeavyFacts:
        return HeavyFacts(rows=2, bytes=200)


def switched_adapter(shop: Shop, kept_identity: str = "1" * 64) -> DltSync:
    """An adapter whose Step orders was last run on another Warehouse, kept in dev.moved-*."""
    kept = shop.project / ".adops" / "dlt" / "dev.moved-20261202T103000000000Z"
    (kept / "adops_shop_orders").mkdir(parents=True)
    ensure_warehouse_identity(kept, kept_identity)
    return DltSync(
        shop.project,
        "shop",
        environment="dev",
        source_kind="sqlite",
        warehouse_kind="duckdb",
        documents=MeasuredMongo(),
        warehouse_identity=CURRENT_WAREHOUSE,
    )


def test_every_table_of_a_switched_step_is_measured_as_switched(shop):
    adapter = switched_adapter(shop)
    switched = step(FULL_REFRESH_CUSTOMERS, INCREMENTAL_ORDERS)

    facts = [
        adapter.heavy_facts(switched, table, shop.source, shop.warehouse)
        for table in switched.tables
    ]

    assert facts == [
        HeavyFacts(warehouse_switched=True),
        HeavyFacts(cursor_indexed=False, warehouse_switched=True),
    ]
    assert not (shop.project / ".adops" / "dlt" / "dev" / "adops_shop_orders").exists()


def test_a_switched_mongo_step_is_measured_as_switched(shop):
    adapter = switched_adapter(shop)
    switched = step(INCREMENTAL_ORDERS)

    facts = adapter.heavy_facts(switched, switched.tables[0], MONGO_SOURCE, shop.warehouse)

    assert facts == HeavyFacts(rows=2, bytes=200, warehouse_switched=True)


def test_a_step_kept_for_the_current_warehouse_is_not_switched(shop):
    adapter = switched_adapter(shop, kept_identity=CURRENT_WAREHOUSE)
    orders = step(INCREMENTAL_ORDERS)

    facts = adapter.heavy_facts(orders, orders.tables[0], shop.source, shop.warehouse)

    assert facts == HeavyFacts(cursor_indexed=False)


def test_a_switched_community_step_is_still_not_judged(shop):
    community = ResolvedCommunitySource("source-faker", None, "6.2.0", {})
    orders = step(INCREMENTAL_ORDERS)

    facts = switched_adapter(shop).heavy_facts(orders, orders.tables[0], community, shop.warehouse)

    assert facts == HeavyFacts(not_judged=True)
    assert facts.warehouse_switched is False


def test_an_adapter_without_the_warehouse_identity_never_reports_a_switch(shop):
    switched_adapter(shop)
    orders = step(INCREMENTAL_ORDERS)

    facts = shop.adapter().heavy_facts(orders, orders.tables[0], shop.source, shop.warehouse)

    assert facts.warehouse_switched is False


def test_an_unreachable_source_is_measured_as_unknown_never_a_failed_step(shop):
    adapter = DltSync(shop.project, "shop", environment="dev", warehouse_kind="duckdb")
    sync_step = step(FULL_REFRESH_CUSTOMERS)

    facts = adapter.heavy_facts(
        sync_step, sync_step.tables[0], unreachable_postgres(), shop.warehouse
    )

    assert facts == HeavyFacts()


@pytest.mark.parametrize(
    ("table", "name"),
    [(INCREMENTAL_ORDERS, "orders"), (FULL_REFRESH_CUSTOMERS, "customers")],
    ids=["incremental", "full_refresh"],
)
def test_sync_against_an_unreachable_source_names_the_table(shop, table, name):
    adapter = DltSync(shop.project, "shop", environment="dev", warehouse_kind="duckdb")

    with pytest.raises(SourceUnreachable) as raised:
        adapter.sync(step(table), unreachable_postgres(), shop.warehouse)

    assert raised.value.table == name
    assert_no_secret(raised.value)
    assert_project_holds_no_secret(shop.project)


def test_sync_against_an_unreachable_warehouse_raises_warehouse_unreachable(shop):
    adapter = DltSync(
        shop.project, "shop", environment="dev", source_kind="sqlite", warehouse_kind="postgres"
    )

    with pytest.raises(WarehouseUnreachable) as raised:
        adapter.sync(step(INCREMENTAL_ORDERS), shop.source, unreachable_postgres())

    assert_no_secret(raised.value)
    assert_project_holds_no_secret(shop.project)


def test_preflight_error_text_is_replaced_by_a_fixed_message(shop, monkeypatch):
    def leak(*_):
        raise RuntimeError("could not reach postgresql://shop:hunter2@db:5432/shop")

    monkeypatch.setattr("adops.infrastructure.dlt_sync._source_facts", leak)

    with pytest.raises(SyncFailedError) as raised:
        shop.adapter().preflight(step(INCREMENTAL_ORDERS), shop.source, shop.warehouse)

    assert str(raised.value) == "Pipeline shop, Step orders, table orders: preflight failed"
    assert_no_secret(raised.value)


def test_step_against_an_unreachable_source_fails_with_source_unreachable_error(shop):
    planned = PlannedStep(
        step(INCREMENTAL_ORDERS),
        unreachable_postgres(),
        shop.warehouse,
        "shop",
        NoSnapshots(),
        FixedNow(),
    )

    with pytest.raises(SourceUnreachableError) as raised:
        planned(DltSync(shop.project, "shop", environment="dev", warehouse_kind="duckdb"))

    assert type(raised.value) is SourceUnreachableError
    assert str(raised.value) == "Pipeline shop, Step orders, table orders: Source is unreachable"
    assert_no_secret(raised.value)


@pytest.mark.parametrize("first_contact", ["snapshot store", "sync"])
def test_step_against_an_unreachable_warehouse_fails_with_warehouse_unreachable_error(
    shop, first_contact
):
    store = NoSnapshots()
    if first_contact == "snapshot store":
        store = WarehouseSnapshotStore(shop.project, "postgres", environment="dev")
    planned = PlannedStep(
        step(INCREMENTAL_ORDERS), shop.source, unreachable_postgres(), "shop", store, FixedNow()
    )

    with pytest.raises(WarehouseUnreachableError) as raised:
        planned(
            DltSync(
                shop.project,
                "shop",
                environment="dev",
                source_kind="sqlite",
                warehouse_kind="postgres",
            )
        )

    assert type(raised.value) is WarehouseUnreachableError
    assert str(raised.value) == "Pipeline shop, Step orders: Warehouse is unreachable"
    assert_no_secret(raised.value)
    assert_project_holds_no_secret(shop.project)


def force_not_null_violation(shop: Shop) -> SyncStep:
    orders = step(INCREMENTAL_ORDERS)
    shop.sync(orders)
    shop.warehouse_execute("ALTER TABLE raw_shop.orders ALTER COLUMN amount SET NOT NULL")
    shop.execute(f"INSERT INTO orders VALUES (4, {SENTINEL_CURSOR}, NULL)")
    return orders


def test_a_failed_load_is_load_failed_not_unreachable_and_dlt_prints_nothing(shop, capfd):
    orders = force_not_null_violation(shop)
    capfd.readouterr()

    with pytest.raises(StepError) as raised:
        PlannedStep(orders, shop.source, shop.warehouse, "shop", NoSnapshots(), FixedNow())(
            shop.adapter()
        )

    out, err = capfd.readouterr()
    assert type(raised.value) is SyncFailedError
    assert str(raised.value) == "Pipeline shop, Step orders, table orders: load failed"
    assert_no_secret(raised.value)
    assert str(SENTINEL_CURSOR) not in str(raised.value)
    for text in (out, err):
        assert "Failing row contains" not in text
        assert "NOT NULL" not in text
        assert "Traceback" not in text
        assert "ERROR" not in text
        assert str(SENTINEL_CURSOR) not in text


def test_silencing_dlt_leaves_the_root_logger_alone():
    dlt_logger = logging.getLogger("dlt")

    assert isinstance(dlt_logger.handlers[0], logging.NullHandler)
    assert not [h for h in dlt_logger.handlers if type(h) is logging.StreamHandler]
    assert not dlt_logger.propagate
    assert logging.root.manager.disable == logging.NOTSET
    assert not [h for h in logging.getLogger().handlers if type(h) is logging.NullHandler]


def test_cursor_values_are_never_logged(shop, caplog):
    shop.execute(f"INSERT INTO orders VALUES (9, {SENTINEL_CURSOR}, 90)")
    caplog.set_level(logging.DEBUG)

    result = shop.sync(step(INCREMENTAL_ORDERS))

    assert result.load_facts["orders"].cursor_max_after == SENTINEL_CURSOR
    assert not [r for r in caplog.records if str(SENTINEL_CURSOR) in r.getMessage()]


@pytest.mark.parametrize(
    ("kind", "connection", "destination_type"),
    [
        ("postgres", unreachable_postgres(), "dlt.destinations.postgres"),
        ("duckdb", ResolvedDuckDb("wh.duckdb"), "dlt.destinations.duckdb"),
    ],
)
def test_warehouse_kind_maps_to_a_dlt_destination(kind, connection, destination_type, tmp_path):
    destination = warehouse_destination(kind, connection, tmp_path)

    assert destination.destination_type == destination_type


@pytest.mark.parametrize("kind", ["mysql", "oracle"])
def test_unknown_warehouse_kind_is_rejected_clearly(kind, tmp_path):
    with pytest.raises(UnknownConnectionKindError, match=f"unknown Warehouse kind '{kind}'"):
        warehouse_destination(kind, unreachable_postgres(), tmp_path)


def test_the_warehouse_kind_must_be_given():
    with pytest.raises(TypeError, match="warehouse_kind"):
        DltSync(Path("."), "shop")  # type: ignore[call-arg]


def test_the_environment_must_be_given():
    with pytest.raises(TypeError, match="environment"):
        DltSync(Path("."), "shop", warehouse_kind="duckdb")  # type: ignore[call-arg]


def test_local_state_lives_in_the_environments_own_folder(tmp_path):
    adapter = DltSync(tmp_path, "shop", environment="stage", warehouse_kind="duckdb")

    assert vars(adapter)["_pipelines_dir"] == tmp_path / ".adops" / "dlt" / "stage"


def test_a_stage_incremental_load_after_a_dev_load_loads_every_source_row(shop):
    # A fresh dataset makes dlt drop its local state, so the shared-cursor bug only shows once
    # stage already holds rows and dev has since moved the cursor past a row stage lacks.
    orders = step(INCREMENTAL_ORDERS)
    stage_path = shop.project / "stage.duckdb"
    stage_warehouse = ResolvedDuckDb(str(stage_path))

    shop.adapter("dev").sync(orders, shop.source, shop.warehouse)
    shop.adapter("stage").sync(orders, shop.source, stage_warehouse)
    shop.execute("INSERT INTO orders VALUES (4, 4, 40)")
    dev = shop.adapter("dev").sync(orders, shop.source, shop.warehouse)
    shop.execute("INSERT INTO orders VALUES (5, 5, 50)")
    stage = shop.adapter("stage").sync(orders, shop.source, stage_warehouse)

    assert dev.rows_loaded == {"orders": 1}
    assert stage.rows_loaded == {"orders": 2}
    with duckdb.connect(str(stage_path)) as connection:
        stage_ids = connection.execute("SELECT id FROM raw_shop.orders ORDER BY id").fetchall()
    assert stage_ids == shop.source_rows("SELECT id FROM orders ORDER BY id")
    assert len(stage_ids) == 5
    state = shop.project / ".adops" / "dlt"
    assert sorted(path.name for path in state.iterdir()) == ["dev", "stage"]

    shop.execute("INSERT INTO orders VALUES (6, 6, 60)")
    dev_again = shop.adapter("dev").sync(orders, shop.source, shop.warehouse)

    assert dev_again.rows_loaded == {"orders": 2}
    assert shop.warehouse_rows("SELECT count(*) FROM raw_shop.orders") == [(6,)]


def test_duckdb_file_joins_a_relative_path_to_the_project(tmp_path):
    assert duckdb_file(tmp_path, "wh.duckdb") == tmp_path / "wh.duckdb"
    assert duckdb_file(tmp_path, "data/wh.duckdb") == tmp_path / "data" / "wh.duckdb"


def test_duckdb_file_keeps_an_absolute_path_as_given(tmp_path):
    elsewhere = tmp_path / "elsewhere" / "wh.duckdb"

    assert duckdb_file(tmp_path / "project", str(elsewhere)) == elsewhere


def other_cwd(tmp_path: Path, monkeypatch) -> Path:
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    return cwd


def test_a_relative_duckdb_path_lands_in_the_project_not_the_cwd(shop, tmp_path, monkeypatch):
    cwd = other_cwd(tmp_path, monkeypatch)

    shop.adapter().sync(step(INCREMENTAL_ORDERS), shop.source, ResolvedDuckDb("wh.duckdb"))

    assert (shop.project / "wh.duckdb").is_file()
    assert not (cwd / "wh.duckdb").exists()
    with duckdb.connect(str(shop.project / "wh.duckdb")) as db:
        assert db.execute("SELECT count(*) FROM raw_shop.orders").fetchone() == (3,)


def test_an_absolute_duckdb_path_is_used_exactly(shop, tmp_path, monkeypatch):
    other_cwd(tmp_path, monkeypatch)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    shop.adapter().sync(
        step(INCREMENTAL_ORDERS), shop.source, ResolvedDuckDb(str(elsewhere / "wh.duckdb"))
    )

    assert (elsewhere / "wh.duckdb").is_file()
    assert not (shop.project / "wh.duckdb").exists()


def test_a_duckdb_file_in_a_missing_folder_is_unreachable_and_not_created(shop):
    with pytest.raises(WarehouseUnreachable) as raised:
        shop.adapter().sync(
            step(INCREMENTAL_ORDERS), shop.source, ResolvedDuckDb("missing/dir/wh.duckdb")
        )

    assert_no_secret(raised.value)
    assert not (shop.project / "missing").exists()


def test_a_duckdb_file_locked_by_another_process_is_unreachable(
    shop, duckdb_held_by_another_process
):
    shop.sync(step(INCREMENTAL_ORDERS))

    with (
        duckdb_held_by_another_process(shop.warehouse_path),
        pytest.raises(WarehouseUnreachable) as raised,
    ):
        shop.sync(step(INCREMENTAL_ORDERS))

    assert_no_secret(raised.value)


def assert_writable(path: Path) -> None:
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS lock_probe (id INTEGER)")


def test_sync_releases_the_duckdb_file(shop):
    shop.sync(step(INCREMENTAL_ORDERS))

    assert_writable(shop.warehouse_path)


def test_a_sync_failing_mid_load_releases_the_duckdb_file(shop):
    orders = force_not_null_violation(shop)

    with pytest.raises(SyncFailedError):
        shop.sync(orders)

    assert_writable(shop.warehouse_path)


def test_making_columns_nullable_releases_the_duckdb_file(shop):
    orders = step(INCREMENTAL_ORDERS)
    shop.sync(orders)

    shop.adapter().make_columns_nullable(orders, orders.tables[0], shop.warehouse, ["amount"])

    assert_writable(shop.warehouse_path)


def test_postgres_source_engine_keeps_the_password_out_of_its_url_text():
    engine = source_engine("postgres", unreachable_postgres())

    assert engine.url.drivername == "postgresql+psycopg"
    assert engine.url.password == SENTINEL_PASSWORD
    assert SENTINEL_PASSWORD not in repr(engine.url)
    assert SENTINEL_PASSWORD not in str(engine.url)


def test_unknown_source_kind_is_rejected_clearly():
    with pytest.raises(UnknownConnectionKindError, match=r"unknown Source kind 'oracle' \(known"):
        source_engine("oracle", unreachable_postgres())


@pytest.mark.parametrize(
    ("kind", "dialect", "driver"), [("mysql", "mysql", "pymysql"), ("mssql", "mssql", "pymssql")]
)
def test_mysql_and_mssql_source_engines_use_their_own_driver(kind, dialect, driver):
    password = "p@ss:w/rd-" + SENTINEL_PASSWORD
    connection = replace(unreachable_postgres(password), port=3307, kind=kind)

    engine = source_engine(kind, connection)

    assert (engine.dialect.name, engine.dialect.driver) == (dialect, driver)
    assert engine.url.host == "127.0.0.1"
    assert (engine.url.port, engine.url.database, engine.url.username) == (3307, "shop", "shop")
    assert engine.url.password == password
    assert SENTINEL_PASSWORD not in repr(engine.url)
    assert SENTINEL_PASSWORD not in str(engine.url)


@pytest.mark.parametrize("kind", ["mysql", "mssql"])
def test_preflight_against_a_closed_mysql_or_mssql_port_is_source_unreachable(shop, kind):
    adapter = DltSync(shop.project, "shop", environment="dev", warehouse_kind="duckdb")

    with pytest.raises(SourceUnreachable) as raised:
        adapter.preflight(
            step(INCREMENTAL_ORDERS), replace(unreachable_postgres(), kind=kind), shop.warehouse
        )

    assert raised.value.table == "orders"
    assert_no_secret(raised.value)
    for text in (str(raised.value), repr(raised.value)):
        assert "Can't connect" not in text
        assert kind not in text


def test_one_sync_picks_each_steps_source_engine_from_its_source_type(shop, monkeypatch):
    used: list[str] = []

    def recording(kind: str):
        def engine(connection: ResolvedConnection) -> sa.Engine:
            used.append(kind)
            return source_engine("sqlite", connection)

        return engine

    for kind in ("mysql", "mssql"):
        monkeypatch.setitem(warehouse_connections.SOURCE_ENGINES, kind, recording(kind))
    adapter = DltSync(shop.project, "shop", environment="dev", warehouse_kind="duckdb")
    orders = step(INCREMENTAL_ORDERS)
    customers = step(FULL_REFRESH_CUSTOMERS, name="customers")

    adapter.preflight(orders, replace(shop.source, kind="mysql"), shop.warehouse)
    adapter.preflight(customers, replace(shop.source, kind="mssql"), shop.warehouse)
    orders_result = adapter.sync(orders, replace(shop.source, kind="mysql"), shop.warehouse)
    customers_result = adapter.sync(customers, replace(shop.source, kind="mssql"), shop.warehouse)

    assert used == ["mysql", "mssql", "mysql", "mssql"]
    assert orders_result.rows_loaded["orders"] > 0
    assert customers_result.rows_loaded["customers"] > 0


def not_null_columns(shop: Shop, table: str, schema: str = "raw_shop") -> set[str]:
    rows = shop.warehouse_rows(
        "SELECT column_name FROM information_schema.columns "
        f"WHERE table_schema = '{schema}' AND table_name = '{table}' AND is_nullable = 'NO'"
    )
    return {name for (name,) in rows}


def test_make_columns_nullable_drops_not_null_only_on_named_existing_columns(shop):
    orders = step(INCREMENTAL_ORDERS)
    shop.sync(orders)
    shop.warehouse_execute(
        *(
            f"ALTER TABLE {schema}.orders ALTER COLUMN {column} SET NOT NULL"
            for schema in ("raw_shop", "raw_shop_staging")
            for column in ("amount", "updated_at")
        )
    )
    before = not_null_columns(shop, "orders")
    staging_before = not_null_columns(shop, "orders", "raw_shop_staging")

    shop.adapter().make_columns_nullable(
        orders, orders.tables[0], shop.warehouse, ["amount", "never_loaded"]
    )

    assert {"amount", "updated_at"} <= before
    assert not_null_columns(shop, "orders") == before - {"amount"}
    assert not_null_columns(shop, "orders", "raw_shop_staging") == staging_before - {"amount"}


def test_make_columns_nullable_before_any_load_does_nothing(shop):
    orders = step(INCREMENTAL_ORDERS)

    shop.adapter().make_columns_nullable(orders, orders.tables[0], shop.warehouse, ["amount"])

    assert not shop.warehouse_path.exists() or not_null_columns(shop, "orders") == set()


def test_make_columns_nullable_against_an_unreachable_warehouse(shop):
    orders = step(INCREMENTAL_ORDERS)
    adapter = DltSync(
        shop.project, "shop", environment="dev", source_kind="sqlite", warehouse_kind="postgres"
    )

    with pytest.raises(WarehouseUnreachable) as raised:
        adapter.make_columns_nullable(orders, orders.tables[0], unreachable_postgres(), ["amount"])

    assert_no_secret(raised.value)


def test_make_columns_nullable_failure_has_a_fixed_message(shop, monkeypatch):
    def leak(*_):
        raise RuntimeError(f"cannot alter: {SENTINEL_PASSWORD}")

    monkeypatch.setattr("adops.infrastructure.dlt_sync._drop_not_null", leak)
    orders = step(INCREMENTAL_ORDERS)

    with pytest.raises(SyncFailedError) as raised:
        shop.adapter().make_columns_nullable(orders, orders.tables[0], shop.warehouse, ["amount"])

    assert str(raised.value) == (
        "Pipeline shop, Step orders, table orders: making columns nullable failed"
    )
    assert_no_secret(raised.value)


def test_silencing_replaces_a_handler_dlt_installed_first(monkeypatch):
    dlt_logger = logging.getLogger("dlt")
    monkeypatch.setattr(dlt_logger, "handlers", [logging.StreamHandler()])

    _silence_dlt_logger()

    assert [type(handler) for handler in dlt_logger.handlers] == [logging.NullHandler]


BRANCH = SchemaLayout.for_branch("br_x")
SCHEMATA = "SELECT schema_name FROM information_schema.schemata"


def raw_schemas(names) -> set[str]:
    return {name for name in names if "raw_shop" in name}


@pytest.mark.parametrize(
    ("kind", "connection", "params"),
    [
        ("postgres", unreachable_postgres(), {"credentials", "replace_strategy"}),
        ("duckdb", ResolvedDuckDb("wh.duckdb"), {"credentials"}),
    ],
)
def test_shared_schemas_build_the_destination_with_only_its_credentials(
    kind, connection, params, tmp_path
):
    assert set(warehouse_destination(kind, connection, tmp_path).config_params) == params
    assert (
        set(warehouse_destination(kind, connection, tmp_path, branch_schemas=False).config_params)
        == params
    )


def test_a_postgres_full_refresh_replaces_its_table_from_staging_in_one_transaction(tmp_path):
    destination = warehouse_destination("postgres", unreachable_postgres(), tmp_path)

    assert destination.config_params["replace_strategy"] == "insert-from-staging"


@pytest.mark.parametrize(
    ("kind", "connection"),
    [("postgres", unreachable_postgres()), ("duckdb", ResolvedDuckDb("wh.duckdb"))],
)
def test_branch_schemas_turn_off_dataset_name_normalization(kind, connection, tmp_path):
    destination = warehouse_destination(kind, connection, tmp_path, branch_schemas=True)

    assert destination.config_params["enable_dataset_name_normalization"] is False


def test_the_default_sync_pipeline_writes_raw_source_with_default_destination_options(shop):
    pipeline = shop.adapter()._warehouse_pipeline(step(INCREMENTAL_ORDERS), shop.warehouse)

    assert pipeline.dataset_name == "raw_shop"
    assert "enable_dataset_name_normalization" not in pipeline.destination.config_params


def test_a_branch_sync_pipeline_writes_the_branch_schema_unnormalized(shop):
    adapter = shop.adapter("br_x", layout=BRANCH)
    pipeline = adapter._warehouse_pipeline(step(INCREMENTAL_ORDERS), shop.warehouse)

    assert pipeline.dataset_name == "br_x__raw_shop"
    assert pipeline.destination.config_params["enable_dataset_name_normalization"] is False


def test_a_default_layout_sync_keeps_the_raw_schema_names(shop):
    shop.adapter(layout=SchemaLayout.default()).sync(
        step(INCREMENTAL_ORDERS), shop.source, shop.warehouse
    )

    assert raw_schemas(row[0] for row in shop.warehouse_rows(SCHEMATA)) == {
        "raw_shop",
        "raw_shop_staging",
    }


def test_a_branch_sync_on_duckdb_keeps_the_double_underscore_in_every_schema(shop):
    adapter = shop.adapter("br_x", layout=BRANCH)

    adapter.sync(step(INCREMENTAL_ORDERS, FULL_REFRESH_CUSTOMERS), shop.source, shop.warehouse)

    assert raw_schemas(row[0] for row in shop.warehouse_rows(SCHEMATA)) == {
        "br_x__raw_shop",
        "br_x__raw_shop_staging",
    }
    assert shop.warehouse_rows("SELECT count(*) FROM br_x__raw_shop.orders") == [(3,)]
    assert shop.warehouse_rows("SELECT count(*) FROM br_x__raw_shop.customers") == [(3,)]


def test_a_branch_sync_on_duckdb_makes_columns_nullable_in_its_own_schemas(shop):
    adapter = shop.adapter("br_x", layout=BRANCH)
    adapter.sync(step(INCREMENTAL_ORDERS), shop.source, shop.warehouse)
    shop.warehouse_execute(
        "ALTER TABLE br_x__raw_shop.orders ALTER COLUMN amount SET NOT NULL",
        "ALTER TABLE br_x__raw_shop_staging.orders ALTER COLUMN amount SET NOT NULL",
    )

    adapter.make_columns_nullable(
        step(INCREMENTAL_ORDERS), step(INCREMENTAL_ORDERS).tables[0], shop.warehouse, ["amount"]
    )

    for schema in ("br_x__raw_shop", "br_x__raw_shop_staging"):
        assert "amount" not in not_null_columns(shop, "orders", schema)


def test_a_branch_sync_on_postgres_keeps_the_double_underscore_in_every_schema(
    shop, postgres_warehouse
):
    adapter = DltSync(
        shop.project,
        "shop",
        environment="br_x",
        source_kind="sqlite",
        warehouse_kind="postgres",
        layout=BRANCH,
    )

    adapter.sync(
        step(INCREMENTAL_ORDERS, FULL_REFRESH_CUSTOMERS), shop.source, postgres_warehouse.connection
    )

    assert raw_schemas(postgres_warehouse.schemas()) == {
        "br_x__raw_shop",
        "br_x__raw_shop_staging",
    }
    assert postgres_warehouse.rows("SELECT count(*) FROM br_x__raw_shop.orders") == [(3,)]


def test_a_default_layout_sync_on_postgres_keeps_the_raw_schema_names(shop, postgres_warehouse):
    adapter = DltSync(
        shop.project, "shop", environment="stage", source_kind="sqlite", warehouse_kind="postgres"
    )

    adapter.sync(step(INCREMENTAL_ORDERS), shop.source, postgres_warehouse.connection)

    assert raw_schemas(postgres_warehouse.schemas()) == {"raw_shop", "raw_shop_staging"}


def test_the_built_pipeline_restores_its_state_from_the_warehouse_whatever_dlt_is_told(
    shop, monkeypatch
):
    monkeypatch.setenv("RESTORE_FROM_DESTINATION", "false")

    pipeline = shop.adapter()._warehouse_pipeline(step(INCREMENTAL_ORDERS), shop.warehouse)

    assert pipeline.config.restore_from_destination is True


def postgres_adapter(shop: Shop, environment: str = "dev", **layout: SchemaLayout) -> DltSync:
    return DltSync(
        shop.project,
        "shop",
        environment=environment,
        source_kind="sqlite",
        warehouse_kind="postgres",
        **layout,
    )


def saved_states(warehouse, dataset: str) -> list[tuple]:
    return warehouse.rows(
        f"SELECT version, state FROM {dataset}._dlt_pipeline_state "  # noqa: S608
        "WHERE pipeline_name = 'adops_shop_orders' ORDER BY version"
    )


@pytest.mark.parametrize("lost", [".adops/dlt/dev", ".adops"])
def test_an_incremental_sync_after_losing_local_state_loads_only_rows_past_the_saved_cursor(
    shop, postgres_warehouse, lost
):
    orders = step(INCREMENTAL_ORDERS)
    first = postgres_adapter(shop).sync(orders, shop.source, postgres_warehouse.connection)
    assert saved_states(postgres_warehouse, "raw_shop") != []
    shutil.rmtree(shop.project / lost)
    shop.execute(
        "INSERT INTO orders VALUES (4, 4, 40)",
        "UPDATE orders SET updated_at = 5, amount = 99 WHERE id = 2",
    )

    second = postgres_adapter(shop).sync(orders, shop.source, postgres_warehouse.connection)

    assert first.rows_loaded == {"orders": 3}
    assert second.rows_loaded == {"orders": 2}
    assert second.load_facts["orders"].cursor_max_before == 3
    assert postgres_warehouse.rows("SELECT id FROM raw_shop.orders ORDER BY id") == [
        (1,),
        (2,),
        (3,),
        (4,),
    ]
    assert (
        postgres_warehouse.rows("SELECT id FROM raw_shop.orders GROUP BY id HAVING count(*) > 1")
        == []
    )
    assert postgres_warehouse.rows("SELECT amount FROM raw_shop.orders WHERE id = 2") == [(99,)]


def test_a_full_refresh_after_losing_local_state_ends_equal_to_the_source(shop, postgres_warehouse):
    customers = step(FULL_REFRESH_CUSTOMERS, name="customers")
    postgres_adapter(shop).sync(customers, shop.source, postgres_warehouse.connection)
    shutil.rmtree(shop.project / ".adops" / "dlt" / "dev")
    shop.execute("DELETE FROM customers WHERE id = 1")

    result = postgres_adapter(shop).sync(customers, shop.source, postgres_warehouse.connection)

    assert result.rows_loaded == {"customers": 2}
    assert sorted(postgres_warehouse.rows("SELECT id, email FROM raw_shop.customers")) == sorted(
        shop.source_rows("SELECT id, email FROM customers")
    )


def test_a_load_pending_for_tables_a_new_postgres_warehouse_lacks_is_dropped_and_read_again(
    shop, postgres_warehouse
):
    orders = step(INCREMENTAL_ORDERS)
    adapter = postgres_adapter(shop)
    leave_an_unfinished_load(shop, orders, adapter, postgres_warehouse.connection)
    shop.execute("INSERT INTO orders VALUES (4, 4, 40)")

    result = adapter.sync(orders, shop.source, postgres_warehouse.connection)
    again = adapter.sync(orders, shop.source, postgres_warehouse.connection)

    assert result.notes == DROPPED_ORDERS
    assert result.rows_loaded == {"orders": 4}
    assert again.notes == ()
    assert postgres_warehouse.rows("SELECT id FROM raw_shop.orders ORDER BY id") == [
        (1,),
        (2,),
        (3,),
        (4,),
    ]


def test_a_load_pending_on_postgres_whose_tables_exist_is_replayed(shop, postgres_warehouse):
    orders = step(INCREMENTAL_ORDERS)
    adapter = postgres_adapter(shop)
    adapter.sync(orders, shop.source, postgres_warehouse.connection)
    shop.execute("INSERT INTO orders VALUES (4, 4, 40)")
    leave_an_unfinished_load(shop, orders, adapter, postgres_warehouse.connection)
    shop.execute("INSERT INTO orders VALUES (5, 5, 50)")

    result = adapter.sync(orders, shop.source, postgres_warehouse.connection)

    assert result.notes == ()
    assert postgres_warehouse.rows("SELECT count(*) FROM raw_shop.orders") == [(5,)]


def test_a_branch_after_losing_local_state_resumes_from_its_own_cursor_not_the_mains(
    shop, postgres_warehouse
):
    orders = step(INCREMENTAL_ORDERS)
    warehouse = postgres_warehouse.connection
    postgres_adapter(shop, "br_x", layout=BRANCH).sync(orders, shop.source, warehouse)
    shop.execute("INSERT INTO orders VALUES (4, 4, 40)")
    postgres_adapter(shop).sync(orders, shop.source, warehouse)
    main_state = saved_states(postgres_warehouse, "raw_shop")
    shutil.rmtree(shop.project / ".adops" / "dlt" / "br_x")
    shop.execute("INSERT INTO orders VALUES (5, 5, 50)")

    branch = postgres_adapter(shop, "br_x", layout=BRANCH).sync(orders, shop.source, warehouse)

    assert branch.rows_loaded == {"orders": 2}
    assert postgres_warehouse.rows("SELECT id FROM br_x__raw_shop.orders ORDER BY id") == [
        (1,),
        (2,),
        (3,),
        (4,),
        (5,),
    ]
    assert postgres_warehouse.rows("SELECT count(*) FROM raw_shop.orders") == [(4,)]
    assert saved_states(postgres_warehouse, "raw_shop") == main_state


TIMED_ORDERS = {
    "name": "timed_orders",
    "mode": "incremental",
    "primary_key": "id",
    "cursor": "updated_at",
}
TIMED_PAYMENTS = {**TIMED_ORDERS, "name": "timed_payments"}
BACKFILL_START = datetime(2026, 1, 2, tzinfo=UTC)
NOT_A_DATE = "its cursor column is not a date or timestamp, so it cannot be backfilled from a date"


def at(day: int, hour: int = 0) -> str:
    """A cursor value in the text form SQLAlchemy writes to SQLite, so it compares like dlt's."""
    return f"'2026-01-{day:02d} {hour:02d}:00:00.000000'"


def with_timed_tables(shop: Shop) -> Shop:
    for table in ("timed_orders", "timed_payments"):
        shop.execute(
            f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, updated_at TIMESTAMP, amount INTEGER)",
            f"INSERT INTO {table} VALUES (1, {at(1)}, 10), (2, {at(2)}, 20), (3, {at(3)}, 30)",
        )
    return shop


@dataclass
class RewindWarehouse:
    """One Warehouse kind for the backfill tests: its connection, an adapter and a row reader."""

    kind: str
    connection: ResolvedDuckDb | ResolvedConnection
    rows: Callable[[str], list[tuple]]
    shop: Shop

    def adapter(self, rewind: CursorRewind | None = None, pii: PiiPlan | None = None) -> DltSync:
        return DltSync(
            self.shop.project,
            "shop",
            environment="dev",
            source_kind="sqlite",
            warehouse_kind=self.kind,
            rewind=rewind,
            pii=pii,
        )

    def sync(
        self, sync_step: SyncStep, rewind: CursorRewind | None = None, pii: PiiPlan | None = None
    ):
        return self.adapter(rewind, pii).sync(sync_step, self.shop.source, self.connection)

    def saved_cursor(self, sync_step: SyncStep, table: str) -> datetime:
        state = self.adapter()._warehouse_pipeline(sync_step, self.connection).state
        resources = state["sources"][f"adops_shop_{sync_step.name}"]["resources"]
        return naive_utc(resources[table]["incremental"]["updated_at"]["last_value"])

    def newest_loaded(self, table: str) -> datetime:
        return naive_utc(self.rows(f"SELECT max(updated_at) FROM raw_shop.{table}")[0][0])  # noqa: S608

    def duplicate_keys(self, table: str) -> list[tuple]:
        return self.rows(
            f"SELECT id, count(*) FROM raw_shop.{table} GROUP BY id HAVING count(*) > 1"  # noqa: S608
        )

    def amounts(self, table: str) -> list[tuple]:
        return self.rows(f"SELECT id, amount FROM raw_shop.{table} ORDER BY id")  # noqa: S608


def naive_utc(value: datetime) -> datetime:
    return value if value.tzinfo is None else value.astimezone(UTC).replace(tzinfo=None)


@pytest.fixture(params=["duckdb", "postgres"])
def rewind_warehouse(request, shop) -> RewindWarehouse:
    with_timed_tables(shop)
    if request.param == "duckdb":
        return RewindWarehouse("duckdb", shop.warehouse, shop.warehouse_rows, shop)
    postgres = request.getfixturevalue("postgres_warehouse")
    return RewindWarehouse("postgres", postgres.connection, postgres.rows, shop)


def test_a_rewind_reloads_the_window_by_merge_and_ends_at_the_newest_cursor(rewind_warehouse):
    warehouse, orders = rewind_warehouse, step(TIMED_ORDERS, name="timed")
    warehouse.sync(orders)
    warehouse.shop.execute(
        f"UPDATE timed_orders SET amount = 11, updated_at = {at(2, 12)} WHERE id = 1",
        "UPDATE timed_orders SET amount = 22 WHERE id = 2",
        "UPDATE timed_orders SET amount = 33 WHERE id = 3",
    )

    result = warehouse.sync(orders, CursorRewind("timed_orders", BACKFILL_START))

    assert result.rows_loaded == {"timed_orders": 3}
    assert warehouse.duplicate_keys("timed_orders") == []
    assert warehouse.amounts("timed_orders") == [(1, 11), (2, 22), (3, 33)]
    newest = warehouse.newest_loaded("timed_orders")
    assert newest == datetime(2026, 1, 3)
    assert warehouse.saved_cursor(orders, "timed_orders") == newest


def test_a_normal_sync_after_a_rewind_reads_only_new_rows(rewind_warehouse):
    warehouse, orders = rewind_warehouse, step(TIMED_ORDERS, name="timed")
    warehouse.sync(orders)
    warehouse.sync(orders, CursorRewind("timed_orders", BACKFILL_START))
    warehouse.shop.execute(f"INSERT INTO timed_orders VALUES (4, {at(4)}, 40)")

    result = warehouse.sync(orders)

    assert result.rows_loaded == {"timed_orders": 1}
    assert warehouse.duplicate_keys("timed_orders") == []


def test_a_rewind_leaves_the_other_table_in_the_step_on_its_saved_cursor(rewind_warehouse):
    warehouse = rewind_warehouse
    both = step(TIMED_ORDERS, TIMED_PAYMENTS, name="timed")
    warehouse.sync(both)
    warehouse.shop.execute(
        "UPDATE timed_orders SET amount = 22 WHERE id = 2",
        "UPDATE timed_payments SET amount = 22 WHERE id = 2",
    )

    result = warehouse.sync(both, CursorRewind("timed_orders", BACKFILL_START))

    assert result.rows_loaded == {"timed_orders": 2, "timed_payments": 0}
    assert warehouse.amounts("timed_payments") == [(1, 10), (2, 20), (3, 30)]
    assert warehouse.saved_cursor(both, "timed_payments") == datetime(2026, 1, 3)


def test_a_rewind_from_an_empty_local_folder_survives_the_restore_from_the_warehouse(
    rewind_warehouse,
):
    warehouse, orders = rewind_warehouse, step(TIMED_ORDERS, name="timed")
    warehouse.sync(orders)
    shutil.rmtree(warehouse.shop.project / ".adops" / "dlt" / "dev")
    warehouse.shop.execute("UPDATE timed_orders SET amount = 22 WHERE id = 2")

    result = warehouse.sync(orders, CursorRewind("timed_orders", BACKFILL_START))

    assert result.rows_loaded == {"timed_orders": 2}
    assert warehouse.amounts("timed_orders") == [(1, 10), (2, 22), (3, 30)]
    assert warehouse.saved_cursor(orders, "timed_orders") == datetime(2026, 1, 3)
    shutil.rmtree(warehouse.shop.project / ".adops" / "dlt" / "dev")
    assert warehouse.sync(orders).rows_loaded == {"timed_orders": 0}


def test_a_rewind_before_any_sync_loads_every_row(shop):
    with_timed_tables(shop)
    orders = step(TIMED_ORDERS, name="timed")

    result = DltSync(
        shop.project,
        "shop",
        environment="dev",
        source_kind="sqlite",
        warehouse_kind="duckdb",
        rewind=CursorRewind("timed_orders", BACKFILL_START),
    ).sync(orders, shop.source, shop.warehouse)

    assert result.rows_loaded == {"timed_orders": 3}


def test_a_rewind_of_a_table_new_to_the_step_loads_every_row(shop):
    with_timed_tables(shop)
    shop.sync(step(TIMED_PAYMENTS, name="timed"))
    both = step(TIMED_ORDERS, TIMED_PAYMENTS, name="timed")

    result = DltSync(
        shop.project,
        "shop",
        environment="dev",
        source_kind="sqlite",
        warehouse_kind="duckdb",
        rewind=CursorRewind("timed_orders", BACKFILL_START),
    ).sync(both, shop.source, shop.warehouse)

    assert result.rows_loaded == {"timed_orders": 3, "timed_payments": 0}


def test_a_rewind_starts_from_the_date_of_a_date_cursor(shop):
    shop.execute(
        "CREATE TABLE dated (id INTEGER PRIMARY KEY, updated_at DATE, amount INTEGER)",
        "INSERT INTO dated VALUES (1, '2026-01-01', 10), (2, '2026-01-02', 20)",
    )
    dated = step({**TIMED_ORDERS, "name": "dated"}, name="dated")
    shop.sync(dated)
    shop.execute("UPDATE dated SET amount = 22 WHERE id = 2")
    late_evening = datetime(2026, 1, 2, 23, tzinfo=timezone(timedelta(hours=2)))

    result = DltSync(
        shop.project,
        "shop",
        environment="dev",
        source_kind="sqlite",
        warehouse_kind="duckdb",
        rewind=CursorRewind("dated", late_evening),
    ).sync(dated, shop.source, shop.warehouse)

    assert result.rows_loaded == {"dated": 1}
    assert shop.warehouse_rows("SELECT amount FROM raw_shop.dated WHERE id = 2") == [(22,)]


@pytest.mark.parametrize(
    "column_type", ["INTEGER", ""], ids=["integer cursor", "cursor of no declared type"]
)
def test_a_rewind_of_a_non_date_cursor_fails_with_a_fixed_message(shop, column_type):
    shop.execute(f"CREATE TABLE plain (id INTEGER PRIMARY KEY, updated_at {column_type})")
    shop.execute("INSERT INTO plain VALUES (1, 5)")
    plain = step({**TIMED_ORDERS, "name": "plain"}, name="plain")
    shop.sync(plain)
    adapter = DltSync(
        shop.project,
        "shop",
        environment="dev",
        source_kind="sqlite",
        warehouse_kind="duckdb",
        rewind=CursorRewind("plain", BACKFILL_START),
    )

    with pytest.raises(SyncFailedError) as raised:
        adapter.sync(plain, shop.source, shop.warehouse)

    assert str(raised.value) == f"plain: {NOT_A_DATE}"
    assert str(shop.project) not in str(raised.value)


SCHEMA_RACE = SchemaUpdateTerminalError("shop", [], RuntimeError("raw_shop already exists"))
OTHER_FAILURE = RuntimeError("disk full")


class ScriptedPipeline:
    """Each run or load ends as scripted: None passes, an exception fails it as dlt would."""

    has_pending_data = True
    pipeline_name = "adops_shop_orders"

    def __init__(self, *outcomes: Exception | None) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[str] = []
        self.last_trace = SimpleNamespace(
            last_normalize_info=SimpleNamespace(row_counts={"orders": 3})
        )

    def run(self, data: object) -> None:
        self._step("run")

    def load(self) -> None:
        self._step("load")

    def _step(self, name: str) -> None:
        self.calls.append(name)
        outcome = self.outcomes.pop(0)
        if outcome is None:
            return
        try:
            raise outcome
        except Exception as cause:
            raise PipelineStepFailed(self, "load", None, cause) from cause


@pytest.mark.parametrize(
    "outcomes, calls",
    [
        ((None,), ["run"]),
        ((SCHEMA_RACE, None), ["run", "load"]),
        ((SCHEMA_RACE, SCHEMA_RACE, None), ["run", "load", "load"]),
    ],
    ids=["no race", "one race", "two races"],
)
def test_a_load_that_lost_a_schema_race_is_loaded_again(outcomes, calls):
    pipeline = ScriptedPipeline(*outcomes)

    assert _run(pipeline, data=[]) == {"orders": 3}
    assert pipeline.calls == calls


@pytest.mark.parametrize(
    "outcomes, calls",
    [
        ((OTHER_FAILURE,), ["run"]),
        ((SCHEMA_RACE, OTHER_FAILURE), ["run", "load"]),
        ((SCHEMA_RACE,) * SCHEMA_RACE_ATTEMPTS, ["run"] + ["load"] * (SCHEMA_RACE_ATTEMPTS - 1)),
    ],
    ids=["another failure", "another failure on the retry", "a race on every attempt"],
)
def test_a_load_failure_that_is_not_a_lost_schema_race_is_raised(outcomes, calls):
    pipeline = ScriptedPipeline(*outcomes)

    with pytest.raises(PipelineStepFailed):
        _run(pipeline, data=[])

    assert pipeline.calls == calls


PII_SALT = "pepper-for-tests"
HEX = re.compile(r"^[0-9a-f]{64}$")
PII_DROPPED = (
    "Dropped an unfinished load: it was read under different pii: settings; "
    "the rows will be read again",
)


def pii_plan(step_name: str, table: str, **columns: str) -> PiiPlan:
    treatments = {column: PiiTreatment(setting) for column, setting in columns.items()}
    return PiiPlan({(step_name, table): treatments}, PII_SALT)


def hmac_hex(value: object) -> str:
    return hmac.new(PII_SALT.encode(), str(value).encode(), hashlib.sha256).hexdigest()


def warehouse_columns(rows: Callable[[str], list[tuple]], schema: str, table: str) -> dict:
    found = rows(
        "SELECT column_name, data_type FROM information_schema.columns "
        f"WHERE table_schema = '{schema}' AND table_name = '{table}'"  # noqa: S608
    )
    return {name: kind.lower() for name, kind in found if not name.startswith("_dlt")}


CUSTOMERS_STEP = step(FULL_REFRESH_CUSTOMERS, name="customers")


def test_a_dropped_sql_column_is_never_created_in_the_warehouse(shop):
    shop.adapter(pii=pii_plan("customers", "customers", email="drop")).sync(
        CUSTOMERS_STEP, shop.source, shop.warehouse
    )

    assert warehouse_columns(shop.warehouse_rows, "raw_shop", "customers") == {"id": "bigint"}
    assert shop.warehouse_rows("SELECT count(*) FROM raw_shop.customers") == [(3,)]


def test_a_hashed_sql_column_holds_only_its_hmac_and_null_stays_null(shop):
    shop.execute("INSERT INTO customers VALUES (4, NULL)")

    shop.adapter(pii=pii_plan("customers", "customers", email="hash")).sync(
        CUSTOMERS_STEP, shop.source, shop.warehouse
    )

    rows = shop.warehouse_rows("SELECT id, email FROM raw_shop.customers ORDER BY id")
    assert rows == [(1, hmac_hex("a@x")), (2, hmac_hex("b@x")), (3, hmac_hex("c@x")), (4, None)]
    assert all(HEX.match(email) for _, email in rows[:3])


def test_a_hashed_integer_sql_column_loads_as_text(shop):
    orders = step({**INCREMENTAL_ORDERS, "mode": "full_refresh", "cursor": None})

    shop.adapter(pii=pii_plan("orders", "orders", amount="hash")).sync(
        orders, shop.source, shop.warehouse
    )

    assert warehouse_columns(shop.warehouse_rows, "raw_shop", "orders")["amount"] == "varchar"
    assert shop.warehouse_rows("SELECT amount FROM raw_shop.orders ORDER BY id") == [
        (hmac_hex(10),),
        (hmac_hex(20),),
        (hmac_hex(30),),
    ]


def test_an_incremental_merge_hashes_every_batch(shop):
    orders, plan = step(INCREMENTAL_ORDERS), pii_plan("orders", "orders", amount="hash")
    shop.adapter(pii=plan).sync(orders, shop.source, shop.warehouse)
    shop.execute(
        "INSERT INTO orders VALUES (4, 4, 40)",
        "UPDATE orders SET amount = 33, updated_at = 5 WHERE id = 3",
    )

    result = shop.adapter(pii=plan).sync(orders, shop.source, shop.warehouse)

    assert result.rows_loaded == {"orders": 2}
    assert warehouse_columns(shop.warehouse_rows, "raw_shop", "orders")["amount"] == "varchar"
    assert shop.warehouse_rows("SELECT id, amount FROM raw_shop.orders ORDER BY id") == [
        (1, hmac_hex(10)),
        (2, hmac_hex(20)),
        (3, hmac_hex(33)),
        (4, hmac_hex(40)),
    ]


def test_a_backfill_hashes_the_rows_it_reloads(rewind_warehouse):
    warehouse, orders = rewind_warehouse, step(TIMED_ORDERS, name="timed")
    plan = pii_plan("timed", "timed_orders", amount="hash")
    warehouse.sync(orders, pii=plan)
    warehouse.shop.execute("UPDATE timed_orders SET amount = 22 WHERE id = 2")

    result = warehouse.sync(orders, CursorRewind("timed_orders", BACKFILL_START), pii=plan)

    assert result.rows_loaded == {"timed_orders": 2}
    assert warehouse.duplicate_keys("timed_orders") == []
    assert warehouse.amounts("timed_orders") == [
        (1, hmac_hex(10)),
        (2, hmac_hex(22)),
        (3, hmac_hex(30)),
    ]


def test_a_hash_is_the_same_in_dev_and_in_a_branch_so_joins_match(shop):
    plan = pii_plan("customers", "customers", email="hash")
    shop.adapter(pii=plan).sync(CUSTOMERS_STEP, shop.source, shop.warehouse)

    shop.adapter("br_x", pii=plan, layout=BRANCH).sync(CUSTOMERS_STEP, shop.source, shop.warehouse)

    dev = shop.warehouse_rows("SELECT id, email FROM raw_shop.customers ORDER BY id")
    branch = shop.warehouse_rows(
        f"SELECT id, email FROM {BRANCH.raw('shop')}.customers ORDER BY id"
    )
    assert dev == branch
    assert dev[0] == (1, hmac_hex("a@x"))


def with_contacts(shop: Shop) -> SyncStep:
    shop.execute(
        "CREATE TABLE contacts (id INTEGER PRIMARY KEY, updated_at INTEGER, email TEXT)",
        "INSERT INTO contacts VALUES (1, 1, 'a@x'), (2, 2, 'b@x')",
    )
    return step({**INCREMENTAL_ORDERS, "name": "contacts"}, name="contacts")


def leave_an_unfinished_pii_load(shop: Shop, contacts: SyncStep, plan: PiiPlan | None) -> None:
    """A killed run's package, extracted under `plan`; None is a package with no marker."""
    adapter = shop.adapter(pii=plan)
    pipeline = adapter._warehouse_pipeline(contacts, shop.warehouse)
    table = contacts.tables[0]
    engine = source_engine("sqlite", shop.source)
    pii = pending_load.NO_TABLE_PII
    if plan is not None:
        treatments = plan.treatments(contacts.name, table.name)
        pii = pending_load._TablePii(treatments, plan.salt, adapter._marker(contacts))
        pending_load._save_marker(pipeline, pii.marker)
    try:
        pipeline.extract(_resource(engine, table, pii))
        pipeline.normalize()
    finally:
        engine.dispose()
    assert pipeline.has_pending_data


def contact_emails(shop: Shop) -> list[tuple]:
    return shop.warehouse_rows("SELECT id, email FROM raw_shop.contacts ORDER BY id")


HASHED_CONTACTS = [(1, hmac_hex("a@x")), (2, hmac_hex("b@x")), (3, hmac_hex("c@x"))]


def test_a_pending_load_from_before_pii_was_added_is_dropped_and_read_again(shop):
    contacts = with_contacts(shop)
    plan = pii_plan("contacts", "contacts", email="hash")
    shop.adapter(pii=plan).sync(contacts, shop.source, shop.warehouse)
    shop.execute("INSERT INTO contacts VALUES (3, 3, 'c@x')")
    leave_an_unfinished_pii_load(shop, contacts, PiiPlan())

    result = shop.adapter(pii=plan).sync(contacts, shop.source, shop.warehouse)

    assert result.notes == PII_DROPPED
    assert result.rows_loaded == {"contacts": 1}
    assert contact_emails(shop) == HASHED_CONTACTS


def test_a_pending_load_left_by_an_older_adops_counts_as_made_with_no_pii(shop):
    contacts = with_contacts(shop)
    shop.adapter().sync(contacts, shop.source, shop.warehouse)
    pipeline_dir = shop.project / ".adops" / "dlt" / "dev" / "adops_shop_contacts"
    (pipeline_dir / pending_load.PII_MARKER_FILE).unlink()
    shop.execute("INSERT INTO contacts VALUES (3, 3, 'c@x')")
    leave_an_unfinished_pii_load(shop, contacts, None)

    result = shop.adapter(pii=pii_plan("contacts", "contacts", email="hash")).sync(
        contacts, shop.source, shop.warehouse
    )

    assert result.notes == PII_DROPPED
    assert shop.warehouse_rows("SELECT email FROM raw_shop.contacts WHERE id = 3") == [
        (hmac_hex("c@x"),)
    ]


def test_a_pending_load_under_the_same_pii_plan_is_replayed(shop):
    contacts = with_contacts(shop)
    plan = pii_plan("contacts", "contacts", email="hash")
    shop.adapter(pii=plan).sync(contacts, shop.source, shop.warehouse)
    shop.execute("INSERT INTO contacts VALUES (3, 3, 'c@x')")
    leave_an_unfinished_pii_load(shop, contacts, plan)

    result = shop.adapter(pii=plan).sync(contacts, shop.source, shop.warehouse)

    assert result.notes == ()
    assert result.rows_loaded == {"contacts": 0}
    assert contact_emails(shop) == HASHED_CONTACTS


def test_a_pending_load_under_another_pii_plan_is_dropped(shop):
    contacts = with_contacts(shop)
    shop.adapter().sync(contacts, shop.source, shop.warehouse)
    shop.execute("INSERT INTO contacts VALUES (3, 3, 'c@x')")
    leave_an_unfinished_pii_load(shop, contacts, pii_plan("contacts", "contacts", email="hash"))

    result = shop.adapter().sync(contacts, shop.source, shop.warehouse)

    assert result.notes == PII_DROPPED
    assert contact_emails(shop) == [(1, "a@x"), (2, "b@x"), (3, "c@x")]


def test_the_salt_is_written_nowhere_under_the_state_folder(shop):
    contacts = with_contacts(shop)
    plan = pii_plan("contacts", "contacts", email="hash")
    shop.adapter(pii=plan).sync(contacts, shop.source, shop.warehouse)
    shop.execute("INSERT INTO contacts VALUES (3, 3, 'c@x')")
    leave_an_unfinished_pii_load(shop, contacts, plan)
    shop.adapter(pii=plan).sync(contacts, shop.source, shop.warehouse)

    state = shop.project / ".adops"
    files = [path for path in state.rglob("*") if path.is_file()]
    assert any(path.name == pending_load.PII_MARKER_FILE for path in files)
    assert not [path for path in files if PII_SALT.encode() in path.read_bytes()]


def test_a_dltsync_without_a_plan_writes_the_empty_plan_marker(shop):
    shop.sync(CUSTOMERS_STEP)

    marker = shop.project / ".adops" / "dlt" / "dev" / "adops_shop_customers"
    assert (marker / pending_load.PII_MARKER_FILE).read_text() == pending_load.NO_PII


def mongo_pii(**columns: str) -> PiiPlan:
    return PiiPlan(
        {
            ("orders", "orders"): {
                key.replace("_dot_", "."): PiiTreatment(v) for key, v in columns.items()
            }
        },
        PII_SALT,
    )


def test_mongo_main_and_child_columns_are_hashed_and_dropped_before_load(mongo_shop):
    mongo_shop.mongo.add("orders", [first_order(email="a@x"), second_order(email=None)])
    plan = mongo_pii(email="hash", qty="drop", orders__items_dot_sku="hash")

    _, result = mongo_shop.run(step(FULL_REFRESH_DOCUMENTS), pii=plan)

    main, child = mongo_shop.column_types("orders"), mongo_shop.column_types("orders__items")
    assert "qty" not in main
    assert main["email"] == WAREHOUSE_TYPES[mongo_shop.kind]["text"]
    assert mongo_shop.rows("SELECT email FROM raw_shop.orders ORDER BY _id") == [
        (hmac_hex("a@x"),),
        (None,),
    ]
    assert child["sku"] == WAREHOUSE_TYPES[mongo_shop.kind]["text"]
    assert mongo_shop.rows(
        "SELECT sku, n FROM raw_shop.orders__items ORDER BY _adops_parent_id, _adops_position_1"
    ) == [(hmac_hex("a"), 1), (hmac_hex("b"), 2), (hmac_hex("c"), None)]
    assert result.child_load_facts == {"orders__items": ChildLoadFacts(3, 0, 0)}


def test_a_hashed_mongo_object_is_hashed_whole_and_never_split_into_columns(duckdb_mongo_shop):
    address = {"street": "Main", "city": "Haifa"}
    duckdb_mongo_shop.mongo.add("orders", [first_order(address=address)])

    duckdb_mongo_shop.run(step(FULL_REFRESH_DOCUMENTS), pii=mongo_pii(address="hash"))

    columns = duckdb_mongo_shop.column_types("orders")
    assert not [column for column in columns if column.startswith("address__")]
    assert duckdb_mongo_shop.rows("SELECT address FROM raw_shop.orders") == [
        (hmac_hex('{"city":"Haifa","street":"Main"}'),)
    ]


def test_a_dropped_mongo_list_makes_no_child_table(duckdb_mongo_shop):
    duckdb_mongo_shop.mongo.add("orders", [first_order(), second_order()])

    _, result = duckdb_mongo_shop.run(step(FULL_REFRESH_DOCUMENTS), pii=mongo_pii(items="drop"))

    tables = duckdb_mongo_shop.rows(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'raw_shop'"
    )
    assert ("orders__items",) not in tables
    assert result.child_load_facts == {}


def test_a_mongo_field_hashed_after_it_loaded_as_bigint_gets_no_variant_column(mongo_shop):
    mongo_shop.mongo.add("orders", [first_order()])
    mongo_shop.run(step(FULL_REFRESH_DOCUMENTS))
    mongo_shop.mongo.add("orders", [first_order()])

    with pytest.raises(SyncFailedError, match="load failed"):
        mongo_shop.run(step(FULL_REFRESH_DOCUMENTS), pii=mongo_pii(qty="hash"))

    assert "qty__v_text" not in mongo_shop.column_types("orders")
    assert mongo_shop.column_types("orders")["qty"] == "bigint"


def test_a_mongo_field_hashed_after_a_reset_loads_as_text_with_no_variant_column(mongo_shop):
    mongo_shop.mongo.add("orders", [first_order()])
    mongo_shop.run(step(FULL_REFRESH_DOCUMENTS))
    mongo_shop.mongo.add("orders", [first_order()])

    mongo_shop.adapter().drop_tables_for_reload(
        step(FULL_REFRESH_DOCUMENTS), ("orders",), mongo_shop.warehouse
    )
    mongo_shop.run(step(FULL_REFRESH_DOCUMENTS), pii=mongo_pii(qty="hash"))

    assert "qty__v_text" not in mongo_shop.column_types("orders")
    assert mongo_shop.column_types("orders")["qty"] == "varchar"
    assert mongo_shop.rows("SELECT qty FROM raw_shop.orders") == [(hmac_hex(3),)]


def test_a_hashed_mongo_field_of_mixed_types_loads_as_text(duckdb_mongo_shop):
    duckdb_mongo_shop.mongo.add("orders", [first_order(code=7), second_order(code="x7")])

    duckdb_mongo_shop.run(step(FULL_REFRESH_DOCUMENTS), pii=mongo_pii(code="hash"))

    assert duckdb_mongo_shop.column_types("orders")["code"] == "varchar"
    assert duckdb_mongo_shop.rows("SELECT code FROM raw_shop.orders ORDER BY _id") == [
        (hmac_hex(7),),
        (hmac_hex("x7"),),
    ]


def at_x(pattern: str = "@x") -> Redaction:
    return Redaction((("at_x", RedactionRule(pattern=pattern)),))


def redact_plan(step_name: str, table: str, **columns: Redaction) -> PiiPlan:
    return PiiPlan({(step_name, table): columns})


def test_a_redacted_sql_column_loads_with_its_matches_replaced_as_text(shop):
    shop.execute("INSERT INTO customers VALUES (4, NULL)")

    shop.adapter(pii=redact_plan("customers", "customers", email=at_x())).sync(
        CUSTOMERS_STEP, shop.source, shop.warehouse
    )

    assert shop.warehouse_rows("SELECT id, email FROM raw_shop.customers ORDER BY id") == [
        (1, "a<at_x>"),
        (2, "b<at_x>"),
        (3, "c<at_x>"),
        (4, None),
    ]
    assert warehouse_columns(shop.warehouse_rows, "raw_shop", "customers")["email"] == "varchar"


def test_a_redacted_mongo_child_column_loads_with_its_matches_replaced(duckdb_mongo_shop):
    duckdb_mongo_shop.mongo.add(
        "orders",
        [first_order(items=[{"sku": "mail a@b.io", "n": 1}], note="from c@d.io", qty=4)],
    )
    email = resolve(["email"], BUILTIN_RULES)
    plan = redact_plan("orders", "orders", note=email, qty=email, **{"orders__items.sku": email})

    duckdb_mongo_shop.run(step(FULL_REFRESH_DOCUMENTS), pii=plan)

    assert duckdb_mongo_shop.rows("SELECT note, qty FROM raw_shop.orders") == [("from <email>", 4)]
    assert duckdb_mongo_shop.rows("SELECT sku FROM raw_shop.orders__items") == [("mail <email>",)]


def test_a_pending_load_read_under_an_older_redaction_rule_is_dropped(shop):
    contacts = with_contacts(shop)
    old = redact_plan("contacts", "contacts", email=at_x("@"))
    new = redact_plan("contacts", "contacts", email=at_x())
    shop.adapter(pii=new).sync(contacts, shop.source, shop.warehouse)
    shop.execute("INSERT INTO contacts VALUES (3, 3, 'c@x')")
    leave_an_unfinished_pii_load(shop, contacts, old)

    result = shop.adapter(pii=new).sync(contacts, shop.source, shop.warehouse)

    assert result.notes == PII_DROPPED
    assert contact_emails(shop) == [(1, "a<at_x>"), (2, "b<at_x>"), (3, "c<at_x>")]


SECRET_VALUE = "c@x"


def time_out_on_every_value(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(value, rules, salt):
        raise RuleTimedOut(rules[0][0])

    monkeypatch.setattr("adops.infrastructure.pii_rows.redact", slow)


def assert_names_rule_never_value(error: SyncFailedError, where: str) -> None:
    assert str(error) == f"{where}: Redaction Rule at_x ran past its time limit on one value"
    chained: BaseException | None = error
    while chained is not None:
        assert SECRET_VALUE not in str(chained)
        chained = chained.__cause__ or chained.__context__


def test_a_sql_rule_timeout_wrapped_by_dlt_fails_the_step_naming_the_rule_not_the_value(
    shop, monkeypatch
):
    time_out_on_every_value(monkeypatch)

    with pytest.raises(SyncFailedError) as raised:
        shop.adapter(pii=redact_plan("customers", "customers", email=at_x())).sync(
            CUSTOMERS_STEP, shop.source, shop.warehouse
        )

    assert_names_rule_never_value(raised.value, "Pipeline shop, Step customers, table customers")


def test_a_mongo_rule_timeout_fails_the_step_naming_the_rule_not_the_value(
    duckdb_mongo_shop, monkeypatch
):
    duckdb_mongo_shop.mongo.add("orders", [first_order(note=SECRET_VALUE)])
    time_out_on_every_value(monkeypatch)

    with pytest.raises(SyncFailedError) as raised:
        duckdb_mongo_shop.run(
            step(FULL_REFRESH_DOCUMENTS), pii=redact_plan("orders", "orders", note=at_x())
        )

    assert_names_rule_never_value(raised.value, "Pipeline shop, Step orders, table orders")


def test_a_rule_timeout_is_found_two_wrappers_deep_and_its_wrappers_text_is_not_kept(shop):
    def wrapped_twice() -> None:
        try:
            try:
                raise RuleTimedOut("at_x")
            except RuleTimedOut as timed_out:
                raise ValueError(f"row failed on {SECRET_VALUE}") from timed_out
        except ValueError as inner:
            raise RuntimeError(f"extract failed: {SECRET_VALUE}") from inner

    adapter = shop.adapter()
    table = CUSTOMERS_STEP.tables[0]

    with pytest.raises(SyncFailedError) as raised:
        adapter._guarded(CUSTOMERS_STEP, table, "load failed", wrapped_twice)

    assert_names_rule_never_value(raised.value, "Pipeline shop, Step customers, table customers")


def test_a_cause_chain_that_loops_ends_the_search_as_an_ordinary_load_failure(shop):
    def looping() -> None:
        first, second = ValueError(SECRET_VALUE), ValueError("again")
        first.__context__, second.__context__ = second, first
        raise first

    with pytest.raises(SyncFailedError) as raised:
        shop.adapter()._guarded(CUSTOMERS_STEP, CUSTOMERS_STEP.tables[0], "load failed", looping)

    assert str(raised.value) == "Pipeline shop, Step customers, table customers: load failed"


class CountingReloads:
    def __init__(self, sync: DltSync) -> None:
        self.inner = sync
        self.reloads: list[tuple[str, ...]] = []

    def __getattr__(self, name: str) -> object:
        return getattr(self.inner, name)

    def drop_tables_for_reload(self, sync_step, tables, warehouse):
        self.reloads.append(tuple(tables))
        return self.inner.drop_tables_for_reload(sync_step, tables, warehouse)


def test_hashing_a_text_column_already_loaded_raw_reloads_it_once_with_no_raw_value_left(shop):
    contacts = with_contacts(shop)
    hashed = contacts.model_copy(
        update={"tables": [contacts.tables[0].model_copy(update={"pii": {"email": "hash"}})]}
    )
    store = WarehouseSnapshotStore(shop.project, "duckdb", environment="dev")

    def run(sync_step: SyncStep, plan: PiiPlan | None) -> CountingReloads:
        sync = CountingReloads(shop.adapter(pii=plan))
        PlannedStep(sync_step, shop.source, shop.warehouse, "shop", store, FixedNow())(sync)
        return sync

    raw = run(contacts, None)
    shop.execute("INSERT INTO contacts VALUES (3, 3, 'c@x')")
    plan = pii_plan("contacts", "contacts", email="hash")
    tightened = run(hashed, plan)
    third = run(hashed, plan)

    assert raw.reloads == []
    assert tightened.reloads == [("contacts",)]
    assert third.reloads == []
    assert shop.warehouse_rows("SELECT id, email FROM raw_shop.contacts ORDER BY id") == [
        (1, hmac_hex("a@x")),
        (2, hmac_hex("b@x")),
        (3, hmac_hex("c@x")),
    ]
