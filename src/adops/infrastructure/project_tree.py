from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

GENERATED_DIRS = frozenset({"target", "logs", "dbt_packages", ".adops"})
GENERATED_SUFFIXES = (".pyc",)


def read_project_tree(project_root: Path, relative_dir: str) -> Mapping[str, bytes]:
    """Every file under a Project folder except what dbt or adops generate there, or the one
    file at `relative_dir` when it names a file."""
    root = project_root / relative_dir
    if root.is_file():
        return {root.name: root.read_bytes()}
    files = {
        path.relative_to(root).as_posix(): path
        for path in root.rglob("*")
        if path.is_file() and not _is_generated(path.relative_to(root))
    }
    return {name: files[name].read_bytes() for name in sorted(files)}


def _is_generated(relative: Path) -> bool:
    return bool(GENERATED_DIRS.intersection(relative.parts[:-1])) or relative.name.endswith(
        GENERATED_SUFFIXES
    )


@dataclass(frozen=True)
class ProjectTree:
    """The ProjectFiles port over the Project folder on disk."""

    project_root: Path

    def read_tree(self, relative_dir: str) -> Mapping[str, bytes]:
        return read_project_tree(self.project_root, relative_dir)
