from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable
from urllib.parse import unquote, urlsplit

from adops.domain.accepted_change_record import AcceptedChangeRecord
from adops.domain.checks import CheckResult, LoadFacts, SourceFacts
from adops.domain.deploy_rerun import DeployState
from adops.domain.document_shape import ChildLoadFacts
from adops.domain.freshness import AlertedState
from adops.domain.heavy_read import HeavyFacts
from adops.domain.pii import ColumnTreatment, SampledPiiCount
from adops.domain.pipeline import SyncStep, SyncTable
from adops.domain.reverse_sync import ReverseSyncStep
from adops.domain.reverse_sync_diff import Diff, PreviewSample, Row
from adops.domain.schema_snapshot import TableShape
from adops.domain.transform import DbtTestFacts, TransformStep

MASK = "***"


@dataclass(frozen=True)
class ResolvedConnection:
    """A SQL database connection with its Secret Reference resolved; the password never prints."""

    host: str
    port: int
    database: str
    user: str
    password: str = field(repr=False)
    kind: str = "postgres"

    def __repr__(self) -> str:
        return (
            f"ResolvedConnection(host={self.host!r}, port={self.port!r}, "
            f"database={self.database!r}, user={self.user!r}, password={MASK!r}, "
            f"kind={self.kind!r})"
        )


@dataclass(frozen=True)
class ResolvedDuckDb:
    """A DuckDB Warehouse file, with the path exactly as the Project settings wrote it."""

    path: str


type ResolvedWarehouse = ResolvedConnection | ResolvedDuckDb


@dataclass(frozen=True)
class ResolvedMongo:
    """A MongoDB Source with its connection string resolved; the string never prints."""

    connection_string: str = field(repr=False)
    database: str
    kind: str = "mongodb"

    def __repr__(self) -> str:
        return (
            f"ResolvedMongo(connection_string={MASK!r}, database={self.database!r}, "
            f"kind={self.kind!r})"
        )

    def secret_values(self) -> tuple[str, ...]:
        """The connection string and the password inside it, raw and percent-decoded.

        A driver error may quote only `user:password@host`, which no URL pattern catches.
        """
        password = urlsplit(self.connection_string).password
        values = {self.connection_string}
        if password:
            values |= {password, unquote(password)}
        return tuple(sorted(values, key=len, reverse=True))


@dataclass(frozen=True)
class ResolvedCommunitySource:
    """A Community Source with every `<key>_env` in its config replaced by `<key>: value`.

    Exactly one of `connector` and `manifest` is set; `version` pins it. The config and the
    resolved secrets never print.
    """

    connector: str | None
    manifest: str | None
    version: str
    config: Mapping[str, object] = field(repr=False)
    secrets: tuple[str, ...] = field(default=(), repr=False)
    kind: str = "airbyte"

    @property
    def label(self) -> str:
        return self.connector or self.manifest or ""

    def __repr__(self) -> str:
        return (
            f"ResolvedCommunitySource(connector={self.connector!r}, "
            f"manifest={self.manifest!r}, version={self.version!r}, config={MASK!r}, "
            f"kind={self.kind!r})"
        )

    def secret_values(self) -> tuple[str, ...]:
        """Every non-empty resolved secret, longest first so no part of a longer one stays."""
        return tuple(sorted({value for value in self.secrets if value}, key=len, reverse=True))


type ResolvedSource = ResolvedConnection | ResolvedMongo | ResolvedCommunitySource


class ConnectorNotInstalledError(Exception):
    """The pinned connector has no Connector Install yet; holds only its label and version."""

    def __init__(self, label: str, version: str) -> None:
        super().__init__(label, version)
        self.label = label
        self.version = version


class SourceUnreachable(Exception):
    """A Sync could not connect to the Source; it names the table and holds no driver text."""

    def __init__(self, table: str) -> None:
        super().__init__(table)
        self.table = table


class WarehouseUnreachable(Exception):
    """An adapter could not connect to the Warehouse; it holds no driver text."""


class WarehouseBusy(WarehouseUnreachable):
    """Another process holds the Warehouse file right now; holds no driver text or path."""


class WarehouseLocked(Exception):
    """Another run kept the Warehouse locked for the whole wait; names no DSN or file path."""

    def __init__(self, environment: str, waited_seconds: float) -> None:
        minutes = waited_seconds // 60
        super().__init__(
            f"Another run is using the {environment} Warehouse; "
            f"gave up after {minutes:.0f} minutes."
        )
        self.environment = environment


