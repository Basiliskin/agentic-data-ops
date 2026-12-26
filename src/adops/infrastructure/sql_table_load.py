from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, ClassVar

import dlt
import sqlalchemy as sa
from dlt.extract.items_transform import MapItem
from dlt.sources.sql_database import sql_table

from adops.domain.checks import LoadFacts, SyncMode
from adops.domain.document_shape import TABLE_SEPARATOR
from adops.domain.pii import PiiTreatment, is_unmarked_column
from adops.domain.pipeline import SyncTable
from adops.infrastructure.community_feed import CountedRead
from adops.infrastructure.pending_load import (
    NO_TABLE_PII,
    _finish_pending_load,
    _remove_loaded_packages,
    _run,
    _save_cursor,
    _save_marker,
    _TablePii,
    retyped_tables,
)
from adops.infrastructure.pii_rows import apply_row, dropped, text_hints
from adops.infrastructure.pii_sample import PiiSampleCounter
from adops.infrastructure.raw_tables import (
    DECIMAL,
    DEFAULT_DECIMAL,
    ColumnType,
    visible_types,
)
from adops.infrastructure.source_reads import _cursor_start, _reach_source, _source_row_count
from adops.infrastructure.warehouse_connections import NAMING, warehouse_client
from adops.infrastructure.warehouse_measurement import (
    _drop_not_null,
    _load_facts,
    _loaded_types,
    _measure_warehouse,
)


@dataclass(frozen=True)
class CursorRewind:
    """One Sync run reloads `table` from `start`, an aware datetime, as a backfill."""

    table: str
    start: datetime


class ExtraColumnTooSmallError(ValueError):
    """A Source column changed type again and no longer fits the extra column made for it."""

    def __init__(self, column: str, new: ColumnType, extra: str, held: ColumnType) -> None:
        self.reason = (
            f"column {column} is now {new} in the Source, which does not fit its loaded column "
            f"{extra}, {held}"
        )
        super().__init__(self.reason)


def sample_counter(table: SyncTable) -> PiiSampleCounter:
    return PiiSampleCounter(table.name, partial(is_unmarked_column, table))


def _load_table(
    pipeline: dlt.Pipeline,
    engine: sa.Engine,
    table: SyncTable,
    rewind: CursorRewind | None,
    pii: _TablePii,
    sample: PiiSampleCounter,
) -> tuple[int, LoadFacts, tuple[str, ...]]:
    _reach_source(engine, table)
    source_rows = None
    if table.mode is SyncMode.FULL_REFRESH:
        source_rows = _source_row_count(engine, table.name)
    aborted = _finish_pending_load(pipeline, pii.marker, never_replay=retyped_tables(pipeline))
    if rewind is not None:
        _save_cursor(pipeline, table, _cursor_start(engine, table, rewind.start))
    resource, beside = _read_beside_retypes(pipeline, engine, table, pii, sample)
    # A retyped cursor's new values are compared with each other, never with the old column's.
    cursor_column = None if table.cursor is None else beside.get(table.cursor)
    before = _measure_warehouse(pipeline, table, cursor_column=cursor_column)
    _save_marker(pipeline, pii.marker)
    row_counts = _run(pipeline, resource)
    _remove_loaded_packages(pipeline)
    after = _measure_warehouse(pipeline, table, table.checks, cursor_column=cursor_column)
    facts = _load_facts(before, after, source_rows)
    return row_counts.get(NAMING.normalize_table_identifier(table.name), 0), facts, aborted


def _load_stream(
    pipeline: dlt.Pipeline,
    table: SyncTable,
    read: CountedRead,
    pii: _TablePii,
    sample: PiiSampleCounter,
) -> tuple[int, LoadFacts, tuple[str, ...]]:
    aborted = _finish_pending_load(pipeline, pii.marker)
    read.resume_from(pipeline)
    loaded = _loaded_types(pipeline).get(NAMING.normalize_table_identifier(table.name), {})
    resource = read.resource(loaded, pii.columns, pii.salt, sample)
    before = _measure_warehouse(pipeline, table, cursor_column=read.retyped_cursor)
    _save_marker(pipeline, pii.marker)
    row_counts = _run(pipeline, resource)
    _remove_loaded_packages(pipeline)
    after = _measure_warehouse(pipeline, table, table.checks, cursor_column=read.retyped_cursor)
    facts = _load_facts(before, after, read.records)
    return row_counts.get(NAMING.normalize_table_identifier(table.name), 0), facts, aborted


