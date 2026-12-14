from fakes import (
    ENV,
    SETTINGS,
    WAREHOUSE_PASSWORD,
    FakeDeployStateStore,
    FakeEnvironmentWarehouse,
    FakeFingerprintStore,
    FakeLocks,
    FakeProjectFiles,
)
from run_lifecycle_fakes import FakeProjectSource, WarehouseOpener

from adops.application.environment_warehouse import Opener
from adops.application.ports import StepReport, StepStatus
from adops.application.run_lifecycle import (
    deploy_state_unreadable,
    plan_deploy_run,
    save_settings_marker,
    warehouse_unreachable,
)
from adops.application.run_pipeline import (
    StepFingerprinting,
    WarehouseUnreachableError,
    current_fingerprints,
)
from adops.domain.accepted_change_record import AcceptedChangeRecord
from adops.domain.deploy_rerun import DeployState, settings_marker
from adops.domain.loader import load_pipeline, load_project_settings
from adops.domain.redaction import BUILTIN_RULES

PROD = "prod"

SCHEDULED_PIPELINE = """
name: shop
schedule: daily at 06:00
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
"""

UNSCHEDULED_PIPELINE = SCHEDULED_PIPELINE.replace("schedule: daily at 06:00\n", "")

PROD_MARKER = settings_marker(load_project_settings(SETTINGS), PROD)
DEPLOYED = DeployState(PROD_MARKER)


def dbt_files(model: bytes = b"select 1") -> FakeProjectFiles:
    return FakeProjectFiles({"dbt": {"models/customer_stats.sql": model}})


def deployed_fingerprints(pipeline_text: str = SCHEDULED_PIPELINE) -> FakeFingerprintStore:
    steps = load_pipeline(pipeline_text).steps
    return FakeFingerprintStore(
        {"shop": dict(current_fingerprints(steps, dbt_files(), BUILTIN_RULES))}
    )


def plan(
    *,
    files: FakeProjectFiles | None = None,
    saved: FakeFingerprintStore | None = None,
    state: DeployState = DEPLOYED,
    records: tuple[AcceptedChangeRecord, ...] = (),
    pipeline_text: str = SCHEDULED_PIPELINE,
    store: FakeDeployStateStore | None = None,
) -> int | None:
    fingerprints = deployed_fingerprints(pipeline_text) if saved is None else saved
    fingerprinting = StepFingerprinting(fingerprints, files or dbt_files())
    deploy = plan_deploy_run(
        store or FakeDeployStateStore(state),
        state,
        fingerprints.load("shop"),
        SETTINGS,
        pipeline_text,
        PROD,
        fingerprinting,
        records,
    )
    return deploy.start_index


def record(record_id: str, pipeline: str = "shop") -> AcceptedChangeRecord:
    return AcceptedChangeRecord(record_id, pipeline, "orders", ())


def test_a_deploy_with_nothing_saved_yet_starts_at_the_first_step():
    assert plan(saved=FakeFingerprintStore()) == 0


def test_an_unscheduled_pipeline_always_reruns_in_full():
    assert plan(pipeline_text=UNSCHEDULED_PIPELINE) == 0


def test_an_unchanged_deploy_starts_nowhere():
    assert plan() is None


def test_a_changed_model_starts_at_its_transform():
    files = dbt_files(model=b"select 2")

    assert plan(files=files) == 1
    assert files.reads == ["dbt"]


def test_a_changed_settings_marker_reruns_in_full():
    assert plan(state=DeployState("marker-from-old-settings")) == 0


def test_an_unseen_record_of_this_pipeline_reruns_it_in_full():
    assert plan(records=(record("shop_rec"),)) == 0


def test_another_pipelines_record_and_a_seen_record_do_not_force_a_rerun():
    state = DeployState(PROD_MARKER, frozenset({"seen_rec"}))
    records = (record("other_rec", pipeline="billing"), record("seen_rec"))

    assert plan(state=state, records=records) is None


def test_the_deploy_run_saves_to_the_store_it_was_planned_from():
    store = FakeDeployStateStore(DeployState(PROD_MARKER))
    fingerprints = deployed_fingerprints()

    deploy = plan_deploy_run(
        store,
        store.load(),
        fingerprints.load("shop"),
        SETTINGS,
        SCHEDULED_PIPELINE,
        PROD,
        StepFingerprinting(fingerprints, dbt_files()),
        (),
    )

    assert deploy.store is store


def test_an_unreadable_deploy_state_fails_the_first_step_naming_only_the_error_type():
    error = RuntimeError(f"postgresql://adops:{WAREHOUSE_PASSWORD}@warehouse/w")

    result = deploy_state_unreadable(SCHEDULED_PIPELINE, PROD, error)

    assert result.pipeline == "shop"
    assert result.environment == PROD
    assert result.steps == (
        StepReport(
            "customers",
            StepStatus.FAILED,
            error="Step customers: deploy state store: RuntimeError",
            retryable=False,
        ),
        StepReport("build", StepStatus.SKIPPED),
        StepReport("push_stats", StepStatus.SKIPPED),
    )
    assert all(WAREHOUSE_PASSWORD not in str(step) for step in result.steps)


