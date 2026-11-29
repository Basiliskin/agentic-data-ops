import json
from dataclasses import asdict
from datetime import timedelta

from fakes import (
    NOW,
    FakeAlertedStateStore,
    FakeLastLoadedReader,
    FixedClock,
)

from adops.application.alerts import (
    TABLE_RECOVERED_MESSAGE,
    TABLE_STALE_MESSAGE,
    Alert,
    TableRecoveredNotice,
    TableStaleAlert,
)
from adops.application.freshness_check import check_freshness
from adops.domain.freshness import AlertedState
from adops.domain.pipeline import Pipeline

SENTINEL = "SENTINEL_WEBHOOK_SECRET"
DAILY = {"schedule": "daily at 02:00"}


def hours(n: float):
    return NOW + timedelta(hours=n)


def sync_table(name: str, stale_after: str | None = None) -> dict:
    table = {"name": name, "mode": "full_refresh", "primary_key": "id"}
    if stale_after is not None:
        table["stale_after"] = stale_after
    return table


def pipeline(name: str = "shop", *tables: dict, schedule: dict | None = None) -> Pipeline:
    steps = [
        {"name": "sync_shop", "source": "shop", "tables": list(tables) or [sync_table("orders")]},
        {"type": "transform", "name": "models", "project": "dbt"},
    ]
    return Pipeline.model_validate({"name": name, "steps": steps, **(schedule or DAILY)})


SHOP = pipeline("shop", sync_table("orders", "6h"), sync_table("customers"))


class RecordingSender:
    def __init__(self) -> None:
        self.sent: list[Alert] = []

    def send(self, alert: Alert) -> None:
        self.sent.append(alert)


class BrokenSender:
    def __init__(self) -> None:
        self.tries = 0

    def send(self, alert: Alert) -> None:
        self.tries += 1
        raise ConnectionRefusedError(f"https://hooks.example/{SENTINEL}")


class Checker:
    def __init__(self, *pipelines: Pipeline) -> None:
        self.pipelines = list(pipelines) or [SHOP]
        self.reader = FakeLastLoadedReader()
        self.store = FakeAlertedStateStore()
        self.clock = FixedClock()
        self.sender = RecordingSender()

    def check(self, at: float, sender=None, *, no_webhook: bool = False) -> list[str]:
        self.clock.moment = hours(at)
        chosen = None if no_webhook else (sender or self.sender)
        return check_freshness(self.pipelines, "prod", self.reader, self.store, chosen, self.clock)

    def load(self, table: str, at: float, pipeline_name: str = "shop") -> None:
        self.reader.loaded.setdefault(pipeline_name, {})[table] = hours(at)


def test_a_new_table_does_not_alert_at_once_and_is_remembered_as_first_seen():
    checker = Checker()

    assert checker.check(0) == []

    assert checker.sender.sent == []
    assert checker.store.states == {"shop": {"orders": AlertedState("shop", "orders", NOW)}}


def test_only_tables_with_a_stale_limit_are_read_and_judged():
    checker = Checker()

    checker.check(0)

    assert checker.reader.reads == [("shop", ("orders",))]


def test_a_stale_table_gets_one_alert_then_silence():
    checker = Checker()
    checker.load("orders", 0)

    assert checker.check(6) == []
    assert checker.check(7) == []
    assert checker.check(8) == []
    assert checker.check(30) == []

    assert checker.sender.sent == [
        TableStaleAlert("shop", "orders", "prod", hours(0).isoformat(), "6h", TABLE_STALE_MESSAGE)
    ]
    assert checker.store.states["shop"]["orders"].alerted_at == hours(7)


def test_a_never_loaded_table_alerts_once_its_limit_passes_since_first_seen():
    checker = Checker()

    checker.check(0)
    checker.check(6.5)

    assert [type(alert) for alert in checker.sender.sent] == [TableStaleAlert]
    assert checker.sender.sent[0].last_loaded is None


def test_a_load_after_the_alert_sends_one_recovery_notice():
    checker = Checker()
    checker.load("orders", 0)
    checker.check(7)
    checker.load("orders", 8)

    checker.check(9)
    checker.check(10)

    assert checker.sender.sent[1:] == [
        TableRecoveredNotice(
            "shop", "orders", "prod", hours(8).isoformat(), "6h", TABLE_RECOVERED_MESSAGE
        )
    ]
    assert checker.store.states["shop"]["orders"].alerted_at is None


