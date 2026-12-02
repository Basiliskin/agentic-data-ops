import subprocess
import sys
import time
from pathlib import Path

import psycopg
import pytest

from adops.infrastructure import run_liveness as module
from adops.infrastructure.run_liveness import (
    APPLICATION_NAME,
    LIVENESS_NAMESPACE,
    LivenessUnavailable,
    hold_liveness_lock,
    liveness_key,
    probe_dead,
)
from adops.infrastructure.warehouse_lock import (
    ADVISORY_LOCK_KEY,
    DBT_LOCK_KEY,
    PIPELINE_LOCK_NAMESPACE,
    dbt_lock,
    pipeline_lock_key,
    warehouse_lock,
)
from adops.infrastructure.warehouse_schemas import ADOPS_DDL_LOCK_KEY

RUN_ID = "0c6b7a52-2f1e-4d38-9a51-6f2f1d0b9e11"
OTHER_RUN_ID = "5e8d1f07-93a4-4b6c-8f0e-2d7c4a1b3e90"
SECRET = "s3cr3t-liveness-sentinel"
UNREACHABLE_HOST = "liveness-host.invalid"
UNREACHABLE_DSN = f"postgresql://liveness_user:{SECRET}@{UNREACHABLE_HOST}:1/liveness_db"


def probe(dsn: str, run_id: str = RUN_ID) -> bool:
    with probe_dead(dsn, run_id) as dead:
        return dead


def terminate_holder(dsn: str) -> None:
    deadline = time.monotonic() + 10
    with psycopg.connect(dsn, autocommit=True) as admin:
        while time.monotonic() < deadline:
            terminated = admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE application_name = %s AND pid <> pg_backend_pid()",
                (APPLICATION_NAME,),
            ).fetchall()
            if terminated:
                return
            time.sleep(0.05)
    pytest.fail("no liveness connection to terminate")


def assert_no_dsn_detail(error: BaseException) -> None:
    text = str(error) + repr(error)
    for detail in (SECRET, UNREACHABLE_HOST, "liveness_user", "liveness_db", "postgresql://"):
        assert detail not in text
    assert error.__cause__ is None
    assert error.__context__ is None


def test_a_held_lock_reads_as_alive_from_another_connection(postgres_warehouse) -> None:
    with hold_liveness_lock(postgres_warehouse.dsn, RUN_ID):
        assert probe(postgres_warehouse.dsn) is False


def test_the_lock_is_free_once_the_holder_exits(postgres_warehouse) -> None:
    with hold_liveness_lock(postgres_warehouse.dsn, RUN_ID):
        pass

    assert probe(postgres_warehouse.dsn) is True


def test_a_killed_holder_reads_as_dead(postgres_warehouse) -> None:
    with hold_liveness_lock(postgres_warehouse.dsn, RUN_ID):
        terminate_holder(postgres_warehouse.dsn)

        assert probe(postgres_warehouse.dsn) is True


def test_a_dead_probe_keeps_the_lock_until_its_block_exits(postgres_warehouse) -> None:
    with probe_dead(postgres_warehouse.dsn, RUN_ID) as dead:
        assert dead is True
        assert probe(postgres_warehouse.dsn) is False

    assert probe(postgres_warehouse.dsn) is True


def test_probing_a_live_run_leaves_its_lock_alone(postgres_warehouse) -> None:
    with hold_liveness_lock(postgres_warehouse.dsn, RUN_ID):
        assert probe(postgres_warehouse.dsn) is False
        assert probe(postgres_warehouse.dsn) is False


def test_a_probe_that_loses_its_connection_still_exits(postgres_warehouse) -> None:
    with probe_dead(postgres_warehouse.dsn, RUN_ID) as dead:
        assert dead is True
        terminate_holder(postgres_warehouse.dsn)

    assert probe(postgres_warehouse.dsn) is True


