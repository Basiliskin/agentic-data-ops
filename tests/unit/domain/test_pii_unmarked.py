import dataclasses

import pytest

from adops.domain.checks import SourceFacts
from adops.domain.pii import (
    PII_SAMPLE_ROWS,
    SampledPiiCount,
    covered_by_entry,
    is_unmarked_column,
    unmarked_source_pii,
)
from adops.domain.pipeline import SyncTable


def _table(**fields) -> SyncTable:
    return SyncTable(name="customers", mode="full_refresh", primary_key="id", **fields)


@pytest.mark.parametrize("setting", ["drop", "hash", "keep", {"redact": ["email"]}])
def test_a_column_with_any_pii_entry_is_not_unmarked(setting):
    assert not is_unmarked_column(_table(pii={"email": setting}), "email")


def test_a_column_with_no_pii_entry_is_unmarked():
    assert is_unmarked_column(_table(pii={"email": "hash"}), "note")


def test_a_table_without_pii_settings_leaves_every_ordinary_column_unmarked():
    assert is_unmarked_column(_table(), "note")


def test_an_entry_on_an_object_covers_its_nested_columns():
    assert not is_unmarked_column(_table(pii={"contact": "hash"}), "contact__email")


def test_an_entry_on_a_nested_column_does_not_cover_its_object_or_siblings():
    table = _table(pii={"contact__email": "drop"})
    assert is_unmarked_column(table, "contact")
    assert is_unmarked_column(table, "contact__phone")


def test_a_child_column_is_covered_by_its_own_child_entry():
    assert not is_unmarked_column(
        _table(pii={"customers__items.sku": "drop"}), "customers__items.sku"
    )


def test_a_child_column_is_not_covered_by_a_main_table_entry_of_the_same_name():
    assert is_unmarked_column(_table(pii={"sku": "drop"}), "customers__items.sku")


def test_the_primary_key_is_never_unmarked():
    assert not is_unmarked_column(_table(), "id")


def test_the_incremental_cursor_is_never_unmarked():
    table = SyncTable(name="customers", mode="incremental", primary_key="id", cursor="updated_at")
    assert not is_unmarked_column(table, "updated_at")
    assert is_unmarked_column(table, "note")


def test_the_mongodb_id_is_never_unmarked():
    assert not is_unmarked_column(_table(), "_id")


def test_a_child_column_named_like_the_main_primary_key_is_unmarked():
    assert is_unmarked_column(_table(), "customers__items.id")


def test_coverage_is_by_object_prefix_only():
    assert covered_by_entry("orders__items.contact__email", ["orders__items.contact"])
    assert not covered_by_entry("contact__email", ["contact__phone"])


def test_a_sampled_count_holds_names_and_counts_only():
    count = SampledPiiCount(
        table="customers", column="note", rule="email", hits=3, rows_sampled=10, timed_out=False
    )
    assert [field.name for field in dataclasses.fields(SampledPiiCount)] == [
        "table",
        "column",
        "rule",
        "hits",
        "rows_sampled",
        "timed_out",
    ]
    with pytest.raises(dataclasses.FrozenInstanceError):
        count.hits = 4  # type: ignore[misc]


def test_the_sample_is_the_first_thousand_rows():
    assert PII_SAMPLE_ROWS == 1000


@pytest.mark.parametrize(("supported", "expected"), [(True, ["customers.email"]), (False, [])])
def test_a_table_whose_source_refuses_pii_gets_no_likely_pii_note(supported, expected):
    facts = SourceFacts(True, frozenset({"id", "email"}), pii_supported=supported)

    assert unmarked_source_pii([_table()], {"customers": facts}) == expected


def test_source_facts_support_pii_unless_marked_otherwise():
    assert SourceFacts(True, frozenset()).pii_supported is True
