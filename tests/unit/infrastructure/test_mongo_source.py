import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal

import pendulum
import pytest
from bson import SON, Binary, Decimal128, Int64, ObjectId, Regex
from mongo_fakes import CAPPED, NORMAL, TIME_SERIES, VIEW, FakeMongo, matches
from pymongo.errors import (
    AutoReconnect,
    ConnectionFailure,
    OperationFailure,
    ServerSelectionTimeoutError,
)

from adops.application.ports import ResolvedMongo, SourceUnreachable
from adops.domain.document_shape import CollectionKind
from adops.infrastructure.mongo_source import (
    CursorBound,
    answers_ping,
    mongo_client,
    open_collection,
    read_document,
)

SENTINEL = "S3NTINEL-mongo-source"
SOURCE = ResolvedMongo(f"mongodb://adops:{SENTINEL}@mongo.example/shop", "shop")
OID = ObjectId("65f0c0ffee0000000000abcd")
HEX_TEXT = "65f0c0ffee0000000000abcd"
UNREACHABLE = [
    ServerSelectionTimeoutError(f"mongo.example:27017 {SENTINEL}"),
    ConnectionFailure(f"connection to mongo.example {SENTINEL} refused"),
    AutoReconnect(f"mongo.example {SENTINEL} reset"),
]


def test_the_real_client_waits_ten_seconds_for_a_server_and_returns_aware_dates():
    client = mongo_client("mongodb://127.0.0.1:1/")
    try:
        assert client.options.server_selection_timeout == 10
        assert client.codec_options.tz_aware is True
    finally:
        client.close()


def test_a_ping_that_answers_is_reachable_and_closes_the_client():
    mongo = FakeMongo()

    assert answers_ping(SOURCE, mongo.factory) is True
    assert mongo.connection_strings == [SOURCE.connection_string]
    assert mongo.closed == 1


@pytest.mark.parametrize("error", [*UNREACHABLE, OperationFailure(f"auth failed {SENTINEL}")])
def test_a_ping_that_raises_is_unreachable_and_still_closes_the_client(error):
    mongo = FakeMongo()
    mongo.ping_error = error

    assert answers_ping(SOURCE, mongo.factory) is False
    assert mongo.closed == 1


def test_a_client_that_cannot_be_built_is_unreachable():
    mongo = FakeMongo()
    mongo.factory_error = ValueError(f"bad uri {SOURCE.connection_string}")

    assert answers_ping(SOURCE, mongo.factory) is False
    assert mongo.closed == 0


@pytest.mark.parametrize(
    ("info", "kind"),
    [
        (NORMAL, CollectionKind.NORMAL),
        (CAPPED, CollectionKind.CAPPED),
        (VIEW, CollectionKind.VIEW),
        (TIME_SERIES, CollectionKind.TIME_SERIES),
        ({"type": "collection"}, CollectionKind.NORMAL),
    ],
)
def test_the_collection_kind_comes_from_list_collections(info, kind):
    mongo = FakeMongo()
    orders = mongo.add("orders", [{"_id": OID}], info)

    with open_collection(SOURCE, "orders", mongo.factory) as collection:
        assert collection.kind() is kind

    assert orders.find_calls == 0
    assert mongo.closed == 1


def test_a_missing_collection_has_no_kind():
    mongo = FakeMongo()

    with open_collection(SOURCE, "orders", mongo.factory) as collection:
        assert collection.kind() is None


@pytest.mark.parametrize("error", UNREACHABLE)
def test_an_unreachable_server_while_asking_the_kind_names_only_the_table(error):
    mongo = FakeMongo()
    mongo.database.list_error = error

    with pytest.raises(SourceUnreachable) as raised:
        with open_collection(SOURCE, "orders", mongo.factory) as collection:
            collection.kind()

    assert raised.value.table == "orders"
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__ is True
    assert SENTINEL not in str(raised.value)
    assert mongo.closed == 1


