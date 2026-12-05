import os
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, NamedTuple, NoReturn

import typer
from dotenv import dotenv_values
from opentelemetry.util.re import parse_env_headers

from adops.application.ports import (
    Clock,
    DeployStateStore,
    Orchestrator,
    ProjectFiles,
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedWarehouse,
    ReverseSync,
    ReverseSyncPreview,
    ReverseSyncRead,
    RunResult,
    RunTelemetry,
    SchemaSnapshotStore,
    StepFingerprintStore,
    StepReport,
    StepStatus,
    Sync,
    Transform,
    TransformResult,
    WarehouseBusy,
    WarehouseLocked,
    WarehouseUnreachable,
)
from adops.application.run_pipeline import (
    DeployRun,
    Segment,
    StepFingerprinting,
    WarehouseUnreachableError,
    current_fingerprints,
    pick_environment,
    plan_branch_run,
    run_pipeline,
    stage_branch_name,
    stage_environment,
)
from adops.application.secrets import (
    MissingSecretError,
    own_environment_env,
    redact_secret_values,
    resolve_secret_references,
    resolve_warehouse,
    secret_references,
)
from adops.domain.accepted_change_record import AcceptedChangeRecord, load_accepted_record
from adops.domain.branch_environment import (
    FINGERPRINT_ENVIRONMENTS,
    STAGE,
    SchemaLayout,
    read_layout,
)
from adops.domain.deploy_rerun import (
    DeployPlan,
    DeployPlanKind,
    DeployState,
    plan_deploy,
    settings_marker,
)
from adops.domain.environment import Environment
from adops.domain.errors import PipelineValidationError
from adops.domain.loader import load_pipeline, load_project_settings
from adops.domain.pipeline import Pipeline
from adops.domain.pipeline_dependency import (
    RunGroup,
    SourceTable,
    dbt_source_reads,
    first_transform_index,
    run_all_order,
    synced_tables,
)
from adops.domain.reverse_sync import ReverseSyncStep
from adops.domain.reverse_sync_diff import Diff
from adops.domain.run_log import is_plain_name
from adops.domain.transform import TransformStep
from adops.domain.warehouse_identity import warehouse_identity
from adops.infrastructure.clock import SystemClock
from adops.infrastructure.dagster_orchestrator import DagsterOrchestrator, JobCompileError
from adops.infrastructure.dbt_transform import DbtTransform, LockedTransform
from adops.infrastructure.deploy_state_store import WarehouseDeployStateStore
from adops.infrastructure.dlt_state_folder import ensure_warehouse_identity
from adops.infrastructure.dlt_sync import CursorRewind, DltSync, local_state_dir
from adops.infrastructure.load_history_store import WarehouseLoadHistoryStore
from adops.infrastructure.otel_export import OtlpRunTelemetry
from adops.infrastructure.postgres_reverse_sync import PostgresReverseSync
from adops.infrastructure.run_log_store import write_run_log
from adops.infrastructure.schema_snapshot_store import WarehouseSnapshotStore
from adops.infrastructure.step_fingerprint_store import ProjectTree, WarehouseFingerprintStore
from adops.infrastructure.warehouse_lock import (
    DEFAULT_LOCK_TIMEOUT,
    dbt_lock,
    warehouse_lock,
    warehouse_lock_file,
)
from adops.infrastructure.warehouse_schemas import WarehouseSchemaAdmin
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


class ProjectFileError(Exception):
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


def build_sync(
    project: Path,
    pipeline: str,
    environment: str,
    kind: str,
    *,
    layout: SchemaLayout = DEFAULT_LAYOUT,
    rewind: CursorRewind | None = None,
) -> Sync:
    return DltSync(
        project,
        pipeline,
        environment=environment,
        warehouse_kind=kind,
        layout=layout,
        rewind=rewind,
    )


def build_snapshot_store(
    project: Path,
    environment: str,
    kind: str,
    *,
    layout: SchemaLayout = DEFAULT_LAYOUT,
    read_only: bool = False,
) -> SchemaSnapshotStore:
    return WarehouseSnapshotStore(
        project, kind, environment=environment, layout=layout, read_only=read_only
    )


def build_clock() -> Clock:
    return SystemClock()


RunLogWriter = Callable[[Path, str, str, datetime, str], Path | None]


def build_run_log_writer() -> RunLogWriter:
    return write_run_log


