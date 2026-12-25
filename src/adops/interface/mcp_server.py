import os
import subprocess
import sys
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from io import TextIOWrapper
from pathlib import Path
from typing import Annotated, TypedDict

import anyio
import typer
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.stdio import stdio_server

from adops.application.connection_check import (
    ConnectionProbe,
    ConnectionResult,
    check_connections,
)
from adops.application.drop_branch import DroppedBranch
from adops.application.environment_warehouse import EnvironmentWarehouse, Opener
from adops.application.ports import (
    CheckResult,
    Clock,
    ReverseSyncPreview,
    RunResult,
    SourceUnreachable,
    StepReport,
    WarehouseLocked,
    WarehouseUnreachable,
)
from adops.application.run_lifecycle import run_environment_name
from adops.application.run_pipeline import (
    StepError,
    pick_environment,
    stage_branch_name,
    stage_environment,
)
from adops.application.secrets import (
    own_environment_env,
    redact_secret_values,
    secret_reference_status,
    secret_references,
)
from adops.domain.assistant_access import (
    DEV,
    AssistantRefusal,
    assistant_target,
    plain_pipeline_name,
    refuse_branch_schema_acceptance,
    refuse_shared_dev_connection,
)
from adops.domain.branch_environment import BRANCH_PREFIX, STAGE
from adops.domain.environment import Environment, ProjectSettings
from adops.domain.errors import PipelineValidationError
from adops.domain.loader import load_pipeline, load_project_settings
from adops.domain.pipeline import Pipeline, SyncStep
from adops.domain.reverse_sync_diff import PREVIEW_SAMPLE_SIZE
from adops.domain.run_log import is_run_id, is_run_log_name
from adops.infrastructure.background_runs import (
    RUNNING,
    BackgroundRunRefused,
    hold_alive,
    is_alive,
    prune_statuses,
    read_status,
    write_status,
)
from adops.infrastructure.clock import SystemClock
from adops.infrastructure.connection_probe import DriverConnectionProbe
from adops.infrastructure.run_log_store import run_log_dir
from adops.infrastructure.warehouse_connections import duckdb_file
from adops.interface import run_command
from adops.interface.accept_schema_command import (
    SchemaAcceptance,
    accept_project_schema,
    record_file,
    record_notes,
)
from adops.interface.assistant_files import (
    list_project_files,
    read_capped_text,
    read_project_file,
    write_project_file,
)
from adops.interface.drop_branch_command import drop_project_branch
from adops.interface.project_secrets import project_secret_values
from adops.interface.run_command import RUN_ERRORS, error_lines
from adops.interface.validate_command import schedule_text, validate_project

SERVER_NAME = "adops"
# The Assistant gets an immediate "busy" reply instead of waiting on another run's lock.
ASSISTANT_LOCK_TIMEOUT = 0
ASSISTANT_HEAVY_SLOT_WAIT = 0
ONLY_RUN_LOGS = (
    "the Assistant reads only Run Log files (<timestamp>-<pipeline>.log) in dev's or a "
    "Branch Environment's .adops/logs/ folder, never through a symlink"
)
ONLY_RUN_IDS = "run_status takes only a run id that `run` or `preview` returned in this Project"
NO_SUCH_RUN = "no Background Run with that run id in this Project"
ONLY_DEV_OR_BRANCH_RUNS = "run_status reports only runs in dev or in a Branch Environment"
POLL_RUN_STATUS = (
    "The run started in the background. Call run_status with this run_id; each call waits up "
    "to about 25 seconds for the run to finish. While the state is running, call run_status "
    "again at once and do not end your turn or report a result: 'running' is not a result."
)
STOPPED_WITHOUT_RESULT = "the run stopped without a result"
# The child imports adops and takes its liveness lock only after Python starts.
START_GRACE = timedelta(seconds=60)
# One run_status call holds this long, well inside a client's tool-call timeout, because the
# Assistant has no way to wait between calls on its own.
RUN_STATUS_WAIT = timedelta(seconds=25)
RUN_STATUS_POLL = timedelta(seconds=1)
CHILD_ENTRY = "from adops.interface.cli import main; main()"


class CheckReply(TypedDict):
    table: str
    check: str
    status: str
    message: str


