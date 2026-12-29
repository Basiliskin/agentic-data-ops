"""Heavy Reads on real Sources, with a Heavy Limit of two rows so three rows are heavy.

In stage the Step passes and the warning is a note on it. In dev and in a Branch an unapproved
or stale Heavy Read fails the Step, and what was loaded before stays as it was.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from conftest import (
    BRANCH,
    BRANCH_RAW_SCHEMA,
    PIPELINE,
    SOURCE,
    SQL_DIALECTS,
    ProjectOnDisk,
    SourceDatabase,
)
from dialects.sql import execute

from adops.application.accept_schema import NOTHING_ACCEPTED
from adops.application.environment_warehouse import SyncRewind
from adops.application.ports import RunResult, StepReport, StepStatus
from adops.application.run_pipeline import HeavyReadStopError
from adops.infrastructure import staging_load
from adops.infrastructure.dlt_state_folder import MOVED_INFIX
from adops.infrastructure.mongo_source import open_collection
from adops.infrastructure.source_statistics import cursor_indexed, cursor_match_rows
from adops.infrastructure.warehouse_connections import source_engine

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
    "orders: cursor updated_at has no usable index on the Source; every Incremental run "
    "scans the whole table to find changed rows"
)
CHANGED_ROWS_UNCOUNTED = (
    "orders: changed rows this run unknown; "
    "they are not counted without a usable index on the cursor"
)
UNPLANNED_BIG = (
    "orders: 4 rows changed this run (limit 2 rows); read as an unplanned big Incremental"
)
BACKFILL = " (a backfill reads it again from the backfill start)"
TIGHTENED = " (reloaded whole because a pii setting got stricter)"
ACCEPTED_CHANGE = " (reloaded whole because a pii change was accepted)"
REFUSED = (
    "Step sync_orders: Heavy Read refused. Once a person agrees to the read, put the heavy: line "
    "shown on the table in its Pipeline:\n  orders: {rows} rows and <bytes>, limit 2 rows or 1.0 GB"
)
ADD_APPROVAL = (
    "; it has no Heavy Approval; add: "
    "heavy: {reason: <why it may be read whole>, approved_at_size: 3 rows}"
)
RENEW_APPROVAL = (
    "; it has a Stale Approval, more than 3x its approved_at_size 1 rows; renew it: "
    "heavy: {reason: <why it may be read whole>, approved_at_size: 4 rows}"
)
NOTES = ["note 1", "note 2", "note 3"]
HASHED = re.compile(r"[0-9a-f]{64}")
LATER_ORDERS = (
    (4, "2026-01-04 10:00:00", 40),
    (5, "2026-01-05 10:00:00", 50),
    (6, "2026-01-06 10:00:00", 60),
)


@dataclass(frozen=True)
class Target:
    """Where a run that may be refused loads: its run options, Warehouse file and schema."""

    options: dict[str, str]
    warehouse: str
    schema: str

    def columns(self, project: ProjectOnDisk) -> dict[str, str]:
        return project.columns(self.warehouse, "orders", self.schema)

    def rows(self, project: ProjectOnDisk) -> list[tuple[Any, ...]]:
        """Whole rows with dlt's load ids, so a reload of equal values still shows."""
        key = project.dialect.PRIMARY_KEY
        return project.query(self.warehouse, f"SELECT * FROM {self.schema}.orders ORDER BY {key}")

    def notes(self, project: ProjectOnDisk) -> list[str]:
        key = project.dialect.PRIMARY_KEY
        found = project.rows(self.warehouse, "orders", key, "note", schema=self.schema)
        return [note for _, note in found]


DEV = Target({"environment": "dev"}, "dev", f"raw_{SOURCE}")
IN_BRANCH = Target({"branch": BRANCH}, STAGE, BRANCH_RAW_SCHEMA)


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


def passes(
    project: ProjectOnDisk, step: dict[str, Any], target: Target, **options: Any
) -> StepReport:
    [report] = project.run(step, heavy_limit=LIMIT, **target.options, **options).steps
    assert report.status is StepStatus.PASSED, report.error
    return report


