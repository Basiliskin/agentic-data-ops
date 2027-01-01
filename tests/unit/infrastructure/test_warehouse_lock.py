import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path

import duckdb
import psycopg
import pytest

from adops.application.ports import (
    ResolvedConnection,
    ResolvedDuckDb,
    WarehouseLocked,
    WarehouseUnreachable,
)
from adops.infrastructure import warehouse_lock as module
from adops.infrastructure.warehouse_lock import (
    ADVISORY_LOCK_KEY,
    APPLICATION_NAME,
    DBT_LOCK_KEY,
    DEFAULT_LOCK_TIMEOUT,
    DUCKDB_CLOSE_GRACE_SECONDS,
    PIPELINE_LOCK_NAMESPACE,
    dbt_lock,
    pipeline_lock_key,
    warehouse_lock,
)
from adops.infrastructure.warehouse_schemas import ADOPS_DDL_LOCK_KEY

POLL = 1.0
SENTINEL_PASSWORD = "s3cr3t-warehouse-lock-sentinel"
ADVISORY_LOCKS = (
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted "
    "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
)


@dataclass
class FakeClock:
    """A monotonic clock that only moves when the code under test sleeps."""

    now: float = 0.0
    sleeps: list[float] = field(default_factory=list)
    on_sleep: Callable[[], None] = lambda: None

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        self.on_sleep()


def locked(
    warehouse,
    project: Path,
    clock: FakeClock,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
    pipeline: str | None = None,
):
    return warehouse_lock(
        warehouse,
        project,
        "stage",
        timeout=timeout,
        poll=POLL,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        pipeline=pipeline,
    )


def test_the_default_wait_is_a_fixed_thirty_minutes() -> None:
    assert DEFAULT_LOCK_TIMEOUT == 30 * 60


# DuckDB: an OS file lock on '<warehouse file>.lock'


def test_duckdb_lock_lives_next_to_the_warehouse_file_in_a_created_folder(tmp_path: Path) -> None:
    warehouse = ResolvedDuckDb(".adops/warehouse_stage.duckdb")

    with locked(warehouse, tmp_path, FakeClock()):
        assert (tmp_path / ".adops" / "warehouse_stage.duckdb.lock").is_file()

    assert not (tmp_path / ".adops" / "warehouse_stage.duckdb").exists()


def test_duckdb_second_holder_waits_until_the_first_exits(tmp_path: Path) -> None:
    warehouse = ResolvedDuckDb("stage.duckdb")
    first = ExitStack()
    first.enter_context(locked(warehouse, tmp_path, FakeClock()))
    clock = FakeClock(on_sleep=first.close)
    entered = False

    with locked(warehouse, tmp_path, clock):
        entered = True

    assert entered
    assert clock.sleeps == [POLL]


def test_duckdb_times_out_with_a_message_naming_no_path(tmp_path: Path) -> None:
    warehouse = ResolvedDuckDb(".adops/warehouse_stage.duckdb")
    clock = FakeClock()

    with locked(warehouse, tmp_path, FakeClock()):
        with pytest.raises(WarehouseLocked) as raised:
            with locked(warehouse, tmp_path, clock):
                pytest.fail("entered a held lock")

    error = raised.value
    assert str(error) == "Another run is using the stage Warehouse; gave up after 30 minutes."
    for leak in (str(tmp_path), "warehouse_stage", ".lock", ".adops"):
        assert leak not in str(error)
        assert leak not in repr(error)
    assert error.__context__ is None
    assert clock.sleeps == [POLL] * int(DEFAULT_LOCK_TIMEOUT / POLL)


def test_a_zero_timeout_fails_without_sleeping(tmp_path: Path) -> None:
    warehouse = ResolvedDuckDb("stage.duckdb")
    clock = FakeClock()

    with locked(warehouse, tmp_path, FakeClock()):
        with pytest.raises(WarehouseLocked):
            with locked(warehouse, tmp_path, clock, timeout=0):
                pass

    assert clock.sleeps == []


def test_duckdb_lock_is_released_when_the_block_raises(tmp_path: Path) -> None:
    warehouse = ResolvedDuckDb("stage.duckdb")

    with pytest.raises(RuntimeError):
        with locked(warehouse, tmp_path, FakeClock()):
            raise RuntimeError("the run failed")

    with locked(warehouse, tmp_path, FakeClock(), timeout=0):
        pass