@pytest.mark.parametrize("error", UNREACHABLE)
def test_an_unreachable_server_while_reading_documents_names_only_the_table(error):
    mongo = FakeMongo()
    mongo.add("orders", [{"_id": OID}]).find_error = error

    with pytest.raises(SourceUnreachable) as raised:
        with open_collection(SOURCE, "orders", mongo.factory) as collection:
            list(collection.documents())

    assert raised.value.table == "orders"
    assert SENTINEL not in str(raised.value)


def test_any_other_driver_error_is_left_for_the_sync_to_hide():
    mongo = FakeMongo()
    mongo.add("orders", []).find_error = OperationFailure(f"not authorized {SENTINEL}")

    with pytest.raises(OperationFailure):
        with open_collection(SOURCE, "orders", mongo.factory) as collection:
            list(collection.documents())

    assert mongo.closed == 1


def test_documents_are_read_with_one_find():
    mongo = FakeMongo()
    orders = mongo.add("orders", [{"_id": OID, "n": 1}, {"_id": OID, "n": 2}])

    with open_collection(SOURCE, "orders", mongo.factory) as collection:
        documents = list(collection.documents())

    assert [document.values["n"] for document in documents] == [1, 2]
    assert orders.find_calls == 1


def test_bson_values_become_type_tags_and_plain_values():
    at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    key = uuid.UUID("12345678-1234-5678-1234-567812345678")

    document = read_document(
        {
            "_id": OID,
            "price": Decimal128("12.50"),
            "at": at,
            "small": 7,
            "big": 2**40,
            "long": Int64(3),
            "ratio": 0.5,
            "paid": True,
            "note": None,
            "name": "Ada",
            "blob": Binary(b"\x01\xff"),
            "raw": b"\x02",
            "key": key,
            "pattern": Regex("^a"),
            "customer": {"city": "Paris"},
            "items": [{"qty": 1}, "loose"],
        }
    )

    assert document.outline == {
        "_id": "objectid",
        "price": "decimal128",
        "at": "date",
        "small": "int32",
        "big": "int64",
        "long": "int64",
        "ratio": "double",
        "paid": "bool",
        "note": "null",
        "name": "string",
        "blob": "string",
        "raw": "string",
        "key": "string",
        "pattern": "string",
        "customer": {"city": "string"},
        "items": [{"qty": "int32"}, "string"],
    }
    assert document.values == {
        "_id": "65f0c0ffee0000000000abcd",
        "price": Decimal("12.50"),
        "at": at,
        "small": 7,
        "big": 2**40,
        "long": 3,
        "ratio": 0.5,
        "paid": True,
        "note": None,
        "name": "Ada",
        "blob": "01ff",
        "raw": "02",
        "key": str(key),
        "pattern": str(Regex("^a")),
        "customer": {"city": "Paris"},
        "items": [{"qty": 1}, "loose"],
    }
    assert type(document.values["long"]) is int


def test_the_int32_boundaries_stay_int32():
    document = read_document({"low": -(2**31), "high": 2**31 - 1, "over": 2**31})

    assert document.outline == {"low": "int32", "high": "int32", "over": "int64"}


AT = datetime(2026, 3, 1, 12, 30, tzinfo=UTC)
DATED = [
    {"_id": 1, "updated_at": AT - timedelta(days=1)},
    {"_id": 2, "updated_at": AT},
    {"_id": 3, "updated_at": AT + timedelta(days=1)},
]


def filtered(documents, bound):
    mongo = FakeMongo()
    orders = mongo.add("orders", documents)
    with open_collection(SOURCE, "orders", mongo.factory) as collection:
        read = list(collection.documents(bound))
    return [document.values["_id"] for document in read], orders.filters


def test_documents_without_a_bound_are_read_with_an_unfiltered_find():
    ids, filters = filtered(DATED, None)

    assert ids == [1, 2, 3]
    assert filters == [("find", None)]


