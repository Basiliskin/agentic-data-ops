"""The Server's Dagster code location: `defs` for the one Environment in ADOPS_ENVIRONMENT.

`defs` is built on first access, not at import, so importing this module reads no file and no
environment variable.
"""

import os
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path

from adops.application.alerts import (
    AlertSender,
    failure_alert,
    notify_dead_run,
    notify_failure,
    notify_worker_lost,
)
from adops.application.freshness_check import check_freshness
from adops.application.ports import (
    ResolvedDuckDb,
    RunResult,
    RunTelemetry,
    StepReport,
    StepStatus,
    WarehouseLocked,
)
from adops.application.run_pipeline import InOrderOrchestrator
from adops.domain.environment import Environment
from adops.domain.loader import load_pipeline, load_project_settings
from adops.domain.pipeline import Pipeline
from adops.domain.schedule import runs_on_schedule
from adops.domain.secret_reference import SecretReference
from adops.infrastructure.dagster_server import (
    DEFAULT_DEAD_RUN_INTERVAL_SECONDS,
    DEFAULT_DISK_ALERT_PERCENT,
    DEFAULT_FRESHNESS_INTERVAL_SECONDS,
    DEFAULT_RUN_HISTORY_DAYS,
    Definitions,
    DiskCheck,
    Runner,
    ServedPipeline,
    build_server_definitions,
)
from adops.infrastructure.freshness_state_store import WarehouseFreshnessStore
from adops.infrastructure.heartbeat import HEARTBEAT_URL_VARIABLE, HeartbeatPinger
from adops.infrastructure.webhook_alerts import WebhookAlertSender
from adops.interface.run_command import (
    RUN_ERRORS,
    build_clock,
    build_otel_export,
    build_warehouse_lock,
    error_lines,
    export_run_lines,
    pipeline_files,
    project_env,
    read_settings,
    resolve_environment_warehouse,
    run_in_environment,
)
from adops.interface.validate_command import validate_project

PROJECT_VARIABLE = "ADOPS_PROJECT"
ENVIRONMENT_VARIABLE = "ADOPS_ENVIRONMENT"
NOT_SCHEDULED = (
    "ADOPS_ENVIRONMENT must be stage or prod; got an Environment that cannot run on a Schedule"
)
ALERTS_OFF = "alerts are off: no webhook URL is set"
FRESHNESS_INTERVAL_VARIABLE = "ADOPS_FRESHNESS_CHECK_SECONDS"
BAD_FRESHNESS_INTERVAL = (
    f"{FRESHNESS_INTERVAL_VARIABLE} must be a whole number of seconds, 1 or more"
)
DEAD_RUN_INTERVAL_VARIABLE = "ADOPS_DEAD_RUN_CHECK_SECONDS"
BAD_DEAD_RUN_INTERVAL = f"{DEAD_RUN_INTERVAL_VARIABLE} must be a whole number of seconds, 1 or more"
RUN_HISTORY_DAYS_VARIABLE = "ADOPS_RUN_HISTORY_DAYS"
BAD_RUN_HISTORY_DAYS = f"{RUN_HISTORY_DAYS_VARIABLE} must be a whole number of days, 1 or more"
DISK_ALERT_PERCENT_VARIABLE = "ADOPS_DISK_ALERT_PERCENT"
BAD_DISK_ALERT_PERCENT = f"{DISK_ALERT_PERCENT_VARIABLE} must be a whole number from 1 to 99"
WAREHOUSE_BUSY = "skipped: a run holds the Warehouse lock"


class ServerConfigError(Exception):
    pass


