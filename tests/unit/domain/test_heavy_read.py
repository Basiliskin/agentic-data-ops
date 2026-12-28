import dataclasses

import pytest
import yaml
from pydantic import ValidationError

from adops.domain import heavy_read
from adops.domain.errors import RuleViolation
from adops.domain.heavy_policy import heavy_action, unapproved_reads
from adops.domain.heavy_read import (
    APPROVED_AT_SIZE_REQUIRED,
    APPROVED_AT_SIZE_SHAPE,
    HEAVY_SHAPE,
    HEAVY_UNKNOWN_KEY,
    LIMIT_ROWS_SHAPE,
    LIMIT_SHAPE,
    LIMIT_SIZE_SHAPE,
    LIMIT_UNKNOWN_KEY,
    NOT_POSITIVE,
    REASON_REQUIRED,
    REASON_SAMPLE,
    HeavyApproval,
    HeavyFacts,
    HeavyLimit,
    HeavyOutcome,
    HeavySize,
    ReadKind,
    SizeUnit,
    cursor_index_note,
    cursor_index_warning,
    format_bytes,
    format_size,
    heavy_note,
    judge_heavy_read,
    needs_batched_read,
    needs_heavy_slot,
    needs_light_staging_load,
    needs_staging_load,
)
from adops.domain.pii import EnvironmentKind
from adops.domain.pipeline import SyncTable

GB = 10**9
LIMIT = HeavyLimit()
ROWS = SizeUnit.ROWS
BYTES = SizeUnit.BYTES


def approval(size="2M rows", reason="nightly full copy for finance") -> HeavyApproval:
    return HeavyApproval.model_validate({"reason": reason, "approved_at_size": size})


def problems(model, data) -> list:
    with pytest.raises(ValidationError) as caught:
        model.model_validate(data)
    (detail,) = caught.value.errors()
    cause = detail["ctx"]["error"]
    assert isinstance(cause, RuleViolation)
    return list(cause.problems)


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (2000000, HeavySize(2_000_000, ROWS)),
        ("2000000", HeavySize(2_000_000, ROWS)),
        ("2,000,000", HeavySize(2_000_000, ROWS)),
        ("2M rows", HeavySize(2_000_000, ROWS)),
        ("2m", HeavySize(2_000_000, ROWS)),
        ("1.5M rows", HeavySize(1_500_000, ROWS)),
        ("500k documents", HeavySize(500_000, ROWS)),
        ("1 row", HeavySize(1, ROWS)),
        (" 3M ROWS ", HeavySize(3_000_000, ROWS)),
        ("40 GB", HeavySize(40 * GB, BYTES)),
        ("40GB", HeavySize(40 * GB, BYTES)),
        ("2.5 gb", HeavySize(2_500_000_000, BYTES)),
        ("1 TB", HeavySize(10**12, BYTES)),
        ("300 MB", HeavySize(300_000_000, BYTES)),
        ("64 KB", HeavySize(64_000, BYTES)),
        ("1 byte", HeavySize(1, BYTES)),
        ("4096 bytes", HeavySize(4096, BYTES)),
    ],
)
def test_approved_at_size_keeps_whether_it_is_rows_or_bytes(size, expected):
    assert approval(size).approved_at_size == expected


def test_an_already_parsed_size_is_kept():
    size = HeavySize(7, BYTES)

    assert approval(size).approved_at_size is size


