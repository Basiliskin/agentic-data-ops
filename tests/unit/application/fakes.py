from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from adops.application.clean_staging import DropOutcome, DropResult
from adops.application.environment_warehouse import Opener, SyncRewind
from adops.application.pii_plan import PiiPlan
from adops.application.ports import (
    HeavyReadBusy,
    LoadRecord,
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedWarehouse,
    ReverseSyncRead,
    SyncResult,
    TransformResult,
    WarehouseBusy,
)
from adops.application.run_pipeline import StepFingerprinting
from adops.domain.branch_environment import SchemaLayout
from adops.domain.checks import LoadFacts, SourceFacts
from adops.domain.deploy_rerun import DeployState
from adops.domain.document_shape import (
    ChildLoadFacts,
    CollectionKind,
    DocumentSettings,
    DocumentTally,
    Outline,
    document_label,
)
from adops.domain.freshness import AlertedState
from adops.domain.heavy_read import HeavyFacts
from adops.domain.pii import ColumnTreatment, SampledPiiCount
from adops.domain.pipeline import Pipeline, SyncStep, SyncTable
from adops.domain.reverse_sync import ReverseSyncStep
from adops.domain.reverse_sync_diff import Diff, Row
from adops.domain.schema_snapshot import TableShape
from adops.domain.transform import DbtTestFacts, DbtTestStatus, TransformStep
from adops.infrastructure.warehouse_lock import DEFAULT_LOCK_TIMEOUT, HeldLock

SOURCE_PASSWORD = "s3cr3t-source-sentinel"
WAREHOUSE_PASSWORD = "s3cr3t-warehouse-sentinel"

ENV = {"SHOP_DB_PASSWORD": SOURCE_PASSWORD, "WAREHOUSE_PASSWORD": WAREHOUSE_PASSWORD}

SETTINGS = """
environments:
  dev:
    warehouse:
      type: postgres
      host: localhost
      port: 5433
      database: warehouse
      user: adops
      password_env: WAREHOUSE_PASSWORD
    sources:
      shop:
        type: postgres
        host: localhost
        port: 5432
        database: shop
        user: shop
        password_env: SHOP_DB_PASSWORD
      crm:
        type: postgres
        host: localhost
        port: 5434
        database: crm
        user: crm
        password_env: CRM_DB_PASSWORD
  prod:
    warehouse:
      type: postgres
      host: warehouse.internal
      port: 5432
      database: warehouse
      user: adops
      password_env: PROD_WAREHOUSE_PASSWORD
    sources: {}
"""

DUCKDB_PATH = "warehouse.duckdb"

DUCKDB_SETTINGS = f"""
environments:
  dev:
    warehouse:
      type: duckdb
      path: {DUCKDB_PATH}
    sources:
      shop:
        type: postgres
        host: localhost
        port: 5432
        database: shop
        user: shop
        password_env: SHOP_DB_PASSWORD
"""


class StrictEnv(Mapping[str, str]):
    """An environment that fails the test the moment anything reads a variable it does not hold."""

    def __init__(self, values: Mapping[str, str]) -> None:
        self._values = dict(values)

    def __getitem__(self, name: str) -> str:
        if name not in self._values:
            raise AssertionError(f"unexpected lookup of environment variable {name}")
        return self._values[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)


PIPELINE = """
name: shop
steps:
  - name: customers
    source: shop
    tables:
      - name: customers
        mode: full_refresh
        primary_key: id
  - name: orders
    source: shop
    tables:
      - name: orders
        mode: incremental
        primary_key: id
        cursor: updated_at
      - name: order_items
        mode: full_refresh
        primary_key: id
        skip_checks:
          checks: [row_count_matches]
          reason: the Source table is appended to while it is copied
  - name: products
    source: shop
    tables:
      - name: products
        mode: full_refresh
        primary_key: sku
"""


def with_approval(pipeline: str, *tables: str, size: str = "2M rows") -> str:
    """`pipeline` with a Heavy Approval on each named table."""
    for table in tables:
        marker = f"      - name: {table}\n"
        assert pipeline.count(marker) == 1
        approval = f"        heavy: {{reason: nightly full copy, approved_at_size: {size}}}\n"
        pipeline = pipeline.replace(marker, marker + approval)
    return pipeline


TABLE_TYPES = {
    "customers": {"id": "integer", "email": "character varying"},
    "orders": {"id": "integer", "updated_at": "timestamp with time zone"},
    "order_items": {"id": "integer", "order_id": "integer"},
    "products": {"sku": "text"},
}

TABLE_COLUMNS = {table: frozenset(types) for table, types in TABLE_TYPES.items()}


