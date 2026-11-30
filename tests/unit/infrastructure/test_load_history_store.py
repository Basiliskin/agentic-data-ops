import multiprocessing
from datetime import UTC, datetime, timedelta
from multiprocessing.queues import Queue
from multiprocessing.synchronize import Barrier
from pathlib import Path

import duckdb
import pytest

from adops.application.ports import (
    LOADED,
    LoadHistory,
    LoadRecord,
    ResolvedConnection,
    ResolvedDuckDb,
    WarehouseUnreachable,
)
from adops.infrastructure.load_history_store import LOAD_HISTORY_TABLE, WarehouseLoadHistoryStore

SENTINEL_PASSWORD = "s3cr3t-load-history-sentinel"
STARTED = datetime(2026, 11, 29, 8, 0, tzinfo=UTC)
FINISHED = STARTED + timedelta(seconds=42)
SELECT_ALL = (
    "SELECT run_id, pipeline, environment, step, step_kind, table_name, outcome, "
    f"started_at, finished_at, rows_loaded FROM adops.{LOAD_HISTORY_TABLE} "
    "ORDER BY step, table_name"
)

SYNC = LoadRecord(
    "run-1", "shop", "stage", "customers", "sync", "customers", LOADED, STARTED, FINISHED, 0
)
SKIPPED = LoadRecord(
    "run-1", "shop", "stage", "push_stats", "reverse_sync", None, "skipped", None, None, None
)


class DuckDbWarehouse:
    def __init__(self, project: Path) -> None:
        self.path = project / "warehouse.duckdb"
        self.connection = ResolvedDuckDb(str(self.path))

    def rows(self, query: str) -> list[tuple]:
        with duckdb.connect(str(self.path)) as connection:
            return connection.execute(query).fetchall()


class Warehouses:
    def __init__(self, kind: str, project: Path, warehouse) -> None:
        self.kind = kind
        self.project = project
        self.warehouse = warehouse

    def store(self) -> WarehouseLoadHistoryStore:
        return WarehouseLoadHistoryStore(
            self.project, self.kind, self.warehouse.connection, environment="stage"
        )

    def records(self) -> list[LoadRecord]:
        return [_as_record(row) for row in self.warehouse.rows(SELECT_ALL)]


def _as_record(row: tuple) -> LoadRecord:
    *text, started, finished, rows = row
    return LoadRecord(*text, _utc(started), _utc(finished), rows)


def _utc(moment: datetime | None) -> datetime | None:
    return None if moment is None else moment.astimezone(UTC)


@pytest.fixture(params=["duckdb", "postgres"])
def warehouses(request, tmp_path: Path) -> Warehouses:
    if request.param == "duckdb":
        return Warehouses("duckdb", tmp_path, DuckDbWarehouse(tmp_path))
    return Warehouses("postgres", tmp_path, request.getfixturevalue("postgres_warehouse"))


def test_store_implements_the_load_history_port(tmp_path):
    store = WarehouseLoadHistoryStore(
        tmp_path, "duckdb", ResolvedDuckDb("wh.duckdb"), environment="stage"
    )

    assert isinstance(store, LoadHistory)


def test_recording_on_an_empty_warehouse_creates_the_table_and_keeps_every_field(warehouses):
    warehouses.store().record([SYNC, SKIPPED])

    assert warehouses.records() == [SYNC, SKIPPED]


def test_records_of_later_runs_are_added_to_the_same_table(warehouses):
    later = LoadRecord(
        "run-2",
        "shop",
        "stage",
        "customers",
        "sync",
        "customers",
        "failed",
        STARTED,
        FINISHED,
        None,
    )

    warehouses.store().record([SYNC])
    warehouses.store().record([later])

    assert warehouses.warehouse.rows(
        f"SELECT run_id, outcome FROM adops.{LOAD_HISTORY_TABLE} ORDER BY run_id"
    ) == [("run-1", LOADED), ("run-2", "failed")]


