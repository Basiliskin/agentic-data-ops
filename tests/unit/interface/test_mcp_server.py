import io
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import anyio
import duckdb
import pytest
from conftest import OpenedWarehouses
from fakes import FakeBranchSchemas, FakeConnectionProbe, FakeEnvironmentWarehouse
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult, TextContent
from mcp_harness import (
    PIPELINE,
    SETTINGS,
    assert_no_secret,
    call_tool,
    error_text,
    secret_values,
    write_project,
)
from typer.testing import CliRunner

from adops.application.environment_warehouse import Opener
from adops.application.ports import (
    PreviewSample,
    ResolvedConnection,
    ResolvedDuckDb,
    ReverseSyncPreview,
    RunPlan,
    RunResult,
    SourceUnreachable,
    StepReport,
    StepStatus,
    Sync,
    WarehouseBusy,
    WarehouseLocked,
    WarehouseUnreachable,
)
from adops.application.run_pipeline import (
    InOrderOrchestrator,
    WarehouseUnreachableError,
    stage_branch_name,
    stage_environment,
)
from adops.application.secrets import redact_secret_values
from adops.domain.assistant_access import (
    ONLY_DEV_OR_BRANCH,
    OUTSIDE_PROJECT_FILES,
    WRITES_ONLY_UNDER_ROOTS,
)
from adops.domain.checks import CheckResult, CheckStatus, SourceFacts
from adops.domain.errors import PipelineValidationError
from adops.domain.heavy_read import HeavyFacts
from adops.domain.loader import load_project_settings
from adops.domain.schema_snapshot import TableShape
from adops.infrastructure import environment_warehouse
from adops.infrastructure.background_runs import runs_dir, write_status
from adops.infrastructure.connection_probe import DriverConnectionProbe
from adops.infrastructure.environment_warehouse import ProjectEnvironmentWarehouse
from adops.infrastructure.heavy_read_slot import DAGSTER_PG_SETTINGS, FileHeavyReadSlot
from adops.infrastructure.run_log_store import write_run_log
from adops.infrastructure.warehouse_lock import DEFAULT_LOCK_TIMEOUT
from adops.interface import cli, drop_branch_command, mcp_server, run_command
from adops.interface.assistant_files import (
    MAX_READ_BYTES,
    MAX_WRITE_BYTES,
    NOT_A_FILE_TARGET,
    NOT_READABLE_TEXT,
    NOT_WRITABLE_TEXT,
)
from adops.interface.mcp_server import (
    CHILD_ENTRY,
    NO_SUCH_RUN,
    ONLY_DEV_OR_BRANCH_RUNS,
    ONLY_RUN_IDS,
    ONLY_RUN_LOGS,
    POLL_RUN_STATUS,
    RUN_STATUS_POLL,
    RUN_STATUS_WAIT,
    START_GRACE,
    STOPPED_WITHOUT_RESULT,
    BackgroundRunRequest,
)
from adops.interface.run_command import error_lines
from adops.interface.validate_command import validate_project

pytestmark = pytest.mark.anyio

runner = CliRunner()

TOOLS = {
    "run",
    "preview",
    "validate",
    "drop_branch",
    "accept_schema",
    "project_view",
    "list_files",
    "read_file",
    "edit_file",
    "read_logs",
    "test_connection",
    "run_status",
}

SEAMS = (
    "build_environment_warehouse",
    "build_clock",
    "build_orchestrator",
    "build_project_files",
    "build_run_log_writer",
    "build_connection_probe",
    "build_run_launcher",
    "build_run_clock",
    "build_run_liveness",
    "build_run_sleep",
)
MCP_SEAMS = {
    "build_connection_probe",
    "build_run_launcher",
    "build_run_clock",
    "build_run_liveness",
    "build_run_sleep",
}
REAL_BUILD_ENVIRONMENT_WAREHOUSE = run_command.build_environment_warehouse
REAL_WAREHOUSE_LOCK = environment_warehouse.warehouse_lock
RUN_SEAMS = ["build_orchestrator", "build_clock"]
OPENING_SEAMS = ["build_environment_warehouse"]
RUN_LOG_SEAMS = ["build_run_log_writer"]
START_SEAMS = ["build_run_clock", "build_run_launcher"]
STATUS_SEAMS = ["build_run_clock", "build_run_sleep"]
NOW = datetime(2026, 11, 22, 9, 30, tzinfo=UTC)
RUN_ID = "0123456789abcdef0123456789abcdef"

