import pytest
from fakes import (
    REVERSE_SETTINGS,
    SOURCE_PASSWORD,
    FakeEnvironmentWarehouse,
    FakeLocks,
    FakeTelemetry,
    FixedClock,
)
from run_lifecycle_fakes import (
    FakeProjectSource,
    FakeRunLogWriter,
    KnownRunError,
    run_context,
)

from adops.application import run_lifecycle
from adops.application.environment_warehouse import Opener, SyncRewind
from adops.application.ports import (
    ProjectReadError,
    RunResult,
    RunTelemetry,
    StepReport,
    StepStatus,
)
from adops.application.run_lifecycle import run_and_record, run_environment_name
from adops.application.run_pipeline import Segment

RUN_ID = "run-1"
TIMEOUT = 2.5
NAME = "20260101T000000Z-shop_sync.log"


def passed(environment: str = "dev", run_id: str | None = None) -> RunResult:
    return RunResult(
        "shop_sync", environment, (StepReport("sync_shop", StepStatus.PASSED),), run_id=run_id
    )


def failed(error: str, environment: str = "dev") -> RunResult:
    step = StepReport("sync_shop", StepStatus.FAILED, error=error)
    return RunResult("shop_sync", environment, (step,))


class RunOnce:
    """Stands in for run_once: returns `result` or raises `error`, keeping each call."""

    def __init__(self, result: RunResult | None = None, error: Exception | None = None) -> None:
        self.result = result or passed()
        self.error = error
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def __call__(self, *args: object, **options: object) -> RunResult:
        self.calls.append((args, options))
        if self.error is not None:
            raise self.error
        return self.result


@pytest.fixture
def run_once(monkeypatch) -> RunOnce:
    stub = RunOnce()
    monkeypatch.setattr(run_lifecycle, "run_once", stub)
    return stub


@pytest.fixture
def writer() -> FakeRunLogWriter:
    return FakeRunLogWriter()


def context(
    writer: FakeRunLogWriter | None = None,
    *,
    source: FakeProjectSource | None = None,
    telemetry: RunTelemetry | None = None,
    clock: FixedClock | None = None,
    built: list[str] | None = None,
):
    def telemetry_for(environment: str) -> RunTelemetry | None:
        if built is not None:
            built.append(environment)
        return telemetry

    return run_context(
        FakeEnvironmentWarehouse(locks=FakeLocks()),
        source=source,
        clock=clock,
        run_log=writer,
        telemetry_for=telemetry_for,
        telemetry_timeout=TIMEOUT,
    )


def branch_source() -> FakeProjectSource:
    return FakeProjectSource(settings=REVERSE_SETTINGS)


# The Run Log: what the adapter prints, masked, under a safe name


def test_a_finished_run_writes_its_printed_lines_once(run_once, writer):
    clock = FixedClock()
    written: list[str] = []

    result = run_and_record(
        context(writer, clock=clock), "shop_sync", "dev", run_log_written=written.append
    )

    assert result is run_once.result
    assert writer.writes == [
        (
            "dev",
            "shop_sync",
            clock.moment,
            "step sync_shop: passed\nPipeline shop_sync passed in dev.\n",
        )
    ]
    assert written == [NAME]


def test_a_failed_run_writes_its_printed_lines_with_every_secret_value_masked(run_once, writer):
    run_once.result = failed(f"Step sync_shop: password {SOURCE_PASSWORD} rejected")
    source = FakeProjectSource(secrets=[SOURCE_PASSWORD])

    result = run_and_record(context(writer, source=source), "shop_sync", "dev")

    assert not result.succeeded
    [(_, _, _, text)] = writer.writes
    assert text == (
        "step sync_shop: failed\n"
        "  Step sync_shop: password *** rejected\n"
        "Pipeline shop_sync failed in dev.\n"
    )
    assert SOURCE_PASSWORD not in text


def test_the_run_log_is_named_by_the_result_not_the_request(run_once, writer):
    run_once.result = passed("br_feat")

    run_and_record(context(writer, source=branch_source()), "shop_sync", "stage", "feat")

    assert [write[:2] for write in writer.writes] == [("br_feat", "shop_sync")]


def test_a_known_error_writes_its_lines_and_is_raised_unchanged(run_once, writer):
    run_once.error = KnownRunError(f"password {SOURCE_PASSWORD} refused")
    source = FakeProjectSource(secrets=[SOURCE_PASSWORD])
    written: list[str] = []

    with pytest.raises(KnownRunError) as raised:
        run_and_record(
            context(writer, source=source), "shop_sync", "dev", run_log_written=written.append
        )

    assert raised.value is run_once.error
    assert [(env, pipeline, text) for env, pipeline, _, text in writer.writes] == [
        ("dev", "shop_sync", "error: password *** refused\n")
    ]
    assert written == [NAME]


def test_a_known_error_in_a_branch_run_is_logged_under_its_branch_environment(run_once, writer):
    run_once.error = KnownRunError("busy")

    with pytest.raises(KnownRunError):
        run_and_record(context(writer, source=branch_source()), "shop_sync", "stage", "feat")

    assert [write[:2] for write in writer.writes] == [("br_feat", "shop_sync")]


