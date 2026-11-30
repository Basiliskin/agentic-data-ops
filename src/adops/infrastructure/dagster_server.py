"""Dagster jobs and schedules for the Server, one job per Pipeline.

A retry starts at the Failed Step; Steps that passed in an earlier try are not re-run. A run
keeps holding the Server's single run slot while it waits, so other Pipelines queue behind it.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from dagster import (
    DagsterInstance,
    DagsterRunStatus,
    DefaultScheduleStatus,
    DefaultSensorStatus,
    Definitions,
    Failure,
    JobDefinition,
    MetadataValue,
    OpExecutionContext,
    RetryRequested,
    RunRequest,
    RunsFilter,
    ScheduleDefinition,
    ScheduleEvaluationContext,
    SensorDefinition,
    SensorEvaluationContext,
    SkipReason,
    in_process_executor,
    job,
    op,
)
from dagster._core.storage.dagster_run import NOT_FINISHED_STATUSES

from adops.application.ports import SUCCEEDED, RunResult
from adops.domain.schedule import Schedule

MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 300
IN_PROGRESS = [
    DagsterRunStatus.QUEUED,
    DagsterRunStatus.NOT_STARTED,
    DagsterRunStatus.STARTING,
    DagsterRunStatus.STARTED,
]
STALE = [DagsterRunStatus.STARTING, DagsterRunStatus.STARTED]
STALE_RUN_FAILURE = "Marked failed when the Server started: the run was left running by a crash."
RELEASE_TAG = "adops/release"
FRESHNESS_SENSOR = "adops_freshness_check"
DEFAULT_FRESHNESS_INTERVAL_SECONDS = 60
NOTHING_TO_REPORT = "freshness checked: nothing to report"

Runner = Callable[[str, str | None], RunResult]
"""Runs a Pipeline by name, starting at the given Step, or at the first Step for None."""


def build_server_definitions(
    pipelines: Sequence[tuple[str, Schedule | None]],
    time_zone: str,
    run: Runner,
    on_failure: Callable[[RunResult], None],
    *,
    release: str,
    retry_delay_seconds: int = RETRY_DELAY_SECONDS,
    check_freshness: Callable[[], str | None] | None = None,
    freshness_interval_seconds: int = DEFAULT_FRESHNESS_INTERVAL_SECONDS,
    resume_points: dict[str, str | None] | None = None,
) -> Definitions:
    """`run` reads any secret itself, inside the run worker; none goes into run config or tags.

    `release` is the Project folder `run` reads; each run is tagged RELEASE_TAG with it.
    `check_freshness`, when given, runs on every tick of a sensor the daemon starts by itself.
    `resume_points` holds, per Dagster run id, the Step a waiting retry starts at. It lives only
    in the worker process: a crash loses it, and max_resume_run_attempts 0 then fails the run.
    """
    points = {} if resume_points is None else resume_points
    jobs = [
        _pipeline_job(name, run, on_failure, release, retry_delay_seconds, points)
        for name, _ in pipelines
    ]
    schedules = [
        _schedule(job_def, schedule, time_zone)
        for job_def, (_, schedule) in zip(jobs, pipelines, strict=True)
        if schedule is not None
    ]
    sensors = (
        []
        if check_freshness is None
        else [_freshness_sensor(check_freshness, freshness_interval_seconds)]
    )
    return Definitions(jobs=jobs, schedules=schedules, sensors=sensors)


def clear_stale_runs(instance: DagsterInstance, notify: Callable[[str], object]) -> list[str]:
    """Marks every STARTING/STARTED run of this instance FAILURE, then calls `notify` per run.

    Safe only before the daemon starts: runs execute only inside the daemon container
    (QueuedRunCoordinator with DefaultRunLauncher), so any such run at that moment is dead.
    QUEUED and NOT_STARTED runs are left for the coordinator to launch. Every run is marked
    before any alert is sent, so a failing `notify` never leaves a run STARTED.
    """
    stale = instance.get_runs(filters=RunsFilter(statuses=STALE))
    for run in stale:
        instance.report_run_failed(run, message=STALE_RUN_FAILURE)
    pipelines = [run.job_name for run in stale]
    for pipeline in pipelines:
        notify(pipeline)
    return pipelines


@dataclass(frozen=True)
class ReleasesInUse:
    names: frozenset[str]
    untagged_run_in_progress: bool


def in_use_release_folders(instance: DagsterInstance, releases: PurePosixPath) -> ReleasesInUse:
    """Names of the folders in `releases` that unfinished runs read, from their RELEASE_TAG.

    A run waiting for a retry stays STARTED, so it counts. A tag outside `releases` (a Branch run
    from a pull-request checkout) protects nothing. A run with no tag (started before runs were
    tagged, or not yet at its op) may read any folder, which `untagged_run_in_progress` reports.
    """
    names: set[str] = set()
    untagged = False
    for run in instance.get_runs(filters=RunsFilter(statuses=list(NOT_FINISHED_STATUSES))):
        tag = run.tags.get(RELEASE_TAG)
        if tag is None:
            untagged = True
        elif PurePosixPath(tag).parent == releases:
            names.add(PurePosixPath(tag).name)
    return ReleasesInUse(frozenset(names), untagged)


def _pipeline_job(
    name: str,
    run: Runner,
    on_failure: Callable[[RunResult], None],
    release: str,
    retry_delay_seconds: int,
    resume_points: dict[str, str | None],
) -> JobDefinition:
    # Op names must be unique across the whole code location, not only within one job.
    @op(name=f"run_{name}")
    def run_pipeline(context: OpExecutionContext) -> None:
        context.instance.add_run_tags(context.run_id, {RELEASE_TAG: release})
        previous = resume_points.pop(context.run_id, None)
        result = run(name, previous)
        metadata = {step.name: MetadataValue.text(str(step.status)) for step in result.steps}
        if result.succeeded:
            context.add_output_metadata(metadata)
            return
        if result.retryable and context.retry_number < MAX_RETRIES:
            resume_points[context.run_id] = result.resume_from(previous)
            raise RetryRequested(max_retries=MAX_RETRIES, seconds_to_wait=retry_delay_seconds)
        on_failure(result)
        raise Failure(description=_first_error(result), metadata=metadata, allow_retries=False)

    @job(name=name, executor_def=in_process_executor)
    def pipeline_job() -> None:
        run_pipeline()

    return pipeline_job


def _first_error(result: RunResult) -> str:
    failed = next(step for step in result.steps if step.status not in SUCCEEDED)
    return failed.error or f"Pipeline {result.pipeline}: Step {failed.name} {failed.status}"


def _schedule(job_def: JobDefinition, schedule: Schedule, time_zone: str) -> ScheduleDefinition:
    def evaluate(context: ScheduleEvaluationContext) -> RunRequest | SkipReason:
        in_progress = context.instance.get_runs(
            filters=RunsFilter(job_name=job_def.name, statuses=IN_PROGRESS), limit=1
        )
        if in_progress:
            return SkipReason(f"Pipeline {job_def.name} is still running")
        return RunRequest()

    return ScheduleDefinition(
        name=f"{job_def.name}_schedule",
        job=job_def,
        cron_schedule=schedule.cron,
        execution_timezone=time_zone,
        default_status=DefaultScheduleStatus.RUNNING,
        execution_fn=evaluate,
    )


def _freshness_sensor(check: Callable[[], str | None], interval: int) -> SensorDefinition:
    def evaluate(_: SensorEvaluationContext) -> SkipReason:
        try:
            text = check()
        except Exception as error:
            # Only the type: a raised error may hold a DSN or the webhook URL.
            text = f"freshness check failed ({type(error).__name__})"
        return SkipReason(text or NOTHING_TO_REPORT)

    return SensorDefinition(
        name=FRESHNESS_SENSOR,
        evaluation_fn=evaluate,
        minimum_interval_seconds=interval,
        default_status=DefaultSensorStatus.RUNNING,
    )
