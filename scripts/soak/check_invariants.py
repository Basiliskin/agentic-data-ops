"""Soak Invariant Checker: after a Fault, checks five Invariants against a stage Server's stores.

Reads the Warehouse, the Dagster run storage and the alert receiver's JSONL directly, and prints
one line per Invariant: PASS, FAIL (with indented detail lines) or NOT CHECKED.

Exit codes:
  0  every Invariant passed
  1  at least one Invariant failed; each is named on a FAIL line
  2  setup error (a store is unreachable, a bad argument or file); no Invariant was judged
  3  nothing failed, but at least one Invariant was NOT CHECKED (a DuckDB Warehouse stayed locked)

It only reads, apart from the optional --save-samples file. It prints names, counts, ids and
times, never a value from .env or a DSN.
"""

import argparse
import fcntl
import json
import re
import sys
import time
import tomllib
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import psycopg
import yaml
from dlt.pipeline.state_sync import decompress_state

from adops.application.alerts import (
    STALE_RUN_MESSAGE,
    TABLE_RECOVERED_MESSAGE,
    TABLE_STALE_MESSAGE,
    FailureAlert,
    StaleRunAlert,
    TableRecoveredNotice,
    TableStaleAlert,
)
from adops.application.ports import LOADED, StepStatus
from adops.domain.checks import SyncMode
from adops.domain.loader import load_pipeline
from adops.domain.pipeline import Pipeline, SyncStep
from adops.infrastructure.dagster_server import MAX_RETRIES, PIPELINE_TAG
from adops.infrastructure.load_history_store import LOAD_HISTORY_TABLE

EXIT_PASS, EXIT_FAIL, EXIT_SETUP, EXIT_NOT_CHECKED = 0, 1, 2, 3
INVARIANTS = (
    "no-duplicate-primary-keys",
    "cursor-never-moves-back",
    "one-alert-per-failed-run",
    "load-records-match",
    "next-tick-succeeds",
)
WAREHOUSE_INVARIANTS = frozenset(
    {"no-duplicate-primary-keys", "cursor-never-moves-back", "load-records-match"}
)
DEFAULT_ALERTS = Path("/var/lib/adops-soak/alerts.jsonl")
DEFAULT_INVARIANTS_FILE = Path(__file__).with_name("invariants.toml")
SCHEDULE_TAG = "dagster/schedule_name"
FINISHED = ("SUCCESS", "FAILURE", "CANCELED")
# A Load Record set belongs to a Dagster run when its first Step started inside the run's window.
RUN_WINDOW_GRACE = timedelta(seconds=5)
# Steps that did not run in an attempt write no Load Record (h21, h23).
NO_RECORD_STATUSES = frozenset(
    {str(StepStatus.UNCHANGED), str(StepStatus.DEFERRED), str(StepStatus.PASSED_EARLIER)}
)
PASSED_OUTCOMES = frozenset({LOADED, str(StepStatus.PASSED)})
# Only run outcomes count: freshness alerts (TableStaleAlert, TableRecoveredNotice) say nothing
# about whether a run failed.
COUNTED_ALERTS = (FailureAlert, StaleRunAlert)
NOT_COUNTED_ALERTS = (TableStaleAlert, TableRecoveredNotice)
FRESHNESS_MESSAGES = frozenset({TABLE_STALE_MESSAGE, TABLE_RECOVERED_MESSAGE})
LOCK_ATTEMPTS = 20
LOCK_POLL_SECONDS = 0.5
TICK_POLL_SECONDS = 10
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class SetupError(Exception):
    """A message that is safe to print: it names the store, never its address or password."""


class WarehouseLocked(Exception):
    pass


class MissingTable(Exception):
    pass


@dataclass
class Verdict:
    invariant: str
    failures: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    not_checked: str | None = None

    @property
    def status(self) -> str:
        if self.not_checked is not None:
            return "NOT CHECKED"
        return "FAIL" if self.failures else "PASS"


@dataclass(frozen=True)
class Served:
    job: str
    pipeline: Pipeline


@dataclass(frozen=True)
class Server:
    env: dict[str, str]
    project: Path
    environment: str
    warehouse: dict[str, Any]
    served: tuple[Served, ...]

    def pipeline_names(self, job: str) -> set[str]:
        return {job} | {s.pipeline.name for s in self.served if s.job == job}

    def by_name(self, name: str) -> Served | None:
        return next((s for s in self.served if s.pipeline.name == name), None)


@dataclass(frozen=True)
class BackfillWindow:
    pipeline: str
    table: str
    start: datetime
    end: datetime | None
    cursor_before: datetime | None

    def covers(self, moment: datetime) -> bool:
        return self.start <= moment and (self.end is None or moment <= self.end)


@dataclass(frozen=True)
class CursorSample:
    value: datetime
    sampled_at: datetime


@dataclass(frozen=True)
class SoakState:
    cursors: dict[str, CursorSample]
    backfills: tuple[BackfillWindow, ...]


