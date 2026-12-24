import fcntl
import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

IDENTITY_FILE = "adops-warehouse-identity.json"
# '.' and '-' keep these names outside the Environment and Branch IDENTIFIER pattern.
MOVED_INFIX = ".moved-"
LOCK_SUFFIX = ".identity.lock"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def ensure_warehouse_identity(
    state_dir: Path,
    identity: str,
    now: Callable[[], datetime] = _utc_now,
    *,
    tables_absent: Callable[[], bool] | None = None,
) -> Path | None:
    """Make `state_dir` a dlt State Folder of the Warehouse with `identity`.

    A folder stamped for another Warehouse is renamed aside, kept, and its path returned;
    a fresh folder takes its place. An unstamped folder (made before stamps existed) is moved
    aside the same way when `tables_absent` says the Warehouse has none of its tables, and is
    adopted as it is otherwise or without a `tables_absent`.
    """
    state_dir.parent.mkdir(parents=True, exist_ok=True)
    with _folder_lock(state_dir):
        recorded = _recorded_identity(state_dir)
        if recorded == identity:
            return None
        moved = None
        if recorded is not None or _unloaded(state_dir, tables_absent):
            moved = _move_aside(state_dir, now())
        state_dir.mkdir(exist_ok=True)
        _stamp(state_dir, identity)
        return moved


def switched_away(state_dir: Path, pipeline_name: str, identity: str) -> bool:
    """Whether the dlt pipeline `pipeline_name` last ran on a Warehouse other than `identity`:
    it is absent from `state_dir` and kept in a moved-aside sibling stamped for another
    Warehouse, or unstamped. Any moved-aside sibling counts, so A to B to C with the pipeline
    never run on B still does.

    dlt makes the pipeline's folder as soon as the pipeline is built, so after a switched run
    that failed or was killed this says False on the retry.
    """
    if (state_dir / pipeline_name).exists():
        return False
    return any(
        _kept_for_another_warehouse(sibling, pipeline_name, identity)
        for sibling in state_dir.parent.glob(f"{state_dir.name}{MOVED_INFIX}*")
    )


def _kept_for_another_warehouse(folder: Path, pipeline_name: str, identity: str) -> bool:
    # An unreadable stamp proves nothing, so that folder does not count.
    try:
        return (folder / pipeline_name).is_dir() and _recorded_identity(folder) != identity
    except OSError:
        return False


def _unloaded(state_dir: Path, tables_absent: Callable[[], bool] | None) -> bool:
    return tables_absent is not None and state_dir.is_dir() and tables_absent()


@contextmanager
def _folder_lock(state_dir: Path) -> Iterator[None]:
    # Beside the folder, not in it, so a rename never takes the lock file away.
    with state_dir.with_name(state_dir.name + LOCK_SUFFIX).open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        yield


def _recorded_identity(state_dir: Path) -> Any:
    try:
        text = (state_dir / IDENTITY_FILE).read_text()
    except FileNotFoundError:
        return None
    try:
        return json.loads(text)["identity"]
    except (ValueError, TypeError, KeyError):
        return ""


def _move_aside(state_dir: Path, moment: datetime) -> Path | None:
    target = state_dir.with_name(f"{state_dir.name}{MOVED_INFIX}{moment:%Y%m%dT%H%M%S%fZ}")
    try:
        os.rename(state_dir, target)
    except FileNotFoundError:
        return None
    return target


def _stamp(state_dir: Path, identity: str) -> None:
    final = state_dir / IDENTITY_FILE
    temporary = final.with_name(final.name + ".tmp")
    try:
        temporary.write_text(json.dumps({"identity": identity}))
        os.replace(temporary, final)
    finally:
        temporary.unlink(missing_ok=True)
