import hashlib
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path

import dlt
import duckdb
import psycopg
import pytest
from bson import ObjectId
from mongo_fakes import FakeMongo
from typer.testing import CliRunner

from adops.application.clean_staging import (
    DropOutcome,
    DropResult,
    FoundStagingCopies,
    SchemaInUse,
    StagingCopies,
    find_staging_copies,
)
from adops.application.ports import (
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedMongo,
    WarehouseBusy,
    WarehouseUnreachable,
)
from adops.domain.branch_environment import SchemaLayout
from adops.domain.pipeline import SyncStep
from adops.infrastructure import staging_copy_admin
from adops.infrastructure.dlt_sync import DltSync
from adops.infrastructure.mongo_feed import MongoFeed
from adops.infrastructure.staging_copy_admin import SCHEMA_LOCK_SECONDS, WarehouseStagingCopies
from adops.infrastructure.staging_load import open_staging, staging_pipeline_name, staging_schema
from adops.infrastructure.warehouse_connections import local_state_dir, warehouse_destination
from adops.infrastructure.warehouse_lock import (
    ADVISORY_LOCK_KEY,
    APPLICATION_NAME,
    warehouse_lock,
)
from adops.interface import clean_staging_command, cli

MARKER = "adops_daily_orders_heavy"
SECRET = "s3cr3t-staging-admin-sentinel"
ODD_NAME = "heavy_Shop\"; DROP SCHEMA raw_shop; --'%s"


class Warehouse:
    """A Warehouse of either kind that a test fills with schemas and dlt version tables."""

    def __init__(self, project: Path, postgres=None) -> None:
        self.project = project
        self.postgres = postgres
        self.kind = "postgres" if postgres else "duckdb"
        self.path = project / "warehouse.duckdb"
        self.connection = postgres.connection if postgres else ResolvedDuckDb("warehouse.duckdb")

    def execute(self, *statements: str) -> None:
        if self.postgres:
            self.postgres.execute(*statements)
            return
        with duckdb.connect(str(self.path)) as connection:
            for statement in statements:
                connection.execute(statement)

    def rows(self, query: str) -> list[tuple]:
        if self.postgres:
            return self.postgres.rows(query)
        with duckdb.connect(str(self.path), read_only=True) as connection:
            return connection.execute(query).fetchall()

    def create(self, schema: str, *markers: str | None) -> None:
        quoted = quote(schema)
        self.execute(
            f"CREATE SCHEMA {quoted}",
            f"CREATE TABLE {quoted}._dlt_version (version BIGINT, schema_name VARCHAR)",
            f"CREATE TABLE {quoted}.orders (id INTEGER)",
            f"INSERT INTO {quoted}.orders VALUES (1), (2)",
            *(
                f"INSERT INTO {quoted}._dlt_version VALUES (1, "
                f"{'NULL' if marker is None else repr(marker)})"
                for marker in markers
            ),
        )

    def copies(self, **options: float) -> WarehouseStagingCopies:
        return WarehouseStagingCopies(
            self.project, self.kind, self.connection, environment="stage", **options
        )

    def contents(self) -> dict[str, object]:
        tables = self.rows(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_schema NOT IN ('information_schema', 'pg_catalog')"
        )
        schemas = self.rows("SELECT schema_name FROM information_schema.schemata")
        return {
            "schemas": sorted(schemas),
            **{
                f"{schema}.{table}": sorted(
                    map(repr, self.rows(f"SELECT * FROM {quote(schema)}.{quote(table)}"))
                )
                for schema, table in tables
            },
        }


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def files(project: Path) -> dict[str, str | None]:
    return {
        str(path.relative_to(project)): (
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        )
        for path in project.rglob("*")
    }


@pytest.fixture(params=["duckdb", "postgres"])
def warehouse(request, tmp_path: Path) -> Warehouse:
    if request.param == "duckdb":
        return Warehouse(tmp_path)
    return Warehouse(tmp_path, request.getfixturevalue("postgres_warehouse"))


@pytest.fixture
def on_postgres(tmp_path: Path, postgres_warehouse) -> Warehouse:
    return Warehouse(tmp_path, postgres_warehouse)


@contextmanager
def table_locked(warehouse: Warehouse, schema: str):
    with psycopg.connect(warehouse.postgres.dsn) as holder:
        holder.execute(f"LOCK TABLE {schema}._dlt_version IN ACCESS EXCLUSIVE MODE")
        yield


def test_it_plays_the_port(warehouse):
    assert isinstance(warehouse.copies(), StagingCopies)


def test_every_schema_is_sorted_by_its_name_and_markers(warehouse):
    warehouse.create("raw_shop", MARKER)
    warehouse.create("heavy_shop_abcde", MARKER)
    warehouse.create("br_x__heavy_shop_abcde", MARKER, MARKER, "adops_daily_users_heavy")
    warehouse.create(ODD_NAME, MARKER)
    warehouse.create("heavy_mixed", MARKER, "users")
    warehouse.create("heavy_null", MARKER, None)
    warehouse.create("heavy_no_rows")
    warehouse.execute(
        "CREATE SCHEMA heavy_no_tables",
        "CREATE SCHEMA heavy_other_version",
        "CREATE TABLE heavy_other_version._dlt_version (version BIGINT)",
    )

    found = find_staging_copies(warehouse.copies())

    assert found == FoundStagingCopies(
        proven=("br_x__heavy_shop_abcde", ODD_NAME, "heavy_shop_abcde"),
        not_proven=(
            "heavy_mixed",
            "heavy_no_rows",
            "heavy_no_tables",
            "heavy_null",
            "heavy_other_version",
        ),
    )