def build_orchestrator(project: Path) -> Orchestrator:
    return DagsterOrchestrator(release=project)


def build_transform(
    project: Path,
    kind: str,
    *,
    target_schema: str = DEFAULT_LAYOUT.analytics,
    raw_schemas: Mapping[str, str] | None = None,
    environment: str = "",
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
    assistant_run: bool = False,
) -> Transform:
    """The dbt Transform; on Postgres it holds the dbt Lock, waiting up to `lock_timeout`.

    DuckDB needs no dbt Lock: its Warehouse lock already lets one run at a time in. An
    `assistant_run` on DuckDB runs dbt with External Access off.
    """
    transform = DbtTransform(
        project,
        warehouse_kind=kind,
        target_schema=target_schema,
        raw_schemas=raw_schemas or {},
        assistant_run=assistant_run,
    )
    if kind != "postgres":
        return transform
    return LockedTransform(transform, environment=environment, timeout=lock_timeout)


def build_reverse_sync(
    project: Path,
    environment: str,
    kind: str,
    *,
    analytics_schema: str = DEFAULT_LAYOUT.analytics,
) -> ReverseSync:
    return PostgresReverseSync(
        project, environment=environment, warehouse_kind=kind, analytics_schema=analytics_schema
    )


def build_fingerprint_store(
    project: Path, environment: str, kind: str, warehouse: ResolvedWarehouse
) -> StepFingerprintStore:
    return WarehouseFingerprintStore(project, kind, warehouse, environment=environment)


def build_deploy_state_store(
    project: Path, environment: str, kind: str, warehouse: ResolvedWarehouse
) -> DeployStateStore:
    return WarehouseDeployStateStore(project, kind, warehouse, environment=environment)


def build_load_history_store(
    project: Path, environment: str, kind: str, warehouse: ResolvedWarehouse
) -> WarehouseLoadHistoryStore:
    return WarehouseLoadHistoryStore(project, kind, warehouse, environment=environment)


def build_otel_export(env: Mapping[str, str], environment: str) -> OtlpRunTelemetry | None:
    """An OTLP exporter for a stage or prod run, only when the endpoint variable is set."""
    endpoint = env.get(OTEL_ENDPOINT_VARIABLE, "").strip()
    if not endpoint or environment not in FINGERPRINT_ENVIRONMENTS:
        return None
    headers = parse_env_headers(env.get(OTEL_HEADERS_VARIABLE, ""), liberal=True)
    return OtlpRunTelemetry.to_endpoint(endpoint, headers, timeout_seconds=OTEL_TIMEOUT_SECONDS)


def build_project_files(project: Path) -> ProjectFiles:
    return ProjectTree(project)


def build_warehouse_lock(
    warehouse: ResolvedWarehouse,
    project: Path,
    environment: str,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
    pipeline: str | None = None,
) -> AbstractContextManager[None]:
    return warehouse_lock(warehouse, project, environment, timeout, pipeline=pipeline)


@contextmanager
def read_only_warehouse_lock(
    warehouse: ResolvedWarehouse, project: Path, environment: str
) -> Iterator[None]:
    """Try a DuckDB Warehouse's lock once around a read; WarehouseBusy if a run holds it.

    With no lock file no adops run has held the lock, so the read neither takes nor creates one.
    """
    if not isinstance(warehouse, ResolvedDuckDb) or not (
        warehouse_lock_file(project, warehouse.path).exists()
    ):
        yield
        return
    with ExitStack() as held:
        try:
            held.enter_context(build_warehouse_lock(warehouse, project, environment, timeout=0))
        except WarehouseLocked:
            raise WarehouseBusy() from None
        yield


def build_dbt_lock(warehouse: ResolvedWarehouse, environment: str) -> AbstractContextManager[None]:
    return dbt_lock(warehouse, 0, environment=environment)


@dataclass(frozen=True)
class StepTransforms:
    """One Transform per Step, because each Step of a Branch run reads its own raw schemas."""

    by_step: Mapping[str, Transform]

    def run(self, step: TransformStep, warehouse: ResolvedWarehouse) -> TransformResult:
        return self.by_step[step.name].run(step, warehouse)


