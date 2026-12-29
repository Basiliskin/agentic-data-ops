"""Size and cursor-index facts about a SQL Source table, read from its own statistics.

Nothing here reads table rows, except the cursor-match count, which runs only when an index led
by the cursor can serve a range filter. A failed statistics query (no permission, a view, a
missing table) gives None for what it would have measured and never an error, so an unmeasured
table is only a warning.
"""

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol

import sqlalchemy as sa

from adops.domain.checks import SyncMode
from adops.domain.heavy_read import HeavyFacts
from adops.domain.pipeline import SyncTable

MSSQL_PAGE_BYTES = 8192
MSSQL_TABLE_ROWS_INDEX_IDS = (0, 1)
POSTGRES_RANGE_METHODS = ("btree", "brin")

type Size = tuple[int | None, int | None]

# Leaf partitions are summed, since a partitioned parent keeps no rows or statistics itself.
# reltuples is -1 until the table is first analyzed or vacuumed.
POSTGRES_SIZE = sa.text(
    """
    WITH target AS (SELECT to_regclass(quote_ident(:table)) AS oid),
    parts AS (
        SELECT relid AS oid FROM pg_partition_tree((SELECT oid FROM target)) WHERE isleaf
        UNION
        SELECT oid FROM target
    )
    SELECT count(*), sum(c.reltuples), sum(pg_total_relation_size(c.oid)), bool_or(c.reltuples < 0)
    FROM parts JOIN pg_class c ON c.oid = parts.oid
    WHERE c.relkind IN ('r', 'm')
    """
)
MYSQL_SIZE = sa.text(
    "SELECT table_rows, data_length + index_length FROM information_schema.tables "
    "WHERE table_schema = DATABASE() AND table_name = :table AND table_type = 'BASE TABLE'"
)
MSSQL_SIZE = sa.text(
    "SELECT index_id, row_count, used_page_count FROM sys.dm_db_partition_stats "
    "WHERE object_id = OBJECT_ID(QUOTENAME(:table), 'U')"
)


class Inspector(Protocol):
    def get_pk_constraint(self, table_name: str) -> Any: ...

    def get_indexes(self, table_name: str) -> Any: ...


def measure_table(
    engine: sa.Engine, table: SyncTable, saved_cursor: Any, rewind_start: Any = None
) -> HeavyFacts:
    """`rewind_start`, for a backfill, replaces the saved cursor as the cursor-match bound."""
    saved = saved_cursor is not None
    try:
        connection = engine.connect()
    except sa.exc.SQLAlchemyError:
        return HeavyFacts(saved_cursor=saved)
    with connection:
        bound = saved_cursor if rewind_start is None else rewind_start
        return table_facts(connection, sa.inspect(connection), table, saved, bound)


def table_facts(
    connection: sa.Connection,
    inspector: Inspector,
    table: SyncTable,
    saved: bool,
    bound: Any,
) -> HeavyFacts:
    rows, size = _attempt(connection, lambda: table_size(connection, table.name), (None, None))
    if table.mode is not SyncMode.INCREMENTAL or table.cursor is None:
        return HeavyFacts(rows, size, saved_cursor=saved)
    cursor = table.cursor
    indexed = _attempt(connection, lambda: cursor_indexed(inspector, table.name, cursor), None)
    matches = None
    if indexed and bound is not None:
        matches = _attempt(
            connection, lambda: cursor_match_rows(connection, table.name, cursor, bound), None
        )
    return HeavyFacts(rows, size, indexed, saved, matches)


def table_size(connection: sa.Connection, table: str) -> Size:
    measure = SIZE_QUERIES.get(connection.dialect.name)
    return (None, None) if measure is None else measure(connection, table)


def _postgres_size(connection: sa.Connection, table: str) -> Size:
    relations, rows, size, unanalyzed = connection.execute(POSTGRES_SIZE, {"table": table}).one()
    if not relations:
        return None, None
    return (None if unanalyzed else int(rows)), int(size)


def _mysql_size(connection: sa.Connection, table: str) -> Size:
    found = connection.execute(MYSQL_SIZE, {"table": table}).one_or_none()
    if found is None:
        return None, None
    rows, size = found
    return _whole(rows), _whole(size)


def _mssql_size(connection: sa.Connection, table: str) -> Size:
    partitions = connection.execute(MSSQL_SIZE, {"table": table}).fetchall()
    if not partitions:
        return None, None
    # Every index has its own partition rows; only the heap or clustered index holds the table.
    rows = sum(count for index_id, count, _ in partitions if index_id in MSSQL_TABLE_ROWS_INDEX_IDS)
    return int(rows), int(sum(pages for _, _, pages in partitions)) * MSSQL_PAGE_BYTES


SIZE_QUERIES: dict[str, Callable[[sa.Connection, str], Size]] = {
    "postgresql": _postgres_size,
    "mysql": _mysql_size,
    "mariadb": _mysql_size,
    "mssql": _mssql_size,
}


def cursor_indexed(inspector: Inspector, table: str, cursor: str) -> bool:
    """Whether an index the cursor leads lets `cursor >= bound` skip the rest of the table."""
    if _leading(inspector.get_pk_constraint(table)["constrained_columns"]) == cursor:
        return True
    return any(
        _leading(index["column_names"]) == cursor
        and _serves_a_range(index.get("dialect_options") or {}, cursor)
        for index in inspector.get_indexes(table)
    )


def _serves_a_range(options: Mapping[str, Any], cursor: str) -> bool:
    """Judged from the options SQLAlchemy reflects; an engine's own keys appear only on it."""
    return (
        options.get("postgresql_using", "btree") in POSTGRES_RANGE_METHODS
        and not options.get("postgresql_invalid")
        # Only operator classes other than the type's default are listed.
        and cursor not in options.get("postgresql_ops", {})
        and not (options.get("mysql_prefix") or options.get("mariadb_prefix"))
        and _is_ordered_on_mssql(options)
        and _holds_every_cursor_value(options, cursor)
    )


def _is_ordered_on_mssql(options: Mapping[str, Any]) -> bool:
    # An ordinary index has mssql_clustered True or False; hash, XML and spatial ones lack the key.
    reflected_by_mssql = any(key.startswith("mssql_") for key in options)
    return not reflected_by_mssql or (
        "mssql_clustered" in options and not options.get("mssql_columnstore")
    )


def _holds_every_cursor_value(options: Mapping[str, Any], cursor: str) -> bool:
    """A partial index does only when its whole condition is that the cursor is not null."""
    postgres_quoted = cursor.replace('"', '""')
    mssql_quoted = cursor.replace("]", "]]")
    return options.get("postgresql_where") in (
        None,
        f"({cursor} IS NOT NULL)",
        f'("{postgres_quoted}" IS NOT NULL)',
    ) and options.get("mssql_where") in (None, f"([{mssql_quoted}] IS NOT NULL)")


def cursor_match_rows(connection: sa.Connection, table: str, cursor: str, bound: Any) -> int:
    """Rows an Incremental read from `bound` reads: it starts at the bound, inclusive."""
    count = (
        sa.select(sa.func.count())
        .select_from(sa.table(table))
        .where(sa.column(cursor) >= sa.bindparam("bound", bound))
    )
    return int(connection.execute(count).scalar_one())


def _leading(columns: Sequence[str | None]) -> str | None:
    return columns[0] if columns else None


def _whole(value: Any) -> int | None:
    return None if value is None else int(value)


def _attempt[T](connection: sa.Connection, read: Callable[[], T], unknown: T) -> T:
    try:
        return read()
    except sa.exc.SQLAlchemyError:
        connection.rollback()
        return unknown