class UpdateKeyReply(TypedDict):
    key: str
    columns: list[str]


class PreviewReply(TypedDict):
    would_insert: int
    would_update: int
    would_delete: int
    kept: int
    sample_insert_keys: list[str]
    sample_update_keys: list[UpdateKeyReply]
    sample_delete_keys: list[str]
    sample_kept_keys: list[str]


class StepReply(TypedDict):
    name: str
    status: str
    checks: list[CheckReply]
    rows_loaded: dict[str, int]
    error: str | None
    preview: PreviewReply | None
    notes: list[str]


class RunReply(TypedDict):
    pipeline: str
    environment: str
    succeeded: bool
    steps: list[StepReply]


class StepPreviewReply(TypedDict):
    step: str
    preview: PreviewReply


class StepErrorReply(TypedDict):
    step: str
    error: str


class PreviewRunReply(TypedDict):
    pipeline: str
    environment: str
    succeeded: bool
    previews: list[StepPreviewReply]
    errors: list[StepErrorReply]


class RunErrorReply(TypedDict):
    error: str


class BackgroundRunStatus(TypedDict):
    run_id: str
    state: str
    kind: str
    environment: str | None
    run_log: str | None
    result: RunReply | PreviewRunReply | RunErrorReply


class StartedRunReply(TypedDict):
    run_id: str
    state: str
    note: str


class RunStatusReply(TypedDict):
    run_id: str
    state: str
    kind: str
    environment: str
    run_log: str | None
    result: RunReply | PreviewRunReply | RunErrorReply | None


class DroppedBranchReply(TypedDict):
    environment: str
    dropped_schemas: list[str]


class AcceptedSchemaReply(TypedDict):
    pipeline: str
    table: str
    step: str
    environment: str
    column_count: int
    nullable_columns: list[str]
    record_path: str | None
    covered_by: list[str]
    reloaded_tables: list[str]
    notes: list[str]


class ValidateReply(TypedDict):
    valid: bool
    problems: list[str]
    skipped: list[str]
    schedules: list[str]
    warnings: list[str]


class StepViewReply(TypedDict):
    name: str
    kind: str


class PipelineViewReply(TypedDict):
    name: str
    schedule: str | None
    steps: list[StepViewReply]


class EnvironmentViewReply(TypedDict):
    name: str
    warehouse_type: str
    sources: list[str]
    targets: list[str]
    secret_references: dict[str, str]


class ProjectViewReply(TypedDict):
    pipelines: list[PipelineViewReply]
    environments: list[EnvironmentViewReply]
    alert_webhook: dict[str, str]
    pii_salt: dict[str, str]
    problems: list[str]


class ListFilesReply(TypedDict):
    files: list[str]


class ReadFileReply(TypedDict):
    path: str
    text: str


class EditFileReply(TypedDict):
    path: str
    bytes_written: int
    created: bool


class ReadLogsReply(TypedDict):
    environment: str
    logs: list[str]
    name: str | None
    text: str | None


class ConnectionResultReply(TypedDict):
    kind: str
    name: str
    ok: bool
    message: str | None


class TestConnectionReply(TypedDict):
    environment: str
    results: list[ConnectionResultReply]
    problems: list[str]


@dataclass(frozen=True)
class RunArguments:
    """What `run_project` receives once the Assistant's request has passed every refusal."""

    environment: str
    branch: str | None


@dataclass(frozen=True)
class BackgroundRunRequest:
    """One guarded Assistant run or Preview, handed to the hidden `adops assistant-run` child."""

    run_id: str
    pipeline: str
    branch: str | None
    preview: bool

    def arguments(self, project: Path) -> list[str]:
        branch = [] if self.branch is None else ["--branch", self.branch]
        preview = ["--preview"] if self.preview else []
        run = ["--run-id", self.run_id, "--pipeline", self.pipeline, "--project", str(project)]
        return ["assistant-run", *run, *branch, *preview]


RunLauncher = Callable[[BackgroundRunRequest], None]
RunLiveness = Callable[[str], bool]


