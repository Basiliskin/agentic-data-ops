import json
import socket
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

import duckdb
import pytest
from mongo_fakes import FakeMongo
from pymongo.errors import ServerSelectionTimeoutError

from adops.application.connection_check import ConnectionProbe, check_connections
from adops.application.ports import (
    ConnectorNotInstalledError,
    ResolvedCommunitySource,
    ResolvedConnection,
    ResolvedMongo,
    WarehouseBusy,
    WarehouseUnreachable,
)
from adops.domain.environment import Environment
from adops.infrastructure import connection_probe
from adops.infrastructure.airbyte_connector import (
    INSTALLED_MARKER,
    ConnectorInstall,
    ProgramTimedOut,
)
from adops.infrastructure.connection_probe import DriverConnectionProbe
from adops.infrastructure.warehouse_connections import UnknownConnectionKindError


def closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def no_side_files(path: Path) -> bool:
    return not path.exists() and not Path(f"{path}.lock").exists()


def test_the_driver_probe_satisfies_the_application_port(tmp_path):
    probe: ConnectionProbe = DriverConnectionProbe(tmp_path)

    assert isinstance(probe, DriverConnectionProbe)


def test_a_reachable_postgres_connects_without_creating_anything(postgres_warehouse):
    schemas = postgres_warehouse.schemas()

    assert DriverConnectionProbe(Path()).postgres(postgres_warehouse.connection) is True
    assert postgres_warehouse.schemas() == schemas


def test_a_wrong_password_is_unreachable(postgres_warehouse):
    connection = replace(postgres_warehouse.connection, password="not-the-password")

    assert DriverConnectionProbe(Path()).postgres(connection) is False


def test_a_closed_port_is_unreachable():
    connection = ResolvedConnection("127.0.0.1", closed_port(), "db", "adops", "secret")

    assert DriverConnectionProbe(Path()).postgres(connection) is False


def test_a_reachable_postgres_source_connects_through_its_source_engine(postgres_warehouse):
    schemas = postgres_warehouse.schemas()

    assert DriverConnectionProbe(Path()).source(postgres_warehouse.connection) is True
    assert postgres_warehouse.schemas() == schemas


def test_a_postgres_source_with_a_wrong_password_is_unreachable(postgres_warehouse):
    connection = replace(postgres_warehouse.connection, password="not-the-password")

    assert DriverConnectionProbe(Path()).source(connection) is False


@pytest.mark.parametrize("kind", ["postgres", "mysql", "mssql"])
def test_a_source_on_a_closed_port_is_unreachable(kind):
    connection = ResolvedConnection("127.0.0.1", closed_port(), "db", "adops", "secret", kind)
    started = time.monotonic()

    assert DriverConnectionProbe(Path()).source(connection) is False
    assert time.monotonic() - started < 5


@dataclass
class StubEngine:
    error: Exception
    disposed: list[bool] = field(default_factory=list)

    def connect(self):
        raise self.error

    def dispose(self) -> None:
        self.disposed.append(True)


def test_a_driver_error_of_any_type_is_unreachable_and_the_engine_is_disposed(monkeypatch):
    engine = StubEngine(RuntimeError("login failed for user adops on erp.internal"))
    monkeypatch.setattr(connection_probe, "source_engine", lambda kind, connection: engine)
    connection = ResolvedConnection("erp.internal", 1433, "erp", "adops", "secret", "mssql")

    assert DriverConnectionProbe(Path()).source(connection) is False
    assert engine.disposed == [True]


MONGO_SENTINEL = "S3NTINEL-probe"
MONGO = ResolvedMongo(f"mongodb://adops:{MONGO_SENTINEL}@mongo.example/shop", "shop")


def refuse_sql_engine(monkeypatch) -> None:
    def no_engine(kind, connection):
        raise AssertionError("a MongoDB Source must not build a SQL engine")

    monkeypatch.setattr(connection_probe, "source_engine", no_engine)


def test_a_mongodb_source_that_answers_a_ping_is_reachable(monkeypatch):
    refuse_sql_engine(monkeypatch)
    mongo = FakeMongo()

    assert DriverConnectionProbe(Path(), mongo_client_factory=mongo.factory).source(MONGO) is True
    assert mongo.connection_strings == [MONGO.connection_string]
    assert mongo.closed == 1


def test_a_mongodb_source_whose_ping_fails_is_unreachable_and_the_client_closed(monkeypatch):
    refuse_sql_engine(monkeypatch)
    mongo = FakeMongo()
    mongo.ping_error = ServerSelectionTimeoutError(f"mongo.example:27017 {MONGO_SENTINEL}")

    assert DriverConnectionProbe(Path(), mongo_client_factory=mongo.factory).source(MONGO) is False
    assert mongo.closed == 1


