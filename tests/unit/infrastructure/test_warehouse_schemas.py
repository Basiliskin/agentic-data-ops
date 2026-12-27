import multiprocessing
from datetime import UTC, datetime
from multiprocessing.queues import Queue
from multiprocessing.synchronize import Barrier
from pathlib import Path

import dlt
import duckdb
import pytest

from adops.application.drop_branch import BranchState, WarehouseSchemas, drop_branch
from adops.application.ports import (
    LOADED,
    LoadRecord,
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedWarehouse,
    WarehouseUnreachable,
)
from adops.domain.branch_environment import SchemaLayout
from adops.domain.freshness import AlertedState
from adops.domain.schema_snapshot import TableShape
from adops.infrastructure import adops_store, warehouse_schemas
from adops.infrastructure.adops_store import (
    APPLIED_RECORDS_TABLE,
    DEPLOY_STATE_TABLE,
    FINGERPRINT_TABLE,
    FRESHNESS_STATE_TABLE,
    LOAD_HISTORY_TABLE,
    SNAPSHOT_TABLE,
    WarehouseDeployStateStore,
    WarehouseFingerprintStore,
    WarehouseFreshnessStore,
    WarehouseLoadHistoryStore,
    WarehouseSnapshotStore,
)
from adops.infrastructure.staging_load import staging_schema
from adops.infrastructure.warehouse_connections import warehouse_destination
from adops.infrastructure.warehouse_lock import PIPELINE_LOCK_NAMESPACE
from adops.infrastructure.warehouse_schemas import (
    ADOPS_DDL_LOCK_KEY,
    LocalBranchState,
    WarehouseSchemaAdmin,
    create_adops_tables,
    scratch_client,
    table_columns,
)

SENTINEL_PASSWORD = "s3cr3t-drop-branch-sentinel"
STAGE_IDENTITY = "a" * 64

STAGE_SCHEMAS = {"raw_shop", "raw_shop_staging", "analytics", "adops"}
NEIGHBOURS = {
    "br_feat2__analytics",
    "br_fea__analytics",
    "br_featx_analytics",
    "br_feat_%_analytics",
    "br_other__adops",
}
FEAT = {
    "br_feat__raw_shop",
    "br_feat__raw_shop_staging",
    "br_feat__analytics",
    'br_feat__we"ird%',
}


class DuckDbWarehouse:
    def __init__(self, project: Path) -> None:
        self.path = project / "stage.duckdb"
        self.connection = ResolvedDuckDb(str(self.path))

    def execute(self, *statements: str) -> None:
        with duckdb.connect(str(self.path)) as connection:
            for statement in statements:
                connection.execute(statement)

    def schemas(self) -> set[str]:
        with duckdb.connect(str(self.path)) as connection:
            rows = connection.execute(
                "SELECT schema_name FROM information_schema.schemata "
                "WHERE catalog_name = current_database()"
            ).fetchall()
        return {name for (name,) in rows}


class Warehouses:
    def __init__(self, kind: str, project: Path, warehouse) -> None:
        self.kind = kind
        self.project = project
        self.warehouse = warehouse

    @property
    def connection(self):
        return self.warehouse.connection

    def admin(self) -> WarehouseSchemaAdmin:
        return WarehouseSchemaAdmin(self.project, self.kind, STAGE_IDENTITY)

    def create(self, schemas: set[str]) -> None:
        statements = []
        for name in sorted(schemas):
            quoted = '"' + name.replace('"', '""') + '"'
            statements += [
                f"CREATE SCHEMA {quoted}",
                f"CREATE TABLE {quoted}.orders (id INTEGER)",
            ]
        self.warehouse.execute(*statements)

    def settings(self) -> str:
        if isinstance(self.connection, ResolvedDuckDb):
            warehouse = f"{{type: duckdb, path: '{self.connection.path}'}}"
        else:
            c = self.connection
            warehouse = (
                f"{{type: postgres, host: {c.host}, port: {c.port}, database: {c.database}, "
                f"user: {c.user}, password_env: STAGE_WAREHOUSE_PASSWORD}}"
            )
        return f"""
environments:
  dev:
    warehouse: {{type: duckdb, path: dev.duckdb}}
    sources: {{}}
  stage:
    warehouse: {warehouse}
    sources:
      shop: {{type: postgres, host: src, port: 5432, database: s, user: s,
             password_env: STAGE_SHOP_PASSWORD}}
"""

    def env(self) -> dict[str, str]:
        if isinstance(self.connection, ResolvedConnection):
            return {"STAGE_WAREHOUSE_PASSWORD": self.connection.password}
        return {}


