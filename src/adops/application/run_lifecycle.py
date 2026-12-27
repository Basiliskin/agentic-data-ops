from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, suppress
from dataclasses import dataclass
from functools import partial

from adops.application.environment_warehouse import (
    EnvironmentWarehouse,
    Opener,
    RunWarehouse,
    SyncRewind,
)
from adops.application.heavy_reads import HEAVY_SLOT_WAIT, HeavySlotAccess, OnUnapprovedReads
from adops.application.pii_plan import build_pii_plan
from adops.application.ports import (
    Clock,
    DeployStateStore,
    FreeSpace,
    HeavyReadSlot,
    Orchestrator,
    ProjectReadError,
    ProjectSource,
    RunLogWriter,
    RunResult,
    RunTelemetry,
    StepReport,
    StepStatus,
    WarehouseUnreachable,
)
from adops.application.run_pipeline import (
    DeployRun,
    Segment,
    StepFingerprinting,
    WarehouseUnreachableError,
    current_fingerprints,
    plan_branch_run,
    run_pipeline,
    stage_branch_name,
    stage_environment,
)
from adops.application.secrets import own_environment_env, redact_secret_values
from adops.domain.accepted_change_record import AcceptedChangeRecord
from adops.domain.branch_environment import FINGERPRINT_ENVIRONMENTS, STAGE
from adops.domain.deploy_rerun import (
    DeployPlan,
    DeployPlanKind,
    DeployState,
    plan_deploy,
    settings_marker,
)
from adops.domain.environment import ProjectSettings
from adops.domain.errors import PipelineValidationError
from adops.domain.loader import load_pipeline, load_project_settings
from adops.domain.redaction import merge_rules
from adops.domain.run_log import is_plain_name

OpenWarehouse = Callable[
    [ProjectSettings, str, str | None, Opener, Mapping[str, str]], EnvironmentWarehouse
]
EnvironScope = Callable[[str | None], AbstractContextManager[None]]


@dataclass(frozen=True)
class RunContext:
    """What a run is given by the adapter that starts it.

    `open_warehouse` takes (settings, environment, branch, opener, env). `notice` gets a line
    the person running should see before the first Step. `lock_timeout` is how long the run
    waits for its Warehouse lock: each adapter chooses it. `environ_scope` is entered around a
    run with the Environment whose Secret References the run may see (None: every one), so an
    adapter can set up the process environment the run's tools read.

    `result_lines` and `error_lines` are what the adapter prints for a finished run and for one
    of its `known_errors`; a Run Log holds exactly those. `run_log` is None for an adapter that
    writes no Run Log file. `telemetry_for` builds a stage or prod run's exporter, or None, and
    `telemetry_timeout` bounds its shutdown.

    `heavy_slot` is the Heavy Read Slot a Sync Step holds while it reads a heavy table, waiting
    up to `heavy_slot_timeout` for it and telling `notice` it waits; None lets heavy reads run
    without it. `free_space` measures free disk before a staged load into DuckDB; None skips the
    Free-Space Check. `on_unapproved_reads` hears of a Step's unapproved or stale Heavy Reads
    before they start, where they do not stop the Step; a Branch run never calls it.
    """

    source: ProjectSource
    open_warehouse: OpenWarehouse
    clock: Clock
    orchestrator: Orchestrator
    notice: Callable[[str], None]
    lock_timeout: float
    environ_scope: EnvironScope
    result_lines: Callable[[RunResult], Sequence[str]]
    error_lines: Callable[[Exception], Sequence[str]]
    known_errors: tuple[type[Exception], ...]
    run_log: RunLogWriter | None
    telemetry_for: Callable[[str], RunTelemetry | None]
    telemetry_timeout: float
    heavy_slot: HeavyReadSlot | None = None
    heavy_slot_timeout: float = HEAVY_SLOT_WAIT
    free_space: FreeSpace | None = None
    on_unapproved_reads: OnUnapprovedReads | None = None


def heavy_slot_access(context: RunContext, opened: RunWarehouse) -> HeavySlotAccess | None:
    if context.heavy_slot is None:
        return None
    return HeavySlotAccess(
        context.heavy_slot, context.heavy_slot_timeout, context.notice, opened.step_aside
    )


def sees_own_environment_only(opener: Opener) -> bool:
    """Only an Assistant's run sees just its own Environment's Secret References."""
    return opener is Opener.ASSISTANT