DEV_SHARES_STAGE_WAREHOUSE = SETTINGS.replace(
    "host: localhost, port: 5433, database: w_dev", "host: 127.0.0.1, port: 5433, database: w_stage"
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def passing_steps() -> tuple[StepReport, ...]:
    check = CheckResult("row_count_matches", "customers", CheckStatus.PASS, "20 rows")
    return (StepReport("sync_shop", StepStatus.PASSED, (check,), {"customers": 20}),)


@dataclass
class FakeOrchestrator:
    steps: tuple[StepReport, ...] = field(default_factory=passing_steps)
    plans: list[RunPlan] = field(default_factory=list)

    def execute(self, plan: RunPlan, sync: Sync) -> RunResult:
        self.plans.append(plan)
        return RunResult(plan.pipeline, plan.environment, self.steps)


@dataclass
class StageFingerprints:
    saved: dict[str, str] = field(default_factory=lambda: {"sync_shop": "from-stage"})

    def load(self, pipeline: str) -> dict[str, str]:
        return dict(self.saved)

    def save(self, pipeline: str, step: str, fingerprint: str) -> None:
        self.saved[step] = fingerprint


CUSTOMERS = {"id": "integer", "email": "text"}


@dataclass
class AcceptSync:
    error: Exception | None = None
    table_exists: bool = True
    nullable: list[str] = field(default_factory=list)
    heavy: HeavyFacts = HeavyFacts()
    reloaded: list[str] = field(default_factory=list)
    columns: dict[str, str] = field(default_factory=lambda: dict(CUSTOMERS))

    def heavy_facts(self, step, table, source, warehouse) -> HeavyFacts:
        return self.heavy

    def preflight(
        self, step, source: ResolvedConnection, warehouse, batched=frozenset()
    ) -> dict[str, SourceFacts]:
        if self.error is not None:
            raise self.error
        columns = self.columns if self.table_exists else {}
        facts = SourceFacts(self.table_exists, frozenset(columns), columns)
        return {table.name: facts for table in step.tables}

    def make_columns_nullable(self, step, table, warehouse, columns) -> None:
        self.nullable.extend(columns)

    def drop_tables_for_reload(self, step, tables, warehouse) -> tuple[str, ...]:
        self.reloaded.extend(tables)
        return ()


@dataclass
class InMemorySnapshots:
    shapes: dict[tuple[str, str, str], TableShape] = field(default_factory=dict)
    error: Exception | None = None

    def load(self, warehouse, pipeline: str, source: str, table: str) -> TableShape | None:
        if self.error is not None:
            raise self.error
        return self.shapes.get((pipeline, source, table))

    def load_treatments(self, warehouse, pipeline: str, source: str, table: str) -> None:
        if self.error is not None:
            raise self.error
        return None

    def save(
        self,
        warehouse,
        pipeline: str,
        source: str,
        table: str,
        shape: TableShape,
        *,
        treatments: object = None,
    ) -> None:
        self.shapes[(pipeline, source, table)] = shape


@dataclass
class FakeRunClock:
    moment: datetime = NOW

    def now(self) -> datetime:
        return self.moment


@dataclass
class Seams:
    orchestrator: FakeOrchestrator = field(default_factory=FakeOrchestrator)
    launched: list[BackgroundRunRequest] = field(default_factory=list)
    run_child: bool = True
    alive: bool = False
    liveness_checks: list[str] = field(default_factory=list)
    on_liveness_check: object = None
    run_clock: FakeRunClock = field(default_factory=FakeRunClock)
    sleeps: list[float] = field(default_factory=list)
    on_sleep: object = None
    fingerprints: StageFingerprints = field(default_factory=StageFingerprints)
    sync: AcceptSync = field(default_factory=AcceptSync)
    snapshots: InMemorySnapshots = field(default_factory=InMemorySnapshots)
    opened: list[tuple[str, str | None, Opener]] = field(default_factory=list)
    probe: FakeConnectionProbe = field(default_factory=FakeConnectionProbe)
    calls: list[str] = field(default_factory=list)
    errors: dict[str, Exception] = field(default_factory=dict)
    run_logs: list[tuple[str, str, str]] = field(default_factory=list)

    def connection_probe(
        self, project: Path, hold: Callable[[], AbstractContextManager[object]]
    ) -> FakeConnectionProbe:
        self.probe.hold = hold
        return self.probe

    def write_run_log(
        self, project: Path, environment: str, pipeline: str, timestamp: datetime, text: str
    ) -> Path:
        self.run_logs.append((environment, pipeline, text))
        return project / "run.log"

    def launch(self, project: Path, request: BackgroundRunRequest) -> None:
        """The hidden child, run in this process instead of spawned."""
        self.launched.append(request)
        if self.run_child:
            result = runner.invoke(cli.app, request.arguments(project))
            assert result.exit_code == 0, result.output

    async def sleep(self, seconds: float) -> None:
        """Advance the run clock instead of sleeping; on_sleep may move it further."""
        self.sleeps.append(seconds)
        self.run_clock.moment += timedelta(seconds=seconds)
        if callable(self.on_sleep):
            await self.on_sleep()

    def is_alive(self, run_id: str) -> bool:
        self.liveness_checks.append(run_id)
        if callable(self.on_liveness_check):
            self.on_liveness_check()
        return self.alive


@dataclass
class FixedClock:
    def now(self) -> datetime:
        return NOW


@pytest.fixture
def seams(monkeypatch, locks):
    fake = Seams()
    real_project_files = run_command.build_project_files
    pieces = FakeEnvironmentWarehouse(
        locks=locks, sync=fake.sync, snapshots=fake.snapshots, fingerprints=fake.fingerprints
    )
    results = {
        "build_environment_warehouse": OpenedWarehouses(pieces).build,
        "build_orchestrator": lambda *_: fake.orchestrator,
        "build_project_files": real_project_files,
        "build_run_log_writer": lambda *_: fake.write_run_log,
        "build_clock": lambda *_: FixedClock(),
        "build_connection_probe": fake.connection_probe,
        "build_run_launcher": lambda project: lambda request: fake.launch(project, request),
        "build_run_clock": lambda *_: fake.run_clock,
        "build_run_liveness": lambda *_: fake.is_alive,
        "build_run_sleep": lambda *_: fake.sleep,
    }

    def spy(name):
        def build(*args, **kwargs):
            fake.calls.append(name)
            if name in fake.errors:
                raise fake.errors[name]
            if name == "build_environment_warehouse":
                return results[name](*args, **kwargs)
            return results.get(name, lambda *_: object())(*args)

        return build

    for name in SEAMS:
        monkeypatch.setattr(mcp_server if name in MCP_SEAMS else run_command, name, spy(name))
    return fake


@pytest.fixture
def project(tmp_path, monkeypatch):
    secrets = write_project(tmp_path)
    for name in secrets:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("DAGSTER_HOME", raising=False)
    return tmp_path


async def run_tool(project: Path, tool: str = "run", **arguments: object) -> CallToolResult:
    """`run` or `preview`, then `run_status` for the run id it returned; a refusal as it came."""
    started = await call_tool(project, tool, arguments)
    assert_no_secret(started)
    if started.isError:
        return started
    return await status_tool(project, started.structuredContent["run_id"])


async def status_tool(project: Path, run_id: str, secrets=None) -> CallToolResult:
    result = await call_tool(project, "run_status", {"run_id": run_id})
    assert_no_secret(result, secrets)
    return result


def outcome(result: CallToolResult) -> dict:
    """The finished run's reply, as the synchronous tool used to return it."""
    assert not result.isError, error_text(result)
    assert result.structuredContent["state"] in ("succeeded", "failed")
    return result.structuredContent["result"]


def failure(result: CallToolResult) -> str:
    assert result.structuredContent["state"] == "failed"
    return outcome(result)["error"]


def assert_nothing_touched(seams, locks):
    assert seams.calls == []
    assert locks.events == []
    assert locks.timeouts == []
    assert seams.launched == []


def assert_no_run_started(project: Path) -> None:
    assert not runs_dir(project).exists()


async def test_run_in_dev_returns_the_steps_as_plain_json(project, seams, locks):
    result = await run_tool(project, pipeline="shop_sync", environment="dev")

    assert result.structuredContent["state"] == "succeeded"
    assert result.structuredContent["kind"] == "run"
    assert result.structuredContent["environment"] == "dev"
    reply = outcome(result)
    assert json.loads(json.dumps(reply)) == {
        "pipeline": "shop_sync",
        "environment": "dev",
        "succeeded": True,
        "steps": [
            {
                "name": "sync_shop",
                "status": "passed",
                "checks": [
                    {
                        "table": "customers",
                        "check": "row_count_matches",
                        "status": "pass",
                        "message": "20 rows",
                    }
                ],
                "rows_loaded": {"customers": 20},
                "error": None,
                "preview": None,
                "notes": [],
            }
        ],
    }
    assert locks.events == [("enter", "dev"), ("exit", "dev")]
    assert locks.timeouts == [0]


async def test_run_in_a_branch_builds_it_from_stage_under_stages_lock(project, seams, locks):
    result = await run_tool(project, pipeline="shop_sync", branch="feature/x")

    assert outcome(result)["environment"] == "br_feature_x"
    assert result.structuredContent["environment"] == "br_feature_x"
    assert [plan.environment for plan in seams.orchestrator.plans] == ["br_feature_x"]
    assert locks.events == [("enter", "stage"), ("exit", "stage")]
    assert locks.timeouts == [0]
    assert locks.warehouses[0].database == "w_stage"


async def test_a_preview_reports_counts_and_sample_keys_only(project, seams, locks):
    sample = PreviewSample(inserts=(7,), updates=((8, ("email",)),), deletes=(9,), kept=())
    preview = ReverseSyncPreview(1, 1, 1, 0, sample, written=False)
    seams.orchestrator.steps = (StepReport("push_crm", StepStatus.PASSED, preview=preview),)

    result = await run_tool(project, pipeline="shop_sync", environment="dev")

    assert outcome(result)["steps"][0]["preview"] == {
        "would_insert": 1,
        "would_update": 1,
        "would_delete": 1,
        "kept": 0,
        "sample_insert_keys": ["7"],
        "sample_update_keys": [{"key": "8", "columns": ["email"]}],
        "sample_delete_keys": ["9"],
        "sample_kept_keys": [],
    }


async def test_a_step_that_reports_a_write_is_refused(project, seams, locks):
    sample = PreviewSample(inserts=(), updates=(), deletes=(), kept=())
    written = ReverseSyncPreview(3, 0, 0, 0, sample, written=True)
    seams.orchestrator.steps = (StepReport("push_crm", StepStatus.PASSED, preview=written),)

    result = await run_tool(project, pipeline="shop_sync", environment="dev")

    text = failure(result)
    assert "reported a write in dev" in text
    assert "passed" not in text


@pytest.mark.parametrize(
    "arguments",
    [
        {"environment": "stage"},
        {"environment": "prod"},
        {"environment": "qa"},
        {"environment": "Dev"},
        {"environment": "dev", "branch": "feat"},
        {},
    ],
)
async def test_every_other_environment_is_refused_before_anything_runs(
    project, seams, locks, arguments
):
    result = await run_tool(project, pipeline="shop_sync", **arguments)

    assert "exactly `dev`" in error_text(result)
    assert_nothing_touched(seams, locks)
    assert_no_run_started(project)


async def test_dev_sharing_stages_warehouse_is_refused_before_anything_runs(tmp_path, seams, locks):
    write_project(tmp_path, DEV_SHARES_STAGE_WAREHOUSE)

    result = await call_tool(tmp_path, "run", {"pipeline": "shop_sync", "environment": "dev"})

    assert_no_secret(result, secret_values(DEV_SHARES_STAGE_WAREHOUSE))
    assert "dev uses the same database as stage" in error_text(result)
    assert_nothing_touched(seams, locks)
    assert_no_run_started(tmp_path)


async def test_dev_sharing_a_duckdb_file_with_stage_is_refused(tmp_path, seams, locks):
    settings = """
environments:
  dev:
    warehouse: {type: duckdb, path: data/../warehouse.duckdb}
    sources: {}
  stage:
    warehouse: {type: duckdb, path: warehouse.duckdb}
    sources: {}
"""
    write_project(tmp_path, settings)

    result = await call_tool(tmp_path, "run", {"pipeline": "shop_sync", "environment": "dev"})

    assert_no_secret(result, secret_values(settings))
    assert "dev uses the same database as stage" in error_text(result)
    assert_nothing_touched(seams, locks)
    assert_no_run_started(tmp_path)


async def test_adops_yaml_is_read_again_on_every_call(project, seams, locks):
    first = await run_tool(project, pipeline="shop_sync", environment="dev")
    (project / "adops.yaml").write_text(DEV_SHARES_STAGE_WAREHOUSE)
    seams.calls.clear()
    seams.launched.clear()
    locks.events.clear()
    locks.timeouts.clear()

    second = await call_tool(project, "run", {"pipeline": "shop_sync", "environment": "dev"})

    assert first.structuredContent["state"] == "succeeded"
    assert_no_secret(second)
    assert "dev uses the same database as stage" in error_text(second)
    assert_nothing_touched(seams, locks)


async def test_a_held_dev_lock_replies_busy_at_once(project, seams, locks):
    locks.error = WarehouseLocked("dev", 0)

    result = await run_tool(project, pipeline="shop_sync", environment="dev")

    assert failure(result) == "The dev Warehouse is busy with another run; try again later."
    assert locks.timeouts == [0]
    assert "build_orchestrator" in seams.calls
    assert seams.orchestrator.plans == []


async def test_a_held_stage_lock_replies_busy_for_a_branch_run(project, seams, locks):
    locks.error = WarehouseLocked("stage", 0)

    result = await run_tool(project, pipeline="shop_sync", branch="feat")

    assert failure(result) == "The stage Warehouse is busy with another run; try again later."
    assert locks.timeouts == [0]
    assert seams.calls == START_SEAMS + RUN_SEAMS + OPENING_SEAMS + RUN_LOG_SEAMS + STATUS_SEAMS
    assert seams.run_logs == [
        (
            "br_feat",
            "shop_sync",
            "Another run is using the stage Warehouse; gave up after 0 minutes.\n",
        )
    ]


@pytest.mark.parametrize("tool", ["run", "preview"])
async def test_an_mcp_run_writes_one_run_log_of_the_cli_output(project, seams, locks, tool):
    result = await run_tool(project, tool, pipeline="shop_sync", environment="dev")

    assert result.structuredContent["state"] == "succeeded"
    assert result.structuredContent["run_log"] is None
    assert seams.run_logs == [
        (
            "dev",
            "shop_sync",
            "step sync_shop: passed — customers 20 rows\n"
            "  check customers row_count_matches: pass\n"
            "Pipeline shop_sync passed in Environment dev.\n",
        )
    ]
    for _, _, text in seams.run_logs:
        for value in secret_values().values():
            assert value not in text


def test_run_project_keeps_the_cli_wait_by_default(project, seams, locks):
    run_command.run_project(project, "shop_sync", "dev")

    assert locks.timeouts == [DEFAULT_LOCK_TIMEOUT]


def test_adops_run_keeps_the_cli_wait(project, seams, locks):
    result = runner.invoke(cli.app, ["run", "shop_sync", "--project", str(project)])

    assert result.exit_code == 0, result.output
    assert locks.timeouts == [DEFAULT_LOCK_TIMEOUT]


async def test_a_branch_run_without_stages_secret_names_the_secret_reference(project, seams, locks):
    env = (project / ".env").read_text().splitlines()
    kept = [line for line in env if not line.startswith("ADOPS_MCP_STAGE_WAREHOUSE_PASSWORD=")]
    (project / ".env").write_text("\n".join(kept) + "\n")

    result = await run_tool(project, pipeline="shop_sync", branch="feat")

    assert "ADOPS_MCP_STAGE_WAREHOUSE_PASSWORD" in failure(result)
    assert locks.events == []


async def test_a_branch_run_before_stage_ran_rebuilds_every_step(project, seams, locks):
    seams.fingerprints.saved.clear()

    result = await run_tool(project, pipeline="shop_sync", branch="feat")

    reply = outcome(result)
    assert reply["environment"] == "br_feat"
    assert [step["status"] for step in reply["steps"]] == ["passed"]
    [plan] = seams.orchestrator.plans
    assert [task.name for task in plan.steps] == ["sync_shop"]
    assert seams.fingerprints.saved == {}


async def test_invalid_adops_yaml_returns_the_validation_lines(project, seams, locks):
    broken = SETTINGS.replace("port: 5433, database: w_dev", "port: nope, database: w_dev")
    (project / "adops.yaml").write_text(broken)
    with pytest.raises(PipelineValidationError) as caught:
        load_project_settings(broken)

    result = await run_tool(project, pipeline="shop_sync", environment="dev")

    assert error_text(result) == "Error executing tool run: " + "\n".join(error_lines(caught.value))
    assert_nothing_touched(seams, locks)
    assert_no_run_started(project)


async def test_a_missing_pipeline_file_is_named(project, seams, locks):
    result = await run_tool(project, pipeline="nope", environment="dev")

    assert failure(result) == "pipelines/nope.yaml: file not found"


async def test_an_unreachable_warehouse_fails_the_first_step(project, seams, locks):
    locks.error = WarehouseUnreachable()

    result = await run_tool(project, pipeline="shop_sync", environment="dev")

    reply = outcome(result)
    assert result.structuredContent["state"] == "failed"
    assert reply["succeeded"] is False
    assert reply["steps"][0]["status"] == "failed"
    assert reply["steps"][0]["error"] == str(WarehouseUnreachableError("shop_sync", "sync_shop"))


async def test_an_unexpected_error_is_reduced_to_its_type(project, seams, locks):
    secret = secret_values()["ADOPS_MCP_DEV_WAREHOUSE_PASSWORD"]
    seams.errors["build_environment_warehouse"] = RuntimeError(
        f"connect failed with password {secret}"
    )

    result = await run_tool(project, pipeline="shop_sync", environment="dev")

    assert failure(result) == "unexpected RuntimeError"


@pytest.mark.parametrize("tool", ["run", "preview"])
@pytest.mark.parametrize(
    ("arguments", "environment", "branch"),
    [({"environment": "dev"}, "dev", None), ({"branch": "feat"}, "br_feat", "feat")],
)
async def test_a_run_replies_with_a_run_id_at_once_and_runs_only_in_the_child(
    project, seams, locks, tool, arguments, environment, branch
):
    seams.run_child = False

    result = await call_tool(project, tool, {"pipeline": "shop_sync", **arguments})

    assert_no_secret(result)
    reply = result.structuredContent
    assert reply == {"run_id": reply["run_id"], "state": "running", "note": POLL_RUN_STATUS}
    assert len(reply["run_id"]) == 32
    assert int(reply["run_id"], 16) >= 0
    assert seams.launched == [
        BackgroundRunRequest(reply["run_id"], "shop_sync", branch, tool == "preview")
    ]
    assert seams.orchestrator.plans == []
    assert locks.events == []
    assert locks.timeouts == []
    assert seams.calls == START_SEAMS
    stored = json.loads((runs_dir(project) / f"{reply['run_id']}.json").read_text())
    assert stored == {
        "run_id": reply["run_id"],
        "state": "running",
        "kind": tool,
        "environment": environment,
        "run_log": None,
        "result": None,
        "started_at": NOW.isoformat(),
    }


@pytest.mark.parametrize("tool", ["run", "preview"])
async def test_a_branch_run_without_a_stage_environment_is_refused_at_once(
    tmp_path, seams, locks, tool
):
    settings = SETTINGS.split("  stage:")[0]
    write_project(tmp_path, settings)

    result = await call_tool(tmp_path, tool, {"pipeline": "shop_sync", "branch": "feat"})

    assert_no_secret(result, secret_values(settings))
    assert "stage" in error_text(result)
    assert seams.launched == []
    assert_no_run_started(tmp_path)


def test_the_default_launcher_spawns_the_hidden_child_detached_with_its_own_secrets(
    project, monkeypatch
):
    secrets = secret_values()
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    spawned: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(
        mcp_server.subprocess, "Popen", lambda argv, **kwargs: spawned.append((argv, kwargs))
    )
    launch = mcp_server.build_run_launcher(project)

    launch(BackgroundRunRequest(RUN_ID, "shop_sync", None, False))
    launch(BackgroundRunRequest(RUN_ID, "shop_sync", "feat", True))

    [(dev_argv, dev), (branch_argv, branch)] = spawned
    for kwargs in (dev, branch):
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["stdout"] is subprocess.DEVNULL
        assert kwargs["stderr"] is subprocess.DEVNULL
        assert kwargs["start_new_session"] is True
        assert kwargs["cwd"] == project
    child = ["--run-id", RUN_ID, "--pipeline", "shop_sync", "--project", str(project)]
    assert dev_argv == [sys.executable, "-c", CHILD_ENTRY, "assistant-run", *child]
    assert branch_argv[3:] == ["assistant-run", *child, "--branch", "feat", "--preview"]
    dev_values = set(dev["env"].values())
    branch_values = set(branch["env"].values())
    for name, value in secrets.items():
        assert (value in dev_values) == ("_STAGE_" not in name and "_PROD_" not in name)
        assert (value in branch_values) == ("_DEV_" not in name and "_PROD_" not in name)
    assert dev["env"]["PATH"] == os.environ["PATH"]


def test_the_seams_build_the_real_clock_liveness_and_sleep(tmp_path):
    clock = mcp_server.build_run_clock(tmp_path)
    assert clock.now().tzinfo is not None
    assert mcp_server.build_run_liveness(tmp_path)(RUN_ID) is False
    assert mcp_server.build_run_sleep(tmp_path) is anyio.sleep


def plant_status(project: Path, run_id: str = RUN_ID, **fields: object) -> None:
    status = {
        "run_id": run_id,
        "state": "running",
        "kind": "run",
        "environment": "dev",
        "run_log": None,
        "result": None,
        "started_at": NOW.isoformat(),
        **fields,
    }
    write_status(project, run_id, status)


def test_one_run_status_call_waits_well_inside_a_client_timeout():
    assert timedelta(seconds=20) <= RUN_STATUS_WAIT <= timedelta(seconds=30)
    assert RUN_STATUS_POLL == timedelta(seconds=1)


async def test_run_status_of_a_live_run_waits_the_full_limit_then_is_running(project, seams):
    plant_status(project)
    seams.alive = True
    seams.run_clock.moment = NOW + START_GRACE * 10

    result = await status_tool(project, RUN_ID)

    assert result.structuredContent == {
        "run_id": RUN_ID,
        "state": "running",
        "kind": "run",
        "environment": "dev",
        "run_log": None,
        "result": None,
    }
    waited = sum(seams.sleeps)
    assert waited == RUN_STATUS_WAIT.total_seconds()
    assert seams.sleeps == [RUN_STATUS_POLL.total_seconds()] * len(seams.sleeps)
    assert len(seams.liveness_checks) == len(seams.sleeps) + 1


async def test_run_status_returns_the_result_on_the_call_during_which_the_run_finished(
    project, seams
):
    plant_status(project)
    seams.alive = True
    seams.run_clock.moment = NOW + START_GRACE * 10
    stored = {"error": "The dev Warehouse is busy with another run; try again later."}

    async def finish_after_three_seconds() -> None:
        if len(seams.sleeps) == 3:
            plant_status(project, state="succeeded", result=stored, run_log="r.log")

    seams.on_sleep = finish_after_three_seconds

    result = await status_tool(project, RUN_ID)

    assert result.structuredContent == {
        "run_id": RUN_ID,
        "state": "succeeded",
        "kind": "run",
        "environment": "dev",
        "run_log": "r.log",
        "result": stored,
    }
    assert result.structuredContent == mcp_server.background_run_status(project, RUN_ID)
    assert seams.sleeps == [1.0, 1.0, 1.0]


async def test_run_status_stops_at_the_limit_even_when_each_pass_takes_longer(project, seams):
    plant_status(project)
    seams.alive = True
    seams.run_clock.moment = NOW + START_GRACE * 10
    started = seams.run_clock.moment

    async def slow_read() -> None:
        seams.run_clock.moment += timedelta(seconds=6)

    seams.on_sleep = slow_read

    result = await status_tool(project, RUN_ID)

    assert result.structuredContent["state"] == "running"
    assert len(seams.sleeps) == 4
    elapsed = seams.run_clock.moment - started
    assert RUN_STATUS_WAIT <= elapsed <= RUN_STATUS_WAIT + RUN_STATUS_POLL + timedelta(seconds=6)


async def test_run_status_stops_waiting_once_a_child_that_died_passes_the_start_grace(
    project, seams
):
    plant_status(project)
    seams.run_clock.moment = NOW + START_GRACE - timedelta(seconds=2)

    result = await status_tool(project, RUN_ID)

    assert result.structuredContent["state"] == "failed"
    assert result.structuredContent["result"] == {"error": STOPPED_WITHOUT_RESULT}
    assert seams.sleeps == [1.0, 1.0, 1.0]


async def test_run_status_of_a_dead_child_inside_the_start_grace_is_still_running(project, seams):
    plant_status(project, environment="br_feat", kind="preview")
    seams.run_clock.moment = NOW

    result = await status_tool(project, RUN_ID)

    assert result.structuredContent["state"] == "running"
    assert result.structuredContent["environment"] == "br_feat"
    assert result.structuredContent["result"] is None
    assert sum(seams.sleeps) == RUN_STATUS_WAIT.total_seconds()


async def test_run_status_of_a_dead_child_after_the_start_grace_is_failed(project, seams):
    plant_status(project)
    seams.run_clock.moment = NOW + START_GRACE + timedelta(seconds=1)

    result = await status_tool(project, RUN_ID)

    assert result.structuredContent["state"] == "failed"
    assert result.structuredContent["result"] == {"error": STOPPED_WITHOUT_RESULT}
    assert seams.sleeps == []
    stored = json.loads((runs_dir(project) / f"{RUN_ID}.json").read_text())
    assert stored["state"] == "running"


async def test_run_status_reads_the_result_a_child_left_while_it_was_checked(project, seams):
    plant_status(project)
    seams.run_clock.moment = NOW + START_GRACE * 2
    finished = {"error": "The dev Warehouse is busy with another run; try again later."}
    seams.on_liveness_check = lambda: plant_status(
        project, state="failed", result=finished, run_log="20261122T093000Z-shop_sync.log"
    )

    result = await status_tool(project, RUN_ID)

    assert result.structuredContent["state"] == "failed"
    assert result.structuredContent["result"] == finished
    assert result.structuredContent["run_log"] == "20261122T093000Z-shop_sync.log"


async def test_run_status_of_a_finished_run_never_checks_liveness(project, seams):
    plant_status(project, state="succeeded", result={"error": "x"})

    result = await status_tool(project, RUN_ID)

    assert result.structuredContent["state"] == "succeeded"
    assert seams.liveness_checks == []
    assert seams.sleeps == []


@pytest.fixture
def status_reads(monkeypatch):
    reads: list[str] = []
    real = mcp_server.read_status

    def spy(project, run_id):
        reads.append(run_id)
        return real(project, run_id)

    monkeypatch.setattr(mcp_server, "read_status", spy)
    return reads


@pytest.mark.parametrize(
    "run_id",
    ["../../adops.yaml", "/etc/passwd", f"../logs/dev/{RUN_ID}", RUN_ID.upper(), RUN_ID + "0", ""],
)
async def test_run_status_refuses_anything_but_a_run_id_before_reading(
    project, seams, status_reads, run_id
):
    result = await status_tool(project, run_id)

    assert error_text(result) == f"Error executing tool run_status: {ONLY_RUN_IDS}"
    assert status_reads == []
    assert seams.liveness_checks == []
    assert seams.sleeps == []


async def test_run_status_names_an_unknown_run_id(project, seams, status_reads):
    result = await status_tool(project, RUN_ID)

    assert error_text(result) == f"Error executing tool run_status: {NO_SUCH_RUN}"
    assert status_reads == [RUN_ID]
    assert seams.sleeps == []


async def test_run_status_refuses_a_symlinked_status_file(project, seams, tmp_path_factory):
    elsewhere = tmp_path_factory.mktemp("elsewhere") / "status.json"
    elsewhere.write_text(json.dumps({"state": "succeeded", "environment": "dev"}))
    runs_dir(project).mkdir(parents=True)
    (runs_dir(project) / f"{RUN_ID}.json").symlink_to(elsewhere)

    result = await status_tool(project, RUN_ID)

    assert error_text(result) == f"Error executing tool run_status: {ONLY_RUN_IDS}"


@pytest.mark.parametrize("environment", ["prod", "stage", "qa", None, 7])
async def test_run_status_refuses_a_record_outside_dev_and_branches(project, seams, environment):
    secret = secret_values()["ADOPS_MCP_PROD_WAREHOUSE_PASSWORD"]
    plant_status(project, environment=environment, state="succeeded", result={"error": secret})

    result = await status_tool(project, RUN_ID)

    assert error_text(result) == f"Error executing tool run_status: {ONLY_DEV_OR_BRANCH_RUNS}"
    assert seams.liveness_checks == []
    assert seams.sleeps == []


async def test_other_tools_answer_while_run_status_is_waiting(project, seams):
    plant_status(project)
    seams.alive = True
    seams.run_clock.moment = NOW + START_GRACE * 10
    waiting = anyio.Event()
    release = anyio.Event()

    async def hold_open() -> None:
        waiting.set()
        await release.wait()
        plant_status(project, state="succeeded", result={"error": "x"})

    seams.on_sleep = hold_open
    replies: dict[str, CallToolResult] = {}
    server = mcp_server.build_server(project)
    async with create_connected_server_and_client_session(server) as session:

        async def poll() -> None:
            replies["run_status"] = await session.call_tool("run_status", {"run_id": RUN_ID})

        async with anyio.create_task_group() as group:
            group.start_soon(poll)
            await waiting.wait()
            replies["validate"] = await session.call_tool("validate", {})
            assert "run_status" not in replies
            release.set()

    assert not replies["validate"].isError
    assert replies["run_status"].structuredContent["state"] == "succeeded"


def test_assert_no_secret_catches_a_secret_in_structured_content():
    secret = secret_values()["ADOPS_MCP_ALERT_WEBHOOK"]
    leaking = CallToolResult(
        content=[TextContent(type="text", text="fine")], structuredContent={"error": secret}
    )

    with pytest.raises(AssertionError, match="ADOPS_MCP_ALERT_WEBHOOK"):
        assert_no_secret(leaking)


def test_stdout_goes_to_stderr_while_the_protocol_keeps_real_stdout(capfd):
    with mcp_server.stdout_to_stderr() as protocol:
        print("from-print")
        sys.stdout.flush()
        os.write(1, b"from-fd-1\n")
        os.write(protocol, b"protocol\n")

    captured = capfd.readouterr()
    assert captured.out == "protocol\n"
    assert "from-print" in captured.err
    assert "from-fd-1" in captured.err


def test_serve_writes_the_protocol_to_real_stdout_only(capfd, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"")))

    async def fake_serve_streams(server, stdin, stdout):
        print("engine noise")
        await stdout.write("protocol\n")
        await stdout.flush()

    monkeypatch.setattr(mcp_server, "serve_streams", fake_serve_streams)

    mcp_server.serve(mcp_server.build_server(tmp_path))

    captured = capfd.readouterr()
    assert captured.out == "protocol\n"
    assert "engine noise" in captured.err


