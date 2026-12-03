from collections.abc import Callable, Collection, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dlt.destinations.sql_client import SqlClientBase

from adops.application.ports import ResolvedWarehouse, WarehouseUnreachable
from adops.infrastructure.dlt_sync import DEFAULT_LAYOUT, warehouse_destination
from adops.infrastructure.warehouse_schemas import create_adops_tables, scratch_client

FINGERPRINT_TABLE = "_adops_step_fingerprints"
FINGERPRINT_COLUMNS = (
    "pipeline TEXT NOT NULL, step TEXT NOT NULL, fingerprint TEXT NOT NULL, "
    "saved_order BIGINT NOT NULL, PRIMARY KEY (pipeline, step)"
)
GENERATED_DIRS = frozenset({"target", "logs", "dbt_packages", ".adops"})
GENERATED_SUFFIXES = (".pyc",)


class WarehouseFingerprintStore:
    """The StepFingerprintStore port backed by a table in the Environment's adops schema.

    Rows come back in the order they were last saved, which is Step order for a stage or prod
    run.
    """

    def __init__(
        self,
        project: Path,
        warehouse_kind: str,
        warehouse: ResolvedWarehouse,
        *,
        environment: str,
    ) -> None:
        self._project = project
        self._environment = environment
        self._warehouse_kind = warehouse_kind
        self._warehouse = warehouse

    def load(self, pipeline: str) -> Mapping[str, str]:
        return self._in_warehouse(lambda client: _load(client, pipeline))

    def save(self, pipeline: str, step: str, fingerprint: str) -> None:
        self._in_warehouse(lambda client: _save(client, pipeline, step, fingerprint))

    def forget(self, pipeline: str, steps: Collection[str]) -> None:
        self._in_warehouse(lambda client: _forget(client, pipeline, steps))

    def clear(self) -> None:
        """Forget every saved Step Fingerprint, so the next deploy runs in full."""
        self._in_warehouse(_clear)

    def _in_warehouse[T](self, work: Callable[[SqlClientBase[Any]], T]) -> T:
        try:
            with self._client() as client:
                return work(client)
        except Exception:
            pass
        # Driver text can hold the DSN or the file path, so none of it is kept.
        raise WarehouseUnreachable()

    def _client(self) -> AbstractContextManager[SqlClientBase[Any]]:
        return scratch_client(
            "adops_step_fingerprints",
            warehouse_destination(self._warehouse_kind, self._warehouse, self._project),
            DEFAULT_LAYOUT.adops,
            environment=self._environment,
        )


def _table_exists(client: SqlClientBase[Any]) -> bool:
    exists = client.execute_sql(
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema = %s AND table_name = %s",
        client.dataset_name,
        FINGERPRINT_TABLE,
    )
    return bool(exists[0][0])


def _load(client: SqlClientBase[Any], pipeline: str) -> dict[str, str]:
    if not _table_exists(client):
        return {}
    rows = client.execute_sql(
        f"SELECT step, fingerprint FROM {client.make_qualified_table_name(FINGERPRINT_TABLE)} "
        "WHERE pipeline = %s ORDER BY saved_order",
        pipeline,
    )
    return {step: fingerprint for step, fingerprint in rows}


def _save(client: SqlClientBase[Any], pipeline: str, step: str, fingerprint: str) -> None:
    create_adops_tables(client, {FINGERPRINT_TABLE: FINGERPRINT_COLUMNS})
    qualified = client.make_qualified_table_name(FINGERPRINT_TABLE)
    client.execute_sql(
        f"INSERT INTO {qualified} (pipeline, step, fingerprint, saved_order) "
        f"SELECT %s, %s, %s, coalesce(max(saved_order), 0) + 1 FROM {qualified} "
        "WHERE pipeline = %s "
        "ON CONFLICT (pipeline, step) DO UPDATE "
        "SET fingerprint = excluded.fingerprint, saved_order = excluded.saved_order",
        pipeline,
        step,
        fingerprint,
        pipeline,
    )


def _forget(client: SqlClientBase[Any], pipeline: str, steps: Collection[str]) -> None:
    if not _table_exists(client):
        return
    placeholders = ", ".join(["%s"] * len(steps))
    client.execute_sql(
        f"DELETE FROM {client.make_qualified_table_name(FINGERPRINT_TABLE)} "
        f"WHERE pipeline = %s AND step IN ({placeholders})",
        pipeline,
        *steps,
    )


def _clear(client: SqlClientBase[Any]) -> None:
    if _table_exists(client):
        client.execute_sql(f"DELETE FROM {client.make_qualified_table_name(FINGERPRINT_TABLE)}")


def read_project_tree(project_root: Path, relative_dir: str) -> Mapping[str, bytes]:
    """Every file under a Project folder except what dbt or adops generate there."""
    root = project_root / relative_dir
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
