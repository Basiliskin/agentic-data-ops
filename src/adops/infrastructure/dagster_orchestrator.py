import os
from collections.abc import Callable, Iterable, MutableMapping
from contextlib import AbstractContextManager, ExitStack
from pathlib import Path

from dagster import (
    DagsterInstance,
    DagsterInvalidDefinitionError,
    DependencyDefinition,
    Failure,
    GraphDefinition,
    In,
    JobDefinition,
    MetadataValue,
    Nothing,
    OpDefinition,
    OpExecutionContext,
    Out,
    op,
)
from dagster._core.utils import make_new_run_id

from adops.application.ports import RunPlan, RunResult, StepReport, StepStatus, StepTask, Sync
from adops.application.run_pipeline import run_step
from adops.domain.checks import CheckResult
from adops.infrastructure.dagster_server import RELEASE_TAG
from adops.infrastructure.run_liveness import (
    ENVIRONMENT_TAG,
    LIVENESS_HELD,
    LIVENESS_TAG,
    LivenessUnavailable,
    hold_liveness_lock,
)

AFTER = "after"
# The CLI prints its own summary from the StepReports, so Dagster's console logger stays silent
# (a failed Step would otherwise print a full stack trace); the run's events are still stored.
QUIET_CONSOLE = {"loggers": {"console": {"config": {"log_level": "CRITICAL"}}}}

type LivenessLock = Callable[[str, str], AbstractContextManager[None]]


class JobCompileError(Exception):
    """A RunPlan that cannot become a Dagster job, such as a name Dagster does not accept."""


def compile_job(
    plan: RunPlan, sync: Sync, *, reports: MutableMapping[str, StepReport] | None = None
) -> JobDefinition:
    """One op per Step, each waiting for the one before it; every StepReport lands in `reports`.

    The Sync and the Steps' resolved connections reach the ops only through this closure, so no
    secret is ever part of Dagster run config.
    """
    sink: MutableMapping[str, StepReport] = {} if reports is None else reports
    try:
        ops = [_step_op(task, sync, sink) for task in plan.steps]
        dependencies = {
            later.name: {AFTER: DependencyDefinition(earlier.name)}
            for earlier, later in zip(ops, ops[1:], strict=False)
        }
        return GraphDefinition(
            name=plan.pipeline, node_defs=ops, dependencies=dependencies
        ).to_job()
    except DagsterInvalidDefinitionError as error:
        message = str(error)
    raise JobCompileError(f"Pipeline {plan.pipeline}: {message}")


class DagsterOrchestrator:
    """Runs a RunPlan as a Dagster job, recorded in the instance DAGSTER_HOME points to.

    Each run is tagged RELEASE_TAG with `release`, the Project folder the run reads, and
    ENVIRONMENT_TAG with the plan's Environment. On Postgres run storage the run holds its Run
    Liveness Lock from before it starts until it is finished, and is tagged LIVENESS_TAG; when
    the lock cannot be taken the run goes ahead untagged.
    """

    def __init__(self, release: Path, liveness_lock: LivenessLock = hold_liveness_lock) -> None:
        self.release = release
        self.liveness_lock = liveness_lock

    def execute(self, plan: RunPlan, sync: Sync) -> RunResult:
        reports: dict[str, StepReport] = {}
        job = compile_job(plan, sync, reports=reports)
        run_id = make_new_run_id()
        tags = {RELEASE_TAG: str(self.release), ENVIRONMENT_TAG: plan.environment}
        with _instance() as instance, ExitStack() as liveness:
            if self._hold_liveness(liveness, instance, run_id):
                tags[LIVENESS_TAG] = LIVENESS_HELD
            job.execute_in_process(
                instance=instance,
                raise_on_error=False,
                run_config=QUIET_CONSOLE,
                run_id=run_id,
                tags=tags,
            )
        steps = tuple(
            reports.get(task.name, StepReport(task.name, StepStatus.SKIPPED)) for task in plan.steps
        )
        return RunResult(plan.pipeline, plan.environment, steps)

    def _hold_liveness(self, stack: ExitStack, instance: DagsterInstance, run_id: str) -> bool:
        dsn = getattr(instance.run_storage, "postgres_url", None)
        if not isinstance(dsn, str):
            return False
        try:
            stack.enter_context(self.liveness_lock(dsn, run_id))
        except LivenessUnavailable:
            return False
        return True


def _instance() -> DagsterInstance:
    if os.environ.get("DAGSTER_HOME"):
        return DagsterInstance.get()
    return DagsterInstance.ephemeral()


def _step_op(task: StepTask, sync: Sync, reports: MutableMapping[str, StepReport]) -> OpDefinition:
    @op(name=task.name, ins={AFTER: In(Nothing)}, out=Out(Nothing))
    def run(context: OpExecutionContext) -> None:
        report = _report(task, sync)
        reports[task.name] = report
        metadata = _check_metadata(report.checks)
        if report.status is not StepStatus.PASSED:
            raise Failure(description=report.error, metadata=metadata, allow_retries=False)
        context.add_output_metadata(metadata)

    return run


def _report(task: StepTask, sync: Sync) -> StepReport:
    try:
        return run_step(task, sync)
    except Exception as error:
        kind = type(error).__name__
    # Only the type is kept: an error that is not a StepError was never redacted.
    return StepReport(task.name, StepStatus.FAILED, error=f"Step {task.name}: unexpected {kind}")


def _check_metadata(checks: Iterable[CheckResult]) -> dict[str, MetadataValue]:
    return {
        f"{check.table}.{check.check}": MetadataValue.json(
            {
                "check": str(check.check),
                "table": check.table,
                "status": str(check.status),
                "message": check.message,
            }
        )
        for check in checks
    }
