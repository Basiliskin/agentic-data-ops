"""Heavy Reads of a Sync Step, judged from Source statistics before any row is read."""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, field

from adops.application.ports import HeavyReadSlot, ResolvedSource, ResolvedWarehouse, Sync
from adops.domain.checks import SyncMode
from adops.domain.free_space import total_bytes
from adops.domain.heavy_policy import (
    HeavyAction,
    UnapprovedRead,
    heavy_action,
    refused_reads,
    unapproved_reads,
)
from adops.domain.heavy_read import (
    HeavyFacts,
    HeavyLimit,
    HeavyVerdict,
    ReadKind,
    cursor_index_note,
    cursor_index_warning,
    heavy_note,
    judge_heavy_read,
    needs_batched_read,
    needs_heavy_slot,
    needs_light_staging_load,
    needs_staging_load,
)
from adops.domain.pii import EnvironmentKind
from adops.domain.pipeline import SyncStep, SyncTable

UNMEASURED = HeavyFacts()
HEAVY_SLOT_WAIT = 2 * 60 * 60

# Gets the Pipeline, the Environment, the Step and its unapproved or stale reads, in Step order.
OnUnapprovedReads = Callable[[str, str, str, Sequence[UnapprovedRead]], None]


def measure(
    sync: Sync, step: SyncStep, source: ResolvedSource, warehouse: ResolvedWarehouse
) -> dict[str, HeavyFacts]:
    return {table.name: _measure(sync, step, table, source, warehouse) for table in step.tables}


def _measure(
    sync: Sync,
    step: SyncStep,
    table: SyncTable,
    source: ResolvedSource,
    warehouse: ResolvedWarehouse,
) -> HeavyFacts:
    # Never through PlannedStep._guard: unreadable statistics are a warning, not a failed Step.
    try:
        return sync.heavy_facts(step, table, source, warehouse)
    except Exception:
        return UNMEASURED


def read_kind_for(
    table: SyncTable,
    facts: HeavyFacts,
    reloaded_cause: ReadKind | None = None,
    backfill_table: str | None = None,
) -> ReadKind:
    if reloaded_cause is not None:
        return reloaded_cause
    if table.name == backfill_table:
        return ReadKind.BACKFILL
    whole = table.mode is SyncMode.FULL_REFRESH or not facts.saved_cursor
    if facts.warehouse_switched and whole:
        return ReadKind.RELOAD_WAREHOUSE_SWITCH
    if table.mode is SyncMode.FULL_REFRESH:
        return ReadKind.FULL_REFRESH
    if facts.saved_cursor:
        return ReadKind.INCREMENTAL_CURSOR
    return ReadKind.INCREMENTAL_FIRST_RUN


def reload_causes(
    step: SyncStep,
    cleanup: Collection[str],
    tightening: Collection[str],
    redaction: Collection[str],
    key_retype: Collection[str] = (),
) -> dict[str, ReadKind]:
    """Each reloaded table, in Step order, with the first of its causes."""
    causes = (
        (cleanup, ReadKind.RELOAD_PII_CLEANUP),
        (tightening, ReadKind.RELOAD_PII_TIGHTENING),
        (redaction, ReadKind.RELOAD_REDACTION_CHANGE),
        (key_retype, ReadKind.RELOAD_KEY_RETYPE),
    )
    found: dict[str, ReadKind] = {}
    for table in step.tables:
        for tables, kind in causes:
            if table.name in tables:
                found[table.name] = kind
                break
    return found


def heavy_notes(
    table: SyncTable,
    facts: HeavyFacts,
    kind: ReadKind,
    environment_kind: EnvironmentKind,
    limit: HeavyLimit | None = None,
) -> tuple[str, ...]:
    return _verdict_notes(
        table, judge_heavy_read(facts, kind, table.heavy, limit), environment_kind
    )


def _verdict_notes(
    table: SyncTable, verdict: HeavyVerdict, environment_kind: EnvironmentKind
) -> tuple[str, ...]:
    notes: list[str] = []
    note = heavy_note(table.name, verdict)
    if note is not None and heavy_action(verdict, environment_kind) is HeavyAction.WARN:
        notes.append(note)
    if _cursor_warning(table, verdict):
        notes.append(cursor_index_note(table.name, table.cursor or ""))
    return tuple(notes)


def _cursor_warning(table: SyncTable, verdict: HeavyVerdict) -> bool:
    if verdict.kind is ReadKind.RELOAD_WAREHOUSE_SWITCH:
        return table.mode is SyncMode.INCREMENTAL and verdict.facts.cursor_indexed is False
    return cursor_index_warning(verdict.facts, verdict.kind)


def needs_slot(verdicts: Iterable[HeavyVerdict]) -> bool:
    return any(needs_heavy_slot(verdict) for verdict in verdicts)


