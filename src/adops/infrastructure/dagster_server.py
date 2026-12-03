"""Dagster jobs and schedules for the Server, one job per Pipeline.

A retry starts at the Failed Step; Steps that passed in an earlier try are not re-run. A run
keeps holding its Run Slot while it waits. Every job is tagged with its Pipeline's name, which
server/dagster.yaml limits to one run at a time; DuckDB jobs also carry the serial tag, which
limits the whole Server to one run.
"""

import shutil
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from dagster import (
    DagsterEventType,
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
    RunFailureSensorContext,
    RunRecord,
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
    run_failure_sensor,
)
from dagster._core.scheduler.instigation import InstigatorType
from dagster._core.storage.dagster_run import FINISHED_STATUSES, NOT_FINISHED_STATUSES, DagsterRun

from adops.application.alerts import (
    DEAD_RUN_MESSAGE,
    AlertSender,
    notify_disk_alert,
    notify_disk_recovered,
)
from adops.application.ports import SUCCEEDED, RunResult
from adops.domain.disk_alert import DiskAlertAction, decide_disk_alert
from adops.domain.schedule import Schedule
from adops.infrastructure.heartbeat import heartbeat_failed
from adops.infrastructure.run_liveness import (
    ENVIRONMENT_TAG,
    LIVENESS_HELD,
    LIVENESS_TAG,
    LivenessUnavailable,
    probe_dead,
)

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
DEAD_RUN_FAILURE = "Marked failed by the Server: the process running it had stopped."
RELEASE_TAG = "adops/release"
PIPELINE_TAG = "adops/pipeline"
SERIAL_TAG = "adops/serial"
SERIAL_WAREHOUSE_TYPES = frozenset({"duckdb"})
FRESHNESS_SENSOR = "adops_freshness_check"
WORKER_LOST_SENSOR = "adops_worker_lost_alert"
DEAD_RUN_SENSOR = "adops_dead_run_check"
HISTORY_PURGE_SENSOR = "adops_history_purge"
HEARTBEAT_SENSOR = "adops_heartbeat"
HEARTBEAT_INTERVAL_SECONDS = 60
DISK_SENSOR = "adops_disk_alert"
DISK_INTERVAL_SECONDS = 60
DEFAULT_DISK_ALERT_PERCENT = 85
DISK_ALERTED = "alerted"
DISK_CLEAR = "clear"
NO_ALERT_WEBHOOK = "no alert webhook set"
DEFAULT_FRESHNESS_INTERVAL_SECONDS = 60
DEFAULT_DEAD_RUN_INTERVAL_SECONDS = 60
DEFAULT_RUN_HISTORY_DAYS = 30
HISTORY_PURGE_INTERVAL_SECONDS = 3600
PURGE_BATCH_LIMIT = 200
NOTHING_TO_REPORT = "freshness checked: nothing to report"
NO_DEAD_RUNS = "dead runs checked: none found"
UNKNOWN_ENVIRONMENT = "unknown"

Runner = Callable[[str, str | None], RunResult]
"""Runs a Pipeline by name, starting at the given Step, or at the first Step for None."""

LivenessProbe = Callable[[DagsterInstance, str], AbstractContextManager[bool]]
"""Probes a run's Run Liveness Lock: yields True when no process holds it, keeping it meanwhile."""

DeadRunNotifier = Callable[[str, str], object]
"""Called with the Pipeline name and the Environment of each dead run marked failed."""


@dataclass(frozen=True)
class DiskCheck:
    folder: Path
    """The Server folder: its filesystem holds the releases, the Run Logs and DuckDB files."""
    threshold: int
    sender: Callable[[], AlertSender | None]
    """Called on each tick; None when no alert webhook URL is set."""


class ServedPipeline(NamedTuple):
    job: str
    """The Pipeline file's stem: the Dagster job name and what `run` is called with."""
    name: str
    """The Pipeline's `name:`, which its Pipeline Lock is keyed by."""
    schedule: Schedule | None