@pytest.mark.parametrize(
    ("size", "problem"),
    [
        ("lots", APPROVED_AT_SIZE_SHAPE),
        ("2B", APPROVED_AT_SIZE_SHAPE),
        ("1.5 rows", APPROVED_AT_SIZE_SHAPE),
        ("-5", APPROVED_AT_SIZE_SHAPE),
        ("2,00,000", APPROVED_AT_SIZE_SHAPE),
        (2.5, APPROVED_AT_SIZE_SHAPE),
        (True, APPROVED_AT_SIZE_SHAPE),
        (None, APPROVED_AT_SIZE_SHAPE),
        (0, NOT_POSITIVE),
        (-3, NOT_POSITIVE),
        ("0 rows", NOT_POSITIVE),
        ("0 GB", NOT_POSITIVE),
        ("0.0001 KB", NOT_POSITIVE),
    ],
)
def test_a_bad_approved_at_size_is_one_rule_violation(size, problem):
    assert problems(HeavyApproval, {"reason": "r", "approved_at_size": size}) == [
        (("approved_at_size",), problem)
    ]


@pytest.mark.parametrize("reason", ["", "   ", None, 5])
def test_a_blank_or_non_text_reason_is_refused(reason):
    assert problems(HeavyApproval, {"reason": reason, "approved_at_size": "2M"}) == [
        (("reason",), REASON_REQUIRED)
    ]


@pytest.mark.parametrize("sample", ["<why it may be read whole>", "..."])
@pytest.mark.parametrize("padding", [("", ""), ("  ", " "), ("\n", "\n  ")])
def test_the_sample_reason_adops_shows_is_refused(sample, padding):
    reason = f"{padding[0]}{sample}{padding[1]}"

    assert problems(HeavyApproval, {"reason": reason, "approved_at_size": "2M"}) == [
        (("reason",), REASON_SAMPLE)
    ]


@pytest.mark.parametrize(
    "reason",
    ["finance copy ... see ticket 12", "<why it may be read whole> because finance needs it", "…"],
)
def test_a_real_reason_that_only_contains_sample_text_is_accepted(reason):
    assert HeavyApproval.model_validate({"reason": reason, "approved_at_size": "2M"}).reason == (
        reason
    )


def test_the_fully_unedited_note_reports_the_reason_and_the_size_at_once():
    line = yaml.safe_load("{reason: ..., approved_at_size: ...}")

    assert problems(HeavyApproval, line) == [
        (("reason",), REASON_SAMPLE),
        (("approved_at_size",), APPROVED_AT_SIZE_SHAPE),
    ]


def test_the_sample_reason_problem_is_not_the_blank_reason_problem():
    assert REASON_SAMPLE != REASON_REQUIRED
    assert "sample text" in REASON_SAMPLE and "real reason" in REASON_SAMPLE


def test_missing_keys_and_unknown_keys_are_all_reported_at_once():
    assert problems(HeavyApproval, {"approver": "dana"}) == [
        (("approver",), HEAVY_UNKNOWN_KEY),
        (("reason",), REASON_REQUIRED),
        (("approved_at_size",), APPROVED_AT_SIZE_REQUIRED),
    ]


@pytest.mark.parametrize("value", ["yes", ["2M"], 5])
def test_a_heavy_line_that_is_not_a_mapping_is_refused(value):
    assert problems(HeavyApproval, value) == [((), HEAVY_SHAPE)]


def test_a_sync_table_takes_an_approval_object():
    table = SyncTable(name="t", mode="full_refresh", primary_key="id", heavy=approval())

    assert table.heavy == approval()
    with pytest.raises(ValidationError):
        table.heavy.reason = "changed"  # type: ignore[misc]


def test_the_default_limit_is_one_million_rows_and_one_gb():
    assert (LIMIT.rows, LIMIT.bytes) == (1_000_000, GB)
    assert HeavyLimit.model_validate({}) == LIMIT


