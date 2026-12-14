"""PII Settings: what a Sync loads for a marked column in each Environment."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, get_args

from pydantic import ValidationError

from adops.domain.document_shape import (
    FIELD_PATH_SEPARATOR,
    PIN_TABLE_SEPARATOR,
    TABLE_SEPARATOR,
    column_name,
)
from adops.domain.environment import FINGERPRINT_ENVIRONMENTS
from adops.domain.errors import RuleViolation
from adops.domain.redaction import BUILTIN_RULES, Redaction, RedactionRule, RedactSetting, resolve
from adops.domain.schema_snapshot import TableShape

if TYPE_CHECKING:
    from adops.domain.checks import SourceFacts
    from adops.domain.pipeline import Problems, Step, SyncTable

type WholeColumnSetting = Literal["drop", "hash", "keep"]
type PiiSetting = WholeColumnSetting | RedactSetting

HASHED_COLUMN_TYPE = "text"
MONGODB_ID = "_id"
PII_SAMPLE_ROWS = 1000
PII_ON_PRIMARY_KEY = "is the primary key; merge loads need it as it is, so pii cannot be set on it"
PII_ON_CURSOR = (
    "is the Incremental cursor; Incremental reads need it as it is, so pii cannot be set on it"
)
PII_ON_MONGODB_ID = "is the document _id; merge loads need it as it is, so pii cannot be set on it"
PII_ON_TYPE_PIN = "has a type pin in columns; remove the pin or the pii setting"
PII_ON_RENAME_TARGET = "is a renamed column; remove the rename or the pii setting"
PII_SETTING_SHAPE = "must be drop, hash, keep or {redact: [rule names]}"

_LIKELY_PII_TOKENS = frozenset(
    {
        "email",
        "phone",
        "mobile",
        "ssn",
        "address",
        "birth",
        "birthday",
        "dob",
        "ip",
        "passport",
        "surname",
        "firstname",
        "lastname",
        "fullname",
    }
)
_LIKELY_PII_PAIRS = frozenset({("first", "name"), ("last", "name"), ("full", "name")})
_NAME_TOKEN = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")


class PiiTreatment(Enum):
    DROP = "drop"
    HASH = "hash"
    RAW = "raw"


_STRICTNESS = {PiiTreatment.RAW: 0, PiiTreatment.HASH: 1, PiiTreatment.DROP: 2}

type ColumnTreatment = PiiTreatment | Redaction


class EnvironmentKind(Enum):
    STAGE = "stage"
    PROD = "prod"
    DEV = "dev"
    BRANCH = "branch"
    OTHER = "other"


def parse_pii_settings(pii: Any) -> Any:
    """Read each pii: value as one of its two forms, so a bad value gets one problem, not two."""
    if not isinstance(pii, dict):
        return pii
    problems: Problems = []
    parsed = {}
    for column, setting in pii.items():
        if isinstance(setting, dict):
            try:
                parsed[column] = RedactSetting.model_validate(setting)
            except ValidationError as error:
                problems.extend(
                    ((column, *detail["loc"]), detail["msg"])
                    for detail in error.errors(include_input=False, include_url=False)
                )
        elif setting in get_args(WholeColumnSetting.__value__) or isinstance(
            setting, RedactSetting
        ):
            parsed[column] = setting
        else:
            problems.append(((column,), PII_SETTING_SHAPE))
    if problems:
        raise RuleViolation(problems)
    return parsed


def environment_kind(name: str, is_branch: bool) -> EnvironmentKind:
    """A Branch is never stage or prod, even when it runs with stage's settings."""
    if is_branch:
        return EnvironmentKind.BRANCH
    if name in FINGERPRINT_ENVIRONMENTS:
        return EnvironmentKind(name)
    if name == EnvironmentKind.DEV.value:
        return EnvironmentKind.DEV
    return EnvironmentKind.OTHER


def treatment(
    setting: PiiSetting,
    kind: EnvironmentKind,
    rules: Mapping[str, RedactionRule] = BUILTIN_RULES,
) -> ColumnTreatment:
    """Redaction is the same in every Environment; `rules` is the Project's rule library."""
    if isinstance(setting, RedactSetting):
        return resolve(setting.redact, rules)
    if setting == "drop":
        return PiiTreatment.DROP
    if setting == "keep" and kind.value in FINGERPRINT_ENVIRONMENTS:
        return PiiTreatment.RAW
    return PiiTreatment.HASH


