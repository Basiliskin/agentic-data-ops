from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from adops.application.ports import (
    LoadRecord,
    ResolvedConnection,
    ResolvedWarehouse,
    ReverseSyncRead,
    RunResult,
    StepReport,
    StepStatus,
    SyncResult,
)
from adops.application.run_pipeline import InOrderOrchestrator, Segment
from adops.domain.checks import LoadFacts, SourceFacts
from adops.domain.pipeline import SyncStep
from adops.domain.reverse_sync import ReverseSyncStep
from adops.domain.reverse_sync_diff import Diff
from adops.domain.schema_snapshot import TableShape
from adops.infrastructure.dlt_sync import CursorRewind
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

    def run_in_environment(project, pipeline, environment, orchestrator, **options):
        calls.append({"pipeline": pipeline, "environment": environment, **options})
        return RunResult(pipeline, environment, (StepReport("sync_shop", StepStatus.PASSED),))

    monkeypatch.setattr(run_command, "run_in_environment", run_in_environment)
    monkeypatch.setattr(run_command, "build_orchestrator", lambda _: InOrderOrchestrator())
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
    assert rewind == CursorRewind("orders", start)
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
        "rewind": CursorRewind("orders", datetime(2026, 3, 1, tzinfo=UTC)),
        "assistant_run": False,
        "segment": Segment.WHOLE,
    }
    assert DEFAULT_LOCK_TIMEOUT == 1800
    assert call.get("resume_from") is None


def test_a_failed_backfill_exits_non_zero(project, monkeypatch):
    def failed(project, pipeline, environment, orchestrator, **options):
        return RunResult(pipeline, environment, (StepReport("sync_shop", StepStatus.FAILED),))

    monkeypatch.setattr(run_command, "run_in_environment", failed)
    monkeypatch.setattr(run_command, "build_orchestrator", lambda _: InOrderOrchestrator())

    result = invoke(project, "shop_sync", "orders", "--from", "2026-03-01")

    assert result.exit_code == 1


@dataclass
class FakeSync:
    rewinds: list[CursorRewind | None] = field(default_factory=list)

    def preflight(self, step: SyncStep, source: ResolvedConnection) -> Mapping[str, SourceFacts]:
        return {
            table.name: SourceFacts(table_exists=True, columns=frozenset({"id", "updated_at"}))
            for table in step.tables
        }

    def make_columns_nullable(self, step, table, warehouse, columns) -> None:
        raise AssertionError

    def sync(self, step: SyncStep, source, warehouse) -> SyncResult:
        facts = {
            "customers": LoadFacts(0, 2, 0, 0, source_rows=2),
            "orders": LoadFacts(3, 3, 0, 0, cursor_max_before=3, cursor_max_after=3),
        }
        return SyncResult({"customers": 2, "orders": 2}, facts)


@dataclass
class FakeReverseSync:
    applied: list[Diff] = field(default_factory=list)

    def read(self, step: ReverseSyncStep, warehouse, target) -> ReverseSyncRead:
        return ReverseSyncRead(
            result_rows=({"customer_id": 1, "order_count": 3},),
            target_rows=({"customer_id": 1, "orders": 2},),
            target_table_exists=True,
            missing_target_columns=(),
            duplicate_keys=0,
            null_keys=0,
        )

    def apply(self, step: ReverseSyncStep, target, diff: Diff) -> None:
        self.applied.append(diff)


@dataclass
class SnapshotStore:
    shapes: dict[tuple[str, str, str], TableShape] = field(default_factory=dict)

    def load(self, warehouse, pipeline: str, source: str, table: str) -> TableShape | None:
        return self.shapes.get((pipeline, source, table))

    def applied_record_ids(self, warehouse: ResolvedWarehouse) -> frozenset[str]:
        return frozenset()

    def save(self, warehouse, pipeline, source, table, shape, *, applied_record_ids=()) -> None:
        self.shapes[(pipeline, source, table)] = shape