MONGO_PIPELINE = """
name: shop
steps:
  - name: orders
    source: docs
    tables:
      - name: orders
        mode: full_refresh
        primary_key: _id
        columns: {price: decimal}
  - name: customers
    source: shop
    tables:
      - {name: customers, mode: full_refresh, primary_key: id}
"""
MONGO_SETTINGS = SETTINGS.replace(
    "    sources:\n",
    "    sources:\n      docs: {type: mongodb, connection_string_env: DOCS_URI, database: shop}\n",
    1,
)
MONGO_ENV = {**ENV, "DOCS_URI": "mongodb://adops:docs-secret@docs.example:27017/shop"}
ORDER_DOC = {"_id": "objectid", "price": "decimal128", "items": [{"qty": "int64"}]}
ITEM_KEYS = {"_adops_parent_id": "text", "_adops_position_1": "bigint"}


def document_facts(*outlines: Outline, table: str = "orders") -> SourceFacts:
    """Preflight facts of a collection holding these document outlines, `price` pinned."""
    tally = DocumentTally(DocumentSettings(table=table, pins={"price": "numeric"}))
    for index, outline in enumerate(outlines, start=1):
        tally.add(outline, document_label("objectid", "65f0a1b2c3d4e5f601234567", index))
    facts = tally.facts(CollectionKind.NORMAL)
    main = facts.tables[table]
    return SourceFacts(
        True, frozenset(main.presence), main.column_types, facts.documents_read > 0, facts
    )


def facts_with_types(column_types: Mapping[str, str]) -> SourceFacts:
    return SourceFacts(True, frozenset(column_types), column_types)


LIGHT = HeavyFacts(rows=3, bytes=300, cursor_indexed=True)


def healthy_load(rows: int = 3, **overrides: object) -> LoadFacts:
    values: dict[str, object] = {
        "warehouse_rows_before": 0,
        "warehouse_rows_after": rows,
        "duplicate_keys": 0,
        "null_keys": 0,
        "source_rows": rows,
    }
    values.update(overrides)
    return LoadFacts(**values)  # type: ignore[arg-type]


@dataclass
class RecordingSync:
    """A Sync whose every table exists and loads cleanly unless told otherwise."""

    source_facts: dict[str, SourceFacts] = field(default_factory=dict)
    load_facts: dict[str, LoadFacts] = field(default_factory=dict)
    omit_load_facts: set[str] = field(default_factory=set)
    fail_preflight_of: dict[str, Exception] = field(default_factory=dict)
    fail_sync_of: dict[str, Exception] = field(default_factory=dict)
    rows_loaded: dict[str, int] | None = None
    calls: list[tuple[str, str]] = field(default_factory=list)
    connections: list[ResolvedWarehouse] = field(default_factory=list)
    sources: list[ResolvedConnection] = field(default_factory=list)
    nullable: list[tuple[str, str, tuple[str, ...]]] = field(default_factory=list)
    notes: tuple[str, ...] = ()
    child_load_facts: dict[str, ChildLoadFacts] = field(default_factory=dict)
    reloaded: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    reload_notes: tuple[str, ...] = ()
    fail_reload: Exception | None = None
    sampled_pii: tuple[SampledPiiCount, ...] = ()
    heavy: dict[str, HeavyFacts] = field(default_factory=dict)
    fail_heavy_facts: Exception | None = None
    fail_swap: Exception | None = None
    swap_notes: tuple[str, ...] = ()
    fail_discard: Exception | None = None
    # heavy_facts, preflight, sync, swap, discard and drop_tables_for_reload in call order.
    events: list[tuple[str, str]] = field(default_factory=list)
    # The staged tables each sync, swap and discard call was given, in call order.
    staged: list[tuple[str, frozenset[str]]] = field(default_factory=list)
    # The batched tables each preflight call was given.
    batched: list[frozenset[str]] = field(default_factory=list)

    def heavy_facts(
        self,
        step: SyncStep,
        table: SyncTable,
        source: ResolvedConnection,
        warehouse: ResolvedWarehouse,
    ) -> HeavyFacts:
        self.events.append(("heavy_facts", table.name))
        if self.fail_heavy_facts is not None:
            raise self.fail_heavy_facts
        return self.heavy.get(table.name, LIGHT)

    def preflight(
        self,
        step: SyncStep,
        source: ResolvedConnection,
        warehouse: ResolvedWarehouse,
        batched: frozenset[str] = frozenset(),
    ) -> Mapping[str, SourceFacts]:
        self.calls.append(("preflight", step.name))
        self.events.append(("preflight", step.name))
        self.batched.append(batched)
        self.connections.append(source)
        self.sources.append(source)
        if step.name in self.fail_preflight_of:
            raise self.fail_preflight_of[step.name]
        return {
            table.name: self.source_facts[table.name]
            if table.name in self.source_facts
            else facts_with_types(TABLE_TYPES[table.name])
            for table in step.tables
        }

    def sync(
        self,
        step: SyncStep,
        source: ResolvedConnection,
        warehouse: ResolvedWarehouse,
        staged: frozenset[str],
    ) -> SyncResult:
        self.calls.append(("sync", step.name))
        self.events.append(("sync", step.name))
        self.staged.append(("sync", staged))
        self.connections.append(warehouse)
        if step.name in self.fail_sync_of:
            raise self.fail_sync_of[step.name]
        facts = {
            table.name: self.load_facts.get(table.name, healthy_load())
            for table in step.tables
            if table.name not in self.omit_load_facts
        }
        rows_loaded = {name: fact.warehouse_rows_after for name, fact in facts.items()}
        return SyncResult(
            rows_loaded=rows_loaded if self.rows_loaded is None else self.rows_loaded,
            load_facts=facts,
            notes=self.notes,
            child_load_facts=self.child_load_facts,
            sampled_pii=self.sampled_pii,
        )

    def swap(
        self, step: SyncStep, warehouse: ResolvedWarehouse, staged: frozenset[str]
    ) -> tuple[str, ...]:
        self.events.append(("swap", step.name))
        self.staged.append(("swap", staged))
        if self.fail_swap is not None:
            raise self.fail_swap
        return self.swap_notes

    def discard(self, step: SyncStep, warehouse: ResolvedWarehouse, staged: frozenset[str]) -> None:
        self.events.append(("discard", step.name))
        self.staged.append(("discard", staged))
        if self.fail_discard is not None:
            raise self.fail_discard

    def make_columns_nullable(
        self,
        step: SyncStep,
        table: SyncTable,
        warehouse: ResolvedWarehouse,
        columns: Collection[str],
    ) -> None:
        self.calls.append(("make_columns_nullable", step.name))
        self.connections.append(warehouse)
        self.nullable.append((step.name, table.name, tuple(columns)))

    def drop_tables_for_reload(
        self, step: SyncStep, tables: Collection[str], warehouse: ResolvedWarehouse
    ) -> tuple[str, ...]:
        self.calls.append(("drop_tables_for_reload", step.name))
        self.events.append(("drop_tables_for_reload", step.name))
        self.connections.append(warehouse)
        self.reloaded.append((step.name, tuple(tables)))
        if self.fail_reload is not None:
            raise self.fail_reload
        return self.reload_notes


