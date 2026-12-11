import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import Annotated, NamedTuple, NoReturn

import typer
from dotenv import dotenv_values
from opentelemetry.util.re import parse_env_headers

from adops.application.environment_warehouse import (
    EnvironmentWarehouse,
    Opener,
    SyncRewind,
)
from adops.application.heavy_reads import HEAVY_SLOT_WAIT
from adops.application.ports import (
    Clock,
    Orchestrator,
    ProjectFiles,
    ProjectReadError,
    ResolvedWarehouse,
    ReverseSyncPreview,
    RunLogWriter,
    RunResult,
    StepStatus,
    WarehouseLocked,
)
from adops.application.run_all import run_all as run_in_dependency_order
from adops.application.run_lifecycle import (
    EnvironScope,
    OpenWarehouse,
    RunContext,
    run_and_record,
    save_settings_marker,
)
from adops.application.run_pipeline import (
    Segment,
)
from adops.application.secrets import (
    MissingSecretError,
    own_environment_env,
    resolve_secret_references,
    resolve_warehouse,
    secret_references,
)
from adops.domain.accepted_change_record import AcceptedChangeRecord, load_accepted_record
from adops.domain.branch_environment import (
    FINGERPRINT_ENVIRONMENTS,
    SchemaLayout,
)
from adops.domain.environment import Environment, ProjectSettings
from adops.domain.errors import PipelineValidationError
from adops.domain.loader import load_project_settings
from adops.infrastructure.clock import SystemClock
from adops.infrastructure.dagster_orchestrator import DagsterOrchestrator, JobCompileError
from adops.infrastructure.disk_space import DiskSpace
from adops.infrastructure.environment_warehouse import ProjectEnvironmentWarehouse
from adops.infrastructure.heavy_read_slot import build_heavy_read_slot
from adops.infrastructure.otel_export import OtlpRunTelemetry
from adops.infrastructure.project_tree import ProjectTree
from adops.infrastructure.run_log_store import write_run_log
from adops.infrastructure.warehouse_lock import (
    DEFAULT_LOCK_TIMEOUT,
)
from adops.interface import project_secrets
from adops.interface.project_pin import warn_about_pin

SETTINGS_FILE = Path("adops.yaml")
PIPELINES_DIR = Path("pipelines")
ACCEPTED_RECORDS_DIR = "accepted"
DOTENV_FILE = ".env"
DAGSTER_FILE = "dagster.yaml"
COMPUTE_LOG_DIR = Path(".adops") / "dagster" / "compute_logs"
OTEL_ENDPOINT_VARIABLE = "OTEL_EXPORTER_OTLP_ENDPOINT"
OTEL_HEADERS_VARIABLE = "OTEL_EXPORTER_OTLP_HEADERS"
OTEL_TIMEOUT_SECONDS = 5.0


DEFAULT_LAYOUT = SchemaLayout.default()
BRANCH_WITH_ENV = "cannot be combined with --env: a Branch Environment always derives from stage"
CHANGED_FORM = "use `adops run --all --changed --env stage` or `--env prod`"


class ProjectFileError(ProjectReadError):
    pass


RUN_ERRORS = (
    PipelineValidationError,
    ProjectFileError,
    MissingSecretError,
    JobCompileError,
    WarehouseLocked,
)


def error_lines(error: Exception) -> tuple[str, ...]:
    """What `adops run` prints for one of RUN_ERRORS: already redacted, never a traceback."""
    if isinstance(error, PipelineValidationError):
        return tuple(error.problems)
    return (str(error),)


def build_environment_warehouse(
    project: Path,
    settings: ProjectSettings,
    environment: str,
    branch: str | None,
    opener: Opener,
    *,
    env: Mapping[str, str],
) -> EnvironmentWarehouse:
    return ProjectEnvironmentWarehouse(project, settings, environment, branch, opener, env=env)


def build_clock() -> Clock:
    return SystemClock()


RunLogFileWriter = Callable[[Path, str, str, datetime, str], Path | None]


def build_run_log_writer() -> RunLogFileWriter:
    return write_run_log


def build_orchestrator(project: Path) -> Orchestrator:
    return DagsterOrchestrator(release=project)


