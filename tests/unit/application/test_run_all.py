from dataclasses import dataclass, field

import pytest
from fakes import FakeEnvironmentWarehouse, FakeLocks, FakeProjectFiles, FakeTelemetry
from run_lifecycle_fakes import FakeProjectSource, run_context

from adops.application import run_lifecycle
from adops.application.ports import RunResult, RunTelemetry, StepReport, StepStatus
from adops.application.run_all import run_all
from adops.application.run_lifecycle import run_and_record
from adops.application.run_pipeline import Segment
from adops.domain.errors import PipelineValidationError

Part = tuple[str, Segment]


def sync_pipeline(name: str, source: str = "shop", table: str = "customers") -> str:
    return f"""
name: {name}
steps:
  - name: sync_{table}
    source: {source}
    tables:
      - {{name: {table}, mode: full_refresh, primary_key: id}}
"""


TRANSFORM = """
  - name: build
    type: transform
    project: dbt
"""

TRANSFORM_FIRST = """
name: events_sync
steps:
  - name: build_first
    type: transform
    project: dbt
  - name: sync_events
    source: shop
    tables:
      - {name: events, mode: full_refresh, primary_key: id}
"""


def dbt_reading(*tables: tuple[str, str]) -> FakeProjectFiles:
    """One dbt project whose sources read the given (Source, table) raw tables."""
    sources = "sources:\n" + "".join(
        f"  - name: raw_{source}\n"
        f"    schema: \"{{{{ var('adops_raw_schema_{source}', 'raw_{source}') }}}}\"\n"
        f"    tables:\n      - name: {table}\n"
        for source, table in tables
    )
    return FakeProjectFiles({"dbt": {"models/sources.yml": sources.encode()}})


def cycle_source(events: str | None = None) -> FakeProjectSource:
    """events_sync and shop_sync share one dbt project that reads both their tables."""
    return FakeProjectSource(
        pipelines={
            "events_sync": events or sync_pipeline("events_sync", table="events") + TRANSFORM,
            "shop_sync": sync_pipeline("shop_sync") + TRANSFORM,
            "z_crm": sync_pipeline("z_crm", "crm", "contacts"),
        }
    )


CYCLE_FILES = (("shop", "events"), ("shop", "customers"))


@dataclass
class Runs:
    """Stands in for one run part: fails the stems or (stem, Segment) parts in `failing`."""

    failing: set[object] = field(default_factory=set)
    calls: list[Part] = field(default_factory=list)
    reported: list[RunResult] = field(default_factory=list)

    def __call__(self, stem: str, segment: Segment) -> RunResult:
        self.calls.append((stem, segment))
        failed = stem in self.failing or (stem, segment) in self.failing
        status = StepStatus.FAILED if failed else StepStatus.PASSED
        return RunResult(stem, "dev", (StepReport("sync", status),))

    def report(self, result: RunResult) -> None:
        self.reported.append(result)


@pytest.fixture
def runs() -> Runs:
    return Runs()


def test_without_dependencies_every_pipeline_runs_whole_in_name_order(runs):
    source = FakeProjectSource(
        pipelines={name: sync_pipeline(name) for name in ("c_pipe", "a_pipe", "b_pipe")}
    )

    assert run_all(source, FakeProjectFiles(), runs, runs.report)
    assert runs.calls == [
        ("a_pipe", Segment.WHOLE),
        ("b_pipe", Segment.WHOLE),
        ("c_pipe", Segment.WHOLE),
    ]
    assert [result.pipeline for result in runs.reported] == ["a_pipe", "b_pipe", "c_pipe"]


def test_a_pipeline_runs_after_the_ones_whose_tables_it_reads_with_name_order_breaking_ties(runs):
    source = FakeProjectSource(
        pipelines={
            "a_pipe": sync_pipeline("a_pipe") + TRANSFORM,
            "b_pipe": sync_pipeline("b_pipe", table="orders"),
            "c_pipe": sync_pipeline("c_pipe", "crm", "contacts"),
        }
    )

    assert run_all(source, dbt_reading(("crm", "contacts")), runs, runs.report)
    assert runs.calls == [
        ("b_pipe", Segment.WHOLE),
        ("c_pipe", Segment.WHOLE),
        ("a_pipe", Segment.WHOLE),
    ]


