"""Saved Incremental cursors, kept by dlt in the pipeline state, and MongoDB cursor bounds."""

from datetime import datetime
from typing import Any

import dlt
from bson import ObjectId

from adops.application.run_pipeline import SyncFailedError
from adops.domain.pipeline import SyncTable
from adops.infrastructure.mongo_source import CursorBound, CursorKind


def cursor_path(table: SyncTable) -> str:
    """The row key dlt tracks the cursor by; a mongodb cursor is never nested or renamed."""
    assert table.cursor is not None
    return table.cursor


def saved_cursor(pipeline: dlt.Pipeline, table: SyncTable) -> Any:
    """The cursor saved by the table's last load, or None before its first Incremental load.

    dlt keeps it the same way for a SQL table and a MongoDB collection. The Warehouse copy of
    the state is restored first, so a lost .adops/ folder loses nothing.
    """
    pipeline.sync_destination()
    for source in pipeline.state.get("sources", {}).values():
        incremental = source.get("resources", {}).get(table.name, {}).get("incremental", {})
        saved = incremental.get(cursor_path(table))
        if saved is not None:
            return saved["last_value"]
    return None


def cursor_bound(pipeline: dlt.Pipeline, table: SyncTable) -> CursorBound | None:
    saved = saved_cursor(pipeline, table)
    return None if saved is None else CursorBound(cursor_path(table), saved)


def rewind_start(kind: CursorKind | None, start: datetime, where: str, field: str) -> Any:
    """The cursor value a backfill from `start` reads and saves from; None rewinds nothing.

    An ObjectId start is hex text, the form ObjectIds are loaded and saved in.
    """
    if kind is None:
        return None
    if kind == "datetime":
        return start
    if kind == "objectid":
        return str(ObjectId.from_datetime(start))
    raise SyncFailedError(
        f"{where}: its cursor field {field} is not a date or ObjectId, "
        "so it cannot be backfilled from a date"
    )
