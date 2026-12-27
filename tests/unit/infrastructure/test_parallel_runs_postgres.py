import multiprocessing
import queue
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from functools import partial
from multiprocessing.queues import Queue
from multiprocessing.synchronize import Barrier, Event
from pathlib import Path
from typing import Any

import psycopg
import pytest
from conftest import PostgresWarehouse
from dlt.destinations.impl.postgres.sql_client import Psycopg2SqlClient
from dlt.destinations.job_client_impl import SqlJobClientBase
from dlt.destinations.sql_client import SqlClientBase

from adops.application.ports import ResolvedConnection, TransformResult
from adops.application.run_pipeline import PlannedTransformStep, TransformBusyError
from adops.domain.pipeline import SyncStep
from adops.domain.transform import TransformStep
from adops.infrastructure import dbt_transform
from adops.infrastructure.dbt_transform import DbtTransform, LockedTransform
from adops.infrastructure.dlt_sync import DltSync
from adops.infrastructure.warehouse_lock import dbt_lock

WAIT = 60
SPAWN = multiprocessing.get_context("spawn")
DLT_TABLES = ("_dlt_loads", "_dlt_pipeline_state", "_dlt_version")
TRANSFORM = TransformStep(type="transform", name="transform_shop", project="dbt")
CUSTOMERS = {"name": "customers", "mode": "full_refresh", "primary_key": "id"}
ORDERS = {"name": "orders", "mode": "incremental", "primary_key": "id", "cursor": "updated_at"}

SOURCES_YML = """
version: 2
sources:
  - name: shop
    schema: raw_shop
    tables: [{name: customers}, {name: orders}]
"""
MODEL_SQL = (
    "{{{{ config(materialized='table') }}}}\nselect * from {{{{ source('shop', '{table}') }}}}"
)


def make_source(path: Path, rows: int) -> ResolvedConnection:
    with sqlite3.connect(path) as connection:
        for table in ("customers", "orders"):
            connection.execute(
                f"CREATE TABLE IF NOT EXISTS {table} "
                "(id INTEGER PRIMARY KEY, updated_at INTEGER, note TEXT)"
            )
            connection.executemany(
                f"INSERT OR IGNORE INTO {table} VALUES (?, ?, ?)",
                [(row, row, f"row {row}") for row in range(1, rows + 1)],
            )
    return ResolvedConnection(host="", port=0, database=str(path), user="", password="")


def sync_step(table: dict[str, object]) -> SyncStep:
    return SyncStep.model_validate(
        {"name": f"load_{table['name']}", "source": "shop", "tables": [table]}
    )


def sync(project: Path, pipeline: str, table: dict[str, object], source, warehouse) -> None:
    DltSync(
        project, pipeline, environment="stage", source_kind="sqlite", warehouse_kind="postgres"
    ).sync(sync_step(table), source, warehouse)


def outcome(call: Callable[[], Any]) -> str | None:
    try:
        call()
    except Exception as error:
        return f"{error!r} caused by {error.__cause__ or error.__context__!r}"
    return None


def wait_once_at(owner: type, method: str, before: Callable[[], None]) -> None:
    """Make the first call to owner.method in this process run `before` first."""
    original = getattr(owner, method)
    pending = [True]

    def waiting(self, *args, **kwargs):
        if pending:
            pending.clear()
            before()
        return original(self, *args, **kwargs)

    setattr(owner, method, waiting)


def stop(processes: list[multiprocessing.Process]) -> None:
    for process in processes:
        if process.pid is None:
            continue
        process.kill()
        process.join()


# 1. Two brand-new Pipelines first-load into one fresh raw schema at the same moment


def _first_load(
    project: Path,
    pipeline: str,
    table: dict[str, object],
    source: ResolvedConnection,
    warehouse: ResolvedConnection,
    schema_created: Barrier,
    tables_created: Barrier,
    results: Queue,
) -> None:
    met: list[str] = []

    def meet(barrier: Barrier, point: str) -> Callable[[], None]:
        return lambda: (barrier.wait(WAIT), met.append(point))

    wait_once_at(SqlClientBase, "create_dataset", meet(schema_created, "create schema"))
    wait_once_at(
        SqlJobClientBase, "_execute_schema_update_sql", meet(tables_created, "create tables")
    )
    failure = outcome(lambda: sync(project, pipeline, table, source, warehouse))
    results.put((pipeline, failure, met))


