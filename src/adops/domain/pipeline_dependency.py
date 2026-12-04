import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import yaml

from adops.domain.branch_environment import SchemaLayout, raw_schema_var
from adops.domain.pipeline import Pipeline, SyncStep
from adops.domain.transform import TransformStep

SourceTable = tuple[str, str]

_DBT_OUTPUT_DIRS = ("target", "dbt_packages", "logs")
_VAR_SCHEMA = re.compile(r"""\bvar\(\s*['"]""" + re.escape(raw_schema_var("")) + r"""(\w+)['"]""")
_LITERAL_SCHEMA = re.compile(re.escape(SchemaLayout().raw("")) + r"(\w+)")


@dataclass(frozen=True)
class RunGroup:
    """Pipelines run together by `adops run --all`; a cycle loads all members before building."""

    stems: tuple[str, ...]
    loads_first: bool


def synced_tables(pipeline: Pipeline) -> set[SourceTable]:
    return {
        (step.source, table.name)
        for step in pipeline.steps
        if isinstance(step, SyncStep)
        for table in step.tables
    }


def first_transform_index(pipeline: Pipeline) -> int | None:
    return next(
        (index for index, step in enumerate(pipeline.steps) if isinstance(step, TransformStep)),
        None,
    )


def dbt_source_reads(files: Mapping[str, bytes]) -> set[SourceTable]:
    """The (Source, table) pairs a dbt project's `sources:` read from adops raw schemas."""
    reads: set[SourceTable] = set()
    for path, content in files.items():
        if path.endswith((".yml", ".yaml")) and path.split("/")[0] not in _DBT_OUTPUT_DIRS:
            reads.update(_reads_in(content))
    return reads


def _reads_in(content: bytes) -> set[SourceTable]:
    try:
        document = yaml.safe_load(content)
    except yaml.YAMLError:
        return set()
    sources = document.get("sources") if isinstance(document, dict) else None
    if not isinstance(sources, list):
        return set()
    return {pair for entry in sources if isinstance(entry, dict) for pair in _entry_reads(entry)}


def _entry_reads(entry: dict[str, Any]) -> set[SourceTable]:
    source = _adops_source(entry.get("schema", entry.get("name")))
    tables = entry.get("tables")
    if source is None or not isinstance(tables, list):
        return set()
    return {
        (source, table.lower())
        for item in tables
        if isinstance(item, dict)
        and isinstance(table := item.get("identifier", item.get("name")), str)
    }


def _adops_source(schema: object) -> str | None:
    if not isinstance(schema, str):
        return None
    match = _VAR_SCHEMA.search(schema) or _LITERAL_SCHEMA.fullmatch(schema.strip())
    return match.group(1) if match else None


def run_all_order(
    pipelines: Mapping[str, Pipeline], reads: Mapping[str, set[SourceTable]]
) -> tuple[RunGroup, ...]:
    """Order Pipelines (keyed by file stem) so each runs after the Pipelines it reads from.

    `reads` maps a dbt project dir to its dbt_source_reads. Ties go to the smaller stem.
    """
    stems = sorted(pipelines)
    depends_on = {stem: _dependencies(stem, pipelines, reads) for stem in stems}
    components = _strongly_connected(stems, depends_on)
    component_of = {stem: index for index, members in enumerate(components) for stem in members}
    waiting = {
        index: {component_of[dep] for stem in members for dep in depends_on[stem]} - {index}
        for index, members in enumerate(components)
    }
    groups: list[RunGroup] = []
    while waiting:
        ready = min(
            (index for index, deps in waiting.items() if not deps),
            key=lambda index: components[index][0],
        )
        del waiting[ready]
        for deps in waiting.values():
            deps.discard(ready)
        members = components[ready]
        groups.append(RunGroup(members, loads_first=len(members) > 1))
    return tuple(groups)


def _dependencies(
    stem: str, pipelines: Mapping[str, Pipeline], reads: Mapping[str, set[SourceTable]]
) -> set[str]:
    read = {
        pair
        for step in pipelines[stem].steps
        if isinstance(step, TransformStep)
        for pair in reads.get(step.project, set())
    }
    return {
        other
        for other, pipeline in pipelines.items()
        if other != stem and read & _lowered(synced_tables(pipeline))
    }


def _lowered(pairs: Iterable[SourceTable]) -> set[SourceTable]:
    return {(source, table.lower()) for source, table in pairs}


def _strongly_connected(
    stems: list[str], depends_on: Mapping[str, set[str]]
) -> list[tuple[str, ...]]:
    index_of: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[tuple[str, ...]] = []

    def visit(stem: str) -> None:
        index_of[stem] = low[stem] = len(index_of)
        stack.append(stem)
        on_stack.add(stem)
        for dep in sorted(depends_on[stem]):
            if dep not in index_of:
                visit(dep)
                low[stem] = min(low[stem], low[dep])
            elif dep in on_stack:
                low[stem] = min(low[stem], index_of[dep])
        if low[stem] == index_of[stem]:
            members: list[str] = []
            while not members or members[-1] != stem:
                members.append(stack.pop())
                on_stack.discard(members[-1])
            components.append(tuple(sorted(members)))

    for stem in stems:
        if stem not in index_of:
            visit(stem)
    return components
