import pytest
from pydantic import ValidationError

from adops.domain.errors import PipelineValidationError
from adops.domain.loader import load_project_settings
from adops.domain.redaction import (
    BUILTIN_RULES,
    FixedStyle,
    HashStyle,
    MaskStyle,
    Redaction,
    RedactionRule,
    TokenStyle,
    UnknownRedactionRule,
    iban,
    luhn,
    merge_rules,
    redaction_changed,
    resolve,
)

TICKET = RedactionRule(pattern=r"TCK-\d{6}", match=("TCK-123456",), no_match=("TCK-12",))


def test_the_builtin_rules_are_exactly_the_five_named_ones():
    assert list(BUILTIN_RULES) == ["email", "phone", "card", "ip", "iban"]
    assert BUILTIN_RULES["card"].validator == "luhn"
    assert BUILTIN_RULES["iban"].validator == "iban"
    assert {name for name, rule in BUILTIN_RULES.items() if rule.validator} == {"card", "iban"}


@pytest.mark.parametrize("name", list(BUILTIN_RULES))
def test_every_builtin_rule_has_match_and_no_match_examples_and_a_token_style(name):
    rule = BUILTIN_RULES[name]

    assert rule.match
    assert rule.no_match
    assert rule.replace == TokenStyle()


@pytest.mark.parametrize("name", ["card", "iban"])
def test_a_checksum_rule_has_a_match_that_passes_and_a_no_match_that_fails_its_validator(name):
    rule = BUILTIN_RULES[name]
    check = {"card": luhn, "iban": iban}[name]

    assert check(rule.match[0]) is True
    assert check(rule.no_match[0]) is False


@pytest.mark.parametrize(
    "number",
    ["4111111111111111", "4111 1111 1111 1111", "5500-0000-0000-0004", "79927398713"],
)
def test_luhn_accepts_valid_numbers_with_or_without_separators(number):
    assert luhn(number) is True


@pytest.mark.parametrize(
    "text",
    [
        "4111111111111112",
        "4111 1111 1111 1121",
        "4111-1111-x111-1111",
        "card",
        "",
        "0",
        "٤١١١١١١١١١١١١١١١",
    ],
    ids=["last-digit-off", "one-digit-changed", "letter", "word", "empty", "one-digit", "arabic"],
)
def test_luhn_rejects_invalid_and_malformed_text_without_raising(text):
    assert luhn(text) is False


@pytest.mark.parametrize(
    "number",
    [
        "GB82WEST12345698765432",
        "GB82 WEST 1234 5698 7654 32",
        "gb82 west 1234 5698 7654 32",
        "DE89370400440532013000",
    ],
)
def test_iban_accepts_valid_ibans_with_spaces_and_in_any_letter_case(number):
    assert iban(number) is True


@pytest.mark.parametrize(
    "text",
    [
        "GB83 WEST 1234 5698 7654 32",
        "GB82 WEST 1234 5698 7654 33",
        "GB82WEST",
        "GB82-WEST-1234-5698-7654-32",
        "1282WEST12345698765432",
        "GBX2WEST12345698765432",
        "GB82WEST1234569876543212345678901234",
        "ĞB82WEST12345698765432",
    ],
    ids=[
        "check-digit",
        "account-digit",
        "too-short",
        "dashes",
        "country-digits",
        "check-letter",
        "too-long",
        "non-ascii",
    ],
)
def test_iban_rejects_bad_checksums_and_malformed_text_without_raising(text):
    assert iban(text) is False


def test_a_rule_holds_its_pattern_as_written_and_defaults_to_the_token_style():
    rule = RedactionRule.model_validate({"pattern": r"(a+)+$"})

    assert rule.pattern == r"(a+)+$"
    assert rule.replace == TokenStyle()
    assert rule.validator is None
    assert (rule.match, rule.no_match) == ((), ())


@pytest.mark.parametrize(
    ("replace", "style"),
    [
        ("token", TokenStyle()),
        ("hash", HashStyle()),
        ({"style": "hash"}, HashStyle()),
        ({"style": "mask", "keep": 4}, MaskStyle(keep=4)),
        ({"style": "mask", "keep": 0, "char": "#"}, MaskStyle(keep=0, char="#")),
        ({"style": "fixed", "text": "[ref]"}, FixedStyle(text="[ref]")),
    ],
)
def test_each_replacement_style_is_read_by_name_or_as_a_mapping(replace, style):
    assert RedactionRule.model_validate({"pattern": "x", "replace": replace}).replace == style


SETTINGS = """environments:
  dev:
    warehouse: {type: duckdb, path: dev.duckdb}
    sources: {}
"""


def rule_problems(rule: str) -> tuple[str, ...]:
    with pytest.raises(PipelineValidationError) as caught:
        load_project_settings(SETTINGS + "pii_rules:\n  ticket: " + rule + "\n")
    return caught.value.problems