@pytest.mark.parametrize(
    ("data", "rows", "size"),
    [
        ({"rows": "2M"}, 2_000_000, GB),
        ({"size": "5 GB"}, 1_000_000, 5 * GB),
        ({"rows": 10, "size": 20}, 10, 20),
        ({"rows": "250k rows", "size": "500 MB"}, 250_000, 500_000_000),
    ],
)
def test_a_project_heavy_limit_overrides_either_threshold(data, rows, size):
    limit = HeavyLimit.model_validate(data)

    assert (limit.rows, limit.bytes) == (rows, size)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ([], [((), LIMIT_SHAPE)]),
        ({"bytes": 5}, [(("bytes",), LIMIT_UNKNOWN_KEY)]),
        ({"rows": "40 GB"}, [(("rows",), LIMIT_ROWS_SHAPE)]),
        ({"size": "2M rows"}, [(("size",), LIMIT_SIZE_SHAPE)]),
        ({"size": True}, [(("size",), LIMIT_SIZE_SHAPE)]),
        ({"rows": 0, "size": "0 GB"}, [(("rows",), NOT_POSITIVE), (("size",), NOT_POSITIVE)]),
    ],
)
def test_a_bad_heavy_limit_is_a_rule_violation(data, expected):
    assert problems(HeavyLimit, data) == expected


def facts(**overrides) -> HeavyFacts:
    return dataclasses.replace(HeavyFacts(rows=10, bytes=1_000), **overrides)


def outcome(facts_, kind=ReadKind.FULL_REFRESH, approval_=None, limit=LIMIT) -> HeavyOutcome:
    return judge_heavy_read(facts_, kind, approval_, limit).outcome


TABLE_SIZE_KINDS = [
    ReadKind.FULL_REFRESH,
    ReadKind.INCREMENTAL_FIRST_RUN,
    ReadKind.RELOAD_PII_TIGHTENING,
    ReadKind.RELOAD_REDACTION_CHANGE,
    ReadKind.RELOAD_PII_CLEANUP,
    ReadKind.RELOAD_WAREHOUSE_SWITCH,
    ReadKind.RELOAD_KEY_RETYPE,
]


@pytest.mark.parametrize("kind", TABLE_SIZE_KINDS)
@pytest.mark.parametrize(
    ("measured", "expected"),
    [
        ({"rows": 1_000_000, "bytes": GB}, HeavyOutcome.LIGHT),
        ({"rows": 1_000_001, "bytes": 10}, HeavyOutcome.UNAPPROVED),
        ({"rows": 10, "bytes": GB + 1}, HeavyOutcome.UNAPPROVED),
        ({"rows": 1_000_001, "bytes": None}, HeavyOutcome.UNAPPROVED),
        ({"rows": None, "bytes": GB + 1}, HeavyOutcome.UNAPPROVED),
        ({"rows": 10, "bytes": None}, HeavyOutcome.SIZE_UNKNOWN),
        ({"rows": None, "bytes": 200_000_000}, HeavyOutcome.SIZE_UNKNOWN),
        ({"rows": None, "bytes": None}, HeavyOutcome.SIZE_UNKNOWN),
    ],
)
def test_table_size_reads_are_heavy_only_above_the_limit_and_never_light_unmeasured(
    kind, measured, expected
):
    assert outcome(facts(**measured), kind) is expected


@pytest.mark.parametrize("kind", TABLE_SIZE_KINDS)
def test_every_reload_and_first_read_needs_the_same_approval(kind):
    big = facts(rows=2_000_000)

    assert outcome(big, kind) is HeavyOutcome.UNAPPROVED
    assert outcome(big, kind, approval("2M rows")) is HeavyOutcome.APPROVED


def test_an_approval_does_not_make_an_unmeasured_table_approved():
    unmeasured = facts(rows=None, bytes=None)

    assert outcome(unmeasured, approval_=approval()) is HeavyOutcome.SIZE_UNKNOWN


def test_an_approval_on_a_light_table_leaves_it_light():
    assert outcome(facts(), approval_=approval()) is HeavyOutcome.LIGHT