def test_an_unexpected_error_writes_no_run_log_and_is_raised_unchanged(run_once, writer):
    run_once.error = RuntimeError(f"password {SOURCE_PASSWORD}")
    written: list[str] = []

    with pytest.raises(RuntimeError) as raised:
        run_and_record(context(writer), "shop_sync", "dev", run_log_written=written.append)

    assert raised.value is run_once.error
    assert writer.writes == [] and written == []


@pytest.mark.parametrize(
    ("pipeline", "environment", "branch"),
    [("../x", "dev", None), ("shop_sync", "../x", None), ("Shop", "dev", None)],
)
def test_a_known_error_with_an_unsafe_name_writes_no_run_log(
    run_once, writer, pipeline, environment, branch
):
    run_once.error = KnownRunError("refused")

    with pytest.raises(KnownRunError):
        run_and_record(context(writer), pipeline, environment, branch)

    assert writer.writes == []


@pytest.mark.parametrize(
    "source",
    [
        FakeProjectSource(settings="environments: [dev\n"),
        FakeProjectSource(settings="environments:\n  dev: {}\n"),
    ],
    ids=["invalid yaml", "no stage"],
)
def test_a_branch_run_whose_environment_cannot_be_named_writes_no_run_log(run_once, writer, source):
    run_once.error = KnownRunError("refused")

    with pytest.raises(KnownRunError):
        run_and_record(context(writer, source=source), "shop_sync", "stage", "feat")

    assert writer.writes == []


def test_unreadable_settings_leave_a_branch_run_unnamed(run_once, writer):
    class NoSettings(FakeProjectSource):
        def settings_text(self) -> str:
            raise ProjectReadError("adops.yaml: file not found")

    run_once.error = ProjectReadError("adops.yaml: file not found")

    with pytest.raises(ProjectReadError):
        run_and_record(context(writer, source=NoSettings()), "shop_sync", "stage", "feat")

    assert writer.writes == []


def test_a_run_log_that_was_not_kept_reports_no_name(run_once):
    writer = FakeRunLogWriter(name=None)
    written: list[str] = []

    result = run_and_record(context(writer), "shop_sync", "dev", run_log_written=written.append)

    assert result is run_once.result
    assert len(writer.writes) == 1 and written == []


def test_a_run_log_write_failure_leaves_a_success_unchanged(run_once):
    writer = FakeRunLogWriter(fail_with=OSError("disk full"))
    written: list[str] = []

    result = run_and_record(context(writer), "shop_sync", "dev", run_log_written=written.append)

    assert result is run_once.result and written == []


@pytest.mark.parametrize(
    "writer", [FakeRunLogWriter(name=None), FakeRunLogWriter(fail_with=OSError())]
)
def test_a_run_log_problem_keeps_the_original_error(run_once, writer):
    run_once.error = KnownRunError("busy")

    with pytest.raises(KnownRunError) as raised:
        run_and_record(context(writer), "shop_sync", "dev")

    assert raised.value is run_once.error


def test_a_clock_failure_writes_nothing_and_leaves_the_result_unchanged(run_once, writer):
    class BrokenClock(FixedClock):
        def now(self):
            raise RuntimeError("clock")

    result = run_and_record(context(writer, clock=BrokenClock()), "shop_sync", "dev")

    assert result is run_once.result and writer.writes == []


def test_unreadable_secret_values_write_nothing_and_leave_the_result_unchanged(run_once, writer):
    class NoSecrets(FakeProjectSource):
        def secret_values(self) -> list[str]:
            raise OSError("unreadable")

    result = run_and_record(context(writer, source=NoSecrets()), "shop_sync", "dev")

    assert result is run_once.result and writer.writes == []


def test_without_a_run_log_writer_nothing_is_written_but_lines_are_still_exported(run_once):
    run_once.result = passed("stage", RUN_ID)
    telemetry = FakeTelemetry()
    written: list[str] = []

    run_and_record(
        context(None, telemetry=telemetry), "shop_sync", "stage", run_log_written=written.append
    )

    assert written == []
    assert [sent.lines for sent in telemetry.result_lines] == [
        ("step sync_shop: passed", "Pipeline shop_sync passed in stage.")
    ]


def test_without_a_run_log_writer_a_known_error_writes_nothing(run_once):
    run_once.error = KnownRunError("busy")
    source = FakeProjectSource(settings="environments: [dev\n")

    with pytest.raises(KnownRunError):
        run_and_record(context(None, source=source), "shop_sync", "stage", "feat")


def test_a_real_run_logs_what_its_adapter_prints_for_it(writer):
    locks = FakeLocks()
    ctx = run_context(FakeEnvironmentWarehouse(locks=locks), run_log=writer)

    result = run_and_record(ctx, "shop", "dev")

    assert result.succeeded
    [(environment, pipeline, _, text)] = writer.writes
    assert (environment, pipeline) == ("dev", result.pipeline)
    assert text == "".join(f"{line}\n" for line in ctx.result_lines(result))