def test_two_new_pipelines_first_loading_one_raw_schema_at_once_both_pass(
    tmp_path: Path, postgres_warehouse: PostgresWarehouse
) -> None:
    source = make_source(tmp_path / "shop.db", rows=3)
    schema_created, tables_created = SPAWN.Barrier(2), SPAWN.Barrier(2)
    results = SPAWN.Queue()
    loaders = [
        SPAWN.Process(
            target=_first_load,
            args=(
                tmp_path,
                pipeline,
                table,
                source,
                postgres_warehouse.connection,
                schema_created,
                tables_created,
                results,
            ),
        )
        for pipeline, table in (("customers_sync", CUSTOMERS), ("orders_sync", ORDERS))
    ]
    for loader in loaders:
        loader.start()
    try:
        outcomes = dict(
            (pipeline, rest) for pipeline, *rest in (results.get(timeout=WAIT) for _ in loaders)
        )
    finally:
        stop(loaders)

    both_met = ["create schema", "create tables"]
    assert outcomes == {"customers_sync": [None, both_met], "orders_sync": [None, both_met]}
    tables = postgres_warehouse.rows(
        "SELECT table_name, count(*) FROM information_schema.tables "
        "WHERE table_schema = 'raw_shop' GROUP BY table_name ORDER BY table_name"
    )
    assert tables == [(name, 1) for name in sorted(("customers", "orders", *DLT_TABLES))]
    assert postgres_warehouse.rows("SELECT count(*) FROM raw_shop.customers") == [(3,)]
    assert postgres_warehouse.rows("SELECT count(*) FROM raw_shop.orders") == [(3,)]
    assert postgres_warehouse.rows("SELECT count(*) FROM raw_shop._dlt_loads") == [(2,)]


# 1b. One Pipeline cleans up its Staging Copy while another loads its own from the same Source


def _before_dropping_a_schema(before: Callable[[], None]) -> None:
    """Make this process run `before` just before the next DROP SCHEMA it sends."""
    execute_sql = Psycopg2SqlClient.execute_sql
    pending = [True]

    def waiting(self, sql, *args, **kwargs):
        if pending and str(sql).startswith("DROP SCHEMA"):
            pending.clear()
            before()
        return execute_sql(self, sql, *args, **kwargs)

    Psycopg2SqlClient.execute_sql = waiting


def _staged_load(
    project: Path,
    table: dict[str, object],
    source: ResolvedConnection,
    warehouse: ResolvedConnection,
    at_clean_up: Barrier,
    other_loaded: Barrier,
    cleaned_up: Barrier,
    results: Queue,
) -> None:
    """The customers Pipeline stops inside its clean-up until the orders Pipeline has loaded."""
    name = str(table["name"])
    staged, met = frozenset({name}), []
    adapter = DltSync(
        project,
        f"{name}_sync",
        environment="stage",
        source_kind="sqlite",
        warehouse_kind="postgres",
    )

    def meet(barrier: Barrier, point: str) -> None:
        barrier.wait(WAIT)
        met.append(point)

    def pause() -> None:
        meet(at_clean_up, "clean-up reached")
        meet(other_loaded, "other copy loaded")

    def cleaning() -> None:
        adapter.sync(sync_step(table), source, warehouse, staged)
        _before_dropping_a_schema(pause)
        adapter.swap(sync_step(table), warehouse, staged)
        meet(cleaned_up, "clean-up done")

    def loading() -> None:
        meet(at_clean_up, "clean-up reached")
        adapter.sync(sync_step(table), source, warehouse, staged)
        meet(other_loaded, "other copy loaded")
        meet(cleaned_up, "clean-up done")
        adapter.swap(sync_step(table), warehouse, staged)

    failure = outcome(cleaning if name == "customers" else loading)
    results.put((name, failure, met))