class TargetUnreachable(Exception):
    """A Reverse Sync could not connect to its Target; it holds no driver text."""


class WriteFailed(Exception):
    """A Reverse Sync write was rolled back and left the Target unchanged; no driver text."""


class CollectionKindRefused(Exception):
    """A Sync will not read this MongoDB collection at all; `reason` holds no Source text."""

    def __init__(self, table: str, reason: str) -> None:
        super().__init__(table, reason)
        self.table = table
        self.reason = reason


class HeavyReadBusy(Exception):
    """Another heavy read kept the Heavy Read Slot for the whole wait; names no DSN or path."""


class HeavyReadSlot(Protocol):
    """The one heavy read a Server or Project allows at a time."""

    def hold(
        self,
        wait: float,
        on_wait: Callable[[], None],
        step_aside: Callable[[], AbstractContextManager[None]],
    ) -> AbstractContextManager[None]:
        """Hold the slot for the block, trying once and then polling until `wait` runs out.

        Calls `on_wait` once when it first finds the slot busy and sleeps only inside
        `step_aside()`. Raises HeavyReadBusy when the wait runs out; a wait of 0 tries once.
        """
        ...


class FreeSpace(Protocol):
    """The free disk a staged load into a DuckDB Warehouse can use."""

    def free_bytes(self, warehouse: ResolvedDuckDb, environment: str) -> int | None:
        """The smaller of the free bytes by the Warehouse file and by the Environment's dlt
        state folder; None when either cannot be measured."""
        ...


@dataclass(frozen=True)
class SyncResult:
    rows_loaded: Mapping[str, int]
    load_facts: Mapping[str, LoadFacts]
    notes: tuple[str, ...] = ()
    child_load_facts: Mapping[str, ChildLoadFacts] = field(default_factory=dict)
    sampled_pii: tuple[SampledPiiCount, ...] = ()


@runtime_checkable
class Sync(Protocol):
    """Copies a Step's allowlisted tables from a Source into the Warehouse and measures them."""

    def heavy_facts(
        self,
        step: SyncStep,
        table: SyncTable,
        source: ResolvedSource,
        warehouse: ResolvedWarehouse,
    ) -> HeavyFacts:
        """Measure one table from Source statistics, reading no rows; None for what it can't."""
        ...

    def preflight(
        self,
        step: SyncStep,
        source: ResolvedSource,
        warehouse: ResolvedWarehouse,
        batched: frozenset[str],
    ) -> Mapping[str, SourceFacts]:
        """Measure the Step's tables before any load; a `batched` table's rows are not kept,
        so its load reads them again a Batch at a time."""
        ...

    def sync(
        self,
        step: SyncStep,
        source: ResolvedSource,
        warehouse: ResolvedWarehouse,
        staged: frozenset[str],
    ) -> SyncResult:
        """Load the Step's tables; a `staged` table goes into its Staging Copy, measured there,
        and stays out of sight until `swap`."""
        ...

    def swap(
        self, step: SyncStep, warehouse: ResolvedWarehouse, staged: frozenset[str]
    ) -> tuple[str, ...]:
        """Make each staged table's Staging Copy the visible table, then drop the copy.

        The returned notes say what went wrong after the new rows became visible.
        """
        ...

    def discard(self, step: SyncStep, warehouse: ResolvedWarehouse, staged: frozenset[str]) -> None:
        """Drop the staged tables' Staging Copies and keep yesterday's tables."""
        ...

    def make_columns_nullable(
        self,
        step: SyncStep,
        table: SyncTable,
        warehouse: ResolvedWarehouse,
        columns: Collection[str],
    ) -> None:
        """Let loaded columns that the Source no longer has hold NULL in the Warehouse."""
        ...

    def drop_tables_for_reload(
        self, step: SyncStep, tables: Collection[str], warehouse: ResolvedWarehouse
    ) -> tuple[str, ...]:
        """Drop the tables, their Child tables and saved cursors so the next sync reloads them.

        Returns notes on any unfinished load it threw away; repeating it changes nothing.
        """
        ...


@dataclass(frozen=True)
class TransformResult:
    """What one dbt build measured; it carries model and test names only, never dbt's text."""

    tests: tuple[DbtTestFacts, ...]
    crashed: bool
    failed_models: tuple[str, ...]


@runtime_checkable
class Transform(Protocol):
    """Runs a Transform Step's dbt models and tests in the Warehouse and reports what happened."""

    def run(self, step: TransformStep, warehouse: ResolvedWarehouse) -> TransformResult: ...