async def test_serve_streams_answers_json_rpc_over_the_given_streams(tmp_path):
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    stdout = io.StringIO()

    def reply(request_id: int) -> dict | None:
        replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
        return next((r for r in replies if r.get("id") == request_id), None)

    async def stdin():
        # The server cancels requests still in flight when stdin ends, so hold
        # stdin open until the tools/list reply is written.
        for request in requests:
            yield json.dumps(request) + "\n"
        while reply(2) is None:
            await anyio.sleep(0.01)

    with anyio.fail_after(10):
        await mcp_server.serve_streams(
            mcp_server.build_server(tmp_path), stdin(), anyio.wrap_file(stdout)
        )

    tools = reply(2)["result"]["tools"]
    assert {tool["name"] for tool in tools} == TOOLS


def test_adops_mcp_serves_the_project(monkeypatch, tmp_path):
    served = []
    monkeypatch.setattr(mcp_server, "serve", served.append)

    result = runner.invoke(cli.app, ["mcp", "--project", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert len(served) == 1


async def list_tools(project: Path) -> dict[str, dict]:
    server = mcp_server.build_server(project)
    async with create_connected_server_and_client_session(server) as session:
        listed = await session.list_tools()
    return {tool.name: tool.inputSchema for tool in listed.tools}


async def test_the_server_lists_exactly_the_built_tools(tmp_path):
    assert set(await list_tools(tmp_path)) == TOOLS


async def validate_tool(project: Path, **arguments: object) -> CallToolResult:
    result = await call_tool(project, "validate", arguments)
    assert_no_secret(result)
    return result


async def test_validate_takes_only_an_optional_pipeline(tmp_path):
    schema = (await list_tools(tmp_path))["validate"]

    assert set(schema["properties"]) == {"pipeline"}
    assert schema.get("required", []) == []


@pytest.mark.parametrize("arguments", [{}, {"pipeline": "shop_sync"}])
async def test_validate_passes_a_valid_project_without_connecting(project, seams, locks, arguments):
    result = await validate_tool(project, **arguments)

    assert result.structuredContent == {
        "valid": True,
        "problems": [],
        "skipped": [],
        "schedules": ["shop_sync: no schedule"],
        "warnings": [],
    }
    assert_nothing_touched(seams, locks)


async def test_validate_returns_likely_pii_warnings_and_stays_valid(project, seams, locks):
    (project / "pipelines" / "shop_sync.yaml").write_text(PIPELINE_WITH_UNMARKED_EMAIL)

    result = await validate_tool(project)

    reply = result.structuredContent
    assert reply["valid"] is True
    assert reply["problems"] == []
    assert reply["warnings"] == [
        "pipelines/shop_sync.yaml: Step sync_shop, table customers: email looks like personal "
        "data and has no pii: setting (drop, hash, keep or redact)"
    ]
    assert_nothing_touched(seams, locks)


async def test_validate_returns_the_problems_of_a_failing_pipeline(project, seams, locks):
    (project / "pipelines" / "shop_sync.yaml").write_text(PIPELINE_WITH_UNKNOWN_SOURCE)

    result = await validate_tool(project, pipeline="shop_sync")

    reply = result.structuredContent
    assert reply["valid"] is False
    assert reply["problems"] == [
        "pipelines/shop_sync.yaml: steps[0].source: no Source with this name in the Environment "
        f"(Environment {name})"
        for name in ("dev", "prod", "stage")
    ]
    assert reply["schedules"] == ["shop_sync: no schedule"]
    assert_nothing_touched(seams, locks)


async def test_validate_returns_the_problems_of_a_bad_accepted_change_record(project, seams, locks):
    accepted = project / "pipelines" / "accepted"
    accepted.mkdir()
    (accepted / "r1.yaml").write_text("pipeline: nope\ntable: orders\nchanges: [id dropped]\n")

    result = await validate_tool(project)

    reply = result.structuredContent
    assert reply["valid"] is False
    assert reply["problems"] == ["pipelines/accepted/r1.yaml: pipeline: no Pipeline with this name"]
    assert_nothing_touched(seams, locks)


async def test_validate_names_a_missing_pipeline(project, seams, locks):
    result = await validate_tool(project, pipeline="nope")

    assert result.structuredContent["problems"] == ["pipelines/nope.yaml: file not found"]
    assert_nothing_touched(seams, locks)


async def test_validate_turns_broken_adops_yaml_into_its_problem_line(project, seams, locks):
    (project / "adops.yaml").write_text("environments: [dev\n")

    result = await validate_tool(project)

    reply = result.structuredContent
    assert reply["valid"] is False
    assert reply["problems"] == ["adops.yaml: (root): not valid YAML (line 2, column 1)"]
    assert reply["schedules"] == []
    assert_nothing_touched(seams, locks)


async def test_validate_reduces_an_unexpected_error_to_its_type(project, seams, locks, monkeypatch):
    secret = secret_values()["ADOPS_MCP_DEV_SHOP_PASSWORD"]

    def failing(*_):
        raise RuntimeError(f"connect to shop with {secret}")

    monkeypatch.setattr(mcp_server, "validate_project", failing)

    result = await validate_tool(project)

    assert error_text(result) == "Error executing tool validate: unexpected RuntimeError"


PIPELINE_WITH_UNKNOWN_SOURCE = """
name: shop_sync
steps:
  - name: sync_shop
    source: crm_db
    tables:
      - name: customers
        mode: full_refresh
        primary_key: id
"""

PIPELINE_WITH_UNMARKED_EMAIL = """
name: shop_sync
steps:
  - name: sync_shop
    source: shop
    tables:
      - name: customers
        mode: full_refresh
        primary_key: id
        checks:
          - {type: not_null, column: email}
"""

ROW_VALUE = "ROWVALUE-zz9"


async def preview_tool(project: Path, **arguments: object) -> CallToolResult:
    return await run_tool(project, "preview", **arguments)


def wide_preview() -> ReverseSyncPreview:
    keys = tuple(range(1, 9))
    sample = PreviewSample(
        inserts=(*keys[:7], ROW_VALUE),
        updates=tuple((key, ("email",)) for key in keys),
        deletes=keys,
        kept=keys,
    )
    return ReverseSyncPreview(8, 8, 8, 8, sample, written=False)


def steps_with_a_reverse_sync() -> tuple[StepReport, ...]:
    check = CheckResult("row_count_matches", "customers", CheckStatus.PASS, ROW_VALUE)
    sync = StepReport("sync_shop", StepStatus.PASSED, (check,), {"customers": 20})
    return (sync, StepReport("push_crm", StepStatus.PASSED, preview=wide_preview()))


async def test_preview_returns_counts_and_capped_sample_keys_only(project, seams, locks):
    seams.orchestrator.steps = steps_with_a_reverse_sync()

    result = await preview_tool(project, pipeline="shop_sync", environment="dev")

    assert result.structuredContent["kind"] == "preview"
    capped = ["1", "2", "3", "4", "5"]
    assert outcome(result) == {
        "pipeline": "shop_sync",
        "environment": "dev",
        "succeeded": True,
        "previews": [
            {
                "step": "push_crm",
                "preview": {
                    "would_insert": 8,
                    "would_update": 8,
                    "would_delete": 8,
                    "kept": 8,
                    "sample_insert_keys": capped,
                    "sample_update_keys": [{"key": key, "columns": ["email"]} for key in capped],
                    "sample_delete_keys": capped,
                    "sample_kept_keys": capped,
                },
            }
        ],
        "errors": [],
    }
    serialized = result.model_dump_json()
    assert ROW_VALUE not in serialized
    assert "rows_loaded" not in serialized
    assert "checks" not in serialized
    assert locks.events == [("enter", "dev"), ("exit", "dev")]
    assert locks.timeouts == [0]


async def test_preview_in_a_branch_previews_from_stages_lock(project, seams, locks):
    seams.orchestrator.steps = steps_with_a_reverse_sync()

    result = await preview_tool(project, pipeline="shop_sync", branch="feature/x")

    reply = outcome(result)
    assert reply["environment"] == "br_feature_x"
    assert [entry["step"] for entry in reply["previews"]] == ["push_crm"]
    assert [plan.environment for plan in seams.orchestrator.plans] == ["br_feature_x"]
    assert locks.events == [("enter", "stage"), ("exit", "stage")]
    assert locks.timeouts == [0]


async def test_preview_refuses_a_step_that_reports_a_write(project, seams, locks):
    sample = PreviewSample(inserts=(), updates=(), deletes=(), kept=())
    written = ReverseSyncPreview(3, 0, 0, 0, sample, written=True)
    seams.orchestrator.steps = (StepReport("push_crm", StepStatus.PASSED, preview=written),)

    result = await preview_tool(project, pipeline="shop_sync", environment="dev")

    assert "reported a write in dev" in failure(result)


@pytest.mark.parametrize(
    "arguments",
    [{"environment": "stage"}, {"environment": "prod"}, {"environment": "qa"}, {}],
)
async def test_preview_refuses_every_other_environment_before_anything_runs(
    project, seams, locks, arguments
):
    result = await preview_tool(project, pipeline="shop_sync", **arguments)

    assert "exactly `dev`" in error_text(result)
    assert_nothing_touched(seams, locks)
    assert_no_run_started(project)


async def test_preview_refuses_dev_sharing_stages_warehouse(tmp_path, seams, locks):
    write_project(tmp_path, DEV_SHARES_STAGE_WAREHOUSE)

    result = await call_tool(tmp_path, "preview", {"pipeline": "shop_sync", "environment": "dev"})

    assert_no_secret(result, secret_values(DEV_SHARES_STAGE_WAREHOUSE))
    assert "dev uses the same database as stage" in error_text(result)
    assert_nothing_touched(seams, locks)
    assert_no_run_started(tmp_path)


@pytest.mark.parametrize(
    ("environment", "arguments"),
    [("dev", {"environment": "dev"}), ("stage", {"branch": "feat"})],
)
async def test_a_held_lock_gives_preview_the_same_busy_reply_as_run(
    project, seams, locks, environment, arguments
):
    locks.error = WarehouseLocked(environment, 0)

    previewed = await preview_tool(project, pipeline="shop_sync", **arguments)
    ran = await run_tool(project, pipeline="shop_sync", **arguments)

    busy = f"The {environment} Warehouse is busy with another run; try again later."
    assert failure(previewed) == busy
    assert failure(ran) == busy
    assert locks.timeouts == [0, 0]


async def test_preview_with_an_unreachable_target_returns_the_steps_error(project, seams, locks):
    locks.error = WarehouseUnreachable()

    result = await preview_tool(project, pipeline="shop_sync", environment="dev")

    reply = outcome(result)
    assert reply["succeeded"] is False
    assert reply["previews"] == []
    assert reply["errors"] == [
        {"step": "sync_shop", "error": str(WarehouseUnreachableError("shop_sync", "sync_shop"))}
    ]


async def test_preview_maps_invalid_adops_yaml_to_its_problem_lines(project, seams, locks):
    (project / "adops.yaml").write_text("environments: [dev\n")

    result = await preview_tool(project, pipeline="shop_sync", environment="dev")

    assert error_text(result) == (
        "Error executing tool preview: (root): not valid YAML (line 2, column 1)"
    )
    assert_nothing_touched(seams, locks)
    assert_no_run_started(project)


STAGE_SCHEMAS = ("analytics", "raw_shop", "adops")


@pytest.fixture
def branch_warehouse(monkeypatch, warehouses):
    fake = FakeBranchSchemas()
    monkeypatch.setattr(drop_branch_command, "build_warehouse_schemas", lambda *_: fake)
    monkeypatch.setattr(drop_branch_command, "build_branch_state", lambda *_: fake)
    return fake


async def drop_branch_tool(project: Path, **arguments: object) -> CallToolResult:
    result = await call_tool(project, "drop_branch", arguments)
    assert_no_secret(result)
    return result


def assert_nothing_dropped(branch_warehouse, locks):
    assert branch_warehouse.listed == []
    assert branch_warehouse.dropped == []
    assert branch_warehouse.deleted_state == []
    assert locks.events == []


async def test_drop_branch_takes_only_a_branch(tmp_path):
    schema = (await list_tools(tmp_path))["drop_branch"]

    assert set(schema["properties"]) == {"branch"}
    assert schema["required"] == ["branch"]


async def test_drop_branch_drops_only_the_branchs_schemas_under_stages_lock(
    project, branch_warehouse, warehouses, locks
):
    result = await drop_branch_tool(project, branch="feat")

    assert result.structuredContent == {
        "environment": "br_feat",
        "dropped_schemas": ["br_feat__analytics", "br_feat__raw_shop"],
    }
    assert branch_warehouse.dropped == ["br_feat__analytics", "br_feat__raw_shop"]
    assert branch_warehouse.deleted_state == ["br_feat"]
    assert locks.events == [("enter", "stage"), ("exit", "stage")]
    assert locks.timeouts == [mcp_server.ASSISTANT_LOCK_TIMEOUT]
    assert [warehouse.database for warehouse in locks.warehouses] == ["w_stage"]
    assert [(name, branch) for name, branch, _ in warehouses.calls] == [("stage", None)]


async def test_drop_branch_with_nothing_left_succeeds(project, branch_warehouse, locks):
    branch_warehouse.names = STAGE_SCHEMAS

    result = await drop_branch_tool(project, branch="feat")

    assert result.structuredContent == {"environment": "br_feat", "dropped_schemas": []}
    assert branch_warehouse.dropped == []


async def test_drop_branch_refuses_an_empty_branch_before_anything_runs(
    project, branch_warehouse, locks
):
    result = await drop_branch_tool(project, branch="")

    assert error_text(result) == (
        "Error executing tool drop_branch: the Assistant works only in the Environment named "
        "exactly `dev` or in a Branch Environment; name `dev` or a branch"
    )
    assert_nothing_dropped(branch_warehouse, locks)
    assert locks.timeouts == []


async def test_drop_branch_rejects_a_branch_name_without_letters_or_digits(
    project, branch_warehouse, locks
):
    result = await drop_branch_tool(project, branch="///")

    assert error_text(result) == (
        "Error executing tool drop_branch: --branch: the branch name has no letters or digits "
        "to name a Branch Environment"
    )
    assert branch_warehouse.listed == []
    assert branch_warehouse.deleted_state == []


async def test_a_held_stage_lock_replies_busy_to_drop_branch_at_once(
    project, branch_warehouse, locks
):
    locks.error = WarehouseLocked("stage", 0)

    result = await drop_branch_tool(project, branch="feat")

    assert error_text(result) == (
        "Error executing tool drop_branch: "
        "The stage Warehouse is busy with another run; try again later."
    )
    assert locks.timeouts == [mcp_server.ASSISTANT_LOCK_TIMEOUT]
    assert_nothing_dropped(branch_warehouse, locks)


async def test_drop_branch_without_stages_secret_names_only_the_secret_reference(
    project, branch_warehouse, locks
):
    env = (project / ".env").read_text().splitlines()
    kept = [line for line in env if not line.startswith("ADOPS_MCP_STAGE_WAREHOUSE_PASSWORD=")]
    (project / ".env").write_text("\n".join(kept) + "\n")

    result = await drop_branch_tool(project, branch="feat")

    assert "ADOPS_MCP_STAGE_WAREHOUSE_PASSWORD" in error_text(result)
    assert_nothing_dropped(branch_warehouse, locks)


async def test_drop_branch_on_an_unreachable_warehouse_gives_fixed_text(
    project, branch_warehouse, locks
):
    branch_warehouse.error = WarehouseUnreachable()

    result = await drop_branch_tool(project, branch="feat")

    assert error_text(result) == (
        "Error executing tool drop_branch: "
        "The Warehouse is unreachable or locked by another process."
    )
    assert branch_warehouse.deleted_state == []
    assert locks.events == [("enter", "stage"), ("exit", "stage")]


async def test_drop_branch_without_adops_yaml_names_the_file(tmp_path, branch_warehouse, locks):
    result = await drop_branch_tool(tmp_path, branch="feat")

    assert error_text(result) == "Error executing tool drop_branch: adops.yaml: file not found"
    assert_nothing_dropped(branch_warehouse, locks)


async def test_drop_branch_reduces_an_unexpected_error_to_its_type(
    project, branch_warehouse, locks
):
    secret = secret_values()["ADOPS_MCP_STAGE_WAREHOUSE_PASSWORD"]
    branch_warehouse.error = KeyError(f"postgresql://w:{secret}@localhost/w_stage")

    result = await drop_branch_tool(project, branch="feat")

    assert error_text(result) == "Error executing tool drop_branch: unexpected KeyError"
    assert branch_warehouse.deleted_state == []


@dataclass
class AcceptCalls:
    arguments: list[tuple[object, ...]] = field(default_factory=list)


@pytest.fixture
def accepted(monkeypatch):
    calls = AcceptCalls()
    real = mcp_server.accept_project_schema

    def spy(*arguments):
        calls.arguments.append(arguments)
        return real(*arguments)

    monkeypatch.setattr(mcp_server, "accept_project_schema", spy)
    return calls


async def accept_schema_tool(project: Path, **arguments: object) -> CallToolResult:
    result = await call_tool(project, "accept_schema", {"pipeline": "shop_sync", **arguments})
    assert_no_secret(result)
    return result


def assert_nothing_accepted(seams, locks, accepted):
    assert_nothing_touched(seams, locks)
    assert accepted.arguments == []
    assert seams.snapshots.shapes == {}


async def test_accept_schema_takes_a_pipeline_a_table_and_dev_or_a_branch(tmp_path):
    schema = (await list_tools(tmp_path))["accept_schema"]

    assert set(schema["properties"]) == {"pipeline", "table", "environment", "branch"}
    assert sorted(schema["required"]) == ["pipeline", "table"]


async def test_accept_schema_in_dev_records_the_shape_without_a_lock(
    project, seams, locks, accepted
):
    result = await accept_schema_tool(project, table="customers", environment="dev")

    assert result.structuredContent == {
        "pipeline": "shop_sync",
        "table": "customers",
        "step": "sync_shop",
        "environment": "dev",
        "column_count": 2,
        "nullable_columns": [],
        "record_path": None,
        "covered_by": [],
        "reloaded_tables": [],
        "notes": [],
    }
    assert accepted.arguments == [(project, "shop_sync", "customers", "dev")]
    assert seams.snapshots.shapes == {("shop_sync", "shop", "customers"): TableShape(CUSTOMERS)}
    assert locks.events == []
    assert locks.timeouts == []


async def test_accept_schema_names_the_columns_that_may_now_be_null(
    project, seams, locks, accepted
):
    seams.snapshots.shapes[("shop_sync", "shop", "customers")] = TableShape(
        {**CUSTOMERS, "phone": "text"}
    )

    result = await accept_schema_tool(project, table="customers", environment="dev")

    assert result.structuredContent["nullable_columns"] == ["phone"]
    assert seams.sync.nullable == ["phone"]


def seed_dropped_phone(seams) -> None:
    seams.snapshots.shapes[("shop_sync", "shop", "customers")] = TableShape(
        {**CUSTOMERS, "phone": "text"}
    )


DROPPED_PHONE_RECORD = "pipelines/accepted/20261122T093000Z-shop_sync-customers.yaml"


async def test_accept_schema_writes_a_record_and_returns_its_project_path_without_a_lock(
    project, seams, locks, accepted
):
    seed_dropped_phone(seams)

    result = await accept_schema_tool(project, table="customers", environment="dev")

    assert result.structuredContent["record_path"] == DROPPED_PHONE_RECORD
    assert result.structuredContent["covered_by"] == []
    assert (project / DROPPED_PHONE_RECORD).exists()
    [record] = run_command.load_project_records(project)
    assert (record.pipeline, record.table) == ("shop_sync", "customers")
    assert [change.message for change in record.changes] == ["phone dropped"]
    assert locks.events == []
    assert locks.timeouts == []


COMMUNITY_DEV_SETTINGS = SETTINGS.replace(
    "      shop: {type: postgres, host: localhost, port: 5432, database: shop, user: s,\n"
    "             password_env: ADOPS_MCP_DEV_SHOP_PASSWORD}\n",
    "      shop: {type: airbyte, connector: source-faker, version: 7.2.4}\n",
)
KEY_RETYPE_RECORD = "pipelines/accepted/20261122T093000Z-shop_sync-customers.yaml"


async def test_accept_schema_names_a_community_table_reloaded_for_its_retyped_key(
    tmp_path, seams, locks, accepted
):
    write_project(tmp_path, COMMUNITY_DEV_SETTINGS)
    seams.snapshots.shapes[("shop_sync", "shop", "customers")] = TableShape(CUSTOMERS)
    seams.sync.columns = {**CUSTOMERS, "id": "text"}

    result = await accept_schema_tool(tmp_path, table="customers", environment="dev")

    reply = result.structuredContent
    assert reply["record_path"] == KEY_RETYPE_RECORD
    assert reply["reloaded_tables"] == ["customers"]
    assert reply["notes"] == [
        "customers: reloaded from the Source because its primary key was retyped (integer -> text)",
        "Stage and prod reload customers from the Source when they apply this record, "
        "because its primary key was retyped.",
    ]
    assert seams.sync.reloaded == ["customers"]


async def test_accept_schema_names_the_record_that_already_covers_the_change(
    project, seams, locks, accepted
):
    seed_dropped_phone(seams)
    first = await accept_schema_tool(project, table="customers", environment="dev")
    seed_dropped_phone(seams)

    second = await accept_schema_tool(project, table="customers", environment="dev")

    assert second.structuredContent["record_path"] is None
    assert second.structuredContent["covered_by"] == [first.structuredContent["record_path"]]
    assert [path.name for path in (project / "pipelines" / "accepted").iterdir()] == [
        Path(DROPPED_PHONE_RECORD).name
    ]


async def test_accept_schema_refuses_to_overwrite_a_record_with_the_same_name(
    project, seams, locks, accepted
):
    seed_dropped_phone(seams)
    clashing = project / DROPPED_PHONE_RECORD
    clashing.parent.mkdir(parents=True)
    clashing.write_text("pipeline: shop_sync\ntable: orders\nchanges: [id dropped]\n")

    result = await accept_schema_tool(project, table="customers", environment="dev")

    assert result.isError
    assert error_text(result) == (
        f"Error executing tool accept_schema: {DROPPED_PHONE_RECORD}: "
        "a record with this name already exists; nothing accepted"
    )
    assert seams.sync.nullable == []


async def test_accept_schema_passes_on_the_whole_heavy_reload_refusal(
    project, seams, locks, accepted
):
    (project / "pipelines" / "shop_sync.yaml").write_text(
        PIPELINE_WITH_UNMARKED_EMAIL.replace(
            "        primary_key: id\n", "        primary_key: id\n        pii: {email: hash}\n"
        )
    )
    before = TableShape({**CUSTOMERS, "email": "varchar"})
    seams.snapshots.shapes[("shop_sync", "shop", "customers")] = before
    seams.sync.heavy = HeavyFacts(rows=2_000_000, bytes=3_400_000_000)

    result = await accept_schema_tool(project, table="customers", environment="dev")

    assert result.isError
    assert error_text(result) == (
        "Error executing tool accept_schema: Step sync_shop: Heavy Read refused. Once a person "
        "agrees to the read, put the heavy: line shown on the table in its Pipeline:\n"
        "  customers: 2,000,000 rows and 3.4 GB, limit 1,000,000 rows or 1.0 GB "
        "(reloaded whole because a pii change was accepted); it has no Heavy Approval; "
        "add: heavy: {reason: <why it may be read whole>, approved_at_size: 2000000 rows}\n"
        "Nothing was accepted and no table was changed. "
        "Run accept-schema again once the heavy: line is in place."
    )
    assert not (project / "pipelines" / "accepted").exists()
    assert seams.sync.reloaded == []
    assert seams.snapshots.shapes == {("shop_sync", "shop", "customers"): before}


@pytest.mark.parametrize(
    "arguments",
    [
        {"environment": "stage"},
        {"environment": "prod"},
        {"environment": "qa"},
        {"environment": "production"},
        {"environment": "Dev"},
        {"environment": "dev "},
        {"environment": "development"},
        {"environment": "dev", "branch": "feat"},
        {},
    ],
)
async def test_accept_schema_refuses_every_other_environment_before_anything_runs(
    project, seams, locks, accepted, arguments
):
    result = await accept_schema_tool(project, table="customers", **arguments)

    assert "exactly `dev`" in error_text(result)
    assert_nothing_accepted(seams, locks, accepted)


async def test_accept_schema_refuses_a_branch_before_anything_runs(project, seams, locks, accepted):
    result = await accept_schema_tool(project, table="customers", branch="feature")

    assert error_text(result) == (
        "Error executing tool accept_schema: the Assistant accepts a Breaking Change only in "
        "`dev`; to accept one in a Branch Environment, ask the user to run "
        "`adops accept-schema --branch <name>` by hand"
    )
    assert_nothing_accepted(seams, locks, accepted)


async def test_accept_schema_refuses_dev_sharing_stages_warehouse(tmp_path, seams, locks, accepted):
    write_project(tmp_path, DEV_SHARES_STAGE_WAREHOUSE)

    result = await call_tool(
        tmp_path,
        "accept_schema",
        {"pipeline": "shop_sync", "table": "customers", "environment": "dev"},
    )

    assert_no_secret(result, secret_values(DEV_SHARES_STAGE_WAREHOUSE))
    assert "dev uses the same database as stage" in error_text(result)
    assert_nothing_accepted(seams, locks, accepted)


async def test_accept_schema_with_an_unreachable_source_names_only_the_table(project, seams, locks):
    seams.sync.error = SourceUnreachable("customers")

    result = await accept_schema_tool(project, table="customers", environment="dev")

    assert error_text(result) == (
        "Error executing tool accept_schema: The Source of table customers is unreachable."
    )
    assert seams.snapshots.shapes == {}


async def test_accept_schema_with_an_unreachable_warehouse_gives_fixed_text(project, seams, locks):
    seams.snapshots.error = WarehouseUnreachable()

    result = await accept_schema_tool(project, table="customers", environment="dev")

    assert error_text(result) == (
        "Error executing tool accept_schema: "
        "The Warehouse is unreachable or locked by another process."
    )


async def test_accept_schema_without_devs_source_secret_names_only_the_reference(
    project, seams, locks
):
    env = (project / ".env").read_text().splitlines()
    kept = [line for line in env if not line.startswith("ADOPS_MCP_DEV_SHOP_PASSWORD=")]
    (project / ".env").write_text("\n".join(kept) + "\n")

    result = await accept_schema_tool(project, table="customers", environment="dev")

    assert error_text(result) == (
        "Error executing tool accept_schema: these environment variables are not set or are "
        "empty: ADOPS_MCP_DEV_SHOP_PASSWORD"
    )
    assert seams.snapshots.shapes == {}


async def test_accept_schema_for_a_table_missing_from_the_source_says_nothing_was_accepted(
    project, seams, locks
):
    seams.sync.table_exists = False

    result = await accept_schema_tool(project, table="customers", environment="dev")

    assert error_text(result) == (
        "Error executing tool accept_schema: "
        "Step sync_shop: customers not found in Source shop; nothing accepted"
    )
    assert seams.snapshots.shapes == {}


async def test_accept_schema_for_a_table_no_step_copies_names_the_problem(project, seams, locks):
    result = await accept_schema_tool(project, table="orders", environment="dev")

    assert error_text(result) == (
        "Error executing tool accept_schema: orders: no Step in Pipeline shop_sync copies it"
    )


async def test_accept_schema_reduces_an_unexpected_error_to_its_type(project, seams, locks):
    secret = secret_values()["ADOPS_MCP_DEV_WAREHOUSE_PASSWORD"]
    seams.snapshots.error = RuntimeError(f"postgresql://w:{secret}@localhost/w_dev")

    result = await accept_schema_tool(project, table="customers", environment="dev")

    assert error_text(result) == "Error executing tool accept_schema: unexpected RuntimeError"


@dataclass
class FileReads:
    calls: list[str] = field(default_factory=list)


@pytest.fixture
def file_reads(monkeypatch):
    reads = FileReads()

    def spy(name):
        def refuse(*_):
            reads.calls.append(name)
            raise AssertionError(f"{name} must not run for a refused Pipeline name")

        return refuse

    monkeypatch.setattr(run_command, "read_settings", spy("read_settings"))
    monkeypatch.setattr(run_command, "read_project_files", spy("read_project_files"))
    monkeypatch.setattr(mcp_server, "validate_project", spy("validate_project"))
    return reads


PIPELINE_TOOL_ARGUMENTS = {
    "run": {"environment": "dev"},
    "preview": {"environment": "dev"},
    "validate": {},
    "accept_schema": {"table": "customers", "environment": "dev"},
}


@pytest.mark.parametrize("tool", sorted(PIPELINE_TOOL_ARGUMENTS))
@pytest.mark.parametrize("pipeline", ["../adops", "a/b", "a\\b", ".."])
async def test_every_pipeline_tool_refuses_a_name_outside_pipelines_before_reading_a_file(
    project, seams, locks, file_reads, tool, pipeline
):
    arguments = {"pipeline": pipeline, **PIPELINE_TOOL_ARGUMENTS[tool]}

    result = await call_tool(project, tool, arguments)

    assert_no_secret(result)
    assert error_text(result) == (
        f"Error executing tool {tool}: the Assistant takes only a plain Pipeline name, the file "
        "name in pipelines/ without .yaml; a name with a slash, a backslash, two dots in a row "
        "or a NUL character is refused"
    )
    assert file_reads.calls == []
    assert_nothing_touched(seams, locks)
    assert_no_run_started(project)


VIEW_SETTINGS = (
    SETTINGS.replace("user: w,", "user: wh_login_7,")
    .replace("user: s,", "user: src_login_7,")
    .replace("user: c,", "user: crm_login_7,")
    + """  local:
    warehouse: {type: duckdb, path: hidden_dir/local.duckdb}
    sources:
      shop: {type: postgres, host: src.local.example, port: 5440, database: shop_local,
             user: src_login_7, password_env: ADOPS_MCP_LOCAL_SHOP_PASSWORD}
"""
)

CONNECTION_DETAILS = (
    "localhost",
    "db.internal",
    "src.local.example",
    "w_dev",
    "w_stage",
    "w_prod",
    "crm_dev",
    "shop_local",
    "wh_login_7",
    "src_login_7",
    "crm_login_7",
    "5433",
    "5434",
    "5440",
    "hidden_dir",
    "local.duckdb",
)

FULL_PIPELINE = """
name: a_full
schedule: daily at 02:00
steps:
  - name: sync_shop
    source: shop
    tables:
      - name: customers
        mode: full_refresh
        primary_key: id
  - name: transform_shop
    type: transform
    project: dbt
  - type: reverse_sync
    name: push_stats
    model: customer_stats
    target: crm
    target_table: customer_stats
    key: customer_id
    mapping: {order_count: orders}
"""

DEV_REFERENCES = (
    "ADOPS_MCP_DEV_WAREHOUSE_PASSWORD",
    "ADOPS_MCP_DEV_SHOP_PASSWORD",
    "ADOPS_MCP_DEV_CRM_PASSWORD",
)


@pytest.fixture
def view_project(tmp_path, monkeypatch):
    secrets = write_project(tmp_path, VIEW_SETTINGS)
    (tmp_path / "pipelines" / "z_last.yaml").write_text(FULL_PIPELINE)
    for name in secrets:
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def project_tree(project: Path) -> dict[str, bytes]:
    return {
        path.relative_to(project).as_posix(): path.read_bytes()
        for path in sorted(project.rglob("*"))
        if path.is_file()
    }


async def project_view_tool(project: Path) -> CallToolResult:
    result = await call_tool(project, "project_view", {})
    assert_no_secret(result, secret_values(VIEW_SETTINGS))
    return result


def statuses(reply: dict) -> dict[str, str]:
    found = dict(reply["alert_webhook"])
    for environment in reply["environments"]:
        found.update(environment["secret_references"])
    return found


async def test_project_view_takes_no_arguments(tmp_path):
    schema = (await list_tools(tmp_path))["project_view"]

    assert schema.get("properties", {}) == {}


async def test_project_view_lists_pipelines_steps_schedules_and_environments(
    view_project, seams, locks
):
    before = project_tree(view_project)

    result = await project_view_tool(view_project)

    assert not result.isError
    reply = result.structuredContent
    assert reply["pipelines"] == [
        {
            "name": "a_full",
            "schedule": "daily at 02:00 (cron 0 2 * * *, UTC)",
            "steps": [
                {"name": "sync_shop", "kind": "sync"},
                {"name": "transform_shop", "kind": "transform"},
                {"name": "push_stats", "kind": "reverse_sync"},
            ],
        },
        {"name": "shop_sync", "schedule": None, "steps": [{"name": "sync_shop", "kind": "sync"}]},
    ]
    assert [environment["name"] for environment in reply["environments"]] == [
        "dev",
        "local",
        "prod",
        "stage",
    ]
    assert reply["environments"][1] == {
        "name": "local",
        "warehouse_type": "duckdb",
        "sources": ["shop"],
        "targets": [],
        "secret_references": {"ADOPS_MCP_LOCAL_SHOP_PASSWORD": "set"},
    }
    assert reply["environments"][2] == {
        "name": "prod",
        "warehouse_type": "postgres",
        "sources": ["shop"],
        "targets": ["crm"],
        "secret_references": {
            "ADOPS_MCP_PROD_WAREHOUSE_PASSWORD": "set",
            "ADOPS_MCP_PROD_SHOP_PASSWORD": "set",
            "ADOPS_MCP_PROD_CRM_PASSWORD": "set",
        },
    }
    assert reply["problems"] == []
    assert_nothing_touched(seams, locks)
    assert project_tree(view_project) == before


async def test_project_view_shows_every_secret_reference_set_and_no_connection_detail(
    view_project,
):
    result = await project_view_tool(view_project)

    found = statuses(result.structuredContent)
    assert set(found) == set(secret_values(VIEW_SETTINGS))
    assert set(found.values()) == {"set"}
    assert found["ADOPS_MCP_ALERT_WEBHOOK"] == "set"
    serialized = result.model_dump_json()
    assert [detail for detail in CONNECTION_DETAILS if detail in serialized] == []


def test_the_detail_scan_catches_an_environment_serialized_wholesale():
    settings = load_project_settings(VIEW_SETTINGS)
    serialized = json.dumps(
        {name: env.model_dump(mode="json") for name, env in settings.environments.items()}
    )

    assert [detail for detail in CONNECTION_DETAILS if detail not in serialized] == []


async def test_project_view_schedule_matches_what_validate_prints(view_project):
    (view_project / "adops.yaml").write_text(VIEW_SETTINGS + "timezone: Europe/Berlin\n")

    result = await project_view_tool(view_project)

    pipelines = result.structuredContent["pipelines"]
    lines = [f"{p['name']}: {p['schedule'] or 'no schedule'}" for p in pipelines]
    assert sorted(lines) == sorted(validate_project(view_project, None).schedules)
    assert pipelines[0]["schedule"] == "daily at 02:00 (cron 0 2 * * *, Europe/Berlin)"


async def test_project_view_shows_missing_for_exactly_the_unset_references(
    view_project, monkeypatch
):
    unset = {"ADOPS_MCP_DEV_SHOP_PASSWORD", "ADOPS_MCP_ALERT_WEBHOOK"}
    secrets = secret_values(VIEW_SETTINGS)
    kept = {name: value for name, value in secrets.items() if name not in unset}
    (view_project / ".env").write_text("".join(f"{n}={v}\n" for n, v in kept.items()))
    monkeypatch.setenv("ADOPS_MCP_DEV_CRM_PASSWORD", "")

    result = await project_view_tool(view_project)

    found = statuses(result.structuredContent)
    missing = {name for name, status in found.items() if status == "missing"}
    assert missing == unset | {"ADOPS_MCP_DEV_CRM_PASSWORD"}
    assert found["ADOPS_MCP_DEV_WAREHOUSE_PASSWORD"] == "set"


async def test_project_view_without_an_alert_webhook_shows_none(project):
    (project / "adops.yaml").write_text(
        SETTINGS.replace("alert_webhook_env: ADOPS_MCP_ALERT_WEBHOOK\n", "")
    )

    result = await project_view_tool(project)

    assert result.structuredContent["alert_webhook"] == {}
    dev = result.structuredContent["environments"][0]
    assert list(dev["secret_references"]) == list(DEV_REFERENCES)


PII_SALT_SETTINGS = "pii_salt_env: ADOPS_MCP_PII_SALT\n" + SETTINGS
PII_SALT = "s3cr3t-pii-salt-value"


@pytest.mark.parametrize(
    ("env", "shown"),
    [
        ({"ADOPS_MCP_PII_SALT": PII_SALT}, "set"),
        ({"ADOPS_MCP_PII_SALT": ""}, "missing"),
        ({}, "missing"),
    ],
)
def test_project_view_shows_only_whether_the_pii_salt_is_set(env, shown):
    settings = load_project_settings(PII_SALT_SETTINGS)

    reply = mcp_server.project_view_reply(settings, [], [], env)

    assert reply["pii_salt"] == {"ADOPS_MCP_PII_SALT": shown}
    assert PII_SALT not in json.dumps(reply)


def test_project_view_without_a_pii_salt_shows_none():
    reply = mcp_server.project_view_reply(load_project_settings(SETTINGS), [], [], {})

    assert reply["pii_salt"] == {}


async def test_project_view_tool_never_shows_the_pii_salt(project, monkeypatch):
    (project / "adops.yaml").write_text(PII_SALT_SETTINGS)
    monkeypatch.delenv("ADOPS_MCP_PII_SALT", raising=False)
    with (project / ".env").open("a") as env:
        env.write(f"ADOPS_MCP_PII_SALT={PII_SALT}\n")

    result = await project_view_tool(project)

    assert result.structuredContent["pii_salt"] == {"ADOPS_MCP_PII_SALT": "set"}
    assert PII_SALT not in json.dumps(result.structuredContent)


async def test_project_view_without_a_pipelines_folder_lists_only_environments(
    view_project, seams, locks
):
    for path in (view_project / "pipelines").iterdir():
        path.unlink()
    (view_project / "pipelines").rmdir()

    result = await project_view_tool(view_project)

    assert not result.isError
    assert result.structuredContent["pipelines"] == []
    assert result.structuredContent["problems"] == []
    assert len(result.structuredContent["environments"]) == 4
    assert_nothing_touched(seams, locks)


async def test_project_view_lists_a_failing_pipelines_problems_and_still_shows_the_rest(
    view_project, seams, locks
):
    (view_project / "pipelines" / "broken.yaml").write_text("name: [broken\n")
    (view_project / "pipelines" / "binary.yaml").write_bytes(b"\xff\xfe\x00")
    before = project_tree(view_project)

    result = await project_view_tool(view_project)

    reply = result.structuredContent
    assert reply["problems"] == [
        "pipelines/binary.yaml: not UTF-8 text",
        "pipelines/broken.yaml: (root): not valid YAML (line 2, column 1)",
    ]
    assert [pipeline["name"] for pipeline in reply["pipelines"]] == ["a_full", "shop_sync"]
    assert_nothing_touched(seams, locks)
    assert project_tree(view_project) == before


async def test_project_view_maps_invalid_adops_yaml_to_its_problem_lines(
    view_project, seams, locks
):
    (view_project / "adops.yaml").write_text("environments: [dev\n")
    before = project_tree(view_project)

    result = await project_view_tool(view_project)

    assert error_text(result) == (
        "Error executing tool project_view: (root): not valid YAML (line 2, column 1)"
    )
    assert_nothing_touched(seams, locks)
    assert project_tree(view_project) == before


async def test_project_view_without_adops_yaml_names_the_file(tmp_path, seams, locks):
    result = await project_view_tool(tmp_path)

    assert error_text(result) == "Error executing tool project_view: adops.yaml: file not found"
    assert_nothing_touched(seams, locks)
    assert project_tree(tmp_path) == {}


async def test_project_view_reduces_an_unexpected_error_to_its_type(view_project, monkeypatch):
    secret = secret_values(VIEW_SETTINGS)["ADOPS_MCP_PROD_WAREHOUSE_PASSWORD"]

    def explode(_):
        raise RuntimeError(f"password {secret} at db.internal")

    monkeypatch.setattr(mcp_server, "load_pipelines", explode)

    result = await project_view_tool(view_project)

    assert error_text(result) == "Error executing tool project_view: unexpected RuntimeError"


def test_project_view_reply_builds_from_explicit_fields_only():
    settings = load_project_settings(VIEW_SETTINGS)

    reply = mcp_server.project_view_reply(settings, [], ["p: problem"], {})

    assert set(reply) == {"pipelines", "environments", "alert_webhook", "pii_salt", "problems"}
    assert set(reply["environments"][0]) == {
        "name",
        "warehouse_type",
        "sources",
        "targets",
        "secret_references",
    }
    assert set(statuses(reply).values()) == {"missing"}
    assert reply["problems"] == ["p: problem"]


async def file_tool(project: Path, tool: str, secrets: dict[str, str], **arguments: object):
    result = await call_tool(project, tool, arguments)
    assert_no_secret(result, secrets)
    return result


async def test_the_file_tools_take_a_path_or_an_optional_directory(tmp_path):
    tools = await list_tools(tmp_path)

    assert set(tools["list_files"]["properties"]) == {"directory"}
    assert tools["list_files"].get("required", []) == []
    assert set(tools["read_file"]["properties"]) == {"path"}
    assert tools["read_file"]["required"] == ["path"]


@pytest.mark.parametrize("relative", ["pipelines/x.yaml", "dbt/models/m.sql", "adops.yaml"])
async def test_read_file_shows_a_secret_value_typed_into_the_file_as_stars(
    project, seams, locks, relative
):
    secret = secret_values()["ADOPS_MCP_PROD_WAREHOUSE_PASSWORD"]
    path = project / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    original = path.read_text() if path.exists() else ""
    path.write_text(f"{original}# pasted by mistake: {secret}\n")
    before = project_tree(project)

    result = await file_tool(project, "read_file", secret_values(), path=relative)

    assert not result.isError
    assert result.structuredContent["path"] == relative
    assert result.structuredContent["text"].endswith("# pasted by mistake: ***\n")
    assert_nothing_touched(seams, locks)
    assert project_tree(project) == before


async def test_read_file_redacts_the_process_environment_value_that_wins(
    project, seams, locks, monkeypatch
):
    monkeypatch.setenv("ADOPS_MCP_DEV_SHOP_PASSWORD", "from-the-process-env")
    (project / "pipelines" / "x.yaml").write_text("from-the-process-env\n")
    secrets = {**secret_values(), "process": "from-the-process-env"}

    result = await file_tool(project, "read_file", secrets, path="pipelines/x.yaml")

    assert result.structuredContent["text"] == "***\n"


@pytest.mark.parametrize("relative", [".env", ".ENV", "pipelines/.env", "../.env"])
async def test_read_file_refuses_dotenv_without_its_text(project, seams, locks, relative):
    (project / "pipelines" / ".env").write_text((project / ".env").read_text())
    before = project_tree(project)

    result = await file_tool(project, "read_file", secret_values(), path=relative)

    assert error_text(result) == f"Error executing tool read_file: {OUTSIDE_PROJECT_FILES}"
    assert_nothing_touched(seams, locks)
    assert project_tree(project) == before


async def test_read_file_refuses_a_symlink_to_dotenv(project, seams, locks):
    (project / "pipelines" / "env.yaml").symlink_to(project / ".env")

    result = await file_tool(project, "read_file", secret_values(), path="pipelines/env.yaml")

    assert error_text(result) == f"Error executing tool read_file: {OUTSIDE_PROJECT_FILES}"


async def test_read_file_names_a_missing_file(project, seams, locks):
    result = await file_tool(project, "read_file", secret_values(), path="pipelines/nope.yaml")

    assert error_text(result) == (
        "Error executing tool read_file: pipelines/nope.yaml: file not found"
    )
    assert_nothing_touched(seams, locks)


async def test_read_file_with_broken_adops_yaml_returns_its_problem_lines(project, seams, locks):
    (project / "adops.yaml").write_text("environments: [dev\n")

    result = await file_tool(project, "read_file", secret_values(), path="pipelines/shop_sync.yaml")

    assert error_text(result) == (
        "Error executing tool read_file: (root): not valid YAML (line 2, column 1)"
    )


async def test_read_file_reduces_an_unexpected_error_to_its_type(project, monkeypatch):
    secret = secret_values()["ADOPS_MCP_PROD_WAREHOUSE_PASSWORD"]

    def explode(*_):
        raise RuntimeError(f"password {secret}")

    monkeypatch.setattr(mcp_server, "read_project_file", explode)

    result = await file_tool(project, "read_file", secret_values(), path="adops.yaml")

    assert error_text(result) == "Error executing tool read_file: unexpected RuntimeError"


async def test_list_files_lists_only_allowed_paths(project, seams, locks):
    (project / "pipelines" / ".env").write_text("X=1")
    (project / ".adops").mkdir()
    (project / ".adops" / "state.json").write_text("{}")
    (project / "dbt" / "models").mkdir(parents=True)
    (project / "dbt" / "models" / "m.sql").write_text("select 1")
    before = project_tree(project)

    result = await file_tool(project, "list_files", secret_values())

    assert result.structuredContent == {
        "files": ["adops.yaml", "dbt/models/m.sql", "pipelines/shop_sync.yaml"]
    }
    assert_nothing_touched(seams, locks)
    assert project_tree(project) == before


async def test_list_files_in_one_directory(project, seams, locks):
    result = await file_tool(project, "list_files", secret_values(), directory="pipelines")

    assert result.structuredContent == {"files": ["pipelines/shop_sync.yaml"]}


async def test_list_files_refuses_a_directory_outside_the_project_files(project, seams, locks):
    result = await file_tool(project, "list_files", secret_values(), directory=".github")

    assert error_text(result) == f"Error executing tool list_files: {OUTSIDE_PROJECT_FILES}"


async def edit_tool(project: Path, path: str, content: str) -> CallToolResult:
    return await file_tool(project, "edit_file", secret_values(), path=path, content=content)


SECOND_PIPELINE = """
name: second
steps:
  - name: sync_shop
    source: shop
    tables:
      - name: orders
        mode: full_refresh
        primary_key: id
"""


async def test_edit_file_takes_a_path_and_the_whole_content(tmp_path):
    schema = (await list_tools(tmp_path))["edit_file"]

    assert set(schema["properties"]) == {"path", "content"}
    assert sorted(schema["required"]) == ["content", "path"]


async def test_edit_file_creates_a_pipeline_that_validate_then_accepts(project, seams, locks):
    result = await edit_tool(project, "pipelines/second.yaml", SECOND_PIPELINE)

    assert not result.isError
    assert result.structuredContent == {
        "path": "pipelines/second.yaml",
        "bytes_written": len(SECOND_PIPELINE.encode()),
        "created": True,
    }
    assert (project / "pipelines" / "second.yaml").read_text() == SECOND_PIPELINE
    validated = await file_tool(project, "validate", secret_values(), pipeline="second")
    assert validated.structuredContent["valid"] is True
    assert_nothing_touched(seams, locks)


async def test_edit_file_overwrites_and_validate_reports_the_new_problem(project, seams, locks):
    result = await edit_tool(project, "pipelines/shop_sync.yaml", "name: shop_sync\nsteps: []\n")

    assert result.structuredContent["created"] is False
    validated = await file_tool(project, "validate", secret_values(), pipeline="shop_sync")
    assert validated.structuredContent["valid"] is False
    assert validated.structuredContent["problems"] != []
    assert_nothing_touched(seams, locks)


async def test_edit_file_never_echoes_the_content(project):
    secret = secret_values()["ADOPS_MCP_PROD_WAREHOUSE_PASSWORD"]
    content = f"# token: {secret}\n{SECOND_PIPELINE}"

    result = await edit_tool(project, "pipelines/second.yaml", content)

    assert not result.isError
    assert set(result.structuredContent) == {"path", "bytes_written", "created"}
    assert "token" not in result.model_dump_json()
    assert (project / "pipelines" / "second.yaml").read_text() == content


@pytest.mark.parametrize(
    ("relative", "message"),
    [
        ("adops.yaml", WRITES_ONLY_UNDER_ROOTS),
        (".env", OUTSIDE_PROJECT_FILES),
        (".ENV", OUTSIDE_PROJECT_FILES),
        ("pipelines/.env", OUTSIDE_PROJECT_FILES),
        ("../adops.yaml", OUTSIDE_PROJECT_FILES),
        (".github/workflows/ci.yml", OUTSIDE_PROJECT_FILES),
    ],
)
async def test_edit_file_refuses_settings_and_dotenv_leaving_every_file_unchanged(
    project, seams, locks, relative, message
):
    before = project_tree(project)

    result = await edit_tool(project, relative, "environments: {}\n")

    assert error_text(result) == f"Error executing tool edit_file: {message}"
    assert project_tree(project) == before
    assert_nothing_touched(seams, locks)


async def test_edit_file_refuses_a_symlink_to_adops_yaml(project):
    (project / "pipelines" / "settings.yaml").symlink_to(project / "adops.yaml")
    before = (project / "adops.yaml").read_bytes()

    result = await edit_tool(project, "pipelines/settings.yaml", "environments: {}\n")

    assert error_text(result) == f"Error executing tool edit_file: {WRITES_ONLY_UNDER_ROOTS}"
    assert (project / "adops.yaml").read_bytes() == before


async def test_edit_file_refuses_oversized_content_before_writing(project):
    before = project_tree(project)

    result = await edit_tool(project, "pipelines/big.yaml", "x" * (MAX_WRITE_BYTES + 1))

    assert error_text(result) == f"Error executing tool edit_file: {NOT_WRITABLE_TEXT}"
    assert project_tree(project) == before


async def test_edit_file_refuses_a_directory(project):
    before = project_tree(project)

    result = await edit_tool(project, "pipelines", "x")

    assert error_text(result) == f"Error executing tool edit_file: {WRITES_ONLY_UNDER_ROOTS}"
    (project / "pipelines" / "folder").mkdir()
    result = await edit_tool(project, "pipelines/folder", "x")
    assert error_text(result) == f"Error executing tool edit_file: {NOT_A_FILE_TARGET}"
    assert project_tree(project) == before


async def test_edit_file_names_only_the_path_when_the_write_fails(project, monkeypatch):
    secret = secret_values()["ADOPS_MCP_PROD_WAREHOUSE_PASSWORD"]

    def deny(*_):
        raise PermissionError(f"denied {secret}")

    monkeypatch.setattr(Path, "write_bytes", deny)

    result = await edit_tool(project, "pipelines/shop_sync.yaml", "x")

    assert error_text(result) == (
        "Error executing tool edit_file: pipelines/shop_sync.yaml: could not be written"
    )


async def test_edit_file_reduces_an_unexpected_error_to_its_type(project, monkeypatch):
    secret = secret_values()["ADOPS_MCP_PROD_WAREHOUSE_PASSWORD"]

    def explode(*_):
        raise RuntimeError(f"password {secret}")

    monkeypatch.setattr(mcp_server, "write_project_file", explode)

    result = await edit_tool(project, "pipelines/a.yaml", "x")

    assert error_text(result) == "Error executing tool edit_file: unexpected RuntimeError"


def test_project_secret_values_are_the_set_secret_references(view_project, monkeypatch):
    secrets = secret_values(VIEW_SETTINGS)
    monkeypatch.setenv("ADOPS_MCP_LOCAL_SHOP_PASSWORD", "")
    (view_project / ".env").write_text(
        "".join(
            f"{name}={value}\n"
            for name, value in secrets.items()
            if name != "ADOPS_MCP_LOCAL_SHOP_PASSWORD"
        )
    )
    expected = {v for n, v in secrets.items() if n != "ADOPS_MCP_LOCAL_SHOP_PASSWORD"}

    assert set(mcp_server.project_secret_values(view_project)) == expected


def test_project_secret_values_without_an_alert_webhook(tmp_path, monkeypatch):
    settings = SETTINGS.replace("alert_webhook_env: ADOPS_MCP_ALERT_WEBHOOK\n", "")
    secrets = write_project(tmp_path, settings)
    for name in secrets:
        monkeypatch.delenv(name, raising=False)

    assert set(mcp_server.project_secret_values(tmp_path)) == set(secrets.values())
    assert "ADOPS_MCP_ALERT_WEBHOOK" not in secrets


def test_project_secret_values_include_the_pii_salt(tmp_path, monkeypatch):
    secrets = write_project(tmp_path, PII_SALT_SETTINGS)
    for name in [*secrets, "ADOPS_MCP_PII_SALT"]:
        monkeypatch.delenv(name, raising=False)
    with (tmp_path / ".env").open("a") as env:
        env.write(f"ADOPS_MCP_PII_SALT={PII_SALT}\n")

    assert set(mcp_server.project_secret_values(tmp_path)) == {*secrets.values(), PII_SALT}


def test_project_secret_values_skip_an_unset_pii_salt(tmp_path, monkeypatch):
    secrets = write_project(tmp_path, PII_SALT_SETTINGS)
    for name in [*secrets, "ADOPS_MCP_PII_SALT"]:
        monkeypatch.delenv(name, raising=False)

    assert set(mcp_server.project_secret_values(tmp_path)) == set(secrets.values())


HEARTBEAT_URL = "https://hooks.example/ping/SENTINEL_HEARTBEAT_TOKEN"


def test_project_secret_values_include_the_heartbeat_url(tmp_path, monkeypatch):
    secrets = write_project(tmp_path)
    for name in [*secrets, "ADOPS_HEARTBEAT_URL"]:
        monkeypatch.delenv(name, raising=False)
    with (tmp_path / ".env").open("a") as env:
        env.write(f"ADOPS_HEARTBEAT_URL={HEARTBEAT_URL}\n")

    values = mcp_server.project_secret_values(tmp_path)

    assert set(values) == {*secrets.values(), HEARTBEAT_URL}
    line = f"GET {HEARTBEAT_URL} failed"
    assert redact_secret_values(line, values) == "GET *** failed"


@pytest.mark.parametrize("line", ["", "ADOPS_HEARTBEAT_URL=\n"])
def test_an_unset_heartbeat_url_adds_no_empty_secret(tmp_path, monkeypatch, line):
    secrets = write_project(tmp_path)
    for name in [*secrets, "ADOPS_HEARTBEAT_URL"]:
        monkeypatch.delenv(name, raising=False)
    with (tmp_path / ".env").open("a") as env:
        env.write(line)

    values = mcp_server.project_secret_values(tmp_path)

    assert set(values) == set(secrets.values())
    assert "" not in values
    assert redact_secret_values("a plain log line", values) == "a plain log line"


OLDEST_LOG = "20261120T080000Z-shop_sync.log"
MIDDLE_LOG = "20261121T080000Z-a_sync.log"
NEWEST_LOG = "20261122T080000Z-shop_sync.log"


async def logs_tool(project: Path, secrets: dict[str, str] | None = None, **arguments: object):
    result = await call_tool(project, "read_logs", arguments)
    assert_no_secret(result, secrets)
    return result


def plant_run_log(project: Path, environment: str, name: str, text: str = "ok\n") -> Path:
    path = project / ".adops" / "logs" / environment / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def read_logs_refusal(result: CallToolResult, message: str = ONLY_RUN_LOGS) -> None:
    assert error_text(result) == f"Error executing tool read_logs: {message}"


async def test_read_logs_takes_an_environment_or_a_branch_and_an_optional_name(tmp_path):
    tools = await list_tools(tmp_path)

    assert set(tools["read_logs"]["properties"]) == {"environment", "branch", "name"}
    assert tools["read_logs"].get("required", []) == []


async def test_read_logs_lists_only_dev_run_logs_newest_first(project, seams, locks):
    for name in (MIDDLE_LOG, OLDEST_LOG, NEWEST_LOG, "notes.txt", "20261122T080000Z-x.txt"):
        plant_run_log(project, "dev", name)
    (project / ".adops" / "logs" / "dev" / "20261123T080000Z-folder.log").mkdir()
    plant_run_log(project, "stage", "20261124T080000Z-shop_sync.log")
    before = project_tree(project)

    result = await logs_tool(project, environment="dev")

    assert result.structuredContent == {
        "environment": "dev",
        "logs": [NEWEST_LOG, MIDDLE_LOG, OLDEST_LOG],
        "name": None,
        "text": None,
    }
    assert_nothing_touched(seams, locks)
    assert project_tree(project) == before


async def test_read_logs_without_a_log_folder_lists_nothing_and_creates_nothing(
    project, seams, locks
):
    before = project_tree(project)

    result = await logs_tool(project, environment="dev")

    assert not result.isError
    assert result.structuredContent["logs"] == []
    assert not (project / ".adops").exists()
    assert project_tree(project) == before


async def test_read_logs_reads_one_run_log_with_secret_values_masked(project, seams, locks):
    secret = secret_values()["ADOPS_MCP_PROD_WAREHOUSE_PASSWORD"]
    plant_run_log(project, "dev", NEWEST_LOG, f"Pipeline shop_sync failed: {secret}\n")
    before = project_tree(project)

    result = await logs_tool(project, environment="dev", name=NEWEST_LOG)

    assert result.structuredContent == {
        "environment": "dev",
        "logs": [],
        "name": NEWEST_LOG,
        "text": "Pipeline shop_sync failed: ***\n",
    }
    assert_nothing_touched(seams, locks)
    assert project_tree(project) == before


async def test_read_logs_works_when_dev_shares_stages_database(tmp_path, seams, locks, monkeypatch):
    secrets = write_project(tmp_path, DEV_SHARES_STAGE_WAREHOUSE)
    for name in secrets:
        monkeypatch.delenv(name, raising=False)
    plant_run_log(tmp_path, "dev", NEWEST_LOG, "dev log\n")

    listed = await logs_tool(tmp_path, secrets, environment="dev")
    read = await logs_tool(tmp_path, secrets, environment="dev", name=NEWEST_LOG)

    assert listed.structuredContent["logs"] == [NEWEST_LOG]
    assert read.structuredContent["text"] == "dev log\n"
    assert_nothing_touched(seams, locks)


@pytest.mark.parametrize("environment", ["stage", "prod", "qa"])
async def test_read_logs_refuses_every_environment_but_dev(project, seams, locks, environment):
    plant_run_log(project, environment, NEWEST_LOG, "not for the Assistant\n")
    before = project_tree(project)

    listed = await logs_tool(project, environment=environment)
    read = await logs_tool(project, environment=environment, name=NEWEST_LOG)

    for result in (listed, read):
        read_logs_refusal(result, f"{ONLY_DEV_OR_BRANCH}; {environment!r} is refused")
    assert project_tree(project) == before


@pytest.mark.parametrize(
    "name",
    [
        "../x.log",
        f"../stage/{NEWEST_LOG}",
        "/etc/passwd",
        "notes.txt",
        f"{NEWEST_LOG}/../x.log",
        "20261122T080000Z-Shop.log",
    ],
)
async def test_read_logs_refuses_any_name_that_is_not_a_run_log(project, seams, locks, name):
    plant_run_log(project, "dev", "notes.txt", "notes\n")
    plant_run_log(project, "stage", NEWEST_LOG, "stage log\n")
    before = project_tree(project)

    result = await logs_tool(project, environment="dev", name=name)

    read_logs_refusal(result)
    assert project_tree(project) == before


async def test_read_logs_refuses_an_absolute_path_to_a_run_log(project, seams, locks):
    path = plant_run_log(project, "dev", NEWEST_LOG, "dev log\n")

    result = await logs_tool(project, environment="dev", name=str(path))

    read_logs_refusal(result)


async def test_read_logs_refuses_a_symlinked_run_log_and_does_not_list_it(project, seams, locks):
    secret = secret_values()["ADOPS_MCP_STAGE_WAREHOUSE_PASSWORD"]
    stage_log = plant_run_log(project, "stage", OLDEST_LOG, f"stage {secret}\n")
    plant_run_log(project, "dev", OLDEST_LOG).unlink()
    (project / ".adops" / "logs" / "dev" / OLDEST_LOG).symlink_to(stage_log)
    plant_run_log(project, "dev", NEWEST_LOG)

    read = await logs_tool(project, environment="dev", name=OLDEST_LOG)
    listed = await logs_tool(project, environment="dev")

    read_logs_refusal(read)
    assert listed.structuredContent["logs"] == [NEWEST_LOG]


def link_dev_logs_to_stage(project: Path) -> None:
    plant_run_log(project, "stage", NEWEST_LOG, "stage log\n")
    (project / ".adops" / "logs" / "dev").symlink_to(project / ".adops" / "logs" / "stage")


def link_logs_folder_to_stage(project: Path) -> None:
    plant_run_log(project, "stage", NEWEST_LOG, "stage log\n")
    logs = project / ".adops" / "logs"
    logs.rename(project / "real_logs")
    elsewhere = project / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "dev").symlink_to(project / "real_logs" / "stage")
    logs.symlink_to(elsewhere)
    assert (logs / "dev" / NEWEST_LOG).read_text() == "stage log\n"


def link_adops_folder_elsewhere(project: Path) -> None:
    other = project / "other_project"
    plant_run_log(other, "dev", NEWEST_LOG, "another Project's log\n")
    (project / ".adops").symlink_to(other / ".adops")


@pytest.mark.parametrize(
    "link", [link_dev_logs_to_stage, link_logs_folder_to_stage, link_adops_folder_elsewhere]
)
async def test_read_logs_refuses_a_symlinked_folder_on_the_way(project, seams, locks, link):
    link(project)
    before = project_tree(project)

    listed = await logs_tool(project, environment="dev")
    read = await logs_tool(project, environment="dev", name=NEWEST_LOG)

    read_logs_refusal(listed)
    read_logs_refusal(read)
    assert project_tree(project) == before


async def test_read_logs_names_a_run_log_that_does_not_exist(project, seams, locks):
    result = await logs_tool(project, environment="dev", name=NEWEST_LOG)

    assert error_text(result) == (
        f"Error executing tool read_logs: {NEWEST_LOG}: no such Run Log in dev"
    )
    assert not (project / ".adops").exists()


@pytest.mark.parametrize(
    "content", [b"x" * (MAX_READ_BYTES + 1), b"\xff\xfe not utf-8\n"], ids=["large", "binary"]
)
async def test_read_logs_refuses_a_run_log_it_cannot_read_as_text(project, seams, locks, content):
    plant_run_log(project, "dev", NEWEST_LOG).write_bytes(content)

    result = await logs_tool(project, environment="dev", name=NEWEST_LOG)

    read_logs_refusal(result, NOT_READABLE_TEXT)


async def test_read_logs_reads_back_the_run_log_a_branch_run_wrote(project, seams, locks):
    branch = "feature/" + "very-long-branch-name-" * 3
    environments = load_project_settings(SETTINGS).environments
    expected = stage_branch_name(stage_environment(environments), branch)
    assert expected != "br_" + branch.replace("/", "_").replace("-", "_")
    seams.write_run_log = write_run_log
    ran = await run_tool(project, pipeline="shop_sync", branch=branch)
    seams.calls.clear()
    seams.launched.clear()
    locks.events.clear()
    locks.timeouts.clear()
    before = project_tree(project)

    listed = await logs_tool(project, branch=branch)
    [name] = listed.structuredContent["logs"]
    read = await logs_tool(project, branch=branch, name=name)

    assert listed.structuredContent["environment"] == expected
    assert (project / ".adops" / "logs" / expected / name).is_file()
    assert name == f"{NOW.strftime('%Y%m%dT%H%M%SZ')}-shop_sync.log"
    assert ran.structuredContent["run_log"] == name
    summary = f"Pipeline shop_sync passed in Environment {expected}.\n"
    assert summary in read.structuredContent["text"]
    assert_nothing_touched(seams, locks)
    assert project_tree(project) == before


async def test_read_logs_for_a_branch_lists_its_branch_environment_folder(project, seams, locks):
    plant_run_log(project, "br_feature_x", NEWEST_LOG)
    plant_run_log(project, "dev", OLDEST_LOG)

    result = await logs_tool(project, branch="feature/x")

    assert result.structuredContent["environment"] == "br_feature_x"
    assert result.structuredContent["logs"] == [NEWEST_LOG]


async def test_read_logs_for_a_branch_needs_a_stage_environment(tmp_path, seams, locks):
    settings = SETTINGS.split("  stage:")[0]
    secrets = write_project(tmp_path, settings)

    result = await logs_tool(tmp_path, secrets, branch="feat")

    assert "a Branch run needs a stage Environment" in error_text(result)


async def test_read_logs_reduces_an_unexpected_error_to_its_type(project, monkeypatch):
    secret = secret_values()["ADOPS_MCP_PROD_WAREHOUSE_PASSWORD"]
    plant_run_log(project, "dev", NEWEST_LOG)

    def explode(*_):
        raise RuntimeError(f"password {secret}")

    monkeypatch.setattr(mcp_server, "read_capped_text", explode)

    result = await logs_tool(project, environment="dev", name=NEWEST_LOG)

    assert error_text(result) == "Error executing tool read_logs: unexpected RuntimeError"


async def connection_tool(
    project: Path, secrets: dict[str, str] | None = None, **arguments: object
) -> CallToolResult:
    result = await call_tool(project, "test_connection", arguments)
    assert_no_secret(result, secrets)
    return result


def reachable(kind: str, name: str) -> dict[str, object]:
    return {"kind": kind, "name": name, "ok": True, "message": None}


def unreachable(kind: str, name: str, message: str) -> dict[str, object]:
    return {"kind": kind, "name": name, "ok": False, "message": message}


def add_pipeline(project: Path, file: str, source: str) -> None:
    text = PIPELINE.replace("shop_sync", file).replace("source: shop", f"source: {source}")
    (project / "pipelines" / f"{file}.yaml").write_text(text)


async def test_test_connection_takes_an_environment_or_a_branch(tmp_path):
    tools = await list_tools(tmp_path)

    assert set(tools["test_connection"]["properties"]) == {"environment", "branch"}
    assert tools["test_connection"].get("required", []) == []


async def test_test_connection_reports_every_dev_connection_reachable(project, seams, locks):
    before = project_tree(project)

    result = await connection_tool(project, environment="dev")

    assert result.structuredContent == {
        "environment": "dev",
        "results": [
            reachable("warehouse", "warehouse"),
            reachable("source", "shop"),
            reachable("target", "crm"),
        ],
        "problems": [],
    }
    assert seams.probe.databases == ["w_dev", "shop", "crm_dev"]
    assert [connection.database for connection in seams.probe.source_calls] == ["shop"]
    passwords = [connection.password for connection in seams.probe.dialed]
    expected = ["DEV_WAREHOUSE", "DEV_SHOP", "DEV_CRM"]
    assert passwords == [secret_values()[f"ADOPS_MCP_{name}_PASSWORD"] for name in expected]
    assert seams.calls == ["build_connection_probe"]
    assert locks.events == [] and locks.timeouts == []
    assert project_tree(project) == before


async def test_test_connection_for_a_branch_checks_stages_warehouse_and_targets(
    project, seams, locks
):
    result = await connection_tool(project, branch="feature/x")

    assert result.structuredContent["environment"] == "br_feature_x"
    assert [r["ok"] for r in result.structuredContent["results"]] == [True, True, True]
    assert seams.probe.databases == ["w_stage", "shop", "crm"]
    assert seams.probe.dialed[0].password == secret_values()["ADOPS_MCP_STAGE_WAREHOUSE_PASSWORD"]
    assert locks.events == []


@pytest.mark.parametrize(
    ("database", "expected"),
    [
        ("w_dev", unreachable("warehouse", "warehouse", "Warehouse is unreachable")),
        ("shop", unreachable("source", "shop", "Source shop is unreachable")),
        ("crm_dev", unreachable("target", "crm", "Target crm is unreachable")),
    ],
)
async def test_test_connection_reports_an_unreachable_connection_and_checks_the_rest(
    project, seams, locks, database, expected
):
    seams.probe.unreachable = {database}
    before = project_tree(project)

    result = await connection_tool(project, environment="dev")

    assert not result.isError
    results = result.structuredContent["results"]
    assert expected in results
    assert [r["ok"] for r in results].count(False) == 1
    assert seams.probe.databases == ["w_dev", "shop", "crm_dev"]
    assert locks.events == []
    assert project_tree(project) == before


async def test_test_connection_checks_a_duckdb_warehouse_by_its_path(
    tmp_path, seams, locks, monkeypatch
):
    settings = SETTINGS.replace(
        """warehouse: {type: postgres, host: localhost, port: 5433, database: w_dev, user: w,
                password_env: ADOPS_MCP_DEV_WAREHOUSE_PASSWORD}""",
        "warehouse: {type: duckdb, path: dev.duckdb}",
    )
    secrets = write_project(tmp_path, settings)
    for name in secrets:
        monkeypatch.delenv(name, raising=False)
    seams.probe.unreachable = {"dev.duckdb"}

    result = await connection_tool(tmp_path, secrets, environment="dev")

    results = result.structuredContent["results"]
    assert results[0] == unreachable("warehouse", "warehouse", "Warehouse is unreachable")
    assert seams.probe.duckdb_calls == ["dev.duckdb"]
    assert seams.probe.databases == ["shop", "crm_dev"]


BUSY = "warehouse busy, try again later"
NOT_BUSY_TEXTS = ("Could not set lock on file", "unreachable", "gave up after 0 minutes")


@dataclass
class RealDuckDbProbe(FakeConnectionProbe):
    project: Path = Path()

    def duckdb(self, path: str) -> bool:
        self.duckdb_calls.append(path)
        return DriverConnectionProbe(self.project, self.hold).duckdb(path)


@pytest.fixture
def duckdb_dev(tmp_path, seams, monkeypatch):
    settings = SETTINGS.replace(
        """warehouse: {type: postgres, host: localhost, port: 5433, database: w_dev, user: w,
                password_env: ADOPS_MCP_DEV_WAREHOUSE_PASSWORD}""",
        "warehouse: {type: duckdb, path: dev.duckdb}",
    )
    secrets = write_project(tmp_path, settings)
    for name in secrets:
        monkeypatch.delenv(name, raising=False)
    duckdb.connect(str(tmp_path / "dev.duckdb")).close()
    seams.probe = RealDuckDbProbe(project=tmp_path)
    monkeypatch.setattr(environment_warehouse, "warehouse_lock", REAL_WAREHOUSE_LOCK)
    opened: list[tuple[str, str | None, Opener]] = []

    def opening(project, settings, environment, branch, opener, *, env):
        opened.append((environment, branch, opener))
        return REAL_BUILD_ENVIRONMENT_WAREHOUSE(
            project, settings, environment, branch, opener, env=env
        )

    monkeypatch.setattr(run_command, "build_environment_warehouse", opening)
    seams.opened = opened
    return tmp_path


def hold_dev_lock(project: Path):
    return REAL_WAREHOUSE_LOCK(ResolvedDuckDb("dev.duckdb"), project, "dev", 0)


async def warehouse_result(project: Path) -> dict[str, object]:
    result = await connection_tool(project, write_project_secrets(project), environment="dev")
    assert not result.isError
    return result.structuredContent["results"][0]


def write_project_secrets(project: Path) -> dict[str, str]:
    return secret_values((project / "adops.yaml").read_text())


def assert_busy(warehouse: dict[str, object]) -> None:
    assert warehouse == unreachable("warehouse", "warehouse", BUSY)
    for text in NOT_BUSY_TEXTS:
        assert text not in json.dumps(warehouse)


async def test_test_connection_on_a_duckdb_file_a_run_holds_is_busy(duckdb_dev, seams):
    with hold_dev_lock(duckdb_dev):
        assert_busy(await warehouse_result(duckdb_dev))
    assert seams.opened == [("dev", None, Opener.ASSISTANT)]


async def test_a_branch_test_connection_reads_stages_warehouse_as_the_branch(duckdb_dev, seams):
    settings = (duckdb_dev / "adops.yaml").read_text()
    (duckdb_dev / "adops.yaml").write_text(
        settings.replace(
            """warehouse: {type: postgres, host: localhost, port: 5433, database: w_stage, user: w,
                password_env: ADOPS_MCP_STAGE_WAREHOUSE_PASSWORD}""",
            "warehouse: {type: duckdb, path: dev.duckdb}",
        )
    )
    held = []
    real_try_lock = ProjectEnvironmentWarehouse._try_lock

    def try_lock(self):
        held.append(self._name)
        return real_try_lock(self)

    secrets = write_project_secrets(duckdb_dev)
    with (
        pytest.MonkeyPatch.context() as patch,
        hold_dev_lock(duckdb_dev),
    ):
        patch.setattr(ProjectEnvironmentWarehouse, "_try_lock", try_lock)
        result = await connection_tool(duckdb_dev, secrets, branch="feature/x")

    assert result.structuredContent["environment"] == "br_feature_x"
    assert_busy(result.structuredContent["results"][0])
    assert seams.opened == [("stage", "feature/x", Opener.ASSISTANT)]
    assert held == ["br_feature_x"]


async def test_a_busy_read_opening_makes_the_warehouse_busy(project, seams, warehouses):
    settings = (project / "adops.yaml").read_text()
    (project / "adops.yaml").write_text(
        settings.replace(
            """warehouse: {type: postgres, host: localhost, port: 5433, database: w_dev, user: w,
                password_env: ADOPS_MCP_DEV_WAREHOUSE_PASSWORD}""",
            "warehouse: {type: duckdb, path: dev.duckdb}",
        )
    )
    warehouses.pieces.busy = True

    result = await connection_tool(project, environment="dev")

    assert_busy(result.structuredContent["results"][0])
    assert warehouses.calls == [("dev", None, Opener.ASSISTANT)]


async def test_test_connection_on_a_duckdb_file_another_process_holds_is_busy(
    duckdb_dev, duckdb_held_by_another_process
):
    before = project_tree(duckdb_dev)
    with duckdb_held_by_another_process(duckdb_dev / "dev.duckdb"):
        assert_busy(await warehouse_result(duckdb_dev))
    assert project_tree(duckdb_dev) == before


async def test_test_connection_on_a_free_duckdb_file_creates_no_lock_file(duckdb_dev):
    before = sorted(path.name for path in duckdb_dev.iterdir())

    assert await warehouse_result(duckdb_dev) == reachable("warehouse", "warehouse")
    assert sorted(path.name for path in duckdb_dev.iterdir()) == before


async def test_test_connection_releases_an_existing_lock_after_the_probe(duckdb_dev):
    with hold_dev_lock(duckdb_dev):
        pass
    assert (duckdb_dev / "dev.duckdb.lock").exists()

    assert await warehouse_result(duckdb_dev) == reachable("warehouse", "warehouse")
    with hold_dev_lock(duckdb_dev):
        pass


async def test_test_connection_on_a_file_that_is_not_a_database_stays_unreachable(duckdb_dev):
    (duckdb_dev / "dev.duckdb").write_text("not a database")

    assert await warehouse_result(duckdb_dev) == unreachable(
        "warehouse", "warehouse", "Warehouse is unreachable"
    )


async def test_test_connection_names_a_missing_secret_reference_for_that_source_only(
    project, seams, locks
):
    env_file = project / ".env"
    lines = env_file.read_text().splitlines(keepends=True)
    env_file.write_text("".join(line for line in lines if "DEV_SHOP" not in line))

    result = await connection_tool(project, environment="dev")

    results = result.structuredContent["results"]
    assert results[1] == unreachable(
        "source",
        "shop",
        "these environment variables are not set or are empty: ADOPS_MCP_DEV_SHOP_PASSWORD",
    )
    assert results[0]["ok"] and results[2]["ok"]
    assert seams.probe.databases == ["w_dev", "crm_dev"]


async def test_test_connection_reports_a_source_the_environment_does_not_define(
    project, seams, locks
):
    add_pipeline(project, "billing_sync", "billing")

    result = await connection_tool(project, environment="dev")

    assert result.structuredContent["results"] == [
        reachable("warehouse", "warehouse"),
        unreachable("source", "billing", "Source billing is unreachable"),
        reachable("source", "shop"),
        reachable("target", "crm"),
    ]
    assert seams.probe.databases == ["w_dev", "shop", "crm_dev"]


async def test_test_connection_checks_a_source_shared_by_pipelines_once(project, seams, locks):
    add_pipeline(project, "orders_sync", "shop")

    result = await connection_tool(project, environment="dev")

    names = [r["name"] for r in result.structuredContent["results"]]
    assert names == ["warehouse", "shop", "crm"]
    assert seams.probe.databases.count("shop") == 1


async def test_test_connection_lists_a_broken_pipeline_and_still_checks(project, seams, locks):
    secret = secret_values()["ADOPS_MCP_DEV_WAREHOUSE_PASSWORD"]
    (project / "pipelines" / "broken.yaml").write_text(f"name: broken\n{secret}: [\n")
    before = project_tree(project)

    result = await connection_tool(project, environment="dev")

    reply = result.structuredContent
    assert reply["problems"] and all(
        p.startswith("pipelines/broken.yaml") for p in reply["problems"]
    )
    assert not any(secret in problem for problem in reply["problems"])
    assert reply["results"][0] == reachable("warehouse", "warehouse")
    assert project_tree(project) == before


@pytest.mark.parametrize(
    "arguments",
    [
        {"environment": "stage"},
        {"environment": "prod"},
        {"environment": "qa"},
        {"environment": "dev", "branch": "feat"},
        {},
    ],
)
async def test_test_connection_refuses_every_other_environment_before_probing(
    project, seams, locks, arguments
):
    before = project_tree(project)

    result = await connection_tool(project, **arguments)

    assert "exactly `dev`" in error_text(result)
    assert_nothing_touched(seams, locks)
    assert project_tree(project) == before


async def test_test_connection_refuses_a_dev_that_shares_stages_database(
    tmp_path, seams, locks, monkeypatch
):
    secrets = write_project(tmp_path, DEV_SHARES_STAGE_WAREHOUSE)
    for name in secrets:
        monkeypatch.delenv(name, raising=False)
    before = project_tree(tmp_path)

    result = await connection_tool(tmp_path, secrets, environment="dev")

    assert result.isError
    assert "stage" in error_text(result)
    assert_nothing_touched(seams, locks)
    assert project_tree(tmp_path) == before


async def test_test_connection_reduces_an_unexpected_error_to_its_type(project, seams, locks):
    secret = secret_values()["ADOPS_MCP_DEV_WAREHOUSE_PASSWORD"]
    seams.probe.error = RuntimeError(f"password {secret} rejected")

    result = await connection_tool(project, environment="dev")

    assert error_text(result) == "Error executing tool test_connection: unexpected RuntimeError"


def test_the_connection_probe_seam_builds_the_driver_probe_checking_duckdb_inside_hold(tmp_path):
    @contextmanager
    def busy() -> Iterator[None]:
        raise WarehouseBusy()
        yield

    probe = mcp_server.build_connection_probe(tmp_path, busy)

    assert isinstance(probe, DriverConnectionProbe)
    with pytest.raises(WarehouseBusy):
        probe.duckdb("dev.duckdb")


@contextmanager
def heavy_read_slot_held(project: Path) -> Iterator[None]:
    """Another heavy read holding this Project's flock Heavy Read Slot."""
    slot = FileHeavyReadSlot(project / ".adops" / "heavy_read.lock")
    with slot.hold(0, lambda: None, nullcontext):
        yield


@pytest.fixture
def flock_slot(monkeypatch):
    for name in DAGSTER_PG_SETTINGS:
        monkeypatch.delenv(name, raising=False)


def assert_slot_busy(error: str) -> None:
    assert "busy" in error and "try again later" in error
    assert "unexpected" not in error and "HeavyReadBusy" not in error


@pytest.fixture
def steps_run(seams):
    """The run's Steps really run, so a Sync Step asks for the Heavy Read Slot."""
    seams.orchestrator = InOrderOrchestrator()
    return seams


@pytest.mark.usefixtures("steps_run", "flock_slot")
async def test_a_busy_heavy_read_slot_gives_run_a_busy_reply_at_once(project):
    with heavy_read_slot_held(project):
        result = await run_tool(project, pipeline="shop_sync", environment="dev")

    [step] = outcome(result)["steps"]
    assert step["status"] == "failed"
    assert_slot_busy(step["error"])


@pytest.mark.usefixtures("steps_run", "flock_slot")
async def test_a_busy_heavy_read_slot_gives_preview_a_busy_reply_at_once(project):
    with heavy_read_slot_held(project):
        result = await run_tool(project, "preview", pipeline="shop_sync", environment="dev")

    [error] = outcome(result)["errors"]
    assert_slot_busy(error["error"])


@pytest.mark.usefixtures("steps_run", "flock_slot")
def test_a_background_run_on_a_busy_heavy_read_slot_replies_busy_without_waiting(project):
    with heavy_read_slot_held(project):
        status = mcp_server.background_run(project, RUN_ID, "shop_sync", None, False)

    assert status["state"] == "failed"
    [step] = status["result"]["steps"]
    assert_slot_busy(step["error"])
