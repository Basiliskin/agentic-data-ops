import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import duckdb
import pytest
from dlt.destinations.exceptions import DatabaseException

from adops.application.ports import (
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedWarehouse,
    SchemaSnapshotStore,
    WarehouseBusy,
    WarehouseUnreachable,
)
from adops.domain.branch_environment import SchemaLayout
from adops.domain.pii import PiiTreatment
from adops.domain.redaction import RedactionRule, merge_rules, resolve
from adops.domain.schema_snapshot import TableShape
from adops.infrastructure.adops_store import (
    ReadOnlySnapshotStoreError,
    WarehouseSnapshotStore,
)
from adops.infrastructure.warehouse_connections import warehouse_destination

ORDERS = TableShape({"id": "integer", "amount": "numeric(10, 2)"})
ORDERS_RETYPED = TableShape({"id": "bigint", "amount": "numeric(12, 2)", "note": "text"})


class Warehouse:
    def __init__(self, project: Path) -> None:
        self.project = project
        self.path = project / "warehouse.duckdb"
        self.connection = ResolvedDuckDb(str(self.path))

    def store(self) -> WarehouseSnapshotStore:
        return WarehouseSnapshotStore(self.project, "duckdb", environment="dev")

    def rows(self, sql: str, *parameters: object) -> list[tuple]:
        with duckdb.connect(str(self.path)) as connection:
            return connection.execute(sql, list(parameters)).fetchall()


@pytest.fixture
def warehouse(tmp_path: Path) -> Warehouse:
    return Warehouse(tmp_path)


def test_store_implements_the_snapshot_store_port(warehouse):
    assert isinstance(warehouse.store(), SchemaSnapshotStore)


def test_first_use_creates_the_table_in_the_adops_schema_and_finds_nothing(warehouse):
    assert warehouse.store().load(warehouse.connection, "shop", "shop", "orders") is None

    assert warehouse.rows(
        "SELECT table_schema FROM information_schema.tables "
        "WHERE table_name = '_adops_schema_snapshots'"
    ) == [("adops",)]
    assert warehouse.rows("SELECT count(*) FROM adops._adops_schema_snapshots") == [(0,)]


def test_save_then_load_round_trips_the_shape(warehouse):
    store = warehouse.store()

    store.save(warehouse.connection, "shop", "shop", "orders", ORDERS)

    assert store.load(warehouse.connection, "shop", "shop", "orders") == ORDERS


def test_saving_again_replaces_the_row(warehouse):
    store = warehouse.store()

    store.save(warehouse.connection, "shop", "shop", "orders", ORDERS)
    store.save(warehouse.connection, "shop", "shop", "orders", ORDERS_RETYPED)

    assert warehouse.rows(
        "SELECT count(*) FROM adops._adops_schema_snapshots "
        "WHERE pipeline = ? AND source = ? AND table_name = ?",
        "shop",
        "shop",
        "orders",
    ) == [(1,)]
    assert store.load(warehouse.connection, "shop", "shop", "orders") == ORDERS_RETYPED


def test_a_second_store_instance_reuses_the_existing_table(warehouse):
    warehouse.store().save(warehouse.connection, "shop", "shop", "orders", ORDERS)

    later_run = warehouse.store()
    later_run.save(warehouse.connection, "shop", "shop", "customers", ORDERS_RETYPED)

    assert later_run.load(warehouse.connection, "shop", "shop", "orders") == ORDERS
    assert later_run.load(warehouse.connection, "shop", "shop", "customers") == ORDERS_RETYPED


def test_keys_differing_in_one_part_are_kept_apart(warehouse):
    store = warehouse.store()
    shapes = {
        ("shop", "shop", "orders"): ORDERS,
        ("other", "shop", "orders"): TableShape({"id": "text"}),
        ("shop", "crm", "orders"): TableShape({"id": "uuid"}),
        ("shop", "shop", "refunds"): TableShape({"id": "smallint"}),
    }

    for key, shape in shapes.items():
        store.save(warehouse.connection, *key, shape)

    assert {key: store.load(warehouse.connection, *key) for key in shapes} == shapes


