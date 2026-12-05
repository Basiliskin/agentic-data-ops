from datetime import datetime
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import typer

from adops.application.environment_warehouse import SyncRewind
from adops.application.run_pipeline import pick_environment
from adops.domain.checks import SyncMode
from adops.domain.loader import load_pipeline, load_project_settings
from adops.domain.pipeline import Pipeline, SyncStep
from adops.domain.run_log import is_plain_name
from adops.interface.run_command import (
    PIPELINES_DIR,
    RUN_ERRORS,
    error_lines,
    fail,
    read_project_files,
    run_one,
)

FROM_FORMS = "a date (YYYY-MM-DD) or an ISO timestamp (YYYY-MM-DDTHH:MM, optionally with +02:00)"


def backfill(
    pipeline: Annotated[str, typer.Argument(help="Pipeline name (pipelines/<name>.yaml).")],
    table: Annotated[str, typer.Argument(help="Incremental table to reload.")],
    start: Annotated[
        str,
        typer.Option(
            "--from",
            help="Reload rows whose cursor is at or after this: "
            f"{FROM_FORMS}. Read in the Project's timezone when no offset is given.",
        ),
    ],
    env: Annotated[str, typer.Option("--env", help="Environment from adops.yaml.")] = "dev",
    project: Annotated[Path, typer.Option(help="Project folder.")] = Path("."),
) -> None:
    """Reload one Incremental table from a date, then run the rest of the Pipeline.

    The whole Pipeline runs from its first Step, as `adops run` does: only the named table's
    cursor goes back, rows are merged by primary key, and every other table syncs as usual.
    Waits up to 30 minutes for a run of the same Pipeline to finish.
    """
    root = project.resolve()
    if not is_plain_name(pipeline) or not (root / PIPELINES_DIR / f"{pipeline}.yaml").is_file():
        fail(f"No Pipeline named {pipeline!r} in {PIPELINES_DIR}/")
    try:
        settings_text, pipeline_text = read_project_files(root, pipeline)
        settings = load_project_settings(settings_text)
        pick_environment(settings.environments, env)
        _refuse_unless_incremental(load_pipeline(pipeline_text), table)
    except RUN_ERRORS as error:
        fail(*error_lines(error))
    rewind = SyncRewind(table, _parse_start(start, ZoneInfo(settings.timezone)))
    run_one(root, pipeline, env, None, False, rewind=rewind)


def _refuse_unless_incremental(pipeline: Pipeline, name: str) -> None:
    modes = {
        table.mode
        for step in pipeline.steps
        if isinstance(step, SyncStep)
        for table in step.tables
        if table.name == name
    }
    if not modes:
        fail(f"Pipeline {pipeline.name} has no Sync Step that syncs a table named {name!r}")
    if modes != {SyncMode.INCREMENTAL}:
        fail(
            f"{name} is synced in full_refresh mode, which reloads it on every run; "
            "only an incremental table can be backfilled"
        )


def _parse_start(value: str, timezone: ZoneInfo) -> datetime:
    try:
        start = datetime.fromisoformat(value)
    except ValueError:
        fail(f"--from {value!r} is not {FROM_FORMS}")
    return start if start.tzinfo is not None else start.replace(tzinfo=timezone)
