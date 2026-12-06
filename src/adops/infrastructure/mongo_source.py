"""The one module that talks to MongoDB; everything past it sees plain values and type tags."""

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from bson import Decimal128, Int64, ObjectId
from pymongo import MongoClient
from pymongo.errors import ConnectionFailure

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

    def documents(self) -> Iterator[ReadDocument]:
        with self._reachable():
            for document in self._database[self._table].find():
                yield read_document(document)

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
