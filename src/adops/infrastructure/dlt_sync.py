import logging
import shutil
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, ClassVar

import dlt
import sqlalchemy as sa
from dlt.common.destination import Destination
from dlt.common.normalizers.naming.snake_case import NamingConvention
from dlt.destinations.sql_client import SqlClientBase
from dlt.extract.items_transform import MapItem
from dlt.pipeline.exceptions import PipelineStepFailed
from dlt.pipeline.helpers import retry_schema_update
from dlt.sources.sql_database import sql_table

from adops.application.pii_plan import PiiPlan
from adops.application.ports import (
    CollectionKindRefused,
    ResolvedCommunitySource,
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedMongo,
    ResolvedSource,
    ResolvedWarehouse,
    SourceUnreachable,
    SyncResult,
    WarehouseBusy,
    WarehouseUnreachable,
)
from adops.application.run_pipeline import SyncFailedError
from adops.domain.branch_environment import SchemaLayout
from adops.domain.checks import LoadFacts, SourceFacts, SyncMode
from adops.domain.document_shape import ChildLoadFacts, is_child_table
from adops.domain.heavy_read import HeavyFacts
from adops.domain.pii import is_unmarked_column
from adops.domain.pipeline import (
    AcceptedValuesCheck,
    DeclaredCheck,
    FreshnessCheck,
    NotNullCheck,
    SyncStep,
    SyncTable,
)
from adops.domain.redaction import RuleTimedOut
from adops.domain.schema_snapshot import DLT_COLUMN_PREFIX, normalize_column_type
from adops.infrastructure import staging_load
from adops.infrastructure.airbyte_connector import ConnectorInstallFailed
from adops.infrastructure.community_feed import CommunityFeed, CountedRead
from adops.infrastructure.dlt_state_folder import switched_away
from adops.infrastructure.mongo_cursor import cursor_bound, cursor_path, rewind_start, saved_cursor
from adops.infrastructure.mongo_feed import FedTable, MongoFeed, pii_key
from adops.infrastructure.mongo_source import CursorBound
from adops.infrastructure.pii_reset import reset_table
from adops.infrastructure.pii_rows import (
    Treatments,
    apply_row,
    dropped,
    plan_marker,
    text_hints,
)
from adops.infrastructure.pii_sample import PiiSampleCounter
from adops.infrastructure.source_statistics import measure_table

NAMING = NamingConvention()
SOURCE_CONNECT_TIMEOUT_SECONDS = 10
DUCKDB_FILE_LOCKED = "Could not set lock on file"
DLT_TABLE_PREFIX = "_dlt_"
PII_MARKER_FILE = "adops_pii_marker"
NO_PII = plan_marker({})
DEFAULT_LAYOUT = SchemaLayout.default()
# Pipelines loading into one raw schema at once race to create it and its tables; dlt documents
# a retried load as safe, since it re-reads the Warehouse and applies only what is missing.
SCHEMA_RACE_ATTEMPTS = 5
is_schema_race = retry_schema_update()


def _silence_dlt_logger() -> None:
    # dlt logs load failures with tracebacks and row values to its own stderr handler
    # (propagate=False). It reuses the first handler it finds, so a lone NullHandler keeps
    # it quiet even after dlt resets the level on every pipeline.
    dlt_logger = logging.getLogger("dlt")
    for handler in dlt_logger.handlers[:]:
        dlt_logger.removeHandler(handler)
    dlt_logger.addHandler(logging.NullHandler())
    dlt_logger.propagate = False
    dlt_logger.setLevel(logging.CRITICAL + 1)


_silence_dlt_logger()


class MissingCommunityFeedError(RuntimeError):
    """A DltSync built without a CommunityFeed was given a Community Source."""


class UnknownConnectionKindError(ValueError):
    def __init__(self, role: str, kind: str, known: Mapping[str, Any]) -> None:
        super().__init__(f"unknown {role} kind {kind!r} (known: {', '.join(sorted(known))})")


def _postgres_engine(connection: ResolvedConnection) -> sa.Engine:
    return sa.create_engine(
        sa.URL.create(
            "postgresql+psycopg",
            username=connection.user,
            password=connection.password,
            host=connection.host,
            port=connection.port,
            database=connection.database,
        ),
        connect_args={"connect_timeout": SOURCE_CONNECT_TIMEOUT_SECONDS},
    )


def _mysql_engine(connection: ResolvedConnection) -> sa.Engine:
    return sa.create_engine(
        sa.URL.create(
            "mysql+pymysql",
            username=connection.user,
            password=connection.password,
            host=connection.host,
            port=connection.port,
            database=connection.database,
        ),
        connect_args={"connect_timeout": SOURCE_CONNECT_TIMEOUT_SECONDS},
    )


def _mssql_engine(connection: ResolvedConnection) -> sa.Engine:
    return sa.create_engine(
        sa.URL.create(
            "mssql+pymssql",
            username=connection.user,
            password=connection.password,
            host=connection.host,
            port=connection.port,
            database=connection.database,
        ),
        connect_args={"login_timeout": SOURCE_CONNECT_TIMEOUT_SECONDS},
    )


def _sqlite_engine(connection: ResolvedConnection) -> sa.Engine:
    return sa.create_engine(sa.URL.create("sqlite", database=connection.database))


def local_state_dir(project_dir: Path, environment: str) -> Path:
    """dlt's local state, the Incremental cursor included, is kept apart per Environment."""
    return project_dir / ".adops" / "dlt" / environment