@dataclass(frozen=True)
class StepReverseSyncs:
    """One Reverse Sync per Step, because each Step of a Branch run reads its own analytics."""

    by_step: Mapping[str, ReverseSync]

    def read(
        self, step: ReverseSyncStep, warehouse: ResolvedWarehouse, target: ResolvedConnection
    ) -> ReverseSyncRead:
        return self.by_step[step.name].read(step, warehouse, target)

    def apply(self, step: ReverseSyncStep, target: ResolvedConnection, diff: Diff) -> None:
        self.by_step[step.name].apply(step, target, diff)


def warehouse_kind(settings_text: str, environment: str) -> str:
    """The Warehouse type of the chosen Environment, so adapters are built for that kind."""
    settings = load_project_settings(settings_text)
    return pick_environment(settings.environments, environment).warehouse.type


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
        pipelines = _pipelines_by_stem(root)
        if not pipelines:
            fail(f"No Pipelines in {PIPELINES_DIR}/")
        for group in run_all_order(pipelines, _dbt_reads(root, pipelines)):
            _run_group(root, group, pipelines, env or "dev", branch, changed)
    elif pipeline is None:
        raise typer.BadParameter(
            "give a Pipeline name, or --all to run every Pipeline", param_hint="'PIPELINE'"
        )
    else:
        run_one(root, pipeline, env or "dev", branch, changed)
    if changed and env is not None:
        _save_settings_marker_or_fail(root, env)


def _pipelines_by_stem(project: Path) -> dict[str, Pipeline]:
    return {path.stem: _load_pipeline_file(project, path) for path in pipeline_files(project)}


def _load_pipeline_file(project: Path, path: Path) -> Pipeline:
    relative = _relative(project, path)
    try:
        return load_pipeline(_read(project, Path(relative)))
    except PipelineValidationError as error:
        fail(*(f"{relative}: {problem}" for problem in error.problems))


def _dbt_reads(project: Path, pipelines: Mapping[str, Pipeline]) -> dict[str, set[SourceTable]]:
    files = build_project_files(project)
    dbt_projects = {
        step.project
        for pipeline in pipelines.values()
        for step in pipeline.steps
        if isinstance(step, TransformStep)
    }
    return {name: dbt_source_reads(files.read_tree(name)) for name in sorted(dbt_projects)}


def _run_group(
    project: Path,
    group: RunGroup,
    pipelines: Mapping[str, Pipeline],
    env: str,
    branch: str | None,
    changed: bool,
) -> None:
    """A cycle loads every member before any member builds, each part its own locked run."""
    if not group.loads_first:
        for stem in group.stems:
            run_one(project, stem, env, branch, changed)
        return
    for stem in group.stems:
        if first_transform_index(pipelines[stem]) != 0:
            run_one(project, stem, env, branch, changed, segment=Segment.LOADS)
    for stem in group.stems:
        run_one(project, stem, env, branch, changed, segment=Segment.BUILDS)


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
        save_settings_marker(project, environment)
    except RUN_ERRORS as error:
        fail(*error_lines(error))
    except Exception as error:
        # Only the type: the store's error text may hold a Warehouse secret.
        fail(
            f"Settings Marker not saved in {environment}: deploy state store: "
            f"{type(error).__name__}; the next deploy reruns every Pipeline in full"
        )


def save_settings_marker(
    project: Path, environment: str, *, lock_timeout: float = DEFAULT_LOCK_TIMEOUT
) -> None:
    settings = load_project_settings(read_settings(project))
    chosen = pick_environment(settings.environments, environment)
    warehouse = resolve_environment_warehouse(chosen, project_env(project))
    store = build_deploy_state_store(project, environment, chosen.warehouse.type, warehouse)
    # No Pipeline: the marker covers every Pipeline, so it waits for every run.
    with build_warehouse_lock(warehouse, project, environment, lock_timeout):
        store.save_marker(settings_marker(settings, environment))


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
    rewind: CursorRewind | None = None,
    segment: Segment = Segment.WHOLE,
) -> None:
    try:
        result = run_project(
            project, pipeline, env, branch, changed=changed, rewind=rewind, segment=segment
        )
    except RUN_ERRORS as error:
        fail(*error_lines(error))
    except Exception as error:
        # Only the type: an unexpected error was never redacted and may hold a secret.
        fail(f"unexpected {type(error).__name__} while running {pipeline}")
    for line in result_output(result):
        typer.echo(line.text, err=line.err)
    if not result.succeeded:
        raise typer.Exit(1)


