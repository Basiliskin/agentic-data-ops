"""Drops, hashes and redacts a Sync table's PII columns in its rows before dlt loads them."""

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from adops.domain.pii import ColumnTreatment, PiiTreatment
from adops.domain.redaction import Redaction
from adops.infrastructure.pii_redact import hash_value, redact

HASHED_DLT_TYPE = "text"

type Treatments = Mapping[str, ColumnTreatment]


def treat_value(done: ColumnTreatment, value: Any, salt: str | None) -> Any:
    """The value a kept column loads with; a drop column is never asked."""
    if isinstance(done, Redaction):
        return redact(value, done.rules, salt)
    if done is PiiTreatment.HASH:
        return hash_value(salt, value)
    raise ValueError(f"a PII column has no row treatment for {done!r}")


def apply_row(row: Mapping[str, Any], columns: Treatments, salt: str | None) -> dict[str, Any]:
    treated = {}
    for column, value in row.items():
        done = columns.get(column)
        if done is None:
            treated[column] = value
        elif done is not PiiTreatment.DROP:
            treated[column] = treat_value(done, value, salt)
    return treated


def dropped(columns: Treatments) -> list[str]:
    return sorted(column for column, done in columns.items() if done is PiiTreatment.DROP)


def text_hints(columns: Treatments) -> dict[str, dict[str, Any]]:
    return {
        column: {"name": column, "data_type": HASHED_DLT_TYPE, "nullable": True}
        for column, done in columns.items()
        if done is PiiTreatment.HASH
    }


def plan_marker(tables: Mapping[str, Treatments]) -> str:
    """Names what a load was extracted under; built from the treatments only, never the salt.

    A redact column is named by its rules' definitions, so editing a rule changes the marker.
    """
    plan = {
        table: {column: _marked(done) for column, done in columns.items()}
        for table, columns in tables.items()
        if columns
    }
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()


def _marked(done: ColumnTreatment) -> Any:
    if isinstance(done, Redaction):
        return {"redact": json.loads(done.canonical_json())}
    return done.value
