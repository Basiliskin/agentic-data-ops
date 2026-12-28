"""Mongo collections read once per run: measured for preflight, then fed to dlt unchanged.

A batched collection is the exception: preflight keeps none of it, and its load reads it again.
"""

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any

import dlt
from dlt.destinations.sql_client import SqlClientBase

from adops.application.ports import CollectionKindRefused, ResolvedMongo
from adops.application.run_pipeline import SyncFailedError
from adops.domain.checks import SourceFacts, SyncMode
from adops.domain.document_rules import collection_kind_refusal
from adops.domain.document_shape import (
    BIGINT,
    BOOLEAN,
    DEFAULT_MAX_DEPTH,
    DOUBLE_PRECISION,
    FIELD_PATH_SEPARATOR,
    JSON,
    NUMERIC,
    PARENT_ID_COLUMN,
    PIN_TABLE_SEPARATOR,
    POSITION_COLUMN,
    SCALAR_ITEM_COLUMN,
    TABLE_SEPARATOR,
    TEXT,
    TIMESTAMP,
    ChildLoadFacts,
    CollectionKind,
    DocumentFacts,
    DocumentSettings,
    DocumentTally,
    child_table_name,
    column_name,
    snake_case,
)
from adops.domain.heavy_read import HeavyFacts
from adops.domain.pii import ColumnTreatment, PiiTreatment
from adops.domain.pipeline import SyncStep, SyncTable
from adops.infrastructure.mongo_batches import MONGO_BATCH_SIZE, BatchedRead, tally_shapes
from adops.infrastructure.mongo_cursor import cursor_path, rewind_start
from adops.infrastructure.mongo_source import (
    ClientFactory,
    CursorBound,
    CursorKind,
    MongoCollection,
    ReadDocument,
    mongo_client,
    open_collection,
)
from adops.infrastructure.pii_rows import HASHED_DLT_TYPE, Treatments, hash_value, treat_value
from adops.infrastructure.pii_sample import PiiSampleCounter

DLT_TYPES: Mapping[str, str] = MappingProxyType(
    {
        TEXT: "text",
        BIGINT: "bigint",
        DOUBLE_PRECISION: "double",
        NUMERIC: "decimal",
        BOOLEAN: "bool",
        TIMESTAMP: "timestamp",
        JSON: "json",
    }
)
VARIANT_SUFFIX = TABLE_SEPARATOR + "v_{type}"
ROOT_KEY = "_dlt_root_id"
_POSITION_PREFIX = POSITION_COLUMN.format(level="")


def document_settings(table: SyncTable) -> DocumentSettings:
    return DocumentSettings(
        table=table.name,
        rename=dict(table.rename or {}),
        pins=dict(table.columns or {}),
        max_depth=DEFAULT_MAX_DEPTH if table.max_depth is None else table.max_depth,
        child_keys={child: tuple(keys) for child, keys in (table.child_keys or {}).items()},
    )


