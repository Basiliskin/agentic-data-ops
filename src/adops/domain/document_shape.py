"""How a MongoDB document becomes Warehouse rows, worked out over type tags, never values."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType

type Shape = str | Mapping[str, Shape] | list[Shape]
type Outline = Mapping[str, Shape]

OBJECTID = "objectid"
STRING = "string"
INT32 = "int32"
INT64 = "int64"
DOUBLE = "double"
DECIMAL128 = "decimal128"
BOOL = "bool"
DATE = "date"
NULL = "null"
JSON = "json"
OBJECT = "object"
LIST = "list"

TYPE_TAGS = (OBJECTID, STRING, INT32, INT64, DOUBLE, DECIMAL128, BOOL, DATE, NULL)

TEXT = "text"
BIGINT = "bigint"
DOUBLE_PRECISION = "double precision"
NUMERIC = "numeric"
BOOLEAN = "boolean"
TIMESTAMP = "timestamp"

WAREHOUSE_TYPES: Mapping[str, str] = MappingProxyType(
    {
        OBJECTID: TEXT,
        STRING: TEXT,
        INT32: BIGINT,
        INT64: BIGINT,
        DOUBLE: DOUBLE_PRECISION,
        DECIMAL128: NUMERIC,
        BOOL: BOOLEAN,
        DATE: TIMESTAMP,
        JSON: JSON,
    }
)
DOCUMENT_TYPES = frozenset(WAREHOUSE_TYPES.values())

_SCALAR_TAGS = frozenset(TYPE_TAGS) | {JSON}
_PIN_FITS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        TEXT: frozenset({OBJECTID, STRING}),
        BIGINT: frozenset({INT32, INT64}),
        DOUBLE_PRECISION: frozenset({INT32, INT64, DOUBLE}),
        NUMERIC: frozenset({INT32, INT64, DOUBLE, DECIMAL128}),
        BOOLEAN: frozenset({BOOL}),
        TIMESTAMP: frozenset({DATE}),
        JSON: _SCALAR_TAGS | {OBJECT, LIST},
    }
)

DEFAULT_MAX_DEPTH = 2
PARENT_ID_COLUMN = "_adops_parent_id"
POSITION_COLUMN = "_adops_position_{level}"
SCALAR_ITEM_COLUMN = "value"
CHILD_KEY_PATH = "(Child key)"
TABLE_SEPARATOR = "__"
PIN_TABLE_SEPARATOR = "."
FIELD_PATH_SEPARATOR = "."

_OBJECTID_HEX = re.compile(r"[0-9a-f]{24}")


class CollectionKind(StrEnum):
    NORMAL = "normal"
    VIEW = "view"
    TIME_SERIES = "timeseries"
    CAPPED = "capped"


def warehouse_type(tag: str) -> str | None:
    """The Warehouse type a tag loads as; None for null, which says nothing about the type."""
    if tag == NULL:
        return None
    if tag not in WAREHOUSE_TYPES:
        raise ValueError(f"unknown document type tag {tag!r}")
    return WAREHOUSE_TYPES[tag]


def pin_fits(pinned: str, tag: str) -> bool:
    """Whether a value with this tag (or `object` / `list`) can load into a pinned column."""
    return tag == NULL or tag in _PIN_FITS[pinned]


_REDUCE_ALPHABET = str.maketrans("+-*@|", "x_xal")
_NON_ALPHANUMERIC = re.compile(r"[^a-zA-Z\d_]+")
_BREAK_BEFORE_WORD = re.compile("([^_])([A-Z][a-z]+)")
_BREAK_BEFORE_CAPITAL = re.compile("([a-z0-9])([A-Z])")
_LEADING_DIGITS = re.compile(r"^\d+")
_UNDERSCORES = re.compile("__+")


def snake_case(name: str) -> str:
    """The name dlt's snake_case naming gives one identifier (dlt cannot be imported here)."""
    text = _NON_ALPHANUMERIC.sub("_", name.strip().translate(_REDUCE_ALPHABET))
    text = _BREAK_BEFORE_WORD.sub(r"\1_\2", text)
    text = _BREAK_BEFORE_CAPITAL.sub(r"\1_\2", text).lower()
    if _LEADING_DIGITS.match(text):
        text = "_" + text
    stripped = text.rstrip("_")
    text = stripped + "x" * (len(text) - len(stripped))
    return _UNDERSCORES.sub("_", text)


