from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest
from fakes import (
    CRM_TARGET,
    ENV,
    SETTINGS,
    STAGE_WAREHOUSE_PASSWORD,
    TARGET_PASSWORD,
    FakeEnvironmentWarehouse,
    FakeFingerprintStore,
    FakeLoadHistory,
    FakeLocks,
    FakeProjectFiles,
    FakeTelemetry,
    FixedClock,
    RecordingHeavyReadSlot,
)
from run_lifecycle_fakes import EnvironScopes, FakeProjectSource, NoticeRecorder, run_context

from adops.application import run_lifecycle
from adops.application.environment_warehouse import Opener, SyncRewind
from adops.application.pii_plan import PiiPlan
from adops.application.ports import RunResult, StepStatus, WarehouseLocked, WarehouseUnreachable
from adops.application.run_lifecycle import run_on_branch, run_once
from adops.application.run_pipeline import (
    InOrderOrchestrator,
    RunPlan,
    Segment,
    Sync,
    current_fingerprints,
)
from adops.application.secrets import MissingSecretError
from adops.domain.errors import PipelineValidationError
from adops.domain.heavy_read import HeavyFacts
from adops.domain.loader import load_pipeline, load_project_settings
from adops.domain.pii import PiiTreatment
from adops.domain.redaction import BUILTIN_RULES, merge_rules

STAGE_BLOCK = f"""  stage:
    warehouse:
      type: postgres
      host: warehouse-stage.internal
      port: 5432
      database: warehouse_stage
      user: adops
      password_env: STAGE_WAREHOUSE_PASSWORD
    sources:
      shop:
        type: postgres
        host: localhost
        port: 5432
        database: shop
        user: shop
        password_env: SHOP_DB_PASSWORD
    targets:{CRM_TARGET}"""
BRANCH_SETTINGS = SETTINGS.replace("  prod:\n", STAGE_BLOCK + "  prod:\n")
PROD_SECRET = "s3cr3t-prod-only-sentinel"
BRANCH_ENV = {
    **ENV,
    "STAGE_WAREHOUSE_PASSWORD": STAGE_WAREHOUSE_PASSWORD,
    "CRM_TARGET_PASSWORD": TARGET_PASSWORD,
    "PROD_WAREHOUSE_PASSWORD": PROD_SECRET,
}
BRANCH_PIPELINE = """
name: shop
steps:
  - name: customers
    source: shop
    tables:
      - {name: customers, mode: full_refresh, primary_key: id}
  - {name: build, type: transform, project: dbt}
  - type: reverse_sync
    name: push_stats
    model: customer_stats
    target: crm
    target_table: customer_stats
    key: customer_id
    mapping:
      order_count: orders
"""
BRANCH = "br_feat"
DBT_FILES = {
    "models/sources.yml": b"schema: \"{{ var('adops_raw_schema_shop', 'raw_shop') }}\"",
    "models/customer_stats.sql": b"select 1",
}


def stage_fingerprints(**changed: str) -> FakeFingerprintStore:
    """stage's saved Step Fingerprints for BRANCH_PIPELINE, with `changed` Steps edited since."""
    steps = load_pipeline(BRANCH_PIPELINE).steps
    current = dict(current_fingerprints(steps, FakeProjectFiles({"dbt": DBT_FILES}), BUILTIN_RULES))
    return FakeFingerprintStore({"shop": {**current, **changed}})


@dataclass
class MarkingSource(FakeProjectSource):
    """Marks each read of the Project's variables in `locks.events`."""

    def env(self) -> dict[str, str]:
        assert self.locks is not None
        self.locks.mark("env")
        return super().env()


@dataclass
class MarkingClock(FixedClock):
    locks: FakeLocks = field(default_factory=FakeLocks)

    def now(self):
        self.locks.mark("clock")
        return super().now()


@dataclass
class CountingOrchestrator:
    plans: list[RunPlan] = field(default_factory=list)

    def execute(self, plan: RunPlan, sync: Sync) -> RunResult:
        self.plans.append(plan)
        return InOrderOrchestrator().execute(plan, sync)


@dataclass
class FailingOrchestrator:
    def execute(self, plan: RunPlan, sync: Sync) -> RunResult:
        raise RuntimeError("the Steps broke")


@pytest.fixture
def locks() -> FakeLocks:
    return FakeLocks()