@dataclass(frozen=True)
class CurrentCursor:
    key: str
    pipeline: str
    table: str
    value: datetime | None
    raw_max: datetime | None


@dataclass(frozen=True)
class LoadRow:
    run_id: str
    pipeline: str
    step: str
    step_kind: str
    table: str | None
    outcome: str
    started_at: datetime | None


@dataclass(frozen=True)
class DagsterRun:
    run_id: str
    job: str
    status: str
    start: datetime | None
    end: datetime | None
    created: datetime
    schedule: str | None
    server_job: bool
    """Launched by the Server (its job carries PIPELINE_TAG), not by `adops run` or backfill."""


@dataclass(frozen=True)
class ReceivedAlert:
    kind: str
    pipeline: str
    received_at: datetime


@dataclass(frozen=True)
class WarehouseFacts:
    duplicates: dict[str, list[tuple[Any, ...]] | None]
    cursors: list[CurrentCursor]
    load_rows: list[LoadRow]


def utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def parse_time(value: Any) -> datetime:
    if isinstance(value, datetime):
        return utc(value)
    return utc(datetime.fromisoformat(str(value)))


def from_epoch(value: float | None) -> datetime | None:
    return None if value is None else datetime.fromtimestamp(value, UTC)


def stamp(moment: datetime | None) -> str:
    return "-" if moment is None else moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def quoted(name: str) -> str:
    parts = name.split(".")
    if not 1 <= len(parts) <= 2 or not all(IDENTIFIER.match(p) for p in parts):
        raise SetupError(f"not a plain table or column name: {name!r}")
    return ".".join(f'"{p}"' for p in parts)