SnapshotKey = tuple[str, str, str]


@dataclass
class FakeSnapshotStore:
    """Holds TableShapes in memory, keyed by (pipeline, source, table)."""

    shapes: dict[SnapshotKey, TableShape] = field(default_factory=dict)
    fail_load: Exception | None = None
    fail_save: Exception | None = None
    fail_applied_reads: Exception | None = None
    saves: list[SnapshotKey] = field(default_factory=list)
    warehouses: list[ResolvedWarehouse] = field(default_factory=list)
    applied: set[str] = field(default_factory=set)
    applied_reads: int = 0
    saved_record_ids: dict[SnapshotKey, tuple[str, ...]] = field(default_factory=dict)
    treatments: dict[SnapshotKey, Mapping[str, ColumnTreatment] | None] = field(
        default_factory=dict
    )

    def load(
        self, warehouse: ResolvedWarehouse, pipeline: str, source: str, table: str
    ) -> TableShape | None:
        self.warehouses.append(warehouse)
        if self.fail_load is not None:
            raise self.fail_load
        return self.shapes.get((pipeline, source, table))

    def table_names(
        self, warehouse: ResolvedWarehouse, pipeline: str, source: str
    ) -> frozenset[str]:
        self.warehouses.append(warehouse)
        if self.fail_load is not None:
            raise self.fail_load
        return frozenset(t for p, s, t in self.shapes if (p, s) == (pipeline, source))

    def load_treatments(
        self, warehouse: ResolvedWarehouse, pipeline: str, source: str, table: str
    ) -> Mapping[str, ColumnTreatment] | None:
        self.warehouses.append(warehouse)
        if self.fail_load is not None:
            raise self.fail_load
        return self.treatments.get((pipeline, source, table))

    def applied_record_ids(self, warehouse: ResolvedWarehouse) -> frozenset[str]:
        self.warehouses.append(warehouse)
        self.applied_reads += 1
        if self.fail_applied_reads is not None:
            raise self.fail_applied_reads
        return frozenset(self.applied)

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
        self.warehouses.append(warehouse)
        if self.fail_save is not None:
            raise self.fail_save
        key = (pipeline, source, table)
        self.saves.append(key)
        self.shapes[key] = shape
        self.treatments[key] = dict(treatments or {})
        if applied_record_ids:
            self.saved_record_ids[key] = tuple(applied_record_ids)
            self.applied.update(applied_record_ids)


NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


@dataclass
class FixedClock:
    moment: datetime = NOW
    reads: int = 0

    def now(self) -> datetime:
        self.reads += 1
        return self.moment


@dataclass
class TickingClock:
    """A Clock that moves one second forward after every read."""

    moment: datetime = NOW

    def now(self) -> datetime:
        current = self.moment
        self.moment += timedelta(seconds=1)
        return current