def test_a_bound_reads_the_saved_cursor_and_everything_after_it():
    ids, filters = filtered(DATED, CursorBound("updated_at", AT))

    assert ids == [2, 3]
    assert filters == [
        ("find_one", {"updated_at": {"$exists": True, "$ne": None}}),
        ("find", {"updated_at": {"$gte": AT}}),
    ]


@pytest.mark.parametrize(
    "saved",
    [
        "2026-03-01T12:30:00+00:00",
        "2026-03-01T14:30:00+02:00",
        "2026-03-01T12:30:00",
        datetime(2026, 3, 1, 12, 30),
        datetime(2026, 3, 1, 7, 30, tzinfo=timezone(timedelta(hours=-5))),
        pendulum.datetime(2026, 3, 1, 12, 30, tz="UTC"),
    ],
)
def test_a_saved_date_cursor_becomes_an_aware_utc_datetime(saved):
    ids, filters = filtered(DATED, CursorBound("updated_at", saved))

    restored = filters[-1][1]["updated_at"]["$gte"]
    assert restored == AT
    assert type(restored) is datetime
    assert restored.tzinfo is UTC
    assert ids == [2, 3]


def test_a_saved_day_on_a_date_field_starts_at_midnight_utc():
    _, filters = filtered(DATED, CursorBound("updated_at", date(2026, 3, 1)))

    assert filters[-1] == ("find", {"updated_at": {"$gte": datetime(2026, 3, 1, tzinfo=UTC)}})


@pytest.mark.parametrize("saved", ["not a date", 17])
def test_a_saved_value_that_is_no_date_is_passed_through_on_a_date_field(saved):
    _, filters = filtered(DATED, CursorBound("updated_at", saved))

    assert filters[-1] == ("find", {"updated_at": {"$gte": saved}})


def test_saved_hex_text_becomes_an_object_id_when_the_field_holds_object_ids():
    later = ObjectId("65f0c0ffee0000000000abce")
    documents = [{"_id": OID}, {"_id": later}]

    ids, filters = filtered(documents, CursorBound("_id", str(later)))

    restored = filters[-1][1]["_id"]["$gte"]
    assert isinstance(restored, ObjectId)
    assert restored == later
    assert ids == [str(later)]


@pytest.mark.parametrize("saved", ["65f0", 42])
def test_a_saved_value_that_is_no_object_id_is_passed_through_on_an_object_id_field(saved):
    _, filters = filtered([{"_id": OID}], CursorBound("_id", saved))

    assert filters[-1] == ("find", {"_id": {"$gte": saved}})


def test_hex_looking_text_stays_text_when_the_field_holds_text():
    documents = [{"_id": 1, "code": HEX_TEXT}, {"_id": 2, "code": "f" * 24}]

    ids, filters = filtered(documents, CursorBound("code", HEX_TEXT))

    restored = filters[-1][1]["code"]["$gte"]
    assert type(restored) is str
    assert ids == [1, 2]


def test_a_field_no_document_holds_leaves_the_saved_value_unconverted():
    documents = [{"_id": 1, "updated_at": None}, {"_id": 2}]

    ids, filters = filtered(documents, CursorBound("updated_at", "2026-03-01T12:30:00"))

    assert filters[-1] == ("find", {"updated_at": {"$gte": "2026-03-01T12:30:00"}})
    assert ids == []


def test_documents_are_counted_with_the_query_given():
    mongo = FakeMongo()
    orders = mongo.add("orders", [{"_id": 1, "n": None}, {"_id": 2}, {"_id": 3, "n": 4}])

    with open_collection(SOURCE, "orders", mongo.factory) as collection:
        assert collection.count_documents({}) == 3
        assert collection.count_documents({"n": None}) == 2
        assert collection.count_documents({"n": 4}) == 1

    assert orders.filters == [
        ("count_documents", {}),
        ("count_documents", {"n": None}),
        ("count_documents", {"n": 4}),
    ]


@pytest.mark.parametrize("error", UNREACHABLE)
def test_an_unreachable_server_while_counting_names_only_the_table(error):
    mongo = FakeMongo()
    mongo.add("orders", []).count_error = error

    with pytest.raises(SourceUnreachable) as raised:
        with open_collection(SOURCE, "orders", mongo.factory) as collection:
            collection.count_documents({})

    assert raised.value.table == "orders"
    assert SENTINEL not in str(raised.value)


