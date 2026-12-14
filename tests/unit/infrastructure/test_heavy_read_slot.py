import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
import pytest

from adops.application.ports import HeavyReadBusy, ResolvedConnection
from adops.infrastructure.heavy_read_slot import (
    APPLICATION_NAME,
    DAGSTER_PG_SETTINGS,
    HEAVY_SLOT_KEY,
    LOCK_FILE,
    FileHeavyReadSlot,
    HeavyReadSlotUnreachable,
    Polling,
    PostgresHeavyReadSlot,
    SlotDatabase,
    build_heavy_read_slot,
)
from adops.infrastructure.run_liveness import LIVENESS_NAMESPACE
from adops.infrastructure.warehouse_lock import (
    ADVISORY_LOCK_KEY,
    DBT_LOCK_KEY,
    PIPELINE_LOCK_NAMESPACE,
)

POLL = 5.0
SENTINEL_PASSWORD = "s3cr3t-heavy-slot-sentinel"
DAGSTER_ENV = {
    "DAGSTER_PG_HOST": "dagster-db",
    "DAGSTER_PG_PORT": "5432",
    "DAGSTER_PG_DB": "dagster",
    "DAGSTER_PG_USER": "dagster",
    "DAGSTER_PG_PASSWORD": SENTINEL_PASSWORD,
}


@dataclass
class StandAside:
    """A step_aside that records each entry and whether the clock slept inside it."""

    inside: bool = False
    entries: int = 0
    sleeps_inside: list[bool] = field(default_factory=list)

    @contextmanager
    def __call__(self) -> Iterator[None]:
        self.entries += 1
        self.inside = True
        try:
            yield
        finally:
            self.inside = False


@dataclass
class FakeClock:
    """A monotonic clock that only moves when the slot sleeps."""

    aside: StandAside
    now: float = 0.0
    sleeps: list[float] = field(default_factory=list)
    on_sleep: Callable[[], None] = lambda: None

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.aside.sleeps_inside.append(self.aside.inside)
        self.sleeps.append(seconds)
        self.now += seconds
        self.on_sleep()

    @property
    def polling(self) -> Polling:
        return Polling(POLL, self.sleep, self.monotonic)


@dataclass
class Waits:
    count: int = 0

    def __call__(self) -> None:
        self.count += 1


def file_slot(tmp_path: Path, clock: FakeClock) -> FileHeavyReadSlot:
    return FileHeavyReadSlot(tmp_path / LOCK_FILE, clock.polling)


def holding(slot, wait: float = 0) -> ExitStack:
    stack = ExitStack()
    stack.enter_context(slot.hold(wait, Waits(), StandAside()))
    return stack


def test_the_slot_key_is_apart_from_every_other_adops_lock_key() -> None:
    namespace, _ = HEAVY_SLOT_KEY
    assert namespace not in {
        PIPELINE_LOCK_NAMESPACE,
        DBT_LOCK_KEY[0],
        LIVENESS_NAMESPACE,
        ADVISORY_LOCK_KEY >> 32,
    }
    assert HEAVY_SLOT_KEY != DBT_LOCK_KEY
    assert all(-(2**31) <= part < 2**31 for part in HEAVY_SLOT_KEY)


def test_every_dagster_setting_builds_the_postgres_slot_without_connecting(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: pytest.fail("connected"))

    slot = build_heavy_read_slot(tmp_path, DAGSTER_ENV)

    assert slot == PostgresHeavyReadSlot(
        SlotDatabase("dagster-db", "5432", "dagster", "dagster", SENTINEL_PASSWORD)
    )
    assert SENTINEL_PASSWORD not in repr(slot)


@pytest.mark.parametrize("missing", DAGSTER_PG_SETTINGS)
def test_a_missing_or_empty_dagster_setting_builds_the_projects_flock(
    tmp_path: Path, missing: str
) -> None:
    without = {name: value for name, value in DAGSTER_ENV.items() if name != missing}
    empty = {**DAGSTER_ENV, missing: ""}

    for env in (without, empty):
        assert build_heavy_read_slot(tmp_path, env) == FileHeavyReadSlot(
            tmp_path / ".adops" / "heavy_read.lock"
        )
    assert not (tmp_path / ".adops").exists()


def test_a_free_slot_is_held_at_once_without_waiting(tmp_path: Path) -> None:
    aside = StandAside()
    clock = FakeClock(aside)
    waits = Waits()

    with file_slot(tmp_path, clock).hold(60, waits, aside):
        pass

    assert (waits.count, aside.entries, clock.sleeps) == (0, 0, [])


