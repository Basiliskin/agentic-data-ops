"""The Staging Copy a heavy Full Refresh loads into, and the Swap that makes it visible.

A heavy table loads into `heavy_<source>` through a pipeline of its own, so yesterday's table
stays whole until every Check has passed. The Swap then empties the visible table and copies the
new rows in, in one transaction, which keeps the table itself, its grants and the views on it.
"""

import shutil
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

import dlt
from dlt.common.destination import Destination
from dlt.common.normalizers.naming.snake_case import NamingConvention
from dlt.common.schema.utils import normalize_schema_name
from dlt.destinations.impl.postgres.sql_client import Psycopg2SqlClient
from dlt.destinations.sql_client import SqlClientBase

from adops.application.ports import WarehouseBusy, WarehouseUnreachable
from adops.application.run_pipeline import SyncFailedError
from adops.domain.branch_environment import SchemaLayout
from adops.domain.document_shape import is_child_table
from adops.domain.pipeline import SyncStep

NAMING = NamingConvention()
DLT_TABLE_PREFIX = "_dlt_"
REPLACE_STRATEGY = "truncate-and-insert"

type Connect = Callable[[], AbstractContextManager[SqlClientBase[Any]]]

_POSTGRES_COLUMNS = (
    "SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
    "JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = %s AND c.relname = %s AND a.attnum > 0 AND NOT a.attisdropped "
    "ORDER BY a.attnum"
)
_DUCKDB_COLUMNS = (
    "SELECT column_name, data_type FROM information_schema.columns "
    "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position"
)


@dataclass(frozen=True)
class StagingCopy:
    """One Step's Staging Copies: its staging pipeline, local folder and tables in the Warehouse.

    `connect` opens the Warehouse through the Step's own pipeline, so its dataset is the
    visible raw schema.
    """

    pipelines_dir: Path
    pipeline_name: str
    schema: str
    where: str
    loaded_names: Mapping[str, str]
    connect: Connect

    @classmethod
    def for_step(
        cls,
        pipelines_dir: Path,
        pipeline: str,
        step: SyncStep,
        layout: SchemaLayout,
        connect: Connect,
    ) -> Self:
        return cls(
            pipelines_dir,
            staging_pipeline_name(pipeline, step.name),
            staging_schema(layout, step.source),
            f"Pipeline {pipeline}, Step {step.name}",
            {table.name: NAMING.normalize_table_identifier(table.name) for table in step.tables},
            connect,
        )

    def open(self, destination: Destination) -> dlt.Pipeline:
        return open_staging(self.pipelines_dir, self.pipeline_name, destination, self.schema)

    def swap(self, tables: Collection[str], children: Collection[str] = ()) -> None:
        """`children` are the Child tables of a collection, swapped in the same transaction."""
        loaded = self._loaded(tables) + sorted(children)
        self._in_warehouse("swap failed", lambda c: swap(c, c.dataset_name, self.schema, loaded))
        self.clear(tables)

    def clear(self, tables: Collection[str]) -> None:
        remove_local(self.pipelines_dir, self.pipeline_name)
        loaded = self._loaded(tables)
        self._in_warehouse(
            "clearing its Staging Copy failed",
            lambda client: clear(client, self.schema, self.pipeline_name, loaded),
        )

    def _loaded(self, tables: Collection[str]) -> list[str]:
        return [loaded for name, loaded in self.loaded_names.items() if name in tables]

    def _in_warehouse(self, failed: str, work: Callable[[SqlClientBase[Any]], None]) -> None:
        try:
            with self.connect() as client:
                work(client)
        except (WarehouseUnreachable, WarehouseBusy):
            raise
        except Exception:
            # Driver text can hold host:port, secrets and row values, so none of it is kept.
            raise SyncFailedError(f"{self.where}: {failed}") from None


def staging_schema(layout: SchemaLayout, source: str) -> str:
    """`heavy_<source>` with the raw schema's Branch prefix.

    Never `<raw>_staging`, which dlt empties at the start of every load, and never `raw_...`,
    which could be the raw schema of another Source.
    """
    prefix = layout.raw(source).removesuffix(f"raw_{source}")
    return f"{prefix}heavy_{source}"


def staging_pipeline_name(pipeline: str, step: str) -> str:
    """The hyphen keeps it apart from every Step's own pipeline name."""
    return f"adops_{pipeline}_{step}-heavy"


