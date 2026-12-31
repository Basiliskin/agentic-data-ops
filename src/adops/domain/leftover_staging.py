import re
from collections.abc import Collection
from enum import Enum

_STAGING_COPY_NAME = re.compile(r"(br_[a-z0-9]+(_[a-z0-9]+)*__)?heavy_.+", re.DOTALL)
_MARKER_START = "adops_"
_MARKER_END = "_heavy"


class StagingVerdict(Enum):
    """What a schema's name and Staging Marker say about who made it."""

    PROVEN = "proven"
    NOT_PROVEN = "not proven"
    IGNORED = "ignored"


def has_staging_copy_name(schema: str) -> bool:
    """A Source name may hold any character, so only the start of the name is checked. A raw
    schema never matches, with or without a Branch prefix."""
    return _STAGING_COPY_NAME.fullmatch(schema) is not None


def judge_schema(schema: str, markers: Collection[object]) -> StagingVerdict:
    """`markers` are the pipeline names dlt wrote inside the schema.

    Neither half is proof alone: a user can name a schema heavy_..., and a Step named x_heavy
    leaves a marker that ends the same way in its raw schema.
    """
    if not has_staging_copy_name(schema):
        return StagingVerdict.IGNORED
    if markers and all(_is_staging_marker(marker) for marker in markers):
        return StagingVerdict.PROVEN
    return StagingVerdict.NOT_PROVEN


def _is_staging_marker(marker: object) -> bool:
    """dlt can cut a long name in the middle, so only its start and end are certain."""
    return (
        isinstance(marker, str)
        and marker.startswith(_MARKER_START)
        and marker.endswith(_MARKER_END)
    )