def branch_warehouse(
    locks: FakeLocks, fingerprints: FakeFingerprintStore | None = None
) -> FakeEnvironmentWarehouse:
    return FakeEnvironmentWarehouse(
        environment=BRANCH,
        lock_environment="stage",
        locks=locks,
        files=FakeProjectFiles({"dbt": DBT_FILES}),
        fingerprints=fingerprints or FakeFingerprintStore(),
    )


def branch_source(locks: FakeLocks | None = None) -> FakeProjectSource:
    return MarkingSource(
        settings=BRANCH_SETTINGS,
        pipelines={"shop": BRANCH_PIPELINE},
        variables=dict(BRANCH_ENV),
        locks=locks or FakeLocks(),
    )


def source_for(branch: str | None, locks: FakeLocks) -> FakeProjectSource:
    if branch is None:
        return MarkingSource(settings=BRANCH_SETTINGS, locks=locks)
    return branch_source(locks)


def statuses(result: RunResult) -> list[tuple[str, StepStatus]]:
    return [(step.name, step.status) for step in result.steps]


# Dispatch: which run, inside which environ scope


@pytest.mark.parametrize(
    ("opener", "branch", "own_environment"),
    [
        (Opener.PERSON, None, None),
        (Opener.PERSON, "feat", None),
        (Opener.SERVER, None, None),
        (Opener.ASSISTANT, None, "dev"),
        (Opener.ASSISTANT, "feat", "stage"),
    ],
)
def test_the_environ_scope_gets_the_environment_whose_secrets_the_run_may_see(
    locks, opener, branch, own_environment
):
    scopes = EnvironScopes()
    warehouse = branch_warehouse(locks) if branch else FakeEnvironmentWarehouse(locks=locks)
    source = branch_source() if branch else FakeProjectSource(settings=BRANCH_SETTINGS)
    context = run_context(warehouse, source=source, environ_scope=scopes)

    result = run_once(context, "shop", "dev", branch, opener=opener)

    assert result.succeeded
    assert scopes.own_environments == [own_environment]


@pytest.mark.parametrize("branch", [None, "feat"])
def test_the_scope_is_entered_before_the_project_variables_are_read_and_left_after(locks, branch):
    warehouse = branch_warehouse(locks) if branch else FakeEnvironmentWarehouse(locks=locks)
    source = source_for(branch, locks)
    context = run_context(warehouse, source=source, environ_scope=EnvironScopes(locks))

    assert run_once(context, "shop", "dev", branch).succeeded

    events = [event[0] for event in locks.events]
    assert events[:2] == ["scope in", "env"]
    assert events[-2:] == ["exit", "scope out"]


@pytest.mark.parametrize("branch", [None, "feat"])
def test_the_scope_is_left_when_the_run_raises(locks, branch):
    warehouse = branch_warehouse(locks) if branch else FakeEnvironmentWarehouse(locks=locks)
    context = run_context(
        warehouse,
        source=source_for(branch, locks),
        orchestrator=FailingOrchestrator(),
        environ_scope=EnvironScopes(locks),
    )

    with pytest.raises(RuntimeError, match="the Steps broke"):
        run_once(context, "shop", "dev", branch)

    assert locks.events[-2:] == [("exit", "stage" if branch else "dev"), ("scope out",)]


def test_a_named_environment_run_gets_every_option(locks, monkeypatch):
    calls = []

    def run_in_environment(context, pipeline, environment, **options):
        calls.append((pipeline, environment, options))
        return RunResult(pipeline, environment, ())

    monkeypatch.setattr(run_lifecycle, "run_in_environment", run_in_environment)
    telemetry, rewind = FakeTelemetry(), SyncRewind("orders", datetime(2026, 3, 1, tzinfo=UTC))
    context = run_context(FakeEnvironmentWarehouse(locks=locks))

    run_once(
        context,
        "shop",
        "prod",
        changed=True,
        telemetry=telemetry,
        resume_from="sync_shop",
        rewind=rewind,
        opener=Opener.ASSISTANT,
        segment=Segment.LOADS,
    )

    assert calls == [
        (
            "shop",
            "prod",
            {
                "changed": True,
                "telemetry": telemetry,
                "resume_from": "sync_shop",
                "rewind": rewind,
                "opener": Opener.ASSISTANT,
                "segment": Segment.LOADS,
            },
        )
    ]