def refused(project: ProjectOnDisk, step: dict[str, Any], target: Target, **options: Any) -> str:
    """The failed Step's error, with the engine-specific byte size masked."""
    [report] = project.run(step, heavy_limit=LIMIT, **target.options, **options).steps
    assert report.status is StepStatus.FAILED
    assert report.error is not None
    return MEASURED_BYTES.sub("<bytes>", report.error, count=1)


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


UNUSABLE = pytest.mark.parametrize(
    ("source_kind", "unusable"),
    [("mongodb", "hashed"), ("mongodb", "partial"), ("mssql", "filtered")],
    indirect=["source_kind"],
)


@UNUSABLE
def test_an_unusable_cursor_index_warns_like_no_index_and_nothing_is_counted(
    source, heavy_project, unusable
):
    source.dialect.create_unusable_cursor_index(source.connection, unusable)
    step = orders(source, "incremental", heavy=APPROVED)

    first = run(heavy_project, step)
    seeded(source, rows=LATER_ORDERS)
    with source.dialect.recorded_changed_row_counts(source.connection) as uncounted:
        second = run(heavy_project, step)
    seeded(source, indexed=True)
    with source.dialect.recorded_changed_row_counts(source.connection) as counted:
        beside_a_usable_one = run(heavy_project, step)

    assert heavy_notes(first) == [NO_CURSOR_INDEX]
    assert loaded_orders(heavy_project) == 6
    assert heavy_notes(second) == [CHANGED_ROWS_UNCOUNTED, NO_CURSOR_INDEX]
    assert uncounted == []
    assert heavy_notes(beside_a_usable_one) == []
    assert len(counted) == 1


@UNUSABLE
def test_a_small_backfill_is_refused_in_dev_until_the_cursor_index_is_usable(
    source, heavy_project, unusable
):
    source.dialect.create_unusable_cursor_index(source.connection, unusable)
    passes(heavy_project, orders(source, "incremental", heavy=APPROVED), DEV)
    two_rows = SyncRewind("orders", at(2))
    unapproved = orders(source, "incremental")

    error = refused(heavy_project, unapproved, DEV, rewind=two_rows)
    seeded(source, indexed=True)
    report = passes(heavy_project, unapproved, DEV, rewind=two_rows)

    assert error == REFUSED.format(rows=3) + BACKFILL + ADD_APPROVAL
    assert report.rows_loaded == {"orders": 2}


@pytest.mark.parametrize("source_kind", ["mysql"], indirect=True)
def test_a_fulltext_index_is_not_a_cursor_index_and_an_ordinary_one_is(source, heavy_project):
    source.dialect.add_text_column(source.connection, "orders", "note")

    def indexed() -> bool:
        engine = source_engine(source.kind, source.connection)
        try:
            return cursor_indexed(sa.inspect(engine), "orders", "note")
        finally:
            engine.dispose()

    execute(source.connection, ["CREATE FULLTEXT INDEX ix_words ON orders (note)"])
    with_fulltext_only = indexed()
    execute(source.connection, ["CREATE INDEX ix_note ON orders (note(10))"])

    assert with_fulltext_only is False
    assert indexed() is True


@pytest.mark.parametrize("source_kind", ["mssql"], indirect=True)
def test_a_not_null_filtered_index_serves_the_changed_rows_count(source, heavy_project):
    start = datetime(2026, 2, 1)
    later = [(n, f"{start + timedelta(minutes=n)}", n) for n in range(10, 510)]
    source.dialect.insert_orders(source.connection, *later)
    source.dialect.create_not_null_cursor_index(source.connection, "ix_not_null")
    engine = source_engine(source.kind, source.connection)
    try:
        with engine.connect() as connection:
            indexed = cursor_indexed(sa.inspect(connection), "orders", "updated_at")
            counted = cursor_match_rows(
                connection, "orders", "updated_at", start + timedelta(minutes=500)
            )
    finally:
        engine.dispose()

    assert indexed is True
    assert counted == 10
    assert source.dialect.indexes_of_changed_row_counts(source.connection) == {"ix_not_null"}


