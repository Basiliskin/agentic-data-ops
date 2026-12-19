from adops.application.key_retype import (
    KEY_RETYPE_RELOADED_NOTE,
    reload_notes,
    tables_to_reload_for_key_retype,
)
from adops.domain.accepted_change_record import parse_change
from adops.domain.heavy_read import ReadKind
from adops.domain.loader import load_pipeline

PIPELINE = """
name: shop
steps:
  - name: people
    source: faker
    tables:
      - name: customers
        mode: full_refresh
        primary_key: customerId
      - name: orders
        mode: full_refresh
        primary_key: id
"""
STEP = load_pipeline(PIPELINE).steps[0]
KEY_RETYPED = parse_change("id retyped (bigint -> text)")
PII_NOTE = "orders: reloaded from the Source because a pii change was accepted"
KEY_NOTE = "orders: reloaded from the Source because its primary key was retyped (bigint -> text)"


def changes(*texts: str):
    return tuple(parse_change(text) for text in texts)


def test_an_accepted_primary_key_retype_reloads_its_table_with_the_change():
    found = tables_to_reload_for_key_retype(STEP, {"orders": (KEY_RETYPED,)})

    assert found == {"orders": KEY_RETYPED}


def test_a_retype_of_another_column_does_not_reload():
    accepted = {"orders": changes("amount retyped (bigint -> text)")}

    assert tables_to_reload_for_key_retype(STEP, accepted) == {}


def test_a_dropped_primary_key_does_not_reload():
    assert tables_to_reload_for_key_retype(STEP, {"orders": changes("id dropped")}) == {}


def test_a_camel_case_key_matches_its_loaded_snake_case_column():
    accepted = {"customers": changes("customer_id retyped (bigint -> text)")}

    assert tables_to_reload_for_key_retype(STEP, accepted) == {
        "customers": parse_change("customer_id retyped (bigint -> text)")
    }


def test_the_key_retype_is_found_among_other_accepted_changes_in_step_order():
    accepted = {
        "orders": changes("note dropped", "id retyped (bigint -> text)"),
        "customers": changes("customer_id retyped (integer -> text)"),
        "products": changes("sku retyped (bigint -> text)"),
    }

    assert list(tables_to_reload_for_key_retype(STEP, accepted)) == ["customers", "orders"]


def test_a_key_retype_reload_names_its_types():
    notes = reload_notes({"orders": ReadKind.RELOAD_KEY_RETYPE}, {"orders": KEY_RETYPED})

    assert notes == (KEY_NOTE,)
    assert KEY_NOTE == KEY_RETYPE_RELOADED_NOTE.format(
        table="orders", previous="bigint", current="text"
    )


def test_a_pii_reload_keeps_its_note():
    assert reload_notes({"orders": ReadKind.RELOAD_PII_CLEANUP}, {}) == (PII_NOTE,)


def test_a_table_reloaded_for_pii_and_a_key_retype_gets_both_notes():
    notes = reload_notes({"orders": ReadKind.RELOAD_PII_TIGHTENING}, {"orders": KEY_RETYPED})

    assert notes == (PII_NOTE, KEY_NOTE)