def read_env(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise SetupError(f"no .env in the Server folder ({path})")
    env: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip("'\"")
    return env


def load_server(server_dir: Path) -> Server:
    env = read_env(server_dir / ".env")
    project = (server_dir / "current").resolve()
    settings_file = project / "adops.yaml"
    if not settings_file.is_file():
        raise SetupError(f"no adops.yaml under {server_dir / 'current'}")
    settings = yaml.safe_load(settings_file.read_text())
    environment = env.get("ADOPS_ENVIRONMENT") or "stage"
    try:
        warehouse = settings["environments"][environment]["warehouse"]
    except (KeyError, TypeError):
        raise SetupError(f"adops.yaml has no warehouse for Environment {environment}") from None
    served = tuple(
        Served(path.stem, load_pipeline(path.read_text()))
        for path in sorted((project / "pipelines").glob("*.yaml"))
    )
    if not served:
        raise SetupError(f"no Pipelines under {project / 'pipelines'}")
    return Server(env, project, environment, warehouse, served)


def read_state(path: Path | None) -> SoakState:
    if path is None or not path.exists():
        return SoakState({}, ())
    try:
        data = json.loads(path.read_text())
        cursors = {
            key: CursorSample(parse_time(s["value"]), parse_time(s["sampled_at"]))
            for key, s in data.get("cursors", {}).items()
        }
        backfills = tuple(
            BackfillWindow(
                w["pipeline"],
                w["table"],
                parse_time(w["start"]),
                None if w.get("end") is None else parse_time(w["end"]),
                None if w.get("cursor_before") is None else parse_time(w["cursor_before"]),
            )
            for w in data.get("backfills", [])
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        raise SetupError(f"--state {path} is not a valid soak state file") from None
    return SoakState(cursors, backfills)


def read_tables(path: Path) -> list[tuple[str, list[str]]]:
    try:
        data = tomllib.loads(path.read_text())
        tables = [(t["name"], list(t["primary_key"])) for t in data["table"]]
    except (OSError, ValueError, KeyError, TypeError):
        raise SetupError(f"{path} is not a valid invariants file") from None
    for name, key in tables:
        quoted(name)
        for column in key:
            quoted(column)
    return tables


class Warehouse:
    def __init__(self, run: Any, placeholder: str, missing: tuple[type[Exception], ...]) -> None:
        self._run = run
        self._placeholder = placeholder
        self._missing = missing

    def rows(self, sql: str, *params: Any) -> list[tuple[Any, ...]]:
        try:
            return self._run(sql.replace("%s", self._placeholder), params)
        except self._missing:
            raise MissingTable() from None


@contextmanager
def open_warehouse(server: Server) -> Iterator[Warehouse]:
    kind = server.warehouse.get("type")
    if kind == "postgres":
        with _postgres_warehouse(server) as warehouse:
            yield warehouse
    elif kind == "duckdb":
        with _duckdb_warehouse(server) as warehouse:
            yield warehouse
    else:
        raise SetupError(f"unsupported Warehouse type {kind!r}")


@contextmanager
def _postgres_warehouse(server: Server) -> Iterator[Warehouse]:
    block = server.warehouse
    try:
        conn = psycopg.connect(
            host=block["host"],
            port=int(block["port"]),
            dbname=block["database"],
            user=block["user"],
            password=server.env.get(block.get("password_env", ""), ""),
            autocommit=True,
            connect_timeout=10,
        )
    except (psycopg.Error, KeyError, ValueError) as error:
        raise SetupError(f"cannot reach the Warehouse ({type(error).__name__})") from None
    with conn:

        def run(sql: str, params: Sequence[Any]) -> list[tuple[Any, ...]]:
            try:
                return conn.execute(sql, params).fetchall()
            except psycopg.errors.UndefinedTable:
                raise
            except psycopg.Error as error:
                raise SetupError(f"Warehouse query failed ({type(error).__name__})") from None

        yield Warehouse(run, "%s", (psycopg.errors.UndefinedTable,))


@contextmanager
def _duckdb_warehouse(server: Server) -> Iterator[Warehouse]:
    path = server.project / server.warehouse["path"]
    lock_path = path.with_name(path.name + ".lock")
    # The same lock file every run takes for the whole run; held only while reading.
    with open(lock_path, "a") as lock:
        for _ in range(LOCK_ATTEMPTS):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(LOCK_POLL_SECONDS)
        else:
            raise WarehouseLocked()
        try:
            try:
                conn = duckdb.connect(str(path), read_only=True)
            except duckdb.Error as error:
                raise SetupError(f"cannot open the Warehouse ({type(error).__name__})") from None
            with conn:

                def run(sql: str, params: Sequence[Any]) -> list[tuple[Any, ...]]:
                    return conn.execute(sql, list(params)).fetchall()

                yield Warehouse(run, "?", (duckdb.CatalogException,))
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def dagster_connection(server: Server, dsn: str | None) -> psycopg.Connection:
    try:
        if dsn is not None:
            return psycopg.connect(dsn, autocommit=True, connect_timeout=10)
        env = server.env
        return psycopg.connect(
            host=env.get("DAGSTER_PG_HOST", "localhost"),
            port=int(env["DAGSTER_PG_PORT"]),
            dbname=env["DAGSTER_PG_DB"],
            user=env["DAGSTER_PG_USER"],
            password=env.get("DAGSTER_PG_PASSWORD", ""),
            autocommit=True,
            connect_timeout=10,
        )
    except (psycopg.Error, KeyError, ValueError) as error:
        raise SetupError(f"cannot reach Dagster run storage ({type(error).__name__})") from None


def dagster_rows(conn: psycopg.Connection, sql: str, *params: Any) -> list[tuple[Any, ...]]:
    try:
        return conn.execute(sql, params).fetchall()
    except psycopg.Error as error:
        raise SetupError(f"Dagster run storage query failed ({type(error).__name__})") from None


RUNS_SQL = (
    "SELECT r.run_id, r.pipeline_name, r.status, r.start_time, r.end_time,"
    " extract(epoch FROM r.create_timestamp AT TIME ZONE 'UTC'),"
    " (SELECT t.value FROM run_tags t WHERE t.run_id = r.run_id AND t.key = %s LIMIT 1),"
    " EXISTS (SELECT 1 FROM run_tags p WHERE p.run_id = r.run_id AND p.key = %s)"
    " FROM runs r"
)


def dagster_runs(conn: psycopg.Connection, since: datetime) -> list[DagsterRun]:
    """Runs that started or ended after `since`, so a run the Fault killed mid-flight counts,
    plus every run not finished yet."""
    rows = dagster_rows(
        conn,
        RUNS_SQL + " WHERE r.end_time >= %s OR coalesce(r.start_time,"
        " extract(epoch FROM r.create_timestamp AT TIME ZONE 'UTC')) >= %s"
        " OR (r.end_time IS NULL AND r.status IN ('QUEUED', 'NOT_STARTED', 'STARTING', 'STARTED'))",
        SCHEDULE_TAG,
        PIPELINE_TAG,
        since.timestamp(),
        since.timestamp(),
    )
    return [_run(row) for row in rows]


def _run(row: tuple[Any, ...]) -> DagsterRun:
    run_id, job, status, start, end, created, schedule, server_job = row
    return DagsterRun(
        run_id,
        job,
        status,
        from_epoch(start),
        from_epoch(end),
        from_epoch(float(created)),
        schedule,
        bool(server_job),
    )


def step_statuses(conn: psycopg.Connection, run: DagsterRun, steps: set[str]) -> dict[str, str]:
    """The per-Step statuses the run's op attached to its final success or failure event."""
    events = dagster_rows(
        conn,
        "SELECT event FROM event_logs WHERE run_id = %s"
        " AND dagster_event_type IN ('STEP_OUTPUT', 'STEP_FAILURE') ORDER BY id",
        run.run_id,
    )
    found: dict[str, str] = {}
    for (event,) in events:
        found = _status_map(json.loads(event), steps) or found
    return found


def _status_map(node: Any, steps: set[str]) -> dict[str, str]:
    """Finds the op's metadata: entries labelled with Step names whose text is the Step status."""
    if isinstance(node, dict):
        entries = node.get("metadata_entries")
        if isinstance(entries, list) and entries:
            pairs = {e.get("label"): _text(e.get("entry_data")) for e in entries}
            if set(pairs) <= steps and None not in pairs.values():
                return pairs  # type: ignore[return-value]
        children: Any = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return {}
    for child in children:
        if found := _status_map(child, steps):
            return found
    return {}


def _text(value: Any) -> str | None:
    if isinstance(value, dict) and isinstance(value.get("text"), str):
        return value["text"]
    return None


def incremental_tables(server: Server) -> Iterator[tuple[Served, SyncStep, Any]]:
    for served in server.served:
        for step in served.pipeline.steps:
            if isinstance(step, SyncStep):
                for table in step.tables:
                    if table.mode is SyncMode.INCREMENTAL:
                        yield served, step, table


def read_warehouse(
    warehouse: Warehouse,
    server: Server,
    tables: list[tuple[str, list[str]]],
    history_table: str,
    since: datetime,
) -> WarehouseFacts:
    duplicates: dict[str, list[tuple[Any, ...]] | None] = {}
    for name, key in tables:
        columns = ", ".join(quoted(c) for c in key)
        try:
            duplicates[name] = warehouse.rows(
                f"SELECT {columns}, count(*) FROM {quoted(name)}"
                f" GROUP BY {columns} HAVING count(*) > 1"
            )
        except MissingTable:
            duplicates[name] = None
    cursors = [
        _current_cursor(warehouse, served, step, table)
        for served, step, table in incremental_tables(server)
    ]
    try:
        rows = warehouse.rows(
            "SELECT run_id, pipeline, step, step_kind, table_name, outcome, started_at"
            f" FROM {quoted(history_table)} WHERE environment = %s AND run_id IN"
            f" (SELECT run_id FROM {quoted(history_table)} WHERE started_at >= %s)",
            server.environment,
            since,
        )
    except MissingTable:
        raise SetupError(f"no Load Record table {history_table} in the Warehouse") from None
    load_rows = [
        LoadRow(r[0], r[1], r[2], r[3], r[4], r[5], None if r[6] is None else utc(r[6]))
        for r in rows
    ]
    return WarehouseFacts(duplicates, cursors, load_rows)


def _current_cursor(
    warehouse: Warehouse, served: Served, step: SyncStep, table: Any
) -> CurrentCursor:
    dataset = f"raw_{step.source}"
    key = f"{served.pipeline.name}/{table.name}"
    dlt_pipeline = f"adops_{served.pipeline.name}_{step.name}"
    try:
        state_rows = warehouse.rows(
            f"SELECT state FROM {quoted(dataset + '._dlt_pipeline_state')}"
            " WHERE pipeline_name = %s ORDER BY version DESC, created_at DESC LIMIT 1",
            dlt_pipeline,
        )
        raw_max = warehouse.rows(
            f"SELECT max({quoted(table.cursor)}) FROM {quoted(dataset + '.' + table.name)}"
        )[0][0]
    except MissingTable:
        return CurrentCursor(key, served.pipeline.name, table.name, None, None)
    value = None
    if state_rows:
        value = _last_value(decompress_state(state_rows[0][0]), table.name, table.cursor)
    return CurrentCursor(
        key, served.pipeline.name, table.name, value, None if raw_max is None else utc(raw_max)
    )


def _last_value(state: dict[str, Any], table: str, cursor: str) -> datetime | None:
    for source in state.get("sources", {}).values():
        incremental = source.get("resources", {}).get(table, {}).get("incremental", {})
        last = incremental.get(cursor, {}).get("last_value")
        if last is not None:
            return parse_time(last)
    return None


def check_duplicates(facts: WarehouseFacts) -> Verdict:
    verdict = Verdict("no-duplicate-primary-keys")
    for name, rows in facts.duplicates.items():
        if rows is None:
            verdict.failures.append(f"{name}: table does not exist")
        elif rows:
            sample = ", ".join(str(r[:-1]) for r in rows[:3])
            verdict.failures.append(
                f"{name}: {len(rows)} primary keys appear more than once, e.g. {sample}"
            )
    return verdict


def check_cursors(facts: WarehouseFacts, state: SoakState, now: datetime) -> Verdict:
    verdict = Verdict("cursor-never-moves-back")
    if not facts.cursors:
        verdict.failures.append("no Incremental table found in the served Pipelines")
    for cursor in facts.cursors:
        _check_cursor(verdict, cursor, state, now)
    return verdict


def _check_cursor(verdict: Verdict, cursor: CurrentCursor, state: SoakState, now: datetime) -> None:
    if cursor.value is None:
        verdict.failures.append(f"{cursor.key}: no saved Incremental cursor in the Warehouse")
        return
    if cursor.raw_max is not None and cursor.value > cursor.raw_max:
        verdict.failures.append(
            f"{cursor.key}: cursor {stamp(cursor.value)} is past the newest loaded row"
            f" {stamp(cursor.raw_max)}"
        )
    windows = [
        w for w in state.backfills if (w.pipeline, w.table) == (cursor.pipeline, cursor.table)
    ]
    if any(w.covers(now) for w in windows):
        verdict.notes.append(f"{cursor.key}: inside a backfill window, a lower cursor is allowed")
        return
    previous = state.cursors.get(cursor.key)
    if previous is not None and cursor.value < previous.value:
        verdict.failures.append(
            f"{cursor.key}: cursor moved back from {stamp(previous.value)}"
            f" (sampled {stamp(previous.sampled_at)}) to {stamp(cursor.value)}"
        )
    for window in windows:
        if window.cursor_before is not None and cursor.value < window.cursor_before:
            verdict.failures.append(
                f"{cursor.key}: cursor {stamp(cursor.value)} is still below"
                f" {stamp(window.cursor_before)}, its value before the backfill that ended"
                f" {stamp(window.end)}"
            )


def wait_for_late_alerts(
    runs: list[DagsterRun], grace: timedelta, sleep: Callable[[float], None] = time.sleep
) -> None:
    """An alert sent by the daemon's sensor may arrive after the run ended, within `grace`."""
    ends = [r.end for r in runs if r.status == "FAILURE" and r.end is not None]
    if ends:
        sleep(max(0.0, (max(ends) + grace - datetime.now(UTC)).total_seconds()))


def read_alerts(path: Path) -> list[ReceivedAlert]:
    # The receiver makes the file on the first alert; until then every failed run has 0 alerts.
    if not path.exists():
        return []
    alerts = []
    for line in path.read_text().splitlines():
        try:
            record = json.loads(line)
            body = record["body"]
            received_at = parse_time(record["received_at"])
        except (ValueError, KeyError, TypeError):
            continue
        kind = alert_kind(body)
        if kind is not None:
            alerts.append(ReceivedAlert(kind, str(body.get("pipeline")), received_at))
    return alerts


def alert_kind(body: Any) -> str | None:
    """The alert's class name, read from the field names its webhook payload carries."""
    if not isinstance(body, dict):
        return None
    keys = set(body) - {"text"}
    for cls in COUNTED_ALERTS + NOT_COUNTED_ALERTS:
        if keys == {f.name for f in fields(cls)}:
            if cls is StaleRunAlert and body.get("message") != STALE_RUN_MESSAGE:
                continue
            if cls in NOT_COUNTED_ALERTS and body.get("message") not in FRESHNESS_MESSAGES:
                continue
            return cls.__name__
    return None


def check_alerts(
    server: Server, runs: list[DagsterRun], alerts: list[ReceivedAlert], grace: timedelta
) -> Verdict:
    verdict = Verdict("one-alert-per-failed-run")
    counted = {cls.__name__ for cls in COUNTED_ALERTS}
    failed = [r for r in runs if r.status == "FAILURE"]
    matched: dict[str, int] = defaultdict(int)
    unmatched = 0
    for alert in (a for a in alerts if a.kind in counted):
        candidates = [
            r
            for r in failed
            if alert.pipeline in server.pipeline_names(r.job)
            and (r.start or r.created) - grace <= alert.received_at <= (r.end or r.created) + grace
        ]
        if not candidates:
            unmatched += 1
            continue
        nearest = min(candidates, key=lambda r: abs((r.end or r.created) - alert.received_at))
        matched[nearest.run_id] += 1
    for run in failed:
        if run.schedule is None:
            continue
        count = matched[run.run_id]
        if count != 1:
            verdict.failures.append(
                f"{run.job} scheduled run {run.run_id[:8]} ended FAILURE at {stamp(run.end)}"
                f" with {count} FailureAlert/StaleRunAlert"
            )
    scheduled = sum(1 for r in failed if r.schedule is not None)
    verdict.notes.append(f"{scheduled} failed scheduled runs since --since")
    if unmatched:
        verdict.notes.append(f"{unmatched} run alerts matched no failed run")
    return verdict


def check_load_records(
    conn: psycopg.Connection,
    server: Server,
    runs: list[DagsterRun],
    rows: list[LoadRow],
    state: SoakState,
    records_from: datetime,
) -> Verdict:
    verdict = Verdict("load-records-match")
    attempts: dict[str, list[LoadRow]] = defaultdict(list)
    for row in rows:
        attempts[row.run_id].append(row)
    by_run: dict[str, list[list[LoadRow]]] = defaultdict(list)
    finished = [r for r in runs if r.status in FINISHED and r.start is not None]
    running = [r for r in runs if r.status not in FINISHED and r.start is not None]
    backfilled = in_progress = 0
    for attempt in sorted(attempts.values(), key=_first_start):
        label = f"Load Record run {attempt[0].run_id[:8]} of {attempt[0].pipeline}"
        served = server.by_name(attempt[0].pipeline)
        if served is None:
            verdict.failures.append(f"{label}: no served Pipeline has this name")
            continue
        verdict.failures.extend(f"{label}: {p}" for p in _shape_problems(attempt, served))
        first = _first_start(attempt)
        windows = [
            r
            for r in finished
            if r.job == served.job
            and r.start - RUN_WINDOW_GRACE <= first <= (r.end or r.start) + RUN_WINDOW_GRACE
        ]
        # The Pipeline Lock keeps a backfill or an `adops run` apart from a Server run, but a run
        # waiting for the lock has a window that spans the other holder. So a set inside a Server
        # run window is that run's first set; a later set that is also inside a backfill window is
        # the backfill's, and one inside the window of an `adops run` with no set yet is that run's.
        owner = next((r for r in windows if r.server_job), None)
        taken = owner is None or bool(by_run[owner.run_id])
        in_backfill = any(
            w.pipeline == served.pipeline.name and w.covers(first) for w in state.backfills
        )
        if in_backfill and taken:
            backfilled += 1
            continue
        if taken:
            cli = next((r for r in windows if not r.server_job and not by_run[r.run_id]), None)
            owner = cli or owner
        owner = owner or next(iter(windows), None)
        if owner is not None:
            by_run[owner.run_id].append(attempt)
        elif any(r.job == served.job and r.start - RUN_WINDOW_GRACE <= first for r in running):
            in_progress += 1
        else:
            verdict.failures.append(
                f"{label}: started {stamp(first)}, inside no Dagster run and no recorded"
                " backfill window"
            )
    for run in finished:
        served = next((s for s in server.served if s.job == run.job), None)
        # A run that started before the first Load Record read has records that were not read.
        if served is not None and run.start >= records_from:
            label = f"{run.job} Dagster run {run.run_id[:8]} ({run.status})"
            problems = _run_problems(conn, run, served, by_run[run.run_id])
            verdict.failures.extend(f"{label}: {p}" for p in problems)
            if run.status == "FAILURE" and not by_run[run.run_id] and not problems:
                verdict.notes.append(
                    f"{label}: no Load Records; the run ended without its op finishing"
                    " (killed or marked stale), so none were written"
                )
    matched = sum(len(sets) for sets in by_run.values())
    verdict.notes.append(
        f"{len(finished)} finished Dagster runs, {len(attempts)} Load Record runs,"
        f" {matched} matched to a Dagster run"
    )
    if backfilled:
        verdict.notes.append(f"{backfilled} Load Record runs matched to a backfill window")
    if in_progress:
        verdict.notes.append(f"{in_progress} Load Record runs belong to runs still in progress")
    return verdict


def _first_start(attempt: list[LoadRow]) -> datetime:
    starts = [r.started_at for r in attempt if r.started_at is not None]
    return min(starts) if starts else datetime.max.replace(tzinfo=UTC)


def _shape_problems(attempt: list[LoadRow], served: Served) -> list[str]:
    steps = {step.name: step for step in served.pipeline.steps}
    problems = []
    rows_by_step: dict[str, list[LoadRow]] = defaultdict(list)
    for row in attempt:
        rows_by_step[row.step].append(row)
    for name, step_rows in rows_by_step.items():
        step = steps.get(name)
        if step is None:
            problems.append(f"row for Step {name}, which the Pipeline does not have")
            continue
        if any(r.step_kind != step.type for r in step_rows):
            problems.append(f"Step {name} recorded with kind other than {step.type}")
        tables = sorted(str(r.table) for r in step_rows)
        expected = sorted(t.name for t in step.tables) if isinstance(step, SyncStep) else ["None"]
        if tables != expected:
            problems.append(
                f"Step {name} has rows for tables {tables}, expected one each of {expected}"
            )
        outcomes = {r.outcome for r in step_rows}
        if len(outcomes) > 1:
            problems.append(f"Step {name} tables have mixed outcomes {sorted(outcomes)}")
        if isinstance(step, SyncStep) and str(StepStatus.PASSED) in outcomes:
            problems.append(f"Sync Step {name} passed but its tables are not '{LOADED}'")
    return problems


def _run_problems(
    conn: psycopg.Connection, run: DagsterRun, served: Served, attempts: list[list[LoadRow]]
) -> list[str]:
    problems = []
    if len(attempts) > MAX_RETRIES + 1:
        problems.append(f"{len(attempts)} Load Record sets, more than {MAX_RETRIES + 1} attempts")
    passed_before: set[str] = set()
    for number, attempt in enumerate(attempts, 1):
        again = sorted({r.step for r in attempt} & passed_before)
        if again:
            problems.append(
                f"attempt {number} has rows for {again}, which passed in an earlier try"
                f" ({StepStatus.PASSED_EARLIER}: must have no Load Record)"
            )
        passed_before |= {r.step for r in attempt if r.outcome in PASSED_OUTCOMES}
    if run.status == "CANCELED" or not run.server_job:
        return problems
    names = {step.name for step in served.pipeline.steps}
    statuses = step_statuses(conn, run, names)
    if run.status == "SUCCESS" and not statuses:
        problems.append("no Step statuses in the run's Dagster events to match against")
    if not attempts:
        ran = [s for s, status in statuses.items() if status not in NO_RECORD_STATUSES]
        if (run.status == "SUCCESS" and (ran or not statuses)) or (run.status == "FAILURE" and ran):
            problems.append("no Load Records for a run whose Steps ran")
        return problems
    final = attempts[-1]
    if run.status == "SUCCESS":
        failed = sorted({r.step for r in final if r.outcome not in PASSED_OUTCOMES})
        if failed:
            problems.append(f"run succeeded but its last attempt records {failed} as not passed")
    recorded = {r.step: r.outcome for r in final}
    for step, status in statuses.items():
        if status in NO_RECORD_STATUSES:
            if step in recorded:
                problems.append(f"Step {step} was {status} and must have no Load Record")
        elif step not in recorded and not (
            status == str(StepStatus.PASSED) and step in passed_before
        ):
            problems.append(f"Step {step} was {status} but has no Load Record")
        elif step in recorded and not _outcome_matches(recorded[step], status):
            problems.append(f"Step {step} was {status} but its Load Record says {recorded[step]}")
    return problems


def _outcome_matches(outcome: str, status: str) -> bool:
    if status == str(StepStatus.PASSED):
        return outcome in PASSED_OUTCOMES
    return outcome == status


def check_next_tick(
    conn: psycopg.Connection, server: Server, after: datetime, timeout: timedelta
) -> Verdict:
    verdict = Verdict("next-tick-succeeds")
    waiting = {s.job: f"{s.job}_schedule" for s in server.served if s.pipeline.schedule is not None}
    if not waiting:
        verdict.failures.append("no served Pipeline has a Schedule")
        return verdict
    seen: dict[str, DagsterRun] = {}
    start_deadline = time.monotonic() + timeout.total_seconds()
    finish_deadline = start_deadline + timeout.total_seconds()
    while waiting:
        for job, schedule in list(waiting.items()):
            run = _first_scheduled_run(conn, schedule, after)
            if run is None:
                continue
            seen[job] = run
            if run.status in FINISHED:
                del waiting[job]
                if run.status != "SUCCESS":
                    verdict.failures.append(
                        f"{job} first scheduled run after {stamp(after)}"
                        f" ({run.run_id[:8]}) ended {run.status}"
                    )
                else:
                    verdict.notes.append(
                        f"{job} run {run.run_id[:8]} succeeded at {stamp(run.end)}"
                    )
        now = time.monotonic()
        if not waiting:
            break
        if now >= finish_deadline or (
            now >= start_deadline and any(j not in seen for j in waiting)
        ):
            break
        time.sleep(TICK_POLL_SECONDS)
    for job in waiting:
        if job in seen:
            verdict.failures.append(
                f"{job} run {seen[job].run_id[:8]} still {seen[job].status} after the wait"
            )
        else:
            verdict.failures.append(
                f"{job}: no scheduled run started within {timeout} after {stamp(after)}"
            )
    return verdict


def _first_scheduled_run(
    conn: psycopg.Connection, schedule: str, after: datetime
) -> DagsterRun | None:
    rows = dagster_rows(
        conn,
        RUNS_SQL + " WHERE EXISTS (SELECT 1 FROM run_tags s WHERE s.run_id = r.run_id"
        " AND s.key = %s AND s.value = %s)"
        " AND extract(epoch FROM r.create_timestamp AT TIME ZONE 'UTC') >= %s"
        " ORDER BY r.create_timestamp LIMIT 1",
        SCHEDULE_TAG,
        PIPELINE_TAG,
        SCHEDULE_TAG,
        schedule,
        after.timestamp(),
    )
    return _run(rows[0]) if rows else None


def records_since(runs: list[DagsterRun], since: datetime) -> datetime:
    """Load Records are read from the earliest start of the runs checked, not only from --since."""
    return min([since] + [r.start for r in runs if r.start is not None])


def save_samples(path: Path, facts: WarehouseFacts, state: SoakState, now: datetime) -> None:
    """Each cursor's high-water mark, so a later rewind still shows against the highest value."""
    cursors = {
        key: {"value": s.value.isoformat(), "sampled_at": s.sampled_at.isoformat()}
        for key, s in state.cursors.items()
    }
    for cursor in facts.cursors:
        previous = state.cursors.get(cursor.key)
        if cursor.value is not None and (previous is None or cursor.value >= previous.value):
            cursors[cursor.key] = {"value": cursor.value.isoformat(), "sampled_at": now.isoformat()}
    backfills = [
        {
            "pipeline": w.pipeline,
            "table": w.table,
            "start": w.start.isoformat(),
            "end": None if w.end is None else w.end.isoformat(),
            "cursor_before": None if w.cursor_before is None else w.cursor_before.isoformat(),
        }
        for w in state.backfills
    ]
    path.write_text(json.dumps({"cursors": cursors, "backfills": backfills}, indent=2) + "\n")


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--server-dir",
        type=Path,
        required=True,
        help="Server folder holding .env and the current link",
    )
    parser.add_argument(
        "--since",
        required=True,
        help="UTC time the Fault started, ISO 8601 (e.g. 2026-11-30T15:00:00Z)",
    )
    parser.add_argument("--fault", required=True, help="Fault name, printed in the report")
    parser.add_argument(
        "--state",
        type=Path,
        help="JSON file with earlier cursor samples and backfill windows; never written",
    )
    parser.add_argument(
        "--tick-timeout",
        type=float,
        default=15.0,
        help="minutes to wait for each Pipeline's next scheduled run to start, "
        "and again for it to finish (default 15)",
    )
    parser.add_argument(
        "--fault-ended",
        help="UTC time the Fault ended; the next tick must start after it (default: now)",
    )
    parser.add_argument(
        "--alerts",
        type=Path,
        default=DEFAULT_ALERTS,
        help=f"alert receiver JSONL (default {DEFAULT_ALERTS})",
    )
    parser.add_argument(
        "--load-history-table",
        default=f"adops.{LOAD_HISTORY_TABLE}",
        help=f"schema.table of the Load Records (default adops.{LOAD_HISTORY_TABLE})",
    )
    parser.add_argument(
        "--dagster-dsn",
        help="Dagster run storage DSN (default: the Server's DAGSTER_PG_* settings)",
    )
    parser.add_argument(
        "--invariants",
        type=Path,
        default=DEFAULT_INVARIANTS_FILE,
        help="tables and primary keys to check (default invariants.toml)",
    )
    parser.add_argument(
        "--alert-grace",
        type=float,
        default=120.0,
        help="seconds an alert may arrive outside its failed run's window (default 120)",
    )
    parser.add_argument(
        "--save-samples",
        type=Path,
        help="write each cursor's high-water mark and the backfill windows here, "
        "for the next check's --state; must differ from --state",
    )
    return parser.parse_args(argv)


def check(args: argparse.Namespace) -> list[Verdict]:
    now = datetime.now(UTC)
    try:
        since = parse_time(args.since)
        fault_ended = now if args.fault_ended is None else parse_time(args.fault_ended)
    except ValueError:
        raise SetupError("--since and --fault-ended must be ISO 8601 times") from None
    if args.save_samples is not None and args.state is not None:
        if args.save_samples.resolve() == args.state.resolve():
            raise SetupError("--save-samples must not be the --state file")
    quoted(args.load_history_table)
    server = load_server(args.server_dir)
    state = read_state(args.state)
    tables = read_tables(args.invariants)
    grace = timedelta(seconds=args.alert_grace)
    conn = dagster_connection(server, args.dagster_dsn)
    with conn:
        runs = dagster_runs(conn, since)
        wait_for_late_alerts(runs, grace)
        alerts = read_alerts(args.alerts)
        records_from = records_since(runs, since)
        # Records are read from before --since, so every run that ended in that span is needed to
        # match them, including another Pipeline's run that ended before --since.
        record_runs = runs if records_from >= since else dagster_runs(conn, records_from)
        facts: WarehouseFacts | None = None
        try:
            with open_warehouse(server) as warehouse:
                facts = read_warehouse(
                    warehouse, server, tables, args.load_history_table, records_from
                )
        except WarehouseLocked:
            pass
        verdicts = []
        if facts is None:
            for name in ("no-duplicate-primary-keys", "cursor-never-moves-back"):
                verdicts.append(
                    Verdict(name, not_checked="the DuckDB Warehouse stayed locked by a run")
                )
        else:
            verdicts += [check_duplicates(facts), check_cursors(facts, state, now)]
        verdicts.append(check_alerts(server, runs, alerts, grace))
        if facts is None:
            verdicts.append(
                Verdict(
                    "load-records-match", not_checked="the DuckDB Warehouse stayed locked by a run"
                )
            )
        else:
            verdicts.append(
                check_load_records(conn, server, record_runs, facts.load_rows, state, records_from)
            )
        verdicts.append(
            check_next_tick(conn, server, fault_ended, timedelta(minutes=args.tick_timeout))
        )
    if facts is not None and args.save_samples is not None:
        save_samples(args.save_samples, facts, state, now)
    return verdicts


def report(args: argparse.Namespace, verdicts: list[Verdict]) -> int:
    print(f"soak check: fault {args.fault}, since {args.since}")
    for verdict in verdicts:
        line = f"{verdict.status} {verdict.invariant}"
        if verdict.not_checked is not None:
            line += f": {verdict.not_checked}"
        print(line)
        for failure in verdict.failures:
            print(f"  - {failure}")
        for note in verdict.notes:
            print(f"  note: {note}")
    if any(v.status == "FAIL" for v in verdicts):
        failed = [v.invariant for v in verdicts if v.status == "FAIL"]
        print(f"broken Invariants: {', '.join(failed)}")
        return EXIT_FAIL
    if any(v.status == "NOT CHECKED" for v in verdicts):
        return EXIT_NOT_CHECKED
    return EXIT_PASS


def main(argv: Sequence[str]) -> int:
    args = parse_args(argv)
    try:
        verdicts = check(args)
    except SetupError as error:
        print(f"setup error: {error}", file=sys.stderr)
        return EXIT_SETUP
    except Exception as error:
        # Only the type: driver and library messages can carry a DSN or a password.
        print(f"setup error: unexpected {type(error).__name__}", file=sys.stderr)
        return EXIT_SETUP
    return report(args, verdicts)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