def column_name(segments: tuple[str, ...]) -> str:
    return TABLE_SEPARATOR.join(snake_case(segment) for segment in segments)


def child_table_name(table: str, columns: tuple[str, ...]) -> str:
    """`orders` + (`items`, `options`) -> `orders__items__options`; columns are already named."""
    return TABLE_SEPARATOR.join((snake_case(table), *columns))


def is_child_table(name: str, table: str) -> bool:
    prefix = snake_case(table) + TABLE_SEPARATOR
    if not name.startswith(prefix):
        return False
    return all(name[len(prefix) :].split(TABLE_SEPARATOR))


def document_label(id_tag: str, id_hex: str | None, index: int) -> str:
    """How messages name a document: only an ObjectId `_id` is safe to show."""
    if id_tag == OBJECTID and id_hex is not None and _OBJECTID_HEX.fullmatch(id_hex):
        return f"_id {id_hex}"
    return f"document #{index} in this run"


@dataclass(frozen=True)
class DocumentSettings:
    """A collection's flattening settings; pin types are already in DOCUMENT_TYPES.

    `rename` keys are field paths joined by dots (`customer.userName`, `items.skuCode`);
    `pins` keys are a main-table column or `<child table>.<column>`.
    """

    table: str
    rename: Mapping[str, str] = field(default_factory=dict)
    pins: Mapping[str, str] = field(default_factory=dict)
    max_depth: int = DEFAULT_MAX_DEPTH
    child_keys: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def pin_for(self, table: str, column: str) -> str | None:
        if table == self.table:
            return self.pins.get(column)
        return self.pins.get(f"{table}{PIN_TABLE_SEPARATOR}{column}")


@dataclass(frozen=True)
class TableFacts:
    """One main or Child table as measured: `rows` is documents or list items read."""

    rows: int
    column_types: Mapping[str, str]
    presence: Mapping[str, int]
    mixed_types: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class Misfit:
    table: str
    column: str
    pinned: str
    tag: str
    label: str
    rows: int


@dataclass(frozen=True)
class Collision:
    table: str
    column: str
    field_paths: tuple[str, ...]


@dataclass(frozen=True)
class DocumentFacts:
    """The flattened shape of every document one Sync read, before anything is written."""

    table: str
    kind: CollectionKind
    tables: Mapping[str, TableFacts]
    misfits: tuple[Misfit, ...] = ()
    collisions: tuple[Collision, ...] = ()

    @property
    def documents_read(self) -> int:
        return self.tables[self.table].rows

    @property
    def child_tables(self) -> tuple[str, ...]:
        return tuple(sorted(name for name in self.tables if name != self.table))

    def list_items_read(self, child: str) -> int:
        child_facts = self.tables.get(child)
        return 0 if child_facts is None else child_facts.rows


@dataclass(frozen=True)
class ChildLoadFacts:
    """What one Child table looks like in the Warehouse after a load."""

    rows_written: int
    duplicate_keys: int
    null_keys: int


class _TableTally:
    def __init__(self) -> None:
        self.rows = 0
        self.presence: dict[str, int] = defaultdict(int)
        self.types: dict[str, list[str]] = defaultdict(list)
        self.paths: dict[str, list[str]] = defaultdict(list)

    def add_row(self, row: Mapping[str, list[tuple[str, str | None]]]) -> None:
        self.rows += 1
        for column, entries in row.items():
            self.presence[column] += 1
            for path, kind in entries:
                if path not in self.paths[column]:
                    self.paths[column].append(path)
                if kind is not None and kind not in self.types[column]:
                    self.types[column].append(kind)

    def facts(self) -> TableFacts:
        return TableFacts(
            rows=self.rows,
            column_types=MappingProxyType(
                {column: kinds[0] for column, kinds in self.types.items() if kinds}
            ),
            presence=MappingProxyType(dict(self.presence)),
            mixed_types=MappingProxyType(
                {c: tuple(sorted(kinds)) for c, kinds in self.types.items() if len(kinds) > 1}
            ),
        )


type _Row = dict[str, list[tuple[str, str | None]]]


