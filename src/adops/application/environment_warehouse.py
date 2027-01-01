from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from adops.application.pii_plan import PiiPlan
from adops.application.ports import (
    AlertedStateStore,
    DeployStateStore,
    LastLoadedReader,
    LoadBaselineReader,
    LoadHistory,
    ResolvedWarehouse,
    ReverseSync,
    SchemaSnapshotStore,
    StepFingerprintStore,
    Sync,
    Transform,
)
from adops.application.run_pipeline import StepFingerprinting
from adops.domain.branch_environment import SchemaLayout
from adops.domain.pipeline import Pipeline


class Opener(StrEnum):
    """Who opened an Environment Warehouse."""

    PERSON = "person"
    SERVER = "server"
    ASSISTANT = "assistant"


@dataclass(frozen=True)
class SyncRewind:
    """One Sync run reloads `table` from `start`, an aware datetime, as a backfill."""

    table: str
    start: datetime


class RunWarehouse(Protocol):
    """An Environment Warehouse opened for one Pipeline's run, its lock held until it closes.

    A Branch run keeps its own records under `environment` in its Branch Schema, reads stage's
    Step Fingerprints and has no Deploy State; Load Records are kept for stage and prod only.
    """

    @property
    def environment(self) -> str: ...

    @property
    def warehouse(self) -> ResolvedWarehouse: ...

    @property
    def layout(self) -> SchemaLayout: ...

    @property
    def fingerprints(self) -> StepFingerprintStore: ...

    @property
    def fingerprinting(self) -> StepFingerprinting: ...

    @property
    def deploy_state(self) -> DeployStateStore | None: ...

    @property
    def snapshots(self) -> SchemaSnapshotStore: ...

    @property
    def load_history(self) -> LoadHistory | None: ...

    @property
    def load_baseline(self) -> LoadBaselineReader | None: ...

    @property
    def state_folder_message(self) -> str | None:
        """The line to show when the dlt State Folder was started afresh, else None."""
        ...

    def sync(
        self, pipeline_file: str, rewind: SyncRewind | None = None, *, pii: PiiPlan | None = None
    ) -> Sync:
        """The Sync for the Pipeline in pipelines/<pipeline_file>.yaml, dropping and hashing
        the columns `pii` names."""
        ...

    def transform(self, first_changed: int | None = None) -> Transform:
        """The Transform for the run's Transform Steps.

        In a Branch each Step from `first_changed` on gets its own, reading its own raw
        schemas, and no Step gets one when `first_changed` is None. Outside a Branch
        `first_changed` is not used.
        """
        ...

    def reverse_sync(self, first_changed: int | None = None) -> ReverseSync:
        """The Reverse Sync for the Reverse Sync Steps; per Step in a Branch, as `transform`."""
        ...

    def step_aside(self) -> AbstractContextManager[None]:
        """For the block, let a Warehouse-wide holder (drop-branch, the Settings Marker save) in.

        On Postgres it releases the shared Warehouse-wide key, keeps the Pipeline key, and takes
        the shared key back after, waiting up to the run's lock_timeout and raising
        WarehouseLocked past it. On DuckDB it is a no-op: the file lock shuts every other holder
        out for the whole run.
        """
        ...


class ReadWarehouse(Protocol):
    """An Environment Warehouse opened to read while a run may hold its lock.

    Each snapshot load tries the lock once and raises WarehouseBusy if a run holds it.
    """

    @property
    def environment(self) -> str: ...

    @property
    def warehouse(self) -> ResolvedWarehouse: ...

    @property
    def snapshots(self) -> SchemaSnapshotStore: ...

    @property
    def alerted_state(self) -> AlertedStateStore: ...

    @property
    def last_loaded(self) -> LastLoadedReader: ...

    def sync(self, pipeline_file: str) -> Sync:
        """A Sync for the Pipeline in pipelines/<pipeline_file>.yaml, to read Source facts."""
        ...

    def hold(self) -> AbstractContextManager[None]:
        """Try the lock once for the block; WarehouseBusy if a run holds it."""
        ...


class RepairWarehouse(Protocol):
    """An Environment Warehouse opened with every run shut out, to reset its deploy records."""

    @property
    def environment(self) -> str: ...

    @property
    def warehouse(self) -> ResolvedWarehouse: ...

    @property
    def fingerprints(self) -> StepFingerprintStore: ...

    @property
    def deploy_state(self) -> DeployStateStore: ...

    def lock_is_held(self) -> bool:
        """False once the lock that shuts the runs out is lost; asks the Warehouse each time."""
        ...


class EnvironmentWarehouse(Protocol):
    """Opens one Environment's or Branch Environment's Warehouse for a run, a read or a repair.

    Raises WarehouseLocked when the wait runs out and WarehouseUnreachable when the Warehouse
    cannot be reached.
    """

    @property
    def opener(self) -> Opener: ...

    def for_run(
        self, pipeline: Pipeline, lock_timeout: float = ...
    ) -> AbstractContextManager[RunWarehouse]: ...

    def for_read(self) -> AbstractContextManager[ReadWarehouse]: ...

    def for_repair(self, wait: float) -> AbstractContextManager[RepairWarehouse]: ...