def run_once(
    context: RunContext,
    pipeline: str,
    environment: str,
    branch: str | None = None,
    *,
    changed: bool = False,
    telemetry: RunTelemetry | None = None,
    resume_from: str | None = None,
    rewind: SyncRewind | None = None,
    opener: Opener = Opener.PERSON,
    segment: Segment = Segment.WHOLE,
) -> RunResult:
    """Run a Pipeline in `branch`'s Branch Environment, or else in the named `environment`.

    An Assistant's run sees only its own Environment's Secret References: stage's for a Branch.
    A Branch run sends no telemetry and ignores `changed`, `resume_from` and `rewind`.
    """
    own = environment if branch is None else STAGE
    with context.environ_scope(own if sees_own_environment_only(opener) else None):
        if branch is None:
            return run_in_environment(
                context,
                pipeline,
                environment,
                changed=changed,
                telemetry=telemetry,
                resume_from=resume_from,
                rewind=rewind,
                opener=opener,
                segment=segment,
            )
        return run_on_branch(context, pipeline, branch, opener=opener, segment=segment)


def run_and_record(
    context: RunContext,
    pipeline: str,
    environment: str,
    branch: str | None = None,
    *,
    changed: bool = False,
    rewind: SyncRewind | None = None,
    opener: Opener = Opener.PERSON,
    segment: Segment = Segment.WHOLE,
    resume_from: str | None = None,
    run_log_written: Callable[[str], None] = lambda _: None,
) -> RunResult:
    """Run a Pipeline as `run_once` does, then record it.

    Writes one Run Log of the run's lines, or of a known error's, unless the context has no
    Run Log writer or the Environment or Pipeline cannot safely name one; `run_log_written`
    gets its name. A stage or prod run sends its telemetry and result lines, then stops its
    exporter, also when the run raises. Neither record ever changes the run's outcome.
    """
    telemetry = _telemetry(context, environment, branch)
    try:
        result = _run_and_log(
            context,
            pipeline,
            environment,
            branch,
            telemetry,
            run_log_written,
            changed=changed,
            rewind=rewind,
            opener=opener,
            segment=segment,
            resume_from=resume_from,
        )
    except Exception:
        _shut_down(context, telemetry)
        raise
    _export_result_lines(context, result, telemetry)
    return result


def _telemetry(context: RunContext, environment: str, branch: str | None) -> RunTelemetry | None:
    if branch is not None or environment not in FINGERPRINT_ENVIRONMENTS:
        return None
    return context.telemetry_for(environment)


def _run_and_log(
    context: RunContext,
    pipeline: str,
    environment: str,
    branch: str | None,
    telemetry: RunTelemetry | None,
    run_log_written: Callable[[str], None],
    *,
    changed: bool,
    rewind: SyncRewind | None,
    opener: Opener,
    segment: Segment,
    resume_from: str | None,
) -> RunResult:
    try:
        result = run_once(
            context,
            pipeline,
            environment,
            branch,
            changed=changed,
            telemetry=telemetry,
            resume_from=resume_from,
            rewind=rewind,
            opener=opener,
            segment=segment,
        )
    except context.known_errors as error:
        _write_run_log(
            context,
            run_log_written,
            partial(_failure_log, context, pipeline, environment, branch, error),
        )
        raise
    _write_run_log(
        context,
        run_log_written,
        lambda: (result.environment, result.pipeline, context.result_lines(result)),
    )
    return result


RunLogLines = tuple[str, str, Sequence[str]]


def _failure_log(
    context: RunContext, pipeline: str, environment: str, branch: str | None, error: Exception
) -> RunLogLines | None:
    name = run_environment_name(context.source, environment, branch)
    if name is None or not is_plain_name(pipeline):
        return None
    return name, pipeline, context.error_lines(error)


def _write_run_log(
    context: RunContext,
    run_log_written: Callable[[str], None],
    log: Callable[[], RunLogLines | None],
) -> None:
    """`log` gives the Run Log's Environment, Pipeline and lines, or None for no Run Log."""
    if context.run_log is None:
        return
    # A Run Log problem never changes the run's outcome.
    with suppress(Exception):
        named = log()
        if named is None:
            return
        environment, pipeline, lines = named
        text = redact_secret_values(
            "".join(f"{line}\n" for line in lines), context.source.secret_values()
        )
        written = context.run_log.write(environment, pipeline, context.clock.now(), text)
        if written is not None:
            run_log_written(written)


def run_environment_name(source: ProjectSource, environment: str, branch: str | None) -> str | None:
    """The Environment a run uses, or None when it cannot be named safely."""
    if branch is None:
        return environment if is_plain_name(environment) else None
    try:
        stage = stage_environment(load_project_settings(source.settings_text()).environments)
        return stage_branch_name(stage, branch)
    except (PipelineValidationError, ProjectReadError):
        return None