# A Branch run: stage's Warehouse, only the Steps that changed


@pytest.mark.parametrize(
    ("changed", "first_changed", "rebuilt"),
    [
        ({"build": "edited"}, 1, ["build", "push_stats"]),
        ({"customers": "edited"}, 0, ["customers", "build", "push_stats"]),
        ({"push_stats": "edited"}, 2, ["push_stats"]),
    ],
)
def test_a_branch_run_rebuilds_from_the_first_step_that_differs_from_stage(
    locks, changed, first_changed, rebuilt
):
    warehouse = branch_warehouse(locks, stage_fingerprints(**changed))
    context = run_context(warehouse, source=branch_source())

    result = run_once(context, "shop", "dev", "feat")

    assert result.succeeded
    assert result.environment == BRANCH
    assert warehouse.first_changed == [first_changed, first_changed]
    assert warehouse.sync_calls == [("shop", None)]
    deferred = [name for name, status in statuses(result) if status is StepStatus.DEFERRED]
    assert deferred == [name for name in ("customers", "build", "push_stats")[:first_changed]]
    assert [name for name, _ in statuses(result)][first_changed:] == rebuilt


def test_a_branch_matching_stage_defers_every_step(locks):
    warehouse = branch_warehouse(locks, stage_fingerprints())

    result = run_once(run_context(warehouse, source=branch_source()), "shop", "dev", "feat")

    assert result.succeeded
    assert {status for _, status in statuses(result)} == {StepStatus.DEFERRED}
    assert warehouse.first_changed == [None, None]


def test_a_branch_before_any_stage_run_rebuilds_every_step(locks):
    warehouse = branch_warehouse(locks)

    result = run_once(run_context(warehouse, source=branch_source()), "shop", "dev", "feat")

    assert result.succeeded
    assert StepStatus.DEFERRED not in {status for _, status in statuses(result)}
    assert warehouse.first_changed == [0, 0]
    assert warehouse.fingerprints.saves == []


def test_a_branch_run_opens_stage_for_the_branch_and_takes_stages_lock(locks):
    source = branch_source()
    context = run_context(branch_warehouse(locks), source=source, lock_timeout=12)

    run_once(context, "shop", "dev", "feat")

    [(environment, branch, opener, env)] = context.open_warehouse.openings
    assert (environment, branch, opener) == ("stage", "feat", Opener.PERSON)
    assert env == BRANCH_ENV
    assert locks.timeouts == [12]
    assert locks.pipelines == ["shop"]
    assert [event for event in locks.events if event[0] in ("enter", "exit")] == [
        ("enter", "stage"),
        ("exit", "stage"),
    ]


def test_an_assistants_branch_run_sees_only_stages_secrets(locks):
    context = run_context(branch_warehouse(locks), source=branch_source())

    run_once(context, "shop", "dev", "feat", opener=Opener.ASSISTANT)

    [(_, _, opener, env)] = context.open_warehouse.openings
    assert opener is Opener.ASSISTANT
    assert env["STAGE_WAREHOUSE_PASSWORD"] == STAGE_WAREHOUSE_PASSWORD
    assert env["SHOP_DB_PASSWORD"] == ENV["SHOP_DB_PASSWORD"]
    assert "WAREHOUSE_PASSWORD" not in env
    assert "PROD_WAREHOUSE_PASSWORD" not in env


def test_records_and_the_clock_are_read_inside_stages_lock(locks):
    source = branch_source(locks)
    context = run_context(branch_warehouse(locks), source=source, clock=MarkingClock(locks=locks))

    assert run_once(context, "shop", "dev", "feat").succeeded

    events = [event[0] for event in locks.events]
    inside = events[events.index("enter") + 1 : events.index("exit")]
    assert "records" in inside and "clock" in inside
    assert "records" not in events[: events.index("enter")]
    assert "clock" not in events[: events.index("enter")]