@pytest.mark.parametrize(
    ("rule", "problem"),
    [
        ("{pattern: x, replace: {style: mask}}", "pii_rules.ticket.replace.mask.keep: "),
        ("{pattern: x, replace: {style: mask, keep: -1}}", "pii_rules.ticket.replace.mask.keep: "),
        ("{pattern: x, replace: {style: mask, keep: 2, char: '**'}}", "pii_rules.ticket.replace"),
        ("{pattern: x, replace: {style: fixed}}", "pii_rules.ticket.replace.fixed.text: "),
        ("{pattern: x, replace: bogus}", "pii_rules.ticket.replace: "),
        ("{pattern: x, validator: md5}", "pii_rules.ticket.validator: "),
        ("{pattern: ''}", "pii_rules.ticket.pattern: "),
        ("{pattern: x, flags: i}", "pii_rules.ticket.flags: "),
        ("{replace: token}", "pii_rules.ticket.pattern: "),
    ],
    ids=[
        "mask-without-keep",
        "negative-keep",
        "two-char-mask",
        "fixed-without-text",
        "unknown-style",
        "unknown-validator",
        "empty-pattern",
        "extra-key",
        "no-pattern",
    ],
)
def test_a_bad_rule_in_adops_yaml_is_reported_at_its_path(rule, problem):
    (found,) = rule_problems(rule)

    assert found.startswith(problem)


def test_pii_rules_load_from_adops_yaml_by_name():
    settings = load_project_settings(
        SETTINGS
        + "pii_rules:\n"
        + "  ticket: {pattern: 'TCK-\\d{6}', replace: {style: fixed, text: '[ticket]'}}\n"
    )

    assert settings.pii_rules == {
        "ticket": RedactionRule(pattern=r"TCK-\d{6}", replace=FixedStyle(text="[ticket]"))
    }
    assert load_project_settings(SETTINGS).pii_rules is None


def test_a_rule_is_frozen():
    with pytest.raises(ValidationError):
        TICKET.pattern = "y"  # type: ignore[misc]


def test_a_user_rule_replaces_the_builtin_rule_of_the_same_name_and_is_reported():
    own_email = RedactionRule(pattern=r"\S+@corp\.example", replace="hash")

    library, overridden = merge_rules({"email": own_email, "ticket": TICKET})

    assert library["email"] is own_email
    assert library["ticket"] is TICKET
    assert library["phone"] is BUILTIN_RULES["phone"]
    assert overridden == {"email"}


def test_without_pii_rules_the_library_is_the_builtin_rules_and_nothing_is_overridden():
    assert merge_rules(None) == (dict(BUILTIN_RULES), frozenset())
    assert merge_rules({}) == (dict(BUILTIN_RULES), frozenset())


def test_resolve_keeps_the_listed_order_and_the_current_definitions():
    library, _ = merge_rules({"ticket": TICKET})

    resolved = resolve(["ticket", "email"], library)

    assert resolved.rules == (("ticket", TICKET), ("email", BUILTIN_RULES["email"]))
    assert resolve(["email", "ticket"], library) != resolved


def test_resolve_names_the_unknown_rule():
    with pytest.raises(UnknownRedactionRule, match="nope") as caught:
        resolve(["email", "nope"], BUILTIN_RULES)

    assert caught.value.name == "nope"
    assert "pii_rules" in str(caught.value)


def test_the_canonical_json_ignores_the_order_the_fields_were_written_in():
    written_one_way = RedactionRule.model_validate(
        {"pattern": "x", "validator": "luhn", "replace": {"style": "mask", "keep": 2}}
    )
    written_another = RedactionRule.model_validate(
        {"replace": {"keep": 2, "style": "mask"}, "validator": "luhn", "pattern": "x"}
    )

    one = Redaction((("r", written_one_way),))
    another = Redaction((("r", written_another),))

    assert one.canonical_json() == another.canonical_json()
    assert one.canonical_json() == (
        '[{"match":[],"name":"r","no_match":[],"pattern":"x",'
        '"replace":{"char":"*","keep":2,"style":"mask"},"validator":"luhn"}]'
    )


EMAIL_THEN_PHONE = resolve(["email", "phone"], BUILTIN_RULES)


@pytest.mark.parametrize(
    ("saved", "current", "changed"),
    [
        (None, EMAIL_THEN_PHONE, True),
        (EMAIL_THEN_PHONE, None, True),
        (None, None, False),
        (EMAIL_THEN_PHONE, resolve(["email", "phone"], BUILTIN_RULES), False),
        (EMAIL_THEN_PHONE, resolve(["email"], BUILTIN_RULES), True),
        (resolve(["email"], BUILTIN_RULES), EMAIL_THEN_PHONE, True),
        (EMAIL_THEN_PHONE, resolve(["phone", "email"], BUILTIN_RULES), True),
        (
            EMAIL_THEN_PHONE,
            resolve(["email", "phone"], merge_rules({"phone": TICKET})[0]),
            True,
        ),
        (
            Redaction((("ticket", TICKET),)),
            Redaction((("case", TICKET),)),
            True,
        ),
    ],
    ids=[
        "never-loaded-redacted",
        "redaction-removed",
        "never-redacted",
        "same",
        "rule-removed",
        "rule-added",
        "reordered",
        "rule-redefined",
        "rule-renamed",
    ],
)
def test_any_difference_in_a_columns_redaction_is_a_redaction_change(saved, current, changed):
    assert redaction_changed(saved, current) is changed