def run_project(
    project: Path,
    pipeline: str,
    environment: str,
    branch: str | None = None,
    *,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
    changed: bool = False,
    rewind: CursorRewind | None = None,
    assistant_run: bool = False,
    run_log_written: Callable[[str], None] = lambda _: None,
    segment: Segment = Segment.WHOLE,
) -> RunResult:
    """Run a Pipeline, waiting up to `lock_timeout` seconds for its Warehouse lock.

    With `changed`, a stage or prod run reruns only from the Pipeline's first changed Step.
    With `rewind`, that one Incremental table reloads from the rewind's start (a backfill).
    Writes one Run Log holding what `adops run` prints for it, unless the Environment or
    Pipeline name cannot safely name a Run Log file. A stage or prod run also sends its
    telemetry when the Project sets an OTLP endpoint. An `assistant_run` sees only its own
    Environment's Secret References: stage's for a Branch, otherwise the run's Environment.
    `run_log_written` gets the name of the Run Log the run wrote, if it wrote one.
    A `segment` other than WHOLE runs only the Steps before, or from, the first Transform.
    """
    telemetry = None if branch is not None else build_otel_export(project_env(project), environment)
    try:
        result = _run_and_log(
            project,
            pipeline,
            environment,
            branch,
            lock_timeout,
            changed,
            telemetry,
            rewind,
            assistant_run,
            run_log_written,
            segment,
        )
    except Exception:
        _shut_down(telemetry)
        raise
    export_run_lines(project, result, telemetry)
    return result


def _run_and_log(
    project: Path,
    pipeline: str,
    environment: str,
    branch: str | None,
    lock_timeout: float,
    changed: bool,
    telemetry: RunTelemetry | None,
    rewind: CursorRewind | None,
    assistant_run: bool,
    run_log_written: Callable[[str], None],
    segment: Segment,
) -> RunResult:
    try:
        result = _run_project(
            project,
            pipeline,
            environment,
            branch,
            lock_timeout,
            changed,
            telemetry,
            rewind,
            assistant_run,
            segment,
        )
    except RUN_ERRORS as error:
        # A Run Log problem never changes the run's outcome.
        with suppress(Exception):
            _report_run_log(
                run_log_written, _log_failure(project, pipeline, environment, branch, error)
            )
        raise
    with suppress(Exception):
        _report_run_log(
            run_log_written,
            _write_run_log(project, result.environment, result.pipeline, result_lines(result)),
        )
    return result


def _report_run_log(run_log_written: Callable[[str], None], name: str | None) -> None:
    if name is not None:
        run_log_written(name)


def _run_project(
    project: Path,
    pipeline: str,
    environment: str,
    branch: str | None,
    lock_timeout: float,
    changed: bool,
    telemetry: RunTelemetry | None,
    rewind: CursorRewind | None,
    assistant_run: bool,
    segment: Segment,
) -> RunResult:
    own_environment = (environment if branch is None else STAGE) if assistant_run else None
    environ = {**os.environ, **_dagster_environ(project)}
    with _scoped_environ(_own_env(project, own_environment, environ)):
        if branch is None:
            return run_in_environment(
                project,
                pipeline,
                environment,
                build_orchestrator(project),
                lock_timeout=lock_timeout,
                changed=changed,
                telemetry=telemetry,
                rewind=rewind,
                assistant_run=assistant_run,
                segment=segment,
            )
        settings_text, pipeline_text = read_project_files(project, pipeline)
        return _run_branch(
            project,
            pipeline,
            branch,
            settings_text,
            pipeline_text,
            _own_env(project, own_environment, project_env(project)),
            lock_timeout,
            assistant_run=assistant_run,
            segment=segment,
        )


def _own_env(project: Path, own_environment: str | None, env: dict[str, str]) -> dict[str, str]:
    """`env` as an Assistant run in `own_environment` may see it; None leaves it whole."""
    if own_environment is None:
        return env
    settings = load_project_settings(read_settings(project))
    return own_environment_env(settings, own_environment, env)


def _log_failure(
    project: Path, pipeline: str, environment: str, branch: str | None, error: Exception
) -> str | None:
    name = run_environment_name(project, environment, branch)
    if name is None or not is_plain_name(pipeline):
        return None
    return _write_run_log(project, name, pipeline, error_lines(error))