def test_listing_changes_no_schema_row_or_project_file(warehouse):
    warehouse.create("heavy_shop_abcde", MARKER)
    warehouse.create("raw_shop", "adops_daily_orders")
    for environment in ("dev", "stage", "prod"):
        state = warehouse.project / ".adops" / "dlt" / environment / "pipeline"
        state.mkdir(parents=True)
        (state / "state.json").write_text("{}")
    before, files_before = warehouse.contents(), files(warehouse.project)

    found = find_staging_copies(warehouse.copies())

    assert found.proven == ("heavy_shop_abcde",)
    assert warehouse.contents() == before
    assert files(warehouse.project) == files_before


def test_a_duckdb_warehouse_is_opened_read_only(tmp_path):
    warehouse = Warehouse(tmp_path)
    warehouse.create("raw_shop")

    with (
        warehouse.copies()._client(read_only=True) as client,
        pytest.raises(Exception, match="read-only"),
    ):
        client.execute_sql("CREATE SCHEMA heavy_new")


def test_a_schema_gone_since_the_listing_has_no_answer(warehouse):
    warehouse.create("raw_shop")

    assert warehouse.copies().marker_names("heavy_gone") is None


@pytest.mark.parametrize("dropped", ["SCHEMA heavy_x CASCADE", "TABLE heavy_x._dlt_version"])
def test_a_marker_dropped_between_the_look_up_and_the_read(warehouse, monkeypatch, dropped):
    warehouse.create("heavy_x", MARKER)
    look_up = staging_copy_admin._has_marker_column

    def then_dropped(client, schema):
        found = look_up(client, schema)
        if warehouse.postgres:
            warehouse.execute(f"DROP {dropped}")
        else:
            monkeypatch.setattr(staging_copy_admin, "MARKER_TABLE", "gone")
            if dropped.startswith("SCHEMA"):
                monkeypatch.setattr(staging_copy_admin, "list_schemas", lambda _: [])
        return found

    monkeypatch.setattr(staging_copy_admin, "_has_marker_column", then_dropped)

    markers = warehouse.copies().marker_names("heavy_x")

    assert markers == (None if dropped.startswith("SCHEMA") else [])


def test_a_locked_marker_is_in_use_and_the_rest_is_still_listed(on_postgres):
    on_postgres.create("heavy_a", MARKER)
    on_postgres.create("heavy_b", MARKER)
    copies = on_postgres.copies(schema_lock_seconds=0.3)

    with table_locked(on_postgres, "heavy_a"):
        started = time.monotonic()
        found = find_staging_copies(copies)
        waited = time.monotonic() - started

    assert found == FoundStagingCopies(proven=("heavy_b",), in_use=("heavy_a",))
    assert 0.3 <= waited < 8


def test_a_locked_marker_is_waited_for_ten_seconds(on_postgres):
    on_postgres.create("heavy_a", MARKER)

    with table_locked(on_postgres, "heavy_a"):
        started = time.monotonic()
        with pytest.raises(SchemaInUse) as caught:
            on_postgres.copies().marker_names("heavy_a")
        waited = time.monotonic() - started

    assert SCHEMA_LOCK_SECONDS == 10
    assert 10 <= waited < 20
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_a_marker_this_user_may_not_read_is_no_proof(on_postgres):
    on_postgres.create("heavy_a", MARKER)
    role = f"reader_{on_postgres.connection.database}"
    on_postgres.execute(
        f"CREATE ROLE {role} LOGIN PASSWORD '{SECRET}'",
        f"GRANT USAGE ON SCHEMA heavy_a TO {role}",
        f"GRANT INSERT ON heavy_a._dlt_version TO {role}",
    )
    try:
        on_postgres.connection = replace(on_postgres.connection, user=role, password=SECRET)
        found = find_staging_copies(on_postgres.copies())
    finally:
        on_postgres.execute(f"DROP OWNED BY {role}", f"DROP ROLE {role}")

    assert found == FoundStagingCopies(not_proven=("heavy_a",))


def test_a_missing_duckdb_file_does_not_exist_and_is_not_created(tmp_path):
    warehouse = Warehouse(tmp_path)

    assert not warehouse.copies().warehouse_exists()
    assert files(tmp_path) == {}


def test_an_existing_warehouse_exists(warehouse):
    warehouse.create("raw_shop")

    assert warehouse.copies().warehouse_exists()


def test_a_duckdb_file_held_by_another_process_is_busy(tmp_path, duckdb_held_by_another_process):
    warehouse = Warehouse(tmp_path)
    warehouse.create("heavy_a", MARKER)

    with duckdb_held_by_another_process(warehouse.path), pytest.raises(WarehouseBusy):
        warehouse.copies().list_schemas()


def test_an_unreachable_postgres_keeps_no_driver_text(on_postgres):
    on_postgres.connection = replace(
        on_postgres.connection, host="127.0.0.1", port=1, password=SECRET
    )

    with pytest.raises(WarehouseUnreachable) as caught:
        on_postgres.copies().list_schemas()

    assert not isinstance(caught.value, WarehouseBusy)
    assert str(caught.value) == ""
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_a_failed_marker_read_is_unreachable_not_not_proven(warehouse, monkeypatch):
    warehouse.create("heavy_a", MARKER)
    monkeypatch.setattr(staging_copy_admin, "_quoted", lambda name: f"{name} {SECRET} (")

    with pytest.raises(WarehouseUnreachable) as caught:
        warehouse.copies().marker_names("heavy_a")

    assert caught.value.__context__ is None


# Dropping


def order_rows(warehouse: Warehouse, schema: str) -> list[tuple]:
    return sorted(warehouse.rows(f"SELECT id FROM {quote(schema)}.orders"))


def schema_names(warehouse: Warehouse) -> set[str]:
    return {
        name for (name,) in warehouse.rows("SELECT schema_name FROM information_schema.schemata")
    }


