from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

from adops.application.document_step import SnapshotScope, load_one_table, owning_table
from adops.application.heavy_reads import HeavyReads, measure, reload_causes
from adops.application.key_retype import reload_notes, tables_to_reload_for_key_retype
from adops.application.pii_cleanup import (
    snapshot_treatments,
    tables_to_reload,
    tables_to_reload_for_redaction,
    tables_to_reload_for_tightening,
)
from adops.application.ports import (
    ResolvedCommunitySource,
    ResolvedMongo,
    ResolvedSource,
    ResolvedWarehouse,
    SchemaSnapshotStore,
    Sync,
)
from adops.application.run_pipeline import (
    HeavyReadStopError,
    StepError,
    pick_environment,
    relax_dropped_columns,
)
from adops.application.secrets import (
    resolve_secret_references,
    resolve_source,
    resolve_warehouse,
    secret_references,
)
from adops.domain.accepted_change_record import AcceptedChangeRecord, cover
from adops.domain.checks import SourceFacts
from adops.domain.environment import MongoDbConnection
from adops.domain.errors import PipelineValidationError
from adops.domain.heavy_policy import UnapprovedRead
from adops.domain.heavy_read import HeavyLimit, ReadKind
from adops.domain.loader import ensure_sources_defined, load_pipeline, load_project_settings
from adops.domain.pii import (
    ColumnTreatment,
    EnvironmentKind,
    environment_kind,
    loaded_shape,
    whole_column_treatments,
)
from adops.domain.pipeline import Pipeline, SyncStep
from adops.domain.redaction import merge_rules
from adops.domain.run_log import TIMESTAMP_FORMAT, is_plain_name
from adops.domain.schema_snapshot import BreakingChange, TableShape, find_breaking_changes

# Every other Environment is only read: its next run applies the accepted-change record itself.
ACCEPTED_DIRECTLY = frozenset({EnvironmentKind.DEV, EnvironmentKind.BRANCH})
NOTHING_ACCEPTED = (
    "Nothing was accepted and no table was changed. "
    "Run accept-schema again once the heavy: line is in place."
)


class HeavyReloadRefusedError(HeavyReadStopError):
    """Accepting the change would drop a table whose reload the next run would refuse."""

    def __init__(self, step: str, reads: Sequence[UnapprovedRead]) -> None:
        super().__init__(step, reads)
        self.args = (f"{self}\n{NOTHING_ACCEPTED}",)


@dataclass(frozen=True)
class AcceptedSchema:
    pipeline: str
    environment: str
    step: str
    table: str
    shape: TableShape
    nullable_columns: tuple[str, ...] = ()
    changes: tuple[BreakingChange, ...] = ()
    reloaded_tables: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class FoundSchemaChanges:
    pipeline: str
    environment: str
    step: SyncStep
    source: str
    table: str
    shape: TableShape
    warehouse: ResolvedWarehouse
    had_previous_snapshot: bool
    changes: tuple[BreakingChange, ...]
    environment_kind: EnvironmentKind
    relaxes_dropped: bool = True
    treatments: Mapping[str, ColumnTreatment] = field(default_factory=dict)
    tightened_tables: tuple[str, ...] = ()
    redaction_changed_tables: tuple[str, ...] = ()
    refused_reloads: tuple[UnapprovedRead, ...] = ()
    key_retypes: Mapping[str, BreakingChange] = field(default_factory=dict)

    @property
    def reload_causes(self) -> Mapping[str, ReadKind]:
        """The tables that accepting this reloads, in Step order, each with its cause."""
        return reload_causes(
            self.step,
            tables_to_reload(self.step, {self.table: self.changes}, self.environment_kind),
            self.tightened_tables,
            self.redaction_changed_tables,
            tuple(self.key_retypes),
        )


@dataclass(frozen=True)
class NothingToRecord:
    pass


@dataclass(frozen=True)
class AlreadyCovered:
    record_ids: tuple[str, ...]


@dataclass(frozen=True)
class NewRecord:
    record: AcceptedChangeRecord


RecordPlan = NothingToRecord | AlreadyCovered | NewRecord