@pytest.mark.parametrize("source_kind", ["mongodb"], indirect=True)
def test_a_partial_index_on_an_existing_cursor_serves_the_changed_rows_filter(
    source, heavy_project
):
    for unusable in source.dialect.UNUSABLE_CURSOR_INDEXES:
        source.dialect.create_unusable_cursor_index(source.connection, unusable)
    beside_unusable_ones = source.dialect.index_of_changed_rows(source.connection, at(2))
    source.dialect.drop_indexes(source.connection, "orders")
    source.dialect.create_not_null_cursor_index(source.connection, "cursor_exists")

    with open_collection(source.connection, "orders") as collection:
        indexed = collection.cursor_indexed("updated_at")

    assert beside_unusable_ones is None
    assert indexed is True
    assert source.dialect.index_of_changed_rows(source.connection, at(2)) == "cursor_exists"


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


@pytest.mark.parametrize("target", [DEV, IN_BRANCH], ids=["in dev", "in a Branch"])
def test_an_unapproved_heavy_full_refresh_is_refused_until_it_is_approved(
    source, heavy_project, target
):
    error = refused(heavy_project, orders(source, "full_refresh"), target)
    after_refusal = target.columns(heavy_project)
    report = passes(heavy_project, orders(source, "full_refresh", heavy=APPROVED), target)

    assert error == REFUSED.format(rows=3) + ADD_APPROVAL
    assert after_refusal == {}
    assert report.rows_loaded == {"orders": 3}
    assert len(target.rows(heavy_project)) == 3


def test_a_stale_approval_is_refused_in_dev_until_it_is_renewed(source, heavy_project):
    seeded(source, rows=LATER_ORDERS[:1])
    stale = {"reason": "was tiny", "approved_at_size": "1 rows"}
    renewed = {"reason": "still small", "approved_at_size": "4 rows"}

    error = refused(heavy_project, orders(source, "full_refresh", heavy=stale), DEV)
    after_refusal = DEV.columns(heavy_project)
    report = passes(heavy_project, orders(source, "full_refresh", heavy=renewed), DEV)

    assert error == REFUSED.format(rows=4) + RENEW_APPROVAL
    assert after_refusal == {}
    assert report.rows_loaded == {"orders": 4}
    assert len(DEV.rows(heavy_project)) == 4


def loaded_with_notes(source: SourceDatabase, project: ProjectOnDisk, target: Target) -> None:
    """An approved first load, after which an ordinary run is light: its cursor is indexed and
    the Source has no new rows, so only a reload is heavy."""
    seeded(source, indexed=True)
    source.dialect.add_text_column(source.connection, "orders", "note")
    passes(project, orders(source, "incremental", heavy=APPROVED), target)
    passes(project, orders(source, "incremental"), target)
    assert target.notes(project) == NOTES


def check_refused_reload(
    source: SourceDatabase, project: ProjectOnDisk, target: Target, cause: str
) -> None:
    """Hashing note is refused and leaves the loaded table alone; approved, it reloads hashed."""
    columns, rows = target.columns(project), target.rows(project)

    error = refused(project, orders(source, "incremental", pii={"note": "hash"}), target)

    assert error == REFUSED.format(rows=3) + cause + ADD_APPROVAL
    assert target.columns(project) == columns
    assert target.rows(project) == rows
    assert target.notes(project) == NOTES

    approved = orders(source, "incremental", pii={"note": "hash"}, heavy=APPROVED)
    report = passes(project, approved, target)

    assert report.rows_loaded == {"orders": 3}
    assert_hashed(target.notes(project))


def assert_hashed(notes: list[str]) -> None:
    assert len(set(notes)) == 3
    assert all(HASHED.fullmatch(note) for note in notes)


@pytest.mark.parametrize("source_kind", ["mongodb", "mysql"], indirect=True)
def test_a_refused_pii_tightening_reload_keeps_the_loaded_table(source, heavy_project):
    loaded_with_notes(source, heavy_project, DEV)

    check_refused_reload(source, heavy_project, DEV, TIGHTENED)