@pytest.mark.parametrize("schema", ["heavy_a", "br_x__heavy_a", "heavy_Shop-DB_abcde", ODD_NAME])
def test_a_proven_schema_is_dropped_by_its_exact_name(warehouse, schema):
    warehouse.create(schema, MARKER)
    warehouse.create("raw_shop", MARKER)

    assert warehouse.copies().drop(schema).outcome is DropOutcome.GONE

    assert schema not in schema_names(warehouse)
    assert order_rows(warehouse, "raw_shop") == [(1,), (2,)]


def test_a_neighbour_that_differs_only_in_case_survives(on_postgres):
    on_postgres.create("heavy_Shop", MARKER)
    on_postgres.create("heavy_shop", MARKER)

    assert on_postgres.copies().drop("heavy_Shop").outcome is DropOutcome.GONE

    assert "heavy_Shop" not in schema_names(on_postgres)
    assert order_rows(on_postgres, "heavy_shop") == [(1,), (2,)]


@pytest.mark.parametrize(
    ("schema", "markers"),
    [
        ("raw_heavy_x", [MARKER]),
        ("br_x__raw_shop", [MARKER]),
        ("raw_shop", [MARKER]),
        ("heavy_users_daily", ["users"]),
        ("heavy_users_daily", []),
        ("heavy_users_daily", [MARKER, "users"]),
        ("heavy_users_daily", [MARKER, None]),
    ],
)
def test_a_drop_asked_for_directly_still_refuses_an_unproven_schema(warehouse, schema, markers):
    warehouse.create(schema, *markers)

    assert warehouse.copies().drop(schema).outcome is DropOutcome.NOT_PROVEN

    assert order_rows(warehouse, schema) == [(1,), (2,)]


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM heavy_a._dlt_version",
        "UPDATE heavy_a._dlt_version SET schema_name = 'users'",
        "DROP TABLE heavy_a._dlt_version",
    ],
)
def test_the_marker_is_read_again_at_the_drop(warehouse, change):
    warehouse.create("heavy_a", MARKER)
    copies = warehouse.copies()
    assert find_staging_copies(copies).proven == ("heavy_a",)
    warehouse.execute(change)

    assert copies.drop("heavy_a").outcome is DropOutcome.NOT_PROVEN

    assert order_rows(warehouse, "heavy_a") == [(1,), (2,)]


def test_a_schema_already_gone_is_not_a_failed_drop(warehouse):
    warehouse.create("raw_shop")

    assert warehouse.copies().drop("heavy_gone").outcome is DropOutcome.GONE


@pytest.mark.parametrize("locked", ["marker", "read by a transaction"])
def test_a_drop_another_session_blocks_ends_within_the_limit(on_postgres, locked):
    on_postgres.create("heavy_a", MARKER)
    copies = on_postgres.copies(schema_lock_seconds=0.3)

    with psycopg.connect(on_postgres.postgres.dsn) as holder:
        if locked == "marker":
            holder.execute("LOCK TABLE heavy_a._dlt_version IN ACCESS EXCLUSIVE MODE")
        else:
            holder.execute("SELECT * FROM heavy_a.orders")
        started = time.monotonic()
        outcome = copies.drop("heavy_a").outcome
        waited = time.monotonic() - started

    assert outcome is DropOutcome.IN_USE
    assert 0.3 <= waited < 5
    assert order_rows(on_postgres, "heavy_a") == [(1,), (2,)]
    assert copies.drop("heavy_a").outcome is DropOutcome.GONE


def test_every_postgres_connection_has_the_ten_second_limit_before_it_touches_a_schema(
    on_postgres, monkeypatch
):
    on_postgres.create("heavy_a", MARKER)
    on_postgres.create("heavy_b")
    limits = []

    def recorded(name, real, client, *args):
        limits.append((name, client.execute_sql("SHOW lock_timeout")[0][0]))
        return real(client, *args)

    names = ("list_schemas", "_has_marker_column", "_dependent_views", "drop_schema")
    for name in names:
        real = getattr(staging_copy_admin, name)
        monkeypatch.setattr(staging_copy_admin, name, partial(recorded, name, real))
    copies = on_postgres.copies()

    find_staging_copies(copies)
    copies.drop("heavy_a")
    copies.drop("heavy_b")

    assert {name for name, _ in limits} == set(names)
    assert [name for name, _ in limits][-5:-2] == list(names[1:])
    assert {limit for _, limit in limits} == {"10s"}


def test_a_drop_without_permission_is_failed_and_keeps_the_schema(on_postgres):
    on_postgres.create("heavy_a", MARKER)
    role = f"reader_{on_postgres.connection.database}"
    owner = on_postgres.connection
    on_postgres.execute(
        f"CREATE ROLE {role} LOGIN PASSWORD '{SECRET}'",
        f"GRANT USAGE ON SCHEMA heavy_a TO {role}",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA heavy_a TO {role}",
    )
    try:
        on_postgres.connection = replace(owner, user=role, password=SECRET)
        outcome = on_postgres.copies().drop("heavy_a").outcome
    finally:
        on_postgres.execute(f"DROP OWNED BY {role}", f"DROP ROLE {role}")

    assert outcome is DropOutcome.FAILED
    assert order_rows(on_postgres, "heavy_a") == [(1,), (2,)]


def test_a_drop_from_a_duckdb_file_held_by_another_process_is_failed(
    tmp_path, duckdb_held_by_another_process
):
    warehouse = Warehouse(tmp_path)
    warehouse.create("heavy_a", MARKER)

    with duckdb_held_by_another_process(warehouse.path):
        assert warehouse.copies().drop("heavy_a").outcome is DropOutcome.FAILED

    assert order_rows(warehouse, "heavy_a") == [(1,), (2,)]