def test_a_clean_up_never_drops_the_copy_another_pipeline_is_loading(
    tmp_path: Path, postgres_warehouse: PostgresWarehouse
) -> None:
    source = make_source(tmp_path / "shop.db", rows=3)
    barriers = [SPAWN.Barrier(2) for _ in range(3)]
    results = SPAWN.Queue()
    loaders = [
        SPAWN.Process(
            target=_staged_load,
            args=(tmp_path, table, source, postgres_warehouse.connection, *barriers, results),
        )
        for table in (CUSTOMERS, {**ORDERS, "mode": "full_refresh", "cursor": None})
    ]
    for loader in loaders:
        loader.start()
    try:
        outcomes = {name: rest for name, *rest in (results.get(timeout=WAIT) for _ in loaders)}
    finally:
        stop(loaders)

    met = ["clean-up reached", "other copy loaded", "clean-up done"]
    assert outcomes == {"customers": [None, met], "orders": [None, met]}
    assert postgres_warehouse.rows("SELECT count(*) FROM raw_shop.customers") == [(3,)]
    assert postgres_warehouse.rows("SELECT count(*) FROM raw_shop.orders") == [(3,)]
    left = postgres_warehouse.rows("SELECT schema_name FROM information_schema.schemata")
    assert not [name for (name,) in left if name.startswith("heavy_")]


# 1c. Swaps that clash with another transaction


def _connect(warehouse: ResolvedConnection) -> psycopg.Connection:
    return psycopg.connect(
        host=warehouse.host,
        port=warehouse.port,
        dbname=warehouse.database,
        user=warehouse.user,
        password=warehouse.password,
        autocommit=True,
    )


def _until_a_session_waits_for_a_lock(warehouse: ResolvedConnection) -> None:
    deadline = time.monotonic() + WAIT
    with _connect(warehouse) as watcher:
        while not watcher.execute(
            "SELECT 1 FROM pg_stat_activity "
            "WHERE datname = current_database() AND wait_event_type = 'Lock'"
        ).fetchone():
            assert time.monotonic() < deadline, "no session ever waited for a lock"
            time.sleep(0.01)


def _staging_adapter(project: Path, pipeline: str) -> DltSync:
    return DltSync(
        project, pipeline, environment="stage", source_kind="sqlite", warehouse_kind="postgres"
    )


def _first_swap(
    project: Path,
    table: dict[str, object],
    source: ResolvedConnection,
    warehouse: ResolvedConnection,
    loaded: Barrier,
    schema_created: Event,
    results: Queue,
) -> None:
    """The customers Swap creates raw_shop and stays open until the orders Swap waits for it."""
    name = str(table["name"])
    staged = frozenset({name})
    adapter = _staging_adapter(project, f"{name}_sync")
    execute_sql = Psycopg2SqlClient.execute_sql
    met: list[str] = []

    def meeting(self, sql, *args, **kwargs):
        if not str(sql).startswith('CREATE SCHEMA IF NOT EXISTS "raw_shop"'):
            return execute_sql(self, sql, *args, **kwargs)
        met.append("create schema")
        if name == "customers":
            execute_sql(self, sql, *args, **kwargs)
            schema_created.set()
            _until_a_session_waits_for_a_lock(warehouse)
            met.append("other swap waits")
            return None
        assert schema_created.wait(WAIT)
        return execute_sql(self, sql, *args, **kwargs)

    def load_and_swap() -> None:
        adapter.sync(sync_step(table), source, warehouse, staged)
        loaded.wait(WAIT)
        Psycopg2SqlClient.execute_sql = meeting
        adapter.swap(sync_step(table), warehouse, staged)

    results.put((name, outcome(load_and_swap), met))


