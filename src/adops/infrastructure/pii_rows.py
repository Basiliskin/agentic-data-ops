"""Drops and hashes a Sync table's PII columns in its rows before dlt loads them."""

import hashlib
import hmac
import json
from collections.abc import Mapping
from typing import Any

from adops.domain.pii import PiiTreatment

HASHED_DLT_TYPE = "text"

type Treatments = Mapping[str, PiiTreatment]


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


def apply_row(row: Mapping[str, Any], columns: Treatments, salt: str | None) -> dict[str, Any]:
    return {
        column: hash_value(salt, value) if columns.get(column) is PiiTreatment.HASH else value
        for column, value in row.items()
        if columns.get(column) is not PiiTreatment.DROP
    }


def dropped(columns: Treatments) -> list[str]:
    return sorted(column for column, done in columns.items() if done is PiiTreatment.DROP)


def text_hints(columns: Treatments) -> dict[str, dict[str, Any]]:
    return {
        column: {"name": column, "data_type": HASHED_DLT_TYPE, "nullable": True}
        for column, done in columns.items()
        if done is PiiTreatment.HASH
    }


def plan_marker(tables: Mapping[str, Treatments]) -> str:
    """Names what a load was extracted under; built from the treatments only, never the salt."""
    plan = {
        table: {column: done.value for column, done in columns.items()}
        for table, columns in tables.items()
        if columns
    }
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
