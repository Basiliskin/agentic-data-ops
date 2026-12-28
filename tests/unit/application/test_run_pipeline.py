import uuid
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

import pytest
from fakes import (
    CRM_TARGET,
    DUCKDB_PATH,
    DUCKDB_SETTINGS,
    ENV,
    ITEM_KEYS,
    MONGO_ENV,
    MONGO_PIPELINE,
    MONGO_SETTINGS,
    ORDER_DOC,
    PIPELINE,
    REVERSE_ENV,
    REVERSE_PIPELINE,
    REVERSE_SETTINGS,
    SETTINGS,
    SOURCE_PASSWORD,
    STAGE_WAREHOUSE_PASSWORD,
    TABLE_TYPES,
    TARGET_PASSWORD,
    TARGET_ROWS,
    WAREHOUSE_PASSWORD,
    FakeDeployStateStore,
    FakeFingerprintStore,
    FakeLoadBaselineReader,
    FakeLoadHistory,
    FakeProjectFiles,
    FakeReverseSync,
    FakeSnapshotStore,
    FakeTelemetry,
    FakeTransform,
    FixedClock,
    RecordingHeavyReadSlot,
    RecordingSync,
    StrictEnv,
    TickingClock,
    dbt_test,
    document_facts,
    facts_with_types,
    healthy_load,
    tick,
    with_approval,
)

from adops.application import heavy_reads as heavy_reads_module
from adops.application import run_pipeline as run_pipeline_module
from adops.application.heavy_reads import HeavySlotAccess
from adops.application.ports import (
    LOADED,
    SUCCEEDED,
    Clock,
    CollectionKindRefused,
    DeployStateStore,
    LoadBaselineReader,
    LoadHistory,
    LoadRecord,
    Orchestrator,
    ProjectFiles,
    ProjectReadError,
    ResolvedCommunitySource,
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedMongo,
    ReverseSync,
    RunPlan,
    RunResult,
    RunTelemetry,
    SchemaSnapshotStore,
    SourceUnreachable,
    StepFingerprintStore,
    StepReport,
    StepStatus,
    Sync,
    TargetUnreachable,
    TransformResult,
    WarehouseLocked,
    WarehouseUnreachable,
    WriteFailed,
)
from adops.application.run_pipeline import (
    RETRYABLE_ERRORS,
    BranchRun,
    BranchSourcesNotParameterizedError,
    BreakingChangeError,
    CheckFailedError,
    CollectionKindRefusedError,
    DeployRun,
    DocumentShapeError,
    EmptySourceTableError,
    HeavyReadStopError,
    InOrderOrchestrator,
    PlannedReverseSyncStep,
    PlannedStep,
    PlannedTransformStep,
    ReverseSyncTargetUnreachableError,
    ReverseSyncWriteFailedError,
    Segment,
    SourceUnreachableError,
    StepError,
    StepFingerprinting,
    SyncFailedError,
    TransformBusyError,
    TransformFailedError,
    VolumeAnomalyError,
    WarehouseUnreachableError,
    _build_plan,
    current_fingerprints,
    load_records,
    plan_branch_run,
    run_pipeline,
    run_step,
)
from adops.application.secrets import MissingSecretError
from adops.domain.accepted_change_record import AcceptedChangeRecord, parse_change
from adops.domain.branch_environment import STAGE, SchemaLayout, read_layout
from adops.domain.checks import CheckName, CheckResult, CheckStatus, SourceFacts
from adops.domain.document_shape import ChildLoadFacts
from adops.domain.environment import (
    CommunitySourceConnection,
    MongoDbConnection,
    PostgresConnection,
    SourceConnection,
)
from adops.domain.errors import PipelineValidationError
from adops.domain.heavy_read import HeavyFacts, ReadKind, judge_heavy_read
from adops.domain.loader import load_pipeline, load_project_settings
from adops.domain.pii import EnvironmentKind, PiiTreatment
from adops.domain.pipeline import Pipeline
from adops.domain.redaction import BUILTIN_RULES, RedactionRule, merge_rules, resolve
from adops.domain.reverse_sync_diff import Diff, PreviewSample, compute_diff, writes_allowed
from adops.domain.schema_snapshot import TableShape

SENTINELS = (SOURCE_PASSWORD, WAREHOUSE_PASSWORD, TARGET_PASSWORD, STAGE_WAREHOUSE_PASSWORD)
CURSOR_SENTINEL = "cursor-sentinel-2031"


def run(
    sync: RecordingSync,
    env=ENV,
    environment="dev",
    orchestrator=None,
    snapshot_store=None,
    clock=None,
    pipeline=PIPELINE,
    transform=None,
    settings=SETTINGS,
) -> RunResult:
    store = FakeSnapshotStore() if snapshot_store is None else snapshot_store
    clock = FixedClock() if clock is None else clock
    return run_pipeline(
        pipeline, settings, environment, env, sync, store, clock, orchestrator, transform
    )


def statuses(result: RunResult) -> list[tuple[str, StepStatus]]:
    return [(step.name, step.status) for step in result.steps]


def checks_of(result: RunResult, table: str) -> dict[CheckName, CheckResult]:
    return {c.check: c for step in result.steps for c in step.checks if c.table == table}


def assert_no_secret_in(*texts: str) -> None:
    for text in texts:
        for secret in SENTINELS:
            assert secret not in text


def test_healthy_run_syncs_every_step_in_pipeline_order():
    sync = RecordingSync()

    result = run(sync)

    assert sync.calls == [
        ("preflight", "customers"),
        ("sync", "customers"),
        ("preflight", "orders"),
        ("sync", "orders"),
        ("preflight", "products"),
        ("sync", "products"),
    ]
    assert result.succeeded
    assert (result.pipeline, result.environment) == ("shop", "dev")
    assert statuses(result) == [
        ("customers", StepStatus.PASSED),
        ("orders", StepStatus.PASSED),
        ("products", StepStatus.PASSED),
    ]
    assert result.steps[1].rows_loaded == {"orders": 3, "order_items": 3}
    assert {c.status for step in result.steps for c in step.checks} == {
        CheckStatus.PASS,
        CheckStatus.SKIPPED,
    }


def test_sync_receives_resolved_source_and_warehouse_connections():
    sync = RecordingSync()

    run(sync)

    source, warehouse = sync.connections[:2]
    assert (source.host, source.port, source.database, source.user, source.password) == (
        "localhost",
        5432,
        "shop",
        "shop",
        SOURCE_PASSWORD,
    )
    assert (warehouse.database, warehouse.password) == ("warehouse", WAREHOUSE_PASSWORD)


def test_failing_preflight_stops_before_any_sync_and_skips_later_steps():
    sync = RecordingSync(source_facts={"customers": SourceFacts(False, frozenset())})

    result = run(sync)

    assert sync.calls == [("preflight", "customers")]
    assert statuses(result) == [
        ("customers", StepStatus.CHECK_FAILED),
        ("orders", StepStatus.SKIPPED),
        ("products", StepStatus.SKIPPED),
    ]
    failed = result.steps[0].checks
    assert [(c.check, c.table, c.status) for c in failed] == [
        (CheckName.SOURCE_TABLES_EXIST, "customers", CheckStatus.FAIL),
        (CheckName.SOURCE_NOT_EMPTY, "customers", CheckStatus.PASS),
    ]
    assert "customers" in failed[0].message
    assert result.steps[0].rows_loaded == {}
    assert not result.succeeded


def test_table_missing_from_preflight_report_counts_as_not_in_source():
    sync = RecordingSync()
    original = sync.preflight

    def preflight_without_orders(step, source, warehouse, batched):
        facts = original(step, source, warehouse, batched)
        return {k: v for k, v in facts.items() if k != "orders"}

    sync.preflight = preflight_without_orders  # type: ignore[method-assign]

    result = run(sync)

    assert ("sync", "orders") not in sync.calls
    assert checks_of(result, "orders")[CheckName.SOURCE_TABLES_EXIST].status is CheckStatus.FAIL
    assert checks_of(result, "order_items")[CheckName.SOURCE_TABLES_EXIST].status is (
        CheckStatus.PASS
    )


def empty(table: str) -> SourceFacts:
    types = TABLE_TYPES[table]
    return SourceFacts(True, frozenset(types), types, has_rows=False)


def planned_orders_step(pipeline: str = PIPELINE) -> PlannedStep:
    return PlannedStep(
        load_pipeline(pipeline).steps[1],
        ResolvedConnection("h", 1, "d", "u", SOURCE_PASSWORD),
        ResolvedConnection("h", 1, "d", "u", WAREHOUSE_PASSWORD),
        "shop",
        FakeSnapshotStore(),
        FixedClock(),
    )


SKIP_EMPTY_ORDER_ITEMS = PIPELINE.replace(
    "checks: [row_count_matches]", "checks: [row_count_matches, source_not_empty]"
)


def test_an_empty_source_table_halts_its_step_before_any_sync_and_skips_later_steps():
    sync = RecordingSync(source_facts={"customers": empty("customers")})

    result = run(sync)

    assert sync.calls == [("preflight", "customers")]
    assert statuses(result) == [
        ("customers", StepStatus.CHECK_FAILED),
        ("orders", StepStatus.SKIPPED),
        ("products", StepStatus.SKIPPED),
    ]
    assert checks_of(result, "customers")[CheckName.SOURCE_NOT_EMPTY].status is CheckStatus.FAIL
    assert (
        result.steps[0].error
        == "Pipeline shop, Step customers, table customers: Source table is empty"
    )


def test_empty_source_table_error_is_a_sanitized_check_failure():
    sync = RecordingSync(source_facts={"order_items": empty("order_items")})

    with pytest.raises(EmptySourceTableError) as raised:
        planned_orders_step()(sync)

    error = raised.value
    assert str(error) == "Pipeline shop, Step orders, table order_items: Source table is empty"
    assert error.__cause__ is None and error.__context__ is None
    assert isinstance(error, CheckFailedError)
    assert (error.table, error.rows_loaded) == ("order_items", {})
    assert [c.check for c in error.checks if c.status is CheckStatus.FAIL] == [
        CheckName.SOURCE_NOT_EMPTY
    ]
    assert_no_secret_in(str(error), repr(error), *(c.message for c in error.checks))


def test_a_skipped_source_not_empty_lets_an_empty_table_pass_and_reports_the_skip():
    sync = RecordingSync(source_facts={"order_items": empty("order_items")})

    result = run(sync, pipeline=SKIP_EMPTY_ORDER_ITEMS)

    assert result.succeeded
    assert ("sync", "orders") in sync.calls
    skipped = checks_of(result, "order_items")[CheckName.SOURCE_NOT_EMPTY]
    assert skipped.status is CheckStatus.SKIPPED
    assert skipped.message == (
        "order_items: source_not_empty skipped — the Source table is appended to while it is copied"
    )


def test_skipping_source_not_empty_without_a_reason_is_rejected_before_any_step_runs():
    no_reason = SKIP_EMPTY_ORDER_ITEMS.replace(
        "reason: the Source table is appended to while it is copied", 'reason: ""'
    )
    sync = RecordingSync(source_facts={"order_items": empty("order_items")})

    with pytest.raises(PipelineValidationError) as raised:
        run(sync, pipeline=no_reason)

    assert "skip_checks.reason" in str(raised.value)
    assert sync.calls == []


@pytest.mark.parametrize("has_rows", [True, None])
def test_a_non_empty_or_unmeasured_source_table_passes_source_not_empty(has_rows):
    types = TABLE_TYPES["orders"]
    sync = RecordingSync(
        source_facts={"orders": SourceFacts(True, frozenset(types), types, has_rows)}
    )

    result = run(sync)

    assert result.succeeded
    assert checks_of(result, "orders")[CheckName.SOURCE_NOT_EMPTY].status is CheckStatus.PASS


def test_an_empty_table_beside_a_missing_one_gives_the_general_check_failure():
    sync = RecordingSync(
        source_facts={"orders": empty("orders"), "order_items": SourceFacts(False, frozenset())}
    )

    with pytest.raises(CheckFailedError) as raised:
        planned_orders_step()(sync)

    assert type(raised.value) is CheckFailedError
    assert str(raised.value) == (
        "Step orders: Checks failed: orders: source_not_empty failed — table orders is empty in"
        " the Source; order_items: source_tables_exist failed — table not found in the Source"
    )


def test_failing_load_check_marks_step_check_failed_and_skips_later_steps():
    sync = RecordingSync(load_facts={"customers": healthy_load(duplicate_keys=1)})

    result = run(sync)

    assert sync.calls == [("preflight", "customers"), ("sync", "customers")]
    assert statuses(result) == [
        ("customers", StepStatus.CHECK_FAILED),
        ("orders", StepStatus.SKIPPED),
        ("products", StepStatus.SKIPPED),
    ]
    step = result.steps[0]
    assert checks_of(result, "customers")[CheckName.PRIMARY_KEY_UNIQUE].status is CheckStatus.FAIL
    assert step.rows_loaded == {"customers": 3}
    assert step.error is not None and "primary_key_unique failed" in step.error


def test_checks_are_evaluated_for_every_table_of_a_step():
    sync = RecordingSync(load_facts={"orders": healthy_load(null_keys=2)})

    result = run(sync)

    assert statuses(result)[1] == ("orders", StepStatus.CHECK_FAILED)
    assert checks_of(result, "orders")[CheckName.PRIMARY_KEY_NOT_NULL].status is CheckStatus.FAIL
    assert checks_of(result, "order_items")[CheckName.PRIMARY_KEY_UNIQUE].status is (
        CheckStatus.PASS
    )


def test_skipped_check_is_reported_with_its_reason():
    result = run(RecordingSync())

    skipped = checks_of(result, "order_items")[CheckName.ROW_COUNT_MATCHES]
    assert skipped.status is CheckStatus.SKIPPED
    assert "the Source table is appended to while it is copied" in skipped.message


def test_same_facts_give_the_same_check_results():
    def facts():
        return RecordingSync(load_facts={"orders": healthy_load(duplicate_keys=4)})

    first, second = run(facts()), run(facts())

    assert [step.checks for step in first.steps] == [step.checks for step in second.steps]
    assert first == second


def test_missing_load_facts_for_a_table_fails_the_step():
    sync = RecordingSync(omit_load_facts={"order_items"})

    result = run(sync)

    assert statuses(result)[1:] == [("orders", StepStatus.FAILED), ("products", StepStatus.SKIPPED)]
    assert result.steps[1].error == "Step orders: no load facts reported for order_items"


def test_sync_error_fails_step_skips_later_and_never_shows_secret():
    leak = RuntimeError(f"auth failed for password {SOURCE_PASSWORD} / {WAREHOUSE_PASSWORD}")
    sync = RecordingSync(fail_sync_of={"customers": leak})

    result = run(sync)

    assert sync.calls == [("preflight", "customers"), ("sync", "customers")]
    assert statuses(result) == [
        ("customers", StepStatus.FAILED),
        ("orders", StepStatus.SKIPPED),
        ("products", StepStatus.SKIPPED),
    ]
    assert result.steps[0].error == (
        "Step customers: RuntimeError: auth failed for password *** / ***"
    )
    assert_no_secret_in(repr(result), str(result))


def test_preflight_error_fails_step_without_chaining_the_original():
    sync = RecordingSync(fail_preflight_of={"orders": ConnectionError(SOURCE_PASSWORD)})
    plan_step = PlannedStep(
        load_pipeline(PIPELINE).steps[1],
        ResolvedConnection("h", 1, "d", "u", SOURCE_PASSWORD),
        ResolvedConnection("h", 1, "d", "u", WAREHOUSE_PASSWORD),
        "shop",
        FakeSnapshotStore(),
        FixedClock(),
    )

    with pytest.raises(SyncFailedError) as raised:
        plan_step(sync)

    assert str(raised.value) == "Step orders: ConnectionError: ***"
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert ("sync", "orders") not in sync.calls


def test_check_failure_messages_and_reprs_hold_no_secret_or_cursor_value():
    sync = RecordingSync(
        load_facts={
            "orders": healthy_load(
                cursor_max_before=CURSOR_SENTINEL + "9", cursor_max_after=CURSOR_SENTINEL
            )
        }
    )
    plan_step = PlannedStep(
        load_pipeline(PIPELINE).steps[1],
        ResolvedConnection("h", 1, "d", "u", SOURCE_PASSWORD),
        ResolvedConnection("h", 1, "d", "u", WAREHOUSE_PASSWORD),
        "shop",
        FakeSnapshotStore(),
        FixedClock(),
    )

    with pytest.raises(CheckFailedError) as raised:
        plan_step(sync)
    result = run(sync)

    texts = [str(raised.value), repr(raised.value), repr(result)]
    texts += [c.message for step in result.steps for c in step.checks]
    assert_no_secret_in(*texts)
    assert all(CURSOR_SENTINEL not in text for text in texts)
    assert "cursor_not_backwards failed" in str(raised.value)


def test_resolved_connection_and_plan_never_print_the_password():
    connection = ResolvedConnection("db", 5432, "shop", "shop", SOURCE_PASSWORD)
    captured: list[RunPlan] = []

    class CapturingOrchestrator:
        def execute(self, plan: RunPlan, sync: Sync) -> RunResult:
            captured.append(plan)
            return InOrderOrchestrator().execute(plan, sync)

    run(RecordingSync(), orchestrator=CapturingOrchestrator())

    assert repr(connection) == (
        "ResolvedConnection(host='db', port=5432, database='shop', user='shop', password='***', "
        "kind='postgres')"
    )
    assert_no_secret_in(repr(connection), str(connection), f"{connection}")
    assert_no_secret_in(repr(captured[0]), str(captured[0]))
    assert len(captured[0].steps) == 3


def test_missing_secrets_are_reported_together_before_any_step_runs():
    sync = RecordingSync()

    with pytest.raises(MissingSecretError) as raised:
        run(sync, env={"UNRELATED": "x"})

    assert raised.value.names == ("SHOP_DB_PASSWORD", "WAREHOUSE_PASSWORD")
    assert sync.calls == []


def test_only_secrets_of_sources_the_pipeline_uses_are_required():
    assert "CRM_DB_PASSWORD" not in ENV

    assert run(RecordingSync()).succeeded


def test_unknown_environment_names_it_and_lists_available_ones():
    sync = RecordingSync()

    with pytest.raises(PipelineValidationError) as raised:
        run(sync, environment="staging")

    assert raised.value.problems == (
        "environments.staging: no Environment with this name (available: dev, prod)",
    )
    assert sync.calls == []


def test_step_using_a_source_missing_from_the_environment_is_rejected():
    sync = RecordingSync()

    with pytest.raises(PipelineValidationError):
        run(sync, env={"PROD_WAREHOUSE_PASSWORD": "x"}, environment="prod")

    assert sync.calls == []


def test_a_type_pin_on_a_sql_source_table_stops_the_run_before_any_sync():
    sync = RecordingSync()
    pinned = PIPELINE.replace(
        "        primary_key: id\n", "        primary_key: id\n        columns: {id: bigint}\n", 1
    )

    with pytest.raises(PipelineValidationError) as raised:
        run(sync, pipeline=pinned)

    assert raised.value.problems == (
        "steps[0].tables[0].columns: only for mongodb Sources; Source shop is postgres",
    )
    assert sync.calls == []


def test_orchestrator_port_is_used_when_given():
    calls: list[RunPlan] = []

    class Fixed:
        def execute(self, plan: RunPlan, sync: Sync) -> RunResult:
            calls.append(plan)
            return RunResult(plan.pipeline, plan.environment, ())

    result = run(RecordingSync(), orchestrator=Fixed())

    assert result == RunResult("shop", "dev", ())
    assert [step.name for step in calls[0].steps] == ["customers", "orders", "products"]


def test_fakes_and_default_runner_satisfy_the_ports():
    assert isinstance(RecordingSync(), Sync)
    assert isinstance(InOrderOrchestrator(), Orchestrator)
    assert isinstance(FakeSnapshotStore(), SchemaSnapshotStore)
    assert isinstance(FixedClock(), Clock)
    assert isinstance(FakeReverseSync(), ReverseSync)


def test_check_failed_error_keeps_checks_and_rows():
    check = CheckResult(CheckName.NO_ROW_LOSS, "orders", CheckStatus.FAIL, "orders: lost rows")

    error = CheckFailedError("orders", [check], {"orders": 2})

    assert (error.checks, error.rows_loaded) == ((check,), {"orders": 2})
    assert str(error) == "Step orders: Checks failed: orders: lost rows"


def test_cursor_values_may_be_datetimes():
    sync = RecordingSync(
        load_facts={
            "orders": healthy_load(
                cursor_max_before=datetime(2026, 1, 1), cursor_max_after=datetime(2026, 1, 2)
            )
        }
    )

    assert run(sync).succeeded


def baseline_store() -> FakeSnapshotStore:
    return FakeSnapshotStore(
        {("shop", "shop", table): TableShape(types) for table, types in TABLE_TYPES.items()}
    )


def test_first_run_records_a_baseline_for_every_table():
    store = FakeSnapshotStore()

    result = run(RecordingSync(), snapshot_store=store)

    assert result.succeeded
    assert store.shapes == {
        ("shop", "shop", table): TableShape(types) for table, types in TABLE_TYPES.items()
    }
    assert {warehouse.password for warehouse in store.warehouses} == {WAREHOUSE_PASSWORD}


def test_unchanged_shape_passes_even_when_types_are_spelled_differently():
    store = baseline_store()
    store.shapes[("shop", "shop", "customers")] = TableShape({"id": "int4", "email": "varchar"})
    sync = RecordingSync()

    result = run(sync, snapshot_store=store)

    assert result.succeeded
    assert [call for call in sync.calls if call[0] == "sync"] == [
        ("sync", "customers"),
        ("sync", "orders"),
        ("sync", "products"),
    ]


def test_added_column_passes_and_becomes_the_new_snapshot():
    store = baseline_store()
    widened = {**TABLE_TYPES["customers"], "phone": "text"}
    sync = RecordingSync(source_facts={"customers": facts_with_types(widened)})

    result = run(sync, snapshot_store=store)

    assert result.succeeded
    assert ("sync", "customers") in sync.calls
    assert store.shapes[("shop", "shop", "customers")] == TableShape(widened)


def test_dropped_column_halts_the_step_before_sync_and_skips_later_steps():
    store = baseline_store()
    before = dict(store.shapes)
    sync = RecordingSync(source_facts={"customers": facts_with_types({"id": "integer"})})

    result = run(sync, snapshot_store=store)

    assert sync.calls == [("preflight", "customers")]
    assert statuses(result) == [
        ("customers", StepStatus.FAILED),
        ("orders", StepStatus.SKIPPED),
        ("products", StepStatus.SKIPPED),
    ]
    assert result.steps[0].error == "Step customers: Breaking Change in customers: email dropped"
    assert store.shapes == before and store.saves == []


def test_every_broken_table_of_the_step_is_reported_at_once():
    store = baseline_store()
    sync = RecordingSync(
        source_facts={
            "orders": facts_with_types({"id": "integer", "updated_at": "date"}),
            "order_items": facts_with_types({"id": "integer", "item_order_id": "integer"}),
        }
    )

    result = run(sync, snapshot_store=store)

    assert ("sync", "orders") not in sync.calls
    assert statuses(result)[1:] == [("orders", StepStatus.FAILED), ("products", StepStatus.SKIPPED)]
    error = result.steps[1].error
    assert error == (
        "Step orders: Breaking Change in orders: updated_at retyped (timestamptz -> date); "
        "Breaking Change in order_items: order_id dropped"
    )
    assert_no_secret_in(error)
    assert all(value not in error for value in ("localhost", "5433", "adops", "warehouse"))


def test_breaking_change_error_is_a_step_error_raised_by_the_planned_step():
    sync = RecordingSync(source_facts={"products": facts_with_types({"sku": "integer"})})
    plan_step = PlannedStep(
        load_pipeline(PIPELINE).steps[2],
        ResolvedConnection("h", 1, "d", "u", SOURCE_PASSWORD),
        ResolvedConnection("h", 1, "d", "u", WAREHOUSE_PASSWORD),
        "shop",
        baseline_store(),
        FixedClock(),
    )

    with pytest.raises(BreakingChangeError) as raised:
        plan_step(sync)

    assert isinstance(raised.value, StepError)
    assert str(raised.value) == (
        "Step products: Breaking Change in products: sku retyped (text -> integer)"
    )
    (change,) = raised.value.changes["products"]
    assert change.message == "sku retyped (text -> integer)"


def test_failed_load_check_saves_no_snapshot():
    store = FakeSnapshotStore()
    sync = RecordingSync(load_facts={"customers": healthy_load(duplicate_keys=1)})

    result = run(sync, snapshot_store=store)

    assert statuses(result)[0] == ("customers", StepStatus.CHECK_FAILED)
    assert store.saves == []


def test_failed_load_check_on_a_later_table_saves_no_table_of_the_step():
    store = FakeSnapshotStore()
    sync = RecordingSync(load_facts={"order_items": healthy_load(null_keys=1)})

    result = run(sync, snapshot_store=store)

    assert statuses(result)[1] == ("orders", StepStatus.CHECK_FAILED)
    assert store.saves == [("shop", "shop", "customers")]


LEAKY_STORE_ERROR = (
    f"could not connect to postgresql://adops:{WAREHOUSE_PASSWORD}@warehouse.internal/warehouse "
    f"with password {WAREHOUSE_PASSWORD}"
)


def test_snapshot_store_load_error_is_redacted_and_names_the_store():
    sync = RecordingSync()
    store = FakeSnapshotStore(fail_load=RuntimeError(LEAKY_STORE_ERROR))

    result = run(sync, snapshot_store=store)

    assert sync.calls == [("preflight", "customers")]
    assert statuses(result)[0] == ("customers", StepStatus.FAILED)
    assert result.steps[0].error == (
        "Step customers: schema snapshot store: RuntimeError: could not connect to *** "
        "with password ***"
    )
    assert_no_secret_in(repr(result))
    assert "postgresql://" not in repr(result)


def test_snapshot_store_save_error_is_redacted_and_names_the_store():
    sync = RecordingSync()
    store = FakeSnapshotStore(fail_save=RuntimeError(LEAKY_STORE_ERROR))

    result = run(sync, snapshot_store=store)

    assert sync.calls == [("preflight", "customers"), ("sync", "customers")]
    assert statuses(result)[0] == ("customers", StepStatus.FAILED)
    error = result.steps[0].error
    assert error is not None and error.startswith("Step customers: schema snapshot store: ")
    assert_no_secret_in(repr(result))
    assert "postgresql://" not in repr(result)


def test_sync_error_messages_mask_connection_urls():
    leak = RuntimeError("cannot reach postgresql://shop@db:5432/shop")
    sync = RecordingSync(fail_sync_of={"customers": leak})

    result = run(sync)

    assert result.steps[0].error == "Step customers: RuntimeError: cannot reach ***"


DECLARED = """
name: shop
steps:
  - name: customers
    source: shop
    tables:
      - name: customers
        mode: full_refresh
        primary_key: id
        checks:
          - {type: not_null, column: email}
          - {type: min_rows, count: 2}
  - name: orders
    source: shop
    tables:
      - name: orders
        mode: incremental
        primary_key: id
        cursor: updated_at
        checks:
          - {type: freshness, column: updated_at, max_age_hours: 24}
      - {name: order_items, mode: full_refresh, primary_key: id}
"""

MEASURED = {
    "customers": healthy_load(null_counts={"email": 0}),
    "orders": healthy_load(newest_values={"updated_at": datetime(2026, 11, 18, 6, tzinfo=UTC)}),
}


