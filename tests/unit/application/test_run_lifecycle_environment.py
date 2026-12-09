from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest
from fakes import (
    ENV,
    NOW,
    PIPELINE,
    SETTINGS,
    FakeDeployStateStore,
    FakeEnvironmentWarehouse,
    FakeLoadBaselineReader,
    FakeLoadHistory,
    FakeLocks,
    FakeTelemetry,
    FixedClock,
)
from run_lifecycle_fakes import FakeProjectSource, NoticeRecorder, run_context

from adops.application import run_lifecycle
from adops.application.environment_warehouse import Opener, SyncRewind
from adops.application.pii_plan import NO_SALT_SETTING, PiiPlan
from adops.application.ports import (
    LOADED,
    ProjectReadError,
    RunResult,
    StepStatus,
    WarehouseLocked,
    WarehouseUnreachable,
)
from adops.application.run_lifecycle import run_in_environment, sees_own_environment_only
from adops.application.run_pipeline import InOrderOrchestrator, RunPlan, Sync, current_fingerprints
from adops.application.secrets import MissingSecretError
from adops.domain.deploy_rerun import DeployState, settings_marker
from adops.domain.errors import PipelineValidationError
from adops.domain.loader import load_pipeline, load_project_settings
from adops.domain.pii import PiiTreatment
from adops.domain.redaction import BUILTIN_RULES

PROD = "prod"
PROD_SECRET = "s3cr3t-prod-warehouse-sentinel"
PROD_SETTINGS = SETTINGS.replace(
    "    sources: {}\n",
    "    sources:\n"
    "      shop:\n"
    "        type: postgres\n"
    "        host: shop.internal\n"
    "        port: 5432\n"
    "        database: shop\n"
    "        user: shop\n"
    "        password_env: SHOP_DB_PASSWORD\n",
)
PROD_ENV = {**ENV, "PROD_WAREHOUSE_PASSWORD": PROD_SECRET}
SWITCH_LINE = "Warehouse changed for dev: old dlt state kept at .adops/dlt/dev.moved-x"
STEPS = ["customers", "orders", "products"]
SCHEDULED = PIPELINE.replace("name: shop\n", "name: shop\nschedule: daily at 06:00\n")


@dataclass
class MarkingOrchestrator:
    """Marks where the Steps run relative to the fake lock's entry and exit."""

    locks: FakeLocks
    error: Exception | None = None
    plans: list[RunPlan] = field(default_factory=list)

    def execute(self, plan: RunPlan, sync: Sync) -> RunResult:
        self.locks.mark("work")
        self.plans.append(plan)
        if self.error is not None:
            raise self.error
        return InOrderOrchestrator().execute(plan, sync)


@dataclass
class MarkingLoadHistory(FakeLoadHistory):
    locks: FakeLocks = field(default_factory=FakeLocks)

    def record(self, records) -> None:
        self.locks.mark("record loads")
        super().record(records)


@dataclass
class MarkingDeployStateStore(FakeDeployStateStore):
    locks: FakeLocks = field(default_factory=FakeLocks)

    def load(self) -> DeployState:
        self.locks.mark("plan")
        return super().load()


def statuses(result: RunResult) -> list[tuple[str, StepStatus]]:
    return [(step.name, step.status) for step in result.steps]


@pytest.fixture
def locks() -> FakeLocks:
    return FakeLocks()


@pytest.fixture
def warehouse(locks) -> FakeEnvironmentWarehouse:
    return FakeEnvironmentWarehouse(locks=locks)


@pytest.fixture
def prod(locks) -> FakeEnvironmentWarehouse:
    return FakeEnvironmentWarehouse(environment=PROD, locks=locks)


def prod_source(**options) -> FakeProjectSource:
    return FakeProjectSource(settings=PROD_SETTINGS, variables=dict(PROD_ENV), **options)


# Read, lock, run: the order of a run in a named Environment


def test_a_run_holds_the_lock_around_its_steps(warehouse, locks):
    orchestrator = MarkingOrchestrator(locks)

    result = run_in_environment(run_context(warehouse, orchestrator=orchestrator), "shop", "dev")

    assert result.succeeded
    assert statuses(result) == [(step, StepStatus.PASSED) for step in STEPS]
    assert locks.events == [("enter", "dev"), ("work",), ("exit", "dev")]
    assert locks.pipelines == ["shop"]