@dataclass
class FingerprintStore:
    saved: dict[str, dict[str, str]] = field(default_factory=dict)

    def load(self, pipeline: str) -> Mapping[str, str]:
        return dict(self.saved.get(pipeline, {}))

    def save(self, pipeline: str, step: str, fingerprint: str) -> None:
        self.saved.setdefault(pipeline, {})[step] = fingerprint

    def forget(self, pipeline: str, steps) -> None:
        for step in steps:
            self.saved.get(pipeline, {}).pop(step, None)


@dataclass
class LoadHistory:
    records: list[LoadRecord] = field(default_factory=list)
    baseline_reads: list[tuple[str, str, str, int]] = field(default_factory=list)

    def record(self, records) -> None:
        self.records += records

    def recent_loaded_rows(self, pipeline: str, step: str, table: str, limit: int) -> list[int]:
        self.baseline_reads.append((pipeline, step, table, limit))
        return [2] * limit


def test_a_stage_backfill_writes_the_reverse_sync_target_and_load_records(
    project, monkeypatch, locks
):
    sync, reverse_sync = FakeSync(), FakeReverseSync()
    fingerprints, history = FingerprintStore(), LoadHistory()

    def build_sync(project_dir, pipeline, environment, kind, **options) -> FakeSync:
        sync.rewinds.append(options.get("rewind"))
        return sync

    monkeypatch.setattr(run_command, "build_sync", build_sync)
    monkeypatch.setattr(run_command, "build_reverse_sync", lambda *_: reverse_sync)
    monkeypatch.setattr(run_command, "build_snapshot_store", lambda *_: SnapshotStore())
    monkeypatch.setattr(run_command, "build_fingerprint_store", lambda *_: fingerprints)
    monkeypatch.setattr(run_command, "build_load_history_store", lambda *_: history)
    monkeypatch.setattr(run_command, "build_orchestrator", lambda _: InOrderOrchestrator())

    result = invoke(project, "shop_sync", "orders", "--from", "2026-03-01", "--env", "stage")

    assert result.exit_code == 0, result.output
    assert sync.rewinds == [CursorRewind("orders", datetime(2026, 3, 1, tzinfo=UTC))]
    assert len(reverse_sync.applied) == 1
    assert "  wrote: inserted 0, updated 1, deleted 0" in result.output.splitlines()
    assert {(record.step, record.table) for record in history.records} == {
        ("sync_shop", "customers"),
        ("sync_shop", "orders"),
        ("push_stats", None),
    }
    assert locks.timeouts == [DEFAULT_LOCK_TIMEOUT]
    assert locks.pipelines == ["shop_sync"]
    assert set(fingerprints.saved["shop_sync"]) == {"sync_shop", "push_stats"}
    assert {(record.table, record.backfill) for record in history.records} == {
        ("customers", False),
        ("orders", True),
        (None, False),
    }
    assert [table for _, _, table, _ in history.baseline_reads] == ["customers"]
    lines = result.output.splitlines()
    assert "  check customers volume_anomaly: pass" in lines
    assert "  check orders volume_anomaly: skipped" in lines


def test_a_normal_run_builds_its_sync_without_a_rewind(project, monkeypatch, locks):
    built: list[dict[str, object]] = []

    def build_sync(project_dir, pipeline, environment, kind, **options):
        built.append(options)
        raise RuntimeError

    monkeypatch.setattr(run_command, "build_sync", build_sync)

    runner.invoke(cli.app, ["run", "shop_sync", "--project", str(project)])

    assert built == [{}]


def test_build_sync_passes_the_rewind_to_the_dlt_sync(tmp_path):
    rewind = CursorRewind("orders", datetime(2026, 3, 1, tzinfo=UTC))

    sync = run_command.build_sync(tmp_path, "shop_sync", "stage", "postgres", rewind=rewind)

    assert vars(sync)["_rewind"] == rewind


def test_backfill_is_a_command_of_the_cli():
    result = runner.invoke(cli.app, ["backfill", "--help"])

    assert result.exit_code == 0
    assert "--from" in result.output
