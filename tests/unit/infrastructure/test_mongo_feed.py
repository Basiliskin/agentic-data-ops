from datetime import UTC, datetime
from decimal import Decimal

import pytest
from bson import Decimal128, ObjectId
from mongo_fakes import CAPPED, TIME_SERIES, VIEW, FakeMongo
from pymongo.errors import AutoReconnect

from adops.application.ports import CollectionKindRefused, ResolvedMongo, SourceUnreachable
from adops.domain.document_shape import CollectionKind, DocumentSettings
from adops.domain.pii import PiiTreatment
from adops.domain.pipeline import SyncStep
from adops.domain.redaction import BUILTIN_RULES, resolve
from adops.infrastructure.mongo_feed import MongoFeed, document_settings
from adops.infrastructure.mongo_source import CursorBound

SOURCE = ResolvedMongo("mongodb://adops:S3NTINEL@mongo.example/shop", "shop")
OID = ObjectId("65f0c0ffee0000000000abcd")
HEX = str(OID)


def orders_step(**settings: object) -> SyncStep:
    table = {"name": "orders", "mode": "full_refresh", "primary_key": "_id", **settings}
    return SyncStep.model_validate({"name": "orders", "source": "shop", "tables": [table]})


def fed(documents: list[dict], **settings: object):
    mongo = FakeMongo()
    mongo.add("orders", documents)
    feed = MongoFeed(mongo.factory)
    step = orders_step(**settings)
    facts = feed.preflight(step, step.tables[0], SOURCE)
    return facts, feed.take(step, step.tables[0])


def test_document_settings_come_from_the_table_settings():
    table = orders_step(
        columns={"price": "decimal", "orders__items.qty": "bigint"},
        rename={"customer.userName": "user"},
        max_depth=1,
        child_keys={"orders__items": ["_id", "sku"]},
    ).tables[0]

    assert document_settings(table) == DocumentSettings(
        table="orders",
        rename={"customer.userName": "user"},
        pins={"price": "numeric", "orders__items.qty": "bigint"},
        max_depth=1,
        child_keys={"orders__items": ("_id", "sku")},
    )
    assert document_settings(orders_step().tables[0]).max_depth == 2


def test_preflight_reports_the_main_table_and_keeps_the_documents_for_the_load():
    facts, table = fed([{"_id": OID, "price": Decimal128("1.5"), "items": [{"qty": 1}]}])

    assert facts.table_exists is True
    assert facts.columns == {"_id", "price"}
    assert facts.column_types == {"_id": "text", "price": "numeric"}
    assert facts.has_rows is True
    assert facts.document.kind is CollectionKind.NORMAL
    assert facts.document.child_tables == ("orders__items",)
    assert facts.documents_without_cursor is None
    assert table.documents_read == 1


def test_a_missing_collection_is_reported_without_reading():
    mongo = FakeMongo()
    feed = MongoFeed(mongo.factory)
    step = orders_step()

    facts = feed.preflight(step, step.tables[0], SOURCE)

    assert facts.table_exists is False
    assert facts.document.documents_read == 0
    with pytest.raises(KeyError):
        feed.take(step, step.tables[0])


@pytest.mark.parametrize(
    ("info", "reason"),
    [
        (CAPPED, "capped collections cannot be synced"),
    ],
)
def test_a_refused_collection_kind_is_refused_before_any_document_is_read(info, reason):
    mongo = FakeMongo()
    orders = mongo.add("orders", [{"_id": OID}], info)
    step = orders_step()

    with pytest.raises(CollectionKindRefused) as raised:
        MongoFeed(mongo.factory).preflight(step, step.tables[0], SOURCE)

    assert (raised.value.table, raised.value.reason) == ("orders", reason)
    assert orders.find_calls == 0
    assert mongo.closed == 1


@pytest.mark.parametrize(("info", "kind"), [(VIEW, "view"), (TIME_SERIES, "timeseries")])
def test_views_and_time_series_are_read_by_full_refresh(info, kind):
    mongo = FakeMongo()
    mongo.add("orders", [{"_id": OID}], info)
    step = orders_step()

    facts = MongoFeed(mongo.factory).preflight(step, step.tables[0], SOURCE)

    assert facts.document.kind == kind


def test_a_table_is_taken_once():
    _, table = fed([{"_id": OID}])
    feed = MongoFeed(FakeMongo().factory)

    with pytest.raises(KeyError):
        feed.take(orders_step(), orders_step().tables[0])
    assert table.documents_read == 1


def test_documents_are_named_by_an_objectid_only():
    facts, _ = fed(
        [{"_id": OID, "price": "x"}, {"_id": "ada@example.com", "price": "y"}],
        columns={"price": "decimal"},
    )

    labels = [misfit.label for misfit in facts.document.misfits]
    assert labels == [f"_id {HEX}"]
    assert facts.document.misfits[0].rows == 2


