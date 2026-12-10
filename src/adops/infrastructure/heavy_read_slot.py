"""The Heavy Read Slot: one heavy read at a time per Server, or per Project without one.

With the Dagster metadata Postgres settings it is a session advisory lock there, shared by the
Server and every CLI run that has those settings; without them it is a flock on a file in the
Project's .adops folder.
"""

import fcntl
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

import psycopg

from adops.application.ports import HeavyReadBusy, HeavyReadSlot
from adops.infrastructure.run_liveness import KEEPALIVES

# Two-int4 key, in a namespace apart from the Warehouse, Pipeline, dbt and Run Liveness keys.
HEAVY_SLOT_KEY = (0x6865_6176, 0)
LOCK_FILE = Path(".adops") / "heavy_read.lock"
POLL_SECONDS = 5.0
CONNECT_TIMEOUT_SECONDS = 10
APPLICATION_NAME = "adops-heavy-read-slot"
DAGSTER_PG_HOST = "DAGSTER_PG_HOST"
DAGSTER_PG_PORT = "DAGSTER_PG_PORT"
DAGSTER_PG_DB = "DAGSTER_PG_DB"
DAGSTER_PG_USER = "DAGSTER_PG_USER"
DAGSTER_PG_PASSWORD = "DAGSTER_PG_PASSWORD"
DAGSTER_PG_SETTINGS = (
    DAGSTER_PG_HOST,
    DAGSTER_PG_PORT,
    DAGSTER_PG_DB,
    DAGSTER_PG_USER,
    DAGSTER_PG_PASSWORD,
)

type StepAside = Callable[[], AbstractContextManager[None]]
type TryAcquire = Callable[[], bool]


class HeavyReadSlotUnreachable(Exception):
    """The Heavy Read Slot's database or lock file could not be used; names no DSN or path."""


@dataclass(frozen=True)
class SlotDatabase:
    host: str
    port: str
    dbname: str
    user: str
    password: str = field(repr=False)


@dataclass(frozen=True)
class Polling:
    poll: float = POLL_SECONDS
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic


def build_heavy_read_slot(project: Path, env: Mapping[str, str]) -> HeavyReadSlot:
    """The Dagster metadata Postgres slot when every DAGSTER_PG_* setting is set, else the
    Project's flock. Opens nothing: a run that reads nothing heavy never connects."""
    if all(env.get(name) for name in DAGSTER_PG_SETTINGS):
        return PostgresHeavyReadSlot(
            SlotDatabase(
                host=env[DAGSTER_PG_HOST],
                port=env[DAGSTER_PG_PORT],
                dbname=env[DAGSTER_PG_DB],
                user=env[DAGSTER_PG_USER],
                password=env[DAGSTER_PG_PASSWORD],
            )
        )
    return FileHeavyReadSlot(project / LOCK_FILE)


@dataclass(frozen=True)
class PostgresHeavyReadSlot:
    """A session advisory lock on a connection of its own, held until the block exits."""

    database: SlotDatabase
    polling: Polling = Polling()

    @contextmanager
    def hold(
        self, wait: float, on_wait: Callable[[], None], step_aside: StepAside
    ) -> Iterator[None]:
        connection = _connect(self.database)
        try:
            _acquire(
                lambda: _try_advisory_lock(connection), wait, on_wait, step_aside, self.polling
            )
            yield
        finally:
            # Closing the session releases the lock.
            connection.close()


@dataclass(frozen=True)
class FileHeavyReadSlot:
    """A flock on `path`, kept open for the whole hold so the lock is not dropped."""

    path: Path
    polling: Polling = Polling()

    @contextmanager
    def hold(
        self, wait: float, on_wait: Callable[[], None], step_aside: StepAside
    ) -> Iterator[None]:
        # flock belongs to the open file, so a crashed holder's lock clears when it exits.
        with _open_lock_file(self.path) as handle:
            _acquire(lambda: _try_flock(handle), wait, on_wait, step_aside, self.polling)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _acquire(
    try_acquire: TryAcquire,
    wait: float,
    on_wait: Callable[[], None],
    step_aside: StepAside,
    polling: Polling,
) -> None:
    if try_acquire():
        return
    if wait <= 0:
        raise HeavyReadBusy()
    on_wait()
    deadline = polling.monotonic() + wait
    while polling.monotonic() < deadline:
        with step_aside():
            polling.sleep(polling.poll)
        if try_acquire():
            return
    raise HeavyReadBusy()


def _connect(database: SlotDatabase) -> psycopg.Connection:
    try:
        connection = psycopg.connect(
            host=database.host,
            port=database.port,
            dbname=database.dbname,
            user=database.user,
            password=database.password,
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            application_name=APPLICATION_NAME,
            autocommit=True,
            **KEEPALIVES,
        )
    except psycopg.Error:
        connection = None
    if connection is None:
        raise HeavyReadSlotUnreachable()
    return connection


def _try_advisory_lock(connection: psycopg.Connection) -> bool:
    try:
        row = connection.execute("SELECT pg_try_advisory_lock(%s, %s)", HEAVY_SLOT_KEY).fetchone()
    except psycopg.Error:
        row = None
    if row is None:
        raise HeavyReadSlotUnreachable()
    return bool(row[0])


def _open_lock_file(path: Path) -> IO[bytes]:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("ab")
    except OSError:
        handle = None
    if handle is None:
        raise HeavyReadSlotUnreachable()
    return handle


def _try_flock(handle: IO[bytes]) -> bool:
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True
