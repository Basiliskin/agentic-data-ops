import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from bson import Binary, Decimal128, Int64, ObjectId, Regex
from mongo_fakes import CAPPED, NORMAL, TIME_SERIES, VIEW, FakeMongo
from pymongo.errors import (
    AutoReconnect,
    ConnectionFailure,
    OperationFailure,
    ServerSelectionTimeoutError,
)

from adops.application.ports import ResolvedMongo, SourceUnreachable
from adops.domain.document_shape import CollectionKind
from adops.infrastructure.mongo_source import (
    answers_ping,
    mongo_client,
    open_collection,
    read_document,
)

SENTINEL = "S3NTINEL-mongo-source"
SOURCE = ResolvedMongo(f"mongodb://adops:{SENTINEL}@mongo.example/shop", "shop")
OID = ObjectId("65f0c0ffee0000000000abcd")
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