def _export_result_lines(
    context: RunContext, result: RunResult, telemetry: RunTelemetry | None
) -> None:
    """A run without a run_id recorded no loads (never started), so it sends no lines.

    Every exporter error is swallowed: a down collector only means missing data.
    """
    if telemetry is None:
        return
    if result.run_id is not None:
        with suppress(Exception):
            telemetry.export_result_lines(
                result.run_id,
                result.pipeline,
                result.environment,
                context.result_lines(result),
                context.source.secret_values(),
            )
    _shut_down(context, telemetry)


def _shut_down(context: RunContext, telemetry: RunTelemetry | None) -> None:
    if telemetry is not None:
        with suppress(Exception):
            telemetry.shutdown(context.telemetry_timeout)


def run_on_branch(
    context: RunContext,
    pipeline: str,
    branch: str,
    *,
    opener: Opener = Opener.PERSON,
    segment: Segment = Segment.WHOLE,
) -> RunResult:
    """Rebuild, in the Branch's own schemas in stage's Warehouse, only the Steps that differ
    from stage's last successful run; earlier Steps are deferred to stage.
    """
    source = context.source
    settings_text = source.settings_text()
    pipeline_text = source.pipeline_text(pipeline)
    settings = load_project_settings(settings_text)
    name = stage_branch_name(stage_environment(settings.environments), branch)
    env = source.env()
    if sees_own_environment_only(opener):
        env = own_environment_env(settings, STAGE, env)
    warehouse = context.open_warehouse(settings, STAGE, branch, opener, env)
    steps = load_pipeline(pipeline_text).steps

    def run(opened: RunWarehouse) -> RunResult:
        fingerprinting = opened.fingerprinting
        rules = merge_rules(settings.pii_rules)[0]
        plan = plan_branch_run(
            pipeline_text,
            opened.environment,
            fingerprinting,
            rules,
            stage_environment(settings.environments).sources,
        )
        running = () if plan.first_changed is None else steps[plan.first_changed :]
        pii = build_pii_plan(running, STAGE, True, settings.pii_salt_env, env, settings.pii_rules)
        return run_pipeline(
            pipeline_text,
            settings_text,
            opened.environment,
            env,
            opened.sync(pipeline, pii=pii),
            opened.snapshots,
            context.clock,
            context.orchestrator,
            opened.transform(plan.first_changed),
            opened.reverse_sync(plan.first_changed),
            fingerprinting,
            plan,
            records=source.accepted_records(),
            segment=segment,
            heavy_slot=heavy_slot_access(context, opened),
            free_space=context.free_space,
        )

    return holding_lock(warehouse, pipeline_text, name, run, context.lock_timeout, context.notice)


def run_in_environment(
    context: RunContext,
    pipeline: str,
    environment: str,
    *,
    changed: bool = False,
    telemetry: RunTelemetry | None = None,
    resume_from: str | None = None,
    rewind: SyncRewind | None = None,
    opener: Opener = Opener.PERSON,
    segment: Segment = Segment.WHOLE,
) -> RunResult:
    """Run a Pipeline in a named Environment, holding its Warehouse lock for the whole run.

    The Project files are read before the lock; Accepted-Change Records and, with `changed`,
    the Deploy Plan inside it. `telemetry` gets the Load Records the run writes.
    `resume_from` starts at that Step. `rewind` reloads one Incremental table from its start.
    `segment` picks the Steps before, or from, the first Transform.
    """
    source = context.source
    settings_text = source.settings_text()
    pipeline_text = source.pipeline_text(pipeline)
    settings = load_project_settings(settings_text)
    env = source.env()
    if sees_own_environment_only(opener):
        env = own_environment_env(settings, environment, env)
    warehouse = context.open_warehouse(settings, environment, None, opener, env)

    def run(opened: RunWarehouse) -> RunResult:
        records = source.accepted_records()
        fingerprinting = opened.fingerprinting
        deploy = None
        if changed:
            store = opened.deploy_state
            name = load_pipeline(pipeline_text).name
            try:
                state, saved = store.load(), fingerprinting.store.load(name)
            except Exception as error:
                return deploy_state_unreadable(pipeline_text, environment, error)
            deploy = plan_deploy_run(
                store,
                state,
                saved,
                settings_text,
                pipeline_text,
                environment,
                fingerprinting,
                records,
            )
        pii = build_pii_plan(
            load_pipeline(pipeline_text).steps,
            environment,
            False,
            settings.pii_salt_env,
            env,
            settings.pii_rules,
        )
        return run_pipeline(
            pipeline_text,
            settings_text,
            environment,
            env,
            opened.sync(pipeline, rewind, pii=pii),
            opened.snapshots,
            context.clock,
            context.orchestrator,
            opened.transform(),
            opened.reverse_sync(),
            fingerprinting,
            records=records,
            deploy=deploy,
            load_history=opened.load_history,
            telemetry=telemetry,
            resume_from=resume_from,
            segment=segment,
            load_baseline=opened.load_baseline,
            backfill_table=None if rewind is None else rewind.table,
            heavy_slot=heavy_slot_access(context, opened),
            free_space=context.free_space,
            on_unapproved_reads=context.on_unapproved_reads,
        )

    return holding_lock(
        warehouse, pipeline_text, environment, run, context.lock_timeout, context.notice
    )


