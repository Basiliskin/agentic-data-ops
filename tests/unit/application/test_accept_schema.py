from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest
from fakes import (
    DUCKDB_PATH,
    DUCKDB_SETTINGS,
    ENV,
    ITEM_KEYS,
    MONGO_ENV,
    MONGO_PIPELINE,
    MONGO_SETTINGS,
    ORDER_DOC,
    PIPELINE,
    SETTINGS,
    SOURCE_PASSWORD,
    WAREHOUSE_PASSWORD,
    FakeSnapshotStore,
    FixedClock,
    RecordingSync,
    StrictEnv,
    document_facts,
    facts_with_types,
    with_approval,
)

from adops.application.accept_schema import (
    AcceptedSchema,
    AlreadyCovered,
    FoundSchemaChanges,
    NewRecord,
    NothingToRecord,
    accept_schema,
    apply_schema_acceptance,
    find_schema_changes,
    plan_accepted_record,
    refuse_heavy_reloads,
)
from adops.application.ports import ResolvedDuckDb
from adops.application.run_pipeline import HeavyReadStopError, StepError, run_pipeline
from adops.application.secrets import MissingSecretError
from adops.domain.accepted_change_record import AcceptedChangeRecord
from adops.domain.checks import SourceFacts
from adops.domain.document_shape import ChildLoadFacts
from adops.domain.errors import PipelineValidationError
from adops.domain.heavy_read import HeavyFacts
from adops.domain.pii import EnvironmentKind, PiiTreatment
from adops.domain.redaction import BUILTIN_RULES, resolve
from adops.domain.schema_snapshot import BreakingChange, BreakingChangeKind, TableShape

ORDERS_BEFORE = {"id": "integer", "updated_at": "timestamptz", "customer_id": "integer"}
CHANGED_ORDERS = {"id": "integer", "updated_at": "timestamptz", "note": "text"}

TWO_SOURCES = """
name: shop
steps:
  - name: orders
    source: shop
    tables:
      - {name: orders, mode: incremental, primary_key: id, cursor: updated_at}
  - name: crm_contacts
    source: crm
    tables:
      - {name: contacts, mode: full_refresh, primary_key: id}
"""

ORDERS_TWICE = """
name: shop
steps:
  - name: first
    source: shop
    tables:
      - {name: orders, mode: full_refresh, primary_key: id}
  - name: second
    source: shop
    tables:
      - {name: orders, mode: full_refresh, primary_key: id}
"""


def accept(
    table="orders",
    pipeline=PIPELINE,
    environment="dev",
    env=ENV,
    sync=None,
    store=None,
    settings=SETTINGS,
):
    return accept_schema(
        pipeline,
        settings,
        environment,
        table,
        env,
        sync or RecordingSync(),
        store if store is not None else FakeSnapshotStore(),
    )


def test_saves_the_measured_shape_under_the_steps_pipeline_and_source():
    sync = RecordingSync(source_facts={"orders": facts_with_types(CHANGED_ORDERS)})
    store = FakeSnapshotStore()

    accepted = accept(sync=sync, store=store)

    assert accepted == AcceptedSchema("shop", "dev", "orders", "orders", TableShape(CHANGED_ORDERS))
    assert store.shapes == {("shop", "shop", "orders"): TableShape(CHANGED_ORDERS)}
    assert [w.password for w in store.warehouses] == [WAREHOUSE_PASSWORD, WAREHOUSE_PASSWORD]
    assert [c.password for c in sync.connections] == [SOURCE_PASSWORD]


def test_preflights_only_the_accepted_table():
    sync = RecordingSync()
    preflighted = []
    original = sync.preflight

    def preflight(step, source, warehouse, batched):
        preflighted.append([table.name for table in step.tables])
        return original(step, source, warehouse, batched)

    sync.preflight = preflight

    accept("order_items", sync=sync)

    assert preflighted == [["order_items"]]
    assert sync.batched == [{"order_items"}]


def test_the_next_run_passes_against_the_accepted_shape():
    store = FakeSnapshotStore({("shop", "shop", "orders"): TableShape(ORDERS_BEFORE)})
    changed = RecordingSync(source_facts={"orders": facts_with_types(CHANGED_ORDERS)})

    halted = run_pipeline(PIPELINE, SETTINGS, "dev", ENV, changed, store, FixedClock())
    accept(sync=changed, store=store)
    passed = run_pipeline(PIPELINE, SETTINGS, "dev", ENV, changed, store, FixedClock())

    assert "Breaking Change in orders: customer_id dropped" in (halted.steps[1].error or "")
    assert changed.nullable == [("orders", "orders", ("customer_id",))]
    assert passed.succeeded


def test_a_secret_of_another_source_is_not_needed():
    env = {"SHOP_DB_PASSWORD": SOURCE_PASSWORD, "WAREHOUSE_PASSWORD": WAREHOUSE_PASSWORD}
    store = FakeSnapshotStore()

    accept(pipeline=TWO_SOURCES, env=env, store=store)

    assert set(store.shapes) == {("shop", "shop", "orders")}


def test_missing_secret_of_the_accepted_source_is_named():
    with pytest.raises(MissingSecretError, match="SHOP_DB_PASSWORD"):
        accept(env={"WAREHOUSE_PASSWORD": WAREHOUSE_PASSWORD})


def test_unknown_table_is_a_validation_error_and_saves_nothing():
    store = FakeSnapshotStore()

    with pytest.raises(PipelineValidationError) as error:
        accept("refunds", store=store)

    assert error.value.problems == ("refunds: no Step in Pipeline shop copies it",)
    assert store.saves == []


def test_table_in_two_steps_is_ambiguous_and_saves_nothing():
    store = FakeSnapshotStore()

    with pytest.raises(PipelineValidationError) as error:
        accept(pipeline=ORDERS_TWICE, store=store)

    assert error.value.problems == ("orders: copied by more than one Step (first, second)",)
    assert store.saves == []


def test_table_missing_in_the_source_is_refused_and_saves_nothing():
    sync = RecordingSync(source_facts={"orders": SourceFacts(False, frozenset())})
    store = FakeSnapshotStore()

    with pytest.raises(StepError, match="orders not found in Source shop; nothing accepted"):
        accept(sync=sync, store=store)

    assert store.saves == []


def test_unknown_environment_names_the_available_ones():
    with pytest.raises(PipelineValidationError, match=r"available: dev, prod"):
        accept(environment="staging")


