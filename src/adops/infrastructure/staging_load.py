"""The Staging Copy a staged Full Refresh loads into, and the Swap that makes it visible.

A staged table loads into a schema only its Step uses, through a pipeline of its own, so
yesterday's table stays whole until every Check has passed. The Swap then empties the visible
table and copies the new rows in, in one transaction, which keeps the table itself, its grants
and the views on it.
"""

import base64
import hashlib
import shutil
from collections.abc import Callable, Collection, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

import dlt
from dlt.common.destination import Destination
from dlt.destinations.impl.postgres.sql_client import Psycopg2SqlClient
from dlt.destinations.sql_client import SqlClientBase
from psycopg2 import errors

from adops.application.ports import WarehouseBusy, WarehouseUnreachable
from adops.application.run_pipeline import SyncFailedError
from adops.domain.branch_environment import MAX_IDENTIFIER_BYTES, SchemaLayout
from adops.domain.pipeline import SyncStep
from adops.infrastructure.raw_tables import drop_loaded_table

# As long as the "_staging" name the Branch name budget reserves: heavy_ + _ + 5 = raw_ + _staging.
TOKEN_LENGTH = 5
REPLACE_STRATEGY = "truncate-and-insert"
SWAP_ATTEMPTS = 5
POSTGRES_SCHEMA_CATALOGUE = "pg_namespace"
CLEAN_UP_FAILED = (
    "The new rows are visible, but the Staging Copy {schema} could not be dropped; "
    "the Step's next staged load drops it"
)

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


class StagingCopyLostError(RuntimeError):
    """The Staging Copy of a load that reported rows is gone."""


@dataclass(frozen=True)
class StagingCopy:
    """One Step's Staging Copies: its staging pipeline, local folder and tables in the Warehouse.

    `connect` opens the Warehouse through the Step's own pipeline, so its dataset is the
    visible raw schema.
    """

    pipelines_dir: Path
    pipeline_name: str
    schema: str
    old_shared_schema: str
    where: str
    tables: tuple[str, ...]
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
            staging_schema(layout, step.source, pipeline, step.name),
            _old_shared_schema(layout, step.source),
            f"Pipeline {pipeline}, Step {step.name}",
            tuple(table.name for table in step.tables),
            connect,
        )

    def open(self, destination: Destination) -> dlt.Pipeline:
        """Drops whatever a killed run left for the Step, then opens an empty Staging Copy."""
        self.clear()
        self._in_warehouse("clearing its Staging Copy failed", self._leave_old_shared_schema)
        return open_staging(self.pipelines_dir, self.pipeline_name, destination, self.schema)

    def swap(self, rows: Mapping[str, int]) -> tuple[str, ...]:
        """`rows` are the rows loaded per table, Child tables included, by loaded name.

        Returns a note when the Staging Copy could not be dropped afterwards.
        """
        self._in_warehouse("swap failed", lambda c: swap(c, c.dataset_name, self.schema, rows))
        try:
            self.clear()
        except (SyncFailedError, WarehouseUnreachable, WarehouseBusy):
            # The new rows are visible, so the Step has not failed.
            return (CLEAN_UP_FAILED.format(schema=self.schema),)
        return ()

    def clear(self) -> None:
        remove_local(self.pipelines_dir, self.pipeline_name)
        self._in_warehouse(
            "clearing its Staging Copy failed", lambda client: clear(client, self.schema)
        )

    def _leave_old_shared_schema(self, client: SqlClientBase[Any]) -> None:
        """Older adops versions share one schema between all Steps on a Source and may still be
        loading there, so only this Step's tables go."""
        with client.with_alternative_dataset_name(self.old_shared_schema):
            for table in self.tables:
                drop_loaded_table(client, table)

    def _in_warehouse(self, failed: str, work: Callable[[SqlClientBase[Any]], None]) -> None:
        try:
            with self.connect() as client:
                work(client)
        except (WarehouseUnreachable, WarehouseBusy):
            raise
        except Exception:
            # Driver text can hold host:port, secrets and row values, so none of it is kept.
            raise SyncFailedError(f"{self.where}: {failed}") from None


def staging_schema(layout: SchemaLayout, source: str, pipeline: str, step: str) -> str:
    """`heavy_<source>_<token>` with the raw schema's Branch prefix; the token is the Step's own.

    Never `<raw>_staging`, which dlt empties at the start of every load, and never `raw_...`,
    which could be the raw schema of another Source. A Source name too long for Postgres is cut;
    the token still tells it apart.
    """
    digest = hashlib.sha256("\0".join((pipeline, step, source)).encode()).digest()
    token = base64.b32encode(digest).decode()[:TOKEN_LENGTH].lower()
    shared = _old_shared_schema(layout, source)
    return f"{shared[: MAX_IDENTIFIER_BYTES - TOKEN_LENGTH - 1]}_{token}"


def _old_shared_schema(layout: SchemaLayout, source: str) -> str:
    return f"{layout.prefix}heavy_{source}"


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


def swap(client: SqlClientBase[Any], visible: str, staging: str, tables: Mapping[str, int]) -> None:
    """Make each table's Staging Copy the visible table, all tables in one transaction.

    `tables` maps each table to the rows its load reported. On Postgres a Swap that clashes with
    another transaction starts again from the beginning.
    """
    for _ in range(SWAP_ATTEMPTS - 1):
        try:
            return _swap_once(client, visible, staging, tables)
        except Exception as error:
            if not _is_clash(error.__cause__):
                raise
    _swap_once(client, visible, staging, tables)


def _is_clash(driver_error: BaseException | None) -> bool:
    if isinstance(driver_error, errors.UniqueViolation):
        # Two transactions creating one schema: IF NOT EXISTS cannot see the other's yet.
        return driver_error.diag.table_name == POSTGRES_SCHEMA_CATALOGUE
    return isinstance(driver_error, errors.DeadlockDetected)


def _swap_once(
    client: SqlClientBase[Any], visible: str, staging: str, tables: Mapping[str, int]
) -> None:
    with client.begin_transaction():
        if _is_postgres(client):
            _lock_present(client, visible, tables)
        for table, rows in tables.items():
            _swap_table(client, visible, staging, table, rows)


def _lock_present(client: SqlClientBase[Any], visible: str, tables: Collection[str]) -> None:
    """The lock TRUNCATE needs, taken on all tables at once and in the same order by every Swap."""
    present = [
        _qualified(client, visible, table)
        for table in sorted(tables)
        if _columns(client, visible, table)
    ]
    if present:
        client.execute_sql(f"LOCK TABLE {', '.join(present)} IN ACCESS EXCLUSIVE MODE")


def clear(client: SqlClientBase[Any], schema: str) -> None:
    client.execute_sql(f"DROP SCHEMA IF EXISTS {client.escape_column_name(schema)} CASCADE")


def _swap_table(
    client: SqlClientBase[Any], visible: str, staging: str, table: str, rows: int
) -> None:
    columns = _columns(client, staging, table)
    present = {name for name, _ in _columns(client, visible, table)}
    target = _qualified(client, visible, table)
    if not columns:
        # dlt creates no table for a read of zero rows, so the new Full Refresh is empty.
        if rows:
            raise StagingCopyLostError()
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


def _qualified(client: SqlClientBase[Any], schema: str, table: str) -> str:
    return f"{client.escape_column_name(schema)}.{client.escape_column_name(table)}"
