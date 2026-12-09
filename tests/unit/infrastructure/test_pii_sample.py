import pytest

from adops.domain.pii import PII_SAMPLE_ROWS, SampledPiiCount
from adops.domain.redaction import BUILTIN_RULES, RedactionRule, RuleTimedOut
from adops.infrastructure import pii_sample
from adops.infrastructure.pii_redact import Match, has_match, redact
from adops.infrastructure.pii_sample import PiiSampleCounter

CARD = BUILTIN_RULES["card"]
CATASTROPHIC = RedactionRule(pattern=r"(a|aa)+$")
SLOW_VALUE = "a" * 60 + "!"
TINY_LIMIT = 0.01
SENTINEL = "jane.sentinel@example.com"


def every_column(_column: str) -> bool:
    return True


def counter_fed(rows: list[dict[str, object]], is_unmarked=every_column) -> PiiSampleCounter:
    counter = PiiSampleCounter("people", is_unmarked)
    for row in rows:
        counter.row_seen()
        for column, value in row.items():
            counter.observe(column, value)
    return counter


def by_pair(counter: PiiSampleCounter) -> dict[tuple[str, str], SampledPiiCount]:
    return {(count.column, count.rule): count for count in counter.counts()}


def test_has_match_is_a_hit_when_a_later_match_passes_the_validator():
    assert has_match(CARD, "4111 1111 1111 1112 and 4111 1111 1111 1111") is Match.HIT


def test_has_match_is_a_miss_when_the_only_match_fails_the_validator():
    assert has_match(CARD, "4111 1111 1111 1112") is Match.MISS


def test_has_match_is_a_miss_when_nothing_matches():
    assert has_match(BUILTIN_RULES["email"], "no address here") is Match.MISS


def test_has_match_reports_a_slow_pattern_instead_of_raising():
    assert has_match(CATASTROPHIC, SLOW_VALUE, time_limit=TINY_LIMIT) is Match.TIMED_OUT


def test_redact_still_fails_on_the_same_slow_value():
    with pytest.raises(RuleTimedOut):
        redact(SLOW_VALUE, [("runaway", CATASTROPHIC)], None, time_limit=TINY_LIMIT)


def test_a_value_with_two_addresses_counts_as_one_hit():
    counter = counter_fed([{"note": "a@b.io and c@d.io"}])
    assert by_pair(counter)["note", "email"].hits == 1


def test_counts_name_the_table_column_and_rule():
    assert counter_fed([{"note": "mail a@b.io"}]).counts() == (
        SampledPiiCount(
            table="people", column="note", rule="email", hits=1, rows_sampled=1, timed_out=False
        ),
    )


def test_only_the_first_rows_are_sampled():
    counter = counter_fed([{"note": "a@b.io"}] * (PII_SAMPLE_ROWS + 1))
    count = by_pair(counter)["note", "email"]
    assert (count.hits, count.rows_sampled) == (PII_SAMPLE_ROWS, PII_SAMPLE_ROWS)


def test_the_row_cap_counts_rows_not_values():
    row = {f"c{index}": "a@b.io" for index in range(5)}
    counter = counter_fed([row] * PII_SAMPLE_ROWS)
    counts = counter.counts()
    assert len(counts) == 5
    assert {(count.hits, count.rows_sampled) for count in counts} == {
        (PII_SAMPLE_ROWS, PII_SAMPLE_ROWS)
    }


def test_a_short_table_reports_its_own_row_count():
    counter = counter_fed([{"note": "a@b.io"}, {"note": "plain"}, {"note": None}])
    assert by_pair(counter)["note", "email"].rows_sampled == 3


def test_values_that_are_not_text_are_ignored():
    counter = counter_fed(
        [{"n": 4111111111111111}, {"n": None}, {"n": b"a@b.io"}, {"n": {"e": "a@b.io"}}]
    )
    assert counter.counts() == ()


def test_a_marked_column_is_never_sampled():
    counter = counter_fed([{"email": "a@b.io", "note": "a@b.io"}], lambda column: column != "email")
    assert [count.column for count in counter.counts()] == ["note"]


def test_every_built_in_rule_is_tried_in_its_fixed_order():
    value = (
        "mail a@b.io, call +1 415 555 0100, card 4111 1111 1111 1111, "
        "from 192.0.2.10, iban GB82 WEST 1234 5698 7654 32"
    )
    counter = counter_fed([{"note": value}])
    assert [count.rule for count in counter.counts()] == list(BUILTIN_RULES)


def test_a_user_rule_named_like_a_built_in_rule_is_never_used(monkeypatch):
    patterns = []

    def recording(rule, value, time_limit=0.1):
        patterns.append(rule.pattern)
        return Match.MISS

    monkeypatch.setattr(pii_sample, "has_match", recording)
    counter_fed([{"note": "x"}])
    assert patterns == [rule.pattern for rule in BUILTIN_RULES.values()]


def test_a_rule_that_timed_out_is_not_tried_again_on_that_column(monkeypatch):
    calls = []

    def slow_email(rule, value, time_limit=0.1):
        calls.append(rule.pattern)
        return Match.TIMED_OUT if rule is BUILTIN_RULES["email"] else Match.MISS

    monkeypatch.setattr(pii_sample, "has_match", slow_email)
    counter = counter_fed([{"note": "x"}] * 3)
    assert calls.count(BUILTIN_RULES["email"].pattern) == 1
    assert calls.count(BUILTIN_RULES["phone"].pattern) == 3
    assert counter.counts() == (
        SampledPiiCount(
            table="people", column="note", rule="email", hits=0, rows_sampled=3, timed_out=True
        ),
    )


def test_nothing_found_gives_no_counts():
    assert counter_fed([{"note": "nothing personal"}]).counts() == ()


def test_an_error_while_matching_skips_that_rule_and_never_raises(monkeypatch):
    calls = []

    def broken(rule, value, time_limit=0.1):
        calls.append(rule.pattern)
        raise RuntimeError("boom")

    monkeypatch.setattr(pii_sample, "has_match", broken)
    counter = counter_fed([{"note": "a@b.io"}] * 2)
    assert counter.counts() == ()
    assert len(calls) == len(BUILTIN_RULES)


def test_an_error_deciding_whether_a_column_is_unmarked_skips_the_column():
    def broken(_column: str) -> bool:
        raise UnicodeEncodeError("utf-8", "x", 0, 1, "bad")

    assert counter_fed([{"note": "a@b.io"}], broken).counts() == ()


def test_an_error_building_the_counts_gives_none(monkeypatch):
    counter = counter_fed([{"note": "a@b.io"}])

    def broken(**_fields):
        raise RuntimeError("boom")

    monkeypatch.setattr(pii_sample, "SampledPiiCount", broken)
    assert counter.counts() == ()


def test_no_sampled_value_is_kept_or_returned():
    counter = counter_fed([{"note": f"write to {SENTINEL}"}] * 2)
    assert by_pair(counter)["note", "email"].hits == 2
    assert SENTINEL not in repr(counter.counts())
    assert SENTINEL not in repr(vars(counter))