def tick(n: int) -> datetime:
    """The moment TickingClock returns on its n-th read, counting from 0."""
    return NOW + timedelta(seconds=n)


@dataclass
class FakeLoadHistory:
    """Keeps every Load Record it is given, in order, unless told to fail."""

    records: list[LoadRecord] = field(default_factory=list)
    fail_with: Exception | None = None

    def record(self, records: Sequence[LoadRecord]) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.records += records


BaselineRead = tuple[str, str, str, int]


@dataclass
class FakeLoadBaselineReader:
    """Past rows loaded per table, newest first; records every read and can fail every read."""

    rows: dict[str, list[int]] = field(default_factory=dict)
    fail_with: Exception | None = None
    reads: list[BaselineRead] = field(default_factory=list)

    def recent_loaded_rows(self, pipeline: str, step: str, table: str, limit: int) -> list[int]:
        self.reads.append((pipeline, step, table, limit))
        if self.fail_with is not None:
            raise self.fail_with
        return self.rows.get(table, [])[:limit]


class ResultLines(NamedTuple):
    run_id: str
    pipeline: str
    environment: str
    lines: tuple[str, ...]
    secret_values: tuple[str, ...]


@dataclass
class FakeTelemetry:
    """Keeps every call, in `calls` by name and each one's arguments; with `fail_with`, every
    call raises it after being kept."""

    exports: list[tuple[LoadRecord, ...]] = field(default_factory=list)
    result_lines: list[ResultLines] = field(default_factory=list)
    shutdowns: list[float] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    fail_with: Exception | None = None

    def export(self, records: Sequence[LoadRecord]) -> None:
        self.exports.append(tuple(records))
        self._called("export")

    def export_result_lines(
        self,
        run_id: str,
        pipeline: str,
        environment: str,
        lines: Iterable[str],
        secret_values: Iterable[str],
    ) -> None:
        sent = ResultLines(run_id, pipeline, environment, tuple(lines), tuple(secret_values))
        self.result_lines.append(sent)
        self._called("export_result_lines")

    def shutdown(self, timeout_seconds: float) -> None:
        self.shutdowns.append(timeout_seconds)
        self._called("shutdown")

    def _called(self, name: str) -> None:
        self.calls.append(name)
        if self.fail_with is not None:
            raise self.fail_with


def dbt_test(
    name: str, table: str = "customer_orders", status: str = "pass", failures: int | None = 0
) -> DbtTestFacts:
    return DbtTestFacts(f"test.demo.{name}", name, table, DbtTestStatus(status), failures)


@dataclass
class FakeTransform:
    """A Transform that reports a fixed result, or raises, and records what it was given."""

    result: TransformResult = field(
        default_factory=lambda: TransformResult(tests=(), crashed=False, failed_models=())
    )
    fail_with: Exception | None = None
    calls: list[tuple[str, ResolvedWarehouse]] = field(default_factory=list)

    def run(self, step: TransformStep, warehouse: ResolvedWarehouse) -> TransformResult:
        self.calls.append((step.name, warehouse))
        if self.fail_with is not None:
            raise self.fail_with
        return self.result


TARGET_PASSWORD = "s3cr3t-target-sentinel"
STAGE_WAREHOUSE_PASSWORD = "s3cr3t-stage-warehouse-sentinel"
REVERSE_ENV = {
    "CRM_TARGET_PASSWORD": TARGET_PASSWORD,
    "STAGE_WAREHOUSE_PASSWORD": STAGE_WAREHOUSE_PASSWORD,
}

CRM_TARGET = """
      crm:
        type: postgres
        host: crm.internal
        port: 5440
        database: crm
        user: crm_writer
        password_env: CRM_TARGET_PASSWORD
"""

REVERSE_SETTINGS = f"""
environments:
  dev:
    warehouse:
      type: duckdb
      path: dev.duckdb
    sources: {{}}
    targets:{CRM_TARGET}
  staging:
    warehouse:
      type: duckdb
      path: staging.duckdb
    sources: {{}}
    targets:{CRM_TARGET}
  stage:
    warehouse:
      type: postgres
      host: warehouse-stage.internal
      port: 5432
      database: warehouse_stage
      user: adops
      password_env: STAGE_WAREHOUSE_PASSWORD
    sources: {{}}
    targets:{CRM_TARGET}
"""

REVERSE_PIPELINE = """
name: crm_push
steps:
  - type: reverse_sync
    name: push_stats
    model: customer_stats
    target: crm
    target_table: customer_stats
    key: customer_id
    mapping:
      order_count: orders
      total_amount: total
  - type: reverse_sync
    name: push_again
    model: customer_stats
    target: crm
    target_table: customer_stats_copy
    key: customer_id
    mapping:
      order_count: orders
"""