def duckdb_file(project_dir: Path, path: str) -> Path:
    """A relative DuckDB path belongs to the Project folder, not the process cwd."""
    return project_dir / path


def _postgres_destination(
    connection: ResolvedConnection, _project_dir: Path, **options: Any
) -> Destination:
    return dlt.destinations.postgres(
        credentials={
            "host": connection.host,
            "port": connection.port,
            "database": connection.database,
            "username": connection.user,
            "password": connection.password,
        },
        # A full refresh lands in the staging schema first and replaces the table in one
        # transaction, so a Transform reading it meanwhile never sees it truncated and empty.
        **{"replace_strategy": "insert-from-staging", **options},
    )


def _duckdb_destination(
    connection: ResolvedDuckDb, project_dir: Path, **options: Any
) -> Destination:
    return dlt.destinations.duckdb(
        credentials=str(duckdb_file(project_dir, connection.path)), **options
    )


SOURCE_ENGINES: dict[str, Callable[[ResolvedConnection], sa.Engine]] = {
    "postgres": _postgres_engine,
    "mysql": _mysql_engine,
    "mssql": _mssql_engine,
    "sqlite": _sqlite_engine,
}

WAREHOUSE_DESTINATIONS: dict[str, Callable[..., Destination]] = {
    "postgres": _postgres_destination,
    "duckdb": _duckdb_destination,
}


def source_engine(kind: str, connection: ResolvedConnection) -> sa.Engine:
    if kind not in SOURCE_ENGINES:
        raise UnknownConnectionKindError("Source", kind, SOURCE_ENGINES)
    return SOURCE_ENGINES[kind](connection)


def warehouse_destination(
    kind: str,
    connection: ResolvedWarehouse,
    project_dir: Path,
    *,
    branch_schemas: bool = False,
    **options: Any,
) -> Destination:
    if kind not in WAREHOUSE_DESTINATIONS:
        raise UnknownConnectionKindError("Warehouse", kind, WAREHOUSE_DESTINATIONS)
    if branch_schemas:
        # dlt would otherwise collapse the "__" in Branch Schema names to "_".
        options["enable_dataset_name_normalization"] = False
    return WAREHOUSE_DESTINATIONS[kind](connection, project_dir, **options)


@dataclass(frozen=True)
class CursorRewind:
    """One Sync run reloads `table` from `start`, an aware datetime, as a backfill."""

    table: str
    start: datetime


