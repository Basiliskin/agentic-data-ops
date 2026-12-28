import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ConfigDict, model_validator

from adops.domain.errors import RuleViolation

STALE_FACTOR = 3
DEFAULT_LIMIT_ROWS = 1_000_000
DEFAULT_LIMIT_BYTES = 1_000_000_000

HEAVY_SHAPE = "must be a mapping with reason and approved_at_size"
HEAVY_UNKNOWN_KEY = "not a heavy: setting; use reason and approved_at_size"
REASON_REQUIRED = "required: say why this table may be read whole"
REASON_SAMPLE = "still the sample text adops shows: write the real reason it may be read whole"
SAMPLE_REASON_SHOWN = "<why it may be read whole>"
SAMPLE_REASON_SHORT = "..."
SAMPLE_REASONS = frozenset({SAMPLE_REASON_SHOWN, SAMPLE_REASON_SHORT})
APPROVED_AT_SIZE_REQUIRED = "required: the size the approval covers, such as 2M rows or 40 GB"
APPROVED_AT_SIZE_SHAPE = "must be a row count such as 2000000 or 2M rows, or a size such as 40 GB"
LIMIT_SHAPE = "must be a mapping with rows and/or size"
LIMIT_UNKNOWN_KEY = "not a heavy_limit setting; use rows and size"
LIMIT_ROWS_SHAPE = "must be a row count such as 1000000 or 1M"
LIMIT_SIZE_SHAPE = "must be a size such as 1 GB"
NOT_POSITIVE = "must be more than zero"

_COUNT = re.compile(
    r"(?P<number>\d{1,3}(?:,\d{3})+|\d+)(?:\.(?P<fraction>\d+))?\s*(?P<scale>[kKmM])?"
    r"(?:\s*(?:rows?|documents?))?",
    re.IGNORECASE,
)
_BYTES = re.compile(r"(?P<number>\d+(?:\.\d+)?)\s*(?P<unit>KB|MB|GB|TB|bytes?)", re.IGNORECASE)
_COUNT_SCALES = {"k": 1_000, "m": 1_000_000}
_BYTE_UNITS = {"kb": 10**3, "mb": 10**6, "gb": 10**9, "tb": 10**12, "byte": 1, "bytes": 1}


class SizeUnit(StrEnum):
    ROWS = "rows"
    BYTES = "bytes"


@dataclass(frozen=True)
class HeavySize:
    amount: int
    unit: SizeUnit


def _positive(amount: int) -> int:
    if amount <= 0:
        raise ValueError(NOT_POSITIVE)
    return amount


def _row_count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return _positive(value)
    if not isinstance(value, str):
        return None
    match = _COUNT.fullmatch(value.strip())
    if match is None:
        return None
    number = Decimal(match["number"].replace(",", "") + "." + (match["fraction"] or "0"))
    scale = match["scale"]
    amount = number * _COUNT_SCALES[scale.lower()] if scale else number
    if amount != amount.to_integral_value():
        return None
    return _positive(int(amount))