@pytest.mark.parametrize("error", UNREACHABLE)
def test_an_unreachable_server_while_sampling_the_cursor_type_names_only_the_table(error):
    mongo = FakeMongo()
    mongo.add("orders", DATED).find_one_error = error

    with pytest.raises(SourceUnreachable) as raised:
        with open_collection(SOURCE, "orders", mongo.factory) as collection:
            list(collection.documents(CursorBound("updated_at", AT)))

    assert raised.value.table == "orders"
    assert SENTINEL not in str(raised.value)


def cursor_kind_of(documents: list[dict]) -> str | None:
    mongo = FakeMongo()
    orders = mongo.add("orders", documents)
    with open_collection(SOURCE, "orders", mongo.factory) as collection:
        kind = collection.cursor_kind("updated_at")
    assert orders.filters == [("find_one", {"updated_at": {"$exists": True, "$ne": None}})]
    return kind


@pytest.mark.parametrize(
    ("held", "kind"),
    [
        (datetime(2026, 3, 1, tzinfo=UTC), "datetime"),
        (OID, "objectid"),
        (7, "number"),
        (Int64(7), "number"),
        (1.5, "number"),
        (Decimal128("1.5"), "number"),
        ("2026-03-01", "other"),
        (True, "other"),
    ],
)
def test_the_cursor_kind_is_judged_from_one_document_holding_the_field(held, kind):
    documents = [{"_id": 1}, {"_id": 2, "updated_at": None}, {"_id": 3, "updated_at": held}]

    assert cursor_kind_of(documents) == kind


@pytest.mark.parametrize(
    ("documents", "held"),
    [
        ([], False),
        ([{"_id": 1}, {"_id": 2, "updated_at": None}], False),
        ([{"_id": 1}, {"_id": 2, "updated_at": 0}], True),
        ([{"_id": 1, "updated_at": False}], True),
        ([{"_id": 1, "updated_at": ""}], True),
    ],
)
def test_a_field_is_held_once_any_document_has_a_value_other_than_null(documents, held):
    mongo = FakeMongo()
    orders = mongo.add("orders", documents)

    with open_collection(SOURCE, "orders", mongo.factory) as collection:
        assert collection.holds("updated_at") is held

    assert orders.filters == [("find_one", {"updated_at": {"$exists": True, "$ne": None}})]


def test_no_cursor_kind_when_no_document_holds_the_field():
    assert cursor_kind_of([{"_id": 1}, {"_id": 2, "updated_at": None}]) is None


@pytest.mark.parametrize("error", UNREACHABLE)
def test_an_unreachable_server_while_judging_the_cursor_kind_names_only_the_table(error):
    mongo = FakeMongo()
    mongo.add("orders", DATED).find_one_error = error

    with pytest.raises(SourceUnreachable) as raised:
        with open_collection(SOURCE, "orders", mongo.factory) as collection:
            collection.cursor_kind("updated_at")

    assert raised.value.table == "orders"
    assert SENTINEL not in str(raised.value)


@pytest.mark.parametrize("error", UNREACHABLE)
def test_an_unreachable_server_during_a_filtered_read_names_only_the_table(error):
    mongo = FakeMongo()
    mongo.add("orders", DATED).find_error = error

    with pytest.raises(SourceUnreachable) as raised:
        with open_collection(SOURCE, "orders", mongo.factory) as collection:
            list(collection.documents(CursorBound("updated_at", AT)))

    assert raised.value.table == "orders"


def measured(mongo: FakeMongo, read):
    with open_collection(SOURCE, "orders", mongo.factory) as collection:
        return read(collection)