@dataclass(frozen=True)
class ReverseSyncRead:
    """The dbt result rows (dbt column names), the Target's rows (Target column names), measured.

    `duplicate_keys` and `null_keys` count rows of the dbt result.
    """

    result_rows: tuple[Row, ...]
    target_rows: tuple[Row, ...]
    target_table_exists: bool
    missing_target_columns: tuple[str, ...]
    duplicate_keys: int
    null_keys: int


@runtime_checkable
class ReverseSync(Protocol):
    """Reads a dbt result from the Warehouse and applies a computed Diff to a Target table."""

    def read(
        self, step: ReverseSyncStep, warehouse: ResolvedWarehouse, target: ResolvedConnection
    ) -> ReverseSyncRead: ...

    def apply(self, step: ReverseSyncStep, target: ResolvedConnection, diff: Diff) -> None:
        """Apply exactly `diff` in one transaction."""
        ...


@runtime_checkable
class SchemaSnapshotStore(Protocol):
    """Keeps each Source table's last accepted shape in the Warehouse, and the ids of the
    accepted-change records the Environment has applied; it never judges a change."""

    def load(
        self, warehouse: ResolvedWarehouse, pipeline: str, source: str, table: str
    ) -> TableShape | None: ...

    def table_names(
        self, warehouse: ResolvedWarehouse, pipeline: str, source: str
    ) -> frozenset[str]: ...

    def applied_record_ids(self, warehouse: ResolvedWarehouse) -> frozenset[str]: ...

    def load_treatments(
        self, warehouse: ResolvedWarehouse, pipeline: str, source: str, table: str
    ) -> Mapping[str, ColumnTreatment] | None:
        """The pii treatments saved with the table's snapshot; None when none were saved."""
        ...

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
        """Store the shape, its treatments and the record ids atomically, or none of them."""
        ...


@runtime_checkable
class StepFingerprintStore(Protocol):
    """Keeps each Step's Step Fingerprint from its Environment's last passing run, in Step order."""

    def load(self, pipeline: str) -> Mapping[str, str]: ...

    def save(self, pipeline: str, step: str, fingerprint: str) -> None: ...

    def forget(self, pipeline: str, steps: Collection[str]) -> None:
        """Delete the saved fingerprints of these Steps; other Steps keep theirs."""
        ...

    def clear(self) -> None:
        """Forget every saved Step Fingerprint, so the next deploy runs in full."""
        ...


@runtime_checkable
class LastLoadedReader(Protocol):
    def last_loaded(self, pipeline: str, tables: Collection[str]) -> Mapping[str, datetime]:
        """Each table's latest Loaded Sync record; a table never Loaded is left out."""
        ...


@runtime_checkable
class AlertedStateStore(Protocol):
    """Keeps each table's Alerted State between Freshness Checker passes."""

    def load(self, pipeline: str) -> Mapping[str, AlertedState]: ...

    def save(self, state: AlertedState) -> None: ...

    def forget(self, pipeline: str, tables: Collection[str]) -> None: ...


@runtime_checkable
class DeployStateStore(Protocol):
    """An Environment's Deploy State: its Settings Marker and the record ids it has run with."""

    def load(self) -> DeployState: ...

    def save_seen_records(self, pipeline: str, record_ids: Collection[str]) -> None:
        """Add the ids to the seen ones; ids seen before stay seen."""
        ...

    def save_marker(self, marker: str) -> None: ...

    def clear(self) -> None:
        """Forget the Settings Marker and every seen record id."""
        ...


@runtime_checkable
class ProjectFiles(Protocol):
    def read_tree(self, relative_dir: str) -> Mapping[str, bytes]:
        """Every file under a Project folder, keyed by its POSIX path relative to that folder;
        a file's path gives that one file, keyed by its name."""
        ...


class ProjectReadError(Exception):
    """A Project file a run needs is missing; the message names it relative to the Project."""


class ProjectSource(Protocol):
    """The Project a run reads: its settings, its Pipelines, its records and its variables."""

    def settings_text(self) -> str: ...

    def pipeline_stems(self) -> list[str]:
        """The stems of pipelines/*.yaml, in name order."""
        ...

    def pipeline_text(self, stem: str) -> str:
        """The text of pipelines/<stem>.yaml."""
        ...

    def accepted_records(self) -> Sequence[AcceptedChangeRecord]: ...

    def env(self) -> dict[str, str]:
        """The Project's variables, the process environment winning over its .env."""
        ...

    def secret_values(self) -> list[str]:
        """The values to mask in what a run reports; best effort, empty when unreadable."""
        ...