def build_otel_export(env: Mapping[str, str], environment: str) -> OtlpRunTelemetry | None:
    """An OTLP exporter for a stage or prod run, only when the endpoint variable is set."""
    endpoint = env.get(OTEL_ENDPOINT_VARIABLE, "").strip()
    if not endpoint or environment not in FINGERPRINT_ENVIRONMENTS:
        return None
    headers = parse_env_headers(env.get(OTEL_HEADERS_VARIABLE, ""), liberal=True)
    return OtlpRunTelemetry.to_endpoint(endpoint, headers, timeout_seconds=OTEL_TIMEOUT_SECONDS)


def build_project_files(project: Path) -> ProjectFiles:
    return ProjectTree(project)


def run(
    pipeline: Annotated[
        str | None, typer.Argument(help="Pipeline name (pipelines/<name>.yaml).")
    ] = None,
    run_all: Annotated[
        bool,
        typer.Option(
            "--all",
            help="Run every Pipeline after the Pipelines whose tables its Transform reads "
            "(name order breaks ties); stop at the first failure.",
        ),
    ] = False,
    env: Annotated[
        str | None, typer.Option("--env", help="Environment from adops.yaml [default: dev].")
    ] = None,
    branch: Annotated[
        str | None,
        typer.Option(
            "--branch",
            help="Run in this Git branch's Branch Environment, built from stage's settings.",
        ),
    ] = None,
    changed: Annotated[
        bool,
        typer.Option(
            "--changed",
            help="With --all on stage or prod: rerun each Pipeline only from its first changed "
            "Step since that Environment's last deploy.",
        ),
    ] = False,
    project: Annotated[Path, typer.Option(help="Project folder.")] = Path("."),
) -> None:
    """Run a Pipeline: sync its tables into the Warehouse, run its dbt Transforms and its Checks.

    Reverse Sync Steps write their Target only in the stage and prod Environments; every other
    Environment prints a Preview of what would change.

    With --branch, only the Steps that differ from stage's last successful run are rebuilt, into
    the Branch's own schemas in stage's Warehouse; earlier Steps are deferred to stage. When stage
    has never run the Pipeline, every Step is rebuilt.

    Variables in the Project's .env are used unless the same name is set in your shell.
    """
    if changed:
        _refuse_changed_misuse(pipeline, run_all, env, branch)
    if env is not None and branch is not None:
        raise typer.BadParameter(BRANCH_WITH_ENV, param_hint="'--branch'")
    root = project.resolve()
    warn_about_pin(root)
    if run_all:
        if pipeline is not None:
            raise typer.BadParameter(
                "cannot be combined with a Pipeline name", param_hint="'--all'"
            )
        _run_every_pipeline(root, env or "dev", branch, changed)
    elif pipeline is None:
        raise typer.BadParameter(
            "give a Pipeline name, or --all to run every Pipeline", param_hint="'PIPELINE'"
        )
    else:
        run_one(root, pipeline, env or "dev", branch, changed)
    if changed and env is not None:
        _save_settings_marker_or_fail(root, env)


def _run_every_pipeline(project: Path, env: str, branch: str | None, changed: bool) -> None:
    source = ProjectFolder(project)
    if not source.pipeline_stems():
        fail(f"No Pipelines in {PIPELINES_DIR}/")

    def run_part(stem: str, segment: Segment) -> RunResult:
        return _run_or_fail(project, stem, env, branch, changed, segment=segment)

    try:
        passed = run_in_dependency_order(
            source, build_project_files(project), run_part, _print_result
        )
    except RUN_ERRORS as error:
        fail(*error_lines(error))
    if not passed:
        raise typer.Exit(1)


def _refuse_changed_misuse(
    pipeline: str | None, run_all: bool, env: str | None, branch: str | None
) -> None:
    if branch is not None:
        problem = "cannot be combined with --branch"
    elif pipeline is not None:
        problem = "cannot be combined with a Pipeline name"
    elif not run_all:
        problem = "needs --all"
    elif env is None:
        problem = "needs --env stage or --env prod"
    elif env not in FINGERPRINT_ENVIRONMENTS:
        problem = f"cannot be used with --env {env}"
    else:
        return
    raise typer.BadParameter(f"{problem}; {CHANGED_FORM}", param_hint="'--changed'")


def _save_settings_marker_or_fail(project: Path, environment: str) -> None:
    """Called only once every Pipeline passed, so a failed deploy reruns everything next time."""
    try:
        save_settings_marker(
            ProjectFolder(project), _warehouse_opener(project), environment, DEFAULT_LOCK_TIMEOUT
        )
    except RUN_ERRORS as error:
        fail(*error_lines(error))
    except Exception as error:
        # Only the type: the store's error text may hold a Warehouse secret.
        fail(
            f"Settings Marker not saved in {environment}: deploy state store: "
            f"{type(error).__name__}; the next deploy reruns every Pipeline in full"
        )