def test_step_source_missing_from_the_environment_is_a_validation_error():
    with pytest.raises(PipelineValidationError, match=r"steps\[0\]\.source"):
        accept(environment="prod")


def test_dropped_columns_are_made_nullable_before_the_shape_is_saved():
    store = FakeSnapshotStore({("shop", "shop", "orders"): TableShape(ORDERS_BEFORE)})
    sync = RecordingSync(source_facts={"orders": facts_with_types(CHANGED_ORDERS)})
    order: list[str] = []
    record_nullable = sync.make_columns_nullable

    def make_columns_nullable(step, table, warehouse, columns):
        order.append("nullable")
        record_nullable(step, table, warehouse, columns)

    sync.make_columns_nullable = make_columns_nullable
    store.fail_save = RuntimeError("save after nullable")

    with pytest.raises(RuntimeError):
        accept(sync=sync, store=store)

    assert order == ["nullable"]
    assert [w.password for w in sync.connections] == [SOURCE_PASSWORD, WAREHOUSE_PASSWORD]


def test_accepted_result_names_the_columns_made_nullable():
    store = FakeSnapshotStore({("shop", "shop", "orders"): TableShape(ORDERS_BEFORE)})
    sync = RecordingSync(source_facts={"orders": facts_with_types(CHANGED_ORDERS)})

    accepted = accept(sync=sync, store=store)

    assert accepted.nullable_columns == ("customer_id",)
    assert store.shapes[("shop", "shop", "orders")] == TableShape(CHANGED_ORDERS)


@pytest.mark.parametrize(
    "previous",
    [None, {"id": "integer", "updated_at": "timestamp"}],
    ids=["first-accept", "retype-only"],
)
def test_nothing_is_made_nullable_without_a_dropped_column(previous):
    shapes = {} if previous is None else {("shop", "shop", "orders"): TableShape(previous)}
    sync = RecordingSync(source_facts={"orders": facts_with_types(CHANGED_ORDERS)})

    accepted = accept(sync=sync, store=FakeSnapshotStore(shapes))

    assert sync.nullable == []
    assert accepted.nullable_columns == ()


def test_a_transform_step_in_the_pipeline_is_not_a_candidate():
    pipeline = (
        PIPELINE
        + """  - {name: transform, type: transform, project: dbt}
"""
    )

    accepted = accept(table="products", pipeline=pipeline)

    assert accepted.step == "products"


def test_a_duckdb_warehouse_needs_no_warehouse_secret():
    sync = RecordingSync(source_facts={"orders": facts_with_types(CHANGED_ORDERS)})
    store = FakeSnapshotStore({("shop", "shop", "orders"): TableShape(ORDERS_BEFORE)})

    accepted = accept(
        env=StrictEnv({"SHOP_DB_PASSWORD": SOURCE_PASSWORD}),
        settings=DUCKDB_SETTINGS,
        sync=sync,
        store=store,
    )

    duckdb = ResolvedDuckDb(path=DUCKDB_PATH)
    assert accepted.nullable_columns == ("customer_id",)
    assert store.shapes[("shop", "shop", "orders")] == TableShape(CHANGED_ORDERS)
    assert store.warehouses == [duckdb, duckdb, duckdb]
    assert sync.connections[1:] == [duckdb]


STAGE_SETTINGS = SETTINGS.replace(
    "  prod:\n",
    """  stage:
    warehouse:
      type: postgres
      host: warehouse-stage.internal
      port: 5432
      database: warehouse
      user: adops
      password_env: WAREHOUSE_PASSWORD
    sources:
      shop:
        type: postgres
        host: shop-stage.internal
        port: 5432
        database: shop
        user: shop
        password_env: SHOP_DB_PASSWORD
  prod:
""",
)

CUSTOMER_ID_DROPPED = BreakingChange("customer_id", BreakingChangeKind.DROPPED, "integer")
UPDATED_AT_RETYPED = BreakingChange(
    "updated_at", BreakingChangeKind.RETYPED, "timestamp", "timestamptz"
)
NOW = datetime(2026, 11, 22, 9, 30, 5, tzinfo=UTC)


def find(store, sync, environment="dev", settings=SETTINGS, environment_name=None):
    return find_schema_changes(
        PIPELINE, settings, environment, "orders", ENV, sync, store, environment_name
    )


def test_find_reports_the_changes_and_changes_nothing():
    store = FakeSnapshotStore({("shop", "shop", "orders"): TableShape(ORDERS_BEFORE)})
    sync = RecordingSync(source_facts={"orders": facts_with_types(CHANGED_ORDERS)})

    found = find(store, sync)

    assert found.had_previous_snapshot
    assert found.changes == (CUSTOMER_ID_DROPPED,)
    assert (found.pipeline, found.environment, found.step.name, found.source, found.table) == (
        "shop",
        "dev",
        "orders",
        "shop",
        "orders",
    )
    assert [t.name for t in found.step.tables] == ["orders"]
    assert found.shape == TableShape(CHANGED_ORDERS)
    assert found.warehouse.password == WAREHOUSE_PASSWORD
    assert store.saves == []
    assert sync.nullable == []


def test_find_without_a_previous_snapshot_reports_no_changes():
    found = find(FakeSnapshotStore(), RecordingSync())

    assert not found.had_previous_snapshot
    assert found.changes == ()


def test_found_changes_are_frozen():
    found = find(FakeSnapshotStore(), RecordingSync())

    with pytest.raises(AttributeError):
        found.changes = (CUSTOMER_ID_DROPPED,)  # type: ignore[misc]
    assert isinstance(found, FoundSchemaChanges)


def test_apply_relaxes_and_saves_what_find_found():
    store = FakeSnapshotStore({("shop", "shop", "orders"): TableShape(ORDERS_BEFORE)})
    sync = RecordingSync(source_facts={"orders": facts_with_types(CHANGED_ORDERS)})
    found = find(store, sync)

    accepted = apply_schema_acceptance(found, sync, store)

    assert accepted == AcceptedSchema(
        "shop",
        "dev",
        "orders",
        "orders",
        TableShape(CHANGED_ORDERS),
        ("customer_id",),
        (CUSTOMER_ID_DROPPED,),
    )
    assert sync.nullable == [("orders", "orders", ("customer_id",))]
    assert store.shapes[("shop", "shop", "orders")] == TableShape(CHANGED_ORDERS)


