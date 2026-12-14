import re
from collections import Counter
from collections.abc import Mapping
from datetime import timedelta
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    field_validator,
    model_validator,
)

from adops.domain.checks import CHECKS_BY_MODE, CheckName, SkipChecks, SyncMode
from adops.domain.document_shape import DOCUMENT_TYPES, PIN_TABLE_SEPARATOR, is_child_table
from adops.domain.errors import RuleViolation
from adops.domain.heavy_read import HeavyApproval
from adops.domain.names import IDENTIFIER
from adops.domain.pii import PiiSetting, mongodb_pii_problems, parse_pii_settings, pii_on_keys
from adops.domain.reverse_sync import ReverseSyncStep
from adops.domain.schedule import Schedule
from adops.domain.schema_snapshot import normalize_column_type
from adops.domain.transform import TransformStep


class _DeclaredCheckBase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class NotNullCheck(_DeclaredCheckBase):
    type: Literal["not_null"]
    column: str = Field(min_length=1)

    @property
    def name(self) -> str:
        return f"not_null({self.column})"


class AcceptedValuesCheck(_DeclaredCheckBase):
    type: Literal["accepted_values"]
    column: str = Field(min_length=1)
    values: list[str | int] = Field(min_length=1)

    @field_validator("values")
    @classmethod
    def _values_unique(cls, values: list[str | int]) -> list[str | int]:
        seen: set[str | int] = set()
        problems = []
        for index, value in enumerate(values):
            if value in seen:
                problems.append(((index,), "repeats an earlier value"))
            seen.add(value)
        if problems:
            raise RuleViolation(problems)
        return values

    @property
    def name(self) -> str:
        return f"accepted_values({self.column})"


class MinRowsCheck(_DeclaredCheckBase):
    type: Literal["min_rows"]
    count: int = Field(ge=1)

    @property
    def name(self) -> str:
        return "min_rows"


class FreshnessCheck(_DeclaredCheckBase):
    type: Literal["freshness"]
    column: str = Field(min_length=1)
    max_age_hours: int = Field(ge=1)

    @property
    def name(self) -> str:
        return f"freshness({self.column})"


DECLARED_CHECK_TYPES = ("not_null", "accepted_values", "min_rows", "freshness")


def _declared_check_type(value: Any) -> str | None:
    tag = value.get("type") if isinstance(value, dict) else getattr(value, "type", None)
    return tag if isinstance(tag, str) else None


DeclaredCheck = Annotated[
    Annotated[NotNullCheck, Tag("not_null")]
    | Annotated[AcceptedValuesCheck, Tag("accepted_values")]
    | Annotated[MinRowsCheck, Tag("min_rows")]
    | Annotated[FreshnessCheck, Tag("freshness")],
    Discriminator(
        _declared_check_type,
        custom_error_type="declared_check_type",
        custom_error_message="type must be one of: " + ", ".join(DECLARED_CHECK_TYPES),
    ),
]


STALE_AFTER_SHAPE = "stale_after must look like 30m, 6h or 2d"
STALE_AFTER_NEEDS_SCHEDULE = "stale_after needs a Schedule on this Pipeline"
_STALE_AFTER = re.compile(r"([1-9][0-9]*)([mhd])")
_STALE_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


def _parse_stale_after(text: str) -> timedelta | None:
    match = _STALE_AFTER.fullmatch(text)
    if match is None:
        return None
    amount, unit = match.groups()
    return timedelta(**{_STALE_UNITS[unit]: int(amount)})


MONGODB_SOURCE_TYPE = "mongodb"
COMMUNITY_SOURCE_TYPE = "airbyte"
FULL_REFRESH_ONLY = "Community Sources sync Full Refresh only"
MONGODB_PRIMARY_KEY = "_id"
DOCUMENT_SETTINGS = ("columns", "rename", "max_depth", "child_keys")
PIN_TYPE_UNKNOWN = "must be one of: " + ", ".join(sorted(DOCUMENT_TYPES))
MONGODB_CURSOR_NOT_TOP_LEVEL = "must be a top-level field that is not renamed"
NOT_A_CHILD_TABLE = "must name a Child table of this table, such as {table}__items"

type Problems = list[tuple[tuple[str | int, ...], str]]


def _unset(value: object) -> bool:
    return value is None