def table_treatments(
    table: SyncTable,
    kind: EnvironmentKind,
    rules: Mapping[str, RedactionRule] = BUILTIN_RULES,
) -> dict[str, ColumnTreatment]:
    """The columns of one table that do not load as they are, keyed as written in pii:."""
    treatments = {
        column: treatment(setting, kind, rules) for column, setting in (table.pii or {}).items()
    }
    return {column: done for column, done in treatments.items() if done is not PiiTreatment.RAW}


def whole_column_treatments(table: SyncTable, kind: EnvironmentKind) -> dict[str, PiiTreatment]:
    """The drop and hash columns only: a redact column lands with its own type and shape."""
    return {
        column: done
        for column, setting in (table.pii or {}).items()
        if not isinstance(setting, RedactSetting)
        and (done := treatment(setting, kind)) is not PiiTreatment.RAW
    }


def has_keep_column(table: SyncTable) -> bool:
    return "keep" in (table.pii or {}).values()


def first_keep_sync_index(steps: Sequence[Step]) -> int | None:
    """The first Sync Step a Branch must re-sync rather than read stage's raw keep values."""
    for index, step in enumerate(steps):
        if step.type == "sync" and any(has_keep_column(table) for table in step.tables):
            return index
    return None


def used_rules(step: Step, rules: Mapping[str, RedactionRule]) -> dict[str, RedactionRule]:
    """The rules a Sync Step's redact columns name, Child-table columns included.

    A name `rules` lacks is left out: building the PII Plan reports it.
    """
    if step.type != "sync":
        return {}
    names = {
        name
        for table in step.tables
        for setting in (table.pii or {}).values()
        if isinstance(setting, RedactSetting)
        for name in setting.redact
    }
    return {name: rules[name] for name in sorted(names) if name in rules}


def loaded_shape(
    shape: TableShape,
    treatments: Mapping[str, ColumnTreatment],
    child_table: str | None = None,
) -> TableShape:
    """The shape a table lands with; `child_table` names a Child table, None the main table."""
    own = own_treatments(treatments, child_table)
    columns = {
        column: HASHED_COLUMN_TYPE if own.get(column) is PiiTreatment.HASH else kind
        for column, kind in shape.columns.items()
        if own.get(column) is not PiiTreatment.DROP
    }
    return TableShape(columns)


def own_treatments(
    treatments: Mapping[str, ColumnTreatment], child_table: str | None
) -> dict[str, ColumnTreatment]:
    """The treatments of one loaded table's own columns, keyed by column."""
    own = {}
    for key, done in treatments.items():
        table, separator, column = key.rpartition(PIN_TABLE_SEPARATOR)
        if (table if separator else None) == child_table:
            own[column] = done
    return own


def tightened_columns(
    recorded: Mapping[str, ColumnTreatment] | None, current: Mapping[str, ColumnTreatment]
) -> frozenset[str]:
    """Columns now dropped or hashed more strictly than when last loaded; no record means none.

    Redaction columns are left out: any change to them reloads on its own rule.
    """
    before = recorded or {}
    return frozenset(
        column
        for column, done in current.items()
        if isinstance(done, PiiTreatment)
        and _STRICTNESS[done] > _STRICTNESS[_whole_column(before.get(column))]
    )


def _whole_column(recorded: ColumnTreatment | None) -> PiiTreatment:
    return recorded if isinstance(recorded, PiiTreatment) else PiiTreatment.RAW


def pii_on_keys(table: SyncTable) -> Problems:
    problems: Problems = []
    for column in table.pii or {}:
        if column == table.primary_key:
            problems.append((("pii", column), PII_ON_PRIMARY_KEY))
        elif column == table.cursor:
            problems.append((("pii", column), PII_ON_CURSOR))
    return problems


def mongodb_pii_problems(table: SyncTable) -> Problems:
    """pii: on a mongodb table: _id and columns another document setting already owns."""
    renamed = _rename_targets(table.rename or {})
    problems: Problems = []
    for key in table.pii or {}:
        if key == MONGODB_ID and table.primary_key != MONGODB_ID:
            problems.append((("pii", key), PII_ON_MONGODB_ID))
        elif key in (table.columns or {}):
            problems.append((("pii", key), PII_ON_TYPE_PIN))
        elif _column_path(key, table.name) in renamed:
            problems.append((("pii", key), PII_ON_RENAME_TARGET))
    return problems


