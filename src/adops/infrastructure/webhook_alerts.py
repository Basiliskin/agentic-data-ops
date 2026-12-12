import json
from dataclasses import asdict
from typing import assert_never
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from adops.application.alerts import (
    Alert,
    DiskAlert,
    DiskRecoveredNotice,
    FailureAlert,
    HeavyReadAlert,
    StaleRunAlert,
    TableRecoveredNotice,
    TableStaleAlert,
)

TIMEOUT_SECONDS = 10.0
SCHEMES = ("http", "https")


class UnsupportedWebhookScheme(ValueError):
    def __init__(self) -> None:
        super().__init__("the alert webhook must be an http or https URL")


class WebhookAlertSender:
    """POSTs a Slack-compatible JSON alert. Raised errors may hold the URL; callers log the type."""

    def __init__(self, url: str, timeout: float = TIMEOUT_SECONDS) -> None:
        self._url = url
        self._timeout = timeout

    def send(self, alert: Alert) -> None:
        if urlsplit(self._url).scheme not in SCHEMES:
            raise UnsupportedWebhookScheme()
        request = Request(
            self._url,
            data=json.dumps(payload(alert)).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=self._timeout):
            pass


def payload(alert: Alert) -> dict[str, str | int | None]:
    match alert:
        case FailureAlert():
            text = (
                f"Pipeline {alert.pipeline} failed in Environment {alert.environment} "
                f"at Step {alert.step}: {alert.message}"
            )
        case StaleRunAlert():
            text = f"Pipeline {alert.pipeline} in Environment {alert.environment}: {alert.message}"
        case TableStaleAlert():
            text = (
                f"Pipeline {alert.pipeline} table {alert.table} in Environment "
                f"{alert.environment} is stale: {_loaded(alert.last_loaded)}, "
                f"Stale Limit {alert.stale_limit}"
            )
        case TableRecoveredNotice():
            text = (
                f"Pipeline {alert.pipeline} table {alert.table} in Environment "
                f"{alert.environment} has recovered: {_loaded(alert.last_loaded)}, "
                f"Stale Limit {alert.stale_limit}"
            )
        case DiskAlert():
            text = (
                f"The Server's disk is {alert.used_percent}% full, "
                f"at or above its Disk Alert level of {alert.threshold}%"
            )
        case DiskRecoveredNotice():
            text = (
                f"The Server's disk is back to {alert.used_percent}% full, "
                f"below its Disk Alert level of {alert.threshold}%"
            )
        case HeavyReadAlert():
            text = (
                f"Pipeline {alert.pipeline} in Environment {alert.environment} starts a Heavy Read "
                f"without a valid Heavy Approval at Step {alert.step}; the run goes on. "
                f"Add or renew heavy: on each table: {alert.tables}"
            )
        case _:
            assert_never(alert)
    return {"text": text, **asdict(alert)}


def _loaded(last_loaded: str | None) -> str:
    return "never Loaded" if last_loaded is None else f"last Loaded {last_loaded}"
