import dataclasses
from datetime import UTC, datetime, timedelta

import pytest

from adops.domain.freshness import (
    AlertedState,
    FreshnessVerdict,
    after_sent,
    first_seen,
    judge_freshness,
)

T0 = datetime(2026, 11, 29, 8, 0, tzinfo=UTC)
LIMIT = timedelta(hours=6)
SEND_STALE = FreshnessVerdict.SEND_STALE_ALERT
SEND_RECOVERY = FreshnessVerdict.SEND_RECOVERY_NOTICE
NOTHING = FreshnessVerdict.NOTHING


def at(hours: float, seconds: int = 0) -> datetime:
    return T0 + timedelta(hours=hours, seconds=seconds)


def state(alerted_at: datetime | None = None) -> AlertedState:
    return AlertedState("shop", "orders", first_seen_at=T0, alerted_at=alerted_at)


@pytest.mark.parametrize(
    ("case", "last_loaded", "alerted_at", "now", "verdict"),
    [
        ("new table, never Loaded, checked at once", None, None, T0, NOTHING),
        ("never Loaded, within the limit since first seen", None, None, at(5), NOTHING),
        ("never Loaded, exactly at the limit", None, None, at(6), NOTHING),
        ("never Loaded, one second past the limit", None, None, at(6, 1), SEND_STALE),
        ("Loaded recently", at(1), None, at(2), NOTHING),
        ("Loaded, exactly at the limit", at(1), None, at(7), NOTHING),
        ("Loaded, one second past the limit", at(1), None, at(7, 1), SEND_STALE),
        ("Load older than first seen counts", T0 - LIMIT, None, at(0, 1), SEND_STALE),
        ("alert outstanding, still stale", at(1), at(8), at(20), NOTHING),
        ("alert outstanding, never Loaded", None, at(7), at(20), NOTHING),
        ("alert outstanding, Load at the alert moment", at(8), at(8), at(9), NOTHING),
        ("Loaded after the alert", at(9), at(8), at(10), SEND_RECOVERY),
        ("Loaded after the alert, stale again by now", at(9), at(8), at(30), SEND_RECOVERY),
    ],
)
def test_judge_freshness(case, last_loaded, alerted_at, now, verdict):
    assert judge_freshness(last_loaded, state(alerted_at), LIMIT, now) is verdict, case


def test_first_seen_starts_the_clock_with_no_alert_outstanding():
    assert first_seen("shop", "orders", T0) == AlertedState("shop", "orders", T0, None)


def test_after_a_stale_alert_is_sent_the_table_is_alerted_at_that_moment():
    assert after_sent(state(), SEND_STALE, at(7)) == state(alerted_at=at(7))


def test_after_a_recovery_notice_is_sent_no_alert_is_outstanding():
    assert after_sent(state(at(7)), SEND_RECOVERY, at(9)) == state()


def test_nothing_sent_leaves_the_state_as_it_was():
    alerted = state(at(7))

    assert after_sent(alerted, NOTHING, at(9)) is alerted


def test_the_state_is_frozen_and_after_sent_returns_a_new_value():
    original = state()

    sent = after_sent(original, SEND_STALE, at(7))

    assert sent is not original and original.alerted_at is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        original.alerted_at = at(7)  # type: ignore[misc]


def test_one_alert_then_silence_then_one_recovery_then_a_fresh_alert():
    current = first_seen("shop", "orders", T0)
    sent = []

    for now, last_loaded in [
        (at(1), None),
        (at(6, 1), None),
        (at(7), None),
        (at(8), None),
        (at(9), at(8.5)),
        (at(14.5), at(8.5)),
        (at(15), at(8.5)),
        (at(16), at(8.5)),
    ]:
        verdict = judge_freshness(last_loaded, current, LIMIT, now)
        current = after_sent(current, verdict, now)
        if verdict is not NOTHING:
            sent.append((now, verdict))

    assert sent == [(at(6, 1), SEND_STALE), (at(9), SEND_RECOVERY), (at(15), SEND_STALE)]


def test_a_state_rebuilt_after_a_restart_does_not_alert_again():
    rebuilt = AlertedState("shop", "orders", first_seen_at=T0, alerted_at=at(7))

    assert judge_freshness(None, rebuilt, LIMIT, at(30)) is NOTHING


def test_a_failed_send_keeps_the_old_state_so_the_next_check_alerts_again():
    current = state()
    verdict = judge_freshness(None, current, LIMIT, at(7))

    assert verdict is SEND_STALE
    assert judge_freshness(None, current, LIMIT, at(7, 60)) is SEND_STALE
