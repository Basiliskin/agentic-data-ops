import json
import os
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml
from dbt.adapters.duckdb.connections import DuckDBConnectionManager
from dbt.artifacts.schemas.results import NodeStatus
from dbt.cli.main import dbtRunner, dbtRunnerResult

from adops.application.ports import (
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedWarehouse,
    Transform,
    TransformResult,
    WarehouseUnreachable,
)
from adops.domain.branch_environment import raw_schema_var
from adops.domain.transform import DbtTestFacts, DbtTestStatus, TransformStep
from adops.infrastructure.connection_probe import DriverConnectionProbe
from adops.infrastructure.warehouse_connections import UnknownConnectionKindError, duckdb_file
from adops.infrastructure.warehouse_lock import DEFAULT_LOCK_TIMEOUT, dbt_lock

PASSWORD_ENV = "ADOPS_DBT_WAREHOUSE_PASSWORD"
PROFILE = "adops"
TARGET = "warehouse"
TARGET_SCHEMA = "analytics"
NO_RAW_SCHEMAS: Mapping[str, str] = MappingProxyType({})
CRASHED = TransformResult(tests=(), crashed=True, failed_models=())
FAILED_NODE_STATUSES = frozenset({NodeStatus.Error, NodeStatus.Fail, NodeStatus.RuntimeErr})

PROFILE_TEMPLATE = """\
{profile}:
  target: {target}
  outputs:
    {target}:
      type: postgres
      host: {host}
      port: {port}
      dbname: {database}
      user: {user}
      password: "{{{{ env_var('{password_env}') }}}}"
      schema: {schema}
      threads: 1
"""

ProfileRenderer = Callable[[str, Any, Path, str], str]
WarehouseProbe = Callable[[ResolvedConnection], bool]


def render_postgres_profile(
    profile_name: str,
    warehouse: ResolvedConnection,
    _project_root: Path,
    schema: str = TARGET_SCHEMA,
) -> str:
    """profiles.yml text for the Warehouse; the password is only an env_var() reference."""
    return PROFILE_TEMPLATE.format(
        profile=json.dumps(profile_name),
        target=TARGET,
        host=json.dumps(warehouse.host),
        port=warehouse.port,
        database=json.dumps(warehouse.database),
        user=json.dumps(warehouse.user),
        password_env=PASSWORD_ENV,
        schema=schema,
    )


def render_duckdb_profile(
    profile_name: str,
    warehouse: ResolvedDuckDb,
    project_root: Path,
    schema: str = TARGET_SCHEMA,
    *,
    assistant_run: bool = False,
) -> str:
    """profiles.yml text for the Sync's DuckDB file.

    dbt-duckdb resolves a relative path against dbt's cwd, so the path is made absolute here; one
    thread keeps dbt to a single connection under DuckDB's single-writer lock. An `assistant_run`
    opens the file with External Access off, so model SQL can neither ATTACH another database nor
    read local files.
    """
    target: dict[str, object] = {
        "type": "duckdb",
        "path": str(duckdb_file(project_root, warehouse.path).absolute()),
        "schema": schema,
        "threads": 1,
    }
    if assistant_run:
        # config_options go to duckdb.connect, before any model SQL; once off, DuckDB refuses to
        # turn External Access back on while the database is open.
        target["config_options"] = {"enable_external_access": False}
    return yaml.safe_dump({profile_name: {"target": TARGET, "outputs": {TARGET: target}}})


PROFILE_RENDERERS: dict[str, ProfileRenderer] = {
    "postgres": render_postgres_profile,
    "duckdb": render_duckdb_profile,
}


def profile_renderer(kind: str, *, assistant_run: bool = False) -> ProfileRenderer:
    if kind not in PROFILE_RENDERERS:
        raise UnknownConnectionKindError("Warehouse", kind, PROFILE_RENDERERS)
    if assistant_run and kind == "duckdb":
        return partial(render_duckdb_profile, assistant_run=True)
    return PROFILE_RENDERERS[kind]