def test_declared_checks_are_reported_after_the_built_in_ones_with_their_names():
    result = run(RecordingSync(load_facts=MEASURED), pipeline=DECLARED)

    assert result.succeeded
    assert [(c.check, c.status) for c in result.steps[0].checks] == [
        (CheckName.SOURCE_TABLES_EXIST, CheckStatus.PASS),
        (CheckName.SOURCE_NOT_EMPTY, CheckStatus.PASS),
        (CheckName.PRIMARY_KEY_UNIQUE, CheckStatus.PASS),
        (CheckName.PRIMARY_KEY_NOT_NULL, CheckStatus.PASS),
        (CheckName.ROW_COUNT_MATCHES, CheckStatus.PASS),
        ("not_null(email)", CheckStatus.PASS),
        ("min_rows", CheckStatus.PASS),
    ]
    assert checks_of(result, "orders")["freshness(updated_at)"].message == (
        "orders: freshness(updated_at) passed"
    )


def test_failing_declared_check_halts_the_step_before_the_snapshot_is_saved():
    store = FakeSnapshotStore()
    facts = {**MEASURED, "customers": healthy_load(null_counts={"email": 2})}

    result = run(RecordingSync(load_facts=facts), snapshot_store=store, pipeline=DECLARED)

    assert statuses(result) == [
        ("customers", StepStatus.CHECK_FAILED),
        ("orders", StepStatus.SKIPPED),
    ]
    assert checks_of(result, "customers")["not_null(email)"].status is CheckStatus.FAIL
    assert result.steps[0].error is not None
    assert "not_null(email) failed — 2 rows with no value" in result.steps[0].error
    assert result.steps[0].rows_loaded == {"customers": 3}
    assert store.saves == []


def test_freshness_is_judged_against_the_injected_clock():
    early = FixedClock(datetime(2026, 11, 18, 12, tzinfo=UTC))
    late = FixedClock(datetime(2026, 11, 19, 12, tzinfo=UTC))

    fresh = run(RecordingSync(load_facts=MEASURED), clock=early, pipeline=DECLARED)
    stale = run(RecordingSync(load_facts=MEASURED), clock=late, pipeline=DECLARED)

    assert fresh.succeeded
    assert statuses(stale)[1] == ("orders", StepStatus.CHECK_FAILED)
    assert checks_of(stale, "orders")["freshness(updated_at)"].message == (
        "orders: freshness(updated_at) failed — "
        "the newest value is 30.0 hours old, more than 24 hours"
    )


def test_the_clock_is_read_after_the_load_once_per_step():
    clock = FixedClock()
    sync = RecordingSync(load_facts=MEASURED)
    original = sync.sync

    def sync_then_note(step, source, warehouse, staged):
        assert clock.reads == len([c for c in sync.calls if c[0] == "sync"])
        return original(step, source, warehouse, staged)

    sync.sync = sync_then_note  # type: ignore[method-assign]

    assert run(sync, clock=clock, pipeline=DECLARED).succeeded
    assert clock.reads == 2


def test_declared_check_without_a_measured_fact_fails_instead_of_passing():
    store = FakeSnapshotStore()

    result = run(RecordingSync(), snapshot_store=store, pipeline=DECLARED)

    assert statuses(result)[0] == ("customers", StepStatus.CHECK_FAILED)
    assert checks_of(result, "customers")["not_null(email)"].message == (
        "customers: not_null(email) failed — the null count was not measured"
    )
    assert store.saves == []


SYNC_TRANSFORM_SYNC = """
name: shop
steps:
  - name: customers
    source: shop
    tables:
      - {name: customers, mode: full_refresh, primary_key: id}
  - name: transform
    type: transform
    project: dbt
  - name: products
    source: shop
    tables:
      - {name: products, mode: full_refresh, primary_key: sku}
"""

TRANSFORM_ONLY = """
name: shop
steps:
  - {name: transform, type: transform, project: dbt}
"""

WAREHOUSE_ONLY_ENV = {"WAREHOUSE_PASSWORD": WAREHOUSE_PASSWORD}


def transform_result(*tests, crashed=False, failed_models=()) -> TransformResult:
    return TransformResult(tests=tests, crashed=crashed, failed_models=failed_models)


def planned_transform(transform: FakeTransform) -> PlannedTransformStep:
    step = load_pipeline(TRANSFORM_ONLY).steps[0]
    warehouse = ResolvedConnection("h", 1, "d", "u", WAREHOUSE_PASSWORD)
    return PlannedTransformStep(step, warehouse, "shop", transform)  # type: ignore[arg-type]


def test_passing_dbt_tests_are_reported_as_checks_of_the_transform_step():
    transform = FakeTransform(
        transform_result(dbt_test("not_null_customer_orders_id"), dbt_test("unique_orders_id"))
    )

    result = run(RecordingSync(), pipeline=SYNC_TRANSFORM_SYNC, transform=transform)

    assert result.succeeded
    transform_step = result.steps[1]
    assert transform_step.status is StepStatus.PASSED
    assert [(c.table, c.check, c.status) for c in transform_step.checks] == [
        ("customer_orders", "not_null_customer_orders_id", CheckStatus.PASS),
        ("customer_orders", "unique_orders_id", CheckStatus.PASS),
    ]
    assert transform_step.rows_loaded == {}


def test_the_transform_engine_gets_the_resolved_warehouse_of_the_environment():
    transform = FakeTransform()

    run(RecordingSync(), pipeline=SYNC_TRANSFORM_SYNC, transform=transform)

    [(step, warehouse)] = transform.calls
    assert step == "transform"
    assert (warehouse.host, warehouse.port, warehouse.database) == ("localhost", 5433, "warehouse")
    assert warehouse.password == WAREHOUSE_PASSWORD


def test_failing_dbt_test_fails_its_checks_and_skips_every_later_step():
    sync = RecordingSync()
    transform = FakeTransform(
        transform_result(dbt_test("not_null_customer_orders_id", status="fail", failures=2))
    )

    result = run(sync, pipeline=SYNC_TRANSFORM_SYNC, transform=transform)

    assert statuses(result) == [
        ("customers", StepStatus.PASSED),
        ("transform", StepStatus.CHECK_FAILED),
        ("products", StepStatus.SKIPPED),
    ]
    [check] = result.steps[1].checks
    assert check.status is CheckStatus.FAIL
    assert check.message == (
        "customer_orders: dbt test not_null_customer_orders_id failed — 2 failing rows"
    )
    assert result.steps[1].error == "Step transform: Checks failed: " + check.message
    assert result.steps[0].rows_loaded == {"customers": 3}
    assert ("preflight", "products") not in sync.calls
    assert ("sync", "products") not in sync.calls


@pytest.mark.parametrize(
    ("measured", "error"),
    [
        (transform_result(crashed=True), "Pipeline shop, Step transform: dbt run failed"),
        (
            transform_result(dbt_test("unique_orders_id"), failed_models=("customer_orders",)),
            "Pipeline shop, Step transform: dbt run failed (models: customer_orders)",
        ),
    ],
    ids=["crash-without-tests", "broken-model-with-passing-tests"],
)
def test_crash_or_broken_model_fails_the_step_and_skips_every_later_step(measured, error):
    sync = RecordingSync()

    result = run(sync, pipeline=SYNC_TRANSFORM_SYNC, transform=FakeTransform(measured))

    assert statuses(result) == [
        ("customers", StepStatus.PASSED),
        ("transform", StepStatus.FAILED),
        ("products", StepStatus.SKIPPED),
    ]
    assert result.steps[1].error == error
    assert result.steps[1].checks == ()
    assert ("sync", "products") not in sync.calls


@pytest.mark.parametrize(
    ("tests", "crashed", "failed_models", "expected"),
    [
        ((), False, (), None),
        (("pass",), False, (), None),
        (("warn",), False, (), None),
        (("fail",), False, (), CheckFailedError),
        (("error",), False, (), CheckFailedError),
        (("skipped",), False, (), CheckFailedError),
        ((), True, (), TransformFailedError),
        (("pass",), True, (), TransformFailedError),
        (("fail",), True, (), TransformFailedError),
        ((), False, ("customer_orders",), TransformFailedError),
        (("pass",), False, ("customer_orders",), TransformFailedError),
        (("fail",), False, ("customer_orders",), TransformFailedError),
        (("fail",), True, ("customer_orders",), TransformFailedError),
    ],
)
def test_a_crash_or_broken_model_outranks_whatever_the_tests_say(
    tests, crashed, failed_models, expected
):
    facts = tuple(dbt_test(f"t{i}", status=status) for i, status in enumerate(tests))
    step = planned_transform(
        FakeTransform(transform_result(*facts, crashed=crashed, failed_models=failed_models))
    )

    if expected is None:
        assert len(step(RecordingSync()).checks) == len(tests)
    else:
        with pytest.raises(expected):
            step(RecordingSync())


def test_an_engine_error_fails_with_the_fixed_message_and_keeps_none_of_its_text():
    transform = FakeTransform(fail_with=RuntimeError(f"password {WAREHOUSE_PASSWORD} rejected"))

    with pytest.raises(TransformFailedError) as raised:
        planned_transform(transform)(RecordingSync())

    assert str(raised.value) == "Pipeline shop, Step transform: dbt run failed"
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_a_failed_transform_run_reports_no_warehouse_password_anywhere():
    transforms = [
        FakeTransform(fail_with=RuntimeError(f"auth failed: {WAREHOUSE_PASSWORD}")),
        FakeTransform(transform_result(dbt_test("not_null_id", status="fail"))),
        FakeTransform(transform_result(failed_models=("customer_orders",))),
    ]

    for transform in transforms:
        result = run(RecordingSync(), pipeline=SYNC_TRANSFORM_SYNC, transform=transform)

        assert not result.succeeded
        texts = [repr(result), str(result)]
        texts += [step.error or "" for step in result.steps]
        texts += [check.message for step in result.steps for check in step.checks]
        assert_no_secret_in(*texts)


def test_a_transform_step_without_an_engine_is_rejected_before_any_step_runs():
    sync = RecordingSync()

    with pytest.raises(PipelineValidationError) as raised:
        run(sync, pipeline=SYNC_TRANSFORM_SYNC, transform=None)

    assert raised.value.problems == (
        "steps[1]: a Transform Step needs a Transform engine, and none is set",
    )
    assert sync.calls == []


def test_a_transform_step_needs_no_source_secret_and_no_earlier_sync():
    sync = RecordingSync()
    transform = FakeTransform(transform_result(dbt_test("unique_orders_id")))

    result = run(sync, env=WAREHOUSE_ONLY_ENV, pipeline=TRANSFORM_ONLY, transform=transform)

    assert statuses(result) == [("transform", StepStatus.PASSED)]
    assert sync.calls == []
    assert [step for step, _ in transform.calls] == ["transform"]


def test_a_transform_step_first_runs_before_the_sync_that_follows_it():
    sync = RecordingSync()
    transform = FakeTransform()
    pipeline = (
        TRANSFORM_ONLY
        + """  - name: products
    source: shop
    tables:
      - {name: products, mode: full_refresh, primary_key: sku}
"""
    )

    result = run(sync, pipeline=pipeline, transform=transform)

    assert statuses(result) == [
        ("transform", StepStatus.PASSED),
        ("products", StepStatus.PASSED),
    ]
    assert transform.calls and sync.calls[0] == ("preflight", "products")


def orders_step(store: FakeSnapshotStore | None = None) -> PlannedStep:
    return PlannedStep(
        load_pipeline(PIPELINE).steps[1],
        ResolvedConnection("h", 1, "d", "u", SOURCE_PASSWORD),
        ResolvedConnection("h", 1, "d", "u", WAREHOUSE_PASSWORD),
        "shop",
        store or FakeSnapshotStore(),
        FixedClock(),
    )


def assert_unchained(error: Exception) -> None:
    assert error.__cause__ is None and error.__context__ is None


@pytest.mark.parametrize("stage", ["preflight", "sync"])
def test_source_unreachable_marker_becomes_source_unreachable_error(stage):
    marker = {"orders": SourceUnreachable("order_items")}
    sync = RecordingSync(**{f"fail_{stage}_of": marker})

    with pytest.raises(SourceUnreachableError) as raised:
        orders_step()(sync)

    assert type(raised.value) is SourceUnreachableError
    assert str(raised.value) == (
        "Pipeline shop, Step orders, table order_items: Source is unreachable"
    )
    assert raised.value.table == "order_items"
    assert_unchained(raised.value)


@pytest.mark.parametrize(
    ("sync_kwargs", "store_kwargs"),
    [
        ({"fail_sync_of": {"orders": WarehouseUnreachable()}}, {}),
        ({}, {"fail_load": WarehouseUnreachable()}),
        ({}, {"fail_save": WarehouseUnreachable()}),
    ],
    ids=["sync", "snapshot load", "snapshot save"],
)
def test_warehouse_unreachable_marker_becomes_warehouse_unreachable_error(
    sync_kwargs, store_kwargs
):
    with pytest.raises(WarehouseUnreachableError) as raised:
        orders_step(FakeSnapshotStore(**store_kwargs))(RecordingSync(**sync_kwargs))

    assert type(raised.value) is WarehouseUnreachableError
    assert str(raised.value) == "Pipeline shop, Step orders: Warehouse is unreachable"
    assert_unchained(raised.value)


def test_an_unreachable_source_fails_its_step_and_skips_later_steps():
    sync = RecordingSync(fail_preflight_of={"customers": SourceUnreachable("customers")})

    result = run(sync)

    assert statuses(result) == [
        ("customers", StepStatus.FAILED),
        ("orders", StepStatus.SKIPPED),
        ("products", StepStatus.SKIPPED),
    ]
    assert result.steps[0].error == (
        "Pipeline shop, Step customers, table customers: Source is unreachable"
    )


def test_a_step_error_from_the_sync_keeps_its_own_message():
    failed = SyncFailedError("Pipeline shop, Step orders, table orders: load failed")

    with pytest.raises(SyncFailedError) as raised:
        orders_step()(RecordingSync(fail_sync_of={"orders": failed}))

    assert raised.value is failed
    assert str(raised.value) == "Pipeline shop, Step orders, table orders: load failed"


SOURCE_ONLY_ENV = StrictEnv({"SHOP_DB_PASSWORD": SOURCE_PASSWORD})
DUCKDB_WAREHOUSE = ResolvedDuckDb(path=DUCKDB_PATH)


def run_on_duckdb(sync: RecordingSync, **options) -> RunResult:
    return run(sync, env=SOURCE_ONLY_ENV, settings=DUCKDB_SETTINGS, **options)


def test_a_duckdb_run_needs_only_the_source_secrets():
    sync = RecordingSync()
    store = FakeSnapshotStore()
    transform = FakeTransform(transform_result(dbt_test("unique_orders_id")))

    result = run_on_duckdb(
        sync, snapshot_store=store, pipeline=SYNC_TRANSFORM_SYNC, transform=transform
    )

    assert statuses(result) == [
        ("customers", StepStatus.PASSED),
        ("transform", StepStatus.PASSED),
        ("products", StepStatus.PASSED),
    ]


def test_a_duckdb_transform_only_run_needs_no_secret_at_all():
    transform = FakeTransform()

    result = run(
        RecordingSync(),
        env=StrictEnv({}),
        settings=DUCKDB_SETTINGS,
        pipeline=TRANSFORM_ONLY,
        transform=transform,
    )

    assert result.succeeded
    assert transform.calls == [("transform", DUCKDB_WAREHOUSE)]


def test_a_duckdb_run_hands_every_warehouse_call_the_path_as_written():
    sync = RecordingSync()
    store = FakeSnapshotStore()
    transform = FakeTransform()

    run_on_duckdb(sync, snapshot_store=store, pipeline=SYNC_TRANSFORM_SYNC, transform=transform)

    sources, warehouses = sync.connections[0::2], sync.connections[1::2]
    assert [type(source) for source in sources] == [ResolvedConnection, ResolvedConnection]
    assert warehouses == [DUCKDB_WAREHOUSE, DUCKDB_WAREHOUSE]
    assert store.warehouses == [DUCKDB_WAREHOUSE] * 4
    assert transform.calls == [("transform", DUCKDB_WAREHOUSE)]


def test_a_duckdb_run_still_masks_the_source_password_in_errors():
    leak = RuntimeError(f"auth failed for password {SOURCE_PASSWORD}")
    sync = RecordingSync(fail_sync_of={"customers": leak})

    result = run_on_duckdb(sync)

    assert result.steps[0].error == "Step customers: RuntimeError: auth failed for password ***"
    assert_no_secret_in(repr(result), str(result))


MONGO_SENTINEL = "S3NTINEL"
MONGO_URI = f"mongodb://adops:{MONGO_SENTINEL}@mongo.example:27017/shop?authSource=admin"


def planned_mongo_step(connection_string: str = MONGO_URI) -> PlannedStep:
    return PlannedStep(
        load_pipeline(PIPELINE).steps[1],
        ResolvedMongo(connection_string, "shop"),
        ResolvedConnection("h", 1, "d", "u", WAREHOUSE_PASSWORD),
        "shop",
        FakeSnapshotStore(),
        FixedClock(),
    )


@pytest.mark.parametrize(
    "leak",
    [
        f"could not reach {MONGO_URI}",
        f"auth failed for adops:{MONGO_SENTINEL}@mongo.example",
        f"bad password {MONGO_SENTINEL}",
    ],
)
def test_a_mongodb_connection_string_and_its_password_are_masked_in_step_errors(leak):
    sync = RecordingSync(fail_preflight_of={"orders": Exception(leak)})

    with pytest.raises(SyncFailedError) as raised:
        planned_mongo_step()(sync)

    assert "***" in str(raised.value)
    assert MONGO_SENTINEL not in str(raised.value)
    assert "mongo.example:27017" not in str(raised.value)


def test_a_percent_encoded_mongodb_password_is_masked_in_both_spellings():
    step = planned_mongo_step("mongodb+srv://adops:p%40ss%2FS3NTINEL@cluster.example/shop")
    leaks = ["p%40ss%2FS3NTINEL", "p@ss/S3NTINEL"]
    sync = RecordingSync(fail_preflight_of={"orders": Exception(" and ".join(leaks))})

    with pytest.raises(SyncFailedError) as raised:
        step(sync)

    assert str(raised.value) == "Step orders: Exception: *** and ***"


def test_a_mongodb_connection_string_without_a_password_is_still_masked_whole():
    uri = "mongodb://mongo.internal:27017/shop"
    sync = RecordingSync(fail_preflight_of={"orders": Exception(f"timeout: {uri[10:]}")})

    with pytest.raises(SyncFailedError) as raised:
        planned_mongo_step(uri)(sync)

    assert str(raised.value) == "Step orders: Exception: timeout: mongo.internal:27017/shop"
    assert ResolvedMongo(uri, "shop").secret_values() == (uri,)


def test_a_resolved_mongodb_source_never_prints_its_connection_string():
    resolved = ResolvedMongo(MONGO_URI, "shop")

    assert repr(resolved) == (
        "ResolvedMongo(connection_string='***', database='shop', kind='mongodb')"
    )
    assert MONGO_SENTINEL not in repr(planned_mongo_step())


COMMUNITY_TOKEN = "tok-S3NTINEL-AAAA"
COMMUNITY_KEY = "key-S3NTINEL-BB"


def community_source(*secrets: str) -> ResolvedCommunitySource:
    return ResolvedCommunitySource(
        connector="source-faker",
        manifest=None,
        version="7.2.4",
        config={"count": 5, "auth": {"token": COMMUNITY_TOKEN}, "keys": [{"key": COMMUNITY_KEY}]},
        secrets=secrets or (COMMUNITY_TOKEN, COMMUNITY_KEY),
    )


def planned_community_step(
    source: ResolvedCommunitySource | None = None, store=None, records=()
) -> PlannedStep:
    return PlannedStep(
        load_pipeline(PIPELINE).steps[0],
        community_source() if source is None else source,
        ResolvedConnection("h", 1, "d", "u", WAREHOUSE_PASSWORD),
        "shop",
        FakeSnapshotStore() if store is None else store,
        FixedClock(),
        "dev",
        tuple(records),
    )


def test_every_community_config_secret_is_masked_in_a_step_error_before_urls():
    leak = Exception(
        f"token {COMMUNITY_TOKEN} rejected; key {COMMUNITY_KEY} at "
        f"https://api.example/v1?key={COMMUNITY_KEY}"
    )
    sync = RecordingSync(fail_preflight_of={"customers": leak})

    with pytest.raises(SyncFailedError) as raised:
        planned_community_step()(sync)

    assert str(raised.value) == "Step customers: Exception: token *** rejected; key *** at ***"
    assert "S3NTINEL" not in repr(planned_community_step())


def test_an_empty_community_secret_does_not_mask_every_gap_in_a_step_error():
    sync = RecordingSync(fail_preflight_of={"customers": Exception(f"bad {COMMUNITY_TOKEN}")})

    with pytest.raises(SyncFailedError) as raised:
        planned_community_step(community_source("", COMMUNITY_TOKEN))(sync)

    assert str(raised.value) == "Step customers: Exception: bad ***"


def test_a_community_step_takes_the_sql_path_not_the_document_path():
    store = FakeSnapshotStore()
    step = planned_community_step(store=store)

    outcome = step(RecordingSync())

    assert outcome.checks
    assert all(check.status is CheckStatus.PASS for check in outcome.checks)
    assert step._document_tables({"customers": SourceFacts(True, frozenset({"id"}))}) is None
    assert store.saves == [("shop", "shop", "customers")]


def test_the_plan_gives_a_community_step_only_records_of_its_own_tables():
    settings = SETTINGS.replace(
        "    sources:\n",
        "    sources:\n      faker: {type: airbyte, connector: source-faker, version: 7.2.4,"
        " config: {auth: {token_env: FAKER_TOKEN}}}\n",
        1,
    )
    pipeline = (
        "name: shop\nsteps:\n  - name: people\n    source: faker\n    tables:\n"
        "      - {name: users, mode: full_refresh, primary_key: id}\n"
    )
    records = [
        AcceptedChangeRecord("r-users", "faker", "users", ()),
        AcceptedChangeRecord("r-child", "faker", "users__emails", ()),
    ]

    plan = _build_plan(
        load_pipeline(pipeline),
        "dev",
        load_project_settings(settings).environments["dev"],
        {**ENV, "FAKER_TOKEN": COMMUNITY_TOKEN},
        FakeSnapshotStore(),
        FixedClock(),
        None,
        None,
        records=records,
    )

    [step] = plan.steps
    assert isinstance(step.source, ResolvedCommunitySource)
    assert step.source.config == {"auth": {"token": COMMUNITY_TOKEN}}
    assert [record.id for record in step.records] == ["r-users"]


def test_a_duckdb_run_leaves_error_text_without_secrets_unchanged():
    sync = RecordingSync(fail_sync_of={"customers": RuntimeError("disk full")})

    result = run_on_duckdb(sync)

    assert result.steps[0].error == "Step customers: RuntimeError: disk full"


def run_reverse(
    engine: FakeReverseSync | None,
    environment: str = "dev",
    env=REVERSE_ENV,
    orchestrator=None,
    pipeline: str = REVERSE_PIPELINE,
    settings: str = REVERSE_SETTINGS,
) -> RunResult:
    return run_pipeline(
        pipeline,
        settings,
        environment,
        env,
        RecordingSync(),
        FakeSnapshotStore(),
        FixedClock(),
        orchestrator,
        reverse_sync=engine,
    )


def planned_reverse(engine: FakeReverseSync, environment: str = "stage") -> PlannedReverseSyncStep:
    return PlannedReverseSyncStep(
        load_pipeline(REVERSE_PIPELINE).steps[0],
        ResolvedConnection("w", 5432, "warehouse_stage", "adops", STAGE_WAREHOUSE_PASSWORD),
        ResolvedConnection("t", 5440, "crm", "crm_writer", TARGET_PASSWORD),
        environment,
        "crm_push",
        engine,
    )


SINGLE_REVERSE_SYNC = REVERSE_PIPELINE.split("  - type: reverse_sync\n    name: push_again")[0]
EXPECTED_SAMPLE = PreviewSample(inserts=(3,), updates=((2, ("orders",)),), deletes=(), kept=(4, 5))


@pytest.mark.parametrize("environment", ["dev", "staging"])
def test_a_non_writing_environment_gets_a_preview_and_never_reaches_apply(environment):
    engine = FakeReverseSync()

    result = run_reverse(engine, environment)

    assert result.succeeded
    assert engine.applied == []
    preview = result.steps[0].preview
    assert preview is not None
    assert (preview.inserts, preview.updates, preview.deletes, preview.kept) == (1, 1, 0, 2)
    assert preview.sample == EXPECTED_SAMPLE
    assert preview.written is False
    assert [check.status for check in result.steps[0].checks] == [CheckStatus.PASS] * 5


def test_stage_applies_the_very_diff_the_preview_reports(monkeypatch: pytest.MonkeyPatch):
    computed: list[Diff] = []

    def spy(*args, **kwargs) -> Diff:
        computed.append(compute_diff(*args, **kwargs))
        return computed[-1]

    monkeypatch.setattr(run_pipeline_module, "compute_diff", spy)
    engine = FakeReverseSync()

    result = run_reverse(engine, "stage", pipeline=SINGLE_REVERSE_SYNC)

    assert result.succeeded
    assert len(computed) == 1
    assert engine.applied_diff is computed[0]
    preview = result.steps[0].preview
    assert preview is not None and preview.written is True
    assert (preview.inserts, preview.updates, preview.deletes, preview.kept) == (
        len(computed[0].inserts),
        len(computed[0].updates),
        len(computed[0].deletes),
        len(computed[0].kept),
    )
    assert preview.sample == EXPECTED_SAMPLE


def test_the_engine_reads_from_the_selected_environments_own_warehouse_and_target():
    dev, stage = FakeReverseSync(), FakeReverseSync()

    run_reverse(dev, "dev")
    run_reverse(stage, "stage")

    _, dev_warehouse, dev_target = dev.reads[0]
    _, stage_warehouse, stage_target = stage.reads[0]
    assert dev_warehouse == ResolvedDuckDb("dev.duckdb")
    assert stage_warehouse == ResolvedConnection(
        "warehouse-stage.internal", 5432, "warehouse_stage", "adops", STAGE_WAREHOUSE_PASSWORD
    )
    assert (
        dev_target
        == stage_target
        == ResolvedConnection("crm.internal", 5440, "crm", "crm_writer", TARGET_PASSWORD)
    )
    assert stage.applied[0][1] == stage_target


def test_a_failing_reverse_sync_check_writes_nothing_and_raises_check_failed():
    every_row_changes = tuple({**row, "orders": 99} for row in TARGET_ROWS[:2])
    engine = FakeReverseSync(target_rows=every_row_changes)

    with pytest.raises(CheckFailedError) as raised:
        planned_reverse(engine)(RecordingSync())

    assert engine.applied == []
    assert "max_change failed" in str(raised.value)


def test_a_failed_reverse_sync_check_stops_every_later_step():
    every_row_changes = tuple({**row, "orders": 99} for row in TARGET_ROWS[:2])
    engine = FakeReverseSync(target_rows=every_row_changes)

    result = run_reverse(engine, "stage")

    assert statuses(result) == [
        ("push_stats", StepStatus.CHECK_FAILED),
        ("push_again", StepStatus.SKIPPED),
    ]
    assert engine.applied == []
    assert [name for name, _, _ in engine.reads] == ["push_stats"]


@pytest.mark.parametrize(
    ("measured", "failing"),
    [
        ({"duplicate_keys": 2}, CheckName.KEY_UNIQUE),
        ({"null_keys": 1}, CheckName.KEY_NOT_NULL),
        ({"target_table_exists": False}, CheckName.TARGET_COLUMNS_EXIST),
        ({"missing_target_columns": ("total",)}, CheckName.TARGET_COLUMNS_EXIST),
        ({"result_rows": ()}, CheckName.RESULT_NOT_EMPTY),
    ],
)
def test_every_measured_fact_reaches_its_check_before_anything_is_written(measured, failing):
    engine = FakeReverseSync(**measured)

    result = run_reverse(engine, "stage")

    failed = [c.check for c in result.steps[0].checks if c.status is CheckStatus.FAIL]
    assert failed == [failing]
    assert engine.applied == []


