"""Full Refresh of real MongoDB 8 documents: flattening, Child tables, types, pins and kinds."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import pytest
from bson import Decimal128, ObjectId
from conftest import SOURCE, ConnectorProject, SourceDatabase
from dialects.mongodb import database

from adops.application.ports import RunResult, StepStatus

pytestmark = pytest.mark.parametrize("source_kind", ["mongodb"], indirect=True)

ORDER_ID = ObjectId("65a1b2c3d4e5f60718293a4b")


@pytest.fixture
def project(tmp_path: Path, source: SourceDatabase) -> ConnectorProject:
    return ConnectorProject(tmp_path, source.connection)


def insert(source: SourceDatabase, collection: str, *documents: dict[str, Any]) -> None:
    with database(source.connection) as found:
        found[collection].insert_many(list(documents))


def sync(project: ConnectorProject, table: str, **settings: Any) -> RunResult:
    spec = {"name": table, "mode": "full_refresh", "primary_key": "_id", **settings}
    return project.run({"name": f"sync_{table}", "source": SOURCE, "tables": [spec]})


def passed(result: RunResult) -> RunResult:
    [report] = result.steps
    assert report.status is StepStatus.PASSED, report.error
    return result


def failure(result: RunResult) -> str:
    [report] = result.steps
    assert report.status is StepStatus.FAILED
    assert report.rows_loaded == {}
    assert report.error is not None
    return report.error


def warehouse(project: ConnectorProject) -> duckdb.DuckDBPyConnection:
    return duckdb.connect(str(project.directory / project.warehouse.path), read_only=True)


def column_types(project: ConnectorProject, table: str) -> dict[str, str]:
    with warehouse(project) as connection:
        found = connection.execute(
            "SELECT column_name, data_type FROM information_schema.columns"
            " WHERE table_schema = ? AND table_name = ?",
            [f"raw_{SOURCE}", table],
        ).fetchall()
    return {name: data_type for name, data_type in found if not name.startswith("_dlt_")}


def rows(project: ConnectorProject, table: str, *columns: str) -> list[tuple[Any, ...]]:
    with warehouse(project) as connection:
        return connection.execute(
            f"SELECT {', '.join(columns)} FROM raw_{SOURCE}.{table} ORDER BY {', '.join(columns)}"
        ).fetchall()


def tables(project: ConnectorProject) -> set[str]:
    path = project.directory / project.warehouse.path
    if not path.exists():
        return set()
    with warehouse(project) as connection:
        found = connection.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = ?",
            [f"raw_{SOURCE}"],
        ).fetchall()
    return {name for (name,) in found if not name.startswith("_dlt_")}


def order(id_: int, *items: dict[str, Any]) -> dict[str, Any]:
    return {"_id": id_, "status": "open", "items": list(items)}


def test_nested_object_fields_become_double_underscore_columns(source, project):
    insert(source, "customers", {"_id": 1, "address": {"city": "Haifa", "geo": {"lat": 32.8}}})

    passed(sync(project, "customers"))

    assert column_types(project, "customers") == {
        "_id": "BIGINT",
        "address__city": "VARCHAR",
        "address__geo__lat": "DOUBLE",
    }
    assert rows(project, "customers", "address__city", "address__geo__lat") == [("Haifa", 32.8)]


def test_lists_become_child_tables_two_levels_deep_and_deeper_lists_stay_json(source, project):
    part = {"code": "p1", "tags": ["red", "large"]}
    insert(source, "orders", order(1, {"sku": "a", "parts": [part]}))

    passed(sync(project, "orders"))

    assert {"orders", "orders__items", "orders__items__parts"} <= tables(project)
    assert not any(name.startswith("orders__items__parts__") for name in tables(project))
    assert column_types(project, "orders__items__parts")["tags"] == "JSON"
    [(tags,)] = rows(project, "orders__items__parts", "tags")
    assert json.loads(tags) == ["red", "large"]


def test_child_rows_carry_the_parent_id_and_list_positions(source, project):
    insert(
        source,
        "orders",
        order(1, {"sku": "a", "parts": [{"code": "p1"}, {"code": "p2"}]}, {"sku": "b"}),
        order(2, {"sku": "c"}),
    )

    passed(sync(project, "orders"))

    assert rows(project, "orders__items", "_adops_parent_id", "_adops_position_1", "sku") == [
        (1, 0, "a"),
        (1, 1, "b"),
        (2, 0, "c"),
    ]
    assert rows(
        project,
        "orders__items__parts",
        "_adops_parent_id",
        "_adops_position_1",
        "_adops_position_2",
        "code",
    ) == [(1, 0, 0, "p1"), (1, 0, 1, "p2")]


def test_named_child_keys_replace_the_list_positions(source, project):
    insert(source, "orders", order(1, {"sku": "a"}, {"sku": "b"}))

    passed(sync(project, "orders", child_keys={"orders__items": ["sku"]}))

    assert set(column_types(project, "orders__items")) == {"_adops_parent_id", "sku"}
    assert rows(project, "orders__items", "_adops_parent_id", "sku") == [(1, "a"), (1, "b")]


def test_a_removed_list_item_is_gone_after_the_next_full_refresh(source, project):
    insert(source, "orders", order(1, {"sku": "a"}, {"sku": "b"}, {"sku": "c"}))
    passed(sync(project, "orders"))

    with database(source.connection) as found:
        found.orders.update_one({"_id": 1}, {"$pull": {"items": {"sku": "b"}}})
    second = passed(sync(project, "orders"))

    assert second.steps[0].rows_loaded["orders"] == 1
    assert rows(project, "orders__items", "sku") == [("a",), ("c",)]


def test_objectid_decimal128_and_dates_land_as_text_numeric_and_timestamp(source, project):
    placed = datetime(2026, 3, 1, 9, 30, tzinfo=UTC)
    insert(
        source,
        "orders",
        {"_id": ORDER_ID, "total": Decimal128("19.99"), "placed_at": placed},
    )

    passed(sync(project, "orders"))

    types = column_types(project, "orders")
    assert types["_id"] == "VARCHAR"
    assert types["total"].startswith("DECIMAL")
    assert types["placed_at"].startswith("TIMESTAMP")
    [(id_, total, placed_at)] = rows(project, "orders", "_id", "total", "placed_at")
    assert (id_, total) == (str(ORDER_ID), Decimal("19.99"))
    assert placed_at.astimezone(UTC) == placed


def test_a_decimal_pin_stores_numbers_as_numeric(source, project):
    insert(source, "orders", {"_id": 1, "total": 19.5}, {"_id": 2, "total": 7})

    passed(sync(project, "orders", columns={"total": "decimal"}))

    assert column_types(project, "orders")["total"].startswith("DECIMAL")
    assert rows(project, "orders", "total") == [(Decimal("7"),), (Decimal("19.5"),)]


def test_a_value_that_misfits_its_pin_halts_before_anything_is_written(source, project):
    insert(source, "orders", {"_id": ORDER_ID, "total": "unknown"})

    error = failure(sync(project, "orders", columns={"total": "numeric"}))

    assert error == (
        f"Step sync_orders: orders.total is pinned numeric but _id {ORDER_ID} has a string there"
    )
    assert "orders" not in tables(project)


def test_two_fields_on_one_column_halt_until_rename_separates_them(source, project):
    insert(source, "customers", {"_id": 1, "userName": "ann", "user_name": "ann-2"})

    error = failure(sync(project, "customers"))
    renamed = passed(sync(project, "customers", rename={"userName": "login"}))

    assert error == (
        "Step sync_customers: customers: fields userName and user_name all become column"
        " user_name; give them different names with rename:"
    )
    assert renamed.steps[0].rows_loaded == {"customers": 1}
    assert rows(project, "customers", "login", "user_name") == [("ann", "ann-2")]


def test_a_view_loads_by_full_refresh(source, project):
    insert(source, "orders", {"_id": 1, "status": "open"}, {"_id": 2, "status": "closed"})
    with database(source.connection) as found:
        found.command(
            "create", "open_orders", viewOn="orders", pipeline=[{"$match": {"status": "open"}}]
        )

    result = passed(sync(project, "open_orders"))

    assert result.steps[0].rows_loaded == {"open_orders": 1}
    assert rows(project, "open_orders", "_id", "status") == [(1, "open")]


def test_a_time_series_collection_loads_by_full_refresh(source, project):
    with database(source.connection) as found:
        found.create_collection("readings", timeseries={"timeField": "at", "metaField": "probe"})
        found.readings.insert_many(
            [
                {"at": datetime(2026, 1, 1, hour, tzinfo=UTC), "probe": "p1", "celsius": hour}
                for hour in (1, 2)
            ]
        )

    result = passed(sync(project, "readings"))

    assert result.steps[0].rows_loaded == {"readings": 2}
    assert rows(project, "readings", "probe", "celsius") == [("p1", 1), ("p1", 2)]


def test_a_capped_collection_is_refused_before_any_document_is_read(source, project):
    with database(source.connection) as found:
        found.create_collection("audit_log", capped=True, size=4096)
        found.audit_log.insert_one({"_id": 1, "event": "login"})

    error = failure(sync(project, "audit_log"))

    assert error == (
        "Pipeline shop, Step sync_audit_log, table audit_log: capped collections cannot be synced"
    )
    assert "audit_log" not in tables(project)


def test_a_retyped_child_column_halts_naming_the_child_table(source, project):
    insert(source, "orders", order(1, {"sku": "a", "qty": 2}))
    passed(sync(project, "orders"))

    with database(source.connection) as found:
        found.orders.update_one({"_id": 1}, {"$set": {"items.0.qty": "two"}})
    error = failure(sync(project, "orders"))

    assert error == (
        "Step sync_orders: Breaking Change in orders__items: qty retyped (bigint -> text)"
    )
    assert rows(project, "orders__items", "qty") == [(2,)]