@dataclass
class HeavyReads:
    """The Step's Heavy Verdicts, judged at Sync start and again for each reloaded table."""

    step: SyncStep
    facts: Mapping[str, HeavyFacts]
    environment_kind: EnvironmentKind
    limit: HeavyLimit | None = None
    backfill_table: str | None = None
    _verdicts: dict[str, HeavyVerdict] = field(init=False, default_factory=dict)

    def __post_init__(self) -> None:
        for table in self.step.tables:
            self._judge(table, None)

    def rejudge_reloads(self, causes: Mapping[str, ReadKind]) -> None:
        for table in self.step.tables:
            if table.name in causes:
                self._judge(table, causes[table.name])

    @property
    def notes(self) -> tuple[str, ...]:
        return tuple(
            note
            for table in self.step.tables
            for note in _verdict_notes(table, self._verdicts[table.name], self.environment_kind)
        )

    @property
    def unapproved(self) -> tuple[UnapprovedRead, ...]:
        """The unapproved and stale reads in Step order, also where they do not stop the Step."""
        return unapproved_reads(self._verdicts)

    @property
    def refused(self) -> tuple[UnapprovedRead, ...]:
        """The reads that stop the Step in this Environment, in Step order."""
        return refused_reads(self.unapproved, self.environment_kind)

    @property
    def needs_slot(self) -> bool:
        return needs_slot(self._verdicts.values())

    @property
    def slot_tables(self) -> tuple[str, ...]:
        """The tables that need the Heavy Read Slot, in Step order."""
        return tuple(name for name, verdict in self._verdicts.items() if needs_heavy_slot(verdict))

    @property
    def staged_tables(self) -> frozenset[str]:
        """The Full Refresh tables, light and heavy, that load through a Staging Copy and a
        Swap."""
        return self._full_refresh_tables(
            lambda verdict: needs_staging_load(verdict) or needs_light_staging_load(verdict)
        )

    @property
    def stages_a_heavy_table(self) -> bool:
        return bool(self._full_refresh_tables(needs_staging_load))

    @property
    def batched_tables(self) -> frozenset[str]:
        """The heavy tables whose rows are read in Batches: every heavy staged table, and heavy
        Incremental first runs, which load straight into the visible table."""
        return frozenset(
            name for name, verdict in self._verdicts.items() if needs_batched_read(verdict)
        )

    @property
    def staged_in_order(self) -> tuple[str, ...]:
        staged = self.staged_tables
        return tuple(table.name for table in self.step.tables if table.name in staged)

    @property
    def staged_bytes(self) -> int | None:
        """The staged tables' summed Source-statistics size; None when any is unmeasured."""
        return total_bytes(self.facts.get(name, UNMEASURED).bytes for name in self.staged_in_order)

    def _full_refresh_tables(self, chosen: Callable[[HeavyVerdict], bool]) -> frozenset[str]:
        return frozenset(
            table.name
            for table in self.step.tables
            if table.mode is SyncMode.FULL_REFRESH and chosen(self._verdicts[table.name])
        )

    def _judge(self, table: SyncTable, cause: ReadKind | None) -> None:
        facts = self.facts.get(table.name, UNMEASURED)
        kind = read_kind_for(table, facts, cause, self.backfill_table)
        self._verdicts[table.name] = judge_heavy_read(facts, kind, table.heavy, self.limit)


@dataclass(frozen=True)
class HeavySlotAccess:
    """The Heavy Read Slot as one run uses it: how long to wait, where the waiting line goes,
    and how the run stands aside from its Warehouse-wide lock while it waits."""

    slot: HeavyReadSlot
    wait: float
    notice: Callable[[str], None]
    step_aside: Callable[[], AbstractContextManager[None]]


@dataclass
class HeavySlotHold:
    """Holds the Heavy Read Slot at most once for a Step, from its first heavy table until
    `stack` closes; does nothing without `access` or before any table needs the slot."""

    access: HeavySlotAccess | None
    step: str
    stack: ExitStack
    held: bool = False

    def take_if_needed(self, heavy: HeavyReads) -> None:
        access = self.access
        if self.held or access is None or not heavy.needs_slot:
            return
        tables = heavy.slot_tables

        def on_wait() -> None:
            access.notice(slot_waiting_line(self.step, tables, access.wait))

        self.stack.enter_context(access.slot.hold(access.wait, on_wait, access.step_aside))
        self.held = True


def slot_waiting_line(step: str, tables: Sequence[str], wait: float) -> str:
    return (
        f"Step {step}: waiting for the Heavy Read Slot to read {', '.join(tables)}; "
        f"another heavy read holds it (waits up to {wait_text(wait)})"
    )


def slot_busy_message(step: str, tables: Sequence[str], wait: float) -> str:
    reading = ", ".join(tables)
    if wait <= 0:
        return (
            f"Step {step}: the Server's Heavy Read Slot is busy with another heavy read, "
            f"so {reading} was not read; try again later"
        )
    return (
        f"Step {step}: gave up waiting for the Heavy Read Slot to read {reading} after "
        f"{wait_text(wait)}; another heavy read held it the whole time"
    )


def wait_text(seconds: float) -> str:
    for size, unit in ((3600, "hour"), (60, "minute")):
        if seconds >= size and seconds % size == 0:
            count = int(seconds // size)
            return f"{count} {unit}" + ("" if count == 1 else "s")
    return f"{seconds:g} seconds"
