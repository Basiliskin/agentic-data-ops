"""Real MongoDB 8 documents: flattening, Child tables, types, pins, kinds, Incremental, backfill,
pii."""

import hashlib
import hmac
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import pytest
from bson import Decimal128, ObjectId
from conftest import PII_SALT, SOURCE, ConnectorProject, SourceDatabase
from dialects.mongodb import (
    database,
    insert_objectid_orders,
    set_items,
    unset_cursor,
    update_document,
)

from adops.application.ports import RunResult, StepStatus
from adops.domain.checks import CheckStatus
from adops.infrastructure.dlt_sync import CursorRewind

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


def incremental(project: ConnectorProject, cursor: str = "updated_at", **run: Any) -> RunResult:
    spec = {"name": "orders", "mode": "incremental", "primary_key": "_id", "cursor": cursor}
    return project.run({"name": "sync_orders", "source": SOURCE, "tables": [spec]}, **run)


def at(day: int) -> datetime:
    return datetime(2026, 1, day, 10, tzinfo=UTC)


def distinct_ids(project: ConnectorProject) -> int:
    [(count,)] = rows(project, "orders", "count(DISTINCT _id)")
    return count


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


def test_an_incremental_run_loads_documents_at_or_after_the_saved_cursor(source, project):
    insert(source, "orders", *({"_id": id_, "updated_at": at(id_)} for id_ in (1, 2, 3)))
    first = passed(incremental(project))

    insert(source, "orders", {"_id": 4, "updated_at": at(4)}, {"_id": 5, "updated_at": at(5)})
    second = passed(incremental(project))

    assert first.steps[0].rows_loaded == {"orders": 3}
    assert second.steps[0].rows_loaded == {"orders": 2 + 1}
    assert project.warehouse_count("orders") == 5
    assert distinct_ids(project) == 5


def test_an_updated_document_with_a_shorter_list_replaces_its_child_rows(source, project):
    insert(
        source,
        "orders",
        {"_id": 1, "updated_at": at(1), "items": [{"sku": "a"}, {"sku": "b"}, {"sku": "c"}]},
        {"_id": 2, "updated_at": at(2), "items": [{"sku": "d"}]},
    )
    passed(incremental(project))

    set_items(source.connection, 1, [{"sku": "a"}])
    update_document(source.connection, 1, {"updated_at": at(5)})
    second = passed(incremental(project))

    assert second.steps[0].rows_loaded == {"orders": 2}
    [(dlt_id,)] = rows(project, "orders WHERE _id = 1", "_dlt_id")
    assert rows(project, f"orders__items WHERE _dlt_root_id = '{dlt_id}'", "sku") == [("a",)]
    assert rows(project, "orders__items", "sku") == [("a",), ("d",)]
    assert project.warehouse_count("orders") == distinct_ids(project) == 2


def test_documents_without_the_cursor_stop_the_sync_before_anything_is_written(source, project):
    insert(source, "orders", *({"_id": id_, "updated_at": at(id_)} for id_ in (1, 2, 3)))
    passed(incremental(project))

    unset_cursor(source.connection, [1])
    update_document(source.connection, 2, {"updated_at": None})
    insert(source, "orders", {"_id": 4, "updated_at": at(9)})
    [report] = incremental(project).steps

    assert report.status is StepStatus.CHECK_FAILED
    assert report.rows_loaded == {}
    [stop] = [check for check in report.checks if check.status is CheckStatus.FAIL]
    assert (stop.check, stop.message) == (
        "cursor_field_present",
        "orders: cursor_field_present failed — 2 documents have no updated_at",
    )
    assert project.warehouse_count("orders") == 3


