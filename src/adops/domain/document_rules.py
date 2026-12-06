"""When a document Sync must halt, judged over DocumentFacts (ADR-0017)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from adops.domain.checks import CheckName, CheckResult, SyncMode, _evaluate
from adops.domain.document_shape import (
    ChildLoadFacts,
    CollectionKind,
    DocumentFacts,
    TableFacts,
)
from adops.domain.schema_snapshot import (
    DLT_COLUMN_PREFIX,
    BreakingChange,
    BreakingChangeKind,
    TableShape,
)

CHILD_TABLE_CHECKS = (
    CheckName.KEY_UNIQUE,
    CheckName.KEY_NOT_NULL,
    CheckName.SOURCE_NOT_EMPTY,
    CheckName.ROWS_MATCH_LIST_ITEMS,
)

_FULL_REFRESH_ONLY_KINDS = {CollectionKind.VIEW: "view", CollectionKind.TIME_SERIES: "time-series"}


def collection_kind_refusal(kind: CollectionKind, mode: SyncMode) -> str | None:
    if kind is CollectionKind.CAPPED:
        return "capped collections cannot be synced"
    if kind in _FULL_REFRESH_ONLY_KINDS and mode is not SyncMode.FULL_REFRESH:
        return f"{_FULL_REFRESH_ONLY_KINDS[kind]} collections can only be synced by Full Refresh"
    return None


@dataclass(frozen=True)
class DocumentVerdict:
    """`changes` can be accepted with accept-schema; `problems` need a Pipeline edit."""

    changes: Mapping[str, tuple[BreakingChange, ...]] = field(default_factory=dict)
    problems: tuple[str, ...] = ()

    @property
    def halts(self) -> bool:
        return bool(self.changes or self.problems)


def judge_document_shape(
    previous: Mapping[str, TableShape], facts: DocumentFacts, mode: SyncMode
) -> DocumentVerdict:
    """Compare the last accepted main and Child table shapes with what this Sync read."""
    changes = {}
    for table, shape in sorted(previous.items()):
        found = _table_changes(shape, facts.tables.get(table), mode)
        if found:
            changes[table] = found
    return DocumentVerdict(changes, _problems(facts))


def _table_changes(
    previous: TableShape, current: TableFacts | None, mode: SyncMode
) -> tuple[BreakingChange, ...]:
    changes = []
    for column, previous_type in previous.columns.items():
        if column.startswith(DLT_COLUMN_PREFIX):
            continue
        current_type = None if current is None else current.column_types.get(column)
        if current_type is not None and current_type != previous_type:
            changes.append(
                BreakingChange(column, BreakingChangeKind.RETYPED, previous_type, current_type)
            )
        elif _missing_everywhere(column, current) and mode is SyncMode.FULL_REFRESH:
            changes.append(BreakingChange(column, BreakingChangeKind.DROPPED, previous_type))
    return tuple(sorted(changes, key=lambda change: (change.column, change.kind)))


def _missing_everywhere(column: str, current: TableFacts | None) -> bool:
    return current is None or column not in current.presence


def _problems(facts: DocumentFacts) -> tuple[str, ...]:
    problems = [
        f"{c.table}: fields {_and(c.field_paths)} all become column {c.column};"
        " give them different names with rename:"
        for c in facts.collisions
    ]
    problems.extend(
        f"{m.table}.{m.column} is pinned {m.pinned} but {m.label} has a {m.tag} there"
        + (f" ({m.rows} rows in all)" if m.rows > 1 else "")
        for m in facts.misfits
    )
    problems.extend(
        f"{table}.{column} has more than one type in this run ({', '.join(kinds)});"
        " pin one with columns:"
        for table, table_facts in sorted(facts.tables.items())
        for column, kinds in sorted(table_facts.mixed_types.items())
    )
    return tuple(problems)


def _and(items: tuple[str, ...]) -> str:
    return ", ".join(items[:-1]) + " and " + items[-1]


def evaluate_child_table_checks(
    child: str,
    facts: DocumentFacts,
    load: ChildLoadFacts,
    skip_reason: Callable[[str], str | None],
) -> list[CheckResult]:
    items_read = facts.list_items_read(child)
    rules: dict[str, Callable[[], str | None]] = {
        CheckName.KEY_UNIQUE: lambda: _count_failure(
            load.duplicate_keys, "duplicate Child key values in the Warehouse"
        ),
        CheckName.KEY_NOT_NULL: lambda: _count_failure(
            load.null_keys, "rows with an empty Child key in the Warehouse"
        ),
        CheckName.SOURCE_NOT_EMPTY: lambda: (
            "no list items in the Source" if items_read == 0 else None
        ),
        CheckName.ROWS_MATCH_LIST_ITEMS: lambda: (
            f"{load.rows_written} rows written, the documents had {items_read} list items"
            if load.rows_written != items_read
            else None
        ),
    }
    return _evaluate(child, skip_reason, CHILD_TABLE_CHECKS, lambda check: rules[check]())


def _count_failure(count: int, what: str) -> str | None:
    return f"{count} {what}" if count else None
