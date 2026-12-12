import dataclasses
import json
from dataclasses import asdict
from datetime import UTC, datetime

from adops.application.alerts import (
    DEAD_RUN_MESSAGE,
    STALE_RUN_MESSAGE,
    TABLE_RECOVERED_MESSAGE,
    TABLE_STALE_MESSAGE,
    Alert,
    FailureAlert,
    HeavyReadAlert,
    StaleRunAlert,
    TableRecoveredNotice,
    TableStaleAlert,
    failure_alert,
    notify_dead_run,
    notify_failure,
    notify_heavy_read,
    notify_stale_run,
    notify_table_recovered,
    notify_table_stale,
)
from adops.application.ports import RunResult, StepReport, StepStatus
from adops.domain.heavy_policy import UnapprovedRead
from adops.domain.heavy_read import HeavyApproval, HeavyFacts, ReadKind, judge_heavy_read

SENTINEL_DSN = "postgres://adops:SENTINEL_PASSWORD@db.internal/shop"
SENTINEL_TABLE = "SENTINEL_ROW_VALUE"


def failed_run() -> RunResult:
    return RunResult(
        "shop_sync",
        "prod",
        (
            StepReport("sync_shop", StepStatus.PASSED, rows_loaded={SENTINEL_TABLE: 3}),
            StepReport("transform", StepStatus.FAILED, error="dbt model orders failed"),
            StepReport("push_crm", StepStatus.FAILED, error=f"could not reach {SENTINEL_DSN}"),
        ),
    )


class RecordingSender:
    def __init__(self) -> None:
        self.sent: list[Alert] = []

    def send(self, alert: Alert) -> None:
        self.sent.append(alert)


class BrokenSender:
    def send(self, alert: Alert) -> None:
        raise ConnectionRefusedError(f"https://hooks.example/{SENTINEL_DSN}")


def test_the_alert_holds_names_and_only_the_first_failing_steps_error():
    alert = failure_alert(failed_run())

    assert alert == FailureAlert("shop_sync", "prod", "transform", "dbt model orders failed")
    dumped = json.dumps(asdict(alert))
    assert "SENTINEL" not in dumped


def test_a_failure_without_an_error_message_uses_its_status():
    result = RunResult("shop_sync", "stage", (StepReport("checks", StepStatus.CHECK_FAILED),))

    assert failure_alert(result).message == "check_failed"


def test_unchanged_steps_are_passed_over_when_naming_the_failing_step():
    result = RunResult(
        "shop_sync",
        "prod",
        (
            StepReport("sync_shop", StepStatus.UNCHANGED),
            StepReport("transform", StepStatus.FAILED, error="dbt model orders failed"),
        ),
    )

    assert failure_alert(result).step == "transform"


def test_notify_failure_sends_one_alert_and_reports_nothing():
    sender = RecordingSender()

    assert notify_failure(failed_run(), sender) is None
    assert sender.sent == [failure_alert(failed_run())]


def test_a_failing_sender_becomes_a_line_with_only_the_error_type():
    line = notify_failure(failed_run(), BrokenSender())

    assert line == "alert could not be sent (ConnectionRefusedError)"


def test_notify_stale_run_sends_one_name_only_alert_and_reports_nothing():
    sender = RecordingSender()

    assert notify_stale_run("shop_sync", "prod", sender) is None
    assert sender.sent == [StaleRunAlert("shop_sync", "prod", STALE_RUN_MESSAGE)]
    assert STALE_RUN_MESSAGE == "a run left running by a Server crash was marked failed"


def test_notify_dead_run_says_the_process_stopped_not_that_the_server_crashed():
    sender = RecordingSender()

    assert notify_dead_run("shop_sync", "stage", sender) is None
    assert sender.sent == [StaleRunAlert("shop_sync", "stage", DEAD_RUN_MESSAGE)]
    assert DEAD_RUN_MESSAGE == "a run whose process stopped was marked failed"
    assert "crash" not in DEAD_RUN_MESSAGE


def test_a_failing_dead_run_sender_becomes_a_line_with_only_the_error_type():
    assert notify_dead_run("shop_sync", "stage", BrokenSender()) == (
        "alert could not be sent (ConnectionRefusedError)"
    )


def test_a_failing_stale_run_sender_becomes_a_line_with_only_the_error_type():
    line = notify_stale_run("shop_sync", "prod", BrokenSender())

    assert line == "alert could not be sent (ConnectionRefusedError)"
    assert "SENTINEL" not in line
    assert "hooks.example" not in line