def test_a_delete_missing_step_previews_absent_target_rows_as_deletes():
    pipeline = REVERSE_PIPELINE.replace(
        "      total_amount: total\n",
        "      total_amount: total\n    delete_missing: true\n    max_change_share: 1\n",
    )

    result = run_reverse(FakeReverseSync(), "dev", pipeline=pipeline)

    preview = result.steps[0].preview
    assert preview is not None
    assert (preview.deletes, preview.kept, preview.sample.deletes) == (2, 0, (4, 5))


@pytest.mark.parametrize(
    ("engine", "error", "message"),
    [
        (
            FakeReverseSync(fail_read=TargetUnreachable()),
            ReverseSyncTargetUnreachableError,
            "Pipeline crm_push, Step push_stats: Target crm is unreachable",
        ),
        (
            FakeReverseSync(fail_apply=TargetUnreachable()),
            ReverseSyncTargetUnreachableError,
            "Pipeline crm_push, Step push_stats: Target crm is unreachable",
        ),
        (
            FakeReverseSync(fail_apply=WriteFailed()),
            ReverseSyncWriteFailedError,
            "Pipeline crm_push, Step push_stats: the write to Target crm failed "
            "and was rolled back; the Target was left unchanged",
        ),
        (
            FakeReverseSync(fail_read=WarehouseUnreachable()),
            WarehouseUnreachableError,
            "Pipeline crm_push, Step push_stats: Warehouse is unreachable",
        ),
    ],
    ids=["target on read", "target on apply", "write failed", "warehouse on read"],
)
def test_engine_markers_become_fixed_unchained_errors(engine, error, message):
    with pytest.raises(error) as raised:
        planned_reverse(engine)(RecordingSync())

    assert type(raised.value) is error
    assert str(raised.value) == message
    assert_unchained(raised.value)
    assert_no_secret_in(str(raised.value), repr(raised.value))


def leaky_engine_error(environment: str) -> RuntimeError:
    text = f"could not connect to postgresql://crm_writer:{TARGET_PASSWORD}@crm.internal/crm"
    if environment == "stage":
        text += f" (warehouse password={STAGE_WAREHOUSE_PASSWORD})"
    return RuntimeError(text)


@pytest.mark.parametrize(
    ("environment", "stage"), [("dev", "read"), ("stage", "read"), ("stage", "apply")]
)
def test_an_unexpected_engine_error_fails_the_step_with_secrets_masked(environment, stage):
    engine = FakeReverseSync(**{f"fail_{stage}": leaky_engine_error(environment)})

    result = run_reverse(engine, environment)

    report = result.steps[0]
    assert statuses(result) == [
        ("push_stats", StepStatus.FAILED),
        ("push_again", StepStatus.SKIPPED),
    ]
    assert report.error is not None and report.error.startswith("Step push_stats: RuntimeError")
    assert_no_secret_in(report.error, repr(result))


def test_a_write_failure_fails_the_run_with_no_secret_and_skips_later_steps():
    result = run_reverse(FakeReverseSync(fail_apply=WriteFailed()), "stage")

    assert statuses(result) == [
        ("push_stats", StepStatus.FAILED),
        ("push_again", StepStatus.SKIPPED),
    ]
    assert result.steps[0].error is not None
    assert "left unchanged" in result.steps[0].error
    assert result.steps[0].preview is None
    assert_no_secret_in(repr(result))


def test_a_reverse_sync_step_without_an_engine_is_rejected_before_any_step_runs():
    with pytest.raises(PipelineValidationError) as raised:
        run_reverse(None)

    assert raised.value.problems == (
        "steps[0]: a Reverse Sync Step needs a Reverse Sync engine, and none is set",
    )


def test_a_reverse_sync_step_needs_its_target_defined_in_the_environment():
    engine = FakeReverseSync()

    with pytest.raises(PipelineValidationError) as raised:
        run_reverse(engine, settings=SETTINGS, env=ENV)

    assert raised.value.problems[0].startswith("steps[0].target: Step push_stats writes to Target")
    assert engine.reads == []


def test_a_missing_target_password_is_reported_by_name_before_any_step_runs():
    engine = FakeReverseSync()

    with pytest.raises(MissingSecretError) as raised:
        run_reverse(engine, "stage", env={"STAGE_WAREHOUSE_PASSWORD": "x"})

    assert raised.value.names == ("CRM_TARGET_PASSWORD",)
    assert engine.reads == []


def test_the_reverse_sync_plan_never_prints_a_password():
    captured: list[RunPlan] = []

    class CapturingOrchestrator:
        def execute(self, plan: RunPlan, sync: Sync) -> RunResult:
            captured.append(plan)
            return InOrderOrchestrator().execute(plan, sync)

    run_reverse(FakeReverseSync(), "stage", orchestrator=CapturingOrchestrator())

    assert_no_secret_in(repr(captured[0]), str(captured[0]))


def test_a_step_of_an_unknown_kind_is_a_programming_error():
    settings = load_project_settings(REVERSE_SETTINGS)
    pipeline = Pipeline.model_construct(name="odd", steps=[object()])

    with pytest.raises(AssertionError):
        _build_plan(
            pipeline,
            "dev",
            settings.environments["dev"],
            REVERSE_ENV,
            FakeSnapshotStore(),
            FixedClock(),
            None,
            None,
        )


SHOP_SOURCE = """
      shop:
        type: postgres
        host: localhost
        port: 5432
        database: shop
        user: shop
        password_env: SHOP_DB_PASSWORD
"""

BRANCH_SETTINGS = f"""
environments:
  dev:
    warehouse:
      type: duckdb
      path: dev.duckdb
    sources:{SHOP_SOURCE}
    targets:{CRM_TARGET}
  stage:
    warehouse:
      type: duckdb
      path: stage.duckdb
    sources:{SHOP_SOURCE}
    targets:{CRM_TARGET}
"""

NO_STAGE_SETTINGS = BRANCH_SETTINGS.split("  stage:")[0]

BRANCH_ENV = {"SHOP_DB_PASSWORD": SOURCE_PASSWORD, "CRM_TARGET_PASSWORD": TARGET_PASSWORD}

BRANCH_PIPELINE = """
name: shop
steps:
  - name: customers
    source: shop
    tables:
      - name: customers
        mode: full_refresh
        primary_key: id
  - {name: build, type: transform, project: dbt}
  - type: reverse_sync
    name: push_stats
    model: customer_stats
    target: crm
    target_table: customer_stats
    key: customer_id
    mapping:
      order_count: orders
      total_amount: total
"""

BRANCH = "br_feat"
STEP_NAMES = ["customers", "build", "push_stats"]
PARAMETERIZED_SOURCES = b"schema: \"{{ var('adops_raw_schema_shop', 'raw_shop') }}\""
HARD_CODED_SOURCES = b"schema: raw_shop"


def dbt_files(
    sources: bytes = PARAMETERIZED_SOURCES, model: bytes = b"select 1"
) -> FakeProjectFiles:
    return FakeProjectFiles(
        {"dbt": {"models/sources.yml": sources, "models/customer_orders.sql": model}}
    )


def fingerprints_of(files: ProjectFiles) -> dict[str, str]:
    return dict(current_fingerprints(load_pipeline(BRANCH_PIPELINE).steps, files, BUILTIN_RULES))


def store_matching(files: ProjectFiles, **changed: str) -> FakeFingerprintStore:
    return FakeFingerprintStore({"shop": {**fingerprints_of(files), **changed}})


@dataclass
class CountingOrchestrator:
    plans: list[RunPlan] = field(default_factory=list)

    def execute(self, plan: RunPlan, sync: Sync) -> RunResult:
        self.plans.append(plan)
        return InOrderOrchestrator().execute(plan, sync)


def run_with_fingerprints(
    store: FakeFingerprintStore,
    files: FakeProjectFiles,
    environment: str = STAGE,
    transform: FakeTransform | None = None,
    engine: FakeReverseSync | None = None,
) -> RunResult:
    return run_pipeline(
        BRANCH_PIPELINE,
        BRANCH_SETTINGS,
        environment,
        BRANCH_ENV,
        RecordingSync(),
        FakeSnapshotStore(),
        FixedClock(),
        None,
        transform or FakeTransform(),
        engine or FakeReverseSync(),
        StepFingerprinting(store, files),
    )


def run_branch(
    store: FakeFingerprintStore,
    files: FakeProjectFiles,
    sync: RecordingSync | None = None,
    orchestrator: CountingOrchestrator | None = None,
    engine: FakeReverseSync | None = None,
    settings: str = BRANCH_SETTINGS,
    env=BRANCH_ENV,
) -> RunResult:
    fingerprinting = StepFingerprinting(store, files)
    branch = plan_branch_run(BRANCH_PIPELINE, BRANCH, fingerprinting, BUILTIN_RULES, {})
    return run_pipeline(
        BRANCH_PIPELINE,
        settings,
        BRANCH,
        env,
        sync or RecordingSync(),
        FakeSnapshotStore(),
        FixedClock(),
        orchestrator,
        FakeTransform(),
        engine or FakeReverseSync(),
        fingerprinting,
        branch,
    )


def test_fingerprint_fakes_satisfy_their_ports():
    assert isinstance(FakeFingerprintStore(), StepFingerprintStore)
    assert isinstance(FakeProjectFiles(), ProjectFiles)


def test_a_passing_stage_run_saves_every_steps_fingerprint_in_step_order():
    store, files = FakeFingerprintStore(), dbt_files()

    result = run_with_fingerprints(store, files)

    assert result.succeeded
    assert store.saves == [("shop", name) for name in STEP_NAMES]
    assert store.fingerprints["shop"] == fingerprints_of(files)


def test_a_failed_check_saves_the_earlier_steps_fingerprint_only():
    store = FakeFingerprintStore()
    failing = FakeTransform(transform_result(dbt_test("unique_id", status="fail")))

    result = run_with_fingerprints(store, dbt_files(), transform=failing)

    assert statuses(result) == [
        ("customers", StepStatus.PASSED),
        ("build", StepStatus.CHECK_FAILED),
        ("push_stats", StepStatus.SKIPPED),
    ]
    assert store.saves == [("shop", "customers")]


def test_a_raised_step_error_saves_no_fingerprint_for_that_step():
    store = FakeFingerprintStore()

    result = run_with_fingerprints(store, dbt_files(), transform=FakeTransform(fail_with=OSError()))

    assert result.steps[1].status is StepStatus.FAILED
    assert store.saves == [("shop", "customers")]


@pytest.mark.parametrize("environment", ["dev", BRANCH])
def test_dev_and_branch_runs_never_save_a_fingerprint(environment):
    files = dbt_files()
    store = store_matching(files, build="old")

    if environment == BRANCH:
        result = run_branch(store, files)
    else:
        result = run_with_fingerprints(store, files, environment)

    assert result.succeeded
    assert store.saves == []


def test_the_fingerprint_stage_saves_is_the_one_a_branch_compares():
    store, files = FakeFingerprintStore(), dbt_files()
    run_with_fingerprints(store, files)

    branch = plan_branch_run(
        BRANCH_PIPELINE, BRANCH, StepFingerprinting(store, files), BUILTIN_RULES, {}
    )

    assert branch == BranchRun(BRANCH, fingerprints_of(files), None)


def test_a_changed_dbt_file_changes_only_the_transform_steps_fingerprint():
    store = FakeFingerprintStore()
    run_with_fingerprints(store, dbt_files())

    edited = dbt_files(model=b"select 2")
    branch = plan_branch_run(
        BRANCH_PIPELINE, BRANCH, StepFingerprinting(store, edited), BUILTIN_RULES, {}
    )

    assert branch.first_changed == 1
    assert edited.reads == ["dbt", "dbt"]


def test_a_branch_defers_steps_before_the_first_changed_one_and_runs_every_later_one():
    files = dbt_files()
    sync, orchestrator = RecordingSync(), CountingOrchestrator()

    result = run_branch(store_matching(files, build="old"), files, sync, orchestrator)

    [plan] = orchestrator.plans
    assert [task.name for task in plan.steps] == ["build", "push_stats"]
    assert sync.calls == []
    assert statuses(result) == [
        ("customers", StepStatus.DEFERRED),
        ("build", StepStatus.PASSED),
        ("push_stats", StepStatus.PASSED),
    ]
    assert result.environment == BRANCH
    assert result.succeeded


def test_a_branch_that_matches_stage_never_calls_the_orchestrator():
    files = dbt_files()
    sync, orchestrator = RecordingSync(), CountingOrchestrator()

    result = run_branch(store_matching(files), files, sync, orchestrator)

    assert orchestrator.plans == []
    assert sync.calls == []
    assert result == RunResult(
        "shop", BRANCH, tuple(StepReport(name, StepStatus.DEFERRED) for name in STEP_NAMES)
    )
    assert result.succeeded


def test_a_deferred_sync_needs_no_source_secret():
    files = dbt_files()
    env = StrictEnv({"CRM_TARGET_PASSWORD": TARGET_PASSWORD})

    result = run_branch(store_matching(files, build="old"), files, env=env)

    assert result.succeeded


def test_a_failed_step_after_a_deferred_one_fails_the_run():
    result = RunResult(
        "shop",
        BRANCH,
        (StepReport("a", StepStatus.DEFERRED), StepReport("b", StepStatus.CHECK_FAILED)),
    )

    assert not result.succeeded


def test_a_branch_before_any_stage_run_rebuilds_every_step_from_the_real_source():
    store, files = FakeFingerprintStore(), dbt_files()
    sync, orchestrator, engine = RecordingSync(), CountingOrchestrator(), FakeReverseSync()

    branch = plan_branch_run(
        BRANCH_PIPELINE, BRANCH, StepFingerprinting(store, files), BUILTIN_RULES, {}
    )
    result = run_branch(store, files, sync, orchestrator, engine)

    assert branch == BranchRun(BRANCH, {}, 0)
    assert statuses(result) == [(name, StepStatus.PASSED) for name in STEP_NAMES]
    assert result.succeeded
    assert store.saves == [] and store.fingerprints == {}
    [plan] = orchestrator.plans
    sync_task, transform_task, reverse_task = plan.steps
    assert plan.environment == BRANCH
    assert isinstance(sync_task, PlannedStep) and sync_task.environment == BRANCH
    source = ResolvedConnection("localhost", 5432, "shop", "shop", SOURCE_PASSWORD)
    assert sync_task.source == source
    assert sync.calls == [("preflight", "customers"), ("sync", "customers")]
    assert isinstance(transform_task, PlannedTransformStep)
    assert isinstance(reverse_task, PlannedReverseSyncStep) and reverse_task.environment == BRANCH
    reads = read_layout(SchemaLayout.for_branch(BRANCH), 0, load_pipeline(BRANCH_PIPELINE).steps)
    assert reads["build"].raw == {"shop": "br_feat__raw_shop"}
    assert reads["push_stats"].analytics == "br_feat__analytics"
    assert engine.applied == []
    preview = result.steps[-1].preview
    assert preview is not None and preview.written is False


def test_a_first_branch_run_with_hard_coded_dbt_sources_fails_before_any_step_runs():
    files = dbt_files(sources=HARD_CODED_SOURCES)
    sync, orchestrator = RecordingSync(), CountingOrchestrator()

    with pytest.raises(BranchSourcesNotParameterizedError) as raised:
        run_branch(FakeFingerprintStore(), files, sync, orchestrator)

    assert raised.value.source == "shop"
    assert orchestrator.plans == [] and sync.calls == []


def test_a_branch_run_without_a_stage_environment_is_rejected_by_name():
    files = dbt_files()

    with pytest.raises(PipelineValidationError) as raised:
        run_branch(store_matching(files, build="old"), files, settings=NO_STAGE_SETTINGS)

    assert raised.value.problems == (
        "environments.stage: a Branch run needs a stage Environment in adops.yaml, and none is set",
    )


def test_a_branch_run_must_run_under_its_branch_environments_name():
    branch = BranchRun(BRANCH, {"customers": "x"}, 0)

    with pytest.raises(ValueError, match="Branch Environment's name"):
        run_pipeline(
            BRANCH_PIPELINE,
            BRANCH_SETTINGS,
            STAGE,
            BRANCH_ENV,
            RecordingSync(),
            FakeSnapshotStore(),
            FixedClock(),
            branch=branch,
        )


def test_a_branch_reverse_sync_previews_even_though_stage_settings_write():
    files = dbt_files()
    stage_engine, branch_engine = FakeReverseSync(), FakeReverseSync()
    orchestrator = CountingOrchestrator()
    run_with_fingerprints(FakeFingerprintStore(), files, engine=stage_engine)

    result = run_branch(
        store_matching(files, build="old"), files, orchestrator=orchestrator, engine=branch_engine
    )

    assert writes_allowed(STAGE)
    assert len(stage_engine.applied) == 1
    reverse_task = orchestrator.plans[0].steps[-1]
    assert isinstance(reverse_task, PlannedReverseSyncStep)
    assert reverse_task.environment.startswith("br_")
    assert branch_engine.applied == []
    assert len(branch_engine.reads) == 1
    preview = result.steps[-1].preview
    assert preview is not None and preview.written is False


def test_a_rebuilt_sync_with_hard_coded_dbt_sources_fails_before_any_step_runs():
    files = dbt_files(sources=HARD_CODED_SOURCES)
    sync, orchestrator = RecordingSync(), CountingOrchestrator()

    with pytest.raises(BranchSourcesNotParameterizedError) as raised:
        run_branch(store_matching(files, customers="old"), files, sync, orchestrator)

    message = str(raised.value)
    assert "shop" in message and "adops_raw_schema_shop" in message
    assert "{{ var('adops_raw_schema_shop', 'raw_shop') }}" in message
    assert isinstance(raised.value, PipelineValidationError)
    assert raised.value.source == "shop"
    assert orchestrator.plans == [] and sync.calls == []


def test_a_rebuilt_sync_with_parameterized_dbt_sources_runs_every_step():
    files = dbt_files()

    result = run_branch(store_matching(files, customers="old"), files)

    assert [status for _, status in statuses(result)] == [StepStatus.PASSED] * 3


def test_hard_coded_dbt_sources_are_fine_when_the_sync_is_deferred():
    files = dbt_files(sources=HARD_CODED_SOURCES)

    result = run_branch(store_matching(files, build="old"), files)

    assert result.succeeded


def test_a_fingerprint_store_failure_fails_the_step_without_its_text():
    store = FakeFingerprintStore(fail_save=RuntimeError(f"connect {WAREHOUSE_PASSWORD}"))

    result = run_with_fingerprints(store, dbt_files())

    assert statuses(result)[:2] == [("customers", StepStatus.FAILED), ("build", StepStatus.SKIPPED)]
    assert result.steps[0].error == "Step customers: step fingerprint store: RuntimeError"


PROD_SETTINGS = (
    BRANCH_SETTINGS
    + "  prod:\n"
    + BRANCH_SETTINGS.split("  stage:\n")[1].replace("stage.duckdb", "prod.duckdb")
)


def run_deploy(
    deploy: DeployRun,
    environment: str = STAGE,
    records: tuple[AcceptedChangeRecord, ...] = (),
    orchestrator: CountingOrchestrator | None = None,
    transform: FakeTransform | None = None,
    sync: RecordingSync | None = None,
    env=BRANCH_ENV,
) -> RunResult:
    return run_pipeline(
        BRANCH_PIPELINE,
        PROD_SETTINGS,
        environment,
        env,
        sync or RecordingSync(),
        FakeSnapshotStore(),
        FixedClock(),
        orchestrator,
        transform or FakeTransform(),
        FakeReverseSync(),
        records=records,
        deploy=deploy,
    )


def shop_record(record_id: str, pipeline: str = "shop") -> AcceptedChangeRecord:
    return AcceptedChangeRecord(record_id, pipeline, "customers", ())


def test_the_deploy_state_fake_satisfies_its_port():
    assert isinstance(FakeDeployStateStore(), DeployStateStore)


def test_an_unchanged_deploy_runs_nothing_and_passes_with_every_step_unchanged():
    store, sync, orchestrator = FakeDeployStateStore(), RecordingSync(), CountingOrchestrator()

    result = run_deploy(DeployRun(None, store), sync=sync, orchestrator=orchestrator)

    assert orchestrator.plans == [] and sync.calls == []
    assert statuses(result) == [(name, StepStatus.UNCHANGED) for name in STEP_NAMES]
    assert result.succeeded and not result.retryable
    assert store.seen_saves == []


def test_an_unchanged_deploy_needs_no_secret():
    result = run_deploy(DeployRun(None, FakeDeployStateStore()), env=StrictEnv({}))

    assert result.succeeded


@pytest.mark.parametrize("environment", [STAGE, "prod"])
def test_a_from_step_deploy_marks_earlier_steps_unchanged_and_runs_every_later_one(environment):
    store, sync, orchestrator = FakeDeployStateStore(), RecordingSync(), CountingOrchestrator()

    result = run_deploy(DeployRun(1, store), environment, sync=sync, orchestrator=orchestrator)

    [plan] = orchestrator.plans
    assert [task.name for task in plan.steps] == ["build", "push_stats"]
    assert sync.calls == []
    assert statuses(result) == [
        ("customers", StepStatus.UNCHANGED),
        ("build", StepStatus.PASSED),
        ("push_stats", StepStatus.PASSED),
    ]
    assert result.environment == environment
    assert result.succeeded
    assert store.seen_saves == [("shop", ())]


def test_a_full_deploy_runs_every_step_and_saves_only_this_pipelines_records():
    store, orchestrator = FakeDeployStateStore(), CountingOrchestrator()
    records = (shop_record("r1"), shop_record("other", pipeline="billing"), shop_record("r2"))

    result = run_deploy(DeployRun(0, store), records=records, orchestrator=orchestrator)

    [plan] = orchestrator.plans
    assert [task.name for task in plan.steps] == STEP_NAMES
    assert [status for _, status in statuses(result)] == [StepStatus.PASSED] * 3
    assert store.seen_saves == [("shop", ("r1", "r2"))]
    assert store.load().seen_record_ids == {"r1", "r2"}


def test_a_failed_deploy_step_marks_no_record_seen():
    store = FakeDeployStateStore()
    failing = FakeTransform(transform_result(dbt_test("unique_id", status="fail")))

    result = run_deploy(DeployRun(0, store), records=(shop_record("r1"),), transform=failing)

    assert statuses(result) == [
        ("customers", StepStatus.PASSED),
        ("build", StepStatus.CHECK_FAILED),
        ("push_stats", StepStatus.SKIPPED),
    ]
    assert not result.succeeded
    assert store.seen_saves == []


def test_a_deploy_state_save_failure_fails_the_run_without_its_text():
    store = FakeDeployStateStore(fail_save=RuntimeError(f"connect {WAREHOUSE_PASSWORD}"))

    result = run_deploy(DeployRun(1, store), records=(shop_record("r1"),))

    assert not result.succeeded
    assert statuses(result) == [
        ("customers", StepStatus.UNCHANGED),
        ("build", StepStatus.PASSED),
        ("push_stats", StepStatus.FAILED),
    ]
    assert result.steps[-1].error == "Step push_stats: deploy state store: RuntimeError"
    assert not result.steps[-1].retryable
    assert_no_secret_in(repr(result), *(step.error or "" for step in result.steps))


def test_a_run_cannot_be_both_a_branch_run_and_a_deploy_run():
    with pytest.raises(ValueError, match="not both"):
        run_pipeline(
            BRANCH_PIPELINE,
            BRANCH_SETTINGS,
            BRANCH,
            BRANCH_ENV,
            RecordingSync(),
            FakeSnapshotStore(),
            FixedClock(),
            branch=BranchRun(BRANCH, {}, None),
            deploy=DeployRun(None, FakeDeployStateStore()),
        )


def test_a_passing_prod_run_saves_prods_own_step_fingerprints():
    store, files = FakeFingerprintStore(), dbt_files()

    result = run_pipeline(
        BRANCH_PIPELINE,
        PROD_SETTINGS,
        "prod",
        BRANCH_ENV,
        RecordingSync(),
        FakeSnapshotStore(),
        FixedClock(),
        None,
        FakeTransform(),
        FakeReverseSync(),
        StepFingerprinting(store, files),
    )

    assert result.succeeded and result.environment == "prod"
    assert store.saves == [("shop", name) for name in STEP_NAMES]
    assert store.fingerprints["shop"] == fingerprints_of(files)


@pytest.mark.parametrize(
    "steps",
    [
        (StepReport("a", StepStatus.UNCHANGED), StepReport("b", StepStatus.FAILED, retryable=True)),
        (StepReport("a", StepStatus.UNCHANGED), StepReport("b", StepStatus.PASSED)),
    ],
)
def test_unchanged_steps_never_count_as_the_first_failure(steps):
    result = RunResult("shop", "prod", steps)

    assert result.retryable is (steps[-1].status is StepStatus.FAILED)
    assert result.succeeded is (steps[-1].status is StepStatus.PASSED)


def every_step_error_class() -> set[type[StepError]]:
    found: set[type[StepError]] = set()
    pending = [StepError]
    while pending:
        cls = pending.pop()
        if cls.__module__.startswith("adops.") and cls not in found:
            found.add(cls)
            pending.extend(cls.__subclasses__())
    return found


def bare_instance(cls: type[StepError]) -> StepError:
    error = cls.__new__(cls)
    if isinstance(error, CheckFailedError):
        error.checks, error.rows_loaded = (), {}
    return error


@dataclass
class RaisingTask:
    error: Exception
    name: str = "orders"

    def __call__(self, sync: Sync):
        raise self.error


def test_only_an_unreachable_source_or_warehouse_failure_is_retryable():
    classes = every_step_error_class()
    retryable = {
        cls
        for cls in classes
        if run_step(RaisingTask(bare_instance(cls)), RecordingSync()).retryable
    }

    assert {ReverseSyncTargetUnreachableError, BreakingChangeError, CheckFailedError} <= classes
    assert retryable == {SourceUnreachableError, WarehouseUnreachableError}


def test_a_subclass_of_a_retryable_error_is_not_retryable_until_named():
    class SourceTimedOutError(SourceUnreachableError):
        pass

    report = run_step(RaisingTask(SourceTimedOutError("shop", "orders", "orders")), RecordingSync())

    assert report.status is StepStatus.FAILED
    assert report.retryable is False


def test_an_unreachable_source_fails_its_step_as_retryable():
    sync = RecordingSync(fail_preflight_of={"customers": SourceUnreachable("customers")})

    result = run(sync)

    assert [step.retryable for step in result.steps] == [True, False, False]
    assert result.retryable is True


def test_an_unreachable_warehouse_fails_its_step_as_retryable():
    sync = RecordingSync(fail_sync_of={"customers": WarehouseUnreachable()})

    result = run(sync)

    assert result.steps[0].status is StepStatus.FAILED
    assert result.steps[0].retryable is True
    assert result.retryable is True


@pytest.mark.parametrize(
    "engine",
    [
        FakeReverseSync(fail_read=TargetUnreachable()),
        FakeReverseSync(fail_apply=TargetUnreachable()),
    ],
    ids=["on read", "on apply"],
)
def test_an_unreachable_reverse_sync_target_is_not_retryable(engine):
    result = run_reverse(engine, "stage")

    assert result.steps[0].error == "Pipeline crm_push, Step push_stats: Target crm is unreachable"
    assert result.steps[0].retryable is False
    assert result.retryable is False


def test_a_failed_check_is_not_retryable():
    result = run(RecordingSync(load_facts={"customers": healthy_load(duplicate_keys=1)}))

    assert result.steps[0].status is StepStatus.CHECK_FAILED
    assert result.steps[0].retryable is False
    assert result.retryable is False