@pytest.mark.parametrize(
    ("approved", "measured", "expected"),
    [
        ("2M rows", {"rows": 6_000_000}, HeavyOutcome.APPROVED),
        ("2M rows", {"rows": 6_000_001}, HeavyOutcome.STALE),
        ("2 GB", {"bytes": 6 * GB}, HeavyOutcome.APPROVED),
        ("2 GB", {"bytes": 6 * GB + 1}, HeavyOutcome.STALE),
        ("2M rows", {"rows": 3_000_000, "bytes": 7 * GB}, HeavyOutcome.APPROVED),
        ("2 GB", {"rows": 50_000_000, "bytes": 3 * GB}, HeavyOutcome.APPROVED),
        ("2M rows", {"rows": None, "bytes": 900 * GB}, HeavyOutcome.APPROVED),
        ("2 GB", {"rows": 90_000_000, "bytes": None}, HeavyOutcome.APPROVED),
    ],
)
def test_staleness_is_more_than_three_times_the_approved_size_in_its_own_unit(
    approved, measured, expected
):
    assert outcome(facts(**measured), approval_=approval(approved)) is expected


def test_a_project_limit_moves_the_heavy_boundary():
    small = HeavyLimit(rows=100, size=10_000)

    assert outcome(facts(rows=100, bytes=10_000), limit=small) is HeavyOutcome.LIGHT
    assert outcome(facts(rows=101, bytes=10_000), limit=small) is HeavyOutcome.UNAPPROVED


def test_the_default_limit_applies_when_none_is_given():
    verdict = judge_heavy_read(facts(rows=1_000_001), ReadKind.FULL_REFRESH, None)

    assert verdict.outcome is HeavyOutcome.UNAPPROVED
    assert verdict.limit == LIMIT


def cursor_run(changed_rows, **overrides) -> HeavyFacts:
    return facts(saved_cursor=True, cursor_match_rows=changed_rows, **overrides)


@pytest.mark.parametrize(
    ("changed_rows", "expected"),
    [
        (0, HeavyOutcome.LIGHT),
        (1_000_000, HeavyOutcome.LIGHT),
        (1_000_001, HeavyOutcome.UNPLANNED_BIG_INCREMENTAL),
        (None, HeavyOutcome.SIZE_UNKNOWN),
    ],
)
def test_a_cursor_run_is_judged_on_its_changed_rows_not_the_table(changed_rows, expected):
    huge_table = {"rows": 90_000_000, "bytes": 500 * GB}

    assert outcome(cursor_run(changed_rows, **huge_table), ReadKind.INCREMENTAL_CURSOR) is expected


def test_an_unplanned_big_incremental_needs_no_approval_and_ignores_one():
    big = cursor_run(5_000_000)

    assert outcome(big, ReadKind.INCREMENTAL_CURSOR) is HeavyOutcome.UNPLANNED_BIG_INCREMENTAL
    assert (
        outcome(big, ReadKind.INCREMENTAL_CURSOR, approval("1M rows"))
        is HeavyOutcome.UNPLANNED_BIG_INCREMENTAL
    )


def test_a_cursor_kind_with_no_saved_cursor_is_judged_as_a_first_run():
    first = facts(rows=2_000_000, saved_cursor=False, cursor_match_rows=2_000_000)

    assert outcome(first, ReadKind.INCREMENTAL_CURSOR) is HeavyOutcome.UNAPPROVED
    assert outcome(first, ReadKind.INCREMENTAL_CURSOR, approval()) is HeavyOutcome.APPROVED


@pytest.mark.parametrize(
    ("window", "approval_", "expected"),
    [
        (1_000_000, None, HeavyOutcome.LIGHT),
        (1_000_001, None, HeavyOutcome.UNAPPROVED),
        (None, None, HeavyOutcome.UNAPPROVED),
        (1_000_001, "2M rows", HeavyOutcome.APPROVED),
        (None, "2M rows", HeavyOutcome.APPROVED),
    ],
)
def test_a_backfill_over_the_limit_or_unmeasured_is_judged_as_a_first_run(
    window, approval_, expected
):
    backfill = facts(rows=2_000_000, saved_cursor=True, cursor_match_rows=window)
    approved = None if approval_ is None else approval(approval_)

    assert outcome(backfill, ReadKind.BACKFILL, approved) is expected