def open_staging(
    pipelines_dir: Path, name: str, destination: Destination, schema: str
) -> dlt.Pipeline:
    """A staging pipeline with an empty folder, so a load left by a killed run is never replayed."""
    remove_local(pipelines_dir, name)
    pipeline = dlt.pipeline(
        pipeline_name=name,
        pipelines_dir=str(pipelines_dir),
        destination=destination,
        dataset_name=schema,
    )
    pipeline.config.restore_from_destination = False
    return pipeline


def remove_local(pipelines_dir: Path, name: str) -> None:
    shutil.rmtree(pipelines_dir / name, ignore_errors=True)


def swap(client: SqlClientBase[Any], visible: str, staging: str, tables: Sequence[str]) -> None:
    """Make each table's Staging Copy the visible table, all tables in one transaction."""
    with client.begin_transaction():
        for table in tables:
            _swap_table(client, visible, staging, table)


def clear(
    client: SqlClientBase[Any], schema: str, pipeline_name: str, tables: Collection[str]
) -> None:
    """Drop `tables` and their Child tables from the Staging Copy schema with the staging
    pipeline's dlt rows.

    The schema goes too once no data table is left in it; while another Step's Staging Copy is
    still there, only this Step's own rows are removed.
    """
    present = _tables(client, schema)
    if present is None:
        return
    dropped = {
        name
        for name in present
        if name in tables or any(is_child_table(name, table) for table in tables)
    }
    for table in sorted(dropped):
        client.execute_sql(f"DROP TABLE {_qualified(client, schema, table)}")
    others = {t for t in present - dropped if not t.startswith(DLT_TABLE_PREFIX)}
    if not others:
        client.execute_sql(f"DROP SCHEMA {client.escape_column_name(schema)} CASCADE")
        return
    owners = {
        "_dlt_loads": ("schema_name", normalize_schema_name(pipeline_name)),
        "_dlt_version": ("schema_name", normalize_schema_name(pipeline_name)),
        "_dlt_pipeline_state": ("pipeline_name", pipeline_name),
    }
    for table, (column, owner) in owners.items():
        if table in present:
            client.execute_sql(
                f"DELETE FROM {_qualified(client, schema, table)} WHERE {column} = %s", owner
            )


def _swap_table(client: SqlClientBase[Any], visible: str, staging: str, table: str) -> None:
    columns = _columns(client, staging, table)
    present = {name for name, _ in _columns(client, visible, table)}
    target = _qualified(client, visible, table)
    if not columns:
        # dlt creates no table for a read of zero rows, so the new Full Refresh is empty.
        if present:
            client.execute_sql(_emptied(client, target))
        return
    names = ", ".join(client.escape_column_name(name) for name, _ in columns)
    selected = f"SELECT {names} FROM {_qualified(client, staging, table)}"
    if not present:
        client.execute_sql(f"CREATE SCHEMA IF NOT EXISTS {client.escape_column_name(visible)}")
        client.execute_sql(f"CREATE TABLE {target} AS {selected} {_no_rows(client)}")
    for name, column_type in columns:
        if present and name not in present:
            column = client.escape_column_name(name)
            client.execute_sql(f"ALTER TABLE {target} ADD COLUMN {column} {column_type}")
    client.execute_sql(_emptied(client, target))
    client.execute_sql(f"INSERT INTO {target} ({names}) {selected}")


def _is_postgres(client: SqlClientBase[Any]) -> bool:
    return isinstance(client, Psycopg2SqlClient)


def _no_rows(client: SqlClientBase[Any]) -> str:
    return "WITH NO DATA" if _is_postgres(client) else "LIMIT 0"


def _emptied(client: SqlClientBase[Any], target: str) -> str:
    return f"TRUNCATE {target}" if _is_postgres(client) else f"DELETE FROM {target}"


def _columns(client: SqlClientBase[Any], schema: str, table: str) -> list[tuple[str, str]]:
    query = _POSTGRES_COLUMNS if _is_postgres(client) else _DUCKDB_COLUMNS
    return [(name, column_type) for name, column_type in client.execute_sql(query, schema, table)]


def _tables(client: SqlClientBase[Any], schema: str) -> set[str] | None:
    """The tables in `schema`; None when the schema does not exist."""
    schemas = client.execute_sql(
        "SELECT count(*) FROM information_schema.schemata "
        "WHERE catalog_name = current_database() AND schema_name = %s",
        schema,
    )
    if not schemas[0][0]:
        return None
    rows = client.execute_sql(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = %s", schema
    )
    return {name for (name,) in rows}


def _qualified(client: SqlClientBase[Any], schema: str, table: str) -> str:
    return f"{client.escape_column_name(schema)}.{client.escape_column_name(table)}"
