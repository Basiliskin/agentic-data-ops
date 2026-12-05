import multiprocessing
from datetime import UTC, datetime, timedelta
from multiprocessing.queues import Queue
from multiprocessing.synchronize import Barrier
from pathlib import Path

import duckdb
import pytest

from adops.application.ports import (
    LOADED,
    LoadBaselineReader,
    LoadHistory,
    LoadRecord,
    ResolvedConnection,
    ResolvedDuckDb,
    WarehouseUnreachable,
)
from adops.infrastructure.dlt_sync import warehouse_destination
from adops.infrastructure.load_history_store import (
    ADDED_COLUMNS,
    LOAD_HISTORY_COLUMNS,
    LOAD_HISTORY_TABLE,
    WarehouseLoadHistoryStore,
)
from adops.infrastructure.warehouse_schemas import create_adops_tables, scratch_client

SENTINEL_PASSWORD = "s3cr3t-load-history-sentinel"
STARTED = datetime(2026, 11, 29, 8, 0, tzinfo=UTC)
FINISHED = STARTED + timedelta(seconds=42)
SELECT_ALL = (
    "SELECT run_id, pipeline, environment, step, step_kind, table_name, outcome, "
    f"started_at, finished_at, rows_loaded, is_backfill FROM adops.{LOAD_HISTORY_TABLE} "
    "ORDER BY step, table_name"
)

SYNC = LoadRecord(
    "run-1", "shop", "stage", "customers", "sync", "customers", LOADED, STARTED, FINISHED, 0
)
SKIPPED = LoadRecord(
    "run-1", "shop", "stage", "push_stats", "reverse_sync", None, "skipped", None, None, None
)


# The table as adops wrote it before is_backfill existed.
OLD_LOAD_HISTORY = (
    f"CREATE SCHEMA IF NOT EXISTS adops; CREATE TABLE adops.{LOAD_HISTORY_TABLE} ("
    "run_id TEXT NOT NULL, pipeline TEXT NOT NULL, environment TEXT NOT NULL, "
    "step TEXT NOT NULL, step_kind TEXT NOT NULL, table_name TEXT, outcome TEXT NOT NULL, "
    "started_at TIMESTAMP WITH TIME ZONE, finished_at TIMESTAMP WITH TIME ZONE, "
    "rows_loaded BIGINT)"
)


class DuckDbWarehouse:
    def __init__(self, project: Path) -> None:
        self.path = project / "warehouse.duckdb"
        self.connection = ResolvedDuckDb(str(self.path))

    def rows(self, query: str) -> list[tuple]:
        with duckdb.connect(str(self.path)) as connection:
            return connection.execute(query).fetchall()

    def execute(self, *statements: str) -> None:
        with duckdb.connect(str(self.path)) as connection:
            for statement in statements:
                connection.execute(statement)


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

    def columns(self) -> list[str]:
        return [
            name
            for (name,) in self.warehouse.rows(
                "SELECT column_name FROM information_schema.columns "
                f"WHERE table_schema = 'adops' AND table_name = '{LOAD_HISTORY_TABLE}' "
                "ORDER BY ordinal_position"
            )
        ]

    def create_old_table(self, *loads: tuple[str, int, datetime]) -> None:
        """The pre-is_backfill table holding one LOADED customers row per (run, rows, finished)."""
        self.warehouse.execute(
            *OLD_LOAD_HISTORY.split("; "),
            *(
                f"INSERT INTO adops.{LOAD_HISTORY_TABLE} VALUES ('{run}', 'shop', 'stage', "
                f"'customers', 'sync', 'customers', '{LOADED}', TIMESTAMPTZ '{STARTED}', "
                f"TIMESTAMPTZ '{finished}', {rows})"
                for run, rows, finished in loads
            ),
        )

    def migrate(self) -> None:
        destination = warehouse_destination(self.kind, self.warehouse.connection, self.project)
        with scratch_client("adops_test", destination, "adops", environment="stage") as client:
            create_adops_tables(
                client,
                {LOAD_HISTORY_TABLE: LOAD_HISTORY_COLUMNS},
                {LOAD_HISTORY_TABLE: ADDED_COLUMNS},
            )


def _as_record(row: tuple) -> LoadRecord:
    *text, started, finished, rows, backfill = row
    return LoadRecord(*text, _utc(started), _utc(finished), rows, backfill)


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
    assert isinstance(store, LoadBaselineReader)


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


def test_the_backfill_flag_of_each_record_is_written(warehouses):
    rewound = LoadRecord(
        "run-2",
        "shop",
        "stage",
        "customers",
        "sync",
        "customers",
        LOADED,
        STARTED,
        FINISHED,
        9,
        backfill=True,
    )

    warehouses.store().record([SYNC, rewound])

    assert warehouses.warehouse.rows(
        f"SELECT run_id, rows_loaded, is_backfill FROM adops.{LOAD_HISTORY_TABLE} ORDER BY run_id"
    ) == [("run-1", 0, False), ("run-2", 9, True)]


def loaded(
    rows: int,
    minutes: int,
    *,
    pipeline: str = "shop",
    environment: str = "stage",
    step: str = "customers",
    table: str = "customers",
    outcome: str = LOADED,
    started_minutes: int | None = None,
    backfill: bool = False,
) -> LoadRecord:
    finished = FINISHED + timedelta(minutes=minutes)
    started = finished if started_minutes is None else STARTED + timedelta(minutes=started_minutes)
    return LoadRecord(
        f"run-{minutes}",
        pipeline,
        environment,
        step,
        "sync",
        table,
        outcome,
        started,
        finished,
        rows,
        backfill,
    )