def test_quotes_in_values_are_stored_as_values(warehouses):
    quoted = LoadRecord(
        "run'1", "sh'op", "stage", "cust'omers", "sync", "t'able", LOADED, None, None, 3
    )

    warehouses.store().record([quoted])

    assert warehouses.records() == [quoted]


UNREACHABLE = ResolvedConnection(
    host="127.0.0.1", port=1, database="warehouse", user="adops", password=SENTINEL_PASSWORD
)


def assert_holds_no_driver_text(error: Exception) -> None:
    assert error.__cause__ is None and error.__context__ is None
    for text in (str(error), repr(error)):
        for leak in (SENTINEL_PASSWORD, "127.0.0.1", "port 1", "OperationalError", ".duckdb"):
            assert leak not in text


def test_an_unreachable_postgres_raises_warehouse_unreachable_without_driver_text(tmp_path):
    store = WarehouseLoadHistoryStore(tmp_path, "postgres", UNREACHABLE, environment="stage")

    with pytest.raises(WarehouseUnreachable) as raised:
        store.record([SYNC])

    assert_holds_no_driver_text(raised.value)


def test_a_duckdb_file_locked_by_another_process_is_unreachable(
    tmp_path, duckdb_held_by_another_process
):
    warehouse = DuckDbWarehouse(tmp_path)
    store = WarehouseLoadHistoryStore(tmp_path, "duckdb", warehouse.connection, environment="stage")

    with (
        duckdb_held_by_another_process(warehouse.path),
        pytest.raises(WarehouseUnreachable) as raised,
    ):
        store.record([SYNC])

    assert_holds_no_driver_text(raised.value)


def test_recording_releases_the_duckdb_file(tmp_path):
    warehouse = DuckDbWarehouse(tmp_path)
    store = WarehouseLoadHistoryStore(tmp_path, "duckdb", warehouse.connection, environment="stage")

    store.record([SYNC])

    with duckdb.connect(str(warehouse.path)) as connection:
        assert connection.execute(
            f"SELECT count(*) FROM adops.{LOAD_HISTORY_TABLE}"
        ).fetchone() == (1,)


ATTACH_ROUNDS = 5


def _record_in_rounds(
    projects: list[Path], warehouse: ResolvedConnection, start: Barrier, results: Queue
) -> None:
    for project in projects:
        start.wait()
        store = WarehouseLoadHistoryStore(project, "postgres", warehouse, environment="stage")
        try:
            store.record([SYNC])
            results.put(None)
        except Exception as error:
            results.put(repr(error))


def test_two_processes_attaching_under_one_pipelines_dir_both_succeed(
    tmp_path, postgres_warehouse, monkeypatch
):
    WarehouseLoadHistoryStore(
        tmp_path, "postgres", postgres_warehouse.connection, environment="stage"
    ).record([SYNC])
    temp_root = tmp_path / "tmp"
    temp_root.mkdir()
    monkeypatch.setenv("TMPDIR", str(temp_root))
    projects = [tmp_path / f"project_{round}" for round in range(ATTACH_ROUNDS)]
    spawn = multiprocessing.get_context("spawn")
    start = spawn.Barrier(2)
    results = spawn.Queue()
    recorders = [
        spawn.Process(
            target=_record_in_rounds,
            args=(projects, postgres_warehouse.connection, start, results),
        )
        for _ in range(2)
    ]
    for recorder in recorders:
        recorder.start()
    try:
        outcomes = [results.get(timeout=60) for _ in range(2 * ATTACH_ROUNDS)]
    finally:
        start.abort()
        for recorder in recorders:
            recorder.kill()
            recorder.join()

    assert outcomes == [None] * (2 * ATTACH_ROUNDS)
    assert postgres_warehouse.rows(f"SELECT count(*) FROM adops.{LOAD_HISTORY_TABLE}") == [
        (1 + 2 * ATTACH_ROUNDS,)
    ]
    assert not any((project / ".adops").exists() for project in projects)
    assert list(temp_root.iterdir()) == []
