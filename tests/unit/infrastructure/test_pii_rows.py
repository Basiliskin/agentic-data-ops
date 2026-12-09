import hashlib
import hmac
from datetime import datetime

import pytest

from adops.domain.pii import PiiTreatment
from adops.domain.redaction import BUILTIN_RULES, Redaction, RedactionRule, resolve
from adops.infrastructure.pii_rows import (
    apply_row,
    dropped,
    hash_value,
    plan_marker,
    text_hints,
    treat_value,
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


EMAIL = resolve(["email"], BUILTIN_RULES)


def ticket(pattern: str) -> Redaction:
    return Redaction((("ticket", RedactionRule(pattern=pattern)),))


def test_a_redact_column_has_its_matches_replaced_in_the_row():
    assert apply_row({"notes": "call a@b.io"}, {"notes": EMAIL}, None) == {
        "notes": "call <email>"
    }


def test_drop_hash_and_redact_columns_of_one_row_each_get_their_own_treatment():
    row = {"id": 7, "ssn": "123", "email": "a@x", "notes": "mail a@b.io", "age": 40}
    columns = {"ssn": DROP, "email": HASH, "notes": EMAIL, "age": EMAIL}

    assert apply_row(row, columns, SALT) == {
        "id": 7,
        "email": expected_hash("a@x"),
        "notes": "mail <email>",
        "age": 40,
    }


def test_a_treatment_with_no_row_rule_is_refused_rather_than_loaded_raw():
    with pytest.raises(ValueError, match="no row treatment"):
        apply_row({"email": "a@x"}, {"email": PiiTreatment.RAW}, SALT)
    with pytest.raises(ValueError, match="no row treatment"):
        treat_value(DROP, "a@x", SALT)


def test_the_drop_and_hash_plan_marker_is_unchanged_by_redaction_support():
    assert plan_marker({"people": {"email": HASH}}) == (
        "56d16663445b318800b35e5d2cd0e49cbe5e27794d8a77614e467b84a48ac7c4"
    )
    assert plan_marker({"people": {"email": DROP, "n": HASH}}) == (
        "fc64b6ad1f31ec8140824f1a2662ef46e6895852d24794e952b223c997f05047"
    )
    assert plan_marker({}) == "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"


def test_the_plan_marker_changes_when_a_redact_rules_definition_changes():
    first = plan_marker({"tickets": {"notes": ticket(r"TCK-\d+")}})

    assert first == plan_marker({"tickets": {"notes": ticket(r"TCK-\d+")}})
    assert first != plan_marker({"tickets": {"notes": ticket(r"TCK-\d{4}")}})
    assert first != plan_marker({"tickets": {"notes": HASH}})
    assert first != plan_marker({})
