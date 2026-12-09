"""Runs Redaction Rules over text values with the regex library, under a per-value time limit."""

import functools
import hashlib
import hmac
import json
from collections.abc import Callable, Sequence
from enum import Enum
from typing import Any

import regex

from adops.domain.redaction import (
    VALIDATORS,
    FixedStyle,
    HashStyle,
    MaskStyle,
    RedactionRule,
    RuleTimedOut,
    TokenStyle,
)

RULE_TIME_LIMIT = 0.1

type NamedRules = Sequence[tuple[str, RedactionRule]]


class Match(Enum):
    HIT = "hit"
    MISS = "miss"
    TIMED_OUT = "timed out"


def hash_value(salt: str | None, value: Any) -> str | None:
    """HMAC-SHA256 hex of the value's text form, so equal values match across Sources."""
    if value is None:
        return None
    if salt is None:
        raise ValueError("a PII column hashes but the PII Plan has no salt")
    return hmac.new(salt.encode(), _text(value).encode(), hashlib.sha256).hexdigest()


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return str(value)


@functools.lru_cache(maxsize=256)
def compiled_pattern(pattern: str) -> regex.Pattern[str]:
    return regex.compile(pattern)


def redact(
    value: Any, rules: NamedRules, salt: str | None, time_limit: float = RULE_TIME_LIMIT
) -> Any:
    """Each rule in turn sees the previous rule's output; values that are not text pass through."""
    if not isinstance(value, str):
        return value
    for name, rule in rules:
        value = _apply(name, rule, value, salt, time_limit)
    return value


def _apply(name: str, rule: RedactionRule, value: str, salt: str | None, time_limit: float) -> str:
    replacement = _replacement(name, rule, salt)

    def substitute(match: regex.Match[str]) -> str:
        text = match.group()
        return replacement(text) if _passes(rule, text) else text

    try:
        return compiled_pattern(rule.pattern).sub(substitute, value, timeout=time_limit)
    except TimeoutError:
        raise RuleTimedOut(name) from None


def check_rule(name: str, rule: RedactionRule, time_limit: float = RULE_TIME_LIMIT) -> list[str]:
    """Problems with a rule's pattern and examples, matched the way redact() matches."""
    try:
        compiled_pattern(rule.pattern)
    except regex.error as error:
        return [f"{name}: pattern does not compile: {error}"]
    problems = []
    for example in rule.match:
        try:
            found = _found(rule, example, time_limit)
        except TimeoutError:
            problems.append(_timed_out(name, "match", example, time_limit))
            continue
        if not found:
            problems.append(f"{name}: match example {example!r} is not matched")
        elif not any(_passes(rule, text) for text in found):
            problems.append(
                f"{name}: match example {example!r} is matched "
                f"but fails the {rule.validator} check"
            )
    for example in rule.no_match:
        try:
            found = _found(rule, example, time_limit)
        except TimeoutError:
            problems.append(_timed_out(name, "no_match", example, time_limit))
            continue
        if any(_passes(rule, text) for text in found):
            problems.append(f"{name}: no_match example {example!r} is matched")
    return problems


def has_match(rule: RedactionRule, value: str, time_limit: float = RULE_TIME_LIMIT) -> Match:
    """Whether any match passes the rule's validator; a slow pattern is reported, never raised."""
    try:
        for found in compiled_pattern(rule.pattern).finditer(value, timeout=time_limit):
            if _passes(rule, found.group()):
                return Match.HIT
    except TimeoutError:
        return Match.TIMED_OUT
    return Match.MISS


def _found(rule: RedactionRule, text: str, time_limit: float) -> list[str]:
    return [m.group() for m in compiled_pattern(rule.pattern).finditer(text, timeout=time_limit)]


def _timed_out(name: str, kind: str, example: str, time_limit: float) -> str:
    return f"{name}: timed out after {time_limit:g} s on {kind} example {example!r}"


def _passes(rule: RedactionRule, text: str) -> bool:
    return rule.validator is None or VALIDATORS[rule.validator](text)


def _replacement(name: str, rule: RedactionRule, salt: str | None) -> Callable[[str], Any]:
    style = rule.replace
    if isinstance(style, TokenStyle):
        return lambda _text: f"<{name}>"
    if isinstance(style, HashStyle):
        return lambda text: hash_value(salt, text)
    if isinstance(style, MaskStyle):
        return lambda text: _mask(text, style.keep, style.char)
    fixed: FixedStyle = style
    return lambda _text: fixed.text


def _mask(text: str, keep: int, char: str) -> str:
    """A match no longer than `keep` is kept whole."""
    hidden = max(len(text) - keep, 0)
    return char * hidden + text[hidden:]
