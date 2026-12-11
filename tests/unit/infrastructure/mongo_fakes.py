from collections.abc import Iterator, Mapping
from types import SimpleNamespace
from typing import Any

NORMAL = {"type": "collection", "options": {}}
CAPPED = {"type": "collection", "options": {"capped": True, "size": 4096}}
VIEW = {"type": "view", "options": {"viewOn": "orders", "pipeline": []}}
TIME_SERIES = {"type": "timeseries", "options": {"timeseries": {"timeField": "at"}}}
_ABSENT = object()


def matches(document: Mapping[str, Any], query: Mapping[str, Any]) -> bool:
    """MongoDB's meaning of the few top-level operators adops sends; any other one raises."""
    for key, condition in query.items():
        if key == "$or":
            if not any(matches(document, branch) for branch in condition):
                return False
        elif key.startswith("$"):
            raise NotImplementedError(key)
        elif not _field_matches(document.get(key, _ABSENT), condition):
            return False
    return True


def _field_matches(value: Any, condition: Any) -> bool:
    if not isinstance(condition, Mapping):
        if condition is None:
            return value is _ABSENT or value is None
        return value == condition
    return all(_operator_matches(value, op, operand) for op, operand in condition.items())


def _operator_matches(value: Any, op: str, operand: Any) -> bool:
    if op == "$exists":
        return (value is not _ABSENT) is operand
    if op == "$ne":
        return not _field_matches(value, operand)
    if op == "$gte":
        return type(value) is type(operand) and value >= operand
    raise NotImplementedError(op)


class FakeCursor:
    """A find() cursor that hands out documents one at a time and counts how many it has.

    adops never pages a read, so sort, skip and limit fail the test that calls them.
    """

    def __init__(self, documents: list[Mapping[str, Any]], error: Exception | None) -> None:
        self._documents = documents
        self._error = error
        self.yielded = 0

    def __iter__(self) -> Iterator[Mapping[str, Any]]:
        for document in self._documents:
            self.yielded += 1
            yield document
        if self._error is not None:
            raise self._error

    def sort(self, *_: object, **__: object) -> None:
        raise AssertionError("a read must never sort")

    def skip(self, *_: object, **__: object) -> None:
        raise AssertionError("a read must never skip")

    def limit(self, *_: object, **__: object) -> None:
        raise AssertionError("a read must never limit")


class FakeCollection:
    def __init__(self, documents: list[Mapping[str, Any]], info: Mapping[str, Any]) -> None:
        self.documents = documents
        self.info = info
        self.find_calls = 0
        self.batch_sizes: list[int | None] = []
        self.cursors: list[FakeCursor] = []
        self.find_error: Exception | None = None
        self.count_error: Exception | None = None
        self.find_one_error: Exception | None = None
        self.filters: list[tuple[str, Mapping[str, Any] | None]] = []
        self.storage_stats: list[Mapping[str, Any]] | None = None
        self.stats_error: Exception | None = None
        self.estimate_error: Exception | None = None
        self.indexes: dict[str, Mapping[str, Any]] = {"_id_": {"key": [("_id", 1)]}}
        self.index_error: Exception | None = None
        self.commands: list[Any] = []

    def find(
        self, filter: Mapping[str, Any] | None = None, batch_size: int | None = None
    ) -> FakeCursor:
        self.find_calls += 1
        self.filters.append(("find", filter))
        self.batch_sizes.append(batch_size)
        cursor = FakeCursor(self._matching(filter or {}), self.find_error)
        self.cursors.append(cursor)
        return cursor

    def find_one(self, filter: Mapping[str, Any]) -> Mapping[str, Any] | None:
        self.filters.append(("find_one", filter))
        if self.find_one_error is not None:
            raise self.find_one_error
        return next(iter(self._matching(filter)), None)

    def count_documents(self, filter: Mapping[str, Any]) -> int:
        self.filters.append(("count_documents", filter))
        if self.count_error is not None:
            raise self.count_error
        return len(self._matching(filter))

    def aggregate(self, pipeline: list[Mapping[str, Any]]) -> Iterator[Mapping[str, Any]]:
        self.commands.append(("aggregate", pipeline))
        if self.stats_error is not None:
            raise self.stats_error
        stats = self.storage_stats
        if stats is None:
            stats = [{"count": len(self.documents), "size": 100 * len(self.documents)}]
        return iter([{"storageStats": shard} for shard in stats])

    def estimated_document_count(self) -> int:
        self.commands.append("estimated_document_count")
        if self.estimate_error is not None:
            raise self.estimate_error
        return len(self.documents)

    def index_information(self) -> dict[str, Mapping[str, Any]]:
        self.commands.append("index_information")
        if self.index_error is not None:
            raise self.index_error
        return self.indexes

    def _matching(self, query: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        return [document for document in self.documents if matches(document, query)]


class FakeDatabase:
    def __init__(self) -> None:
        self.collections: dict[str, FakeCollection] = {}
        self.list_error: Exception | None = None

    def list_collections(self, filter: Mapping[str, str]) -> Iterator[Mapping[str, Any]]:
        if self.list_error is not None:
            raise self.list_error
        found = self.collections.get(filter["name"])
        if found is not None:
            yield {"name": filter["name"], **found.info}

    def __getitem__(self, name: str) -> FakeCollection:
        return self.collections[name]


class FakeMongo:
    """Stands in for pymongo's MongoClient: one database of in-memory BSON documents."""

    def __init__(self, database: str = "shop") -> None:
        self.database_name = database
        self.database = FakeDatabase()
        self.connection_strings: list[str] = []
        self.closed = 0
        self.ping_error: Exception | None = None
        self.factory_error: Exception | None = None

    def add(
        self, name: str, documents: list[Mapping[str, Any]], info: Mapping[str, Any] = NORMAL
    ) -> FakeCollection:
        collection = FakeCollection(documents, info)
        self.database.collections[name] = collection
        return collection

    def factory(self, connection_string: str) -> "FakeMongo":
        self.connection_strings.append(connection_string)
        if self.factory_error is not None:
            raise self.factory_error
        return self

    def __getitem__(self, name: str) -> FakeDatabase:
        assert name == self.database_name
        return self.database

    @property
    def admin(self) -> SimpleNamespace:
        return SimpleNamespace(command=self._command)

    def _command(self, name: str) -> Mapping[str, Any]:
        assert name == "ping"
        if self.ping_error is not None:
            raise self.ping_error
        return {"ok": 1}

    def close(self) -> None:
        self.closed += 1