def test_a_branch_is_reported_under_its_name_with_stage_settings():
    store = FakeSnapshotStore({("shop", "shop", "orders"): TableShape(ORDERS_BEFORE)})
    sync = RecordingSync(source_facts={"orders": facts_with_types(CHANGED_ORDERS)})

    accepted = accept_schema(
        PIPELINE,
        STAGE_SETTINGS,
        "stage",
        "orders",
        ENV,
        sync,
        store,
        environment_name="br_feat",
    )

    assert accepted.environment == "br_feat"
    assert accepted.changes == (CUSTOMER_ID_DROPPED,)
    assert sync.connections[0].host == "shop-stage.internal"
    assert [w.host for w in store.warehouses] == ["warehouse-stage.internal"] * 3


def record(record_id, *changes, pipeline="shop", table="orders"):
    return AcceptedChangeRecord(record_id, pipeline, table, changes)


def test_no_changes_need_no_record():
    existing = [record("old", CUSTOMER_ID_DROPPED)]

    assert plan_accepted_record("shop", "orders", (), existing, NOW) == NothingToRecord()


def test_changes_a_record_already_accepts_need_no_new_record():
    existing = [
        record("a", CUSTOMER_ID_DROPPED),
        record("b", UPDATED_AT_RETYPED),
        record("c", BreakingChange("note", BreakingChangeKind.DROPPED, "text")),
    ]

    plan = plan_accepted_record(
        "shop", "orders", (CUSTOMER_ID_DROPPED, UPDATED_AT_RETYPED), existing, NOW
    )

    assert plan == AlreadyCovered(("a", "b"))


def test_a_new_record_lists_every_found_change_even_when_some_are_covered():
    found = (CUSTOMER_ID_DROPPED, UPDATED_AT_RETYPED)

    plan = plan_accepted_record("shop", "orders", found, [record("a", CUSTOMER_ID_DROPPED)], NOW)

    assert plan == NewRecord(record("20261122T093005Z-shop-orders", *found))


@pytest.mark.parametrize(
    "other",
    [
        record("other-table", CUSTOMER_ID_DROPPED, table="order_items"),
        record("other-pipeline", CUSTOMER_ID_DROPPED, pipeline="crm"),
    ],
    ids=["other-table", "other-pipeline"],
)
def test_a_record_for_another_table_does_not_cover(other):
    plan = plan_accepted_record("shop", "orders", (CUSTOMER_ID_DROPPED,), [other], NOW)

    assert plan == NewRecord(record("20261122T093005Z-shop-orders", CUSTOMER_ID_DROPPED))


def test_the_record_id_uses_utc_time():
    local = NOW.astimezone(timezone(timedelta(hours=2)))

    plan = plan_accepted_record("shop", "orders", (CUSTOMER_ID_DROPPED,), [], local)

    assert isinstance(plan, NewRecord)
    assert plan.record.id == "20261122T093005Z-shop-orders"


def test_a_table_name_that_is_not_plain_cannot_name_a_record():
    with pytest.raises(PipelineValidationError) as error:
        plan_accepted_record("shop", "../orders", (CUSTOMER_ID_DROPPED,), [], NOW)

    assert error.value.problems == (
        "../orders: an accepted-change record needs a plain table name (a-z, 0-9, _)",
    )


ITEMS_SNAPSHOT = ("shop", "docs", "orders__items")


def accept_document(table: str, sync: RecordingSync, store: FakeSnapshotStore) -> AcceptedSchema:
    return accept(
        table, MONGO_PIPELINE, env=MONGO_ENV, sync=sync, store=store, settings=MONGO_SETTINGS
    )


def orders_sync(*outlines) -> RecordingSync:
    return RecordingSync(
        source_facts={"orders": document_facts(*(outlines or (ORDER_DOC,)))},
        child_load_facts={"orders__items": ChildLoadFacts(1, 0, 0)},
    )


def test_accepting_a_child_table_then_rerunning_the_mongo_step_passes():
    store = FakeSnapshotStore({ITEMS_SNAPSHOT: TableShape({**ITEM_KEYS, "qty": "text"})})
    sync = orders_sync()

    def rerun():
        return run_pipeline(
            MONGO_PIPELINE, MONGO_SETTINGS, "dev", MONGO_ENV, sync, store, FixedClock()
        )

    halted = rerun()
    accepted = accept_document("orders__items", sync, store)
    passed = rerun()

    assert halted.steps[0].error == (
        "Step orders: Breaking Change in orders__items: qty retyped (text -> bigint)"
    )
    assert accepted == AcceptedSchema(
        "shop",
        "dev",
        "orders",
        "orders__items",
        TableShape({**ITEM_KEYS, "qty": "bigint"}),
        (),
        (BreakingChange("qty", BreakingChangeKind.RETYPED, "text", "bigint"),),
    )
    assert passed.succeeded
    assert sync.nullable == []


def test_finding_child_table_changes_preflights_its_main_table():
    store = FakeSnapshotStore({ITEMS_SNAPSHOT: TableShape({**ITEM_KEYS, "qty": "text"})})
    sync = orders_sync()

    found = find_schema_changes(
        MONGO_PIPELINE, MONGO_SETTINGS, "dev", "orders__items", MONGO_ENV, sync, store
    )

    assert sync.calls == [("preflight", "orders")]
    assert [t.name for t in found.step.tables] == ["orders"]
    assert (found.table, found.source, found.had_previous_snapshot) == (
        "orders__items",
        "docs",
        True,
    )
    assert found.relaxes_dropped is False
    plan = plan_accepted_record("shop", found.table, found.changes, [], NOW)
    assert isinstance(plan, NewRecord)
    assert plan.record.table == "orders__items"
    assert plan.record.id == "20261122T093005Z-shop-orders__items"


def test_accepting_a_mongo_main_table_keeps_a_null_only_field_and_forgets_a_dropped_one():
    store = FakeSnapshotStore(
        {
            ("shop", "docs", "orders"): TableShape(
                {"_id": "text", "price": "numeric", "note": "text", "tag": "text"}
            )
        }
    )
    sync = orders_sync({"_id": "objectid", "price": "decimal128", "note": "null"})

    accepted = accept_document("orders", sync, store)

    assert [c.message for c in accepted.changes] == ["tag dropped"]
    assert accepted.nullable_columns == ()
    assert store.shapes[("shop", "docs", "orders")] == TableShape(
        {"_id": "text", "price": "numeric", "note": "text"}
    )
    assert sync.nullable == []