@pytest.fixture(params=["duckdb", "postgres"])
def warehouses(request, tmp_path: Path) -> Warehouses:
    if request.param == "duckdb":
        return Warehouses("duckdb", tmp_path, DuckDbWarehouse(tmp_path))
    return Warehouses("postgres", tmp_path, request.getfixturevalue("postgres_warehouse"))


def test_drop_branch_removes_exactly_the_branchs_schemas(warehouses):
    warehouses.create(STAGE_SCHEMAS | NEIGHBOURS | FEAT)
    warehouses.warehouse.execute(
        "CREATE VIEW br_feat__analytics.orders_view AS SELECT * FROM br_feat__raw_shop.orders",
        "CREATE VIEW br_feat__analytics.stage_orders AS SELECT * FROM raw_shop.orders",
    )
    before = warehouses.warehouse.schemas()

    dropped = drop_branch(
        warehouses.settings(),
        "feat",
        warehouses.env(),
        warehouses.admin(),
        LocalBranchState(warehouses.project),
    )

    assert set(dropped.schemas) == FEAT
    assert warehouses.warehouse.schemas() == before - FEAT
    assert STAGE_SCHEMAS | NEIGHBOURS <= warehouses.warehouse.schemas()


def test_drop_branch_drops_the_branchs_staging_copy_and_keeps_stages(warehouses):
    branch_copy = staging_schema(SchemaLayout.for_branch("br_feat"), "shop", "shop", "orders")
    stage_copy = staging_schema(SchemaLayout.default(), "shop", "shop", "orders")
    warehouses.create({branch_copy, stage_copy})

    dropped = drop_branch(
        warehouses.settings(),
        "feat",
        warehouses.env(),
        warehouses.admin(),
        LocalBranchState(warehouses.project),
    )

    assert dropped.schemas == (branch_copy,)
    assert stage_copy in warehouses.warehouse.schemas()
    assert branch_copy not in warehouses.warehouse.schemas()


def test_dropping_a_branch_twice_succeeds(warehouses):
    warehouses.create(STAGE_SCHEMAS | FEAT)
    state = LocalBranchState(warehouses.project)

    def drop():
        return drop_branch(
            warehouses.settings(), "feat", warehouses.env(), warehouses.admin(), state
        )

    first, second = drop(), drop()

    assert set(first.schemas) == FEAT and second.schemas == ()
    assert STAGE_SCHEMAS <= warehouses.warehouse.schemas()


def test_list_schemas_returns_every_schema_in_the_warehouse(warehouses):
    warehouses.create({"br_feat__analytics", "analytics"})

    listed = warehouses.admin().list_schemas(warehouses.connection)

    assert {"br_feat__analytics", "analytics"} <= set(listed)
    assert set(listed) == warehouses.warehouse.schemas()


def test_none_exist_is_true_only_when_every_raw_table_is_absent(warehouses):
    warehouses.create({"raw_shop", "raw_crm_other", "analytics"})
    admin = warehouses.admin()
    absent = {("shop", "customers"), ("crm", "orders"), ("events", "orders")}

    assert admin.none_exist(warehouses.connection, absent) is True
    assert admin.none_exist(warehouses.connection, absent | {("shop", "orders")}) is False


def test_none_exist_is_false_for_no_tables(warehouses):
    assert warehouses.admin().none_exist(warehouses.connection, set()) is False


def test_none_exist_finds_a_table_by_the_name_dlt_loads_it_under(warehouses):
    warehouses.warehouse.execute(
        "CREATE SCHEMA raw_shop", "CREATE TABLE raw_shop.order_items (id INTEGER)"
    )

    assert warehouses.admin().none_exist(warehouses.connection, {("shop", "OrderItems")}) is False


