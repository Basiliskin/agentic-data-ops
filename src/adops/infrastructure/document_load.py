from collections.abc import Mapping
from functools import partial

import dlt

from adops.domain.checks import LoadFacts
from adops.domain.document_shape import ChildLoadFacts, is_child_table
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
)
from adops.infrastructure.pii_sample import PiiSampleCounter
from adops.infrastructure.warehouse_connections import NAMING, warehouse_client
from adops.infrastructure.warehouse_measurement import (
    _load_facts,
    _loaded_types,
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


def _load_documents(
    pipeline: dlt.Pipeline,
    table: SyncTable,
    fed: FedTable,
    pii: _TablePii,
    settle: bool,
    samples: Mapping[str, PiiSampleCounter],
) -> tuple[int, LoadFacts, Mapping[str, ChildLoadFacts], tuple[str, ...]]:
    aborted = _finish_pending_load(pipeline, pii.marker) if settle else ()
    if fed.rewind_start is not None:
        _save_cursor(pipeline, table, fed.rewind_start)
    before = _measure_warehouse(pipeline, table)
    _save_marker(pipeline, pii.marker)
    row_counts = _run(
        pipeline, fed.resource(_loaded_types(pipeline), pii.columns, pii.salt, samples)
    )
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
    swapped: set[str],
    pipeline: dlt.Pipeline,
    table: SyncTable,
    fed: FedTable,
    pii: _TablePii,
    settle: bool,
    samples: Mapping[str, PiiSampleCounter],
) -> tuple[int, LoadFacts, Mapping[str, ChildLoadFacts], tuple[str, ...]]:
    """Loads a collection and its Child tables into the Staging Copy and measures them there.

    Yesterday's Child tables are swapped too, so one the new read has no rows for is emptied.
    """
    aborted = _finish_pending_load(pipeline, pii.marker) if settle else ()
    loaded = _loaded_types(pipeline)
    before = _measure_warehouse(pipeline, table)
    row_counts = _run(staging, fed.resource(loaded, pii.columns, pii.salt, samples))
    _remove_loaded_packages(staging)
    after = _measure_warehouse(staging, table, table.checks)
    with warehouse_client(staging) as client:
        children = fed.child_load_facts(client, row_counts)
    swapped.update(name for name in loaded if is_child_table(name, table.name))
    swapped.update(children)
    facts = _load_facts(before, after, fed.documents_read)
    return (
        row_counts.get(NAMING.normalize_table_identifier(table.name), 0),
        facts,
        children,
        aborted,
    )