def test_a_backfill_from_a_date_reloads_datetime_cursor_documents_from_there(source, project):
    insert(
        source,
        "orders",
        *({"_id": id_, "updated_at": at(id_), "amount": 1} for id_ in (1, 2, 3)),
    )
    passed(incremental(project))

    with database(source.connection) as found:
        found.orders.update_many({}, {"$set": {"amount": 2}})
    rewind = CursorRewind("orders", datetime(2026, 1, 2, tzinfo=UTC))
    result = passed(incremental(project, rewind=rewind))

    assert result.steps[0].rows_loaded == {"orders": 2}
    assert rows(project, "orders", "_id", "amount") == [(1, 1), (2, 2), (3, 2)]
    assert project.warehouse_count("orders") == distinct_ids(project) == 3


def test_a_backfill_from_a_date_rereads_objectid_keys_minted_from_there(source, project):
    ids = insert_objectid_orders(source.connection, *(at(day) for day in (1, 2, 3, 4)))
    passed(incremental(project, cursor="_id"))

    with database(source.connection) as found:
        found.orders.update_many({}, {"$set": {"amount": 2}})
    rewind = CursorRewind("orders", datetime(2026, 1, 3, tzinfo=UTC))
    result = passed(incremental(project, cursor="_id", rewind=rewind))

    assert result.steps[0].rows_loaded == {"orders": 2}
    assert sorted(rows(project, "orders", "_id", "amount")) == sorted(
        (str(id_), 1 if index < 2 else 2) for index, id_ in enumerate(ids)
    )
    assert project.warehouse_count("orders") == distinct_ids(project) == 4


PII_RELOADED = "orders: reloaded from the Source because a pii change was accepted"


def digest(value: Any) -> str:
    return hmac.new(PII_SALT.encode(), str(value).encode(), hashlib.sha256).hexdigest()


