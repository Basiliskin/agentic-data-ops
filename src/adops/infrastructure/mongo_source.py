"""The one module that talks to MongoDB; everything past it sees plain values and type tags."""

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal, Protocol

from bson import Decimal128, Int64, ObjectId
from pymongo import MongoClient
from pymongo.errors import ConnectionFailure, OperationFailure

from adops.application.ports import ResolvedMongo, SourceUnreachable
from adops.domain.document_shape import (
    BOOL,
    DATE,
    DECIMAL128,
    DOUBLE,
    INT32,
    INT64,
    NULL,
    OBJECTID,
    STRING,
    CollectionKind,
    Outline,
    Shape,
)

SERVER_SELECTION_TIMEOUT_MS = 10_000
_INT32_MIN, _INT32_MAX = -(2**31), 2**31 - 1

type CursorKind = Literal["datetime", "objectid", "number", "other"]
type Size = tuple[int | None, int | None]

# A view has no statistics of its own; counting one runs its whole pipeline.
_UNMEASURED_KINDS = (None, CollectionKind.VIEW, CollectionKind.CAPPED)


class MongoClientLike(Protocol):
    def __getitem__(self, name: str) -> Any: ...

    @property
    def admin(self) -> Any: ...

    def close(self) -> None: ...


type ClientFactory = Callable[[str], MongoClientLike]


def mongo_client(connection_string: str) -> MongoClientLike:
    return MongoClient(
        connection_string, serverSelectionTimeoutMS=SERVER_SELECTION_TIMEOUT_MS, tz_aware=True
    )


def answers_ping(source: ResolvedMongo, client_factory: ClientFactory = mongo_client) -> bool:
    try:
        client = client_factory(source.connection_string)
    except Exception:
        return False
    try:
        client.admin.command("ping")
    except Exception:
        return False
    finally:
        client.close()
    return True


@dataclass(frozen=True)
class CursorBound:
    """Read only documents whose `field` is at or past `value`, the saved cursor."""

    field: str
    value: Any


@dataclass(frozen=True)
class ReadDocument:
    """One document as type tags (for the shape) and as plain Python values (for loading)."""

    outline: Outline
    values: Mapping[str, Any]


class MongoCollection:
    """One collection of an open client; an unreachable server becomes SourceUnreachable."""

    def __init__(self, database: Any, table: str) -> None:
        self._database = database
        self._table = table

    def kind(self) -> CollectionKind | None:
        """None when the collection does not exist."""
        with self._reachable():
            found = list(self._database.list_collections(filter={"name": self._table}))
        if not found:
            return None
        info = found[0]
        if info.get("type") == "view":
            return CollectionKind.VIEW
        if info.get("type") == "timeseries":
            return CollectionKind.TIME_SERIES
        if info.get("options", {}).get("capped"):
            return CollectionKind.CAPPED
        return CollectionKind.NORMAL

    def documents(
        self, after: CursorBound | None = None, batch_size: int | None = None
    ) -> Iterator[ReadDocument]:
        """One find() cursor; `batch_size` is how many documents each round trip fetches."""
        with self._reachable():
            collection = self._database[self._table]
            query = () if after is None else (self._query(after),)
            options = {} if batch_size is None else {"batch_size": batch_size}
            for document in collection.find(*query, **options):
                yield read_document(document)

    def count_documents(self, query: Mapping[str, Any]) -> int:
        with self._reachable():
            return int(self._database[self._table].count_documents(query))

    def size(self) -> Size:
        """(documents, bytes) from the server's statistics; None for what it keeps none of."""
        try:
            kind = self.kind()
        except OperationFailure:
            return None, None
        if kind in _UNMEASURED_KINDS:
            return None, None
        try:
            return self._collection_stats()
        except (OperationFailure, KeyError):
            pass
        try:
            with self._reachable():
                return int(self._database[self._table].estimated_document_count()), None
        except OperationFailure:
            return None, None

    def cursor_indexed(self, field: str) -> bool | None:
        """Whether an index led by `field` can serve a cursor query; None when refused."""
        try:
            with self._reachable():
                indexes = self._database[self._table].index_information()
        except OperationFailure:
            return None
        return any(_serves_a_range(index, field) for index in indexes.values())

    def cursor_match_count(self, after: CursorBound) -> int | None:
        """Documents a read from `after` reads, counted with the same query that read sends."""
        try:
            with self._reachable():
                return int(self._database[self._table].count_documents(self._query(after)))
        except OperationFailure:
            return None

    def holds(self, field: str) -> bool:
        """Whether any document holds a value in `field`; null does not count as one."""
        with self._reachable():
            return self._held_value(field) is not None

    def cursor_kind(self, field: str) -> CursorKind | None:
        """The kind of value one document holds in `field`; None when no document holds one."""
        with self._reachable():
            held = self._held_value(field)
        return None if held is None else value_kind(held)

    def _query(self, after: CursorBound) -> dict[str, Any]:
        held = self._held_value(after.field)
        return {after.field: {"$gte": restored_cursor(after.value, held)}}

    def _collection_stats(self) -> Size:
        with self._reachable():
            found = self._database[self._table].aggregate([{"$collStats": {"storageStats": {}}}])
            # A sharded collection reports once per shard.
            shards = [stats["storageStats"] for stats in found]
        return sum(shard["count"] for shard in shards), sum(shard["size"] for shard in shards)

    def _held_value(self, field: str) -> Any:
        sample = self._database[self._table].find_one({field: {"$exists": True, "$ne": None}})
        return None if sample is None else sample[field]

    @contextmanager
    def _reachable(self) -> Iterator[None]:
        try:
            yield
        except ConnectionFailure:
            raise SourceUnreachable(self._table) from None


