from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fakes import (
    FakeFingerprintStore,
    FakeLoadBaselineReader,
    FakeLoadHistory,
    FakeReverseSync,
    FakeSnapshotStore,
    RecordingSync,
)
from typer.testing import CliRunner

from adops.application import run_lifecycle
from adops.application.environment_warehouse import Opener, SyncRewind
from adops.application.ports import (
    RunResult,
    StepReport,
    StepStatus,
)
from adops.application.run_pipeline import InOrderOrchestrator, Segment
from adops.domain.checks import LoadFacts
from adops.infrastructure.warehouse_lock import DEFAULT_LOCK_TIMEOUT
from adops.interface import cli, run_command

runner = CliRunner()

SENTINEL = "s3cr3t-backfill-sentinel"

WAREHOUSE = """{type: postgres, host: localhost, port: 5433, database: w, user: w,
                password_env: ADOPS_TEST_WAREHOUSE_PASSWORD}"""
SHOP = """{type: postgres, host: localhost, port: 5432, database: s, user: s,
             password_env: ADOPS_TEST_SHOP_PASSWORD}"""


def settings(timezone: str | None = None) -> str:
    zone = f"timezone: {timezone}\n" if timezone else ""
    environments = "".join(
        f"""
  {name}:
    warehouse: {WAREHOUSE}
    sources:
      shop: {SHOP}
    targets:
      crm: {SHOP}
"""
        for name in ("dev", "stage")
    )
    return f"{zone}environments:{environments}"


