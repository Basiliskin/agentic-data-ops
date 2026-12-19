import pytest
import yaml
from pydantic import ValidationError

from adops.domain.heavy_policy import (
    HeavyAction,
    UnapprovedRead,
    heavy_action,
    refusal_text,
    refused_reads,
    unapproved_reads,
    unapproved_text,
)
from adops.domain.heavy_read import (
    REASON_SAMPLE,
    SAMPLE_REASON_SHOWN,
    HeavyApproval,
    HeavyFacts,
    HeavyLimit,
    HeavyOutcome,
    HeavyVerdict,
    ReadKind,
    judge_heavy_read,
)
from adops.domain.pii import EnvironmentKind, environment_kind
from adops.domain.pipeline import SyncTable

GB = 10**9
BIG = HeavyFacts(rows=5_000_000, bytes=3 * GB)
STOP = HeavyAction.STOP
WARN = HeavyAction.WARN
STAGE, PROD, DEV, BRANCH, OTHER = EnvironmentKind

EXPECTED = {
    HeavyOutcome.LIGHT: {STAGE: None, PROD: None, DEV: None, BRANCH: None, OTHER: None},
    HeavyOutcome.APPROVED: {STAGE: None, PROD: None, DEV: None, BRANCH: None, OTHER: None},
    HeavyOutcome.NOT_JUDGED: {STAGE: None, PROD: None, DEV: None, BRANCH: None, OTHER: None},
    HeavyOutcome.UNAPPROVED: {STAGE: WARN, PROD: WARN, DEV: STOP, BRANCH: STOP, OTHER: STOP},
    HeavyOutcome.STALE: {STAGE: WARN, PROD: WARN, DEV: STOP, BRANCH: STOP, OTHER: STOP},
    HeavyOutcome.SIZE_UNKNOWN: {STAGE: WARN, PROD: WARN, DEV: WARN, BRANCH: WARN, OTHER: WARN},
    HeavyOutcome.UNPLANNED_BIG_INCREMENTAL: {
        STAGE: WARN,
        PROD: WARN,
        DEV: WARN,
        BRANCH: WARN,
        OTHER: WARN,
    },
}


def approval(size) -> HeavyApproval:
    return HeavyApproval.model_validate({"reason": "finance copy", "approved_at_size": size})


def read(table="orders", facts=BIG, kind=ReadKind.FULL_REFRESH, approved=None) -> UnapprovedRead:
    return UnapprovedRead(
        table, judge_heavy_read(facts, kind, None if approved is None else approval(approved))
    )


def pasted_approval(text: str) -> HeavyApproval:
    """The heavy: line of a one-table refusal, read back as part of an inline table entry."""
    line = text[text.index("heavy: {") :]
    entry = yaml.safe_load(f"{{name: orders, mode: full_refresh, primary_key: id, {line}}}")
    table = SyncTable.model_validate(entry)
    assert table.heavy is not None
    return table.heavy


def test_the_expected_table_covers_every_verdict_and_environment_kind():
    assert set(EXPECTED) == set(HeavyOutcome)
    assert all(set(actions) == set(EnvironmentKind) for actions in EXPECTED.values())


@pytest.mark.parametrize(
    ("outcome", "kind", "expected"),
    [
        (outcome, kind, action)
        for outcome, actions in EXPECTED.items()
        for kind, action in actions.items()
    ],
)
def test_the_action_for_each_verdict_in_each_environment_kind(outcome, kind, expected):
    verdict = HeavyVerdict(outcome, ReadKind.FULL_REFRESH, BIG, HeavyLimit())

    assert heavy_action(verdict, kind) is expected


def test_a_branch_that_uses_stage_settings_stops():
    assert heavy_action(read().verdict, environment_kind("stage", is_branch=True)) is STOP


def test_unapproved_and_stale_reads_are_listed_in_order_and_refused_only_where_they_stop():
    verdicts = {
        outcome.value: HeavyVerdict(outcome, ReadKind.FULL_REFRESH, BIG, HeavyLimit())
        for outcome in reversed(HeavyOutcome)
    }

    reads = unapproved_reads(verdicts)

    assert reads == (
        UnapprovedRead("stale", verdicts["stale"]),
        UnapprovedRead("unapproved", verdicts["unapproved"]),
    )
    for kind in (DEV, BRANCH, OTHER):
        assert refused_reads(reads, kind) == reads
    for kind in (STAGE, PROD):
        assert refused_reads(reads, kind) == ()