def build_server_definitions(
    pipelines: Sequence[ServedPipeline],
    time_zone: str,
    run: Runner,
    on_failure: Callable[[RunResult], None],
    *,
    release: str,
    warehouse_type: str,
    retry_delay_seconds: int = RETRY_DELAY_SECONDS,
    check_freshness: Callable[[], str | None] | None = None,
    freshness_interval_seconds: int = DEFAULT_FRESHNESS_INTERVAL_SECONDS,
    resume_points: dict[str, str | None] | None = None,
    on_worker_lost: Callable[[str], object] | None = None,
    on_dead_run: DeadRunNotifier | None = None,
    dead_run_interval_seconds: int = DEFAULT_DEAD_RUN_INTERVAL_SECONDS,
    probe: LivenessProbe | None = None,
    run_history_days: int = DEFAULT_RUN_HISTORY_DAYS,
    heartbeat: Callable[[], str] | None = None,
    check_disk: DiskCheck | None = None,
) -> Definitions:
    """`run` reads any secret itself, inside the run worker; none goes into run config or tags.

    `warehouse_type` is the served Environment's Warehouse type; on DuckDB every job is serial.
    `release` is the Project folder `run` reads; each run is tagged RELEASE_TAG with it.
    `check_freshness`, when given, runs on every tick of a sensor the daemon starts by itself.
    `on_worker_lost`, when given, is called with the job name of each run that failed because its
    process stopped, which no Step could report.
    `on_dead_run`, when given, adds a sensor that marks a CLI run holding no Run Liveness Lock
    FAILURE and calls `on_dead_run` once for it.
    `run_history_days` is the Retention Period: an hourly sensor deletes runs that finished
    longer ago, with their logs, and older schedule ticks.
    `heartbeat`, when given, is called once a minute by a sensor and returns the tick's text;
    it reads and pings the Heartbeat URL itself, so the URL never enters Dagster.
    `check_disk`, when given, adds a sensor that sends one Disk Alert when the folder's disk use
    reaches the threshold and one Recovery Notice when it drops below; the sensor cursor keeps
    whether an alert is outstanding, so a daemon restart does not alert again.
    `resume_points` holds, per Dagster run id, the Step a waiting retry starts at. It lives only
    in the worker process: a crash loses it, and max_resume_run_attempts 0 then fails the run.
    """
    points = {} if resume_points is None else resume_points
    serial = warehouse_type in SERIAL_WAREHOUSE_TYPES
    jobs = [
        _pipeline_job(
            job_name,
            _job_tags(name, serial),
            run,
            on_failure,
            release,
            retry_delay_seconds,
            points,
        )
        for job_name, name, _ in pipelines
    ]
    schedules = [
        _schedule(job_def, schedule, time_zone)
        for job_def, (_, _, schedule) in zip(jobs, pipelines, strict=True)
        if schedule is not None
    ]
    sensors = [_history_purge_sensor(run_history_days)]
    if check_freshness is not None:
        sensors.append(_freshness_sensor(check_freshness, freshness_interval_seconds))
    if on_worker_lost is not None:
        sensors.append(_worker_lost_sensor(on_worker_lost))
    if on_dead_run is not None:
        sensors.append(_dead_run_sensor(on_dead_run, probe or probe_run, dead_run_interval_seconds))
    if heartbeat is not None:
        sensors.append(_heartbeat_sensor(heartbeat))
    if check_disk is not None:
        sensors.append(_disk_sensor(check_disk))
    return Definitions(jobs=jobs, schedules=schedules, sensors=sensors)


def clear_stale_runs(
    instance: DagsterInstance,
    notify: Callable[[str], object],
    probe: LivenessProbe | None = None,
) -> list[str]:
    """Marks every dead STARTING/STARTED run of this instance FAILURE, then calls `notify` per run.

    Safe only before the daemon starts: daemon runs execute only inside the daemon container
    (QueuedRunCoordinator with DefaultRunLauncher), so any such run at that moment is dead. A CLI
    run tagged LIVENESS_TAG runs in a process of its own, so it is marked only when its Run
    Liveness Lock is free; one whose lock cannot be probed is left for the Dead Run Sensor.
    QUEUED and NOT_STARTED runs are left for the coordinator to launch. Every run is marked
    before any alert is sent, so a failing `notify` never leaves a run STARTED.
    """
    probe_lock = probe or probe_run
    pipelines: list[str] = []
    for run in instance.get_runs(filters=RunsFilter(statuses=STALE)):
        if LIVENESS_TAG not in run.tags:
            instance.report_run_failed(run, message=STALE_RUN_FAILURE)
            pipelines.append(run.job_name)
            continue
        try:
            marked = fail_if_dead(instance, run.run_id, probe_lock, STALE_RUN_FAILURE)
        except LivenessUnavailable:
            marked = None
        if marked is not None:
            pipelines.append(marked.job_name)
    for pipeline in pipelines:
        notify(pipeline)
    return pipelines


def probe_run(instance: DagsterInstance, run_id: str) -> AbstractContextManager[bool]:
    """Probes on the instance's own run-storage Postgres, where CLI runs take their lock."""
    dsn = getattr(instance.run_storage, "postgres_url", None)
    if not isinstance(dsn, str):
        raise LivenessUnavailable()
    return probe_dead(dsn, run_id)


