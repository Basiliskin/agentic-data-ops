from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

import typer

from adops.domain.accepted_change_record import AcceptedChangeRecord, load_accepted_record
from adops.domain.document_shape import is_child_table
from adops.domain.environment import ProjectSettings
from adops.domain.errors import PipelineValidationError
from adops.domain.loader import (
    ensure_sources_defined,
    ensure_targets_defined,
    load_pipeline,
    load_project_settings,
)
from adops.domain.pii import unmarked_likely_pii, written_column_names
from adops.domain.pipeline import MONGODB_SOURCE_TYPE, Pipeline, SyncStep
from adops.domain.pipeline_dependency import synced_tables
from adops.domain.redaction import (
    RedactionRule,
    RedactSetting,
    UnknownRedactionRule,
    merge_rules,
    resolve,
)
from adops.domain.reverse_sync import ReverseSyncStep
from adops.domain.transform import TransformStep
from adops.infrastructure.pii_redact import check_rule
from adops.interface.project_pin import warn_about_pin
from adops.interface.run_command import ACCEPTED_RECORDS_DIR, accepted_record_files

SETTINGS_FILE = "adops.yaml"
PIPELINES_DIR = "pipelines"
DBT_PROJECT_FILE = "dbt_project.yml"
LIKELY_PII_WARNING = (
    "{file}: Step {step}, table {table}: {column} looks like personal data "
    "and has no pii: setting (drop, hash, keep or redact)"
)
BUILTIN_OVERRIDE_WARNING = (
    "{file}: pii_rules: {rule} replaces the Built-in Rule {rule} in every column that names it"
)


@dataclass(frozen=True)
class Report:
    problems: list[str]
    skipped: list[str]
    schedules: list[str]
    warnings: list[str] = field(default_factory=list)


def validate(
    pipeline: Annotated[
        str | None,
        typer.Argument(help="Pipeline name (pipelines/<name>.yaml). Default: every Pipeline."),
    ] = None,
    project: Annotated[Path, typer.Option(help="Project folder.")] = Path("."),
) -> None:
    """Check adops.yaml and Pipelines without connecting to anything.

    A column name written in the YAML that looks like personal data and has no pii: setting is
    printed to stderr as `Warning: ...`, and so is a pii_rules entry that replaces a Built-in
    Rule; warnings never change the exit code. Every Redaction Rule must pass its own match and
    no_match examples, and every redact column must name a rule that exists.

    Skipped Checks are listed as `table: check skipped — reason`, or `step: check skipped — reason`
    for a Reverse Sync Step. When everything is valid, each Pipeline's Schedule is listed as
    `pipeline: schedule (cron <cron>, <time zone>)` or `pipeline: no schedule`.
    """
    warn_about_pin(project)
    report = validate_project(project, pipeline)
    for line in report.skipped:
        typer.echo(line)
    for line in report.warnings:
        typer.echo(f"Warning: {line}", err=True)
    if report.problems:
        for line in report.problems:
            typer.echo(line, err=True)
        raise typer.Exit(1)
    for line in report.schedules:
        typer.echo(line)
    typer.echo("ok")


def validate_project(project: Path, pipeline: str | None) -> Report:
    report = Report(problems=[], skipped=[], schedules=[])
    settings = _load(project, Path(SETTINGS_FILE), load_project_settings, report)
    library = {} if settings is None else _rule_library(settings, report)
    pipelines: dict[str, Pipeline] = {}
    files: dict[str, Path] = {}
    unloadable: set[str] = set()
    for relative in _pipeline_files(project, pipeline):
        loaded = _load(project, relative, load_pipeline, report)
        if loaded is None:
            unloadable.add(relative.stem)
            continue
        if loaded.name in files:
            report.problems.append(
                f"{relative}: name {loaded.name} is also the name of {files[loaded.name]}"
            )
            continue
        _check_shared_tables(relative, loaded, pipelines.values(), report)
        files[loaded.name] = relative
        pipelines[loaded.name] = loaded
        if settings is not None:
            _check_connections(relative, loaded, settings, report)
            _check_redact_rules(relative, loaded, library, report)
            report.schedules.append(_schedule_line(loaded, settings.timezone))
        _check_dbt_projects(project, relative, loaded, report)
        report.skipped.extend(_skipped_checks(loaded))
        report.warnings.extend(_likely_pii_warnings(relative, loaded))
    _check_records(
        project, pipelines, _mongodb_sources(settings), _cross_checked(pipeline, unloadable), report
    )
    return report


