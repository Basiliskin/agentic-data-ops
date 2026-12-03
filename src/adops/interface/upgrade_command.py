from pathlib import Path
from typing import Annotated, NoReturn

import typer

from adops import __version__
from adops.interface.compose_blocks import Refused, upgraded_compose, uses_project_root_layout
from adops.interface.project_files import (
    COMPOSE_FILE,
    DOCKERFILE,
    adops_owned_files,
    compose_template,
)
from adops.interface.project_pin import PIN_ARG, PIN_LINE, is_newer, pin_line, read_pin
from adops.interface.release_command import PROMOTION_PLAYBOOK, UPGRADE_PLAYBOOK

SETTINGS_FILE = "adops.yaml"
BACKUP_SUFFIX = ".before-upgrade"


def upgrade(
    project: Annotated[Path, typer.Option(help="Project folder.")] = Path("."),
) -> None:
    """Update this Project's adops files to the installed adops release.

    Replaces the adops Skills, the adops-*.yml workflows, server/, .mcp.json, the Dockerfile's
    adops Pin, and the x-logging block and adops Server services in docker-compose.yml. Each file
    whose content changed is kept as <file>.before-upgrade. Pipelines, dbt, adops.yaml, .env, your
    own Skills, workflows and compose services are never touched.
    """
    if not (project / SETTINGS_FILE).is_file():
        _refuse(f"No {SETTINGS_FILE} in {project}; run `adops upgrade` inside a Project folder.")
    pin = read_pin(project)
    if pin is not None and is_newer(pin, __version__):
        _refuse(
            f"This Project pins adops=={pin}, newer than the installed adops {__version__};"
            f" install adops=={pin} instead. Nothing was changed."
        )

    planned = _planned_files(project, pin)
    notices = _plan_compose(project, planned)
    backups: list[str] = []
    created: list[str] = []
    for relative, new in planned.items():
        target = project / relative
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(new)
            created.append(relative)
            continue
        old = target.read_bytes()
        if old == new:
            continue
        backup = target.with_name(target.name + BACKUP_SUFFIX)
        backup.write_bytes(old)
        target.write_bytes(new)
        backups.append(relative)

    for notice in notices:
        typer.echo(notice)
    if not backups and not created:
        if not notices:
            typer.echo("Already up to date.")
        return
    if pin is None and DOCKERFILE in backups:
        typer.echo(
            f"The previous adops Pin in {DOCKERFILE} could not be read;"
            f" it now pins adops=={__version__}."
        )
    for relative in created:
        typer.echo(f"Created {relative}.")
    for relative in backups:
        typer.echo(f"Updated {relative}; the old version is in {relative}{BACKUP_SUFFIX}.")
    typer.echo(
        "New starter files (starter Pipeline, dbt project, warehouse service, grafana profile)"
        " come only with `adops init`; copy any you want from a fresh `adops init` by hand."
    )
    typer.echo(
        "Next: review the changes, commit them and open a pull request; after it merges,"
        f" follow {UPGRADE_PLAYBOOK} to update the Server."
    )


def _refuse(message: str) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(1)


def _planned_files(project: Path, pin: str | None) -> dict[str, bytes]:
    planned = adops_owned_files()
    dockerfile = project / DOCKERFILE
    if dockerfile.is_file():
        planned[DOCKERFILE] = _repinned(dockerfile.read_bytes(), pin).encode()
    return planned


def _plan_compose(project: Path, planned: dict[str, bytes]) -> list[str]:
    compose = project / COMPOSE_FILE
    if not compose.is_file():
        return []
    current = compose.read_text()
    notices = []
    upgraded = upgraded_compose(current, compose_template(project))
    if isinstance(upgraded, Refused):
        notices.append(
            f"{COMPOSE_FILE} was left unchanged because {upgraded.reason}; copy the dagster_meta,"
            " dagster_daemon and dagster_webserver services from a fresh `adops init` by hand."
        )
    else:
        planned[COMPOSE_FILE] = upgraded.encode()
    if uses_project_root_layout(current):
        notices.append(
            "This Server still reads the Project from /project; move it to releases/ + current"
            f" as {PROMOTION_PLAYBOOK} describes before the new Server services can work."
        )
    return notices


def _repinned(dockerfile: bytes, pin: str | None) -> str:
    text = dockerfile.decode()
    installed = pin_line(__version__)
    if pin is not None:
        return PIN_LINE.sub(installed, text, count=1)
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.startswith(PIN_ARG):
            lines[index] = installed + _line_ending(line)
            return "".join(lines)
    lines.insert(_pin_position(lines), installed + "\n")
    return "".join(lines)


def _line_ending(line: str) -> str:
    return line[len(line.rstrip("\r\n")) :]


def _pin_position(lines: list[str]) -> int:
    for index, line in enumerate(lines):
        if "$ADOPS_PACKAGE" in line:
            return index
    for index, line in enumerate(lines):
        if line.startswith("FROM "):
            return index + 1
    return 0