def fail_if_dead(
    instance: DagsterInstance, run_id: str, probe: LivenessProbe, message: str
) -> DagsterRun | None:
    """Marks the run FAILURE when its lock is free and it is still unfinished; returns it if so.

    The run is read again while the probe holds the lock: a run that finished between being
    listed and being probed has freed its lock too, and must stay as it finished.
    """
    with probe(instance, run_id) as dead:
        if not dead:
            return None
        run = instance.get_run_by_id(run_id)
        if run is None or run.is_finished:
            return None
        instance.report_run_failed(run, message=message)
        return run


def worker_lost(instance: DagsterInstance, run_id: str, failure_message: str | None) -> bool:
    """A failed run whose process stopped: no Step failed, and no sweep or sensor marked it.

    A failing Step already alerted from inside the run, and the sweep and the Dead Run Sensor
    alert for what they mark.
    """
    if failure_message in (STALE_RUN_FAILURE, DEAD_RUN_FAILURE):
        return False
    failed_steps = instance.get_records_for_run(
        run_id, of_type=DagsterEventType.STEP_FAILURE, limit=1
    )
    return not failed_steps.records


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


def unfinished_runs(instance: DagsterInstance, environment: str) -> int:
    """Unfinished runs tagged with `environment`, or with no ENVIRONMENT_TAG: a Server's own
    scheduled runs carry none, so they count for whichever Environment asks."""
    runs = instance.get_runs(filters=RunsFilter(statuses=list(NOT_FINISHED_STATUSES)))
    return sum(1 for run in runs if run.tags.get(ENVIRONMENT_TAG, environment) == environment)


@dataclass(frozen=True)
class PurgedHistory:
    runs: int
    schedules: int
    """Schedules whose ticks older than the cutoff were deleted."""


def purge_history(instance: DagsterInstance, cutoff: datetime, batch_limit: int) -> PurgedHistory:
    """Deletes at most `batch_limit` runs that finished before `cutoff`, then old schedule ticks.

    Dagster itself keeps runs, their event logs and compute logs forever. A run is old by when it
    ended, not when it started: a long backfill that ended yesterday is kept. Unfinished runs are
    never touched.
    """
    runs = _purge_runs(instance, cutoff, batch_limit)
    schedules = instance.all_instigator_state(instigator_type=InstigatorType.SCHEDULE)
    for state in schedules:
        instance.purge_ticks(state.instigator_origin_id, state.selector_id, cutoff.timestamp())
    return PurgedHistory(runs=runs, schedules=len(schedules))


def _purge_runs(instance: DagsterInstance, cutoff: datetime, batch_limit: int) -> int:
    # A run updated before the cutoff may still have ended after it, or have no end time.
    # Paging past the last such kept run means a batch full of them never stalls the purge.
    finished_before = RunsFilter(statuses=FINISHED_STATUSES, updated_before=cutoff)
    deleted = 0
    after: str | None = None
    while deleted < batch_limit:
        page = instance.get_run_records(
            finished_before, limit=batch_limit - deleted, ascending=True, cursor=after
        )
        if not page:
            break
        for record in page:
            if _ended_before(record, cutoff):
                run_id = record.dagster_run.run_id
                instance.compute_log_manager.delete_logs(prefix=[run_id])
                instance.delete_run(run_id)
                deleted += 1
            else:
                after = record.dagster_run.run_id
    return deleted


def _ended_before(record: RunRecord, cutoff: datetime) -> bool:
    return record.end_time is not None and record.end_time < cutoff.timestamp()


def _job_tags(pipeline: str, serial: bool) -> dict[str, str]:
    """Job-level tags, so the run queue sees them before the run starts."""
    return {PIPELINE_TAG: pipeline, SERIAL_TAG: "true"} if serial else {PIPELINE_TAG: pipeline}