def test_a_failing_run_still_releases_the_lock(warehouse, locks):
    orchestrator = MarkingOrchestrator(locks, error=RuntimeError("boom"))

    with pytest.raises(RuntimeError, match="boom"):
        run_in_environment(run_context(warehouse, orchestrator=orchestrator), "shop", "dev")

    assert locks.events == [("enter", "dev"), ("work",), ("exit", "dev")]


def test_a_missing_pipeline_file_is_refused_before_the_lock(warehouse, locks):
    context = run_context(warehouse, source=FakeProjectSource(pipelines={}))

    with pytest.raises(ProjectReadError, match=r"pipelines/shop\.yaml: file not found"):
        run_in_environment(context, "shop", "dev")

    assert locks.timeouts == [] and locks.events == []


def test_a_missing_settings_file_is_refused_before_the_warehouse_opens(warehouse, locks):
    class NoSettings(FakeProjectSource):
        def settings_text(self) -> str:
            raise ProjectReadError("adops.yaml: file not found")

    context = run_context(warehouse, source=NoSettings())

    with pytest.raises(ProjectReadError, match=r"adops\.yaml: file not found"):
        run_in_environment(context, "shop", "dev")

    assert context.open_warehouse.openings == [] and locks.timeouts == []


def test_records_are_loaded_inside_the_lock(warehouse, locks):
    context = run_context(warehouse, source=FakeProjectSource(locks=locks))

    assert run_in_environment(context, "shop", "dev").succeeded

    assert locks.events == [("enter", "dev"), ("records",), ("exit", "dev")]


def test_the_runs_wait_for_the_lock_is_the_one_its_adapter_chose(warehouse, locks):
    assert run_in_environment(run_context(warehouse, lock_timeout=7), "shop", "dev").succeeded

    assert locks.timeouts == [7]


def test_a_refused_lock_raises_before_any_step_runs(warehouse, locks):
    locks.error = WarehouseLocked("dev", 7)
    notice = NoticeRecorder()

    with pytest.raises(WarehouseLocked):
        run_in_environment(run_context(warehouse, notice=notice), "shop", "dev")

    assert warehouse.sync.calls == [] and notice.lines == []


def test_an_unreachable_warehouse_fails_the_first_step_retryably_without_a_notice(warehouse, locks):
    locks.error = WarehouseUnreachable()
    warehouse.state_folder_message = SWITCH_LINE
    notice = NoticeRecorder()

    result = run_in_environment(run_context(warehouse, notice=notice), "shop", "dev")

    assert statuses(result) == [
        ("customers", StepStatus.FAILED),
        ("orders", StepStatus.SKIPPED),
        ("products", StepStatus.SKIPPED),
    ]
    assert result.steps[0].error == "Pipeline shop, Step customers: Warehouse is unreachable"
    assert result.retryable
    assert warehouse.sync.calls == [] and notice.lines == []


# The State Folder notice


def test_the_state_folder_line_is_given_once_after_the_lock_and_before_the_first_step(
    warehouse, locks
):
    warehouse.state_folder_message = SWITCH_LINE
    notice = NoticeRecorder(locks)
    orchestrator = MarkingOrchestrator(locks)
    context = run_context(warehouse, notice=notice, orchestrator=orchestrator)

    assert run_in_environment(context, "shop", "dev").succeeded

    assert notice.lines == [SWITCH_LINE]
    assert locks.events == [("enter", "dev"), ("notice",), ("work",), ("exit", "dev")]


def test_no_state_folder_line_means_no_notice(warehouse):
    notice = NoticeRecorder()

    assert run_in_environment(run_context(warehouse, notice=notice), "shop", "dev").succeeded

    assert notice.lines == []


# What the run is given


def test_the_run_uses_the_contexts_clock_and_orchestrator(prod, locks):
    prod.load_history = FakeLoadHistory()
    clock = FixedClock()
    orchestrator = MarkingOrchestrator(locks)
    context = run_context(prod, source=prod_source(), clock=clock, orchestrator=orchestrator)

    assert run_in_environment(context, "shop", PROD).succeeded

    assert len(orchestrator.plans) == 1 and clock.reads > 0
    assert {record.started_at for record in prod.load_history.records} == {NOW}


def test_the_warehouse_opens_for_the_runs_environment_and_opener(warehouse):
    context = run_context(warehouse)

    run_in_environment(context, "shop", "dev", opener=Opener.SERVER)

    [(environment, branch, opener, _)] = context.open_warehouse.openings
    assert (environment, branch, opener) == ("dev", None, Opener.SERVER)