# The delete command on copies left by real loads

CUSTOMERS = SyncStep.model_validate(
    {
        "name": "customers",
        "source": "shop",
        "tables": [{"name": "customers", "mode": "full_refresh", "primary_key": "id"}],
    }
)
DOCUMENTS = SyncStep.model_validate(
    {
        "name": "documents",
        "source": "docs",
        "tables": [{"name": "documents", "mode": "full_refresh", "primary_key": "_id"}],
    }
)
STAGED = frozenset({"customers"})
SQL_COPY = staging_schema(SchemaLayout.default(), "shop", "daily", "customers")
MONGO_COPY = staging_schema(SchemaLayout.default(), "docs", "daily", "documents")
OLD_SHARED = "heavy_shop"
LEFTOVERS = (f"br_x__{SQL_COPY}", MONGO_COPY, OLD_SHARED, SQL_COPY)
SURVIVORS = {
    "heavy_users_daily": ("users",),
    "heavy_unmarked": (),
    "heavy_mixed": (MARKER, "users"),
    "raw_heavy_x": (MARKER,),
    "br_x__raw_shop": (MARKER,),
    "raw_shop": (MARKER,),
}
KEPT_NOT_PROVEN = ("heavy_mixed", "heavy_unmarked", "heavy_users_daily")


class Leftovers:
    """A Project whose three Environments share one real Warehouse, and loads that leave copies."""

    def __init__(self, warehouse: Warehouse) -> None:
        self.warehouse = warehouse
        self.project = warehouse.project
        self.source = ResolvedConnection("", 0, str(self.project / "shop.db"), "", "")
        with sqlite3.connect(self.source.database) as connection:
            connection.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT)")
            connection.execute("INSERT INTO customers VALUES (1, 'a@x'), (2, 'b@x')")

    def sync(self, **layout: SchemaLayout) -> DltSync:
        adapter = DltSync(
            self.project,
            "daily",
            environment="dev",
            source_kind="sqlite",
            warehouse_kind=self.warehouse.kind,
            **layout,
        )
        adapter.sync(CUSTOMERS, self.source, self.warehouse.connection, STAGED)
        return adapter

    def leave_all(self) -> None:
        self.sync()
        self.sync(layout=SchemaLayout.for_branch("br_x"))
        self._leave_documents()
        open_staging(
            local_state_dir(self.project, "dev"),
            staging_pipeline_name("daily", "customers"),
            warehouse_destination(self.warehouse.kind, self.warehouse.connection, self.project),
            OLD_SHARED,
        ).run(dlt.resource([{"id": 1}], name="customers"))

    def _leave_documents(self) -> None:
        mongo = FakeMongo("docs")
        mongo.add("documents", [{"_id": ObjectId(f"{n:024x}"), "n": n} for n in (1, 2)])
        source = ResolvedMongo("mongodb://mongo.example/docs", "docs")
        adapter = DltSync(
            self.project,
            "daily",
            environment="dev",
            warehouse_kind=self.warehouse.kind,
            documents=MongoFeed(mongo.factory),
        )
        staged = frozenset({"documents"})
        adapter.preflight(DOCUMENTS, source, self.warehouse.connection, staged)
        adapter.sync(DOCUMENTS, source, self.warehouse.connection, staged)

    def delete(self, *arguments: str):
        return self.invoke("--delete", *arguments)

    def invoke(self, *arguments: str):
        return CliRunner().invoke(
            cli.app, ["clean-staging", "--project", str(self.project), *arguments]
        )

    def lock_is_free(self) -> bool:
        with warehouse_lock(
            self.warehouse.connection, self.project, "dev", 0, pipeline="another_run"
        ):
            return True


@pytest.fixture
def leftovers(warehouse: Warehouse, monkeypatch) -> Leftovers:
    c = warehouse.connection
    block = (
        f"{{type: postgres, host: {c.host}, port: {c.port}, database: {c.database}, "
        f"user: {c.user}, password_env: LEFTOVER_PASSWORD}}"
        if warehouse.postgres
        else f"{{type: duckdb, path: {c.path}}}"
    )
    monkeypatch.setenv("LEFTOVER_PASSWORD", c.password if warehouse.postgres else "")
    (warehouse.project / "adops.yaml").write_text(
        "environments:\n"
        + "".join(
            f"  {name}:\n    warehouse: {block}\n    sources: {{}}\n"
            for name in ("dev", "stage", "prod")
        )
    )
    return Leftovers(warehouse)


def printed(output: str, heading: str) -> tuple[str, ...]:
    """The schema names printed under the group whose heading starts with `heading`."""
    for part in output.split("\n\n"):
        first, *names = part.rstrip("\n").splitlines()
        if first.startswith(heading):
            return tuple(name.strip() for name in names if not name.startswith("    "))
    return ()


@pytest.mark.parametrize("environment", ["dev", "stage", "prod"])
def test_delete_drops_every_real_copy_and_nothing_else(leftovers, environment):
    leftovers.leave_all()
    warehouse = leftovers.warehouse
    for schema, markers in SURVIVORS.items():
        warehouse.create(schema, *markers)
    before, local = warehouse.contents(), files(leftovers.project / ".adops")
    assert set(LEFTOVERS) <= schema_names(warehouse)

    result = leftovers.delete("--env", environment)

    assert result.exit_code == 0, result.output
    assert printed(result.output, "Dropped") == LEFTOVERS
    assert printed(result.output, "Not proven") == KEPT_NOT_PROVEN
    after = warehouse.contents()
    assert schema_names(warehouse).isdisjoint(LEFTOVERS)
    assert {key: after[key] for key in after if key != "schemas"} == {
        key: rows
        for key, rows in before.items()
        if key != "schemas" and key.partition(".")[0] not in LEFTOVERS
    }
    for schema in SURVIVORS:
        assert order_rows(warehouse, schema) == [(1,), (2,)]
    assert files(leftovers.project / ".adops") == local
    assert leftovers.lock_is_free()

    again = leftovers.delete("--env", environment)

    assert again.exit_code == 0, again.output
    assert "No leftover Staging Copy" in again.output
    assert printed(again.output, "Dropped") == ()


