from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any

import dlt
from dlt.destinations.sql_client import SqlClientBase

from adops.domain.checks import LoadFacts
from adops.domain.pipeline import (
    AcceptedValuesCheck,
    DeclaredCheck,
    FreshnessCheck,
    NotNullCheck,
    SyncTable,
)
from adops.infrastructure.warehouse_connections import (
    NAMING,
    loaded_table_name,
    warehouse_client,
)


def _loaded_types(pipeline: dlt.Pipeline) -> dict[str, dict[str, str]]:
    """dlt's type of every column it has loaded, as its schema in the Warehouse records them."""
    pipeline.sync_destination()
    if pipeline.default_schema_name is None:
        return {}
    return {
        name: {
            column: hints["data_type"]
            for column, hints in table["columns"].items()
            if "data_type" in hints
        }
        for name, table in pipeline.default_schema.tables.items()
    }


def _load_facts(
    before: "_Measurement", after: "_Measurement", source_rows: int | None
) -> LoadFacts:
    return LoadFacts(
        warehouse_rows_before=before.rows,
        warehouse_rows_after=after.rows,
        duplicate_keys=after.duplicate_keys,
        null_keys=after.null_keys,
        source_rows=source_rows,
        cursor_max_before=before.cursor_max,
        cursor_max_after=after.cursor_max,
        null_counts=after.null_counts,
        unexpected_value_counts=after.unexpected_value_counts,
        newest_values=after.newest_values,
    )


@dataclass(frozen=True)
class _Measurement:
    rows: int
    duplicate_keys: int
    null_keys: int
    cursor_max: Any
    null_counts: dict[str, int] = field(default_factory=dict)
    unexpected_value_counts: dict[str, int] = field(default_factory=dict)
    newest_values: dict[str, datetime | None] = field(default_factory=dict)


_MEASURED_CHECKS = (NotNullCheck, AcceptedValuesCheck, FreshnessCheck)
type _MeasuredCheck = NotNullCheck | AcceptedValuesCheck | FreshnessCheck


class UnsupportedFreshnessColumnError(TypeError):
    def __init__(self, column: str, value: object) -> None:
        kind = type(value).__name__
        self.reason = f"freshness column {column} holds {kind} values, not timestamps"
        super().__init__(self.reason)


def _measure_warehouse(
    pipeline: dlt.Pipeline,
    table: SyncTable,
    declared: Sequence[DeclaredCheck] = (),
    *,
    cursor_column: str | None = None,
) -> _Measurement:
    """`cursor_column` is where new cursor values load when it is not `table.cursor` itself."""
    name = loaded_table_name(table.name)
    measured = [check for check in declared if isinstance(check, _MEASURED_CHECKS)]
    with warehouse_client(pipeline) as client:
        found = client.execute_sql(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = %s",
            client.dataset_name,
            name,
        )
        columns = {column for (column,) in found}
        if not columns:
            empty_table = [None if isinstance(c, FreshnessCheck) else 0 for c in measured]
            return _Measurement(0, 0, 0, None, *_declared_facts(measured, empty_table))
        key = _column(client, columns, table.primary_key)
        cursor = "NULL"
        measured_cursor = cursor_column or table.cursor
        if measured_cursor is not None and (cursor_column is None or cursor_column in columns):
            cursor = f"max({_column(client, columns, measured_cursor)})"
        expressions = [f"count(*), count({key}), count(DISTINCT {key}), {cursor}"]
        parameters: list[str] = []
        for check in measured:
            expression, values = _declared_expression(client, columns, check)
            expressions.append(expression)
            parameters.extend(values)
        query = f"SELECT {', '.join(expressions)} FROM {client.make_qualified_table_name(name)}"
        rows, keys, distinct_keys, cursor_max, *declared_values = client.execute_sql(
            query, *parameters
        )[0]
    return _Measurement(
        rows,
        keys - distinct_keys,
        rows - keys,
        cursor_max,
        *_declared_facts(measured, declared_values),
    )


def _column(client: SqlClientBase[Any], columns: Collection[str], column: str) -> str:
    """A Community table loads `Region__c` as `region_c`; other Sources keep the `__`."""
    exact = NAMING.normalize_path(column)
    return client.escape_column_name(
        exact if exact in columns else NAMING.normalize_identifier(column)
    )


def _declared_expression(
    client: SqlClientBase[Any], columns: Collection[str], check: _MeasuredCheck
) -> tuple[str, list[str]]:
    column = _column(client, columns, check.column)
    if isinstance(check, NotNullCheck):
        return f"count(*) - count({column})", []
    if isinstance(check, AcceptedValuesCheck):
        # NULL is not "outside the list": CAST keeps it NULL and NOT IN yields NULL, so the
        # CASE skips it. A missing value is not_null's job, as in dbt's accepted_values.
        placeholders = ", ".join(["%s"] * len(check.values))
        expression = f"count(CASE WHEN CAST({column} AS TEXT) NOT IN ({placeholders}) THEN 1 END)"
        return expression, [str(value) for value in check.values]
    return f"max({column})", []


def _declared_facts(
    checks: Sequence[_MeasuredCheck],
    values: Sequence[Any],
) -> tuple[dict[str, int], dict[str, int], dict[str, datetime | None]]:
    null_counts: dict[str, int] = {}
    unexpected_value_counts: dict[str, int] = {}
    newest_values: dict[str, datetime | None] = {}
    for check, value in zip(checks, values, strict=True):
        if isinstance(check, NotNullCheck):
            null_counts[check.column] = value
        elif isinstance(check, AcceptedValuesCheck):
            unexpected_value_counts[check.column] = value
        else:
            newest_values[check.column] = _as_datetime(check.column, value)
    return null_counts, unexpected_value_counts, newest_values


def _as_datetime(column: str, value: object) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time())
    raise UnsupportedFreshnessColumnError(column, value)


def _drop_not_null(pipeline: dlt.Pipeline, table: SyncTable, columns: Collection[str]) -> None:
    name = loaded_table_name(table.name)
    wanted = {NAMING.normalize_path(column) for column in columns}
    with warehouse_client(pipeline) as client:
        _drop_not_null_in_dataset(client, name, wanted)
        # Merge loads land in the staging copy first, which carries the same NOT NULL.
        with client.with_staging_dataset():
            _drop_not_null_in_dataset(client, name, wanted)


def _drop_not_null_in_dataset(client: SqlClientBase[Any], table: str, columns: set[str]) -> None:
    not_null = client.execute_sql(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s AND is_nullable = 'NO'",
        client.dataset_name,
        table,
    )
    qualified = client.make_qualified_table_name(table)
    for column in sorted(columns & {row[0] for row in not_null}):
        client.execute_sql(
            f"ALTER TABLE {qualified} ALTER COLUMN {client.escape_column_name(column)} "
            "DROP NOT NULL"
        )