RESULT_ROWS: tuple[Row, ...] = (
    {"customer_id": 1, "order_count": 3, "total_amount": 30},
    {"customer_id": 2, "order_count": 1, "total_amount": 10},
    {"customer_id": 3, "order_count": 2, "total_amount": 25},
)

TARGET_ROWS: tuple[Row, ...] = (
    {"customer_id": 1, "orders": 3, "total": 30},
    {"customer_id": 2, "orders": 0, "total": 10},
    {"customer_id": 4, "orders": 1, "total": 5},
    {"customer_id": 5, "orders": 1, "total": 5},
)


@dataclass
class FakeReverseSync:
    """A Reverse Sync engine that reports fixed rows and facts and records every read and apply."""

    result_rows: tuple[Row, ...] = RESULT_ROWS
    target_rows: tuple[Row, ...] = TARGET_ROWS
    target_table_exists: bool = True
    missing_target_columns: tuple[str, ...] = ()
    duplicate_keys: int = 0
    null_keys: int = 0
    fail_read: Exception | None = None
    fail_apply: Exception | None = None
    reads: list[tuple[str, ResolvedWarehouse, ResolvedConnection]] = field(default_factory=list)
    applied: list[tuple[str, ResolvedConnection, Diff]] = field(default_factory=list)

    @property
    def applied_diff(self) -> Diff:
        (applied,) = self.applied
        return applied[2]

    def read(
        self, step: ReverseSyncStep, warehouse: ResolvedWarehouse, target: ResolvedConnection
    ) -> ReverseSyncRead:
        self.reads.append((step.name, warehouse, target))
        if self.fail_read is not None:
            raise self.fail_read
        return ReverseSyncRead(
            result_rows=self.result_rows,
            target_rows=self.target_rows,
            target_table_exists=self.target_table_exists,
            missing_target_columns=self.missing_target_columns,
            duplicate_keys=self.duplicate_keys,
            null_keys=self.null_keys,
        )

    def apply(self, step: ReverseSyncStep, target: ResolvedConnection, diff: Diff) -> None:
        self.applied.append((step.name, target, diff))
        if self.fail_apply is not None:
            raise self.fail_apply


@dataclass
class FakeFingerprintStore:
    """Holds Step Fingerprints per Pipeline in memory, in the order they were saved."""

    fingerprints: dict[str, dict[str, str]] = field(default_factory=dict)
    fail_save: Exception | None = None
    fail_forget: Exception | None = None
    saves: list[tuple[str, str]] = field(default_factory=list)
    calls: list[tuple[str, ...]] = field(default_factory=list)

    def load(self, pipeline: str) -> Mapping[str, str]:
        return dict(self.fingerprints.get(pipeline, {}))

    def save(self, pipeline: str, step: str, fingerprint: str) -> None:
        if self.fail_save is not None:
            raise self.fail_save
        self.saves.append((pipeline, step))
        self.calls.append(("save", step))
        self.fingerprints.setdefault(pipeline, {})[step] = fingerprint

    def forget(self, pipeline: str, steps: Collection[str]) -> None:
        if self.fail_forget is not None:
            raise self.fail_forget
        self.calls.append(("forget", *steps))
        saved = self.fingerprints.get(pipeline, {})
        for step in steps:
            saved.pop(step, None)

    def clear(self) -> None:
        self.calls.append(("clear",))
        self.fingerprints.clear()


@dataclass
class FakeDeployStateStore:
    """Holds one Environment's Deploy State in memory and records every save."""

    state: DeployState = field(default_factory=lambda: DeployState(None))
    fail_save: Exception | None = None
    fail_clear: Exception | None = None
    seen_saves: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    marker_saves: list[str] = field(default_factory=list)
    clears: int = 0

    def load(self) -> DeployState:
        return self.state

    def save_seen_records(self, pipeline: str, record_ids: Collection[str]) -> None:
        if self.fail_save is not None:
            raise self.fail_save
        self.seen_saves.append((pipeline, tuple(record_ids)))
        seen = self.state.seen_record_ids | frozenset(record_ids)
        self.state = DeployState(self.state.settings_marker, seen)

    def save_marker(self, marker: str) -> None:
        self.marker_saves.append(marker)
        self.state = DeployState(marker, self.state.seen_record_ids)

    def clear(self) -> None:
        if self.fail_clear is not None:
            raise self.fail_clear
        self.clears += 1
        self.state = DeployState(None)


@dataclass
class FakeProjectFiles:
    """Serves fixed file trees per Project folder and records which folders were read."""

    trees: dict[str, dict[str, bytes]] = field(default_factory=dict)
    reads: list[str] = field(default_factory=list)

    def read_tree(self, relative_dir: str) -> Mapping[str, bytes]:
        self.reads.append(relative_dir)
        return dict(self.trees.get(relative_dir, {}))