def test_accepting_a_vanished_child_table_drops_all_its_columns():
    store = FakeSnapshotStore({("shop", "docs", "orders__tags"): TableShape({"value": "text"})})

    accepted = accept_document("orders__tags", orders_sync(), store)

    assert [c.message for c in accepted.changes] == ["value dropped"]
    assert store.shapes[("shop", "docs", "orders__tags")] == TableShape({})


def test_accepting_a_new_child_table_saves_its_first_shape():
    store = FakeSnapshotStore()

    found = find_schema_changes(
        MONGO_PIPELINE, MONGO_SETTINGS, "dev", "orders__items", MONGO_ENV, orders_sync(), store
    )

    assert (found.had_previous_snapshot, found.changes) == (False, ())
    assert found.shape == TableShape({**ITEM_KEYS, "qty": "bigint"})


def test_a_child_table_neither_measured_nor_saved_is_not_in_the_source():
    with pytest.raises(StepError) as raised:
        accept_document("orders__notes", orders_sync(), FakeSnapshotStore())

    assert (
        str(raised.value) == "Step orders: orders__notes not found in Source docs; nothing accepted"
    )


def test_a_mongo_table_without_document_facts_is_refused():
    sync = RecordingSync(source_facts={"orders": facts_with_types({"_id": "text"})})

    with pytest.raises(StepError, match="Step orders: no document facts reported for orders"):
        accept_document("orders", sync, FakeSnapshotStore())


def test_a_child_table_name_of_a_sql_table_is_not_copied_by_any_step():
    with pytest.raises(PipelineValidationError) as raised:
        accept_document("customers__notes", orders_sync(), FakeSnapshotStore())

    assert raised.value.problems == ("customers__notes: no Step in Pipeline shop copies it",)


def test_a_child_table_name_unrelated_to_any_mongo_table_is_not_copied():
    with pytest.raises(PipelineValidationError, match="orders_archive__x: no Step"):
        accept_document("orders_archive__x", orders_sync(), FakeSnapshotStore())


KEEP_EMAIL = PIPELINE.replace(
    "      - name: customers\n        mode: full_refresh\n        primary_key: id\n",
    "      - name: customers\n        mode: full_refresh\n        primary_key: id\n"
    "        pii: {email: keep}\n",
)
CUSTOMERS_BEFORE = {"id": "integer", "email": "character varying"}
EMAIL_HASHED = BreakingChange("email", BreakingChangeKind.RETYPED, "varchar", "text")


def customers_store() -> FakeSnapshotStore:
    return FakeSnapshotStore({("shop", "shop", "customers"): TableShape(CUSTOMERS_BEFORE)})


def test_dev_accepts_a_kept_column_as_hashed_and_the_next_dev_run_passes():
    store = customers_store()
    sync = RecordingSync()

    def rerun():
        return run_pipeline(KEEP_EMAIL, SETTINGS, "dev", ENV, sync, store, FixedClock())

    halted = rerun()
    accepted = accept("customers", KEEP_EMAIL, sync=sync, store=store)
    passed = rerun()

    assert halted.steps[0].error == (
        "Step customers: Breaking Change in customers: email retyped (varchar -> text)"
    )
    assert accepted.changes == (EMAIL_HASHED,)
    assert accepted.shape == TableShape({"id": "integer", "email": "text"})
    assert passed.succeeded


@pytest.mark.parametrize(
    ("environment_name", "changes"), [(None, ()), ("br_feat", (EMAIL_HASHED,))]
)
def test_a_kept_column_is_raw_in_stage_and_hashed_in_a_branch_using_stage_settings(
    environment_name, changes
):
    found = find_schema_changes(
        KEEP_EMAIL,
        STAGE_SETTINGS,
        "stage",
        "customers",
        ENV,
        RecordingSync(),
        customers_store(),
        environment_name,
    )

    assert found.changes == changes


def test_a_branch_accepts_a_kept_column_as_hashed():
    store = customers_store()

    accepted = accept_schema(
        KEEP_EMAIL,
        STAGE_SETTINGS,
        "stage",
        "customers",
        ENV,
        RecordingSync(),
        store,
        environment_name="br_feat",
    )

    assert accepted.changes == (EMAIL_HASHED,)
    assert store.shapes[("shop", "shop", "customers")] == TableShape(
        {"id": "integer", "email": "text"}
    )


def test_dev_accepts_a_hashed_child_table_column_and_the_next_run_passes():
    pipeline = MONGO_PIPELINE.replace(
        "        columns: {price: decimal}\n",
        "        columns: {price: decimal}\n        pii: {orders__items.qty: hash}\n",
    )
    store = FakeSnapshotStore({ITEMS_SNAPSHOT: TableShape({**ITEM_KEYS, "qty": "bigint"})})
    sync = orders_sync()

    def rerun():
        return run_pipeline(pipeline, MONGO_SETTINGS, "dev", MONGO_ENV, sync, store, FixedClock())

    halted = rerun()
    accepted = accept(
        "orders__items", pipeline, env=MONGO_ENV, sync=sync, store=store, settings=MONGO_SETTINGS
    )
    passed = rerun()

    assert halted.steps[0].error == (
        "Step orders: Breaking Change in orders__items: qty retyped (bigint -> text)"
    )
    assert accepted.shape == TableShape({**ITEM_KEYS, "qty": "text"})
    assert passed.succeeded


def test_dev_accepting_a_kept_column_reloads_the_table_before_saving_the_snapshot():
    store = customers_store()
    sync = RecordingSync(reload_notes=("Dropped an unfinished load: test",))
    order: list[str] = []
    record_reload, record_save = sync.drop_tables_for_reload, store.save

    def drop_tables_for_reload(step, tables, warehouse):
        order.append("reload")
        return record_reload(step, tables, warehouse)

    def save(*args, **kwargs):
        order.append("save")
        record_save(*args, **kwargs)

    sync.drop_tables_for_reload = drop_tables_for_reload
    store.save = save

    accepted = accept("customers", KEEP_EMAIL, sync=sync, store=store)

    assert order == ["reload", "save"]
    assert sync.reloaded == [("customers", ("customers",))]
    assert accepted.reloaded_tables == ("customers",)
    assert accepted.notes == (
        "customers: reloaded from the Source because a pii change was accepted",
        "Dropped an unfinished load: test",
    )