def pipeline_files(project: Path) -> list[Path]:
    """pipelines/*.yaml in name order."""
    return sorted((project / PIPELINES_DIR).glob("*.yaml"))


def accepted_record_files(project: Path) -> list[Path]:
    """pipelines/accepted/*.yaml in name order; each file's stem is its record id."""
    return sorted((project / PIPELINES_DIR / ACCEPTED_RECORDS_DIR).glob("*.yaml"))


def load_project_records(project: Path) -> tuple[AcceptedChangeRecord, ...]:
    """The Project's accepted-change records; none when pipelines/accepted/ does not exist."""
    folder = project / PIPELINES_DIR / ACCEPTED_RECORDS_DIR
    misnamed = sorted(folder.glob("*.yml"))
    if misnamed:
        raise PipelineValidationError(
            [f"{_relative(project, path)}: a record file must end in .yaml" for path in misnamed]
        )
    return tuple(_load_record(project, path) for path in accepted_record_files(project))


def _load_record(project: Path, path: Path) -> AcceptedChangeRecord:
    relative = _relative(project, path)
    try:
        return load_accepted_record(path.stem, _read(project, Path(relative)))
    except PipelineValidationError as error:
        raise PipelineValidationError(
            [f"{relative}: {problem}" for problem in error.problems]
        ) from None


def _relative(project: Path, path: Path) -> str:
    return path.relative_to(project).as_posix()


def run_one(
    project: Path,
    pipeline: str,
    env: str,
    branch: str | None,
    changed: bool,
    *,
    rewind: SyncRewind | None = None,
    segment: Segment = Segment.WHOLE,
) -> None:
    result = _run_or_fail(project, pipeline, env, branch, changed, rewind=rewind, segment=segment)
    _print_result(result)
    if not result.succeeded:
        raise typer.Exit(1)


def _run_or_fail(
    project: Path,
    pipeline: str,
    env: str,
    branch: str | None,
    changed: bool,
    *,
    rewind: SyncRewind | None = None,
    segment: Segment = Segment.WHOLE,
) -> RunResult:
    try:
        return run_project(
            project, pipeline, env, branch, changed=changed, rewind=rewind, segment=segment
        )
    except RUN_ERRORS as error:
        fail(*error_lines(error))
    except Exception as error:
        # Only the type: an unexpected error was never redacted and may hold a secret.
        fail(f"unexpected {type(error).__name__} while running {pipeline}")


def _print_result(result: RunResult) -> None:
    for line in result_output(result):
        typer.echo(line.text, err=line.err)


def run_project(
    project: Path,
    pipeline: str,
    environment: str,
    branch: str | None = None,
    *,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
    heavy_slot_wait: float = HEAVY_SLOT_WAIT,
    changed: bool = False,
    rewind: SyncRewind | None = None,
    opener: Opener = Opener.PERSON,
    run_log_written: Callable[[str], None] = lambda _: None,
    segment: Segment = Segment.WHOLE,
) -> RunResult:
    """Run a Pipeline, waiting up to `lock_timeout` seconds for its Warehouse lock and up to
    `heavy_slot_wait` for the Heavy Read Slot when a Sync Step reads a heavy table.

    With `changed`, a stage or prod run reruns only from the Pipeline's first changed Step.
    With `rewind`, that one Incremental table reloads from the rewind's start (a backfill).
    Writes one Run Log holding what `adops run` prints for it, unless the Environment or
    Pipeline name cannot safely name a Run Log file. A stage or prod run also sends its
    telemetry when the Project sets an OTLP endpoint. An Assistant `opener` sees only its own
    Environment's Secret References: stage's for a Branch, otherwise the run's Environment.
    `run_log_written` gets the name of the Run Log the run wrote, if it wrote one.
    A `segment` other than WHOLE runs only the Steps before, or from, the first Transform.
    """
    return run_and_record(
        run_context(
            project,
            build_orchestrator(project),
            lock_timeout,
            environ_scope=_process_environ(project),
            run_log=ProjectRunLog(project),
            heavy_slot_wait=heavy_slot_wait,
        ),
        pipeline,
        environment,
        branch,
        changed=changed,
        rewind=rewind,
        opener=opener,
        segment=segment,
        run_log_written=run_log_written,
    )