@dataclass
class FakeLastLoadedReader:
    """Each Pipeline's last Loaded time per table, as the Load Records would give it."""

    loaded: dict[str, dict[str, datetime]] = field(default_factory=dict)
    reads: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)

    def last_loaded(self, pipeline: str, tables: Collection[str]) -> Mapping[str, datetime]:
        self.reads.append((pipeline, tuple(tables)))
        known = self.loaded.get(pipeline, {})
        return {table: known[table] for table in tables if table in known}


@dataclass
class FakeAlertedStateStore:
    """Holds Alerted States per Pipeline in memory, keyed by table, and records every call."""

    states: dict[str, dict[str, AlertedState]] = field(default_factory=dict)
    saves: list[AlertedState] = field(default_factory=list)
    forgotten: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)

    def load(self, pipeline: str) -> Mapping[str, AlertedState]:
        return dict(self.states.get(pipeline, {}))

    def save(self, state: AlertedState) -> None:
        self.saves.append(state)
        self.states.setdefault(state.pipeline, {})[state.table] = state

    def forget(self, pipeline: str, tables: Collection[str]) -> None:
        self.forgotten.append((pipeline, tuple(tables)))
        for table in tables:
            self.states.get(pipeline, {}).pop(table, None)


@dataclass
class FakeFreshnessStore(FakeAlertedStateStore, FakeLastLoadedReader):
    """Plays WarehouseFreshnessStore: `build` stands in for its constructor and returns itself."""

    error: Exception | None = None
    built: list[tuple[str, str]] = field(default_factory=list)
    loads: list[str] = field(default_factory=list)

    def build(
        self, project: Path, kind: str, warehouse: ResolvedWarehouse, *, environment: str
    ) -> "FakeFreshnessStore":
        self.built.append((kind, environment))
        return self

    def load(self, pipeline: str) -> Mapping[str, AlertedState]:
        self.loads.append(pipeline)
        if self.error is not None:
            raise self.error
        return super().load(pipeline)


@dataclass
class FakeConnectionProbe:
    """A ConnectionProbe that answers from `unreachable` and runs a DuckDB check inside `hold`."""

    unreachable: set[str] = field(default_factory=set)
    error: Exception | None = None
    hold: Callable[[], AbstractContextManager[object]] = nullcontext
    dialed: list[ResolvedConnection] = field(default_factory=list)
    source_calls: list[ResolvedConnection] = field(default_factory=list)
    duckdb_calls: list[str] = field(default_factory=list)

    def postgres(self, connection: ResolvedConnection) -> bool:
        return self._dial(connection)

    def source(self, connection: ResolvedConnection) -> bool:
        self.source_calls.append(connection)
        return self._dial(connection)

    def _dial(self, connection: ResolvedConnection) -> bool:
        if self.error is not None:
            raise self.error
        self.dialed.append(connection)
        return connection.database not in self.unreachable

    def duckdb(self, path: str) -> bool:
        with self.hold():
            self.duckdb_calls.append(path)
            return path not in self.unreachable

    @property
    def databases(self) -> list[str]:
        return [connection.database for connection in self.dialed]


BRANCH_NEIGHBOUR_SCHEMAS = (
    "analytics",
    "raw_shop",
    "adops",
    "br_feat__raw_shop",
    "br_feat__analytics",
    "br_feat2__analytics",
)


@dataclass
class FakeBranchSchemas:
    """Plays both the Warehouse schema admin and the Branch's local state a drop-branch uses."""

    names: tuple[str, ...] = BRANCH_NEIGHBOUR_SCHEMAS
    error: Exception | None = None
    listed: list[ResolvedWarehouse] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    dropped_from: list[ResolvedWarehouse] = field(default_factory=list)
    deleted_state: list[str] = field(default_factory=list)

    def list_schemas(self, warehouse: ResolvedWarehouse) -> list[str]:
        self.listed.append(warehouse)
        if self.error is not None:
            raise self.error
        return list(self.names)

    def drop(self, warehouse: ResolvedWarehouse, schema: str) -> None:
        self.dropped.append(schema)
        self.dropped_from.append(warehouse)

    def delete(self, environment: str) -> None:
        self.deleted_state.append(environment)


