"""Seeding for SQL Server; mysql.py has the same operations for MySQL and MariaDB."""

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
    source_block,
    source_secrets,
    truncate,
    unreachable,
)
from dialects.sql import add_text_column as _add_text_column
from dialects.sql import admin_connection as _admin_connection

from adops.application.ports import ResolvedConnection

__all__ = [
    "INTEGER_TYPE",
    "ORDERS",
    "PRIMARY_KEY",
    "RETYPED_TYPE",
    "create_cursor_index",
    "delete_row",
    "drop_column",
    "insert_orders",
    "source_block",
    "source_secrets",
    "truncate",
    "unreachable",
]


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


def retype_column(connection: ResolvedConnection, table: str, column: str) -> None:
    execute(connection, [f"ALTER TABLE {table} ALTER COLUMN {column} VARCHAR(20)"])