class DltSync:
    """The Sync port backed by dlt; Incremental Sync state lives in the Environment's state dir."""

    def __init__(
        self,
        project_dir: Path,
        pipeline: str,
        *,
        environment: str,
        warehouse_kind: str,
        source_kind: str | None = None,
        layout: SchemaLayout = DEFAULT_LAYOUT,
        rewind: CursorRewind | None = None,
        documents: MongoFeed | None = None,
        community: CommunityFeed | None = None,
        pii: PiiPlan | None = None,
        warehouse_identity: str | None = None,
    ) -> None:
        self._project_dir = project_dir
        self._warehouse_identity = warehouse_identity
        self._community = community
        self._pii = PiiPlan() if pii is None else pii
        self._documents = MongoFeed() if documents is None else documents
        self._layout = layout
        self._rewind = rewind
        self._pipelines_dir = local_state_dir(project_dir, environment)
        self._pipeline = pipeline
        self._source_kind = source_kind
        self._warehouse_kind = warehouse_kind
        self._settled: dict[str, tuple[str, ...]] = {}
        self._staged: dict[str, frozenset[str]] = {}
        self._staged_children: dict[str, set[str]] = {}

    def heavy_facts(
        self,
        step: SyncStep,
        table: SyncTable,
        source: ResolvedSource,
        warehouse: ResolvedWarehouse,
    ) -> HeavyFacts:
        if isinstance(source, ResolvedCommunitySource):
            return HeavyFacts(not_judged=True)
        switched = self._switched(step)
        return replace(self._measure(step, table, source, warehouse), warehouse_switched=switched)

    def _measure(
        self,
        step: SyncStep,
        table: SyncTable,
        source: ResolvedConnection | ResolvedMongo,
        warehouse: ResolvedWarehouse,
    ) -> HeavyFacts:
        saved = self._saved_cursor(step, table, warehouse)
        rewind = self._rewind_for(table)
        start = None if rewind is None else rewind.start
        if isinstance(source, ResolvedMongo):
            return self._documents.heavy_facts(table, source, saved, start)
        engine = source_engine(self._source_kind or source.kind, source)
        try:
            return measure_table(engine, table, saved, start)
        finally:
            engine.dispose()

    def _switched(self, step: SyncStep) -> bool:
        identity = self._warehouse_identity
        if identity is None:
            return False
        return switched_away(self._pipelines_dir, self._step_pipeline_name(step), identity)

    def _step_pipeline_name(self, step: SyncStep) -> str:
        return f"adops_{self._pipeline}_{step.name}"

    def _saved_cursor(self, step: SyncStep, table: SyncTable, warehouse: ResolvedWarehouse) -> Any:
        """Read from the Warehouse copy of the state through a scratch pipeline folder.

        The Step's own folder is left alone: syncing it here could drop an unfinished load
        before the Sync settles it.
        """
        if table.mode is not SyncMode.INCREMENTAL or not self._warehouse_exists(warehouse):
            return None
        with TemporaryDirectory() as scratch:
            return saved_cursor(self._warehouse_pipeline(step, warehouse, Path(scratch)), table)

    def _warehouse_exists(self, warehouse: ResolvedWarehouse) -> bool:
        """A DuckDB file not created yet holds no cursor, and opening it would create it."""
        if isinstance(warehouse, ResolvedDuckDb):
            return duckdb_file(self._project_dir, warehouse.path).exists()
        return True

    def preflight(
        self,
        step: SyncStep,
        source: ResolvedSource,
        warehouse: ResolvedWarehouse,
        batched: frozenset[str] = frozenset(),
    ) -> Mapping[str, SourceFacts]:
        """A SQL read already streams, so only a Mongo Step reads its `batched` tables apart."""
        if isinstance(source, ResolvedMongo):
            return self._preflight_documents(step, source, warehouse, batched)
        if isinstance(source, ResolvedCommunitySource):
            return self._guarded(
                step, step.tables[0], "preflight failed", self._community_facts, step, source
            )
        engine = source_engine(self._source_kind or source.kind, source)
        facts: dict[str, SourceFacts] = {}
        try:
            for table in step.tables:
                facts[table.name] = self._guarded(
                    step, table, "preflight failed", _source_facts, engine, table
                )
        finally:
            engine.dispose()
        return facts

    def sync(
        self,
        step: SyncStep,
        source: ResolvedSource,
        warehouse: ResolvedWarehouse,
        staged: frozenset[str] = frozenset(),
    ) -> SyncResult:
        if isinstance(source, ResolvedMongo):
            return self._sync_documents(step, warehouse, staged)
        if isinstance(source, ResolvedCommunitySource):
            return self._sync_community(step, source, warehouse)
        engine = source_engine(self._source_kind or source.kind, source)
        pipeline = self._warehouse_pipeline(step, warehouse)
        rows_loaded: dict[str, int] = {}
        load_facts: dict[str, LoadFacts] = {}
        notes: list[str] = []
        sampled: list[PiiSampleCounter] = []
        marker = self._marker(step)
        try:
            staging = self._open_staging(step, warehouse, staged) if staged else None
            for table in step.tables:
                pii = _TablePii(self._pii.treatments(step.name, table.name), self._pii.salt, marker)
                rewind = self._rewind_for(table)
                sample = sample_counter(table)
                sampled.append(sample)
                staged_here = staging is not None and table.name in staged
                rows_loaded[table.name], load_facts[table.name], aborted = self._guarded(
                    step,
                    table,
                    "load failed",
                    partial(_load_staged, staging) if staged_here else _load_table,
                    pipeline,
                    engine,
                    table,
                    rewind,
                    pii,
                    sample,
                )
                notes += aborted
        finally:
            engine.dispose()
        counts = tuple(count for sample in sampled for count in sample.counts())
        return SyncResult(rows_loaded, load_facts, tuple(notes), sampled_pii=counts)

    def swap(self, step: SyncStep, warehouse: ResolvedWarehouse, staged: frozenset[str]) -> None:
        """Only tables this adapter loaded into a Staging Copy are swapped."""
        tables = staged & self._staged.pop(step.name, frozenset())
        children = self._staged_children.pop(step.name, set())
        if tables:
            self._copy(step, warehouse).swap(tables, children)

    def discard(self, step: SyncStep, warehouse: ResolvedWarehouse, staged: frozenset[str]) -> None:
        self._staged.pop(step.name, None)
        self._staged_children.pop(step.name, None)
        self._copy(step, warehouse).clear(staged)

    def _open_staging(
        self, step: SyncStep, warehouse: ResolvedWarehouse, staged: frozenset[str]
    ) -> dlt.Pipeline:
        """Clears every Staging Copy a killed run may have left for the Step, then opens one."""
        self.discard(step, warehouse, frozenset(table.name for table in step.tables))
        self._staged[step.name] = staged
        self._staged_children[step.name] = set()
        destination = warehouse_destination(
            self._warehouse_kind,
            warehouse,
            self._project_dir,
            branch_schemas=self._layout != DEFAULT_LAYOUT,
            replace_strategy=staging_load.REPLACE_STRATEGY,
        )
        return self._copy(step, warehouse).open(destination)

    def _copy(self, step: SyncStep, warehouse: ResolvedWarehouse) -> staging_load.StagingCopy:
        connect = partial(warehouse_client, self._warehouse_pipeline(step, warehouse))
        return staging_load.StagingCopy.for_step(
            self._pipelines_dir, self._pipeline, step, self._layout, connect
        )

    def make_columns_nullable(
        self,
        step: SyncStep,
        table: SyncTable,
        warehouse: ResolvedWarehouse,
        columns: Collection[str],
    ) -> None:
        pipeline = self._warehouse_pipeline(step, warehouse)
        self._guarded(
            step, table, "making columns nullable failed", _drop_not_null, pipeline, table, columns
        )

    def drop_tables_for_reload(
        self, step: SyncStep, tables: Collection[str], warehouse: ResolvedWarehouse
    ) -> tuple[str, ...]:
        chosen = [table for table in step.tables if table.name in tables]
        if not chosen:
            return ()
        pipeline = self._warehouse_pipeline(step, warehouse)
        failed = "reloading it from the Source failed"
        notes: tuple[str, ...] = ()
        for table in chosen:
            notes += self._guarded(step, table, failed, reset_table, pipeline, table.name)
        return notes

    def _preflight_documents(
        self,
        step: SyncStep,
        source: ResolvedMongo,
        warehouse: ResolvedWarehouse,
        batched: frozenset[str],
    ) -> Mapping[str, SourceFacts]:
        return {
            table.name: self._guarded(
                step,
                table,
                "preflight failed",
                self._preflight_collection,
                step,
                table,
                source,
                warehouse,
                table.name in batched,
            )
            for table in step.tables
        }

    def _preflight_collection(
        self,
        step: SyncStep,
        table: SyncTable,
        source: ResolvedMongo,
        warehouse: ResolvedWarehouse,
        batched: bool,
    ) -> SourceFacts:
        read = partial(
            self._documents.preflight,
            batched=batched,
            pii=self._pii.treatments(step.name, table.name),
        )
        if table.mode is SyncMode.FULL_REFRESH:
            return read(step, table, source)
        rewind = self._rewind_for(table)
        start = None
        if rewind is not None:
            kind = self._documents.cursor_kind(table, source)
            start = rewind_start(kind, rewind.start, self._where(step, table), table.cursor)
        # An unfinished load is settled before the cursor is read: an aborted one moves the
        # cursor back, and its rows are only read again if the read starts from there.
        pipeline = self._warehouse_pipeline(step, warehouse)
        settled = _finish_pending_load(pipeline, self._marker(step))
        self._settled[step.name] = self._settled.get(step.name, ()) + settled
        after = cursor_bound(pipeline, table)
        if rewind is not None and after is None:
            raise SyncFailedError(
                f"{self._where(step, table)}: it has never been synced Incrementally, "
                "so run it once before a backfill"
            )
        if start is not None:
            after = CursorBound(cursor_path(table), start)
        return read(step, table, source, after, start)

    def _sync_documents(
        self, step: SyncStep, warehouse: ResolvedWarehouse, staged: frozenset[str]
    ) -> SyncResult:
        pipeline = self._warehouse_pipeline(step, warehouse)
        rows_loaded: dict[str, int] = {}
        load_facts: dict[str, LoadFacts] = {}
        child_load_facts: dict[str, ChildLoadFacts] = {}
        settled = self._settled.pop(step.name, None)
        notes = list(settled or ())
        marker = self._marker(step)
        sampled: list[PiiSampleCounter] = []
        staging = self._open_staging(step, warehouse, staged) if staged else None
        for table in step.tables:
            pii = _TablePii(self._pii.treatments(step.name, table.name), self._pii.salt, marker)
            fed = self._guarded(step, table, "load failed", self._documents.take, step, table)
            samples = document_samples(table, fed)
            sampled += samples.values()
            load: Callable[..., Any] = _load_documents
            if staging is not None and table.name in staged:
                swapped = self._staged_children[step.name]
                load = partial(_load_staged_documents, staging, swapped)
            rows_loaded[table.name], load_facts[table.name], children, aborted = self._guarded(
                step,
                table,
                "load failed",
                load,
                pipeline,
                table,
                fed,
                pii,
                settled is None,
                samples,
            )
            child_load_facts.update(children)
            notes += aborted
        counts = tuple(count for sample in sampled for count in sample.counts())
        return SyncResult(rows_loaded, load_facts, tuple(notes), child_load_facts, counts)

    def _sync_community(
        self, step: SyncStep, source: ResolvedCommunitySource, warehouse: ResolvedWarehouse
    ) -> SyncResult:
        """Community tables are never heavy reads, so none is staged."""
        pipeline = self._warehouse_pipeline(step, warehouse)
        rows_loaded: dict[str, int] = {}
        load_facts: dict[str, LoadFacts] = {}
        notes: list[str] = []
        sampled: list[PiiSampleCounter] = []
        marker = self._marker(step)
        for table in step.tables:
            pii = _TablePii(self._pii.treatments(step.name, table.name), self._pii.salt, marker)
            sample = sample_counter(table)
            sampled.append(sample)
            read = self._guarded(
                step, table, "load failed", self._community_read, step, table, source
            )
            rows_loaded[table.name], load_facts[table.name], aborted = self._guarded(
                step, table, "load failed", _load_stream, pipeline, table, read, pii, sample
            )
            notes += aborted
        counts = tuple(count for sample in sampled for count in sample.counts())
        return SyncResult(rows_loaded, load_facts, tuple(notes), sampled_pii=counts)

    def _community_facts(
        self, step: SyncStep, source: ResolvedCommunitySource
    ) -> Mapping[str, SourceFacts]:
        return self._feed().preflight(step, source, self._pipeline)

    def _community_read(
        self, step: SyncStep, table: SyncTable, source: ResolvedCommunitySource
    ) -> CountedRead:
        rewind = self._rewind_for(table)
        start = None if rewind is None else rewind.start
        return self._feed().read(step, table, source, self._pipeline, start)

    def _feed(self) -> CommunityFeed:
        if self._community is None:
            raise MissingCommunityFeedError()
        return self._community

    def _marker(self, step: SyncStep) -> str:
        return plan_marker({t.name: self._pii.treatments(step.name, t.name) for t in step.tables})

    def _rewind_for(self, table: SyncTable) -> CursorRewind | None:
        if self._rewind is not None and self._rewind.table == table.name:
            return self._rewind
        return None

    def _guarded[T](
        self, step: SyncStep, table: SyncTable, failed: str, call: Callable[..., T], *args: Any
    ) -> T:
        try:
            return call(*args)
        except (SourceUnreachable, CollectionKindRefused, WarehouseUnreachable, SyncFailedError):
            raise
        except UnsupportedFreshnessColumnError as error:
            reason = error.reason
        except ConnectorInstallFailed:
            reason = "its Community connector could not be installed"
        except Exception as error:
            timed_out = _rule_timed_out(error)
            reason = failed if timed_out is None else str(timed_out)
        # Driver text can hold host:port, secrets and row values, so none of it is kept.
        raise SyncFailedError(f"{self._where(step, table)}: {reason}")

    def _where(self, step: SyncStep, table: SyncTable) -> str:
        return f"Pipeline {self._pipeline}, Step {step.name}, table {table.name}"

    def _warehouse_pipeline(
        self, step: SyncStep, warehouse: ResolvedWarehouse, pipelines_dir: Path | None = None
    ) -> dlt.Pipeline:
        pipeline = dlt.pipeline(
            pipeline_name=self._step_pipeline_name(step),
            pipelines_dir=str(pipelines_dir or self._pipelines_dir),
            destination=warehouse_destination(
                self._warehouse_kind,
                warehouse,
                self._project_dir,
                branch_schemas=self._layout != DEFAULT_LAYOUT,
            ),
            dataset_name=self._layout.raw(step.source),
        )
        # The Incremental cursor must come back from the Warehouse when .adops/ is lost, so this
        # is pinned rather than left to dlt's default.
        pipeline.config.restore_from_destination = True
        return pipeline


