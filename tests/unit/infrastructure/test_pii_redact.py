import hashlib
import hmac
import time

import pytest

from adops.domain.redaction import BUILTIN_RULES, RedactionRule, RuleTimedOut
from adops.infrastructure.pii_redact import check_rule, compiled_pattern, redact

SALT = "pepper-for-tests"
EMAIL = ("email", BUILTIN_RULES["email"])
CARD = ("card", BUILTIN_RULES["card"])
IBAN = ("iban", BUILTIN_RULES["iban"])
CATASTROPHIC = RedactionRule(pattern=r"(a|aa)+$")
SLOW_VALUE = "a" * 60 + "!"
TINY_LIMIT = 0.01


def rule(pattern: str, **fields) -> RedactionRule:
    return RedactionRule(pattern=pattern, **fields)


def test_token_writes_a_marker_naming_the_rule():
    assert redact("mail a@b.io now", [EMAIL], SALT) == "mail <email> now"


def test_every_match_in_one_value_is_replaced():
    assert redact("a@b.io, c@d.io", [EMAIL], SALT) == "<email>, <email>"


def test_hash_writes_the_hmac_of_each_match_and_keeps_the_text_around_it():
    hashed = ("email", rule(BUILTIN_RULES["email"].pattern, replace="hash"))
    digest = hmac.new(SALT.encode(), b"a@b.io", hashlib.sha256).hexdigest()
    assert redact("mail a@b.io now", [hashed], SALT) == f"mail {digest} now"


def test_hash_without_a_salt_fails():
    hashed = ("email", rule(BUILTIN_RULES["email"].pattern, replace="hash"))
    with pytest.raises(ValueError, match="no salt"):
        redact("a@b.io", [hashed], None)


def test_mask_keeps_the_last_characters_of_a_card():
    masked = ("card", rule(r"\d{16}", replace={"style": "mask", "keep": 4}))
    assert redact("card 4111111111111111 ok", [masked], SALT) == "card ************1111 ok"


def test_mask_uses_the_configured_character():
    masked = ("pin", rule(r"\d{6}", replace={"style": "mask", "keep": 2, "char": "#"}))
    assert redact("pin 123456", [masked], SALT) == "pin ####56"


def test_mask_keeps_a_match_shorter_than_the_tail_whole():
    masked = ("digits", rule(r"\d+", replace={"style": "mask", "keep": 4}))
    assert redact("id 123", [masked], SALT) == "id 123"


def test_mask_with_nothing_kept_hides_every_character():
    masked = ("digits", rule(r"\d+", replace={"style": "mask", "keep": 0}))
    assert redact("id 123", [masked], SALT) == "id ***"


def test_fixed_writes_the_literal_text():
    fixed = ("email", rule(BUILTIN_RULES["email"].pattern, replace={"style": "fixed", "text": "x"}))
    assert redact("to a@b.io", [fixed], SALT) == "to x"


def test_rules_run_in_order_and_each_sees_the_last_ones_output():
    tokens = ("tokens", rule(r"<email>", replace={"style": "fixed", "text": "[hidden]"}))
    assert redact("to a@b.io", [EMAIL, tokens], SALT) == "to [hidden]"
    assert redact("to a@b.io", [tokens, EMAIL], SALT) == "to <email>"


@pytest.mark.parametrize("value", [12345, None, 1.5, True, {"a": "x@y.io"}, ["x@y.io"]])
def test_values_that_are_not_text_pass_through_unchanged(value):
    assert redact(value, [EMAIL], SALT) is value


def test_no_rules_leaves_the_text_alone():
    assert redact("a@b.io", [], SALT) == "a@b.io"


def test_card_rule_replaces_only_the_luhn_valid_number_in_a_value():
    value = "paid 4111 1111 1111 1111, order 4111 1111 1111 1112"
    assert redact(value, [CARD], SALT) == "paid <card>, order 4111 1111 1111 1112"


def test_card_rule_accepts_dashes_between_digit_groups():
    assert redact("card 5500-0000-0000-0004", [CARD], SALT) == "card <card>"


def test_iban_rule_leaves_a_wrong_check_digit_unchanged():
    value = "to GB82 WEST 1234 5698 7654 32 not GB82 WEST 1234 5698 7654 33"
    assert redact(value, [IBAN], SALT) == "to <iban> not GB82 WEST 1234 5698 7654 33"


def test_a_slow_pattern_stops_at_the_time_limit_and_names_only_the_rule():
    value = "secret-" + SLOW_VALUE
    started = time.monotonic()
    with pytest.raises(RuleTimedOut) as raised:
        redact(value, [("runaway", CATASTROPHIC)], SALT, time_limit=TINY_LIMIT)
    assert time.monotonic() - started < 1
    message = str(raised.value)
    assert "runaway" in message
    assert value not in message
    assert "secret" not in message
    assert SALT not in message
    assert raised.value.name == "runaway"
    assert raised.value.__cause__ is None


@pytest.mark.parametrize("name", sorted(BUILTIN_RULES))
def test_every_built_in_rule_passes_its_own_examples(name):
    assert check_rule(name, BUILTIN_RULES[name]) == []


def test_a_pattern_that_does_not_compile_is_a_problem_not_an_error():
    [problem] = check_rule("broken", rule("("))
    assert problem.startswith("broken: pattern does not compile")


def test_a_match_example_the_pattern_misses_is_a_problem():
    assert check_rule("digits", rule(r"\d+", match=("abc",))) == [
        "digits: match example 'abc' is not matched"
    ]


def test_a_match_example_failing_its_validator_is_a_problem():
    card = rule(BUILTIN_RULES["card"].pattern, validator="luhn", match=("4111 1111 1111 1112",))
    assert check_rule("card", card) == [
        "card: match example '4111 1111 1111 1112' is matched but fails the luhn check"
    ]


def test_a_no_match_example_the_pattern_matches_is_a_problem():
    assert check_rule("digits", rule(r"\d+", no_match=("order 7",))) == [
        "digits: no_match example 'order 7' is matched"
    ]


def test_a_no_match_example_matched_but_failing_the_validator_is_fine():
    card = rule(BUILTIN_RULES["card"].pattern, validator="luhn", no_match=("4111 1111 1111 1112",))
    assert check_rule("card", card) == []


def test_examples_match_anywhere_in_the_text_like_redact_does():
    assert check_rule("digits", rule(r"\d+", match=("order 7 today",))) == []


def test_a_rule_with_two_defects_reports_both():
    bad = rule(r"\d+", match=("abc",), no_match=("order 7",))
    assert len(check_rule("digits", bad)) == 2


def test_a_slow_example_is_reported_as_a_timeout_instead_of_hanging():
    slow = rule(CATASTROPHIC.pattern, match=(SLOW_VALUE,), no_match=(SLOW_VALUE,))
    started = time.monotonic()
    problems = check_rule("runaway", slow, time_limit=TINY_LIMIT)
    assert time.monotonic() - started < 1
    assert len(problems) == 2
    assert all(p.startswith("runaway: timed out after 0.01 s") for p in problems)
    assert "on match example" in problems[0]
    assert "on no_match example" in problems[1]


def test_each_pattern_text_compiles_once():
    compiled_pattern.cache_clear()
    redact("a@b.io", [EMAIL], SALT)
    redact("c@d.io", [EMAIL], SALT)
    check_rule(*EMAIL)
    info = compiled_pattern.cache_info()
    assert (info.misses, info.currsize) == (1, 1)
    assert compiled_pattern(EMAIL[1].pattern) is compiled_pattern(EMAIL[1].pattern)