def test_test_connection_reports_an_unreachable_mongodb_source_without_its_string(tmp_path):
    mongo = FakeMongo()
    mongo.ping_error = ServerSelectionTimeoutError(f"{MONGO.connection_string} timed out")
    environment = Environment.model_validate(
        {
            "warehouse": {"type": "duckdb", "path": "warehouse.duckdb"},
            "sources": {
                "events": {
                    "type": "mongodb",
                    "connection_string_env": "EVENTS_MONGO",
                    "database": "shop",
                }
            },
        }
    )
    probe = DriverConnectionProbe(tmp_path, mongo_client_factory=mongo.factory)

    results = check_connections(
        environment, ["events"], {"EVENTS_MONGO": MONGO.connection_string}, probe
    )

    assert [(r.name, r.ok, r.message) for r in results] == [
        ("warehouse", True, None),
        ("events", False, "Source events is unreachable"),
    ]
    assert MONGO_SENTINEL not in repr(results)


def test_an_unknown_source_kind_is_refused_before_dialing():
    connection = ResolvedConnection("127.0.0.1", closed_port(), "db", "adops", "secret", "oracle")

    with pytest.raises(UnknownConnectionKindError, match="unknown Source kind 'oracle'"):
        DriverConnectionProbe(Path()).source(connection)


def test_an_existing_duckdb_file_is_reachable(tmp_path):
    duckdb.connect(str(tmp_path / "warehouse.duckdb")).close()

    assert DriverConnectionProbe(tmp_path).duckdb("warehouse.duckdb") is True
    assert not (tmp_path / "warehouse.duckdb.lock").exists()


def test_an_absent_duckdb_file_in_a_writable_folder_is_reachable_and_not_created(tmp_path):
    assert DriverConnectionProbe(tmp_path).duckdb("warehouse.duckdb") is True
    assert no_side_files(tmp_path / "warehouse.duckdb")


def test_a_missing_folder_is_unreachable_and_not_created(tmp_path):
    assert DriverConnectionProbe(tmp_path).duckdb("data/warehouse.duckdb") is False
    assert not (tmp_path / "data").exists()


def test_an_absent_file_in_a_read_only_folder_is_unreachable(tmp_path):
    folder = tmp_path / "data"
    folder.mkdir()
    folder.chmod(0o500)
    try:
        assert DriverConnectionProbe(tmp_path).duckdb("data/warehouse.duckdb") is False
    finally:
        folder.chmod(0o700)
    assert no_side_files(folder / "warehouse.duckdb")


def test_a_file_held_by_a_running_writer_is_busy(tmp_path, duckdb_held_by_another_process):
    path = tmp_path / "warehouse.duckdb"
    with duckdb_held_by_another_process(path), pytest.raises(WarehouseBusy) as raised:
        DriverConnectionProbe(tmp_path).duckdb("warehouse.duckdb")

    assert isinstance(raised.value, WarehouseUnreachable)
    assert raised.value.__context__ is None
    assert "Could not set lock on file" not in str(raised.value)
    assert not Path(f"{path}.lock").exists()


def test_a_file_that_is_not_a_duckdb_database_is_unreachable(tmp_path):
    (tmp_path / "warehouse.duckdb").write_text("not a database")

    assert DriverConnectionProbe(tmp_path).duckdb("warehouse.duckdb") is False


def community_source() -> ResolvedCommunitySource:
    return ResolvedCommunitySource(
        connector="source-faker", manifest=None, version="7.2.4", config={"count": 10}
    )


def mark_installed(project: Path) -> None:
    folder = ConnectorInstall(project, community_source()).folder
    folder.mkdir(parents=True)
    (folder / INSTALLED_MARKER).touch()


class ConnectorRunner:
    def __init__(self, status: str | None = None, error: Exception | None = None):
        self.calls = []
        self.status = status
        self.error = error

    def __call__(self, call):
        self.calls.append(call)
        return self._run()

    def _run(self):
        if self.error is not None:
            raise self.error
        yield json.dumps({"type": "CONNECTION_STATUS", "connectionStatus": {"status": self.status}})


def test_a_community_source_without_an_install_is_reported_and_never_installed(tmp_path):
    runner = ConnectorRunner(status="SUCCEEDED")
    probe = DriverConnectionProbe(tmp_path, connector_runner=runner)

    with pytest.raises(ConnectorNotInstalledError):
        probe.source(community_source())

    assert runner.calls == []
    assert not (tmp_path / ".adops" / "connectors").exists()


@pytest.mark.parametrize(
    ("runner", "reachable"),
    [
        (ConnectorRunner(status="SUCCEEDED"), True),
        (ConnectorRunner(status="FAILED"), False),
        (ConnectorRunner(error=ProgramTimedOut()), False),
    ],
)
def test_a_community_source_is_reachable_only_when_its_check_succeeds(tmp_path, runner, reachable):
    mark_installed(tmp_path)

    assert (
        DriverConnectionProbe(tmp_path, connector_runner=runner).source(community_source())
        is reachable
    )
    (call,) = runner.calls
    assert call.argv[2] == "check"
    assert call.limit_seconds == 10