def _rule_timed_out(error: BaseException) -> RuleTimedOut | None:
    """dlt wraps an error raised while it extracts rows, so the cause chain is searched."""
    seen: set[int] = set()
    found: BaseException | None = error
    while found is not None and id(found) not in seen:
        if isinstance(found, RuleTimedOut):
            return found
        seen.add(id(found))
        found = found.__cause__ or found.__context__
    return None


@dataclass(frozen=True)
class _TablePii:
    columns: Treatments
    salt: str | None
    marker: str


NO_TABLE_PII = _TablePii({}, None, NO_PII)


def sample_counter(table: SyncTable) -> PiiSampleCounter:
    return PiiSampleCounter(table.name, partial(is_unmarked_column, table))


def document_samples(table: SyncTable, fed: FedTable) -> dict[str, PiiSampleCounter]:
    """One counter per table a collection loads into; a Child column is judged by its pii: key."""
    return {
        loaded: PiiSampleCounter(loaded, partial(_unmarked_document_column, table, loaded))
        for loaded in fed.facts.tables
    }


def _unmarked_document_column(table: SyncTable, loaded: str, column: str) -> bool:
    return is_unmarked_column(table, pii_key(table.name, loaded, column))


def _load_table(
    pipeline: dlt.Pipeline,
    engine: sa.Engine,
    table: SyncTable,
    rewind: CursorRewind | None,
    pii: _TablePii,
    sample: PiiSampleCounter,
) -> tuple[int, LoadFacts, tuple[str, ...]]:
    _reach_source(engine, table)
    source_rows = None
    if table.mode is SyncMode.FULL_REFRESH:
        source_rows = _source_row_count(engine, table.name)
    aborted = _finish_pending_load(pipeline, pii.marker)
    if rewind is not None:
        _save_cursor(pipeline, table, _cursor_start(engine, table, rewind.start))
    before = _measure_warehouse(pipeline, table)
    _save_marker(pipeline, pii.marker)
    row_counts = _run(pipeline, _resource(engine, table, pii, sample))
    _remove_loaded_packages(pipeline)
    after = _measure_warehouse(pipeline, table, table.checks)
    facts = _load_facts(before, after, source_rows)
    return row_counts.get(NAMING.normalize_table_identifier(table.name), 0), facts, aborted


