from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from sql_recorder import recorded_sql

from adops.domain.heavy_read import HeavyFacts
from adops.domain.pipeline import SyncTable
from adops.infrastructure.source_reads import _source_facts
from adops.infrastructure.source_statistics import (
    MSSQL_SIZE,
    MYSQL_SIZE,
    POSTGRES_SIZE,
    cursor_indexed,
    measure_table,
    table_facts,
    table_size,
)
from adops.infrastructure.warehouse_connections import source_engine

SENTINEL = "S3NTINEL-statistics"
LEAKY = f"db.example:5432 password={SENTINEL}"
INCREMENTAL = SyncTable.model_validate(
    {"name": "orders", "mode": "incremental", "primary_key": "id", "cursor": "updated_at"}
)
FULL_REFRESH = SyncTable.model_validate(
    {"name": "orders", "mode": "full_refresh", "primary_key": "id"}
)
SAVED = datetime(2026, 3, 1, tzinfo=UTC)
CURSOR_COUNT = "SELECT count(*) AS count_1 FROM orders WHERE updated_at >= :bound"
SIZE_STATEMENTS = {"postgresql": POSTGRES_SIZE, "mysql": MYSQL_SIZE, "mssql": MSSQL_SIZE}


class Result:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def one(self) -> tuple:
        (row,) = self._rows
        return row

    def one_or_none(self) -> tuple | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple]:
        return list(self._rows)

    def scalar_one(self) -> Any:
        return self.one()[0]


class RecordingConnection:
    """Answers each statement in turn with rows or an error, and keeps what was sent."""

    def __init__(self, dialect: str, *answers: list[tuple] | Exception) -> None:
        self.dialect = SimpleNamespace(name=dialect)
        self.answers = list(answers)
        self.sent: list[tuple[str, Any]] = []
        self.rollbacks = 0

    def execute(self, statement: Any, parameters: Any = None) -> Result:
        self.sent.append((str(statement), parameters))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Result(answer)

    def rollback(self) -> None:
        self.rollbacks += 1

    def counted(self) -> list[str]:
        """Statements that count rows of the Sync table itself, not the catalog."""
        return [text for text, _ in self.sent if "count(" in text.lower() and "FROM orders" in text]


