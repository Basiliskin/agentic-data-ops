"""Finding, dropping and reading the column types of raw tables by what the Warehouse holds.

A table a Swap created is missing from dlt's stored schema, so dlt can neither list nor drop it.
"""

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Self

from dlt.common.arithmetics import DEFAULT_NUMERIC_PRECISION, DEFAULT_NUMERIC_SCALE
from dlt.destinations.sql_client import SqlClientBase

from adops.domain.document_shape import TABLE_SEPARATOR
from adops.infrastructure.warehouse_connections import loaded_table_name

PARENT_ID = "_dlt_parent_id"
DECIMAL = "decimal"
WEI = "wei"

_TABLES = (
    "SELECT table_name FROM information_schema.tables "
    "WHERE table_catalog = current_database() AND table_schema = %s AND table_type = 'BASE TABLE'"
)
_LINKED_TABLES = (
    "SELECT table_name FROM information_schema.columns "
    "WHERE table_catalog = current_database() AND table_schema = %s AND column_name = %s"
)
_COLUMNS = (
    "SELECT table_name, column_name, data_type, numeric_precision, numeric_scale "
    "FROM information_schema.columns "
    "WHERE table_catalog = current_database() AND table_schema = %s"
)
_TYPE_SIZE = re.compile(r"\s*\(.*\)")
# Postgres has it beside jsonb, and dlt's type table lists only jsonb.
_POSTGRES_JSON = "json"


@dataclass(frozen=True)
class ColumnType:
    """dlt's name of a column type; only a decimal carries its size, when it declares one."""

    kind: str
    precision: int | None = None
    scale: int | None = None

    @classmethod
    def of(cls, hint: Mapping[str, Any]) -> Self | None:
        """The type a dlt column hint declares; None when it declares none."""
        kind = hint.get("data_type")
        if kind is None:
            return None
        if kind not in (DECIMAL, WEI):
            return cls(kind)
        return cls(DECIMAL, hint.get("precision"), hint.get("scale"))

    def holds(self, other: "ColumnType") -> bool:
        """Whether values of `other` load into this type; a size left open always fits."""
        if self.kind != other.kind:
            return False
        if None in (self.precision, self.scale, other.precision, other.scale):
            return True
        return other.scale <= self.scale and (
            other.precision - other.scale <= self.precision - self.scale
        )

    def hint(self, column: str) -> dict[str, Any]:
        sizes = {"precision": self.precision, "scale": self.scale}
        declared = {name: size for name, size in sizes.items() if size is not None}
        return {"name": column, "data_type": self.kind, "nullable": True, **declared}

    def __str__(self) -> str:
        return self.kind if self.scale is None else f"{self.kind}({self.precision},{self.scale})"


DEFAULT_DECIMAL = ColumnType(DECIMAL, DEFAULT_NUMERIC_PRECISION, DEFAULT_NUMERIC_SCALE)


def visible_types(
    client: SqlClientBase[Any], tables: Collection[str]
) -> dict[str, dict[str, ColumnType]]:
    """The column types `tables` have in the client's dataset, by loaded table and column name.

    A column of a type dlt does not know is left out: dlt itself would call it text.
    """
    known = {_POSTGRES_JSON: "json", **client.capabilities.get_type_mapper().dbt_to_sct}
    found: dict[str, dict[str, ColumnType]] = {}
    for table, column, data_type, precision, scale in client.execute_sql(
        _COLUMNS, client.dataset_name
    ):
        kind = known.get(_TYPE_SIZE.sub("", data_type))
        if table in tables and kind is not None:
            hint = {"data_type": kind, "precision": precision, "scale": scale}
            found.setdefault(table, {})[column] = ColumnType.of(hint)
    return found


def child_tables(client: SqlClientBase[Any], table: str) -> frozenset[str]:
    """The Child tables of `table` in the client's dataset, at every depth.

    A matching table without `_dlt_parent_id` is a main table of its own, such as a separately
    synced `orders__items`, so neither it nor its Child tables belong to `table`.
    """
    present = _names(client, _TABLES, client.dataset_name)
    linked = _names(client, _LINKED_TABLES, client.dataset_name, PARENT_ID)
    prefix = loaded_table_name(table) + TABLE_SEPARATOR
    matching = {name for name in present if name.startswith(prefix)}
    other_mains = tuple(name + TABLE_SEPARATOR for name in matching - linked)
    return frozenset(name for name in matching & linked if not name.startswith(other_mains))


def drop_loaded_table(client: SqlClientBase[Any], table: str) -> None:
    """Drop `table` and its Child tables; whatever is not there is left out."""
    family = {loaded_table_name(table), *child_tables(client, table)}
    client.drop_tables(*sorted(family & _names(client, _TABLES, client.dataset_name)))


def _names(client: SqlClientBase[Any], query: str, *values: str) -> set[str]:
    return {name for (name,) in client.execute_sql(query, *values)}