def load_definitions(environ: Mapping[str, str]) -> Definitions:
    project = Path(environ.get(PROJECT_VARIABLE) or Path.cwd()).resolve()
    environment = environ.get(ENVIRONMENT_VARIABLE, "")
    if not runs_on_schedule(environment):
        raise ServerConfigError(NOT_SCHEDULED)
    problems = validate_project(project, None).problems
    if problems:
        raise ServerConfigError("\n".join(problems))
    settings = load_project_settings(read_settings(project))
    if environment not in settings.environments:
        raise ServerConfigError(
            f"{ENVIRONMENT_VARIABLE}: Environment {environment} is not in adops.yaml"
        )
    interval = _whole_number(
        environ.get(FRESHNESS_INTERVAL_VARIABLE) or None,
        DEFAULT_FRESHNESS_INTERVAL_SECONDS,
        BAD_FRESHNESS_INTERVAL,
    )
    dead_run_interval = _whole_number(
        environ.get(DEAD_RUN_INTERVAL_VARIABLE),
        DEFAULT_DEAD_RUN_INTERVAL_SECONDS,
        BAD_DEAD_RUN_INTERVAL,
    )
    run_history_days = _whole_number(
        environ.get(RUN_HISTORY_DAYS_VARIABLE),
        DEFAULT_RUN_HISTORY_DAYS,
        BAD_RUN_HISTORY_DAYS,
    )
    disk_alert_percent = _whole_number(
        environ.get(DISK_ALERT_PERCENT_VARIABLE) or None,
        DEFAULT_DISK_ALERT_PERCENT,
        BAD_DISK_ALERT_PERCENT,
    )
    if disk_alert_percent > 99:
        raise ServerConfigError(BAD_DISK_ALERT_PERCENT)
    pipelines = _pipelines(project)
    first_steps = {name: pipeline.steps[0].name for name, pipeline in pipelines.items()}
    return build_server_definitions(
        [
            ServedPipeline(stem, pipeline.name, pipeline.schedule)
            for stem, pipeline in pipelines.items()
        ],
        settings.timezone,
        _runner(project, environment, first_steps),
        _on_failure(project, settings.alert_webhook_env),
        release=str(project),
        warehouse_type=settings.environments[environment].warehouse.type,
        check_freshness=_freshness_checker(
            project,
            environment,
            settings.environments[environment],
            [pipeline for pipeline in pipelines.values() if pipeline.schedule is not None],
            settings.alert_webhook_env,
        ),
        freshness_interval_seconds=interval,
        on_worker_lost=_worker_lost_notifier(project, environment, settings.alert_webhook_env),
        on_dead_run=_dead_run_notifier(project, settings.alert_webhook_env),
        dead_run_interval_seconds=dead_run_interval,
        run_history_days=run_history_days,
        heartbeat=_heartbeat(project),
        check_disk=DiskCheck(
            _server_folder(environ),
            disk_alert_percent,
            _alert_sender(project, settings.alert_webhook_env),
        ),
    )


def _whole_number(value: str | None, default: int, problem: str) -> int:
    if value is None:
        return default
    if not value.isdigit() or int(value) < 1:
        raise ServerConfigError(problem)
    return int(value)


def _server_folder(environ: Mapping[str, str]) -> Path:
    """The parent of ADOPS_PROJECT as written: resolving would follow `current` into releases."""
    return Path(environ.get(PROJECT_VARIABLE) or Path.cwd()).absolute().parent


def _alert_sender(
    project: Path, webhook: SecretReference | None
) -> Callable[[], AlertSender | None]:
    def sender() -> AlertSender | None:
        url = project_env(project).get(webhook.name) if webhook else None
        return WebhookAlertSender(url) if url else None

    return sender


def _pipelines(project: Path) -> dict[str, Pipeline]:
    return {
        path.stem: load_pipeline(path.read_text(encoding="utf-8"))
        for path in pipeline_files(project)
    }


def _runner(project: Path, environment: str, first_steps: Mapping[str, str]) -> Runner:
    def run(pipeline: str, resume_from: str | None) -> RunResult:
        # Built per run, so a retry is its own trace; the Server writes no Run Log file.
        telemetry = build_otel_export(project_env(project), environment)
        result = _run_once(
            project, pipeline, environment, first_steps[pipeline], resume_from, telemetry
        )
        export_run_lines(project, result, telemetry)
        return result

    return run


