"""The Free-Space Check: can the Server's disk hold a heavy replace read into DuckDB?"""

from collections.abc import Iterable, Sequence
from enum import StrEnum
from math import ceil

from adops.domain.heavy_read import format_bytes

# Measured in ADR-0018's Staging design: the peak was 0.71x the Source-statistics size.
DUCKDB_PEAK_MULTIPLIER = 1.5


class FreeSpaceVerdict(StrEnum):
    ENOUGH = "enough"
    SHORT = "short"
    UNKNOWN = "unknown"


def needed_bytes(source_bytes: int) -> int:
    return ceil(source_bytes * DUCKDB_PEAK_MULTIPLIER)


def total_bytes(sizes: Iterable[int | None]) -> int | None:
    """The tables' summed size, or None when any of them could not be measured."""
    total = 0
    for size in sizes:
        if size is None:
            return None
        total += size
    return total


def judge_free_space(source_bytes: int | None, free_bytes: int | None) -> FreeSpaceVerdict:
    if source_bytes is None or free_bytes is None:
        return FreeSpaceVerdict.UNKNOWN
    if free_bytes >= needed_bytes(source_bytes):
        return FreeSpaceVerdict.ENOUGH
    return FreeSpaceVerdict.SHORT


def short_message(step: str, tables: Sequence[str], source_bytes: int, free_bytes: int) -> str:
    return (
        f"Step {step}: not enough free disk to read {', '.join(tables)}: needs "
        f"{format_bytes(needed_bytes(source_bytes))} "
        f"({DUCKDB_PEAK_MULTIPLIER:g} x {format_bytes(source_bytes)} Source size), "
        f"{format_bytes(free_bytes)} free; yesterday's table is kept"
    )


def unknown_note(tables: Sequence[str]) -> str:
    return (
        f"Free-Space Check could not measure the Source size or the free disk for "
        f"{', '.join(tables)}; the read went ahead"
    )


SKIPPED_ON_POSTGRES_NOTE = "Free-Space Check skipped on Postgres"
