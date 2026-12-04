import fcntl
import json
import os
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from adops.domain.run_log import is_run_id
from adops.infrastructure.run_log_store import KEPT_RUN_LOGS

KEPT_STATUS_FILES = KEPT_RUN_LOGS
RUNNING = "running"


class BackgroundRunRefused(Exception):
    """A run id or a .adops/runs/ path that could lead outside the Project's own folder."""


def runs_dir(project: Path) -> Path:
    return project / ".adops" / "runs"


def write_status(project: Path, run_id: str, status: Mapping[str, object]) -> None:
    """Replace the run's status file in one step, so a reader never sees half of it."""
    path = _status_file(project, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{run_id}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(status, file)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def read_status(project: Path, run_id: str) -> dict[str, Any] | None:
    path = _status_file(project, run_id)
    if path.is_symlink():
        raise BackgroundRunRefused(f"{path.name} is a symlink")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


@contextmanager
def hold_alive(project: Path, run_id: str) -> Iterator[None]:
    """Hold the run's liveness lock for the block, then delete its file.

    flock belongs to the open file, so a crashed child's lock clears when its process exits.
    """
    path = _alive_file(project, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackgroundRunRefused(f"run {run_id} is already running") from None
        try:
            yield
        finally:
            path.unlink(missing_ok=True)
    finally:
        os.close(descriptor)


def is_alive(project: Path, run_id: str) -> bool:
    """Whether a process still holds the run's liveness lock; probing never keeps it."""
    try:
        descriptor = os.open(_alive_file(project, run_id), os.O_RDWR | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False


def prune_statuses(project: Path, keep: int = KEPT_STATUS_FILES) -> None:
    """Keep the newest `keep` finished status files; a running run's file always stays."""
    directory = _runs_directory(project)
    finished = [
        path
        for path in directory.glob("*.json")
        if is_run_id(path.stem) and not path.is_symlink() and _finished(project, path.stem)
    ]
    finished.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    for stale in finished[keep:]:
        stale.unlink(missing_ok=True)


def _finished(project: Path, run_id: str) -> bool:
    status = read_status(project, run_id)
    return status is not None and status.get("state") != RUNNING and not is_alive(project, run_id)


def _status_file(project: Path, run_id: str) -> Path:
    return _run_file(project, run_id, ".json")


def _alive_file(project: Path, run_id: str) -> Path:
    return _run_file(project, run_id, ".alive")


def _run_file(project: Path, run_id: str, suffix: str) -> Path:
    if not is_run_id(run_id):
        raise BackgroundRunRefused("not a run id")
    return _runs_directory(project) / f"{run_id}{suffix}"


def _runs_directory(project: Path) -> Path:
    """.adops/runs/, refused when a symlink on the way could lead outside the Project."""
    directory = runs_dir(project.resolve())
    if directory.parent.is_symlink() or directory.is_symlink():
        raise BackgroundRunRefused(".adops/runs/ goes through a symlink")
    return directory
