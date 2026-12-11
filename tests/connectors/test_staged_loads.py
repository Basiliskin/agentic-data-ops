"""Heavy Full Refresh reads on real Sources load into a Staging Copy and reach the visible table
through one Swap, with a Heavy Limit of two rows so the three seeded orders are heavy.

Heavy collections load in Batches of two through one cursor (the `mongo_batches` seam).
"""

import re
from typing import Any

import pytest
from conftest import SOURCE, FixedFreeSpace, ProjectOnDisk, SourceDatabase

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
