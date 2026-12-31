from collections.abc import Collection, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Protocol, runtime_checkable

from adops.application.environment_warehouse import EnvironmentWarehouse
from adops.domain.leftover_staging import StagingVerdict, has_staging_copy_name, judge_schema


class SchemaInUse(Exception):
    """Another database session kept a schema locked for the whole wait."""


class DropOutcome(Enum):
    GONE = "gone"
    NOT_PROVEN = "not proven"
    IN_USE = "in use"
    FAILED = "failed"


@runtime_checkable
class StagingCopies(Protocol):
    """The schemas of one Warehouse, read to find leftover Staging Copies and drop them."""

    def warehouse_exists(self) -> bool:
        """False only for a DuckDB file that is not there yet; it is not created."""
        ...

    def readable_during_a_run(self) -> bool:
        """False for DuckDB, whose file only one process can have open for writing."""
        ...

    def list_schemas(self) -> Sequence[str]: ...

    def marker_names(self, schema: str) -> Collection[object] | None:
        """The pipeline names dlt wrote inside the schema, none when it has no readable marker.

        None when the schema is gone. Raises SchemaInUse when another session locks it.
        """
        ...

    def drop(self, schema: str) -> DropOutcome:
        """Drop the schema only if its name and markers, read again now, still prove it.

        GONE also when it was already gone. Never raises: one failed drop must not hide the
        others.
        """
        ...


@dataclass(frozen=True)
class FoundStagingCopies:
    proven: tuple[str, ...] = ()
    not_proven: tuple[str, ...] = ()
    in_use: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeletedStagingCopies:
    dropped: tuple[str, ...] = ()
    not_proven: tuple[str, ...] = ()
    in_use: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.in_use and not self.failed


def list_staging_copies(
    opening: EnvironmentWarehouse, copies: StagingCopies
) -> FoundStagingCopies | None:
    """Find leftover Staging Copies without changing anything; None when there is no Warehouse.

    The Warehouse is checked before it is opened, because opening creates a DuckDB file's folder.
    """
    if not copies.warehouse_exists():
        return None
    with opening.for_read() as read, read.hold():
        return find_staging_copies(copies)


def delete_staging_copies(
    opening: EnvironmentWarehouse, copies: StagingCopies, wait: float
) -> DeletedStagingCopies | None:
    """Drop every proven Staging Copy while no run can use one; None when there is no Warehouse.

    Runs open a Staging Copy only under the Warehouse lock, so what is proven under it is a
    leftover. Waiting for that lock holds new runs back, so where a run does not block reading,
    the lock is asked for only when there is something to drop.
    """
    if not copies.warehouse_exists():
        return None
    in_use: tuple[str, ...] = ()
    if copies.readable_during_a_run():
        found = find_staging_copies(copies)
        if not found.proven:
            return DeletedStagingCopies(not_proven=found.not_proven, in_use=found.in_use)
        in_use = found.in_use
    with opening.for_repair(wait):
        return _drop_proven(copies, in_use)


def _drop_proven(copies: StagingCopies, in_use: tuple[str, ...]) -> DeletedStagingCopies:
    """`in_use` are schemas that already used up their wait, so they are not tried again."""
    found = find_staging_copies(copies, skip=in_use)
    ended: dict[DropOutcome, list[str]] = {outcome: [] for outcome in DropOutcome}
    for schema in found.proven:
        ended[copies.drop(schema)].append(schema)
    return DeletedStagingCopies(
        dropped=tuple(ended[DropOutcome.GONE]),
        not_proven=tuple(sorted([*found.not_proven, *ended[DropOutcome.NOT_PROVEN]])),
        in_use=tuple(sorted([*in_use, *found.in_use, *ended[DropOutcome.IN_USE]])),
        failed=tuple(ended[DropOutcome.FAILED]),
    )


def find_staging_copies(copies: StagingCopies, skip: Collection[str] = ()) -> FoundStagingCopies:
    found: dict[StagingVerdict, list[str]] = {verdict: [] for verdict in StagingVerdict}
    in_use = []
    for schema in sorted(filter(has_staging_copy_name, copies.list_schemas())):
        if schema in skip:
            continue
        try:
            markers = copies.marker_names(schema)
        except SchemaInUse:
            in_use.append(schema)
            continue
        if markers is not None:
            found[judge_schema(schema, markers)].append(schema)
    return FoundStagingCopies(
        tuple(found[StagingVerdict.PROVEN]),
        tuple(found[StagingVerdict.NOT_PROVEN]),
        tuple(in_use),
    )