def test_the_next_run_of_a_step_whose_leftover_was_dropped_loads_its_rows(leftovers):
    leftovers.sync()
    assert leftovers.delete().exit_code == 0

    leftovers.sync().swap(CUSTOMERS, leftovers.warehouse.connection, STAGED)

    rows = leftovers.warehouse.rows("SELECT id, email FROM raw_shop.customers ORDER BY id")
    assert rows == [(1, "a@x"), (2, "b@x")]


def test_delete_waits_for_a_running_load_and_then_finishes(leftovers):
    leftovers.sync()
    connection = leftovers.warehouse.connection

    with ThreadPoolExecutor(1) as pool:
        with warehouse_lock(connection, leftovers.project, "dev", 0, pipeline="daily"):
            staging = clean_staging_command.open_project_staging(leftovers.project, "dev")
            waiting = pool.submit(staging.delete, 60)
            time.sleep(1)
            leftovers.sync()
            assert not waiting.done()
            assert leftovers.warehouse.rows(f"SELECT count(*) FROM {SQL_COPY}.customers") == [(2,)]
        result = waiting.result(60)

    assert result.dropped == (SQL_COPY,)
    assert SQL_COPY not in schema_names(leftovers.warehouse)


def test_nothing_is_dropped_when_the_run_outlasts_the_wait(leftovers, monkeypatch):
    leftovers.sync()
    monkeypatch.setattr(clean_staging_command, "DELETE_LOCK_SECONDS", 1)

    with warehouse_lock(
        leftovers.warehouse.connection, leftovers.project, "dev", 0, pipeline="daily"
    ):
        started = time.monotonic()
        result = leftovers.delete()
        waited = time.monotonic() - started

    assert result.exit_code == 1
    assert result.output == "Another run is using the dev Warehouse; gave up after 0 minutes.\n"
    assert waited >= 1
    assert SQL_COPY in schema_names(leftovers.warehouse)


@pytest.fixture
def three_on_postgres(on_postgres, monkeypatch) -> Leftovers:
    """Three proven leftovers on Postgres, and a short limit on waiting for a locked schema."""
    c = on_postgres.connection
    monkeypatch.setenv("LEFTOVER_PASSWORD", c.password)
    (on_postgres.project / "adops.yaml").write_text(
        "environments:\n  dev:\n    sources: {}\n    warehouse: "
        f"{{type: postgres, host: {c.host}, port: {c.port}, database: {c.database}, "
        f"user: {c.user}, password_env: LEFTOVER_PASSWORD}}\n"
    )
    monkeypatch.setattr(
        clean_staging_command,
        "build_staging_copies",
        lambda *args, **options: WarehouseStagingCopies(*args, **options, schema_lock_seconds=0.5),
    )
    for schema in ("heavy_a", "heavy_b", "heavy_c"):
        on_postgres.create(schema, MARKER)
    return Leftovers(on_postgres)


@pytest.mark.parametrize(
    "hold",
    [
        "SELECT * FROM heavy_a.orders",
        "LOCK TABLE heavy_a._dlt_version IN ACCESS EXCLUSIVE MODE",
    ],
)
def test_a_leftover_in_use_costs_only_its_wait_and_the_others_go(three_on_postgres, hold):
    warehouse = three_on_postgres.warehouse

    with psycopg.connect(warehouse.postgres.dsn) as holder:
        holder.execute(hold)
        started = time.monotonic()
        result = three_on_postgres.delete()
        waited = time.monotonic() - started
        assert three_on_postgres.lock_is_free()

    assert result.exit_code == 1
    assert 0.5 <= waited < 8
    assert printed(result.output, "Dropped") == ("heavy_b", "heavy_c")
    assert printed(result.output, "In use and not dropped") == ("heavy_a",)
    assert printed(result.output, "Not proven") == ()
    assert "Run the same command again" in result.output
    assert order_rows(warehouse, "heavy_a") == [(1,), (2,)]

    again = three_on_postgres.delete()

    assert again.exit_code == 0, again.output
    assert printed(again.output, "Dropped") == ("heavy_a",)


def test_a_lone_leftover_in_use_never_asks_for_the_warehouse_lock(three_on_postgres):
    warehouse = three_on_postgres.warehouse
    warehouse.execute("DROP SCHEMA heavy_b CASCADE", "DROP SCHEMA heavy_c CASCADE")

    with (
        warehouse_lock(warehouse.connection, warehouse.project, "dev", 0, pipeline="daily"),
        psycopg.connect(warehouse.postgres.dsn) as holder,
    ):
        holder.execute("LOCK TABLE heavy_a._dlt_version IN ACCESS EXCLUSIVE MODE")
        started = time.monotonic()
        result = three_on_postgres.delete()
        waited = time.monotonic() - started

    assert result.exit_code == 1
    assert waited < 8
    assert printed(result.output, "In use and not dropped") == ("heavy_a",)


@pytest.mark.parametrize("schemas", [{}, {"heavy_users": ("users",)}])
def test_with_nothing_proven_delete_returns_at_once_while_a_run_holds_the_lock(
    three_on_postgres, schemas
):
    warehouse = three_on_postgres.warehouse
    warehouse.execute(*(f"DROP SCHEMA heavy_{name} CASCADE" for name in "abc"))
    for schema, markers in schemas.items():
        warehouse.create(schema, *markers)

    with psycopg.connect(warehouse.postgres.dsn) as run:
        run.execute("SELECT pg_advisory_lock_shared(%s)", (ADVISORY_LOCK_KEY,))
        started = time.monotonic()
        result = three_on_postgres.delete()
        waited = time.monotonic() - started

    assert result.exit_code == 0, result.output
    assert waited < 8
    assert printed(result.output, "Not proven") == tuple(schemas)


