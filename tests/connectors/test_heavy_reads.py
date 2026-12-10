"""Heavy Read warnings on real Sources, with a Heavy Limit of two rows so three rows are heavy.

Every case is warn-only: the Step passes and the warning is a note on it.
"""

import re
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import SOURCE, ProjectOnDisk, SourceDatabase

from adops.application.environment_warehouse import SyncRewind
from adops.application.ports import RunResult, StepReport, StepStatus

LIMIT = {"rows": 2}
STAGE = "stage"
APPROVED = {"reason": "small lookup table", "approved_at_size": 3}
MEASURED_BYTES = re.compile(r"\d+(?:\.\d)? (?:bytes|KB|MB)")
UNAPPROVED = (
    "orders: heavy read of {rows} rows, <bytes> (limit 2 rows or 1.0 GB) has no heavy: approval; "
    "add heavy: {{reason: ..., approved_at_size: ...}} to the table"
)
STALE = (
    "orders: heavy: approval is stale: 4 rows, <bytes> is more than 3x approved_at_size 1 rows; "
    "renew the approval"
)
NO_CURSOR_INDEX = (
    "orders: cursor updated_at has no index on the Source; every Incremental run "
    "scans the whole table to find changed rows"
)
CHANGED_ROWS_UNCOUNTED = (
    "orders: changed rows this run unknown; they are not counted without an index on the cursor"
)
UNPLANNED_BIG = (
    "orders: 4 rows changed this run (limit 2 rows); read as an unplanned big Incremental"
)
BACKFILL = " (a backfill reads it again from the backfill start)"
TIGHTENED = " (reloaded whole because a pii setting got stricter)"
ACCEPTED_CHANGE = " (reloaded whole because a pii change was accepted)"
LATER_ORDERS = (
    (4, "2026-01-04 10:00:00", 40),
    (5, "2026-01-05 10:00:00", 50),
    (6, "2026-01-06 10:00:00", 60),
)


def orders(source: SourceDatabase, mode: str, **table: Any) -> dict[str, Any]:
    key = source.dialect.PRIMARY_KEY
    spec: dict[str, Any] = {"name": "orders", "mode": mode, "primary_key": key, **table}
    if mode == "incremental":
        spec["cursor"] = "updated_at"
    return {"name": "sync_orders", "source": SOURCE, "tables": [spec]}


def run(project: ProjectOnDisk, step: dict[str, Any], **options: Any) -> StepReport:
    result: RunResult = project.run(step, environment=STAGE, heavy_limit=LIMIT, **options)
    [report] = result.steps
    assert report.status is StepStatus.PASSED, report.error
    return report


def heavy_notes(report: StepReport) -> list[str]:
    """The Step's notes about orders' reads, with the engine-specific byte size masked."""
    return [
        MEASURED_BYTES.sub("<bytes>", note, count=1)
        for note in report.notes
        if note.startswith("orders:") and "reloaded from the Source" not in note
    ]


def seeded(source: SourceDatabase, *, indexed: bool = False, rows: tuple = ()) -> None:
    if indexed:
        source.dialect.create_cursor_index(source.connection, "orders", "updated_at")
    if rows:
        source.dialect.insert_orders(source.connection, *rows)
    source.dialect.refresh_statistics(source.connection, "orders")


@pytest.fixture
def heavy_project(source: SourceDatabase, project_on_disk: ProjectOnDisk) -> ProjectOnDisk:
    source.dialect.create_tables(source.connection)
    source.dialect.refresh_statistics(source.connection, "orders")
    return project_on_disk


def test_an_unapproved_heavy_full_refresh_warns_and_still_loads(source, heavy_project):
    report = run(heavy_project, orders(source, "full_refresh"))

    assert report.rows_loaded == {"orders": 3}
    assert heavy_notes(report) == [UNAPPROVED.format(rows=3)]