class DbtTransform:
    """Runs `dbt build` in-process on a Project's dbt project and reports only measured facts.

    profiles.yml, target/ and logs/ go to a temporary folder outside the Project, so neither the
    rendered profile nor dbt's artefacts are left behind.
    """

    def __init__(
        self,
        project_root: Path,
        *,
        warehouse_kind: str,
        render_profile: ProfileRenderer | None = None,
        runner: Callable[[], dbtRunner] = dbtRunner,
        target_schema: str = TARGET_SCHEMA,
        raw_schemas: Mapping[str, str] = NO_RAW_SCHEMAS,
        probe: WarehouseProbe | None = None,
        assistant_run: bool = False,
    ) -> None:
        renderer = profile_renderer(warehouse_kind, assistant_run=assistant_run)
        self.project_root = project_root
        self.render_profile = render_profile or renderer
        self.runner = runner
        self.target_schema = target_schema
        self.raw_schemas = raw_schemas
        self.probe = probe or DriverConnectionProbe(project_root).postgres

    def run(self, step: TransformStep, warehouse: ResolvedWarehouse) -> TransformResult:
        with tempfile.TemporaryDirectory(prefix="adops-dbt-") as tmp:
            work = Path(tmp)
            profile = self.render_profile(PROFILE, warehouse, self.project_root, self.target_schema)
            (work / "profiles.yml").write_text(profile)
            with _warehouse_environ(warehouse):
                try:
                    result = self.runner().invoke(self._build_args(step, work))
                finally:
                    _close_duckdb_environment()
        measured = _measure(result)
        if (measured.crashed or measured.failed_models) and self._unreachable(warehouse):
            raise WarehouseUnreachable()
        return measured

    def _unreachable(self, warehouse: ResolvedWarehouse) -> bool:
        # A Warehouse that drops mid-build shows up as failed models, not only as a crash.
        return isinstance(warehouse, ResolvedConnection) and not self.probe(warehouse)

    def _build_args(self, step: TransformStep, work: Path) -> list[str]:
        options: dict[str, object] = {
            "--project-dir": self.project_root / step.project,
            "--profiles-dir": work,
            "--profile": PROFILE,
            "--target": TARGET,
            "--target-path": work / "target",
            "--log-path": work / "logs",
        }
        if self.raw_schemas:
            options["--vars"] = json.dumps(
                {raw_schema_var(source): schema for source, schema in self.raw_schemas.items()}
            )
        pairs = [part for option, value in options.items() for part in (option, str(value))]
        return ["build", *pairs, "--quiet", "--no-send-anonymous-usage-stats"]


class LockedTransform:
    """Runs a Transform while holding the Warehouse-wide dbt Lock.

    A Transform builds the whole dbt project, so two at once would rebuild the same models over
    each other. The dbt Lock is only taken inside a Transform Step of a run that already holds
    its Pipeline Lock, so the lock order is always Pipeline Lock, then dbt Lock.
    """

    def __init__(
        self, transform: Transform, *, environment: str, timeout: float = DEFAULT_LOCK_TIMEOUT
    ) -> None:
        self.transform = transform
        self.environment = environment
        self.timeout = timeout

    def run(self, step: TransformStep, warehouse: ResolvedWarehouse) -> TransformResult:
        with dbt_lock(warehouse, self.timeout, environment=self.environment):
            return self.transform.run(step, warehouse)


def _close_duckdb_environment() -> None:
    """Close the DuckDB file dbt-duckdb keeps open in this process after a run.

    dbt-duckdb (1.11) caches its open database on the connection manager and never closes it, so
    a later open of the same file with another configuration (read_only, or an Assistant run's
    External Access off) fails in this process with "different configuration".
    """
    with DuckDBConnectionManager._LOCK:
        environment, DuckDBConnectionManager._ENV = DuckDBConnectionManager._ENV, None
    if environment is not None:
        environment.close()


def _warehouse_environ(warehouse: ResolvedWarehouse) -> AbstractContextManager[None]:
    if isinstance(warehouse, ResolvedConnection):
        return _password_in_environ(warehouse.password)
    return nullcontext()


@contextmanager
def _password_in_environ(password: str) -> Iterator[None]:
    saved = dict(os.environ)
    os.environ[PASSWORD_ENV] = password
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _measure(result: dbtRunnerResult) -> TransformResult:
    if result.result is None or result.exception is not None:
        return CRASHED
    tests: list[DbtTestFacts] = []
    failed_models: list[str] = []
    for node_result in result.result:
        node = node_result.node
        if node.resource_type == "test":
            tests.append(
                DbtTestFacts(
                    unique_id=node.unique_id,
                    name=node.name,
                    table=_tested_model(node),
                    status=DbtTestStatus(node_result.status.value),
                    failures=node_result.failures,
                )
            )
        elif node_result.status in FAILED_NODE_STATUSES:
            failed_models.append(node.name)
    return TransformResult(tests=tuple(tests), crashed=False, failed_models=tuple(failed_models))


def _tested_model(node: Any) -> str:
    owner = getattr(node, "attached_node", None) or next(iter(node.depends_on.nodes), "")
    if owner.startswith("source."):
        return owner.split(".")[3]
    return owner.split(".")[2] if owner else ""
