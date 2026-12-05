from collections.abc import Callable

from adops.application.ports import ProjectFiles, ProjectSource, RunResult
from adops.application.run_pipeline import Segment
from adops.domain.errors import PipelineValidationError
from adops.domain.loader import load_pipeline
from adops.domain.pipeline import Pipeline
from adops.domain.pipeline_dependency import (
    RunGroup,
    SourceTable,
    dbt_source_reads,
    first_transform_index,
    run_all_order,
)
from adops.domain.transform import TransformStep

RunPart = Callable[[str, Segment], RunResult]


def run_all(
    source: ProjectSource,
    files: ProjectFiles,
    run_one: RunPart,
    report: Callable[[RunResult], None],
) -> bool:
    """Run every Pipeline after the Pipelines whose tables it reads; stop at the first failure.

    Every Pipeline file is checked before any runs. A cycle loads every member before any member
    builds, each part its own run. `report` gets each result as it finishes. True when every
    run passed.
    """
    pipelines = {stem: _load(source, stem) for stem in source.pipeline_stems()}
    for group in run_all_order(pipelines, _dbt_reads(files, pipelines)):
        for stem, segment in _parts(group, pipelines):
            result = run_one(stem, segment)
            report(result)
            if not result.succeeded:
                return False
    return True


def _load(source: ProjectSource, stem: str) -> Pipeline:
    try:
        return load_pipeline(source.pipeline_text(stem))
    except PipelineValidationError as error:
        raise PipelineValidationError(
            [f"pipelines/{stem}.yaml: {problem}" for problem in error.problems]
        ) from None


def _dbt_reads(files: ProjectFiles, pipelines: dict[str, Pipeline]) -> dict[str, set[SourceTable]]:
    dbt_projects = {
        step.project
        for pipeline in pipelines.values()
        for step in pipeline.steps
        if isinstance(step, TransformStep)
    }
    return {name: dbt_source_reads(files.read_tree(name)) for name in sorted(dbt_projects)}


def _parts(group: RunGroup, pipelines: dict[str, Pipeline]) -> list[tuple[str, Segment]]:
    if not group.loads_first:
        return [(stem, Segment.WHOLE) for stem in group.stems]
    loads = [
        (stem, Segment.LOADS) for stem in group.stems if first_transform_index(pipelines[stem]) != 0
    ]
    return [*loads, *((stem, Segment.BUILDS) for stem in group.stems)]