def run_environment_name(project: Path, environment: str, branch: str | None) -> str | None:
    """The Environment a run uses, or None when it cannot be named safely."""
    if branch is None:
        return environment if is_plain_name(environment) else None
    try:
        stage = stage_environment(load_project_settings(read_settings(project)).environments)
        return stage_branch_name(stage, branch)
    except RUN_ERRORS:
        return None


def _write_run_log(
    project: Path, environment: str, pipeline: str, lines: Sequence[str]
) -> str | None:
    """The written Run Log's name; None when it was not written or is already pruned."""
    text = redact_secret_values("".join(f"{line}\n" for line in lines), _secret_values(project))
    written = build_run_log_writer()(project, environment, pipeline, build_clock().now(), text)
    return written.name if written is not None and written.is_file() else None


def export_run_lines(project: Path, result: RunResult, telemetry: OtlpRunTelemetry | None) -> None:
    """Send a recorded run's masked result lines with its run_id, then flush and stop.

    A run without a run_id recorded no loads (dev, Branch, never started), so it sends none.
    Every exporter error is swallowed: a down collector only means missing data.
    """
    if telemetry is None:
        return
    if result.run_id is not None:
        with suppress(Exception):
            telemetry.export_result_lines(
                result.run_id,
                result.pipeline,
                result.environment,
                result_lines(result),
                _secret_values(project),
            )
    _shut_down(telemetry)


def _shut_down(telemetry: OtlpRunTelemetry | None) -> None:
    if telemetry is not None:
        with suppress(Exception):
            telemetry.shutdown(OTEL_TIMEOUT_SECONDS)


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


def run_in_environment(
    project: Path,
    pipeline: str,
    environment: str,
    orchestrator: Orchestrator,
    *,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
    changed: bool = False,
    telemetry: RunTelemetry | None = None,
    resume_from: str | None = None,
    rewind: CursorRewind | None = None,
    assistant_run: bool = False,
    segment: Segment = Segment.WHOLE,
) -> RunResult:
    """Run a Pipeline in a named Environment, holding its Warehouse lock for the whole run.

    With `changed`, the Deploy Plan is made inside the lock, from the Environment's saved
    fingerprints and Deploy State. The Project files and .env are read at call time.
    `telemetry` gets the Load Records the run writes. `resume_from` starts at that Step.
    `rewind` reloads one Incremental table from its start. An `assistant_run` sees only the
    Environment's own Secret References. `segment` picks the Steps before, or from, the first
    Transform.
    """
    settings_text, pipeline_text = read_project_files(project, pipeline)
    settings = load_project_settings(settings_text)
    env = project_env(project)
    if assistant_run:
        env = own_environment_env(settings, environment, env)
    chosen = pick_environment(settings.environments, environment)
    kind = chosen.warehouse.type
    warehouse = resolve_environment_warehouse(chosen, env)

    def run() -> RunResult:
        loaded_by = load_pipeline(pipeline_text)
        try:
            check_state_folder(
                project,
                environment,
                chosen,
                tables_absent=raw_tables_absent(project, chosen, warehouse, loaded_by),
            )
        except WarehouseUnreachable:
            return _warehouse_unreachable(pipeline_text, environment)
        records = load_project_records(project)
        fingerprinting = _fingerprinting(project, environment, kind, warehouse)
        deploy = None
        if changed:
            store = build_deploy_state_store(project, environment, kind, warehouse)
            name = load_pipeline(pipeline_text).name
            try:
                state, saved = store.load(), fingerprinting.store.load(name)
            except Exception as error:
                return _deploy_state_unreadable(pipeline_text, environment, error)
            deploy = _deploy_run(
                store,
                state,
                saved,
                settings_text,
                pipeline_text,
                environment,
                fingerprinting,
                records,
            )
        history = build_load_history_store(project, environment, kind, warehouse)
        return run_pipeline(
            pipeline_text,
            settings_text,
            environment,
            env,
            _run_sync(project, pipeline, environment, kind, rewind),
            build_snapshot_store(project, environment, kind),
            build_clock(),
            orchestrator,
            build_transform(
                project,
                kind,
                environment=environment,
                lock_timeout=lock_timeout,
                assistant_run=assistant_run,
            ),
            build_reverse_sync(project, environment, kind),
            fingerprinting,
            records=records,
            deploy=deploy,
            load_history=history,
            telemetry=telemetry,
            resume_from=resume_from,
            segment=segment,
            load_baseline=history if environment in FINGERPRINT_ENVIRONMENTS else None,
            backfill_table=None if rewind is None else rewind.table,
        )

    return _holding_lock(
        project, environment, warehouse, pipeline_text, environment, run, lock_timeout
    )