def test_an_approved_heavy_table_gets_no_heavy_read_note(source, heavy_project):
    report = run(heavy_project, orders(source, "full_refresh", heavy=APPROVED))

    assert report.rows_loaded == {"orders": 3}
    assert heavy_notes(report) == []


def test_an_approval_outgrown_threefold_is_stale(source, heavy_project):
    seeded(source, rows=LATER_ORDERS[:1])
    approved_at_one = {"reason": "was tiny", "approved_at_size": "1 rows"}

    report = run(heavy_project, orders(source, "full_refresh", heavy=approved_at_one))

    assert report.rows_loaded == {"orders": 4}
    assert heavy_notes(report) == [STALE]


def test_an_unindexed_cursor_warns_and_its_changed_rows_are_not_counted(source, heavy_project):
    step = orders(source, "incremental", heavy=APPROVED)

    first = run(heavy_project, step)
    seeded(source, rows=LATER_ORDERS)
    second = run(heavy_project, step)

    assert heavy_notes(first) == [NO_CURSOR_INDEX]
    assert loaded_orders(heavy_project) == 6
    assert heavy_notes(second) == [CHANGED_ROWS_UNCOUNTED, NO_CURSOR_INDEX]


def test_an_indexed_cursor_run_over_the_limit_is_an_unplanned_big_incremental(
    source, heavy_project
):
    seeded(source, indexed=True)
    step = orders(source, "incremental", heavy=APPROVED)

    first = run(heavy_project, step)
    seeded(source, rows=LATER_ORDERS)
    second = run(heavy_project, step)

    assert heavy_notes(first) == []
    assert loaded_orders(heavy_project) == 6
    assert heavy_notes(second) == [UNPLANNED_BIG]


def test_a_backfill_window_over_the_limit_is_judged_as_a_first_run(source, heavy_project):
    seeded(source, indexed=True)
    step = orders(source, "incremental")
    run(heavy_project, step)

    whole = run(heavy_project, step, rewind=SyncRewind("orders", at(1)))
    window = run(heavy_project, step, rewind=SyncRewind("orders", at(2)))

    assert whole.rows_loaded == {"orders": 3}
    assert heavy_notes(whole) == [UNAPPROVED.format(rows=3) + BACKFILL]
    assert window.rows_loaded == {"orders": 2}
    assert heavy_notes(window) == []


@pytest.mark.parametrize("source_kind", ["mongodb", "mysql"], indirect=True)
def test_a_pii_tightening_reload_is_judged_as_a_whole_read(source, heavy_project):
    seeded(source, indexed=True)
    source.dialect.add_text_column(source.connection, "orders", "note")
    run(heavy_project, orders(source, "incremental"))

    report = run(heavy_project, orders(source, "incremental", pii={"note": "hash"}))

    assert report.rows_loaded == {"orders": 3}
    assert heavy_notes(report) == [UNAPPROVED.format(rows=3) + TIGHTENED]


@pytest.mark.parametrize("source_kind", ["mssql"], indirect=True)
def test_an_accepted_pii_change_reload_is_judged_as_a_whole_read(source, heavy_project):
    """SQL Server reports varchar(max), so hashing it is a retype that needs a record."""
    seeded(source, indexed=True)
    source.dialect.add_text_column(source.connection, "orders", "note")
    run(heavy_project, orders(source, "incremental"))
    heavy_project.record("hash-note", "orders", "note retyped (varchar(max) -> text)")

    report = run(heavy_project, orders(source, "incremental", pii={"note": "hash"}))

    assert report.rows_loaded == {"orders": 3}
    assert heavy_notes(report) == [UNAPPROVED.format(rows=3) + ACCEPTED_CHANGE]


def loaded_orders(project: ProjectOnDisk) -> int:
    [(count,)] = project.query(STAGE, f"SELECT count(*) FROM raw_{SOURCE}.orders")
    return count


def at(day: int) -> datetime:
    return datetime(2026, 1, day, 10, tzinfo=UTC)
