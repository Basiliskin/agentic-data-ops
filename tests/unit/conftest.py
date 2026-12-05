import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from adops.application.ports import ResolvedConnection

# Lets every test directory import the shared fakes, whichever test files are collected.
sys.path.insert(0, str(Path(__file__).parent / "application"))

HOLD_DUCKDB_FILE = (
    "import sys, duckdb; db = duckdb.connect(sys.argv[1]); print('locked', flush=True);"
    " sys.stdin.read()"
)


@contextmanager
def _duckdb_held_by_another_process(path: Path) -> Iterator[None]:
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_DUCKDB_FILE, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"
        yield
    finally:
        holder.kill()
        holder.wait()


@pytest.fixture
def duckdb_held_by_another_process() -> Callable[[Path], AbstractContextManager[None]]:
    """Holds a read-write DuckDB connection on a file from a second process, as a writer would."""
    return _duckdb_held_by_another_process


@pytest.fixture(autouse=True)
def _plain_cli_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keeps Rich from styling CLI output as it does on CI, so tests see plain text."""
    for name in ("GITHUB_ACTIONS", "FORCE_COLOR", "TTY_COMPATIBLE", "TTY_INTERACTIVE"):
        monkeypatch.delenv(name, raising=False)


@dataclass
class Webhook:
    """A local HTTP endpoint that records every POST and GET, answering `status` after `delay`."""

    port: int
    status: int = 200
    delay: float = 0.0
    requests: list[tuple[str, str, bytes]] = field(default_factory=list)
    gets: list[str] = field(default_factory=list)

    def url(self, path: str = "/hook") -> str:
        return f"http://127.0.0.1:{self.port}{path}"


@pytest.fixture
def webhook() -> Iterator[Webhook]:
    hook = Webhook(port=0)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            hook.requests.append((self.path, self.headers["Content-Type"], body))
            time.sleep(hook.delay)
            self.send_response(hook.status)
            self.end_headers()

        def do_GET(self) -> None:
            hook.gets.append(self.path)
            time.sleep(hook.delay)
            self.send_response(hook.status)
            self.end_headers()

        def log_message(self, *_: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    hook.port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield hook
    finally:
        httpd.shutdown()
        httpd.server_close()


TEST_POSTGRES_DSN = "ADOPS_TEST_POSTGRES_DSN"
LOCAL_POSTGRES_HINT = (
    f"{TEST_POSTGRES_DSN} is not set; start Postgres with "
    "`docker run --rm -d -p 55432:5432 -e POSTGRES_PASSWORD=adops postgres:17-alpine` and set "
    f"{TEST_POSTGRES_DSN}=postgresql://postgres:adops@localhost:55432/postgres"
)


@dataclass(frozen=True)
class PostgresTarget:
    dsn: str
    connection: ResolvedConnection
    table: str


@pytest.fixture
def postgres_target() -> Iterator[PostgresTarget]:
    """A freshly created Target table in the test Postgres, dropped after the test."""
    dsn = _test_postgres_dsn()
    params = conninfo_to_dict(dsn)
    connection = _resolved(params, str(params["dbname"]))
    table = f"target_{uuid4().hex[:12]}"
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(
            sql.SQL(
                "CREATE TABLE {} (customer_id integer PRIMARY KEY, email text, total integer)"
            ).format(sql.Identifier(table))
        )
    try:
        yield PostgresTarget(dsn, connection, table)
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def _test_postgres_dsn() -> str:
    dsn = os.environ.get(TEST_POSTGRES_DSN)
    if not dsn:
        pytest.fail(LOCAL_POSTGRES_HINT, pytrace=False)
    return dsn


def _resolved(params: dict[str, object], database: str) -> ResolvedConnection:
    return ResolvedConnection(
        host=str(params.get("host", "localhost")),
        port=int(str(params.get("port", 5432))),
        database=database,
        user=str(params["user"]),
        password=str(params.get("password", "")),
    )


@dataclass(frozen=True)
class PostgresWarehouse:
    connection: ResolvedConnection
    dsn: str

    def rows(self, query: str, *parameters: object) -> list[tuple]:
        with psycopg.connect(self.dsn) as connection:
            return connection.execute(query, parameters).fetchall()

    def execute(self, *statements: str) -> None:
        with psycopg.connect(self.dsn, autocommit=True) as connection:
            for statement in statements:
                connection.execute(statement)

    def schemas(self) -> set[str]:
        return {row[0] for row in self.rows("SELECT schema_name FROM information_schema.schemata")}


@pytest.fixture
def postgres_warehouse() -> Iterator[PostgresWarehouse]:
    """A freshly created, empty database in the test Postgres, dropped after the test."""
    dsn = _test_postgres_dsn()
    params = conninfo_to_dict(dsn)
    database = f"adops_test_{uuid4().hex[:12]}"
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    try:
        yield PostgresWarehouse(
            _resolved(params, database), make_conninfo(**{**params, "dbname": database})
        )
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(database))
            )
