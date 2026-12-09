"""Counts Built-in Rule matches in a Sync table's first rows, keeping names and counts only."""

from collections.abc import Callable

from adops.domain.pii import PII_SAMPLE_ROWS, SampledPiiCount
from adops.domain.redaction import BUILTIN_RULES, RedactionRule
from adops.infrastructure.pii_redact import Match, has_match

type _Pair = tuple[str, str]


class PiiSampleCounter:
    """Fed one table's rows as they flow to the load; never raises, so a run cannot fail on it."""

    def __init__(self, table: str, is_unmarked: Callable[[str], bool]) -> None:
        self._table = table
        self._is_unmarked = is_unmarked
        self._rows = 0
        self._unmarked: dict[str, bool] = {}
        self._hits: dict[_Pair, int] = {}
        self._timed_out: set[_Pair] = set()
        self._skipped: set[_Pair] = set()

    def row_seen(self) -> None:
        self._rows += 1

    def observe(self, column_key: str, value: object) -> None:
        if self._rows > PII_SAMPLE_ROWS or not isinstance(value, str):
            return
        if not self._sampled(column_key):
            return
        for name, rule in BUILTIN_RULES.items():
            self._check((column_key, name), rule, value)

    def counts(self) -> tuple[SampledPiiCount, ...]:
        rows_sampled = min(self._rows, PII_SAMPLE_ROWS)
        try:
            return tuple(
                SampledPiiCount(
                    table=self._table,
                    column=column,
                    rule=name,
                    hits=self._hits.get((column, name), 0),
                    rows_sampled=rows_sampled,
                    timed_out=(column, name) in self._timed_out,
                )
                for column, sampled in self._unmarked.items()
                if sampled
                for name in BUILTIN_RULES
                if (column, name) in self._hits or (column, name) in self._timed_out
            )
        except Exception:
            return ()

    def _sampled(self, column_key: str) -> bool:
        if column_key not in self._unmarked:
            try:
                self._unmarked[column_key] = bool(self._is_unmarked(column_key))
            except Exception:
                self._unmarked[column_key] = False
        return self._unmarked[column_key]

    def _check(self, pair: _Pair, rule: RedactionRule, value: str) -> None:
        if pair in self._timed_out or pair in self._skipped:
            return
        try:
            found = has_match(rule, value)
        except Exception:
            self._skipped.add(pair)
            return
        if found is Match.TIMED_OUT:
            self._timed_out.add(pair)
        elif found is Match.HIT:
            self._hits[pair] = self._hits.get(pair, 0) + 1