def test_a_breaking_change_halt_is_not_retryable():
    sync = RecordingSync(source_facts={"customers": facts_with_types({"id": "integer"})})

    result = run(sync, snapshot_store=baseline_store())

    assert result.steps[0].error == "Step customers: Breaking Change in customers: email dropped"
    assert result.steps[0].retryable is False
    assert result.retryable is False


def test_a_busy_dbt_lock_fails_the_transform_once_as_busy_and_not_retryable():
    transform = FakeTransform(fail_with=WarehouseLocked("stage", 1800))

    result = run(RecordingSync(), pipeline=SYNC_TRANSFORM_SYNC, transform=transform)

    assert len(transform.calls) == 1
    assert result.steps[1].status is StepStatus.FAILED
    assert result.steps[1].error == (
        f"Pipeline {result.pipeline}, Step {result.steps[1].name}: another Transform is building "
        "the dbt project on this Warehouse; try again when it finishes"
    )
    assert result.steps[1].retryable is False
    assert result.retryable is False


def test_busy_is_never_in_the_retryable_errors():
    assert TransformBusyError not in RETRYABLE_ERRORS
    assert not any(issubclass(TransformBusyError, cls) for cls in RETRYABLE_ERRORS)


def test_an_unexpected_transform_error_is_still_a_crash_not_busy():
    transform = FakeTransform(fail_with=RuntimeError("dbt blew up"))

    result = run(RecordingSync(), pipeline=SYNC_TRANSFORM_SYNC, transform=transform)

    step = result.steps[1]
    assert step.error == f"Pipeline {result.pipeline}, Step {step.name}: dbt run failed"


def test_a_transform_failure_is_not_retryable():
    transform = FakeTransform(transform_result(crashed=True))

    result = run(RecordingSync(), pipeline=SYNC_TRANSFORM_SYNC, transform=transform)

    assert result.steps[1].status is StepStatus.FAILED
    assert result.steps[1].retryable is False
    assert result.retryable is False


@pytest.mark.parametrize(
    "unreachable",
    [WarehouseUnreachable(), WarehouseUnreachable(f"password={WAREHOUSE_PASSWORD}")],
    ids=["bare", "with-driver-text"],
)
def test_a_transform_on_an_unreachable_warehouse_fails_its_step_as_retryable(unreachable):
    transform = FakeTransform(fail_with=unreachable)

    result = run(RecordingSync(), pipeline=SYNC_TRANSFORM_SYNC, transform=transform)

    assert statuses(result) == [
        ("customers", StepStatus.PASSED),
        ("transform", StepStatus.FAILED),
        ("products", StepStatus.SKIPPED),
    ]
    assert result.steps[1].error == str(WarehouseUnreachableError("shop", "transform"))
    assert result.steps[1].retryable is True
    assert result.retryable is True
    assert_no_secret_in(repr(result), str(result), *(step.error or "" for step in result.steps))


def test_an_unreachable_warehouse_from_the_transform_is_raised_without_its_cause():
    transform = FakeTransform(fail_with=WarehouseUnreachable(f"password={WAREHOUSE_PASSWORD}"))

    with pytest.raises(WarehouseUnreachableError) as raised:
        planned_transform(transform)(RecordingSync())

    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_a_transform_crash_on_a_reachable_warehouse_stays_not_retryable():
    transform = FakeTransform(fail_with=RuntimeError("dbt blew up"))

    result = run(RecordingSync(), pipeline=SYNC_TRANSFORM_SYNC, transform=transform)

    assert result.steps[1].error == "Pipeline shop, Step transform: dbt run failed"
    assert result.retryable is False


def test_a_passed_run_is_not_retryable():
    result = run(RecordingSync())

    assert result.succeeded
    assert result.retryable is False


def report(status: StepStatus, retryable: bool = False) -> StepReport:
    return StepReport("step", status, retryable=retryable)


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        ((report(StepStatus.PASSED), report(StepStatus.DEFERRED)), False),
        ((report(StepStatus.PASSED, retryable=True),), False),
        ((report(StepStatus.FAILED, retryable=True), report(StepStatus.SKIPPED)), True),
        ((report(StepStatus.DEFERRED), report(StepStatus.FAILED, retryable=True)), True),
        ((report(StepStatus.CHECK_FAILED), report(StepStatus.SKIPPED)), False),
        ((report(StepStatus.FAILED), report(StepStatus.FAILED, retryable=True)), False),
    ],
    ids=[
        "passed",
        "passed with a stray flag",
        "retryable first failure",
        "retryable after a deferred step",
        "failed check then skipped",
        "non-retryable before retryable",
    ],
)
def test_a_run_is_retryable_only_when_its_first_failure_is(steps, expected):
    assert RunResult(PIPELINE, "stage", steps).retryable is expected


STAGE_BLOCK = SETTINGS.split("  dev:\n")[1].split("  prod:\n")[0]
RECORD_SETTINGS = SETTINGS.replace("  prod:\n", "  stage:\n" + STAGE_BLOCK + "  prod:\n")
ORDER_ID_DROPPED = facts_with_types({"id": "integer"})
UPDATED_AT_RETYPED = facts_with_types({"id": "integer", "updated_at": "date"})


def record(record_id: str, table: str, *changes: str, pipeline: str = "shop"):
    return AcceptedChangeRecord(
        record_id, pipeline, table, tuple(parse_change(change) for change in changes)
    )


def run_with_records(sync, store, records, environment=STAGE):
    return run_pipeline(
        PIPELINE,
        RECORD_SETTINGS,
        environment,
        ENV,
        sync,
        store,
        FixedClock(),
        records=records,
    )


def test_a_record_covering_the_change_lets_the_step_sync_and_saves_its_id_with_the_snapshot():
    store = baseline_store()
    sync = RecordingSync(source_facts={"order_items": ORDER_ID_DROPPED})

    result = run_with_records(sync, store, [record("r1", "order_items", "order_id dropped")])

    assert result.succeeded
    assert store.saves.count(("shop", "shop", "order_items")) == 1
    assert store.saved_record_ids == {("shop", "shop", "order_items"): ("r1",)}
    assert store.applied == {"r1"}
    assert store.shapes[("shop", "shop", "order_items")] == TableShape({"id": "integer"})
    assert result.steps[1].notes == ("Applied accepted-change record r1 in stage",)
    assert result.steps[0].notes == (
        "Columns that look like personal data have no pii: setting: customers.email",
    )


DROPPED_NOTE = (
    "Dropped an unfinished load for order_items: its tables are not in this Warehouse; "
    "the rows will be read again"
)


def test_a_note_from_the_sync_reaches_the_step_report():
    sync = RecordingSync(notes=(DROPPED_NOTE,))

    result = run_with_records(sync, baseline_store(), [])

    assert result.succeeded
    assert result.steps[1].notes == (DROPPED_NOTE,)


def test_a_sync_note_is_reported_after_the_applied_records():
    sync = RecordingSync(source_facts={"order_items": ORDER_ID_DROPPED}, notes=(DROPPED_NOTE,))

    records = [record("r1", "order_items", "order_id dropped")]

    result = run_with_records(sync, baseline_store(), records)

    assert result.steps[1].notes == (
        "Applied accepted-change record r1 in stage",
        DROPPED_NOTE,
    )


def test_covered_dropped_columns_are_made_nullable_before_the_sync_and_retypes_are_not():
    store = baseline_store()
    sync = RecordingSync(
        source_facts={"order_items": ORDER_ID_DROPPED, "orders": UPDATED_AT_RETYPED}
    )
    records = [
        record("r1", "order_items", "order_id dropped"),
        record("r2", "orders", "updated_at retyped (timestamptz -> date)"),
    ]

    result = run_with_records(sync, store, records)

    assert result.succeeded
    assert sync.nullable == [("orders", "order_items", ("order_id",))]
    orders_calls = [call for call in sync.calls if call[1] == "orders"]
    assert orders_calls == [
        ("preflight", "orders"),
        ("make_columns_nullable", "orders"),
        ("sync", "orders"),
    ]


def test_each_table_saves_only_its_own_records_and_the_step_names_every_applied_record():
    store = baseline_store()
    sync = RecordingSync(
        source_facts={"order_items": ORDER_ID_DROPPED, "orders": UPDATED_AT_RETYPED}
    )
    records = [
        record("r1", "order_items", "order_id dropped"),
        record("r2", "orders", "updated_at retyped (timestamptz -> date)"),
        record("r3", "order_items", "id dropped"),
    ]

    result = run_with_records(sync, store, records)

    assert store.saved_record_ids == {
        ("shop", "shop", "orders"): ("r2",),
        ("shop", "shop", "order_items"): ("r1",),
    }
    assert result.steps[1].notes == (
        "Applied accepted-change record r2 in stage",
        "Applied accepted-change record r1 in stage",
    )
    assert all("r3" not in note for note in result.steps[1].notes)


def test_partial_coverage_halts_naming_only_the_uncovered_change_and_applies_nothing():
    store = baseline_store()
    sync = RecordingSync(
        source_facts={"order_items": ORDER_ID_DROPPED, "orders": UPDATED_AT_RETYPED}
    )

    result = run_with_records(sync, store, [record("r1", "order_items", "order_id dropped")])

    assert statuses(result)[1:] == [("orders", StepStatus.FAILED), ("products", StepStatus.SKIPPED)]
    assert result.steps[1].error == (
        "Step orders: Breaking Change in orders: updated_at retyped (timestamptz -> date)"
        " — add an accepted-change record for orders to the PR"
    )
    assert "order_id" not in (result.steps[1].error or "")
    assert ("sync", "orders") not in sync.calls
    assert sync.nullable == []
    assert store.saves == [("shop", "shop", "customers")]
    assert store.applied == set()


def test_an_uncovered_change_in_stage_asks_for_a_record_without_reading_applied_ids():
    store = baseline_store()
    sync = RecordingSync(source_facts={"orders": UPDATED_AT_RETYPED})

    result = run_with_records(sync, store, [record("r1", "order_items", "order_id dropped")])

    assert result.steps[1].error == (
        "Step orders: Breaking Change in orders: updated_at retyped (timestamptz -> date)"
        " — add an accepted-change record for orders to the PR"
    )
    assert store.applied_reads == 0


def test_an_already_applied_record_is_ignored_and_the_change_halts():
    store = baseline_store()
    store.applied = {"r1"}
    sync = RecordingSync(source_facts={"order_items": ORDER_ID_DROPPED})

    result = run_with_records(sync, store, [record("r1", "order_items", "order_id dropped")])

    assert statuses(result)[1] == ("orders", StepStatus.FAILED)
    assert "order_items: order_id dropped" in (result.steps[1].error or "")
    assert sync.nullable == []
    assert store.saved_record_ids == {}


def test_records_of_another_pipeline_leave_the_change_uncovered():
    store = baseline_store()
    sync = RecordingSync(source_facts={"order_items": ORDER_ID_DROPPED})
    other = record("r1", "order_items", "order_id dropped", pipeline="crm")

    result = run_with_records(sync, store, [other])

    assert statuses(result)[1] == ("orders", StepStatus.FAILED)
    assert store.applied_reads == 0


def test_dev_ignores_records_and_halts_without_the_record_hint():
    store = baseline_store()
    sync = RecordingSync(source_facts={"order_items": ORDER_ID_DROPPED})

    result = run_with_records(
        sync, store, [record("r1", "order_items", "order_id dropped")], environment="dev"
    )

    assert statuses(result)[1] == ("orders", StepStatus.FAILED)
    assert result.steps[1].error == "Step orders: Breaking Change in order_items: order_id dropped"
    assert store.applied_reads == 0
    assert sync.nullable == []


def test_a_failed_check_after_a_covered_change_stores_no_record_id():
    store = baseline_store()
    sync = RecordingSync(
        source_facts={"order_items": ORDER_ID_DROPPED},
        load_facts={"order_items": healthy_load(null_keys=1)},
    )

    result = run_with_records(sync, store, [record("r1", "order_items", "order_id dropped")])

    assert statuses(result)[1] == ("orders", StepStatus.CHECK_FAILED)
    assert store.saved_record_ids == {}
    assert store.applied == set()
    assert result.steps[1].notes == ()


def test_an_applied_ids_read_error_is_redacted_and_names_the_store():
    store = baseline_store()
    store.fail_applied_reads = RuntimeError(LEAKY_STORE_ERROR)
    sync = RecordingSync(source_facts={"order_items": ORDER_ID_DROPPED})

    result = run_with_records(sync, store, [record("r1", "order_items", "order_id dropped")])

    error = result.steps[1].error or ""
    assert error.startswith("Step orders: schema snapshot store: RuntimeError: ")
    assert_no_secret_in(error)


FOUR_STEP_PIPELINE = BRANCH_PIPELINE + "  - {name: report, type: transform, project: dbt}\n"
FOUR_STEP_NAMES = [*STEP_NAMES, "report"]


def four_step_fingerprints(files: ProjectFiles) -> dict[str, str]:
    return dict(current_fingerprints(load_pipeline(FOUR_STEP_PIPELINE).steps, files, BUILTIN_RULES))


def run_four_steps(
    store: FakeFingerprintStore,
    files: FakeProjectFiles,
    environment: str = STAGE,
    engine: FakeReverseSync | None = None,
    transform: FakeTransform | None = None,
    sync: RecordingSync | None = None,
    branch: BranchRun | None = None,
    deploy: DeployRun | None = None,
    resume_from: str | None = None,
) -> RunResult:
    return run_pipeline(
        FOUR_STEP_PIPELINE,
        PROD_SETTINGS,
        environment,
        BRANCH_ENV,
        sync or RecordingSync(),
        FakeSnapshotStore(),
        FixedClock(),
        None,
        transform or FakeTransform(),
        engine or FakeReverseSync(),
        StepFingerprinting(store, files),
        branch,
        deploy=deploy,
        resume_from=resume_from,
    )


def failing_push_stats() -> FakeReverseSync:
    return FakeReverseSync(null_keys=1)


@dataclass
class JournalingTransform(FakeTransform):
    journal: list[tuple[str, ...]] = field(default_factory=list)

    def run(self, step, warehouse) -> TransformResult:
        self.journal.append(("run", step.name))
        return super().run(step, warehouse)


def test_a_stage_run_failing_at_a_step_forgets_it_and_keeps_the_passed_steps_in_step_order():
    files = dbt_files()
    store = FakeFingerprintStore({"shop": dict.fromkeys(FOUR_STEP_NAMES, "old")})

    result = run_four_steps(store, files, engine=failing_push_stats())

    assert statuses(result) == [
        ("customers", StepStatus.PASSED),
        ("build", StepStatus.PASSED),
        ("push_stats", StepStatus.CHECK_FAILED),
        ("report", StepStatus.SKIPPED),
    ]
    current = four_step_fingerprints(files)
    assert list(store.load("shop").items()) == [
        ("customers", current["customers"]),
        ("build", current["build"]),
    ]


def test_each_step_forgets_itself_and_every_later_step_before_it_runs_then_saves():
    files = dbt_files()
    store = FakeFingerprintStore({"shop": {"push_stats": "old", "customers": "old", "build": "x"}})
    transform = JournalingTransform(journal=store.calls)

    result = run_with_fingerprints(store, files, transform=transform)

    assert result.succeeded
    assert store.calls == [
        ("forget", "customers", "build", "push_stats"),
        ("save", "customers"),
        ("forget", "build", "push_stats"),
        ("run", "build"),
        ("save", "build"),
        ("forget", "push_stats"),
        ("save", "push_stats"),
    ]
    assert list(store.load("shop").items()) == list(fingerprints_of(files).items())


def test_a_failing_first_step_forgets_only_once_it_is_reached():
    files = dbt_files()
    store = FakeFingerprintStore({"shop": dict.fromkeys(STEP_NAMES, "old")})
    sync = RecordingSync(fail_preflight_of={"customers": RuntimeError("boom")})

    result = run_four_steps(store, files, sync=sync)

    assert statuses(result)[0] == ("customers", StepStatus.FAILED)
    assert store.calls == [("forget", *FOUR_STEP_NAMES)]
    assert store.load("shop") == {}


def test_a_from_step_deploy_forgets_nothing_before_its_start_step():
    files = dbt_files()
    store = FakeFingerprintStore({"shop": dict.fromkeys(FOUR_STEP_NAMES, "old")})
    store.fingerprints["shop"]["customers"] = "customers-saved"
    deploy = DeployRun(1, FakeDeployStateStore())

    result = run_four_steps(store, files, engine=failing_push_stats(), deploy=deploy)

    assert statuses(result)[:3] == [
        ("customers", StepStatus.UNCHANGED),
        ("build", StepStatus.PASSED),
        ("push_stats", StepStatus.CHECK_FAILED),
    ]
    assert store.calls[0] == ("forget", "build", "push_stats", "report")
    assert list(store.load("shop").items()) == [
        ("customers", "customers-saved"),
        ("build", four_step_fingerprints(files)["build"]),
    ]
    assert deploy.store.seen_saves == []


def test_a_branch_run_forgets_nothing():
    files = dbt_files()
    store = store_matching(files, build="old")
    before = store.load("shop")

    result = run_branch(store, files)

    assert result.succeeded
    assert store.calls == []
    assert list(store.load("shop").items()) == list(before.items())


def test_a_branch_run_after_a_failed_stage_run_forgets_nothing_and_rebuilds_from_the_failed_step():
    files = dbt_files()
    store = FakeFingerprintStore({"shop": dict.fromkeys(FOUR_STEP_NAMES, "old")})
    run_four_steps(store, files, engine=failing_push_stats())
    stage_calls = list(store.calls)

    fingerprinting = StepFingerprinting(store, files)
    branch = plan_branch_run(FOUR_STEP_PIPELINE, BRANCH, fingerprinting, BUILTIN_RULES, {})
    result = run_four_steps(store, files, BRANCH, branch=branch)

    assert branch.first_changed == 2
    assert statuses(result) == [
        ("customers", StepStatus.DEFERRED),
        ("build", StepStatus.DEFERRED),
        ("push_stats", StepStatus.PASSED),
        ("report", StepStatus.PASSED),
    ]
    assert store.calls == stage_calls


@pytest.mark.parametrize("failing", ["fail_forget", "fail_save"], ids=["before", "after"])
def test_a_fingerprint_store_that_cannot_reach_the_warehouse_fails_the_step_as_retryable(failing):
    unreachable = WarehouseUnreachable(f"password={WAREHOUSE_PASSWORD}")
    store = FakeFingerprintStore(**{failing: unreachable})

    result = run_four_steps(store, dbt_files())

    assert statuses(result)[:2] == [("customers", StepStatus.FAILED), ("build", StepStatus.SKIPPED)]
    assert result.steps[0].error == str(WarehouseUnreachableError("shop", "customers"))
    assert result.steps[0].retryable is True
    assert result.retryable is True
    assert_no_secret_in(repr(result), str(result))


def test_any_other_fingerprint_store_error_stays_a_sync_failure_naming_only_its_type():
    store = FakeFingerprintStore(fail_forget=RuntimeError("secret-text"))

    result = run_four_steps(store, dbt_files())

    error = result.steps[0].error or ""
    assert error == "Step customers: step fingerprint store: RuntimeError"
    assert "secret-text" not in repr(result)
    assert result.retryable is False


def test_a_fingerprint_store_failure_to_forget_fails_the_step_before_it_runs():
    store = FakeFingerprintStore(fail_forget=RuntimeError(f"connect {WAREHOUSE_PASSWORD}"))
    sync = RecordingSync()

    result = run_four_steps(store, dbt_files(), sync=sync)

    assert statuses(result)[:2] == [("customers", StepStatus.FAILED), ("build", StepStatus.SKIPPED)]
    assert result.steps[0].error == "Step customers: step fingerprint store: RuntimeError"
    assert sync.calls == []
    assert_no_secret_in(repr(result))


def run_recording(
    history: FakeLoadHistory,
    environment: str = STAGE,
    pipeline: str = BRANCH_PIPELINE,
    sync: RecordingSync | None = None,
    transform: FakeTransform | None = None,
    fingerprinting: StepFingerprinting | None = None,
    deploy: DeployRun | None = None,
    clock: Clock | None = None,
    telemetry: FakeTelemetry | None = None,
) -> RunResult:
    return run_pipeline(
        pipeline,
        PROD_SETTINGS,
        environment,
        BRANCH_ENV,
        sync or RecordingSync(),
        FakeSnapshotStore(),
        clock or TickingClock(),
        None,
        transform or FakeTransform(),
        FakeReverseSync(),
        fingerprinting,
        deploy=deploy,
        load_history=history,
        telemetry=telemetry,
    )


def shapes(history: FakeLoadHistory) -> list[tuple[str, str, str | None, str, int | None]]:
    return [(r.step, r.step_kind, r.table, r.outcome, r.rows_loaded) for r in history.records]


def test_the_load_history_fake_satisfies_its_port():
    assert isinstance(FakeLoadHistory(), LoadHistory)


def test_load_records_of_a_multi_table_sync_step_have_one_row_per_table_with_its_rows():
    history = FakeLoadHistory()
    sync = RecordingSync(load_facts={"orders": healthy_load(5), "order_items": healthy_load(7)})

    result = run_recording(history, pipeline=PIPELINE, sync=sync)

    assert result.succeeded
    assert shapes(history) == [
        ("customers", "sync", "customers", LOADED, 3),
        ("orders", "sync", "orders", LOADED, 5),
        ("orders", "sync", "order_items", LOADED, 7),
        ("products", "sync", "products", LOADED, 3),
    ]
    assert {(r.pipeline, r.environment) for r in history.records} == {("shop", STAGE)}


def test_load_records_of_transform_and_reverse_sync_steps_hold_no_table_or_rows():
    history = FakeLoadHistory()

    run_recording(history)

    assert shapes(history)[1:] == [
        ("build", "transform", None, "passed", None),
        ("push_stats", "reverse_sync", None, "passed", None),
    ]


def test_load_records_count_a_passed_sync_table_with_zero_rows_as_loaded():
    history = FakeLoadHistory()

    run_recording(history, sync=RecordingSync(load_facts={"customers": healthy_load(0)}))

    assert shapes(history)[0] == ("customers", "sync", "customers", LOADED, 0)


def test_load_records_skip_unchanged_steps_of_a_deploy():
    history = FakeLoadHistory()

    result = run_recording(history, deploy=DeployRun(1, FakeDeployStateStore()))

    assert statuses(result)[0] == ("customers", StepStatus.UNCHANGED)
    assert [r.step for r in history.records] == ["build", "push_stats"]


def test_a_deploy_that_reruns_nothing_writes_no_load_record():
    history = FakeLoadHistory()

    run_recording(history, deploy=DeployRun(None, FakeDeployStateStore()))

    assert history.records == []


def test_load_records_skip_deferred_steps():
    pipeline = load_pipeline(BRANCH_PIPELINE)
    times = {"push_stats": (tick(0), tick(1))}
    result = RunResult(
        "shop",
        STAGE,
        (
            StepReport("customers", StepStatus.DEFERRED),
            StepReport("build", StepStatus.DEFERRED),
            StepReport("push_stats", StepStatus.PASSED),
        ),
    )

    [record] = load_records("run-1", result, pipeline, times)

    assert record == LoadRecord(
        "run-1", "shop", STAGE, "push_stats", "reverse_sync", None, "passed", tick(0), tick(1), None
    )


def test_load_records_of_halted_steps_carry_their_outcome_and_no_times():
    history = FakeLoadHistory()
    failing = FakeTransform(transform_result(dbt_test("unique_id", status="fail")))

    run_recording(history, transform=failing)

    build, push = history.records[1:]
    assert (build.outcome, build.started_at is not None) == ("check_failed", True)
    assert (push.outcome, push.started_at, push.finished_at) == ("skipped", None, None)


def test_a_failed_sync_step_is_recorded_as_failed_with_no_rows():
    history = FakeLoadHistory()
    sync = RecordingSync(fail_sync_of={"customers": RuntimeError("boom")})

    run_recording(history, sync=sync)

    assert shapes(history)[0] == ("customers", "sync", "customers", "failed", None)


def test_a_load_record_takes_the_outcome_a_fingerprint_save_failure_leaves():
    history = FakeLoadHistory()
    store = FakeFingerprintStore(fail_save=RuntimeError(f"connect {WAREHOUSE_PASSWORD}"))

    run_recording(history, fingerprinting=StepFingerprinting(store, dbt_files()))

    assert shapes(history)[0] == ("customers", "sync", "customers", "failed", None)


def test_a_load_record_takes_the_outcome_a_deploy_state_save_failure_leaves():
    history = FakeLoadHistory()
    store = FakeDeployStateStore(fail_save=RuntimeError("down"))

    run_recording(history, deploy=DeployRun(0, store))

    assert [r.outcome for r in history.records] == [LOADED, "passed", "failed"]


def test_load_records_of_one_run_share_a_fresh_uuid4_run_id():
    first, second = FakeLoadHistory(), FakeLoadHistory()

    run_recording(first)
    run_recording(second)

    [first_id] = {r.run_id for r in first.records}
    [second_id] = {r.run_id for r in second.records}
    assert first_id != second_id
    assert uuid.UUID(first_id).version == 4


def test_load_records_are_timed_by_the_injected_clock():
    history = FakeLoadHistory()

    run_recording(history, clock=TickingClock())

    # The Sync Step reads the clock once itself, for its declared Checks.
    assert [(r.step, r.started_at, r.finished_at) for r in history.records] == [
        ("customers", tick(0), tick(2)),
        ("build", tick(3), tick(4)),
        ("push_stats", tick(5), tick(6)),
    ]
    assert all(r.started_at < r.finished_at for r in history.records)


def test_prod_runs_record_loads_too():
    history = FakeLoadHistory()

    run_recording(history, environment="prod")

    assert {r.environment for r in history.records} == {"prod"}


def test_dev_runs_record_no_load_and_read_no_extra_time():
    history, clock = FakeLoadHistory(), FixedClock()

    run_recording(history, environment="dev", clock=clock)

    assert history.records == []
    assert clock.reads == 1


def test_branch_runs_record_no_load():
    history = FakeLoadHistory()
    fingerprinting = StepFingerprinting(FakeFingerprintStore(), dbt_files())

    result = run_pipeline(
        BRANCH_PIPELINE,
        BRANCH_SETTINGS,
        BRANCH,
        BRANCH_ENV,
        RecordingSync(),
        FakeSnapshotStore(),
        TickingClock(),
        None,
        FakeTransform(),
        FakeReverseSync(),
        fingerprinting,
        plan_branch_run(BRANCH_PIPELINE, BRANCH, fingerprinting, BUILTIN_RULES, {}),
        load_history=history,
    )

    assert result.succeeded
    assert history.records == []


def test_a_failing_load_history_leaves_the_steps_and_adds_one_type_only_problem():
    history = FakeLoadHistory(fail_with=WarehouseUnreachable(f"dsn {WAREHOUSE_PASSWORD}"))
    working = run_recording(FakeLoadHistory())

    result = run_recording(history)

    assert result.steps == working.steps and result.succeeded
    assert result.problems == ("load records could not be saved (WarehouseUnreachable)",)
    assert_no_secret_in(repr(result))


def test_the_telemetry_fake_satisfies_its_port():
    assert isinstance(FakeTelemetry(), RunTelemetry)


def test_a_stage_run_exports_the_stored_records_once_after_storing_them():
    order: list[str] = []

    class OrderedHistory(FakeLoadHistory):
        def record(self, records: Sequence[LoadRecord]) -> None:
            order.append("record")
            super().record(records)

    class OrderedTelemetry(FakeTelemetry):
        def export(self, records: Sequence[LoadRecord]) -> None:
            order.append("export")
            super().export(records)

    history, telemetry = OrderedHistory(), OrderedTelemetry()
    sync = RecordingSync(load_facts={"orders": healthy_load(5), "order_items": healthy_load(7)})

    run_recording(history, pipeline=PIPELINE, sync=sync, telemetry=telemetry)

    assert order == ["record", "export"]
    assert telemetry.exports == [tuple(history.records)]
    assert [r.table for r in telemetry.exports[0] if r.step == "orders"] == [
        "orders",
        "order_items",
    ]