def test_an_assistants_run_sees_only_its_own_environments_secrets(warehouse, monkeypatch):
    seen: list[dict[str, str]] = []
    real = run_lifecycle.run_pipeline

    def capture(*args, **options):
        seen.append(dict(args[3]))
        return real(*args, **options)

    monkeypatch.setattr(run_lifecycle, "run_pipeline", capture)
    people = run_context(warehouse, source=prod_source())
    assistants = run_context(warehouse, source=prod_source())

    run_in_environment(people, "shop", "dev", opener=Opener.PERSON)
    run_in_environment(assistants, "shop", "dev", opener=Opener.ASSISTANT)

    person, assistant = seen
    assert person["PROD_WAREHOUSE_PASSWORD"] == PROD_SECRET
    assert "PROD_WAREHOUSE_PASSWORD" not in assistant
    assert assistant["SHOP_DB_PASSWORD"] == ENV["SHOP_DB_PASSWORD"]
    [(*_, opened_env)] = assistants.open_warehouse.openings
    assert "PROD_WAREHOUSE_PASSWORD" not in opened_env


@pytest.mark.parametrize(
    ("opener", "filtered"),
    [(Opener.ASSISTANT, True), (Opener.PERSON, False), (Opener.SERVER, False)],
)
def test_only_the_assistant_sees_just_its_own_environment(opener, filtered):
    assert sees_own_environment_only(opener) is filtered


def test_resume_from_starts_at_that_step(warehouse):
    context = run_context(warehouse)

    result = run_in_environment(context, "shop", "dev", resume_from="orders")

    assert statuses(result) == [
        ("customers", StepStatus.PASSED_EARLIER),
        ("orders", StepStatus.PASSED),
        ("products", StepStatus.PASSED),
    ]


# Load Records


def test_a_prod_run_records_its_loads_inside_the_lock_and_hands_them_to_telemetry(prod, locks):
    prod.load_history = MarkingLoadHistory(locks=locks)
    telemetry = FakeTelemetry()
    orchestrator = MarkingOrchestrator(locks)
    context = run_context(prod, source=prod_source(), orchestrator=orchestrator)

    assert run_in_environment(context, "shop", PROD, telemetry=telemetry).succeeded

    assert locks.events == [("enter", PROD), ("work",), ("record loads",), ("exit", PROD)]
    records = prod.load_history.records
    assert [(r.step, r.table, r.outcome) for r in records] == [
        ("customers", "customers", LOADED),
        ("orders", "orders", LOADED),
        ("orders", "order_items", LOADED),
        ("products", "products", LOADED),
    ]
    assert {r.environment for r in records} == {PROD}
    assert telemetry.exports == [tuple(records)]


def test_a_run_without_load_history_records_nothing(warehouse):
    telemetry = FakeTelemetry()

    assert run_in_environment(run_context(warehouse), "shop", "dev", telemetry=telemetry).succeeded

    assert telemetry.exports == []


def test_a_prod_run_judges_volumes_against_its_own_load_history(prod):
    prod.load_history = FakeLoadHistory()
    prod.load_baseline = FakeLoadBaselineReader()

    assert run_in_environment(run_context(prod, source=prod_source()), "shop", PROD).succeeded

    assert [read[2] for read in prod.load_baseline.reads] == [
        "customers",
        "orders",
        "order_items",
        "products",
    ]


def test_a_rewound_run_reloads_its_table_as_a_backfill(prod):
    prod.load_history = FakeLoadHistory()
    rewind = SyncRewind("orders", datetime(2026, 3, 1, tzinfo=UTC))
    context = run_context(prod, source=prod_source())

    assert run_in_environment(context, "shop", PROD, rewind=rewind).succeeded

    assert prod.sync_calls == [("shop", rewind)]
    assert {(r.table, r.backfill) for r in prod.load_history.records} == {
        ("customers", False),
        ("orders", True),
        ("order_items", False),
        ("products", False),
    }


def test_a_run_without_a_rewind_syncs_every_table_plainly(warehouse):
    assert run_in_environment(run_context(warehouse), "shop", "dev").succeeded

    assert warehouse.sync_calls == [("shop", None)]


# Changed-only deploys


def deployed(prod: FakeEnvironmentWarehouse, store: FakeDeployStateStore) -> None:
    marker = settings_marker(load_project_settings(PROD_SETTINGS), PROD)
    store.state = DeployState(marker)
    steps = load_pipeline(SCHEDULED).steps
    for step, fingerprint in dict(current_fingerprints(steps, prod.files, BUILTIN_RULES)).items():
        prod.fingerprints.save("shop", step, fingerprint)
    prod.deploy_state = store


