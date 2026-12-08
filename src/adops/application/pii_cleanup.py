"""Which loaded tables a pii change forces to reload from the Source."""

from collections.abc import Iterable, Mapping

from adops.domain.document_shape import PIN_TABLE_SEPARATOR, is_child_table
from adops.domain.pii import (
    HASHED_COLUMN_TYPE,
    EnvironmentKind,
    PiiTreatment,
    own_treatments,
    table_treatments,
    tightened_columns,
)
from adops.domain.pipeline import SyncStep, SyncTable
from adops.domain.schema_snapshot import BreakingChange, BreakingChangeKind

RELOADED_NOTE = "{table}: reloaded from the Source because a pii change was accepted"


def tables_to_reload(
    step: SyncStep,
    accepted: Mapping[str, Iterable[BreakingChange]],
    kind: EnvironmentKind,
) -> tuple[str, ...]:
    """The Step's tables, in Step order, with an accepted change their pii: setting causes.

    `accepted` is keyed by loaded table; a Child table's change reloads its main table.
    """
    return tuple(table.name for table in step.tables if _has_pii_change(table, accepted, kind))


def tables_to_reload_for_tightening(
    step: SyncStep,
    recorded: Mapping[str, Mapping[str, PiiTreatment] | None],
    changes: Mapping[str, Iterable[BreakingChange]],
    kind: EnvironmentKind,
) -> tuple[str, ...]:
    """The Step's tables, in Step order, with a column now treated more strictly.

    `recorded` holds the treatments saved with each loaded table's snapshot, None when the
    snapshot predates them; a loaded table missing from it has no snapshot, so nothing to reload.
    A column with a Breaking Change in `changes` is left to the Breaking Change path, and a Child
    table's tightening reloads its main table.
    """
    return tuple(
        table.name
        for table in step.tables
        if any(
            _tightened(table, loaded_table, treatments, changes.get(loaded_table, ()), kind)
            for loaded_table, treatments in recorded.items()
        )
    )


def snapshot_treatments(
    step: SyncStep, loaded_table: str, kind: EnvironmentKind
) -> dict[str, PiiTreatment]:
    """The treatments to save with a loaded table's snapshot: its own columns' only."""
    owners = sorted(step.tables, key=lambda table: table.name != loaded_table)
    for table in owners:
        prefix = _pii_key_prefix(table.name, loaded_table)
        if prefix is not None:
            return own_treatments(table_treatments(table, kind), loaded_table if prefix else None)
    return {}


def in_step_order(step: SyncStep, *tables: Iterable[str]) -> tuple[str, ...]:
    picked = {name for names in tables for name in names}
    return tuple(table.name for table in step.tables if table.name in picked)


def _tightened(
    table: SyncTable,
    loaded_table: str,
    recorded: Mapping[str, PiiTreatment] | None,
    changes: Iterable[BreakingChange],
    kind: EnvironmentKind,
) -> bool:
    prefix = _pii_key_prefix(table.name, loaded_table)
    if prefix is None:
        return False
    current = own_treatments(table_treatments(table, kind), loaded_table if prefix else None)
    changed = {change.column for change in changes}
    return not tightened_columns(recorded, current) <= changed


def _has_pii_change(
    table: SyncTable,
    accepted: Mapping[str, Iterable[BreakingChange]],
    kind: EnvironmentKind,
) -> bool:
    treatments = table_treatments(table, kind)
    if not treatments:
        return False
    for loaded_table, changes in accepted.items():
        prefix = _pii_key_prefix(table.name, loaded_table)
        if prefix is None:
            continue
        for change in changes:
            if _caused_by(treatments.get(prefix + change.column), change):
                return True
    return False


def _pii_key_prefix(table: str, loaded_table: str) -> str | None:
    """How pii: names a column of `loaded_table`: bare on the main table, `child.` on a Child."""
    if loaded_table == table:
        return ""
    if is_child_table(loaded_table, table):
        return loaded_table + PIN_TABLE_SEPARATOR
    return None


def _caused_by(treatment: PiiTreatment | None, change: BreakingChange) -> bool:
    if treatment is PiiTreatment.DROP:
        return change.kind is BreakingChangeKind.DROPPED
    if treatment is PiiTreatment.HASH:
        return (
            change.kind is BreakingChangeKind.RETYPED and change.current_type == HASHED_COLUMN_TYPE
        )
    return False