@runtime_checkable
class Clock(Protocol):
    def now(self) -> datetime:
        """The current moment, timezone-aware."""
        ...


class StepStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    CHECK_FAILED = "check_failed"
    SKIPPED = "skipped"
    DEFERRED = "deferred"
    UNCHANGED = "unchanged"
    PASSED_EARLIER = "passed_earlier"


SUCCEEDED = frozenset(
    {StepStatus.PASSED, StepStatus.DEFERRED, StepStatus.UNCHANGED, StepStatus.PASSED_EARLIER}
)


@dataclass(frozen=True)
class ReverseSyncPreview:
    """How many Target rows a Reverse Sync changes, with a key-only sample; never row values."""

    inserts: int
    updates: int
    deletes: int
    kept: int
    sample: PreviewSample
    written: bool


@dataclass(frozen=True)
class StepReport:
    name: str
    status: StepStatus
    checks: tuple[CheckResult, ...] = ()
    rows_loaded: Mapping[str, int] = field(default_factory=dict)
    error: str | None = None
    preview: ReverseSyncPreview | None = None
    retryable: bool = False
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class StepOutcome:
    checks: tuple[CheckResult, ...]
    rows_loaded: Mapping[str, int]
    preview: ReverseSyncPreview | None = None
    notes: tuple[str, ...] = ()


class StepTask(Protocol):
    """One Step, ready to run, with everything it needs bound in. Raises StepError on failure."""

    @property
    def name(self) -> str: ...

    def __call__(self, sync: Sync) -> StepOutcome: ...


@dataclass(frozen=True)
class RunPlan:
    pipeline: str
    environment: str
    steps: tuple[StepTask, ...]


@dataclass(frozen=True)
class RunResult:
    pipeline: str
    environment: str
    steps: tuple[StepReport, ...]
    problems: tuple[str, ...] = ()
    run_id: str | None = None

    @property
    def succeeded(self) -> bool:
        return all(step.status in SUCCEEDED for step in self.steps)

    @property
    def retryable(self) -> bool:
        first_failure = next((s for s in self.steps if s.status not in SUCCEEDED), None)
        return first_failure is not None and first_failure.retryable

    def resume_from(self, previous: str | None) -> str | None:
        """The Step a retry starts at: the Failed Step, but never a Step before `previous`.

        A run that fails before any Step runs, such as at the Warehouse lock, reports its first
        Step as failed; keeping the further `previous` stops that from rewinding the retry.
        """
        names = [step.name for step in self.steps]
        failed = next((i for i, s in enumerate(self.steps) if s.status not in SUCCEEDED), None)
        if failed is None:
            return None
        if previous in names and names.index(previous) > failed:
            return previous
        return names[failed]


LOADED = "loaded"


@dataclass(frozen=True)
class LoadRecord:
    """One Step's result in one stage or prod run; a Sync Step has one record per table.

    `outcome` is LOADED for a table of a passed Sync Step, otherwise the Step's status.
    Times are None for a Step that never started. `backfill` marks the table a backfill rewound.
    """

    run_id: str
    pipeline: str
    environment: str
    step: str
    step_kind: str
    table: str | None
    outcome: str
    started_at: datetime | None
    finished_at: datetime | None
    rows_loaded: int | None
    backfill: bool = False


@runtime_checkable
class LoadHistory(Protocol):
    def record(self, records: Sequence[LoadRecord]) -> None: ...


@runtime_checkable
class LoadBaselineReader(Protocol):
    def recent_loaded_rows(self, pipeline: str, step: str, table: str, limit: int) -> list[int]:
        """Rows loaded by the table's last `limit` Loaded, non-backfill records, newest first.

        Records without a row count are left out.
        """
        ...


@runtime_checkable
class RunTelemetry(Protocol):
    def export(self, records: Sequence[LoadRecord]) -> None: ...

    def export_result_lines(
        self,
        run_id: str,
        pipeline: str,
        environment: str,
        lines: Iterable[str],
        secret_values: Iterable[str],
    ) -> None:
        """Send a recorded run's result lines, masking every one of `secret_values`."""
        ...

    def shutdown(self, timeout_seconds: float) -> None:
        """Flush and stop, giving up after about `timeout_seconds`."""
        ...


class RunLogWriter(Protocol):
    def write(self, environment: str, pipeline: str, timestamp: datetime, text: str) -> str | None:
        """The written Run Log's name; None when it was not written or is already pruned."""
        ...


@runtime_checkable
class Orchestrator(Protocol):
    def execute(self, plan: RunPlan, sync: Sync) -> RunResult: ...
