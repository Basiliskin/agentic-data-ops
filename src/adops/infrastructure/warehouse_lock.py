import fcntl
import hashlib
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import IO

import duckdb
import psycopg

from adops.application.ports import (
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedWarehouse,
    WarehouseLocked,
    WarehouseUnreachable,
)
from adops.infrastructure.warehouse_connections import duckdb_file, duckdb_file_locked

DEFAULT_LOCK_TIMEOUT = 30 * 60
DEFAULT_POLL_SECONDS = 1.0
# How long a run that has the lock waits for the previous holder's process to close DuckDB.
DUCKDB_CLOSE_GRACE_SECONDS = 10
CONNECT_TIMEOUT_SECONDS = 10
# Advisory locks are scoped to one database, so a fixed key gives one lock per Warehouse.
ADVISORY_LOCK_KEY = 0x6164_6F70_735F_6C6B
# Pipeline keys use the two-int4 advisory form, a key space apart from the one-bigint key.
PIPELINE_LOCK_NAMESPACE = 0x6164_6F70
# The dbt Lock is one two-int4 key per Warehouse, in its own namespace.
DBT_LOCK_KEY = (0x6462_745F, 0)
APPLICATION_NAME = "adops-warehouse-lock"

type TryAcquire = Callable[[], bool]
type StepAside = Callable[[], AbstractContextManager[None]]


@dataclass(frozen=True)
class HeldLock:
    """`step_aside` lets other holders in for its block; `still_held` is False once the lock's
    database session has ended, because the lock ended with it."""

    step_aside: StepAside
    still_held: Callable[[], bool]


@contextmanager
def warehouse_lock(
    warehouse: ResolvedWarehouse,
    project_dir: Path,
    environment: str,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
    poll: float = DEFAULT_POLL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    *,
    pipeline: str | None = None,
) -> Iterator[HeldLock]:
    """Hold the lock for the block, waiting up to `timeout` seconds for it.

    On Postgres a `pipeline` run excludes only runs of the same Pipeline and Warehouse-wide
    holders; with no `pipeline` the lock excludes every run. DuckDB has one lock per file.
    In the block of the yielded lock's step-aside a `pipeline` run on Postgres lets Warehouse-wide
    holders in, keeping its Pipeline key, and takes the shared key back within `timeout`.
    Every other lock stays held through it.
    """

    def wait_until(try_acquire: TryAcquire, limit: float) -> bool:
        return _wait_until(try_acquire, limit, poll, sleep, monotonic)

    def wait_for(try_acquire: TryAcquire) -> None:
        if not wait_until(try_acquire, timeout):
            raise WarehouseLocked(environment, timeout)

    def settle(try_acquire: TryAcquire) -> None:
        wait_until(try_acquire, min(timeout, DUCKDB_CLOSE_GRACE_SECONDS))

    if isinstance(warehouse, ResolvedDuckDb):
        lock = _file_lock(duckdb_file(project_dir, warehouse.path), wait_for, settle)
    elif pipeline is None:
        lock = _warehouse_wide_lock(warehouse, environment, timeout)
    else:
        lock = _pipeline_lock(warehouse, pipeline_lock_key(pipeline), wait_for)
    with lock as held:
        yield held


@contextmanager
def dbt_lock(
    warehouse: ResolvedWarehouse,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
    poll: float = DEFAULT_POLL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    *,
    environment: str,
) -> Iterator[None]:
    """Hold the Warehouse-wide dbt Lock for the block, waiting up to `timeout` seconds for it.

    Postgres only: on DuckDB the Warehouse lock already lets one run at a time in.
    """
    if isinstance(warehouse, ResolvedDuckDb):
        yield
        return
    connection = _connect(warehouse)
    acquired = False

    def try_acquire() -> bool:
        nonlocal acquired
        acquired = _query_flag(connection, "SELECT pg_try_advisory_lock(%s, %s)", *DBT_LOCK_KEY)
        return acquired

    try:
        if not _wait_until(try_acquire, timeout, poll, sleep, monotonic):
            raise WarehouseLocked(environment, timeout)
        yield
    finally:
        if acquired:
            with suppress(psycopg.Error):
                connection.execute("SELECT pg_advisory_unlock(%s, %s)", DBT_LOCK_KEY)
        connection.close()