def test_a_table_that_loads_then_goes_stale_again_between_checks_still_recovers_first():
    checker = Checker()
    checker.load("orders", 0)
    checker.check(7)
    checker.load("orders", 8)

    checker.check(20)
    checker.check(21)

    kinds = [type(alert) for alert in checker.sender.sent]
    assert kinds == [TableStaleAlert, TableRecoveredNotice, TableStaleAlert]


def test_a_restart_rebuilt_from_the_stored_state_does_not_send_again():
    checker = Checker()
    checker.load("orders", 0)
    checker.check(7)

    restarted = Checker()
    restarted.reader = checker.reader
    restarted.store = FakeAlertedStateStore(states={"shop": dict(checker.store.load("shop"))})
    restarted.check(8)

    assert restarted.sender.sent == []


def test_a_failed_send_is_a_problem_line_and_the_next_check_tries_again():
    checker = Checker()
    checker.load("orders", 0)
    broken = BrokenSender()

    problems = checker.check(7, broken)

    assert problems == [
        "freshness of shop.orders: alert could not be sent (ConnectionRefusedError)"
    ]
    assert SENTINEL not in problems[0]
    assert checker.store.states["shop"]["orders"].alerted_at is None

    assert checker.check(8) == []
    assert [type(alert) for alert in checker.sender.sent] == [TableStaleAlert]


def test_a_failed_recovery_notice_is_tried_again_on_the_next_check():
    checker = Checker()
    checker.load("orders", 0)
    checker.check(7)
    checker.load("orders", 8)

    assert checker.check(9, BrokenSender()) != []
    checker.check(10)

    assert [type(alert) for alert in checker.sender.sent] == [TableStaleAlert, TableRecoveredNotice]


def test_one_failing_table_does_not_stop_the_other_pipelines():
    crm = pipeline("crm", sync_table("contacts", "1h"))
    checker = Checker(SHOP, crm)
    checker.load("orders", 0)
    checker.load("contacts", 0, "crm")
    broken = BrokenSender()

    problems = checker.check(7, broken)

    assert broken.tries == 2
    assert problems == [
        "freshness of shop.orders: alert could not be sent (ConnectionRefusedError)",
        "freshness of crm.contacts: alert could not be sent (ConnectionRefusedError)",
    ]


def test_with_no_webhook_tables_are_seen_but_never_marked_alerted():
    checker = Checker()

    checker.check(0, no_webhook=True)
    checker.check(7, no_webhook=True)

    assert checker.store.states["shop"]["orders"] == AlertedState("shop", "orders", NOW, None)

    checker.check(8)

    assert [type(alert) for alert in checker.sender.sent] == [TableStaleAlert]


def test_a_table_that_lost_its_stale_limit_is_forgotten_and_sends_nothing():
    checker = Checker()
    checker.load("orders", 0)
    checker.check(7)
    checker.pipelines = [pipeline("shop", sync_table("orders"))]
    checker.load("orders", 8)

    checker.check(9)

    assert checker.store.forgotten == [("shop", ("orders",))]
    assert checker.store.states["shop"] == {}
    assert len(checker.sender.sent) == 1


def test_a_renamed_table_forgets_the_old_name_and_starts_fresh_under_the_new_one():
    checker = Checker()
    checker.check(0)
    checker.pipelines = [pipeline("shop", sync_table("orders_v2", "6h"))]

    checker.check(1)

    assert checker.store.forgotten == [("shop", ("orders",))]
    assert checker.store.states["shop"] == {
        "orders_v2": AlertedState("shop", "orders_v2", hours(1))
    }


def test_a_pipeline_without_stale_limits_reads_nothing_and_sends_nothing():
    unscheduled = pipeline("plain", sync_table("events"), schedule={})
    checker = Checker(unscheduled)

    assert checker.check(100) == []

    assert checker.reader.reads == []
    assert checker.store.saves == []
    assert checker.store.forgotten == []
    assert checker.sender.sent == []


def test_time_is_read_once_per_pass_from_the_injected_clock():
    checker = Checker(SHOP, pipeline("crm", sync_table("contacts", "1h")))

    checker.check(0)

    assert checker.clock.reads == 1


def test_alert_payloads_hold_no_secret_value():
    checker = Checker()
    checker.load("orders", 0)
    checker.check(7)
    checker.load("orders", 8)
    checker.check(9)

    for alert in checker.sender.sent:
        dumped = json.dumps(asdict(alert))
        assert SENTINEL not in dumped
        assert set(asdict(alert)) == {
            "pipeline",
            "table",
            "environment",
            "last_loaded",
            "stale_limit",
            "message",
        }
