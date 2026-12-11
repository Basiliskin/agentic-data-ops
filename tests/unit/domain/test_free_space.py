import pytest

from adops.domain.free_space import (
    DUCKDB_PEAK_MULTIPLIER,
    SKIPPED_ON_POSTGRES_NOTE,
    FreeSpaceVerdict,
    judge_free_space,
    needed_bytes,
    short_message,
    total_bytes,
    unknown_note,
)

SOURCE = 128_000_000
NEEDED = 192_000_000


def test_the_multiplier_is_the_one_measured_in_adr_0018():
    assert DUCKDB_PEAK_MULTIPLIER == 1.5
    assert needed_bytes(SOURCE) == NEEDED


def test_a_fractional_need_rounds_up_so_the_disk_is_never_judged_too_kindly():
    assert needed_bytes(3) == 5


@pytest.mark.parametrize(
    ("free", "verdict"),
    [
        (NEEDED - 1, FreeSpaceVerdict.SHORT),
        (NEEDED, FreeSpaceVerdict.ENOUGH),
        (NEEDED + 1, FreeSpaceVerdict.ENOUGH),
    ],
    ids=["one-byte-short", "exactly-enough", "one-byte-spare"],
)
def test_free_disk_must_hold_the_whole_need(free, verdict):
    assert judge_free_space(SOURCE, free) is verdict


@pytest.mark.parametrize(
    ("source", "free"), [(None, NEEDED), (SOURCE, None), (None, None)], ids=str
)
def test_an_unmeasured_size_or_disk_is_unknown(source, free):
    assert judge_free_space(source, free) is FreeSpaceVerdict.UNKNOWN


def test_an_empty_table_fits_even_a_full_disk():
    assert judge_free_space(0, 0) is FreeSpaceVerdict.ENOUGH


def test_the_total_is_unknown_when_any_table_is_unmeasured():
    assert total_bytes([1, 2, 3]) == 6
    assert total_bytes([]) == 0
    assert total_bytes([1, None, 3]) is None


def test_a_short_message_names_the_tables_and_both_sizes():
    message = short_message("orders", ["orders", "order_items"], SOURCE, 100_000_000)

    assert message == (
        "Step orders: not enough free disk to read orders, order_items: needs 192.0 MB "
        "(1.5 x 128.0 MB Source size), 100.0 MB free; yesterday's table is kept"
    )


def test_the_notes_name_what_was_not_checked():
    assert SKIPPED_ON_POSTGRES_NOTE == "Free-Space Check skipped on Postgres"
    assert unknown_note(["orders"]) == (
        "Free-Space Check could not measure the Source size or the free disk for orders; "
        "the read went ahead"
    )