def test_table_names_lists_the_saved_tables_of_one_pipeline_and_source(warehouse):
    store = warehouse.store()
    assert store.table_names(warehouse.connection, "shop", "shop") == frozenset()

    store.save(warehouse.connection, "shop", "shop", "orders", ORDERS)
    store.save(warehouse.connection, "shop", "shop", "orders__items", ORDERS)
    store.save(warehouse.connection, "other", "shop", "refunds", ORDERS)
    store.save(warehouse.connection, "shop", "crm", "contacts", ORDERS)

    assert store.table_names(warehouse.connection, "shop", "shop") == {"orders", "orders__items"}


def test_quotes_in_keys_are_stored_as_values(warehouse):
    store = warehouse.store()

    store.save(warehouse.connection, "shop", "shop", "o'rders", ORDERS)

    assert store.load(warehouse.connection, "shop", "shop", "o'rders") == ORDERS
    assert store.load(warehouse.connection, "shop", "shop", "orders") is None


def test_stored_row_holds_only_names_and_types_and_no_connection_details(tmp_path):
    path = tmp_path / "warehouse.duckdb"
    connection = ResolvedDuckDb(str(path))
    store = WarehouseSnapshotStore(tmp_path, "duckdb", environment="dev")

    store.save(connection, "shop", "shop", "orders", ORDERS)

    with duckdb.connect(str(path)) as db:
        (row,) = db.execute("SELECT * FROM adops._adops_schema_snapshots").fetchall()
    assert row[:4] == (
        "shop",
        "shop",
        "orders",
        '{"amount": "numeric(10, 2)", "id": "integer"}',
    )
    assert all(str(path) not in str(value) and "://" not in str(value) for value in row)
    assert vars(store) == {
        "_project": tmp_path,
        "_environment": "dev",
        "_warehouse_kind": "duckdb",
        "_layout": SchemaLayout.default(),
        "_read_only": False,
    }


UNREACHABLE = ResolvedConnection(
    host="127.0.0.1", port=1, database="warehouse", user="adops", password="s3cr3t-store-sentinel"
)


def assert_holds_no_driver_text(error: Exception) -> None:
    assert error.__cause__ is None and error.__context__ is None
    for text in (str(error), repr(error)):
        for leak in ("s3cr3t-store-sentinel", "127.0.0.1", "port 1", "OperationalError"):
            assert leak not in text


def test_load_from_an_unreachable_warehouse_raises_warehouse_unreachable(tmp_path):
    store = WarehouseSnapshotStore(tmp_path, "postgres", environment="dev")

    with pytest.raises(WarehouseUnreachable) as raised:
        store.load(UNREACHABLE, "shop", "shop", "orders")

    assert_holds_no_driver_text(raised.value)


def test_save_to_an_unreachable_warehouse_raises_warehouse_unreachable(tmp_path):
    store = WarehouseSnapshotStore(tmp_path, "postgres", environment="dev")

    with pytest.raises(WarehouseUnreachable) as raised:
        store.save(UNREACHABLE, "shop", "shop", "orders", ORDERS)

    assert_holds_no_driver_text(raised.value)


def other_cwd(tmp_path: Path, monkeypatch) -> Path:
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    return cwd


def test_a_relative_path_is_saved_and_loaded_in_the_project_from_any_cwd(
    warehouse, tmp_path, monkeypatch
):
    relative = ResolvedDuckDb("wh.duckdb")
    save_cwd = other_cwd(tmp_path, monkeypatch)
    warehouse.store().save(relative, "shop", "shop", "orders", ORDERS)
    monkeypatch.chdir(warehouse.project)

    assert warehouse.store().load(relative, "shop", "shop", "orders") == ORDERS
    assert (warehouse.project / "wh.duckdb").is_file()
    assert not (save_cwd / "wh.duckdb").exists()