def check_state_folder(
    project: Path,
    state_environment: str,
    warehouse_owner: Environment,
    *,
    tables_absent: Callable[[], bool] | None = None,
) -> None:
    """Start the dlt State Folder afresh, keeping the old one, when its Warehouse changed.

    An unstamped folder counts as changed only when `tables_absent` is given and says so.
    """
    state_dir = local_state_dir(project, state_environment)
    moved = ensure_warehouse_identity(
        state_dir, warehouse_identity(warehouse_owner.warehouse), tables_absent=tables_absent
    )
    if moved is not None:
        kept = moved.relative_to(project)
        typer.echo(
            f"Warehouse changed for {state_environment}: old dlt state kept at {kept}; "
            "starting fresh"
        )


def raw_tables_absent(
    project: Path, owner: Environment, warehouse: ResolvedWarehouse, pipeline: Pipeline
) -> Callable[[], bool]:
    """Whether the Warehouse has none of the raw tables the Pipeline's Sync Steps load."""
    schemas = WarehouseSchemaAdmin(
        project, owner.warehouse.type, warehouse_identity(owner.warehouse)
    )
    return lambda: schemas.none_exist(warehouse, synced_tables(pipeline))


def _run_sync(
    project: Path, pipeline: str, environment: str, kind: str, rewind: CursorRewind | None
) -> Sync:
    if rewind is None:
        return build_sync(project, pipeline, environment, kind)
    return build_sync(project, pipeline, environment, kind, rewind=rewind)


def _deploy_run(
    store: DeployStateStore,
    state: DeployState,
    saved_fingerprints: Mapping[str, str],
    settings_text: str,
    pipeline_text: str,
    environment: str,
    fingerprinting: StepFingerprinting,
    records: Sequence[AcceptedChangeRecord],
) -> DeployRun:
    pipeline = load_pipeline(pipeline_text)
    marker = settings_marker(load_project_settings(settings_text), environment)
    unseen = [
        record.id
        for record in records
        if record.pipeline == pipeline.name and record.id not in state.seen_record_ids
    ]
    plan = plan_deploy(
        pipeline,
        current_fingerprints(pipeline.steps, fingerprinting.files),
        saved_fingerprints,
        marker != state.settings_marker,
        unseen,
    )
    return DeployRun(_start_index(plan), store)


def _start_index(plan: DeployPlan) -> int | None:
    if plan.kind is DeployPlanKind.FULL:
        return 0
    return plan.start_index


def _deploy_state_unreadable(pipeline_text: str, environment: str, error: Exception) -> RunResult:
    # Only the type: the store's error text may hold a Warehouse secret.
    return _first_step_failed(
        pipeline_text,
        environment,
        lambda step: f"Step {step}: deploy state store: {type(error).__name__}",
        retryable=False,
    )


def _run_branch(
    project: Path,
    pipeline: str,
    branch: str,
    settings_text: str,
    pipeline_text: str,
    env: Mapping[str, str],
    lock_timeout: float,
    *,
    assistant_run: bool = False,
    segment: Segment = Segment.WHOLE,
) -> RunResult:
    stage = stage_environment(load_project_settings(settings_text).environments)
    name = stage_branch_name(stage, branch)
    warehouse = resolve_environment_warehouse(stage, env)

    def run() -> RunResult:
        # A Branch's dlt State Folder holds state for stage's Warehouse.
        check_state_folder(project, name, stage)
        return _run_branch_locked(
            project,
            pipeline,
            name,
            stage,
            warehouse,
            settings_text,
            pipeline_text,
            env,
            lock_timeout,
            assistant_run=assistant_run,
            segment=segment,
        )

    # A Branch Environment lives in stage's Warehouse, so it shares stage's lock.
    return _holding_lock(project, STAGE, warehouse, pipeline_text, name, run, lock_timeout)