def guarded_run_arguments(
    project: Path, environment: str | None, branch: str | None
) -> RunArguments:
    """Refuse anything but dev or a Branch Environment, reading adops.yaml as it is now."""
    target = assistant_target(environment, branch)
    if target.branch is not None:
        return RunArguments(DEV, target.branch)
    environments = load_project_settings(run_command.read_settings(project)).environments
    pick_environment(environments, DEV)
    refuse_shared_dev_connection(
        environments, lambda path: str(duckdb_file(project, path).resolve())
    )
    return RunArguments(DEV, None)


def build_server(project: Path) -> FastMCP:
    server = FastMCP(SERVER_NAME)

    @server.tool()
    def run(
        pipeline: str, environment: str | None = None, branch: str | None = None
    ) -> StartedRunReply:
        """Start a Pipeline run in the dev Environment or in a Git branch's Branch Environment.

        Give `environment: "dev"` or a `branch` name, not both. Every other Environment is
        refused at once. Replies with a run_id while the run goes on in the background: call
        `run_status` with it until the state is succeeded or failed. Reverse Sync Steps only
        Preview what they would change.
        """
        with _sanitized_errors():
            return start_background_run(project, pipeline, environment, branch, preview=False)

    @server.tool()
    def preview(
        pipeline: str, environment: str | None = None, branch: str | None = None
    ) -> StartedRunReply:
        """Start showing what a Pipeline's Reverse Sync Steps would change in dev or a Branch.

        Runs the Pipeline like `run` in the background and replies with a run_id: call
        `run_status` with it until the state is succeeded or failed. Its result holds only each
        Reverse Sync Step's counts, up to 5 sample keys per kind and the changed column names,
        plus any failing Step's error.
        """
        with _sanitized_errors():
            return start_background_run(project, pipeline, environment, branch, preview=True)

    @server.tool()
    async def run_status(run_id: str) -> RunStatusReply:
        """Report a run or Preview started by `run` or `preview`: running, succeeded or failed.

        Each call waits up to about 25 seconds for a running run to finish. While the state is
        running, call run_status again at once with the same run_id, and do not end your turn
        or report a result until it is succeeded or failed. Once it is, `result`
        holds the run's reply; a result with only an `error` names why the run could not run,
        such as "busy with another run; try again later" when another run holds the Warehouse.
        """
        with _sanitized_errors():
            return await wait_for_run_status(project, run_id)

    @server.tool()
    def validate(pipeline: str | None = None) -> ValidateReply:
        """Check adops.yaml and one Pipeline, or every Pipeline, without connecting to anything."""
        with _sanitized_errors():
            name = None if pipeline is None else plain_pipeline_name(pipeline)
            report = validate_project(project, name)
            return {
                "valid": not report.problems,
                "problems": report.problems,
                "skipped": report.skipped,
                "schedules": report.schedules,
                "warnings": report.warnings,
            }

    @server.tool()
    def drop_branch(branch: str) -> DroppedBranchReply:
        """Drop a Git branch's Branch Environment: its schemas in stage's Warehouse and its state.

        Only schemas named br_<branch>__… are dropped; stage's own schemas are never touched.
        Replies busy at once when another run holds stage's Warehouse lock.
        """
        with _sanitized_errors():
            assistant_target(None, branch)
            dropped = drop_project_branch(project, branch, lock_timeout=ASSISTANT_LOCK_TIMEOUT)
            return dropped_branch_reply(dropped)

    @server.tool()
    def accept_schema(
        pipeline: str, table: str, environment: str | None = None, branch: str | None = None
    ) -> AcceptedSchemaReply:
        """Accept an intended Breaking Change in dev: record the Source table's current shape.

        Give `environment: "dev"`; every other Environment and any `branch` is refused. The
        next dev run compares against this shape. No other Environment is changed.
        A table dropped to reload from the Source is listed in reloaded_tables; notes say why.
        """
        with _sanitized_errors():
            name = plain_pipeline_name(pipeline)
            arguments = guarded_run_arguments(project, environment, branch)
            refuse_branch_schema_acceptance(arguments.branch)
            return accepted_schema_reply(accept_project_schema(project, name, table, DEV))

    @server.tool()
    def project_view() -> ProjectViewReply:
        """Show the Project: Pipelines with their Steps and Schedule, and every Environment.

        For each Secret Reference only whether it is set or missing is shown, never its value,
        and no connection detail is included. Pipeline files that fail to load are listed in
        `problems`; the other Pipelines are still shown.
        """
        with _sanitized_errors():
            settings = load_project_settings(run_command.read_settings(project))
            pipelines, problems = load_pipelines(project)
            return project_view_reply(
                settings, pipelines, problems, run_command.project_env(project)
            )

    @server.tool()
    def list_files(directory: str = "") -> ListFilesReply:
        """List adops.yaml and the files under pipelines/ and dbt/, or under one directory.

        Paths are relative to the Project. .env files and anything a symlink takes outside
        those places are never listed.
        """
        with _sanitized_errors():
            return {"files": list_project_files(project, directory)}

    @server.tool()
    def read_file(path: str) -> ReadFileReply:
        """Read adops.yaml or a file under pipelines/ or dbt/, by its Project-relative path.

        .env files are refused. Any Secret Reference value found in the text is shown as ***.
        """
        with _sanitized_errors():
            text = read_project_file(project, path, project_secret_values(project))
            return {"path": path, "text": text}

    @server.tool()
    def edit_file(path: str, content: str) -> EditFileReply:
        """Write a whole file under pipelines/ or dbt/, creating it and its folders if missing.

        `content` replaces the file. adops.yaml, .env files and every other path are refused.
        Nothing is validated here: call `validate` afterwards.
        """
        with _sanitized_errors():
            created = write_project_file(project, path, content)
            return edit_file_reply(path, content, created)

    @server.tool()
    def read_logs(
        environment: str | None = None, branch: str | None = None, name: str | None = None
    ) -> ReadLogsReply:
        """List the Run Logs of dev or a Git branch's Branch Environment, newest first.

        Give `environment: "dev"` or a `branch`, not both; every other Environment is refused.
        With a Run Log file `name` from that list, reply with its text instead, with any Secret
        Reference value shown as ***.
        """
        with _sanitized_errors():
            log_environment = run_log_environment(project, environment, branch)
            if name is None:
                logs = list_run_logs(project, log_environment)
                return {"environment": log_environment, "logs": logs, "name": None, "text": None}
            text = read_run_log(project, log_environment, name)
            return {"environment": log_environment, "logs": [], "name": name, "text": text}

    @server.tool()
    def test_connection(
        environment: str | None = None, branch: str | None = None
    ) -> TestConnectionReply:
        """Check whether dev's or a Branch Environment's Warehouse, Sources and targets answer.

        Give `environment: "dev"` or a `branch`, not both; every other Environment is refused.
        A Branch Environment checks stage's Warehouse and Reverse Sync targets. Each connection
        is only opened and closed: nothing is read or written. A DuckDB Warehouse tries the
        Warehouse Lock once and answers "warehouse busy, try again later" while another run or
        program holds the file. The Sources checked are
        the ones the Pipelines Sync from; Pipeline files that fail to load are in `problems`.
        """
        with _sanitized_errors():
            return environment_connection_check(project, environment, branch)

    return server


