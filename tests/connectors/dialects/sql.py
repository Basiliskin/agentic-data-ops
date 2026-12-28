"""What MySQL, MariaDB and SQL Server seed and describe the same way; each runs its own SQL."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

import sqlalchemy as sa

from adops.application.ports import ResolvedConnection
from adops.infrastructure.warehouse_connections import source_engine

PRIMARY_KEY = "id"
INTEGER_TYPE = "integer"
RETYPED_TYPE = "varchar(20)"
PASSWORD_ENV = "SHOP_PASSWORD"
ORDERS = {"name": "orders", "mode": "incremental", "primary_key": "id", "cursor": "updated_at"}


def admin_connection(dsn: str, kind: str, default_port: int) -> ResolvedConnection:
    url = sa.make_url(dsn)
    return ResolvedConnection(
        host=url.host or "localhost",
        port=url.port or default_port,
        database=url.database or "",
        user=url.username or "",
        password=url.password or "",
        kind=kind,
    )


def execute(connection: ResolvedConnection, statements: list[str]) -> None:
    engine = source_engine(connection.kind, connection)
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as session:
            for statement in statements:
                session.exec_driver_sql(statement)
    finally:
        engine.dispose()


@contextmanager
def recorded_sql() -> Iterator[list[str]]:
    """Every statement any engine sends inside the block, on one line each."""
    sent: list[str] = []

    def record(_connection: Any, _cursor: Any, statement: str, *_: Any) -> None:
        sent.append(" ".join(statement.split()))

    sa.event.listen(sa.Engine, "before_cursor_execute", record)
    try:
        yield sent
    finally:
        sa.event.remove(sa.Engine, "before_cursor_execute", record)


@contextmanager
def recorded_changed_row_counts(connection: ResolvedConnection) -> Iterator[list[str]]:
    """The counts of orders at or past a cursor sent inside the block, filled in as it ends."""
    counts: list[str] = []
    with recorded_sql() as sent:
        yield counts
    counts += [sql for sql in sent if "count(" in sql.lower() and "FROM orders WHERE" in sql]


def delete_row(connection: ResolvedConnection, table: str, id_: int) -> None:
    execute(connection, [f"DELETE FROM {table} WHERE id = {id_}"])


def truncate(connection: ResolvedConnection, table: str) -> None:
    execute(connection, [f"TRUNCATE TABLE {table}"])


def insert_orders(connection: ResolvedConnection, *rows: tuple[int, str, int]) -> None:
    values = ", ".join(f"({id_}, '{updated_at}', {amount})" for id_, updated_at, amount in rows)
    execute(connection, [f"INSERT INTO orders VALUES {values}"])


def create_cursor_index(connection: ResolvedConnection, table: str, column: str) -> None:
    execute(connection, [f"CREATE INDEX ix_{table}_{column} ON {table} ({column})"])


def add_text_column(
    connection: ResolvedConnection, table: str, column: str, text_type: str
) -> None:
    execute(
        connection,
        [
            f"ALTER TABLE {table} ADD {column} {text_type}",
            f"UPDATE {table} SET {column} = CONCAT('note ', id)",
        ],
    )


def drop_column(connection: ResolvedConnection, table: str, column: str) -> None:
    execute(connection, [f"ALTER TABLE {table} DROP COLUMN {column}"])


def source_block(connection: ResolvedConnection) -> dict[str, Any]:
    return {
        "type": connection.kind,
        "host": connection.host,
        "port": connection.port,
        "database": connection.database,
        "user": connection.user,
        "password_env": PASSWORD_ENV,
    }


def source_secrets(connection: ResolvedConnection) -> dict[str, str]:
    return {PASSWORD_ENV: connection.password}


def unreachable(connection: ResolvedConnection, password: str) -> ResolvedConnection:
    return replace(connection, host="127.0.0.1", port=1, password=password)


def create_typed_table(
    connection: ResolvedConnection, table: str, types: dict[str, tuple[str, str]]
) -> None:
    """`table` with an id and one column per entry of `types`; the last row has only an id."""
    declared = ", ".join(f"{column} {kind}" for column, (kind, _) in types.items())
    values = ", ".join(value for _, value in types.values())
    empty = ", ".join("NULL" for _ in types)
    execute(
        connection,
        [
            f"CREATE TABLE {table} (id INT PRIMARY KEY, {declared})",
            f"INSERT INTO {table} VALUES (1, {values}), (2, {values}), (3, {empty})",
        ],
    )
