"""A Community table's Connector Bookmark, kept by dlt in the table's own resource state.

Resource state is saved in the Warehouse with the load it belongs to, so the bookmark moves only
when its rows land, comes back when .adops/ is lost, and is cleared by a drop of the resource.
"""

from datetime import datetime
from typing import Any, NoReturn

import dlt

from adops.application.run_pipeline import SyncFailedError
from adops.domain.connector_bookmark import BookmarkRefusal, rewound_bookmark
from adops.infrastructure.airbyte_connector import ConnectorState

BOOKMARK_KEY = "connector_bookmark"
SHARED_KINDS = {
    "GLOBAL": "its connector keeps one GLOBAL bookmark for all its streams",
    "LEGACY": "its connector keeps a LEGACY bookmark",
}


def saved_bookmark(pipeline: dlt.Pipeline, table: str) -> ConnectorState | None:
    pipeline.sync_destination()
    saved = _saved(pipeline.state, table)
    return None if saved is None else ConnectorState(saved["kind"], saved["value"])


def rewind_bookmark(
    pipeline: dlt.Pipeline, table: str, start: datetime, where: str
) -> ConnectorState:
    """Sets the table's bookmark back to `start` for a backfill, or refuses before anything moves.

    The Warehouse copy is restored first; the rewrite then carries a newer state version, so the
    restore inside pipeline.run keeps it.
    """
    bookmark = saved_bookmark(pipeline, table)
    if bookmark is None:
        raise SyncFailedError(
            f"{where}: it has never been synced Incrementally, so run it once before a backfill"
        )
    if bookmark.kind != "STREAM":
        _refuse(where, SHARED_KINDS[bookmark.kind])
    rewound = rewound_bookmark(bookmark.value, start)
    if isinstance(rewound, BookmarkRefusal):
        _refuse(where, rewound.reason)
    with pipeline.managed_state() as state:
        saved = _saved(state, table)
        assert saved is not None
        saved["value"] = rewound
    return ConnectorState(bookmark.kind, rewound)


def save_bookmark(table: str, bookmark: ConnectorState) -> None:
    """Only callable while dlt extracts the table's resource."""
    dlt.current.resource_state(table)[BOOKMARK_KEY] = {
        "kind": bookmark.kind,
        "value": bookmark.value,
    }


def _refuse(where: str, reason: str) -> NoReturn:
    raise SyncFailedError(f"{where}: {reason}, so it cannot be backfilled from a date")


def _saved(state: Any, table: str) -> dict[str, Any] | None:
    for source in state.get("sources", {}).values():
        saved = source.get("resources", {}).get(table, {}).get(BOOKMARK_KEY)
        if saved is not None:
            return saved
    return None
