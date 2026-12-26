"""Accepted column type changes of SQL tables, on both load paths and both Warehouses.

The Source is a real Postgres, because SQLite declares no usable decimal sizes.
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import pytest

from adops.application.pii_plan import PiiPlan
from adops.application.ports import ResolvedConnection, ResolvedDuckDb
from adops.application.run_pipeline import SyncFailedError
from adops.domain.pii import PiiTreatment
from adops.domain.pipeline import SyncStep
from adops.domain.redaction import BUILTIN_RULES, Redaction, resolve
from adops.infrastructure.dlt_sync import DltSync
from adops.infrastructure.pending_load import NO_TABLE_PII, _TablePii
from adops.infrastructure.raw_tables import ColumnType, visible_types
from adops.infrastructure.sql_table_load import _load_beside, _resource
from adops.infrastructure.warehouse_connections import source_engine, warehouse_client

FULL_REFRESH: dict[str, object] = {"name": "orders", "mode": "full_refresh", "primary_key": "id"}
INCREMENTAL = {**FULL_REFRESH, "mode": "incremental", "cursor": "seq"}
SALT = "pepper-for-retype-tests"
DIRECT, STAGED = "direct", "staged"
CHANGED_TYPES_NOTE = (
    "Dropped an unfinished load for orders: a column type changed since the table was loaded; "
    "the rows will be read again"
)


@dataclass
class Shop:
    project: Path
    kind: str
    warehouse: ResolvedDuckDb | ResolvedConnection
    rows: Callable[[str], list[tuple]]
    warehouse_execute: Callable[..., None]
    source: ResolvedConnection
    execute: Callable[..., None]

    def adapter(self, pii: PiiPlan | None = None) -> DltSync:
        return DltSync(
            self.project,
            "shop",
            environment="dev",
            source_kind="postgres",
            warehouse_kind=self.kind,
            pii=pii,
        )

    def replace_source(self, columns: str, *rows: str) -> None:
        inserts = [f"INSERT INTO orders VALUES ({row})" for row in rows]
        self.execute("DROP TABLE IF EXISTS orders", f"CREATE TABLE orders ({columns})", *inserts)

    def run(
        self,
        path: str = DIRECT,
        table: dict[str, object] = FULL_REFRESH,
        pii: PiiPlan | None = None,
    ):
        adapter, sync_step = self.adapter(pii), step(table)
        staged = frozenset({"orders"}) if path == STAGED else frozenset()
        result = adapter.sync(sync_step, self.source, self.warehouse, staged)
        adapter.swap(sync_step, self.warehouse, staged)
        return result

    def visible(self) -> Mapping[str, ColumnType]:
        pipeline = self.adapter()._warehouse_pipeline(step(FULL_REFRESH), self.warehouse)
        with warehouse_client(pipeline) as client:
            return visible_types(client, ["orders"])["orders"]

    def columns(self) -> set[str]:
        found = self.rows(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'raw_shop' AND table_name = 'orders'"
        )
        return {name for (name,) in found if not name.startswith("_dlt")}

    def orders(self, columns: str) -> list[tuple]:
        return self.rows(f"SELECT {columns} FROM raw_shop.orders ORDER BY 1")


def step(table: dict[str, object]) -> SyncStep:
    return SyncStep.model_validate({"name": "orders", "source": "shop", "tables": [table]})


@pytest.fixture(params=["duckdb", "postgres"])
def shop(request, tmp_path: Path, postgres_warehouse) -> Shop:
    source, execute = postgres_warehouse.connection, postgres_warehouse.execute
    if request.param == "postgres":
        return Shop(tmp_path, "postgres", source, postgres_warehouse.rows, execute, source, execute)
    path = tmp_path / "warehouse.duckdb"

    def rows(query: str) -> list[tuple]:
        with duckdb.connect(str(path)) as connection:
            return connection.execute(query).fetchall()

    def warehouse_execute(*statements: str) -> None:
        with duckdb.connect(str(path)) as connection:
            for statement in statements:
                connection.execute(statement)

    warehouse = ResolvedDuckDb(str(path))
    return Shop(tmp_path, "duckdb", warehouse, rows, warehouse_execute, source, execute)


@pytest.fixture(params=[DIRECT, STAGED])
def path(request) -> str:
    return request.param


@pytest.mark.parametrize("value", ["10 EUR", "12"])
def test_a_retyped_column_loads_beside_the_old_one_on_every_later_run(shop, path, value):
    shop.replace_source("id bigint PRIMARY KEY, amount bigint NOT NULL", "1, 10")
    shop.run(path)
    shop.replace_source("id bigint PRIMARY KEY, amount text NOT NULL", f"1, '{value}'")

    for _ in range(3):
        shop.run(path)

        assert shop.orders("id, amount, amount__v_text") == [(1, None, value)]
        assert shop.columns() == {"id", "amount", "amount__v_text"}


def test_a_column_back_at_its_old_type_fills_the_old_column_again(shop, path):
    shop.replace_source("id bigint PRIMARY KEY, amount bigint", "1, 10")
    shop.run(path)
    shop.replace_source("id bigint PRIMARY KEY, amount text", "1, '10 EUR'")
    shop.run(path)
    shop.replace_source("id bigint PRIMARY KEY, amount bigint", "1, 11")

    shop.run(path)

    assert shop.orders("id, amount, amount__v_text") == [(1, 11, None)]
    assert shop.columns() == {"id", "amount", "amount__v_text"}


@pytest.mark.parametrize(("first", "then"), [(DIRECT, STAGED), (STAGED, DIRECT)])
def test_a_retype_is_seen_by_the_other_load_path(shop, first, then):
    shop.replace_source("id bigint PRIMARY KEY, amount bigint NOT NULL", "1, 10")
    shop.run(first)
    shop.replace_source("id bigint PRIMARY KEY, amount text NOT NULL", "1, '10 EUR'")

    for path in (then, first, then):
        shop.run(path)

        assert shop.orders("id, amount, amount__v_text") == [(1, None, "10 EUR")]
        assert shop.columns() == {"id", "amount", "amount__v_text"}


def test_an_incremental_table_keeps_old_values_and_loads_new_ones_beside_them(shop):
    columns = "id bigint PRIMARY KEY, seq bigint NOT NULL, amount {} NOT NULL"
    shop.replace_source(columns.format("bigint"), "1, 1, 10", "2, 2, 20")
    shop.run(table=INCREMENTAL)
    shop.execute("INSERT INTO orders VALUES (3, 3, 30)")
    shop.run(table=INCREMENTAL)
    shop.execute(
        "ALTER TABLE orders ALTER COLUMN amount TYPE text",
        "INSERT INTO orders VALUES (4, 4, '40 EUR')",
    )

    changed = shop.run(table=INCREMENTAL)
    shop.execute("INSERT INTO orders VALUES (5, 5, '50')")
    later = shop.run(table=INCREMENTAL)

    assert shop.orders("id, amount, amount__v_text") == [
        (1, 10, None),
        (2, 20, None),
        (3, 30, None),
        (4, None, "40 EUR"),
        (5, None, "50"),
    ]
    assert (changed.rows_loaded, later.rows_loaded) == ({"orders": 1}, {"orders": 1})
    assert changed.load_facts["orders"].cursor_max_after == 4
    assert later.load_facts["orders"].cursor_max_after == 5


def test_a_retyped_column_is_found_under_its_normalized_name(shop, path):
    columns = 'id bigint PRIMARY KEY, "OrderAmount" {0} NOT NULL, unit__price {0} NOT NULL'
    shop.replace_source(columns.format("bigint"), "1, 10, 20")
    shop.run(path)
    shop.replace_source(columns.format("text"), "1, 'ten', 'twenty'")

    shop.run(path)

    assert shop.orders("order_amount, order_amount__v_text, unit__price, unit__price__v_text") == [
        (None, "ten", None, "twenty")
    ]


# Columns whose type did not change

EVERY_TYPE = {
    "words": ("text", "'a'"),
    "short_words": ("varchar(20)", "'b'"),
    "small": ("smallint", "1"),
    "normal": ("integer", "2"),
    "big": ("bigint", "3"),
    "ratio": ("double precision", "0.5"),
    "price": ("numeric(12,2)", "1.25"),
    "loose": ("numeric", "1.5"),
    "whole": ("numeric(38,0)", "12345678901234567890"),
    "paid": ("boolean", "true"),
    "seen_at": ("timestamptz", "'2026-01-02 03:04:05+00'"),
    "local_at": ("timestamp", "'2026-01-02 03:04:05'"),
    "day": ("date", "'2026-01-02'"),
    "clock": ("time", "'03:04:05'"),
    "blob": ("bytea", "'\\x01'"),
    "extra": ("jsonb", """'{"a": 1}'"""),
    "old_json": ("json", """'{"a": 1}'"""),
    '"MixedCase"': ("text", "'c'"),
}


@pytest.mark.parametrize("first", [DIRECT, STAGED])
@pytest.mark.parametrize("then", [DIRECT, STAGED])
def test_no_unchanged_column_of_any_type_gets_an_extra_column(shop, first, then):
    columns = ", ".join(f"{name} {kind}" for name, (kind, _) in EVERY_TYPE.items())
    values = ", ".join(value for _, value in EVERY_TYPE.values())
    shop.replace_source(f"id bigint PRIMARY KEY, {columns}", f"1, {values}")
    shop.run(first)
    names = shop.columns()

    for path in (then, first, then):
        shop.run(path)

    assert len(names) == len(EVERY_TYPE) + 1
    assert shop.columns() == names
    assert not [name for name in names if "__v_" in name]
    assert shop.orders("id, whole, price") == [
        (1, Decimal("12345678901234567890"), Decimal("1.25"))
    ]


def test_a_warehouse_type_dlt_does_not_know_gets_no_extra_column(shop):
    code = "'00000000-0000-0000-0000-000000000001'"
    shop.replace_source("id bigint PRIMARY KEY, code text", f"1, {code}")
    table = "(id bigint, code uuid, _dlt_load_id varchar NOT NULL, _dlt_id varchar NOT NULL)"
    schemas = ("raw_shop", "raw_shop_staging")
    shop.warehouse_execute(
        *(f"CREATE SCHEMA {schema}" for schema in schemas),
        *(f"CREATE TABLE {schema}.orders {table}" for schema in schemas),
    )

    shop.run()

    assert shop.columns() == {"id", "code"}
    assert [str(code) for (code,) in shop.orders("code")] == [
        "00000000-0000-0000-0000-000000000001"
    ]


# Decimal sizes


@pytest.mark.parametrize(
    ("grown", "value"), [("12,2", "1234567890.12"), ("8,4", "12.3456"), ("6,4", "12.3456")]
)
def test_a_decimal_that_grew_keeps_its_exact_value_in_an_extra_column(shop, path, grown, value):
    shop.replace_source("id bigint PRIMARY KEY, price numeric(6,2) NOT NULL", "1, 1.25")
    shop.run(path)
    shop.replace_source(f"id bigint PRIMARY KEY, price numeric({grown}) NOT NULL", f"1, {value}")
    shop.run(path)
    assert shop.orders("price, price__v_decimal") == [(None, Decimal(value))]

    shop.replace_source("id bigint PRIMARY KEY, price numeric(14,2)", "1, 123456789012.34")
    shop.run(path)

    assert shop.orders("price, price__v_decimal") == [(None, Decimal("123456789012.34"))]
    assert shop.columns() == {"id", "price", "price__v_decimal"}


@pytest.mark.parametrize("size", ["(5,1)", "(6,2)", ""])
def test_a_decimal_that_shrank_or_declares_no_size_gets_no_extra_column(shop, path, size):
    shop.replace_source("id bigint PRIMARY KEY, price numeric(6,2)", "1, 1.25")
    shop.run(path)
    shop.replace_source(f"id bigint PRIMARY KEY, price numeric{size}", "1, 2.5")

    shop.run(path)

    assert shop.columns() == {"id", "price"}
    assert shop.orders("price") == [(Decimal("2.5"),)]


def test_an_extra_decimal_column_takes_the_sources_size_when_the_default_is_too_small(shop, path):
    shop.replace_source("id bigint PRIMARY KEY, price numeric(6,2)", "1, 1.25")
    shop.run(path)
    shop.replace_source("id bigint PRIMARY KEY, price numeric(20,12)", "1, 1.123456789012")

    for _ in range(2):
        shop.run(path)

        assert shop.orders("price, price__v_decimal") == [(None, Decimal("1.123456789012"))]


def test_a_decimal_outgrowing_its_extra_column_fails_and_rounds_nothing(shop, path):
    shop.replace_source("id bigint PRIMARY KEY, price numeric(6,2)", "1, 1.25")
    shop.run(path)
    shop.replace_source("id bigint PRIMARY KEY, price numeric(12,2)", "1, 1000000.25")
    shop.run(path)
    shop.replace_source("id bigint PRIMARY KEY, price numeric(20,12)", "1, 1.123456789012")

    with pytest.raises(SyncFailedError) as raised:
        shop.run(path)

    assert str(raised.value) == (
        "Pipeline shop, Step orders, table orders: column price is now decimal(20,12) in the "
        "Source, which does not fit its loaded column price__v_decimal, decimal(38,9)"
    )
    assert shop.orders("price, price__v_decimal") == [(None, Decimal("1000000.25"))]


@pytest.mark.parametrize(
    ("old", "value"),
    [("bigint", "10"), ("timestamp", "'2026-01-02'"), ("timestamptz", "'2026-01-02'")],
)
def test_the_kept_old_column_takes_nothing_of_the_new_decimal_size(shop, path, old, value):
    shop.replace_source(f"id bigint PRIMARY KEY, amount {old} NOT NULL", f"1, {value}")
    shop.run(path)
    shop.replace_source("id bigint PRIMARY KEY, amount numeric(20,0) NOT NULL", "1, 77")

    shop.run(path)

    assert shop.orders("amount, amount__v_decimal") == [(None, Decimal(77))]


# Primary keys


def test_a_retyped_key_that_fits_keeps_its_own_column(shop):
    shop.replace_source('"OrderId" bigint PRIMARY KEY, amount bigint', "11, 1")
    keyed = {**FULL_REFRESH, "primary_key": "OrderId"}
    shop.run(table=keyed)
    shop.replace_source('"OrderId" text PRIMARY KEY, amount bigint', "'12', 2")

    result = shop.run(table=keyed)

    assert shop.columns() == {"order_id", "amount"}
    assert shop.orders("order_id, amount") == [(12, 2)]
    assert result.load_facts["orders"].null_keys == 0


def test_a_retyped_key_that_does_not_fit_fails_the_step(shop, path):
    shop.replace_source("id bigint PRIMARY KEY, amount bigint", "11, 1")
    shop.run(path)
    shop.replace_source("id text PRIMARY KEY, amount bigint", "'A-12', 2")

    with pytest.raises(SyncFailedError):
        shop.run(path)

    assert shop.columns() == {"id", "amount"}
    if path == STAGED:
        assert shop.orders("id, amount") == [(11, 1)]


# Columns under pii:


def pii_plan(**columns: PiiTreatment | Redaction) -> PiiPlan:
    return PiiPlan({("orders", "orders"): columns}, SALT)


def test_a_hashed_or_dropped_column_whose_source_type_changed_gets_no_extra_column(shop, path):
    plan = pii_plan(phone=PiiTreatment.HASH, email=PiiTreatment.DROP)
    shop.replace_source("id bigint PRIMARY KEY, phone bigint, email bigint", "1, 555, 9")
    shop.run(path, pii=plan)
    shop.replace_source("id bigint PRIMARY KEY, phone text, email text", "1, '555', 'a@b.io'")

    shop.run(path, pii=plan)

    assert shop.columns() == {"id", "phone"}
    [(phone,)] = shop.orders("phone")
    assert re.fullmatch("[0-9a-f]{64}", phone)


def test_a_column_loaded_as_a_number_and_now_hashed_gets_no_extra_column(shop):
    shop.replace_source("id bigint PRIMARY KEY, phone bigint", "1, 555")
    shop.run()
    engine = source_engine("postgres", shop.source)
    try:
        table = step(FULL_REFRESH).tables[0]
        pii = _TablePii({"phone": PiiTreatment.HASH}, SALT, "")
        resource = _resource(engine, table, pii)
        retyped = _load_beside(resource, table, pii, shop.visible())
    finally:
        engine.dispose()

    assert retyped == {}
    assert set(resource.columns) == {"id", "phone"}


def test_a_redacted_column_that_changed_type_stores_only_redacted_text_beside(shop, path):
    plan = pii_plan(note=resolve(["email"], BUILTIN_RULES))
    shop.replace_source("id bigint PRIMARY KEY, note bigint", "1, 5")
    shop.run(path, pii=plan)
    shop.replace_source("id bigint PRIMARY KEY, note text", "1, 'mail a@b.io'")

    shop.run(path, pii=plan)

    assert shop.orders("note, note__v_text") == [(None, "mail <email>")]


# A load left unfinished by the type change


def leave_a_failed_load(shop: Shop, table: dict[str, object]) -> None:
    """What a version without extra columns left behind: the new type aimed at the old column."""
    pipeline = shop.adapter()._warehouse_pipeline(step(table), shop.warehouse)
    engine = source_engine("postgres", shop.source)
    try:
        pipeline.extract(_resource(engine, step(table).tables[0]))
        pipeline.normalize()
    finally:
        engine.dispose()
    with pytest.raises(Exception, match="Pipeline execution failed"):
        pipeline.load()
    assert pipeline.has_pending_data


@pytest.mark.parametrize("table", [FULL_REFRESH, INCREMENTAL], ids=["full_refresh", "incremental"])
def test_a_load_that_failed_on_a_type_change_does_not_block_the_next_run(shop, table):
    shop.replace_source("id bigint PRIMARY KEY, seq bigint, amount bigint", "1, 1, 10")
    shop.run(table=table)
    shop.execute(
        "ALTER TABLE orders ALTER COLUMN amount TYPE text",
        "INSERT INTO orders VALUES (2, 2, '20 EUR'), (3, 3, '30')",
    )
    leave_a_failed_load(shop, table)

    result = shop.run(table=table)
    again = shop.run(table=table)

    assert result.notes == (CHANGED_TYPES_NOTE,)
    assert again.notes == ()
    first = (1, 10, None) if table is INCREMENTAL else (1, None, "10")
    assert shop.orders("id, amount, amount__v_text") == [
        first,
        (2, None, "20 EUR"),
        (3, None, "30"),
    ]


def test_a_killed_load_already_aimed_at_the_extra_column_is_replayed(shop):
    shop.replace_source("id bigint PRIMARY KEY, seq bigint, amount bigint", "1, 1, 10")
    shop.run(table=INCREMENTAL)
    shop.execute(
        "ALTER TABLE orders ALTER COLUMN amount TYPE text",
        "INSERT INTO orders VALUES (2, 2, '20 EUR')",
    )
    pipeline = shop.adapter()._warehouse_pipeline(step(INCREMENTAL), shop.warehouse)
    engine = source_engine("postgres", shop.source)
    try:
        table = step(INCREMENTAL).tables[0]
        resource = _resource(engine, table)
        assert _load_beside(resource, table, NO_TABLE_PII, shop.visible()) == {
            "amount": "amount__v_text"
        }
        pipeline.extract(resource)
        pipeline.normalize()
    finally:
        engine.dispose()

    result = shop.run(table=INCREMENTAL)

    assert result.notes == ()
    assert shop.orders("id, amount, amount__v_text") == [(1, 10, None), (2, None, "20 EUR")]


# Declared Checks


def test_declared_checks_judge_the_old_column_after_a_type_change(shop, path):
    checks: list[Any] = [
        {"type": "not_null", "column": "amount"},
        {"type": "accepted_values", "column": "amount", "values": [10]},
    ]
    checked = {**FULL_REFRESH, "checks": checks}
    shop.replace_source("id bigint PRIMARY KEY, amount bigint", "1, 10")
    shop.run(path, checked)
    shop.replace_source("id bigint PRIMARY KEY, amount text", "1, 'not accepted'")

    facts = shop.run(path, checked).load_facts["orders"]

    assert facts.null_counts == {"amount": 1}
    assert facts.unexpected_value_counts == {"amount": 0}


# The cursor column itself


def test_a_retyped_cursor_is_measured_where_its_new_values_load(shop):
    shop.replace_source("id bigint PRIMARY KEY, seq bigint", "1, 1", "2, 2", "3, 3")
    shop.run(table=INCREMENTAL)
    shop.execute(
        "ALTER TABLE orders ALTER COLUMN seq TYPE numeric(20,4)",
        "UPDATE orders SET seq = 4 WHERE id = 3",
        "INSERT INTO orders VALUES (5, 5)",
    )

    first = shop.run(table=INCREMENTAL).load_facts["orders"]
    shop.execute("INSERT INTO orders VALUES (6, 6.5)")
    second = shop.run(table=INCREMENTAL).load_facts["orders"]

    assert (first.cursor_max_before, first.cursor_max_after) == (None, 5)
    assert (second.cursor_max_before, second.cursor_max_after) == (5, Decimal("6.5"))
    assert shop.orders("id, seq, seq__v_decimal") == [
        (1, 1, None),
        (2, 2, None),
        (3, None, 4),
        (5, None, 5),
        (6, None, Decimal("6.5")),
    ]


def test_a_retyped_column_that_is_not_the_cursor_leaves_the_cursor_measured_as_before(shop):
    shop.replace_source("id bigint PRIMARY KEY, seq bigint, amount bigint", "1, 1, 10")
    shop.run(table=INCREMENTAL)
    shop.execute(
        "ALTER TABLE orders ALTER COLUMN amount TYPE text",
        "INSERT INTO orders VALUES (2, 2, '20 EUR')",
    )

    facts = shop.run(table=INCREMENTAL).load_facts["orders"]

    assert (facts.cursor_max_before, facts.cursor_max_after) == (1, 2)


def test_a_check_moved_to_the_extra_column_is_measured_there(shop, path):
    shop.replace_source("id bigint PRIMARY KEY, amount bigint", "1, 10")
    shop.run(path)
    shop.replace_source("id bigint PRIMARY KEY, amount text", "1, '10 EUR'", "2, NULL")
    checks = [{"type": "not_null", "column": "amount__v_text"}]

    facts = shop.run(path, {**FULL_REFRESH, "checks": checks}).load_facts["orders"]

    assert facts.null_counts == {"amount__v_text": 1}


def test_a_key_with_a_double_underscore_is_not_confused_with_its_single_underscore_twin(shop):
    shop.replace_source("order__id bigint PRIMARY KEY, order_id bigint", "1, NULL", "2, NULL")

    facts = shop.run(table={**FULL_REFRESH, "primary_key": "order__id"}).load_facts["orders"]

    assert (facts.null_keys, facts.duplicate_keys) == (0, 0)