def _check_shared_tables(
    relative: Path, pipeline: Pipeline, earlier: Iterable[Pipeline], report: Report
) -> None:
    """Two Pipelines that Sync one Source table would race on its raw table when run at once."""
    tables = synced_tables(pipeline)
    for other in earlier:
        report.problems.extend(
            f"{relative}: Pipelines {other.name} and {pipeline.name} both sync table {table} "
            f"from Source {source}"
            for source, table in sorted(tables & synced_tables(other))
        )


def _check_records(
    project: Path,
    pipelines: dict[str, Pipeline],
    mongodb_sources: frozenset[str],
    cross_checked: Callable[[str], bool],
    report: Report,
) -> None:
    """Check pipelines/accepted/ offline: parse every record, cross-check the ones picked.

    A record's id is its file name, so ids are unique by construction and need no check.
    """
    folder = Path(PIPELINES_DIR) / ACCEPTED_RECORDS_DIR
    report.problems.extend(
        f"{folder / path.name}: a record file must end in .yaml"
        for path in sorted((project / folder).glob("*.yml"))
    )
    for path in accepted_record_files(project):
        relative = folder / path.name
        record = _load(project, relative, _record_loader(path.stem), report)
        if record is not None and cross_checked(record.pipeline):
            report.problems.extend(
                f"{relative}: {problem}"
                for problem in _record_problems(
                    record, pipelines.get(record.pipeline), mongodb_sources
                )
            )


def _mongodb_sources(settings: ProjectSettings | None) -> frozenset[str]:
    if settings is None:
        return frozenset()
    return frozenset(
        name
        for environment in settings.environments.values()
        for name, source in environment.sources.items()
        if source.type == MONGODB_SOURCE_TYPE
    )


def _cross_checked(pipeline: str | None, unloadable: set[str]) -> Callable[[str], bool]:
    """A record of a Pipeline that failed to load is not cross-checked: its own error stands."""
    return lambda name: name not in unloadable and pipeline in (None, name)


def _record_loader(record_id: str) -> Callable[[str], AcceptedChangeRecord]:
    return lambda text: load_accepted_record(record_id, text)


def _record_problems(
    record: AcceptedChangeRecord, pipeline: Pipeline | None, mongodb_sources: frozenset[str]
) -> list[str]:
    if pipeline is None:
        return ["pipeline: no Pipeline with this name"]
    sync_steps = [step for step in pipeline.steps if isinstance(step, SyncStep)]
    synced = {table.name for step in sync_steps for table in step.tables}
    documents = {
        table.name for step in sync_steps if step.source in mongodb_sources for table in step.tables
    }
    if record.table not in synced and not any(
        is_child_table(record.table, table) for table in documents
    ):
        return ["table: no Sync Step of this Pipeline loads a table with this name"]
    return []


def _pipeline_files(project: Path, pipeline: str | None) -> list[Path]:
    if pipeline is not None:
        return [Path(PIPELINES_DIR) / f"{pipeline}.yaml"]
    return sorted(path.relative_to(project) for path in (project / PIPELINES_DIR).glob("*.yaml"))


def _load[T](project: Path, relative: Path, loader: Callable[[str], T], report: Report) -> T | None:
    try:
        text = (project / relative).read_text(encoding="utf-8")
    except FileNotFoundError:
        report.problems.append(f"{relative}: file not found")
        return None
    except UnicodeDecodeError:
        report.problems.append(f"{relative}: not UTF-8 text")
        return None
    try:
        return loader(text)
    except PipelineValidationError as error:
        report.problems.extend(f"{relative}: {problem}" for problem in error.problems)
        return None