@dataclass
class FakeStagingCopies:
    """The StagingCopies port over `schemas`: each schema's markers, None once it is gone, or
    the error reading it raises.

    `later` replaces `schemas` from the second listing on; `outcomes` are the drops that do not
    succeed. `views` are what the list reads, `removed` what a drop takes with it. `locks` gets
    a mark per listing, view look-up and drop.
    """

    schemas: Mapping[str, Collection[object] | Exception | None] = field(default_factory=dict)
    exists: bool = True
    readable: bool = True
    later: Mapping[str, Collection[object] | Exception | None] | None = None
    outcomes: Mapping[str, DropOutcome] = field(default_factory=dict)
    views: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    removed: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    locks: "FakeLocks | None" = None
    listed: int = 0
    read: list[str] = field(default_factory=list)

    def warehouse_exists(self) -> bool:
        return self.exists

    def list_schemas(self) -> list[str]:
        self.listed += 1
        if self.listed > 1 and self.later is not None:
            self.schemas = self.later
        self._mark("list")
        return list(self.schemas)

    def readable_during_a_run(self) -> bool:
        return self.readable

    def dependent_views(self, schema: str) -> tuple[str, ...]:
        self._mark(f"views {schema}")
        return self.views.get(schema, ())

    def drop(self, schema: str) -> DropResult:
        self._mark(f"drop {schema}")
        outcome = self.outcomes.get(schema, DropOutcome.GONE)
        return DropResult(outcome, self.removed.get(schema, ()))

    def _mark(self, event: str) -> None:
        if self.locks is not None:
            self.locks.mark(event)

    def marker_names(self, schema: str) -> Collection[object] | None:
        self.read.append(schema)
        markers = self.schemas[schema]
        if isinstance(markers, Exception):
            raise markers
        return markers


@dataclass
class FakeLocks:
    """Stands in for warehouse_lock; `events` interleaves lock entry/exit with test marks.

    The lock is lost once the event `lost_after` is marked.
    """

    error: Exception | None = None
    events: list[tuple[str, ...]] = field(default_factory=list)
    warehouses: list[ResolvedWarehouse] = field(default_factory=list)
    timeouts: list[float] = field(default_factory=list)
    pipelines: list[str | None] = field(default_factory=list)
    lost_after: str | None = None

    @contextmanager
    def build(
        self,
        warehouse: ResolvedWarehouse,
        project: Path,
        environment: str,
        timeout: float = DEFAULT_LOCK_TIMEOUT,
        pipeline: str | None = None,
    ) -> Iterator[HeldLock]:
        self.timeouts.append(timeout)
        self.pipelines.append(pipeline)
        if self.error is not None:
            raise self.error
        self.warehouses.append(warehouse)
        self.events.append(("enter", environment))
        try:
            yield HeldLock(nullcontext, lambda: (self.lost_after,) not in self.events)
        finally:
            self.events.append(("exit", environment))

    def mark(self, event: str) -> None:
        self.events.append((event,))


@dataclass
class FakeFreeSpace:
    """The FreeSpace port in memory: hands out `free` in turn, repeating the last value."""

    free: list[int | None] = field(default_factory=lambda: [10**15])
    asked: list[tuple[ResolvedDuckDb, str]] = field(default_factory=list)

    def free_bytes(self, warehouse: ResolvedDuckDb, environment: str) -> int | None:
        self.asked.append((warehouse, environment))
        return self.free[min(len(self.asked), len(self.free)) - 1]


@dataclass
class RecordingHeavyReadSlot:
    """The HeavyReadSlot port in memory.

    It stays busy for `busy_polls` polls, each one inside the step_aside it was given, and then
    raises HeavyReadBusy when `gives_up`, else holds. Pass another fake's `events` list to
    interleave its ("slot", ...) events with them.
    """

    busy_polls: int = 0
    gives_up: bool = False
    events: list = field(default_factory=list)
    waits: list[float] = field(default_factory=list)
    step_asides: list[Callable[[], AbstractContextManager[None]]] = field(default_factory=list)

    @contextmanager
    def hold(
        self,
        wait: float,
        on_wait: Callable[[], None],
        step_aside: Callable[[], AbstractContextManager[None]],
    ) -> Iterator[None]:
        self.waits.append(wait)
        self.step_asides.append(step_aside)
        if self.busy_polls or self.gives_up:
            on_wait()
        for _ in range(self.busy_polls):
            with step_aside():
                self.events.append(("slot", "poll"))
        if self.gives_up:
            raise HeavyReadBusy()
        self.events.append(("slot", "enter"))
        try:
            yield
        finally:
            self.events.append(("slot", "exit"))

    def count(self, event: str) -> int:
        return self.events.count(("slot", event))


