"""Heavy Full Refresh reads on real Sources load into a Staging Copy and reach the visible table
through one Swap, with a Heavy Limit of two rows so the three seeded orders are heavy.

Heavy collections load in Batches of two through one cursor (the `mongo_batches` seam).
"""

import hashlib
import hmac
import re
from decimal import Decimal
from typing import Any

import pytest
from conftest import (
    PII_SALT,
    SOURCE,
    SQL_DIALECTS,
    FixedFreeSpace,
    ProjectOnDisk,
    SourceDatabase,
)
from dialects.sql import create_typed_table, execute

from adops.application.ports import RunResult, StepReport, StepStatus
from adops.infrastructure import staging_load

LIMIT = {"rows": 2}
STAGE = "stage"
SEEDED_AMOUNTS = [(10,), (20,), (30,)]
LATER_ORDERS = (
    (4, "2026-01-04 10:00:00", 40),
    (5, "2026-01-05 10:00:00", 50),
    (6, "2026-01-06 10:00:00", 60),
)
ALL_AMOUNTS = [*SEEDED_AMOUNTS, (40,), (50,), (60,)]
ITEMS = [{"sku": "a", "qty": 1}, {"sku": "b", "qty": 2}]
FAILING_CHECK = {"type": "min_rows", "count": 100}
NO_FREE_DISK = re.compile(
    r"Step sync_orders: not enough free disk to read orders: needs \S+ (?:bytes|KB|MB) "
    r"\(1\.5 x \S+ (?:bytes|KB|MB) Source size\), 0 bytes free; yesterday's table is kept"
)


def orders(source: SourceDatabase, **table: Any) -> dict[str, Any]:
    key = source.dialect.PRIMARY_KEY
    spec = {"name": "orders", "mode": "full_refresh", "primary_key": key, **table}
    return {"name": "sync_orders", "source": SOURCE, "tables": [spec]}