@contextmanager
def open_collection(
    source: ResolvedMongo, table: str, client_factory: ClientFactory = mongo_client
) -> Iterator[MongoCollection]:
    client = client_factory(source.connection_string)
    try:
        yield MongoCollection(client[source.database], table)
    finally:
        client.close()


def _serves_a_range(index: Mapping[str, Any], field: str) -> bool:
    keys = index["key"]
    condition = index.get("partialFilterExpression")
    return (
        keys[0][0] == field
        # Hashed, text and geo keys have a name in place of a direction, which may be 1 or 1.0.
        and all(isinstance(direction, int | float) for _, direction in keys)
        and not index.get("hidden")
        and (condition is None or condition == {field: {"$exists": True}})
    )


def value_kind(value: Any) -> CursorKind:
    if isinstance(value, datetime):
        return "datetime"
    if isinstance(value, ObjectId):
        return "objectid"
    if isinstance(value, int | float | Decimal128) and not isinstance(value, bool):
        return "number"
    return "other"


def restored_cursor(saved: Any, held: Any) -> Any:
    """The saved cursor as the BSON type the field holds, judged from one stored value."""
    if isinstance(held, ObjectId) and isinstance(saved, str) and ObjectId.is_valid(saved):
        return ObjectId(saved)
    if isinstance(held, datetime):
        return _utc_datetime(saved)
    return saved


def _utc_datetime(saved: Any) -> Any:
    if isinstance(saved, str):
        try:
            saved = datetime.fromisoformat(saved)
        except ValueError:
            return saved
    if isinstance(saved, datetime):
        aware = saved if saved.tzinfo is not None else saved.replace(tzinfo=UTC)
        utc = aware.astimezone(UTC)
        return datetime(*utc.timetuple()[:6], utc.microsecond, tzinfo=UTC)
    if isinstance(saved, date):
        return datetime(saved.year, saved.month, saved.day, tzinfo=UTC)
    return saved


def read_document(document: Mapping[str, Any]) -> ReadDocument:
    outline: dict[str, Shape] = {}
    values: dict[str, Any] = {}
    for name, value in document.items():
        outline[name], values[name] = _convert(value)
    return ReadDocument(outline, values)


def _convert(value: Any) -> tuple[Shape, Any]:
    if isinstance(value, Mapping):
        document = read_document(value)
        return document.outline, dict(document.values)
    if isinstance(value, list):
        converted = [_convert(item) for item in value]
        return [shape for shape, _ in converted], [item for _, item in converted]
    return _scalar(value)


def _scalar(value: Any) -> tuple[str, Any]:
    if value is None:
        return NULL, None
    if isinstance(value, bool):
        return BOOL, value
    if isinstance(value, Int64):
        return INT64, int(value)
    if isinstance(value, int):
        return (INT32 if _INT32_MIN <= value <= _INT32_MAX else INT64), value
    if isinstance(value, float):
        return DOUBLE, value
    if isinstance(value, Decimal128):
        return DECIMAL128, value.to_decimal()
    if isinstance(value, datetime):
        return DATE, value
    if isinstance(value, ObjectId):
        return OBJECTID, str(value)
    if isinstance(value, bytes):
        return STRING, value.hex()
    # str, and the BSON kinds adops gives no type of their own (UUID, Regex, Timestamp, ...).
    return STRING, str(value)