def test_two_first_swaps_creating_one_raw_schema_at_once_both_pass(
    tmp_path: Path, postgres_warehouse: PostgresWarehouse
) -> None:
    source = make_source(tmp_path / "shop.db", rows=3)
    loaded, schema_created, results = SPAWN.Barrier(2), SPAWN.Event(), SPAWN.Queue()
    swappers = [
        SPAWN.Process(
            target=_first_swap,
            args=(
                tmp_path,
                table,
                source,
                postgres_warehouse.connection,
                loaded,
                schema_created,
                results,
            ),
        )
        for table in (CUSTOMERS, {**ORDERS, "mode": "full_refresh", "cursor": None})
    ]
    for swapper in swappers:
        swapper.start()
    try:
        outcomes = {name: rest for name, *rest in (results.get(timeout=WAIT) for _ in swappers)}
    finally:
        stop(swappers)

    # Postgres refuses the second CREATE SCHEMA in spite of its IF NOT EXISTS, so it is sent twice.
    assert outcomes == {
        "customers": [None, ["create schema", "other swap waits"]],
        "orders": [None, ["create schema", "create schema"]],
    }
    ids = [(1,), (2,), (3,)]
    assert postgres_warehouse.rows("SELECT id FROM raw_shop.customers ORDER BY id") == ids
    assert postgres_warehouse.rows("SELECT id FROM raw_shop.orders ORDER BY id") == ids


@pytest.mark.parametrize(
    ("reader_timeout", "reader_error", "swap_attempts"),
    [("30s", None, 2), ("10ms", psycopg.errors.DeadlockDetected, 1)],
    ids=["swap-cancelled", "reader-cancelled"],
)
def test_a_swap_that_deadlocks_with_a_reader_still_swaps_every_table(
    tmp_path: Path,
    postgres_warehouse: PostgresWarehouse,
    monkeypatch: pytest.MonkeyPatch,
    reader_timeout: str,
    reader_error: type[Exception] | None,
    swap_attempts: int,
) -> None:
    """Postgres cancels the side whose deadlock_timeout ends first; the Swap has the default 1s."""
    warehouse = postgres_warehouse.connection
    both = SyncStep.model_validate(
        {
            "name": "load_both",
            "source": "shop",
            "tables": [CUSTOMERS, {**ORDERS, "mode": "full_refresh", "cursor": None}],
        }
    )
    staged = frozenset({"customers", "orders"})
    adapter = _staging_adapter(tmp_path, "shop_sync")
    adapter.sync(both, make_source(tmp_path / "shop.db", rows=3), warehouse, staged)
    adapter.swap(both, warehouse, staged)
    adapter.sync(both, make_source(tmp_path / "shop.db", rows=5), warehouse, staged)

    locks: list[str] = []
    execute_sql = Psycopg2SqlClient.execute_sql

    def recording(self, sql, *args, **kwargs):
        if str(sql).startswith("LOCK TABLE"):
            locks.append(sql)
        return execute_sql(self, sql, *args, **kwargs)

    monkeypatch.setattr(Psycopg2SqlClient, "execute_sql", recording)
    holds_orders = threading.Event()
    reader_errors: list[type[Exception] | None] = []

    def read_orders_then_customers() -> None:
        with _connect(warehouse) as reader:
            reader.execute(f"SET deadlock_timeout = '{reader_timeout}'")
            try:
                with reader.transaction():
                    reader.execute("SELECT count(*) FROM raw_shop.orders")
                    holds_orders.set()
                    _until_a_session_waits_for_a_lock(warehouse)
                    reader.execute("SELECT count(*) FROM raw_shop.customers")
                reader_errors.append(None)
            except psycopg.Error as error:
                reader_errors.append(type(error))

    reading = threading.Thread(target=read_orders_then_customers)
    reading.start()
    try:
        assert holds_orders.wait(WAIT)
        adapter.swap(both, warehouse, staged)
    finally:
        reading.join(WAIT)

    assert reader_errors == [reader_error]
    assert len(locks) == swap_attempts
    ids = [(row,) for row in range(1, 6)]
    assert postgres_warehouse.rows("SELECT id FROM raw_shop.customers ORDER BY id") == ids
    assert postgres_warehouse.rows("SELECT id FROM raw_shop.orders ORDER BY id") == ids
    left = postgres_warehouse.rows("SELECT schema_name FROM information_schema.schemata")
    assert not [name for (name,) in left if name.startswith("heavy_")]