def test_an_unchanged_deploy_plans_inside_the_lock_and_reruns_nothing(prod, locks):
    deployed(prod, MarkingDeployStateStore(locks=locks))
    orchestrator = MarkingOrchestrator(locks)
    source = prod_source(pipelines={"shop": SCHEDULED})
    context = run_context(prod, source=source, orchestrator=orchestrator)

    result = run_in_environment(context, "shop", PROD, changed=True)

    assert statuses(result) == [(step, StepStatus.UNCHANGED) for step in STEPS]
    assert locks.events == [("enter", PROD), ("plan",), ("exit", PROD)]


def test_a_deploy_without_changed_reruns_every_step(prod):
    deployed(prod, FakeDeployStateStore())

    source = prod_source(pipelines={"shop": SCHEDULED})

    result = run_in_environment(run_context(prod, source=source), "shop", PROD)

    assert statuses(result) == [(step, StepStatus.PASSED) for step in STEPS]


def test_an_unreadable_deploy_state_fails_the_first_step_naming_only_the_error_type(prod):
    class Unreadable(FakeDeployStateStore):
        def load(self) -> DeployState:
            raise RuntimeError(f"postgresql://w:{PROD_SECRET}@warehouse/w")

    prod.deploy_state = Unreadable()

    result = run_in_environment(run_context(prod, source=prod_source()), "shop", PROD, changed=True)

    assert statuses(result) == [
        ("customers", StepStatus.FAILED),
        ("orders", StepStatus.SKIPPED),
        ("products", StepStatus.SKIPPED),
    ]
    assert result.steps[0].error == "Step customers: deploy state store: RuntimeError"
    assert not result.retryable
    assert prod.sync_calls == [] and prod.sync.calls == []


# PII Plan: built before the Sync, salt resolved only when a column hashes

PII_SALT = "s3cr3t-pii-salt-sentinel"


def with_pii(setting: str) -> str:
    return PIPELINE.replace("        primary_key: id\n", f"        primary_key: id\n{setting}", 1)


def pii_source(
    setting: str, salt: str | None = PII_SALT, settings: str = PROD_SETTINGS, **options
) -> FakeProjectSource:
    variables = dict(PROD_ENV) if salt is None else {**PROD_ENV, "PII_SALT": salt}
    return FakeProjectSource(
        settings="pii_salt_env: PII_SALT\n" + settings,
        pipelines={"shop": with_pii(setting)},
        variables=variables,
        **options,
    )


HASH_EMAIL = "        pii: {email: hash}\n"
KEEP_EMAIL = "        pii: {email: keep}\n"


def test_a_run_hands_its_pii_plan_with_the_salt_to_the_sync(warehouse):
    context = run_context(warehouse, source=pii_source(HASH_EMAIL))

    assert run_in_environment(context, "shop", "dev").succeeded

    [plan] = warehouse.pii_plans
    assert plan is not None
    assert plan.treatments("customers", "customers") == {"email": PiiTreatment.HASH}
    assert plan.salt == PII_SALT
    assert warehouse.sync_calls == [("shop", None)]


def test_a_backfill_hands_the_sync_the_same_pii_plan(prod):
    rewind = SyncRewind("orders", datetime(2026, 3, 1, tzinfo=UTC))
    context = run_context(prod, source=pii_source(HASH_EMAIL))

    assert run_in_environment(context, "shop", PROD, rewind=rewind).succeeded

    [plan] = prod.pii_plans
    assert plan is not None
    assert plan.treatments("customers", "customers") == {"email": PiiTreatment.HASH}
    assert prod.sync_calls == [("shop", rewind)]


def test_a_recorded_run_hands_its_pii_plan_to_the_sync(warehouse):
    context = run_context(warehouse, source=pii_source(HASH_EMAIL))

    assert run_lifecycle.run_and_record(context, "shop", "dev").succeeded

    [plan] = warehouse.pii_plans
    assert plan is not None and plan.salt == PII_SALT


@pytest.mark.parametrize("salt", [None, ""])
@pytest.mark.parametrize("setting", [HASH_EMAIL, KEEP_EMAIL])
def test_a_missing_salt_stops_a_dev_run_before_its_sync_is_built(warehouse, locks, setting, salt):
    orchestrator = MarkingOrchestrator(locks)
    context = run_context(warehouse, source=pii_source(setting, salt), orchestrator=orchestrator)

    with pytest.raises(MissingSecretError) as raised:
        run_in_environment(context, "shop", "dev")

    assert str(raised.value) == "these environment variables are not set or are empty: PII_SALT"
    assert warehouse.sync_calls == [] and warehouse.pii_plans == []
    assert warehouse.sync.calls == []
    assert orchestrator.plans == []
    assert locks.events == [("enter", "dev"), ("exit", "dev")]