@dataclass
class FakeEnvironmentWarehouse:
    """The EnvironmentWarehouse port in memory: every opening hands out these same fakes.

    Openings go through `locks`, so a run records its lock_timeout and a set `locks.error`
    refuses it; a `busy` read raises WarehouseBusy.
    """

    environment: str = "dev"
    warehouse: ResolvedWarehouse = field(default_factory=lambda: ResolvedDuckDb("dev.duckdb"))
    opener: Opener = Opener.PERSON
    lock_environment: str | None = None
    layout: SchemaLayout = field(default_factory=SchemaLayout.default)
    sync: RecordingSync = field(default_factory=RecordingSync)
    transform: FakeTransform = field(default_factory=FakeTransform)
    reverse_sync: FakeReverseSync = field(default_factory=FakeReverseSync)
    fingerprints: FakeFingerprintStore = field(default_factory=FakeFingerprintStore)
    files: FakeProjectFiles = field(default_factory=FakeProjectFiles)
    deploy_state: FakeDeployStateStore | None = field(default_factory=FakeDeployStateStore)
    snapshots: FakeSnapshotStore = field(default_factory=FakeSnapshotStore)
    load_history: FakeLoadHistory | None = None
    load_baseline: FakeLoadBaselineReader | None = None
    alerted_state: FakeAlertedStateStore = field(default_factory=FakeAlertedStateStore)
    last_loaded: FakeLastLoadedReader = field(default_factory=FakeLastLoadedReader)
    state_folder_message: str | None = None
    busy: bool = False
    locks: FakeLocks = field(default_factory=FakeLocks)
    sync_calls: list[tuple[str, SyncRewind | None]] = field(default_factory=list)
    pii_plans: list[PiiPlan | None] = field(default_factory=list)
    first_changed: list[int | None] = field(default_factory=list)

    @contextmanager
    def for_run(
        self, pipeline: Pipeline, lock_timeout: float = DEFAULT_LOCK_TIMEOUT
    ) -> Iterator["FakeRunHandle"]:
        with self.locks.build(
            self.warehouse, Path("."), self._lock_environment, lock_timeout, pipeline.name
        ):
            yield FakeRunHandle(self)

    @contextmanager
    def for_read(self) -> Iterator["FakeReadHandle"]:
        if self.busy:
            raise WarehouseBusy()
        yield FakeReadHandle(self)

    @contextmanager
    def for_repair(self, wait: float) -> Iterator["FakeRepairHandle"]:
        with self.locks.build(self.warehouse, Path("."), self._lock_environment, wait) as held:
            yield FakeRepairHandle(self, held.still_held)

    @property
    def _lock_environment(self) -> str:
        """A Branch Environment takes stage's lock."""
        return self.environment if self.lock_environment is None else self.lock_environment


@dataclass(frozen=True)
class _FakeOpening:
    _opened: FakeEnvironmentWarehouse

    @property
    def environment(self) -> str:
        return self._opened.environment

    @property
    def warehouse(self) -> ResolvedWarehouse:
        return self._opened.warehouse


@dataclass(frozen=True)
class FakeRunHandle(_FakeOpening):
    @property
    def layout(self) -> SchemaLayout:
        return self._opened.layout

    @property
    def fingerprints(self) -> FakeFingerprintStore:
        return self._opened.fingerprints

    @property
    def fingerprinting(self) -> StepFingerprinting:
        return StepFingerprinting(self._opened.fingerprints, self._opened.files)

    @property
    def deploy_state(self) -> FakeDeployStateStore | None:
        return self._opened.deploy_state

    @property
    def snapshots(self) -> FakeSnapshotStore:
        return self._opened.snapshots

    @property
    def load_history(self) -> FakeLoadHistory | None:
        return self._opened.load_history

    @property
    def load_baseline(self) -> FakeLoadBaselineReader | None:
        return self._opened.load_baseline

    @property
    def state_folder_message(self) -> str | None:
        return self._opened.state_folder_message

    def sync(
        self, pipeline_file: str, rewind: SyncRewind | None = None, *, pii: PiiPlan | None = None
    ) -> RecordingSync:
        self._opened.sync_calls.append((pipeline_file, rewind))
        self._opened.pii_plans.append(pii)
        return self._opened.sync

    def transform(self, first_changed: int | None = None) -> FakeTransform:
        self._opened.first_changed.append(first_changed)
        return self._opened.transform

    def reverse_sync(self, first_changed: int | None = None) -> FakeReverseSync:
        self._opened.first_changed.append(first_changed)
        return self._opened.reverse_sync

    @contextmanager
    def step_aside(self) -> Iterator[None]:
        self._opened.locks.mark("step aside")
        try:
            yield
        finally:
            self._opened.locks.mark("step back")


@dataclass(frozen=True)
class FakeReadHandle(_FakeOpening):
    @property
    def snapshots(self) -> FakeSnapshotStore:
        return self._opened.snapshots

    @property
    def alerted_state(self) -> FakeAlertedStateStore:
        return self._opened.alerted_state

    @property
    def last_loaded(self) -> FakeLastLoadedReader:
        return self._opened.last_loaded

    @contextmanager
    def hold(self) -> Iterator[None]:
        if self._opened.busy:
            raise WarehouseBusy()
        yield

    def sync(self, pipeline_file: str) -> RecordingSync:
        self._opened.sync_calls.append((pipeline_file, None))
        return self._opened.sync


@dataclass(frozen=True)
class FakeRepairHandle(_FakeOpening):
    _still_held: Callable[[], bool]

    def lock_is_held(self) -> bool:
        return self._still_held()

    @property
    def fingerprints(self) -> FakeFingerprintStore:
        return self._opened.fingerprints

    @property
    def deploy_state(self) -> FakeDeployStateStore | None:
        return self._opened.deploy_state