# 2. One Pipeline's Sync loads raw tables while another Pipeline's dbt Transform reads them


def _pause_before_commit_into(table: str, inside: Event, release: Event) -> None:
    """Hold the first transaction that writes raw_shop.<table> open, just before its commit."""
    writes_target = re.compile(rf'insert into\s+"raw_shop"\."{table}"', re.IGNORECASE)
    execute_sql = Psycopg2SqlClient.execute_sql
    execute_fragments = Psycopg2SqlClient.execute_fragments
    commit = Psycopg2SqlClient.commit_transaction
    state = {"wrote": False, "paused": False}

    def note(sql: str) -> None:
        if writes_target.search(sql):
            state["wrote"] = True

    def recording_execute_sql(self, sql, *args, **kwargs):
        if not isinstance(sql, str):
            return execute_sql(self, sql, *args, **kwargs)
        note(sql)
        if not (state["wrote"] and not state["paused"] and self.native_connection.autocommit):
            return execute_sql(self, sql, *args, **kwargs)
        # dlt sends a merge as one multi-statement query, which Postgres runs as one implicit
        # transaction; an explicit one behaves the same and gives the test a commit to pause at.
        with self.begin_transaction():
            return execute_sql(self, sql, *args, **kwargs)

    def recording_execute_fragments(self, fragments, *args, **kwargs):
        note("".join(map(str, fragments)))
        return execute_fragments(self, fragments, *args, **kwargs)

    def paused_commit(self):
        if state["wrote"] and not state["paused"]:
            state["paused"] = True
            inside.set()
            release.wait(WAIT)
        return commit(self)

    Psycopg2SqlClient.execute_sql = recording_execute_sql
    Psycopg2SqlClient.execute_fragments = recording_execute_fragments
    Psycopg2SqlClient.commit_transaction = paused_commit


def _paused_sync(
    project: Path,
    table: dict[str, object],
    source: ResolvedConnection,
    warehouse: ResolvedConnection,
    inside: Event,
    release: Event,
    results: Queue,
) -> None:
    _pause_before_commit_into(str(table["name"]), inside, release)
    results.put(("sync", outcome(lambda: sync(project, "shop_sync", table, source, warehouse))))


def _transform(root: Path, warehouse: ResolvedConnection, started: Event, results: Queue) -> None:
    transform = LockedTransform(DbtTransform(root, warehouse_kind="postgres"), environment="stage")
    started.set()
    result: list[TransformResult] = []
    failure = outcome(lambda: result.append(transform.run(TRANSFORM, warehouse)))
    results.put(("transform", failure or _failed(result[0])))


def _failed(result: TransformResult) -> str | None:
    if result.crashed or result.failed_models:
        return f"dbt failed: {result}"
    return None


def write_reporting_project(root: Path, table: str) -> None:
    models = root / "dbt" / "models"
    models.mkdir(parents=True)
    (root / "dbt" / "dbt_project.yml").write_text("name: shop\nversion: '1.0'\nprofile: shop\n")
    (models / "sources.yml").write_text(SOURCES_YML)
    (models / f"shop_{table}.sql").write_text(MODEL_SQL.format(table=table))


