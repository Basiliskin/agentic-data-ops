from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from adops.application.environment_warehouse import Opener, SyncRewind
from adops.application.pii_plan import PiiPlan
from adops.application.ports import (
    AlertedStateStore,
    DeployStateStore,
    LastLoadedReader,
    LoadBaselineReader,
    LoadHistory,
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedWarehouse,
    ReverseSync,
    ReverseSyncRead,
    SchemaSnapshotStore,
    StepFingerprintStore,
    Sync,
    Transform,
    TransformResult,
    WarehouseBusy,
    WarehouseLocked,
)
from adops.application.run_pipeline import (
    StepFingerprinting,
    pick_environment,
    stage_branch_name,
    stage_environment,
)
from adops.application.secrets import (
    resolve_secret_references,
    resolve_warehouse,
    secret_references,
)
from adops.domain.branch_environment import (
    FINGERPRINT_ENVIRONMENTS,
    STAGE,
    SchemaLayout,
    StepReads,
    read_layout,
)
from adops.domain.environment import Environment, ProjectSettings
from adops.domain.freshness import AlertedState
from adops.domain.pii import ColumnTreatment
from adops.domain.pipeline import Pipeline, Step
from adops.domain.pipeline_dependency import synced_tables
from adops.domain.reverse_sync import ReverseSyncStep
from adops.domain.reverse_sync_diff import Diff
from adops.domain.schema_snapshot import TableShape
from adops.domain.transform import TransformStep
from adops.domain.warehouse_identity import warehouse_identity
from adops.infrastructure.adops_store import (
    WarehouseDeployStateStore,
    WarehouseFingerprintStore,
    WarehouseFreshnessStore,
    WarehouseLoadHistoryStore,
    WarehouseSnapshotStore,
)
from adops.infrastructure.community_feed import CommunityFeed
from adops.infrastructure.dbt_transform import DbtTransform, LockedTransform
from adops.infrastructure.dlt_state_folder import ensure_warehouse_identity
from adops.infrastructure.dlt_sync import CursorRewind, DltSync
from adops.infrastructure.postgres_reverse_sync import PostgresReverseSync
from adops.infrastructure.project_tree import ProjectTree
from adops.infrastructure.warehouse_connections import duckdb_file, local_state_dir
from adops.infrastructure.warehouse_lock import (
    DEFAULT_LOCK_TIMEOUT,
    dbt_lock,
    warehouse_lock,
    warehouse_lock_file,
)
from adops.infrastructure.warehouse_schemas import WarehouseSchemaAdmin

DEV = "dev"


@dataclass(frozen=True)
class _StepPieces:
    """Builds the Sync, Transform and Reverse Sync of one Environment or Branch Environment.

    A Branch's Transforms hold the dbt Lock as stage, the Warehouse they share.
    """

    project: Path
    kind: str
    environment: str
    lock_environment: str
    layout: SchemaLayout
    branch: bool
    opener: Opener
    identity: str

    def sync(
        self, pipeline_file: str, rewind: SyncRewind | None = None, pii: PiiPlan | None = None
    ) -> Sync:
        return DltSync(
            self.project,
            pipeline_file,
            environment=self.environment,
            warehouse_kind=self.kind,
            layout=self.layout,
            rewind=None if rewind is None else CursorRewind(rewind.table, rewind.start),
            community=CommunityFeed(self.project),
            pii=pii,
            warehouse_identity=self.identity,
        )

    def transform(
        self, steps: Sequence[Step], first_changed: int | None, lock_timeout: float
    ) -> Transform:
        if not self.branch:
            return self._transform(self.layout.analytics, {}, lock_timeout)
        reads = self._reads(steps, first_changed)
        return _TransformPerStep(
            {
                step.name: self._transform(
                    self.layout.analytics, reads[step.name].raw, lock_timeout
                )
                for step in steps
                if isinstance(step, TransformStep) and step.name in reads
            }
        )

    def reverse_sync(self, steps: Sequence[Step], first_changed: int | None) -> ReverseSync:
        if not self.branch:
            return self._reverse_sync(self.layout.analytics)
        reads = self._reads(steps, first_changed)
        return _ReverseSyncPerStep(
            {
                step.name: self._reverse_sync(reads[step.name].analytics)
                for step in steps
                if isinstance(step, ReverseSyncStep) and step.name in reads
            }
        )

    def _reads(self, steps: Sequence[Step], first_changed: int | None) -> dict[str, StepReads]:
        return {} if first_changed is None else read_layout(self.layout, first_changed, steps)

    def _transform(
        self, target_schema: str, raw_schemas: Mapping[str, str], lock_timeout: float
    ) -> Transform:
        """On Postgres the Transform holds the dbt Lock; on DuckDB the Warehouse lock suffices.

        Only an Assistant's run has dbt External Access off.
        """
        transform = DbtTransform(
            self.project,
            warehouse_kind=self.kind,
            target_schema=target_schema,
            raw_schemas=raw_schemas,
            assistant_run=self.opener is Opener.ASSISTANT,
        )
        if self.kind != "postgres":
            return transform
        return LockedTransform(transform, environment=self.lock_environment, timeout=lock_timeout)

    def _reverse_sync(self, analytics_schema: str) -> ReverseSync:
        return PostgresReverseSync(
            self.project,
            environment=self.environment,
            warehouse_kind=self.kind,
            analytics_schema=analytics_schema,
        )