def test_a_failed_reload_saves_no_snapshot():
    store = customers_store()
    sync = RecordingSync(fail_reload=RuntimeError("reload failed"))

    with pytest.raises(RuntimeError, match="reload failed"):
        accept("customers", KEEP_EMAIL, sync=sync, store=store)

    assert store.saves == []


def branch_found(environment_name: str | None) -> FoundSchemaChanges:
    return find_schema_changes(
        KEEP_EMAIL,
        STAGE_SETTINGS,
        "stage",
        "customers",
        ENV,
        RecordingSync(),
        customers_store(),
        environment_name,
    )


def test_a_branch_accept_takes_the_branch_kind_not_stages_and_reloads():
    found = branch_found("br_feat")
    sync = RecordingSync()

    accepted = apply_schema_acceptance(found, sync, customers_store())

    assert found.environment_kind is EnvironmentKind.BRANCH
    assert branch_found(None).environment_kind is EnvironmentKind.STAGE
    assert accepted.reloaded_tables == ("customers",)
    assert sync.reloaded == [("customers", ("customers",))]


def test_the_same_change_found_under_stage_kind_reloads_nothing():
    found = replace(branch_found("br_feat"), environment_kind=EnvironmentKind.STAGE)
    sync = RecordingSync()

    accepted = apply_schema_acceptance(found, sync, customers_store())

    assert accepted.reloaded_tables == ()
    assert sync.reloaded == []


def test_an_accept_without_a_pii_change_reloads_nothing():
    store = FakeSnapshotStore({("shop", "shop", "orders"): TableShape(ORDERS_BEFORE)})
    sync = RecordingSync(source_facts={"orders": facts_with_types(CHANGED_ORDERS)})

    accepted = accept(sync=sync, store=store)

    assert accepted.reloaded_tables == ()
    assert "drop_tables_for_reload" not in [call for call, _ in sync.calls]


def test_accepting_a_hashed_child_table_column_reloads_its_collection():
    pipeline = MONGO_PIPELINE.replace(
        "        columns: {price: decimal}\n",
        "        columns: {price: decimal}\n        pii: {orders__items.qty: hash}\n",
    )
    store = FakeSnapshotStore({ITEMS_SNAPSHOT: TableShape({**ITEM_KEYS, "qty": "bigint"})})
    sync = orders_sync()

    accepted = accept(
        "orders__items", pipeline, env=MONGO_ENV, sync=sync, store=store, settings=MONGO_SETTINGS
    )

    assert accepted.reloaded_tables == ("orders",)
    assert sync.reloaded == [("orders", ("orders",))]


HASH_EMAIL = KEEP_EMAIL.replace("pii: {email: keep}", "pii: {email: hash}")
TEXT_CUSTOMERS = {"id": "integer", "email": "text"}
CUSTOMERS_KEY = ("shop", "shop", "customers")


def text_customers(recorded=None) -> tuple[FakeSnapshotStore, RecordingSync]:
    store = FakeSnapshotStore({CUSTOMERS_KEY: TableShape(TEXT_CUSTOMERS)})
    store.treatments[CUSTOMERS_KEY] = recorded or {}
    sync = RecordingSync(source_facts={"customers": facts_with_types(TEXT_CUSTOMERS)})
    return store, sync


def test_dev_accept_reloads_a_newly_hashed_text_column_before_saving_its_treatment():
    store, sync = text_customers()
    order: list[str] = []
    record_reload, record_save = sync.drop_tables_for_reload, store.save

    def drop_tables_for_reload(step, tables, warehouse):
        order.append("reload")
        return record_reload(step, tables, warehouse)

    def save(*args, **kwargs):
        order.append("save")
        record_save(*args, **kwargs)

    sync.drop_tables_for_reload = drop_tables_for_reload
    store.save = save

    accepted = accept("customers", HASH_EMAIL, sync=sync, store=store)

    assert accepted.changes == ()
    assert accepted.reloaded_tables == ("customers",)
    assert order == ["reload", "save"]
    assert store.treatments[CUSTOMERS_KEY] == {"email": PiiTreatment.HASH}


def test_a_failed_tightening_reload_keeps_the_old_treatment_to_be_found_again():
    store, failing = text_customers()
    failing.fail_reload = RuntimeError("reload failed")

    with pytest.raises(RuntimeError, match="reload failed"):
        accept("customers", HASH_EMAIL, sync=failing, store=store)
    found = find_schema_changes(
        HASH_EMAIL, SETTINGS, "dev", "customers", ENV, RecordingSync(), store
    )

    assert store.saves == []
    assert store.treatments[CUSTOMERS_KEY] == {}
    assert found.tightened_tables == ("customers",)


def test_dev_accept_of_a_loosened_column_reloads_nothing_and_records_it():
    store, sync = text_customers({"email": PiiTreatment.HASH})

    accepted = accept("customers", sync=sync, store=store)

    assert accepted.reloaded_tables == ()
    assert sync.reloaded == []
    assert store.treatments[CUSTOMERS_KEY] == {}


def test_accepting_a_table_with_no_snapshot_reloads_nothing():
    _, sync = text_customers()
    store = FakeSnapshotStore()

    accepted = accept("customers", HASH_EMAIL, sync=sync, store=store)

    assert accepted.reloaded_tables == ()
    assert sync.reloaded == []
    assert store.treatments[CUSTOMERS_KEY] == {"email": PiiTreatment.HASH}


def test_a_branch_accept_reloads_a_text_column_kept_in_stage():
    store, sync = text_customers()

    accepted = accept_schema(
        KEEP_EMAIL,
        STAGE_SETTINGS,
        "stage",
        "customers",
        ENV,
        sync,
        store,
        environment_name="br_feat",
    )

    assert accepted.changes == ()
    assert accepted.reloaded_tables == ("customers",)
    assert store.treatments[CUSTOMERS_KEY] == {"email": PiiTreatment.HASH}


def test_accepting_a_newly_hashed_child_table_text_column_reloads_its_collection():
    pipeline = MONGO_PIPELINE.replace(
        "        columns: {price: decimal}\n",
        "        columns: {price: decimal}\n        pii: {orders__items.qty: hash}\n",
    )
    store = FakeSnapshotStore({ITEMS_SNAPSHOT: TableShape({**ITEM_KEYS, "qty": "text"})})
    store.treatments[ITEMS_SNAPSHOT] = {}
    sync = orders_sync({"_id": "objectid", "items": [{"qty": "string"}]})

    accepted = accept(
        "orders__items", pipeline, env=MONGO_ENV, sync=sync, store=store, settings=MONGO_SETTINGS
    )

    assert accepted.changes == ()
    assert accepted.reloaded_tables == ("orders",)
    assert store.treatments[ITEMS_SNAPSHOT] == {"qty": PiiTreatment.HASH}


