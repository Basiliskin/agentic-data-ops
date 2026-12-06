import logging
from dataclasses import replace

import pytest

from adops.application.connection_check import ConnectionKind, check_connections
from adops.application.run_pipeline import SourceUnreachableError
from adops.infrastructure.connection_probe import DriverConnectionProbe

SENTINEL_PASSWORD = "s3cr3t-connector-sentinel"
DRIVER_TEXTS = (
    "127.0.0.1:1",
    "pymysql",
    "pymssql",
    "pymongo",
    "mongodb://",
    "OperationalError",
    "ServerSelectionTimeoutError",
    "Traceback",
)


def sync_orders(dialect) -> dict:
    return {"name": "sync_orders", "source": "shop", "tables": [dialect.ORDERS]}


def assert_no_secret(*texts: str) -> None:
    for text in texts:
        assert SENTINEL_PASSWORD not in text
        for driver_text in DRIVER_TEXTS:
            assert driver_text not in text


def adops_log_text(caplog: pytest.LogCaptureFixture) -> str:
    """pymongo logs its own server heartbeats at DEBUG with host and port, never credentials."""
    return "\n".join(
        record.getMessage() for record in caplog.records if not record.name.startswith("pymongo")
    )


def source_result(results):
    [found] = [result for result in results if result.kind is ConnectionKind.SOURCE]
    return found


def test_an_unreachable_source_fails_with_a_message_that_holds_no_secret(
    source, project, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.DEBUG)

    broken = source.dialect.unreachable(source.connection, SENTINEL_PASSWORD)
    with pytest.raises(SourceUnreachableError) as raised:
        project.planned(sync_orders(source.dialect), broken)(project.sync())

    error = raised.value
    assert str(error) == "Pipeline shop, Step sync_orders, table orders: Source is unreachable"
    assert error.__cause__ is None
    assert error.__context__ is None
    assert SENTINEL_PASSWORD not in caplog.text
    assert_no_secret(str(error), repr(error), adops_log_text(caplog))


def test_test_connection_names_an_unreachable_source_without_its_password(source, project):
    broken = replace(
        project, source=source.dialect.unreachable(source.connection, SENTINEL_PASSWORD)
    )

    results = check_connections(
        broken.environment, ["shop"], broken.env, DriverConnectionProbe(project.directory)
    )

    found = source_result(results)
    assert (found.name, found.ok, found.message) == ("shop", False, "Source shop is unreachable")
    assert_no_secret(repr(results))


def test_test_connection_reports_a_running_source_reachable(project):
    results = check_connections(
        project.environment, ["shop"], project.env, DriverConnectionProbe(project.directory)
    )

    assert [(result.kind, result.ok) for result in results] == [
        (ConnectionKind.WAREHOUSE, True),
        (ConnectionKind.SOURCE, True),
    ]