PIPELINE = """
name: shop_sync
steps:
  - name: sync_shop
    source: shop
    tables:
      - name: customers
        mode: full_refresh
        primary_key: id
      - name: orders
        mode: incremental
        primary_key: id
        cursor: updated_at
  - type: reverse_sync
    name: push_stats
    model: customer_stats
    target: crm
    target_table: customer_stats
    key: customer_id
    mapping: {order_count: orders}
    max_change_share: 1
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "adops.yaml").write_text(settings())
    (tmp_path / "pipelines").mkdir()
    (tmp_path / "pipelines" / "shop_sync.yaml").write_text(PIPELINE)
    monkeypatch.setenv("ADOPS_TEST_SHOP_PASSWORD", SENTINEL)
    monkeypatch.setenv("ADOPS_TEST_WAREHOUSE_PASSWORD", SENTINEL)
    monkeypatch.delenv("DAGSTER_HOME", raising=False)
    return tmp_path


def invoke(project: Path, *args: str):
    return runner.invoke(cli.app, ["backfill", *args, "--project", str(project)])


@pytest.fixture
def run_calls(monkeypatch):
    calls: list[dict[str, object]] = []

    def run_in_environment(context, pipeline, environment, **options):
        calls.append({"pipeline": pipeline, "environment": environment, **options})
        calls[-1]["lock_timeout"] = context.lock_timeout
        return RunResult(pipeline, environment, (StepReport("sync_shop", StepStatus.PASSED),))

    monkeypatch.setattr(run_lifecycle, "run_in_environment", run_in_environment)
    return calls


def assert_refused(result, message: str) -> None:
    assert result.exit_code == 1
    assert result.output == f"{message}\n"
    assert SENTINEL not in result.output


@pytest.mark.parametrize("name", ["no_such_pipeline", "../shop_sync"])
def test_an_unknown_pipeline_is_refused(project, run_calls, name):
    result = invoke(project, name, "orders", "--from", "2026-03-01")

    assert_refused(result, f"No Pipeline named {name!r} in pipelines/")
    assert run_calls == []


def test_a_table_no_sync_step_syncs_is_refused(project, run_calls):
    result = invoke(project, "shop_sync", "no_such_table", "--from", "2026-01-01")

    assert_refused(
        result, "Pipeline shop_sync has no Sync Step that syncs a table named 'no_such_table'"
    )
    assert run_calls == []


def test_a_full_refresh_table_is_refused(project, run_calls):
    result = invoke(project, "shop_sync", "customers", "--from", "2026-01-01")

    assert_refused(
        result,
        "customers is synced in full_refresh mode, which reloads it on every run; "
        "only an incremental table can be backfilled",
    )
    assert run_calls == []


def test_an_unknown_environment_is_refused(project, run_calls):
    result = invoke(project, "shop_sync", "orders", "--from", "2026-01-01", "--env", "qa")

    assert_refused(result, "environments.qa: no Environment with this name (available: dev, stage)")
    assert run_calls == []


def test_a_project_without_settings_is_refused(project, run_calls):
    (project / "adops.yaml").unlink()

    result = invoke(project, "shop_sync", "orders", "--from", "2026-01-01")

    assert_refused(result, "adops.yaml: file not found")


@pytest.mark.parametrize("value", ["2026-02-30", "yesterday", ""])
def test_an_unparseable_from_names_both_accepted_forms(project, run_calls, value):
    result = invoke(project, "shop_sync", "orders", "--from", value)

    assert_refused(
        result,
        f"--from {value!r} is not a date (YYYY-MM-DD) or an ISO timestamp "
        "(YYYY-MM-DDTHH:MM, optionally with +02:00)",
    )
    assert "Traceback" not in result.output
    assert run_calls == []


JERUSALEM = ZoneInfo("Asia/Jerusalem")


@pytest.mark.parametrize(
    ("value", "start"),
    [
        ("2026-03-01", datetime(2026, 3, 1, tzinfo=JERUSALEM)),
        ("2026-03-01T06:30", datetime(2026, 3, 1, 6, 30, tzinfo=JERUSALEM)),
        ("2026-03-01T06:30+00:00", datetime(2026, 3, 1, 6, 30, tzinfo=UTC)),
    ],
    ids=["date", "naive timestamp", "offset timestamp"],
)
def test_from_without_an_offset_is_read_in_the_project_timezone(project, run_calls, value, start):
    (project / "adops.yaml").write_text(settings("Asia/Jerusalem"))

    result = invoke(project, "shop_sync", "orders", "--from", value)

    assert result.exit_code == 0, result.output
    rewind = run_calls[0]["rewind"]
    assert rewind == SyncRewind("orders", start)
    assert rewind.start.utcoffset() == start.utcoffset()


def test_a_date_in_an_israel_time_project_starts_at_israel_midnight(project, run_calls):
    (project / "adops.yaml").write_text(settings("Asia/Jerusalem"))

    invoke(project, "shop_sync", "orders", "--from", "2026-03-01")

    start = run_calls[0]["rewind"].start
    assert start.astimezone(UTC) == datetime(2026, 2, 28, 22, tzinfo=UTC)


def test_a_project_without_a_timezone_reads_from_in_utc(project, run_calls):
    invoke(project, "shop_sync", "orders", "--from", "2026-03-01")

    assert run_calls[0]["rewind"].start == datetime(2026, 3, 1, tzinfo=UTC)


def test_backfill_runs_the_whole_pipeline_through_the_normal_run_path(project, run_calls):
    result = invoke(project, "shop_sync", "orders", "--from", "2026-03-01", "--env", "stage")

    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[-1] == "Pipeline shop_sync passed in Environment stage."
    (call,) = run_calls
    assert call == {
        "pipeline": "shop_sync",
        "environment": "stage",
        "lock_timeout": DEFAULT_LOCK_TIMEOUT,
        "changed": False,
        "telemetry": None,
        "resume_from": None,
        "rewind": SyncRewind("orders", datetime(2026, 3, 1, tzinfo=UTC)),
        "opener": Opener.PERSON,
        "segment": Segment.WHOLE,
    }
    assert DEFAULT_LOCK_TIMEOUT == 1800
    assert call.get("resume_from") is None


def test_a_failed_backfill_exits_non_zero(project, monkeypatch):
    def failed(context, pipeline, environment, **options):
        return RunResult(pipeline, environment, (StepReport("sync_shop", StepStatus.FAILED),))

    monkeypatch.setattr(run_lifecycle, "run_in_environment", failed)

    result = invoke(project, "shop_sync", "orders", "--from", "2026-03-01")

    assert result.exit_code == 1


BACKFILL_LOADS = {
    "customers": LoadFacts(0, 2, 0, 0, source_rows=2),
    "orders": LoadFacts(3, 3, 0, 0, cursor_max_before=3, cursor_max_after=3),
}


def test_a_stage_backfill_writes_the_reverse_sync_target_and_load_records(
    project, monkeypatch, locks, warehouses
):
    sync = RecordingSync(load_facts=BACKFILL_LOADS, rows_loaded={"customers": 2, "orders": 2})
    reverse_sync = FakeReverseSync(
        result_rows=({"customer_id": 1, "order_count": 3},),
        target_rows=({"customer_id": 1, "orders": 2},),
    )
    fingerprints, history = FakeFingerprintStore(), FakeLoadHistory()
    baseline = FakeLoadBaselineReader(rows={"customers": [2] * 100, "orders": [2] * 100})
    pieces = warehouses.pieces
    pieces.sync, pieces.reverse_sync, pieces.snapshots = sync, reverse_sync, FakeSnapshotStore()
    pieces.fingerprints, pieces.load_history = fingerprints, history
    pieces.load_baseline = baseline
    monkeypatch.setattr(run_command, "build_orchestrator", lambda _: InOrderOrchestrator())

    result = invoke(project, "shop_sync", "orders", "--from", "2026-03-01", "--env", "stage")

    assert result.exit_code == 0, result.output
    assert warehouses.calls == [("stage", None, Opener.PERSON)]
    assert pieces.sync_calls == [
        ("shop_sync", SyncRewind("orders", datetime(2026, 3, 1, tzinfo=UTC)))
    ]
    assert len(reverse_sync.applied) == 1
    assert "  wrote: inserted 0, updated 1, deleted 0" in result.output.splitlines()
    assert {(record.step, record.table) for record in history.records} == {
        ("sync_shop", "customers"),
        ("sync_shop", "orders"),
        ("push_stats", None),
    }
    assert locks.timeouts == [DEFAULT_LOCK_TIMEOUT]
    assert locks.pipelines == ["shop_sync"]
    assert set(fingerprints.fingerprints["shop_sync"]) == {"sync_shop", "push_stats"}
    assert sync.nullable == []
    assert {(record.table, record.backfill) for record in history.records} == {
        ("customers", False),
        ("orders", True),
        (None, False),
    }
    assert [table for _, _, table, _ in baseline.reads] == ["customers"]
    lines = result.output.splitlines()
    assert "  check customers volume_anomaly: pass" in lines
    assert "  check orders volume_anomaly: skipped" in lines


COMMUNITY_PIPELINE = """
name: faker_sync
steps:
  - name: sync_faker
    source: faker
    tables:
      - {name: users, mode: incremental, primary_key: id, cursor: updated_at}
      - {name: products, mode: full_refresh, primary_key: id}