class MongoFeed:
    """Keeps each collection's documents from preflight until the load that writes them."""

    def __init__(
        self, client_factory: ClientFactory = mongo_client, batch_size: int = MONGO_BATCH_SIZE
    ) -> None:
        self._client_factory = client_factory
        self._batch_size = batch_size
        self._read: dict[tuple[str, str], FedTable] = {}

    def preflight(
        self,
        step: SyncStep,
        table: SyncTable,
        source: ResolvedMongo,
        after: CursorBound | None = None,
        rewind_start: Any = None,
        *,
        batched: bool = False,
        pii: Treatments | None = None,
    ) -> SourceFacts:
        """Incremental tables are judged on the whole collection; the batch is what gets loaded.

        A backfill reads from `rewind_start`, given as `after`, and its load saves it first.
        A `batched` collection is only tallied here, walked with its `pii` columns treated as
        its load will treat them, so its Child tables are known before that load reads it again.
        """
        settings = document_settings(table)
        tally = DocumentTally(settings)
        cursor = cursor_path(table) if table.mode is SyncMode.INCREMENTAL else None
        with open_collection(source, table.name, self._client_factory) as collection:
            kind = collection.kind()
            if kind is None:
                facts = tally.facts(CollectionKind.NORMAL)
                return SourceFacts(table_exists=False, columns=frozenset(), document=facts)
            refusal = collection_kind_refusal(kind, table.mode)
            if refusal is not None:
                raise CollectionKindRefused(table.name, refusal)
            fed = FedTable(settings, tally.facts(kind), (), cursor, after is not None, rewind_start)
            if batched:
                fed.reread = BatchedRead(
                    source, table.name, after, self._client_factory, self._batch_size
                )
                fed.learn_pii(pii or {})
                tally_shapes(collection.documents(after, self._batch_size), tally, fed.learn)
            else:
                fed.documents = tuple(collection.documents(after))
                tally_shapes(fed.documents, tally)
            whole = _whole_collection(collection, table)
        facts = tally.facts(kind)
        fed.facts = facts
        self._read[(step.name, table.name)] = fed
        main = facts.tables[table.name]
        if whole is None:
            return SourceFacts(
                table_exists=True,
                columns=frozenset(main.presence),
                column_types=main.column_types,
                has_rows=main.rows > 0,
                document=facts,
            )
        cursor_held, without_cursor = whole
        held = {"_id", table.cursor} if cursor_held else set()
        return SourceFacts(
            table_exists=True,
            columns=frozenset(main.presence) | held,
            column_types=main.column_types,
            has_rows=cursor_held or without_cursor > 0,
            document=facts,
            documents_without_cursor=without_cursor,
        )

    def heavy_facts(
        self,
        table: SyncTable,
        source: ResolvedMongo,
        saved_cursor: Any,
        rewind: datetime | None = None,
    ) -> HeavyFacts:
        """Measured from the collection's statistics; its Child tables are covered by it."""
        with open_collection(source, table.name, self._client_factory) as collection:
            rows, size = collection.size()
            if table.mode is not SyncMode.INCREMENTAL:
                return HeavyFacts(rows, size)
            field = cursor_path(table)
            indexed = collection.cursor_indexed(field)
            bound = saved_cursor if rewind is None else _rewind_bound(collection, table, rewind)
            matches = None
            if indexed and bound is not None:
                matches = collection.cursor_match_count(CursorBound(field, bound))
        return HeavyFacts(rows, size, indexed, saved_cursor is not None, matches)

    def cursor_kind(self, table: SyncTable, source: ResolvedMongo) -> CursorKind | None:
        with open_collection(source, table.name, self._client_factory) as collection:
            return collection.cursor_kind(cursor_path(table))

    def take(self, step: SyncStep, table: SyncTable) -> "FedTable":
        """The documents preflight read for this table; a second take finds none."""
        return self._read.pop((step.name, table.name))


def _rewind_bound(collection: MongoCollection, table: SyncTable, start: datetime) -> Any:
    field = cursor_path(table)
    try:
        return rewind_start(collection.cursor_kind(field), start, table.name, field)
    except SyncFailedError:
        return None


def _whole_collection(collection: MongoCollection, table: SyncTable) -> tuple[bool, int] | None:
    """(any document holds the cursor, how many lack it or hold null), for an Incremental table."""
    if table.mode is not SyncMode.INCREMENTAL:
        return None
    missing = {"$or": [{table.cursor: {"$exists": False}}, {table.cursor: None}]}
    return collection.holds(table.cursor), collection.count_documents(missing)