def _process_environ(project: Path) -> EnvironScope:
    """os.environ for the run's dbt and Dagster: the shell's, the Project's Dagster settings,
    and, for an Assistant's run, only its own Environment's Secret References."""

    def scope(own_environment: str | None) -> AbstractContextManager[None]:
        environ = {**os.environ, **_dagster_environ(project)}
        return _scoped_environ(_own_env(project, own_environment, environ))

    return scope


def _keep_environ(own_environment: str | None) -> AbstractContextManager[None]:
    return nullcontext()


def _own_env(project: Path, own_environment: str | None, env: dict[str, str]) -> dict[str, str]:
    """`env` as an Assistant run in `own_environment` may see it; None leaves it whole."""
    if own_environment is None:
        return env
    settings = load_project_settings(read_settings(project))
    return own_environment_env(settings, own_environment, env)


def _secret_values(project: Path) -> list[str]:
    """Best effort: when adops.yaml or .env cannot be read, the text is already redacted."""
    try:
        return project_secrets.project_secret_values(project)
    except (*RUN_ERRORS, OSError, ValueError):
        return []


def _dagster_environ(project: Path) -> dict[str, str]:
    if not (project / DAGSTER_FILE).is_file():
        return {}
    # Dagster resolves dagster.yaml's `env:` values from the process environment.
    return {
        **project_env(project),
        "DAGSTER_HOME": str(project),
        "ADOPS_COMPUTE_LOG_DIR": str(project / COMPUTE_LOG_DIR),
    }


def run_context(
    project: Path,
    orchestrator: Orchestrator,
    lock_timeout: float,
    *,
    environ_scope: EnvironScope = _keep_environ,
    run_log: RunLogWriter | None = None,
    heavy_slot_wait: float = HEAVY_SLOT_WAIT,
) -> RunContext:
    return RunContext(
        source=ProjectFolder(project),
        open_warehouse=_warehouse_opener(project),
        clock=build_clock(),
        orchestrator=orchestrator,
        notice=typer.echo,
        lock_timeout=lock_timeout,
        environ_scope=environ_scope,
        result_lines=result_lines,
        error_lines=error_lines,
        known_errors=RUN_ERRORS,
        run_log=run_log,
        telemetry_for=lambda environment: build_otel_export(project_env(project), environment),
        telemetry_timeout=OTEL_TIMEOUT_SECONDS,
        heavy_slot=build_heavy_read_slot(project, project_env(project)),
        heavy_slot_timeout=heavy_slot_wait,
        free_space=DiskSpace(project),
    )


def _warehouse_opener(project: Path) -> OpenWarehouse:
    def open_warehouse(
        settings: ProjectSettings,
        environment: str,
        branch: str | None,
        opener: Opener,
        env: Mapping[str, str],
    ) -> EnvironmentWarehouse:
        return build_environment_warehouse(project, settings, environment, branch, opener, env=env)

    return open_warehouse


class ProjectFolder:
    """The Project as files in a folder, read when asked."""

    def __init__(self, project: Path) -> None:
        self._project = project

    def settings_text(self) -> str:
        return read_settings(self._project)

    def pipeline_stems(self) -> list[str]:
        return [path.stem for path in pipeline_files(self._project)]

    def pipeline_text(self, stem: str) -> str:
        return _read(self._project, PIPELINES_DIR / f"{stem}.yaml")

    def accepted_records(self) -> tuple[AcceptedChangeRecord, ...]:
        return load_project_records(self._project)

    def env(self) -> dict[str, str]:
        return project_env(self._project)

    def secret_values(self) -> list[str]:
        return _secret_values(self._project)


class ProjectRunLog:
    """Run Logs under the Project's .adops/logs/, written by the writer in use at write time."""

    def __init__(self, project: Path) -> None:
        self._project = project

    def write(self, environment: str, pipeline: str, timestamp: datetime, text: str) -> str | None:
        written = build_run_log_writer()(self._project, environment, pipeline, timestamp, text)
        return written.name if written is not None and written.is_file() else None


def resolve_environment_warehouse(
    settings: Environment, env: Mapping[str, str]
) -> ResolvedWarehouse:
    secrets = resolve_secret_references(env, secret_references(settings.warehouse, ()))
    return resolve_warehouse(settings.warehouse, secrets)


