import re
import shutil
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import dlt
from dlt.common.destination import Destination
from dlt.destinations.impl.postgres.sql_client import Psycopg2SqlClient
from dlt.destinations.sql_client import SqlClientBase

from adops.application.ports import ResolvedWarehouse, WarehouseUnreachable
from adops.domain.branch_environment import BRANCH_PREFIX, STAGE
from adops.infrastructure.dlt_state_folder import ensure_warehouse_identity
from adops.infrastructure.warehouse_connections import (
    DEFAULT_LAYOUT,
    NAMING,
    local_state_dir,
    warehouse_client,
    warehouse_destination,
)

BRANCH_ENVIRONMENT = re.compile(re.escape(BRANCH_PREFIX) + r"[a-z0-9_]+")
# Two-int4 advisory key; its first int differs from the Pipeline Lock namespace.
ADOPS_DDL_LOCK_KEY = (0x6464_6C5F, 0x6164_6F70)


@contextmanager
def scratch_client(
    pipeline_name: str, destination: Destination, dataset_name: str, *, environment: str
) -> Iterator[SqlClientBase[Any]]:
    """Opens the Warehouse through a dlt pipeline in a throwaway folder.

    The adops stores keep no local dlt state, and a shared folder breaks when two run processes
    attach the same pipeline name at once.
    """
    with TemporaryDirectory(prefix=f"adops-{environment}-") as pipelines_dir:
        pipeline = dlt.pipeline(
            pipeline_name=pipeline_name,
            pipelines_dir=pipelines_dir,
            destination=destination,
            dataset_name=dataset_name,
        )
        with warehouse_client(pipeline) as client:
            yield client


def create_adops_tables(
    client: SqlClientBase[Any],
    tables: Mapping[str, str],
    added_columns: Mapping[str, Mapping[str, str]] | None = None,
) -> None:
    """Creates the client's schema and each missing table, given as name -> column definitions.

    `added_columns` (table -> column -> type) names columns added after a table first shipped:
    CREATE TABLE IF NOT EXISTS never alters a table an older adops created, so they are added.
    Two Postgres sessions creating the same schema, table or column at once can fail on a catalog
    unique index, so there the DDL runs under a transaction-scoped advisory lock. DuckDB has one
    writer.
    """
    added = added_columns or {}
    if not isinstance(client, Psycopg2SqlClient):
        _create_tables(client, tables, added)
        return
    with client.begin_transaction():
        client.execute_sql("SELECT pg_advisory_xact_lock(%s, %s)", *ADOPS_DDL_LOCK_KEY)
        _create_tables(client, tables, added)


def table_columns(client: SqlClientBase[Any], table: str) -> set[str]:
    """The column names of a table in the client's schema; empty when the table does not exist."""
    rows = client.execute_sql(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s",
        client.dataset_name,
        table,
    )
    return {name for (name,) in rows}


def _create_tables(
    client: SqlClientBase[Any],
    tables: Mapping[str, str],
    added_columns: Mapping[str, Mapping[str, str]],
) -> None:
    if not client.has_dataset():
        client.create_dataset()
    for table, columns in tables.items():
        qualified = client.make_qualified_table_name(table)
        client.execute_sql(f"CREATE TABLE IF NOT EXISTS {qualified} ({columns})")
        wanted = added_columns.get(table, {})
        if not wanted:
            continue
        # Checked first so a table that already has the columns is not locked by an ALTER.
        present = table_columns(client, table)
        for name, column_type in wanted.items():
            if name not in present:
                client.execute_sql(
                    f"ALTER TABLE {qualified} ADD COLUMN IF NOT EXISTS {name} {column_type}"
                )


class WarehouseSchemaAdmin:
    """The WarehouseSchemas port over stage's Warehouse, Postgres or DuckDB (read-write).

    `warehouse_identity` is the Warehouse Identity of stage's Warehouse block.
    """

    def __init__(self, project: Path, warehouse_kind: str, warehouse_identity: str) -> None:
        self._project = project
        self._warehouse_kind = warehouse_kind
        self._warehouse_identity = warehouse_identity

    def list_schemas(self, warehouse: ResolvedWarehouse) -> list[str]:
        return self._in_warehouse(warehouse, _list_schemas)

    def drop(self, warehouse: ResolvedWarehouse, schema: str) -> None:
        self._in_warehouse(warehouse, lambda client: _drop_schema(client, schema))

    def none_exist(self, warehouse: ResolvedWarehouse, tables: Collection[tuple[str, str]]) -> bool:
        """True when the Warehouse has none of the (Source, table) raw tables; False for none.

        Table names are compared as dlt loads them (snake_case).
        """
        if not tables:
            return False
        wanted = {
            (DEFAULT_LAYOUT.raw(source), NAMING.normalize_table_identifier(table))
            for source, table in tables
        }
        schemas = sorted({schema for schema, _ in wanted})
        try:
            with scratch_client(
                "adops_table_probe",
                warehouse_destination(self._warehouse_kind, warehouse, self._project),
                DEFAULT_LAYOUT.adops,
                environment="probe",
            ) as client:
                rows = client.execute_sql(
                    "SELECT table_schema, table_name FROM information_schema.tables "
                    f"WHERE table_schema IN ({', '.join(['%s'] * len(schemas))})",
                    *schemas,
                )
                return wanted.isdisjoint((schema, name) for schema, name in rows)
        except Exception:
            pass
        # Driver text can hold the DSN or the file path, so none is kept.
        raise WarehouseUnreachable()

    def _in_warehouse[T](
        self, warehouse: ResolvedWarehouse, work: Callable[[SqlClientBase[Any]], T]
    ) -> T:
        try:
            with warehouse_client(self._pipeline(warehouse)) as client:
                return work(client)
        except Exception:
            pass
        # Driver text can hold the DSN, the file path or a lock holder's PID, so none is kept.
        raise WarehouseUnreachable()

    def _pipeline(self, warehouse: ResolvedWarehouse) -> dlt.Pipeline:
        state_dir = local_state_dir(self._project, STAGE)
        ensure_warehouse_identity(state_dir, self._warehouse_identity)
        return dlt.pipeline(
            pipeline_name="adops_warehouse_schemas",
            pipelines_dir=str(state_dir),
            destination=warehouse_destination(self._warehouse_kind, warehouse, self._project),
            dataset_name=DEFAULT_LAYOUT.adops,
        )


def _list_schemas(client: SqlClientBase[Any]) -> list[str]:
    rows = client.execute_sql(
        "SELECT schema_name FROM information_schema.schemata "
        "WHERE catalog_name = current_database()"
    )
    return [name for (name,) in rows]


def _drop_schema(client: SqlClientBase[Any], schema: str) -> None:
    quoted = schema.replace('"', '""')
    client.execute_sql(f'DROP SCHEMA IF EXISTS "{quoted}" CASCADE')


class LocalBranchState:
    """The BranchState port: a Branch Environment's dlt state folder under .adops/dlt."""

    def __init__(self, project: Path) -> None:
        self._project = project

    def delete(self, environment: str) -> None:
        if BRANCH_ENVIRONMENT.fullmatch(environment) is None:
            raise ValueError(f"not a Branch Environment name: {environment!r}")
        state = local_state_dir(self._project, environment)
        if state.is_dir():
            shutil.rmtree(state)