def find_schema_changes(
    pipeline_text: str,
    settings_text: str,
    settings_environment_name: str,
    table: str,
    env: Mapping[str, str],
    sync: Sync,
    snapshot_store: SchemaSnapshotStore,
    environment_name: str | None = None,
) -> FoundSchemaChanges:
    """Compare the shape a table now loads with, after pii:, with its snapshot; change nothing.

    Sources and secrets come from the settings Environment; the result is reported under
    environment_name, so a Branch can use stage's settings under its own name, and pii: is
    applied as it is in that Branch.
    """
    pipeline = load_pipeline(pipeline_text)
    settings = load_project_settings(settings_text)
    environment = pick_environment(settings.environments, settings_environment_name)
    ensure_sources_defined(pipeline, environment)
    document_sources = {
        name
        for name, connection in environment.sources.items()
        if isinstance(connection, MongoDbConnection)
    }
    step = _only_step_with(pipeline, table, document_sources)
    [owner] = step.tables

    source_connection = environment.sources[step.source]
    secrets = resolve_secret_references(
        env, secret_references(environment.warehouse, [source_connection])
    )
    source = resolve_source(source_connection, secrets)
    warehouse = resolve_warehouse(environment.warehouse, secrets)
    # Nothing is loaded here, so no read row needs to be kept.
    facts = sync.preflight(step, source, warehouse, frozenset({owner.name}))[owner.name]
    if not facts.table_exists:
        raise _not_in_source(step, table)

    kind = environment_kind(
        environment_name or settings_environment_name, environment_name is not None
    )
    if isinstance(source, ResolvedMongo):
        scope = SnapshotScope(snapshot_store, warehouse, pipeline.name, step.source)
        shape, previous, changes = _document_table_changes(scope, step, facts, table, kind)
    else:
        shape = loaded_shape(TableShape(facts.column_types), whole_column_treatments(owner, kind))
        previous = snapshot_store.load(warehouse, pipeline.name, step.source, table)
        changes = () if previous is None else find_breaking_changes(previous, shape)
    rules, _ = merge_rules(settings.pii_rules)
    recorded = (
        {}
        if previous is None
        else {table: snapshot_store.load_treatments(warehouse, pipeline.name, step.source, table)}
    )
    found = FoundSchemaChanges(
        pipeline.name,
        environment_name or settings_environment_name,
        step,
        step.source,
        table,
        shape,
        warehouse,
        previous is not None,
        changes,
        kind,
        relaxes_dropped=not isinstance(source, ResolvedMongo),
        treatments=snapshot_treatments(step, table, kind, rules),
        tightened_tables=tables_to_reload_for_tightening(step, recorded, {table: changes}, kind),
        redaction_changed_tables=tables_to_reload_for_redaction(step, recorded, kind, rules),
        key_retypes=_key_retypes(step, source, table, changes),
    )
    return replace(
        found, refused_reloads=_refused_reloads(found, sync, source, settings.heavy_limit)
    )


def _key_retypes(
    step: SyncStep, source: ResolvedSource, table: str, changes: tuple[BreakingChange, ...]
) -> Mapping[str, BreakingChange]:
    # Only a Community key reloads its table: a retyped SQL key keeps its own column, and a
    # Mongo key goes to its Variant Column.
    if not isinstance(source, ResolvedCommunitySource):
        return {}
    return tables_to_reload_for_key_retype(step, {table: changes})


def _refused_reloads(
    found: FoundSchemaChanges, sync: Sync, source: ResolvedSource, limit: HeavyLimit | None
) -> tuple[UnapprovedRead, ...]:
    """The reloads a run in this Environment would refuse; measured only when accepting here
    would really drop a table."""
    causes = found.reload_causes
    if not causes or found.environment_kind not in ACCEPTED_DIRECTLY:
        return ()
    facts = measure(sync, found.step, source, found.warehouse)
    heavy = HeavyReads(found.step, facts, found.environment_kind, limit)
    heavy.rejudge_reloads(causes)
    return heavy.refused


def refuse_heavy_reloads(found: FoundSchemaChanges) -> None:
    """Raise when accepting would drop a table that the next run may not read again."""
    if found.refused_reloads:
        raise HeavyReloadRefusedError(found.step.name, found.refused_reloads)


def _document_table_changes(
    scope: SnapshotScope, step: SyncStep, facts: SourceFacts, table: str, kind: EnvironmentKind
) -> tuple[TableShape, TableShape | None, tuple[BreakingChange, ...]]:
    """The shape to accept for a main or Child table, judged by the document rules."""
    [owner] = step.tables
    if facts.document is None:
        raise StepError(f"Step {step.name}: no document facts reported for {owner.name}")
    document = load_one_table(scope, owner, facts.document, table, kind)
    previous = document.previous.get(table)
    if previous is None and table not in facts.document.tables:
        raise _not_in_source(step, table)
    changes = document.verdict.changes.get(table, ())
    return document.shape_after(table, changes), previous, changes