def test_an_unmeasured_backfill_of_an_unmeasured_table_is_size_unknown():
    unknown = facts(rows=None, bytes=None, cursor_match_rows=None)

    assert outcome(unknown, ReadKind.BACKFILL) is HeavyOutcome.SIZE_UNKNOWN


def test_judging_is_deterministic():
    args = (cursor_run(5_000_000), ReadKind.INCREMENTAL_CURSOR, approval(), HeavyLimit())

    assert judge_heavy_read(*args) == judge_heavy_read(*args)


def test_the_verdict_carries_the_approved_size():
    verdict = judge_heavy_read(facts(rows=9_000_000), ReadKind.FULL_REFRESH, approval("2M rows"))

    assert verdict.approved_at_size == HeavySize(2_000_000, ROWS)
    assert judge_heavy_read(facts(), ReadKind.FULL_REFRESH, None).approved_at_size is None


@pytest.mark.parametrize(
    ("kind", "indexed", "expected"),
    [
        (ReadKind.INCREMENTAL_FIRST_RUN, False, True),
        (ReadKind.INCREMENTAL_CURSOR, False, True),
        (ReadKind.BACKFILL, False, True),
        (ReadKind.INCREMENTAL_CURSOR, True, False),
        (ReadKind.INCREMENTAL_CURSOR, None, False),
        (ReadKind.FULL_REFRESH, False, False),
        (ReadKind.RELOAD_PII_CLEANUP, False, False),
    ],
)
def test_the_cursor_index_warning_is_only_for_incremental_reads_with_no_index(
    kind, indexed, expected
):
    assert cursor_index_warning(facts(cursor_indexed=indexed), kind) is expected


def verdict_of(facts_, kind=ReadKind.FULL_REFRESH, approval_=None):
    return judge_heavy_read(facts_, kind, approval_, LIMIT)


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [
        (verdict_of(facts()), False),
        (verdict_of(facts(rows=2_000_000), approval_=approval()), True),
        (verdict_of(facts(rows=2_000_000)), True),
        (verdict_of(facts(rows=9_000_000), approval_=approval()), True),
        (verdict_of(facts(rows=None, bytes=None)), True),
        (verdict_of(facts(rows=None, bytes=None), ReadKind.INCREMENTAL_FIRST_RUN), True),
        (verdict_of(facts(rows=None, bytes=None), ReadKind.RELOAD_PII_TIGHTENING), True),
        (verdict_of(facts(rows=None, bytes=None), ReadKind.BACKFILL), True),
        (verdict_of(cursor_run(None), ReadKind.INCREMENTAL_CURSOR), False),
        (verdict_of(cursor_run(5_000_000), ReadKind.INCREMENTAL_CURSOR), True),
        (verdict_of(cursor_run(10), ReadKind.INCREMENTAL_CURSOR), False),
    ],
)
def test_every_heavy_read_takes_the_slot_but_an_unmeasured_cursor_run_does_not(verdict, expected):
    assert needs_heavy_slot(verdict) is expected


STAGED_OUTCOMES = {
    HeavyOutcome.APPROVED,
    HeavyOutcome.UNAPPROVED,
    HeavyOutcome.STALE,
    HeavyOutcome.SIZE_UNKNOWN,
}
WHOLE_TABLE_REPLACES = {
    ReadKind.FULL_REFRESH,
    ReadKind.RELOAD_PII_TIGHTENING,
    ReadKind.RELOAD_REDACTION_CHANGE,
    ReadKind.RELOAD_PII_CLEANUP,
    ReadKind.RELOAD_WAREHOUSE_SWITCH,
    ReadKind.RELOAD_KEY_RETYPE,
}