@dataclass
class FedTable:
    """One collection's documents, turned into rows dlt nests exactly as the shape was measured."""

    settings: DocumentSettings
    facts: DocumentFacts
    documents: tuple[ReadDocument, ...]
    cursor: str | None = None
    merge: bool = False
    rewind_start: Any = None
    reread: BatchedRead | None = None
    _child_columns: dict[str, tuple[str, ...]] = field(default_factory=dict)
    _variants: dict[str, dict[str, str]] = field(default_factory=dict)
    _loaded_types: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    _pii: Treatments = field(default_factory=dict)
    _salt: str | None = None
    _samples: Mapping[str, PiiSampleCounter] = field(default_factory=dict)
    _learning: bool = False
    _loaded: int = 0

    @property
    def documents_read(self) -> int:
        """For a batched collection, the documents its load read, so every one is checked as
        loaded even when the collection changed since preflight."""
        return self.facts.documents_read if self.reread is None else self._loaded

    def learn_pii(self, pii: Treatments) -> None:
        self._pii = pii

    def learn(self, values: Mapping[str, Any]) -> None:
        """Walks one document as its load will, to learn its Child tables; nothing is kept."""
        self._learning = True
        try:
            self._document_row(values)
        finally:
            self._learning = False

    def resource(
        self,
        loaded_types: Mapping[str, Mapping[str, str]],
        pii: Treatments | None = None,
        salt: str | None = None,
        samples: Mapping[str, PiiSampleCounter] | None = None,
    ) -> Any:
        """The load of the documents; `loaded_types` are dlt's types of the visible columns.

        A column whose type changed since it was loaded goes into its own variant column
        (`price__v_text`), so the old column is never rewritten and loads empty; a drop or hash
        column never does, and a redact column flattens and changes type as if unmarked. An
        Incremental table replaces until it has a saved cursor, giving its Child tables root
        keys, and merges on _id after. `pii` is keyed as pins are: `email`, `orders__items.sku`.
        `samples` counts each loaded table's untreated values, keyed by table name.
        """
        self._pii, self._salt, self._samples = pii or {}, salt, samples or {}
        self._loaded_types = loaded_types
        for table, table_facts in self.facts.tables.items():
            loaded = loaded_types.get(table, {})
            self._variants[table] = {
                column: column + VARIANT_SUFFIX.format(type=DLT_TYPES[kind])
                for column, kind in table_facts.column_types.items()
                if column in loaded
                and loaded[column] != DLT_TYPES[kind]
                and not self._under_pii(table, column)
            }
        rows = self._batches() if self.reread is not None else self._rows(self.documents)
        main = self.settings.table
        root_key = {} if self.cursor is None or self.merge else {ROOT_KEY: _root_key_hint()}
        return dlt.resource(
            rows,
            name=main,
            table_name=main,
            columns=self._hints(main),
            nested_hints={
                self._child_columns[child]: {"columns": {**self._hints(child), **root_key}}
                for child in self._fed_child_tables()
            },
            **self._disposition(),
        )

    @property
    def retyped_cursor(self) -> str | None:
        """The variant column this load's cursor values go to, known once `resource` was called."""
        if self.cursor is None:
            return None
        return self._variants[self.settings.table].get(snake_case(self.cursor))

    def _rows(self, documents: Iterable[ReadDocument]) -> list[Any]:
        return [self._document_row(document.values) for document in documents]

    def _batches(self) -> Iterator[list[Any]]:
        assert self.reread is not None
        for batch in self.reread.batches():
            self._loaded += len(batch)
            yield self._rows(batch)

    def _disposition(self) -> dict[str, Any]:
        if self.cursor is None:
            return {"write_disposition": "replace"}
        # The read already starts at the saved cursor, boundary documents included; with dlt's
        # own boundary dedup on, those would be dropped after their list items were counted.
        incremental = dlt.sources.incremental(
            self.cursor, on_cursor_value_missing="include", primary_key=()
        )
        if self.merge:
            return {"write_disposition": "merge", "primary_key": "_id", "incremental": incremental}
        return {"write_disposition": "replace", "incremental": incremental}

    def child_key_columns(self, child: str) -> tuple[str, ...]:
        named = self.settings.child_keys.get(child)
        if named is not None:
            return tuple(PARENT_ID_COLUMN if key == "_id" else snake_case(key) for key in named)
        positions = sorted(
            column
            for column in self.facts.tables[child].presence
            if column.startswith(_POSITION_PREFIX)
        )
        return (PARENT_ID_COLUMN, *positions)

    def child_load_facts(
        self, client: SqlClientBase[Any], row_counts: Mapping[str, int]
    ) -> dict[str, ChildLoadFacts]:
        """Rows written per Child table, and its key duplicates and empty keys as loaded."""
        return {
            child: self._child_facts(client, child, row_counts.get(child, 0))
            for child in self._fed_child_tables()
        }

    def _fed_child_tables(self) -> list[str]:
        """Child tables rows were made for: none under a list a pii: setting drops or hashes."""
        return [child for child in self.facts.child_tables if child in self._child_columns]

    def _child_facts(self, client: SqlClientBase[Any], child: str, written: int) -> ChildLoadFacts:
        table = client.make_qualified_table_name(child)
        keys = self.child_key_columns(child)
        loaded = self.facts.tables[child].presence
        if not all(key in loaded for key in keys):
            (rows,) = client.execute_sql(f"SELECT count(*) FROM {table}")[0]
            return ChildLoadFacts(rows_written=written, duplicate_keys=0, null_keys=rows)
        escaped = [client.escape_column_name(key) for key in keys]
        any_null = " OR ".join(f"{column} IS NULL" for column in escaped)
        rows, null_keys = client.execute_sql(
            f"SELECT count(*), count(CASE WHEN {any_null} THEN 1 END) FROM {table}"
        )[0]
        (distinct,) = client.execute_sql(
            f"SELECT count(*) FROM (SELECT DISTINCT {', '.join(escaped)} FROM {table} "
            f"WHERE NOT ({any_null})) AS keys"
        )[0]
        return ChildLoadFacts(
            rows_written=written, duplicate_keys=rows - null_keys - distinct, null_keys=null_keys
        )

    def _hints(self, table: str) -> dict[str, dict[str, Any]]:
        variants = self._variants.get(table, {})
        hints = {}
        for column, kind in self.facts.tables[table].column_types.items():
            if self._pii_for(table, column) is PiiTreatment.HASH:
                hints[column] = {"name": column, "data_type": HASHED_DLT_TYPE, "nullable": True}
            elif not self._under_pii(table, column):
                name = variants.get(column, column)
                hints[name] = {"name": name, "data_type": DLT_TYPES[kind], "nullable": True}
        for column in variants:
            old = self._loaded_types[table][column]
            hints[column] = {"name": column, "data_type": old, "nullable": True}
        return hints

    def _pii_for(self, table: str, column: str) -> ColumnTreatment | None:
        return self._pii.get(pii_key(self.settings.table, table, column))

    def _under_pii(self, table: str, column: str) -> bool:
        """The column is a drop or hash column, or part of an object one drops or hashes whole."""
        parts = column.split(TABLE_SEPARATOR)
        return any(
            isinstance(self._pii_for(table, TABLE_SEPARATOR.join(parts[:depth])), PiiTreatment)
            for depth in range(1, len(parts) + 1)
        )

    def _document_row(self, values: Mapping[str, Any]) -> dict[str, Any]:
        root = _Place(self.settings.table, (), 0, values.get("_id"), ())
        self._row_seen(root.table)
        return self._row(root, values, (), ())

    def _row(
        self,
        place: "_Place",
        values: Mapping[str, Any],
        column_prefix: tuple[str, ...],
        field_prefix: tuple[str, ...],
        opaque: bool = False,
    ) -> dict[str, Any]:
        row: dict[str, Any] = {}
        for name, value in values.items():
            field_path = (*field_prefix, name)
            key = self.settings.rename.get(FIELD_PATH_SEPARATOR.join(field_path), name)
            segments = (*column_prefix, key)
            column = column_name(segments)
            done = self._pii_for(place.table, column)
            if done is PiiTreatment.DROP:
                continue
            if done is PiiTreatment.HASH:
                row[key] = None if self._learning else hash_value(self._salt, value)
                continue
            if done is not None and not self._learning:
                value = treat_value(done, value, self._salt)
            key += self._variant_suffix(place.table, column)
            leaf = (
                opaque
                or not isinstance(value, (dict, list))
                or self.settings.pin_for(place.table, column) is not None
                or place.level >= self.settings.max_depth
            )
            if leaf:
                if done is None:
                    self._observe(place.table, column, value)
                row[key] = value
            elif isinstance(value, dict):
                row[key] = self._row(place, value, segments, field_path)
            else:
                row[key] = self._items(place, column, field_path, value)
        return row

    def _items(
        self, parent: "_Place", column: str, field_path: tuple[str, ...], items: list[Any]
    ) -> list[dict[str, Any]]:
        child_columns = (*parent.child_columns, column)
        child = child_table_name(self.settings.table, child_columns)
        self._child_columns[child] = child_columns
        rows = []
        for position, item in enumerate(items):
            place = _Place(
                child,
                child_columns,
                parent.level + 1,
                parent.parent_id,
                (*parent.positions, position),
            )
            keys = self._keys(place)
            self._row_seen(child)
            if isinstance(item, dict):
                rows.append({**keys, **self._row(place, item, (), field_path)})
            else:
                wrapped = {SCALAR_ITEM_COLUMN: item}
                opaque = isinstance(item, list)
                rows.append({**keys, **self._row(place, wrapped, (), field_path, opaque)})
        return rows

    def _row_seen(self, table: str) -> None:
        sample = self._samples.get(table)
        if sample is not None:
            sample.row_seen()

    def _observe(self, table: str, column: str, value: Any) -> None:
        sample = self._samples.get(table)
        if sample is not None:
            sample.observe(column, value)

    def _keys(self, place: "_Place") -> dict[str, Any]:
        keys: dict[str, Any] = {PARENT_ID_COLUMN: place.parent_id}
        if place.table not in self.settings.child_keys:
            for level, position in enumerate(place.positions, start=1):
                keys[POSITION_COLUMN.format(level=level)] = position
        return keys

    def _variant_suffix(self, table: str, column: str) -> str:
        variant = self._variants.get(table, {}).get(column)
        return "" if variant is None else variant[len(column) :]


def pii_key(main: str, table: str, column: str) -> str:
    """How a pii: setting names a column: `email` in the main table, `orders__items.sku` below."""
    if table == main:
        return column
    return f"{table}{PIN_TABLE_SEPARATOR}{column}"


def _root_key_hint() -> dict[str, Any]:
    # Nullable: a Child table that a Full Refresh built already has rows, and DuckDB cannot add
    # a NOT NULL column to it.
    return {"name": ROOT_KEY, "data_type": "text", "nullable": True, "root_key": True}


@dataclass(frozen=True)
class _Place:
    table: str
    child_columns: tuple[str, ...]
    level: int
    parent_id: Any
    positions: tuple[int, ...]