def test_an_unreachable_warehouse_fails_the_first_step_retryably_and_skips_the_rest():
    result = warehouse_unreachable(SCHEDULED_PIPELINE, "stage")

    assert result.pipeline == "shop"
    assert result.environment == "stage"
    assert result.steps == (
        StepReport(
            "customers",
            StepStatus.FAILED,
            error=str(WarehouseUnreachableError("shop", "customers")),
            retryable=True,
        ),
        StepReport("build", StepStatus.SKIPPED),
        StepReport("push_stats", StepStatus.SKIPPED),
    )


def test_the_settings_marker_is_saved_in_a_person_repair_opening_waiting_as_long_as_asked():
    store = FakeDeployStateStore()
    locks = FakeLocks()
    opener = WarehouseOpener(FakeEnvironmentWarehouse(PROD, deploy_state=store, locks=locks))

    save_settings_marker(FakeProjectSource(), opener, PROD, 42.0)

    assert store.marker_saves == [PROD_MARKER]
    assert store.state == DeployState(PROD_MARKER)
    assert opener.openings == [(PROD, None, Opener.PERSON, ENV)]
    assert locks.timeouts == [42.0]
    assert locks.pipelines == [None]
    assert [event for event, *_ in locks.events] == ["enter", "exit"]


EMAIL_PIPELINE = SCHEDULED_PIPELINE.replace(
    "        primary_key: id\n",
    "        primary_key: id\n        pii: {notes: {redact: [email]}}\n",
)
PHONE_PIPELINE = EMAIL_PIPELINE.replace("name: shop\n", "name: billing\n", 1).replace(
    "redact: [email]", "redact: [phone]"
)
EMAIL_OVERRIDE = "pii_rules:\n  email: {pattern: '[a-z]+@example[.]com'}\n"
UNUSED_RULE = "pii_rules:\n  ticket: {pattern: 'TCK-\\d+'}\n"


def deploy_start(pipeline_text: str, settings_text: str) -> int | None:
    """Where a changed-only deploy starts after the Pipeline last ran with only Built-in Rules."""
    pipeline = load_pipeline(pipeline_text)
    files = dbt_files()
    saved = dict(current_fingerprints(pipeline.steps, files, BUILTIN_RULES))
    deploy = plan_deploy_run(
        FakeDeployStateStore(DEPLOYED),
        DEPLOYED,
        saved,
        settings_text,
        pipeline_text,
        PROD,
        StepFingerprinting(FakeFingerprintStore({pipeline.name: saved}), files),
        (),
    )
    return deploy.start_index


def test_overriding_a_built_in_rule_reruns_only_the_pipeline_that_uses_it():
    settings = EMAIL_OVERRIDE + SETTINGS

    assert deploy_start(EMAIL_PIPELINE, settings) == 0
    assert deploy_start(PHONE_PIPELINE, settings) is None


def test_adding_a_rule_no_step_uses_reruns_no_pipeline():
    settings = UNUSED_RULE + SETTINGS

    assert deploy_start(EMAIL_PIPELINE, settings) is None
    assert deploy_start(PHONE_PIPELINE, settings) is None


FAKER_PIPELINE = (
    SCHEDULED_PIPELINE.split("  - {name: build")[0]
    + """  - name: fake_users
    source: faker
    tables:
      - name: users
        mode: full_refresh
        primary_key: id
"""
)


def faker_settings(version: str) -> str:
    return SETTINGS.replace(
        "    sources: {}\n",
        f"""    sources:
      faker:
        type: airbyte
        connector: source-faker
        version: {version}
        config:
          count: 100
""",
    )


def plan_with_community(deployed_version: str, current_version: str) -> int | None:
    deployed = load_project_settings(faker_settings(deployed_version))
    steps = load_pipeline(FAKER_PIPELINE).steps
    saved = dict(
        current_fingerprints(steps, dbt_files(), BUILTIN_RULES, deployed.environments[PROD].sources)
    )
    current = faker_settings(current_version)
    state = DeployState(settings_marker(load_project_settings(current), PROD))
    deploy = plan_deploy_run(
        FakeDeployStateStore(state),
        state,
        saved,
        current,
        FAKER_PIPELINE,
        PROD,
        StepFingerprinting(FakeFingerprintStore(), dbt_files()),
        (),
    )
    return deploy.start_index


def test_a_deploy_compares_the_fingerprints_saved_with_the_environments_sources():
    assert plan_with_community("7.2.4", "7.2.4") is None


def test_a_community_source_version_bump_starts_the_deploy_at_its_sync_step():
    assert plan_with_community("7.2.4", "7.2.5") == 1


def plan_after_version_bump(pipeline_text: str) -> int | None:
    deployed_text = faker_settings("7.2.4")
    deployed = load_project_settings(deployed_text)
    steps = load_pipeline(pipeline_text).steps
    saved = dict(
        current_fingerprints(steps, dbt_files(), BUILTIN_RULES, deployed.environments[PROD].sources)
    )
    state = DeployState(settings_marker(deployed, PROD))
    deploy = plan_deploy_run(
        FakeDeployStateStore(state),
        state,
        saved,
        faker_settings("7.2.5"),
        pipeline_text,
        PROD,
        StepFingerprinting(FakeFingerprintStore(), dbt_files()),
        (),
    )
    return deploy.start_index


def test_a_community_version_bump_against_the_saved_marker_reruns_only_from_its_sync_step():
    assert plan_after_version_bump(FAKER_PIPELINE) == 1
    assert plan_after_version_bump(SCHEDULED_PIPELINE) is None