def _run_once(
    project: Path,
    pipeline: str,
    environment: str,
    first_step: str,
    resume_from: str | None,
    telemetry: RunTelemetry | None,
) -> RunResult:
    # A run waiting for its lock holds its Run Slot. On Postgres that is only its own Pipeline's
    # slot; on DuckDB it is the Server's one slot, so later runs queue behind it. This is accepted.
    try:
        return run_in_environment(
            project,
            pipeline,
            environment,
            InOrderOrchestrator(),
            telemetry=telemetry,
            resume_from=resume_from,
        )
    except RUN_ERRORS as error:
        message = "; ".join(error_lines(error))
    except Exception as error:
        # Only the type: an unexpected error was never redacted and may hold a secret.
        message = type(error).__name__
    failed = StepReport(first_step, StepStatus.FAILED, error=message)
    return RunResult(pipeline, environment, (failed,))


def _on_failure(project: Path, webhook: SecretReference | None) -> Callable[[RunResult], None]:
    if webhook is None or not project_env(project).get(webhook.name):
        print(ALERTS_OFF)
    if webhook is None:
        return print_failure

    def report_and_alert(result: RunResult) -> None:
        print_failure(result)
        # Read on each failure, inside the run worker, so the URL never enters Dagster config.
        url = project_env(project).get(webhook.name)
        if not url:
            return
        problem = notify_failure(result, WebhookAlertSender(url))
        if problem:
            print(problem, file=sys.stderr)

    return report_and_alert


def _worker_lost_notifier(
    project: Path, environment: str, webhook: SecretReference | None
) -> Callable[[str], None]:
    def notify(pipeline: str) -> None:
        url = project_env(project).get(webhook.name) if webhook else None
        if not url:
            return
        problem = notify_worker_lost(pipeline, environment, WebhookAlertSender(url))
        if problem:
            print(problem, file=sys.stderr)

    return notify


def _heartbeat(project: Path) -> Callable[[], str]:
    """Read on each tick, so a Heartbeat URL changed in .env applies without a reload."""
    pinger = HeartbeatPinger()
    return lambda: pinger.ping(project_env(project).get(HEARTBEAT_URL_VARIABLE))


def _dead_run_notifier(
    project: Path, webhook: SecretReference | None
) -> Callable[[str, str], None]:
    """The Environment comes from the run's tag: stage and prod Servers may share one database."""

    def notify(pipeline: str, environment: str) -> None:
        url = project_env(project).get(webhook.name) if webhook else None
        if not url:
            return
        problem = notify_dead_run(pipeline, environment, WebhookAlertSender(url))
        if problem:
            print(problem, file=sys.stderr)

    return notify


def _freshness_checker(
    project: Path,
    environment: str,
    settings: Environment,
    pipelines: Sequence[Pipeline],
    webhook: SecretReference | None,
) -> Callable[[], str | None]:
    def check() -> str | None:
        try:
            problems = _check_freshness_once(project, environment, settings, pipelines, webhook)
        except WarehouseLocked:
            return WAREHOUSE_BUSY
        except Exception as error:
            # Only the type: store, driver and webhook errors may hold the DSN or the URL.
            return f"freshness check failed ({type(error).__name__})"
        return "\n".join(problems) or None

    return check


def _check_freshness_once(
    project: Path,
    environment: str,
    settings: Environment,
    pipelines: Sequence[Pipeline],
    webhook: SecretReference | None,
) -> list[str]:
    # Read on each tick, so a secret or webhook URL changed in .env applies without a reload.
    env = project_env(project)
    warehouse = resolve_environment_warehouse(settings, env)
    url = env.get(webhook.name) if webhook is not None else None
    store = WarehouseFreshnessStore(
        project, settings.warehouse.type, warehouse, environment=environment
    )
    # DuckDB allows one process at a time, so a tick never waits for a run: it tries once.
    lock: AbstractContextManager[None] = (
        build_warehouse_lock(warehouse, project, environment, timeout=0)
        if isinstance(warehouse, ResolvedDuckDb)
        else nullcontext()
    )
    with lock:
        return check_freshness(
            pipelines,
            environment,
            store,
            store,
            WebhookAlertSender(url) if url else None,
            build_clock(),
        )


def print_failure(result: RunResult) -> None:
    alert = failure_alert(result)
    print(
        f"Pipeline {alert.pipeline} failed in Environment {alert.environment}: "
        f"Step {alert.step}: {alert.message}",
        file=sys.stderr,
    )


def __getattr__(name: str) -> Definitions:
    if name == "defs":
        return load_definitions(os.environ)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