@dataclass(frozen=True)
class RunHandle:
    environment: str
    warehouse: ResolvedWarehouse
    layout: SchemaLayout
    fingerprinting: StepFingerprinting
    deploy_state: DeployStateStore | None
    snapshots: SchemaSnapshotStore
    load_history: LoadHistory | None
    load_baseline: LoadBaselineReader | None
    state_folder_message: str | None
    _pieces: _StepPieces
    _steps: Sequence[Step]
    _lock_timeout: float
    _step_aside: Callable[[], AbstractContextManager[None]]

    @property
    def fingerprints(self) -> StepFingerprintStore:
        return self.fingerprinting.store

    def sync(
        self, pipeline_file: str, rewind: SyncRewind | None = None, *, pii: PiiPlan | None = None
    ) -> Sync:
        return self._pieces.sync(pipeline_file, rewind, pii)

    def transform(self, first_changed: int | None = None) -> Transform:
        return self._pieces.transform(self._steps, first_changed, self._lock_timeout)

    def reverse_sync(self, first_changed: int | None = None) -> ReverseSync:
        return self._pieces.reverse_sync(self._steps, first_changed)

    def step_aside(self) -> AbstractContextManager[None]:
        return self._step_aside()


@dataclass(frozen=True)
class ReadHandle:
    environment: str
    warehouse: ResolvedWarehouse
    snapshots: SchemaSnapshotStore
    alerted_state: AlertedStateStore
    last_loaded: LastLoadedReader
    hold: Callable[[], AbstractContextManager[None]]
    _pieces: _StepPieces

    def sync(self, pipeline_file: str) -> Sync:
        return self._pieces.sync(pipeline_file)


@dataclass(frozen=True)
class RepairHandle:
    environment: str
    warehouse: ResolvedWarehouse
    fingerprints: StepFingerprintStore
    deploy_state: DeployStateStore | None
    _still_held: Callable[[], bool]

    def lock_is_held(self) -> bool:
        return self._still_held()