def _wait_until(
    try_acquire: TryAcquire,
    limit: float,
    poll: float,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> bool:
    deadline = monotonic() + limit
    while not try_acquire():
        if monotonic() >= deadline:
            return False
        sleep(poll)
    return True


def pipeline_lock_key(name: str) -> tuple[int, int]:
    """The same pair in every process, unlike hash(), which Python salts per process."""
    digest = hashlib.sha256(name.encode()).digest()
    return PIPELINE_LOCK_NAMESPACE, int.from_bytes(digest[:4], "big", signed=True)


def warehouse_lock_file(project_dir: Path, path: str) -> Path:
    """The file the DuckDB Warehouse lock flocks; it exists once any run has taken the lock."""
    return _lock_file(duckdb_file(project_dir, path))


def _lock_file(warehouse_file: Path) -> Path:
    return warehouse_file.with_name(warehouse_file.name + ".lock")


@contextmanager
def _pipeline_lock(
    warehouse: ResolvedConnection,
    key: tuple[int, int],
    wait_for: Callable[[TryAcquire], None],
) -> Iterator[HeldLock]:
    connection = _connect(warehouse)
    acquired = False
    shared = False

    def take_shared() -> bool:
        nonlocal shared
        shared = _query_flag(
            connection, "SELECT pg_try_advisory_lock_shared(%s)", ADVISORY_LOCK_KEY
        )
        return shared

    def release_shared() -> None:
        nonlocal shared
        _query_flag(connection, "SELECT pg_advisory_unlock_shared(%s)", ADVISORY_LOCK_KEY)
        shared = False

    def try_acquire() -> bool:
        nonlocal acquired
        if not take_shared():
            return False
        acquired = _query_flag(connection, "SELECT pg_try_advisory_lock(%s, %s)", *key)
        if not acquired:
            # Not held while sleeping, so a queued Warehouse-wide holder is not kept waiting.
            release_shared()
        return acquired

    @contextmanager
    def step_aside() -> Iterator[None]:
        release_shared()
        try:
            yield
        finally:
            wait_for(take_shared)

    try:
        wait_for(try_acquire)
        yield HeldLock(step_aside, partial(_session_alive, connection))
    finally:
        if acquired:
            # A broken connection already ended the session, and with it the locks.
            with suppress(psycopg.Error):
                connection.execute("SELECT pg_advisory_unlock(%s, %s)", key)
                if shared:
                    connection.execute("SELECT pg_advisory_unlock_shared(%s)", (ADVISORY_LOCK_KEY,))
        connection.close()


@contextmanager
def _warehouse_wide_lock(
    warehouse: ResolvedConnection, environment: str, timeout: float
) -> Iterator[HeldLock]:
    # A blocking request joins Postgres's lock queue, and queued requests make new shared
    # requests from Pipeline runs fail, so turn-taking Pipeline runs cannot starve it.
    connection = _connect(warehouse)
    try:
        if not _blocking_advisory_lock(connection, timeout):
            raise WarehouseLocked(environment, timeout)
        yield HeldLock(nullcontext, partial(_session_alive, connection))
    finally:
        # Closing the session releases the lock.
        connection.close()


def _blocking_advisory_lock(connection: psycopg.Connection, timeout: float) -> bool:
    # A lock_timeout of 0 would wait for ever, so the shortest wait is 1 ms.
    limit = f"{max(1, int(timeout * 1000))}ms"
    acquired: bool | None
    try:
        connection.execute("SELECT set_config('lock_timeout', %s, false)", (limit,))
        connection.execute("SELECT pg_advisory_lock(%s)", (ADVISORY_LOCK_KEY,))
        acquired = True
    except psycopg.errors.LockNotAvailable:
        acquired = False
    except psycopg.Error:
        acquired = None
    if acquired is None:
        raise WarehouseUnreachable()
    if acquired:
        # Statements later on this session must not inherit the wait limit.
        with suppress(psycopg.Error):
            connection.execute("RESET lock_timeout")
    return acquired


def _connect(warehouse: ResolvedConnection) -> psycopg.Connection:
    try:
        connection = psycopg.connect(
            host=warehouse.host,
            port=warehouse.port,
            dbname=warehouse.database,
            user=warehouse.user,
            password=warehouse.password,
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            application_name=APPLICATION_NAME,
            autocommit=True,
        )
    except psycopg.Error:
        connection = None
    if connection is None:
        raise WarehouseUnreachable()
    return connection


def _session_alive(connection: psycopg.Connection) -> bool:
    # A session that the server ended does not show in `connection.closed` until it is used.
    try:
        connection.execute("SELECT 1")
    except psycopg.Error:
        return False
    return True


def _query_flag(connection: psycopg.Connection, query: str, *params: int) -> bool:
    try:
        row = connection.execute(query, params).fetchone()
    except psycopg.Error:
        row = None
    if row is None:
        raise WarehouseUnreachable()
    return bool(row[0])


@contextmanager
def _file_lock(
    warehouse_file: Path,
    wait_for: Callable[[TryAcquire], None],
    settle: Callable[[TryAcquire], None],
) -> Iterator[HeldLock]:
    # flock belongs to the open file, so a crashed holder's lock clears when its process exits.
    handle = _open_lock_file(_lock_file(warehouse_file))
    with handle:
        wait_for(lambda: _try_flock(handle))
        try:
            # The previous holder releases the lock just before its process exits and closes
            # DuckDB. A file still open after the grace belongs to a program outside adops, and
            # the run reports it.
            settle(lambda: _duckdb_file_free(warehouse_file))
            # The file lock shuts every other holder out, so a run cannot step aside from it, and
            # no other process can end it.
            yield HeldLock(nullcontext, lambda: True)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _open_lock_file(path: Path) -> IO[bytes]:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("ab")
    except OSError:
        handle = None
    if handle is None:
        raise WarehouseUnreachable()
    return handle


def _duckdb_file_free(warehouse_file: Path) -> bool:
    if not warehouse_file.exists():
        return True
    try:
        duckdb.connect(str(warehouse_file), read_only=True).close()
    except duckdb.Error as error:
        # Any other open failure is left for the run itself to report.
        return not duckdb_file_locked(error)
    return True


def _try_flock(handle: IO[bytes]) -> bool:
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True