def transform_is_waiting_on_a_lock(warehouse: PostgresWarehouse) -> bool:
    rows = warehouse.rows(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    return rows[0][0] > 0


@pytest.mark.parametrize(
    ("table", "transform_waits", "rows_seen"),
    [(CUSTOMERS, True, 5), (ORDERS, False, 3)],
    ids=["full refresh: waits, then reads the new table", "incremental: reads the old table"],
)
def test_a_transform_reading_raw_tables_mid_sync_sees_a_complete_old_or_new_table(
    tmp_path: Path,
    postgres_warehouse: PostgresWarehouse,
    table: dict[str, object],
    transform_waits: bool,
    rows_seen: int,
) -> None:
    name = str(table["name"])
    warehouse = postgres_warehouse.connection
    source = make_source(tmp_path / "shop.db", rows=3)
    sync(tmp_path, "shop_sync", table, source, warehouse)
    make_source(tmp_path / "shop.db", rows=5)
    reporting = tmp_path / "reporting"
    write_reporting_project(reporting, name)
    inside, release, started = SPAWN.Event(), SPAWN.Event(), SPAWN.Event()
    results = SPAWN.Queue()
    loader = SPAWN.Process(
        target=_paused_sync, args=(tmp_path, table, source, warehouse, inside, release, results)
    )
    builder = SPAWN.Process(target=_transform, args=(reporting, warehouse, started, results))
    outcomes: dict[str, str | None] = {}
    loader.start()
    try:
        assert inside.wait(WAIT), "the Sync never reached its commit"
        builder.start()
        assert started.wait(WAIT), "the Transform never started"
        blocked = False
        for _ in range(WAIT * 5):
            try:
                outcomes.update([results.get(timeout=0.2)])
            except queue.Empty:
                blocked = transform_is_waiting_on_a_lock(postgres_warehouse)
            if outcomes or blocked:
                break
        sync_still_open = not release.is_set() and loader.is_alive()
        release.set()
        while len(outcomes) < 2:
            outcomes.update([results.get(timeout=WAIT)])
    finally:
        release.set()
        stop([loader, builder])

    assert outcomes == {"sync": None, "transform": None}
    assert sync_still_open
    assert blocked is transform_waits
    assert postgres_warehouse.rows(f"SELECT count(*) FROM analytics.shop_{name}") == [(rows_seen,)]
    assert postgres_warehouse.rows(f"SELECT count(*) FROM raw_shop.{name}") == [(5,)]


# 3. A long dbt build holds the dbt Lock while another Transform waits


def _hold_dbt_lock(warehouse: ResolvedConnection, held: Event, release: Event, released: Event):
    with dbt_lock(warehouse, 0, environment="stage"):
        held.set()
        release.wait(WAIT)
    released.set()


class RecordingTransform:
    def __init__(self) -> None:
        self.runs = 0

    def run(self, step: TransformStep, warehouse) -> TransformResult:
        self.runs += 1
        return TransformResult(tests=(), crashed=False, failed_models=())


class Unused:
    pass


@pytest.fixture
def dbt_lock_holder(postgres_warehouse: PostgresWarehouse):
    held, release, released = SPAWN.Event(), SPAWN.Event(), SPAWN.Event()
    holder = SPAWN.Process(
        target=_hold_dbt_lock, args=(postgres_warehouse.connection, held, release, released)
    )
    holder.start()
    try:
        assert held.wait(WAIT), "the holder never took the dbt Lock"
        yield release, released
    finally:
        release.set()
        stop([holder])


def test_a_transform_waiting_past_its_timeout_for_the_dbt_lock_is_busy(
    postgres_warehouse: PostgresWarehouse, dbt_lock_holder
) -> None:
    inner = RecordingTransform()
    transform = LockedTransform(inner, environment="stage", timeout=2)
    step = PlannedTransformStep(TRANSFORM, postgres_warehouse.connection, "reporting", transform)

    with pytest.raises(TransformBusyError):
        step(Unused())  # type: ignore[arg-type]

    assert inner.runs == 0


def test_a_transform_runs_once_the_dbt_lock_holder_releases_within_the_wait(
    postgres_warehouse: PostgresWarehouse, dbt_lock_holder, monkeypatch
) -> None:
    release, released = dbt_lock_holder
    waits: list[float] = []

    def wait_then_poll(seconds: float) -> None:
        waits.append(seconds)
        release.set()
        released.wait(WAIT)

    monkeypatch.setattr(dbt_transform, "dbt_lock", partial(dbt_lock, sleep=wait_then_poll))
    inner = RecordingTransform()
    transform = LockedTransform(inner, environment="stage", timeout=30)
    step = PlannedTransformStep(TRANSFORM, postgres_warehouse.connection, "reporting", transform)

    assert step(Unused()).checks == ()  # type: ignore[arg-type]
    assert inner.runs == 1
    assert waits, "the Transform never had to wait for the dbt Lock"
