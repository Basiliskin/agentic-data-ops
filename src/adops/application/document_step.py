"""How a Step that reads MongoDB judges, keeps and checks its main and Child table shapes."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from adops.application.ports import ResolvedWarehouse, SchemaSnapshotStore
from adops.domain.accepted_change_record import AcceptedChangeRecord
from adops.domain.checks import CheckResult
from adops.domain.document_rules import (
    DocumentVerdict,
    evaluate_child_table_checks,
    judge_document_shape,
)
from adops.domain.document_shape import ChildLoadFacts, DocumentFacts, is_child_table
from adops.domain.pipeline import SyncTable
from adops.domain.schema_snapshot import BreakingChange, BreakingChangeKind, TableShape


@dataclass(frozen=True)
class SnapshotScope:
    """Where one Step's snapshots live: the Warehouse, its Pipeline and its Source."""

    store: SchemaSnapshotStore
    warehouse: ResolvedWarehouse
    pipeline: str
    source: str

    def load(self, table: str) -> TableShape | None:
        return self.store.load(self.warehouse, self.pipeline, self.source, table)

    def child_tables_of(self, table: str) -> tuple[str, ...]:
        names = self.store.table_names(self.warehouse, self.pipeline, self.source)
        return tuple(sorted(name for name in names if is_child_table(name, table)))


@dataclass(frozen=True)
class DocumentTable:
    """One collection a Step reads: its measured shape and its last accepted table shapes."""

    table: SyncTable
    facts: DocumentFacts
    previous: Mapping[str, TableShape]

    @property
    def verdict(self) -> DocumentVerdict:
        return judge_document_shape(self.previous, self.facts, self.table.mode)

    @property
    def child_tables(self) -> tuple[str, ...]:
        return self.facts.child_tables

    def shapes_after(
        self, accepted: Mapping[str, Sequence[BreakingChange]]
    ) -> dict[str, TableShape]:
        """The shape to keep for every main and Child table once the load has passed.

        A column this Sync did not type (null only, or absent where that is not a drop) keeps
        its last accepted type, so a later retype of it is still caught.
        """
        names = sorted(set(self.previous) | set(self.facts.tables))
        return {name: self.shape_after(name, accepted.get(name, ())) for name in names}

    def shape_after(self, name: str, accepted: Iterable[BreakingChange]) -> TableShape:
        previous = self.previous.get(name)
        columns = dict(previous.columns) if previous is not None else {}
        measured = self.facts.tables.get(name)
        if measured is not None:
            columns.update(measured.column_types)
        for change in accepted:
            if change.kind is BreakingChangeKind.DROPPED:
                columns.pop(change.column, None)
        return TableShape(columns)

    def unreported_children(self, loads: Mapping[str, ChildLoadFacts]) -> tuple[str, ...]:
        return tuple(child for child in self.child_tables if child not in loads)

    def child_checks(self, loads: Mapping[str, ChildLoadFacts]) -> list[CheckResult]:
        """Checks for every Child table this Sync measured; each needs its load facts."""
        return [
            result
            for child in self.child_tables
            for result in evaluate_child_table_checks(
                child, self.facts, loads[child], self.table.skip_reason
            )
        ]


@dataclass(frozen=True)
class DocumentTables:
    """Every collection one Step reads, judged and checked together."""

    tables: tuple[DocumentTable, ...]

    def verdict(self) -> DocumentVerdict:
        verdicts = [document.verdict for document in self.tables]
        return DocumentVerdict(
            {table: found for verdict in verdicts for table, found in verdict.changes.items()},
            tuple(problem for verdict in verdicts for problem in verdict.problems),
        )

    def shapes_after(
        self, accepted: Mapping[str, Sequence[BreakingChange]]
    ) -> dict[str, TableShape]:
        return {
            name: shape
            for document in self.tables
            for name, shape in document.shapes_after(accepted).items()
        }

    def unreported_children(self, loads: Mapping[str, ChildLoadFacts]) -> tuple[str, ...]:
        return tuple(
            name for document in self.tables for name in document.unreported_children(loads)
        )

    def child_checks(self, loads: Mapping[str, ChildLoadFacts]) -> list[CheckResult]:
        return [result for document in self.tables for result in document.child_checks(loads)]


def load_document_tables(
    scope: SnapshotScope, tables: Iterable[SyncTable], facts: Mapping[str, DocumentFacts]
) -> DocumentTables:
    return DocumentTables(tuple(load_document_table(scope, t, facts[t.name]) for t in tables))


def load_document_table(
    scope: SnapshotScope, table: SyncTable, facts: DocumentFacts
) -> DocumentTable:
    """Read the main table's snapshot and every Child table snapshot saved for it."""
    names = (table.name, *scope.child_tables_of(table.name))
    previous = {}
    for name in names:
        shape = scope.load(name)
        if shape is not None:
            previous[name] = shape
    return DocumentTable(table, facts, previous)


def load_one_table(
    scope: SnapshotScope, table: SyncTable, facts: DocumentFacts, name: str
) -> DocumentTable:
    """Like load_document_table, but only for `name`: the main table or one Child table."""
    shape = scope.load(name)
    return DocumentTable(table, facts, {} if shape is None else {name: shape})


def owning_table(tables: Iterable[str], name: str) -> str | None:
    """The Step table `name` is, or is a Child table of; None when it belongs to none."""
    names = tuple(tables)
    if name in names:
        return name
    return next((table for table in names if is_child_table(name, table)), None)


def records_for(
    tables: Iterable[str], records: Iterable[AcceptedChangeRecord]
) -> tuple[AcceptedChangeRecord, ...]:
    """The records naming one of these tables or one of their Child tables."""
    names = tuple(tables)
    return tuple(record for record in records if owning_table(names, record.table) is not None)