@pytest.fixture
def swaps(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """The tables of every Swap, so a table wrongly judged light fails the test."""
    done: list[tuple[str, ...]] = []
    swap = staging_load.swap

    def recorded(client: Any, visible: str, staging: str, tables: Any) -> None:
        swap(client, visible, staging, tables)
        done.append(tuple(tables))

    monkeypatch.setattr(staging_load, "swap", recorded)
    return done


@pytest.fixture
def heavy_project(
    source: SourceDatabase, project_on_disk: ProjectOnDisk, mongo_batches: list[int]
) -> ProjectOnDisk:
    source.dialect.create_tables(source.connection)
    if source.kind == "mongodb":
        source.dialect.set_items(source.connection, 1, ITEMS)
    source.dialect.refresh_statistics(source.connection, "orders")
    return project_on_disk


def run(project: ProjectOnDisk, step: dict[str, Any], **options: Any) -> StepReport:
    result: RunResult = project.run(step, environment=STAGE, heavy_limit=LIMIT, **options)
    [report] = result.steps
    return report


def swapped(source: SourceDatabase) -> list[tuple[str, ...]]:
    """A collection's Child tables are swapped in the same transaction as the collection."""
    return [("orders", "orders__items")] if source.kind == "mongodb" else [("orders",)]


def amounts(project: ProjectOnDisk) -> list[tuple[Any, ...]]:
    return project.rows(STAGE, "orders", "amount")


def items(project: ProjectOnDisk) -> list[tuple[Any, ...]]:
    return project.rows(STAGE, "orders__items", "sku", "qty")


def staging_schemas(project: ProjectOnDisk) -> list[tuple[Any, ...]]:
    return project.query(
        STAGE,
        "SELECT schema_name FROM information_schema.schemata WHERE schema_name LIKE 'heavy_%'",
    )


def add_later_orders(source: SourceDatabase) -> None:
    source.dialect.insert_orders(source.connection, *LATER_ORDERS)
    source.dialect.refresh_statistics(source.connection, "orders")


def loaded(source: SourceDatabase, project: ProjectOnDisk, swaps: list, mongo_batches: list):
    """The first run: a heavy read swapped in, its Staging Copy dropped."""
    report = run(project, orders(source))
    assert report.status is StepStatus.PASSED, report.error
    assert swaps == swapped(source)
    assert amounts(project) == SEEDED_AMOUNTS
    assert staging_schemas(project) == []
    if source.kind == "mongodb":
        assert items(project) == [("a", 1), ("b", 2)]
        assert mongo_batches == [2, 1]
    swaps.clear()
    mongo_batches.clear()


def test_a_heavy_full_refresh_replaces_the_visible_table_through_one_swap(
    source, heavy_project, swaps, mongo_batches
):
    loaded(source, heavy_project, swaps, mongo_batches)
    add_later_orders(source)
    if source.kind == "mongodb":
        source.dialect.set_items(source.connection, 1, [{"sku": "c", "qty": 3}])

    report = run(heavy_project, orders(source))

    assert report.status is StepStatus.PASSED, report.error
    assert report.rows_loaded == {"orders": 6}
    assert swaps == swapped(source)
    assert amounts(heavy_project) == ALL_AMOUNTS
    assert staging_schemas(heavy_project) == []
    if source.kind == "mongodb":
        assert items(heavy_project) == [("c", 3)]
        assert mongo_batches == [2, 2, 2]


def test_a_failed_declared_check_keeps_yesterdays_table(
    source, heavy_project, swaps, mongo_batches
):
    loaded(source, heavy_project, swaps, mongo_batches)
    add_later_orders(source)
    if source.kind == "mongodb":
        source.dialect.set_items(source.connection, 1, [{"sku": "c", "qty": 3}])

    report = run(heavy_project, orders(source, checks=[FAILING_CHECK]))

    assert report.status is StepStatus.CHECK_FAILED
    assert swaps == []
    assert amounts(heavy_project) == SEEDED_AMOUNTS
    assert staging_schemas(heavy_project) == []
    if source.kind == "mongodb":
        assert items(heavy_project) == [("a", 1), ("b", 2)]
        assert mongo_batches == [2, 2, 2]


def test_too_little_free_disk_refuses_the_read_and_keeps_yesterdays_table(
    source, heavy_project, swaps, mongo_batches
):
    loaded(source, heavy_project, swaps, mongo_batches)
    add_later_orders(source)

    report = run(heavy_project, orders(source), free_space=FixedFreeSpace(0))

    assert report.status is StepStatus.FAILED
    assert report.error is not None and NO_FREE_DISK.fullmatch(report.error), report.error
    assert report.rows_loaded == {}
    assert swaps == []
    assert mongo_batches == []
    assert amounts(heavy_project) == SEEDED_AMOUNTS
    assert staging_schemas(heavy_project) == []
    if source.kind == "mongodb":
        assert items(heavy_project) == [("a", 1), ("b", 2)]


# Changed column types, on a direct load and through a Staging Copy

sql_only = pytest.mark.parametrize("source_kind", SQL_DIALECTS, indirect=True)
both_paths = pytest.mark.parametrize("limit", [None, LIMIT], ids=["direct", "staged"])


def run_with(project: ProjectOnDisk, step: dict[str, Any], limit: dict | None) -> StepReport:
    [report] = project.run(step, environment=STAGE, heavy_limit=limit).steps
    return report


def passed(report: StepReport) -> StepReport:
    assert report.status is StepStatus.PASSED, report.error
    return report


def accept_the_reported_change(project: ProjectOnDisk, report: StepReport, table: str) -> None:
    """Records exactly the changes the halted run named, as a person would."""
    found = re.search(rf"Breaking Change in {table}: (.+?)(?: — |$)", report.error or "")
    assert found is not None, report.error
    project.record("accepted", table, *re.split(r", (?=\w+ (?:dropped|retyped))", found.group(1)))


@pytest.mark.parametrize("first", [None, LIMIT], ids=["first direct", "first staged"])
@sql_only
def test_no_unchanged_column_of_any_type_gets_an_extra_column(
    source, project_on_disk, swaps, first
):
    types = source.dialect.EVERY_TYPE
    create_typed_table(source.connection, "typed", types)
    source.dialect.refresh_statistics(source.connection, "typed")
    step = orders(source, name="typed")
    passed(run_with(project_on_disk, step, first))
    loaded = project_on_disk.columns(STAGE, "typed")

    for limit in (None, None, LIMIT, LIMIT, None):
        passed(run_with(project_on_disk, step, limit))
        assert project_on_disk.columns(STAGE, "typed") == loaded

    assert set(loaded) == {"id", *types}
    assert swaps == [("typed",)] * (2 if first is None else 3)
    assert project_on_disk.rows(STAGE, "typed", "id", "price")[0] == (1, Decimal("12345678.91"))


@both_paths
@sql_only
def test_an_accepted_number_to_text_change_loads_beside_the_old_column(
    source, heavy_project, swaps, limit
):
    step = orders(source)
    passed(run_with(heavy_project, step, limit))
    source.dialect.retype_column(source.connection, "orders", "amount")
    execute(source.connection, ["UPDATE orders SET amount = '10 EUR' WHERE id = 1"])
    source.dialect.refresh_statistics(source.connection, "orders")

    accept_the_reported_change(heavy_project, run_with(heavy_project, step, limit), "orders")
    for _ in range(2):
        passed(run_with(heavy_project, step, limit))

        assert heavy_project.rows(STAGE, "orders", "id", "amount", "amount__v_text") == [
            (1, None, "10 EUR"),
            (2, None, "20"),
            (3, None, "30"),
        ]
    assert swaps == ([] if limit is None else [("orders",)] * 3)


@both_paths
@sql_only
def test_a_widened_decimal_keeps_every_digit_in_its_extra_column(
    source, heavy_project, swaps, limit
):
    step = orders(source)
    source.dialect.change_type(source.connection, "orders", "amount", "DECIMAL(6,2)")
    source.dialect.refresh_statistics(source.connection, "orders")
    passed(run_with(heavy_project, step, limit))
    source.dialect.change_type(source.connection, "orders", "amount", "DECIMAL(12,4)")
    execute(source.connection, ["UPDATE orders SET amount = 12345678.1234 WHERE id = 1"])
    source.dialect.refresh_statistics(source.connection, "orders")

    report = run_with(heavy_project, step, limit)
    if report.status is not StepStatus.PASSED:
        accept_the_reported_change(heavy_project, report, "orders")
        passed(run_with(heavy_project, step, limit))

    assert heavy_project.rows(STAGE, "orders", "id", "amount", "amount__v_decimal") == [
        (1, None, Decimal("12345678.1234")),
        (2, None, Decimal("20")),
        (3, None, Decimal("30")),
    ]
    assert len(swaps) == (0 if limit is None else 2)


def test_hashing_a_number_in_a_table_only_a_swap_ever_filled_leaves_no_plain_value(
    source, heavy_project, swaps, mongo_batches
):
    loaded(source, heavy_project, swaps, mongo_batches)
    hashed = orders(source, pii={"amount": "hash"})

    accept_the_reported_change(heavy_project, run(heavy_project, hashed), "orders")
    passed(run(heavy_project, hashed))

    assert "amount" in heavy_project.columns(STAGE, "orders")
    assert not [c for c in heavy_project.columns(STAGE, "orders") if "__v_" in c]
    digests = [
        hmac.new(PII_SALT.encode(), str(amount).encode(), hashlib.sha256).hexdigest()
        for (amount,) in SEEDED_AMOUNTS
    ]
    assert amounts(heavy_project) == sorted((digest,) for digest in digests)


@pytest.mark.parametrize("source_kind", ["mongodb"], indirect=True)
def test_a_list_now_empty_empties_a_child_table_only_a_swap_ever_filled(
    source, heavy_project, swaps, mongo_batches
):
    loaded(source, heavy_project, swaps, mongo_batches)
    source.dialect.set_items(source.connection, 1, [])

    halted = run(heavy_project, orders(source))
    accept_the_reported_change(heavy_project, halted, "orders__items")
    passed(run(heavy_project, orders(source)))

    assert items(heavy_project) == []
    assert amounts(heavy_project) == SEEDED_AMOUNTS


def test_a_cursor_that_becomes_fractional_still_moves_forward(source, heavy_project):
    step = orders(source, mode="incremental", cursor="amount")
    passed(run_with(heavy_project, step, None))
    if source.kind == "mongodb":
        # A cursor read takes the last loaded document again, so both types are in one run.
        step = orders(
            source, mode="incremental", cursor="amount", columns={"amount": "double precision"}
        )
    else:
        source.dialect.change_type(source.connection, "orders", "amount", "DECIMAL(10,2)")
    source.dialect.insert_orders(source.connection, (4, "2026-01-04 10:00:00", 45.5))

    accept_the_reported_change(heavy_project, run_with(heavy_project, step, None), "orders")
    passed(run_with(heavy_project, step, None))
    source.dialect.insert_orders(source.connection, (5, "2026-01-05 10:00:00", 46.5))
    passed(run_with(heavy_project, step, None))

    key = source.dialect.PRIMARY_KEY
    [extra] = [c for c in heavy_project.columns(STAGE, "orders") if "__v_" in c]
    assert heavy_project.rows(STAGE, "orders", key, extra)[-2:] == [(4, 45.5), (5, 46.5)]
