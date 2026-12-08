import hashlib
import hmac
from datetime import datetime

import pytest

from adops.domain.pii import PiiTreatment
from adops.infrastructure.pii_rows import (
    apply_row,
    dropped,
    hash_value,
    plan_marker,
    text_hints,
)

SALT = "pepper-for-tests"
DROP, HASH = PiiTreatment.DROP, PiiTreatment.HASH


def expected_hash(text: str) -> str:
    return hmac.new(SALT.encode(), text.encode(), hashlib.sha256).hexdigest()


def test_a_text_value_hashes_to_its_hmac_sha256_hex():
    assert hash_value(SALT, "a@x") == expected_hash("a@x")


def test_null_stays_null_even_without_a_salt():
    assert hash_value(SALT, None) is None
    assert hash_value(None, None) is None


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (42, "42"),
        (1.5, "1.5"),
        (datetime(2026, 1, 2, 3, 4), "2026-01-02 03:04:00"),
        ({"street": "Main", "city": "Haifa"}, '{"city":"Haifa","street":"Main"}'),
        (["b", 1], '["b",1]'),
    ],
)
def test_a_non_text_value_hashes_from_one_text_form(value, text):
    assert hash_value(SALT, value) == expected_hash(text)


def test_hashing_without_a_salt_is_refused():
    with pytest.raises(ValueError, match="no salt"):
        hash_value(None, "a@x")


def test_a_row_loses_its_dropped_columns_and_hashes_the_hashed_ones():
    row = {"id": 1, "email": "a@x", "phone": "555", "note": None}

    treated = apply_row(row, {"email": HASH, "phone": DROP, "note": HASH}, SALT)

    assert treated == {"id": 1, "email": expected_hash("a@x"), "note": None}
    assert row["email"] == "a@x"


def test_a_row_without_pii_columns_is_unchanged():
    assert apply_row({"id": 1}, {}, None) == {"id": 1}


def test_dropped_lists_drop_columns_only():
    assert dropped({"b": DROP, "a": DROP, "c": HASH}) == ["a", "b"]


def test_hashed_columns_are_hinted_as_text():
    assert text_hints({"email": HASH, "phone": DROP}) == {
        "email": {"name": "email", "data_type": "text", "nullable": True}
    }


def test_the_plan_marker_names_treatments_and_ignores_tables_without_any():
    marker = plan_marker({"customers": {"email": HASH}, "orders": {}})

    assert marker == plan_marker({"customers": {"email": HASH}})
    assert marker != plan_marker({"customers": {"email": DROP}})
    assert marker != plan_marker({})
    assert plan_marker({}) == plan_marker({"orders": {}})


def test_the_plan_marker_never_holds_the_salt():
    marker = plan_marker({"customers": {"email": HASH}})

    assert SALT not in marker
    assert len(marker) == 64