def test_a_prod_run_exports_its_stored_records_as_telemetry():
    history, telemetry = FakeLoadHistory(), FakeTelemetry()

    run_recording(history, environment="prod", telemetry=telemetry)

    assert telemetry.exports == [tuple(history.records)]
    assert {r.environment for r in telemetry.exports[0]} == {"prod"}


def test_a_dev_run_exports_no_telemetry():
    telemetry = FakeTelemetry()

    result = run_recording(FakeLoadHistory(), environment="dev", telemetry=telemetry)

    assert telemetry.exports == []
    assert result.run_id is None


def test_a_branch_run_exports_no_telemetry_and_has_no_run_id():
    telemetry = FakeTelemetry()
    fingerprinting = StepFingerprinting(FakeFingerprintStore(), dbt_files())

    result = run_pipeline(
        BRANCH_PIPELINE,
        BRANCH_SETTINGS,
        BRANCH,
        BRANCH_ENV,
        RecordingSync(),
        FakeSnapshotStore(),
        TickingClock(),
        None,
        FakeTransform(),
        FakeReverseSync(),
        fingerprinting,
        plan_branch_run(BRANCH_PIPELINE, BRANCH, fingerprinting, BUILTIN_RULES, {}),
        load_history=FakeLoadHistory(),
        telemetry=telemetry,
    )

    assert result.succeeded
    assert telemetry.exports == []
    assert result.run_id is None


def test_a_failing_load_history_still_exports_telemetry():
    history = FakeLoadHistory(fail_with=WarehouseUnreachable("down"))
    stored, telemetry = FakeLoadHistory(), FakeTelemetry()
    run_recording(stored)

    result = run_recording(history, telemetry=telemetry)

    [exported] = telemetry.exports
    assert [replace(r, run_id="") for r in exported] == [
        replace(r, run_id="") for r in stored.records
    ]
    assert {r.run_id for r in exported} == {result.run_id}
    assert result.problems == ("load records could not be saved (WarehouseUnreachable)",)


def test_a_failing_telemetry_export_leaves_the_run_result_unchanged():
    baseline = run_recording(FakeLoadHistory())
    history = FakeLoadHistory()
    telemetry = FakeTelemetry(fail_with=ConnectionError(f"otlp {WAREHOUSE_PASSWORD}"))

    result = run_recording(history, telemetry=telemetry)

    assert len(telemetry.exports) == 1
    assert replace(result, run_id=None) == replace(baseline, run_id=None)
    assert result.problems == baseline.problems
    assert history.records == list(telemetry.exports[0])
    assert_no_secret_in(repr(result))


def test_the_run_id_on_the_result_is_the_one_on_every_load_record():
    history = FakeLoadHistory()

    result = run_recording(history, pipeline=PIPELINE)

    assert len({r.step for r in history.records}) >= 2
    assert {r.run_id for r in history.records} == {result.run_id}


def test_a_run_without_telemetry_still_stores_its_run_id():
    history = FakeLoadHistory()

    result = run_recording(history, environment="prod")

    assert result.run_id is not None
    assert {r.run_id for r in history.records} == {result.run_id}


def test_a_deploy_that_reruns_nothing_exports_nothing_and_has_no_run_id():
    telemetry = FakeTelemetry()

    result = run_recording(
        FakeLoadHistory(), deploy=DeployRun(None, FakeDeployStateStore()), telemetry=telemetry
    )

    assert telemetry.exports == []
    assert result.run_id is None


def run_resumed(
    resume_from: str | None,
    environment: str = STAGE,
    sync: RecordingSync | None = None,
    orchestrator: CountingOrchestrator | None = None,
    engine: FakeReverseSync | None = None,
    history: FakeLoadHistory | None = None,
    records: tuple[AcceptedChangeRecord, ...] = (),
) -> RunResult:
    return run_pipeline(
        BRANCH_PIPELINE,
        PROD_SETTINGS,
        environment,
        BRANCH_ENV,
        sync or RecordingSync(),
        FakeSnapshotStore(),
        TickingClock(),
        orchestrator,
        FakeTransform(),
        engine or FakeReverseSync(),
        records=records,
        load_history=history,
        resume_from=resume_from,
    )


def test_a_resumed_run_marks_earlier_steps_passed_earlier_and_runs_from_the_resume_step():
    sync, orchestrator, history = RecordingSync(), CountingOrchestrator(), FakeLoadHistory()

    result = run_resumed("build", sync=sync, orchestrator=orchestrator, history=history)

    [plan] = orchestrator.plans
    assert [task.name for task in plan.steps] == ["build", "push_stats"]
    assert sync.calls == []
    assert statuses(result) == [
        ("customers", StepStatus.PASSED_EARLIER),
        ("build", StepStatus.PASSED),
        ("push_stats", StepStatus.PASSED),
    ]
    assert result.succeeded and not result.retryable
    assert [r.step for r in history.records] == ["build", "push_stats"]


def test_passed_earlier_counts_as_success_and_never_as_the_first_failure():
    assert StepStatus.PASSED_EARLIER in SUCCEEDED
    assert StepStatus.PASSED_EARLIER is not StepStatus.UNCHANGED
    assert str(StepStatus.PASSED_EARLIER) == "passed_earlier"


@pytest.mark.parametrize("resume_from", ["customers", "no_such_step", None])
def test_a_run_resumed_at_step_one_or_an_unknown_step_runs_every_step(resume_from):
    sync, orchestrator = RecordingSync(), CountingOrchestrator()

    result = run_resumed(resume_from, sync=sync, orchestrator=orchestrator)

    [plan] = orchestrator.plans
    assert [task.name for task in plan.steps] == STEP_NAMES
    assert ("sync", "customers") in sync.calls
    assert [status for _, status in statuses(result)] == [StepStatus.PASSED] * 3


def test_a_resumed_run_needs_no_deploy_state_and_still_applies_its_pipelines_records():
    baseline = TableShape({"id": "integer", "email": "text"})
    store = FakeSnapshotStore({("shop", "shop", "customers"): baseline})
    sync = RecordingSync(source_facts={"customers": facts_with_types({"id": "integer"})})
    covering = record("r1", "customers", "email dropped")

    result = run_pipeline(
        BRANCH_PIPELINE,
        PROD_SETTINGS,
        STAGE,
        BRANCH_ENV,
        sync,
        store,
        FixedClock(),
        None,
        FakeTransform(),
        FakeReverseSync(),
        records=(covering,),
        resume_from="customers",
    )

    assert result.succeeded
    assert store.applied == {"r1"}


@pytest.mark.parametrize("kind", ["deploy", "branch"])
def test_a_deploy_or_branch_run_cannot_also_resume(kind):
    options = (
        {"deploy": DeployRun(1, FakeDeployStateStore())}
        if kind == "deploy"
        else {"branch": BranchRun(BRANCH, {}, 0)}
    )

    with pytest.raises(ValueError, match="can resume"):
        run_pipeline(
            BRANCH_PIPELINE,
            PROD_SETTINGS,
            BRANCH if kind == "branch" else STAGE,
            BRANCH_ENV,
            RecordingSync(),
            FakeSnapshotStore(),
            FixedClock(),
            resume_from="build",
            **options,
        )


def test_each_resumed_attempt_gets_its_own_run_id():
    first, second = FakeLoadHistory(), FakeLoadHistory()

    run_resumed("build", history=first)
    run_resumed("build", history=second)

    [first_id] = {r.run_id for r in first.records}
    [second_id] = {r.run_id for r in second.records}
    assert first_id != second_id


def test_a_resumed_run_that_fails_keeps_only_the_steps_that_passed_before_it_saved():
    files = dbt_files()
    current = four_step_fingerprints(files)
    saved = {name: current[name] for name in FOUR_STEP_NAMES[:2]}
    store = FakeFingerprintStore({"shop": {**saved, "push_stats": "old", "report": "old"}})

    result = run_four_steps(store, files, engine=failing_push_stats(), resume_from="push_stats")

    assert statuses(result) == [
        ("customers", StepStatus.PASSED_EARLIER),
        ("build", StepStatus.PASSED_EARLIER),
        ("push_stats", StepStatus.CHECK_FAILED),
        ("report", StepStatus.SKIPPED),
    ]
    assert list(store.load("shop").items()) == [
        ("customers", current["customers"]),
        ("build", current["build"]),
    ]
    assert store.saves == []
    assert store.calls == [("forget", "push_stats", "report")]


def test_a_breaking_change_in_the_resumed_step_halts_the_run_as_an_unresumed_run_does():
    def broken_run(resume_from: str | None) -> RunResult:
        sync = RecordingSync(source_facts={"order_items": ORDER_ID_DROPPED})
        return run_pipeline(
            PIPELINE,
            SETTINGS,
            "dev",
            ENV,
            sync,
            baseline_store(),
            FixedClock(),
            resume_from=resume_from,
        )

    resumed, unresumed = broken_run("orders"), broken_run(None)

    assert statuses(resumed) == [
        ("customers", StepStatus.PASSED_EARLIER),
        ("orders", StepStatus.FAILED),
        ("products", StepStatus.SKIPPED),
    ]
    assert resumed.steps[1:] == unresumed.steps[1:]
    assert not resumed.retryable


@pytest.mark.parametrize(("environment", "writes"), [("dev", False), (STAGE, True)])
def test_a_resumed_reverse_sync_writes_only_where_the_environment_allows(environment, writes):
    engine = FakeReverseSync()

    result = run_resumed("push_stats", environment, engine=engine)

    assert statuses(result)[-1] == ("push_stats", StepStatus.PASSED)
    assert bool(engine.applied) is writes
    assert result.steps[-1].preview is not None
    assert result.steps[-1].preview.written is writes


def resumable(*statuses: StepStatus) -> RunResult:
    names = ("customers", "build", "push_stats", "report")
    return RunResult("shop", STAGE, tuple(map(StepReport, names, statuses)))


P, F, S, E = StepStatus.PASSED, StepStatus.FAILED, StepStatus.SKIPPED, StepStatus.PASSED_EARLIER


@pytest.mark.parametrize(
    ("result", "previous", "expected"),
    [
        (resumable(F, S, S, S), None, "customers"),
        (resumable(P, P, F, S), None, "push_stats"),
        (resumable(E, E, F, S), "push_stats", "push_stats"),
        (resumable(E, E, P, F), "push_stats", "report"),
        (resumable(F, S, S, S), "push_stats", "push_stats"),
        (resumable(F, S, S, S), "no_such_step", "customers"),
        (resumable(P, P, P, P), None, None),
        (resumable(E, E, P, P), "push_stats", None),
    ],
    ids=[
        "first step failed",
        "later step failed",
        "resumed step failed again",
        "resumed run failed further on",
        "lock-time failure keeps the earlier point",
        "unknown previous step",
        "nothing failed",
        "resumed run passed",
    ],
)
def test_resume_from_picks_the_failed_step_and_never_moves_back(result, previous, expected):
    assert result.resume_from(previous) == expected


SEGMENT_PIPELINE = """
name: shop
steps:
  - name: customers
    source: shop
    tables:
      - {name: customers, mode: full_refresh, primary_key: id}
  - name: orders
    source: shop
    tables:
      - {name: orders, mode: full_refresh, primary_key: id}
  - {name: build, type: transform, project: dbt}
  - type: reverse_sync
    name: push_stats
    model: customer_stats
    target: crm
    target_table: customer_stats
    key: customer_id
    mapping:
      order_count: orders
  - name: products
    source: shop
    tables:
      - {name: products, mode: full_refresh, primary_key: sku}
"""
LOADS_NAMES = ["customers", "orders"]
BUILDS_NAMES = ["build", "push_stats", "products"]
SYNCS_ONLY = SEGMENT_PIPELINE.split("  - {name: build")[0]
TRANSFORM_FIRST = """
name: shop
steps:
  - {name: build, type: transform, project: dbt}
  - name: products
    source: shop
    tables:
      - {name: products, mode: full_refresh, primary_key: sku}
"""
TRANSFORM_LAST = SYNCS_ONLY + "  - {name: build, type: transform, project: dbt}\n"


@dataclass
class SegmentRun:
    sync: RecordingSync = field(default_factory=RecordingSync)
    orchestrator: CountingOrchestrator = field(default_factory=CountingOrchestrator)
    transform: FakeTransform = field(default_factory=FakeTransform)

    def __call__(
        self,
        segment: Segment,
        pipeline: str = SEGMENT_PIPELINE,
        environment: str = STAGE,
        **options,
    ) -> RunResult:
        return run_pipeline(
            pipeline,
            PROD_SETTINGS,
            environment,
            BRANCH_ENV,
            self.sync,
            FakeSnapshotStore(),
            FixedClock(),
            self.orchestrator,
            self.transform,
            FakeReverseSync(),
            segment=segment,
            **options,
        )

    @property
    def planned(self) -> list[list[str]]:
        return [[task.name for task in plan.steps] for plan in self.orchestrator.plans]


def segment_fingerprints(files: ProjectFiles) -> dict[str, str]:
    return dict(current_fingerprints(load_pipeline(SEGMENT_PIPELINE).steps, files, BUILTIN_RULES))


def test_a_loads_segment_runs_and_reports_only_the_syncs_before_the_first_transform():
    run = SegmentRun()

    result = run(Segment.LOADS)

    assert run.planned == [LOADS_NAMES]
    assert run.sync.calls == [("preflight", "customers"), ("sync", "customers")] + [
        ("preflight", "orders"),
        ("sync", "orders"),
    ]
    assert run.transform.calls == []
    assert statuses(result) == [(name, StepStatus.PASSED) for name in LOADS_NAMES]
    assert result.succeeded


def test_a_builds_segment_reports_earlier_syncs_passed_earlier_and_runs_every_later_step():
    run = SegmentRun()

    result = run(Segment.BUILDS)

    assert run.planned == [BUILDS_NAMES]
    assert run.sync.calls == [("preflight", "products"), ("sync", "products")]
    assert [name for name, _ in run.transform.calls] == ["build"]
    assert statuses(result) == [(name, StepStatus.PASSED_EARLIER) for name in LOADS_NAMES] + [
        (name, StepStatus.PASSED) for name in BUILDS_NAMES
    ]
    assert result.succeeded


def test_the_whole_segment_is_the_default_and_runs_every_step():
    default, whole = SegmentRun(), SegmentRun()

    result = whole(Segment.WHOLE)
    default_result = run_pipeline(
        SEGMENT_PIPELINE,
        PROD_SETTINGS,
        STAGE,
        BRANCH_ENV,
        default.sync,
        FakeSnapshotStore(),
        FixedClock(),
        default.orchestrator,
        default.transform,
        FakeReverseSync(),
    )

    assert whole.planned == default.planned == [LOADS_NAMES + BUILDS_NAMES]
    assert statuses(result) == statuses(default_result)
    assert [status for _, status in statuses(result)] == [StepStatus.PASSED] * 5


@pytest.mark.parametrize(
    ("pipeline", "segment", "planned", "expected"),
    [
        (SYNCS_ONLY, Segment.LOADS, [LOADS_NAMES], [("customers", P), ("orders", P)]),
        (SYNCS_ONLY, Segment.BUILDS, [], [("customers", E), ("orders", E)]),
        (TRANSFORM_FIRST, Segment.LOADS, [], []),
        (TRANSFORM_FIRST, Segment.BUILDS, [["build", "products"]], [("build", P), ("products", P)]),
        (TRANSFORM_LAST, Segment.LOADS, [LOADS_NAMES], [("customers", P), ("orders", P)]),
        (
            TRANSFORM_LAST,
            Segment.BUILDS,
            [["build"]],
            [("customers", E), ("orders", E), ("build", P)],
        ),
    ],
    ids=[
        "no transform: loads is whole",
        "no transform: builds is empty",
        "transform first: loads is empty",
        "transform first: builds is whole",
        "transform last: loads",
        "transform last: builds",
    ],
)
def test_segments_split_exactly_at_the_first_transform(pipeline, segment, planned, expected):
    run = SegmentRun()

    result = run(segment, pipeline)

    assert run.planned == planned
    assert statuses(result) == expected
    assert result.succeeded


@pytest.mark.parametrize(
    ("start", "expected"),
    [
        (0, [("customers", E), ("orders", E)]),
        (1, [("customers", StepStatus.UNCHANGED), ("orders", E)]),
    ],
)
def test_a_builds_deploy_starting_before_the_transform_starts_at_the_transform(start, expected):
    run = SegmentRun()

    result = run(Segment.BUILDS, deploy=DeployRun(start, FakeDeployStateStore()))

    assert run.planned == [BUILDS_NAMES]
    assert statuses(result) == expected + [(name, P) for name in BUILDS_NAMES]


def test_a_builds_deploy_starting_after_the_transform_starts_at_the_deploys_step():
    run = SegmentRun()

    result = run(Segment.BUILDS, deploy=DeployRun(3, FakeDeployStateStore()))

    assert run.planned == [["push_stats", "products"]]
    assert run.transform.calls == []
    assert statuses(result) == [
        (name, StepStatus.UNCHANGED) for name in [*LOADS_NAMES, "build"]
    ] + [("push_stats", P), ("products", P)]


@pytest.mark.parametrize(
    ("segment", "names"),
    [(Segment.LOADS, LOADS_NAMES), (Segment.BUILDS, LOADS_NAMES + BUILDS_NAMES)],
)
def test_an_unchanged_deploy_runs_no_segment(segment, names):
    run, store = SegmentRun(), FakeDeployStateStore()

    result = run(segment, deploy=DeployRun(None, store), records=(shop_record("r1"),))

    assert run.planned == [] and run.sync.calls == []
    assert statuses(result) == [(name, StepStatus.UNCHANGED) for name in names]
    assert result.succeeded
    assert store.seen_saves == []


def test_a_loads_deploy_starting_after_the_transform_runs_nothing():
    run, store = SegmentRun(), FakeDeployStateStore()

    result = run(Segment.LOADS, deploy=DeployRun(3, store), records=(shop_record("r1"),))

    assert run.planned == []
    assert statuses(result) == [(name, StepStatus.UNCHANGED) for name in LOADS_NAMES]
    assert result.succeeded
    assert store.seen_saves == []


@pytest.mark.parametrize(
    ("first_changed", "expected"),
    [
        (0, [("customers", E), ("orders", E)]),
        (1, [("customers", StepStatus.DEFERRED), ("orders", E)]),
    ],
)
def test_a_builds_branch_run_changed_before_the_transform_starts_at_it(first_changed, expected):
    run = SegmentRun()

    result = run(Segment.BUILDS, environment=BRANCH, branch=BranchRun(BRANCH, {}, first_changed))

    assert run.planned == [BUILDS_NAMES]
    assert statuses(result) == expected + [(name, P) for name in BUILDS_NAMES]


def test_a_loads_branch_run_defers_unchanged_syncs_and_runs_the_changed_ones():
    run = SegmentRun()

    result = run(Segment.LOADS, environment=BRANCH, branch=BranchRun(BRANCH, {}, 1))

    assert run.planned == [["orders"]]
    assert statuses(result) == [("customers", StepStatus.DEFERRED), ("orders", P)]


def test_a_segment_does_not_let_a_deploy_run_resume():
    with pytest.raises(ValueError, match="can resume"):
        SegmentRun()(
            Segment.BUILDS, deploy=DeployRun(0, FakeDeployStateStore()), resume_from="build"
        )


def test_a_loads_segment_forgets_the_fingerprints_of_every_later_step():
    files = dbt_files()
    store = FakeFingerprintStore({"shop": segment_fingerprints(files)})

    SegmentRun()(
        Segment.LOADS,
        deploy=DeployRun(0, FakeDeployStateStore()),
        fingerprinting=StepFingerprinting(store, files),
    )

    assert store.calls[0] == ("forget", *LOADS_NAMES, *BUILDS_NAMES)
    assert set(store.load("shop")) == set(LOADS_NAMES)


def test_a_builds_segment_saves_the_fingerprints_of_the_steps_it_ran():
    files = dbt_files()
    store = FakeFingerprintStore({"shop": segment_fingerprints(files)})

    SegmentRun()(Segment.BUILDS, fingerprinting=StepFingerprinting(store, files))

    assert store.saves == [("shop", name) for name in BUILDS_NAMES]
    assert store.load("shop") == segment_fingerprints(files)


def test_records_are_marked_seen_only_after_a_passing_builds_or_whole_deploy():
    seen: dict[Segment, list[tuple[str, tuple[str, ...]]]] = {}
    for segment in Segment:
        store = FakeDeployStateStore()
        SegmentRun()(segment, deploy=DeployRun(0, store), records=(shop_record("r1"),))
        seen[segment] = store.seen_saves

    assert seen == {
        Segment.WHOLE: [("shop", ("r1",))],
        Segment.LOADS: [],
        Segment.BUILDS: [("shop", ("r1",))],
    }


def test_a_failed_builds_deploy_marks_no_record_seen():
    store = FakeDeployStateStore()
    run = SegmentRun(
        transform=FakeTransform(transform_result(dbt_test("unique_id", status="fail")))
    )

    result = run(Segment.BUILDS, deploy=DeployRun(0, store), records=(shop_record("r1"),))

    assert not result.succeeded
    assert store.seen_saves == []


def test_an_empty_builds_deploy_still_marks_its_records_seen():
    store = FakeDeployStateStore()

    result = SegmentRun()(
        Segment.BUILDS, SYNCS_ONLY, deploy=DeployRun(0, store), records=(shop_record("r1"),)
    )

    assert result.succeeded
    assert store.seen_saves == [("shop", ("r1",))]


@pytest.mark.parametrize(
    ("segment", "steps"),
    [(Segment.LOADS, ["customers", "orders"]), (Segment.BUILDS, BUILDS_NAMES)],
)
def test_a_segment_writes_load_records_only_for_the_steps_it_ran(segment, steps):
    history = FakeLoadHistory()

    SegmentRun()(segment, load_history=history)

    assert [record.step for record in history.records] == steps


def run_judged(
    baseline: FakeLoadBaselineReader,
    environment: str = STAGE,
    pipeline: str = PIPELINE,
    sync: RecordingSync | None = None,
    history: FakeLoadHistory | None = None,
    backfill_table: str | None = None,
    resume_from: str | None = None,
    branch: BranchRun | None = None,
) -> RunResult:
    return run_pipeline(
        pipeline,
        PROD_SETTINGS,
        environment,
        BRANCH_ENV,
        sync or RecordingSync(),
        FakeSnapshotStore(),
        TickingClock(),
        None,
        FakeTransform(),
        FakeReverseSync(),
        branch=branch,
        load_history=history,
        resume_from=resume_from,
        load_baseline=baseline,
        backfill_table=backfill_table,
    )


STEADY = [20, 20, 20, 20, 20]


def volume_of(result: RunResult, table: str) -> CheckResult:
    return checks_of(result, table)[CheckName.VOLUME_ANOMALY]


def test_the_load_baseline_fake_satisfies_its_port():
    assert isinstance(FakeLoadBaselineReader(), LoadBaselineReader)


def test_a_volume_spike_halts_the_sync_step_and_skips_every_later_step():
    history = FakeLoadHistory()
    sync = RecordingSync(load_facts={"customers": healthy_load(5000)})

    result = run_judged(FakeLoadBaselineReader({"customers": STEADY}), sync=sync, history=history)

    assert statuses(result) == [
        ("customers", StepStatus.CHECK_FAILED),
        ("orders", StepStatus.SKIPPED),
        ("products", StepStatus.SKIPPED),
    ]
    halted = result.steps[0]
    volume = volume_of(result, "customers")
    assert volume.status is CheckStatus.FAIL
    assert "spike: 5000 rows loaded" in volume.message
    assert halted.rows_loaded == {"customers": 5000}
    assert [c.check for c in halted.checks if c.status is CheckStatus.PASS] == [
        CheckName.SOURCE_TABLES_EXIST,
        CheckName.SOURCE_NOT_EMPTY,
        CheckName.PRIMARY_KEY_UNIQUE,
        CheckName.PRIMARY_KEY_NOT_NULL,
        CheckName.ROW_COUNT_MATCHES,
    ]
    assert halted.retryable is False and result.retryable is False
    assert [(r.table, r.outcome) for r in history.records][0] == ("customers", "check_failed")


def test_a_volume_anomaly_is_a_check_failure_that_is_never_retried():
    assert issubclass(VolumeAnomalyError, CheckFailedError)
    assert RETRYABLE_ERRORS == (SourceUnreachableError, WarehouseUnreachableError)
    assert VolumeAnomalyError not in RETRYABLE_ERRORS


def test_the_halt_is_raised_as_a_volume_anomaly_error():
    baseline = FakeLoadBaselineReader({"customers": STEADY})
    step = _build_plan(
        load_pipeline(PIPELINE),
        STAGE,
        load_project_settings(PROD_SETTINGS).environments[STAGE],
        BRANCH_ENV,
        FakeSnapshotStore(),
        FixedClock(),
        None,
        None,
        load_baseline=baseline,
    ).steps[0]

    with pytest.raises(VolumeAnomalyError, match="volume_anomaly failed — spike"):
        step(RecordingSync(load_facts={"customers": healthy_load(5000)}))


def test_a_volume_anomaly_beside_another_failed_load_check_keeps_both_failures():
    sync = RecordingSync(load_facts={"customers": healthy_load(5000, duplicate_keys=2)})

    result = run_judged(FakeLoadBaselineReader({"customers": STEADY}), sync=sync)

    assert statuses(result)[0] == ("customers", StepStatus.CHECK_FAILED)
    customers = checks_of(result, "customers")
    assert customers[CheckName.VOLUME_ANOMALY].status is CheckStatus.FAIL
    assert customers[CheckName.PRIMARY_KEY_UNIQUE].status is CheckStatus.FAIL
    assert "volume_anomaly failed" in (result.steps[0].error or "")
    assert "primary_key_unique failed" in (result.steps[0].error or "")


def test_a_load_within_its_history_passes_the_volume_check():
    result = run_judged(FakeLoadBaselineReader({"customers": STEADY}))

    assert result.succeeded
    assert volume_of(result, "customers") == CheckResult(
        CheckName.VOLUME_ANOMALY,
        "customers",
        CheckStatus.PASS,
        "customers: volume_anomaly passed",
    )


def test_a_spike_with_too_little_history_passes():
    sync = RecordingSync(load_facts={"customers": healthy_load(5000)})

    result = run_judged(FakeLoadBaselineReader({"customers": STEADY[:4]}), sync=sync)

    assert result.succeeded
    assert volume_of(result, "customers").status is CheckStatus.PASS


def test_every_judged_table_reads_its_own_step_history_with_the_volume_window():
    baseline = FakeLoadBaselineReader()

    run_judged(baseline, environment="prod")

    assert baseline.reads == [
        ("shop", "customers", "customers", 10),
        ("shop", "orders", "orders", 10),
        ("shop", "orders", "order_items", 10),
        ("shop", "products", "products", 10),
    ]


def test_a_dev_run_neither_reads_load_history_nor_reports_a_volume_check():
    baseline = FakeLoadBaselineReader({"customers": STEADY})
    sync = RecordingSync(load_facts={"customers": healthy_load(5000)})

    result = run_judged(baseline, environment="dev", sync=sync)

    assert result.succeeded
    assert baseline.reads == []
    assert all(c.check != CheckName.VOLUME_ANOMALY for s in result.steps for c in s.checks)


def test_a_branch_run_neither_reads_load_history_nor_reports_a_volume_check():
    baseline = FakeLoadBaselineReader({"customers": STEADY})
    sync = RecordingSync(load_facts={"customers": healthy_load(5000)})

    result = run_judged(baseline, environment=BRANCH, sync=sync, branch=BranchRun(BRANCH, {}, 0))

    assert result.succeeded
    assert baseline.reads == []
    assert all(c.check != CheckName.VOLUME_ANOMALY for s in result.steps for c in s.checks)


