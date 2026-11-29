from collections.abc import Callable, Collection
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import dlt
from dlt.destinations.sql_client import SqlClientBase

from adops.application.ports import LOADED, ResolvedWarehouse, WarehouseUnreachable
from adops.domain.freshness import AlertedState
from adops.infrastructure.dlt_sync import (
    DEFAULT_LAYOUT,
    local_state_dir,
    warehouse_client,
    warehouse_destination,
)
from adops.infrastructure.load_history_store import LOAD_HISTORY_TABLE

FRESHNESS_STATE_TABLE = "_adops_freshness_state"


class WarehouseFreshnessStore:
    """The LastLoadedReader and AlertedStateStore ports over the Environment's own adops schema.

    Takes no lock: the caller holds the Warehouse lock. Each call opens and closes its own
    connection, so no DuckDB handle outlives it.
    """

    def __init__(
        self,
        project: Path,
        warehouse_kind: str,
        warehouse: ResolvedWarehouse,
        *,
        environment: str,
    ) -> None:
        self._project = project
        self._pipelines_dir = local_state_dir(project, environment)
        self._warehouse_kind = warehouse_kind
        self._warehouse = warehouse

    def last_loaded(self, pipeline: str, tables: Collection[str]) -> dict[str, datetime]:
        return self._in_warehouse(lambda client: _last_loaded(client, pipeline, tables))

    def load(self, pipeline: str) -> dict[str, AlertedState]:
        return self._in_warehouse(lambda client: _load(client, pipeline))

    def save(self, state: AlertedState) -> None:
        self._in_warehouse(lambda client: _save(client, state))

    def forget(self, pipeline: str, tables: Collection[str]) -> None:
        self._in_warehouse(lambda client: _forget(client, pipeline, tables))

    def _in_warehouse[T](self, work: Callable[[SqlClientBase[Any]], T]) -> T:
        try:
            with warehouse_client(self._pipeline()) as client:
                return work(client)
        except Exception:
            pass
        # Driver text can hold the DSN or the file path, so none of it is kept.
        raise WarehouseUnreachable()

    def _pipeline(self) -> dlt.Pipeline:
        return dlt.pipeline(
            pipeline_name="adops_freshness_state",
            pipelines_dir=str(self._pipelines_dir),
            destination=warehouse_destination(self._warehouse_kind, self._warehouse, self._project),
            dataset_name=DEFAULT_LAYOUT.adops,
        )


def _table_exists(client: SqlClientBase[Any], table: str) -> bool:
    exists = client.execute_sql(
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema = %s AND table_name = %s",
        client.dataset_name,
        table,
    )
    return bool(exists[0][0])


def _in_list(values: Collection[str]) -> str:
    return ", ".join(["%s"] * len(values))


def _utc(moment: datetime | None) -> datetime | None:
    return None if moment is None else moment.astimezone(UTC)


def _last_loaded(
    client: SqlClientBase[Any], pipeline: str, tables: Collection[str]
) -> dict[str, datetime]:
    if not tables or not _table_exists(client, LOAD_HISTORY_TABLE):
        return {}
    rows = client.execute_sql(
        f"SELECT table_name, max(finished_at) "
        f"FROM {client.make_qualified_table_name(LOAD_HISTORY_TABLE)} "
        f"WHERE pipeline = %s AND step_kind = 'sync' AND outcome = %s "
        f"AND finished_at IS NOT NULL AND table_name IN ({_in_list(tables)}) "
        "GROUP BY table_name",
        pipeline,
        LOADED,
        *tables,
    )
    return {table: finished.astimezone(UTC) for table, finished in rows}


def _load(client: SqlClientBase[Any], pipeline: str) -> dict[str, AlertedState]:
    if not _table_exists(client, FRESHNESS_STATE_TABLE):
        return {}
    rows = client.execute_sql(
        "SELECT table_name, first_seen_at, alerted_at "
        f"FROM {client.make_qualified_table_name(FRESHNESS_STATE_TABLE)} WHERE pipeline = %s",
        pipeline,
    )
    return {
        table: AlertedState(pipeline, table, first_seen.astimezone(UTC), _utc(alerted))
        for table, first_seen, alerted in rows
    }


def _save(client: SqlClientBase[Any], state: AlertedState) -> None:
    if not client.has_dataset():
        client.create_dataset()
    qualified = client.make_qualified_table_name(FRESHNESS_STATE_TABLE)
    client.execute_sql(
        f"CREATE TABLE IF NOT EXISTS {qualified} ("
        "pipeline TEXT NOT NULL, table_name TEXT NOT NULL, "
        "first_seen_at TIMESTAMP WITH TIME ZONE NOT NULL, "
        "alerted_at TIMESTAMP WITH TIME ZONE, PRIMARY KEY (pipeline, table_name))"
    )
    client.execute_sql(
        f"INSERT INTO {qualified} (pipeline, table_name, first_seen_at, alerted_at) "
        "VALUES (%s, %s, %s, %s) "
        "ON CONFLICT (pipeline, table_name) DO UPDATE "
        "SET first_seen_at = excluded.first_seen_at, alerted_at = excluded.alerted_at",
        state.pipeline,
        state.table,
        state.first_seen_at,
        state.alerted_at,
    )


def _forget(client: SqlClientBase[Any], pipeline: str, tables: Collection[str]) -> None:
    if not tables or not _table_exists(client, FRESHNESS_STATE_TABLE):
        return
    client.execute_sql(
        f"DELETE FROM {client.make_qualified_table_name(FRESHNESS_STATE_TABLE)} "
        f"WHERE pipeline = %s AND table_name IN ({_in_list(tables)})",
        pipeline,
        *tables,
    )