def _byte_text(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    match = _BYTES.fullmatch(value.strip())
    if match is None:
        return None
    return _positive(int(Decimal(match["number"]) * _BYTE_UNITS[match["unit"].lower()]))


def _byte_size(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return _positive(value)
    return _byte_text(value)


def _parse_size(value: Any) -> HeavySize | None:
    if isinstance(value, HeavySize):
        return value
    byte_size = _byte_text(value)
    if byte_size is not None:
        return HeavySize(byte_size, SizeUnit.BYTES)
    rows = _row_count(value)
    return None if rows is None else HeavySize(rows, SizeUnit.ROWS)


def _checked(
    location: str, parse: Callable[[Any], Any], value: Any, shape: str
) -> tuple[Any, list]:
    try:
        parsed = parse(value)
    except ValueError as error:
        return None, [((location,), str(error))]
    if parsed is None:
        return None, [((location,), shape)]
    return parsed, []


class HeavyApproval(BaseModel):
    """A table's `heavy:` line: the written approval to read it whole up to a size."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reason: str
    approved_at_size: HeavySize

    @model_validator(mode="before")
    @classmethod
    def _parse(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            raise RuleViolation([((), HEAVY_SHAPE)])
        problems = [
            ((key,), HEAVY_UNKNOWN_KEY) for key in data if key not in ("reason", "approved_at_size")
        ]
        reason = data.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            problems.append((("reason",), REASON_REQUIRED))
        elif reason.strip() in SAMPLE_REASONS:
            problems.append((("reason",), REASON_SAMPLE))
        size = None
        if "approved_at_size" not in data:
            problems.append((("approved_at_size",), APPROVED_AT_SIZE_REQUIRED))
        else:
            size, size_problems = _checked(
                "approved_at_size", _parse_size, data["approved_at_size"], APPROVED_AT_SIZE_SHAPE
            )
            problems.extend(size_problems)
        if problems:
            raise RuleViolation(problems)
        return {"reason": reason, "approved_at_size": size}


class HeavyLimit(BaseModel):
    """A read is heavy when it is more than `rows` rows/documents or more than `bytes` bytes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rows: int = DEFAULT_LIMIT_ROWS
    bytes: int = DEFAULT_LIMIT_BYTES

    @model_validator(mode="before")
    @classmethod
    def _parse(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            raise RuleViolation([((), LIMIT_SHAPE)])
        problems = [((key,), LIMIT_UNKNOWN_KEY) for key in data if key not in ("rows", "size")]
        parsed = {}
        if "rows" in data:
            parsed["rows"], found = _checked("rows", _row_count, data["rows"], LIMIT_ROWS_SHAPE)
            problems.extend(found)
        if "size" in data:
            parsed["bytes"], found = _checked("size", _byte_size, data["size"], LIMIT_SIZE_SHAPE)
            problems.extend(found)
        if problems:
            raise RuleViolation(problems)
        return parsed


class ReadKind(StrEnum):
    FULL_REFRESH = "full_refresh"
    INCREMENTAL_FIRST_RUN = "incremental_first_run"
    INCREMENTAL_CURSOR = "incremental_cursor"
    BACKFILL = "backfill"
    RELOAD_PII_TIGHTENING = "reload_pii_tightening"
    RELOAD_REDACTION_CHANGE = "reload_redaction_change"
    RELOAD_PII_CLEANUP = "reload_pii_cleanup"
    RELOAD_WAREHOUSE_SWITCH = "reload_warehouse_switch"
    RELOAD_KEY_RETYPE = "reload_key_retype"


INCREMENTAL_KINDS = frozenset(
    {ReadKind.INCREMENTAL_FIRST_RUN, ReadKind.INCREMENTAL_CURSOR, ReadKind.BACKFILL}
)


@dataclass(frozen=True)
class HeavyFacts:
    """What an adapter measured before reading; None means it could not be measured."""

    rows: int | None = None
    bytes: int | None = None
    cursor_indexed: bool | None = None
    saved_cursor: bool = False
    cursor_match_rows: int | None = None
    # Set for a Source whose size is never measured, such as a Community Source.
    not_judged: bool = False
    # The adapter measures whether the Step last ran on another Warehouse; the domain judges it.
    warehouse_switched: bool = False


class HeavyOutcome(StrEnum):
    LIGHT = "light"
    APPROVED = "approved"
    UNAPPROVED = "unapproved"
    STALE = "stale"
    SIZE_UNKNOWN = "size_unknown"
    UNPLANNED_BIG_INCREMENTAL = "unplanned_big_incremental"
    NOT_JUDGED = "not_judged"


@dataclass(frozen=True)
class HeavyVerdict:
    outcome: HeavyOutcome
    kind: ReadKind
    facts: HeavyFacts
    limit: HeavyLimit
    approved_at_size: HeavySize | None = None


def judge_heavy_read(
    facts: HeavyFacts,
    kind: ReadKind,
    approval: HeavyApproval | None,
    limit: HeavyLimit | None = None,
) -> HeavyVerdict:
    limit = limit or HeavyLimit()
    if facts.not_judged:
        outcome = HeavyOutcome.NOT_JUDGED
    elif kind is ReadKind.INCREMENTAL_CURSOR and facts.saved_cursor:
        outcome = _judge_cursor_run(facts.cursor_match_rows, limit)
    elif kind is ReadKind.BACKFILL and _window_within(facts.cursor_match_rows, limit):
        outcome = HeavyOutcome.LIGHT
    else:
        outcome = _judge_table_size(facts, approval, limit)
    approved_at_size = None if approval is None else approval.approved_at_size
    return HeavyVerdict(outcome, kind, facts, limit, approved_at_size)


def _judge_cursor_run(changed_rows: int | None, limit: HeavyLimit) -> HeavyOutcome:
    if changed_rows is None:
        return HeavyOutcome.SIZE_UNKNOWN
    if changed_rows > limit.rows:
        return HeavyOutcome.UNPLANNED_BIG_INCREMENTAL
    return HeavyOutcome.LIGHT


def _window_within(window_rows: int | None, limit: HeavyLimit) -> bool:
    return window_rows is not None and window_rows <= limit.rows


def _judge_table_size(
    facts: HeavyFacts, approval: HeavyApproval | None, limit: HeavyLimit
) -> HeavyOutcome:
    over_rows = facts.rows is not None and facts.rows > limit.rows
    over_bytes = facts.bytes is not None and facts.bytes > limit.bytes
    if not (over_rows or over_bytes):
        # A measure that could not be read might be the one over the limit.
        if facts.rows is None or facts.bytes is None:
            return HeavyOutcome.SIZE_UNKNOWN
        return HeavyOutcome.LIGHT
    if approval is None:
        return HeavyOutcome.UNAPPROVED
    approved = approval.approved_at_size
    current = facts.rows if approved.unit is SizeUnit.ROWS else facts.bytes
    if current is not None and current > STALE_FACTOR * approved.amount:
        return HeavyOutcome.STALE
    return HeavyOutcome.APPROVED


def cursor_index_warning(facts: HeavyFacts, kind: ReadKind) -> bool:
    return kind in INCREMENTAL_KINDS and facts.cursor_indexed is False


def needs_heavy_slot(verdict: HeavyVerdict) -> bool:
    if verdict.outcome in (HeavyOutcome.LIGHT, HeavyOutcome.NOT_JUDGED):
        return False
    if verdict.outcome is HeavyOutcome.SIZE_UNKNOWN:
        return not _is_cursor_run(verdict)
    return True


STAGED_OUTCOMES = frozenset(
    {HeavyOutcome.APPROVED, HeavyOutcome.UNAPPROVED, HeavyOutcome.STALE, HeavyOutcome.SIZE_UNKNOWN}
)
STAGED_KINDS = frozenset(
    {
        ReadKind.FULL_REFRESH,
        ReadKind.RELOAD_PII_TIGHTENING,
        ReadKind.RELOAD_REDACTION_CHANGE,
        ReadKind.RELOAD_PII_CLEANUP,
        ReadKind.RELOAD_WAREHOUSE_SWITCH,
        ReadKind.RELOAD_KEY_RETYPE,
    }
)


def needs_staging_load(verdict: HeavyVerdict) -> bool:
    """A heavy whole-table replace loads into a Staging Copy so yesterday's table survives a
    failed Check; Incremental reads have no table to keep or hold a cursor the copy would lose."""
    return verdict.outcome in STAGED_OUTCOMES and verdict.kind in STAGED_KINDS


LIGHT_STAGED_KINDS = frozenset({ReadKind.FULL_REFRESH, ReadKind.RELOAD_WAREHOUSE_SWITCH})


def needs_light_staging_load(verdict: HeavyVerdict) -> bool:
    """A light whole-table replace loads into a Staging Copy too, but gets no other heavy
    treatment. A pii, redaction or key reload drops its table first, so it has none to keep."""
    return verdict.outcome is HeavyOutcome.LIGHT and verdict.kind in LIGHT_STAGED_KINDS


def needs_batched_read(verdict: HeavyVerdict) -> bool:
    """A heavy read that replaces a whole table, or starts an Incremental one, is read in
    Batches rather than held in memory; cursor runs and backfills read only part of a table."""
    return verdict.outcome in STAGED_OUTCOMES and (
        verdict.kind in STAGED_KINDS or verdict.kind is ReadKind.INCREMENTAL_FIRST_RUN
    )


def _is_cursor_run(verdict: HeavyVerdict) -> bool:
    return verdict.kind is ReadKind.INCREMENTAL_CURSOR and verdict.facts.saved_cursor


def format_rows(rows: int | None) -> str:
    return "unknown" if rows is None else f"{rows:,} rows"


def format_bytes(size: int | None) -> str:
    if size is None:
        return "unknown"
    for unit, scale in (("TB", 10**12), ("GB", 10**9), ("MB", 10**6), ("KB", 10**3)):
        if size >= scale:
            return f"{size / scale:.1f} {unit}"
    return f"{size} bytes"


def format_size(size: HeavySize | None) -> str:
    if size is None:
        return "unknown"
    if size.unit is SizeUnit.ROWS:
        return format_rows(size.amount)
    return format_bytes(size.amount)


def _measured(facts: HeavyFacts) -> str:
    if facts.rows is None and facts.bytes is None:
        return "unknown"
    return f"{format_rows(facts.rows)}, {format_bytes(facts.bytes)}"


def _limit(limit: HeavyLimit) -> str:
    return f"{format_rows(limit.rows)} or {format_bytes(limit.bytes)}"


WHOLE_READ_CAUSES: Mapping[ReadKind, str] = MappingProxyType(
    {
        ReadKind.BACKFILL: "a backfill reads it again from the backfill start",
        ReadKind.RELOAD_PII_TIGHTENING: "reloaded whole because a pii setting got stricter",
        ReadKind.RELOAD_REDACTION_CHANGE: "reloaded whole because its redaction changed",
        ReadKind.RELOAD_PII_CLEANUP: "reloaded whole because a pii change was accepted",
        ReadKind.RELOAD_WAREHOUSE_SWITCH: "reloaded whole because the Warehouse changed",
        ReadKind.RELOAD_KEY_RETYPE: "reloaded whole because its primary key was retyped",
    }
)


def heavy_note(table: str, verdict: HeavyVerdict) -> str | None:
    note = _outcome_note(table, verdict)
    cause = WHOLE_READ_CAUSES.get(verdict.kind)
    if note is None or cause is None:
        return note
    return f"{note} ({cause})"


def _outcome_note(table: str, verdict: HeavyVerdict) -> str | None:
    outcome = verdict.outcome
    facts = verdict.facts
    limit = _limit(verdict.limit)
    if outcome is HeavyOutcome.UNAPPROVED:
        return (
            f"{table}: heavy read of {_measured(facts)} (limit {limit}) has no heavy: approval; "
            f"add heavy: {{reason: {SAMPLE_REASON_SHORT}, approved_at_size: ...}} to the table"
        )
    if outcome is HeavyOutcome.STALE:
        approved = format_size(verdict.approved_at_size)
        return (
            f"{table}: heavy: approval is stale: {_measured(facts)} is more than "
            f"{STALE_FACTOR}x approved_at_size {approved}; renew the approval"
        )
    if outcome is HeavyOutcome.UNPLANNED_BIG_INCREMENTAL:
        return (
            f"{table}: {format_rows(facts.cursor_match_rows)} changed this run "
            f"(limit {format_rows(verdict.limit.rows)}); read as an unplanned big Incremental"
        )
    if outcome is HeavyOutcome.SIZE_UNKNOWN:
        if _is_cursor_run(verdict):
            reason = (
                "they are not counted without a usable index on the cursor"
                if facts.cursor_indexed is False
                else "Source statistics could not be read"
            )
            return f"{table}: changed rows this run unknown; {reason}"
        return (
            f"{table}: size {_measured(facts)}; Source statistics could not be read, "
            f"so it is treated as a heavy read (limit {limit})"
        )
    return None


def cursor_index_note(table: str, cursor: str) -> str:
    return (
        f"{table}: cursor {cursor} has no usable index on the Source; every Incremental "
        "run scans the whole table to find changed rows"
    )
