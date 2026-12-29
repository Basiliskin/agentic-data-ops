"""Seeding for MySQL and MariaDB; mssql.py has the same operations for SQL Server."""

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
    "medium": ("MEDIUMINT", "70000"),
    "whole": ("INT UNSIGNED", "3000000000"),
    "big": ("BIGINT", "4000000000000001"),
    "flag": ("TINYINT(1)", "1"),
    "price": ("DECIMAL(10,2)", "12345678.91"),
    "exact": ("DECIMAL(30,12)", "123456789.123456789012"),
    "ratio": ("FLOAT", "0.5"),
    "wide_ratio": ("DOUBLE", "0.1"),
    "code": ("CHAR(5)", "'abc'"),
    "label": ("VARCHAR(20)", "'label'"),
    "body": ("TEXT", "'body'"),
    "long_body": ("LONGTEXT", "'long body'"),
    "document": ("JSON", "'{\"a\": 1}'"),
    "choice": ("ENUM('a','b')", "'a'"),
    "raw": ("VARBINARY(10)", "'raw'"),
    "day": ("DATE", "'2026-01-02'"),
    "at_time": ("TIME", "'10:11:12'"),
    "at_moment": ("DATETIME", "'2026-01-02 10:11:12'"),
    "at_micro": ("DATETIME(6)", "'2026-01-02 10:11:12.123456'"),
    "stamped": ("TIMESTAMP NULL", "'2026-01-02 10:11:12'"),
}


def admin_connection(dsn: str) -> ResolvedConnection:
    return _admin_connection(dsn, "mysql", 3306)


def create_database(admin: ResolvedConnection, name: str) -> None:
    execute(admin, [f"CREATE DATABASE `{name}`"])


def drop_database(admin: ResolvedConnection, name: str) -> None:
    execute(admin, [f"DROP DATABASE IF EXISTS `{name}`"])


def create_tables(connection: ResolvedConnection) -> None:
    execute(
        connection,
        [
            "CREATE TABLE customers (id INT PRIMARY KEY, email VARCHAR(100) NOT NULL)",
            "INSERT INTO customers VALUES (1, 'a@x'), (2, 'b@x'), (3, 'c@x')",
            "CREATE TABLE orders (id INT PRIMARY KEY, updated_at DATETIME NOT NULL, amount INT)",
            "INSERT INTO orders VALUES"
            " (1, '2026-01-01 10:00:00', 10), (2, '2026-01-02 10:00:00', 20),"
            " (3, '2026-01-03 10:00:00', 30)",
        ],
    )


def add_text_column(connection: ResolvedConnection, table: str, column: str) -> None:
    _add_text_column(connection, table, column, "TEXT")


def refresh_statistics(connection: ResolvedConnection, table: str) -> None:
    """Size checks read statistics, which the server otherwise refreshes when it chooses."""
    execute(connection, [f"ANALYZE TABLE {table}"])


def retype_column(connection: ResolvedConnection, table: str, column: str) -> None:
    change_type(connection, table, column, "VARCHAR(20)")


def change_type(connection: ResolvedConnection, table: str, column: str, new_type: str) -> None:
    execute(connection, [f"ALTER TABLE {table} MODIFY {column} {new_type}"])