def test_the_wait_for_the_warehouse_lock_is_not_cut_to_the_schema_limit(
    three_on_postgres, monkeypatch
):
    monkeypatch.setattr(clean_staging_command, "DELETE_LOCK_SECONDS", 2)
    warehouse = three_on_postgres.warehouse

    with warehouse_lock(warehouse.connection, warehouse.project, "dev", 0, pipeline="daily"):
        started = time.monotonic()
        result = three_on_postgres.delete()
        waited = time.monotonic() - started

    assert result.exit_code == 1 and waited >= 2


@pytest.mark.parametrize("failing", ["heavy_a", "heavy_b", "heavy_c"])
def test_a_failed_drop_is_named_and_the_others_still_go(three_on_postgres, monkeypatch, failing):
    real = staging_copy_admin.drop_schema

    def failing_drop(client, schema):
        if schema == failing:
            raise RuntimeError(SECRET)
        real(client, schema)

    monkeypatch.setattr(staging_copy_admin, "drop_schema", failing_drop)

    result = three_on_postgres.delete()

    names = schema_names(three_on_postgres.warehouse)
    left = tuple(name for name in ("heavy_a", "heavy_b", "heavy_c") if name in names)
    assert result.exit_code == 1
    assert left == (failing,) == printed(result.output, "Not dropped")
    assert set(printed(result.output, "Dropped")) == {"heavy_a", "heavy_b", "heavy_c"} - {failing}
    assert "unreachable" not in result.output and SECRET not in result.output
    assert three_on_postgres.lock_is_free()


def test_a_connection_lost_after_a_drop_still_names_what_was_dropped(
    three_on_postgres, monkeypatch
):
    real_drop, real_client = staging_copy_admin.drop_schema, staging_copy_admin.scratch_client
    dropped = []

    def drop(client, schema):
        real_drop(client, schema)
        dropped.append(schema)

    def client(*args, **options):
        if dropped:
            raise WarehouseUnreachable()
        return real_client(*args, **options)

    monkeypatch.setattr(staging_copy_admin, "drop_schema", drop)
    monkeypatch.setattr(staging_copy_admin, "scratch_client", client)

    result = three_on_postgres.delete()

    assert result.exit_code == 1
    assert printed(result.output, "Dropped") == ("heavy_a",)
    assert printed(result.output, "Not dropped") == ("heavy_b", "heavy_c")
    assert three_on_postgres.lock_is_free()


def test_an_unexpected_error_during_a_delete_releases_the_lock(three_on_postgres, monkeypatch):
    def explode(*_):
        raise KeyError(SECRET)

    monkeypatch.setattr(WarehouseStagingCopies, "drop", explode)

    result = three_on_postgres.delete()

    assert result.exit_code == 1
    assert result.output == "unexpected KeyError while deleting Staging Copies\n"
    assert three_on_postgres.lock_is_free()


THREE = ("heavy_a", "heavy_b", "heavy_c")
NOT_TRIED = "Not dropped, because the Warehouse lock was lost:"
NOT_COMPLETED = "Not dropped, because the Warehouse did not complete the drop:"
RETRY = "Run the same command again to try the ones that were not dropped."


def end_the_lock_session(warehouse: Warehouse) -> None:
    ended = warehouse.rows(
        "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
        f"WHERE application_name = '{APPLICATION_NAME}' AND datname = current_database()"
    )
    assert ended == [(True,)]


def copies_left(leftovers: Leftovers) -> tuple[str, ...]:
    return tuple(name for name in THREE if name in schema_names(leftovers.warehouse))


@pytest.mark.parametrize(
    ("ended_at", "before_the_drop", "dropped"),
    [("heavy_a", True, 1), ("heavy_a", False, 1), ("heavy_c", True, 3)],
)
def test_a_killed_lock_session_stops_the_drops_and_is_reported(
    three_on_postgres, monkeypatch, ended_at, before_the_drop, dropped
):
    real = staging_copy_admin.drop_schema

    def drop(client, schema):
        if schema == ended_at and before_the_drop:
            end_the_lock_session(three_on_postgres.warehouse)
        real(client, schema)
        if schema == ended_at and not before_the_drop:
            end_the_lock_session(three_on_postgres.warehouse)

    monkeypatch.setattr(staging_copy_admin, "drop_schema", drop)

    result = three_on_postgres.delete()

    assert result.exit_code == 1
    assert "The Warehouse lock was lost before adops finished" in result.output
    assert printed(result.output, "Dropped") == THREE[:dropped]
    assert printed(result.output, NOT_TRIED) == THREE[dropped:] == copies_left(three_on_postgres)
    assert (RETRY in result.output) == (dropped < 3)
    assert three_on_postgres.lock_is_free()


def test_a_lock_session_killed_before_the_first_drop_drops_nothing(three_on_postgres, monkeypatch):
    real = WarehouseStagingCopies.marker_names
    read = []

    def marker_names(self, schema):
        read.append(schema)
        if len(read) == 2 * len(THREE):
            end_the_lock_session(three_on_postgres.warehouse)
        return real(self, schema)

    monkeypatch.setattr(WarehouseStagingCopies, "marker_names", marker_names)

    result = three_on_postgres.delete()

    assert result.exit_code == 1
    assert printed(result.output, "Dropped") == ()
    assert printed(result.output, NOT_TRIED) == THREE == copies_left(three_on_postgres)