def test_none_exist_tells_a_double_underscore_table_from_its_neighbour(warehouses):
    warehouses.warehouse.execute(
        "CREATE SCHEMA raw_shop", "CREATE TABLE raw_shop.orders__items (id INTEGER)"
    )
    admin = warehouses.admin()

    assert admin.none_exist(warehouses.connection, {("shop", "orders__items")}) is False
    assert admin.none_exist(warehouses.connection, {("shop", "orders_items")}) is True


def test_none_exist_leaves_no_state_folder_behind(warehouses):
    warehouses.admin().none_exist(warehouses.connection, {("shop", "orders")})

    assert not (warehouses.project / ".adops").exists()


def test_dropping_a_schema_that_is_gone_succeeds(warehouses):
    warehouses.create({"analytics"})
    admin = warehouses.admin()

    admin.drop(warehouses.connection, "br_feat__raw_shop_staging")

    assert "analytics" in warehouses.warehouse.schemas()


def test_a_drop_takes_the_schemas_tables_with_it(warehouses):
    warehouses.create({"br_feat__raw_shop"})

    warehouses.admin().drop(warehouses.connection, "br_feat__raw_shop")

    assert "br_feat__raw_shop" not in warehouses.warehouse.schemas()


def test_the_admin_leaves_the_branchs_state_folder_alone(warehouses):
    warehouses.create({"br_feat__analytics"})

    warehouses.admin().drop(warehouses.connection, "br_feat__analytics")

    assert not (warehouses.project / ".adops" / "dlt" / "br_feat").exists()


def test_the_duckdb_file_is_released_after_a_drop(tmp_path):
    warehouse = DuckDbWarehouse(tmp_path)
    warehouse.execute("CREATE SCHEMA br_feat__analytics")
    admin = WarehouseSchemaAdmin(tmp_path, "duckdb", STAGE_IDENTITY)

    admin.list_schemas(warehouse.connection)
    admin.drop(warehouse.connection, "br_feat__analytics")

    warehouse.execute("CREATE TABLE lock_probe (id INTEGER)")


UNREACHABLE = ResolvedConnection(
    host="127.0.0.1", port=1, database="warehouse", user="adops", password=SENTINEL_PASSWORD
)


def assert_holds_no_driver_text(error: Exception) -> None:
    assert error.__cause__ is None and error.__context__ is None
    for text in (str(error), repr(error)):
        for leak in (SENTINEL_PASSWORD, "127.0.0.1", "port 1", "OperationalError", ".duckdb"):
            assert leak not in text


def call(admin: WarehouseSchemaAdmin, method: str, warehouse) -> None:
    if method == "list":
        admin.list_schemas(warehouse)
    elif method == "none_exist":
        admin.none_exist(warehouse, {("shop", "orders")})
    else:
        admin.drop(warehouse, "br_feat__analytics")


@pytest.mark.parametrize("method", ["list", "drop", "none_exist"])
def test_an_unreachable_postgres_raises_warehouse_unreachable_without_driver_text(tmp_path, method):
    with pytest.raises(WarehouseUnreachable) as raised:
        call(WarehouseSchemaAdmin(tmp_path, "postgres", STAGE_IDENTITY), method, UNREACHABLE)

    assert_holds_no_driver_text(raised.value)


@pytest.mark.parametrize("method", ["list", "drop", "none_exist"])
def test_a_duckdb_file_locked_by_another_process_is_unreachable(
    tmp_path, duckdb_held_by_another_process, method
):
    warehouse = DuckDbWarehouse(tmp_path)
    warehouse.execute("CREATE SCHEMA br_feat__analytics")

    with (
        duckdb_held_by_another_process(warehouse.path),
        pytest.raises(WarehouseUnreachable) as raised,
    ):
        call(WarehouseSchemaAdmin(tmp_path, "duckdb", STAGE_IDENTITY), method, warehouse.connection)

    assert_holds_no_driver_text(raised.value)
    assert "br_feat__analytics" in warehouse.schemas()