def _load_stream(
    pipeline: dlt.Pipeline,
    table: SyncTable,
    read: CountedRead,
    pii: _TablePii,
    sample: PiiSampleCounter,
) -> tuple[int, LoadFacts, tuple[str, ...]]:
    aborted = _finish_pending_load(pipeline, pii.marker)
    read.resume_from(pipeline)
    loaded = _loaded_types(pipeline).get(NAMING.normalize_table_identifier(table.name), {})
    before = _measure_warehouse(pipeline, table)
    _save_marker(pipeline, pii.marker)
    row_counts = _run(pipeline, read.resource(loaded, pii.columns, pii.salt, sample))
    _remove_loaded_packages(pipeline)
    after = _measure_warehouse(pipeline, table, table.checks)
    facts = _load_facts(before, after, read.records)
    return row_counts.get(NAMING.normalize_table_identifier(table.name), 0), facts, aborted


def _load_staged(
    staging: dlt.Pipeline,
    pipeline: dlt.Pipeline,
    engine: sa.Engine,
    table: SyncTable,
    _rewind: CursorRewind | None,
    pii: _TablePii,
    sample: PiiSampleCounter,
) -> tuple[int, LoadFacts, tuple[str, ...]]:
    """Loads a Full Refresh into the Staging Copy and measures it there, before the Swap."""
    _reach_source(engine, table)
    source_rows = _source_row_count(engine, table.name)
    before = _measure_warehouse(pipeline, table)
    row_counts = _run(staging, _resource(engine, table, pii, sample))
    _remove_loaded_packages(staging)
    after = _measure_warehouse(staging, table, table.checks)
    facts = _load_facts(before, after, source_rows)
    return row_counts.get(NAMING.normalize_table_identifier(table.name), 0), facts, ()


