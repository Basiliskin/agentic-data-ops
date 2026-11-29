"""When a table with a Stale Limit gets one Stale Alert, then silence, then one Recovery Notice."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum


@dataclass(frozen=True)
class AlertedState:
    """What the Freshness Checker remembers about one table between checks.

    `alerted_at` is None when no Stale Alert is outstanding.
    """

    pipeline: str
    table: str
    first_seen_at: datetime
    alerted_at: datetime | None = None


class FreshnessVerdict(Enum):
    SEND_STALE_ALERT = "send_stale_alert"
    SEND_RECOVERY_NOTICE = "send_recovery_notice"
    NOTHING = "nothing"


def judge_freshness(
    last_loaded: datetime | None,
    state: AlertedState,
    stale_limit: timedelta,
    now: datetime,
) -> FreshnessVerdict:
    if state.alerted_at is not None:
        # A Load after the alert recovers the table even if it is already stale again by now;
        # the next check then alerts afresh.
        if last_loaded is not None and last_loaded > state.alerted_at:
            return FreshnessVerdict.SEND_RECOVERY_NOTICE
        return FreshnessVerdict.NOTHING
    clock_start = state.first_seen_at if last_loaded is None else last_loaded
    if now - clock_start > stale_limit:
        return FreshnessVerdict.SEND_STALE_ALERT
    return FreshnessVerdict.NOTHING


def first_seen(pipeline: str, table: str, now: datetime) -> AlertedState:
    return AlertedState(pipeline, table, first_seen_at=now)


def after_sent(state: AlertedState, verdict: FreshnessVerdict, now: datetime) -> AlertedState:
    """The state once the verdict's message was sent; call it only after the send succeeded."""
    if verdict is FreshnessVerdict.SEND_STALE_ALERT:
        return replace(state, alerted_at=now)
    if verdict is FreshnessVerdict.SEND_RECOVERY_NOTICE:
        return replace(state, alerted_at=None)
    return state
