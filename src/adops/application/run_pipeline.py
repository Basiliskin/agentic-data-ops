import re
from collections.abc import Callable, Collection, Iterable, Mapping, MutableMapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import assert_never
from uuid import uuid4

from adops.application.document_step import (
    DocumentTables,
    SnapshotScope,
    load_document_tables,
    records_for,
)
from adops.application.heavy_reads import (
    HeavyReads,
    HeavySlotAccess,
    HeavySlotHold,
    OnUnapprovedReads,
    measure,
    reload_causes,
    slot_busy_message,
)
from adops.application.key_retype import reload_notes, tables_to_reload_for_key_retype
from adops.application.pii_cleanup import (
    snapshot_treatments,
    tables_to_reload,
    tables_to_reload_for_redaction,
    tables_to_reload_for_tightening,
)
from adops.application.ports import (
    LOADED,
    MASK,
    Clock,
    CollectionKindRefused,
    DeployStateStore,
    FreeSpace,
    HeavyReadBusy,
    LoadBaselineReader,
    LoadHistory,
    LoadRecord,
    Orchestrator,
    ProjectFiles,
    ProjectReadError,
    ResolvedCommunitySource,
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedMongo,
    ResolvedSource,
    ResolvedWarehouse,
    ReverseSync,
    ReverseSyncPreview,
    ReverseSyncRead,
    RunPlan,
    RunResult,
    RunTelemetry,
    SchemaSnapshotStore,
    SourceUnreachable,
    StepFingerprintStore,
    StepOutcome,
    StepReport,
    StepStatus,
    StepTask,
    Sync,
    SyncResult,
    TargetUnreachable,
    Transform,
    TransformResult,
    WarehouseLocked,
    WarehouseUnreachable,
    WriteFailed,
)
from adops.application.secrets import (
    resolve_connection,
    resolve_secret_references,
    resolve_source,
    resolve_warehouse,
    secret_references,
)
from adops.domain.accepted_change_record import AcceptedChangeRecord, Coverage, cover
from adops.domain.assistant_access import DEV
from adops.domain.branch_environment import (
    STAGE,
    SchemaLayout,
    branch_environment_name,
    canonical_source_json,
    canonical_step_json,
    first_changed_step,
    raw_schema_var,
    saves_stage_fingerprint,
    step_fingerprint,
    uses_raw_schema_var,
)
from adops.domain.checks import (
    VOLUME_WINDOW,
    CheckName,
    CheckResult,
    CheckStatus,
    ReverseSyncFacts,
    SourceFacts,
    evaluate_declared_checks,
    evaluate_load_checks,
    evaluate_preflight_checks,
    evaluate_reverse_sync,
    evaluate_volume_check,
)
from adops.domain.environment import CommunitySourceConnection, Environment, SourceConnection
from adops.domain.errors import PipelineValidationError
from adops.domain.free_space import (
    SKIPPED_ON_POSTGRES_NOTE,
    FreeSpaceVerdict,
    judge_free_space,
    short_message,
    unknown_note,
)
from adops.domain.heavy_policy import UnapprovedRead, refusal_text
from adops.domain.heavy_read import HeavyLimit, ReadKind
from adops.domain.loader import (
    ensure_sources_defined,
    ensure_targets_defined,
    format_path,
    load_pipeline,
    load_project_settings,
)
from adops.domain.pii import (
    EnvironmentKind,
    SampledPiiCount,
    environment_kind,
    first_keep_sync_index,
    loaded_shape,
    unmarked_source_pii,
    used_rules,
    whole_column_treatments,
)
from adops.domain.pipeline import Pipeline, Step, SyncStep, SyncTable
from adops.domain.pipeline_dependency import first_transform_index
from adops.domain.redaction import BUILTIN_RULES, RedactionRule, merge_rules
from adops.domain.reverse_sync import ReverseSyncStep
from adops.domain.reverse_sync_diff import Diff, compute_diff, preview_sample, writes_allowed
from adops.domain.schema_snapshot import (
    BreakingChange,
    BreakingChangeKind,
    TableShape,
    find_breaking_changes,
)
from adops.domain.transform import TransformStep, evaluate_dbt_tests