def _load_documents(
    pipeline: dlt.Pipeline,
    table: SyncTable,
    fed: FedTable,
    pii: _TablePii,
    settle: bool,
    samples: Mapping[str, PiiSampleCounter],
) -> tuple[int, LoadFacts, Mapping[str, ChildLoadFacts], tuple[str, ...]]:
    aborted = _finish_pending_load(pipeline, pii.marker) if settle else ()
    if fed.rewind_start is not None:
        _save_cursor(pipeline, table, fed.rewind_start)
    before = _measure_warehouse(pipeline, table)
    _save_marker(pipeline, pii.marker)
    row_counts = _run(
        pipeline, fed.resource(_loaded_types(pipeline), pii.columns, pii.salt, samples)
    )
    _remove_loaded_packages(pipeline)
    after = _measure_warehouse(pipeline, table, table.checks)
    with warehouse_client(pipeline) as client:
        children = fed.child_load_facts(client, row_counts)
    facts = _load_facts(before, after, fed.documents_read)
    return (
        row_counts.get(NAMING.normalize_table_identifier(table.name), 0),
        facts,
        children,
        aborted,
    )


def _load_staged_documents(
    staging: dlt.Pipeline,
    swapped: set[str],
    pipeline: dlt.Pipeline,
    table: SyncTable,
    fed: FedTable,
    pii: _TablePii,
    settle: bool,
    samples: Mapping[str, PiiSampleCounter],
) -> tuple[int, LoadFacts, Mapping[str, ChildLoadFacts], tuple[str, ...]]:
    """Loads a collection and its Child tables into the Staging Copy and measures them there.

    Yesterday's Child tables are swapped too, so one the new read has no rows for is emptied.
    """
    aborted = _finish_pending_load(pipeline, pii.marker) if settle else ()
    loaded = _loaded_types(pipeline)
    before = _measure_warehouse(pipeline, table)
    row_counts = _run(staging, fed.resource(loaded, pii.columns, pii.salt, samples))
    _remove_loaded_packages(staging)
    after = _measure_warehouse(staging, table, table.checks)
    with warehouse_client(staging) as client:
        children = fed.child_load_facts(client, row_counts)
    swapped.update(name for name in loaded if is_child_table(name, table.name))
    swapped.update(children)
    facts = _load_facts(before, after, fed.documents_read)
    return (
        row_counts.get(NAMING.normalize_table_identifier(table.name), 0),
        facts,
        children,
        aborted,
    )


def _loaded_types(pipeline: dlt.Pipeline) -> dict[str, dict[str, str]]:
    """dlt's type of every column it has loaded, as its schema in the Warehouse records them."""
    pipeline.sync_destination()
    if pipeline.default_schema_name is None:
        return {}
    return {
        name: {
            column: hints["data_type"]
            for column, hints in table["columns"].items()
            if "data_type" in hints
        }
        for name, table in pipeline.default_schema.tables.items()
    }


def _load_facts(
    before: "_Measurement", after: "_Measurement", source_rows: int | None
) -> LoadFacts:
    return LoadFacts(
        warehouse_rows_before=before.rows,
        warehouse_rows_after=after.rows,
        duplicate_keys=after.duplicate_keys,
        null_keys=after.null_keys,
        source_rows=source_rows,
        cursor_max_before=before.cursor_max,
        cursor_max_after=after.cursor_max,
        null_counts=after.null_counts,
        unexpected_value_counts=after.unexpected_value_counts,
        newest_values=after.newest_values,
    )


def _run(pipeline: dlt.Pipeline, data: Any) -> Mapping[str, int]:
    try:
        pipeline.run(data)
    except PipelineStepFailed as error:
        if not is_schema_race(error):
            raise
        row_counts = pipeline.last_trace.last_normalize_info.row_counts
        _load_after_schema_race(pipeline)
        return row_counts
    return pipeline.last_trace.last_normalize_info.row_counts


def _load_after_schema_race(pipeline: dlt.Pipeline) -> None:
    for _ in range(SCHEMA_RACE_ATTEMPTS - 2):
        try:
            pipeline.load()
        except PipelineStepFailed as error:
            if not is_schema_race(error):
                raise
        else:
            return
    pipeline.load()


def _remove_loaded_packages(pipeline: dlt.Pipeline) -> None:
    # dlt keeps every loaded package (all its rows as files) and never removes one, so the
    # folder grew with every run. Nothing reads them; unfinished packages live in other folders.
    for package in (Path(pipeline.working_dir) / "load" / "loaded").glob("*"):
        shutil.rmtree(package, ignore_errors=True)


def should_replay(package_tables: Collection[str], existing: Collection[str]) -> bool:
    """Whether a Pending Load Package can be loaded into a Warehouse holding `existing` tables.

    dlt creates its own _dlt_ tables on any load, so only data tables count.
    """
    return all(name in existing for name in package_tables if not name.startswith(DLT_TABLE_PREFIX))


def _finish_pending_load(pipeline: dlt.Pipeline, marker: str) -> tuple[str, ...]:
    # A run killed mid-load leaves its package behind, and pipeline.run would then load only that
    # package and skip this run's data. Into a Warehouse that has its tables it is finished: the
    # incremental cursor in the local state has already moved past its rows. Otherwise (a new
    # Warehouse, or rows extracted under other pii: settings, possibly raw) it is aborted, which
    # also moves the cursor back, so this run reads them again.
    if not pipeline.has_pending_data:
        return ()
    if _saved_marker(pipeline) != marker:
        pipeline.abort_packages()
        return (
            "Dropped an unfinished load: it was read under different pii: settings; "
            "the rows will be read again",
        )
    tables = _pending_tables(pipeline)
    existing = _existing_tables(pipeline)
    if should_replay(tables, existing):
        pipeline.normalize()
        pipeline.load()
        return ()
    pipeline.abort_packages()
    missing = sorted(
        name for name in tables if name not in existing and not name.startswith(DLT_TABLE_PREFIX)
    )
    return (
        f"Dropped an unfinished load for {', '.join(missing)}: its tables are not in this "
        "Warehouse; the rows will be read again",
    )


