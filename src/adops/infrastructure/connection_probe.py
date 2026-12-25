import os
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path

import duckdb
import psycopg

from adops.application.ports import (
    ConnectorNotInstalledError,
    ResolvedCommunitySource,
    ResolvedConnection,
    ResolvedMongo,
    ResolvedSource,
    WarehouseBusy,
)
from adops.infrastructure.airbyte_connector import (
    ConnectorInstall,
    ConnectorProgram,
    ConnectorRunError,
    ProcessRunner,
    popen_runner,
)
from adops.infrastructure.mongo_source import ClientFactory, answers_ping, mongo_client
from adops.infrastructure.warehouse_connections import (
    duckdb_file,
    duckdb_file_locked,
    source_engine,
)


class DriverConnectionProbe:
    """Opens and closes a connection to answer whether it works; never writes or creates.

    A DuckDB check runs inside `hold`, so a caller can make a run holding the file read as busy.
    """

    def __init__(
        self,
        project_dir: Path,
        hold: Callable[[], AbstractContextManager[object]] = nullcontext,
        mongo_client_factory: ClientFactory = mongo_client,
        connector_runner: ProcessRunner = popen_runner,
    ) -> None:
        self._project_dir = project_dir
        self._hold = hold
        self._mongo_client_factory = mongo_client_factory
        self._connector_runner = connector_runner

    def postgres(self, connection: ResolvedConnection) -> bool:
        try:
            psycopg.connect(
                host=connection.host,
                port=connection.port,
                dbname=connection.database,
                user=connection.user,
                password=connection.password,
                connect_timeout=10,
            ).close()
        except psycopg.Error:
            return False
        return True

    def source(self, connection: ResolvedSource) -> bool:
        if isinstance(connection, ResolvedMongo):
            return answers_ping(connection, self._mongo_client_factory)
        if isinstance(connection, ResolvedCommunitySource):
            return self._connector_check(connection)
        engine = source_engine(connection.kind, connection)
        try:
            engine.connect().close()
        except Exception:
            # Drivers raise their own error types (pymssql, PyMySQL); none may reach the user.
            return False
        finally:
            engine.dispose()
        return True

    def _connector_check(self, connection: ResolvedCommunitySource) -> bool:
        """Never installs: a missing install raises ConnectorNotInstalledError."""
        install = ConnectorInstall(self._project_dir, connection, self._connector_runner)
        if not install.installed():
            raise ConnectorNotInstalledError(connection.label, connection.version)
        try:
            return ConnectorProgram(install, self._connector_runner).check() == "SUCCEEDED"
        except ConnectorRunError:
            return False

    def duckdb(self, path: str) -> bool:
        """Raises WarehouseBusy when another process holds the file."""
        with self._hold():
            return self._duckdb(path)

    def _duckdb(self, path: str) -> bool:
        file = duckdb_file(self._project_dir, path)
        if not file.exists():
            # A first run creates the file, so a writable folder is all it needs.
            return file.parent.is_dir() and os.access(file.parent, os.W_OK)
        try:
            duckdb.connect(str(file), read_only=True).close()
        except duckdb.Error as error:
            busy = duckdb_file_locked(error)
        else:
            return True
        # Raised outside the handler so the DuckDB error, which names the file, is not chained.
        if busy:
            raise WarehouseBusy()
        return False
