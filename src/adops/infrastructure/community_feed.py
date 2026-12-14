"""Reads a Community Source's streams through its pinned connector, for DltSync to load.

preflight installs a missing connector (the one place a run installs, so a first run needs
PyPI), checks the connection and turns the discovered catalog into Source facts; load_resource
then reads one stream as a Full Refresh dlt resource that counts the records it reads.
"""

from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import dlt
from dlt.common.normalizers.naming.snake_case import NamingConvention

from adops.application.ports import (
    ConnectorNotInstalledError,
    ResolvedCommunitySource,
    SourceUnreachable,
)
from adops.domain.checks import SourceFacts
from adops.domain.pipeline import SyncStep, SyncTable
from adops.infrastructure.airbyte_connector import (
    CHECK_LIMIT_SECONDS,
    ConnectorInstall,
    ConnectorProgram,
    ConnectorRunError,
    ProcessRunner,
    popen_runner,
)
from adops.infrastructure.mongo_feed import VARIANT_SUFFIX

NAMING = NamingConvention()
JSON_SCHEMA_TYPES = {
    "string": "text",
    "integer": "bigint",
    "number": "double",
    "boolean": "bool",
    "object": "json",
    "array": "json",
}
STRING_FORMATS = {"date-time": "timestamp", "date": "date"}
# A JSON column holds any value as it came, so an untyped or many-typed property never splits.
ANY_TYPE = "json"
NOT_IN_CATALOG = SourceFacts(table_exists=False, columns=frozenset(), pii_supported=False)


def column_type(schema: Mapping[str, Any]) -> str:
    """The Warehouse type of one JSON Schema property; `["null", T]` is read as T."""
    declared = schema.get("type")
    types = [declared] if isinstance(declared, str) else list(declared or ())
    named = [kind for kind in types if kind != "null"]
    if len(named) != 1 or named[0] not in JSON_SCHEMA_TYPES:
        return ANY_TYPE
    if named[0] == "string":
        return STRING_FORMATS.get(str(schema.get("format")), "text")
    return JSON_SCHEMA_TYPES[named[0]]


def _properties(stream: Mapping[str, Any]) -> Mapping[str, Mapping[str, Any]]:
    properties = (stream.get("json_schema") or {}).get("properties") or {}
    return {name: value for name, value in properties.items() if isinstance(value, Mapping)}


def stream_facts(stream: Mapping[str, Any]) -> SourceFacts:
    """Names as dlt loads them; nothing counts rows, so row_count stays unmeasured."""
    types = {
        NAMING.normalize_identifier(name): column_type(schema)
        for name, schema in _properties(stream).items()
    }
    return SourceFacts(
        table_exists=True, columns=frozenset(types), column_types=types, pii_supported=False
    )


def column_hints(stream: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    return {
        name: {"data_type": column_type(schema)} for name, schema in _properties(stream).items()
    }


class CountedRead:
    """One stream's records as a replaced dlt table; `records` counts what was read."""

    def __init__(
        self,
        program: ConnectorProgram,
        stream: Mapping[str, Any],
        table: str,
        primary_key: str,
    ) -> None:
        self._program = program
        self._stream = stream
        self._table = table
        self._primary_key = NAMING.normalize_identifier(primary_key)
        self.records = 0

    def resource(self, loaded_types: Mapping[str, str]) -> Any:
        """`loaded_types` are dlt's types of this table's loaded columns, by dlt column name.

        A column whose type changed since it was loaded goes into its own variant column
        (`amount__v_text`), so the old column is never rewritten. The primary key never does:
        an empty key column would fail primary_key_not_null on every later run.
        """
        variants = _variants(self._stream, loaded_types, self._primary_key)
        hints = column_hints(self._stream)
        for name, variant in variants.items():
            hints[variant] = hints.pop(name)
        return dlt.resource(
            self._read(variants),
            name=self._table,
            table_name=self._table,
            columns=hints,
            write_disposition="replace",
            max_table_nesting=0,
        )

    def _read(self, variants: Mapping[str, str]) -> Iterator[dict[str, Any]]:
        for record in self._program.read(self._stream):
            self.records += 1
            yield {variants.get(name, name): value for name, value in record.items()}


def _variants(
    stream: Mapping[str, Any], loaded_types: Mapping[str, str], primary_key: str
) -> dict[str, str]:
    variants = {}
    for name, schema in _properties(stream).items():
        column, kind = NAMING.normalize_identifier(name), column_type(schema)
        if column != primary_key and loaded_types.get(column, kind) != kind:
            variants[name] = column + VARIANT_SUFFIX.format(type=kind)
    return variants


class CommunityFeed:
    def __init__(
        self,
        project_dir: Path,
        runner: ProcessRunner = popen_runner,
        check_limit: float = CHECK_LIMIT_SECONDS,
    ) -> None:
        self._project_dir = project_dir
        self._runner = runner
        self._check_limit = check_limit
        self._catalogs: dict[str, Mapping[str, Mapping[str, Any]]] = {}

    def preflight(self, step: SyncStep, source: ResolvedCommunitySource) -> dict[str, SourceFacts]:
        install = ConnectorInstall(self._project_dir, source, self._runner)
        program = ConnectorProgram(install, self._runner, check_limit=self._check_limit)
        install.install()
        try:
            status = _check(program)
        except ConnectorNotInstalledError:
            # Another version's install may prune this one, unused for 30 days, right after the
            # install above found it in place.
            install.install()
            status = _check(program)
        if status != "SUCCEEDED":
            raise SourceUnreachable(step.tables[0].name)
        streams = {stream["name"]: stream for stream in program.discover()["streams"]}
        self._catalogs[step.name] = streams
        return {
            table.name: stream_facts(streams[table.name])
            if table.name in streams
            else NOT_IN_CATALOG
            for table in step.tables
        }

    def read(
        self, step: SyncStep, table: SyncTable, source: ResolvedCommunitySource
    ) -> CountedRead:
        """The stream preflight found for this table; a Step preflight never saw has none."""
        install = ConnectorInstall(self._project_dir, source, self._runner)
        stream = self._catalogs[step.name][table.name]
        program = ConnectorProgram(install, self._runner)
        return CountedRead(program, stream, table.name, table.primary_key)


def _check(program: ConnectorProgram) -> str | None:
    """A check that times out or errors reads as a down Source, as test-connection does."""
    try:
        return program.check()
    except ConnectorRunError:
        return None