def test_a_non_objectid_id_is_named_by_its_position():
    facts, _ = fed([{"_id": "ada@example.com", "price": "x"}], columns={"price": "decimal"})

    assert facts.document.misfits[0].label == "document #1 in this run"


def test_a_document_id_that_is_an_object_is_named_by_its_position():
    facts, _ = fed([{"_id": {"a": 1}, "price": "x"}], columns={"price": "decimal"})

    assert facts.document.misfits[0].label == "document #1 in this run"


def rows(table, loaded_types=None):
    return list(table.resource(loaded_types or {}))


def test_rows_keep_nested_objects_and_give_list_items_our_child_keys():
    at = datetime(2026, 1, 2, tzinfo=UTC)
    _, table = fed(
        [
            {
                "_id": OID,
                "at": at,
                "customer": {"userName": "ada"},
                "items": [{"sku": "a", "options": [{"c": 1}]}, {"sku": "b"}],
                "tags": ["x", ["deep"]],
            }
        ]
    )

    assert rows(table) == [
        {
            "_id": HEX,
            "at": at,
            "customer": {"userName": "ada"},
            "items": [
                {
                    "_adops_parent_id": HEX,
                    "_adops_position_1": 0,
                    "sku": "a",
                    "options": [
                        {
                            "_adops_parent_id": HEX,
                            "_adops_position_1": 0,
                            "_adops_position_2": 0,
                            "c": 1,
                        }
                    ],
                },
                {"_adops_parent_id": HEX, "_adops_position_1": 1, "sku": "b"},
            ],
            "tags": [
                {"_adops_parent_id": HEX, "_adops_position_1": 0, "value": "x"},
                {"_adops_parent_id": HEX, "_adops_position_1": 1, "value": ["deep"]},
            ],
        }
    ]


def test_rows_follow_rename_pins_depth_and_named_child_keys():
    _, table = fed(
        [
            {
                "_id": OID,
                "customer": {"userName": "ada", "address": {"city": "Paris"}},
                "meta": {"k": 1},
                "items": [{"skuCode": "a", "opts": [{"c": 1}]}],
            }
        ],
        rename={"customer.userName": "user", "items.skuCode": "sku"},
        columns={"meta": "json"},
        max_depth=1,
        child_keys={"orders__items": ["_id", "sku"]},
    )

    assert rows(table) == [
        {
            "_id": HEX,
            "customer": {"user": "ada", "address": {"city": "Paris"}},
            "meta": {"k": 1},
            "items": [{"_adops_parent_id": HEX, "sku": "a", "opts": [{"c": 1}]}],
        }
    ]
    assert table.child_key_columns("orders__items") == ("_adops_parent_id", "sku")


def test_max_depth_zero_keeps_lists_and_objects_whole():
    _, table = fed([{"_id": OID, "customer": {"a": 1}, "items": [1]}], max_depth=0)

    assert rows(table) == [{"_id": HEX, "customer": {"a": 1}, "items": [1]}]


def test_every_measured_column_is_hinted_nullable_with_its_dlt_type():
    _, table = fed(
        [
            {
                "_id": OID,
                "price": Decimal128("1.5"),
                "qty": 2,
                "ratio": 0.5,
                "paid": True,
                "at": datetime(2026, 1, 1, tzinfo=UTC),
                "gone": None,
                "items": [{"tags": [["x"]]}],
            }
        ],
        max_depth=1,
    )

    resource = table.resource({})
    child = resource.nested_hints[("items",)]["columns"]

    assert {name: hint["data_type"] for name, hint in resource.columns.items()} == {
        "_id": "text",
        "price": "decimal",
        "qty": "bigint",
        "ratio": "double",
        "paid": "bool",
        "at": "timestamp",
    }
    assert all(hint["nullable"] for hint in resource.columns.values())
    assert {name: hint["data_type"] for name, hint in child.items()} == {
        "_adops_parent_id": "text",
        "_adops_position_1": "bigint",
        "tags": "json",
    }
    assert all(hint["name"] == name for name, hint in child.items())


