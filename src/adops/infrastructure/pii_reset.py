"""Dropping a loaded table so the next sync reloads it from the Source.

dlt never retypes a loaded column and a merge never rewrites old rows, so a column that pii:
now drops or hashes, or a primary key whose type changed, is only right once its whole table is
loaded again.
"""

import dlt
from dlt.pipeline.helpers import pipeline_drop

ABORTED_FOR_RELOAD = (
    "Dropped an unfinished load: its table is reloaded from the Source; "
    "the rows will be read again"
)


def reset_table(pipeline: dlt.Pipeline, table: str) -> tuple[str, ...]:
    """Drop `table` with its Child and staging copies, its stored schema and its saved cursor.

    An unfinished load is thrown away first: it may hold values read under the old settings.
    The drop is saved in the Warehouse too, so a lost .adops/ folder does not bring them back.
    """
    notes: tuple[str, ...] = ()
    if pipeline.has_pending_data:
        pipeline.abort_packages()
        notes = (ABORTED_FOR_RELOAD,)
    pipeline.sync_destination()
    if pipeline.default_schema_name is None:
        return notes
    drop = pipeline_drop(pipeline, resources=[table])
    if not drop.is_empty:
        drop()
    return notes
