import json
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import dlt
from dlt.common.destination import Destination
from dlt.destinations.impl.duckdb.configuration import DuckDbCredentials
from dlt.destinations.sql_client import SqlClientBase

from adops.application.ports import (
    LOADED,
    LoadRecord,
    ResolvedDuckDb,
    ResolvedWarehouse,
    WarehouseUnreachable,
)
from adops.domain.branch_environment import SchemaLayout
from adops.domain.deploy_rerun import DeployState
from adops.domain.freshness import AlertedState
from adops.domain.pii import ColumnTreatment, PiiTreatment
from adops.domain.redaction import Redaction
from adops.domain.schema_snapshot import TableShape
from adops.infrastructure.warehouse_connections import (
    DEFAULT_LAYOUT,
    duckdb_file,
    warehouse_destination,
)
from adops.infrastructure.warehouse_schemas import (
    create_adops_tables,
    scratch_client,
    table_columns,
)

FINGERPRINT_TABLE = "_adops_step_fingerprints"
FINGERPRINT_COLUMNS = (
    "pipeline TEXT NOT NULL, step TEXT NOT NULL, fingerprint TEXT NOT NULL, "
    "saved_order BIGINT NOT NULL, PRIMARY KEY (pipeline, step)"
)
DEPLOY_STATE_TABLE = "_adops_deploy_state"
MARKER = "settings_marker"
SEEN_RECORD = "seen_record"
DEPLOY_STATE_COLUMNS = (
    "kind TEXT NOT NULL, pipeline TEXT NOT NULL, value TEXT NOT NULL, "
    "PRIMARY KEY (kind, pipeline, value)"
)
LOAD_HISTORY_TABLE = "_adops_load_history"
LOAD_HISTORY_INSERT_COLUMNS = (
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
FRESHNESS_STATE_TABLE = "_adops_freshness_state"
FRESHNESS_STATE_COLUMNS = (
    "pipeline TEXT NOT NULL, table_name TEXT NOT NULL, "
    "first_seen_at TIMESTAMP WITH TIME ZONE NOT NULL, "
    "alerted_at TIMESTAMP WITH TIME ZONE, PRIMARY KEY (pipeline, table_name)"
)

SNAPSHOT_TABLE = "_adops_schema_snapshots"
APPLIED_RECORDS_TABLE = "_adops_applied_records"
SNAPSHOT_TABLES = {
    SNAPSHOT_TABLE: (
        "pipeline TEXT NOT NULL, source TEXT NOT NULL, table_name TEXT NOT NULL, "
        "shape_json TEXT NOT NULL, "
        "recorded_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP"
    ),
    APPLIED_RECORDS_TABLE: (
        "record_id TEXT PRIMARY KEY, pipeline TEXT NOT NULL, table_name TEXT NOT NULL, "
        "applied_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP"
    ),
}
# Added after the table first shipped; NULL in older rows means no pii treatment was recorded.
SNAPSHOT_ADDED_COLUMNS = {SNAPSHOT_TABLE: {"pii_json": "TEXT"}}


class _AdopsTable:
    """One table in the Environment's adops schema, reached through a fresh connection per call."""

    _scratch_name: ClassVar[str]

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

    def _in_warehouse[T](self, work: Callable[[SqlClientBase[Any]], T]) -> T:
        try:
            with scratch_client(
                self._scratch_name,
                warehouse_destination(self._warehouse_kind, self._warehouse, self._project),
                DEFAULT_LAYOUT.adops,
                environment=self._environment,
            ) as client:
                return work(client)
        except Exception:
            pass
        # Driver text can hold the DSN or the file path, so none of it is kept.
        raise WarehouseUnreachable()


class WarehouseFingerprintStore(_AdopsTable):
    """The StepFingerprintStore port backed by a table in the Environment's adops schema.

    Rows come back in the order they were last saved, which is Step order for a stage or prod
    run.
    """

    _scratch_name = "adops_step_fingerprints"

    def load(self, pipeline: str) -> Mapping[str, str]:
        return self._in_warehouse(lambda client: _load_fingerprints(client, pipeline))

    def save(self, pipeline: str, step: str, fingerprint: str) -> None:
        self._in_warehouse(lambda client: _save_fingerprint(client, pipeline, step, fingerprint))

    def forget(self, pipeline: str, steps: Collection[str]) -> None:
        self._in_warehouse(lambda client: _forget_fingerprints(client, pipeline, steps))

    def clear(self) -> None:
        """Forget every saved Step Fingerprint, so the next deploy runs in full."""
        self._in_warehouse(lambda client: _clear(client, FINGERPRINT_TABLE))


class WarehouseDeployStateStore(_AdopsTable):
    """The DeployStateStore port backed by a table in the Environment's own adops schema.

    The Settings Marker is one row; each seen Accepted-Change Record id is one row per Pipeline.
    """

    _scratch_name = "adops_deploy_state"

    def load(self) -> DeployState:
        return self._in_warehouse(_load_deploy_state)

    def save_seen_records(self, pipeline: str, record_ids: Collection[str]) -> None:
        self._in_warehouse(lambda client: _save_seen_records(client, pipeline, record_ids))

    def save_marker(self, marker: str) -> None:
        self._in_warehouse(lambda client: _save_marker(client, marker))

    def clear(self) -> None:
        """Forget the Settings Marker and every seen record id, so the next deploy runs in full."""
        self._in_warehouse(lambda client: _clear(client, DEPLOY_STATE_TABLE))


class WarehouseLoadHistoryStore(_AdopsTable):
    """The LoadHistory and LoadBaselineReader ports over the Environment's adops schema."""

    _scratch_name = "adops_load_history"

    def record(self, records: Sequence[LoadRecord]) -> None:
        self._in_warehouse(lambda client: _insert_load_records(client, records))

    def recent_loaded_rows(self, pipeline: str, step: str, table: str, limit: int) -> list[int]:
        return self._in_warehouse(
            lambda client: _recent_loaded_rows(
                client, self._environment, pipeline, step, table, limit
            )
        )


class WarehouseFreshnessStore(_AdopsTable):
    """The LastLoadedReader and AlertedStateStore ports over the Environment's own adops schema.

    Takes no lock: the caller holds the Warehouse lock.
    """

    _scratch_name = "adops_freshness_state"

    def last_loaded(self, pipeline: str, tables: Collection[str]) -> dict[str, datetime]:
        return self._in_warehouse(lambda client: _last_loaded(client, pipeline, tables))

    def load(self, pipeline: str) -> dict[str, AlertedState]:
        return self._in_warehouse(lambda client: _load_alerted_states(client, pipeline))

    def save(self, state: AlertedState) -> None:
        self._in_warehouse(lambda client: _save_alerted_state(client, state))

    def forget(self, pipeline: str, tables: Collection[str]) -> None:
        self._in_warehouse(lambda client: _forget_alerted_states(client, pipeline, tables))


class ReadOnlySnapshotStoreError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("this schema snapshot store is read-only and cannot save")


@dataclass(frozen=True)
class _SnapshotTables:
    snapshots: str
    applied_records: str


class WarehouseSnapshotStore:
    """The SchemaSnapshotStore port backed by tables in the Environment's own adops schema.

    Unlike the other facades it takes the Warehouse on every call, follows the Branch layout,
    and lets Warehouse errors through unchanged so callers can tell a busy Warehouse apart.
    Built read_only, it never writes: no adops schema or table is created, and a missing
    Warehouse file, schema or table reads as nothing saved yet.
    """

    def __init__(
        self,
        project: Path,
        warehouse_kind: str,
        *,
        environment: str,
        layout: SchemaLayout = DEFAULT_LAYOUT,
        read_only: bool = False,
    ) -> None:
        self._project = project
        self._layout = layout
        self._environment = environment
        self._warehouse_kind = warehouse_kind
        self._read_only = read_only

    def load(
        self, warehouse: ResolvedWarehouse, pipeline: str, source: str, table: str
    ) -> TableShape | None:
        with self._client(warehouse, SNAPSHOT_TABLE) as found:
            if found is None:
                return None
            client, tables = found
            rows = client.execute_sql(
                f"SELECT shape_json FROM {tables.snapshots} "
                "WHERE pipeline = %s AND source = %s AND table_name = %s",
                pipeline,
                source,
                table,
            )
        if not rows:
            return None
        return TableShape(json.loads(rows[0][0]))

    def table_names(
        self, warehouse: ResolvedWarehouse, pipeline: str, source: str
    ) -> frozenset[str]:
        with self._client(warehouse, SNAPSHOT_TABLE) as found:
            if found is None:
                return frozenset()
            client, tables = found
            rows = client.execute_sql(
                f"SELECT table_name FROM {tables.snapshots} WHERE pipeline = %s AND source = %s",
                pipeline,
                source,
            )
        return frozenset(row[0] for row in rows or ())

    def load_treatments(
        self, warehouse: ResolvedWarehouse, pipeline: str, source: str, table: str
    ) -> Mapping[str, ColumnTreatment] | None:
        with self._client(warehouse, SNAPSHOT_TABLE) as found:
            if found is None:
                return None
            client, tables = found
            # A read-only store may see a table an older adops created, before pii_json.
            if "pii_json" not in table_columns(client, SNAPSHOT_TABLE):
                return None
            rows = client.execute_sql(
                f"SELECT pii_json FROM {tables.snapshots} "
                "WHERE pipeline = %s AND source = %s AND table_name = %s",
                pipeline,
                source,
                table,
            )
        if not rows or rows[0][0] is None:
            return None
        return {column: _decode(saved) for column, saved in json.loads(rows[0][0]).items()}

    def applied_record_ids(self, warehouse: ResolvedWarehouse) -> frozenset[str]:
        with self._client(warehouse, APPLIED_RECORDS_TABLE) as found:
            if found is None:
                return frozenset()
            client, tables = found
            rows = client.execute_sql(f"SELECT record_id FROM {tables.applied_records}")
        return frozenset(row[0] for row in rows or ())

    def save(
        self,
        warehouse: ResolvedWarehouse,
        pipeline: str,
        source: str,
        table: str,
        shape: TableShape,
        *,
        applied_record_ids: Sequence[str] = (),
        treatments: Mapping[str, ColumnTreatment] | None = None,
    ) -> None:
        if self._read_only:
            raise ReadOnlySnapshotStoreError()
        shape_json = json.dumps(dict(shape.columns), sort_keys=True)
        pii_json = json.dumps(
            {column: _encode(done) for column, done in (treatments or {}).items()}, sort_keys=True
        )
        with self._writable_client(warehouse) as (client, tables), client.begin_transaction():
            client.execute_sql(
                f"DELETE FROM {tables.snapshots} "
                "WHERE pipeline = %s AND source = %s AND table_name = %s",
                pipeline,
                source,
                table,
            )
            client.execute_sql(
                f"INSERT INTO {tables.snapshots} "
                "(pipeline, source, table_name, shape_json, pii_json) "
                "VALUES (%s, %s, %s, %s, %s)",
                pipeline,
                source,
                table,
                shape_json,
                pii_json,
            )
            for record_id in applied_record_ids:
                client.execute_sql(
                    f"INSERT INTO {tables.applied_records} (record_id, pipeline, table_name) "
                    "VALUES (%s, %s, %s)",
                    record_id,
                    pipeline,
                    table,
                )

    @contextmanager
    def _client(
        self, warehouse: ResolvedWarehouse, table: str
    ) -> Iterator[tuple[SqlClientBase[Any], _SnapshotTables] | None]:
        if not self._read_only:
            with self._writable_client(warehouse) as found:
                yield found
            return
        if isinstance(warehouse, ResolvedDuckDb) and not self._duckdb_path(warehouse).exists():
            yield None
            return
        with self._scratch_client(warehouse) as client:
            yield (client, _snapshot_tables(client)) if _table_exists(client, table) else None

    @contextmanager
    def _writable_client(
        self, warehouse: ResolvedWarehouse
    ) -> Iterator[tuple[SqlClientBase[Any], _SnapshotTables]]:
        with self._scratch_client(warehouse) as client:
            create_adops_tables(client, SNAPSHOT_TABLES, SNAPSHOT_ADDED_COLUMNS)
            yield client, _snapshot_tables(client)

    def _scratch_client(
        self, warehouse: ResolvedWarehouse
    ) -> AbstractContextManager[SqlClientBase[Any]]:
        return scratch_client(
            "adops_schema_snapshots",
            self._destination(warehouse),
            self._layout.adops,
            environment=self._environment,
        )

    def _destination(self, warehouse: ResolvedWarehouse) -> Destination:
        branch_schemas = self._layout != DEFAULT_LAYOUT
        if self._read_only and isinstance(warehouse, ResolvedDuckDb):
            options = {"enable_dataset_name_normalization": False} if branch_schemas else {}
            credentials = DuckDbCredentials(str(self._duckdb_path(warehouse)), read_only=True)
            return dlt.destinations.duckdb(credentials=credentials, **options)
        return warehouse_destination(
            self._warehouse_kind, warehouse, self._project, branch_schemas=branch_schemas
        )

    def _duckdb_path(self, warehouse: ResolvedDuckDb) -> Path:
        return duckdb_file(self._project, warehouse.path)


def _snapshot_tables(client: SqlClientBase[Any]) -> _SnapshotTables:
    return _SnapshotTables(
        snapshots=client.make_qualified_table_name(SNAPSHOT_TABLE),
        applied_records=client.make_qualified_table_name(APPLIED_RECORDS_TABLE),
    )


def _table_exists(client: SqlClientBase[Any], table: str) -> bool:
    exists = client.execute_sql(
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema = %s AND table_name = %s",
        client.dataset_name,
        table,
    )
    return bool(exists[0][0])


def _created_table(client: SqlClientBase[Any], table: str, columns: str) -> str:
    create_adops_tables(client, {table: columns})
    return client.make_qualified_table_name(table)


def _clear(client: SqlClientBase[Any], table: str) -> None:
    if _table_exists(client, table):
        client.execute_sql(f"DELETE FROM {client.make_qualified_table_name(table)}")


def _load_fingerprints(client: SqlClientBase[Any], pipeline: str) -> dict[str, str]:
    if not _table_exists(client, FINGERPRINT_TABLE):
        return {}
    rows = client.execute_sql(
        f"SELECT step, fingerprint FROM {client.make_qualified_table_name(FINGERPRINT_TABLE)} "
        "WHERE pipeline = %s ORDER BY saved_order",
        pipeline,
    )
    return {step: fingerprint for step, fingerprint in rows}


def _save_fingerprint(
    client: SqlClientBase[Any], pipeline: str, step: str, fingerprint: str
) -> None:
    qualified = _created_table(client, FINGERPRINT_TABLE, FINGERPRINT_COLUMNS)
    client.execute_sql(
        f"INSERT INTO {qualified} (pipeline, step, fingerprint, saved_order) "
        f"SELECT %s, %s, %s, coalesce(max(saved_order), 0) + 1 FROM {qualified} "
        "WHERE pipeline = %s "
        "ON CONFLICT (pipeline, step) DO UPDATE "
        "SET fingerprint = excluded.fingerprint, saved_order = excluded.saved_order",
        pipeline,
        step,
        fingerprint,
        pipeline,
    )


def _forget_fingerprints(client: SqlClientBase[Any], pipeline: str, steps: Collection[str]) -> None:
    if not _table_exists(client, FINGERPRINT_TABLE):
        return
    placeholders = ", ".join(["%s"] * len(steps))
    client.execute_sql(
        f"DELETE FROM {client.make_qualified_table_name(FINGERPRINT_TABLE)} "
        f"WHERE pipeline = %s AND step IN ({placeholders})",
        pipeline,
        *steps,
    )


def _load_deploy_state(client: SqlClientBase[Any]) -> DeployState:
    if not _table_exists(client, DEPLOY_STATE_TABLE):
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
    qualified = _created_table(client, DEPLOY_STATE_TABLE, DEPLOY_STATE_COLUMNS)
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
    qualified = _created_table(client, DEPLOY_STATE_TABLE, DEPLOY_STATE_COLUMNS)
    with client.begin_transaction():
        client.execute_sql(f"DELETE FROM {qualified} WHERE kind = %s", MARKER)
        client.execute_sql(
            f"INSERT INTO {qualified} (kind, pipeline, value) VALUES (%s, '', %s)",
            MARKER,
            marker,
        )


def _insert_load_records(client: SqlClientBase[Any], records: Sequence[LoadRecord]) -> None:
    create_adops_tables(
        client,
        {LOAD_HISTORY_TABLE: LOAD_HISTORY_COLUMNS},
        {LOAD_HISTORY_TABLE: ADDED_COLUMNS},
    )
    qualified = client.make_qualified_table_name(LOAD_HISTORY_TABLE)
    placeholders = ", ".join(["%s"] * len(LOAD_HISTORY_INSERT_COLUMNS))
    with client.begin_transaction():
        for record in records:
            client.execute_sql(
                f"INSERT INTO {qualified} ({', '.join(LOAD_HISTORY_INSERT_COLUMNS)}) "
                f"VALUES ({placeholders})",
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


def _load_alerted_states(client: SqlClientBase[Any], pipeline: str) -> dict[str, AlertedState]:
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


def _save_alerted_state(client: SqlClientBase[Any], state: AlertedState) -> None:
    qualified = _created_table(client, FRESHNESS_STATE_TABLE, FRESHNESS_STATE_COLUMNS)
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


def _forget_alerted_states(
    client: SqlClientBase[Any], pipeline: str, tables: Collection[str]
) -> None:
    if not tables or not _table_exists(client, FRESHNESS_STATE_TABLE):
        return
    client.execute_sql(
        f"DELETE FROM {client.make_qualified_table_name(FRESHNESS_STATE_TABLE)} "
        f"WHERE pipeline = %s AND table_name IN ({_in_list(tables)})",
        pipeline,
        *tables,
    )


def _encode(done: ColumnTreatment) -> Any:
    """drop and hash stay plain strings, as older adops saved them; redact saves its rules."""
    if isinstance(done, PiiTreatment):
        return done.value
    return {"redact": done.definitions()}


def _decode(saved: Any) -> ColumnTreatment:
    if isinstance(saved, str):
        return PiiTreatment(saved)
    return Redaction.from_definitions(saved["redact"])