REDACT_EMAIL = KEEP_EMAIL.replace("pii: {email: keep}", "pii: {email: {redact: [email]}}")


def test_accepting_a_redact_column_keeps_its_source_type_and_reloads_the_table_once():
    store = customers_store()
    sync = RecordingSync(source_facts={"customers": facts_with_types(CUSTOMERS_BEFORE)})

    accepted = accept("customers", REDACT_EMAIL, sync=sync, store=store)
    again = accept("customers", REDACT_EMAIL, sync=sync, store=store)

    assert accepted.changes == ()
    assert accepted.shape == TableShape(CUSTOMERS_BEFORE)
    assert accepted.reloaded_tables == ("customers",)
    assert store.treatments[CUSTOMERS_KEY] == {"email": resolve(["email"], BUILTIN_RULES)}
    assert again.reloaded_tables == ()


def test_a_redact_child_table_column_keeps_its_document_type_and_reloads_its_collection():
    pipeline = MONGO_PIPELINE.replace(
        "        columns: {price: decimal}\n",
        "        columns: {price: decimal}\n        pii: {orders__items.qty: {redact: [email]}}\n",
    )
    store = FakeSnapshotStore({ITEMS_SNAPSHOT: TableShape({**ITEM_KEYS, "qty": "bigint"})})
    sync = orders_sync()

    accepted = accept(
        "orders__items", pipeline, env=MONGO_ENV, sync=sync, store=store, settings=MONGO_SETTINGS
    )

    assert accepted.changes == ()
    assert accepted.shape.columns["qty"] == "bigint"
    assert accepted.reloaded_tables == ("orders",)
    assert store.treatments[ITEMS_SNAPSHOT] == {"qty": resolve(["email"], BUILTIN_RULES)}


# A reload that the next run would refuse is refused before anything changes

BIG = HeavyFacts(rows=2_000_000, bytes=3_400_000_000, cursor_indexed=True)
RELOAD_CAUSES = {
    KEEP_EMAIL: "reloaded whole because a pii change was accepted",
    HASH_EMAIL: "reloaded whole because a pii setting got stricter",
    REDACT_EMAIL: "reloaded whole because its redaction changed",
}
CHANGES_DIRECTLY = [("dev", None), ("stage", "br_feat")]
OTHER_SETTINGS = STAGE_SETTINGS.replace("  stage:\n", "  qa:\n")


def reloading(pipeline: str, **sync_options) -> tuple[FakeSnapshotStore, RecordingSync]:
    """The saved state from which accepting `customers` under `pipeline` reloads it."""
    types = TEXT_CUSTOMERS if pipeline == HASH_EMAIL else CUSTOMERS_BEFORE
    store = FakeSnapshotStore({CUSTOMERS_KEY: TableShape(types)})
    store.treatments[CUSTOMERS_KEY] = {}
    facts = {"customers": facts_with_types(types)}
    return store, RecordingSync(source_facts=facts, **sync_options)


def accept_customers(pipeline, sync, store, environment="dev", branch=None, settings=None):
    return accept_schema(
        pipeline,
        settings or STAGE_SETTINGS,
        environment,
        "customers",
        ENV,
        sync,
        store,
        environment_name=branch,
    )


def assert_unchanged(sync: RecordingSync, store: FakeSnapshotStore) -> None:
    assert sync.nullable == []
    assert sync.reloaded == []
    assert store.saves == []


@pytest.mark.parametrize(("environment", "branch"), CHANGES_DIRECTLY)
@pytest.mark.parametrize("pipeline", RELOAD_CAUSES)
def test_an_unapproved_heavy_reload_is_refused_with_nothing_changed(pipeline, environment, branch):
    store, sync = reloading(pipeline, heavy={"customers": BIG})

    with pytest.raises(HeavyReadStopError) as raised:
        accept_customers(pipeline, sync, store, environment, branch)

    assert str(raised.value) == (
        "Step customers: Heavy Read refused. Once a person agrees to the read, put the heavy: "
        "line shown on the table in its Pipeline:\n"
        "  customers: 2,000,000 rows and 3.4 GB, limit 1,000,000 rows or 1.0 GB "
        f"({RELOAD_CAUSES[pipeline]}); it has no Heavy Approval; "
        "add: heavy: {reason: <why it may be read whole>, approved_at_size: 2000000 rows}\n"
        "Nothing was accepted and no table was changed. "
        "Run accept-schema again once the heavy: line is in place."
    )
    assert raised.value.tables == ("customers",)
    assert_unchanged(sync, store)


@pytest.mark.parametrize(("environment", "branch"), CHANGES_DIRECTLY)
@pytest.mark.parametrize("pipeline", RELOAD_CAUSES)
def test_a_stale_approval_refuses_the_reload(pipeline, environment, branch):
    store, sync = reloading(pipeline, heavy={"customers": BIG})
    stale = with_approval(pipeline, "customers", size="10000 rows")

    with pytest.raises(HeavyReadStopError, match="it has a Stale Approval"):
        accept_customers(stale, sync, store, environment, branch)

    assert_unchanged(sync, store)


@pytest.mark.parametrize(("environment", "branch"), CHANGES_DIRECTLY)
@pytest.mark.parametrize("pipeline", RELOAD_CAUSES)
def test_an_approved_heavy_reload_goes_ahead(pipeline, environment, branch):
    store, sync = reloading(pipeline, heavy={"customers": BIG})

    accepted = accept_customers(
        with_approval(pipeline, "customers"), sync, store, environment, branch
    )

    assert accepted.reloaded_tables == ("customers",)
    assert sync.reloaded == [("customers", ("customers",))]
    assert store.saves == [CUSTOMERS_KEY]


def test_the_next_run_refuses_the_same_table_the_accept_refused():
    store, sync = reloading(HASH_EMAIL, heavy={"customers": BIG})
    with pytest.raises(HeavyReadStopError) as raised:
        accept_customers(HASH_EMAIL, sync, store)

    run = run_pipeline(HASH_EMAIL, SETTINGS, "dev", ENV, sync, store, FixedClock())

    assert raised.value.tables == ("customers",)
    assert "customers: 2,000,000 rows and 3.4 GB" in (run.steps[0].error or "")