class SyncTable(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    mode: SyncMode
    primary_key: str = Field(min_length=1)
    cursor: str | None = Field(default=None, min_length=1)
    checks: list[DeclaredCheck] = Field(default_factory=list)
    skip_checks: SkipChecks | None = None
    # Excluded from model_dump so the Step Fingerprint ignores it: editing only a Stale Limit
    # must not rerun the Step on deploy.
    stale_after: str | None = Field(default=None, exclude=True)
    # Excluded for the same reason: adding or renewing a Heavy Approval must not rerun the Step.
    heavy: HeavyApproval | None = Field(default=None, exclude=True)
    # Left out of model_dump while unset, so Steps without them keep their Step Fingerprint.
    columns: dict[str, str] | None = Field(default=None, exclude_if=_unset)
    rename: dict[str, Annotated[str, Field(min_length=1)]] | None = Field(
        default=None, exclude_if=_unset
    )
    max_depth: int | None = Field(default=None, ge=0, exclude_if=_unset)
    child_keys: dict[str, Annotated[list[str], Field(min_length=1)]] | None = Field(
        default=None, exclude_if=_unset
    )
    pii: dict[str, PiiSetting] | None = Field(default=None, exclude_if=_unset)

    @field_validator("columns")
    @classmethod
    def _normalized_pin_types(cls, columns: dict[str, str] | None) -> dict[str, str] | None:
        if columns is None:
            return None
        normalized = {column: normalize_column_type(raw) for column, raw in columns.items()}
        problems: Problems = [
            ((column,), PIN_TYPE_UNKNOWN)
            for column, pinned in normalized.items()
            if pinned not in DOCUMENT_TYPES
        ]
        if problems:
            raise RuleViolation(problems)
        return normalized

    @field_validator("pii", mode="before")
    @classmethod
    def _pii_forms(cls, pii: Any) -> Any:
        return parse_pii_settings(pii)

    @field_validator("stale_after")
    @classmethod
    def _stale_after_shape(cls, value: str | None) -> str | None:
        if value is not None and _parse_stale_after(value) is None:
            raise RuleViolation([((), STALE_AFTER_SHAPE)])
        return value

    @property
    def stale_limit(self) -> timedelta | None:
        return None if self.stale_after is None else _parse_stale_after(self.stale_after)

    @model_validator(mode="after")
    def _consistent_with_mode(self) -> "SyncTable":
        problems = []
        if self.mode is SyncMode.INCREMENTAL and self.cursor is None:
            problems.append((("cursor",), "required for an incremental table"))
        problems.extend(self._duplicate_declared_checks())
        problems.extend(self._unknown_skipped_checks())
        problems.extend(self._outside_child_tables("columns", self.columns))
        problems.extend(self._outside_child_tables("pii", self.pii))
        problems.extend(pii_on_keys(self))
        problems.extend(self._child_keys_outside_child_tables())
        if problems:
            raise RuleViolation(problems)
        return self

    def _duplicate_declared_checks(self) -> list[tuple[tuple[str | int, ...], str]]:
        first_index: dict[str, int] = {}
        problems = []
        for index, check in enumerate(self.checks):
            if check.name in first_index:
                problems.append(
                    (("checks", index), f"the same Check as checks[{first_index[check.name]}]")
                )
            else:
                first_index[check.name] = index
        return problems

    def _unknown_skipped_checks(self) -> list[tuple[tuple[str | int, ...], str]]:
        if self.skip_checks is None:
            return []
        applicable = self.applicable_checks()
        declared = self.declared_check_names()
        problems = []
        for index, check in enumerate(self.skip_checks.checks):
            if check in applicable or check in declared or self._skippable_document_check(check):
                continue
            location = ("skip_checks", "checks", index)
            if check in set(CheckName):
                problems.append((location, f"does not apply to a {self.mode} table"))
            else:
                problems.append(
                    (
                        location,
                        "must be a Check declared on this table or one of: "
                        + ", ".join(applicable),
                    )
                )
        return problems

    def _skippable_document_check(self, check: str) -> bool:
        return self.mode is SyncMode.INCREMENTAL and check == CheckName.CURSOR_FIELD_PRESENT

    def _outside_child_tables(self, setting: str, keys: Mapping[str, object] | None) -> Problems:
        problems: Problems = []
        for key in keys or {}:
            if PIN_TABLE_SEPARATOR not in key:
                continue
            table, column = key.split(PIN_TABLE_SEPARATOR, 1)
            if not is_child_table(table, self.name):
                problems.append(((setting, key), NOT_A_CHILD_TABLE.format(table=self.name)))
            elif not column or PIN_TABLE_SEPARATOR in column:
                problems.append(((setting, key), "must look like <Child table>.<column>"))
        return problems

    def _child_keys_outside_child_tables(self) -> Problems:
        problems: Problems = []
        for table, fields in (self.child_keys or {}).items():
            if not is_child_table(table, self.name):
                problems.append((("child_keys", table), NOT_A_CHILD_TABLE.format(table=self.name)))
            problems.extend(
                (("child_keys", table, index), "repeats an earlier key field")
                for index, field in enumerate(fields)
                if field in fields[:index]
            )
        return problems

    def document_settings_set(self) -> tuple[str, ...]:
        return tuple(name for name in DOCUMENT_SETTINGS if getattr(self, name) is not None)

    def applicable_checks(self) -> tuple[CheckName, ...]:
        return CHECKS_BY_MODE[self.mode]

    def declared_check_names(self) -> tuple[str, ...]:
        return tuple(check.name for check in self.checks)

    def required_columns(self) -> tuple[str, ...]:
        if self.cursor is None:
            return (self.primary_key,)
        return (self.primary_key, self.cursor)

    def skip_reason(self, check: str) -> str | None:
        if self.skip_checks is not None and check in self.skip_checks.checks:
            return self.skip_checks.reason
        return None


class SyncStep(BaseModel):
    """A Step that Syncs an explicit allowlist of tables from one Source."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["sync"] = "sync"
    name: str = Field(pattern=IDENTIFIER)
    source: str = Field(min_length=1)
    tables: list[SyncTable] = Field(min_length=1)

    def source_type_problems(self, source_type: str) -> Problems:
        """Settings that a table may only have on, or must have on, a mongodb Source."""
        problems: Problems = []
        for index, table in enumerate(self.tables):
            if source_type == MONGODB_SOURCE_TYPE:
                if table.primary_key != MONGODB_PRIMARY_KEY:
                    problems.append(
                        (
                            ("tables", index, "primary_key"),
                            f"must be {MONGODB_PRIMARY_KEY} for a mongodb Source",
                        )
                    )
                if _nested_or_renamed_cursor(table):
                    problems.append((("tables", index, "cursor"), MONGODB_CURSOR_NOT_TOP_LEVEL))
                problems.extend(
                    (("tables", index, *location), message)
                    for location, message in mongodb_pii_problems(table)
                )
                continue
            not_mongodb = f"only for mongodb Sources; Source {self.source} is {source_type}"
            if source_type == COMMUNITY_SOURCE_TYPE:
                problems.extend(
                    (("tables", index, *location), message)
                    for location, message in _community_table_problems(table, not_mongodb)
                )
                continue
            problems.extend(
                (("tables", index, setting), not_mongodb)
                for setting in table.document_settings_set()
            )
            problems.extend(
                (("tables", index, "pii", key), not_mongodb)
                for key in table.pii or {}
                if PIN_TABLE_SEPARATOR in key
            )
            skipped = table.skip_checks.checks if table.skip_checks else []
            problems.extend(
                (("tables", index, "skip_checks", "checks", position), not_mongodb)
                for position, check in enumerate(skipped)
                if check == CheckName.CURSOR_FIELD_PRESENT
            )
        return problems


def _community_table_problems(table: SyncTable, not_mongodb: str) -> Problems:
    problems: Problems = []
    if table.mode is SyncMode.INCREMENTAL:
        problems.append((("mode",), f"{FULL_REFRESH_ONLY}; use mode full_refresh"))
    if table.cursor is not None:
        problems.append((("cursor",), f"{FULL_REFRESH_ONLY}, so a table has no cursor"))
    if table.pii is not None:
        problems.append((("pii",), "pii: is not supported on Community Source tables yet"))
    if table.heavy is not None:
        problems.append(
            (("heavy",), "Community Source tables are not judged as heavy reads; remove heavy:")
        )
    problems.extend(((setting,), not_mongodb) for setting in table.document_settings_set())
    skipped = table.skip_checks.checks if table.skip_checks else []
    problems.extend(
        (("skip_checks", "checks", position), FULL_REFRESH_ONLY)
        for position, check in enumerate(skipped)
        if check == CheckName.CURSOR_FIELD_PRESENT
    )
    return problems


def _nested_or_renamed_cursor(table: SyncTable) -> bool:
    if table.mode is not SyncMode.INCREMENTAL or table.cursor is None:
        return False
    return "." in table.cursor or table.cursor in (table.rename or {})


STEP_TYPES = ("sync", "transform", "reverse_sync")


def _step_type(value: Any) -> str | None:
    tag = value.get("type", "sync") if isinstance(value, dict) else getattr(value, "type", None)
    return tag if isinstance(tag, str) else None


Step = Annotated[
    Annotated[SyncStep, Tag("sync")]
    | Annotated[TransformStep, Tag("transform")]
    | Annotated[ReverseSyncStep, Tag("reverse_sync")],
    Discriminator(
        _step_type,
        custom_error_type="step_type",
        custom_error_message="type must be one of: " + ", ".join(STEP_TYPES),
    ),
]


class Pipeline(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=IDENTIFIER)
    steps: list[Step] = Field(min_length=1)
    schedule: Schedule | None = None

    @model_validator(mode="after")
    def _unique_step_names(self) -> "Pipeline":
        counts = Counter(step.name for step in self.steps)
        problems = [
            (("steps", index, "name"), "another Step already has this name")
            for index, step in enumerate(self.steps)
            if counts[step.name] > 1
        ]
        if self.schedule is None:
            problems.extend(self._stale_limits_without_schedule())
        if problems:
            raise RuleViolation(problems)
        return self

    def _stale_limits_without_schedule(self) -> list[tuple[tuple[str | int, ...], str]]:
        return [
            (
                ("steps", step_index, "tables", table_index, "stale_after"),
                STALE_AFTER_NEEDS_SCHEDULE,
            )
            for step_index, step in enumerate(self.steps)
            if isinstance(step, SyncStep)
            for table_index, table in enumerate(step.tables)
            if table.stale_after is not None
        ]