def test_the_flock_lives_in_the_projects_adops_folder_and_excludes_a_second_holder(
    tmp_path: Path,
) -> None:
    aside = StandAside()
    slot = file_slot(tmp_path, FakeClock(aside))

    with holding(slot):
        assert (tmp_path / ".adops" / "heavy_read.lock").is_file()
        with pytest.raises(HeavyReadBusy):
            with slot.hold(0, Waits(), aside):
                pytest.fail("two holders at once")

    with slot.hold(0, Waits(), aside):
        pass


def test_a_wait_of_zero_tries_once_without_waiting_or_standing_aside(tmp_path: Path) -> None:
    aside = StandAside()
    clock = FakeClock(aside)
    waits = Waits()
    slot = file_slot(tmp_path, clock)

    with holding(slot), pytest.raises(HeavyReadBusy):
        with slot.hold(0, waits, aside):
            pytest.fail("entered a busy slot")

    assert (waits.count, aside.entries, clock.sleeps) == (0, 0, [])


def test_a_busy_slot_polls_inside_step_aside_until_the_deadline(tmp_path: Path) -> None:
    aside = StandAside()
    clock = FakeClock(aside)
    waits = Waits()
    slot = file_slot(tmp_path, clock)

    with holding(slot), pytest.raises(HeavyReadBusy):
        with slot.hold(12, waits, aside):
            pytest.fail("entered a busy slot")

    assert clock.sleeps == [POLL, POLL, POLL]
    assert clock.now == 15
    assert aside.sleeps_inside == [True, True, True]
    assert aside.entries == 3
    assert waits.count == 1


def test_a_slot_freed_while_polling_is_taken_and_on_wait_ran_once(tmp_path: Path) -> None:
    aside = StandAside()
    first = holding(file_slot(tmp_path, FakeClock(aside)))
    clock = FakeClock(aside)
    clock.on_sleep = lambda: clock.now >= 3 * POLL and first.close()
    waits = Waits()

    with file_slot(tmp_path, clock).hold(60 * 60, waits, aside):
        assert not aside.inside

    assert clock.sleeps == [POLL, POLL, POLL]
    assert aside.sleeps_inside == [True, True, True]
    assert waits.count == 1


def test_the_flock_is_released_when_the_block_raises(tmp_path: Path) -> None:
    slot = file_slot(tmp_path, FakeClock(StandAside()))

    with pytest.raises(RuntimeError):
        with slot.hold(0, Waits(), StandAside()):
            raise RuntimeError("step failed")

    with slot.hold(0, Waits(), StandAside()):
        pass


def test_an_unwritable_lock_folder_is_unreachable_and_names_no_path(tmp_path: Path) -> None:
    (tmp_path / ".adops").write_text("a file, not a folder")
    slot = file_slot(tmp_path, FakeClock(StandAside()))

    with pytest.raises(HeavyReadSlotUnreachable) as raised:
        with slot.hold(0, Waits(), StandAside()):
            pytest.fail("held without a lock file")

    assert str(tmp_path) not in str(raised.value) + repr(raised.value)
    assert raised.value.__context__ is None