class FakeInspector:
    def __init__(
        self,
        primary_key: list[str] | None = None,
        indexes: list[list[str | None]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.primary_key = primary_key or []
        self.indexes = indexes or []
        self.error = error

    def get_pk_constraint(self, table_name: str) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        return {"constrained_columns": self.primary_key}

    def get_indexes(self, table_name: str) -> list[dict[str, Any]]:
        return [{"column_names": columns} for columns in self.indexes]


def permission_denied() -> sa.exc.DBAPIError:
    return sa.exc.ProgrammingError("SELECT", {}, Exception(f"permission denied {LEAKY}"))


def missing_relation() -> sa.exc.DBAPIError:
    return sa.exc.ProgrammingError(
        "SELECT", {}, Exception(f'relation "orders" does not exist {LEAKY}')
    )


def test_postgres_sums_reltuples_and_total_relation_size_of_every_leaf_partition():
    connection = RecordingConnection("postgresql", [(2, 1_500.0, 98_304, False)])

    assert table_size(connection, "orders") == (1_500, 98_304)
    assert connection.sent == [(str(POSTGRES_SIZE), {"table": "orders"})]
    assert "pg_partition_tree" in str(POSTGRES_SIZE)
    assert "c.relkind IN ('r', 'm')" in str(POSTGRES_SIZE)


def test_postgres_rows_are_unknown_until_every_partition_is_analyzed():
    connection = RecordingConnection("postgresql", [(2, 499.0, 98_304, True)])

    assert table_size(connection, "orders") == (None, 98_304)


def test_postgres_has_no_size_for_a_view_or_a_missing_table():
    connection = RecordingConnection("postgresql", [(0, None, None, None)])

    assert table_size(connection, "orders") == (None, None)


def test_mysql_reads_table_rows_and_data_plus_index_length_of_a_base_table():
    connection = RecordingConnection("mysql", [(2_000_000, 41_000_000_000)])

    assert table_size(connection, "orders") == (2_000_000, 41_000_000_000)
    assert connection.sent == [(str(MYSQL_SIZE), {"table": "orders"})]
    assert "table_type = 'BASE TABLE'" in str(MYSQL_SIZE)


def test_mysql_keeps_a_missing_estimate_unknown():
    connection = RecordingConnection("mysql", [(None, None)])

    assert table_size(connection, "orders") == (None, None)


def test_mysql_has_no_size_for_a_view():
    connection = RecordingConnection("mysql", [])

    assert table_size(connection, "orders") == (None, None)


@pytest.mark.parametrize(
    ("partitions", "rows", "pages"),
    [
        ([(1, 1_000, 10), (2, 1_000, 5), (3, 1_000, 5)], 1_000, 20),
        ([(0, 500, 4), (2, 500, 2)], 500, 6),
        ([(1, 600, 4), (1, 400, 3), (2, 1_000, 2)], 1_000, 9),
    ],
    ids=["clustered-and-two-nonclustered", "heap-and-nonclustered", "two-partitions"],
)
def test_mssql_counts_rows_only_from_the_heap_or_clustered_index(partitions, rows, pages):
    connection = RecordingConnection("mssql", partitions)

    assert table_size(connection, "orders") == (rows, pages * 8192)
    assert connection.sent == [(str(MSSQL_SIZE), {"table": "orders"})]
    assert "OBJECT_ID(QUOTENAME(:table), 'U')" in str(MSSQL_SIZE)


def test_mssql_has_no_size_for_a_view_or_a_missing_table():
    connection = RecordingConnection("mssql", [])

    assert table_size(connection, "orders") == (None, None)


def test_a_dialect_without_known_statistics_sends_nothing():
    connection = RecordingConnection("sqlite")

    assert table_size(connection, "orders") == (None, None)
    assert connection.sent == []


@pytest.mark.parametrize("dialect", sorted(SIZE_STATEMENTS))
@pytest.mark.parametrize("error", [permission_denied, missing_relation])
def test_a_failed_statistics_query_is_an_unknown_size_never_an_error(dialect, error):
    connection = RecordingConnection(dialect, error())

    facts = table_facts(connection, FakeInspector(), FULL_REFRESH, False, None)

    assert facts == HeavyFacts()
    assert connection.rollbacks == 1
    assert SENTINEL not in repr(facts)


@pytest.mark.parametrize(
    ("inspector", "indexed"),
    [
        (FakeInspector(indexes=[["updated_at"]]), True),
        (FakeInspector(indexes=[["updated_at", "customer_id"]]), True),
        (FakeInspector(indexes=[["customer_id", "updated_at"]]), False),
        (FakeInspector(primary_key=["updated_at"]), True),
        (FakeInspector(primary_key=["id", "updated_at"]), False),
        (FakeInspector(primary_key=["id"], indexes=[[None], []]), False),
        (FakeInspector(), False),
    ],
    ids=[
        "single-column-index",
        "first-of-composite",
        "second-of-composite-only",
        "primary-key",
        "second-of-primary-key",
        "expression-and-empty-index",
        "no-index",
    ],
)
def test_the_cursor_is_indexed_only_as_a_primary_key_or_leading_index_column(inspector, indexed):
    assert cursor_indexed(inspector, "orders", "updated_at") is indexed


def test_an_unindexed_cursor_is_never_counted():
    connection = RecordingConnection("postgresql", [(1, 5e6, 10**10, False)])

    facts = table_facts(connection, FakeInspector(primary_key=["id"]), INCREMENTAL, True, SAVED)

    assert facts == HeavyFacts(5_000_000, 10**10, False, True, None)
    assert connection.counted() == []


def test_an_indexed_cursor_counts_rows_from_the_bound_inclusive():
    connection = RecordingConnection("postgresql", [(1, 5e6, 10**10, False)], [(1_234,)])

    facts = table_facts(
        connection, FakeInspector(indexes=[["updated_at"]]), INCREMENTAL, True, SAVED
    )

    assert facts == HeavyFacts(5_000_000, 10**10, True, True, 1_234)
    (count,) = connection.counted()
    assert " ".join(count.split()) == CURSOR_COUNT
    assert connection.sent[-1][1] is None


def test_an_indexed_cursor_without_a_bound_is_not_counted():
    connection = RecordingConnection("postgresql", [(1, 5e6, 10**10, False)])

    facts = table_facts(
        connection, FakeInspector(indexes=[["updated_at"]]), INCREMENTAL, False, None
    )

    assert facts == HeavyFacts(5_000_000, 10**10, True, False, None)
    assert connection.counted() == []


def test_a_full_refresh_table_is_only_sized():
    connection = RecordingConnection("mysql", [(10, 2_000)])
    inspector = FakeInspector(error=AssertionError("a Full Refresh table needs no index lookup"))

    assert table_facts(connection, inspector, FULL_REFRESH, False, None) == HeavyFacts(10, 2_000)
    assert len(connection.sent) == 1


def test_a_failed_index_lookup_leaves_the_index_unknown_and_counts_nothing():
    connection = RecordingConnection("postgresql", [(1, 5e6, 10**10, False)])
    inspector = FakeInspector(error=sa.exc.NoSuchTableError("orders"))

    facts = table_facts(connection, inspector, INCREMENTAL, True, SAVED)

    assert facts == HeavyFacts(5_000_000, 10**10, None, True, None)
    assert connection.counted() == []
    assert connection.rollbacks == 1


def test_a_failed_cursor_match_count_is_unknown():
    connection = RecordingConnection("mssql", [(1, 7, 1)], permission_denied())

    facts = table_facts(
        connection, FakeInspector(indexes=[["updated_at"]]), INCREMENTAL, True, SAVED
    )

    assert facts == HeavyFacts(7, 8192, True, True, None)
    assert connection.rollbacks == 1


def test_an_unreachable_source_measures_nothing_and_names_no_host():
    engine = sa.create_engine(f"postgresql+psycopg://shop:{SENTINEL}@127.0.0.1:1/shop")

    facts = measure_table(engine, INCREMENTAL, SAVED)

    assert facts == HeavyFacts(saved_cursor=True)
    assert SENTINEL not in repr(facts)
    assert "127.0.0.1" not in repr(facts)


@pytest.fixture
def sqlite_orders(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'shop.db'}")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, updated_at TIMESTAMP, amount INTEGER)"
        )
        connection.exec_driver_sql("CREATE INDEX orders_updated_at ON orders (updated_at)")
        for day in range(1, 11):
            connection.exec_driver_sql(
                "INSERT INTO orders VALUES (?, ?, 1)", (day, f"2026-03-{day:02d} 00:00:00")
            )
    yield engine
    engine.dispose()


def test_a_backfill_counts_from_its_rewind_start_not_the_saved_cursor(sqlite_orders):
    # SQLite compares these as text, so the bounds fall between rows; Postgres checks ">=".
    saved = datetime(2026, 3, 8, 12)

    incremental = measure_table(sqlite_orders, INCREMENTAL, saved)
    backfill = measure_table(sqlite_orders, INCREMENTAL, saved, datetime(2026, 3, 2, 12))

    assert incremental == HeavyFacts(None, None, True, True, 2)
    assert backfill == HeavyFacts(None, None, True, True, 8)


def test_a_first_incremental_run_has_no_saved_cursor_and_no_count(sqlite_orders):
    assert measure_table(sqlite_orders, INCREMENTAL, None) == HeavyFacts(None, None, True, False)


@pytest.fixture
def postgres_source(postgres_warehouse):
    postgres_warehouse.execute(
        "CREATE TABLE orders (id integer PRIMARY KEY, updated_at timestamptz NOT NULL)",
        "CREATE INDEX orders_updated_at_idx ON orders (updated_at)",
        "INSERT INTO orders SELECT n, TIMESTAMPTZ '2026-01-01 00:00+00' + n * INTERVAL '1 hour' "
        "FROM generate_series(1, 1000) AS n",
        "CREATE TABLE events (id integer, at date NOT NULL) PARTITION BY RANGE (at)",
        "CREATE TABLE events_2025 PARTITION OF events "
        "FOR VALUES FROM ('2025-01-01') TO ('2026-01-01')",
        "CREATE TABLE events_2026 PARTITION OF events "
        "FOR VALUES FROM ('2026-01-01') TO ('2027-01-01')",
        "INSERT INTO events SELECT n, DATE '2025-06-01' + n FROM generate_series(1, 400) AS n",
        "CREATE VIEW recent_orders AS SELECT * FROM orders",
    )
    engine = source_engine("postgres", postgres_warehouse.connection)
    yield SimpleNamespace(engine=engine, execute=postgres_warehouse.execute)
    engine.dispose()


@pytest.mark.parametrize("mode", ["full_refresh", "incremental"])
@pytest.mark.parametrize(
    ("table", "has_rows"), [("orders", True), ("no_orders", False), ("recent_orders", True)]
)
def test_real_postgres_preflight_reads_one_row_and_never_counts(
    postgres_source, table, has_rows, mode
):
    postgres_source.execute("CREATE TABLE no_orders (id integer, updated_at timestamptz)")
    sync_table = INCREMENTAL if mode == "incremental" else FULL_REFRESH

    with recorded_sql(postgres_source.engine) as sent:
        facts = _source_facts(postgres_source.engine, sync_table.model_copy(update={"name": table}))

    assert facts.has_rows is has_rows
    from_the_table = [" ".join(sql.split()) for sql in sent if f"FROM {table}" in sql]
    assert len(from_the_table) == 1
    assert from_the_table[0].startswith(f"SELECT 1 FROM {table} LIMIT ")


def postgres_size(engine: sa.Engine, table: str) -> tuple[int | None, int | None]:
    with engine.connect() as connection:
        return table_size(connection, table)


def test_real_postgres_rows_are_unknown_before_analyze_and_counted_after(postgres_source):
    before_rows, before_bytes = postgres_size(postgres_source.engine, "orders")
    postgres_source.execute("ANALYZE orders")
    after_rows, after_bytes = postgres_size(postgres_source.engine, "orders")

    assert before_rows is None
    assert before_bytes > 0
    assert after_rows == 1000
    assert after_bytes > 0


def test_real_postgres_sums_the_partitions_of_a_partitioned_table(postgres_source):
    postgres_source.execute("ANALYZE events")

    rows, size = postgres_size(postgres_source.engine, "events")

    assert rows == 400
    assert size > 0


def test_real_postgres_has_no_size_for_a_view_or_a_missing_table(postgres_source):
    assert postgres_size(postgres_source.engine, "recent_orders") == (None, None)
    assert postgres_size(postgres_source.engine, "no_such_table") == (None, None)


def test_real_postgres_counts_cursor_matches_through_the_index(postgres_source):
    postgres_source.execute("ANALYZE orders")
    bound = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=984)

    facts = measure_table(postgres_source.engine, INCREMENTAL, bound)

    assert facts.rows == 1000
    assert facts.cursor_indexed is True
    assert facts.saved_cursor is True
    assert facts.cursor_match_rows == 17


def test_real_postgres_view_is_unmeasured_without_failing(postgres_source):
    view = SyncTable.model_validate(
        {
            "name": "recent_orders",
            "mode": "incremental",
            "primary_key": "id",
            "cursor": "updated_at",
        }
    )

    assert measure_table(postgres_source.engine, view, SAVED) == HeavyFacts(
        None, None, False, True, None
    )
