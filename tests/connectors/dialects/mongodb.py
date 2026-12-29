"""Seeding for MongoDB through pymongo; each table is one collection of the database."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from bson import CodecOptions, DatetimeConversion, ObjectId
from pymongo import MongoClient
from pymongo.database import Database

from adops.application.ports import ResolvedMongo

PRIMARY_KEY = "_id"
INTEGER_TYPE = "bigint"
RETYPED_TYPE = "text"
CONNECTION_STRING_ENV = "SHOP_CONNECTION_STRING"
ORDERS = {"name": "orders", "mode": "full_refresh", "primary_key": "_id"}


def admin_connection(dsn: str) -> ResolvedMongo:
    return ResolvedMongo(connection_string=dsn, database="admin")


@contextmanager
def database(connection: ResolvedMongo) -> Iterator[Database[dict[str, Any]]]:
    client: MongoClient[dict[str, Any]] = MongoClient(
        connection.connection_string, serverSelectionTimeoutMS=10_000, tz_aware=True
    )
    try:
        yield client[connection.database]
    finally:
        client.close()


def create_database(admin: ResolvedMongo, name: str) -> None:
    """MongoDB creates a database with its first collection."""


def drop_database(admin: ResolvedMongo, name: str) -> None:
    with database(admin) as found:
        found.client.drop_database(name)


def _at(day: int) -> datetime:
    return datetime(2026, 1, day, 10, tzinfo=UTC)


def create_tables(connection: ResolvedMongo) -> None:
    with database(connection) as found:
        found.customers.insert_many(
            [{"_id": 1, "email": "a@x"}, {"_id": 2, "email": "b@x"}, {"_id": 3, "email": "c@x"}]
        )
        found.orders.insert_many(
            [{"_id": id_, "updated_at": _at(id_), "amount": id_ * 10} for id_ in (1, 2, 3)]
        )


def insert_orders(connection: ResolvedMongo, *rows: tuple[int, str, int]) -> None:
    with database(connection) as found:
        found.orders.insert_many(
            [
                {
                    "_id": id_,
                    "updated_at": datetime.fromisoformat(at).replace(tzinfo=UTC),
                    "amount": amount,
                }
                for id_, at, amount in rows
            ]
        )


def update_document(connection: ResolvedMongo, id_: Any, fields: dict[str, Any]) -> None:
    with database(connection) as found:
        found.orders.update_one({"_id": id_}, {"$set": fields})


def set_items(connection: ResolvedMongo, id_: Any, items: list[dict[str, Any]]) -> None:
    update_document(connection, id_, {"items": items})


def unset_cursor(connection: ResolvedMongo, ids: list[Any], cursor: str = "updated_at") -> None:
    with database(connection) as found:
        found.orders.update_many({"_id": {"$in": ids}}, {"$unset": {cursor: ""}})


def insert_objectid_orders(connection: ResolvedMongo, *created: datetime) -> list[ObjectId]:
    """Orders keyed by ObjectIds minted at the given times, so a rewind date falls between them."""
    ids = [ObjectId.from_datetime(at) for at in created]
    with database(connection) as found:
        found.orders.insert_many([{"_id": id_, "amount": 1} for id_ in ids])
    return ids


def refresh_statistics(connection: ResolvedMongo, table: str) -> None:
    """$collStats counts are kept current by the server."""


def create_cursor_index(connection: ResolvedMongo, table: str, field: str) -> None:
    with database(connection) as found:
        found[table].create_index(field)


UNUSABLE_CURSOR_INDEXES: dict[str, tuple[Any, dict[str, Any]]] = {
    "hashed": ([("updated_at", "hashed")], {}),
    "partial": ("updated_at", {"partialFilterExpression": {"amount": {"$gt": 0}}}),
}


def create_unusable_cursor_index(connection: ResolvedMongo, kind: str) -> None:
    keys, options = UNUSABLE_CURSOR_INDEXES[kind]
    with database(connection) as found:
        found.orders.create_index(keys, name=kind, **options)


def create_not_null_cursor_index(connection: ResolvedMongo, name: str) -> None:
    exists = {"updated_at": {"$exists": True}}
    with database(connection) as found:
        found.orders.create_index("updated_at", name=name, partialFilterExpression=exists)


def drop_indexes(connection: ResolvedMongo, table: str) -> None:
    with database(connection) as found:
        found[table].drop_indexes()


def index_of_changed_rows(connection: ResolvedMongo, start: datetime) -> str | None:
    """The index the server's plan reads orders at or past `start` from; None when it scans."""
    find = {"find": "orders", "filter": {"updated_at": {"$gte": start}}}
    # The plan bounds the range with a date Python's datetime cannot hold.
    any_date = CodecOptions(datetime_conversion=DatetimeConversion.DATETIME_AUTO)
    with database(connection) as found:
        explained = found.command("explain", find, codec_options=any_date)
    stage = explained["queryPlanner"]["winningPlan"]
    while "inputStage" in stage:
        stage = stage["inputStage"]
    return stage.get("indexName")


@contextmanager
def recorded_changed_row_counts(connection: ResolvedMongo) -> Iterator[list[Any]]:
    """The counts of orders at or past a cursor sent inside the block, filled in as it ends."""
    counts: list[Any] = []
    with database(connection) as found:
        found.command("profile", 2)
        yield counts
        found.command("profile", 0)
        sent = found["system.profile"].find({"command.aggregate": "orders"})
        counts += [
            entry["command"]["pipeline"]
            for entry in sent
            if "$gte" in str(entry["command"]["pipeline"])
        ]


def add_text_column(connection: ResolvedMongo, table: str, field: str) -> None:
    with database(connection) as found:
        found[table].update_many(
            {}, [{"$set": {field: {"$concat": ["note ", {"$toString": "$_id"}]}}}]
        )


def delete_row(connection: ResolvedMongo, table: str, id_: int) -> None:
    with database(connection) as found:
        found[table].delete_one({"_id": id_})


def drop_column(connection: ResolvedMongo, table: str, column: str) -> None:
    with database(connection) as found:
        found[table].update_many({}, {"$unset": {column: ""}})


def retype_column(connection: ResolvedMongo, table: str, column: str) -> None:
    with database(connection) as found:
        found[table].update_many({}, [{"$set": {column: {"$toString": f"${column}"}}}])


def truncate(connection: ResolvedMongo, table: str) -> None:
    with database(connection) as found:
        found[table].delete_many({})


def source_block(connection: ResolvedMongo) -> dict[str, Any]:
    return {
        "type": "mongodb",
        "connection_string_env": CONNECTION_STRING_ENV,
        "database": connection.database,
    }


def source_secrets(connection: ResolvedMongo) -> dict[str, str]:
    return {CONNECTION_STRING_ENV: connection.connection_string}


def unreachable(connection: ResolvedMongo, password: str) -> ResolvedMongo:
    return replace(connection, connection_string=f"mongodb://adops:{password}@127.0.0.1:1/")
