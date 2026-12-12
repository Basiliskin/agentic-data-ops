"""Alerts the Server sends: names, fixed text, measured sizes and the sanitized Step error only."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from adops.application.ports import SUCCEEDED, RunResult
from adops.domain.heavy_policy import UnapprovedRead, unapproved_text


@dataclass(frozen=True)
class FailureAlert:
    pipeline: str
    environment: str
    step: str
    message: str


STALE_RUN_MESSAGE = "a run left running by a Server crash was marked failed"
DEAD_RUN_MESSAGE = "a run whose process stopped was marked failed"
WORKER_LOST_STEP = "unknown"
WORKER_LOST_MESSAGE = "the run's process stopped before the run finished"


@dataclass(frozen=True)
class StaleRunAlert:
    pipeline: str
    environment: str
    message: str = STALE_RUN_MESSAGE


TABLE_STALE_MESSAGE = "this table has not Loaded within its Stale Limit"
TABLE_RECOVERED_MESSAGE = "this table Loaded again after its Stale Alert"


@dataclass(frozen=True)
class TableStaleAlert:
    pipeline: str
    table: str
    environment: str
    last_loaded: str | None
    stale_limit: str
    message: str = TABLE_STALE_MESSAGE


@dataclass(frozen=True)
class TableRecoveredNotice:
    pipeline: str
    table: str
    environment: str
    last_loaded: str | None
    stale_limit: str
    message: str = TABLE_RECOVERED_MESSAGE


@dataclass(frozen=True)
class DiskAlert:
    used_percent: int
    threshold: int


@dataclass(frozen=True)
class DiskRecoveredNotice:
    used_percent: int
    threshold: int


@dataclass(frozen=True)
class HeavyReadAlert:
    """Sent before a stage or prod Step reads tables whose Heavy Approval is missing or stale."""

    pipeline: str
    environment: str
    step: str
    tables: str


Alert = (
    FailureAlert
    | StaleRunAlert
    | TableStaleAlert
    | TableRecoveredNotice
    | DiskAlert
    | DiskRecoveredNotice
    | HeavyReadAlert
)


class AlertSender(Protocol):
    def send(self, alert: Alert) -> None: ...


def failure_alert(result: RunResult) -> FailureAlert:
    failed = next(step for step in result.steps if step.status not in SUCCEEDED)
    return FailureAlert(
        pipeline=result.pipeline,
        environment=result.environment,
        step=failed.name,
        message=failed.error or str(failed.status),
    )


def notify_failure(result: RunResult, sender: AlertSender) -> str | None:
    return _notify(failure_alert(result), sender)


def notify_worker_lost(pipeline: str, environment: str, sender: AlertSender) -> str | None:
    alert = FailureAlert(pipeline, environment, WORKER_LOST_STEP, WORKER_LOST_MESSAGE)
    return _notify(alert, sender)


def notify_stale_run(pipeline: str, environment: str, sender: AlertSender) -> str | None:
    return _notify(StaleRunAlert(pipeline, environment), sender)


def notify_dead_run(pipeline: str, environment: str, sender: AlertSender) -> str | None:
    return _notify(StaleRunAlert(pipeline, environment, DEAD_RUN_MESSAGE), sender)


def notify_table_stale(
    pipeline: str,
    table: str,
    environment: str,
    last_loaded: datetime | None,
    stale_limit: str,
    sender: AlertSender,
) -> str | None:
    alert = TableStaleAlert(pipeline, table, environment, _iso(last_loaded), stale_limit)
    return _notify(alert, sender)


def notify_table_recovered(
    pipeline: str,
    table: str,
    environment: str,
    last_loaded: datetime | None,
    stale_limit: str,
    sender: AlertSender,
) -> str | None:
    alert = TableRecoveredNotice(pipeline, table, environment, _iso(last_loaded), stale_limit)
    return _notify(alert, sender)


def notify_disk_alert(used_percent: int, threshold: int, sender: AlertSender) -> str | None:
    return _notify(DiskAlert(used_percent, threshold), sender)


def notify_disk_recovered(used_percent: int, threshold: int, sender: AlertSender) -> str | None:
    return _notify(DiskRecoveredNotice(used_percent, threshold), sender)


def notify_heavy_read(
    pipeline: str,
    environment: str,
    step: str,
    reads: Sequence[UnapprovedRead],
    sender: AlertSender,
) -> str | None:
    return _notify(HeavyReadAlert(pipeline, environment, step, unapproved_text(reads)), sender)


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def _notify(alert: Alert, sender: AlertSender) -> str | None:
    """Returns a sanitized problem line instead of raising: a failing alert never changes a run."""
    try:
        sender.send(alert)
    except Exception as error:
        # Only the type: the error may carry the webhook URL, which is itself a secret.
        return f"alert could not be sent ({type(error).__name__})"
    return None
