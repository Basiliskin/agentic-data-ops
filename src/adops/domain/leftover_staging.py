import re
from collections.abc import Collection
from enum import Enum

# As long as the "_staging" name the Branch name budget reserves: heavy_ + _ + 5 = raw_ + _staging.
STAGING_TOKEN_LENGTH = 5

_NAME_START = r"(br_[a-z0-9]+(_[a-z0-9]+)*__)?heavy_.+"
_STAGING_COPY_NAME = re.compile(_NAME_START, re.DOTALL)
_NAME_WITH_TOKEN = re.compile(rf"{_NAME_START}_[a-z2-7]{{{STAGING_TOKEN_LENGTH}}}", re.DOTALL)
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


def may_be_old_shared_schema(schema: str) -> bool:
    """True for a Staging Copy name without a Step's token, as adops before 0.16.0 made them.

    False proves nothing: in `heavy_shop_users` the end of a Source name looks like a token.
    """
    return _NAME_WITH_TOKEN.fullmatch(schema) is None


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