def test_a_failing_statement_raises_warehouse_unreachable_without_driver_text(
    tmp_path, monkeypatch
):
    warehouse = DuckDbWarehouse(tmp_path)
    warehouse.execute("CREATE SCHEMA analytics")

    def failing_statement(*_):
        raise RuntimeError(f"OperationalError at postgresql://adops:{SENTINEL_PASSWORD}@db/wh")

    monkeypatch.setattr("adops.infrastructure.warehouse_schemas._drop_schema", failing_statement)

    with pytest.raises(WarehouseUnreachable) as raised:
        admin = WarehouseSchemaAdmin(tmp_path, "duckdb", STAGE_IDENTITY)
        admin.drop(warehouse.connection, "analytics")

    assert_holds_no_driver_text(raised.value)


def make_dirs(project: Path, *relative: str) -> None:
    for path in relative:
        (project / path).mkdir(parents=True)
        (project / path / "state.json").write_text("{}")


def test_only_the_branchs_state_folder_is_deleted(tmp_path):
    make_dirs(tmp_path, ".adops/dlt/br_feat/pipe", ".adops/dlt/br_feat2", ".adops/dlt/stage")
    warehouse = DuckDbWarehouse(tmp_path)
    warehouse.execute("CREATE SCHEMA analytics")

    LocalBranchState(tmp_path).delete("br_feat")

    assert not (tmp_path / ".adops/dlt/br_feat").exists()
    assert (tmp_path / ".adops/dlt/br_feat2/state.json").is_file()
    assert (tmp_path / ".adops/dlt/stage/state.json").is_file()
    assert warehouse.path.is_file()


def test_a_branch_without_a_state_folder_is_fine(tmp_path):
    make_dirs(tmp_path, ".adops/dlt/stage")

    LocalBranchState(tmp_path).delete("br_feat")

    assert (tmp_path / ".adops/dlt/stage/state.json").is_file()


@pytest.mark.parametrize(
    "name", ["", "br_", "stage", "dev", "br_../stage", "../br_feat", "br_feat/..", "br_Feat"]
)
def test_a_name_that_is_not_a_branch_environment_deletes_nothing(tmp_path, name):
    make_dirs(tmp_path, ".adops/dlt/stage", ".adops/dlt/br_feat")

    with pytest.raises(ValueError):
        LocalBranchState(tmp_path).delete(name)

    assert (tmp_path / ".adops/dlt/stage/state.json").is_file()
    assert (tmp_path / ".adops/dlt/br_feat/state.json").is_file()


def test_the_adapters_satisfy_the_ports(tmp_path):
    assert isinstance(WarehouseSchemaAdmin(tmp_path, "duckdb", STAGE_IDENTITY), WarehouseSchemas)
    assert isinstance(LocalBranchState(tmp_path), BranchState)


STARTED_AT = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)
LOAD = LoadRecord("run-1", "shop", "stage", "orders", "sync", "orders", LOADED, None, None, 1)


def _write_fingerprint(project: Path, kind: str, warehouse: ResolvedWarehouse) -> None:
    WarehouseFingerprintStore(project, kind, warehouse, environment="stage").save("shop", "s", "f")


def _write_load_history(project: Path, kind: str, warehouse: ResolvedWarehouse) -> None:
    WarehouseLoadHistoryStore(project, kind, warehouse, environment="stage").record([LOAD])


def _write_deploy_state(project: Path, kind: str, warehouse: ResolvedWarehouse) -> None:
    WarehouseDeployStateStore(project, kind, warehouse, environment="stage").save_marker("m")


def _write_schema_snapshot(project: Path, kind: str, warehouse: ResolvedWarehouse) -> None:
    WarehouseSnapshotStore(project, kind, environment="stage").save(
        warehouse, "shop", "shop", "orders", TableShape({"id": "integer"})
    )


def _write_freshness_state(project: Path, kind: str, warehouse: ResolvedWarehouse) -> None:
    WarehouseFreshnessStore(project, kind, warehouse, environment="stage").save(
        AlertedState("shop", "orders", STARTED_AT, None)
    )


STORE_WRITES = {
    "step_fingerprint": (_write_fingerprint, adops_store, [FINGERPRINT_TABLE]),
    "load_history": (_write_load_history, adops_store, [LOAD_HISTORY_TABLE]),
    "deploy_state": (_write_deploy_state, adops_store, [DEPLOY_STATE_TABLE]),
    "schema_snapshot": (
        _write_schema_snapshot,
        adops_store,
        [SNAPSHOT_TABLE, APPLIED_RECORDS_TABLE],
    ),
    "freshness_state": (_write_freshness_state, adops_store, [FRESHNESS_STATE_TABLE]),
}
ROUNDS = 5