def _load_staged(
    staging: dlt.Pipeline,
    pipeline: dlt.Pipeline,
    engine: sa.Engine,
    table: SyncTable,
    _rewind: CursorRewind | None,
    pii: _TablePii,
    sample: PiiSampleCounter,
) -> tuple[int, LoadFacts, tuple[str, ...]]:
    """Loads a Full Refresh into the Staging Copy and measures it there, before the Swap."""
    _reach_source(engine, table)
    source_rows = _source_row_count(engine, table.name)
    before = _measure_warehouse(pipeline, table)
    resource, _ = _read_beside_retypes(pipeline, engine, table, pii, sample)
    row_counts = _run(staging, resource)
    _remove_loaded_packages(staging)
    after = _measure_warehouse(staging, table, table.checks)
    facts = _load_facts(before, after, source_rows)
    return row_counts.get(NAMING.normalize_table_identifier(table.name), 0), facts, ()


def _read_beside_retypes(
    pipeline: dlt.Pipeline,
    engine: sa.Engine,
    table: SyncTable,
    pii: _TablePii,
    sample: PiiSampleCounter,
) -> tuple[Any, Mapping[str, str]]:
    """The table's read, with each retyped column aimed at its Variant Column, and those pairs.

    `pipeline` is the Step's own, so types are compared with the visible table.
    """
    name = NAMING.normalize_table_identifier(table.name)
    with warehouse_client(pipeline) as client:
        visible = visible_types(client, [name]).get(name, {})
    resource = _resource(engine, table, pii, sample)
    retyped = _load_beside(resource, table, pii, visible)
    if retyped:
        # New rows leave the old column empty.
        _drop_not_null(pipeline, table, retyped)
    return resource, retyped


def _load_beside(
    resource: Any, table: SyncTable, pii: _TablePii, visible: Mapping[str, ColumnType]
) -> dict[str, str]:
    """Moves each column that no longer fits its visible one to `<column>__v_<type>`.

    The old column stays in the load, empty and with its old type, so a Staging Copy still has
    it for the Checks. The primary key is never moved: an empty key fails every later run. A
    drop or hash column has no Source type of its own to compare.
    """
    key = NAMING.normalize_path(table.primary_key)
    hints = dict(resource.columns)
    moved: dict[str, str] = {}
    for name, hint in resource.columns.items():
        column, new = NAMING.normalize_path(name), ColumnType.of(hint)
        old = visible.get(column)
        if old is None or new is None or old.holds(new) or column == key:
            continue
        if isinstance(pii.columns.get(name), PiiTreatment):
            continue
        extra = f"{column}{TABLE_SEPARATOR}v_{new.kind}"
        hints[name] = old.hint(name)
        hints[extra] = _extra_type(name, new, extra, visible.get(extra)).hint(extra)
        moved[name] = extra
    if moved:
        # Merged hints would keep the new type's size on the old column, so they are replaced.
        resource.apply_hints(columns={})
        resource.apply_hints(columns=hints)
        resource.add_step(
            _AfterIncremental(lambda row: {moved.get(c, c): value for c, value in row.items()})
        )
    return moved


def _extra_type(column: str, new: ColumnType, extra: str, held: ColumnType | None) -> ColumnType:
    if held is None:
        return DEFAULT_DECIMAL if new.kind == DECIMAL and DEFAULT_DECIMAL.holds(new) else new
    if not held.holds(new):
        raise ExtraColumnTooSmallError(column, new, extra, held)
    return held


def _resource(
    engine: sa.Engine,
    table: SyncTable,
    pii: _TablePii = NO_TABLE_PII,
    sample: PiiSampleCounter | None = None,
) -> Any:
    # A dropped column is left out of the select, so dlt never sees a hint that would create it.
    resource = sql_table(
        credentials=engine,
        table=table.name,
        excluded_columns=dropped(pii.columns) or None,
        primary_key=table.primary_key,
        **_disposition(table),
    )
    resource.add_step(_AfterIncremental(partial(_counted, sample or sample_counter(table))))
    if pii.columns:
        resource.add_step(_AfterIncremental(lambda row: apply_row(row, pii.columns, pii.salt)))
    hints = text_hints(pii.columns)
    if hints:
        resource.apply_hints(columns=hints)
    return resource


class _AfterIncremental(MapItem):
    """A row map placed after dlt's incremental step, so it never sees a row that step drops.

    An Incremental read starts at the saved cursor value, so it reads the last loaded row again.
    """

    placement_affinity: ClassVar[float] = 1.05


def _counted(sample: PiiSampleCounter, row: Mapping[str, Any]) -> Mapping[str, Any]:
    sample.row_seen()
    for column, value in row.items():
        sample.observe(column, value)
    return row


def _disposition(table: SyncTable) -> dict[str, Any]:
    if table.mode is SyncMode.INCREMENTAL:
        return {
            "incremental": dlt.sources.incremental(table.cursor),
            "write_disposition": "merge",
        }
    return {"write_disposition": "replace"}
