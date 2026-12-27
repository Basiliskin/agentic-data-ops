import shutil
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import dlt
from dlt.pipeline.exceptions import PipelineStepFailed
from dlt.pipeline.helpers import retry_schema_update

from adops.domain.document_shape import is_child_table
from adops.domain.pipeline import SyncTable
from adops.infrastructure.pii_rows import Treatments, plan_marker
from adops.infrastructure.raw_tables import ColumnType, visible_types
from adops.infrastructure.warehouse_connections import warehouse_client

DLT_TABLE_PREFIX = "_dlt_"
PII_MARKER_FILE = "adops_pii_marker"
NO_PII = plan_marker({})
# Pipelines loading into one raw schema at once race to create it and its tables; dlt documents
# a retried load as safe, since it re-reads the Warehouse and applies only what is missing.
SCHEMA_RACE_ATTEMPTS = 5
is_schema_race = retry_schema_update()


@dataclass(frozen=True)
class _TablePii:
    columns: Treatments
    salt: str | None
    marker: str


NO_TABLE_PII = _TablePii({}, None, NO_PII)


def _run(pipeline: dlt.Pipeline, data: Any) -> Mapping[str, int]:
    try:
        pipeline.run(data)
    except PipelineStepFailed as error:
        if not is_schema_race(error):
            raise
        row_counts = pipeline.last_trace.last_normalize_info.row_counts
        _load_after_schema_race(pipeline)
        return row_counts
    return pipeline.last_trace.last_normalize_info.row_counts


def _load_after_schema_race(pipeline: dlt.Pipeline) -> None:
    for _ in range(SCHEMA_RACE_ATTEMPTS - 2):
        try:
            pipeline.load()
        except PipelineStepFailed as error:
            if not is_schema_race(error):
                raise
        else:
            return
    pipeline.load()


def _remove_loaded_packages(pipeline: dlt.Pipeline) -> None:
    # dlt keeps every loaded package (all its rows as files) and never removes one, so the
    # folder grew with every run. Nothing reads them; unfinished packages live in other folders.
    for package in (Path(pipeline.working_dir) / "load" / "loaded").glob("*"):
        shutil.rmtree(package, ignore_errors=True)


def should_replay(package_tables: Collection[str], existing: Collection[str]) -> bool:
    """Whether a Pending Load Package can be loaded into a Warehouse holding `existing` tables.

    dlt creates its own _dlt_ tables on any load, so only data tables count.
    """
    return all(name in existing for name in package_tables if not name.startswith(DLT_TABLE_PREFIX))


def retyped_tables(pipeline: dlt.Pipeline) -> frozenset[str]:
    """Tables an unfinished load would fill with a type their visible column cannot hold.

    An unfinished load carries the types of the Step's local dlt schema, so those are compared.
    """
    if not pipeline.has_pending_data:
        return frozenset()
    loading = {
        name: table["columns"]
        for name, table in pipeline.default_schema.tables.items()
        if not name.startswith(DLT_TABLE_PREFIX)
    }
    with warehouse_client(pipeline) as client:
        visible = visible_types(client, loading)
    return frozenset(
        table
        for table, columns in visible.items()
        if any(
            (new := ColumnType.of(loading[table].get(column, {}))) is not None
            and not held.holds(new)
            for column, held in columns.items()
        )
    )


def _finish_pending_load(
    pipeline: dlt.Pipeline,
    marker: str,
    *,
    never_replay: Collection[str] = (),
    staged: Collection[str] = (),
) -> tuple[str, ...]:
    # A run killed mid-load leaves its package behind, and pipeline.run would then load only that
    # package and skip this run's data. Into a Warehouse that has its tables it is finished: the
    # incremental cursor in the local state has already moved past its rows. Otherwise (a new
    # Warehouse, or rows extracted under other pii: settings, possibly raw) it is aborted, which
    # also moves the cursor back, so this run reads them again.
    if not pipeline.has_pending_data:
        return ()
    if _saved_marker(pipeline) != marker:
        pipeline.abort_packages()
        return (
            "Dropped an unfinished load: it was read under different pii: settings; "
            "the rows will be read again",
        )
    tables = _pending_tables(pipeline)
    if retyped := _of_tables(tables, never_replay):
        # Replayed, it would fail on every run: its values do not fit the visible column.
        pipeline.abort_packages()
        return (
            f"Dropped an unfinished load for {', '.join(retyped)}: a column type changed since "
            "the table was loaded; the rows will be read again",
        )
    if waiting := _of_tables(tables, staged):
        # Replayed, its rows would be visible before the Checks and the Swap.
        pipeline.abort_packages()
        return (
            f"Dropped an unfinished load for {', '.join(waiting)}: staged tables load through a "
            "Staging Copy; the rows will be read again",
        )
    existing = _existing_tables(pipeline)
    if should_replay(tables, existing):
        pipeline.normalize()
        pipeline.load()
        return ()
    pipeline.abort_packages()
    missing = sorted(
        name for name in tables if name not in existing and not name.startswith(DLT_TABLE_PREFIX)
    )
    return (
        f"Dropped an unfinished load for {', '.join(missing)}: its tables are not in this "
        "Warehouse; the rows will be read again",
    )


def _of_tables(names: Collection[str], tables: Collection[str]) -> list[str]:
    """The `names` that are one of `tables` or a Child table of one."""
    return sorted(
        name
        for name in names
        if name in tables or any(is_child_table(name, table) for table in tables)
    )


def _marker_file(pipeline: dlt.Pipeline) -> Path:
    return Path(pipeline.working_dir) / PII_MARKER_FILE


def _save_marker(pipeline: dlt.Pipeline, marker: str) -> None:
    _marker_file(pipeline).write_text(marker)


def _saved_marker(pipeline: dlt.Pipeline) -> str:
    """A load extracted before adops kept markers was made with no pii: settings."""
    path = _marker_file(pipeline)
    return path.read_text() if path.exists() else NO_PII


def _pending_tables(pipeline: dlt.Pipeline) -> set[str]:
    tables: set[str] = set()
    load_ids = [*pipeline.list_extracted_load_packages(), *pipeline.list_normalized_load_packages()]
    for load_id in load_ids:
        package = pipeline.get_load_package_info(load_id)
        tables.update(package.schema_update)
        tables.update(
            job.job_file_info.table_name for jobs in package.jobs.values() for job in jobs
        )
    return tables


def _existing_tables(pipeline: dlt.Pipeline) -> set[str]:
    with warehouse_client(pipeline) as client:
        rows = client.execute_sql(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = %s",
            client.dataset_name,
        )
    return {name for (name,) in rows}


def _save_cursor(pipeline: dlt.Pipeline, table: SyncTable, cursor_start: Any) -> None:
    """Sets the table's saved cursor back to `cursor_start` for this run only.

    dlt ignores a new initial_value once state exists, and end_value mode never saves state,
    so the saved state itself is rewritten. The Warehouse copy is restored first; the rewrite
    then carries a newer state version, so the restore inside pipeline.run keeps it. dlt's max()
    moves the cursor on to the newest loaded value again.
    """
    pipeline.sync_destination()
    with pipeline.managed_state() as state:
        for source in state.get("sources", {}).values():
            resource = source.get("resources", {}).get(table.name, {})
            saved = resource.get("incremental", {}).get(table.cursor)
            if saved is not None:
                saved.update(last_value=cursor_start, start_value=cursor_start, unique_hashes=[])