"""


@pytest.fixture
def community_project(project):
    settings_text = (
        (project / "adops.yaml")
        .read_text()
        .replace(
            "    targets:",
            "      faker: {type: airbyte, connector: source-faker, version: 7.2.4}\n    targets:",
        )
    )
    (project / "adops.yaml").write_text(settings_text)
    (project / "pipelines" / "faker_sync.yaml").write_text(COMMUNITY_PIPELINE)
    return project


def test_an_incremental_community_table_is_backfilled_through_the_normal_run_path(
    community_project, run_calls
):
    result = invoke(community_project, "faker_sync", "users", "--from", "2026-03-01")

    assert result.exit_code == 0, result.output
    (call,) = run_calls
    assert call["rewind"] == SyncRewind("users", datetime(2026, 3, 1, tzinfo=UTC))


def test_a_full_refresh_community_table_is_still_refused(community_project, run_calls):
    result = invoke(community_project, "faker_sync", "products", "--from", "2026-03-01")

    assert_refused(
        result,
        "products is synced in full_refresh mode, which reloads it on every run; "
        "only an incremental table can be backfilled",
    )
    assert run_calls == []


def test_a_normal_run_takes_its_sync_without_a_rewind(project, warehouses):
    runner.invoke(cli.app, ["run", "shop_sync", "--project", str(project)])

    assert warehouses.pieces.sync_calls == [("shop_sync", None)]


def test_backfill_is_a_command_of_the_cli():
    result = runner.invoke(cli.app, ["backfill", "--help"])

    assert result.exit_code == 0
    assert "--from" in result.output