def test_a_backfill_skips_the_volume_check_only_for_the_rewound_table():
    baseline = FakeLoadBaselineReader({"orders": STEADY, "order_items": [3, 3, 3, 3, 3]})
    sync = RecordingSync(load_facts={"orders": healthy_load(5000)})

    result = run_judged(baseline, sync=sync, backfill_table="orders")

    assert result.succeeded
    orders = volume_of(result, "orders")
    assert orders.status is CheckStatus.SKIPPED
    assert orders.message == ("orders: volume_anomaly skipped — a backfill run reloads this table")
    assert volume_of(result, "order_items").status is CheckStatus.PASS
    assert volume_of(result, "customers").status is CheckStatus.PASS
    assert [read[2] for read in baseline.reads] == ["customers", "order_items", "products"]


def test_a_backfill_marks_only_the_rewound_table_load_record():
    history = FakeLoadHistory()

    run_judged(
        FakeLoadBaselineReader(), sync=RecordingSync(), history=history, backfill_table="orders"
    )

    assert [(r.table, r.backfill) for r in history.records] == [
        ("customers", False),
        ("orders", True),
        ("order_items", False),
        ("products", False),
    ]


def test_a_backfill_never_marks_transform_or_reverse_sync_load_records():
    history = FakeLoadHistory()

    run_judged(
        FakeLoadBaselineReader(),
        pipeline=BRANCH_PIPELINE,
        history=history,
        backfill_table="customers",
    )

    assert [(r.step, r.backfill) for r in history.records] == [
        ("customers", True),
        ("build", False),
        ("push_stats", False),
    ]


def test_load_records_are_not_marked_as_backfill_by_default():
    history = FakeLoadHistory()

    run_judged(FakeLoadBaselineReader(), history=history)

    assert history.records and not any(r.backfill for r in history.records)


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (WarehouseUnreachable(), "WarehouseUnreachable"),
        (AttributeError("no such method"), "AttributeError"),
    ],
)
def test_an_unreadable_load_history_passes_the_volume_check_by_error_type(error, kind):
    sync = RecordingSync(load_facts={"customers": healthy_load(5000)})

    result = run_judged(FakeLoadBaselineReader(fail_with=error), sync=sync)

    assert result.succeeded and result.retryable is False
    assert volume_of(result, "customers").message == (
        f"customers: volume_anomaly passed — load history unreadable ({kind})"
    )


def test_an_unreadable_load_history_never_leaks_the_error_text():
    leaky = RuntimeError("postgresql://u:SECRET@host/db")

    result = run_judged(FakeLoadBaselineReader(fail_with=leaky))

    assert result.succeeded
    texts = [c.message for s in result.steps for c in s.checks]
    texts += [s.error or "" for s in result.steps] + list(result.problems)
    assert not any("SECRET" in text or "postgresql://" in text for text in texts)
    assert "SECRET" not in repr(result)


def test_a_resumed_run_never_judges_the_steps_that_passed_earlier():
    baseline = FakeLoadBaselineReader({"customers": STEADY})
    sync = RecordingSync(load_facts={"customers": healthy_load(5000)})

    result = run_judged(baseline, sync=sync, resume_from="orders")

    assert result.succeeded
    assert result.steps[0] == StepReport("customers", StepStatus.PASSED_EARLIER)
    assert [read[2] for read in baseline.reads] == ["orders", "order_items", "products"]


CLEAN_ITEMS = {"orders__items": ChildLoadFacts(rows_written=2, duplicate_keys=0, null_keys=0)}


def mongo_sync(*outlines, **fields) -> RecordingSync:
    outlines = outlines or (ORDER_DOC, ORDER_DOC)
    fields.setdefault("child_load_facts", CLEAN_ITEMS)
    load = fields.pop("load_facts", {"orders": healthy_load(len(outlines))})
    return RecordingSync(
        source_facts={"orders": document_facts(*outlines)}, load_facts=load, **fields
    )


def mongo_step(store=None, records=(), pipeline=MONGO_PIPELINE, environment="dev") -> PlannedStep:
    return PlannedStep(
        load_pipeline(pipeline).steps[0],
        ResolvedMongo(MONGO_URI, "shop"),
        ResolvedDuckDb(DUCKDB_PATH),
        "shop",
        FakeSnapshotStore() if store is None else store,
        FixedClock(),
        environment,
        tuple(records),
    )


def snapshots(**shapes: dict[str, str]) -> FakeSnapshotStore:
    return FakeSnapshotStore(
        {("shop", "docs", table): TableShape(columns) for table, columns in shapes.items()}
    )


def items_record(*changes: str) -> AcceptedChangeRecord:
    return AcceptedChangeRecord(
        "r-items", "shop", "orders__items", tuple(parse_change(c) for c in changes)
    )


def test_a_mongo_first_run_saves_main_and_child_table_snapshots_after_the_load():
    store = FakeSnapshotStore()
    sync = mongo_sync()

    outcome = mongo_step(store)(sync)

    assert sync.calls == [("preflight", "orders"), ("sync", "orders")]
    assert store.saves == [("shop", "docs", "orders"), ("shop", "docs", "orders__items")]
    assert store.shapes[("shop", "docs", "orders")] == TableShape(
        {"_id": "text", "price": "numeric"}
    )
    assert store.shapes[("shop", "docs", "orders__items")] == TableShape(
        {**ITEM_KEYS, "qty": "bigint"}
    )
    child = {c.check: c.status for c in outcome.checks if c.table == "orders__items"}
    assert child == {
        CheckName.KEY_UNIQUE: CheckStatus.PASS,
        CheckName.KEY_NOT_NULL: CheckStatus.PASS,
        CheckName.SOURCE_NOT_EMPTY: CheckStatus.PASS,
        CheckName.ROWS_MATCH_LIST_ITEMS: CheckStatus.PASS,
    }


def test_a_retyped_child_field_halts_before_the_sync_and_names_the_child_table():
    store = snapshots(orders={"_id": "text"}, orders__items={**ITEM_KEYS, "qty": "bigint"})
    sync = mongo_sync({"_id": "objectid", "items": [{"qty": "string"}]})

    with pytest.raises(BreakingChangeError) as raised:
        mongo_step(store)(sync)

    assert str(raised.value) == (
        "Step orders: Breaking Change in orders__items: qty retyped (bigint -> text)"
    )
    assert ("sync", "orders") not in sync.calls
    assert store.saves == []


def test_a_breaking_change_outside_dev_asks_for_a_record_naming_the_child_table():
    store = snapshots(orders__items={**ITEM_KEYS, "qty": "bigint"})
    sync = mongo_sync({"_id": "objectid", "items": [{"qty": "string"}]})

    with pytest.raises(
        BreakingChangeError, match="add an accepted-change record for orders__items"
    ):
        mongo_step(store, environment="stage")(sync)


def test_a_pinned_decimal_compared_with_a_numeric_snapshot_is_no_change():
    store = snapshots(orders={"_id": "text", "price": "numeric"})
    loads = {"orders__items": ChildLoadFacts(rows_written=1, duplicate_keys=0, null_keys=0)}
    sync = mongo_sync(
        {"_id": "objectid", "price": "double", "items": [{"qty": "int64"}]},
        load_facts={"orders": healthy_load(1)},
        child_load_facts=loads,
    )

    mongo_step(store)(sync)

    assert ("sync", "orders") in sync.calls
    assert store.shapes[("shop", "docs", "orders")] == TableShape(
        {"_id": "text", "price": "numeric"}
    )


def test_a_field_missing_from_every_document_on_full_refresh_is_dropped():
    store = snapshots(orders={"_id": "text", "price": "numeric", "note": "text"})

    with pytest.raises(BreakingChangeError) as raised:
        mongo_step(store)(mongo_sync())

    assert str(raised.value) == "Step orders: Breaking Change in orders: note dropped"


def test_an_incremental_field_missing_from_this_batch_is_no_change_and_stays_in_the_snapshot():
    incremental = MONGO_PIPELINE.replace(
        "        mode: full_refresh\n        primary_key: _id\n",
        "        mode: incremental\n        primary_key: _id\n        cursor: price\n",
    )
    store = snapshots(orders={"_id": "text", "price": "numeric", "note": "text"})

    mongo_step(store, pipeline=incremental)(mongo_sync())

    assert store.shapes[("shop", "docs", "orders")] == TableShape(
        {"_id": "text", "price": "numeric", "note": "text"}
    )


def test_a_child_table_missing_from_every_document_on_full_refresh_drops_all_its_columns():
    store = snapshots(orders={"_id": "text"}, orders__tags={**ITEM_KEYS, "value": "text"})

    with pytest.raises(BreakingChangeError) as raised:
        mongo_step(store)(mongo_sync())

    assert str(raised.value) == (
        "Step orders: Breaking Change in orders__tags: "
        "_adops_parent_id dropped, _adops_position_1 dropped, value dropped"
    )


def test_an_accepted_child_record_lets_the_run_continue_and_is_saved_with_the_child_snapshot():
    store = snapshots(orders__items={**ITEM_KEYS, "qty": "text"})
    record = items_record("qty retyped (text -> bigint)")

    outcome = mongo_step(store, records=[record])(mongo_sync())

    assert store.saved_record_ids == {("shop", "docs", "orders__items"): ("r-items",)}
    assert store.shapes[("shop", "docs", "orders__items")] == TableShape(
        {**ITEM_KEYS, "qty": "bigint"}
    )
    assert outcome.notes == ("Applied accepted-change record r-items in dev",)


def test_an_accepted_child_table_drop_forgets_its_columns():
    store = snapshots(orders__tags={"value": "text"})
    record = AcceptedChangeRecord(
        "r-tags", "shop", "orders__tags", (parse_change("value dropped"),)
    )

    sync = mongo_sync()

    mongo_step(store, records=[record])(sync)

    assert store.shapes[("shop", "docs", "orders__tags")] == TableShape({})
    assert ("make_columns_nullable", "orders") not in sync.calls


def test_a_record_for_another_child_table_does_not_cover_the_change():
    store = snapshots(orders__items={**ITEM_KEYS, "qty": "text"})
    record = replace(items_record("qty retyped (text -> bigint)"), table="orders__tags")

    with pytest.raises(BreakingChangeError, match="orders__items: qty retyped"):
        mongo_step(store, records=[record])(mongo_sync())


def test_a_pin_misfit_halts_before_the_sync_naming_only_the_document():
    sync = mongo_sync({"_id": "objectid", "price": "bool", "items": [{"qty": "int64"}]})

    with pytest.raises(DocumentShapeError) as raised:
        mongo_step()(sync)

    assert str(raised.value) == (
        "Step orders: orders.price is pinned numeric but _id 65f0a1b2c3d4e5f601234567 "
        "has a bool there"
    )
    assert not isinstance(raised.value, BreakingChangeError)
    assert ("sync", "orders") not in sync.calls


def test_a_problem_wins_over_an_acceptable_breaking_change():
    store = snapshots(orders={"_id": "text", "note": "text"})
    sync = mongo_sync({"_id": "objectid", "price": "bool"})

    with pytest.raises(DocumentShapeError):
        mongo_step(store)(sync)


def test_child_table_checks_fail_the_step_after_the_load():
    store = FakeSnapshotStore()
    loads = {"orders__items": ChildLoadFacts(rows_written=1, duplicate_keys=1, null_keys=1)}

    with pytest.raises(CheckFailedError) as raised:
        mongo_step(store)(mongo_sync(child_load_facts=loads))

    assert str(raised.value) == (
        "Step orders: Checks failed: "
        "orders__items: key_unique failed — 1 duplicate Child key values in the Warehouse; "
        "orders__items: key_not_null failed — 1 rows with an empty Child key in the Warehouse; "
        "orders__items: rows_match_list_items failed"
        " — 1 rows written, the documents had 2 list items"
    )
    assert store.saves == []


def test_a_child_table_without_load_facts_fails_the_step():
    with pytest.raises(SyncFailedError) as raised:
        mongo_step()(mongo_sync(child_load_facts={}))

    assert str(raised.value) == "Step orders: no load facts reported for orders__items"


def test_a_mongo_table_without_document_facts_fails_the_step_before_the_sync():
    sync = RecordingSync(source_facts={"orders": facts_with_types({"_id": "text"})})

    with pytest.raises(SyncFailedError) as raised:
        mongo_step()(sync)

    assert str(raised.value) == "Step orders: no document facts reported for orders"
    assert sync.calls == [("preflight", "orders")]


def test_an_unreadable_snapshot_list_fails_the_step_with_the_store_named():
    store = FakeSnapshotStore(fail_load=RuntimeError(f"no access for {MONGO_URI}"))

    with pytest.raises(SyncFailedError) as raised:
        mongo_step(store)(mongo_sync())

    assert (
        str(raised.value) == "Step orders: schema snapshot store: RuntimeError: no access for ***"
    )


@pytest.mark.parametrize(
    ("reason", "text"),
    [
        (
            "capped collections cannot be synced",
            "Pipeline shop, Step orders, table orders: capped collections cannot be synced",
        ),
        (
            "view collections can only be synced by Full Refresh",
            "Pipeline shop, Step orders, table orders: "
            "view collections can only be synced by Full Refresh",
        ),
    ],
)
def test_a_refused_collection_kind_fails_the_step_and_is_never_retried(reason, text):
    sync = RecordingSync(fail_preflight_of={"orders": CollectionKindRefused("orders", reason)})

    report = run_step(mongo_step(), sync)

    assert report.status is StepStatus.FAILED
    assert report.error == text
    assert report.retryable is False
    assert CollectionKindRefusedError not in RETRYABLE_ERRORS
    assert issubclass(CollectionKindRefusedError, StepError)
    assert not issubclass(CollectionKindRefusedError, SourceUnreachableError)


def test_an_unreachable_mongo_source_keeps_the_retried_source_error():
    sync = RecordingSync(fail_preflight_of={"orders": SourceUnreachable("orders")})

    report = run_step(mongo_step(), sync)

    assert report.error == "Pipeline shop, Step orders, table orders: Source is unreachable"
    assert report.retryable is True


def test_an_empty_mongo_collection_is_still_an_empty_source_table():
    empty = replace(document_facts(ORDER_DOC), has_rows=False)

    with pytest.raises(EmptySourceTableError):
        mongo_step()(RecordingSync(source_facts={"orders": empty}))


def test_the_plan_gives_a_mongo_step_the_records_of_its_child_tables_only():
    records = [
        items_record("qty retyped (text -> bigint)"),
        AcceptedChangeRecord("r-x", "shop", "orders_archive__x", ()),
        AcceptedChangeRecord("r-c", "shop", "customers__notes", ()),
        AcceptedChangeRecord("r-cust", "shop", "customers", ()),
    ]

    plan = _build_plan(
        load_pipeline(MONGO_PIPELINE),
        "dev",
        load_project_settings(MONGO_SETTINGS).environments["dev"],
        MONGO_ENV,
        FakeSnapshotStore(),
        FixedClock(),
        None,
        None,
        records=records,
    )

    orders, customers = plan.steps
    assert [r.id for r in orders.records] == ["r-items"]
    assert [r.id for r in customers.records] == ["r-cust"]


def keep_pipeline(keep_in: str | None = None) -> str:
    """orders (Sync), build (Transform), customers (Sync), report (Transform); `keep_in` names
    the Sync Step whose table has pii: {email: keep}."""

    def sync(name: str) -> str:
        pii = ", pii: {email: keep}" if name == keep_in else ""
        return (
            f"  - name: {name}\n    source: shop\n    tables:\n"
            f"      - {{name: {name}, mode: full_refresh, primary_key: id{pii}}}\n"
        )

    return (
        "name: shop\nsteps:\n"
        + sync("orders")
        + "  - {name: build, type: transform, project: dbt}\n"
        + sync("customers")
        + "  - {name: report, type: transform, project: dbt}\n"
    )


def plan_keep_branch(
    keep_in: str | None, files: FakeProjectFiles | None = None, **changed: str
) -> BranchRun:
    files = files or dbt_files()
    pipeline_text = keep_pipeline(keep_in)
    current = dict(current_fingerprints(load_pipeline(pipeline_text).steps, files, BUILTIN_RULES))
    store = FakeFingerprintStore({"shop": {**current, **changed}})
    return plan_branch_run(
        pipeline_text, BRANCH, StepFingerprinting(store, files), BUILTIN_RULES, {}
    )


@pytest.mark.parametrize(
    ("keep_in", "changed", "first"),
    [
        (None, "report", 3),
        (None, None, None),
        ("orders", "customers", 0),
        ("customers", "orders", 0),
        ("customers", "report", 2),
        ("customers", "build", 1),
        ("customers", None, None),
    ],
)
def test_a_branch_starts_no_later_than_the_first_sync_step_with_a_keep_column(
    keep_in, changed, first
):
    branch = plan_keep_branch(keep_in, **({changed: "old"} if changed else {}))

    assert branch.first_changed == first


def test_a_hash_only_pii_setting_does_not_make_a_branch_re_sync():
    pipeline_text = keep_pipeline("orders").replace("keep", "hash")
    files = dbt_files()
    current = dict(current_fingerprints(load_pipeline(pipeline_text).steps, files, BUILTIN_RULES))
    store = FakeFingerprintStore({"shop": {**current, "report": "old"}})

    branch = plan_branch_run(
        pipeline_text, BRANCH, StepFingerprinting(store, files), BUILTIN_RULES, {}
    )

    assert branch.first_changed == 3


def test_a_keep_re_sync_checks_the_dbt_sources_from_the_new_start():
    files = dbt_files(sources=HARD_CODED_SOURCES)
    assert plan_keep_branch(None, files, report="old").first_changed == 3

    with pytest.raises(BranchSourcesNotParameterizedError) as raised:
        plan_keep_branch("orders", files, report="old")

    assert raised.value.source == "shop"
    assert str(raised.value).startswith("Step build: the Branch rebuilds Source shop")


def test_a_keep_re_sync_points_dbt_at_the_branchs_own_raw_schema():
    branch = plan_keep_branch("orders", build="old")
    steps = load_pipeline(keep_pipeline("orders")).steps

    assert branch.first_changed is not None
    reads = read_layout(SchemaLayout.for_branch(BRANCH), branch.first_changed, steps)

    assert reads["build"].raw == {"shop": "br_feat__raw_shop"}


def with_pii(table: str, pii: str) -> str:
    """PIPELINE with `pii: {...}` added to one table's block."""
    marker = f"      - name: {table}\n"
    head, tail = PIPELINE.split(marker)
    first_line, rest = tail.split("\n", 1)
    return head + marker + first_line + "\n" + f"        pii: {pii}\n" + rest


PII_SETTINGS = RECORD_SETTINGS.split("  prod:\n")[0] + "  prod:\n" + STAGE_BLOCK


def run_pii(pipeline, store, environment=STAGE, records=(), settings=PII_SETTINGS):
    return run_pipeline(
        pipeline,
        settings,
        environment,
        ENV,
        RecordingSync(),
        store,
        FixedClock(),
        records=records,
    )


def test_a_redact_column_with_a_project_rule_syncs_and_saves_its_snapshot():
    settings = "pii_rules:\n  ticket: {pattern: 'TCK-\\d+'}\n" + PII_SETTINGS
    pipeline = with_pii("customers", "{email: {redact: [ticket, email]}}")
    store = baseline_store()
    before = dict(store.shapes)

    result = run_pii(pipeline, store, settings=settings)

    assert result.succeeded
    assert store.shapes == before
    library, _ = merge_rules({"ticket": RedactionRule(pattern="TCK-\\d+")})
    assert store.treatments[("shop", "shop", "customers")] == {
        "email": resolve(["ticket", "email"], library)
    }


def test_adding_drop_to_a_loaded_column_is_its_drop_until_a_record_accepts_it():
    pipeline = with_pii("customers", "{email: drop}")
    store = baseline_store()

    halted = run_pii(pipeline, store)

    assert halted.steps[0].error == (
        "Step customers: Breaking Change in customers: email dropped"
        " — add an accepted-change record for customers to the PR"
    )
    accepted = run_pii(pipeline, store, records=[record("r1", "customers", "email dropped")])

    assert accepted.succeeded
    assert accepted.steps[0].notes == (
        "Applied accepted-change record r1 in stage",
        "customers: reloaded from the Source because a pii change was accepted",
    )
    assert store.shapes[("shop", "shop", "customers")] == TableShape({"id": "integer"})
    assert run_pii(pipeline, store).succeeded


def test_adding_hash_to_an_integer_column_is_its_retype_to_text_until_accepted():
    pipeline = with_pii("order_items", "{order_id: hash}")
    store = baseline_store()

    halted = run_pii(pipeline, store)

    assert halted.steps[1].error == (
        "Step orders: Breaking Change in order_items: order_id retyped (integer -> text)"
        " — add an accepted-change record for order_items to the PR"
    )
    change = "order_id retyped (integer -> text)"
    assert run_pii(pipeline, store, records=[record("r1", "order_items", change)]).succeeded
    assert store.shapes[("shop", "shop", "order_items")] == TableShape(
        {"id": "integer", "order_id": "text"}
    )
    again = run_pii(pipeline, store)
    assert again.succeeded
    assert again.steps[1].notes == ()


@pytest.mark.parametrize(
    ("environment", "error"),
    [
        (STAGE, None),
        ("prod", None),
        ("dev", "Step customers: Breaking Change in customers: email retyped (varchar -> text)"),
    ],
)
def test_a_kept_column_loads_raw_only_in_stage_and_prod(environment, error):
    result = run_pii(with_pii("customers", "{email: keep}"), baseline_store(), environment)

    assert result.steps[0].error == error


def test_a_branch_hashes_a_kept_column_though_it_runs_with_stage_settings():
    result = run_pipeline(
        with_pii("customers", "{email: keep}"),
        RECORD_SETTINGS,
        BRANCH,
        ENV,
        RecordingSync(),
        baseline_store(),
        FixedClock(),
        branch=BranchRun(BRANCH, {}, 0),
        records=[record("r1", "customers", "email retyped (varchar -> text)")],
    )

    assert result.steps[0].notes == (
        f"Applied accepted-change record r1 in {BRANCH}",
        "customers: reloaded from the Source because a pii change was accepted",
    )


def test_a_planned_step_takes_its_environment_kind_from_its_environment_and_branch_flag():
    step = planned_orders_step()

    assert replace(step, environment=STAGE).environment_kind is EnvironmentKind.STAGE
    assert replace(step, environment=BRANCH, is_branch=True).environment_kind is (
        EnvironmentKind.BRANCH
    )


RELOADED_CUSTOMERS = "customers: reloaded from the Source because a pii change was accepted"
DROP_EMAIL = with_pii("customers", "{email: drop}")
EMAIL_DROPPED = record("r1", "customers", "email dropped")


def run_pii_with(
    sync, pipeline, store, records=(), environment=STAGE, settings=PII_SETTINGS, **options
):
    return run_pipeline(
        pipeline,
        settings,
        environment,
        ENV,
        sync,
        store,
        FixedClock(),
        records=records,
        **options,
    )


def calls_of(sync: RecordingSync, step: str) -> list[str]:
    return [call for call, name in sync.calls if name == step]


def test_an_accepted_pii_drop_reloads_the_table_between_two_preflights():
    sync = RecordingSync(reload_notes=("Dropped an unfinished load: test",))

    result = run_pii_with(sync, DROP_EMAIL, baseline_store(), [EMAIL_DROPPED])

    assert result.succeeded
    assert calls_of(sync, "customers") == [
        "preflight",
        "make_columns_nullable",
        "drop_tables_for_reload",
        "preflight",
        "sync",
    ]
    assert sync.reloaded == [("customers", ("customers",))]
    assert result.steps[0].notes == (
        "Applied accepted-change record r1 in stage",
        RELOADED_CUSTOMERS,
        "Dropped an unfinished load: test",
    )


def add_pii(pipeline: str, table: str, pii: str) -> str:
    marker = f"      - name: {table}\n"
    head, tail = pipeline.split(marker)
    first_line, rest = tail.split("\n", 1)
    return head + marker + first_line + "\n" + f"        pii: {pii}\n" + rest


def test_a_stage_record_for_a_full_refresh_and_an_incremental_table_reloads_both():
    with_note = add_pii(PIPELINE, "orders", "{note: drop}")
    pipeline = add_pii(with_note, "order_items", "{order_id: hash}")
    orders_types = {**TABLE_TYPES["orders"], "note": "text"}
    store = baseline_store()
    store.shapes[("shop", "shop", "orders")] = TableShape(orders_types)
    sync = RecordingSync(source_facts={"orders": facts_with_types(orders_types)})
    records = [
        record("r1", "orders", "note dropped"),
        record("r2", "order_items", "order_id retyped (integer -> text)"),
    ]

    result = run_pii_with(sync, pipeline, store, records)

    assert result.succeeded
    assert sync.reloaded == [("orders", ("orders", "order_items"))]
    assert result.steps[1].notes[-2:] == (
        "orders: reloaded from the Source because a pii change was accepted",
        "order_items: reloaded from the Source because a pii change was accepted",
    )


def test_a_reloaded_table_skips_the_volume_anomaly_check():
    sync = RecordingSync(load_facts={"customers": healthy_load(5000)})
    baseline = FakeLoadBaselineReader({"customers": [20, 20, 20, 20, 20]})

    result = run_pii_with(
        sync, DROP_EMAIL, baseline_store(), [EMAIL_DROPPED], load_baseline=baseline
    )

    assert result.succeeded
    volume = checks_of(result, "customers")[CheckName.VOLUME_ANOMALY]
    assert volume.status is CheckStatus.SKIPPED
    assert volume.message == "customers: volume_anomaly skipped — a pii change reloads this table"
    assert [read[2] for read in baseline.reads] == ["orders", "order_items", "products"]


def test_a_failed_reload_fails_the_step_before_the_sync():
    sync = RecordingSync(fail_reload=SyncFailedError("Step customers: reload failed"))

    result = run_pii_with(sync, DROP_EMAIL, baseline_store(), [EMAIL_DROPPED])

    assert statuses(result)[0] == ("customers", StepStatus.FAILED)
    assert result.steps[0].error == "Step customers: reload failed"
    assert calls_of(sync, "customers") == [
        "preflight",
        "make_columns_nullable",
        "drop_tables_for_reload",
    ]


def test_a_failed_check_after_a_reload_reloads_again_until_the_record_is_applied():
    store = baseline_store()
    failing = RecordingSync(load_facts={"customers": healthy_load(3, duplicate_keys=1)})

    halted = run_pii_with(failing, DROP_EMAIL, store, [EMAIL_DROPPED])
    saved_before_pass = dict(store.saved_record_ids)
    sync = RecordingSync()
    passed = run_pii_with(sync, DROP_EMAIL, store, [EMAIL_DROPPED])
    store.applied |= set(store.saved_record_ids[("shop", "shop", "customers")])
    third = RecordingSync()
    again = run_pii_with(third, DROP_EMAIL, store, [EMAIL_DROPPED])

    assert statuses(halted)[0] == ("customers", StepStatus.CHECK_FAILED)
    assert failing.reloaded == [("customers", ("customers",))]
    assert saved_before_pass == {}
    assert passed.succeeded
    assert sync.reloaded == [("customers", ("customers",))]
    assert store.saved_record_ids[("shop", "shop", "customers")] == ("r1",)
    assert again.succeeded
    assert third.reloaded == []


@pytest.mark.parametrize(
    ("pipeline", "store"),
    [
        (PIPELINE, baseline_store()),
        (DROP_EMAIL, FakeSnapshotStore()),
        (DROP_EMAIL, baseline_store()),
    ],
    ids=["no-pii", "pii-first-run", "pii-no-change-accepted"],
)
def test_a_run_without_an_accepted_pii_change_never_reloads(pipeline, store):
    if pipeline == DROP_EMAIL and store.shapes:
        store.shapes[("shop", "shop", "customers")] = TableShape({"id": "integer"})
        store.treatments[("shop", "shop", "customers")] = {"email": PiiTreatment.DROP}
    sync = RecordingSync()

    result = run_pii_with(sync, pipeline, store)

    assert result.succeeded
    assert sync.reloaded == []
    assert "drop_tables_for_reload" not in [call for call, _ in sync.calls]


