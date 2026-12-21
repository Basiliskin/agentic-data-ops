"""Rewinding a Community connector's own bookmark for a backfill.

Each connector shapes its bookmark its own way, so only the one shape whose meaning is plain is
rewound: a single key holding an ISO date or datetime. The rewound value keeps the original's
exact text form, since the connector parses it back with its own format.
"""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
DATETIME = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})([Tt ])(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?"
    r"(Z|z|[+-]\d{2}:?\d{2})?$"
)


@dataclass(frozen=True)
class BookmarkRefusal:
    reason: str


def rewound_bookmark(state: Any, start: datetime) -> dict[str, Any] | BookmarkRefusal:
    """A copy of `state` whose one date or datetime value is `start`, an aware datetime.

    `start` is written in the value's own offset; a value with none is read as UTC.
    """
    if not isinstance(state, dict) or not state:
        return BookmarkRefusal("its Connector Bookmark holds no value")
    if len(state) > 1:
        return BookmarkRefusal("its Connector Bookmark holds more than one value")
    ((key, value),) = state.items()
    if isinstance(value, dict | list):
        return BookmarkRefusal("its Connector Bookmark is nested")
    rewound = _rewound_text(value, start) if isinstance(value, str) else None
    if rewound is None:
        return BookmarkRefusal("its Connector Bookmark is not a date or datetime")
    return {key: rewound}


def _rewound_text(value: str, start: datetime) -> str | None:
    if (day := DATE.match(value)) is not None:
        return start.date().isoformat() if _valid_date(day.groups()) else None
    moment = DATETIME.match(value)
    if moment is None:
        return None
    year, month, day_of_month, separator, hour, minute, second, fraction, offset = moment.groups()
    if not _valid_date((year, month, day_of_month)) or not _valid_time(hour, minute, second):
        return None
    zone = UTC if offset is None else _zone(offset)
    if zone is None:
        return None
    local = start.astimezone(zone)
    text = f"{local.date().isoformat()}{separator}{local:%H:%M}"
    if second is not None:
        text += f":{local:%S}"
    if fraction is not None:
        text += "." + f"{local.microsecond:06d}"[: len(fraction)].ljust(len(fraction), "0")
    return text + (offset or "")


def _valid_date(parts: tuple[str, ...]) -> bool:
    try:
        date(*(int(part) for part in parts))
    except ValueError:
        return False
    return True


def _valid_time(hour: str, minute: str, second: str | None) -> bool:
    return int(hour) < 24 and int(minute) < 60 and int(second or 0) < 60


def _zone(offset: str) -> timezone | None:
    """An offset out of range is no zone at all."""
    if offset in ("Z", "z"):
        return UTC
    hours, minutes = int(offset[1:3]), int(offset[-2:])
    if hours > 23 or minutes > 59:
        return None
    delta = timedelta(hours=hours, minutes=minutes)
    return timezone(-delta if offset[0] == "-" else delta)
