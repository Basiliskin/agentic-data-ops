"""Which Heavy Verdicts stop a read in which Environment, and what the user is told."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from adops.domain.heavy_read import (
    SAMPLE_REASON_SHOWN,
    STALE_FACTOR,
    WHOLE_READ_CAUSES,
    HeavyFacts,
    HeavyOutcome,
    HeavyVerdict,
    format_bytes,
    format_rows,
    format_size,
)
from adops.domain.pii import EnvironmentKind


class HeavyAction(StrEnum):
    WARN = "warn"
    STOP = "stop"


WARN_ONLY_KINDS = frozenset({EnvironmentKind.STAGE, EnvironmentKind.PROD})
UNAPPROVED_OUTCOMES = frozenset({HeavyOutcome.UNAPPROVED, HeavyOutcome.STALE})
QUIET_OUTCOMES = frozenset({HeavyOutcome.LIGHT, HeavyOutcome.APPROVED, HeavyOutcome.NOT_JUDGED})


def heavy_action(verdict: HeavyVerdict, kind: EnvironmentKind) -> HeavyAction | None:
    """What a read does about its verdict; None when there is nothing to say."""
    if verdict.outcome in QUIET_OUTCOMES:
        return None
    if verdict.outcome in UNAPPROVED_OUTCOMES and kind not in WARN_ONLY_KINDS:
        return HeavyAction.STOP
    return HeavyAction.WARN


@dataclass(frozen=True)
class UnapprovedRead:
    """A table whose Heavy Read has no Heavy Approval, or only a Stale Approval."""

    table: str
    verdict: HeavyVerdict


def unapproved_reads(verdicts: Mapping[str, HeavyVerdict]) -> tuple[UnapprovedRead, ...]:
    """Every unapproved or stale read, in the order given and whatever the Environment."""
    return tuple(
        UnapprovedRead(table, verdict)
        for table, verdict in verdicts.items()
        if verdict.outcome in UNAPPROVED_OUTCOMES
    )


def refused_reads(
    reads: Sequence[UnapprovedRead], kind: EnvironmentKind
) -> tuple[UnapprovedRead, ...]:
    return tuple(read for read in reads if heavy_action(read.verdict, kind) is HeavyAction.STOP)


def refusal_text(reads: Sequence[UnapprovedRead]) -> str:
    return "\n".join(
        (
            "Heavy Read refused. Once a person agrees to the read, put the heavy: line shown "
            "on the table in its Pipeline:",
            *(f"  {_refused_table(read)}" for read in reads),
        )
    )


def unapproved_text(reads: Sequence[UnapprovedRead]) -> str:
    """One line for a message: each table's size, the limit and what its approval lacks."""
    return "; ".join(f"{_sized_table(read)}, {_approval_state(read.verdict)}" for read in reads)


def _approval_state(verdict: HeavyVerdict) -> str:
    if verdict.outcome is HeavyOutcome.STALE:
        return f"Stale Approval for {format_size(verdict.approved_at_size)}"
    return "no Heavy Approval"


def _sized_table(read: UnapprovedRead) -> str:
    verdict = read.verdict
    limit = f"{format_rows(verdict.limit.rows)} or {format_bytes(verdict.limit.bytes)}"
    cause = WHOLE_READ_CAUSES.get(verdict.kind)
    because = "" if cause is None else f" ({cause})"
    return f"{read.table}: {_measured(verdict.facts)}, limit {limit}{because}"


def _refused_table(read: UnapprovedRead) -> str:
    verdict = read.verdict
    size = _sized_table(read)
    line = _approval_line(verdict.facts)
    if verdict.outcome is HeavyOutcome.STALE:
        return (
            f"{size}; it has a Stale Approval, more than {STALE_FACTOR}x its approved_at_size "
            f"{format_size(verdict.approved_at_size)}; renew it: {line}"
        )
    return f"{size}; it has no Heavy Approval; add: {line}"


def _measured(facts: HeavyFacts) -> str:
    """At least one of the two sizes is known, because it is over the Heavy Limit."""
    known = []
    if facts.rows is not None:
        known.append(format_rows(facts.rows))
    if facts.bytes is not None:
        known.append(format_bytes(facts.bytes))
    return " and ".join(known)


def _approval_line(facts: HeavyFacts) -> str:
    # No thousands commas: a comma would split the inline YAML mapping.
    size = f"{facts.rows} rows" if facts.rows else f"{facts.bytes} bytes"
    return f"heavy: {{reason: {SAMPLE_REASON_SHOWN}, approved_at_size: {size}}}"
