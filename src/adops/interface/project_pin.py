import re
from pathlib import Path

import typer

from adops import __version__
from adops.interface.project_files import DOCKERFILE

PIN_ARG = "ARG ADOPS_PACKAGE="
PIN_LINE = re.compile(r"^ARG ADOPS_PACKAGE=adops==(\S+)$", re.MULTILINE)


def read_pin(project: Path) -> str | None:
    """The adops version the Project's Dockerfile pins, or None when it cannot be read."""
    dockerfile = project / DOCKERFILE
    if not dockerfile.is_file():
        return None
    match = PIN_LINE.search(dockerfile.read_text(errors="replace"))
    return match.group(1) if match else None


def pin_line(version: str) -> str:
    return f"{PIN_ARG}adops=={version}"


def is_newer(version: str, than: str) -> bool:
    return _parts(version) > _parts(than)


def _parts(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def warn_about_pin(project: Path) -> None:
    warning = pin_warning(project, __version__)
    if warning is not None:
        typer.echo(warning, err=True)


def pin_warning(project: Path, installed: str) -> str | None:
    if not (project / DOCKERFILE).is_file():
        return None
    pin = read_pin(project)
    if pin is None:
        return (
            "Warning: this Project's Dockerfile has no readable adops Pin"
            f" (ARG ADOPS_PACKAGE=adops==<version>); run `adops upgrade` to pin adops {installed}."
        )
    if pin != installed:
        return (
            f"Warning: this Project pins adops=={pin} but adops {installed} is installed;"
            " run `adops upgrade` to update the Project."
        )
    return None