def test_each_run_has_its_own_lock(postgres_warehouse) -> None:
    with hold_liveness_lock(postgres_warehouse.dsn, RUN_ID):
        assert probe(postgres_warehouse.dsn, OTHER_RUN_ID) is True


def test_the_key_is_the_same_in_another_process() -> None:
    printed = subprocess.run(
        [
            sys.executable,
            "-c",
            "from adops.infrastructure.run_liveness import liveness_key; "
            f"print(liveness_key({RUN_ID!r}))",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    assert printed == str(liveness_key(RUN_ID))


def test_keys_are_apart_from_every_other_advisory_key() -> None:
    namespace, _ = liveness_key(RUN_ID)

    assert namespace == LIVENESS_NAMESPACE
    assert namespace not in (
        ADVISORY_LOCK_KEY,
        PIPELINE_LOCK_NAMESPACE,
        DBT_LOCK_KEY[0],
        ADOPS_DDL_LOCK_KEY[0],
    )
    assert liveness_key(RUN_ID) not in (DBT_LOCK_KEY, ADOPS_DDL_LOCK_KEY, pipeline_lock_key(RUN_ID))
    assert liveness_key(RUN_ID) != liveness_key(OTHER_RUN_ID)
    assert -(2**31) <= liveness_key(RUN_ID)[1] < 2**31


def test_the_key_does_not_use_the_salted_builtin_hash() -> None:
    assert "hash(" not in Path(module.__file__).read_text()


def test_liveness_lock_is_taken_alongside_pipeline_and_dbt_locks(
    tmp_path: Path, postgres_warehouse
) -> None:
    warehouse = postgres_warehouse.connection
    with (
        warehouse_lock(warehouse, tmp_path, "stage", timeout=1, pipeline="shop"),
        dbt_lock(warehouse, timeout=1, environment="stage"),
        hold_liveness_lock(postgres_warehouse.dsn, RUN_ID),
    ):
        assert probe(postgres_warehouse.dsn) is False


def test_lock_connection_is_autocommit_with_keepalives(
    postgres_warehouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, object]] = []
    real_connect = psycopg.connect

    def spy(dsn: str, **kwargs: object) -> psycopg.Connection:
        calls.append(kwargs)
        return real_connect(dsn, **kwargs)

    monkeypatch.setattr(module.psycopg, "connect", spy)

    with hold_liveness_lock(postgres_warehouse.dsn, RUN_ID):
        pass

    (kwargs,) = calls
    assert kwargs["autocommit"] is True
    assert kwargs["application_name"] == APPLICATION_NAME
    assert kwargs["connect_timeout"] == module.CONNECT_TIMEOUT_SECONDS
    assert kwargs["keepalives"] == 1
    assert {"keepalives_idle", "keepalives_interval", "keepalives_count"} <= kwargs.keys()


@pytest.mark.parametrize("opener", [hold_liveness_lock, probe_dead])
def test_an_unreachable_database_raises_a_type_only_error(opener) -> None:
    with pytest.raises(LivenessUnavailable) as raised:
        with opener(UNREACHABLE_DSN, RUN_ID):
            pytest.fail("entered without a connection")

    assert_no_dsn_detail(raised.value)


@pytest.mark.parametrize("opener", [hold_liveness_lock, probe_dead])
def test_a_failing_lock_query_raises_a_type_only_error(
    opener, postgres_warehouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_connect = psycopg.connect

    def closed(dsn: str, **kwargs: object) -> psycopg.Connection:
        connection = real_connect(dsn, **kwargs)
        if kwargs.get("application_name") == APPLICATION_NAME:
            connection.close()
        return connection

    monkeypatch.setattr(module.psycopg, "connect", closed)

    with pytest.raises(LivenessUnavailable) as raised:
        with opener(postgres_warehouse.dsn, RUN_ID):
            pytest.fail("entered without a lock")

    assert_no_dsn_detail(raised.value)