def test_a_cycle_loads_every_member_before_any_member_builds(runs):
    assert run_all(cycle_source(), dbt_reading(*CYCLE_FILES), runs, runs.report)
    assert runs.calls == [
        ("events_sync", Segment.LOADS),
        ("shop_sync", Segment.LOADS),
        ("events_sync", Segment.BUILDS),
        ("shop_sync", Segment.BUILDS),
        ("z_crm", Segment.WHOLE),
    ]


def test_a_cycle_member_that_starts_with_its_transform_has_no_loads_part(runs):
    source = cycle_source(events=TRANSFORM_FIRST)

    assert run_all(source, dbt_reading(*CYCLE_FILES), runs, runs.report)
    assert runs.calls[:3] == [
        ("shop_sync", Segment.LOADS),
        ("events_sync", Segment.BUILDS),
        ("shop_sync", Segment.BUILDS),
    ]


def test_a_dbt_project_shared_by_pipelines_is_read_once(runs):
    files = dbt_reading(*CYCLE_FILES)

    run_all(cycle_source(), files, runs, runs.report)

    assert files.reads == ["dbt"]


def test_a_failed_loads_part_stops_before_any_builds_part(runs):
    runs.failing.add(("events_sync", Segment.LOADS))

    assert not run_all(cycle_source(), dbt_reading(*CYCLE_FILES), runs, runs.report)
    assert runs.calls == [("events_sync", Segment.LOADS)]
    assert [result.succeeded for result in runs.reported] == [False]


def test_the_first_failed_pipeline_stops_the_rest_after_reporting_every_result(runs):
    source = FakeProjectSource(
        pipelines={name: sync_pipeline(name) for name in ("a_pipe", "b_pipe", "c_pipe")}
    )
    runs.failing.add("b_pipe")

    assert not run_all(source, FakeProjectFiles(), runs, runs.report)
    assert runs.calls == [("a_pipe", Segment.WHOLE), ("b_pipe", Segment.WHOLE)]
    assert [(r.pipeline, r.succeeded) for r in runs.reported] == [
        ("a_pipe", True),
        ("b_pipe", False),
    ]


def test_an_invalid_pipeline_file_is_refused_with_its_path_before_any_runs(runs):
    source = FakeProjectSource(
        pipelines={"a_pipe": sync_pipeline("a_pipe"), "b_pipe": "name: b_pipe\nsteps: []\n"}
    )

    with pytest.raises(PipelineValidationError) as refused:
        run_all(source, FakeProjectFiles(), runs, runs.report)

    assert refused.value.problems
    assert all(problem.startswith("pipelines/b_pipe.yaml: ") for problem in refused.value.problems)
    assert runs.calls == []


def test_each_run_part_builds_its_own_exporter(monkeypatch):
    def passing(_context, pipeline: str, *_: object, **__: object) -> RunResult:
        return RunResult(pipeline, "stage", (StepReport("sync", StepStatus.PASSED),))

    monkeypatch.setattr(run_lifecycle, "run_once", passing)
    built: list[FakeTelemetry] = []

    def telemetry_for(environment: str) -> RunTelemetry:
        built.append(FakeTelemetry())
        return built[-1]

    context = run_context(
        FakeEnvironmentWarehouse(locks=FakeLocks()),
        source=cycle_source(),
        telemetry_for=telemetry_for,
    )

    def run_one(stem: str, segment: Segment) -> RunResult:
        return run_and_record(context, stem, "stage", segment=segment)

    assert run_all(cycle_source(), dbt_reading(*CYCLE_FILES), run_one, lambda _: None)
    assert len(built) == 5
    assert all(telemetry.shutdowns for telemetry in built)