def test_a_branch_run_sends_no_telemetry_and_records_no_loads(locks, monkeypatch):
    warehouse = branch_warehouse(locks)
    warehouse.load_history = FakeLoadHistory()
    telemetry = FakeTelemetry()
    real = run_lifecycle.run_pipeline
    options = []

    def capture(*args, **kwargs):
        options.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(run_lifecycle, "run_pipeline", capture)

    result = run_once(
        run_context(warehouse, source=branch_source()), "shop", "dev", "feat", telemetry=telemetry
    )

    assert result.succeeded
    assert telemetry.exports == []
    assert warehouse.load_history.records == []
    [passed] = options
    assert "telemetry" not in passed and "load_history" not in passed


def test_a_branch_run_can_run_only_the_steps_before_the_first_transform(locks):
    warehouse = branch_warehouse(locks)
    context = run_context(warehouse, source=branch_source())

    result = run_once(context, "shop", "dev", "feat", segment=Segment.LOADS)

    assert result.succeeded
    assert [name for name, _ in statuses(result)] == ["customers"]


def test_a_branch_run_gives_the_state_folder_line_once(locks):
    warehouse = branch_warehouse(locks)
    warehouse.state_folder_message = "Warehouse changed for br_feat: old dlt state kept"
    notice = NoticeRecorder()
    context = run_context(warehouse, source=branch_source(), notice=notice)

    run_once(context, "shop", "dev", "feat")

    assert notice.lines == ["Warehouse changed for br_feat: old dlt state kept"]


def test_an_unreachable_stage_warehouse_fails_the_first_step_under_the_branchs_name(locks):
    locks.error = WarehouseUnreachable()
    context = run_context(branch_warehouse(locks), source=branch_source())

    result = run_once(context, "shop", "dev", "feat")

    assert result.environment == BRANCH
    assert not result.succeeded
    assert result.steps[0].status is StepStatus.FAILED and result.steps[0].retryable
    assert statuses(result)[1:] == [
        ("build", StepStatus.SKIPPED),
        ("push_stats", StepStatus.SKIPPED),
    ]


def test_a_held_stage_lock_is_raised_before_any_step(locks):
    locks.error = WarehouseLocked("stage", 0)
    warehouse = branch_warehouse(locks)

    with pytest.raises(WarehouseLocked):
        run_once(run_context(warehouse, source=branch_source()), "shop", "dev", "feat")

    assert warehouse.sync_calls == []


def test_a_branch_run_without_a_stage_environment_is_refused_before_opening(locks):
    source = branch_source()
    source.settings = SETTINGS
    context = run_context(branch_warehouse(locks), source=source)

    with pytest.raises(PipelineValidationError, match="needs a stage Environment"):
        run_on_branch(context, "shop", "feat")

    assert context.open_warehouse.openings == []


def test_a_branch_name_without_letters_or_digits_is_refused_before_opening(locks):
    context = run_context(branch_warehouse(locks), source=branch_source())

    with pytest.raises(PipelineValidationError, match="no letters or digits"):
        run_on_branch(context, "shop", "///")

    assert context.open_warehouse.openings == []


def test_the_branch_run_uses_the_contexts_orchestrator(locks):
    orchestrator = CountingOrchestrator()
    context = run_context(
        branch_warehouse(locks), source=branch_source(), orchestrator=orchestrator
    )

    assert run_on_branch(context, "shop", "feat").succeeded
    [plan] = orchestrator.plans
    assert plan.environment == BRANCH


# PII in a Branch: keep hashes, and its Sync Step re-syncs

PII_SALT = "s3cr3t-pii-salt-sentinel"
KEEP_PIPELINE = BRANCH_PIPELINE.replace(
    "primary_key: id}", "primary_key: id, pii: {email: keep}}", 1
)


def keep_source(salt: str | None = PII_SALT) -> FakeProjectSource:
    variables = dict(BRANCH_ENV) if salt is None else {**BRANCH_ENV, "PII_SALT": salt}
    return FakeProjectSource(
        settings="pii_salt_env: PII_SALT\n" + BRANCH_SETTINGS,
        pipelines={"shop": KEEP_PIPELINE},
        variables=variables,
    )


def keep_fingerprints(**changed: str) -> FakeFingerprintStore:
    steps = load_pipeline(KEEP_PIPELINE).steps
    current = dict(current_fingerprints(steps, FakeProjectFiles({"dbt": DBT_FILES}), BUILTIN_RULES))
    return FakeFingerprintStore({"shop": {**current, **changed}})