def _check_connections(
    relative: Path, pipeline: Pipeline, settings: ProjectSettings, report: Report
) -> None:
    for name, environment in sorted(settings.environments.items()):
        for ensure_defined in (ensure_sources_defined, ensure_targets_defined):
            try:
                ensure_defined(pipeline, environment)
            except PipelineValidationError as error:
                report.problems.extend(
                    f"{relative}: {problem} (Environment {name})" for problem in error.problems
                )


def _rule_library(settings: ProjectSettings, report: Report) -> dict[str, RedactionRule]:
    """Built-in Rules are checked too: a pii_rules entry may have replaced one."""
    library, replaced = merge_rules(settings.pii_rules)
    for name, rule in library.items():
        report.problems.extend(
            f"{SETTINGS_FILE}: Redaction Rule {problem}" for problem in check_rule(name, rule)
        )
    report.warnings.extend(
        BUILTIN_OVERRIDE_WARNING.format(file=SETTINGS_FILE, rule=name) for name in sorted(replaced)
    )
    return library


def _check_redact_rules(
    relative: Path, pipeline: Pipeline, library: Mapping[str, RedactionRule], report: Report
) -> None:
    report.problems.extend(
        f"{relative}: Step {step.name}, table {table.name}: {column}: {unknown}"
        for step in pipeline.steps
        if isinstance(step, SyncStep)
        for table in step.tables
        for column, setting in (table.pii or {}).items()
        if isinstance(setting, RedactSetting)
        for unknown in _unknown_rules(setting, library)
    )


def _unknown_rules(
    setting: RedactSetting, library: Mapping[str, RedactionRule]
) -> list[UnknownRedactionRule]:
    unknown = []
    for name in setting.redact:
        try:
            resolve([name], library)
        except UnknownRedactionRule as error:
            unknown.append(error)
    return unknown


def _check_dbt_projects(project: Path, relative: Path, pipeline: Pipeline, report: Report) -> None:
    for step in pipeline.steps:
        if not isinstance(step, TransformStep):
            continue
        dbt_project_file = Path(step.project) / DBT_PROJECT_FILE
        if not (project / dbt_project_file).is_file():
            report.problems.append(
                f"{relative}: Step {step.name}: {dbt_project_file.as_posix()} not found"
            )


def _schedule_line(pipeline: Pipeline, timezone: str) -> str:
    return f"{pipeline.name}: {schedule_text(pipeline, timezone) or 'no schedule'}"


def schedule_text(pipeline: Pipeline, timezone: str) -> str | None:
    if pipeline.schedule is None:
        return None
    return f"{pipeline.schedule.text} (cron {pipeline.schedule.cron}, {timezone})"


def _likely_pii_warnings(relative: Path, pipeline: Pipeline) -> list[str]:
    return [
        LIKELY_PII_WARNING.format(file=relative, step=step.name, table=table.name, column=column)
        for step in pipeline.steps
        if isinstance(step, SyncStep)
        for table in step.tables
        for column in unmarked_likely_pii(table, written_column_names(table))
    ]


def _skipped_checks(pipeline: Pipeline) -> list[str]:
    tables = sorted(
        (table for step in pipeline.steps if isinstance(step, SyncStep) for table in step.tables),
        key=lambda t: t.name,
    )
    reverse_syncs = sorted(
        (step for step in pipeline.steps if isinstance(step, ReverseSyncStep)),
        key=lambda s: s.name,
    )
    return [
        f"{table.name}: {check} skipped — {table.skip_checks.reason}"
        for table in tables
        if table.skip_checks is not None
        for check in sorted(table.skip_checks.checks)
    ] + [
        f"{step.name}: {check} skipped — {step.skip_checks.reason}"
        for step in reverse_syncs
        if step.skip_checks is not None
        for check in sorted(step.skip_checks.checks)
    ]