def test_a_column_loaded_with_another_type_goes_into_its_variant_column():
    _, table = fed([{"_id": OID, "price": "N/A", "items": [{"qty": "two"}]}])

    resource = table.resource(
        {"orders": {"price": "decimal", "_id": "text"}, "orders__items": {"qty": "bigint"}}
    )

    assert list(resource) == [
        {
            "_id": HEX,
            "price__v_text": "N/A",
            "items": [{"_adops_parent_id": HEX, "_adops_position_1": 0, "qty__v_text": "two"}],
        }
    ]
    assert {name: hint["data_type"] for name, hint in resource.columns.items()} == {
        "_id": "text",
        "price": "decimal",
        "price__v_text": "text",
    }
    child = resource.nested_hints[("items",)]["columns"]
    assert {name: hint["data_type"] for name, hint in child.items()} == {
        "_adops_parent_id": "text",
        "_adops_position_1": "bigint",
        "qty": "bigint",
        "qty__v_text": "text",
    }
    assert all(hint["nullable"] for hint in (*resource.columns.values(), *child.values()))


def test_a_list_under_an_object_is_hinted_by_its_own_column_path():
    _, table = fed([{"_id": OID, "customer": {"orders": [{"n": 1}]}}])

    resource = table.resource({})

    assert set(resource.nested_hints) == {("customer__orders",)}
    assert table.child_key_columns("orders__customer__orders") == (
        "_adops_parent_id",
        "_adops_position_1",
    )


def test_decimal_values_are_loaded_as_decimals():
    _, table = fed([{"_id": OID, "price": Decimal128("12.50")}])

    assert rows(table)[0]["price"] == Decimal("12.50")


AT = datetime(2026, 3, 1, tzinfo=UTC)
CURSOR_HELD = {"_id", "updated_at"}
LACKS_THE_CURSOR = {"$or": [{"updated_at": {"$exists": False}}, {"updated_at": None}]}


def incremental(documents: list[dict], after: object = None, info: dict | None = None):
    mongo = FakeMongo()
    orders = mongo.add("orders", documents, **({} if info is None else {"info": info}))
    feed = MongoFeed(mongo.factory)
    step = orders_step(mode="incremental", cursor="updated_at")
    bound = None if after is None else CursorBound("updated_at", after)
    facts = feed.preflight(step, step.tables[0], SOURCE, bound)
    return facts, feed.take(step, step.tables[0]), orders


def test_a_quiet_incremental_batch_is_judged_on_the_whole_collection():
    documents = [{"_id": n, "updated_at": AT, "amount": n} for n in (1, 2, 3)]

    facts, table, _ = incremental(documents, after=datetime(2026, 4, 1, tzinfo=UTC))

    assert facts.table_exists is True
    assert facts.has_rows is True
    assert facts.documents_without_cursor == 0
    assert facts.columns == {"_id", "updated_at"}
    assert facts.column_types == {}
    assert facts.document.documents_read == 0
    assert table.documents_read == 0


def test_an_incremental_batch_loads_only_documents_at_or_past_the_saved_cursor():
    documents = [
        {"_id": 1, "updated_at": AT, "amount": 1},
        {"_id": 2, "updated_at": datetime(2026, 3, 2, tzinfo=UTC), "note": "late"},
    ]

    facts, table, orders = incremental(documents, after="2026-03-02T00:00:00+00:00")

    assert [document.values["_id"] for document in table.documents] == [2]
    assert facts.has_rows is True
    assert facts.columns == {"_id", "updated_at", "note"}
    assert facts.column_types == {"_id": "bigint", "updated_at": "timestamp", "note": "text"}
    assert facts.documents_without_cursor == 0
    assert [query for kind, query in orders.filters if kind == "count_documents"] == [
        LACKS_THE_CURSOR
    ]


@pytest.mark.parametrize(
    ("documents", "has_rows", "without_cursor", "columns"),
    [
        ([], False, 0, set()),
        ([{"_id": 1, "updated_at": AT}, {"_id": 2, "updated_at": AT}], True, 0, CURSOR_HELD),
        ([{"_id": 1, "updated_at": AT}, {"_id": 2}], True, 1, CURSOR_HELD),
        ([{"_id": 1, "updated_at": AT}, {"_id": 2, "updated_at": None}], True, 1, CURSOR_HELD),
        ([{"_id": 1}, {"_id": 2, "updated_at": None}], True, 2, set()),
    ],
)
def test_a_quiet_incremental_batch_counts_only_documents_that_lack_the_cursor(
    documents, has_rows, without_cursor, columns
):
    facts, table, orders = incremental(documents, after=datetime(2026, 4, 1, tzinfo=UTC))

    assert table.documents_read == 0
    assert facts.has_rows is has_rows
    assert facts.documents_without_cursor == without_cursor
    assert facts.columns == columns
    assert [query for kind, query in orders.filters if kind == "count_documents"] == [
        LACKS_THE_CURSOR
    ]


@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize(("documents", "has_rows"), [([], False), ([{"_id": 1}], True)])
def test_a_full_refresh_learns_whether_there_are_rows_from_the_documents_it_reads(
    documents, has_rows, batched
):
    mongo = FakeMongo()
    orders = mongo.add("orders", documents)
    step = orders_step()

    facts = MongoFeed(mongo.factory).preflight(
        step, step.tables[0], SOURCE, batched=batched, pii={}
    )

    assert facts.has_rows is has_rows
    assert orders.filters == [("find", None)]