class DocumentTally:
    """Adds up the flattened shape of documents one by one, then reports DocumentFacts."""

    def __init__(self, settings: DocumentSettings) -> None:
        self._settings = settings
        self._tables: dict[str, _TableTally] = {settings.table: _TableTally()}
        self._misfits: dict[tuple[str, str], list[Misfit]] = {}

    def add(self, outline: Outline, label: str) -> None:
        root_id = outline.get("_id", NULL)
        parent_id_type = warehouse_type(root_id) if isinstance(root_id, str) else JSON
        root = _Walk(self._settings.table, (), 0, label, parent_id_type, ())
        self._add_row(root, outline, {}, ())

    def facts(self, kind: CollectionKind) -> DocumentFacts:
        return DocumentFacts(
            table=self._settings.table,
            kind=kind,
            tables=MappingProxyType({name: t.facts() for name, t in self._tables.items()}),
            misfits=tuple(
                Misfit(m[0].table, m[0].column, m[0].pinned, m[0].tag, m[0].label, len(m))
                for _key, m in sorted(self._misfits.items())
            ),
            collisions=tuple(
                Collision(name, column, tuple(paths))
                for name, tally in sorted(self._tables.items())
                for column, paths in sorted(tally.paths.items())
                if len(paths) > 1
            ),
        )

    def _add_row(
        self,
        context: _Walk,
        outline: Outline,
        keys: Mapping[str, str | None],
        field_prefix: tuple[str, ...],
    ) -> None:
        row: _Row = defaultdict(list)
        for key_column, key_type in keys.items():
            row[key_column].append((CHILD_KEY_PATH, key_type))
        self._flatten(context, outline, (), field_prefix, row)
        self._tables.setdefault(context.table, _TableTally()).add_row(row)

    def _flatten(
        self,
        context: _Walk,
        outline: Outline,
        column_prefix: tuple[str, ...],
        field_prefix: tuple[str, ...],
        row: _Row,
    ) -> None:
        for name, shape in outline.items():
            field_path = (*field_prefix, name)
            dotted = FIELD_PATH_SEPARATOR.join(field_path)
            segments = (*column_prefix, self._settings.rename.get(dotted, name))
            column = column_name(segments)
            pinned = self._settings.pin_for(context.table, column)
            if pinned is not None:
                self._place_pinned(context, column, dotted, pinned, _tag_of(shape), row)
            elif isinstance(shape, str):
                row[column].append((dotted, warehouse_type(shape)))
            elif context.level >= self._settings.max_depth:
                row[column].append((dotted, JSON))
            elif isinstance(shape, Mapping):
                self._flatten(context, shape, segments, field_path, row)
            else:
                self._add_child(context, column, field_path, shape)

    def _place_pinned(
        self, context: _Walk, column: str, dotted: str, pinned: str, tag: str, row: _Row
    ) -> None:
        row[column].append((dotted, pinned))
        if not pin_fits(pinned, tag):
            misfit = Misfit(context.table, column, pinned, tag, context.label, 1)
            self._misfits.setdefault((context.table, column), []).append(misfit)

    def _add_child(
        self, parent: _Walk, column: str, field_path: tuple[str, ...], items: list[Shape]
    ) -> None:
        child_columns = (*parent.child_columns, column)
        child = child_table_name(self._settings.table, child_columns)
        for position, item in enumerate(items):
            context = _Walk(
                table=child,
                child_columns=child_columns,
                level=parent.level + 1,
                label=parent.label,
                parent_id_type=parent.parent_id_type,
                positions=(*parent.positions, position),
            )
            keys = self._child_keys(child, context.parent_id_type, len(context.positions))
            if isinstance(item, Mapping):
                outline: Outline = item
            else:
                outline = {SCALAR_ITEM_COLUMN: JSON if isinstance(item, list) else item}
            self._add_row(context, outline, keys, field_path)

    def _child_keys(
        self, child: str, parent_id_type: str | None, depth: int
    ) -> dict[str, str | None]:
        keys: dict[str, str | None] = {PARENT_ID_COLUMN: parent_id_type}
        if child not in self._settings.child_keys:
            for level in range(1, depth + 1):
                keys[POSITION_COLUMN.format(level=level)] = BIGINT
        return keys


@dataclass(frozen=True)
class _Walk:
    table: str
    child_columns: tuple[str, ...]
    level: int
    label: str
    parent_id_type: str | None
    positions: tuple[int, ...]


def _tag_of(shape: Shape) -> str:
    if isinstance(shape, str):
        return shape
    return OBJECT if isinstance(shape, Mapping) else LIST