def test_a_drop_whose_reply_was_lost_counts_as_dropped(three_on_postgres, monkeypatch):
    real = staging_copy_admin.drop_schema

    def drop(client, schema):
        real(client, schema)
        if schema == "heavy_b":
            raise psycopg.OperationalError(SECRET)

    monkeypatch.setattr(staging_copy_admin, "drop_schema", drop)

    result = three_on_postgres.delete()

    assert result.exit_code == 0, result.output
    assert printed(result.output, "Dropped") == THREE
    assert copies_left(three_on_postgres) == ()
    assert SECRET not in result.output


def test_a_drop_that_cannot_be_looked_up_afterwards_is_unknown(three_on_postgres, monkeypatch):
    real_drop, real_client = staging_copy_admin.drop_schema, staging_copy_admin.scratch_client
    refuse_next = []

    def drop(client, schema):
        real_drop(client, schema)
        if schema == "heavy_b":
            refuse_next.append(schema)
            raise psycopg.OperationalError(SECRET)

    def client(*args, **options):
        if refuse_next:
            refuse_next.pop()
            raise psycopg.OperationalError(SECRET)
        return real_client(*args, **options)

    monkeypatch.setattr(staging_copy_admin, "drop_schema", drop)
    monkeypatch.setattr(staging_copy_admin, "scratch_client", client)

    result = three_on_postgres.delete()

    assert result.exit_code == 1
    assert printed(result.output, "Dropped") == ("heavy_a", "heavy_c")
    assert printed(result.output, "Unknown:") == ("heavy_b",)
    assert printed(result.output, "Not dropped") == ()
    assert "List the copies again" in result.output and RETRY not in result.output
    assert copies_left(three_on_postgres) == ()
    assert SECRET not in result.output


def test_a_schema_locked_while_it_is_looked_up_again_is_unknown(three_on_postgres, monkeypatch):
    warehouse = three_on_postgres.warehouse

    with psycopg.connect(warehouse.postgres.dsn) as holder:
        real = staging_copy_admin.drop_schema

        def drop(client, schema):
            if schema != "heavy_b":
                return real(client, schema)
            holder.execute("LOCK TABLE heavy_b._dlt_version IN ACCESS EXCLUSIVE MODE")
            raise psycopg.OperationalError(SECRET)

        monkeypatch.setattr(staging_copy_admin, "drop_schema", drop)
        result = three_on_postgres.delete()

    assert result.exit_code == 1
    assert printed(result.output, "Dropped") == ("heavy_a", "heavy_c")
    assert printed(result.output, "Unknown:") == ("heavy_b",) == copies_left(three_on_postgres)
    assert printed(result.output, "In use") == ()


def test_an_error_before_the_drop_is_sent_is_not_looked_up_again(three_on_postgres, monkeypatch):
    real, looked_up = WarehouseStagingCopies.marker_names, []

    def judge(schema, markers):
        raise RuntimeError(SECRET)

    def marker_names(self, schema):
        looked_up.append(schema)
        return real(self, schema)

    monkeypatch.setattr(staging_copy_admin, "judge_schema", judge)
    monkeypatch.setattr(WarehouseStagingCopies, "marker_names", marker_names)

    result = three_on_postgres.delete()

    assert result.exit_code == 1
    assert printed(result.output, NOT_COMPLETED) == THREE == copies_left(three_on_postgres)
    assert looked_up == [*THREE, *THREE]
    assert RETRY in result.output and SECRET not in result.output


# Views that read from a copy

OTHER_ROLES_VIEW = "mart.other_roles"
VIEWS_OF_A = (
    "mart.Order View",
    "mart.both",
    "mart.count_only",
    "mart.direct",
    OTHER_ROLES_VIEW,
    "mart.saved",
    "mart.saved_view",
)
VIEWS_LEFT = {"mart.on_ruled", "mart.ruled_view", "mart.unrelated"}


def view_names(warehouse: Warehouse) -> set[str]:
    return {
        f"{schema}.{view}"
        for schema, view in warehouse.rows(
            "SELECT schemaname, viewname FROM pg_views UNION ALL "
            "SELECT schemaname, matviewname FROM pg_matviews"
        )
        if schema not in ("pg_catalog", "information_schema")
    }


@pytest.fixture
def with_views(three_on_postgres):
    """Views on heavy_a and heavy_b; heavy_c has none."""
    warehouse = three_on_postgres.warehouse
    role = f"viewer_{warehouse.connection.database}"
    warehouse.execute(
        "CREATE SCHEMA mart",
        "CREATE VIEW heavy_a.inside AS SELECT id FROM heavy_a.orders",
        "CREATE VIEW mart.direct AS SELECT id FROM heavy_a.inside",
        'CREATE VIEW mart."Order View" AS SELECT id FROM mart.direct',
        "CREATE VIEW mart.count_only AS SELECT count(*) FROM heavy_a.orders",
        "CREATE MATERIALIZED VIEW mart.saved AS SELECT id FROM heavy_a.orders",
        "CREATE VIEW mart.saved_view AS SELECT id FROM mart.saved",
        "CREATE VIEW mart.both AS "
        "SELECT a.id FROM heavy_a.orders a JOIN heavy_b.orders b USING (id)",
        "CREATE VIEW mart.unrelated AS SELECT 1 AS id",
        "CREATE TABLE mart.ruled (id INTEGER)",
        "CREATE RULE copies AS ON INSERT TO mart.ruled DO ALSO SELECT id FROM heavy_a.orders",
        "CREATE VIEW mart.on_ruled AS SELECT id FROM mart.ruled",
        "CREATE VIEW mart.ruled_view AS SELECT id FROM mart.unrelated",
        "CREATE RULE copies AS ON INSERT TO mart.ruled_view "
        "DO INSTEAD SELECT id FROM heavy_a.orders",
        f"CREATE ROLE {role} LOGIN PASSWORD '{SECRET}'",
        f"GRANT USAGE ON SCHEMA heavy_a TO {role}",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA heavy_a TO {role}",
        f"CREATE VIEW {OTHER_ROLES_VIEW} AS SELECT id FROM heavy_a.orders",
        f"ALTER VIEW {OTHER_ROLES_VIEW} OWNER TO {role}",
    )
    yield three_on_postgres
    warehouse.execute(f"DROP OWNED BY {role}", f"DROP ROLE {role}")