def _not_in_source(step: SyncStep, table: str) -> StepError:
    return StepError(
        f"Step {step.name}: {table} not found in Source {step.source}; nothing accepted"
    )


def apply_schema_acceptance(
    found: FoundSchemaChanges, sync: Sync, snapshot_store: SchemaSnapshotStore
) -> AcceptedSchema:
    """Relax dropped columns' NOT NULL, reload pii-changed or key-retyped tables, then save the
    new snapshot.

    Document tables skip the relaxing: their columns are never loaded NOT NULL. The reload
    comes before the save, so a failed reload leaves the change, the tightened pii treatment
    or the changed redaction to be found again. A refused heavy reload changes nothing.
    """
    refuse_heavy_reloads(found)
    dropped = (
        relax_dropped_columns(
            sync, found.step, found.step.tables[0], found.warehouse, found.changes
        )
        if found.relaxes_dropped
        else ()
    )
    causes = found.reload_causes
    reloaded = tuple(causes)
    notes = (
        (
            *reload_notes(causes, found.key_retypes),
            *sync.drop_tables_for_reload(found.step, reloaded, found.warehouse),
        )
        if reloaded
        else ()
    )
    snapshot_store.save(
        found.warehouse,
        found.pipeline,
        found.source,
        found.table,
        found.shape,
        treatments=found.treatments,
    )
    return AcceptedSchema(
        found.pipeline,
        found.environment,
        found.step.name,
        found.table,
        found.shape,
        dropped,
        found.changes,
        reloaded,
        notes,
    )


def accept_schema(
    pipeline_text: str,
    settings_text: str,
    settings_environment_name: str,
    table: str,
    env: Mapping[str, str],
    sync: Sync,
    snapshot_store: SchemaSnapshotStore,
    environment_name: str | None = None,
) -> AcceptedSchema:
    """Record a table's current Source shape as its accepted snapshot in one Environment."""
    found = find_schema_changes(
        pipeline_text,
        settings_text,
        settings_environment_name,
        table,
        env,
        sync,
        snapshot_store,
        environment_name,
    )
    return apply_schema_acceptance(found, sync, snapshot_store)


def plan_accepted_record(
    pipeline_name: str,
    table: str,
    changes: tuple[BreakingChange, ...],
    existing_records: Iterable[AcceptedChangeRecord],
    now: datetime,
) -> RecordPlan:
    """Decide whether found changes need a new accepted-change record."""
    if not changes:
        return NothingToRecord()
    same_table = [
        record
        for record in existing_records
        if record.pipeline == pipeline_name and record.table == table
    ]
    coverage = cover(changes, same_table, applied_ids=())
    if not coverage.uncovered:
        return AlreadyCovered(coverage.used_ids)
    if not is_plain_name(table):
        raise PipelineValidationError(
            [f"{table}: an accepted-change record needs a plain table name (a-z, 0-9, _)"]
        )
    record_id = f"{now.astimezone(UTC).strftime(TIMESTAMP_FORMAT)}-{pipeline_name}-{table}"
    return NewRecord(AcceptedChangeRecord(record_id, pipeline_name, table, changes))


def _only_step_with(pipeline: Pipeline, table: str, document_sources: Collection[str]) -> SyncStep:
    """The one Step copying `table`, keeping only that table, or the main table it is a Child of."""
    owners = [
        (step, owner)
        for step in pipeline.steps
        if isinstance(step, SyncStep)
        for owner in [_owner(step, table, step.source in document_sources)]
        if owner is not None
    ]
    if not owners:
        raise PipelineValidationError([f"{table}: no Step in Pipeline {pipeline.name} copies it"])
    if len(owners) > 1:
        names = ", ".join(step.name for step, _owner_name in owners)
        raise PipelineValidationError([f"{table}: copied by more than one Step ({names})"])
    [(step, owner)] = owners
    return step.model_copy(update={"tables": [t for t in step.tables if t.name == owner]})


def _owner(step: SyncStep, table: str, has_child_tables: bool) -> str | None:
    names = [t.name for t in step.tables]
    if has_child_tables:
        return owning_table(names, table)
    return table if table in names else None