def test_an_absolute_path_is_used_exactly(warehouse, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    warehouse.store().save(
        ResolvedDuckDb(str(elsewhere / "wh.duckdb")), "shop", "shop", "orders", ORDERS
    )

    assert (elsewhere / "wh.duckdb").is_file()
    assert not (warehouse.project / "wh.duckdb").exists()


def assert_writable(path: Path) -> None:
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS lock_probe (id INTEGER)")


def test_save_and_load_release_the_duckdb_file(warehouse):
    warehouse.store().save(warehouse.connection, "shop", "shop", "orders", ORDERS)
    assert_writable(warehouse.path)

    warehouse.store().load(warehouse.connection, "shop", "shop", "orders")
    assert_writable(warehouse.path)


def test_a_save_failing_inside_its_transaction_releases_the_duckdb_file(warehouse, monkeypatch):
    warehouse.store().save(warehouse.connection, "shop", "shop", "orders", ORDERS)
    monkeypatch.setattr("adops.infrastructure.adops_store.json.dumps", lambda *_, **__: object())

    with pytest.raises(DatabaseException):
        warehouse.store().save(warehouse.connection, "shop", "shop", "orders", ORDERS)

    assert_writable(warehouse.path)


def test_a_duckdb_file_in_a_missing_folder_is_unreachable_and_not_created(warehouse):
    with pytest.raises(WarehouseUnreachable):
        warehouse.store().save(
            ResolvedDuckDb("missing/dir/wh.duckdb"), "shop", "shop", "orders", ORDERS
        )

    assert not (warehouse.project / "missing").exists()


@pytest.mark.parametrize("call", ["save", "load"])
def test_a_duckdb_file_locked_by_another_process_is_unreachable(
    warehouse, duckdb_held_by_another_process, call
):
    store = warehouse.store()
    store.save(warehouse.connection, "shop", "shop", "orders", ORDERS)

    with (
        duckdb_held_by_another_process(warehouse.path),
        pytest.raises(WarehouseUnreachable),
    ):
        if call == "save":
            store.save(warehouse.connection, "shop", "shop", "orders", ORDERS)
        else:
            store.load(warehouse.connection, "shop", "shop", "orders")


BRANCH = SchemaLayout.for_branch("br_x")
ADOPS_SCHEMAS = (
    "SELECT schema_name FROM information_schema.schemata WHERE schema_name LIKE '%adops%'"
)


def built_destinations(monkeypatch) -> list[dict]:
    built: list[dict] = []

    def recording(*args, **kwargs):
        destination = warehouse_destination(*args, **kwargs)
        built.append(dict(destination.config_params))
        return destination

    monkeypatch.setattr("adops.infrastructure.adops_store.warehouse_destination", recording)
    return built


@pytest.mark.parametrize("layout", [{}, {"layout": SchemaLayout.default()}])
def test_the_default_layout_writes_adops_with_default_destination_options(
    warehouse, monkeypatch, layout
):
    built = built_destinations(monkeypatch)
    store = WarehouseSnapshotStore(warehouse.project, "duckdb", environment="stage", **layout)

    store.save(warehouse.connection, "shop", "shop", "orders", ORDERS)

    assert warehouse.rows(ADOPS_SCHEMAS) == [("adops",)]
    assert built and all(set(params) == {"credentials"} for params in built)


def test_a_branch_layout_builds_the_destination_without_name_normalization(warehouse, monkeypatch):
    built = built_destinations(monkeypatch)
    store = WarehouseSnapshotStore(warehouse.project, "duckdb", environment="br_x", layout=BRANCH)

    store.save(warehouse.connection, "shop", "shop", "orders", ORDERS)

    assert built and all(p["enable_dataset_name_normalization"] is False for p in built)


def test_a_branch_layout_keeps_its_snapshots_in_the_branch_adops_schema_on_duckdb(warehouse):
    stage = warehouse.store()
    branch = WarehouseSnapshotStore(warehouse.project, "duckdb", environment="br_x", layout=BRANCH)
    stage.save(warehouse.connection, "shop", "shop", "orders", ORDERS)

    branch.save(warehouse.connection, "shop", "shop", "orders", ORDERS_RETYPED)

    assert sorted(warehouse.rows(ADOPS_SCHEMAS)) == [("adops",), ("br_x__adops",)]
    assert branch.load(warehouse.connection, "shop", "shop", "orders") == ORDERS_RETYPED
    assert stage.load(warehouse.connection, "shop", "shop", "orders") == ORDERS


def test_a_branch_layout_keeps_its_snapshots_in_the_branch_adops_schema_on_postgres(
    tmp_path, postgres_warehouse
):
    branch = WarehouseSnapshotStore(tmp_path, "postgres", environment="br_x", layout=BRANCH)

    branch.save(postgres_warehouse.connection, "shop", "shop", "orders", ORDERS)

    assert {name for name in postgres_warehouse.schemas() if "adops" in name} == {"br_x__adops"}
    assert branch.load(postgres_warehouse.connection, "shop", "shop", "orders") == ORDERS


def test_the_default_layout_on_postgres_keeps_the_adops_schema(tmp_path, postgres_warehouse):
    store = WarehouseSnapshotStore(tmp_path, "postgres", environment="stage")

    store.save(postgres_warehouse.connection, "shop", "shop", "orders", ORDERS)

    assert {name for name in postgres_warehouse.schemas() if "adops" in name} == {"adops"}


STAGE = SchemaLayout.default()


@dataclass(frozen=True)
class Engine:
    kind: str
    project: Path
    connection: ResolvedWarehouse
    rows: Callable[[str], list[tuple]]
    execute: Callable[..., None]

    def store(self, layout: SchemaLayout = STAGE) -> WarehouseSnapshotStore:
        environment = "stage" if layout == STAGE else "br_x"
        return WarehouseSnapshotStore(
            self.project, self.kind, environment=environment, layout=layout
        )


@pytest.fixture(params=["duckdb", "postgres"])
def engine(request, warehouse) -> Engine:
    if request.param == "duckdb":

        def execute(*statements: str) -> None:
            with duckdb.connect(str(warehouse.path)) as db:
                for statement in statements:
                    db.execute(statement)

        return Engine("duckdb", warehouse.project, warehouse.connection, warehouse.rows, execute)
    postgres = request.getfixturevalue("postgres_warehouse")
    return Engine(
        "postgres", warehouse.project, postgres.connection, postgres.rows, postgres.execute
    )


def test_applied_record_ids_on_a_fresh_warehouse_are_empty(engine):
    assert engine.store().applied_record_ids(engine.connection) == frozenset()

    assert engine.rows(
        "SELECT table_schema FROM information_schema.tables "
        "WHERE table_name = '_adops_applied_records'"
    ) == [("adops",)]


def test_applied_record_ids_build_up_across_saves(engine):
    store = engine.store()

    store.save(engine.connection, "shop", "shop", "orders", ORDERS, applied_record_ids=["a"])
    store.save(engine.connection, "shop", "shop", "orders", ORDERS, applied_record_ids=["b"])

    assert store.applied_record_ids(engine.connection) == {"a", "b"}


def test_a_save_without_applied_record_ids_keeps_the_earlier_ones(engine):
    store = engine.store()
    store.save(engine.connection, "shop", "shop", "orders", ORDERS, applied_record_ids=["a"])

    store.save(engine.connection, "shop", "shop", "orders", ORDERS_RETYPED)

    assert store.applied_record_ids(engine.connection) == {"a"}
    assert store.load(engine.connection, "shop", "shop", "orders") == ORDERS_RETYPED


def test_an_applied_record_row_names_its_pipeline_and_table(engine):
    engine.store().save(
        engine.connection, "shop", "crm", "orders", ORDERS, applied_record_ids=["r1", "r2"]
    )

    rows = engine.rows(
        "SELECT record_id, pipeline, table_name, applied_at IS NOT NULL "
        "FROM adops._adops_applied_records ORDER BY record_id"
    )
    assert rows == [("r1", "shop", "orders", True), ("r2", "shop", "orders", True)]


def test_applied_record_ids_are_kept_apart_per_environment_schema(engine):
    stage = engine.store()
    branch = engine.store(BRANCH)

    branch.save(engine.connection, "shop", "shop", "orders", ORDERS, applied_record_ids=["r1"])

    assert stage.applied_record_ids(engine.connection) == frozenset()
    stage.save(engine.connection, "shop", "shop", "orders", ORDERS, applied_record_ids=["r2"])
    assert branch.applied_record_ids(engine.connection) == {"r1"}
    assert stage.applied_record_ids(engine.connection) == {"r2"}


def test_rollback_when_an_applied_id_is_saved_again_keeps_the_previous_snapshot(engine):
    store = engine.store()
    store.save(engine.connection, "shop", "shop", "orders", ORDERS, applied_record_ids=["r1"])

    with pytest.raises(DatabaseException):
        store.save(
            engine.connection,
            "shop",
            "shop",
            "orders",
            ORDERS_RETYPED,
            applied_record_ids=["r2", "r1"],
        )

    assert store.load(engine.connection, "shop", "shop", "orders") == ORDERS
    assert store.applied_record_ids(engine.connection) == {"r1"}


def test_rollback_when_the_snapshot_insert_fails_saves_no_applied_ids(engine, monkeypatch):
    store = engine.store()
    store.save(engine.connection, "shop", "shop", "orders", ORDERS)
    monkeypatch.setattr("adops.infrastructure.adops_store.json.dumps", lambda *_, **__: object())

    with pytest.raises(DatabaseException):
        store.save(
            engine.connection, "shop", "shop", "orders", ORDERS_RETYPED, applied_record_ids=["r1"]
        )

    monkeypatch.undo()
    assert store.applied_record_ids(engine.connection) == frozenset()
    assert store.load(engine.connection, "shop", "shop", "orders") == ORDERS


def test_applied_record_ids_from_an_unreachable_warehouse_raise_warehouse_unreachable(tmp_path):
    store = WarehouseSnapshotStore(tmp_path, "postgres", environment="stage")

    with pytest.raises(WarehouseUnreachable) as raised:
        store.applied_record_ids(UNREACHABLE)

    assert_holds_no_driver_text(raised.value)


ADOPS_TABLES = "SELECT table_name FROM information_schema.tables WHERE table_schema LIKE '%adops%'"


def reader(project: Path, kind: str, layout: SchemaLayout = STAGE) -> WarehouseSnapshotStore:
    environment = "stage" if layout == STAGE else "br_x"
    return WarehouseSnapshotStore(
        project, kind, environment=environment, layout=layout, read_only=True
    )


@pytest.fixture
def temp_root(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "system-tmp"
    root.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(root))
    return root


def test_read_only_load_of_a_missing_duckdb_file_finds_nothing_and_creates_no_file(warehouse):
    store = reader(warehouse.project, "duckdb")

    assert store.load(warehouse.connection, "shop", "shop", "orders") is None
    assert store.applied_record_ids(warehouse.connection) == frozenset()
    assert store.table_names(warehouse.connection, "shop", "shop") == frozenset()
    assert not warehouse.path.exists()
    assert not (warehouse.project / ".adops").exists()


def test_read_only_load_of_an_empty_duckdb_file_writes_nothing(warehouse, temp_root):
    duckdb.connect(str(warehouse.path)).close()
    store = reader(warehouse.project, "duckdb")

    assert store.load(warehouse.connection, "shop", "shop", "orders") is None
    assert store.applied_record_ids(warehouse.connection) == frozenset()
    assert warehouse.rows(ADOPS_SCHEMAS) == []
    assert warehouse.rows(ADOPS_TABLES) == []
    assert not (warehouse.project / ".adops" / "dlt" / "stage").exists()
    assert list(temp_root.iterdir()) == []


def test_read_only_load_of_an_adops_schema_without_tables_finds_nothing(warehouse):
    with duckdb.connect(str(warehouse.path)) as db:
        db.execute("CREATE SCHEMA adops")
    store = reader(warehouse.project, "duckdb")

    assert store.load(warehouse.connection, "shop", "shop", "orders") is None
    assert store.applied_record_ids(warehouse.connection) == frozenset()
    assert warehouse.rows(ADOPS_TABLES) == []


@pytest.mark.parametrize("layout", [STAGE, BRANCH])
def test_read_only_load_reads_what_a_writable_store_saved(engine, temp_root, layout):
    engine.store(layout).save(
        engine.connection, "shop", "shop", "orders", ORDERS, applied_record_ids=["r1"]
    )
    store = reader(engine.project, engine.kind, layout)

    assert store.load(engine.connection, "shop", "shop", "orders") == ORDERS
    assert store.load(engine.connection, "shop", "shop", "refunds") is None
    assert store.applied_record_ids(engine.connection) == frozenset({"r1"})
    assert list(temp_root.iterdir()) == []


def test_read_only_save_refuses_before_connecting_and_leaves_the_warehouse_unchanged(engine):
    engine.store().save(engine.connection, "shop", "shop", "orders", ORDERS)
    store = reader(engine.project, engine.kind)

    with pytest.raises(ReadOnlySnapshotStoreError, match="read-only"):
        store.save(engine.connection, "shop", "shop", "orders", ORDERS_RETYPED)

    assert store.load(engine.connection, "shop", "shop", "orders") == ORDERS


def test_read_only_save_refuses_even_for_an_unreachable_warehouse(tmp_path):
    with pytest.raises(ReadOnlySnapshotStoreError):
        reader(tmp_path, "postgres").save(UNREACHABLE, "shop", "shop", "orders", ORDERS)


def test_read_only_load_on_postgres_creates_no_adops_schema_or_local_state(
    tmp_path, postgres_warehouse, temp_root
):
    store = reader(tmp_path, "postgres")

    assert store.load(postgres_warehouse.connection, "shop", "shop", "orders") is None
    assert store.applied_record_ids(postgres_warehouse.connection) == frozenset()
    assert {name for name in postgres_warehouse.schemas() if "adops" in name} == set()
    assert not (tmp_path / ".adops").exists()
    assert list(temp_root.iterdir()) == []


def test_read_only_load_from_an_unreachable_warehouse_raises_warehouse_unreachable(tmp_path):
    with pytest.raises(WarehouseUnreachable) as raised:
        reader(tmp_path, "postgres").load(UNREACHABLE, "shop", "shop", "orders")

    assert_holds_no_driver_text(raised.value)


def test_read_only_load_of_a_duckdb_file_locked_by_a_writer_is_busy(
    warehouse, duckdb_held_by_another_process
):
    warehouse.store().save(warehouse.connection, "shop", "shop", "orders", ORDERS)

    with (
        duckdb_held_by_another_process(warehouse.path),
        pytest.raises(WarehouseBusy) as raised,
    ):
        reader(warehouse.project, "duckdb").load(warehouse.connection, "shop", "shop", "orders")

    assert raised.value.__context__ is None
    assert_holds_no_driver_text(raised.value)


def test_read_only_load_of_a_file_that_is_not_a_database_stays_unreachable(tmp_path):
    (tmp_path / "warehouse.duckdb").write_text("not a database")
    connection = ResolvedDuckDb("warehouse.duckdb")

    with pytest.raises(WarehouseUnreachable) as raised:
        reader(tmp_path, "duckdb").load(connection, "shop", "shop", "orders")

    assert not isinstance(raised.value, WarehouseBusy)


def test_read_only_load_keeps_the_duckdb_file_open_read_only(warehouse, monkeypatch):
    warehouse.store().save(warehouse.connection, "shop", "shop", "orders", ORDERS)
    opened: list[bool] = []
    real_connect = duckdb.connect

    def recording(database, *args, read_only=False, **kwargs):
        opened.append(read_only)
        return real_connect(database, *args, read_only=read_only, **kwargs)

    monkeypatch.setattr(duckdb, "connect", recording)

    assert (
        reader(warehouse.project, "duckdb").load(warehouse.connection, "shop", "shop", "orders")
        == ORDERS
    )
    assert opened and all(opened)


TREATMENTS = {"email": PiiTreatment.HASH, "phone": PiiTreatment.DROP}
PII_JSON_COLUMN = (
    "SELECT count(*) FROM information_schema.columns "
    "WHERE table_name = '_adops_schema_snapshots' AND column_name = 'pii_json'"
)
OLD_SNAPSHOT_TABLE = (
    "CREATE SCHEMA IF NOT EXISTS adops",
    "CREATE TABLE adops._adops_schema_snapshots (pipeline TEXT NOT NULL, source TEXT NOT NULL, "
    "table_name TEXT NOT NULL, shape_json TEXT NOT NULL, "
    "recorded_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP)",
    "INSERT INTO adops._adops_schema_snapshots (pipeline, source, table_name, shape_json) "
    """VALUES ('shop', 'shop', 'orders', '{"amount": "numeric(10, 2)", "id": "integer"}')""",
)


def test_saved_treatments_are_read_back_beside_the_shape(engine):
    store = engine.store()

    store.save(engine.connection, "shop", "shop", "orders", ORDERS, treatments=TREATMENTS)

    assert store.load_treatments(engine.connection, "shop", "shop", "orders") == TREATMENTS
    assert store.load(engine.connection, "shop", "shop", "orders") == ORDERS
    assert (
        reader(engine.project, engine.kind).load_treatments(
            engine.connection, "shop", "shop", "orders"
        )
        == TREATMENTS
    )


def test_a_save_without_treatments_reads_back_as_none_treated(engine):
    store = engine.store()

    store.save(engine.connection, "shop", "shop", "orders", ORDERS)

    assert store.load_treatments(engine.connection, "shop", "shop", "orders") == {}
    assert engine.rows(
        "SELECT shape_json FROM adops._adops_schema_snapshots WHERE table_name = 'orders'"
    ) == [('{"amount": "numeric(10, 2)", "id": "integer"}',)]


def test_a_table_never_saved_has_no_treatments(engine):
    assert engine.store().load_treatments(engine.connection, "shop", "shop", "orders") is None
    assert (
        reader(engine.project, engine.kind).load_treatments(
            engine.connection, "shop", "shop", "refunds"
        )
        is None
    )


def test_a_table_an_older_adops_created_gains_pii_json_and_its_rows_read_as_none(engine):
    engine.execute(*OLD_SNAPSHOT_TABLE)
    store = engine.store()

    assert store.load_treatments(engine.connection, "shop", "shop", "orders") is None
    assert store.load(engine.connection, "shop", "shop", "orders") == ORDERS
    assert engine.rows(PII_JSON_COLUMN) == [(1,)]
    store.save(engine.connection, "shop", "shop", "refunds", ORDERS, treatments=TREATMENTS)
    assert store.load_treatments(engine.connection, "shop", "shop", "refunds") == TREATMENTS


def test_a_read_only_store_reads_an_older_table_without_altering_it(engine):
    engine.execute(*OLD_SNAPSHOT_TABLE)
    store = reader(engine.project, engine.kind)

    assert store.load_treatments(engine.connection, "shop", "shop", "orders") is None
    assert store.load(engine.connection, "shop", "shop", "orders") == ORDERS
    assert engine.rows(PII_JSON_COLUMN) == [(0,)]


def test_a_read_only_store_of_a_missing_duckdb_file_has_no_treatments(warehouse):
    store = reader(warehouse.project, "duckdb")

    assert store.load_treatments(warehouse.connection, "shop", "shop", "orders") is None
    assert not warehouse.path.exists()


PII_JSON_OF_ORDERS = (
    "SELECT pii_json FROM adops._adops_schema_snapshots WHERE table_name = 'orders'"
)
LIBRARY, _ = merge_rules(
    {
        "ticket": RedactionRule.model_validate(
            {"pattern": r"TCK-\d+", "replace": {"style": "mask", "keep": 2}}
        )
    }
)
NOTES = resolve(["ticket", "email", "card"], LIBRARY)


def test_a_redact_column_is_saved_with_its_rules_beside_hash_and_drop_columns(engine):
    store = engine.store()
    treatments = {"email": PiiTreatment.HASH, "phone": PiiTreatment.DROP, "notes": NOTES}

    store.save(engine.connection, "shop", "shop", "orders", ORDERS, treatments=treatments)

    loaded = store.load_treatments(engine.connection, "shop", "shop", "orders")
    assert loaded == treatments
    assert loaded is not None and loaded["notes"].canonical_json() == NOTES.canonical_json()
    assert (
        reader(engine.project, engine.kind).load_treatments(
            engine.connection, "shop", "shop", "orders"
        )
        == treatments
    )


def test_a_redaction_is_saved_as_its_rule_definitions_not_only_their_names(engine):
    store = engine.store()

    store.save(engine.connection, "shop", "shop", "orders", ORDERS, treatments={"notes": NOTES})

    [(pii_json,)] = engine.rows(PII_JSON_OF_ORDERS)
    saved = json.loads(pii_json)["notes"]["redact"]
    assert [rule["name"] for rule in saved] == ["ticket", "email", "card"]
    assert saved[0]["pattern"] == r"TCK-\d+"
    assert saved[0]["replace"] == {"style": "mask", "keep": 2, "char": "*"}
    assert saved[2]["validator"] == "luhn"


def test_hash_and_drop_treatments_are_saved_exactly_as_before(engine):
    engine.store().save(engine.connection, "shop", "shop", "orders", ORDERS, treatments=TREATMENTS)

    assert engine.rows(PII_JSON_OF_ORDERS) == [('{"email": "hash", "phone": "drop"}',)]


def test_a_pii_json_an_earlier_adops_saved_still_reads(engine):
    store = engine.store()
    store.save(engine.connection, "shop", "shop", "orders", ORDERS)
    engine.execute(
        'UPDATE adops._adops_schema_snapshots SET pii_json = \'{"email": "hash"}\' '
        "WHERE table_name = 'orders'"
    )

    assert store.load_treatments(engine.connection, "shop", "shop", "orders") == {
        "email": PiiTreatment.HASH
    }