def test_a_plain_drop_accepted_beside_a_kept_column_in_stage_does_not_reload():
    store = baseline_store()
    store.shapes[("shop", "shop", "customers")] = TableShape(
        {**TABLE_TYPES["customers"], "phone": "text"}
    )
    sync = RecordingSync()

    result = run_pii_with(
        sync,
        with_pii("customers", "{email: keep}"),
        store,
        [record("r1", "customers", "phone dropped")],
    )

    assert result.succeeded
    assert sync.reloaded == []
    assert result.steps[0].notes == ("Applied accepted-change record r1 in stage",)


HASHED_ITEMS_QTY = MONGO_PIPELINE.replace(
    "        columns: {price: decimal}\n",
    "        columns: {price: decimal}\n        pii: {orders__items.qty: hash}\n",
)


def test_an_accepted_child_table_pii_change_reloads_the_collection_and_reads_it_again():
    store = snapshots(orders__items={**ITEM_KEYS, "qty": "bigint"})
    sync = mongo_sync()
    step = mongo_step(
        store,
        [items_record("qty retyped (bigint -> text)")],
        HASHED_ITEMS_QTY,
        environment="stage",
    )

    outcome = step(sync)

    assert sync.calls == [
        ("preflight", "orders"),
        ("drop_tables_for_reload", "orders"),
        ("preflight", "orders"),
        ("sync", "orders"),
    ]
    assert sync.reloaded == [("orders", ("orders",))]
    assert "orders: reloaded from the Source because a pii change was accepted" in outcome.notes
    assert store.shapes[("shop", "docs", "orders__items")] == TableShape(
        {**ITEM_KEYS, "qty": "text"}
    )


@pytest.mark.parametrize(
    ("documents_read", "status"),
    [((1, 2), CheckStatus.PASS), ((2, 1), CheckStatus.FAIL)],
    ids=["whole-collection-after", "fewer-after"],
)
def test_a_reloaded_collection_is_checked_against_the_read_after_the_reload(documents_read, status):
    store = snapshots(orders__items={**ITEM_KEYS, "qty": "bigint"})
    sync = mongo_sync()
    reads = iter([document_facts(*[ORDER_DOC] * count) for count in documents_read])
    sync.preflight = lambda *_: {"orders": next(reads)}
    step = mongo_step(
        store,
        [items_record("qty retyped (bigint -> text)")],
        HASHED_ITEMS_QTY,
        environment="stage",
    )

    if status is CheckStatus.PASS:
        checks = step(sync).checks
    else:
        with pytest.raises(CheckFailedError) as raised:
            step(sync)
        checks = raised.value.checks

    child = {c.check: c.status for c in checks if c.table == "orders__items"}
    assert child[CheckName.ROWS_MATCH_LIST_ITEMS] is status


LIKELY_PII_NOTE_START = "Columns that look like personal data have no pii: setting: "
CUSTOMERS_WITH_AMOUNT = facts_with_types({"id": "integer", "email": "text", "amount": "numeric"})


def test_a_sync_step_notes_its_unmarked_likely_pii_source_columns_by_name_only():
    sync = RecordingSync(source_facts={"customers": CUSTOMERS_WITH_AMOUNT})

    result = run(sync)

    customers = result.steps[0]
    assert customers.status is StepStatus.PASSED
    assert customers.notes == (LIKELY_PII_NOTE_START + "customers.email",)
    assert all(check.table == "customers" for check in customers.checks)
    assert "pii" not in " ".join(str(check.check) for check in customers.checks)


def test_a_table_whose_likely_pii_columns_are_all_marked_adds_no_note():
    marked = PIPELINE.replace(
        "      - name: customers\n        mode: full_refresh\n        primary_key: id\n",
        "      - name: customers\n        mode: full_refresh\n        primary_key: id\n"
        "        pii: {email: keep}\n",
    )
    sync = RecordingSync(source_facts={"customers": CUSTOMERS_WITH_AMOUNT})

    result = run(sync, pipeline=marked)

    assert result.steps[0].notes == ()


def test_a_step_that_fails_a_check_still_shows_the_likely_pii_note():
    facts = {**MEASURED, "customers": healthy_load(null_counts={"email": 2})}

    result = run(RecordingSync(load_facts=facts), pipeline=DECLARED)

    assert result.steps[0].status is StepStatus.CHECK_FAILED
    assert result.steps[0].notes == (LIKELY_PII_NOTE_START + "customers.email",)


def test_a_step_failing_a_preflight_check_still_shows_the_likely_pii_note():
    empty = SourceFacts(True, frozenset({"id", "email"}), {"id": "integer"}, has_rows=False)
    sync = RecordingSync(source_facts={"customers": empty})

    result = run(sync)

    assert result.steps[0].status is StepStatus.CHECK_FAILED
    assert result.steps[0].notes == (LIKELY_PII_NOTE_START + "customers.email",)


def test_a_mongo_step_names_a_likely_pii_child_table_column_by_its_child_table():
    document = {**ORDER_DOC, "items": [{"qty": "int64", "email": "string"}]}

    outcome = mongo_step()(mongo_sync(document, document))

    assert outcome.notes == (LIKELY_PII_NOTE_START + "orders__items.email",)


def test_a_mongo_main_table_column_under_a_hashed_object_is_covered():
    document = {**ORDER_DOC, "contact": {"email": "string", "phone": "string"}}
    hashed = MONGO_PIPELINE.replace(
        "        columns: {price: decimal}\n",
        "        columns: {price: decimal}\n        pii: {contact: hash}\n",
    )

    outcome = mongo_step(pipeline=hashed)(mongo_sync(document, document))

    assert outcome.notes == ()


def test_several_tables_share_one_note_in_table_order():
    sync = RecordingSync(
        source_facts={
            "orders": facts_with_types(
                {"id": "integer", "updated_at": "date", "ship_to_address": "text"}
            ),
            "order_items": facts_with_types({"id": "integer", "phone": "text"}),
        }
    )

    result = run(sync)

    orders = next(step for step in result.steps if step.name == "orders")
    assert orders.notes == (LIKELY_PII_NOTE_START + "orders.ship_to_address, order_items.phone",)


TEXT_CUSTOMERS = {"id": "integer", "email": "text"}
HASH_EMAIL = with_pii("customers", "{email: hash}")
KEEP_EMAIL = with_pii("customers", "{email: keep}")
QA_SETTINGS = PII_SETTINGS + "  qa:\n" + STAGE_BLOCK
CUSTOMERS_KEY = ("shop", "shop", "customers")


def text_store(recorded=None, *, has_record=True) -> FakeSnapshotStore:
    store = baseline_store()
    store.shapes[CUSTOMERS_KEY] = TableShape(TEXT_CUSTOMERS)
    if has_record:
        store.treatments[CUSTOMERS_KEY] = recorded or {}
    return store


def text_sync(**fields) -> RecordingSync:
    return RecordingSync(source_facts={"customers": facts_with_types(TEXT_CUSTOMERS)}, **fields)


def test_hashing_a_column_already_loaded_as_text_reloads_its_table_without_a_record():
    store = text_store()
    sync = text_sync()

    result = run_pii_with(sync, HASH_EMAIL, store)

    assert result.succeeded
    assert sync.reloaded == [("customers", ("customers",))]
    assert calls_of(sync, "customers") == [
        "preflight",
        "drop_tables_for_reload",
        "preflight",
        "sync",
    ]
    assert result.steps[0].notes == (RELOADED_CUSTOMERS,)
    assert store.treatments[CUSTOMERS_KEY] == {"email": PiiTreatment.HASH}
    assert store.saved_record_ids == {}


@pytest.mark.parametrize(
    ("environment", "options", "reloads"),
    [
        ("dev", {}, True),
        (BRANCH, {"branch": BranchRun(BRANCH, {}, 0)}, True),
        ("qa", {}, True),
        (STAGE, {}, False),
        ("prod", {}, False),
    ],
)
def test_keeping_a_text_column_reloads_where_keep_hashes(environment, options, reloads):
    sync = text_sync()

    result = run_pipeline(
        KEEP_EMAIL, QA_SETTINGS, environment, ENV, sync, text_store(), FixedClock(), **options
    )

    assert result.succeeded
    assert sync.reloaded == ([("customers", ("customers",))] if reloads else [])


@pytest.mark.parametrize(
    ("recorded", "pipeline", "shape", "saved"),
    [
        ({"email": PiiTreatment.HASH}, KEEP_EMAIL, TEXT_CUSTOMERS, {}),
        ({"email": PiiTreatment.DROP}, HASH_EMAIL, {"id": "integer"}, {"email": PiiTreatment.HASH}),
    ],
    ids=["hash-to-keep-in-stage", "drop-to-hash"],
)
def test_loosening_never_reloads_but_records_the_looser_treatment(recorded, pipeline, shape, saved):
    store = text_store(recorded)
    store.shapes[CUSTOMERS_KEY] = TableShape(shape)
    sync = text_sync()

    result = run_pii_with(sync, pipeline, store)

    assert result.succeeded
    assert sync.reloaded == []
    assert store.treatments[CUSTOMERS_KEY] == saved


def test_tightening_again_after_a_loosening_reloads_once_more():
    store = text_store({"email": PiiTreatment.HASH})
    run_pii_with(text_sync(), KEEP_EMAIL, store)
    sync = text_sync()

    run_pii_with(sync, HASH_EMAIL, store)

    assert sync.reloaded == [("customers", ("customers",))]


@pytest.mark.parametrize(("pipeline", "reloads"), [(HASH_EMAIL, True), (PIPELINE, False)])
def test_a_snapshot_saved_before_pii_records_counts_as_no_treatment(pipeline, reloads):
    store = text_store(has_record=False)
    sync = text_sync()

    result = run_pii_with(sync, pipeline, store)

    assert result.succeeded
    assert sync.reloaded == ([("customers", ("customers",))] if reloads else [])


@pytest.mark.parametrize(
    ("environment", "options"),
    [(STAGE, {}), (BRANCH, {"branch": BranchRun(BRANCH, {}, 0)})],
    ids=["first-load", "fresh-branch"],
)
def test_a_table_with_no_saved_snapshot_is_never_reloaded(environment, options):
    sync = text_sync()

    result = run_pipeline(
        HASH_EMAIL,
        QA_SETTINGS,
        environment,
        ENV,
        sync,
        FakeSnapshotStore(),
        FixedClock(),
        **options,
    )

    assert result.succeeded
    assert "drop_tables_for_reload" not in [call for call, _ in sync.calls]
    assert RELOADED_CUSTOMERS not in result.steps[0].notes


def test_a_second_run_after_a_tightening_reload_reloads_nothing():
    store = text_store()
    run_pii_with(text_sync(), HASH_EMAIL, store)
    sync = text_sync()

    result = run_pii_with(sync, HASH_EMAIL, store)

    assert result.succeeded
    assert "drop_tables_for_reload" not in [call for call, _ in sync.calls]


def test_a_tightening_reload_skips_the_volume_anomaly_check():
    sync = text_sync(load_facts={"customers": healthy_load(5000)})
    baseline = FakeLoadBaselineReader({"customers": [20, 20, 20, 20, 20]})

    result = run_pii_with(sync, HASH_EMAIL, text_store(), load_baseline=baseline)

    assert result.succeeded
    volume = checks_of(result, "customers")[CheckName.VOLUME_ANOMALY]
    assert volume.status is CheckStatus.SKIPPED
    assert volume.message == "customers: volume_anomaly skipped — a pii change reloads this table"
    assert result.steps[0].notes == (RELOADED_CUSTOMERS,)


@pytest.mark.parametrize(
    ("recorded", "pii"),
    [({}, "{email: drop}"), ({"email": PiiTreatment.HASH}, "{email: drop}")],
    ids=["raw-to-drop", "hash-to-drop"],
)
def test_dropping_a_loaded_column_still_needs_a_record_before_any_reload(recorded, pii):
    store = text_store(recorded)
    sync = text_sync()

    halted = run_pii_with(sync, with_pii("customers", pii), store)

    assert halted.steps[0].error == (
        "Step customers: Breaking Change in customers: email dropped"
        " — add an accepted-change record for customers to the PR"
    )
    assert sync.reloaded == []
    accepted = text_sync()
    records = [record("r1", "customers", "email dropped")]
    assert run_pii_with(accepted, with_pii("customers", pii), store, records).succeeded
    assert accepted.reloaded == [("customers", ("customers",))]


def test_hashing_a_bigint_column_still_needs_a_record_before_any_reload():
    sync = RecordingSync()

    halted = run_pii_with(sync, with_pii("order_items", "{order_id: hash}"), baseline_store())

    assert halted.steps[1].error == (
        "Step orders: Breaking Change in order_items: order_id retyped (integer -> text)"
        " — add an accepted-change record for order_items to the PR"
    )
    assert sync.reloaded == []


def test_a_tightened_column_beside_an_unaccepted_change_fails_before_any_reload():
    store = text_store()
    store.shapes[CUSTOMERS_KEY] = TableShape({**TEXT_CUSTOMERS, "phone": "text"})
    sync = text_sync()

    halted = run_pii_with(sync, HASH_EMAIL, store)

    assert halted.steps[0].error == (
        "Step customers: Breaking Change in customers: phone dropped"
        " — add an accepted-change record for customers to the PR"
    )
    assert "drop_tables_for_reload" not in [call for call, _ in sync.calls]


STRING_DOC = {
    "_id": "objectid",
    "price": "decimal128",
    "email": "string",
    "items": [{"qty": "int64", "sku": "string"}],
}
STRING_ITEMS = {"orders__items": ChildLoadFacts(rows_written=2, duplicate_keys=0, null_keys=0)}


def mongo_pii(pii: str) -> str:
    return MONGO_PIPELINE.replace(
        "        columns: {price: decimal}\n",
        f"        columns: {{price: decimal}}\n        pii: {pii}\n",
    )


@pytest.mark.parametrize("pii", ["{email: hash}", "{orders__items.sku: hash}"])
def test_hashing_a_mongo_string_field_reloads_the_collection_once(pii):
    store = FakeSnapshotStore()
    mongo_step(store)(mongo_sync(STRING_DOC, STRING_DOC, child_load_facts=STRING_ITEMS))
    sync = mongo_sync(STRING_DOC, STRING_DOC, child_load_facts=STRING_ITEMS)

    outcome = mongo_step(store, pipeline=mongo_pii(pii))(sync)

    assert sync.reloaded == [("orders", ("orders",))]
    assert [call for call, _ in sync.calls] == [
        "preflight",
        "drop_tables_for_reload",
        "preflight",
        "sync",
    ]
    assert outcome.notes[-1] == "orders: reloaded from the Source because a pii change was accepted"
    again = mongo_sync(STRING_DOC, STRING_DOC, child_load_facts=STRING_ITEMS)
    mongo_step(store, pipeline=mongo_pii(pii))(again)
    assert again.reloaded == []


def test_a_mongo_child_table_saves_its_own_treatments():
    store = FakeSnapshotStore()

    mongo_step(store, pipeline=mongo_pii("{email: hash, orders__items.sku: hash}"))(
        mongo_sync(STRING_DOC, STRING_DOC, child_load_facts=STRING_ITEMS)
    )

    assert store.treatments[("shop", "docs", "orders")] == {"email": PiiTreatment.HASH}
    assert store.treatments[("shop", "docs", "orders__items")] == {"sku": PiiTreatment.HASH}


REDACT_EMAIL = with_pii("customers", "{email: {redact: [ticket, email]}}")


def run_redacting(sync, store, pattern="TCK-\\d+", **options):
    settings = f"pii_rules:\n  ticket: {{pattern: '{pattern}'}}\n" + PII_SETTINGS
    return run_pipeline(REDACT_EMAIL, settings, STAGE, ENV, sync, store, FixedClock(), **options)


def test_redacting_a_loaded_column_reloads_its_table_and_skips_the_volume_check():
    sync = text_sync(load_facts={"customers": healthy_load(5000)})
    baseline = FakeLoadBaselineReader({"customers": [20, 20, 20, 20, 20]})

    result = run_redacting(sync, text_store(), load_baseline=baseline)

    assert result.succeeded
    assert sync.reloaded == [("customers", ("customers",))]
    assert result.steps[0].notes == (RELOADED_CUSTOMERS,)
    volume = checks_of(result, "customers")[CheckName.VOLUME_ANOMALY]
    assert volume.message == "customers: volume_anomaly skipped — a pii change reloads this table"


def test_a_second_run_with_the_same_redaction_reloads_nothing():
    store = text_store()
    run_redacting(text_sync(), store)
    sync = text_sync()

    result = run_redacting(sync, store)

    assert result.succeeded
    assert sync.reloaded == []


def test_editing_a_used_rules_pattern_reloads_the_table_on_the_next_run():
    store = text_store()
    run_redacting(text_sync(), store)
    sync = text_sync()

    result = run_redacting(sync, store, pattern="TICKET-\\d+")

    assert result.succeeded
    assert sync.reloaded == [("customers", ("customers",))]


def test_removing_a_redaction_reloads_the_table():
    store = text_store()
    run_redacting(text_sync(), store)
    sync = text_sync()

    result = run_pii_with(sync, PIPELINE, store)

    assert result.succeeded
    assert sync.reloaded == [("customers", ("customers",))]
    assert store.treatments[CUSTOMERS_KEY] == {}


# Heavy Reads: reloads are judged again before they read, and a backfill is judged everywhere

BIG = HeavyFacts(rows=2_000_000, bytes=3_400_000_000, cursor_indexed=True)
UNAPPROVED_START = "{table}: heavy read of 2,000,000 rows, 3.4 GB"


def judging_into(monkeypatch, sync: RecordingSync) -> None:
    def judged(facts, kind, approval, limit=None):
        sync.events.append(("judge", kind))
        return judge_heavy_read(facts, kind, approval, limit)

    monkeypatch.setattr(heavy_reads_module, "judge_heavy_read", judged)


def heavy_note_of(notes: Sequence[str], table: str) -> str:
    [note] = [n for n in notes if n.startswith(UNAPPROVED_START.format(table=table))]
    return note


@pytest.mark.parametrize(
    ("reload", "cause", "kind"),
    [
        (
            lambda sync: run_pii_with(sync, DROP_EMAIL, baseline_store(), [EMAIL_DROPPED]),
            "reloaded whole because a pii change was accepted",
            ReadKind.RELOAD_PII_CLEANUP,
        ),
        (
            lambda sync: run_pii_with(sync, HASH_EMAIL, text_store()),
            "reloaded whole because a pii setting got stricter",
            ReadKind.RELOAD_PII_TIGHTENING,
        ),
        (
            lambda sync: run_redacting(sync, text_store()),
            "reloaded whole because its redaction changed",
            ReadKind.RELOAD_REDACTION_CHANGE,
        ),
    ],
    ids=["pii-cleanup", "pii-tightening", "redaction-change"],
)
def test_a_reloaded_table_is_judged_as_a_reload_before_it_is_read_again(
    monkeypatch, reload, cause, kind
):
    sync = text_sync(heavy={"customers": BIG})
    judging_into(monkeypatch, sync)

    result = reload(sync)

    assert result.succeeded
    assert sync.events[:8] == [
        ("heavy_facts", "customers"),
        ("judge", ReadKind.FULL_REFRESH),
        ("preflight", "customers"),
        ("judge", kind),
        ("drop_tables_for_reload", "customers"),
        ("preflight", "customers"),
        ("sync", "customers"),
        ("swap", "customers"),
    ]
    assert heavy_note_of(result.steps[0].notes, "customers").endswith(f"to the table ({cause})")


def test_a_collection_is_measured_before_its_documents_are_read(monkeypatch):
    sync = mongo_sync(heavy={"orders": BIG})
    judging_into(monkeypatch, sync)

    outcome = mongo_step(environment="stage")(sync)

    assert sync.events == [
        ("heavy_facts", "orders"),
        ("judge", ReadKind.FULL_REFRESH),
        ("preflight", "orders"),
        ("sync", "orders"),
        ("swap", "orders"),
    ]
    assert heavy_note_of(outcome.notes, "orders")


def test_a_failed_child_check_discards_the_heavy_collections_staging_copy():
    store = FakeSnapshotStore()
    loads = {"orders__items": ChildLoadFacts(rows_written=1, duplicate_keys=1, null_keys=0)}
    sync = mongo_sync(heavy={"orders": BIG}, child_load_facts=loads)

    with pytest.raises(CheckFailedError, match="orders__items: key_unique failed"):
        mongo_step(store, environment="stage")(sync)

    assert sync.events[-2:] == [("sync", "orders"), ("discard", "orders")]
    assert ("swap", "orders") not in sync.events
    assert sync.staged[-1] == ("discard", {"orders"})
    assert store.saves == []


def test_a_reloaded_collection_is_judged_again_before_its_second_read(monkeypatch):
    store = snapshots(orders__items={**ITEM_KEYS, "qty": "bigint"})
    sync = mongo_sync(heavy={"orders": BIG})
    judging_into(monkeypatch, sync)
    step = mongo_step(
        store, [items_record("qty retyped (bigint -> text)")], HASHED_ITEMS_QTY, "stage"
    )

    outcome = step(sync)

    assert sync.events == [
        ("heavy_facts", "orders"),
        ("judge", ReadKind.FULL_REFRESH),
        ("preflight", "orders"),
        ("judge", ReadKind.RELOAD_PII_CLEANUP),
        ("drop_tables_for_reload", "orders"),
        ("preflight", "orders"),
        ("sync", "orders"),
        ("swap", "orders"),
    ]
    assert heavy_note_of(outcome.notes, "orders").endswith(
        "(reloaded whole because a pii change was accepted)"
    )


REWOUND = HeavyFacts(rows=2_000_000, bytes=1, cursor_indexed=True, saved_cursor=True)


def run_backfill(sync: RecordingSync, environment: str):
    return run_pii_with(
        sync, PIPELINE, baseline_store(), environment=environment, backfill_table="orders"
    )


def test_an_unapproved_backfill_is_refused_as_a_backfill_in_dev():
    sync = RecordingSync(heavy={"orders": REWOUND})

    orders = run_backfill(sync, "dev").steps[1]

    assert orders.status is StepStatus.FAILED
    assert "orders: 2,000,000 rows and 1 bytes" in (orders.error or "")
    assert "(a backfill reads it again from the backfill start)" in (orders.error or "")
    assert orders_events(sync) == [("heavy_facts", "orders"), ("heavy_facts", "order_items")]


def test_an_unapproved_backfill_is_noted_as_a_backfill_in_stage():
    result = run_backfill(RecordingSync(heavy={"orders": REWOUND}), STAGE)

    assert result.succeeded
    orders = next(step for step in result.steps if step.name == "orders")
    assert orders.notes == (
        "orders: heavy read of 2,000,000 rows, 1 bytes (limit 1,000,000 rows or 1.0 GB) has no "
        "heavy: approval; add heavy: {reason: ..., approved_at_size: ...} to the table "
        "(a backfill reads it again from the backfill start)",
    )


SMALL_WINDOW = replace(REWOUND, cursor_match_rows=5)
UNUSABLE_INDEX = replace(REWOUND, cursor_indexed=False)
NO_USABLE_INDEX_NOTE = (
    "orders: cursor updated_at has no usable index on the Source; every Incremental run "
    "scans the whole table to find changed rows"
)


@pytest.mark.parametrize("environment", ["dev", STAGE])
def test_a_small_backfill_of_a_big_table_runs_while_its_window_can_be_counted(environment):
    result = run_backfill(RecordingSync(heavy={"orders": SMALL_WINDOW}), environment)

    assert result.succeeded
    assert result.steps[1].notes == ()


def test_a_small_backfill_of_a_big_table_without_a_usable_index_stops_in_dev():
    orders = run_backfill(RecordingSync(heavy={"orders": UNUSABLE_INDEX}), "dev").steps[1]

    assert orders.status is StepStatus.FAILED
    assert "it has no Heavy Approval" in (orders.error or "")


def test_a_small_backfill_of_a_big_table_without_a_usable_index_is_noted_in_stage():
    result = run_backfill(RecordingSync(heavy={"orders": UNUSABLE_INDEX}), STAGE)

    assert result.succeeded
    assert any("has no heavy: approval" in note for note in result.steps[1].notes)


@pytest.mark.parametrize("environment", ["dev", STAGE, "prod"])
def test_an_incremental_run_without_a_usable_index_is_noted_and_takes_no_slot(environment):
    sync = RecordingSync(heavy={"orders": UNUSABLE_INDEX})
    slot = RecordingHeavyReadSlot(events=sync.events)

    result = run_pii_with(
        sync, PIPELINE, baseline_store(), environment=environment, heavy_slot=holding(slot)
    )

    assert result.succeeded
    assert slot.count("enter") == 0
    assert result.steps[1].notes == (
        "orders: changed rows this run unknown; "
        "they are not counted without a usable index on the cursor",
        NO_USABLE_INDEX_NOTE,
    )


def holding(slot: RecordingHeavyReadSlot) -> HeavySlotAccess:
    return HeavySlotAccess(slot, 7200, lambda line: None, nullcontext)


def orders_events(sync: RecordingSync) -> list[tuple[str, str]]:
    kept = ("orders", "order_items", "enter", "exit")
    return [event for event in sync.events if event[1] in kept]


def test_a_table_heavy_only_as_a_reload_takes_the_slot_before_it_is_read_again():
    pipeline = add_pii(PIPELINE, "orders", "{note: drop}")
    orders_types = {**TABLE_TYPES["orders"], "note": "text"}
    store = baseline_store()
    store.shapes[("shop", "shop", "orders")] = TableShape(orders_types)
    few_changed = HeavyFacts(
        rows=2_000_000, bytes=1, cursor_indexed=True, saved_cursor=True, cursor_match_rows=5
    )
    sync = RecordingSync(
        source_facts={"orders": facts_with_types(orders_types)}, heavy={"orders": few_changed}
    )
    slot = RecordingHeavyReadSlot(events=sync.events)

    result = run_pii_with(
        sync, pipeline, store, [record("r1", "orders", "note dropped")], heavy_slot=holding(slot)
    )

    assert result.succeeded
    assert orders_events(sync) == [
        ("heavy_facts", "orders"),
        ("heavy_facts", "order_items"),
        ("preflight", "orders"),
        ("slot", "enter"),
        ("drop_tables_for_reload", "orders"),
        ("preflight", "orders"),
        ("sync", "orders"),
        ("swap", "orders"),
        ("slot", "exit"),
    ]


def test_a_step_holding_the_slot_from_the_start_does_not_take_it_again_for_a_reload():
    sync = text_sync(heavy={"customers": BIG})
    slot = RecordingHeavyReadSlot(events=sync.events)

    result = run_pii_with(sync, HASH_EMAIL, text_store(), heavy_slot=holding(slot))

    assert result.succeeded
    assert slot.count("enter") == slot.count("exit") == 1
    assert sync.events[:8] == [
        ("heavy_facts", "customers"),
        ("slot", "enter"),
        ("preflight", "customers"),
        ("drop_tables_for_reload", "customers"),
        ("preflight", "customers"),
        ("sync", "customers"),
        ("swap", "customers"),
        ("slot", "exit"),
    ]