# Telemetry: only stage and prod, lines only with a run_id, always shut down


@pytest.mark.parametrize(
    ("environment", "branch"), [("dev", None), ("qa", None), ("stage", "feat"), ("prod", "feat")]
)
def test_dev_other_and_branch_runs_build_no_exporter(run_once, writer, environment, branch):
    built: list[str] = []

    run_and_record(
        context(writer, source=branch_source(), built=built), "shop_sync", environment, branch
    )

    assert built == []
    assert run_once.calls[0][1]["telemetry"] is None


@pytest.mark.parametrize("environment", ["stage", "prod"])
def test_stage_and_prod_runs_build_their_exporter_and_hand_it_to_the_run(
    run_once, writer, environment
):
    telemetry, built = FakeTelemetry(), []

    run_and_record(context(writer, telemetry=telemetry, built=built), "shop_sync", environment)

    assert built == [environment]
    assert run_once.calls[0][1]["telemetry"] is telemetry


def test_a_recorded_run_exports_its_masked_lines_then_shuts_down_once(run_once, writer):
    run_once.result = passed("stage", RUN_ID)
    telemetry = FakeTelemetry()
    source = FakeProjectSource(secrets=[SOURCE_PASSWORD])

    run_and_record(context(writer, source=source, telemetry=telemetry), "shop_sync", "stage")

    assert [tuple(sent) for sent in telemetry.result_lines] == [
        (
            RUN_ID,
            "shop_sync",
            "stage",
            ("step sync_shop: passed", "Pipeline shop_sync passed in stage."),
            (SOURCE_PASSWORD,),
        )
    ]
    assert telemetry.calls == ["export_result_lines", "shutdown"]
    assert telemetry.shutdowns == [TIMEOUT]


def test_a_run_without_a_run_id_exports_no_lines_but_shuts_down_once(run_once, writer):
    run_once.result = passed("stage")
    telemetry = FakeTelemetry()

    run_and_record(context(writer, telemetry=telemetry), "shop_sync", "stage")

    assert telemetry.calls == ["shutdown"]


def test_a_failing_exporter_changes_nothing_and_still_shuts_down_once(run_once, writer):
    run_once.result = passed("stage", RUN_ID)
    telemetry = FakeTelemetry(fail_with=ConnectionError("collector down"))
    written: list[str] = []

    result = run_and_record(
        context(writer, telemetry=telemetry), "shop_sync", "stage", run_log_written=written.append
    )

    assert result is run_once.result and written == [NAME]
    assert telemetry.calls == ["export_result_lines", "shutdown"]


@pytest.mark.parametrize("error", [KnownRunError("busy"), RuntimeError("boom")])
def test_an_exception_shuts_the_exporter_down_once_and_is_raised_unchanged(run_once, writer, error):
    run_once.error = error
    telemetry = FakeTelemetry()

    with pytest.raises(type(error)) as raised:
        run_and_record(context(writer, telemetry=telemetry), "shop_sync", "stage")

    assert raised.value is error
    assert telemetry.calls == ["shutdown"] and telemetry.shutdowns == [TIMEOUT]


def test_an_exception_with_a_failing_shutdown_is_still_raised_unchanged(run_once, writer):
    run_once.error = RuntimeError("boom")
    telemetry = FakeTelemetry(fail_with=ConnectionError("collector down"))

    with pytest.raises(RuntimeError) as raised:
        run_and_record(context(writer, telemetry=telemetry), "shop_sync", "stage")

    assert raised.value is run_once.error and telemetry.calls == ["shutdown"]


def test_a_stage_run_without_an_exporter_records_its_run_log_only(run_once, writer):
    run_once.result = passed("stage", RUN_ID)

    run_and_record(context(writer, telemetry=None), "shop_sync", "stage")

    assert len(writer.writes) == 1


def test_the_fake_exporter_is_a_run_telemetry():
    assert isinstance(FakeTelemetry(), RunTelemetry)


# The per-run values reach the run unchanged


def test_every_per_run_value_reaches_the_run(run_once, writer):
    rewind = SyncRewind("orders", FixedClock().moment)
    ctx = context(writer)

    run_and_record(
        ctx,
        "shop_sync",
        "prod",
        changed=True,
        rewind=rewind,
        opener=Opener.ASSISTANT,
        segment=Segment.BUILDS,
        resume_from="build",
    )

    assert run_once.calls == [
        (
            (ctx, "shop_sync", "prod", None),
            {
                "changed": True,
                "telemetry": None,
                "resume_from": "build",
                "rewind": rewind,
                "opener": Opener.ASSISTANT,
                "segment": Segment.BUILDS,
            },
        )
    ]


# Naming a run's Environment


def test_a_named_environment_names_itself_when_plain():
    assert run_environment_name(FakeProjectSource(), "dev", None) == "dev"
    assert run_environment_name(FakeProjectSource(), "../x", None) is None


def test_a_branch_is_named_from_stage():
    assert run_environment_name(branch_source(), "dev", "feat") == "br_feat"