def _race_rounds(
    store: str,
    project: Path,
    warehouse: ResolvedConnection,
    start: Barrier,
    results: Queue,
) -> None:
    write = STORE_WRITES[store][0]
    for _ in range(ROUNDS):
        start.wait()
        try:
            write(project, "postgres", warehouse)
            results.put((store, None))
        except Exception as error:
            results.put((store, repr(error)))


@pytest.mark.parametrize(
    "stores",
    [
        ("step_fingerprint", "step_fingerprint"),
        ("schema_snapshot", "schema_snapshot"),
        ("load_history", "freshness_state"),
        ("deploy_state", "schema_snapshot"),
    ],
)
def test_concurrent_first_creation_race_on_postgres_succeeds_for_both_creators(
    tmp_path, postgres_warehouse, stores
):
    spawn = multiprocessing.get_context("spawn")
    start = spawn.Barrier(len(stores) + 1)
    results = spawn.Queue()
    creators = [
        spawn.Process(
            target=_race_rounds,
            args=(store, tmp_path / str(index), postgres_warehouse.connection, start, results),
        )
        for index, store in enumerate(stores)
    ]
    for creator in creators:
        creator.start()
    try:
        for _ in range(ROUNDS):
            postgres_warehouse.execute("DROP SCHEMA IF EXISTS adops CASCADE")
            start.wait(timeout=60)
            outcomes = sorted(results.get(timeout=60) for _ in stores)

            assert outcomes == sorted((store, None) for store in stores)
            for table in {table for store in stores for table in STORE_WRITES[store][2]}:
                assert postgres_warehouse.rows(
                    "SELECT count(*) FROM information_schema.tables "
                    "WHERE table_schema = 'adops' AND table_name = %s",
                    table,
                ) == [(1,)]
    finally:
        start.abort()
        for creator in creators:
            creator.kill()
            creator.join()


@pytest.mark.parametrize("store", STORE_WRITES)
def test_each_store_creates_its_tables_through_the_shared_helper(
    warehouses, monkeypatch, tmp_path, store
):
    write, module, tables = STORE_WRITES[store]
    created: list[str] = []

    def spy(client, wanted, added_columns=None):
        created.extend(wanted)
        create_adops_tables(client, wanted, added_columns)

    monkeypatch.setattr(module, "create_adops_tables", spy)

    write(warehouses.project, warehouses.kind, warehouses.connection)

    assert created == tables
    assert not (warehouses.project / ".adops").exists()


def test_creating_adops_tables_on_duckdb_is_idempotent_and_takes_no_lock(tmp_path):
    with duckdb_client(tmp_path) as client:
        create_adops_tables(client, {"_t": "id INTEGER PRIMARY KEY"})
        client.execute_sql("INSERT INTO adops._t VALUES (1)")
        create_adops_tables(client, {"_t": "id INTEGER PRIMARY KEY"})

        assert client.execute_sql("SELECT id FROM adops._t") == [(1,)]


def test_the_ddl_lock_is_released_with_its_transaction_on_postgres(postgres_warehouse):
    with postgres_client(postgres_warehouse) as client:
        create_adops_tables(client, {"_t": "id INTEGER"})

        assert client.execute_sql(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
        ) == [(0,)]


def test_a_failing_ddl_on_postgres_is_raised_and_rolled_back(postgres_warehouse):
    with postgres_client(postgres_warehouse) as client:
        with pytest.raises(Exception, match="no_such_type"):
            create_adops_tables(client, {"_ok": "id INTEGER", "_bad": "id no_such_type"})

        assert client.execute_sql(
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'adops'"
        ) == [(0,)]