class ProjectEnvironmentWarehouse:
    """The EnvironmentWarehouse port over one Project's Environment or Branch Environment.

    With a `branch`, `environment` is not used: a Branch Environment lives in stage's
    Warehouse.
    """

    def __init__(
        self,
        project: Path,
        settings: ProjectSettings,
        environment: str,
        branch: str | None = None,
        opener: Opener = Opener.PERSON,
        *,
        env: Mapping[str, str],
    ) -> None:
        if branch is None:
            owner = pick_environment(settings.environments, environment)
            self._name = self._lock_environment = environment
            self._layout = SchemaLayout.default()
        else:
            owner = stage_environment(settings.environments)
            self._name = stage_branch_name(owner, branch)
            self._lock_environment = STAGE
            self._layout = SchemaLayout.for_branch(self._name)
        self._project = project
        self._branch = branch
        self._opener = opener
        self._owner = owner
        self._kind = owner.warehouse.type
        self._warehouse = _resolve(owner, env)

    @property
    def opener(self) -> Opener:
        return self._opener

    @contextmanager
    def for_run(
        self, pipeline: Pipeline, lock_timeout: float = DEFAULT_LOCK_TIMEOUT
    ) -> Iterator[RunHandle]:
        """Wait up to `lock_timeout` for the Pipeline's lock and hold it until the block ends.

        A run that does not wait finds a busy dbt Lock before it loads any data; the probe
        releases it at once, and the run's own Transform Step takes it again.
        """
        with warehouse_lock(
            self._warehouse,
            self._project,
            self._lock_environment,
            lock_timeout,
            pipeline=pipeline.name,
        ) as held:
            if lock_timeout == 0 and self._takes_dbt_lock(pipeline):
                with dbt_lock(self._warehouse, 0, environment=self._lock_environment):
                    pass
            message = self._check_state_folder(pipeline)
            yield RunHandle(
                self._name,
                self._warehouse,
                self._layout,
                StepFingerprinting(self._fingerprints(), ProjectTree(self._project)),
                self._deploy_state(),
                self._snapshot_store(),
                *self._load_records(),
                message,
                self._pieces(),
                pipeline.steps,
                lock_timeout,
                held.step_aside,
            )

    @contextmanager
    def for_read(self) -> Iterator[ReadHandle]:
        """Takes no lock: each snapshot load, each freshness record read or write, and each
        `hold` tries it once."""
        if self._name == DEV:
            snapshots: SchemaSnapshotStore = self._snapshot_store()
        else:
            snapshots = _TryLockSnapshots(self._snapshot_store(read_only=True), self._try_lock)
        if isinstance(self._warehouse, ResolvedDuckDb):
            # A tick before any run must still record first-seen, so the folder the run's lock
            # would have made is made here; the lock file itself is not.
            duckdb_file(self._project, self._warehouse.path).parent.mkdir(
                parents=True, exist_ok=True
            )
        freshness = _TryLockFreshness(
            WarehouseFreshnessStore(
                self._project, self._kind, self._warehouse, environment=self._name
            ),
            self._try_lock,
        )
        yield ReadHandle(
            self._name,
            self._warehouse,
            snapshots,
            freshness,
            freshness,
            self._try_lock,
            self._pieces(),
        )

    @contextmanager
    def for_repair(self, wait: float) -> Iterator[RepairHandle]:
        """Wait up to `wait` for the whole Warehouse, shutting every Pipeline's run out."""
        with warehouse_lock(self._warehouse, self._project, self._lock_environment, wait) as held:
            yield RepairHandle(
                self._name,
                self._warehouse,
                self._fingerprints(),
                self._deploy_state(),
                held.still_held,
            )

    def _pieces(self) -> _StepPieces:
        return _StepPieces(
            self._project,
            self._kind,
            self._name,
            self._lock_environment,
            self._layout,
            self._branch is not None,
            self._opener,
            warehouse_identity(self._owner.warehouse),
        )

    def _takes_dbt_lock(self, pipeline: Pipeline) -> bool:
        has_transform = any(isinstance(step, TransformStep) for step in pipeline.steps)
        return has_transform and isinstance(self._warehouse, ResolvedConnection)

    def _check_state_folder(self, pipeline: Pipeline) -> str | None:
        """Start the dlt State Folder afresh, keeping the old one, when its Warehouse changed.

        A Branch never moves an unstamped folder aside: its raw tables are not stage's.
        """
        tables_absent = None if self._branch is not None else self._raw_tables_absent(pipeline)
        moved = ensure_warehouse_identity(
            local_state_dir(self._project, self._name),
            warehouse_identity(self._owner.warehouse),
            tables_absent=tables_absent,
        )
        if moved is None:
            return None
        kept = moved.relative_to(self._project)
        return f"Warehouse changed for {self._name}: old dlt state kept at {kept}; starting fresh"

    def _raw_tables_absent(self, pipeline: Pipeline) -> Callable[[], bool]:
        schemas = WarehouseSchemaAdmin(
            self._project, self._kind, warehouse_identity(self._owner.warehouse)
        )
        return lambda: schemas.none_exist(self._warehouse, synced_tables(pipeline))

    def _fingerprints(self) -> StepFingerprintStore:
        store = WarehouseFingerprintStore(
            self._project, self._kind, self._warehouse, environment=self._lock_environment
        )
        return store if self._branch is None else _StageFingerprints(store)

    def _deploy_state(self) -> DeployStateStore | None:
        if self._branch is not None:
            return None
        return WarehouseDeployStateStore(
            self._project, self._kind, self._warehouse, environment=self._name
        )

    def _snapshot_store(self, *, read_only: bool = False) -> WarehouseSnapshotStore:
        return WarehouseSnapshotStore(
            self._project,
            self._kind,
            environment=self._name,
            layout=self._layout,
            read_only=read_only,
        )

    def _load_records(self) -> tuple[LoadHistory | None, LoadBaselineReader | None]:
        if self._name not in FINGERPRINT_ENVIRONMENTS:
            return None, None
        history = WarehouseLoadHistoryStore(
            self._project, self._kind, self._warehouse, environment=self._name
        )
        return history, history

    @contextmanager
    def _try_lock(self) -> Iterator[None]:
        """Try the lock once; with no DuckDB lock file no run has held it, so none is made."""
        if not isinstance(self._warehouse, ResolvedDuckDb) or not (
            warehouse_lock_file(self._project, self._warehouse.path).exists()
        ):
            yield
            return
        with ExitStack() as held:
            try:
                held.enter_context(
                    warehouse_lock(
                        self._warehouse, self._project, self._lock_environment, timeout=0
                    )
                )
            except WarehouseLocked:
                raise WarehouseBusy() from None
            yield