def test_the_refusal_names_every_table_in_order_with_its_size_limit_and_approval():
    text = refusal_text([read("orders"), read("customers", approved="1M rows")])

    assert text == (
        "Heavy Read refused. Once a person agrees to the read, put the heavy: line shown on the "
        "table in its Pipeline:\n"
        "  orders: 5,000,000 rows and 3.0 GB, limit 1,000,000 rows or 1.0 GB; "
        "it has no Heavy Approval; "
        "add: heavy: {reason: <why it may be read whole>, approved_at_size: 5000000 rows}\n"
        "  customers: 5,000,000 rows and 3.0 GB, limit 1,000,000 rows or 1.0 GB; "
        "it has a Stale Approval, more than 3x its approved_at_size 1,000,000 rows; "
        "renew it: heavy: {reason: <why it may be read whole>, approved_at_size: 5000000 rows}"
    )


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
@pytest.mark.parametrize("approved", [None, "1M rows"])
def test_the_refusal_says_why_a_table_is_read_whole(kind, cause, approved):
    assert f"({cause})" in refusal_text([read(kind=kind, approved=approved)])


@pytest.mark.parametrize(
    ("facts", "measured"),
    [
        (HeavyFacts(rows=2_000_000), "orders: 2,000,000 rows, limit"),
        (HeavyFacts(bytes=40 * GB), "orders: 40.0 GB, limit"),
        (HeavyFacts(rows=0, bytes=40 * GB), "orders: 0 rows and 40.0 GB, limit"),
    ],
)
def test_the_refusal_shows_only_the_sizes_that_were_measured(facts, measured):
    assert measured in refusal_text([read(facts=facts)])


@pytest.mark.parametrize(
    ("facts", "stale", "shown"),
    [
        (HeavyFacts(rows=2_000_000, bytes=3 * GB), "1k rows", "2000000 rows"),
        (HeavyFacts(rows=2_000_000), "1k rows", "2000000 rows"),
        (HeavyFacts(rows=5_000, bytes=3 * GB), "900 MB", "5000 rows"),
        (HeavyFacts(bytes=40 * GB + 1), "1 GB", "40000000001 bytes"),
        (HeavyFacts(rows=0, bytes=40 * GB), "1 GB", "40000000000 bytes"),
    ],
)
def test_the_shown_heavy_line_is_refused_as_pasted_and_approves_once_its_reason_is_written(
    facts, stale, shown
):
    unapproved, outgrown = read(facts=facts), read(facts=facts, approved=stale)
    assert unapproved.verdict.outcome is HeavyOutcome.UNAPPROVED
    assert outgrown.verdict.outcome is HeavyOutcome.STALE

    for refused in (unapproved, outgrown):
        text = refusal_text([refused])
        assert f"approved_at_size: {shown}}}" in text

        with pytest.raises(ValidationError) as caught:
            pasted_approval(text)
        (detail,) = caught.value.errors()
        assert detail["loc"] == ("heavy",)
        assert detail["ctx"]["error"].problems == ((("reason",), REASON_SAMPLE),)

        written = text.replace(f"reason: {SAMPLE_REASON_SHOWN},", "reason: finance copy,")
        verdict = judge_heavy_read(facts, ReadKind.FULL_REFRESH, pasted_approval(written))
        assert verdict.outcome is HeavyOutcome.APPROVED


def test_the_message_text_lists_each_table_with_its_size_limit_and_approval_state():
    reads = [
        read("orders", HeavyFacts(rows=5_000_000)),
        read("items", HeavyFacts(bytes=3 * GB), approved="10 MB"),
        read("users", BIG, ReadKind.RELOAD_PII_TIGHTENING),
    ]

    assert unapproved_text(reads) == (
        "orders: 5,000,000 rows, limit 1,000,000 rows or 1.0 GB, no Heavy Approval; "
        "items: 3.0 GB, limit 1,000,000 rows or 1.0 GB, Stale Approval for 10.0 MB; "
        "users: 5,000,000 rows and 3.0 GB, limit 1,000,000 rows or 1.0 GB "
        "(reloaded whole because a pii setting got stricter), no Heavy Approval"
    )