def _column_path(key: str, table: str) -> str:
    """`orders__items.sku` on table orders -> `items__sku`, the column as a main-table path."""
    child_table, separator, column = key.rpartition(PIN_TABLE_SEPARATOR)
    if not separator:
        return column
    child_path = child_table.removeprefix(column_name((table,)) + TABLE_SEPARATOR)
    return child_path + TABLE_SEPARATOR + column


def _rename_targets(rename: Mapping[str, str]) -> set[str]:
    """Each renamed field's column path, with renamed parent fields applied too."""
    targets = set()
    for field_path in rename:
        fields = field_path.split(FIELD_PATH_SEPARATOR)
        segments = [
            rename.get(FIELD_PATH_SEPARATOR.join(fields[: depth + 1]), name)
            for depth, name in enumerate(fields)
        ]
        targets.add(column_name(tuple(segments)))
    return targets


def likely_pii_name(name: str) -> bool:
    """Whole name tokens only: `client_ip` and `EmailAddress` match, `zip` and `ship_date` not."""
    tokens = [token.lower() for token in _NAME_TOKEN.findall(name)]
    return any(token in _LIKELY_PII_TOKENS for token in tokens) or any(
        pair in _LIKELY_PII_PAIRS for pair in zip(tokens, tokens[1:], strict=False)
    )


def unmarked_likely_pii(table: SyncTable, column_names: Iterable[str]) -> list[str]:
    """Likely-PII names, keyed as pii: keys them, that no pii: entry covers, whatever setting."""
    marked = table.pii or {}
    return sorted(
        {
            name
            for name in column_names
            if likely_pii_name(name) and not covered_by_entry(name, marked.keys())
        }
    )


def covered_by_entry(name: str, marked: Iterable[str]) -> bool:
    """`contact__email` is covered by a pii: entry on its object `contact`."""
    child_table, separator, column = name.rpartition(PIN_TABLE_SEPARATOR)
    parts = column.split(TABLE_SEPARATOR)
    prefixes = {
        child_table + separator + TABLE_SEPARATOR.join(parts[:depth])
        for depth in range(1, len(parts) + 1)
    }
    return not prefixes.isdisjoint(marked)


def is_unmarked_column(table: SyncTable, column_key: str) -> bool:
    """A column no pii: entry covers and that is not a main-table key, so it may be sampled."""
    if column_key in {table.primary_key, table.cursor, MONGODB_ID}:
        return False
    return not covered_by_entry(column_key, (table.pii or {}).keys())


@dataclass(frozen=True)
class SampledPiiCount:
    """How many sampled values of one column a Built-in Rule matched: names and counts only."""

    table: str
    column: str
    rule: str
    hits: int
    rows_sampled: int
    timed_out: bool


def written_column_names(table: SyncTable) -> set[str]:
    """Column names a table's YAML writes down, keyed as pii: keys them."""
    names = {table.primary_key, *(table.columns or {}), *_rename_targets(table.rename or {})}
    if table.cursor is not None:
        names.add(table.cursor)
    names.update(check.column for check in table.checks if hasattr(check, "column"))
    names.update(
        f"{child_table}{PIN_TABLE_SEPARATOR}{key}"
        for child_table, keys in (table.child_keys or {}).items()
        for key in keys
    )
    return names


def source_column_names(facts: SourceFacts) -> set[str]:
    """The Source's columns, keyed as pii: keys them: Child-table ones as `orders__items.sku`."""
    names = set(facts.columns)
    if facts.document is not None:
        names.update(
            f"{child_table}{PIN_TABLE_SEPARATOR}{column}"
            for child_table in facts.document.child_tables
            for column in facts.document.tables[child_table].presence
        )
    return names


def unmarked_source_pii(
    tables: Iterable[SyncTable], source_facts: Mapping[str, SourceFacts]
) -> list[str]:
    """Unmarked likely-PII Source columns, as `customers.email` or a Child-table key."""
    found = []
    for table in tables:
        facts = source_facts.get(table.name)
        if facts is None or not facts.pii_supported:
            continue
        found += (
            name if PIN_TABLE_SEPARATOR in name else f"{table.name}{PIN_TABLE_SEPARATOR}{name}"
            for name in unmarked_likely_pii(table, source_column_names(facts))
        )
    return found