def sync_orders(mode: str = "full_refresh", **pii: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {"name": "orders", "mode": mode, "primary_key": "_id", "pii": pii}
    if mode == "incremental":
        spec["cursor"] = "updated_at"
    return {"name": "sync_orders", "source": SOURCE, "tables": [spec]}


def passed_report(result: RunResult) -> Any:
    [report] = passed(result).steps
    return report


def test_pii_hashes_a_child_table_column_and_drops_a_top_level_field(source, project_on_disk):
    insert(
        source,
        "orders",
        {"_id": 1, "email": "ann@example.com", "items": [{"sku": "a", "x": "s1"}, {"x": "s2"}]},
        {"_id": 2, "email": "bob@example.com", "items": [{"sku": "c", "x": None}]},
    )
    step = sync_orders(email="drop", **{"orders__items.x": "hash"})

    passed(project_on_disk.run(step, environment="stage"))

    assert "email" not in project_on_disk.columns("stage", "orders")
    assert project_on_disk.columns("stage", "orders__items")["x"] == "VARCHAR"
    found = project_on_disk.rows("stage", "orders__items", "_adops_parent_id", "sku", "x")
    assert sorted(found, key=lambda row: (row[0], str(row[1]))) == [
        (1, None, digest("s2")),
        (1, "a", digest("s1")),
        (2, "c", None),
    ]


def test_a_hash_added_to_a_loaded_string_field_reloads_the_collection(source, project_on_disk):
    insert(
        source,
        "orders",
        *({"_id": id_, "updated_at": at(id_), "note": f"note {id_}"} for id_ in (1, 2, 3)),
    )
    passed(project_on_disk.run(sync_orders("incremental"), environment="stage"))
    hashed = sync_orders("incremental", note="hash")

    report = passed_report(project_on_disk.run(hashed, environment="stage"))
    again = passed_report(project_on_disk.run(hashed, environment="stage"))

    assert not project_on_disk.has_records()
    assert PII_RELOADED in report.notes
    assert report.rows_loaded == {"orders": 3}
    assert project_on_disk.rows("stage", "orders", "_id", "note") == [
        (id_, digest(f"note {id_}")) for id_ in (1, 2, 3)
    ]
    assert not any(PII_RELOADED in note for note in again.notes)


def test_redact_rewrites_a_top_level_field_and_a_child_table_column(source, project_on_disk):
    insert(
        source,
        "orders",
        {
            "_id": 1,
            "note": "ann@example.com",
            "items": [
                {"sku": "a", "note": "card 4111 1111 1111 1111"},
                {"sku": "b", "note": "typo 4111 1111 1111 1112"},
            ],
        },
        {"_id": 2, "note": "reach bob@example.com", "items": [{"sku": "c", "note": "cy@ex.org"}]},
    )
    step = sync_orders(
        note={"redact": ["email"]}, **{"orders__items.note": {"redact": ["email", "card"]}}
    )

    passed(project_on_disk.run(step, environment="stage"))

    top = project_on_disk.rows("stage", "orders", "_id", "note")
    child = project_on_disk.rows("stage", "orders__items", "sku", "note")
    assert top == [(1, "<email>"), (2, "reach <email>")]
    assert child == [("a", "card <card>"), ("b", "typo 4111 1111 1111 1112"), ("c", "<email>")]
    raw = ("ann@example.com", "bob@example.com", "cy@ex.org", "4111 1111 1111 1111")
    loaded = [value for _, value in [*top, *child]]
    assert not [text for text in raw if any(text in value for value in loaded)]


def test_editing_a_used_rule_reloads_the_collection_with_the_new_redaction(source, project_on_disk):
    insert(
        source,
        "orders",
        *({"_id": id_, "updated_at": at(id_), "note": f"ref-{id_}x"} for id_ in (1, 2, 3)),
    )
    step = sync_orders("incremental", note={"redact": ["ref"]})
    digits = {"ref": {"pattern": r"\d", "replace": {"style": "fixed", "text": "#"}}}
    whole = {"ref": {"pattern": r"ref-\d+", "replace": {"style": "fixed", "text": "REF"}}}

    passed(project_on_disk.run(step, environment="stage", pii_rules=digits))
    first = project_on_disk.rows("stage", "orders", "_id", "note")
    report = passed_report(project_on_disk.run(step, environment="stage", pii_rules=whole))

    assert first == [(id_, "ref-#x") for id_ in (1, 2, 3)]
    assert not project_on_disk.has_records()
    assert PII_RELOADED in report.notes
    assert report.rows_loaded == {"orders": 3}
    assert project_on_disk.rows("stage", "orders", "_id", "note") == [
        (id_, "REFx") for id_ in (1, 2, 3)
    ]


def test_a_runaway_rule_fails_the_sync_naming_the_rule_and_not_the_value(source, project_on_disk):
    secret = "a" * 60 + "!"
    insert(source, "orders", {"_id": 1, "items": [{"note": secret}]})
    step = sync_orders(**{"orders__items.note": {"redact": ["runaway"]}})

    result = project_on_disk.run(
        step, environment="stage", pii_rules={"runaway": {"pattern": "(a|aa)+$"}}
    )

    [report] = result.steps
    assert report.status is StepStatus.FAILED
    assert "Redaction Rule runaway ran past its time limit on one value" in str(report.error)
    assert secret not in str(report.error)
    assert project_on_disk.columns("stage", "orders") == {}


SAMPLED_NOTE = (
    "Sampled values in columns with no pii: setting match personal data rules "
    "(counts only): orders.memo email 1 of 2; orders__items.remark email 2 of 3"
)


def test_unmarked_fields_holding_emails_get_a_counts_only_note(source, project_on_disk):
    seeded = ("ann@example.com", "bob@example.com", "cy@ex.org")
    insert(
        source,
        "orders",
        {
            "_id": 1,
            "memo": f"reach {seeded[0]}",
            "items": [{"sku": "a", "remark": seeded[1]}, {"sku": "b", "remark": "none"}],
        },
        {"_id": 2, "memo": "nothing", "items": [{"sku": "c", "remark": seeded[2]}]},
    )

    report = passed_report(project_on_disk.run(sync_orders(), environment="stage"))

    assert SAMPLED_NOTE in report.notes
    assert not [text for text in seeded if any(text in note for note in report.notes)]
