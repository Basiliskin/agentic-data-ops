import logging
from dataclasses import replace

import pytest

from adops.application.connection_check import ConnectionKind, check_connections
from adops.application.run_pipeline import SourceUnreachableError
from adops.infrastructure.connection_probe import DriverConnectionProbe

SENTINEL_PASSWORD = "s3cr3t-connector-sentinel"
ORDERS = {"name": "orders", "mode": "incremental", "primary_key": "id", "cursor": "updated_at"}
SYNC_ORDERS = {"name": "sync_orders", "source": "shop", "tables": [ORDERS]}


def assert_no_secret(*texts: str) -> None:
    for text in texts:
        assert SENTINEL_PASSWORD not in text
        for driver_text in ("127.0.0.1:1", "pymysql", "pymssql", "OperationalError", "Traceback"):
            assert driver_text not in text


def unreachable(connection):
    return replace(connection, host="127.0.0.1", port=1, password=SENTINEL_PASSWORD)


def source_result(results):
    [found] = [result for result in results if result.kind is ConnectionKind.SOURCE]
    return found


def test_an_unreachable_source_fails_with_a_message_that_holds_no_secret(
    source, project, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.DEBUG)

    with pytest.raises(SourceUnreachableError) as raised:
        project.planned(SYNC_ORDERS, unreachable(source.connection))(project.sync())

    error = raised.value
    assert str(error) == "Pipeline shop, Step sync_orders, table orders: Source is unreachable"
    assert error.__cause__ is None
    assert error.__context__ is None
    assert_no_secret(str(error), repr(error), caplog.text)


def test_test_connection_names_an_unreachable_source_without_its_password(source, project):
    environment = project.environment
    shop = environment.sources["shop"]
    broken = environment.model_copy(
        update={"sources": {"shop": shop.model_copy(update={"host": "127.0.0.1", "port": 1})}}
    )

    results = check_connections(
        broken,
        ["shop"],
        {"SHOP_PASSWORD": SENTINEL_PASSWORD},
        DriverConnectionProbe(project.directory),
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
