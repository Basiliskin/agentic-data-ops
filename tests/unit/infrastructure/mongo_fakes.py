from collections.abc import Iterator, Mapping
from types import SimpleNamespace
from typing import Any

NORMAL = {"type": "collection", "options": {}}
CAPPED = {"type": "collection", "options": {"capped": True, "size": 4096}}
VIEW = {"type": "view", "options": {"viewOn": "orders", "pipeline": []}}
TIME_SERIES = {"type": "timeseries", "options": {"timeseries": {"timeField": "at"}}}


class FakeCollection:
    def __init__(self, documents: list[Mapping[str, Any]], info: Mapping[str, Any]) -> None:
        self.documents = documents
        self.info = info
        self.find_calls = 0
        self.find_error: Exception | None = None

    def find(self) -> Iterator[Mapping[str, Any]]:
        self.find_calls += 1
        documents = list(self.documents)
        error = self.find_error
        yield from documents
        if error is not None:
            raise error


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
