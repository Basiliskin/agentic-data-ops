from datetime import UTC, datetime, timedelta, timezone

import pytest

from adops.domain.connector_bookmark import BookmarkRefusal, rewound_bookmark

START = datetime(2024, 5, 1, 10, 0, tzinfo=UTC)
PLUS_THREE = timezone(timedelta(hours=3))


@pytest.mark.parametrize(
    ("saved", "start", "rewound"),
    [
        ("2026-01-09", START, "2024-05-01"),
        ("2026-01-09", datetime(2024, 5, 1, 1, 0, tzinfo=PLUS_THREE), "2024-05-01"),
        ("2026-01-09T08:30:00Z", START, "2024-05-01T10:00:00Z"),
        ("2026-01-09t08:30:00z", START, "2024-05-01t10:00:00z"),
        ("2026-01-09 08:30:00Z", START, "2024-05-01 10:00:00Z"),
        ("2026-01-09T08:30:00+00:00", START, "2024-05-01T10:00:00+00:00"),
        ("2026-01-09T08:30:00+02:00", START, "2024-05-01T12:00:00+02:00"),
        ("2026-01-09T08:30:00+0200", START, "2024-05-01T12:00:00+0200"),
        ("2026-01-09T08:30:00-05:30", START, "2024-05-01T04:30:00-05:30"),
        ("2026-01-09T08:30:00", START, "2024-05-01T10:00:00"),
        ("2026-01-09T08:30", START, "2024-05-01T10:00"),
        ("2026-01-09T08:30:00.123Z", START.replace(microsecond=456789), "2024-05-01T10:00:00.456Z"),
        ("2026-01-09T08:30:00.000000Z", START, "2024-05-01T10:00:00.000000Z"),
        ("2026-01-09T08:30:00.1234567Z", START, "2024-05-01T10:00:00.0000000Z"),
        ("2026-01-09T08:30:00.5", START, "2024-05-01T10:00:00.0"),
        (
            "2026-01-09T08:30:00Z",
            datetime(2024, 5, 1, 13, 0, tzinfo=PLUS_THREE),
            "2024-05-01T10:00:00Z",
        ),
    ],
)
def test_a_single_date_or_datetime_is_rewound_in_its_own_text_form(saved, start, rewound):
    assert rewound_bookmark({"updated_at": saved}, start) == {"updated_at": rewound}


def test_a_value_without_milliseconds_gets_none():
    rewound = rewound_bookmark({"at": "2026-01-09T08:30:00Z"}, START.replace(microsecond=456789))

    assert rewound == {"at": "2024-05-01T10:00:00Z"}


def test_the_saved_state_is_not_changed():
    saved = {"updated_at": "2026-01-09T08:30:00Z"}

    rewound_bookmark(saved, START)

    assert saved == {"updated_at": "2026-01-09T08:30:00Z"}


HOLDS_NO_VALUE = "its Connector Bookmark holds no value"
MANY = "its Connector Bookmark holds more than one value"
NESTED = "its Connector Bookmark is nested"
NOT_A_DATE = "its Connector Bookmark is not a date or datetime"


@pytest.mark.parametrize(
    ("saved", "reason"),
    [
        (None, HOLDS_NO_VALUE),
        ({}, HOLDS_NO_VALUE),
        ([{"updated_at": "2026-01-09"}], HOLDS_NO_VALUE),
        ({"updated_at": "2026-01-09", "id": 7}, MANY),
        ({"cursor": {"updated_at": "2026-01-09"}}, NESTED),
        ({"cursors": ["2026-01-09"]}, NESTED),
        ({"id": 1700000000}, NOT_A_DATE),
        ({"id": 17.5}, NOT_A_DATE),
        ({"done": True}, NOT_A_DATE),
        ({"id": None}, NOT_A_DATE),
        ({"id": "1700000000"}, NOT_A_DATE),
        ({"at": "yesterday"}, NOT_A_DATE),
        ({"at": "2026-13-45"}, NOT_A_DATE),
        ({"at": "2026-02-30T08:30:00Z"}, NOT_A_DATE),
        ({"at": "2026-01-09T25:30:00Z"}, NOT_A_DATE),
        ({"at": "2026-01-09T08:61:00Z"}, NOT_A_DATE),
        ({"at": "2026-01-09T08:30:61Z"}, NOT_A_DATE),
        ({"at": "2026-01-09T08:30:00+24:00"}, NOT_A_DATE),
        ({"at": "2026-01-09T08:30:00+02:60"}, NOT_A_DATE),
        ({"at": "2026-01-09T08:30:00 UTC"}, NOT_A_DATE),
    ],
)
def test_every_other_shape_is_refused_with_a_reason_that_names_no_value(saved, reason):
    refused = rewound_bookmark(saved, START)

    assert refused == BookmarkRefusal(reason)
    assert "2026" not in refused.reason and "1700000000" not in refused.reason