def test_a_reloaded_collection_takes_the_slot_before_its_second_read():
    store = snapshots(orders__items={**ITEM_KEYS, "qty": "bigint"})
    slot = RecordingHeavyReadSlot()
    sync = mongo_sync(heavy={"orders": BIG})
    slot.events = sync.events
    retyped = [items_record("qty retyped (bigint -> text)")]
    step = replace(mongo_step(store, retyped, HASHED_ITEMS_QTY, "stage"), heavy_slot=holding(slot))

    step(sync)

    assert sync.events == [
        ("heavy_facts", "orders"),
        ("slot", "enter"),
        ("preflight", "orders"),
        ("drop_tables_for_reload", "orders"),
        ("preflight", "orders"),
        ("sync", "orders"),
        ("swap", "orders"),
        ("slot", "exit"),
    ]


# A read that is heavy only as a reload is refused before the Warehouse changes

FEW_CHANGED = replace(REWOUND, cursor_match_rows=5)
NOTED_ORDERS = {**TABLE_TYPES["orders"], "note": "text"}
OLD_DROPPED = record("r-old", "orders", "old dropped")


RELOAD_CAUSES = {
    "{note: drop}": "reloaded whole because a pii change was accepted",
    "{note: hash}": "reloaded whole because a pii setting got stricter",
    "{note: {redact: [email]}}": "reloaded whole because its redaction changed",
}
NOTE_DROPPED = record("r-note", "orders", "note dropped")


# A dev run never applies accepted-change records, so it can only reload without one.
@pytest.mark.parametrize(
    ("environment", "options", "pii", "with_dropped_column"),
    [
        *(("dev", {}, pii, False) for pii in list(RELOAD_CAUSES)[1:]),
        *(
            (environment, options, pii, with_dropped_column)
            for environment, options in (
                ("qa", {}),
                (BRANCH, {"branch": BranchRun(BRANCH, {}, 0)}),
            )
            for pii in RELOAD_CAUSES
            for with_dropped_column in (False, True)
        ),
    ],
)
def test_a_refused_reload_leaves_the_warehouse_as_it_was(
    environment, options, pii, with_dropped_column
):
    store = baseline_store()
    saved = {**NOTED_ORDERS, "old": "text"} if with_dropped_column else NOTED_ORDERS
    store.shapes[("shop", "shop", "orders")] = TableShape(saved)
    store.treatments[("shop", "shop", "orders")] = {}
    sync = RecordingSync(
        source_facts={"orders": facts_with_types(NOTED_ORDERS)}, heavy={"orders": FEW_CHANGED}
    )
    slot = RecordingHeavyReadSlot(events=sync.events)

    result = run_pii_with(
        sync,
        add_pii(PIPELINE, "orders", pii),
        store,
        [NOTE_DROPPED, OLD_DROPPED],
        environment,
        QA_SETTINGS,
        heavy_slot=holding(slot),
        **options,
    )

    orders = result.steps[1]
    assert orders.status is StepStatus.FAILED and not orders.retryable
    assert f"({RELOAD_CAUSES[pii]})" in (orders.error or "")
    assert orders_events(sync) == [
        ("heavy_facts", "orders"),
        ("heavy_facts", "order_items"),
        ("preflight", "orders"),
    ]
    assert sync.nullable == [] and sync.reloaded == []
    assert store.saves == [("shop", "shop", "customers")]
    assert store.shapes[("shop", "shop", "orders")] == TableShape(saved)
    assert result.steps[2].status is StepStatus.SKIPPED


def test_an_approved_reload_relaxes_dropped_columns_and_then_drops_the_table():
    store = baseline_store()
    store.shapes[("shop", "shop", "orders")] = TableShape({**NOTED_ORDERS, "old": "text"})
    store.treatments[("shop", "shop", "orders")] = {}
    sync = RecordingSync(
        source_facts={"orders": facts_with_types(NOTED_ORDERS)}, heavy={"orders": FEW_CHANGED}
    )
    pipeline = with_approval(add_pii(PIPELINE, "orders", "{note: hash}"), "orders")

    result = run_pii_with(sync, pipeline, store, [OLD_DROPPED], "qa", QA_SETTINGS)

    assert result.succeeded
    assert calls_of(sync, "orders") == [
        "preflight",
        "make_columns_nullable",
        "drop_tables_for_reload",
        "preflight",
        "sync",
    ]
    assert sync.nullable == [("orders", "orders", ("old",))]


def test_a_reload_that_never_gets_the_slot_leaves_the_warehouse_as_it_was():
    store = baseline_store()
    saved = TableShape({**NOTED_ORDERS, "old": "text"})
    store.shapes[("shop", "shop", "orders")] = saved
    store.treatments[("shop", "shop", "orders")] = {}
    sync = RecordingSync(
        source_facts={"orders": facts_with_types(NOTED_ORDERS)}, heavy={"orders": FEW_CHANGED}
    )
    slot = RecordingHeavyReadSlot(gives_up=True, events=sync.events)
    pipeline = with_approval(add_pii(PIPELINE, "orders", "{note: hash}"), "orders")

    result = run_pii_with(
        sync, pipeline, store, [OLD_DROPPED], "qa", QA_SETTINGS, heavy_slot=holding(slot)
    )

    orders = result.steps[1]
    assert orders.status is StepStatus.FAILED and not orders.retryable
    assert orders.error == (
        "Step orders: gave up waiting for the Heavy Read Slot to read orders after 2 hours; "
        "another heavy read held it the whole time"
    )
    assert slot.waits == [7200]
    assert orders_events(sync) == [
        ("heavy_facts", "orders"),
        ("heavy_facts", "order_items"),
        ("preflight", "orders"),
    ]
    assert calls_of(sync, "orders") == ["preflight"]
    assert sync.nullable == [] and sync.reloaded == []
    assert store.saves == [("shop", "shop", "customers")]
    assert store.shapes[("shop", "shop", "orders")] == saved


FAKER_TOKEN_SOURCE = (
    "      faker: {{type: airbyte, connector: source-faker, version: {version},"
    " config: {{count: 100, api_token_env: FAKER_TOKEN}}}}\n"
)
FAKER_PIPELINE = (
    "name: shop\nsteps:\n  - name: people\n    source: faker\n    tables:\n"
    "      - {name: customers, mode: full_refresh, primary_key: id}\n"
)


def faker_stage_settings(version: str = "7.2.4") -> str:
    stage = BRANCH_SETTINGS.split("  stage:")[1]
    with_faker = stage.replace(
        "    sources:",
        "    sources:\n" + FAKER_TOKEN_SOURCE.format(version=version).rstrip("\n"),
        1,
    )
    return BRANCH_SETTINGS.split("  stage:")[0] + "  stage:" + with_faker


def saved_faker_fingerprint(version: str = "7.2.4", token: str = COMMUNITY_TOKEN) -> str:
    store = FakeFingerprintStore()
    result = run_pipeline(
        FAKER_PIPELINE,
        faker_stage_settings(version),
        STAGE,
        {**BRANCH_ENV, "FAKER_TOKEN": token},
        RecordingSync(),
        FakeSnapshotStore(),
        FixedClock(),
        fingerprinting=StepFingerprinting(store, FakeProjectFiles()),
    )
    assert result.succeeded
    return store.fingerprints["shop"]["people"]


def test_a_stage_run_saves_a_community_steps_fingerprint_with_stages_source_settings():
    settings = load_project_settings(faker_stage_settings())
    [(_, expected)] = current_fingerprints(
        load_pipeline(FAKER_PIPELINE).steps,
        FakeProjectFiles(),
        BUILTIN_RULES,
        settings.environments[STAGE].sources,
    )

    assert saved_faker_fingerprint() == expected
    assert saved_faker_fingerprint(version="7.2.5") != expected


def test_a_new_secret_value_behind_the_same_reference_keeps_the_saved_fingerprint():
    assert saved_faker_fingerprint(token="a-rotated-token") == saved_faker_fingerprint()


def community_connection(**settings: object) -> CommunitySourceConnection:
    return CommunitySourceConnection.model_validate(
        {
            "type": "airbyte",
            "connector": "source-faker",
            "version": "7.2.4",
            "config": {"count": 100, "api_token_env": "FAKER_TOKEN"},
            **settings,
        }
    )


def manifest_connection(manifest: str) -> CommunitySourceConnection:
    return CommunitySourceConnection.model_validate(
        {"type": "airbyte", "manifest": manifest, "version": "6.48.0"}
    )


def faker_fingerprint(connection: SourceConnection, files: FakeProjectFiles | None = None) -> str:
    [(_, fingerprint)] = current_fingerprints(
        load_pipeline(FAKER_PIPELINE).steps,
        files or FakeProjectFiles(),
        BUILTIN_RULES,
        {"faker": connection},
    )
    return fingerprint


@pytest.mark.parametrize(
    "change",
    [
        {"version": "7.2.5"},
        {"config": {"count": 200, "api_token_env": "FAKER_TOKEN"}},
        {"config": {"count": 100, "api_token_env": "OTHER_TOKEN"}},
    ],
)
def test_a_community_setting_change_changes_its_sync_steps_fingerprint(change):
    assert faker_fingerprint(community_connection(**change)) != faker_fingerprint(
        community_connection()
    )


def test_a_community_step_without_its_source_in_the_mapping_keeps_its_plain_fingerprint():
    steps = load_pipeline(FAKER_PIPELINE).steps

    assert current_fingerprints(steps, FakeProjectFiles(), BUILTIN_RULES, {}) == (
        current_fingerprints(steps, FakeProjectFiles(), BUILTIN_RULES)
    )


def test_postgres_and_mongo_steps_keep_their_fingerprints_with_the_sources_given():
    pipeline = load_pipeline(
        "name: shop\nsteps:\n"
        "  - name: customers\n    source: shop\n    tables:\n"
        "      - {name: customers, mode: full_refresh, primary_key: id}\n"
        "  - name: events\n    source: events\n    tables:\n"
        "      - {name: events, mode: full_refresh, primary_key: _id}\n"
    )
    sources: dict[str, SourceConnection] = {
        "shop": PostgresConnection.model_validate(
            {
                "type": "postgres",
                "host": "localhost",
                "port": 5432,
                "database": "shop",
                "user": "shop",
                "password_env": "SHOP_DB_PASSWORD",
            }
        ),
        "events": MongoDbConnection.model_validate(
            {"type": "mongodb", "connection_string_env": "EVENTS_URL", "database": "events"}
        ),
    }

    assert current_fingerprints(pipeline.steps, FakeProjectFiles(), BUILTIN_RULES, sources) == (
        current_fingerprints(pipeline.steps, FakeProjectFiles(), BUILTIN_RULES)
    )


MANIFEST = "connectors/api.yaml"


def manifest_files(content: bytes = b"version: 1\n") -> FakeProjectFiles:
    return FakeProjectFiles({MANIFEST: {"api.yaml": content}})


def test_only_the_manifest_file_is_read_and_keyed_by_its_project_path(monkeypatch):
    files = manifest_files()
    seen: list[Mapping[str, bytes]] = []

    def recording(step_json, step_files, rules=None, source_json=None):
        seen.append(dict(step_files))
        return "digest"

    monkeypatch.setattr(run_pipeline_module, "step_fingerprint", recording)
    faker_fingerprint(manifest_connection(MANIFEST), files)

    assert files.reads == [MANIFEST]
    assert seen == [{MANIFEST: b"version: 1\n"}]


def test_a_one_byte_manifest_edit_changes_the_fingerprint():
    connection = manifest_connection(MANIFEST)

    assert faker_fingerprint(connection, manifest_files(b"version: 2\n")) != faker_fingerprint(
        connection, manifest_files()
    )


def test_a_root_level_manifest_reads_only_that_file():
    files = FakeProjectFiles({"api.yaml": {"api.yaml": b"version: 1\n"}})

    faker_fingerprint(manifest_connection("api.yaml"), files)

    assert files.reads == ["api.yaml"]


def test_a_manifest_missing_from_the_project_is_a_project_read_error_naming_it():
    with pytest.raises(ProjectReadError, match="connectors/api.yaml"):
        faker_fingerprint(manifest_connection(MANIFEST), FakeProjectFiles())


# Community Steps take the same pii reload path as SQL Steps

COMMUNITY_PII_SETTINGS = PII_SETTINGS.replace(
    "    sources:\n",
    "    sources:\n      faker: {type: airbyte, connector: source-faker, version: 7.2.4}\n",
)
FAKER_CUSTOMERS = ("shop", "faker", "customers")
NUMBER_CUSTOMERS = {"id": "integer", "amount": "bigint"}
UNJUDGED = HeavyFacts(not_judged=True)


def faker_pii_pipeline(pii: str | None = None, name: str = "customers") -> str:
    table = f"      - name: {name}\n        mode: full_refresh\n        primary_key: id\n"
    if pii is not None:
        table += f"        pii: {pii}\n"
    return "name: shop\nsteps:\n  - name: people\n    source: faker\n    tables:\n" + table


def community_store(shape=TEXT_CUSTOMERS, recorded=None, *, has_record=True) -> FakeSnapshotStore:
    store = FakeSnapshotStore()
    store.shapes[FAKER_CUSTOMERS] = TableShape(shape)
    if has_record:
        store.treatments[FAKER_CUSTOMERS] = recorded or {}
    return store


def community_sync(types=TEXT_CUSTOMERS, **fields) -> RecordingSync:
    return RecordingSync(
        source_facts={"customers": facts_with_types(types)},
        heavy={"customers": UNJUDGED},
        **fields,
    )


def run_community(sync, pii, store, records=(), environment=STAGE, **options):
    return run_pii_with(
        sync,
        faker_pii_pipeline(pii),
        store,
        records,
        environment,
        settings=COMMUNITY_PII_SETTINGS,
        **options,
    )


def test_hashing_a_community_text_column_drops_the_table_before_reading_it_again():
    store = community_store()
    sync = community_sync()

    result = run_community(sync, "{email: hash}", store)

    assert result.succeeded
    assert sync.events == [
        ("heavy_facts", "customers"),
        ("preflight", "people"),
        ("drop_tables_for_reload", "people"),
        ("preflight", "people"),
        ("sync", "people"),
    ]
    assert sync.reloaded == [("people", ("customers",))]
    assert result.steps[0].notes == (RELOADED_CUSTOMERS,)
    assert store.treatments[FAKER_CUSTOMERS] == {"email": PiiTreatment.HASH}
    assert store.saved_record_ids == {}


def test_changing_a_community_columns_redaction_reloads_it_without_a_record():
    store = community_store()
    run_community(community_sync(), "{email: {redact: [email]}}", store)
    sync = community_sync()

    result = run_community(sync, "{email: {redact: [email, phone]}}", store)

    assert result.succeeded
    assert sync.reloaded == [("people", ("customers",))]
    assert result.steps[0].notes == (RELOADED_CUSTOMERS,)


@pytest.mark.parametrize(
    ("recorded", "pii"),
    [({"email": PiiTreatment.HASH}, "{email: keep}"), ({"email": PiiTreatment.HASH}, None)],
    ids=["hash-to-keep", "hash-removed"],
)
def test_loosening_a_community_column_never_reloads(recorded, pii):
    sync = community_sync()

    result = run_community(sync, pii, community_store(recorded=recorded))

    assert result.succeeded
    assert sync.reloaded == []
    assert RELOADED_CUSTOMERS not in result.steps[0].notes


def test_a_community_snapshot_saved_without_pii_counts_as_no_treatment_and_reloads():
    store = community_store(has_record=False)
    sync = community_sync()

    result = run_community(sync, "{email: hash}", store)

    assert result.succeeded
    assert sync.reloaded == [("people", ("customers",))]
    assert store.treatments[FAKER_CUSTOMERS] == {"email": PiiTreatment.HASH}


def test_hashing_a_loaded_community_number_halts_until_a_record_then_reloads_in_place():
    store = community_store(NUMBER_CUSTOMERS)

    halted = run_community(community_sync(NUMBER_CUSTOMERS), "{amount: hash}", store)

    assert halted.steps[0].error == (
        "Step people: Breaking Change in customers: amount retyped (bigint -> text)"
        " — add an accepted-change record for customers to the PR"
    )
    assert store.shapes[FAKER_CUSTOMERS] == TableShape(NUMBER_CUSTOMERS)
    sync = community_sync(NUMBER_CUSTOMERS)
    accepted = run_community(
        sync,
        "{amount: hash}",
        store,
        [record("r1", "customers", "amount retyped (bigint -> text)")],
    )

    assert accepted.succeeded
    assert calls_of(sync, "people") == [
        "preflight",
        "drop_tables_for_reload",
        "preflight",
        "sync",
    ]
    assert accepted.steps[0].notes == (
        "Applied accepted-change record r1 in stage",
        RELOADED_CUSTOMERS,
    )
    assert store.shapes[FAKER_CUSTOMERS] == TableShape({"id": "integer", "amount": "text"})


def test_a_community_pii_reload_is_quiet_unslotted_and_unstaged(monkeypatch):
    sync = community_sync()
    judging_into(monkeypatch, sync)
    slot = RecordingHeavyReadSlot(events=sync.events)

    result = run_community(sync, "{email: hash}", community_store(), heavy_slot=holding(slot))

    assert result.succeeded
    assert ("judge", ReadKind.RELOAD_PII_TIGHTENING) in sync.events
    assert slot.count("enter") == 0
    assert all(not staged for _, staged in sync.staged)
    assert ("swap", "people") not in sync.events
    assert result.steps[0].notes == (RELOADED_CUSTOMERS,)


def test_a_pii_edit_changes_only_the_community_steps_fingerprint():
    sources = load_project_settings(COMMUNITY_PII_SETTINGS).environments[STAGE].sources
    shop_step = "  - name: orders\n    source: shop\n    tables:\n" + (
        "      - {name: orders, mode: full_refresh, primary_key: id}\n"
    )

    def fingerprints(pii: str | None) -> dict[str, str]:
        steps = load_pipeline(faker_pii_pipeline(pii) + shop_step).steps
        return dict(current_fingerprints(steps, FakeProjectFiles(), BUILTIN_RULES, sources))

    before, after = fingerprints(None), fingerprints("{email: hash}")

    assert before["people"] != after["people"]
    assert before["orders"] == after["orders"]


@pytest.mark.parametrize(("pii", "first"), [("{email: keep}", 0), ("{email: hash}", 1)])
def test_a_branch_re_syncs_a_community_step_with_a_keep_column(pii, first):
    sources = load_project_settings(COMMUNITY_PII_SETTINGS).environments[STAGE].sources
    pipeline_text = faker_pii_pipeline(pii) + "  - {name: build, type: transform, project: dbt}\n"
    files = dbt_files(PARAMETERIZED_SOURCES.replace(b"shop", b"faker"))
    steps = load_pipeline(pipeline_text).steps
    current = dict(current_fingerprints(steps, files, BUILTIN_RULES, sources))
    store = FakeFingerprintStore({"shop": {**current, "build": "old"}})

    branch = plan_branch_run(
        pipeline_text, BRANCH, StepFingerprinting(store, files), BUILTIN_RULES, sources
    )

    assert branch.first_changed == first


# An accepted Community primary-key retype reloads the table so the key gets the new type

BIGINT_KEY = {"id": "bigint", "email": "text"}
TEXT_KEY = {"id": "text", "email": "text"}
KEY_RETYPED = "id retyped (bigint -> text)"
EMAIL_HINT = "Columns that look like personal data have no pii: setting: customers.email"
ABORTED_NOTE = "Dropped an unfinished load: its table is reloaded from the Source"
KEY_RELOADED = (
    "customers: reloaded from the Source because its primary key was retyped (bigint -> text)"
)


def test_an_accepted_community_key_retype_reloads_the_table_and_saves_the_new_key_type():
    store = community_store(BIGINT_KEY)
    sync = community_sync(TEXT_KEY, reload_notes=(ABORTED_NOTE,))

    result = run_community(sync, None, store, [record("r1", "customers", KEY_RETYPED)])

    assert result.succeeded
    assert sync.events == [
        ("heavy_facts", "customers"),
        ("preflight", "people"),
        ("drop_tables_for_reload", "people"),
        ("preflight", "people"),
        ("sync", "people"),
    ]
    assert sync.reloaded == [("people", ("customers",))]
    assert result.steps[0].notes == (
        EMAIL_HINT,
        "Applied accepted-change record r1 in stage",
        KEY_RELOADED,
        ABORTED_NOTE,
    )
    assert store.shapes[FAKER_CUSTOMERS] == TableShape(TEXT_KEY)
    assert store.saved_record_ids == {FAKER_CUSTOMERS: ("r1",)}


def test_a_branch_applying_a_community_key_retype_record_reloads_the_table():
    sync = community_sync(TEXT_KEY)

    result = run_community(
        sync,
        None,
        community_store(BIGINT_KEY),
        [record("r1", "customers", KEY_RETYPED)],
        BRANCH,
        branch=BranchRun(BRANCH, {}, 0),
    )

    assert result.succeeded
    assert sync.reloaded == [("people", ("customers",))]
    assert result.steps[0].notes == (
        EMAIL_HINT,
        f"Applied accepted-change record r1 in {BRANCH}",
        KEY_RELOADED,
    )


def test_an_accepted_community_retype_of_another_column_never_reloads():
    sync = community_sync({"id": "integer", "email": "bigint"})

    result = run_community(
        sync,
        None,
        community_store(),
        [record("r1", "customers", "email retyped (text -> bigint)")],
    )

    assert result.succeeded
    assert "drop_tables_for_reload" not in [call for call, _ in sync.calls]
    assert result.steps[0].notes == (EMAIL_HINT, "Applied accepted-change record r1 in stage")


def test_an_accepted_sql_key_retype_never_reloads():
    store = baseline_store()
    sync = RecordingSync(
        source_facts={"customers": facts_with_types({**TABLE_TYPES["customers"], "id": "text"})}
    )

    accepted = record("r1", "customers", "id retyped (integer -> text)")

    result = run_with_records(sync, store, [accepted])

    assert result.succeeded
    assert "drop_tables_for_reload" not in [call for call, _ in sync.calls]
    assert result.steps[0].notes == (EMAIL_HINT, "Applied accepted-change record r1 in stage")


def test_an_accepted_mongo_key_retype_never_reloads():
    store = snapshots(orders={"_id": "bigint"}, orders__items={**ITEM_KEYS, "qty": "bigint"})
    accepted = AcceptedChangeRecord(
        "r1", "shop", "orders", (parse_change("_id retyped (bigint -> text)"),)
    )
    sync = mongo_sync()

    outcome = mongo_step(store, [accepted], environment="stage")(sync)

    assert "drop_tables_for_reload" not in [call for call, _ in sync.calls]
    assert outcome.notes == ("Applied accepted-change record r1 in stage",)


def test_a_key_retype_beside_a_pii_change_drops_the_table_once_with_both_notes():
    sync = community_sync(TEXT_KEY)

    result = run_community(
        sync, "{email: hash}", community_store(BIGINT_KEY), [record("r1", "customers", KEY_RETYPED)]
    )

    assert result.succeeded
    assert sync.reloaded == [("people", ("customers",))]
    assert result.steps[0].notes == (
        "Applied accepted-change record r1 in stage",
        RELOADED_CUSTOMERS,
        KEY_RELOADED,
    )


def test_a_key_retype_reload_skips_the_volume_check_naming_the_key_retype():
    sync = community_sync(TEXT_KEY, load_facts={"customers": healthy_load(5000)})
    baseline = FakeLoadBaselineReader({"customers": [20, 20, 20, 20, 20]})

    result = run_community(
        sync,
        None,
        community_store(BIGINT_KEY),
        [record("r1", "customers", KEY_RETYPED)],
        load_baseline=baseline,
    )

    volume = checks_of(result, "customers")[CheckName.VOLUME_ANOMALY]
    assert volume.status is CheckStatus.SKIPPED
    assert volume.message == (
        "customers: volume_anomaly skipped — its primary-key retype reloads this table"
    )


def test_a_failed_read_after_a_key_retype_drop_fails_the_step_and_saves_no_snapshot():
    store = community_store(BIGINT_KEY)
    sync = community_sync(TEXT_KEY, fail_sync_of={"people": SyncFailedError("load failed")})

    result = run_community(sync, None, store, [record("r1", "customers", KEY_RETYPED)])

    assert statuses(result)[0] == ("people", StepStatus.FAILED)
    assert sync.reloaded == [("people", ("customers",))]
    assert store.shapes[FAKER_CUSTOMERS] == TableShape(BIGINT_KEY)
    assert store.saved_record_ids == {}


# Heavy Reads after a Warehouse Switch name the change

SWITCHED_BIG = replace(BIG, warehouse_switched=True)
SWITCH_REFUSAL = (
    "Step customers: Heavy Read refused. Once a person agrees to the read, put the heavy: line "
    "shown on the table in its Pipeline:\n"
    "  customers: 2,000,000 rows and 3.4 GB, limit 1,000,000 rows or 1.0 GB "
    "(reloaded whole because the Warehouse changed); it has no Heavy Approval; "
    "add: heavy: {reason: <why it may be read whole>, approved_at_size: 2000000 rows}"
)
OUTSIDE_STAGE_AND_PROD = pytest.mark.parametrize(
    ("environment", "is_branch"),
    [("dev", False), ("br_feat", True), ("qa", False)],
    ids=["dev", "branch", "other-name"],
)


def customers_step(
    environment: str, is_branch: bool = False, pipeline: str = PIPELINE
) -> PlannedStep:
    return PlannedStep(
        load_pipeline(pipeline).steps[0],  # type: ignore[arg-type]
        ResolvedConnection("h", 1, "d", "u", "p"),
        ResolvedConnection("h", 1, "d", "u", "w"),
        "shop",
        FakeSnapshotStore(),
        FixedClock(),
        environment,
        is_branch=is_branch,
    )


@OUTSIDE_STAGE_AND_PROD
def test_an_unapproved_switched_read_is_refused_at_step_start_naming_the_switch(
    environment, is_branch
):
    sync = RecordingSync(heavy={"customers": SWITCHED_BIG})

    with pytest.raises(HeavyReadStopError) as raised:
        customers_step(environment, is_branch)(sync)

    assert str(raised.value) == SWITCH_REFUSAL
    assert sync.events == [("heavy_facts", "customers")]


@OUTSIDE_STAGE_AND_PROD
def test_a_stale_switched_approval_is_refused_naming_the_switch(environment, is_branch):
    sync = RecordingSync(heavy={"customers": SWITCHED_BIG})
    stale = with_approval(PIPELINE, "customers", size="5 rows")

    with pytest.raises(HeavyReadStopError) as raised:
        customers_step(environment, is_branch, stale)(sync)

    assert "(reloaded whole because the Warehouse changed); it has a Stale Approval" in str(
        raised.value
    )
    assert sync.events == [("heavy_facts", "customers")]


@OUTSIDE_STAGE_AND_PROD
def test_an_approved_switched_read_runs(environment, is_branch):
    sync = RecordingSync(heavy={"customers": SWITCHED_BIG})

    outcome = customers_step(environment, is_branch, with_approval(PIPELINE, "customers"))(sync)

    assert ("sync", "customers") in sync.events
    assert not any("heavy" in note for note in outcome.notes)


@pytest.mark.parametrize("environment", ["stage", "prod"])
def test_stage_and_prod_report_the_switched_read_and_go_on(environment):
    reported: list[tuple[str, ReadKind]] = []

    def report(pipeline, name, step, reads) -> None:
        reported.extend((read.table, read.verdict.kind) for read in reads)

    sync = RecordingSync(heavy={"customers": SWITCHED_BIG})
    step = replace(customers_step(environment), on_unapproved_reads=report)

    step(sync)

    assert reported == [("customers", ReadKind.RELOAD_WAREHOUSE_SWITCH)]
    assert ("sync", "customers") in sync.events


def test_a_retry_after_a_switched_load_failed_is_still_refused_without_the_switch_reason():
    sync = RecordingSync(heavy={"customers": BIG})

    with pytest.raises(HeavyReadStopError) as raised:
        customers_step("dev")(sync)

    assert str(raised.value) == SWITCH_REFUSAL.replace(
        " (reloaded whole because the Warehouse changed)", ""
    )