def view_lines(output: str, verb: str) -> dict[str, list[str]]:
    """The views printed under each copy."""
    found: dict[str, list[str]] = {}
    copy = ""
    for line in output.splitlines():
        if line.startswith(f"    {verb} the view "):
            found.setdefault(copy, []).append(line.removeprefix(f"    {verb} the view "))
        elif line.startswith("  ") and not line.startswith("    "):
            copy = line.strip()
    return found


def test_the_list_names_exactly_the_views_that_each_drop_removes(with_views):
    warehouse = with_views.warehouse
    before = warehouse.contents(), view_names(warehouse)

    listed = with_views.invoke()

    assert listed.exit_code == 0, listed.output
    assert (warehouse.contents(), view_names(warehouse)) == before
    named = view_lines(listed.output, "would also remove")
    assert named == {"heavy_a": list(VIEWS_OF_A), "heavy_b": ["mart.both"]}

    deleted = with_views.delete()

    assert deleted.exit_code == 0, deleted.output
    assert printed(deleted.output, "Dropped") == THREE
    assert view_lines(deleted.output, "also removed") == {"heavy_a": list(VIEWS_OF_A)}
    assert view_names(warehouse) == VIEWS_LEFT
    assert set(VIEWS_OF_A) == before[1] - VIEWS_LEFT - {"heavy_a.inside"}


def test_a_drop_reports_the_views_it_removed_itself(with_views):
    warehouse = with_views.warehouse
    before = view_names(warehouse)

    result = warehouse.copies().drop("heavy_b")

    assert result == DropResult(DropOutcome.GONE, ("mart.both",))
    assert before - view_names(warehouse) == {"mart.both"}


def test_a_user_without_rights_on_the_views_still_sees_their_names(with_views):
    warehouse = with_views.warehouse
    role = f"viewer_{warehouse.connection.database}"
    warehouse.connection = replace(warehouse.connection, user=role, password=SECRET)

    assert warehouse.copies().dependent_views("heavy_a") == VIEWS_OF_A


def test_a_view_made_after_the_listing_is_named_by_the_drop(three_on_postgres, monkeypatch):
    real = WarehouseStagingCopies.drop

    def drop(self, schema):
        if schema == "heavy_b":
            three_on_postgres.warehouse.execute("CREATE VIEW late AS SELECT * FROM heavy_b.orders")
        return real(self, schema)

    monkeypatch.setattr(WarehouseStagingCopies, "drop", drop)

    result = three_on_postgres.delete()

    assert result.exit_code == 0, result.output
    assert view_lines(result.output, "also removed") == {"heavy_b": ["public.late"]}


def test_a_drop_confirmed_by_the_second_look_names_its_views(with_views, monkeypatch):
    real = staging_copy_admin.drop_schema

    def drop(client, schema):
        real(client, schema)
        raise psycopg.OperationalError(SECRET)

    monkeypatch.setattr(staging_copy_admin, "drop_schema", drop)

    result = with_views.delete()

    assert result.exit_code == 0, result.output
    assert view_lines(result.output, "also removed") == {"heavy_a": list(VIEWS_OF_A)}


@pytest.mark.parametrize(
    ("ending", "heading"),
    [("failed", NOT_COMPLETED), ("in use", "In use and not dropped"), ("unknown", "Unknown:")],
)
def test_a_copy_not_known_to_be_gone_names_no_removed_view(
    with_views, monkeypatch, ending, heading
):
    real = staging_copy_admin.drop_schema

    with psycopg.connect(with_views.warehouse.postgres.dsn) as holder:

        def drop(client, schema):
            if schema == "heavy_a" and ending == "in use":
                holder.execute("SELECT * FROM heavy_a.orders")
            if schema == "heavy_a" and ending == "unknown":
                holder.execute("LOCK TABLE heavy_a._dlt_version IN ACCESS EXCLUSIVE MODE")
            if schema == "heavy_a" and ending != "in use":
                raise psycopg.OperationalError(SECRET)
            real(client, schema)

        monkeypatch.setattr(staging_copy_admin, "drop_schema", drop)
        result = with_views.delete()

    assert result.exit_code == 1
    assert printed(result.output, heading) == ("heavy_a",) == copies_left(with_views)
    assert view_lines(result.output, "also removed") == {"heavy_b": ["mart.both"]}
    assert set(VIEWS_OF_A) - view_names(with_views.warehouse) == {"mart.both"}


def test_a_copy_whose_views_cannot_be_read_is_kept(with_views, monkeypatch):
    real = staging_copy_admin._dependent_views

    def read(client, schema):
        if schema == "heavy_a":
            client.execute_sql(f'SELECT "{SECRET}"')
        return real(client, schema)

    monkeypatch.setattr(staging_copy_admin, "_dependent_views", read)

    result = with_views.delete()

    assert result.exit_code == 1
    assert printed(result.output, NOT_COMPLETED) == ("heavy_a",) == copies_left(with_views)
    assert printed(result.output, "Dropped") == ("heavy_b", "heavy_c")
    assert SECRET not in result.output

    listed = with_views.invoke()

    assert listed.exit_code == 1
    assert listed.output == "Environment dev: Warehouse is unreachable\n"
