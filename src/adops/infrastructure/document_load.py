from collections.abc import Mapping
from functools import partial

import dlt

from adops.domain.checks import LoadFacts
from adops.domain.document_shape import ChildLoadFacts
from adops.domain.pii import is_unmarked_column
from adops.domain.pipeline import SyncTable
from adops.infrastructure.mongo_feed import FedTable, pii_key
from adops.infrastructure.pending_load import (
    _finish_pending_load,
    _remove_loaded_packages,
    _run,
    _save_cursor,
    _save_marker,
    _TablePii,
    retyped_tables,
)
from adops.infrastructure.pii_sample import PiiSampleCounter
from adops.infrastructure.raw_tables import child_tables, visible_types
from adops.infrastructure.warehouse_connections import NAMING, warehouse_client
from adops.infrastructure.warehouse_measurement import (
    _load_facts,
    _measure_warehouse,
)


def document_samples(table: SyncTable, fed: FedTable) -> dict[str, PiiSampleCounter]:
    """One counter per table a collection loads into; a Child column is judged by its pii: key."""
    return {
        loaded: PiiSampleCounter(loaded, partial(_unmarked_document_column, table, loaded))
        for loaded in fed.facts.tables
    }


def _unmarked_document_column(table: SyncTable, loaded: str, column: str) -> bool:
    return is_unmarked_column(table, pii_key(table.name, loaded, column))


def _types_held(
    pipeline: dlt.Pipeline, table: SyncTable, fed: FedTable
) -> dict[str, dict[str, str]]:
    """The visible column types of the collection's tables, named as the collection names them."""
    loaded = {name: name for name in fed.facts.tables}
    loaded[table.name] = NAMING.normalize_table_identifier(table.name)
    with warehouse_client(pipeline) as client:
        visible = visible_types(client, set(loaded.values()))
    return {
        name: {column: held.kind for column, held in visible.get(in_warehouse, {}).items()}
        for name, in_warehouse in loaded.items()
    }


def _settle(pipeline: dlt.Pipeline, marker: str) -> tuple[str, ...]:
    return _finish_pending_load(pipeline, marker, never_replay=retyped_tables(pipeline))


def _load_documents(
    pipeline: dlt.Pipeline,
    table: SyncTable,
    fed: FedTable,
    pii: _TablePii,
    settle: bool,
    samples: Mapping[str, PiiSampleCounter],
) -> tuple[int, LoadFacts, Mapping[str, ChildLoadFacts], tuple[str, ...]]:
    aborted = _settle(pipeline, pii.marker) if settle else ()
    if fed.rewind_start is not None:
        _save_cursor(pipeline, table, fed.rewind_start)
    before = _measure_warehouse(pipeline, table)
    _save_marker(pipeline, pii.marker)
    held = _types_held(pipeline, table, fed)
    row_counts = _run(pipeline, fed.resource(held, pii.columns, pii.salt, samples))
    _remove_loaded_packages(pipeline)
    after = _measure_warehouse(pipeline, table, table.checks)
    with warehouse_client(pipeline) as client:
        children = fed.child_load_facts(client, row_counts)
    facts = _load_facts(before, after, fed.documents_read)
    return (
        row_counts.get(NAMING.normalize_table_identifier(table.name), 0),
        facts,
        children,
        aborted,
    )


def _load_staged_documents(
    staging: dlt.Pipeline,
    child_rows: dict[str, int],
    pipeline: dlt.Pipeline,
    table: SyncTable,
    fed: FedTable,
    pii: _TablePii,
    settle: bool,
    samples: Mapping[str, PiiSampleCounter],
) -> tuple[int, LoadFacts, Mapping[str, ChildLoadFacts], tuple[str, ...]]:
    """Loads a collection and its Child tables into the Staging Copy and measures them there.

    `child_rows` receives the rows loaded per Child table. Yesterday's Child tables are in it
    too, so the Swap empties one the new read has no rows for.
    """
    aborted = _settle(pipeline, pii.marker) if settle else ()
    before = _measure_warehouse(pipeline, table)
    with warehouse_client(pipeline) as client:
        child_rows.update(dict.fromkeys(child_tables(client, table.name), 0))
    held = _types_held(pipeline, table, fed)
    row_counts = _run(staging, fed.resource(held, pii.columns, pii.salt, samples))
    _remove_loaded_packages(staging)
    after = _measure_warehouse(staging, table, table.checks)
    with warehouse_client(staging) as client:
        children = fed.child_load_facts(client, row_counts)
    child_rows.update({child: loaded.rows_written for child, loaded in children.items()})
    facts = _load_facts(before, after, fed.documents_read)
    return (
        row_counts.get(NAMING.normalize_table_identifier(table.name), 0),
        facts,
        children,
        aborted,
    )