def test_size_comes_from_collstats_storage_stats_and_never_counts_documents():
    mongo = FakeMongo()
    orders = mongo.add("orders", DATED)

    assert measured(mongo, lambda c: c.size()) == (3, 300)
    assert orders.commands == [("aggregate", [{"$collStats": {"storageStats": {}}}])]
    assert not [call for call in orders.filters if call[0] == "count_documents"]
    assert orders.find_calls == 0


def test_a_sharded_collection_sums_the_statistics_of_every_shard():
    mongo = FakeMongo()
    mongo.add("orders", DATED).storage_stats = [
        {"count": 2_000_000, "size": 40},
        {"count": 1_000_000, "size": 2},
    ]

    assert measured(mongo, lambda c: c.size()) == (3_000_000, 42)


@pytest.mark.parametrize(
    "fail",
    [
        lambda orders: setattr(orders, "stats_error", OperationFailure(f"denied {SENTINEL}")),
        lambda orders: setattr(orders, "storage_stats", [{"size": 10}]),
    ],
    ids=["collstats-refused", "no-count-in-stats"],
)
def test_without_collstats_the_size_is_the_estimated_count_never_count_documents(fail):
    mongo = FakeMongo()
    orders = mongo.add("orders", DATED)
    fail(orders)

    assert measured(mongo, lambda c: c.size()) == (3, None)
    assert "estimated_document_count" in orders.commands
    assert ("count_documents", {}) not in orders.filters


def test_a_refused_collstats_and_estimate_give_an_unknown_size():
    mongo = FakeMongo()
    orders = mongo.add("orders", DATED)
    orders.stats_error = OperationFailure(f"denied {SENTINEL}")
    orders.estimate_error = OperationFailure(f"denied {SENTINEL}")

    assert measured(mongo, lambda c: c.size()) == (None, None)


@pytest.mark.parametrize("info", [VIEW, CAPPED], ids=["view", "capped"])
def test_a_view_or_capped_collection_is_not_measured(info):
    mongo = FakeMongo()
    orders = mongo.add("orders", DATED, info)

    assert measured(mongo, lambda c: c.size()) == (None, None)
    assert orders.commands == []
    assert orders.filters == []


def test_a_missing_collection_has_an_unknown_size():
    assert measured(FakeMongo(), lambda c: c.size()) == (None, None)


def test_a_refused_collection_listing_gives_an_unknown_size():
    mongo = FakeMongo()
    mongo.add("orders", DATED)
    mongo.database.list_error = OperationFailure(f"denied {SENTINEL}")

    assert measured(mongo, lambda c: c.size()) == (None, None)


@pytest.mark.parametrize("error", UNREACHABLE)
def test_an_unreachable_server_while_measuring_names_only_the_table(error):
    mongo = FakeMongo()
    mongo.add("orders", DATED).stats_error = error

    with pytest.raises(SourceUnreachable) as raised:
        measured(mongo, lambda c: c.size())

    assert raised.value.table == "orders"
    assert SENTINEL not in str(raised.value)


@pytest.mark.parametrize(
    ("key", "indexed"),
    [
        ([("updated_at", 1)], True),
        ([("updated_at", -1), ("customer_id", 1)], True),
        ([("customer_id", 1), ("updated_at", 1)], False),
    ],
    ids=["single", "leading-compound", "second-key-only"],
)
def test_the_cursor_is_indexed_only_when_an_index_leads_with_it(key, indexed):
    mongo = FakeMongo()
    mongo.add("orders", DATED).indexes["by_cursor"] = {"key": key}

    assert measured(mongo, lambda c: c.cursor_indexed("updated_at")) is indexed


BY_CURSOR = [("updated_at", 1)]
CURSOR_EXISTS = {"updated_at": {"$exists": True}}