def test_a_server_lost_while_looking_for_the_cursor_names_only_the_table():
    mongo = FakeMongo()
    orders = mongo.add("orders", [{"_id": 1, "updated_at": AT}])
    orders.find_one_error = AutoReconnect("db.example:27017 password=S3NTINEL")
    step = orders_step(mode="incremental", cursor="updated_at")

    with pytest.raises(SourceUnreachable) as raised:
        MongoFeed(mongo.factory).preflight(step, step.tables[0], SOURCE)

    assert raised.value.table == "orders"
    assert "S3NTINEL" not in str(raised.value) and "db.example" not in str(raised.value)


def test_documents_with_a_missing_or_null_cursor_are_counted_over_the_whole_collection():
    documents = [
        {"_id": 1, "updated_at": AT},
        {"_id": 2},
        {"_id": 3, "updated_at": None},
    ]

    facts, table, orders = incremental(documents, after=AT)

    assert facts.documents_without_cursor == 2
    assert facts.has_rows is True
    assert facts.columns == {"_id", "updated_at"}
    assert table.documents_read == 1
    assert ("count_documents", LACKS_THE_CURSOR) in orders.filters


def test_a_first_incremental_read_without_a_saved_cursor_reads_everything():
    documents = [{"_id": 1, "updated_at": AT}, {"_id": 2}]

    facts, table, orders = incremental(documents)

    assert table.documents_read == 2
    assert facts.has_rows is True
    assert facts.documents_without_cursor == 1
    assert ("find", None) in orders.filters


def test_a_collection_where_no_document_holds_the_cursor_reports_it_missing():
    facts, _, _ = incremental([{"_id": 1}, {"_id": 2, "updated_at": None}], after=AT)

    assert facts.documents_without_cursor == 2
    assert facts.has_rows is True
    assert facts.columns == frozenset()


def test_an_empty_incremental_collection_reports_no_rows_and_no_columns():
    facts, _, _ = incremental([], after=AT)

    assert (facts.table_exists, facts.has_rows, facts.documents_without_cursor) == (True, False, 0)
    assert facts.columns == frozenset()


@pytest.mark.parametrize(("info", "kind"), [(VIEW, "view"), (TIME_SERIES, "time-series")])
def test_views_and_time_series_are_still_refused_for_incremental(info, kind):
    with pytest.raises(CollectionKindRefused) as raised:
        incremental([{"_id": 1, "updated_at": AT}], after=AT, info=info)

    assert raised.value.reason == f"{kind} collections can only be synced by Full Refresh"


EMAIL = resolve(["email"], BUILTIN_RULES)


def test_a_redact_column_has_its_matches_replaced_in_the_main_and_child_rows():
    _, table = fed(
        [
            {
                "_id": OID,
                "note": "mail a@b.io now",
                "email": "c@d.io",
                "items": [{"note": "from e@f.io", "sku": "a"}, {"note": None}],
            }
        ]
    )

    loaded = list(
        table.resource(
            {}, {"note": EMAIL, "email": PiiTreatment.HASH, "orders__items.note": EMAIL}, "salt"
        )
    )

    [row] = loaded
    assert row["note"] == "mail <email> now"
    assert row["email"] != "c@d.io" and len(row["email"]) == 64
    assert [item["note"] for item in row["items"]] == ["from <email>", None]
    assert row["items"][0]["sku"] == "a"


def test_a_redact_column_that_is_not_text_loads_and_flattens_as_if_unmarked():
    documents = [
        {
            "_id": OID,
            "qty": 3,
            "customer": {"email": "a@b.io", "tags": ["x"]},
            "items": [{"sku": "a"}],
        }
    ]
    _, plain = fed(documents)
    _, marked = fed(documents)
    pii = {"qty": EMAIL, "customer": EMAIL, "items": EMAIL}

    plain_resource, marked_resource = plain.resource({}), marked.resource({}, pii, None)

    assert list(marked_resource) == list(plain_resource)
    assert marked_resource.columns == plain_resource.columns
    assert marked_resource.nested_hints == plain_resource.nested_hints


def test_a_redact_column_whose_type_changed_goes_into_its_variant_column_redacted():
    _, table = fed([{"_id": OID, "note": "mail a@b.io"}])

    resource = table.resource({"orders": {"note": "bigint"}}, {"note": EMAIL})

    assert list(resource) == [{"_id": HEX, "note__v_text": "mail <email>"}]
    assert resource.columns["note__v_text"]["data_type"] == "text"