def save_settings_marker(
    source: ProjectSource, open_warehouse: OpenWarehouse, environment: str, lock_timeout: float
) -> None:
    """Record the Environment's settings as deployed; call it only once every Pipeline passed."""
    settings = load_project_settings(source.settings_text())
    warehouse = open_warehouse(settings, environment, None, Opener.PERSON, source.env())
    # The marker covers every Pipeline, so it waits for every run.
    with warehouse.for_repair(lock_timeout) as opened:
        opened.deploy_state.save_marker(settings_marker(settings, environment))


def holding_lock(
    warehouse: EnvironmentWarehouse,
    pipeline_text: str,
    environment: str,
    run: Callable[[RunWarehouse], RunResult],
    lock_timeout: float,
    notice: Callable[[str], None],
) -> RunResult:
    pipeline = load_pipeline(pipeline_text)
    with ExitStack() as stack:
        try:
            opened = stack.enter_context(warehouse.for_run(pipeline, lock_timeout))
        except WarehouseUnreachable:
            return warehouse_unreachable(pipeline_text, environment)
        if opened.state_folder_message is not None:
            notice(opened.state_folder_message)
        return run(opened)


def plan_deploy_run(
    store: DeployStateStore,
    state: DeployState,
    saved_fingerprints: Mapping[str, str],
    settings_text: str,
    pipeline_text: str,
    environment: str,
    fingerprinting: StepFingerprinting,
    records: Sequence[AcceptedChangeRecord],
) -> DeployRun:
    """Where a changed-only deploy of one Pipeline starts, from its Environment's Deploy State."""
    pipeline = load_pipeline(pipeline_text)
    settings = load_project_settings(settings_text)
    marker = settings_marker(settings, environment)
    unseen = [
        record.id
        for record in records
        if record.pipeline == pipeline.name and record.id not in state.seen_record_ids
    ]
    plan = plan_deploy(
        pipeline,
        current_fingerprints(
            pipeline.steps,
            fingerprinting.files,
            merge_rules(settings.pii_rules)[0],
            settings.environments[environment].sources,
        ),
        saved_fingerprints,
        marker != state.settings_marker,
        unseen,
    )
    return DeployRun(_start_index(plan), store)


def _start_index(plan: DeployPlan) -> int | None:
    if plan.kind is DeployPlanKind.FULL:
        return 0
    return plan.start_index


def deploy_state_unreadable(pipeline_text: str, environment: str, error: Exception) -> RunResult:
    # Only the type: the store's error text may hold a Warehouse secret.
    return first_step_failed(
        pipeline_text,
        environment,
        lambda step: f"Step {step}: deploy state store: {type(error).__name__}",
        retryable=False,
    )


def warehouse_unreachable(pipeline_text: str, environment: str) -> RunResult:
    """Reported as the first Step's failure, as a Sync would, so the Server retries it."""
    name = load_pipeline(pipeline_text).name
    return first_step_failed(
        pipeline_text,
        environment,
        lambda step: str(WarehouseUnreachableError(name, step)),
        retryable=True,
    )


def first_step_failed(
    pipeline_text: str, environment: str, error: Callable[[str], str], *, retryable: bool
) -> RunResult:
    pipeline = load_pipeline(pipeline_text)
    first, *rest = pipeline.steps
    failed = StepReport(first.name, StepStatus.FAILED, error=error(first.name), retryable=retryable)
    skipped = (StepReport(step.name, StepStatus.SKIPPED) for step in rest)
    return RunResult(pipeline.name, environment, (failed, *skipped))