NOT_IN_SOURCE = SourceFacts(table_exists=False, columns=frozenset())
LIKELY_PII_NOTE = "Columns that look like personal data have no pii: setting: {columns}"
SAMPLED_PII_NOTE = (
    "Sampled values in columns with no pii: setting match personal data rules "
    "(counts only): {entries}"
)
URL_PATTERN = re.compile(r"[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE)
SNAPSHOT_STORE = "schema snapshot store"
CRASHED = TransformResult(tests=(), crashed=True, failed_models=())
_RECORD_HINT = " — add an accepted-change record for {table} to the PR"


class Segment(StrEnum):
    """The part of a Pipeline one run covers, split at its first Transform Step.

    LOADS is every Step before that Transform (the whole Pipeline when it has none); BUILDS is
    the Transform and every Step after it.
    """

    WHOLE = "whole"
    LOADS = "loads"
    BUILDS = "builds"


class StepError(Exception):
    """A Step that did not pass; its message never contains a secret value."""


class CheckFailedError(StepError):
    notes: tuple[str, ...] = ()

    def __init__(
        self, step: str, checks: Sequence[CheckResult], rows_loaded: Mapping[str, int]
    ) -> None:
        self.checks = tuple(checks)
        self.rows_loaded = dict(rows_loaded)
        failed = [check.message for check in self.checks if check.status is CheckStatus.FAIL]
        super().__init__(f"Step {step}: Checks failed: " + "; ".join(failed))


class EmptySourceTableError(CheckFailedError):
    def __init__(self, pipeline: str, step: str, table: str, checks: Sequence[CheckResult]) -> None:
        super().__init__(step, checks, {})
        self.table = table
        self.args = (f"Pipeline {pipeline}, Step {step}, table {table}: Source table is empty",)


class VolumeAnomalyError(CheckFailedError):
    """A table loaded far more or far fewer rows than its history; never retried."""


class SyncFailedError(StepError):
    pass


class SourceUnreachableError(StepError):
    def __init__(self, pipeline: str, step: str, table: str) -> None:
        self.table = table
        super().__init__(f"Pipeline {pipeline}, Step {step}, table {table}: Source is unreachable")


class CollectionKindRefusedError(StepError):
    """A MongoDB collection kind adops never reads; not retried, the Pipeline must change."""

    def __init__(self, pipeline: str, step: str, table: str, reason: str) -> None:
        self.table = table
        super().__init__(f"Pipeline {pipeline}, Step {step}, table {table}: {reason}")


class DocumentShapeError(StepError):
    """Documents that cannot load as the Pipeline describes them; only a Pipeline edit helps."""

    def __init__(self, step: str, problems: Sequence[str]) -> None:
        self.problems = tuple(problems)
        super().__init__(f"Step {step}: " + "; ".join(self.problems))


class WarehouseUnreachableError(StepError):
    def __init__(self, pipeline: str, step: str) -> None:
        super().__init__(f"Pipeline {pipeline}, Step {step}: Warehouse is unreachable")


class NotEnoughDiskSpaceError(StepError):
    """The disk cannot hold a heavy read into DuckDB; refused before any row is read, never
    retried."""

    def __init__(self, step: str, tables: Sequence[str], source_bytes: int, free: int) -> None:
        self.tables = tuple(tables)
        super().__init__(short_message(step, tables, source_bytes, free))


class HeavyReadStopError(StepError):
    """A Heavy Read with no Heavy Approval or a Stale Approval, refused outside stage and prod;
    never retried, the Pipeline must change."""

    def __init__(self, step: str, reads: Sequence[UnapprovedRead]) -> None:
        self.tables = tuple(read.table for read in reads)
        super().__init__(f"Step {step}: {refusal_text(reads)}")


class HeavyReadSlotUnavailable(StepError):
    """Another heavy read held the Heavy Read Slot for the whole wait; never retried."""

    def __init__(self, step: str, tables: Sequence[str], wait: float) -> None:
        self.tables = tuple(tables)
        super().__init__(slot_busy_message(step, tables, wait))


# The Server retries only an unreachable Source or Warehouse (ADR-0014). An unreachable Reverse
# Sync Target is deliberately not retried. Matched by exact type, so a new subclass is not retried
# until it is added here.
RETRYABLE_ERRORS = (SourceUnreachableError, WarehouseUnreachableError)


class ReverseSyncTargetUnreachableError(StepError):
    def __init__(self, pipeline: str, step: str, target: str) -> None:
        self.target = target
        super().__init__(f"Pipeline {pipeline}, Step {step}: Target {target} is unreachable")


class ReverseSyncWriteFailedError(StepError):
    def __init__(self, pipeline: str, step: str, target: str) -> None:
        self.target = target
        super().__init__(
            f"Pipeline {pipeline}, Step {step}: the write to Target {target} failed "
            "and was rolled back; the Target was left unchanged"
        )


class TransformFailedError(StepError):
    def __init__(self, pipeline: str, step: str, failed_models: Sequence[str]) -> None:
        self.failed_models = tuple(failed_models)
        models = f" (models: {', '.join(self.failed_models)})" if self.failed_models else ""
        super().__init__(f"Pipeline {pipeline}, Step {step}: dbt run failed{models}")


class TransformBusyError(StepError):
    def __init__(self, pipeline: str, step: str) -> None:
        super().__init__(
            f"Pipeline {pipeline}, Step {step}: another Transform is building the dbt project "
            "on this Warehouse; try again when it finishes"
        )


class BreakingChangeError(StepError):
    def __init__(
        self,
        step: str,
        changes: Mapping[str, Sequence[BreakingChange]],
        *,
        ask_for_record: bool = False,
    ) -> None:
        self.changes = {table: tuple(found) for table, found in changes.items()}
        super().__init__(
            f"Step {step}: "
            + "; ".join(
                f"Breaking Change in {table}: "
                + ", ".join(change.message for change in found)
                + (_RECORD_HINT.format(table=table) if ask_for_record else "")
                for table, found in self.changes.items()
            )
        )


class BranchSourcesNotParameterizedError(PipelineValidationError):
    def __init__(self, transform_step: str, source: str) -> None:
        self.source = source
        variable = raw_schema_var(source)
        schema = f"{{{{ var('{variable}', '{SchemaLayout.default().raw(source)}') }}}}"
        super().__init__(
            [
                f"Step {transform_step}: the Branch rebuilds Source {source}, but the dbt sources "
                f"do not read {variable}, so dbt would read stage's tables; set the schema of "
                f'Source {source} in sources.yml to "{schema}"'
            ]
        )


@dataclass(frozen=True)
class StepFingerprinting:
    store: StepFingerprintStore
    files: ProjectFiles


@dataclass(frozen=True)
class BranchRun:
    """A Branch Environment's run: Steps before `first_changed` are deferred to stage.

    `first_changed` is None when every Step matches stage, so nothing needs to run.
    """

    environment: str
    stage_fingerprints: Mapping[str, str]
    first_changed: int | None


@dataclass(frozen=True)
class DeployRun:
    """A stage or prod deploy's run: Steps before `start_index` are unchanged in the Environment.

    `start_index` is None when every Step is unchanged, so nothing needs to run.
    """

    start_index: int | None
    store: DeployStateStore


@dataclass(frozen=True)
class FingerprintSavingStep:
    """Saves the Step's fingerprint once the Step, Checks included, has passed.

    Just before the Step runs, it forgets the saved fingerprints of itself and every later Step,
    so after a failure exactly the passed Steps stay saved, still in Step order.
    """

    task: StepTask
    pipeline: str
    fingerprint: str
    store: StepFingerprintStore
    rerun: tuple[str, ...]

    @property
    def name(self) -> str:
        return self.task.name

    def __call__(self, sync: Sync) -> StepOutcome:
        self._in_store(lambda: self.store.forget(self.pipeline, self.rerun))
        outcome = self.task(sync)
        self._in_store(lambda: self.store.save(self.pipeline, self.name, self.fingerprint))
        return outcome

    def _in_store(self, work: Callable[[], None]) -> None:
        try:
            work()
            return
        except WarehouseUnreachable:
            failure: StepError = WarehouseUnreachableError(self.pipeline, self.name)
        except Exception as error:
            # Only the type: the store's error text may hold a Warehouse secret.
            failure = SyncFailedError(
                f"Step {self.name}: step fingerprint store: {type(error).__name__}"
            )
        raise failure


StepTimes = MutableMapping[str, tuple[datetime, datetime]]


@dataclass(frozen=True)
class TimedStep:
    """Notes when the Step started and finished by the injected Clock, whether it passed or not."""

    task: StepTask
    clock: Clock
    times: StepTimes

    @property
    def name(self) -> str:
        return self.task.name

    def __call__(self, sync: Sync) -> StepOutcome:
        started = self.clock.now()
        try:
            return self.task(sync)
        finally:
            self.times[self.name] = (started, self.clock.now())


@dataclass(frozen=True)
class AcceptedChanges:
    changes: tuple[BreakingChange, ...]
    record_ids: tuple[str, ...]


@dataclass(frozen=True)
class PlannedStep:
    step: SyncStep
    source: ResolvedSource
    warehouse: ResolvedWarehouse
    pipeline: str
    snapshot_store: SchemaSnapshotStore
    clock: Clock
    environment: str = DEV
    records: tuple[AcceptedChangeRecord, ...] = ()
    load_baseline: LoadBaselineReader | None = None
    backfill_table: str | None = None
    is_branch: bool = False
    pii_rules: Mapping[str, RedactionRule] = field(default_factory=lambda: BUILTIN_RULES)
    heavy_limit: HeavyLimit | None = None
    # Unlike backfill_table, set in every Environment: a dev backfill is still a heavy read.
    heavy_backfill_table: str | None = None
    heavy_slot: HeavySlotAccess | None = None
    free_space: FreeSpace | None = None
    on_unapproved_reads: OnUnapprovedReads | None = None

    @property
    def name(self) -> str:
        return self.step.name

    @property
    def environment_kind(self) -> EnvironmentKind:
        return environment_kind(self.environment, self.is_branch)

    def __call__(self, sync: Sync) -> StepOutcome:
        heavy = HeavyReads(
            self.step,
            measure(sync, self.step, self.source, self.warehouse),
            self.environment_kind,
            self.heavy_limit,
            self.heavy_backfill_table,
        )
        self._refuse_unapproved(heavy)
        self._report_unapproved(heavy.unapproved)
        space_notes: list[str] = []
        self._check_free_space(heavy, space_notes)
        with ExitStack() as stack:
            slot = HeavySlotHold(self.heavy_slot, self.name, stack)
            self._take_heavy_slot(slot, heavy)
            source_facts = self._guard(
                lambda: sync.preflight(self.step, self.source, self.warehouse, heavy.batched_tables)
            )
            unmarked = unmarked_source_pii(self.step.tables, source_facts)
            pii_notes = (LIKELY_PII_NOTE.format(columns=", ".join(unmarked)),) if unmarked else ()
            try:
                outcome = self._sync(sync, source_facts, heavy, slot, space_notes)
            except CheckFailedError as error:
                error.notes = (*heavy.notes, *space_notes, *pii_notes, *error.notes)
                raise
        return replace(outcome, notes=(*heavy.notes, *space_notes, *pii_notes, *outcome.notes))

    def _refuse_unapproved(self, heavy: HeavyReads) -> None:
        refused = heavy.refused
        if refused:
            raise HeavyReadStopError(self.name, refused)

    def _report_unapproved(self, reads: Sequence[UnapprovedRead]) -> None:
        if reads and self.on_unapproved_reads is not None:
            self.on_unapproved_reads(self.pipeline, self.environment, self.name, reads)

    def _check_free_space(self, heavy: HeavyReads, notes: list[str]) -> None:
        """Refuse the Step before any read when the disk cannot hold its staged tables; the
        notes say when the check was skipped for a heavy table or could not measure."""
        tables = heavy.staged_in_order
        if self.free_space is None or not tables:
            return
        if not isinstance(self.warehouse, ResolvedDuckDb):
            if not heavy.stages_a_heavy_table:
                return
            note = SKIPPED_ON_POSTGRES_NOTE
        else:
            source_bytes = heavy.staged_bytes
            free = self.free_space.free_bytes(self.warehouse, self.environment)
            verdict = judge_free_space(source_bytes, free)
            if verdict is FreeSpaceVerdict.ENOUGH:
                return
            if verdict is FreeSpaceVerdict.SHORT:
                assert source_bytes is not None and free is not None
                raise NotEnoughDiskSpaceError(self.name, tables, source_bytes, free)
            note = unknown_note(tables)
        if note not in notes:
            notes.append(note)

    def _take_heavy_slot(self, slot: HeavySlotHold, heavy: HeavyReads) -> None:
        try:
            slot.take_if_needed(heavy)
        except HeavyReadBusy as error:
            wait = 0.0 if self.heavy_slot is None else self.heavy_slot.wait
            raise HeavyReadSlotUnavailable(self.name, heavy.slot_tables, wait) from error

    def _sync(
        self,
        sync: Sync,
        source_facts: Mapping[str, SourceFacts],
        heavy: HeavyReads,
        slot: HeavySlotHold,
        space_notes: list[str],
    ) -> StepOutcome:
        checks: list[CheckResult] = []
        for table in self.step.tables:
            checks += evaluate_preflight_checks(table, source_facts.get(table.name, NOT_IN_SOURCE))
        _raise_if_only_empty_tables(self.pipeline, self.name, checks)
        _raise_if_failed(self.name, checks, {})
        documents = self._document_tables(source_facts)
        if documents is None:
            shapes = {
                table.name: loaded_shape(
                    TableShape(source_facts[table.name].column_types),
                    whole_column_treatments(table, self.environment_kind),
                )
                for table in self.step.tables
            }
            found = self._sql_changes(shapes)
            accepted = self._accept_breaking(found)
            snapshots: Collection[str] = found
        else:
            verdict = documents.verdict()
            if verdict.problems:
                raise DocumentShapeError(self.name, verdict.problems)
            accepted = self._accept_breaking(verdict.changes)
            snapshots = [name for document in documents.tables for name in document.previous]
        key_retypes = self._key_retypes(accepted)
        reloaded = self._reload_causes(accepted, snapshots, key_retypes)
        reported = {read.table for read in heavy.unapproved}
        heavy.rejudge_reloads(reloaded)
        # Before the first Warehouse change, so a refused reload leaves every table as it was.
        self._refuse_unapproved(heavy)
        self._report_unapproved(
            tuple(read for read in heavy.unapproved if read.table not in reported)
        )
        if reloaded:
            self._take_heavy_slot(slot, heavy)
            # After the wait: free disk measured before it could be up to 2 hours old.
            self._check_free_space(heavy, space_notes)
        if documents is None:
            self._relax_dropped(sync, accepted)
        dropped_notes = self._drop_for_reload(sync, reloaded, key_retypes)
        if reloaded:
            # A Mongo read starts at the saved cursor, which the reload has just cleared.
            source_facts = self._guard(
                lambda: sync.preflight(self.step, self.source, self.warehouse, heavy.batched_tables)
            )
            if documents is not None:
                documents = self._document_tables(source_facts)
        if documents is not None:
            shapes = documents.shapes_after({t: found.changes for t, found in accepted.items()})

        staged = heavy.staged_tables
        try:
            result = self._guard(lambda: sync.sync(self.step, self.source, self.warehouse, staged))
            checks += self._load_checks(result, documents, reloaded)
            sampled_notes = sampled_pii_notes(result.sampled_pii)
            try:
                _raise_if_failed(self.name, checks, result.rows_loaded)
            except CheckFailedError as error:
                error.notes = (*error.notes, *sampled_notes)
                raise
            swap_notes: tuple[str, ...] = ()
            if staged:
                swap_notes = self._guard(lambda: sync.swap(self.step, self.warehouse, staged))
        except Exception:
            self._discard(sync, staged)
            raise
        self._save_shapes(shapes, accepted)
        applied = tuple(
            f"Applied accepted-change record {record_id} in {self.environment}"
            for found in accepted.values()
            for record_id in found.record_ids
        )
        notes = (*applied, *dropped_notes, *result.notes, *swap_notes, *sampled_notes)
        return StepOutcome(tuple(checks), dict(result.rows_loaded), notes=notes)

    def _load_checks(
        self,
        result: SyncResult,
        documents: DocumentTables | None,
        reloaded: Mapping[str, ReadKind],
    ) -> list[CheckResult]:
        checks: list[CheckResult] = []
        now = self.clock.now()
        for table in self.step.tables:
            load_facts = result.load_facts.get(table.name)
            if load_facts is None:
                raise SyncFailedError(f"Step {self.name}: no load facts reported for {table.name}")
            checks += evaluate_load_checks(table, load_facts)
            checks += evaluate_declared_checks(table, load_facts, now)
        if documents is not None:
            unreported = documents.unreported_children(result.child_load_facts)
            if unreported:
                raise SyncFailedError(
                    f"Step {self.name}: no load facts reported for {unreported[0]}"
                )
            checks += documents.child_checks(result.child_load_facts)
        return checks + self._volume_checks(result.rows_loaded, reloaded)

    def _discard(self, sync: Sync, staged: frozenset[str]) -> None:
        if not staged:
            return
        # The Step's own error is what the user needs; a Staging Copy left behind by a failed
        # discard is dropped before the next staged load.
        with suppress(Exception):
            sync.discard(self.step, self.warehouse, staged)

    def _key_retypes(
        self, accepted: Mapping[str, AcceptedChanges]
    ) -> Mapping[str, BreakingChange]:
        # Only a Community key reloads its table: a retyped SQL key keeps its own column, and a
        # Mongo key goes to its Variant Column.
        if not isinstance(self.source, ResolvedCommunitySource):
            return {}
        found = {table: changes.changes for table, changes in accepted.items()}
        return tables_to_reload_for_key_retype(self.step, found)

    def _reload_causes(
        self,
        accepted: Mapping[str, AcceptedChanges],
        snapshots: Collection[str],
        key_retypes: Mapping[str, BreakingChange],
    ) -> Mapping[str, ReadKind]:
        found = {table: changes.changes for table, changes in accepted.items()}
        recorded = {
            table: self._guard(
                lambda table=table: self.snapshot_store.load_treatments(
                    self.warehouse, self.pipeline, self.step.source, table
                ),
                SNAPSHOT_STORE,
            )
            for table in snapshots
        }
        kind = self.environment_kind
        return reload_causes(
            self.step,
            tables_to_reload(self.step, found, kind),
            tables_to_reload_for_tightening(self.step, recorded, found, kind),
            tables_to_reload_for_redaction(self.step, recorded, kind, self.pii_rules),
            key_retypes,
        )

    def _drop_for_reload(
        self,
        sync: Sync,
        reloaded: Mapping[str, ReadKind],
        key_retypes: Mapping[str, BreakingChange],
    ) -> tuple[str, ...]:
        if not reloaded:
            return ()
        tables = tuple(reloaded)
        aborted = self._guard(
            lambda: sync.drop_tables_for_reload(self.step, tables, self.warehouse)
        )
        return (*reload_notes(reloaded, key_retypes), *aborted)

    def _volume_checks(
        self, rows_loaded: Mapping[str, int], reloaded: Mapping[str, ReadKind]
    ) -> list[CheckResult]:
        if self.load_baseline is None:
            return []
        return [
            self._volume_check(self.load_baseline, table, rows_loaded.get(table.name), reloaded)
            for table in self.step.tables
        ]

    def _volume_check(
        self,
        reader: LoadBaselineReader,
        table: SyncTable,
        rows_loaded: int | None,
        reloaded: Mapping[str, ReadKind],
    ) -> CheckResult:
        check = CheckName.VOLUME_ANOMALY
        if table.name in reloaded:
            cause = (
                "its primary-key retype reloads this table"
                if reloaded[table.name] is ReadKind.RELOAD_KEY_RETYPE
                else "a pii change reloads this table"
            )
            return CheckResult(
                check, table.name, CheckStatus.SKIPPED, f"{table.name}: {check} skipped — {cause}"
            )
        if table.name == self.backfill_table:
            return CheckResult(
                check,
                table.name,
                CheckStatus.SKIPPED,
                f"{table.name}: {check} skipped — a backfill run reloads this table",
            )
        # Not through _guard: an unreadable history must never fail or retry the Step.
        try:
            baseline = reader.recent_loaded_rows(
                self.pipeline, self.name, table.name, VOLUME_WINDOW
            )
        except Exception as error:
            # Only the type: the store's error text may hold a Warehouse secret.
            return CheckResult(
                check,
                table.name,
                CheckStatus.PASS,
                f"{table.name}: {check} passed — load history unreadable ({type(error).__name__})",
            )
        return evaluate_volume_check(table, rows_loaded, baseline)

    def _document_tables(self, source_facts: Mapping[str, SourceFacts]) -> DocumentTables | None:
        if not isinstance(self.source, ResolvedMongo):
            return None
        facts = {name: found.document for name, found in source_facts.items()}
        for table in self.step.tables:
            if facts[table.name] is None:
                raise SyncFailedError(
                    f"Step {self.name}: no document facts reported for {table.name}"
                )
        scope = SnapshotScope(self.snapshot_store, self.warehouse, self.pipeline, self.step.source)
        return self._guard(
            lambda: load_document_tables(scope, self.step.tables, facts, self.environment_kind),
            SNAPSHOT_STORE,
        )

    def _sql_changes(
        self, shapes: Mapping[str, TableShape]
    ) -> dict[str, tuple[BreakingChange, ...]]:
        found = {}
        for table, current in shapes.items():
            previous = self._guard(
                lambda table=table: self.snapshot_store.load(
                    self.warehouse, self.pipeline, self.step.source, table
                ),
                SNAPSHOT_STORE,
            )
            if previous is not None:
                found[table] = find_breaking_changes(previous, current)
        return found

    def _accept_breaking(
        self, found: Mapping[str, tuple[BreakingChange, ...]]
    ) -> dict[str, AcceptedChanges]:
        """The changes records accept, per table; raises if any change is still breaking."""
        breaking: dict[str, tuple[BreakingChange, ...]] = {}
        accepted: dict[str, AcceptedChanges] = {}
        for table, changes in found.items():
            if not changes:
                continue
            coverage = self._cover(table, changes)
            if coverage.uncovered:
                breaking[table] = coverage.uncovered
            else:
                accepted[table] = AcceptedChanges(changes, coverage.used_ids)
        if breaking:
            raise BreakingChangeError(self.name, breaking, ask_for_record=self.environment != DEV)
        return accepted

    def _cover(self, table: str, changes: tuple[BreakingChange, ...]) -> Coverage:
        records = [record for record in self.records if record.table == table]
        if not records:
            return Coverage(changes, ())
        applied = self._guard(
            lambda: self.snapshot_store.applied_record_ids(self.warehouse), SNAPSHOT_STORE
        )
        return cover(changes, records, applied)

    def _relax_dropped(self, sync: Sync, accepted: Mapping[str, AcceptedChanges]) -> None:
        tables = {table.name: table for table in self.step.tables}
        for name, found in accepted.items():
            self._guard(
                lambda name=name, found=found: relax_dropped_columns(
                    sync, self.step, tables[name], self.warehouse, found.changes
                )
            )

    def _save_shapes(
        self, shapes: Mapping[str, TableShape], accepted: Mapping[str, AcceptedChanges]
    ) -> None:
        for table, shape in shapes.items():
            found = accepted.get(table)
            self._guard(
                lambda table=table, shape=shape, found=found: self._save_shape(table, shape, found),
                SNAPSHOT_STORE,
            )

    def _save_shape(self, table: str, shape: TableShape, found: AcceptedChanges | None) -> None:
        self.snapshot_store.save(
            self.warehouse,
            self.pipeline,
            self.step.source,
            table,
            shape,
            applied_record_ids=() if found is None else found.record_ids,
            treatments=snapshot_treatments(self.step, table, self.environment_kind, self.pii_rules),
        )

    def _guard[T](self, call: Callable[[], T], component: str | None = None) -> T:
        try:
            return call()
        except SourceUnreachable as marker:
            failure: StepError = SourceUnreachableError(self.pipeline, self.name, marker.table)
        except CollectionKindRefused as refused:
            failure = CollectionKindRefusedError(
                self.pipeline, self.name, refused.table, refused.reason
            )
        except WarehouseUnreachable:
            failure = WarehouseUnreachableError(self.pipeline, self.name)
        except StepError as error:
            failure = error
        except Exception as error:
            where = f"{component}: " if component else ""
            message = self._redact(f"{type(error).__name__}: {error}")
            failure = SyncFailedError(f"Step {self.name}: {where}{message}")
        # Raised outside `except` so the original error, which may hold a secret, is not chained.
        raise failure

    def _redact(self, text: str) -> str:
        return _redact(text, (self.source, self.warehouse))


@dataclass(frozen=True)
class PlannedTransformStep:
    step: TransformStep
    warehouse: ResolvedWarehouse
    pipeline: str
    transform: Transform

    @property
    def name(self) -> str:
        return self.step.name

    def __call__(self, sync: Sync) -> StepOutcome:
        result = self._run()
        if result.crashed or result.failed_models:
            raise TransformFailedError(self.pipeline, self.name, result.failed_models)
        checks = evaluate_dbt_tests(result.tests)
        _raise_if_failed(self.name, checks, {})
        return StepOutcome(checks, {})

    def _run(self) -> TransformResult:
        try:
            return self.transform.run(self.step, self.warehouse)
        except WarehouseUnreachable:
            failure: StepError = WarehouseUnreachableError(self.pipeline, self.name)
        except WarehouseLocked:
            failure = TransformBusyError(self.pipeline, self.name)
        except Exception:
            # dbt's own error text may hold the Warehouse password, so none of it is kept.
            return CRASHED
        raise failure


@dataclass(frozen=True)
class PlannedReverseSyncStep:
    step: ReverseSyncStep
    warehouse: ResolvedWarehouse
    target: ResolvedConnection
    environment: str
    pipeline: str
    reverse_sync: ReverseSync

    @property
    def name(self) -> str:
        return self.step.name

    def __call__(self, sync: Sync) -> StepOutcome:
        read = self._guard(lambda: self.reverse_sync.read(self.step, self.warehouse, self.target))
        diff = compute_diff(
            read.result_rows,
            read.target_rows,
            self.step.key,
            self.step.mapping,
            self.step.delete_missing,
        )
        checks = evaluate_reverse_sync(self.step, _reverse_sync_facts(read, diff))
        _raise_if_failed(self.name, checks, {})
        written = writes_allowed(self.environment)
        if written:
            self._guard(lambda: self.reverse_sync.apply(self.step, self.target, diff))
        return StepOutcome(checks, {}, _preview(diff, written))

    def _guard[T](self, call: Callable[[], T]) -> T:
        try:
            return call()
        except TargetUnreachable:
            failure: StepError = ReverseSyncTargetUnreachableError(
                self.pipeline, self.name, self.step.target
            )
        except WriteFailed:
            failure = ReverseSyncWriteFailedError(self.pipeline, self.name, self.step.target)
        except WarehouseUnreachable:
            failure = WarehouseUnreachableError(self.pipeline, self.name)
        except Exception as error:
            message = _redact(f"{type(error).__name__}: {error}", (self.target, self.warehouse))
            failure = SyncFailedError(f"Step {self.name}: {message}")
        # Raised outside `except` so the original error, which may hold a secret, is not chained.
        raise failure


def relax_dropped_columns(
    sync: Sync,
    step: SyncStep,
    table: SyncTable,
    warehouse: ResolvedWarehouse,
    changes: Iterable[BreakingChange],
) -> tuple[str, ...]:
    """Drop NOT NULL from the accepted changes' dropped columns; returns those columns."""
    dropped = tuple(
        change.column for change in changes if change.kind is BreakingChangeKind.DROPPED
    )
    if dropped:
        # Loaded rows no longer carry these columns, so a NOT NULL copied from the Source would
        # reject every new row.
        sync.make_columns_nullable(step, table, warehouse, dropped)
    return dropped


def _reverse_sync_facts(read: ReverseSyncRead, diff: Diff) -> ReverseSyncFacts:
    return ReverseSyncFacts(
        target_table_exists=read.target_table_exists,
        missing_target_columns=read.missing_target_columns,
        result_rows=len(read.result_rows),
        duplicate_keys=read.duplicate_keys,
        null_keys=read.null_keys,
        target_rows=len(read.target_rows),
        diff_updates=len(diff.updates),
        diff_deletes=len(diff.deletes) + len(diff.kept),
    )


def _preview(diff: Diff, written: bool) -> ReverseSyncPreview:
    return ReverseSyncPreview(
        inserts=len(diff.inserts),
        updates=len(diff.updates),
        deletes=len(diff.deletes),
        kept=len(diff.kept),
        sample=preview_sample(diff),
        written=written,
    )


def _redact(text: str, connections: Iterable[ResolvedWarehouse | ResolvedSource]) -> str:
    for connection in connections:
        if isinstance(connection, ResolvedConnection):
            text = text.replace(connection.password, MASK)
        elif isinstance(connection, ResolvedMongo | ResolvedCommunitySource):
            for value in connection.secret_values():
                text = text.replace(value, MASK)
    return URL_PATTERN.sub(MASK, text)


def _raise_if_only_empty_tables(pipeline: str, step: str, checks: Sequence[CheckResult]) -> None:
    failed = [check for check in checks if check.status is CheckStatus.FAIL]
    if failed and all(check.check == CheckName.SOURCE_NOT_EMPTY for check in failed):
        raise EmptySourceTableError(pipeline, step, failed[0].table, checks)


def sampled_pii_notes(counts: Iterable[SampledPiiCount]) -> tuple[str, ...]:
    """One counts-only note for a Step's Match Counts, ordered by table, column and rule."""
    ordered = sorted(counts, key=lambda count: (count.table, count.column, count.rule))
    if not ordered:
        return ()
    return (SAMPLED_PII_NOTE.format(entries="; ".join(map(_sampled_entry, ordered))),)


def _sampled_entry(count: SampledPiiCount) -> str:
    column = f"{count.table}.{count.column}"
    if count.timed_out:
        return f"{column} {count.rule} rule skipped on column (time limit)"
    return f"{column} {count.rule} {count.hits} of {count.rows_sampled}"


def _raise_if_failed(
    step: str, checks: Sequence[CheckResult], rows_loaded: Mapping[str, int]
) -> None:
    failed = {check.check for check in checks if check.status is CheckStatus.FAIL}
    if CheckName.VOLUME_ANOMALY in failed:
        raise VolumeAnomalyError(step, checks, rows_loaded)
    if failed:
        raise CheckFailedError(step, checks, rows_loaded)


class InOrderOrchestrator:
    """Runs Steps in Pipeline order; after the first failure every later Step is skipped."""

    def execute(self, plan: RunPlan, sync: Sync) -> RunResult:
        reports: list[StepReport] = []
        for task in plan.steps:
            if reports and reports[-1].status is not StepStatus.PASSED:
                reports.append(StepReport(task.name, StepStatus.SKIPPED))
            else:
                reports.append(run_step(task, sync))
        return RunResult(plan.pipeline, plan.environment, tuple(reports))


def run_step(task: StepTask, sync: Sync) -> StepReport:
    try:
        outcome = task(sync)
    except CheckFailedError as error:
        return StepReport(
            task.name,
            StepStatus.CHECK_FAILED,
            error.checks,
            error.rows_loaded,
            str(error),
            notes=error.notes,
        )
    except StepError as error:
        return StepReport(
            task.name,
            StepStatus.FAILED,
            error=str(error),
            retryable=type(error) in RETRYABLE_ERRORS,
        )
    return StepReport(
        task.name,
        StepStatus.PASSED,
        outcome.checks,
        outcome.rows_loaded,
        preview=outcome.preview,
        notes=outcome.notes,
    )


def run_pipeline(
    pipeline_text: str,
    settings_text: str,
    environment_name: str,
    env: Mapping[str, str],
    sync: Sync,
    snapshot_store: SchemaSnapshotStore,
    clock: Clock,
    orchestrator: Orchestrator | None = None,
    transform: Transform | None = None,
    reverse_sync: ReverseSync | None = None,
    fingerprinting: StepFingerprinting | None = None,
    branch: BranchRun | None = None,
    *,
    records: Sequence[AcceptedChangeRecord] = (),
    deploy: DeployRun | None = None,
    load_history: LoadHistory | None = None,
    telemetry: RunTelemetry | None = None,
    resume_from: str | None = None,
    segment: Segment = Segment.WHOLE,
    load_baseline: LoadBaselineReader | None = None,
    backfill_table: str | None = None,
    heavy_slot: HeavySlotAccess | None = None,
    free_space: FreeSpace | None = None,
    on_unapproved_reads: OnUnapprovedReads | None = None,
) -> RunResult:
    """Run a Pipeline; a Branch run uses stage's settings under the Branch Environment's name.

    Outside dev, the Pipeline's accepted-change records let Sync Steps past the Breaking Changes
    they cover; dev accepts by hand with accept-schema. A deploy run reruns only from its start
    Step and, once it passes, marks the Pipeline's records seen in the Environment's Deploy State.
    A stage or prod run given a `load_history` records a Load Record for every Step it ran,
    and hands the same records to `telemetry`. A run given `resume_from` starts at that Step,
    reporting every earlier one as passed in an earlier try; an unknown name starts at Step 1.
    A LOADS `segment` runs and reports only the Steps before the first Transform; a BUILDS one
    starts no earlier than that Transform, reporting the Steps it skips as passed earlier.
    A stage or prod run given a `load_baseline` judges each loaded table's row count against
    its past loads, except `backfill_table`, whose Load Record is marked as a backfill.
    A Sync Step with a table that needs it holds `heavy_slot` once, before its first read.
    A Sync Step that loads a table through a Staging Copy into DuckDB first asks `free_space`
    for free disk.
    A Sync Step tells `on_unapproved_reads` of the unapproved Heavy Reads it is about to start.
    """
    if branch is not None and deploy is not None:
        raise ValueError("a run is either a Branch run or a deploy run, not both")
    if resume_from is not None and (branch is not None or deploy is not None):
        raise ValueError("only a run that is neither a Branch run nor a deploy run can resume")
    pipeline = load_pipeline(pipeline_text)
    settings = load_project_settings(settings_text)
    rules = merge_rules(settings.pii_rules)[0]
    if branch is None:
        environment = pick_environment(settings.environments, environment_name)
        first: int | None = (
            _resume_index(pipeline, resume_from) if deploy is None else deploy.start_index
        )
    else:
        if branch.environment != environment_name:
            raise ValueError("a Branch run must run under its Branch Environment's name")
        environment = stage_environment(settings.environments)
        first = branch.first_changed
    ensure_sources_defined(pipeline, environment)
    ensure_targets_defined(pipeline, environment)
    not_rerun = (
        _unchanged if deploy is not None else _deferred if branch is not None else _passed_earlier
    )
    end = _segment_end(pipeline, segment)
    if first is None:
        return RunResult(pipeline.name, environment_name, not_rerun(pipeline.steps[:end]))
    start = _segment_start(pipeline, segment, first)
    earlier = not_rerun(pipeline.steps[: min(first, end)]) + _passed_earlier(
        pipeline.steps[first:start]
    )
    pipeline_records = (
        () if environment_name == DEV else [r for r in records if r.pipeline == pipeline.name]
    )
    seen_store = deploy.store if deploy is not None and segment is not Segment.LOADS else None
    record_ids = [r.id for r in pipeline_records]
    if start >= end:
        return _marking_seen(
            RunResult(pipeline.name, environment_name, earlier), seen_store, record_ids
        )
    plan = _build_plan(
        pipeline,
        environment_name,
        environment,
        env,
        snapshot_store,
        clock,
        transform,
        reverse_sync,
        start,
        pipeline_records,
        segment,
        load_baseline,
        backfill_table,
        is_branch=branch is not None,
        pii_rules=rules,
        heavy_limit=settings.heavy_limit,
        heavy_slot=heavy_slot,
        free_space=free_space,
        on_unapproved_reads=on_unapproved_reads,
    )
    if fingerprinting is not None and saves_stage_fingerprint(environment_name):
        plan = _saving_fingerprints(plan, pipeline, fingerprinting, rules, environment.sources)
    times: StepTimes = {}
    history = load_history if saves_stage_fingerprint(environment_name) else None
    if history is not None:
        plan = _timed(plan, clock, times)
    executed = (orchestrator or InOrderOrchestrator()).execute(plan, sync)
    result = _marking_seen(
        RunResult(executed.pipeline, executed.environment, earlier + executed.steps),
        seen_store,
        record_ids,
    )
    if history is not None:
        return _recording_loads(result, pipeline, history, telemetry, times, backfill_table)
    return result


def _timed(plan: RunPlan, clock: Clock, times: StepTimes) -> RunPlan:
    steps = tuple(TimedStep(task, clock, times) for task in plan.steps)
    return RunPlan(plan.pipeline, plan.environment, steps)


def _recording_loads(
    result: RunResult,
    pipeline: Pipeline,
    history: LoadHistory,
    telemetry: RunTelemetry | None,
    times: StepTimes,
    backfill_table: str | None,
) -> RunResult:
    run_id = str(uuid4())
    records = load_records(run_id, result, pipeline, times, backfill_table)
    problems = result.problems
    try:
        history.record(records)
    except Exception as error:
        # Only the type: the store's error text may hold a Warehouse secret.
        problems = (*problems, f"load records could not be saved ({type(error).__name__})")
    if telemetry is not None:
        _exporting(telemetry, records)
    return replace(result, problems=problems, run_id=run_id)


def _exporting(telemetry: RunTelemetry, records: Sequence[LoadRecord]) -> None:
    # A down collector shows only as missing data, never as a run problem.
    try:
        telemetry.export(records)
    except Exception:
        pass


def load_records(
    run_id: str,
    result: RunResult,
    pipeline: Pipeline,
    times: StepTimes,
    backfill_table: str | None = None,
) -> tuple[LoadRecord, ...]:
    """The final result's Load Records; unchanged, deferred or earlier-passed Steps did not run."""
    steps = {step.name: step for step in pipeline.steps}
    records: list[LoadRecord] = []
    for report in result.steps:
        if report.status in (StepStatus.UNCHANGED, StepStatus.DEFERRED, StepStatus.PASSED_EARLIER):
            continue
        step = steps[report.name]
        started, finished = times.get(report.name, (None, None))
        base = LoadRecord(
            run_id,
            result.pipeline,
            result.environment,
            report.name,
            step.type,
            None,
            str(report.status),
            started,
            finished,
            None,
        )
        if isinstance(step, SyncStep):
            outcome = LOADED if report.status is StepStatus.PASSED else base.outcome
            records += (
                replace(
                    base,
                    table=table.name,
                    outcome=outcome,
                    rows_loaded=report.rows_loaded.get(table.name),
                    backfill=table.name == backfill_table,
                )
                for table in step.tables
            )
        else:
            records.append(base)
    return tuple(records)


def _marking_seen(
    result: RunResult, store: DeployStateStore | None, record_ids: Sequence[str]
) -> RunResult:
    if store is None or not result.succeeded:
        return result
    return _saving_seen_records(result, store, record_ids)


def _saving_seen_records(
    result: RunResult, store: DeployStateStore, record_ids: Sequence[str]
) -> RunResult:
    try:
        store.save_seen_records(result.pipeline, record_ids)
        return result
    except Exception as error:
        last = result.steps[-1]
        # Only the type: the store's error text may hold a Warehouse secret.
        failed = replace(
            last,
            status=StepStatus.FAILED,
            error=f"Step {last.name}: deploy state store: {type(error).__name__}",
        )
    return RunResult(result.pipeline, result.environment, result.steps[:-1] + (failed,))


def plan_branch_run(
    pipeline_text: str,
    environment: str,
    fingerprinting: StepFingerprinting,
    rules: Mapping[str, RedactionRule],
    stage_sources: Mapping[str, SourceConnection],
) -> BranchRun:
    """`stage_sources` are stage's, since the Branch compares with stage's fingerprints."""
    pipeline = load_pipeline(pipeline_text)
    stage = fingerprinting.store.load(pipeline.name)
    current = current_fingerprints(pipeline.steps, fingerprinting.files, rules, stage_sources)
    first = _branch_start(first_changed_step(current, stage), first_keep_sync_index(pipeline.steps))
    if first is not None:
        _ensure_sources_parameterized(pipeline.steps[first:], fingerprinting.files)
    return BranchRun(environment, stage, first)


def _branch_start(first_changed: int | None, first_keep: int | None) -> int | None:
    """A keep column is raw in stage, so a Branch re-syncs its Step rather than read stage's."""
    if first_changed is None or first_keep is None:
        return first_changed
    return min(first_changed, first_keep)


_NO_SOURCES: Mapping[str, SourceConnection] = {}


def current_fingerprints(
    steps: Sequence[Step],
    project_files: ProjectFiles,
    rules: Mapping[str, RedactionRule],
    sources: Mapping[str, SourceConnection] = _NO_SOURCES,
) -> tuple[tuple[str, str], ...]:
    """Each Step's name and fingerprint in Step order.

    A Transform's covers its dbt project; a Sync's covers the definitions, from the Project's
    rule library `rules`, of the Redaction Rules it names, and, when it reads a Community
    Source in `sources`, that Source's settings and manifest file.
    """
    fingerprints = []
    for step in steps:
        community = _community_source(step, sources)
        fingerprints.append(
            (
                step.name,
                step_fingerprint(
                    canonical_step_json(step),
                    _step_files(step, community, project_files),
                    used_rules(step, rules),
                    None if community is None else canonical_source_json(community),
                ),
            )
        )
    return tuple(fingerprints)


def _community_source(
    step: Step, sources: Mapping[str, SourceConnection]
) -> CommunitySourceConnection | None:
    if not isinstance(step, SyncStep):
        return None
    source = sources.get(step.source)
    return source if isinstance(source, CommunitySourceConnection) else None


def _step_files(
    step: Step, community: CommunitySourceConnection | None, project_files: ProjectFiles
) -> Mapping[str, bytes]:
    if isinstance(step, TransformStep):
        return project_files.read_tree(step.project)
    if community is not None and community.manifest is not None:
        return {community.manifest: _manifest_bytes(community.manifest, project_files)}
    return {}


def _manifest_bytes(manifest: str, project_files: ProjectFiles) -> bytes:
    file_name = manifest.rpartition("/")[2]
    found = project_files.read_tree(manifest)
    if file_name not in found:
        raise ProjectReadError(f"the Community Source manifest {manifest} is not in the Project")
    return found[file_name]


def _ensure_sources_parameterized(running: Sequence[Step], project_files: ProjectFiles) -> None:
    rebuilt: dict[str, None] = {}
    for step in running:
        if isinstance(step, SyncStep):
            rebuilt[step.source] = None
        elif isinstance(step, TransformStep):
            files = project_files.read_tree(step.project)
            for source in rebuilt:
                if not uses_raw_schema_var(files, source):
                    raise BranchSourcesNotParameterizedError(step.name, source)


def _saving_fingerprints(
    plan: RunPlan,
    pipeline: Pipeline,
    fingerprinting: StepFingerprinting,
    rules: Mapping[str, RedactionRule],
    sources: Mapping[str, SourceConnection],
) -> RunPlan:
    fingerprints = dict(current_fingerprints(pipeline.steps, fingerprinting.files, rules, sources))
    names = [step.name for step in pipeline.steps]
    steps = tuple(
        FingerprintSavingStep(
            task,
            pipeline.name,
            fingerprints[task.name],
            fingerprinting.store,
            tuple(names[names.index(task.name) :]),
        )
        for task in plan.steps
    )
    return RunPlan(plan.pipeline, plan.environment, steps)


def _deferred(steps: Sequence[Step]) -> tuple[StepReport, ...]:
    return tuple(StepReport(step.name, StepStatus.DEFERRED) for step in steps)


def _unchanged(steps: Sequence[Step]) -> tuple[StepReport, ...]:
    return tuple(StepReport(step.name, StepStatus.UNCHANGED) for step in steps)


def _passed_earlier(steps: Sequence[Step]) -> tuple[StepReport, ...]:
    return tuple(StepReport(step.name, StepStatus.PASSED_EARLIER) for step in steps)


def _segment_start(pipeline: Pipeline, segment: Segment, first: int) -> int:
    if segment is not Segment.BUILDS:
        return first
    split = first_transform_index(pipeline)
    return len(pipeline.steps) if split is None else max(first, split)


def _segment_end(pipeline: Pipeline, segment: Segment) -> int:
    split = first_transform_index(pipeline) if segment is Segment.LOADS else None
    return len(pipeline.steps) if split is None else split


def _resume_index(pipeline: Pipeline, resume_from: str | None) -> int:
    names = [step.name for step in pipeline.steps]
    return names.index(resume_from) if resume_from in names else 0


def stage_environment(environments: Mapping[str, Environment]) -> Environment:
    if STAGE not in environments:
        location = format_path(("environments", STAGE))
        raise PipelineValidationError(
            [f"{location}: a Branch run needs a stage Environment in adops.yaml, and none is set"]
        )
    return environments[STAGE]


def stage_branch_name(stage: Environment, branch: str) -> str:
    """The Branch Environment a Git branch gets, sized to fit stage's longest Source name."""
    longest_source = max(stage.sources, key=lambda name: len(name.encode()), default="")
    return branch_environment_name(branch, longest_source)


def pick_environment(environments: Mapping[str, Environment], name: str) -> Environment:
    if name not in environments:
        available = ", ".join(sorted(environments))
        location = format_path(("environments", name))
        raise PipelineValidationError(
            [f"{location}: no Environment with this name (available: {available})"]
        )
    return environments[name]


def _build_plan(
    pipeline: Pipeline,
    environment_name: str,
    environment: Environment,
    env: Mapping[str, str],
    snapshot_store: SchemaSnapshotStore,
    clock: Clock,
    transform: Transform | None,
    reverse_sync: ReverseSync | None,
    first: int = 0,
    records: Sequence[AcceptedChangeRecord] = (),
    segment: Segment = Segment.WHOLE,
    load_baseline: LoadBaselineReader | None = None,
    backfill_table: str | None = None,
    *,
    is_branch: bool = False,
    pii_rules: Mapping[str, RedactionRule] = BUILTIN_RULES,
    heavy_limit: HeavyLimit | None = None,
    heavy_slot: HeavySlotAccess | None = None,
    free_space: FreeSpace | None = None,
    on_unapproved_reads: OnUnapprovedReads | None = None,
) -> RunPlan:
    running = pipeline.steps[first : _segment_end(pipeline, segment)]
    sources = [environment.sources[step.source] for step in running if isinstance(step, SyncStep)]
    targets = [
        environment.targets[step.target] for step in running if isinstance(step, ReverseSyncStep)
    ]
    secrets = resolve_secret_references(
        env, secret_references(environment.warehouse, sources, targets)
    )
    warehouse = resolve_warehouse(environment.warehouse, secrets)
    judged = saves_stage_fingerprint(environment_name)
    baseline = load_baseline if judged else None
    backfill = backfill_table if judged else None
    steps: list[StepTask] = []
    for index, step in enumerate(running, start=first):
        if isinstance(step, SyncStep):
            source = resolve_source(environment.sources[step.source], secrets)
            tables = {table.name for table in step.tables}
            owned = (
                records_for(tables, records)
                if isinstance(source, ResolvedMongo)
                else tuple(record for record in records if record.table in tables)
            )
            steps.append(
                PlannedStep(
                    step,
                    source,
                    warehouse,
                    pipeline.name,
                    snapshot_store,
                    clock,
                    environment_name,
                    owned,
                    baseline,
                    backfill,
                    is_branch,
                    pii_rules,
                    heavy_limit,
                    backfill_table,
                    heavy_slot,
                    free_space,
                    on_unapproved_reads,
                )
            )
        elif isinstance(step, TransformStep):
            if transform is None:
                raise _missing_engine(index, "a Transform Step needs a Transform engine")
            steps.append(PlannedTransformStep(step, warehouse, pipeline.name, transform))
        elif isinstance(step, ReverseSyncStep):
            if reverse_sync is None:
                raise _missing_engine(index, "a Reverse Sync Step needs a Reverse Sync engine")
            target = resolve_connection(environment.targets[step.target], secrets)
            steps.append(
                PlannedReverseSyncStep(
                    step, warehouse, target, environment_name, pipeline.name, reverse_sync
                )
            )
        else:
            assert_never(step)
    return RunPlan(pipeline.name, environment_name, tuple(steps))


def _missing_engine(index: int, need: str) -> PipelineValidationError:
    return PipelineValidationError([f"{format_path(('steps', index))}: {need}, and none is set"])
