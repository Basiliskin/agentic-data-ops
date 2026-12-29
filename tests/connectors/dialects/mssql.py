"""Seeding for SQL Server; mysql.py has the same operations for MySQL and MariaDB."""

import re

import sqlalchemy as sa
from dialects.sql import (
    INTEGER_TYPE,
    ORDERS,
    PRIMARY_KEY,
    RETYPED_TYPE,
    create_cursor_index,
    delete_row,
    drop_column,
    execute,
    insert_orders,
    recorded_changed_row_counts,
    source_block,
    source_secrets,
    truncate,
    unreachable,
)
from dialects.sql import add_text_column as _add_text_column
from dialects.sql import admin_connection as _admin_connection

from adops.application.ports import ResolvedConnection
from adops.infrastructure.warehouse_connections import source_engine

__all__ = [
    "INTEGER_TYPE",
    "ORDERS",
    "PRIMARY_KEY",
    "RETYPED_TYPE",
    "create_cursor_index",
    "delete_row",
    "drop_column",
    "insert_orders",
    "recorded_changed_row_counts",
    "source_block",
    "source_secrets",
    "truncate",
    "unreachable",
]

# One column of every common type, with a value for it.
EVERY_TYPE = {
    "tiny": ("TINYINT", "7"),
    "small": ("SMALLINT", "300"),
    "whole": ("INT", "70000"),
    "big": ("BIGINT", "4000000000000001"),
    "flag": ("BIT", "1"),
    "price": ("DECIMAL(10,2)", "12345678.91"),
    "exact": ("NUMERIC(30,12)", "123456789.123456789012"),
    "paid": ("MONEY", "12.3456"),
    "paid_small": ("SMALLMONEY", "1.25"),
    "ratio": ("REAL", "0.5"),
    "wide_ratio": ("FLOAT", "0.1"),
    "code": ("CHAR(5)", "'abc'"),
    "label": ("VARCHAR(20)", "'label'"),
    "body": ("VARCHAR(MAX)", "'body'"),
    "long_body": ("NVARCHAR(MAX)", "N'long body'"),
    "identifier": ("UNIQUEIDENTIFIER", "'6f9619ff-8b86-d011-b42d-00cf4fc964ff'"),
    "raw": ("VARBINARY(10)", "0x010203"),
    "day": ("DATE", "'2026-01-02'"),
    "at_time": ("TIME", "'10:11:12'"),
    "at_moment": ("DATETIME", "'2026-01-02 10:11:12'"),
    "at_micro": ("DATETIME2", "'2026-01-02 10:11:12.123456'"),
    "at_minute": ("SMALLDATETIME", "'2026-01-02 10:11:00'"),
    "at_offset": ("DATETIMEOFFSET", "'2026-01-02 10:11:12 +02:00'"),
}


def admin_connection(dsn: str) -> ResolvedConnection:
    return _admin_connection(dsn, "mssql", 1433)


def create_database(admin: ResolvedConnection, name: str) -> None:
    execute(admin, [f"CREATE DATABASE [{name}]"])


def drop_database(admin: ResolvedConnection, name: str) -> None:
    execute(
        admin,
        [
            f"IF DB_ID('{name}') IS NOT NULL"
            f" ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE",
            f"DROP DATABASE IF EXISTS [{name}]",
        ],
    )


def create_tables(connection: ResolvedConnection) -> None:
    execute(
        connection,
        [
            "CREATE TABLE customers (id INT PRIMARY KEY, email VARCHAR(100) NOT NULL)",
            "INSERT INTO customers VALUES (1, 'a@x'), (2, 'b@x'), (3, 'c@x')",
            "CREATE TABLE orders"
            " (id INT PRIMARY KEY, updated_at DATETIME2(0) NOT NULL, amount INT)",
            "INSERT INTO orders VALUES"
            " (1, '2026-01-01 10:00:00', 10), (2, '2026-01-02 10:00:00', 20),"
            " (3, '2026-01-03 10:00:00', 30)",
        ],
    )


def add_text_column(connection: ResolvedConnection, table: str, column: str) -> None:
    _add_text_column(connection, table, column, "VARCHAR(MAX)")


def refresh_statistics(connection: ResolvedConnection, table: str) -> None:
    """Size checks read statistics, which the server otherwise refreshes when it chooses."""
    execute(connection, [f"UPDATE STATISTICS {table}"])


def create_unusable_cursor_index(connection: ResolvedConnection, kind: str) -> None:
    conditions = {"filtered": "amount > 0"}
    execute(connection, [f"CREATE INDEX ix_{kind} ON orders (updated_at) WHERE {conditions[kind]}"])


def create_not_null_cursor_index(connection: ResolvedConnection, name: str) -> None:
    execute(
        connection,
        [
            "ALTER TABLE orders ALTER COLUMN updated_at DATETIME2(0) NULL",
            f"CREATE INDEX {name} ON orders (updated_at) WHERE updated_at IS NOT NULL",
        ],
    )


def indexes_of_changed_row_counts(connection: ResolvedConnection) -> set[str]:
    """Indexes the server's cached plans used to count orders at or past a cursor."""
    plans = sa.text(
        "SELECT CAST(p.query_plan AS NVARCHAR(MAX)) FROM sys.dm_exec_cached_plans c"
        " CROSS APPLY sys.dm_exec_sql_text(c.plan_handle) t"
        " CROSS APPLY sys.dm_exec_query_plan(c.plan_handle) p"
        " WHERE t.text LIKE '%count(%orders%updated_at%' AND t.text NOT LIKE '%dm_exec%'"
        " AND p.dbid = DB_ID()"
    )
    engine = source_engine(connection.kind, connection)
    try:
        with engine.connect() as session:
            found = [plan for plan in session.execute(plans).scalars() if plan]
    finally:
        engine.dispose()
    return {name for plan in found for name in re.findall(r' Index="\[([^"]+)\]"', plan)}


def retype_column(connection: ResolvedConnection, table: str, column: str) -> None:
    change_type(connection, table, column, "VARCHAR(20)")


def change_type(connection: ResolvedConnection, table: str, column: str, new_type: str) -> None:
    execute(connection, [f"ALTER TABLE {table} ALTER COLUMN {column} {new_type}"])