@pytest.mark.parametrize("source_kind", ["mssql"], indirect=True)
def test_a_refused_accepted_pii_change_reload_keeps_the_branch_table(source, heavy_project):
    """SQL Server needs a record for the hash, which dev ignores and a Branch applies."""
    loaded_with_notes(source, heavy_project, IN_BRANCH)
    heavy_project.record("hash-note", "orders", "note retyped (varchar(max) -> text)")

    check_refused_reload(source, heavy_project, IN_BRANCH, ACCEPTED_CHANGE)


def test_accept_schema_refuses_a_heavy_reload_before_it_drops_or_records(source, heavy_project):
    cause = ACCEPTED_CHANGE if source.kind == "mssql" else TIGHTENED
    loaded_with_notes(source, heavy_project, DEV)
    columns, rows = DEV.columns(heavy_project), DEV.rows(heavy_project)

    heavy_project.write([orders(source, "incremental", pii={"note": "hash"})], heavy_limit=LIMIT)
    with pytest.raises(HeavyReadStopError) as refusal:
        heavy_project.accept_in_dev("orders")

    error = MEASURED_BYTES.sub("<bytes>", str(refusal.value), count=1)
    assert error == f"{REFUSED.format(rows=3)}{cause}{ADD_APPROVAL}\n{NOTHING_ACCEPTED}"
    assert DEV.columns(heavy_project) == columns
    assert DEV.rows(heavy_project) == rows
    assert DEV.notes(heavy_project) == NOTES
    assert not heavy_project.has_records()

    approved = orders(source, "incremental", pii={"note": "hash"}, heavy=APPROVED)
    heavy_project.write([approved], heavy_limit=LIMIT)
    acceptance = heavy_project.accept_in_dev("orders")
    passes(heavy_project, approved, DEV)

    assert acceptance.accepted is not None
    assert acceptance.accepted.reloaded_tables == ("orders",)
    # Only SQL Server's hash is a retype, so only there does accepting it write a record.
    assert heavy_project.has_records() == (source.kind == "mssql")
    assert_hashed(DEV.notes(heavy_project))


def loaded_orders(project: ProjectOnDisk) -> int:
    [(count,)] = project.query(STAGE, f"SELECT count(*) FROM raw_{SOURCE}.orders")
    return count


def at(day: int) -> datetime:
    return datetime(2026, 1, day, 10, tzinfo=UTC)


SWITCHED = " (reloaded whole because the Warehouse changed)"
STEP_FOLDER = f"adops_{PIPELINE}_sync_orders"
MOVED_STAMP = re.compile(r"\d{8}T\d{12}Z")