def test_recent_loaded_rows_returns_only_this_tables_loaded_non_backfill_rows_newest_first(
    warehouses,
):
    warehouses.store().record(
        [
            loaded(20, 2),
            loaded(30, 3, started_minutes=0),
            loaded(10, 1, started_minutes=90),
            loaded(901, 4, outcome="check_failed"),
            loaded(None, 5),
            loaded(902, 6, backfill=True),
            loaded(903, 7, pipeline="other"),
            loaded(904, 8, step="orders"),
            loaded(905, 9, table="orders"),
            loaded(906, 10, environment="prod"),
        ]
    )

    assert warehouses.store().recent_loaded_rows("shop", "customers", "customers", 10) == [
        30,
        20,
        10,
    ]


def test_recent_loaded_rows_keeps_only_the_newest_limit_loads(warehouses):
    warehouses.store().record([loaded(rows, rows) for rows in range(1, 13)])

    assert warehouses.store().recent_loaded_rows("shop", "customers", "customers", 10) == list(
        range(12, 2, -1)
    )


def test_recent_loaded_rows_is_empty_and_creates_nothing_without_the_table(warehouses):
    assert warehouses.store().recent_loaded_rows("shop", "customers", "customers", 10) == []

    assert warehouses.columns() == []


def test_recent_loaded_rows_reads_a_table_from_before_is_backfill_and_leaves_it_as_it_is(
    warehouses,
):
    warehouses.create_old_table(
        *(
            (f"run-{minutes}", minutes * 10, FINISHED + timedelta(minutes=minutes))
            for minutes in (3, 1, 5, 2, 4)
        )
    )

    assert warehouses.store().recent_loaded_rows("shop", "customers", "customers", 10) == [
        50,
        40,
        30,
        20,
        10,
    ]
    assert "is_backfill" not in warehouses.columns()


def test_migrating_a_table_from_before_is_backfill_keeps_its_rows_and_can_run_twice(warehouses):
    warehouses.create_old_table(
        *(
            (f"run-{minutes}", minutes, FINISHED + timedelta(minutes=minutes))
            for minutes in (1, 2, 3)
        )
    )
    before = warehouses.warehouse.rows(SELECT_ALL.replace(", is_backfill", ""))

    warehouses.migrate()
    warehouses.migrate()

    assert len(before) == 3
    assert warehouses.columns()[-1] == "is_backfill"
    assert warehouses.warehouse.rows(SELECT_ALL) == [(*row, None) for row in before]


def test_rows_from_before_the_migration_count_as_non_backfill_loads(warehouses):
    warehouses.create_old_table(("run-old", 7, FINISHED))

    warehouses.store().record([loaded(8, 1), loaded(99, 2, backfill=True)])

    assert warehouses.store().recent_loaded_rows("shop", "customers", "customers", 10) == [8, 7]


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


def test_an_unreachable_postgres_baseline_read_raises_warehouse_unreachable_without_driver_text(
    tmp_path,
):
    store = WarehouseLoadHistoryStore(tmp_path, "postgres", UNREACHABLE, environment="stage")

    with pytest.raises(WarehouseUnreachable) as raised:
        store.recent_loaded_rows("shop", "customers", "customers", 10)

    assert str(raised.value) == ""
    assert_holds_no_driver_text(raised.value)


@pytest.mark.parametrize("call", ["record", "recent_loaded_rows"])
def test_a_duckdb_file_locked_by_another_process_is_unreachable(
    tmp_path, duckdb_held_by_another_process, call
):
    warehouse = DuckDbWarehouse(tmp_path)
    store = WarehouseLoadHistoryStore(tmp_path, "duckdb", warehouse.connection, environment="stage")

    with (
        duckdb_held_by_another_process(warehouse.path),
        pytest.raises(WarehouseUnreachable) as raised,
    ):
        if call == "record":
            store.record([SYNC])
        else:
            store.recent_loaded_rows("shop", "customers", "customers", 10)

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


def _record_on_an_old_table(
    project: Path, warehouse: ResolvedConnection, start: Barrier, results: Queue
) -> None:
    for _ in range(ATTACH_ROUNDS):
        start.wait()
        store = WarehouseLoadHistoryStore(project, "postgres", warehouse, environment="stage")
        try:
            store.record([SYNC])
            results.put(None)
        except Exception as error:
            results.put(repr(error))


def test_two_processes_migrating_one_old_table_at_once_both_succeed(tmp_path, postgres_warehouse):
    warehouses = Warehouses("postgres", tmp_path, postgres_warehouse)
    spawn = multiprocessing.get_context("spawn")
    start = spawn.Barrier(3)
    results = spawn.Queue()
    writers = [
        spawn.Process(
            target=_record_on_an_old_table,
            args=(tmp_path / str(index), postgres_warehouse.connection, start, results),
        )
        for index in range(2)
    ]
    for writer in writers:
        writer.start()
    try:
        for _ in range(ATTACH_ROUNDS):
            postgres_warehouse.execute("DROP SCHEMA IF EXISTS adops CASCADE")
            warehouses.create_old_table(("run-old", 7, FINISHED))
            start.wait(timeout=60)

            assert [results.get(timeout=60) for _ in writers] == [None, None]
            assert warehouses.columns()[-1] == "is_backfill"
            assert postgres_warehouse.rows(
                f"SELECT rows_loaded, is_backfill FROM adops.{LOAD_HISTORY_TABLE} "
                "ORDER BY run_id DESC, is_backfill"
            ) == [(7, None), (0, False), (0, False)]
    finally:
        start.abort()
        for writer in writers:
            writer.kill()
            writer.join()