def test_the_projects_own_heavy_limit_refuses_a_small_table():
    store, sync = reloading(HASH_EMAIL)

    with pytest.raises(HeavyReadStopError, match="customers: 3 rows .* limit 2 rows"):
        accept_customers(
            HASH_EMAIL, sync, store, settings="heavy_limit: {rows: 2}\n" + STAGE_SETTINGS
        )

    assert_unchanged(sync, store)


@pytest.mark.parametrize(
    "unmeasured",
    [{"heavy": {"customers": HeavyFacts()}}, {"fail_heavy_facts": RuntimeError("no rights")}],
    ids=["no-statistics", "unreadable"],
)
def test_a_reload_of_unknown_size_goes_ahead(unmeasured):
    store, sync = reloading(HASH_EMAIL, **unmeasured)

    accepted = accept_customers(HASH_EMAIL, sync, store)

    assert accepted.reloaded_tables == ("customers",)
    assert store.saves == [CUSTOMERS_KEY]


def test_an_incremental_table_is_judged_as_a_reload_not_by_its_few_changed_rows():
    pipeline = PIPELINE.replace(
        "        cursor: updated_at\n", "        cursor: updated_at\n        pii: {note: hash}\n"
    )
    types = {**CHANGED_ORDERS, "customer_id": "integer"}
    store = FakeSnapshotStore({("shop", "shop", "orders"): TableShape(types)})
    store.treatments[("shop", "shop", "orders")] = {}
    few_changed = replace(BIG, saved_cursor=True, cursor_match_rows=5)
    sync = RecordingSync(
        source_facts={"orders": facts_with_types(CHANGED_ORDERS)}, heavy={"orders": few_changed}
    )

    with pytest.raises(HeavyReadStopError, match="orders: 2,000,000 rows"):
        accept(pipeline=pipeline, sync=sync, store=store)

    assert_unchanged(sync, store)


def test_a_refused_child_table_names_its_main_table_as_the_one_to_approve():
    pipeline = MONGO_PIPELINE.replace(
        "        columns: {price: decimal}\n",
        "        columns: {price: decimal}\n        pii: {orders__items.qty: hash}\n",
    )
    store = FakeSnapshotStore({ITEMS_SNAPSHOT: TableShape({**ITEM_KEYS, "qty": "bigint"})})
    sync = orders_sync()
    sync.heavy["orders"] = BIG

    with pytest.raises(HeavyReadStopError) as raised:
        accept(
            "orders__items",
            pipeline,
            env=MONGO_ENV,
            sync=sync,
            store=store,
            settings=MONGO_SETTINGS,
        )

    assert raised.value.tables == ("orders",)
    assert "\n  orders: 2,000,000 rows" in str(raised.value)
    assert "orders__items" not in str(raised.value)
    assert_unchanged(sync, store)


def test_applying_found_changes_directly_also_refuses():
    store, sync = reloading(KEEP_EMAIL, heavy={"customers": BIG})
    found = find_schema_changes(KEEP_EMAIL, SETTINGS, "dev", "customers", ENV, sync, store)

    with pytest.raises(HeavyReadStopError):
        refuse_heavy_reloads(found)
    with pytest.raises(HeavyReadStopError):
        apply_schema_acceptance(found, sync, store)

    assert_unchanged(sync, store)


def test_a_change_without_a_reload_measures_nothing_even_on_a_heavy_table():
    store = FakeSnapshotStore({("shop", "shop", "orders"): TableShape(ORDERS_BEFORE)})
    sync = RecordingSync(
        source_facts={"orders": facts_with_types(CHANGED_ORDERS)}, heavy={"orders": BIG}
    )

    accepted = accept(sync=sync, store=store)

    assert accepted.changes == (CUSTOMER_ID_DROPPED,)
    assert sync.events == [("preflight", "orders")]


@pytest.mark.parametrize(
    ("environment", "settings"), [("stage", STAGE_SETTINGS), ("qa", OTHER_SETTINGS)]
)
def test_an_environment_that_is_only_read_measures_and_refuses_nothing(environment, settings):
    store, sync = reloading(HASH_EMAIL, heavy={"customers": BIG})

    found = find_schema_changes(HASH_EMAIL, settings, environment, "customers", ENV, sync, store)

    assert list(found.reload_causes) == ["customers"]
    assert found.refused_reloads == ()
    assert sync.events == [("preflight", "customers")]


# Community tables accept pii changes through the same reload path

FAKER_SOURCE = "      faker: {type: airbyte, connector: source-faker, version: 7.2.4}\n"
FAKER_CUSTOMERS = ("shop", "faker", "customers")
NUMBER_CUSTOMERS = {"id": "integer", "amount": "bigint"}
UNJUDGED_HUGE = HeavyFacts(rows=10**12, bytes=None, not_judged=True)


def with_faker(settings: str) -> str:
    return settings.replace("    sources:\n", "    sources:\n" + FAKER_SOURCE)


def faker_pipeline(pii: str) -> str:
    return (
        "name: shop\nsteps:\n  - name: people\n    source: faker\n    tables:\n"
        f"      - {{name: customers, mode: full_refresh, primary_key: id, pii: {pii}}}\n"
    )


def community_customers(types, **sync_options) -> tuple[FakeSnapshotStore, RecordingSync]:
    store = FakeSnapshotStore({FAKER_CUSTOMERS: TableShape(types)})
    store.treatments[FAKER_CUSTOMERS] = {}
    facts = {"customers": facts_with_types(types)}
    return store, RecordingSync(source_facts=facts, **sync_options)


def test_dev_accepts_a_hashed_community_number_then_reloads_and_the_next_run_passes():
    pipeline, settings = faker_pipeline("{amount: hash}"), with_faker(SETTINGS)
    store, sync = community_customers(NUMBER_CUSTOMERS)

    def rerun():
        return run_pipeline(pipeline, settings, "dev", ENV, sync, store, FixedClock())

    halted = rerun()
    accepted = accept("customers", pipeline, sync=sync, store=store, settings=settings)
    passed = rerun()

    assert halted.steps[0].error == (
        "Step people: Breaking Change in customers: amount retyped (bigint -> text)"
    )
    assert accepted.changes == (
        BreakingChange("amount", BreakingChangeKind.RETYPED, "bigint", "text"),
    )
    assert accepted.reloaded_tables == ("customers",)
    assert sync.reloaded == [("people", ("customers",))]
    assert store.shapes[FAKER_CUSTOMERS] == TableShape({"id": "integer", "amount": "text"})
    assert store.treatments[FAKER_CUSTOMERS] == {"amount": PiiTreatment.HASH}
    assert passed.succeeded


