"""Seeding SQL for SQL Server; mysql.py has the same functions for MySQL and MariaDB."""

DEFAULT_PORT = 1433
INTEGER_TYPE = "integer"
RETYPED_TYPE = "varchar(20)"


def create_database(name: str) -> list[str]:
    return [f"CREATE DATABASE [{name}]"]


def drop_database(name: str) -> list[str]:
    return [
        f"IF DB_ID('{name}') IS NOT NULL"
        f" ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE",
        f"DROP DATABASE IF EXISTS [{name}]",
    ]


def create_tables() -> list[str]:
    return [
        "CREATE TABLE customers (id INT PRIMARY KEY, email VARCHAR(100) NOT NULL)",
        "INSERT INTO customers VALUES (1, 'a@x'), (2, 'b@x'), (3, 'c@x')",
        "CREATE TABLE orders (id INT PRIMARY KEY, updated_at DATETIME2(0) NOT NULL, amount INT)",
        "INSERT INTO orders VALUES"
        " (1, '2026-01-01 10:00:00', 10), (2, '2026-01-02 10:00:00', 20),"
        " (3, '2026-01-03 10:00:00', 30)",
    ]


def insert_orders(*rows: tuple[int, str, int]) -> list[str]:
    values = ", ".join(f"({id_}, '{updated_at}', {amount})" for id_, updated_at, amount in rows)
    return [f"INSERT INTO orders VALUES {values}"]


def drop_column(table: str, column: str) -> list[str]:
    return [f"ALTER TABLE {table} DROP COLUMN {column}"]


def retype_column(table: str, column: str) -> list[str]:
    return [f"ALTER TABLE {table} ALTER COLUMN {column} VARCHAR(20)"]


def truncate(table: str) -> list[str]:
    return [f"TRUNCATE TABLE {table}"]