@pytest.fixture
def swaps(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """The tables of every Swap, which only a load through a Staging Copy makes."""
    done: list[tuple[str, ...]] = []
    swap = staging_load.swap

    def recorded(client: Any, visible: str, staging: str, tables: Any) -> None:
        swap(client, visible, staging, tables)
        done.append(tuple(tables))

    monkeypatch.setattr(staging_load, "swap", recorded)
    return done


def switch_warehouse(project: ProjectOnDisk, environment: str, file: str) -> ProjectOnDisk:
    """Point `environment` at a new DuckDB file. Its next run moves the dlt State Folder aside
    itself, and the new file holds no dlt state for dlt to restore a bookmark from."""
    return project.switched(environment, file)


def state_folders(project: ProjectOnDisk, environment: str) -> dict[str, list[str]]:
    """Each moved-aside State Folder, by its stamp, with the dlt pipeline folders it keeps."""
    root = project.directory / ".adops" / "dlt"
    prefix = f"{environment}{MOVED_INFIX}"
    return {
        folder.name.removeprefix(prefix): sorted(p.name for p in folder.iterdir() if p.is_dir())
        for folder in sorted(root.glob(f"{prefix}*"))
    }


def holds_step(project: ProjectOnDisk, environment: str) -> bool:
    return (project.directory / ".adops" / "dlt" / environment / STEP_FOLDER).is_dir()


def notes_on(report: StepReport, table: str) -> list[str]:
    return [
        MEASURED_BYTES.sub("<bytes>", note, count=1)
        for note in report.notes
        if note.startswith(f"{table}:") and "reloaded from the Source" not in note
    ]


def assert_moved_aside(project: ProjectOnDisk, environment: str, count: int) -> None:
    moved = state_folders(project, environment)
    assert len(moved) == count
    assert all(MOVED_STAMP.fullmatch(stamp) for stamp in moved)
    assert all(STEP_FOLDER in folders for folders in moved.values())


@pytest.mark.parametrize("source_kind", SQL_DIALECTS, indirect=True)
def test_a_heavy_full_refresh_after_a_warehouse_switch_is_refused_until_approved(
    source, heavy_project
):
    approved = orders(source, "full_refresh", heavy=APPROVED)
    passes(heavy_project, approved, DEV)
    switched = switch_warehouse(heavy_project, "dev", "dev-moved.duckdb")

    error = refused(switched, orders(source, "full_refresh"), DEV)
    assert_moved_aside(switched, "dev", 1)
    assert not holds_step(switched, "dev")
    report = passes(switched, approved, DEV)

    assert error == REFUSED.format(rows=3) + SWITCHED + ADD_APPROVAL
    assert DEV.columns(heavy_project) != {}
    assert report.rows_loaded == {"orders": 3}
    assert len(DEV.rows(switched)) == 3


@pytest.mark.parametrize("source_kind", SQL_DIALECTS, indirect=True)
def test_a_step_run_since_the_switch_is_judged_without_the_switch_reason(source, heavy_project):
    """The Switch shows only until the Step runs on the new Warehouse and dlt keeps its folder."""
    approved = orders(source, "full_refresh", heavy=APPROVED)
    passes(heavy_project, approved, DEV)
    switched = switch_warehouse(heavy_project, "dev", "dev-moved.duckdb")
    passes(switched, approved, DEV)

    error = refused(switched, orders(source, "full_refresh"), DEV)

    assert holds_step(switched, "dev")
    assert error == REFUSED.format(rows=3) + ADD_APPROVAL


@pytest.mark.parametrize("source_kind", SQL_DIALECTS, indirect=True)
def test_a_heavy_incremental_after_a_switch_names_it_and_loads_straight_in(
    source, heavy_project, swaps
):
    step = orders(source, "incremental")
    before = run(heavy_project, step)
    switched = switch_warehouse(heavy_project, STAGE, "stage-moved.duckdb")

    report = run(switched, step)

    assert heavy_notes(before) == [UNAPPROVED.format(rows=3), NO_CURSOR_INDEX]
    assert heavy_notes(report) == [UNAPPROVED.format(rows=3) + SWITCHED, NO_CURSOR_INDEX]
    assert_moved_aside(switched, STAGE, 1)
    assert swaps == []
    assert report.rows_loaded == {"orders": 3}
    assert loaded_orders(switched) == 3


@pytest.mark.parametrize("source_kind", SQL_DIALECTS, indirect=True)
def test_a_switch_back_restores_bookmarks_and_reloads_full_refresh_tables(source, heavy_project):
    """Back on the first Warehouse, dlt restores the orders bookmark from it, so only the Full
    Refresh table is read whole again, and for the Switch."""
    seeded(source, indexed=True)
    step = orders(source, "incremental")
    customers = {"name": "customers", "mode": "full_refresh", "primary_key": "id"}
    step["tables"].append(customers)
    run(heavy_project, step)
    away = run(switch_warehouse(heavy_project, STAGE, "stage-moved.duckdb"), step)

    back = run(heavy_project, step)

    unapproved_customers = UNAPPROVED.format(rows=3).replace("orders:", "customers:", 1)
    assert notes_on(away, "orders") == [UNAPPROVED.format(rows=3) + SWITCHED]
    assert notes_on(back, "orders") == []
    assert notes_on(back, "customers") == [unapproved_customers + SWITCHED]
    assert_moved_aside(heavy_project, STAGE, 2)
    assert loaded_orders(heavy_project) == 3