def _marker_file(pipeline: dlt.Pipeline) -> Path:
    return Path(pipeline.working_dir) / PII_MARKER_FILE


def _save_marker(pipeline: dlt.Pipeline, marker: str) -> None:
    _marker_file(pipeline).write_text(marker)


def _saved_marker(pipeline: dlt.Pipeline) -> str:
    """A load extracted before adops kept markers was made with no pii: settings."""
    path = _marker_file(pipeline)
    return path.read_text() if path.exists() else NO_PII


def _pending_tables(pipeline: dlt.Pipeline) -> set[str]:
    tables: set[str] = set()
    load_ids = [*pipeline.list_extracted_load_packages(), *pipeline.list_normalized_load_packages()]
    for load_id in load_ids:
        package = pipeline.get_load_package_info(load_id)
        tables.update(package.schema_update)
        tables.update(
            job.job_file_info.table_name for jobs in package.jobs.values() for job in jobs
        )
    return tables


def _existing_tables(pipeline: dlt.Pipeline) -> set[str]:
    with warehouse_client(pipeline) as client:
        rows = client.execute_sql(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = %s",
            client.dataset_name,
        )
    return {name for (name,) in rows}


def _save_cursor(pipeline: dlt.Pipeline, table: SyncTable, cursor_start: Any) -> None:
    """Sets the table's saved cursor back to `cursor_start` for this run only.

    dlt ignores a new initial_value once state exists, and end_value mode never saves state,
    so the saved state itself is rewritten. The Warehouse copy is restored first; the rewrite
    then carries a newer state version, so the restore inside pipeline.run keeps it. dlt's max()
    moves the cursor on to the newest loaded value again.
    """
    pipeline.sync_destination()
    with pipeline.managed_state() as state:
        for source in state.get("sources", {}).values():
            resource = source.get("resources", {}).get(table.name, {})
            saved = resource.get("incremental", {}).get(table.cursor)
            if saved is not None:
                saved.update(last_value=cursor_start, start_value=cursor_start, unique_hashes=[])


def _cursor_start(engine: sa.Engine, table: SyncTable, start: datetime) -> date | datetime:
    columns = {c["name"]: c["type"] for c in sa.inspect(engine).get_columns(table.name)}
    cursor_type = columns[table.cursor].python_type
    if cursor_type is datetime:
        return start
    if cursor_type is date:
        return start.date()
    raise SyncFailedError(
        f"{table.name}: its cursor column is not a date or timestamp, "
        "so it cannot be backfilled from a date"
    )


def _resource(
    engine: sa.Engine,
    table: SyncTable,
    pii: _TablePii = NO_TABLE_PII,
    sample: PiiSampleCounter | None = None,
) -> Any:
    # A dropped column is left out of the select, so dlt never sees a hint that would create it.
    resource = sql_table(
        credentials=engine,
        table=table.name,
        excluded_columns=dropped(pii.columns) or None,
        primary_key=table.primary_key,
        **_disposition(table),
    )
    resource.add_step(_AfterIncremental(partial(_counted, sample or sample_counter(table))))
    if pii.columns:
        resource.add_step(_AfterIncremental(lambda row: apply_row(row, pii.columns, pii.salt)))
    hints = text_hints(pii.columns)
    if hints:
        resource.apply_hints(columns=hints)
    return resource


class _AfterIncremental(MapItem):
    """A row map placed after dlt's incremental step, so it never sees a row that step drops.

    An Incremental read starts at the saved cursor value, so it reads the last loaded row again.
    """

    placement_affinity: ClassVar[float] = 1.05


def _counted(sample: PiiSampleCounter, row: Mapping[str, Any]) -> Mapping[str, Any]:
    sample.row_seen()
    for column, value in row.items():
        sample.observe(column, value)
    return row


def _disposition(table: SyncTable) -> dict[str, Any]:
    if table.mode is SyncMode.INCREMENTAL:
        return {
            "incremental": dlt.sources.incremental(table.cursor),
            "write_disposition": "merge",
        }
    return {"write_disposition": "replace"}


def _reach_source(engine: sa.Engine, table: SyncTable) -> None:
    try:
        engine.connect().close()
    except Exception:
        pass
    else:
        return
    raise SourceUnreachable(table.name)


@contextmanager
def warehouse_client(pipeline: dlt.Pipeline) -> Iterator[SqlClientBase[Any]]:
    """Opens the Warehouse sql_client, turning a failed connect into WarehouseUnreachable.

    A DuckDB file another process holds raises WarehouseBusy instead.
    """
    with ExitStack() as stack:
        busy = False
        try:
            client = stack.enter_context(pipeline.sql_client())
        except Exception as error:
            client, busy = None, duckdb_file_locked(error)
        if busy:
            raise WarehouseBusy()
        if client is None:
            raise WarehouseUnreachable()
        yield client


def duckdb_file_locked(error: BaseException) -> bool:
    """Whether DuckDB refused to open a file because another process holds it."""
    found: BaseException | None = error
    while found is not None:
        if DUCKDB_FILE_LOCKED in str(found):
            return True
        found = found.__cause__ or found.__context__
    return False


def _source_facts(engine: sa.Engine, sync_table: SyncTable) -> SourceFacts:
    _reach_source(engine, sync_table)
    table = sync_table.name
    inspector = sa.inspect(engine)
    if not inspector.has_table(table):
        return SourceFacts(table_exists=False, columns=frozenset())
    columns = [
        column
        for column in inspector.get_columns(table)
        if not column["name"].startswith(DLT_COLUMN_PREFIX)
    ]
    return SourceFacts(
        table_exists=True,
        columns=frozenset(column["name"] for column in columns),
        column_types={
            column["name"]: normalize_column_type(column["type"].compile(dialect=engine.dialect))
            for column in columns
        },
        row_count=_source_row_count(engine, table),
    )