def test_keep_in_prod_runs_without_a_salt(prod):
    context = run_context(prod, source=pii_source(KEEP_EMAIL, salt=None))

    assert run_in_environment(context, "shop", PROD).succeeded

    assert prod.pii_plans == [PiiPlan()]


def test_a_pipeline_without_pii_runs_with_no_salt_variable_or_setting(warehouse):
    source = FakeProjectSource()

    assert run_in_environment(run_context(warehouse, source=source), "shop", "dev").succeeded

    assert warehouse.pii_plans == [PiiPlan()]


def test_hashing_without_pii_salt_env_in_adops_yaml_says_to_add_it(warehouse):
    source = FakeProjectSource(pipelines={"shop": with_pii(HASH_EMAIL)})

    with pytest.raises(PipelineValidationError) as raised:
        run_in_environment(run_context(warehouse, source=source), "shop", "dev")

    assert raised.value.problems == (NO_SALT_SETTING,)
    assert warehouse.sync_calls == []


REDACT_TICKET = "        pii: {email: {redact: [ticket]}}\n"
TICKET_RULE = "pii_rules:\n  ticket: {pattern: 'TCK-\\d+'}\n"


def test_a_redact_column_naming_an_unknown_rule_stops_the_run_before_any_sync(warehouse, locks):
    orchestrator = MarkingOrchestrator(locks)
    context = run_context(warehouse, source=pii_source(REDACT_TICKET), orchestrator=orchestrator)

    with pytest.raises(PipelineValidationError) as raised:
        run_in_environment(context, "shop", "dev")

    assert raised.value.problems == (
        "Step customers, table customers: pii: ticket is not a Built-in Rule or a pii_rules "
        "entry in adops.yaml",
    )
    assert warehouse.sync_calls == [] and warehouse.pii_plans == []
    assert warehouse.sync.calls == []
    assert orchestrator.plans == []


def test_a_run_hands_the_sync_the_redaction_of_its_own_rule_without_a_salt(warehouse):
    source = pii_source(REDACT_TICKET, salt=None, settings=TICKET_RULE + PROD_SETTINGS)

    assert run_in_environment(run_context(warehouse, source=source), "shop", "dev").succeeded

    [plan] = warehouse.pii_plans
    assert plan is not None and plan.salt is None
    [(name, rule)] = plan.treatments("customers", "customers")["email"].rules
    assert (name, rule.pattern) == ("ticket", r"TCK-\d+")


def redact_ticket_source(pattern: str) -> FakeProjectSource:
    pipeline = with_pii(REDACT_TICKET).replace(
        "name: shop\n", "name: shop\nschedule: daily at 06:00\n"
    )
    return FakeProjectSource(
        settings=f"pii_rules:\n  ticket: {{pattern: '{pattern}'}}\n" + PROD_SETTINGS,
        pipelines={"shop": pipeline},
        variables=dict(PROD_ENV),
    )


def test_a_redact_pipelines_saved_fingerprints_match_the_next_deploys(prod):
    source = redact_ticket_source(r"TCK-\d+")
    marker = settings_marker(load_project_settings(source.settings_text()), PROD)
    prod.deploy_state = FakeDeployStateStore(DeployState(marker))
    assert run_in_environment(run_context(prod, source=source), "shop", PROD).succeeded

    result = run_in_environment(run_context(prod, source=source), "shop", PROD, changed=True)

    assert statuses(result) == [(step, StepStatus.UNCHANGED) for step in STEPS]


def test_a_deploy_after_editing_a_used_rule_restarts_at_its_sync_step(prod):
    ran = redact_ticket_source(r"TCK-\d+")
    marker = settings_marker(load_project_settings(ran.settings_text()), PROD)
    prod.deploy_state = FakeDeployStateStore(DeployState(marker))
    assert run_in_environment(run_context(prod, source=ran), "shop", PROD).succeeded

    edited = redact_ticket_source(r"TCK-\d{4}")
    result = run_in_environment(run_context(prod, source=edited), "shop", PROD, changed=True)

    assert statuses(result) == [(step, StepStatus.PASSED) for step in STEPS]