@pytest.mark.parametrize(("environment", "branch"), CHANGES_DIRECTLY)
@pytest.mark.parametrize(
    ("pii", "types"),
    [
        ("{email: hash}", TEXT_CUSTOMERS),
        ("{email: {redact: [email]}}", TEXT_CUSTOMERS),
        ("{email: keep}", CUSTOMERS_BEFORE),
    ],
    ids=["tightening", "redaction", "keep-hashed"],
)
def test_a_community_pii_reload_of_any_size_is_never_refused_as_heavy(
    pii, types, environment, branch
):
    store, sync = community_customers(types, heavy={"customers": UNJUDGED_HUGE})

    accepted = accept_customers(
        faker_pipeline(pii), sync, store, environment, branch, with_faker(STAGE_SETTINGS)
    )

    assert accepted.reloaded_tables == ("customers",)
    assert sync.reloaded == [("people", ("customers",))]
    assert store.saves == [FAKER_CUSTOMERS]


# An accepted Community primary-key retype reloads the table so the key takes its new type

TEXT_KEY_CUSTOMERS = {"id": "text", "amount": "bigint"}
KEY_RETYPED_NOTE = (
    "customers: reloaded from the Source because its primary key was retyped (integer -> text)"
)


def test_dev_accepting_a_community_key_retype_reloads_the_table_before_saving_the_snapshot():
    store, sync = community_customers(NUMBER_CUSTOMERS)
    sync.source_facts["customers"] = facts_with_types(TEXT_KEY_CUSTOMERS)
    sync.reload_notes = ("Dropped an unfinished load: test",)
    order: list[str] = []
    record_reload, record_save = sync.drop_tables_for_reload, store.save

    def drop_tables_for_reload(step, tables, warehouse):
        order.append("reload")
        return record_reload(step, tables, warehouse)

    def save(*args, **kwargs):
        order.append("save")
        record_save(*args, **kwargs)

    sync.drop_tables_for_reload = drop_tables_for_reload
    store.save = save

    accepted = accept(
        "customers", faker_pipeline("{}"), sync=sync, store=store, settings=with_faker(SETTINGS)
    )

    assert order == ["reload", "save"]
    assert sync.reloaded == [("people", ("customers",))]
    assert accepted.reloaded_tables == ("customers",)
    assert accepted.notes == (KEY_RETYPED_NOTE, "Dropped an unfinished load: test")
    assert store.shapes[FAKER_CUSTOMERS] == TableShape(TEXT_KEY_CUSTOMERS)


@pytest.mark.parametrize(("environment", "branch"), CHANGES_DIRECTLY)
def test_a_community_key_retype_is_found_as_a_reload_in_dev_and_a_branch(environment, branch):
    store, sync = community_customers(NUMBER_CUSTOMERS)
    sync.source_facts["customers"] = facts_with_types(TEXT_KEY_CUSTOMERS)

    accepted = accept_customers(
        faker_pipeline("{}"), sync, store, environment, branch, with_faker(STAGE_SETTINGS)
    )

    assert accepted.reloaded_tables == ("customers",)
    assert accepted.notes == (KEY_RETYPED_NOTE,)
    assert sync.reloaded == [("people", ("customers",))]


def test_a_found_community_key_retype_carries_its_change_for_stage():
    store, sync = community_customers(NUMBER_CUSTOMERS)
    sync.source_facts["customers"] = facts_with_types(TEXT_KEY_CUSTOMERS)

    found = find_schema_changes(
        faker_pipeline("{}"), with_faker(STAGE_SETTINGS), "stage", "customers", ENV, sync, store
    )

    assert found.key_retypes == {
        "customers": BreakingChange("id", BreakingChangeKind.RETYPED, "integer", "text")
    }
    assert sync.reloaded == []


def test_a_community_column_retype_that_is_not_the_key_reloads_nothing():
    store, sync = community_customers(NUMBER_CUSTOMERS)
    sync.source_facts["customers"] = facts_with_types({"id": "integer", "amount": "text"})

    accepted = accept(
        "customers", faker_pipeline("{}"), sync=sync, store=store, settings=with_faker(SETTINGS)
    )

    assert [change.message for change in accepted.changes] == ["amount retyped (bigint -> text)"]
    assert accepted.reloaded_tables == ()
    assert accepted.notes == ()
    assert sync.reloaded == []


def test_a_community_key_retype_with_a_pii_change_names_both_causes():
    store, sync = community_customers(NUMBER_CUSTOMERS)
    sync.source_facts["customers"] = facts_with_types(TEXT_KEY_CUSTOMERS)

    accepted = accept(
        "customers",
        faker_pipeline("{amount: hash}"),
        sync=sync,
        store=store,
        settings=with_faker(SETTINGS),
    )

    assert accepted.reloaded_tables == ("customers",)
    assert accepted.notes == (
        "customers: reloaded from the Source because a pii change was accepted",
        KEY_RETYPED_NOTE,
    )
    assert sync.reloaded == [("people", ("customers",))]


def test_a_sql_key_retype_keeps_its_variant_column_and_reloads_nothing():
    store = FakeSnapshotStore({("shop", "shop", "orders"): TableShape(ORDERS_BEFORE)})
    sync = RecordingSync(source_facts={"orders": facts_with_types({**ORDERS_BEFORE, "id": "text"})})

    accepted = accept(sync=sync, store=store)

    assert [change.message for change in accepted.changes] == ["id retyped (integer -> text)"]
    assert accepted.reloaded_tables == ()
    assert sync.reloaded == []


def test_a_mongo_key_retype_keeps_its_variant_column_and_reloads_nothing():
    store = FakeSnapshotStore(
        {("shop", "docs", "orders"): TableShape({"_id": "bigint", "price": "numeric"})}
    )
    sync = orders_sync({"_id": "objectid", "price": "decimal128"})

    accepted = accept_document("orders", sync, store)

    assert [change.message for change in accepted.changes] == ["_id retyped (bigint -> text)"]
    assert accepted.reloaded_tables == ()
    assert sync.reloaded == []