def _source_row_count(engine: sa.Engine, table: str) -> int:
    with engine.connect() as connection:
        count = sa.select(sa.func.count()).select_from(sa.table(table))
        return connection.execute(count).scalar_one()


@dataclass(frozen=True)
class _Measurement:
    rows: int
    duplicate_keys: int
    null_keys: int
    cursor_max: Any
    null_counts: dict[str, int] = field(default_factory=dict)
    unexpected_value_counts: dict[str, int] = field(default_factory=dict)
    newest_values: dict[str, datetime | None] = field(default_factory=dict)


_MEASURED_CHECKS = (NotNullCheck, AcceptedValuesCheck, FreshnessCheck)
type _MeasuredCheck = NotNullCheck | AcceptedValuesCheck | FreshnessCheck


class UnsupportedFreshnessColumnError(TypeError):
    def __init__(self, column: str, value: object) -> None:
        kind = type(value).__name__
        self.reason = f"freshness column {column} holds {kind} values, not timestamps"
        super().__init__(self.reason)


def _measure_warehouse(
    pipeline: dlt.Pipeline, table: SyncTable, declared: Sequence[DeclaredCheck] = ()
) -> _Measurement:
    name = NAMING.normalize_table_identifier(table.name)
    measured = [check for check in declared if isinstance(check, _MEASURED_CHECKS)]
    with warehouse_client(pipeline) as client:
        exists = client.execute_sql(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema = %s AND table_name = %s",
            client.dataset_name,
            name,
        )
        if not exists[0][0]:
            empty_table = [None if isinstance(c, FreshnessCheck) else 0 for c in measured]
            return _Measurement(0, 0, 0, None, *_declared_facts(measured, empty_table))
        key = _column(client, table.primary_key)
        cursor = "NULL"
        if table.cursor is not None:
            cursor = f"max({_column(client, table.cursor)})"
        expressions = [f"count(*), count({key}), count(DISTINCT {key}), {cursor}"]
        parameters: list[str] = []
        for check in measured:
            expression, values = _declared_expression(client, check)
            expressions.append(expression)
            parameters.extend(values)
        query = f"SELECT {', '.join(expressions)} FROM {client.make_qualified_table_name(name)}"
        rows, keys, distinct_keys, cursor_max, *declared_values = client.execute_sql(
            query, *parameters
        )[0]
    return _Measurement(
        rows,
        keys - distinct_keys,
        rows - keys,
        cursor_max,
        *_declared_facts(measured, declared_values),
    )


def _column(client: SqlClientBase[Any], column: str) -> str:
    return client.escape_column_name(NAMING.normalize_identifier(column))


def _declared_expression(
    client: SqlClientBase[Any], check: _MeasuredCheck
) -> tuple[str, list[str]]:
    column = _column(client, check.column)
    if isinstance(check, NotNullCheck):
        return f"count(*) - count({column})", []
    if isinstance(check, AcceptedValuesCheck):
        # NULL is not "outside the list": CAST keeps it NULL and NOT IN yields NULL, so the
        # CASE skips it. A missing value is not_null's job, as in dbt's accepted_values.
        placeholders = ", ".join(["%s"] * len(check.values))
        expression = f"count(CASE WHEN CAST({column} AS TEXT) NOT IN ({placeholders}) THEN 1 END)"
        return expression, [str(value) for value in check.values]
    return f"max({column})", []


def _declared_facts(
    checks: Sequence[_MeasuredCheck],
    values: Sequence[Any],
) -> tuple[dict[str, int], dict[str, int], dict[str, datetime | None]]:
    null_counts: dict[str, int] = {}
    unexpected_value_counts: dict[str, int] = {}
    newest_values: dict[str, datetime | None] = {}
    for check, value in zip(checks, values, strict=True):
        if isinstance(check, NotNullCheck):
            null_counts[check.column] = value
        elif isinstance(check, AcceptedValuesCheck):
            unexpected_value_counts[check.column] = value
        else:
            newest_values[check.column] = _as_datetime(check.column, value)
    return null_counts, unexpected_value_counts, newest_values


def _as_datetime(column: str, value: object) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time())
    raise UnsupportedFreshnessColumnError(column, value)


def _drop_not_null(pipeline: dlt.Pipeline, table: SyncTable, columns: Collection[str]) -> None:
    name = NAMING.normalize_table_identifier(table.name)
    wanted = {NAMING.normalize_identifier(column) for column in columns}
    with warehouse_client(pipeline) as client:
        _drop_not_null_in_dataset(client, name, wanted)
        # Merge loads land in the staging copy first, which carries the same NOT NULL.
        with client.with_staging_dataset():
            _drop_not_null_in_dataset(client, name, wanted)


def _drop_not_null_in_dataset(client: SqlClientBase[Any], table: str, columns: set[str]) -> None:
    not_null = client.execute_sql(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s AND is_nullable = 'NO'",
        client.dataset_name,
        table,
    )
    qualified = client.make_qualified_table_name(table)
    for column in sorted(columns & {row[0] for row in not_null}):
        client.execute_sql(
            f"ALTER TABLE {qualified} ALTER COLUMN {client.escape_column_name(column)} "
            "DROP NOT NULL"
        )