LOADED_AT = datetime(2026, 11, 29, 8, 0, tzinfo=UTC)
TABLE_ALERT_FIELDS = ["pipeline", "table", "environment", "last_loaded", "stale_limit", "message"]


def test_table_stale_alert_sends_names_the_iso_load_time_and_the_limit():
    sender = RecordingSender()

    assert notify_table_stale("shop", "orders", "prod", LOADED_AT, "6h", sender) is None
    assert sender.sent == [
        TableStaleAlert(
            "shop", "orders", "prod", "2026-11-29T08:00:00+00:00", "6h", TABLE_STALE_MESSAGE
        )
    ]


def test_table_stale_alert_for_a_never_loaded_table_has_no_load_time():
    sender = RecordingSender()

    notify_table_stale("shop", "orders", "stage", None, "2d", sender)

    assert sender.sent == [TableStaleAlert("shop", "orders", "stage", None, "2d")]


def test_table_recovered_notice_sends_the_new_load_time():
    sender = RecordingSender()

    assert notify_table_recovered("shop", "orders", "prod", LOADED_AT, "6h", sender) is None
    assert sender.sent == [
        TableRecoveredNotice(
            "shop", "orders", "prod", LOADED_AT.isoformat(), "6h", TABLE_RECOVERED_MESSAGE
        )
    ]


def test_table_recovered_notice_with_no_load_time_keeps_none():
    sender = RecordingSender()

    notify_table_recovered("shop", "orders", "prod", None, "6h", sender)

    assert sender.sent[0].last_loaded is None


def test_table_stale_and_recovered_alerts_carry_exactly_the_name_only_fields():
    for kind in (TableStaleAlert, TableRecoveredNotice):
        assert [field.name for field in dataclasses.fields(kind)] == TABLE_ALERT_FIELDS
        assert kind.__dataclass_params__.frozen


def test_table_stale_and_recovered_payloads_serialise_without_any_secret():
    sender = RecordingSender()

    notify_table_stale("shop", "orders", "prod", LOADED_AT, "6h", sender)
    notify_table_recovered("shop", "orders", "prod", LOADED_AT, "6h", sender)

    for alert in sender.sent:
        dumped = json.dumps(asdict(alert))
        assert "SENTINEL" not in dumped
        assert "postgres://" not in dumped


def test_table_alerts_are_not_stale_run_alerts_and_say_something_else():
    messages = {STALE_RUN_MESSAGE, TABLE_STALE_MESSAGE, TABLE_RECOVERED_MESSAGE}

    assert len(messages) == 3
    assert not issubclass(TableStaleAlert, StaleRunAlert)
    assert TableStaleAlert.__name__ != StaleRunAlert.__name__
    assert "crash" not in TABLE_STALE_MESSAGE


def test_a_failing_table_stale_sender_becomes_a_line_with_only_the_error_type():
    line = notify_table_stale("shop", "orders", "prod", LOADED_AT, "6h", BrokenSender())

    assert line == "alert could not be sent (ConnectionRefusedError)"
    assert "SENTINEL" not in line


def test_a_failing_table_recovered_sender_becomes_a_line_with_only_the_error_type():
    line = notify_table_recovered("shop", "orders", "prod", LOADED_AT, "6h", BrokenSender())

    assert line == "alert could not be sent (ConnectionRefusedError)"


def heavy_reads() -> list[UnapprovedRead]:
    facts = HeavyFacts(rows=5_000_000)
    stale = HeavyApproval.model_validate({"reason": SENTINEL_TABLE, "approved_at_size": "5 rows"})
    return [
        UnapprovedRead(name, judge_heavy_read(facts, ReadKind.FULL_REFRESH, approval))
        for name, approval in (("orders", None), ("items", stale))
    ]


def test_a_heavy_read_alert_holds_every_table_as_one_text_without_the_approvals_reason():
    sender = RecordingSender()

    assert notify_heavy_read("shop", "prod", "sync_shop", heavy_reads(), sender) is None

    [alert] = sender.sent
    assert alert == HeavyReadAlert(
        "shop",
        "prod",
        "sync_shop",
        "orders: 5,000,000 rows, limit 1,000,000 rows or 1.0 GB, no Heavy Approval; "
        "items: 5,000,000 rows, limit 1,000,000 rows or 1.0 GB, Stale Approval for 5 rows",
    )
    assert "SENTINEL" not in json.dumps(asdict(alert))


def test_a_failing_heavy_read_sender_becomes_a_line_with_only_the_error_type():
    line = notify_heavy_read("shop", "prod", "sync_shop", heavy_reads(), BrokenSender())

    assert line == "alert could not be sent (ConnectionRefusedError)"