def _run_branch_locked(
    project: Path,
    pipeline: str,
    name: str,
    stage: Environment,
    warehouse: ResolvedWarehouse,
    settings_text: str,
    pipeline_text: str,
    env: Mapping[str, str],
    lock_timeout: float,
    *,
    assistant_run: bool = False,
    segment: Segment = Segment.WHOLE,
) -> RunResult:
    kind = stage.warehouse.type
    fingerprinting = _fingerprinting(project, STAGE, kind, warehouse)
    plan = plan_branch_run(pipeline_text, name, fingerprinting)
    layout = SchemaLayout.for_branch(name)
    steps = load_pipeline(pipeline_text).steps
    reads = {} if plan.first_changed is None else read_layout(layout, plan.first_changed, steps)
    transforms: dict[str, Transform] = {}
    reverse_syncs: dict[str, ReverseSync] = {}
    for step in steps:
        if step.name not in reads:
            continue
        if isinstance(step, TransformStep):
            transforms[step.name] = build_transform(
                project,
                kind,
                target_schema=layout.analytics,
                raw_schemas=reads[step.name].raw,
                environment=STAGE,
                lock_timeout=lock_timeout,
                assistant_run=assistant_run,
            )
        elif isinstance(step, ReverseSyncStep):
            reverse_syncs[step.name] = build_reverse_sync(
                project, name, kind, analytics_schema=reads[step.name].analytics
            )
    return run_pipeline(
        pipeline_text,
        settings_text,
        name,
        env,
        build_sync(project, pipeline, name, kind, layout=layout),
        build_snapshot_store(project, name, kind, layout=layout),
        build_clock(),
        build_orchestrator(project),
        StepTransforms(transforms),
        StepReverseSyncs(reverse_syncs),
        fingerprinting,
        plan,
        records=load_project_records(project),
        segment=segment,
    )


def _holding_lock(
    project: Path,
    lock_environment: str,
    warehouse: ResolvedWarehouse,
    pipeline_text: str,
    environment: str,
    run: Callable[[], RunResult],
    lock_timeout: float,
) -> RunResult:
    pipeline = load_pipeline(pipeline_text)
    with ExitStack() as stack:
        try:
            stack.enter_context(
                build_warehouse_lock(
                    warehouse, project, lock_environment, lock_timeout, pipeline.name
                )
            )
            if lock_timeout == 0:
                _refuse_busy_dbt_lock(pipeline, warehouse, lock_environment)
        except WarehouseUnreachable:
            return _warehouse_unreachable(pipeline_text, environment)
        return run()


def _refuse_busy_dbt_lock(
    pipeline: Pipeline, warehouse: ResolvedWarehouse, lock_environment: str
) -> None:
    """A run that does not wait finds a busy dbt Lock before it loads any data.

    The lock is released at once; the run's own Transform Step takes it again.
    """
    has_transform = any(isinstance(step, TransformStep) for step in pipeline.steps)
    if has_transform and isinstance(warehouse, ResolvedConnection):
        with build_dbt_lock(warehouse, lock_environment):
            pass


def _warehouse_unreachable(pipeline_text: str, environment: str) -> RunResult:
    """Reported as the first Step's failure, as a Sync would, so the Server retries it."""
    name = load_pipeline(pipeline_text).name
    return _first_step_failed(
        pipeline_text,
        environment,
        lambda step: str(WarehouseUnreachableError(name, step)),
        retryable=True,
    )


def _first_step_failed(
    pipeline_text: str, environment: str, error: Callable[[str], str], *, retryable: bool
) -> RunResult:
    pipeline = load_pipeline(pipeline_text)
    first, *rest = pipeline.steps
    failed = StepReport(first.name, StepStatus.FAILED, error=error(first.name), retryable=retryable)
    skipped = (StepReport(step.name, StepStatus.SKIPPED) for step in rest)
    return RunResult(pipeline.name, environment, (failed, *skipped))


def resolve_environment_warehouse(
    settings: Environment, env: Mapping[str, str]
) -> ResolvedWarehouse:
    secrets = resolve_secret_references(env, secret_references(settings.warehouse, ()))
    return resolve_warehouse(settings.warehouse, secrets)


def _fingerprinting(
    project: Path, environment: str, kind: str, warehouse: ResolvedWarehouse
) -> StepFingerprinting:
    return StepFingerprinting(
        build_fingerprint_store(project, environment, kind, warehouse),
        build_project_files(project),
    )


def read_project_files(project: Path, pipeline: str) -> tuple[str, str]:
    """adops.yaml and the Pipeline file, as text."""
    return read_settings(project), _read(project, PIPELINES_DIR / f"{pipeline}.yaml")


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