def test_duckdb_lock_is_released_when_waiting_times_out(tmp_path: Path) -> None:
    warehouse = ResolvedDuckDb("stage.duckdb")

    with locked(warehouse, tmp_path, FakeClock()):
        with pytest.raises(WarehouseLocked):
            with locked(warehouse, tmp_path, FakeClock(), timeout=0):
                pass

    with locked(warehouse, tmp_path, FakeClock(), timeout=0):
        pass


HOLD_DUCKDB_OPEN = (
    "import duckdb, sys; c = duckdb.connect(sys.argv[1]); "
    "print('open', flush=True); sys.stdin.read()"
)


def hold_duckdb_open(path: Path) -> subprocess.Popen[str]:
    """Another process with the DuckDB file open, like a run whose process is still exiting."""
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_DUCKDB_OPEN, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout is not None
    assert holder.stdout.readline() == "open\n"
    return holder


def release(holder: subprocess.Popen[str]) -> None:
    holder.communicate()


def test_duckdb_waits_until_another_process_closes_the_warehouse_file(tmp_path: Path) -> None:
    holder = hold_duckdb_open(tmp_path / "stage.duckdb")
    clock = FakeClock(on_sleep=lambda: release(holder))
    entered = False

    with locked(ResolvedDuckDb("stage.duckdb"), tmp_path, clock):
        entered = True
        duckdb.connect(str(tmp_path / "stage.duckdb")).close()

    assert entered
    assert clock.sleeps == [POLL]


def test_a_warehouse_file_no_process_has_open_is_entered_without_waiting(tmp_path: Path) -> None:
    duckdb.connect(str(tmp_path / "stage.duckdb")).close()
    clock = FakeClock()

    with locked(ResolvedDuckDb("stage.duckdb"), tmp_path, clock, timeout=0):
        pass

    assert clock.sleeps == []


def test_a_warehouse_file_another_program_keeps_open_is_entered_after_the_grace(
    tmp_path: Path,
) -> None:
    holder = hold_duckdb_open(tmp_path / "stage.duckdb")
    clock = FakeClock()
    try:
        with locked(ResolvedDuckDb("stage.duckdb"), tmp_path, clock):
            with pytest.raises(duckdb.IOException):
                duckdb.connect(str(tmp_path / "stage.duckdb")).close()
    finally:
        release(holder)

    assert sum(clock.sleeps) == DUCKDB_CLOSE_GRACE_SECONDS


def test_the_grace_never_outlasts_a_shorter_lock_timeout(tmp_path: Path) -> None:
    holder = hold_duckdb_open(tmp_path / "stage.duckdb")
    clock = FakeClock()
    try:
        with locked(ResolvedDuckDb("stage.duckdb"), tmp_path, clock, timeout=2):
            pass
    finally:
        release(holder)

    assert sum(clock.sleeps) == 2


def test_a_warehouse_file_duckdb_cannot_open_is_left_for_the_run_to_report(
    tmp_path: Path,
) -> None:
    (tmp_path / "stage.duckdb").write_bytes(b"not a duckdb file")
    clock = FakeClock()

    with locked(ResolvedDuckDb("stage.duckdb"), tmp_path, clock, timeout=0):
        pass

    assert clock.sleeps == []


def test_two_duckdb_warehouses_do_not_block_each_other(tmp_path: Path) -> None:
    with locked(ResolvedDuckDb("stage.duckdb"), tmp_path, FakeClock()):
        with locked(ResolvedDuckDb("prod.duckdb"), tmp_path, FakeClock(), timeout=0):
            pass


def test_duckdb_ignores_the_pipeline_and_keeps_one_lock_per_file(tmp_path: Path) -> None:
    warehouse = ResolvedDuckDb("stage.duckdb")

    with locked(warehouse, tmp_path, FakeClock(), pipeline="x"):
        assert (tmp_path / "stage.duckdb.lock").is_file()
        with pytest.raises(WarehouseLocked):
            with locked(warehouse, tmp_path, FakeClock(), timeout=0, pipeline="y"):
                pytest.fail("a second Pipeline entered DuckDB's single lock")


