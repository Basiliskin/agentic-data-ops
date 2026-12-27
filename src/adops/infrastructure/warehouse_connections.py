import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

import dlt
import sqlalchemy as sa
from dlt.common.destination import Destination
from dlt.common.normalizers.naming.snake_case import NamingConvention
from dlt.destinations.sql_client import SqlClientBase

from adops.application.ports import (
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedWarehouse,
    WarehouseBusy,
    WarehouseUnreachable,
)
from adops.domain.branch_environment import SchemaLayout

NAMING = NamingConvention()
SOURCE_CONNECT_TIMEOUT_SECONDS = 10
DUCKDB_FILE_LOCKED = "Could not set lock on file"
DEFAULT_LAYOUT = SchemaLayout.default()


def loaded_table_name(table: str) -> str:
    """The name dlt loads a main table under; a `__` in it is kept."""
    return NAMING.normalize_tables_path(table)


def _silence_dlt_logger() -> None:
    # dlt logs load failures with tracebacks and row values to its own stderr handler
    # (propagate=False). It reuses the first handler it finds, so a lone NullHandler keeps
    # it quiet even after dlt resets the level on every pipeline.
    dlt_logger = logging.getLogger("dlt")
    for handler in dlt_logger.handlers[:]:
        dlt_logger.removeHandler(handler)
    dlt_logger.addHandler(logging.NullHandler())
    dlt_logger.propagate = False
    dlt_logger.setLevel(logging.CRITICAL + 1)


_silence_dlt_logger()


class UnknownConnectionKindError(ValueError):
    def __init__(self, role: str, kind: str, known: Mapping[str, Any]) -> None:
        super().__init__(f"unknown {role} kind {kind!r} (known: {', '.join(sorted(known))})")


def _postgres_engine(connection: ResolvedConnection) -> sa.Engine:
    return sa.create_engine(
        sa.URL.create(
            "postgresql+psycopg",
            username=connection.user,
            password=connection.password,
            host=connection.host,
            port=connection.port,
            database=connection.database,
        ),
        connect_args={"connect_timeout": SOURCE_CONNECT_TIMEOUT_SECONDS},
    )


def _mysql_engine(connection: ResolvedConnection) -> sa.Engine:
    return sa.create_engine(
        sa.URL.create(
            "mysql+pymysql",
            username=connection.user,
            password=connection.password,
            host=connection.host,
            port=connection.port,
            database=connection.database,
        ),
        connect_args={"connect_timeout": SOURCE_CONNECT_TIMEOUT_SECONDS},
    )


def _mssql_engine(connection: ResolvedConnection) -> sa.Engine:
    return sa.create_engine(
        sa.URL.create(
            "mssql+pymssql",
            username=connection.user,
            password=connection.password,
            host=connection.host,
            port=connection.port,
            database=connection.database,
        ),
        connect_args={"login_timeout": SOURCE_CONNECT_TIMEOUT_SECONDS},
    )


def _sqlite_engine(connection: ResolvedConnection) -> sa.Engine:
    return sa.create_engine(sa.URL.create("sqlite", database=connection.database))


def local_state_dir(project_dir: Path, environment: str) -> Path:
    """dlt's local state, the Incremental cursor included, is kept apart per Environment."""
    return project_dir / ".adops" / "dlt" / environment


def duckdb_file(project_dir: Path, path: str) -> Path:
    """A relative DuckDB path belongs to the Project folder, not the process cwd."""
    return project_dir / path


def _postgres_destination(
    connection: ResolvedConnection, _project_dir: Path, **options: Any
) -> Destination:
    return dlt.destinations.postgres(
        credentials={
            "host": connection.host,
            "port": connection.port,
            "database": connection.database,
            "username": connection.user,
            "password": connection.password,
        },
        # A full refresh lands in the staging schema first and replaces the table in one
        # transaction, so a Transform reading it meanwhile never sees it truncated and empty.
        **{"replace_strategy": "insert-from-staging", **options},
    )


def _duckdb_destination(
    connection: ResolvedDuckDb, project_dir: Path, **options: Any
) -> Destination:
    return dlt.destinations.duckdb(
        credentials=str(duckdb_file(project_dir, connection.path)), **options
    )


SOURCE_ENGINES: dict[str, Callable[[ResolvedConnection], sa.Engine]] = {
    "postgres": _postgres_engine,
    "mysql": _mysql_engine,
    "mssql": _mssql_engine,
    "sqlite": _sqlite_engine,
}

WAREHOUSE_DESTINATIONS: dict[str, Callable[..., Destination]] = {
    "postgres": _postgres_destination,
    "duckdb": _duckdb_destination,
}


def source_engine(kind: str, connection: ResolvedConnection) -> sa.Engine:
    if kind not in SOURCE_ENGINES:
        raise UnknownConnectionKindError("Source", kind, SOURCE_ENGINES)
    return SOURCE_ENGINES[kind](connection)


def warehouse_destination(
    kind: str,
    connection: ResolvedWarehouse,
    project_dir: Path,
    *,
    branch_schemas: bool = False,
    **options: Any,
) -> Destination:
    if kind not in WAREHOUSE_DESTINATIONS:
        raise UnknownConnectionKindError("Warehouse", kind, WAREHOUSE_DESTINATIONS)
    if branch_schemas:
        # dlt would otherwise collapse the "__" in Branch Schema names to "_".
        options["enable_dataset_name_normalization"] = False
    return WAREHOUSE_DESTINATIONS[kind](connection, project_dir, **options)


@contextmanager
def warehouse_client(pipeline: dlt.Pipeline) -> Iterator[SqlClientBase[Any]]:
    """Opens the Warehouse sql_client, turning a failed connect into WarehouseUnreachable.

    A DuckDB file another process holds raises WarehouseBusy instead.
    """
    with ExitStack() as stack:
        busy = False
        try:
            client = stack.enter_context(pipeline.sql_client())
        except Exception as error:
            client, busy = None, duckdb_file_locked(error)
        if busy:
            raise WarehouseBusy()
        if client is None:
            raise WarehouseUnreachable()
        yield client


def duckdb_file_locked(error: BaseException) -> bool:
    """Whether DuckDB refused to open a file because another process holds it."""
    found: BaseException | None = error
    while found is not None:
        if DUCKDB_FILE_LOCKED in str(found):
            return True
        found = found.__cause__ or found.__context__
    return False
