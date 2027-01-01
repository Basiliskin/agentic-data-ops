from collections.abc import Callable, Collection
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

import dlt
from dlt.common.destination import Destination
from dlt.destinations.exceptions import DatabaseUndefinedRelation
from dlt.destinations.impl.duckdb.configuration import DuckDbCredentials
from dlt.destinations.impl.postgres.sql_client import Psycopg2SqlClient
from dlt.destinations.sql_client import SqlClientBase
from psycopg2 import errors

from adops.application.clean_staging import DropOutcome, DropResult, SchemaInUse
from adops.application.ports import (
    ResolvedDuckDb,
    ResolvedWarehouse,
    WarehouseBusy,
    WarehouseUnreachable,
)
from adops.domain.leftover_staging import StagingVerdict, judge_schema
from adops.infrastructure.warehouse_connections import (
    DEFAULT_LAYOUT,
    duckdb_file,
    warehouse_destination,
)
from adops.infrastructure.warehouse_schemas import drop_schema, list_schemas, scratch_client

SCHEMA_LOCK_SECONDS = 10.0
MARKER_TABLE = "_dlt_version"
MARKER_COLUMN = "schema_name"
# A rule of ev_type 1 is what a view is made of. Other rules can sit on a table, which a CASCADE
# leaves in place together with the views on it.
DEPENDENT_VIEWS = """
WITH RECURSIVE dependent(oid) AS (
    SELECT c.oid
    FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = %s
  UNION
    SELECT r.ev_class
    FROM dependent
    JOIN pg_catalog.pg_depend d
      ON d.refclassid = 'pg_catalog.pg_class'::regclass AND d.refobjid = dependent.oid
     AND d.classid = 'pg_catalog.pg_rewrite'::regclass
    JOIN pg_catalog.pg_rewrite r ON r.oid = d.objid AND r.ev_type = '1'
)
SELECT n.nspname, c.relname
FROM dependent
JOIN pg_catalog.pg_class c ON c.oid = dependent.oid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname <> %s
"""


class WarehouseStagingCopies:
    """The StagingCopies port over any Environment's Warehouse, Postgres or DuckDB.

    Every call opens connections of its own: dlt resets a connection after an error, and with it
    the limit on waiting for another session's lock. Only a drop opens DuckDB for writing.
    """

    def __init__(
        self,
        project: Path,
        warehouse_kind: str,
        warehouse: ResolvedWarehouse,
        *,
        environment: str,
        schema_lock_seconds: float = SCHEMA_LOCK_SECONDS,
    ) -> None:
        self._project = project
        self._warehouse_kind = warehouse_kind
        self._warehouse = warehouse
        self._environment = environment
        self._schema_lock_seconds = schema_lock_seconds

    def warehouse_exists(self) -> bool:
        if isinstance(self._warehouse, ResolvedDuckDb):
            return duckdb_file(self._project, self._warehouse.path).exists()
        return True

    def readable_during_a_run(self) -> bool:
        return not isinstance(self._warehouse, ResolvedDuckDb)

    def list_schemas(self) -> list[str]:
        return self._in_warehouse(list_schemas)

    def marker_names(self, schema: str) -> Collection[object] | None:
        markers = self._in_warehouse(lambda client: _marker_names(client, schema))
        return markers if markers or self._exists(schema) else None

    def dependent_views(self, schema: str) -> tuple[str, ...]:
        return self._in_warehouse(lambda client: _dependent_views(client, schema))

    def drop(self, schema: str) -> DropResult:
        sent = False
        views: tuple[str, ...] = ()

        def drop_if_proven(client: SqlClientBase[Any]) -> bool:
            """A dropped schema cannot be restored, so the caller's word is never enough."""
            nonlocal sent, views
            if judge_schema(schema, _marker_names(client, schema)) is not StagingVerdict.PROVEN:
                return False
            views = _dependent_views(client, schema)
            sent = True
            drop_schema(client, schema)
            return True

        try:
            dropped = self._in_warehouse(drop_if_proven, read_only=False)
            gone = dropped or not self._exists(schema)
            outcome = DropOutcome.GONE if gone else DropOutcome.NOT_PROVEN
        except SchemaInUse:
            outcome = DropOutcome.IN_USE
        except WarehouseUnreachable:
            outcome = self._outcome_after_error(schema) if sent else DropOutcome.FAILED
        return DropResult(outcome, views if outcome is DropOutcome.GONE else ())

    def _outcome_after_error(self, schema: str) -> DropOutcome:
        """A drop can be committed although its reply was lost.

        Reading the markers waits for a drop the server is still finishing; the schema list would
        show the schema as still there.
        """
        try:
            gone = self.marker_names(schema) is None
        except (SchemaInUse, WarehouseUnreachable):
            return DropOutcome.UNKNOWN
        return DropOutcome.GONE if gone else DropOutcome.FAILED

    def _exists(self, schema: str) -> bool:
        return schema in self.list_schemas()

    def _in_warehouse[T](
        self, work: Callable[[SqlClientBase[Any]], T], *, read_only: bool = True
    ) -> T:
        try:
            with self._client(read_only) as client:
                self._limit_lock_waits(client)
                return work(client)
        except WarehouseBusy:
            raise
        except Exception as error:
            in_use = isinstance(error.__cause__, errors.LockNotAvailable)
        # Driver text can hold the DSN or the file path, so none of it is kept.
        if in_use:
            raise SchemaInUse()
        raise WarehouseUnreachable()

    def _client(self, read_only: bool) -> AbstractContextManager[SqlClientBase[Any]]:
        return scratch_client(
            "adops_staging_copies",
            self._destination(read_only),
            DEFAULT_LAYOUT.adops,
            environment=self._environment,
        )

    def _destination(self, read_only: bool) -> Destination:
        if read_only and isinstance(self._warehouse, ResolvedDuckDb):
            path = duckdb_file(self._project, self._warehouse.path)
            return dlt.destinations.duckdb(credentials=DuckDbCredentials(str(path), read_only=True))
        return warehouse_destination(self._warehouse_kind, self._warehouse, self._project)

    def _limit_lock_waits(self, client: SqlClientBase[Any]) -> None:
        if isinstance(client, Psycopg2SqlClient):
            limit = f"{int(self._schema_lock_seconds * 1000)}ms"
            client.execute_sql("SELECT set_config('lock_timeout', %s, false)", limit)


def _marker_names(client: SqlClientBase[Any], schema: str) -> Collection[object]:
    if not _has_marker_column(client, schema):
        return []
    table = f"{_quoted(schema)}.{_quoted(MARKER_TABLE)}"
    try:
        rows = client.execute_sql(f"SELECT DISTINCT {_quoted(MARKER_COLUMN)} FROM {table}")
    except DatabaseUndefinedRelation:
        return []  # Dropped since the look-up, perhaps with its schema.
    except Exception as error:
        if isinstance(error.__cause__, errors.InsufficientPrivilege):
            return []
        raise
    return [name for (name,) in rows]


def _dependent_views(client: SqlClientBase[Any], schema: str) -> tuple[str, ...]:
    """None on DuckDB, where such a view stays in place and only stops working."""
    if not isinstance(client, Psycopg2SqlClient):
        return ()
    rows = client.execute_sql(DEPENDENT_VIEWS, schema, schema)
    return tuple(sorted(f"{view_schema}.{view}" for view_schema, view in rows))


def _has_marker_column(client: SqlClientBase[Any], schema: str) -> bool:
    found = client.execute_sql(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s AND column_name = %s",
        schema,
        MARKER_TABLE,
        MARKER_COLUMN,
    )
    return bool(found[0][0])


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'