@pytest.mark.parametrize("kind", list(ReadKind))
@pytest.mark.parametrize("outcome", list(HeavyOutcome))
def test_only_a_heavy_whole_table_replace_loads_through_a_staging_copy(outcome, kind):
    verdict = heavy_read.HeavyVerdict(outcome, kind, facts(), LIMIT)

    expected = outcome in STAGED_OUTCOMES and kind in WHOLE_TABLE_REPLACES
    assert needs_staging_load(verdict) is expected


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [
        (verdict_of(facts(rows=2_000_000), approval_=approval()), True),
        (verdict_of(facts(rows=2_000_000)), True),
        (verdict_of(facts(rows=9_000_000), approval_=approval()), True),
        (verdict_of(facts(rows=None, bytes=None)), True),
        (verdict_of(facts(rows=2_000_000), ReadKind.RELOAD_PII_CLEANUP), True),
        (verdict_of(facts()), False),
        (verdict_of(facts(rows=None, bytes=None), ReadKind.INCREMENTAL_FIRST_RUN), False),
        (verdict_of(cursor_run(5_000_000), ReadKind.INCREMENTAL_CURSOR), False),
        (verdict_of(facts(rows=2_000_000), ReadKind.BACKFILL), False),
    ],
    ids=[
        "approved",
        "unapproved",
        "stale",
        "size-unknown",
        "pii-reload",
        "light",
        "size-unknown-incremental-first-run",
        "big-incremental-cursor-run",
        "backfill",
    ],
)
def test_judged_reads_that_load_through_a_staging_copy(verdict, expected):
    assert needs_staging_load(verdict) is expected


@pytest.mark.parametrize("kind", list(ReadKind))
@pytest.mark.parametrize("outcome", list(HeavyOutcome))
def test_a_heavy_whole_table_replace_or_incremental_first_run_is_read_in_batches(outcome, kind):
    verdict = heavy_read.HeavyVerdict(outcome, kind, facts(), LIMIT)

    batched_kinds = WHOLE_TABLE_REPLACES | {ReadKind.INCREMENTAL_FIRST_RUN}
    assert needs_batched_read(verdict) is (outcome in STAGED_OUTCOMES and kind in batched_kinds)


def test_every_staged_read_is_also_read_in_batches():
    for outcome in HeavyOutcome:
        for kind in ReadKind:
            verdict = heavy_read.HeavyVerdict(outcome, kind, facts(), LIMIT)
            assert not needs_staging_load(verdict) or needs_batched_read(verdict)


@pytest.mark.parametrize("kind", list(ReadKind))
@pytest.mark.parametrize("outcome", list(HeavyOutcome))
def test_a_light_table_is_staged_only_as_a_full_refresh_or_after_a_warehouse_switch(outcome, kind):
    verdict = heavy_read.HeavyVerdict(outcome, kind, facts(), LIMIT)

    expected = outcome is HeavyOutcome.LIGHT and kind in {
        ReadKind.FULL_REFRESH,
        ReadKind.RELOAD_WAREHOUSE_SWITCH,
    }
    assert needs_light_staging_load(verdict) is expected


@pytest.mark.parametrize("kind", list(ReadKind))
def test_a_light_read_of_any_kind_takes_no_slot_batches_or_note(kind):
    light = heavy_read.HeavyVerdict(HeavyOutcome.LIGHT, kind, facts(), LIMIT)

    assert not needs_heavy_slot(light)
    assert not needs_batched_read(light)
    assert heavy_note("orders", light) is None


def test_needs_staging_load_sits_in_the_domain_next_to_needs_heavy_slot():
    assert needs_staging_load.__module__ == needs_heavy_slot.__module__ == heavy_read.__name__


