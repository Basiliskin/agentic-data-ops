"""Free disk by the DuckDB Warehouse file and by the Environment's dlt state folder."""

import shutil
from dataclasses import dataclass
from pathlib import Path

from adops.application.ports import ResolvedDuckDb
from adops.infrastructure.warehouse_connections import duckdb_file, local_state_dir


@dataclass(frozen=True)
class DiskSpace:
    project_dir: Path

    def free_bytes(self, warehouse: ResolvedDuckDb, environment: str) -> int | None:
        folders = (
            duckdb_file(self.project_dir, warehouse.path).parent,
            local_state_dir(self.project_dir, environment),
        )
        try:
            return min(shutil.disk_usage(nearest_existing(folder)).free for folder in folders)
        except OSError:
            return None


def nearest_existing(folder: Path) -> Path:
    """The folder itself, or its closest parent that exists: a first run has not made it yet."""
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    return folder