def _pipeline_job(
    name: str,
    tags: dict[str, str],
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

    @job(name=name, executor_def=in_process_executor, tags=tags)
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


def _worker_lost_sensor(notify: Callable[[str], object]) -> SensorDefinition:
    @run_failure_sensor(name=WORKER_LOST_SENSOR, default_status=DefaultSensorStatus.RUNNING)
    def alert(context: RunFailureSensorContext) -> None:
        run = context.dagster_run
        if worker_lost(context.instance, run.run_id, context.failure_event.message):
            notify(run.job_name)

    return alert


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


def _dead_run_sensor(
    notify: DeadRunNotifier, probe: LivenessProbe, interval: int
) -> SensorDefinition:
    def evaluate(context: SensorEvaluationContext) -> SkipReason:
        running = context.instance.get_runs(
            filters=RunsFilter(
                statuses=[DagsterRunStatus.STARTED], tags={LIVENESS_TAG: LIVENESS_HELD}
            )
        )
        lines: list[str] = []
        for run in running:
            try:
                marked = fail_if_dead(context.instance, run.run_id, probe, DEAD_RUN_FAILURE)
                if marked is not None:
                    notify(marked.job_name, marked.tags.get(ENVIRONMENT_TAG, UNKNOWN_ENVIRONMENT))
                    lines.append(f"Pipeline {marked.job_name}: {DEAD_RUN_MESSAGE}")
            except Exception as error:
                # Only the type: a probe error may hold the metadata DSN.
                lines.append(type(error).__name__)
        return SkipReason("\n".join(lines) or NO_DEAD_RUNS)

    return SensorDefinition(
        name=DEAD_RUN_SENSOR,
        evaluation_fn=evaluate,
        minimum_interval_seconds=interval,
        default_status=DefaultSensorStatus.RUNNING,
    )


def _history_purge_sensor(days: int) -> SensorDefinition:
    """Purges inside the sensor tick, so the purge itself takes no Run Slot and leaves no run."""

    def evaluate(context: SensorEvaluationContext) -> SkipReason:
        cutoff = datetime.now(UTC) - timedelta(days=days)
        try:
            purged = purge_history(context.instance, cutoff, PURGE_BATCH_LIMIT)
        except Exception as error:
            # Only the type: a storage error may hold the metadata DSN.
            return SkipReason(type(error).__name__)
        return SkipReason(
            f"history purged: {purged.runs} runs older than {days} days, "
            f"ticks of {purged.schedules} schedules"
        )

    return SensorDefinition(
        name=HISTORY_PURGE_SENSOR,
        evaluation_fn=evaluate,
        minimum_interval_seconds=HISTORY_PURGE_INTERVAL_SECONDS,
        default_status=DefaultSensorStatus.RUNNING,
    )


def _heartbeat_sensor(beat: Callable[[], str]) -> SensorDefinition:
    def evaluate(_: SensorEvaluationContext) -> SkipReason:
        try:
            return SkipReason(beat())
        except Exception as error:
            return SkipReason(heartbeat_failed(error))

    return SensorDefinition(
        name=HEARTBEAT_SENSOR,
        evaluation_fn=evaluate,
        minimum_interval_seconds=HEARTBEAT_INTERVAL_SECONDS,
        default_status=DefaultSensorStatus.RUNNING,
    )


def disk_used_percent(folder: Path) -> int:
    """Rounded up from used / (used + free), as df's Use% is, so blocks reserved for root count
    as neither and the alert fires at the number the user sees in df."""
    usage = shutil.disk_usage(folder)
    return -(-usage.used * 100 // (usage.used + usage.free))


def _disk_sensor(check: DiskCheck) -> SensorDefinition:
    def evaluate(context: SensorEvaluationContext) -> SkipReason:
        try:
            return SkipReason(_disk_tick(context, check))
        except Exception as error:
            # Only the type: the error may hold the folder or the webhook URL.
            return SkipReason(f"disk check failed ({type(error).__name__})")

    return SensorDefinition(
        name=DISK_SENSOR,
        evaluation_fn=evaluate,
        minimum_interval_seconds=DISK_INTERVAL_SECONDS,
        default_status=DefaultSensorStatus.RUNNING,
    )


def _disk_tick(context: SensorEvaluationContext, check: DiskCheck) -> str:
    sender = check.sender()
    if sender is None:
        return NO_ALERT_WEBHOOK
    used = disk_used_percent(check.folder)
    level = f"disk {used}% full, Disk Alert at {check.threshold}%"
    action = decide_disk_alert(context.cursor == DISK_ALERTED, used, check.threshold)
    if action is DiskAlertAction.NOTHING:
        return level
    if action is DiskAlertAction.SEND_ALERT:
        problem = notify_disk_alert(used, check.threshold, sender)
        cursor, sent = DISK_ALERTED, "Disk Alert sent"
    else:
        problem = notify_disk_recovered(used, check.threshold, sender)
        cursor, sent = DISK_CLEAR, "Recovery Notice sent"
    if problem:
        # The cursor is left as it was, so the next tick sends again.
        return f"{level}: {problem}"
    context.update_cursor(cursor)
    return f"{level}: {sent}"