VERDICTS = {
    HeavyOutcome.LIGHT: verdict_of(facts()),
    HeavyOutcome.APPROVED: verdict_of(facts(rows=2_000_000), approval_=approval()),
    HeavyOutcome.UNAPPROVED: verdict_of(facts(rows=2_000_000)),
    HeavyOutcome.STALE: verdict_of(facts(rows=9_000_000), approval_=approval()),
    HeavyOutcome.SIZE_UNKNOWN: verdict_of(facts(rows=None, bytes=None)),
    HeavyOutcome.UNPLANNED_BIG_INCREMENTAL: verdict_of(
        cursor_run(5_000_000), ReadKind.INCREMENTAL_CURSOR
    ),
    HeavyOutcome.NOT_JUDGED: verdict_of(facts(not_judged=True)),
}


def test_the_verdict_table_covers_every_outcome():
    assert {verdict.outcome for verdict in VERDICTS.values()} == set(HeavyOutcome)
    assert all(verdict.outcome is key for key, verdict in VERDICTS.items())


@pytest.mark.parametrize(
    "outcome_", [HeavyOutcome.LIGHT, HeavyOutcome.APPROVED, HeavyOutcome.NOT_JUDGED]
)
def test_light_approved_and_not_judged_reads_need_no_note(outcome_):
    assert heavy_note("orders", VERDICTS[outcome_]) is None


def test_an_unapproved_note_names_the_table_size_and_limit():
    verdict = verdict_of(facts(rows=2_000_000, bytes=3_400_000_000))

    assert heavy_note("orders", verdict) == (
        "orders: heavy read of 2,000,000 rows, 3.4 GB (limit 1,000,000 rows or 1.0 GB) "
        "has no heavy: approval; add heavy: {reason: ..., approved_at_size: ...} to the table"
    )


def test_a_stale_note_names_the_approved_size():
    verdict = verdict_of(facts(rows=9_000_000, bytes=None), approval_=approval("2M rows"))

    assert heavy_note("orders", verdict) == (
        "orders: heavy: approval is stale: 9,000,000 rows, unknown is more than "
        "3x approved_at_size 2,000,000 rows; renew the approval"
    )


def test_an_unplanned_big_incremental_note_names_the_changed_rows():
    verdict = verdict_of(cursor_run(20_000_000), ReadKind.INCREMENTAL_CURSOR)

    assert heavy_note("orders", verdict) == (
        "orders: 20,000,000 rows changed this run (limit 1,000,000 rows); "
        "read as an unplanned big Incremental"
    )


def test_an_unknown_size_prints_as_unknown():
    note = heavy_note("orders", verdict_of(facts(rows=None, bytes=None)))

    assert note == (
        "orders: size unknown; Source statistics could not be read, "
        "so it is treated as a heavy read (limit 1,000,000 rows or 1.0 GB)"
    )
    assert "None" not in note
    assert " 0 " not in note


@pytest.mark.parametrize(
    ("indexed", "reason"),
    [
        (None, "Source statistics could not be read"),
        (True, "Source statistics could not be read"),
        (False, "they are not counted without a usable index on the cursor"),
    ],
)
def test_an_unknown_cursor_run_note_says_why_the_changed_rows_are_unknown(indexed, reason):
    verdict = verdict_of(cursor_run(None, cursor_indexed=indexed), ReadKind.INCREMENTAL_CURSOR)

    assert heavy_note("orders", verdict) == f"orders: changed rows this run unknown; {reason}"


@pytest.mark.parametrize(
    ("kind", "cause"),
    [
        (ReadKind.BACKFILL, "a backfill reads it again from the backfill start"),
        (ReadKind.RELOAD_PII_TIGHTENING, "reloaded whole because a pii setting got stricter"),
        (ReadKind.RELOAD_REDACTION_CHANGE, "reloaded whole because its redaction changed"),
        (ReadKind.RELOAD_PII_CLEANUP, "reloaded whole because a pii change was accepted"),
        (ReadKind.RELOAD_WAREHOUSE_SWITCH, "reloaded whole because the Warehouse changed"),
        (ReadKind.RELOAD_KEY_RETYPE, "reloaded whole because its primary key was retyped"),
    ],
)
def test_a_reload_or_backfill_note_says_why_the_table_is_read_whole(kind, cause):
    verdict = verdict_of(facts(rows=2_000_000, bytes=3_400_000_000), kind)

    assert heavy_note("orders", verdict) == (
        "orders: heavy read of 2,000,000 rows, 3.4 GB (limit 1,000,000 rows or 1.0 GB) "
        "has no heavy: approval; add heavy: {reason: ..., approved_at_size: ...} to the table "
        f"({cause})"
    )
    assert heavy_note("orders", verdict_of(facts(), kind)) is None


