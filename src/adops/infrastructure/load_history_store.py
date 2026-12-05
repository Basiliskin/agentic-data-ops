from collections.abc import Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from dlt.destinations.sql_client import SqlClientBase

from adops.application.ports import LOADED, LoadRecord, ResolvedWarehouse, WarehouseUnreachable
from adops.infrastructure.dlt_sync import DEFAULT_LAYOUT, warehouse_destination
from adops.infrastructure.warehouse_schemas import (
    create_adops_tables,
    scratch_client,
    table_columns,
)

LOAD_HISTORY_TABLE = "_adops_load_history"
COLUMNS = (
    "run_id",
    "pipeline",
    "environment",
    "step",
    "step_kind",
    "table_name",
    "outcome",
    "started_at",
    "finished_at",
    "rows_loaded",
    "is_backfill",
)
LOAD_HISTORY_COLUMNS = (
    "run_id TEXT NOT NULL, pipeline TEXT NOT NULL, environment TEXT NOT NULL, "
    "step TEXT NOT NULL, step_kind TEXT NOT NULL, table_name TEXT, outcome TEXT NOT NULL, "
    "started_at TIMESTAMP WITH TIME ZONE, finished_at TIMESTAMP WITH TIME ZONE, "
    "rows_loaded BIGINT, is_backfill BOOLEAN"
)
# Added after the table first shipped; NULL in older rows means not a backfill.
ADDED_COLUMNS = {"is_backfill": "BOOLEAN"}


class WarehouseLoadHistoryStore:
    """The LoadHistory and LoadBaselineReader ports over the Environment's adops schema."""

    def __init__(
        self,
        project: Path,
        warehouse_kind: str,
        warehouse: ResolvedWarehouse,
        *,
        environment: str,
    ) -> None:
        self._project = project
        self._environment = environment
        self._warehouse_kind = warehouse_kind
        self._warehouse = warehouse

    def record(self, records: Sequence[LoadRecord]) -> None:
        try:
            with self._client() as client:
                _insert(client, records)
                return
        except Exception:
            pass
        # Driver text can hold the DSN or the file path, so none of it is kept.
        raise WarehouseUnreachable()

    def recent_loaded_rows(self, pipeline: str, step: str, table: str, limit: int) -> list[int]:
        try:
            with self._client() as client:
                return _recent_loaded_rows(client, self._environment, pipeline, step, table, limit)
        except Exception:
            pass
        # Driver text can hold the DSN or the file path, so none of it is kept.
        raise WarehouseUnreachable()

    def _client(self) -> AbstractContextManager[SqlClientBase[Any]]:
        return scratch_client(
            "adops_load_history",
            warehouse_destination(self._warehouse_kind, self._warehouse, self._project),
            DEFAULT_LAYOUT.adops,
            environment=self._environment,
        )


def _insert(client: SqlClientBase[Any], records: Sequence[LoadRecord]) -> None:
    create_adops_tables(
        client,
        {LOAD_HISTORY_TABLE: LOAD_HISTORY_COLUMNS},
        {LOAD_HISTORY_TABLE: ADDED_COLUMNS},
    )
    qualified = client.make_qualified_table_name(LOAD_HISTORY_TABLE)
    placeholders = ", ".join(["%s"] * len(COLUMNS))
    with client.begin_transaction():
        for record in records:
            client.execute_sql(
                f"INSERT INTO {qualified} ({', '.join(COLUMNS)}) VALUES ({placeholders})",
                record.run_id,
                record.pipeline,
                record.environment,
                record.step,
                record.step_kind,
                record.table,
                record.outcome,
                record.started_at,
                record.finished_at,
                record.rows_loaded,
                record.backfill,
            )


def _recent_loaded_rows(
    client: SqlClientBase[Any], environment: str, pipeline: str, step: str, table: str, limit: int
) -> list[int]:
    # Read before any write after an upgrade, so the table may be missing or lack is_backfill.
    columns = table_columns(client, LOAD_HISTORY_TABLE)
    if not columns:
        return []
    not_backfill = " AND is_backfill IS NOT TRUE" if "is_backfill" in columns else ""
    rows = client.execute_sql(
        f"SELECT rows_loaded FROM {client.make_qualified_table_name(LOAD_HISTORY_TABLE)} "
        "WHERE environment = %s AND pipeline = %s AND step = %s AND table_name = %s "
        f"AND outcome = %s AND rows_loaded IS NOT NULL{not_backfill} "
        "ORDER BY finished_at DESC NULLS LAST LIMIT %s",
        environment,
        pipeline,
        step,
        table,
        LOADED,
        limit,
    )
    return [rows_loaded for (rows_loaded,) in rows]
