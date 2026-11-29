from collections.abc import Sequence
from pathlib import Path
from typing import Any

import dlt
from dlt.destinations.sql_client import SqlClientBase

from adops.application.ports import LoadRecord, ResolvedWarehouse, WarehouseUnreachable
from adops.infrastructure.dlt_sync import (
    DEFAULT_LAYOUT,
    local_state_dir,
    warehouse_client,
    warehouse_destination,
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
)


class WarehouseLoadHistoryStore:
    """The LoadHistory port backed by a table in the Environment's own adops schema."""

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

    def record(self, records: Sequence[LoadRecord]) -> None:
        try:
            with warehouse_client(self._pipeline()) as client:
                _insert(client, records)
                return
        except Exception:
            pass
        # Driver text can hold the DSN or the file path, so none of it is kept.
        raise WarehouseUnreachable()

    def _pipeline(self) -> dlt.Pipeline:
        return dlt.pipeline(
            pipeline_name="adops_load_history",
            pipelines_dir=str(self._pipelines_dir),
            destination=warehouse_destination(self._warehouse_kind, self._warehouse, self._project),
            dataset_name=DEFAULT_LAYOUT.adops,
        )


def _insert(client: SqlClientBase[Any], records: Sequence[LoadRecord]) -> None:
    qualified = _created_table(client)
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
            )


def _created_table(client: SqlClientBase[Any]) -> str:
    if not client.has_dataset():
        client.create_dataset()
    qualified = client.make_qualified_table_name(LOAD_HISTORY_TABLE)
    client.execute_sql(
        f"CREATE TABLE IF NOT EXISTS {qualified} ("
        "run_id TEXT NOT NULL, pipeline TEXT NOT NULL, environment TEXT NOT NULL, "
        "step TEXT NOT NULL, step_kind TEXT NOT NULL, table_name TEXT, outcome TEXT NOT NULL, "
        "started_at TIMESTAMP WITH TIME ZONE, finished_at TIMESTAMP WITH TIME ZONE, "
        "rows_loaded BIGINT)"
    )
    return qualified