def test_the_cursor_index_note_names_the_table_and_cursor():
    assert cursor_index_note("orders", "updated_at") == (
        "orders: cursor updated_at has no usable index on the Source; every Incremental run "
        "scans the whole table to find changed rows"
    )


@pytest.mark.parametrize(
    ("size", "text"),
    [
        (None, "unknown"),
        (999, "999 bytes"),
        (1_000, "1.0 KB"),
        (2_500_000, "2.5 MB"),
        (GB, "1.0 GB"),
        (3 * 10**12, "3.0 TB"),
    ],
)
def test_byte_sizes_print_in_the_largest_whole_unit(size, text):
    assert format_bytes(size) == text


def test_an_approved_size_prints_in_its_own_unit():
    assert format_size(HeavySize(2_000_000, ROWS)) == "2,000,000 rows"
    assert format_size(HeavySize(40 * GB, BYTES)) == "40.0 GB"
    assert format_size(None) == "unknown"


UNJUDGED_HUGE = HeavyFacts(rows=10**12, bytes=None, not_judged=True)


@pytest.mark.parametrize(
    ("facts_", "kind"),
    [
        (UNJUDGED_HUGE, ReadKind.FULL_REFRESH),
        (dataclasses.replace(UNJUDGED_HUGE, saved_cursor=True), ReadKind.INCREMENTAL_CURSOR),
        (dataclasses.replace(UNJUDGED_HUGE, cursor_match_rows=None), ReadKind.BACKFILL),
        (HeavyFacts(not_judged=True), ReadKind.RELOAD_WAREHOUSE_SWITCH),
    ],
)
def test_a_not_judged_table_is_never_judged_whatever_its_size_kind_or_approval(facts_, kind):
    verdict = judge_heavy_read(facts_, kind, approval(), LIMIT)

    assert verdict.outcome is HeavyOutcome.NOT_JUDGED
    assert not needs_heavy_slot(verdict)
    assert not needs_staging_load(verdict)
    assert not needs_batched_read(verdict)
    assert heavy_note("orders", verdict) is None


def test_not_judged_is_no_staged_outcome():
    assert HeavyOutcome.NOT_JUDGED not in heavy_read.STAGED_OUTCOMES


def test_facts_are_judged_unless_marked_otherwise():
    assert HeavyFacts().not_judged is False


@pytest.mark.parametrize(
    "kind",
    [
        ReadKind.RELOAD_PII_TIGHTENING,
        ReadKind.RELOAD_REDACTION_CHANGE,
        ReadKind.RELOAD_PII_CLEANUP,
        ReadKind.RELOAD_KEY_RETYPE,
    ],
)
@pytest.mark.parametrize("environment", list(EnvironmentKind))
def test_a_pii_reload_of_a_not_judged_table_needs_no_approval_anywhere(kind, environment):
    verdict = judge_heavy_read(UNJUDGED_HUGE, kind, None, LIMIT)

    assert verdict.outcome is HeavyOutcome.NOT_JUDGED
    assert heavy_action(verdict, environment) is None
    assert unapproved_reads({"customers": verdict}) == ()
    assert not needs_heavy_slot(verdict)
    assert not needs_staging_load(verdict)
    assert heavy_note("customers", verdict) is None