def test_a_branch_run_hashes_keep_columns_though_it_runs_with_stages_settings(locks):
    warehouse = branch_warehouse(locks, keep_fingerprints(push_stats="old"))

    result = run_once(run_context(warehouse, source=keep_source()), "shop", "dev", "feat")

    assert result.succeeded
    [plan] = warehouse.pii_plans
    assert plan is not None
    assert plan.treatments("customers", "customers") == {"email": PiiTreatment.HASH}
    assert plan.salt == PII_SALT
    assert warehouse.first_changed == [0, 0]
    assert StepStatus.DEFERRED not in {status for _, status in statuses(result)}


def test_a_branch_run_without_the_salt_stops_before_its_sync_is_built(locks):
    warehouse = branch_warehouse(locks, keep_fingerprints(push_stats="old"))

    with pytest.raises(MissingSecretError):
        run_once(run_context(warehouse, source=keep_source(salt=None)), "shop", "dev", "feat")

    assert warehouse.sync_calls == [] and warehouse.pii_plans == []
    assert warehouse.sync.calls == []


def test_a_branch_matching_stage_runs_nothing_and_needs_no_salt(locks):
    warehouse = branch_warehouse(locks, keep_fingerprints())

    result = run_once(run_context(warehouse, source=keep_source(salt=None)), "shop", "dev", "feat")

    assert {status for _, status in statuses(result)} == {StepStatus.DEFERRED}
    assert warehouse.pii_plans == [PiiPlan()]


def test_a_stage_run_loads_keep_columns_raw_without_a_salt(locks):
    warehouse = FakeEnvironmentWarehouse(environment="stage", locks=locks)

    result = run_once(run_context(warehouse, source=keep_source(salt=None)), "shop", "stage")

    assert result.succeeded
    assert warehouse.pii_plans == [PiiPlan()]


REDACT_PIPELINE = BRANCH_PIPELINE.replace(
    "primary_key: id}", "primary_key: id, pii: {notes: {redact: [ticket]}}}", 1
)


def ticket_rules(pattern: str) -> str:
    return f"pii_rules:\n  ticket: {{pattern: '{pattern}'}}\n"


def redact_fingerprints(pattern: str) -> FakeFingerprintStore:
    """stage's Step Fingerprints for REDACT_PIPELINE, saved when ticket had `pattern`."""
    library = merge_rules(load_project_settings(ticket_rules(pattern) + BRANCH_SETTINGS).pii_rules)[
        0
    ]
    steps = load_pipeline(REDACT_PIPELINE).steps
    current = current_fingerprints(steps, FakeProjectFiles({"dbt": DBT_FILES}), library)
    return FakeFingerprintStore({"shop": dict(current)})


def redact_source(pattern: str) -> FakeProjectSource:
    return FakeProjectSource(
        settings=ticket_rules(pattern) + BRANCH_SETTINGS,
        pipelines={"shop": REDACT_PIPELINE},
        variables=dict(BRANCH_ENV),
    )


def test_a_branch_with_stages_rule_definitions_runs_nothing(locks):
    warehouse = branch_warehouse(locks, redact_fingerprints(r"TCK-\d+"))
    context = run_context(warehouse, source=redact_source(r"TCK-\d+"))

    result = run_once(context, "shop", "dev", "feat")

    assert {status for _, status in statuses(result)} == {StepStatus.DEFERRED}


def test_a_branch_editing_a_used_rule_re_syncs_from_the_step_using_it(locks):
    warehouse = branch_warehouse(locks, redact_fingerprints(r"TCK-\d+"))
    context = run_context(warehouse, source=redact_source(r"TCK-\d{4}"))

    result = run_once(context, "shop", "dev", "feat")

    assert result.succeeded
    assert warehouse.first_changed == [0, 0]
    assert StepStatus.DEFERRED not in {status for _, status in statuses(result)}


HEAVY_APPROVAL = "heavy: {reason: nightly full copy, approved_at_size: 2M rows}"