def read_project_files(project: Path, pipeline: str) -> tuple[str, str]:
    """adops.yaml and the Pipeline file, as text."""
    folder = ProjectFolder(project)
    return folder.settings_text(), folder.pipeline_text(pipeline)


def read_settings(project: Path) -> str:
    return _read(project, SETTINGS_FILE)


def project_env(project: Path) -> dict[str, str]:
    """The Project's .env merged under the process environment, which wins."""
    dotenv = {k: v for k, v in dotenv_values(project / DOTENV_FILE).items() if v is not None}
    return {**dotenv, **os.environ}


def _read(project: Path, relative: Path) -> str:
    try:
        return (project / relative).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ProjectFileError(f"{relative}: file not found") from None


@contextmanager
def _scoped_environ(environ: Mapping[str, str]) -> Iterator[None]:
    """os.environ is exactly `environ` inside, and back as it was after."""
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


class OutputLine(NamedTuple):
    text: str
    err: bool = False


def result_lines(result: RunResult) -> list[str]:
    """What `adops run` prints for a finished run, stdout and stderr in print order."""
    return [line.text for line in result_output(result)]


def result_output(result: RunResult) -> list[OutputLine]:
    lines: list[OutputLine] = []
    for step in result.steps:
        rows = ", ".join(f"{table} {count} rows" for table, count in step.rows_loaded.items())
        if step.status is StepStatus.DEFERRED:
            lines.append(OutputLine(f"step {step.name}: deferred to stage"))
            continue
        if step.status is StepStatus.UNCHANGED:
            lines.append(OutputLine(f"step {step.name}: unchanged in {result.environment}"))
            continue
        if step.status is StepStatus.PASSED_EARLIER:
            lines.append(OutputLine(f"step {step.name}: passed in an earlier try"))
            continue
        status = f"step {step.name}: {step.status}" + (f" — {rows}" if rows else "")
        lines.append(OutputLine(status))
        lines += (OutputLine(f"  {note}") for note in step.notes)
        lines += (
            OutputLine(f"  check {check.table} {check.check}: {check.status}")
            for check in step.checks
        )
        if step.preview is not None:
            lines += (OutputLine(text) for text in _preview_lines(step.preview))
        if step.error:
            lines.append(OutputLine(f"  {step.error}", err=True))
    lines += (OutputLine(problem, err=True) for problem in result.problems)
    lines += _summary_lines(result)
    return lines


def _summary_lines(result: RunResult) -> list[OutputLine]:
    pipeline, environment = result.pipeline, result.environment
    if not result.succeeded:
        return [OutputLine(f"Pipeline {pipeline} failed in Environment {environment}.", err=True)]
    lines = []
    # Only a Branch run defers Steps to stage.
    if all(step.status is StepStatus.DEFERRED for step in result.steps):
        unchanged = f"Nothing changed since stage's last run; {environment} uses stage."
        lines.append(OutputLine(unchanged))
    if all(step.status is StepStatus.UNCHANGED for step in result.steps):
        lines.append(OutputLine(f"Pipeline {pipeline} unchanged, nothing rerun in {environment}."))
    lines.append(OutputLine(f"Pipeline {pipeline} passed in Environment {environment}."))
    return lines


def _preview_lines(preview: ReverseSyncPreview) -> list[str]:
    if preview.written:
        counts = [f"inserted {preview.inserts}", f"updated {preview.updates}"]
        deleted = f"deleted {preview.deletes}"
    else:
        counts = [f"would insert {preview.inserts}", f"would update {preview.updates}"]
        deleted = f"would delete {preview.deletes}"
    counts.append(f"kept {preview.kept} (absent from dbt result)" if preview.kept else deleted)
    lines = [f"  {'wrote' if preview.written else 'Preview'}: {', '.join(counts)}"]
    sample = preview.sample
    lines += _sample_key_lines("insert", sample.inserts)
    if sample.updates:
        changes = (f"{key} ({', '.join(columns)})" for key, columns in sample.updates)
        lines.append(f"  sample update keys: {'; '.join(changes)}")
    lines += _sample_key_lines("delete", sample.deletes)
    lines += _sample_key_lines("kept", sample.kept)
    return lines


def _sample_key_lines(kind: str, keys: tuple[object, ...]) -> list[str]:
    return [f"  sample {kind} keys: {', '.join(str(key) for key in keys)}"] if keys else []


def fail(*lines: str) -> NoReturn:
    for line in lines:
        typer.echo(line, err=True)
    raise typer.Exit(1)
