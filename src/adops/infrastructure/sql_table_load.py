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
from adops.domain.pii import is_unmarked_column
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
)
from adops.infrastructure.pii_rows import apply_row, dropped, text_hints
from adops.infrastructure.pii_sample import PiiSampleCounter
from adops.infrastructure.source_reads import _cursor_start, _reach_source, _source_row_count
from adops.infrastructure.warehouse_connections import NAMING
from adops.infrastructure.warehouse_measurement import (
    _load_facts,
    _loaded_types,
    _measure_warehouse,
)


@dataclass(frozen=True)
class CursorRewind:
    """One Sync run reloads `table` from `start`, an aware datetime, as a backfill."""

    table: str
    start: datetime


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
    aborted = _finish_pending_load(pipeline, pii.marker)
    if rewind is not None:
        _save_cursor(pipeline, table, _cursor_start(engine, table, rewind.start))
    before = _measure_warehouse(pipeline, table)
    _save_marker(pipeline, pii.marker)
    row_counts = _run(pipeline, _resource(engine, table, pii, sample))
    _remove_loaded_packages(pipeline)
    after = _measure_warehouse(pipeline, table, table.checks)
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
    before = _measure_warehouse(pipeline, table)
    _save_marker(pipeline, pii.marker)
    row_counts = _run(pipeline, read.resource(loaded, pii.columns, pii.salt, sample))
    _remove_loaded_packages(pipeline)
    after = _measure_warehouse(pipeline, table, table.checks)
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
    row_counts = _run(staging, _resource(engine, table, pii, sample))
    _remove_loaded_packages(staging)
    after = _measure_warehouse(staging, table, table.checks)
    facts = _load_facts(before, after, source_rows)
    return row_counts.get(NAMING.normalize_table_identifier(table.name), 0), facts, ()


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