def build_connection_probe(
    project: Path, hold: Callable[[], AbstractContextManager[object]]
) -> ConnectionProbe:
    return DriverConnectionProbe(project, hold)


def build_run_launcher(project: Path) -> RunLauncher:
    def launch(request: BackgroundRunRequest) -> None:
        settings = load_project_settings(run_command.read_settings(project))
        own = DEV if request.branch is None else STAGE
        # stdin is the MCP protocol stream: the child must never inherit it, nor write to stdout.
        subprocess.Popen(
            [sys.executable, "-c", CHILD_ENTRY, *request.arguments(project)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            cwd=project,
            env=own_environment_env(settings, own, os.environ),
        )

    return launch


def build_run_clock(project: Path) -> Clock:
    return SystemClock()


def build_run_liveness(project: Path) -> RunLiveness:
    return lambda run_id: is_alive(project, run_id)


def build_run_sleep(project: Path) -> Callable[[float], Awaitable[None]]:
    return anyio.sleep


def start_background_run(
    project: Path, pipeline: str, environment: str | None, branch: str | None, *, preview: bool
) -> StartedRunReply:
    """Refuse at once like a run would, else start the hidden child and reply with its run id."""
    name = plain_pipeline_name(pipeline)
    arguments = guarded_run_arguments(project, environment, branch)
    request = BackgroundRunRequest(uuid.uuid4().hex, name, arguments.branch, preview)
    write_status(
        project,
        request.run_id,
        {
            "run_id": request.run_id,
            "state": RUNNING,
            "kind": _run_kind(preview),
            "environment": run_log_environment(project, environment, branch),
            "run_log": None,
            "result": None,
            "started_at": build_run_clock(project).now().isoformat(),
        },
    )
    build_run_launcher(project)(request)
    return {"run_id": request.run_id, "state": RUNNING, "note": POLL_RUN_STATUS}


async def wait_for_run_status(project: Path, run_id: str) -> RunStatusReply:
    """The run's status, once it is finished or RUN_STATUS_WAIT has passed, whichever is first."""
    clock = build_run_clock(project)
    sleep = build_run_sleep(project)
    deadline = clock.now() + RUN_STATUS_WAIT
    while True:
        reply = background_run_status(project, run_id)
        remaining = deadline - clock.now()
        if reply["state"] != RUNNING or remaining <= timedelta(0):
            return reply
        await sleep(min(RUN_STATUS_POLL, remaining).total_seconds())


def background_run_status(project: Path, run_id: str) -> RunStatusReply:
    status = _stored_status(project, run_id)
    if status["state"] == RUNNING and _stopped(project, run_id, status):
        status = _stored_status(project, run_id)
        if status["state"] == RUNNING:
            status = {**status, "state": "failed", "result": {"error": STOPPED_WITHOUT_RESULT}}
    return {
        "run_id": run_id,
        "state": status["state"],
        "kind": status["kind"],
        "environment": status["environment"],
        "run_log": status["run_log"],
        "result": status["result"],
    }


def _stored_status(project: Path, run_id: str) -> dict:
    if not is_run_id(run_id):
        raise AssistantRefusal(ONLY_RUN_IDS)
    try:
        status = read_status(project, run_id)
    except BackgroundRunRefused:
        raise AssistantRefusal(ONLY_RUN_IDS) from None
    if status is None:
        raise AssistantRefusal(NO_SUCH_RUN)
    environment = status.get("environment")
    if not isinstance(environment, str) or not _assistant_environment(environment):
        raise AssistantRefusal(ONLY_DEV_OR_BRANCH_RUNS)
    return status


def _assistant_environment(environment: str) -> bool:
    return environment == DEV or environment.startswith(BRANCH_PREFIX)


def _stopped(project: Path, run_id: str, status: Mapping[str, object]) -> bool:
    """A running record whose child is gone, once the child has had time to start."""
    if build_run_liveness(project)(run_id):
        return False
    started_at = datetime.fromisoformat(str(status["started_at"]))
    return build_run_clock(project).now() - started_at > START_GRACE


def _run_kind(preview: bool) -> str:
    return "preview" if preview else "run"


def environment_connection_check(
    project: Path, environment: str | None, branch: str | None
) -> TestConnectionReply:
    arguments = guarded_run_arguments(project, environment, branch)
    settings = load_project_settings(run_command.read_settings(project))
    environments = settings.environments
    if arguments.branch is None:
        name, checked = DEV, environments[DEV]
    else:
        checked = stage_environment(environments)
        name = stage_branch_name(checked, arguments.branch)
    pipelines, problems = load_pipelines(project)
    sources = [
        step.source
        for pipeline in pipelines
        for step in pipeline.steps
        if isinstance(step, SyncStep)
    ]
    opening = partial(
        run_command.build_environment_warehouse,
        project,
        settings,
        DEV if arguments.branch is None else STAGE,
        arguments.branch,
        Opener.ASSISTANT,
        env=run_command.project_env(project),
    )
    probe = build_connection_probe(project, partial(_read_held, opening))
    results = check_connections(checked, sources, run_command.project_env(project), probe)
    return {
        "environment": name,
        "results": [_connection_result_reply(result) for result in results],
        "problems": problems,
    }


@contextmanager
def _read_held(opening: Callable[[], EnvironmentWarehouse]) -> Iterator[None]:
    """One try of the Warehouse's lock, so a running holder reads as busy.

    The Warehouse is opened only when a DuckDB check asks: opening resolves every Secret
    Reference the Warehouse names, and a missing one is the connection check's to report.
    """
    with opening().for_read() as read, read.hold():
        yield


def _connection_result_reply(result: ConnectionResult) -> ConnectionResultReply:
    return {
        "kind": str(result.kind),
        "name": result.name,
        "ok": result.ok,
        "message": result.message,
    }


def run_log_environment(project: Path, environment: str | None, branch: str | None) -> str:
    """The Environment whose Run Logs the Assistant asked for, named as a run names it.

    Only the dev/Branch refusal applies: reading a local file never reaches a database, so a
    dev that shares stage's database may still read its own Run Logs.
    """
    target = assistant_target(environment, branch)
    if target.branch is None:
        return DEV
    environments = load_project_settings(run_command.read_settings(project)).environments
    return stage_branch_name(stage_environment(environments), target.branch)


def list_run_logs(project: Path, environment: str) -> list[str]:
    directory = _run_log_directory(project, environment)
    if not directory.is_dir():
        return []
    names = (
        entry.name
        for entry in directory.iterdir()
        if is_run_log_name(entry.name) and not entry.is_symlink() and entry.is_file()
    )
    return sorted(names, reverse=True)


def read_run_log(project: Path, environment: str, name: str) -> str:
    if not is_run_log_name(name):
        raise AssistantRefusal(ONLY_RUN_LOGS)
    directory = _run_log_directory(project, environment)
    path = directory / name
    if path.is_symlink() or not path.resolve().is_relative_to(directory.resolve()):
        raise AssistantRefusal(ONLY_RUN_LOGS)
    if not path.is_file():
        raise run_command.ProjectFileError(f"{name}: no such Run Log in {environment}")
    return redact_secret_values(read_capped_text(path), project_secret_values(project))


def _run_log_directory(project: Path, environment: str) -> Path:
    """The Environment's Run Log folder, refused when a symlink on the way could lead elsewhere."""
    root = project.resolve()
    directory = run_log_dir(root, environment)
    parts = (root / ".adops", directory.parent, directory)
    if any(part.is_symlink() for part in parts) or not directory.resolve().is_relative_to(
        directory.parent
    ):
        raise AssistantRefusal(ONLY_RUN_LOGS)
    return directory


def edit_file_reply(path: str, content: str, created: bool) -> EditFileReply:
    # The content is never echoed: it may hold a value the Assistant should not see again.
    return {"path": path, "bytes_written": len(content.encode("utf-8")), "created": created}


def _guarded_run(
    project: Path,
    pipeline: str,
    environment: str | None,
    branch: str | None,
    run_log_written: Callable[[str], None] = lambda _: None,
) -> RunResult:
    arguments = guarded_run_arguments(project, environment, branch)
    result = run_command.run_project(
        project,
        pipeline,
        arguments.environment,
        arguments.branch,
        lock_timeout=ASSISTANT_LOCK_TIMEOUT,
        heavy_slot_wait=ASSISTANT_HEAVY_SLOT_WAIT,
        opener=Opener.ASSISTANT,
        run_log_written=run_log_written,
    )
    _refuse_written(result)
    return result


def background_run(
    project: Path, run_id: str, pipeline: str, branch: str | None, preview: bool
) -> BackgroundRunStatus:
    """One Assistant run or Preview as the `run`/`preview` tools reply, for its status file."""
    run_logs: list[str] = []
    environment = None if branch is not None else DEV
    try:
        with _sanitized_errors():
            name = plain_pipeline_name(pipeline)
            result = _guarded_run(project, name, environment, branch, run_logs.append)
    except ToolError as error:
        return {
            "run_id": run_id,
            "state": "failed",
            "kind": _run_kind(preview),
            "environment": run_environment_name(run_command.ProjectFolder(project), DEV, branch),
            "run_log": run_logs[-1] if run_logs else None,
            "result": {"error": str(error)},
        }
    return {
        "run_id": run_id,
        "state": "succeeded" if result.succeeded else "failed",
        "kind": _run_kind(preview),
        "environment": result.environment,
        "run_log": run_logs[-1] if run_logs else None,
        "result": preview_reply(result) if preview else run_reply(result),
    }


@contextmanager
def _sanitized_errors() -> Iterator[None]:
    """Turn every failure into a ToolError whose text is already redacted."""
    try:
        yield
    except WarehouseLocked as error:
        raise ToolError(
            f"The {error.environment} Warehouse is busy with another run; try again later."
        ) from None
    except WarehouseUnreachable:
        raise ToolError("The Warehouse is unreachable or locked by another process.") from None
    except SourceUnreachable as error:
        raise ToolError(f"The Source of table {error.table} is unreachable.") from None
    except (AssistantRefusal, StepError, *RUN_ERRORS) as error:
        raise ToolError("\n".join(error_lines(error))) from None
    except Exception as error:
        # Only the type: an unexpected error was never redacted and may hold a secret.
        raise ToolError(f"unexpected {type(error).__name__}") from None


def _refuse_written(result: RunResult) -> None:
    if any(step.preview is not None and step.preview.written for step in result.steps):
        raise AssistantRefusal(
            f"a Reverse Sync Step reported a write in {result.environment}; "
            "the Assistant only Previews, so this run is reported as refused"
        )


def load_pipelines(project: Path) -> tuple[list[Pipeline], list[str]]:
    """The Pipelines in pipelines/ that load, by name, and the problem lines of the rest."""
    pipelines: list[Pipeline] = []
    problems: list[str] = []
    for path in run_command.pipeline_files(project):
        relative = path.relative_to(project).as_posix()
        try:
            pipelines.append(load_pipeline(path.read_text(encoding="utf-8")))
        except UnicodeDecodeError:
            problems.append(f"{relative}: not UTF-8 text")
        except PipelineValidationError as error:
            problems.extend(f"{relative}: {problem}" for problem in error.problems)
    return sorted(pipelines, key=lambda pipeline: pipeline.name), problems


def project_view_reply(
    settings: ProjectSettings,
    pipelines: list[Pipeline],
    problems: list[str],
    env: Mapping[str, str],
) -> ProjectViewReply:
    alert_webhook = [settings.alert_webhook_env] if settings.alert_webhook_env else []
    pii_salt = [settings.pii_salt_env] if settings.pii_salt_env else []
    return {
        "pipelines": [_pipeline_view(pipeline, settings.timezone) for pipeline in pipelines],
        "environments": [
            _environment_view(name, environment, env)
            for name, environment in sorted(settings.environments.items())
        ],
        "alert_webhook": secret_reference_status(env, alert_webhook),
        "pii_salt": secret_reference_status(env, pii_salt),
        "problems": list(problems),
    }


def _pipeline_view(pipeline: Pipeline, timezone: str) -> PipelineViewReply:
    return {
        "name": pipeline.name,
        "schedule": schedule_text(pipeline, timezone),
        "steps": [{"name": step.name, "kind": step.type} for step in pipeline.steps],
    }


def _environment_view(
    name: str, environment: Environment, env: Mapping[str, str]
) -> EnvironmentViewReply:
    # Built field by field: the connection models carry host, user and database.
    references = secret_references(
        environment.warehouse,
        list(environment.sources.values()),
        list(environment.targets.values()),
    )
    return {
        "name": name,
        "warehouse_type": environment.warehouse.type,
        "sources": sorted(environment.sources),
        "targets": sorted(environment.targets),
        "secret_references": secret_reference_status(env, references),
    }


def dropped_branch_reply(dropped: DroppedBranch) -> DroppedBranchReply:
    return {"environment": dropped.environment, "dropped_schemas": list(dropped.schemas)}


def accepted_schema_reply(acceptance: SchemaAcceptance) -> AcceptedSchemaReply:
    accepted = acceptance.accepted
    record_path = acceptance.record_path
    return {
        "pipeline": accepted.pipeline,
        "table": accepted.table,
        "step": accepted.step,
        "environment": accepted.environment,
        "column_count": len(accepted.shape.columns),
        "nullable_columns": list(accepted.nullable_columns),
        "record_path": None if record_path is None else record_path.as_posix(),
        "covered_by": [record_file(i).as_posix() for i in acceptance.covering_record_ids],
        "reloaded_tables": list(accepted.reloaded_tables),
        "notes": [*accepted.notes, *record_notes(acceptance)],
    }


def run_reply(result: RunResult) -> RunReply:
    return {
        "pipeline": result.pipeline,
        "environment": result.environment,
        "succeeded": result.succeeded,
        "steps": [_step_reply(step) for step in result.steps],
    }


def _step_reply(step: StepReport) -> StepReply:
    return {
        "name": step.name,
        "status": str(step.status),
        "checks": [_check_reply(check) for check in step.checks],
        "rows_loaded": dict(step.rows_loaded),
        "error": step.error,
        "preview": None if step.preview is None else _preview_reply(step.preview),
        "notes": list(step.notes),
    }


def preview_reply(result: RunResult) -> PreviewRunReply:
    return {
        "pipeline": result.pipeline,
        "environment": result.environment,
        "succeeded": result.succeeded,
        "previews": [
            {"step": step.name, "preview": _preview_reply(step.preview)}
            for step in result.steps
            if step.preview is not None
        ],
        "errors": [
            {"step": step.name, "error": step.error}
            for step in result.steps
            if step.error is not None
        ],
    }


def _check_reply(check: CheckResult) -> CheckReply:
    return {
        "table": check.table,
        "check": check.check,
        "status": str(check.status),
        "message": check.message,
    }


def _preview_reply(preview: ReverseSyncPreview) -> PreviewReply:
    # Capped here as well as in the domain, so a wider sample from a port never reaches the reply.
    sample = preview.sample
    cap = PREVIEW_SAMPLE_SIZE
    return {
        "would_insert": preview.inserts,
        "would_update": preview.updates,
        "would_delete": preview.deletes,
        "kept": preview.kept,
        "sample_insert_keys": [str(key) for key in sample.inserts[:cap]],
        "sample_update_keys": [
            {"key": str(key), "columns": list(columns)} for key, columns in sample.updates[:cap]
        ],
        "sample_delete_keys": [str(key) for key in sample.deletes[:cap]],
        "sample_kept_keys": [str(key) for key in sample.kept[:cap]],
    }


@contextmanager
def stdout_to_stderr() -> Iterator[int]:
    """Send everything written to stdout to stderr, yielding a descriptor of the real stdout.

    Dagster, dbt and dlt print to stdout, from Python and from subprocesses; on the stdio
    transport stdout carries the MCP protocol, so only the yielded descriptor may write there.
    """
    sys.stdout.flush()
    protocol = os.dup(1)
    saved_stdout = sys.stdout
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    try:
        yield protocol
    finally:
        sys.stdout = saved_stdout
        os.dup2(protocol, 1)
        os.close(protocol)


def serve(server: FastMCP) -> None:
    with stdout_to_stderr() as protocol:
        stdin = TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
        stdout = TextIOWrapper(os.fdopen(protocol, "wb", closefd=False), encoding="utf-8")
        anyio.run(serve_streams, server, anyio.wrap_file(stdin), anyio.wrap_file(stdout))


async def serve_streams(
    server: FastMCP, stdin: anyio.AsyncFile[str], stdout: anyio.AsyncFile[str]
) -> None:
    lowlevel = server._mcp_server
    async with stdio_server(stdin, stdout) as (read_stream, write_stream):
        await lowlevel.run(read_stream, write_stream, lowlevel.create_initialization_options())


def assistant_run(
    run_id: Annotated[str, typer.Option()],
    pipeline: Annotated[str, typer.Option()],
    branch: Annotated[str | None, typer.Option()] = None,
    preview: Annotated[bool, typer.Option()] = False,
    project: Annotated[Path, typer.Option()] = Path("."),
) -> None:
    """Run one Assistant run in the background and leave its reply in .adops/runs/<run_id>.json."""
    if not is_run_id(run_id):
        typer.echo("not a run id", err=True)
        raise typer.Exit(2)
    root = project.resolve()
    try:
        with hold_alive(root, run_id):
            write_status(root, run_id, background_run(root, run_id, pipeline, branch, preview))
    except BackgroundRunRefused as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    with suppress(OSError, ValueError, BackgroundRunRefused):
        prune_statuses(root)


def mcp(
    project: Annotated[Path, typer.Option(help="Project folder.")] = Path("."),
) -> None:
    """Serve the Assistant's MCP tools over stdio for a Project.

    The tools work only in the dev Environment and in Branch Environments.
    """
    serve(build_server(project.resolve()))
