"""Run Liveness Locks: a session advisory lock in the Dagster metadata Postgres per CLI run.

Postgres frees a session lock the moment the holding connection dies, so a run whose lock can
be taken has no live process behind it.
"""

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager, suppress

import psycopg

LIVENESS_TAG = "adops/liveness"
LIVENESS_HELD = "lock"
ENVIRONMENT_TAG = "adops/environment"
# Two-int4 keys in a namespace apart from the Pipeline Lock and dbt Lock namespaces.
LIVENESS_NAMESPACE = 0x6C69_7665
APPLICATION_NAME = "adops-run-liveness"
CONNECT_TIMEOUT_SECONDS = 10
# A process killed with its host or network gone leaves no FIN; keepalives end the session.
KEEPALIVES = {
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
}


class LivenessUnavailable(Exception):
    """The Dagster metadata Postgres could not be used for a Run Liveness Lock."""


def liveness_key(run_id: str) -> tuple[int, int]:
    """The same pair in every process: sha256, never the builtin hash Python salts per process."""
    digest = hashlib.sha256(run_id.encode()).digest()
    return LIVENESS_NAMESPACE, int.from_bytes(digest[:4], "big", signed=True)


@contextmanager
def hold_liveness_lock(dsn: str, run_id: str) -> Iterator[None]:
    """Hold the run's lock on a connection of its own until the block exits.

    Never through Dagster's engine: a recycled pooled session silently drops a session lock.
    """
    connection = _connect(dsn)
    try:
        _query(connection, "SELECT pg_advisory_lock(%s, %s)", liveness_key(run_id))
        yield
    finally:
        connection.close()


@contextmanager
def probe_dead(dsn: str, run_id: str) -> Iterator[bool]:
    """Yield True when no process holds the run's lock, keeping it until the block exits."""
    key = liveness_key(run_id)
    connection = _connect(dsn)
    try:
        dead = bool(_query(connection, "SELECT pg_try_advisory_lock(%s, %s)", key))
        try:
            yield dead
        finally:
            if dead:
                with suppress(psycopg.Error):
                    connection.execute("SELECT pg_advisory_unlock(%s, %s)", key)
    finally:
        connection.close()


def _connect(dsn: str) -> psycopg.Connection:
    try:
        connection = psycopg.connect(
            dsn,
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            application_name=APPLICATION_NAME,
            autocommit=True,
            **KEEPALIVES,
        )
    except psycopg.Error:
        connection = None
    if connection is None:
        raise LivenessUnavailable()
    return connection


def _query(connection: psycopg.Connection, query: str, key: tuple[int, int]) -> object:
    try:
        row = connection.execute(query, key).fetchone()
    except psycopg.Error:
        row = None
    if row is None:
        raise LivenessUnavailable()
    return row[0]