def test_a_branch_refuses_an_unapproved_heavy_read_although_it_uses_stages_settings(locks):
    warehouse = branch_warehouse(locks)
    warehouse.sync.heavy = {"customers": HeavyFacts(rows=2_000_000, bytes=1)}
    slot = RecordingHeavyReadSlot()

    reported: list[tuple[object, ...]] = []
    context = run_context(
        warehouse,
        source=branch_source(locks),
        heavy_slot=slot,
        on_unapproved_reads=lambda *report: reported.append(report),
    )

    result = run_on_branch(context, "shop", "feat")

    assert statuses(result) == [
        ("customers", StepStatus.FAILED),
        ("build", StepStatus.SKIPPED),
        ("push_stats", StepStatus.SKIPPED),
    ]
    assert "Heavy Read refused" in (result.steps[0].error or "")
    assert warehouse.sync.events == [("heavy_facts", "customers")]
    assert slot.events == []
    assert reported == []


def test_a_branch_run_is_built_without_the_contexts_unapproved_reads_callback(locks, monkeypatch):
    given: list[dict[str, object]] = []

    def run_pipeline(*_, **options):
        given.append(options)
        return RunResult("shop", BRANCH, ())

    monkeypatch.setattr(run_lifecycle, "run_pipeline", run_pipeline)
    context = run_context(
        branch_warehouse(locks),
        source=branch_source(locks),
        on_unapproved_reads=lambda *_: None,
    )

    run_on_branch(context, "shop", "feat")

    [options] = given
    assert options.get("on_unapproved_reads") is None


def test_a_branch_run_hands_the_slot_its_opened_warehouses_step_aside(locks):
    warehouse = branch_warehouse(locks)
    warehouse.sync.heavy = {"customers": HeavyFacts(rows=2_000_000, bytes=1)}
    slot = RecordingHeavyReadSlot(busy_polls=1, events=locks.events)
    source = branch_source(locks)
    source.pipelines["shop"] = BRANCH_PIPELINE.replace(
        "primary_key: id}", f"primary_key: id, {HEAVY_APPROVAL}}}"
    )
    context = run_context(warehouse, source=source, heavy_slot=slot)

    assert run_on_branch(context, "shop", "feat").succeeded

    held = locks.events.index(("slot", "enter"))
    assert locks.events[held - 3 : held + 2] == [
        ("step aside",),
        ("slot", "poll"),
        ("step back",),
        ("slot", "enter"),
        ("slot", "exit"),
    ]
    assert slot.count("enter") == 1


def faker_source(version: str) -> str:
    return f"""      faker:
        type: airbyte
        connector: source-faker
        version: {version}
        config:
          count: 100
"""


def community_settings(stage_version: str, dev_version: str) -> str:
    with_stage = BRANCH_SETTINGS.replace(
        "        password_env: SHOP_DB_PASSWORD\n    targets:",
        "        password_env: SHOP_DB_PASSWORD\n" + faker_source(stage_version) + "    targets:",
    )
    return with_stage.replace(
        "        password_env: CRM_DB_PASSWORD\n",
        "        password_env: CRM_DB_PASSWORD\n" + faker_source(dev_version),
    )


COMMUNITY_PIPELINE = BRANCH_PIPELINE.split("  - {name: build")[0] + (
    "  - name: fake_users\n"
    "    source: faker\n"
    "    tables:\n"
    "      - {name: users, mode: full_refresh, primary_key: id}\n"
)


def community_branch_run(locks: FakeLocks, saved_stage_version: str) -> FakeEnvironmentWarehouse:
    saved_settings = load_project_settings(community_settings(saved_stage_version, "9.9.9"))
    steps = load_pipeline(COMMUNITY_PIPELINE).steps
    saved = current_fingerprints(
        steps,
        FakeProjectFiles({"dbt": DBT_FILES}),
        BUILTIN_RULES,
        saved_settings.environments["stage"].sources,
    )
    warehouse = branch_warehouse(locks, FakeFingerprintStore({"shop": dict(saved)}))
    source = FakeProjectSource(
        settings=community_settings("7.2.4", "7.2.5"),
        pipelines={"shop": COMMUNITY_PIPELINE},
        variables=dict(BRANCH_ENV),
    )
    run_once(run_context(warehouse, source=source), "shop", "dev", "feat")
    return warehouse


def test_a_branch_compares_with_stages_community_source_not_its_own(locks):
    warehouse = community_branch_run(locks, saved_stage_version="7.2.4")

    assert warehouse.first_changed == [None, None]


def test_a_stage_community_version_bump_rebuilds_the_branch_from_its_sync_step(locks):
    warehouse = community_branch_run(locks, saved_stage_version="7.2.3")

    assert warehouse.first_changed == [1, 1]