def _resolve(owner: Environment, env: Mapping[str, str]) -> ResolvedWarehouse:
    secrets = resolve_secret_references(env, secret_references(owner.warehouse, ()))
    return resolve_warehouse(owner.warehouse, secrets)


@dataclass(frozen=True)
class _StageFingerprints:
    """Stage's Step Fingerprints as a Branch run sees them: read, never changed."""

    store: StepFingerprintStore

    def load(self, pipeline: str) -> Mapping[str, str]:
        return self.store.load(pipeline)

    def save(self, pipeline: str, step: str, fingerprint: str) -> None:
        pass

    def forget(self, pipeline: str, steps: Collection[str]) -> None:
        pass

    def clear(self) -> None:
        pass


@dataclass(frozen=True)
class _TransformPerStep:
    """One Transform per Step, because each Step of a Branch run reads its own raw schemas."""

    by_step: Mapping[str, Transform]

    def run(self, step: TransformStep, warehouse: ResolvedWarehouse) -> TransformResult:
        return self.by_step[step.name].run(step, warehouse)


@dataclass(frozen=True)
class _ReverseSyncPerStep:
    """One Reverse Sync per Step, because each Step of a Branch run reads its own analytics."""

    by_step: Mapping[str, ReverseSync]

    def read(
        self, step: ReverseSyncStep, warehouse: ResolvedWarehouse, target: ResolvedConnection
    ) -> ReverseSyncRead:
        return self.by_step[step.name].read(step, warehouse, target)

    def apply(self, step: ReverseSyncStep, target: ResolvedConnection, diff: Diff) -> None:
        self.by_step[step.name].apply(step, target, diff)


@dataclass(frozen=True)
class _TryLockSnapshots:
    """A read-only snapshot store whose every read tries the Warehouse lock once."""

    store: WarehouseSnapshotStore
    try_lock: Callable[[], AbstractContextManager[None]]

    def load(
        self, warehouse: ResolvedWarehouse, pipeline: str, source: str, table: str
    ) -> TableShape | None:
        with self.try_lock():
            return self.store.load(warehouse, pipeline, source, table)

    def table_names(
        self, warehouse: ResolvedWarehouse, pipeline: str, source: str
    ) -> frozenset[str]:
        with self.try_lock():
            return self.store.table_names(warehouse, pipeline, source)

    def applied_record_ids(self, warehouse: ResolvedWarehouse) -> frozenset[str]:
        with self.try_lock():
            return self.store.applied_record_ids(warehouse)

    def load_treatments(
        self, warehouse: ResolvedWarehouse, pipeline: str, source: str, table: str
    ) -> Mapping[str, ColumnTreatment] | None:
        with self.try_lock():
            return self.store.load_treatments(warehouse, pipeline, source, table)

    def save(
        self,
        warehouse: ResolvedWarehouse,
        pipeline: str,
        source: str,
        table: str,
        shape: TableShape,
        *,
        applied_record_ids: Sequence[str] = (),
        treatments: Mapping[str, ColumnTreatment] | None = None,
    ) -> None:
        self.store.save(
            warehouse,
            pipeline,
            source,
            table,
            shape,
            applied_record_ids=applied_record_ids,
            treatments=treatments,
        )


@dataclass(frozen=True)
class _TryLockFreshness:
    """Freshness records whose every read and write tries the Warehouse lock once.

    A tick holds the lock per call, never across an alert's send.
    """

    store: WarehouseFreshnessStore
    try_lock: Callable[[], AbstractContextManager[None]]

    def last_loaded(self, pipeline: str, tables: Collection[str]) -> Mapping[str, datetime]:
        with self.try_lock():
            return self.store.last_loaded(pipeline, tables)

    def load(self, pipeline: str) -> Mapping[str, AlertedState]:
        with self.try_lock():
            return self.store.load(pipeline)

    def save(self, state: AlertedState) -> None:
        with self.try_lock():
            self.store.save(state)

    def forget(self, pipeline: str, tables: Collection[str]) -> None:
        with self.try_lock():
            self.store.forget(pipeline, tables)