def test_an_unwritable_lock_folder_is_unreachable_and_names_no_path(tmp_path: Path) -> None:
    (tmp_path / ".adops").write_text("a file where the folder should be")
    warehouse = ResolvedDuckDb(".adops/warehouse_stage.duckdb")

    with pytest.raises(WarehouseUnreachable) as raised:
        with locked(warehouse, tmp_path, FakeClock()):
            pytest.fail("entered without a lock file")

    assert str(tmp_path) not in str(raised.value) + repr(raised.value)
    assert raised.value.__context__ is None


# Postgres: a session-level advisory lock on its own autocommit connection


@pytest.fixture
def connections(monkeypatch: pytest.MonkeyPatch) -> list[psycopg.Connection]:
    """Every connection warehouse_lock opens, in order."""
    opened: list[psycopg.Connection] = []
    real_connect = psycopg.connect

    def spy(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(psycopg, "connect", spy)
    return opened


def test_postgres_lock_uses_its_own_autocommit_connection_for_the_whole_block(
    tmp_path: Path, postgres_warehouse, connections
) -> None:
    with locked(postgres_warehouse.connection, tmp_path, FakeClock()):
        (connection,) = connections
        assert connection.autocommit
        assert not connection.closed
        assert postgres_warehouse.rows(ADVISORY_LOCKS) == [(1,)]

    assert connection.closed
    assert postgres_warehouse.rows(ADVISORY_LOCKS) == [(0,)]


def test_postgres_warehouse_wide_holder_waits_then_gets_the_lock_after_the_first_exits(
    tmp_path: Path, postgres_warehouse
) -> None:
    warehouse = postgres_warehouse.connection
    first = ExitStack()
    first.enter_context(locked(warehouse, tmp_path, FakeClock()))
    threading.Timer(0.3, first.close).start()

    started = time.monotonic()
    with locked(warehouse, tmp_path, FakeClock(), timeout=10):
        assert time.monotonic() - started >= 0.25


def test_postgres_same_pipeline_times_out_then_gets_the_lock_after_the_first_exits(
    tmp_path: Path, postgres_warehouse, connections
) -> None:
    warehouse = postgres_warehouse.connection
    first = ExitStack()
    first.enter_context(locked(warehouse, tmp_path, FakeClock(), pipeline="shop_sync"))

    with pytest.raises(WarehouseLocked) as raised:
        with locked(warehouse, tmp_path, FakeClock(), timeout=POLL, pipeline="shop_sync"):
            pytest.fail("the same Pipeline entered twice")
    assert connections[-1].closed

    clock = FakeClock(on_sleep=first.close)
    with locked(warehouse, tmp_path, clock, pipeline="shop_sync"):
        pass

    assert clock.sleeps == [POLL]
    assert_no_connection_detail(raised.value, warehouse)


@pytest.mark.parametrize("pipeline", [None, "shop_sync"])
def test_postgres_lock_is_released_and_closed_when_the_block_raises(
    tmp_path: Path, postgres_warehouse, connections, pipeline
) -> None:
    warehouse = postgres_warehouse.connection

    with pytest.raises(RuntimeError):
        with locked(warehouse, tmp_path, FakeClock(), pipeline=pipeline):
            raise RuntimeError("the run failed")

    assert connections[-1].closed
    assert postgres_warehouse.rows(ADVISORY_LOCKS) == [(0,)]
    with locked(warehouse, tmp_path, FakeClock(), timeout=0):
        pass


def test_two_postgres_databases_do_not_block_each_other(
    tmp_path: Path, postgres_warehouse, postgres_target
) -> None:
    with locked(postgres_warehouse.connection, tmp_path, FakeClock()):
        with locked(postgres_target.connection, tmp_path, FakeClock(), timeout=0):
            pass


def test_an_unreachable_postgres_is_reported_without_connection_detail(
    tmp_path: Path, postgres_warehouse
) -> None:
    warehouse = replace(postgres_warehouse.connection, password=SENTINEL_PASSWORD)

    with pytest.raises(WarehouseUnreachable) as raised:
        with locked(warehouse, tmp_path, FakeClock()):
            pytest.fail("entered without a connection")

    assert_no_connection_detail(raised.value, warehouse)


def test_losing_the_connection_while_a_pipeline_waits_is_unreachable_and_closes_it(
    tmp_path: Path, postgres_warehouse, connections
) -> None:
    warehouse = postgres_warehouse.connection
    with locked(warehouse, tmp_path, FakeClock(), pipeline="shop_sync"):
        clock = FakeClock(on_sleep=lambda: connections[-1].close())
        with pytest.raises(WarehouseUnreachable) as raised:
            with locked(warehouse, tmp_path, clock, pipeline="shop_sync"):
                pytest.fail("entered a held lock")

    assert clock.sleeps == [POLL]
    assert connections[-1].closed
    assert_no_connection_detail(raised.value, warehouse)


def test_losing_the_connection_while_warehouse_wide_waits_is_unreachable(
    tmp_path: Path, postgres_warehouse
) -> None:
    warehouse = postgres_warehouse.connection
    with locked(warehouse, tmp_path, FakeClock(), pipeline="shop_sync"):
        threading.Thread(target=terminate_lock_waiter, args=(postgres_warehouse,)).start()
        with pytest.raises(WarehouseUnreachable) as raised:
            with locked(warehouse, tmp_path, FakeClock(), timeout=10):
                pytest.fail("entered a held lock")

    assert_no_connection_detail(raised.value, warehouse)


def terminate_lock_waiter(postgres_warehouse) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        terminated = postgres_warehouse.rows(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE application_name = %s AND wait_event_type = 'Lock'",
            APPLICATION_NAME,
        )
        if terminated:
            return
        time.sleep(0.05)


@pytest.mark.parametrize("pipeline", [None, "shop_sync"])
def test_losing_the_connection_inside_the_block_still_exits_cleanly(
    tmp_path: Path, postgres_warehouse, connections, pipeline
) -> None:
    warehouse = postgres_warehouse.connection

    with locked(warehouse, tmp_path, FakeClock(), pipeline=pipeline):
        connections[-1].close()

    assert connections[-1].closed


@pytest.mark.parametrize("pipeline", [None, "shop_sync"])
def test_a_lock_is_no_longer_held_once_the_server_ends_its_session(
    tmp_path: Path, postgres_warehouse, connections, pipeline
) -> None:
    with locked(postgres_warehouse.connection, tmp_path, FakeClock(), pipeline=pipeline) as held:
        assert held.still_held()
        session = connections[-1]
        ended = postgres_warehouse.rows(
            "SELECT pg_terminate_backend(%s, 5000)", session.info.backend_pid
        )
        assert ended == [(True,)]
        assert not session.closed
        assert not held.still_held()


@pytest.mark.parametrize("pipeline", [None, "shop_sync"])
def test_a_duckdb_lock_stays_held_for_its_block(tmp_path: Path, pipeline) -> None:
    with locked(ResolvedDuckDb("stage.duckdb"), tmp_path, FakeClock(), pipeline=pipeline) as held:
        assert held.still_held()


def assert_no_connection_detail(error: Exception, warehouse: ResolvedConnection) -> None:
    text = str(error) + repr(error)
    for detail in (warehouse.password, warehouse.user, warehouse.host, warehouse.database):
        assert detail not in text
    assert error.__cause__ is None
    assert error.__context__ is None


def test_lock_key_fits_a_postgres_bigint() -> None:
    assert 0 < module.ADVISORY_LOCK_KEY < 2**63


# Postgres: a shared Warehouse-wide key plus an exclusive key per Pipeline

ADVISORY_LOCK_MODES = (
    "SELECT classid::bigint, objid::bigint, objsubid, mode FROM pg_locks "
    "WHERE locktype = 'advisory' AND granted "
    "AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
    "ORDER BY objsubid, mode"
)


def as_oid(value: int) -> int:
    return value & 0xFFFF_FFFF


def test_two_different_pipelines_hold_their_locks_at_once(
    tmp_path: Path, postgres_warehouse, connections
) -> None:
    warehouse = postgres_warehouse.connection

    with locked(warehouse, tmp_path, FakeClock(), timeout=0, pipeline="shop_sync"):
        with locked(warehouse, tmp_path, FakeClock(), timeout=0, pipeline="crm_sync"):
            first, second = connections
            assert first is not second
            assert postgres_warehouse.rows(ADVISORY_LOCKS) == [(4,)]


def test_a_pipeline_holds_the_warehouse_key_shared_and_its_own_key_exclusively(
    tmp_path: Path, postgres_warehouse
) -> None:
    namespace, key = pipeline_lock_key("shop_sync")

    with locked(postgres_warehouse.connection, tmp_path, FakeClock(), pipeline="shop_sync"):
        assert postgres_warehouse.rows(ADVISORY_LOCK_MODES) == [
            (ADVISORY_LOCK_KEY >> 32, as_oid(ADVISORY_LOCK_KEY), 1, "ShareLock"),
            (namespace, as_oid(key), 2, "ExclusiveLock"),
        ]

    assert postgres_warehouse.rows(ADVISORY_LOCKS) == [(0,)]


def test_a_warehouse_wide_lock_holds_the_warehouse_key_exclusively(
    tmp_path: Path, postgres_warehouse
) -> None:
    with locked(postgres_warehouse.connection, tmp_path, FakeClock()):
        assert postgres_warehouse.rows(ADVISORY_LOCK_MODES) == [
            (ADVISORY_LOCK_KEY >> 32, as_oid(ADVISORY_LOCK_KEY), 1, "ExclusiveLock"),
        ]


def test_a_waiting_pipeline_drops_its_shared_hold_while_it_sleeps(
    tmp_path: Path, postgres_warehouse
) -> None:
    warehouse = postgres_warehouse.connection
    shared_while_sleeping: list[list[tuple]] = []
    clock = FakeClock(
        on_sleep=lambda: shared_while_sleeping.append(postgres_warehouse.rows(ADVISORY_LOCKS))
    )

    with locked(warehouse, tmp_path, FakeClock(), pipeline="shop_sync"):
        with pytest.raises(WarehouseLocked):
            with locked(warehouse, tmp_path, clock, timeout=2 * POLL, pipeline="shop_sync"):
                pytest.fail("the same Pipeline entered twice")

    assert shared_while_sleeping == [[(2,)], [(2,)]]


def test_a_warehouse_wide_lock_times_out_while_a_pipeline_runs(
    tmp_path: Path, postgres_warehouse, connections
) -> None:
    warehouse = postgres_warehouse.connection

    with locked(warehouse, tmp_path, FakeClock(), pipeline="shop_sync"):
        started = time.monotonic()
        with pytest.raises(WarehouseLocked) as raised:
            with locked(warehouse, tmp_path, FakeClock(), timeout=0.3):
                pytest.fail("entered while a Pipeline ran")
        assert time.monotonic() - started >= 0.25
        assert connections[-1].closed

    assert_no_connection_detail(raised.value, warehouse)


def test_a_pipeline_lock_times_out_while_a_warehouse_wide_lock_is_held(
    tmp_path: Path, postgres_warehouse
) -> None:
    warehouse = postgres_warehouse.connection

    with locked(warehouse, tmp_path, FakeClock()):
        with pytest.raises(WarehouseLocked):
            with locked(warehouse, tmp_path, FakeClock(), timeout=POLL, pipeline="shop_sync"):
                pytest.fail("a Pipeline entered a Warehouse-wide hold")


def test_a_warehouse_wide_lock_leaves_no_lock_timeout_on_its_session(
    tmp_path: Path, postgres_warehouse, connections
) -> None:
    with locked(postgres_warehouse.connection, tmp_path, FakeClock(), timeout=5):
        (connection,) = connections
        assert connection.execute("SHOW lock_timeout").fetchone() == ("0",)


def test_a_warehouse_wide_lock_is_not_starved_by_pipelines_taking_turns(
    tmp_path: Path, postgres_warehouse
) -> None:
    warehouse = postgres_warehouse.connection
    stop = threading.Event()
    turns = {"shop_sync": 0, "crm_sync": 0}

    def take_turns(pipeline: str) -> None:
        while not stop.is_set():
            with warehouse_lock(
                warehouse, tmp_path, "stage", timeout=30, poll=0.01, pipeline=pipeline
            ):
                turns[pipeline] += 1
                time.sleep(0.05)

    runners = [threading.Thread(target=take_turns, args=(name,)) for name in turns]
    for runner in runners:
        runner.start()
    try:
        while min(turns.values()) < 3:
            time.sleep(0.01)
        with locked(warehouse, tmp_path, FakeClock(), timeout=10):
            assert postgres_warehouse.rows(ADVISORY_LOCKS) == [(1,)]
    finally:
        stop.set()
        for runner in runners:
            runner.join()


def test_the_pipeline_key_is_pinned_and_fits_two_postgres_ints() -> None:
    assert pipeline_lock_key("shop_sync") == (1633972080, -1421287786)
    for name in ("shop_sync", "crm_sync", "", "ü"):
        for part in pipeline_lock_key(name):
            assert -(2**31) <= part < 2**31


def test_the_pipeline_key_is_the_same_in_a_new_process() -> None:
    printed = subprocess.run(
        [
            sys.executable,
            "-c",
            "from adops.infrastructure.warehouse_lock import pipeline_lock_key as k;"
            "print(k('shop_sync'))",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    assert printed.strip() == str(pipeline_lock_key("shop_sync"))


# Postgres: one Warehouse-wide dbt Lock, apart from every Pipeline Lock


def dbt_locked(warehouse, clock: FakeClock, timeout: float = DEFAULT_LOCK_TIMEOUT):
    return dbt_lock(
        warehouse,
        timeout,
        poll=POLL,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        environment="stage",
    )


def test_dbt_lock_refuses_a_second_holder_then_lets_it_in_after_the_first_exits(
    postgres_warehouse, connections
) -> None:
    warehouse = postgres_warehouse.connection
    events: list[str] = []
    first = ExitStack()
    first.enter_context(dbt_locked(warehouse, FakeClock()))
    events.append("first in")

    with pytest.raises(WarehouseLocked) as raised:
        with dbt_locked(warehouse, FakeClock(), timeout=0):
            pytest.fail("two dbt Lock holders at once")
    assert connections[-1].closed

    def first_exits() -> None:
        first.close()
        events.append("first out")

    clock = FakeClock(on_sleep=first_exits)
    with dbt_locked(warehouse, clock):
        events.append("second in")

    assert clock.sleeps == [POLL]
    assert events == ["first in", "first out", "second in"]
    assert_no_connection_detail(raised.value, warehouse)


def test_dbt_lock_is_held_exclusively_on_its_own_key(postgres_warehouse) -> None:
    with dbt_locked(postgres_warehouse.connection, FakeClock()):
        held = postgres_warehouse.rows(ADVISORY_LOCK_MODES)

    namespace, key = DBT_LOCK_KEY
    assert held == [(as_oid(namespace), as_oid(key), 2, "ExclusiveLock")]
    assert postgres_warehouse.rows(ADVISORY_LOCKS) == [(0,)]


def test_a_run_holding_its_pipeline_lock_also_takes_the_dbt_lock(
    tmp_path: Path, postgres_warehouse
) -> None:
    warehouse = postgres_warehouse.connection

    with locked(warehouse, tmp_path, FakeClock(), timeout=0, pipeline="shop_sync"):
        with dbt_locked(warehouse, FakeClock(), timeout=0):
            with locked(warehouse, tmp_path, FakeClock(), timeout=0, pipeline="crm_sync"):
                assert postgres_warehouse.rows(ADVISORY_LOCKS) == [(5,)]


def test_dbt_lock_is_released_and_closed_when_the_block_raises(
    postgres_warehouse, connections
) -> None:
    warehouse = postgres_warehouse.connection

    with pytest.raises(RuntimeError, match="dbt"):
        with dbt_locked(warehouse, FakeClock()):
            raise RuntimeError("dbt")

    assert connections[-1].closed
    with dbt_locked(warehouse, FakeClock(), timeout=0):
        pass


def test_losing_the_connection_inside_the_dbt_lock_still_exits_cleanly(
    postgres_warehouse, connections
) -> None:
    with dbt_locked(postgres_warehouse.connection, FakeClock()):
        connections[-1].close()

    assert connections[-1].closed


def test_dbt_lock_does_nothing_on_duckdb(tmp_path: Path, connections) -> None:
    clock = FakeClock()

    with dbt_locked(ResolvedDuckDb(str(tmp_path / "w.duckdb")), clock, timeout=0):
        with dbt_locked(ResolvedDuckDb(str(tmp_path / "w.duckdb")), clock, timeout=0):
            pass

    assert connections == []
    assert clock.sleeps == []
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("name", ["shop_sync", "crm_sync", "", "a" * 200])
def test_the_dbt_key_is_apart_from_every_pipeline_key_and_the_ddl_key(name: str) -> None:
    namespace, key = DBT_LOCK_KEY
    assert namespace not in (PIPELINE_LOCK_NAMESPACE, ADOPS_DDL_LOCK_KEY[0])
    assert DBT_LOCK_KEY != pipeline_lock_key(name)
    assert DBT_LOCK_KEY != ADOPS_DDL_LOCK_KEY
    assert -(2**31) <= namespace < 2**31 and -(2**31) <= key < 2**31


def test_a_pipeline_standing_aside_lets_a_warehouse_wide_holder_in_and_takes_the_key_back(
    tmp_path: Path, postgres_warehouse
) -> None:
    warehouse = postgres_warehouse.connection

    def same_pipeline_is_shut_out() -> None:
        with pytest.raises(WarehouseLocked):
            with locked(warehouse, tmp_path, FakeClock(), timeout=0, pipeline="shop_sync"):
                pytest.fail("the same Pipeline entered twice")

    with locked(warehouse, tmp_path, FakeClock(), pipeline="shop_sync") as held:
        with held.step_aside():
            same_pipeline_is_shut_out()
            with locked(warehouse, tmp_path, FakeClock(), timeout=2):
                pass
        same_pipeline_is_shut_out()
        with pytest.raises(WarehouseLocked):
            with locked(warehouse, tmp_path, FakeClock(), timeout=0):
                pytest.fail("a Warehouse-wide holder entered while the run held its key")

    assert postgres_warehouse.rows(ADVISORY_LOCKS) == [(0,)]


def test_standing_aside_holds_only_the_pipeline_key(tmp_path: Path, postgres_warehouse) -> None:
    namespace, key = pipeline_lock_key("shop_sync")

    warehouse = postgres_warehouse.connection

    with locked(warehouse, tmp_path, FakeClock(), pipeline="shop_sync") as held:
        with held.step_aside():
            assert postgres_warehouse.rows(ADVISORY_LOCK_MODES) == [
                (namespace, as_oid(key), 2, "ExclusiveLock"),
            ]


def test_taking_the_key_back_gives_up_after_the_runs_lock_timeout(
    tmp_path: Path, postgres_warehouse
) -> None:
    warehouse = postgres_warehouse.connection
    clock = FakeClock()
    holder = ExitStack()

    with pytest.raises(WarehouseLocked):
        with locked(warehouse, tmp_path, clock, timeout=3 * POLL, pipeline="shop_sync") as held:
            with held.step_aside():
                holder.enter_context(locked(warehouse, tmp_path, FakeClock(), timeout=2))
            pytest.fail("the run went on without its shared key")
    holder.close()

    assert clock.sleeps == [POLL, POLL, POLL]
    assert postgres_warehouse.rows(ADVISORY_LOCKS) == [(0,)]


def test_a_duckdb_run_standing_aside_keeps_the_file_lock(tmp_path: Path) -> None:
    warehouse = ResolvedDuckDb("stage.duckdb")

    with locked(warehouse, tmp_path, FakeClock(), pipeline="shop_sync") as held:
        with held.step_aside():
            with pytest.raises(WarehouseLocked):
                with locked(warehouse, tmp_path, FakeClock(), timeout=0):
                    pytest.fail("a second holder entered the DuckDB Warehouse")


def test_a_warehouse_wide_holder_standing_aside_keeps_its_lock(
    tmp_path: Path, postgres_warehouse
) -> None:
    warehouse = postgres_warehouse.connection

    with locked(warehouse, tmp_path, FakeClock()) as held:
        with held.step_aside():
            with pytest.raises(WarehouseLocked):
                with locked(warehouse, tmp_path, FakeClock(), timeout=0, pipeline="shop_sync"):
                    pytest.fail("a Pipeline entered while the Warehouse-wide lock was held")