@pytest.mark.parametrize("client", ["duckdb", "postgres"])
def test_an_added_column_is_altered_into_a_table_that_lacks_it_and_kept_after(
    tmp_path, request, client
):
    opened = (
        duckdb_client(tmp_path)
        if client == "duckdb"
        else postgres_client(request.getfixturevalue("postgres_warehouse"))
    )
    with opened as client:
        create_adops_tables(client, {"_t": "id INTEGER"})
        client.execute_sql("INSERT INTO adops._t VALUES (1)")
        create_adops_tables(client, {"_t": "id INTEGER, flag BOOLEAN"}, {"_t": {"flag": "BOOLEAN"}})
        create_adops_tables(client, {"_t": "id INTEGER, flag BOOLEAN"}, {"_t": {"flag": "BOOLEAN"}})

        assert table_columns(client, "_t") == {"id", "flag"}
        assert client.execute_sql("SELECT id, flag FROM adops._t") == [(1, None)]


def test_a_table_that_has_its_added_columns_is_not_altered(tmp_path):
    with duckdb_client(tmp_path) as client:
        statements: list[str] = []
        execute = client.execute_sql

        def spy(sql, *args):
            statements.append(sql)
            return execute(sql, *args)

        client.execute_sql = spy
        create_adops_tables(client, {"_t": "id INTEGER, flag BOOLEAN"}, {"_t": {"flag": "BOOLEAN"}})

        assert not any(statement.startswith("ALTER") for statement in statements)


def test_table_columns_is_empty_for_a_missing_table(tmp_path):
    with duckdb_client(tmp_path) as client:
        assert table_columns(client, "_missing") == set()


def test_an_added_column_runs_in_the_locked_ddl_transaction_on_postgres(
    postgres_warehouse,
):
    with postgres_client(postgres_warehouse) as client:
        with pytest.raises(Exception, match="no_such_type"):
            create_adops_tables(client, {"_t": "id INTEGER"}, {"_t": {"flag": "no_such_type"}})

        assert client.execute_sql(
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'adops'"
        ) == [(0,)]


def test_the_ddl_lock_key_is_apart_from_the_pipeline_lock_namespace():
    namespace, key = ADOPS_DDL_LOCK_KEY

    assert namespace != PIPELINE_LOCK_NAMESPACE
    assert all(-(2**31) <= part < 2**31 for part in (namespace, key))


def test_a_scratch_client_leaves_no_folder_behind(tmp_path, monkeypatch):
    temp_root = tmp_path / "tmp"
    temp_root.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temp_root))

    with duckdb_client(tmp_path) as client:
        assert client.execute_sql("SELECT 1") == [(1,)]
        assert len(list(temp_root.iterdir())) == 1

    assert list(temp_root.iterdir()) == []


def duckdb_client(project: Path):
    destination = warehouse_destination("duckdb", ResolvedDuckDb("w.duckdb"), project)
    return scratch_client("adops_test", destination, "adops", environment="stage")


def postgres_client(warehouse):
    destination = warehouse_destination("postgres", warehouse.connection, Path("."))
    return scratch_client("adops_test", destination, "adops", environment="stage")


def test_the_schemas_pipeline_checks_stages_identity_before_dlt_builds_it(tmp_path, monkeypatch):
    events: list[tuple] = []
    monkeypatch.setattr(
        warehouse_schemas,
        "ensure_warehouse_identity",
        lambda state_dir, identity: events.append(("check", state_dir, identity)),
    )
    real_pipeline = dlt.pipeline

    def recording_pipeline(*args, **kwargs):
        events.append(("pipeline", kwargs["pipelines_dir"]))
        return real_pipeline(*args, **kwargs)

    monkeypatch.setattr(warehouse_schemas.dlt, "pipeline", recording_pipeline)
    warehouse = DuckDbWarehouse(tmp_path)

    WarehouseSchemaAdmin(tmp_path, "duckdb", STAGE_IDENTITY).list_schemas(warehouse.connection)

    state = tmp_path / ".adops" / "dlt" / "stage"
    assert events == [("check", state, STAGE_IDENTITY), ("pipeline", str(state))]


def test_the_schemas_pipeline_moves_a_stage_folder_of_another_warehouse_aside(tmp_path):
    warehouse = DuckDbWarehouse(tmp_path)
    WarehouseSchemaAdmin(tmp_path, "duckdb", "1" * 64).list_schemas(warehouse.connection)

    WarehouseSchemaAdmin(tmp_path, "duckdb", STAGE_IDENTITY).list_schemas(warehouse.connection)

    assert len(list((tmp_path / ".adops" / "dlt").glob("stage.moved-*"))) == 1
