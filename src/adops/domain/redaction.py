"""Redaction Rules: named patterns whose matches inside a text value are replaced before load."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Discriminator, Field, model_validator

RuleName = Annotated[str, Field(min_length=1)]


class _Style(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TokenStyle(_Style):
    """Writes a marker naming the rule, such as <email>."""

    style: Literal["token"] = "token"


class HashStyle(_Style):
    """Writes the salted hash of the matched text."""

    style: Literal["hash"] = "hash"


class MaskStyle(_Style):
    """Writes `char` for every matched character except the last `keep`."""

    style: Literal["mask"] = "mask"
    keep: int = Field(ge=0)
    char: str = Field(default="*", min_length=1, max_length=1)


class FixedStyle(_Style):
    """Writes `text` in place of every match."""

    style: Literal["fixed"] = "fixed"
    text: str


type ReplacementStyle = Annotated[
    TokenStyle | HashStyle | MaskStyle | FixedStyle, Discriminator("style")
]

type Validator = Literal["luhn", "iban"]


class RedactionRule(BaseModel):
    """A pattern held as written; it is only compiled and run outside the domain."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    pattern: str = Field(min_length=1)
    replace: ReplacementStyle = Field(default_factory=TokenStyle)
    validator: Validator | None = None
    match: tuple[str, ...] = ()
    no_match: tuple[str, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def _style_by_name(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("replace"), str):
            return {**data, "replace": {"style": data["replace"]}}
        return data


class RedactSetting(BaseModel):
    """`pii: {notes: {redact: [email, phone]}}`: the rules run on the column in this order."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    redact: list[RuleName] = Field(min_length=1)


class UnknownRedactionRule(ValueError):
    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"{name} is not a Built-in Rule or a pii_rules entry in adops.yaml")


class RuleTimedOut(RuntimeError):
    """Names the rule only: the value it was matching may be the personal data being hidden."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"Redaction Rule {name} ran past its time limit on one value")


def luhn(text: str) -> bool:
    """The card-number checksum; spaces and dashes between digits are allowed."""
    digits = text.replace(" ", "").replace("-", "")
    if len(digits) < 2 or not (digits.isascii() and digits.isdigit()):
        return False
    total = 0
    for position, digit in enumerate(reversed(digits)):
        value = int(digit)
        if position % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def iban(text: str) -> bool:
    """The IBAN mod-97 checksum, in any letter case, with or without spaces."""
    compact = text.replace(" ", "").upper()
    if not 15 <= len(compact) <= 34 or not (compact.isascii() and compact.isalnum()):
        return False
    if not (compact[:2].isalpha() and compact[2:4].isdigit()):
        return False
    rearranged = compact[4:] + compact[:4]
    return int("".join(str(int(char, 36)) for char in rearranged)) % 97 == 1


VALIDATORS = {"luhn": luhn, "iban": iban}

BUILTIN_RULES: Mapping[str, RedactionRule] = {
    "email": RedactionRule(
        pattern=r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}",
        match=("jane.doe@example.com", "write to a+tag@mail.example.co.uk today"),
        no_match=("jane at example dot com", "user@localhost"),
    ),
    "phone": RedactionRule(
        pattern=(
            r"\+\d{1,3}[ .-]?\(?\d{1,4}\)?(?:[ .-]?\d{2,4}){2,4}"
            r"|\(\d{3}\) ?\d{3}[ .-]\d{4}"
            r"|\b\d{3}[.-]\d{3}[.-]\d{4}\b"
        ),
        match=("+1 415 555 0100", "call (415) 555-0100", "+44 20 7946 0958"),
        no_match=("invoice 2024-01-15", "order 12345"),
    ),
    "card": RedactionRule(
        pattern=r"\b(?:\d[ -]?){12,18}\d\b",
        validator="luhn",
        match=("4111 1111 1111 1111", "paid with 5500-0000-0000-0004"),
        no_match=("4111 1111 1111 1112", "ref 12345"),
    ),
    "ip": RedactionRule(
        pattern=(
            r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
            r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
        ),
        match=("192.0.2.10", "from 203.0.113.7 at noon"),
        no_match=("version 1.2.3", "999.1.1.1"),
    ),
    "iban": RedactionRule(
        pattern=r"\b[A-Za-z]{2}\d{2}(?: ?[A-Za-z0-9]{4}){2,7}(?: ?[A-Za-z0-9]{1,3})?\b",
        validator="iban",
        match=("GB82 WEST 1234 5698 7654 32", "to DE89370400440532013000 please"),
        no_match=("GB82 WEST 1234 5698 7654 33", "order AB12"),
    ),
}


def merge_rules(
    user_rules: Mapping[str, RedactionRule] | None,
) -> tuple[dict[str, RedactionRule], frozenset[str]]:
    """The rule library a Project uses, and the Built-in Rule names its own rules replace."""
    own = dict(user_rules or {})
    return {**BUILTIN_RULES, **own}, frozenset(own).intersection(BUILTIN_RULES)


@dataclass(frozen=True)
class Redaction:
    """A redact column's treatment: its rules in the order they run, as currently defined."""

    rules: tuple[tuple[str, RedactionRule], ...]

    def definitions(self) -> list[dict[str, Any]]:
        """Each rule as JSON-ready data, its name included: what a saved snapshot holds."""
        return [{"name": name, **rule.model_dump(mode="json")} for name, rule in self.rules]

    @classmethod
    def from_definitions(cls, definitions: Sequence[Mapping[str, Any]]) -> Redaction:
        rules = []
        for definition in definitions:
            rule = {key: value for key, value in definition.items() if key != "name"}
            rules.append((definition["name"], RedactionRule.model_validate(rule)))
        return cls(tuple(rules))

    def canonical_json(self) -> str:
        return json.dumps(self.definitions(), sort_keys=True, separators=(",", ":"))


def resolve(names: Sequence[str], library: Mapping[str, RedactionRule]) -> Redaction:
    rules = []
    for name in names:
        if name not in library:
            raise UnknownRedactionRule(name)
        rules.append((name, library[name]))
    return Redaction(tuple(rules))


def redaction_changed(saved: Redaction | None, current: Redaction | None) -> bool:
    """Any difference reloads, loosening included; a column never loaded redacted counts too."""
    if saved is None or current is None:
        return saved is not current
    return saved.canonical_json() != current.canonical_json()
