from collections.abc import Callable, Collection
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from dlt.destinations.sql_client import SqlClientBase

from adops.application.ports import ResolvedWarehouse, WarehouseUnreachable
from adops.domain.deploy_rerun import DeployState
from adops.infrastructure.dlt_sync import DEFAULT_LAYOUT, warehouse_destination
from adops.infrastructure.warehouse_schemas import create_adops_tables, scratch_client

DEPLOY_STATE_TABLE = "_adops_deploy_state"
MARKER = "settings_marker"
SEEN_RECORD = "seen_record"
DEPLOY_STATE_COLUMNS = (
    "kind TEXT NOT NULL, pipeline TEXT NOT NULL, value TEXT NOT NULL, "
    "PRIMARY KEY (kind, pipeline, value)"
)


class WarehouseDeployStateStore:
    """The DeployStateStore port backed by a table in the Environment's own adops schema.

    The Settings Marker is one row; each seen Accepted-Change Record id is one row per Pipeline.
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
        self._environment = environment
        self._warehouse_kind = warehouse_kind
        self._warehouse = warehouse

    def load(self) -> DeployState:
        return self._in_warehouse(_load)

    def save_seen_records(self, pipeline: str, record_ids: Collection[str]) -> None:
        self._in_warehouse(lambda client: _save_seen_records(client, pipeline, record_ids))

    def save_marker(self, marker: str) -> None:
        self._in_warehouse(lambda client: _save_marker(client, marker))

    def clear(self) -> None:
        """Forget the Settings Marker and every seen record id, so the next deploy runs in full."""
        self._in_warehouse(_clear)

    def _in_warehouse[T](self, work: Callable[[SqlClientBase[Any]], T]) -> T:
        try:
            with self._client() as client:
                return work(client)
        except Exception:
            pass
        # Driver text can hold the DSN or the file path, so none of it is kept.
        raise WarehouseUnreachable()

    def _client(self) -> AbstractContextManager[SqlClientBase[Any]]:
        return scratch_client(
            "adops_deploy_state",
            warehouse_destination(self._warehouse_kind, self._warehouse, self._project),
            DEFAULT_LAYOUT.adops,
            environment=self._environment,
        )


def _table_exists(client: SqlClientBase[Any]) -> bool:
    exists = client.execute_sql(
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema = %s AND table_name = %s",
        client.dataset_name,
        DEPLOY_STATE_TABLE,
    )
    return bool(exists[0][0])


def _load(client: SqlClientBase[Any]) -> DeployState:
    if not _table_exists(client):
        return DeployState(settings_marker=None)
    rows = client.execute_sql(
        f"SELECT kind, value FROM {client.make_qualified_table_name(DEPLOY_STATE_TABLE)}"
    )
    markers = [value for kind, value in rows if kind == MARKER]
    return DeployState(
        settings_marker=markers[0] if markers else None,
        seen_record_ids=frozenset(value for kind, value in rows if kind == SEEN_RECORD),
    )


def _save_seen_records(
    client: SqlClientBase[Any], pipeline: str, record_ids: Collection[str]
) -> None:
    qualified = _created_table(client)
    with client.begin_transaction():
        for record_id in record_ids:
            client.execute_sql(
                f"INSERT INTO {qualified} (kind, pipeline, value) VALUES (%s, %s, %s) "
                "ON CONFLICT (kind, pipeline, value) DO NOTHING",
                SEEN_RECORD,
                pipeline,
                record_id,
            )


def _save_marker(client: SqlClientBase[Any], marker: str) -> None:
    qualified = _created_table(client)
    with client.begin_transaction():
        client.execute_sql(f"DELETE FROM {qualified} WHERE kind = %s", MARKER)
        client.execute_sql(
            f"INSERT INTO {qualified} (kind, pipeline, value) VALUES (%s, '', %s)",
            MARKER,
            marker,
        )


def _clear(client: SqlClientBase[Any]) -> None:
    if _table_exists(client):
        client.execute_sql(f"DELETE FROM {client.make_qualified_table_name(DEPLOY_STATE_TABLE)}")


def _created_table(client: SqlClientBase[Any]) -> str:
    create_adops_tables(client, {DEPLOY_STATE_TABLE: DEPLOY_STATE_COLUMNS})
    return client.make_qualified_table_name(DEPLOY_STATE_TABLE)