@pytest.mark.parametrize(
    "index",
    [
        {"key": [("updated_at", 1.0)]},
        {"key": [("updated_at", Int64(1))]},
        {"key": [("updated_at", 1), ("customer_id", -1.0)]},
        {"key": BY_CURSOR, "sparse": True},
        {"key": BY_CURSOR, "hidden": False},
        {"key": BY_CURSOR, "partialFilterExpression": SON(updated_at=SON({"$exists": True}))},
    ],
    ids=["float", "int64", "compound", "sparse", "shown-again", "partial-on-cursor-exists"],
)
def test_an_ordered_visible_whole_index_led_by_the_cursor_counts(index):
    mongo = FakeMongo()
    mongo.add("orders", DATED).indexes["by_cursor"] = index

    assert measured(mongo, lambda c: c.cursor_indexed("updated_at")) is True


@pytest.mark.parametrize(
    "index",
    [
        {"key": [("updated_at", "hashed")]},
        {"key": [("updated_at", 1), ("_fts", "text"), ("_ftsx", 1)], "weights": {"note": 1}},
        {"key": [("updated_at", 1), ("place", "2dsphere")], "2dsphereIndexVersion": 3},
        {"key": BY_CURSOR, "hidden": True},
        {"key": BY_CURSOR, "partialFilterExpression": {"status": 1}},
        {"key": BY_CURSOR, "partialFilterExpression": {"status": {"$exists": True}}},
        {"key": BY_CURSOR, "partialFilterExpression": {"updated_at": {"$gt": AT}}},
        {"key": BY_CURSOR, "partialFilterExpression": {"updated_at": {"$exists": True, "$gt": AT}}},
        {"key": BY_CURSOR, "partialFilterExpression": {**CURSOR_EXISTS, "status": 1}},
    ],
    ids=[
        "hashed",
        "text",
        "2dsphere",
        "hidden",
        "partial-on-a-value",
        "partial-on-another-field-exists",
        "partial-on-cursor-range",
        "partial-on-cursor-exists-and-range",
        "partial-on-cursor-exists-and-another-field",
    ],
)
def test_an_index_that_cannot_serve_a_cursor_query_counts_as_none(index):
    mongo = FakeMongo()
    orders = mongo.add("orders", DATED)
    orders.indexes["by_cursor"] = index

    assert measured(mongo, lambda c: c.cursor_indexed("updated_at")) is False

    orders.indexes["usable"] = {"key": BY_CURSOR}
    assert measured(mongo, lambda c: c.cursor_indexed("updated_at")) is True


def test_the_id_index_makes_an_id_cursor_indexed_and_no_other_field():
    mongo = FakeMongo()
    mongo.add("orders", DATED)

    assert measured(mongo, lambda c: c.cursor_indexed("_id")) is True
    assert measured(mongo, lambda c: c.cursor_indexed("updated_at")) is False


def test_refused_index_information_leaves_the_cursor_index_unknown():
    mongo = FakeMongo()
    mongo.add("orders", DATED).index_error = OperationFailure(f"denied {SENTINEL}")

    assert measured(mongo, lambda c: c.cursor_indexed("updated_at")) is None


def test_the_cursor_match_count_uses_the_same_gte_query_as_the_read():
    mongo = FakeMongo()
    orders = mongo.add("orders", DATED)
    after = CursorBound("updated_at", AT.isoformat())

    count = measured(mongo, lambda c: c.cursor_match_count(after))
    read = measured(mongo, lambda c: list(c.documents(after)))

    assert count == len(read) == 2
    counted = [query for call, query in orders.filters if call == "count_documents"]
    found = [query for call, query in orders.filters if call == "find"]
    assert counted == found == [{"updated_at": {"$gte": AT}}]


def test_a_refused_cursor_match_count_is_unknown():
    mongo = FakeMongo()
    mongo.add("orders", DATED).count_error = OperationFailure(f"denied {SENTINEL}")

    assert measured(mongo, lambda c: c.cursor_match_count(CursorBound("updated_at", AT))) is None


@pytest.mark.parametrize(
    "query", [{"$and": []}, {"n": {"$gt": 1}}, {"n": {"$gt3": 1}}, {"$or": [{"n": {"$in": [1]}}]}]
)
def test_the_fake_refuses_operators_it_does_not_know(query):
    with pytest.raises(NotImplementedError):
        matches({"n": 2}, query)