@pytest.fixture
def connections(monkeypatch: pytest.MonkeyPatch) -> list[psycopg.Connection]:
    """Every connection the slot opens, in order."""
    opened: list[psycopg.Connection] = []
    real_connect = psycopg.connect

    def spy(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(psycopg, "connect", spy)
    return opened


def slot_database(connection: ResolvedConnection) -> SlotDatabase:
    return SlotDatabase(
        connection.host,
        str(connection.port),
        connection.database,
        connection.user,
        connection.password,
    )


def postgres_slot(postgres_warehouse, clock: FakeClock) -> PostgresHeavyReadSlot:
    return PostgresHeavyReadSlot(slot_database(postgres_warehouse.connection), clock.polling)


SLOT_LOCKS = (
    "SELECT classid::bigint, objid::bigint, mode, application_name FROM pg_locks "
    "JOIN pg_stat_activity USING (pid) "
    "WHERE locktype = 'advisory' AND granted AND pg_locks.database = "
    "(SELECT oid FROM pg_database WHERE datname = current_database())"
)


def wait_until_slot_lock_is_gone(postgres_warehouse) -> None:
    """psycopg's close() returns before Postgres has dropped the session's advisory lock."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if postgres_warehouse.rows(SLOT_LOCKS) == []:
            return
        time.sleep(0.05)
    pytest.fail("the Heavy Read Slot advisory lock was still held 10 s after its session closed")


def test_postgres_slot_connects_only_when_held_and_holds_a_session_lock_on_its_key(
    postgres_warehouse, connections
) -> None:
    slot = postgres_slot(postgres_warehouse, FakeClock(StandAside()))
    assert connections == []

    with slot.hold(0, Waits(), StandAside()):
        (connection,) = connections
        assert connection.autocommit
        assert postgres_warehouse.rows(SLOT_LOCKS) == [
            (*HEAVY_SLOT_KEY, "ExclusiveLock", APPLICATION_NAME)
        ]

    assert connection.closed
    wait_until_slot_lock_is_gone(postgres_warehouse)
    assert postgres_warehouse.rows(SLOT_LOCKS) == []


def test_postgres_second_holder_is_busy_until_the_first_exits(postgres_warehouse) -> None:
    aside = StandAside()
    slot = postgres_slot(postgres_warehouse, FakeClock(aside))

    with holding(slot):
        with pytest.raises(HeavyReadBusy):
            with slot.hold(0, Waits(), aside):
                pytest.fail("two holders at once")
    wait_until_slot_lock_is_gone(postgres_warehouse)

    with slot.hold(0, Waits(), aside):
        pass


def test_postgres_slot_is_freed_when_its_holders_session_ends(
    postgres_warehouse, connections
) -> None:
    aside = StandAside()
    slot = postgres_slot(postgres_warehouse, FakeClock(aside))
    first = holding(slot)
    (first_connection,) = connections

    with pytest.raises(HeavyReadBusy):
        with slot.hold(0, Waits(), aside):
            pytest.fail("two holders at once")
    first_connection.close()
    wait_until_slot_lock_is_gone(postgres_warehouse)

    with slot.hold(0, Waits(), aside):
        pass
    first.close()


def test_postgres_waiter_polls_inside_step_aside_and_takes_the_slot_once_freed(
    postgres_warehouse,
) -> None:
    aside = StandAside()
    first = holding(postgres_slot(postgres_warehouse, FakeClock(aside)))
    clock = FakeClock(aside)

    def free_the_slot_on_the_second_poll() -> None:
        if clock.now == 2 * POLL:
            first.close()
            wait_until_slot_lock_is_gone(postgres_warehouse)

    clock.on_sleep = free_the_slot_on_the_second_poll
    waits = Waits()

    with postgres_slot(postgres_warehouse, clock).hold(60, waits, aside):
        pass

    assert clock.sleeps == [POLL, POLL]
    assert aside.sleeps_inside == [True, True]
    assert waits.count == 1


def test_an_unreachable_slot_database_names_no_connection_detail(postgres_warehouse) -> None:
    database = SlotDatabase("127.0.0.1", "1", "nowhere", "nobody", SENTINEL_PASSWORD)
    slot = PostgresHeavyReadSlot(database, FakeClock(StandAside()).polling)

    with pytest.raises(HeavyReadSlotUnreachable) as raised:
        with slot.hold(0, Waits(), StandAside()):
            pytest.fail("held without a database")

    assert_no_connection_detail(raised.value, database)


def test_losing_the_connection_while_polling_is_unreachable(
    postgres_warehouse, connections
) -> None:
    aside = StandAside()
    first = holding(postgres_slot(postgres_warehouse, FakeClock(aside)))
    clock = FakeClock(aside)
    clock.on_sleep = lambda: connections[-1].close()
    slot = postgres_slot(postgres_warehouse, clock)

    with pytest.raises(HeavyReadSlotUnreachable) as raised:
        with slot.hold(60, Waits(), aside):
            pytest.fail("held after losing the connection")
    first.close()

    assert_no_connection_detail(raised.value, slot.database)


def test_busy_text_names_no_dsn_host_or_password(postgres_warehouse) -> None:
    aside = StandAside()
    slot = postgres_slot(postgres_warehouse, FakeClock(aside))

    with holding(slot), pytest.raises(HeavyReadBusy) as raised:
        with slot.hold(10, Waits(), aside):
            pytest.fail("two holders at once")

    assert_no_connection_detail(raised.value, slot.database)
    assert postgres_warehouse.dsn not in str(raised.value)


def assert_no_connection_detail(error: Exception, database: SlotDatabase) -> None:
    text = str(error) + repr(error)
    for detail in (database.password, database.user, database.host, database.dbname):
        assert detail not in text
    assert error.__cause__ is None
    assert error.__context__ is None
