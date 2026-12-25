import json
import os
import re
import shutil
import socket
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from inspect import signature
from pathlib import Path

import duckdb
import pytest
import yaml
from dagster import (
    DagsterInstance,
    DagsterRunStatus,
    Definitions,
    build_run_status_sensor_context,
    build_sensor_context,
    execute_job,
    instance_for_test,
)
from dagster._core.definitions.reconstruct import ReconstructableJob, ReconstructableRepository
from dagster._core.remote_representation.external_data import RepositorySnap
from dagster._core.test_utils import create_run_for_test
from dagster_shared.serdes import serialize_value
from fakes import FakeFreshnessStore, RecordingSync, healthy_load
from otel_support import InMemoryEndpoints, root_spans, secret_scan
from typer.testing import CliRunner

from adops.application import run_lifecycle
from adops.application.alerts import Alert, DiskAlert
from adops.application.environment_warehouse import Opener
from adops.application.heavy_reads import HEAVY_SLOT_WAIT
from adops.application.ports import (
    LOADED,
    LoadRecord,
    ResolvedDuckDb,
    ResolvedWarehouse,
    RunResult,
    SourceUnreachable,
    StepReport,
    StepStatus,
    WarehouseLocked,
)
from adops.application.run_pipeline import InOrderOrchestrator, run_pipeline
from adops.domain.deploy_rerun import settings_marker
from adops.domain.freshness import AlertedState
from adops.domain.heavy_read import HeavyFacts
from adops.domain.loader import load_project_settings
from adops.infrastructure import dagster_server, environment_warehouse
from adops.infrastructure.dagster_server import (
    DEAD_RUN_SENSOR,
    DEFAULT_DEAD_RUN_INTERVAL_SECONDS,
    DEFAULT_FRESHNESS_INTERVAL_SECONDS,
    DEFAULT_RUN_HISTORY_DAYS,
    HISTORY_PURGE_SENSOR,
    RELEASE_TAG,
    WORKER_LOST_SENSOR,
    build_server_definitions,
)
from adops.infrastructure.dbt_transform import profile_renderer
from adops.infrastructure.disk_space import DiskSpace
from adops.infrastructure.otel_export import OtlpRunTelemetry
from adops.infrastructure.run_liveness import ENVIRONMENT_TAG, LIVENESS_HELD, LIVENESS_TAG
from adops.infrastructure.warehouse_connections import duckdb_file
from adops.infrastructure.warehouse_lock import (
    DEFAULT_LOCK_TIMEOUT,
    warehouse_lock,
    warehouse_lock_file,
)
from adops.interface import cli, run_command, server
from adops.interface.server import (
    BAD_DEAD_RUN_INTERVAL,
    BAD_DISK_ALERT_PERCENT,
    BAD_FRESHNESS_INTERVAL,
    BAD_RUN_HISTORY_DAYS,
    DEAD_RUN_INTERVAL_VARIABLE,
    DISK_ALERT_PERCENT_VARIABLE,
    FRESHNESS_INTERVAL_VARIABLE,
    RUN_HISTORY_DAYS_VARIABLE,
    WAREHOUSE_BUSY,
    ServerConfigError,
    load_definitions,
)

runner = CliRunner()

SENTINEL = "s3cr3t-server-sentinel"
SCHEDULE = "schedule: daily at 06:00\n"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    result = runner.invoke(cli.app, ["init", "--no-git", "--demo", str(path)])
    assert result.exit_code == 0, result.output
    pipeline = path / "pipelines" / "shop_sync.yaml"
    pipeline.write_text(pipeline.read_text() + SCHEDULE)
    return path


def environ(project: Path, environment: str = "stage") -> dict[str, str]:
    return {"ADOPS_PROJECT": str(project), "ADOPS_ENVIRONMENT": environment}


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    calls: dict[str, object] = {}

    def capture(pipelines, time_zone, run, on_failure, *, release, warehouse_type, **freshness):
        calls.update(
            pipelines=pipelines,
            time_zone=time_zone,
            run=run,
            on_failure=on_failure,
            release=release,
            warehouse_type=warehouse_type,
            **freshness,
        )
        return Definitions()

    monkeypatch.setattr(server, "build_server_definitions", capture)
    return calls


@pytest.mark.parametrize("environment", ["dev", "feature-x", "Stage", None])
def test_only_stage_or_prod_may_be_served(project, environment):
    values = environ(project)
    if environment is None:
        del values["ADOPS_ENVIRONMENT"]
    else:
        values["ADOPS_ENVIRONMENT"] = environment

    with pytest.raises(ServerConfigError) as raised:
        load_definitions(values)

    message = str(raised.value)
    assert "ADOPS_ENVIRONMENT" in message
    assert "stage or prod" in message
    if environment is not None:
        assert environment not in message


def test_an_environment_missing_from_adops_yaml_is_refused(project):
    settings = yaml.safe_load((project / "adops.yaml").read_text())
    del settings["environments"]["prod"]
    (project / "adops.yaml").write_text(yaml.safe_dump(settings))

    with pytest.raises(ServerConfigError, match=r"^ADOPS_ENVIRONMENT: .* not in adops\.yaml$"):
        load_definitions(environ(project, "prod"))


def test_an_invalid_project_lists_only_sanitized_problems(project):
    (project / "pipelines" / "broken.yaml").write_text(
        f"name: broken\nsteps:\n  - name: s\n    source: {SENTINEL}\n    tables: 7\n"
    )

    with pytest.raises(ServerConfigError) as raised:
        load_definitions(environ(project))

    lines = str(raised.value).splitlines()
    assert lines
    assert all(re.match(r"^pipelines/broken\.yaml: \S", line) for line in lines)
    assert SENTINEL not in str(raised.value)


def test_each_pipeline_becomes_a_job_and_its_schedule_runs_in_the_project_time_zone(project):
    (project / "adops.yaml").write_text(
        (project / "adops.yaml").read_text() + "timezone: Europe/Berlin\n"
    )

    definitions = load_definitions(environ(project))

    assert definitions.get_job_def("shop_sync").name == "shop_sync"
    [schedule] = definitions.schedules or []
    assert schedule.name == "shop_sync_schedule"
    assert schedule.cron_schedule == "0 6 * * *"
    assert schedule.execution_timezone == "Europe/Berlin"


def test_a_pipeline_without_a_schedule_gets_a_job_but_no_schedule(project, captured):
    pipeline = project / "pipelines" / "shop_sync.yaml"
    pipeline.write_text(pipeline.read_text().replace(SCHEDULE, ""))

    load_definitions(environ(project))

    assert captured["pipelines"] == [("shop_sync", "shop_sync", None)]
    assert captured["time_zone"] == "UTC"


def test_jobs_are_named_by_file_and_tagged_by_the_pipeline_name(project, captured):
    pipeline = project / "pipelines" / "shop_sync.yaml"
    pipeline.rename(project / "pipelines" / "nightly.yaml")

    load_definitions(environ(project))

    [(job, name, _)] = captured["pipelines"]
    assert (job, name) == ("nightly", "shop_sync")


def test_the_served_environments_warehouse_type_is_passed(project, captured):
    load_definitions(environ(project))

    settings = yaml.safe_load((project / "adops.yaml").read_text())
    assert captured["warehouse_type"] == settings["environments"]["stage"]["warehouse"]["type"]


def test_the_project_defaults_to_the_working_directory(project, captured, monkeypatch):
    monkeypatch.chdir(project)

    load_definitions({"ADOPS_ENVIRONMENT": "stage"})

    [(name, _, schedule)] = captured["pipelines"]
    assert (name, schedule.cron) == ("shop_sync", "0 6 * * *")


def test_runs_go_through_run_and_record_as_the_server_without_a_run_log(
    project, captured, monkeypatch
):
    calls = []
    passed = RunResult("shop_sync", "stage", (StepReport("sync_shop", StepStatus.PASSED),))

    def run_and_record(context, pipeline, environment, branch, **options):
        calls.append((context, pipeline, environment, branch, options))
        return passed

    monkeypatch.setattr(server, "run_and_record", run_and_record)
    load_definitions(environ(project))

    assert captured["run"]("shop_sync", None) is passed
    assert captured["run"]("shop_sync", "sync_shop") is passed
    [(context, pipeline, environment, branch, first), (_, _, _, _, second)] = calls
    assert (pipeline, environment, branch) == ("shop_sync", "stage", None)
    assert first == {"opener": Opener.SERVER, "resume_from": None}
    assert second == {"opener": Opener.SERVER, "resume_from": "sync_shop"}
    assert isinstance(context.orchestrator, InOrderOrchestrator)
    assert context.run_log is None
    assert context.lock_timeout == DEFAULT_LOCK_TIMEOUT


@pytest.fixture
def secrets_set(monkeypatch):
    monkeypatch.setenv("WAREHOUSE_PASSWORD", SENTINEL)
    monkeypatch.setenv("SHOP_PASSWORD", SENTINEL)


@pytest.mark.usefixtures("secrets_set")
def test_a_scheduled_run_holds_the_environments_warehouse_lock(
    project, captured, locks, monkeypatch
):
    passed = RunResult("shop_sync", "stage", (StepReport("sync_shop", StepStatus.PASSED),))

    def run_pipeline(*_, **__):
        locks.mark("work")
        return passed

    monkeypatch.setattr(run_lifecycle, "run_pipeline", run_pipeline)
    load_definitions(environ(project))

    assert captured["run"]("shop_sync", None) is passed
    assert captured["run"]("shop_sync", None) is passed
    assert locks.events == [("enter", "stage"), ("work",), ("exit", "stage")] * 2
    assert locks.timeouts == [DEFAULT_LOCK_TIMEOUT] * 2


@pytest.mark.usefixtures("secrets_set")
@pytest.mark.usefixtures("locks")
def test_a_scheduled_run_never_swaps_the_process_environment(project, captured, monkeypatch):
    (project / "dagster.yaml").write_text("")
    with (project / ".env").open("a") as env_file:
        env_file.write("ONLY_IN_DOTENV=from-dotenv\n")
    passed = RunResult("shop_sync", "stage", (StepReport("sync_shop", StepStatus.PASSED),))
    during: list[dict[str, str]] = []

    def run_pipeline(*_, **__):
        during.append(dict(os.environ))
        return passed

    monkeypatch.setattr(run_lifecycle, "run_pipeline", run_pipeline)
    load_definitions(environ(project))
    before = dict(os.environ)

    assert captured["run"]("shop_sync", None) is passed

    assert during == [before]
    assert dict(os.environ) == before
    assert "ONLY_IN_DOTENV" not in before and "DAGSTER_HOME" not in before


@pytest.mark.usefixtures("secrets_set")
def test_a_retry_resumes_from_its_step_and_writes_no_run_log(
    project, captured, warehouses, monkeypatch
):
    seen = []

    def record(pipeline_text, settings_text, *args, **options):
        named = signature(run_pipeline).bind(pipeline_text, settings_text, *args, **options)
        seen.append(named.arguments["resume_from"])
        return RunResult("shop_sync", "stage", (StepReport("sync_shop", StepStatus.PASSED),))

    monkeypatch.setattr(run_lifecycle, "run_pipeline", record)
    load_definitions(environ(project))

    assert captured["run"]("shop_sync", "sync_shop").succeeded

    assert seen == ["sync_shop"]
    assert [opener for _, _, opener in warehouses.calls] == [Opener.SERVER]
    assert warehouses.pieces.locks.timeouts == [DEFAULT_LOCK_TIMEOUT]
    assert not (project / ".adops" / "logs").exists()


@pytest.mark.usefixtures("secrets_set")
def test_a_scheduled_run_opens_as_the_server_with_a_persons_secrets_and_dbt(
    project, captured, monkeypatch
):
    use_duckdb_stage(project)
    with (project / ".env").open("a") as env_file:
        env_file.write("PROD_ONLY_TOKEN=other-environment\n")
    real_opening = run_command.build_environment_warehouse
    openers: list[Opener] = []

    def opening(*args, **options):
        opened = real_opening(*args, **options)
        openers.append(opened.opener)
        return opened

    seen = []

    def record(pipeline_text, settings_text, *args, **options):
        named = signature(run_pipeline).bind(pipeline_text, settings_text, *args, **options)
        seen.append(named.arguments)
        return RunResult("shop_sync", "stage", (StepReport("sync_shop", StepStatus.PASSED),))

    monkeypatch.setattr(run_command, "build_environment_warehouse", opening)
    monkeypatch.setattr(run_lifecycle, "run_pipeline", record)
    load_definitions(environ(project))

    assert captured["run"]("shop_sync", None).succeeded

    assert openers == [Opener.SERVER]
    [arguments] = seen
    assert arguments["env"]["PROD_ONLY_TOKEN"] == "other-environment"
    assert arguments["transform"].render_profile is profile_renderer("duckdb")


@pytest.mark.usefixtures("secrets_set")
def test_a_lock_timeout_fails_once_without_retry_and_alerts(project, locks, monkeypatch):
    locks.error = WarehouseLocked("stage", 30 * 60)
    failures: list[RunResult] = []
    monkeypatch.setattr(server, "print_failure", failures.append)
    job = load_definitions(environ(project)).get_job_def("shop_sync")

    outcome = job.execute_in_process(raise_on_error=False)

    assert not outcome.success
    [failure] = failures
    assert failure.steps[0].status is StepStatus.FAILED
    assert failure.steps[0].error == (
        "Another run is using the stage Warehouse; gave up after 30 minutes."
    )
    assert not failure.retryable
    assert SENTINEL not in failure.steps[0].error


def test_a_missing_secret_becomes_the_failed_result_adops_run_prints(
    project, captured, monkeypatch
):
    monkeypatch.delenv("WAREHOUSE_PASSWORD", raising=False)
    monkeypatch.delenv("SHOP_PASSWORD", raising=False)
    cli_result = runner.invoke(
        cli.app, ["run", "shop_sync", "--env", "stage", "--project", str(project)]
    )
    assert cli_result.exit_code == 1
    load_definitions(environ(project))

    result = captured["run"]("shop_sync", None)

    assert result.steps[0].error == cli_result.output.strip()
    assert "WAREHOUSE_PASSWORD" in result.steps[0].error


def test_an_unexpected_error_keeps_only_its_type_name(project, captured, monkeypatch):
    def explode(*_, **__):
        raise RuntimeError(f"postgres://u:{SENTINEL}@h")

    monkeypatch.setattr(server, "run_and_record", explode)
    load_definitions(environ(project))

    result = captured["run"]("shop_sync", None)

    assert result.steps[0].error == "RuntimeError"
    assert not result.succeeded
    assert not result.retryable
    assert [(step.name, step.status) for step in result.steps] == [("sync_shop", StepStatus.FAILED)]


def test_a_failed_run_reaches_on_failure_from_the_dagster_job(project, monkeypatch):
    def explode(*_, **__):
        raise RuntimeError(SENTINEL)

    failures: list[RunResult] = []
    monkeypatch.setattr(server, "run_and_record", explode)
    monkeypatch.setattr(server, "print_failure", failures.append)
    job = load_definitions(environ(project)).get_job_def("shop_sync")

    outcome = job.execute_in_process(raise_on_error=False)

    assert not outcome.success
    [failure] = failures
    assert (failure.pipeline, failure.environment) == ("shop_sync", "stage")
    assert failure.steps[0].error == "RuntimeError"


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        (
            StepReport("sync_shop", StepStatus.FAILED, error="MissingSecret: X"),
            "Step sync_shop: MissingSecret: X",
        ),
        (StepReport("sync_shop", StepStatus.CHECK_FAILED), "Step sync_shop: check_failed"),
    ],
)
def test_print_failure_writes_one_summary_line(capsys, report, expected):
    passed = StepReport("first", StepStatus.PASSED)

    server.print_failure(RunResult("shop_sync", "stage", (passed, report)))

    assert capsys.readouterr().err == (
        f"Pipeline shop_sync failed in Environment stage: {expected}\n"
    )


def test_defs_is_built_on_access_from_the_process_environment(project, monkeypatch):
    monkeypatch.setenv("ADOPS_PROJECT", str(project))
    monkeypatch.setenv("ADOPS_ENVIRONMENT", "stage")

    assert isinstance(server.defs, Definitions)


def test_other_missing_attributes_still_raise():
    with pytest.raises(AttributeError, match="nope"):
        server.nope  # noqa: B018


WEBHOOK_VARIABLE = "ALERT_WEBHOOK_URL"
TOKEN_PATH = "/services/SENTINEL_TOKEN"


@pytest.fixture
def alerting(project: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv(WEBHOOK_VARIABLE, raising=False)
    assert f"alert_webhook_env: {WEBHOOK_VARIABLE}\n" in (project / "adops.yaml").read_text()

    def explode(*_, **__):
        raise RuntimeError(SENTINEL)

    monkeypatch.setattr(server, "run_and_record", explode)
    return project


def run_shop_sync(project: Path):
    job = load_definitions(environ(project)).get_job_def("shop_sync")
    return job.execute_in_process(raise_on_error=False)


def failure_outcome(outcome) -> tuple[bool, list[str | None]]:
    events = outcome.get_step_failure_events()
    return outcome.success, [event.event_specific_data.error.message for event in events]


def test_without_alert_webhook_env_alerts_are_off(project, capsys):
    settings = project / "adops.yaml"
    webhook_line = f"alert_webhook_env: {WEBHOOK_VARIABLE}\n"
    settings.write_text(settings.read_text().replace(webhook_line, ""))
    assert "alert_webhook_env" not in settings.read_text()
    load_definitions(environ(project))

    assert capsys.readouterr().out.count("alerts are off") == 1


@pytest.mark.parametrize("value", [None, ""])
def test_an_unset_or_empty_webhook_variable_means_alerts_are_off(alerting, capsys, value):
    if value is not None:
        (alerting / ".env").write_text(f"{WEBHOOK_VARIABLE}={value}\n")

    load_definitions(environ(alerting))

    assert capsys.readouterr().out.count("alerts are off") == 1


def test_a_set_webhook_variable_turns_alerts_on(alerting, capsys, monkeypatch, webhook):
    monkeypatch.setenv(WEBHOOK_VARIABLE, webhook.url())

    load_definitions(environ(alerting))

    assert "alerts are off" not in capsys.readouterr().out


def test_a_final_failure_posts_one_alert_read_at_failure_time(alerting, monkeypatch, webhook):
    job = load_definitions(environ(alerting)).get_job_def("shop_sync")
    monkeypatch.setenv(WEBHOOK_VARIABLE, webhook.url(TOKEN_PATH))

    outcome = job.execute_in_process(raise_on_error=False)

    assert not outcome.success
    [(path, _, body)] = webhook.requests
    assert path == TOKEN_PATH
    assert json.loads(body) == {
        "text": "Pipeline shop_sync failed in Environment stage at Step sync_shop: RuntimeError",
        "pipeline": "shop_sync",
        "environment": "stage",
        "step": "sync_shop",
        "message": "RuntimeError",
    }
    assert SENTINEL not in body.decode()
    run = outcome.dagster_run
    assert "SENTINEL_TOKEN" not in f"{run.run_config} {run.tags} {job.tags} {job.metadata}"


def test_a_failing_webhook_leaves_the_run_outcome_as_with_alerts_off(
    alerting, capfd, monkeypatch, webhook
):
    off = failure_outcome(run_shop_sync(alerting))
    webhook.status = 500
    monkeypatch.setenv(WEBHOOK_VARIABLE, webhook.url(TOKEN_PATH))

    failing = failure_outcome(run_shop_sync(alerting))

    assert failing == off
    assert len(webhook.requests) == 1
    err = capfd.readouterr().err
    assert "alert could not be sent (HTTPError)" in err
    assert "SENTINEL_TOKEN" not in err
    assert "127.0.0.1" not in err


def test_a_webhook_variable_emptied_after_load_sends_nothing(alerting, monkeypatch, webhook):
    monkeypatch.setenv(WEBHOOK_VARIABLE, webhook.url())
    job = load_definitions(environ(alerting)).get_job_def("shop_sync")
    monkeypatch.setenv(WEBHOOK_VARIABLE, "")

    assert not job.execute_in_process(raise_on_error=False).success
    assert webhook.requests == []


def lose_the_worker(definitions: Definitions, tmp_path: Path) -> None:
    """Fails a STARTED shop_sync run the way Dagster does when its process is killed."""
    home = tmp_path / "dagster_home"
    home.mkdir()
    with DagsterInstance.local_temp(str(home)) as instance:
        run = create_run_for_test(instance, job_name="shop_sync", status=DagsterRunStatus.STARTED)
        instance.report_run_failed(run, message="Run worker process exited unexpectedly.")
        failure = next(
            entry.dagster_event
            for entry in instance.all_logs(run.run_id)
            if entry.is_dagster_event and entry.dagster_event.event_type_value == "PIPELINE_FAILURE"
        )
        stored = instance.get_run_by_id(run.run_id)
        assert stored is not None
        sensor = definitions.get_repository_def().get_sensor_def(WORKER_LOST_SENSOR)
        sensor(
            build_run_status_sensor_context(
                sensor_name=WORKER_LOST_SENSOR,
                dagster_event=failure,
                dagster_instance=instance,
                dagster_run=stored,
            ).for_run_failure()
        )


def test_a_run_whose_process_stopped_posts_one_alert(alerting, monkeypatch, webhook, tmp_path):
    definitions = load_definitions(environ(alerting))
    monkeypatch.setenv(WEBHOOK_VARIABLE, webhook.url(TOKEN_PATH))

    lose_the_worker(definitions, tmp_path)

    [(path, _, body)] = webhook.requests
    assert path == TOKEN_PATH
    assert json.loads(body) == {
        "text": "Pipeline shop_sync failed in Environment stage at Step unknown: "
        "the run's process stopped before the run finished",
        "pipeline": "shop_sync",
        "environment": "stage",
        "step": "unknown",
        "message": "the run's process stopped before the run finished",
    }


def test_a_run_whose_process_stopped_sends_nothing_with_alerts_off(alerting, webhook, tmp_path):
    lose_the_worker(load_definitions(environ(alerting)), tmp_path)

    assert webhook.requests == []


def test_a_failing_worker_lost_alert_prints_only_its_type(
    alerting, capfd, monkeypatch, webhook, tmp_path
):
    webhook.status = 500
    monkeypatch.setenv(WEBHOOK_VARIABLE, webhook.url(TOKEN_PATH))

    lose_the_worker(load_definitions(environ(alerting)), tmp_path)

    err = capfd.readouterr().err
    assert "alert could not be sent (HTTPError)" in err
    assert "SENTINEL_TOKEN" not in err


def kill_a_cli_run(definitions: Definitions, tmp_path: Path, environment: str) -> str | None:
    """Ticks the Dead Run Sensor over a STARTED CLI run on SQLite, where no lock can be held."""
    home = tmp_path / "dagster_home"
    home.mkdir()
    with DagsterInstance.local_temp(str(home)) as instance:
        tags = {LIVENESS_TAG: LIVENESS_HELD, ENVIRONMENT_TAG: environment}
        create_run_for_test(
            instance, job_name="shop_sync", status=DagsterRunStatus.STARTED, tags=tags
        )
        sensor = definitions.get_repository_def().get_sensor_def(DEAD_RUN_SENSOR)
        return sensor.evaluate_tick(build_sensor_context(instance=instance)).skip_message


@pytest.fixture
def dead_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    @contextmanager
    def probe(instance: DagsterInstance, run_id: str) -> Iterator[bool]:
        yield True

    monkeypatch.setattr(dagster_server, "probe_run", probe)


@pytest.mark.usefixtures("dead_probe")
def test_a_dead_cli_run_posts_one_alert_naming_its_own_environment(
    alerting, monkeypatch, webhook, tmp_path
):
    definitions = load_definitions(environ(alerting, "stage"))
    monkeypatch.setenv(WEBHOOK_VARIABLE, webhook.url(TOKEN_PATH))

    kill_a_cli_run(definitions, tmp_path, "prod")

    [(path, _, body)] = webhook.requests
    assert path == TOKEN_PATH
    assert json.loads(body) == {
        "text": "Pipeline shop_sync in Environment prod: "
        "a run whose process stopped was marked failed",
        "pipeline": "shop_sync",
        "environment": "prod",
        "message": "a run whose process stopped was marked failed",
    }


@pytest.mark.usefixtures("dead_probe")
def test_a_dead_cli_run_sends_nothing_with_alerts_off(alerting, webhook, tmp_path):
    message = kill_a_cli_run(load_definitions(environ(alerting)), tmp_path, "stage")

    assert webhook.requests == []
    assert message == "Pipeline shop_sync: a run whose process stopped was marked failed"


@pytest.mark.usefixtures("dead_probe")
def test_a_failing_dead_run_alert_prints_only_its_type(
    alerting, capfd, monkeypatch, webhook, tmp_path
):
    webhook.status = 500
    monkeypatch.setenv(WEBHOOK_VARIABLE, webhook.url(TOKEN_PATH))

    kill_a_cli_run(load_definitions(environ(alerting)), tmp_path, "stage")

    err = capfd.readouterr().err
    assert "alert could not be sent (HTTPError)" in err
    assert "SENTINEL_TOKEN" not in err
    assert "127.0.0.1" not in err


def test_without_a_webhook_setting_a_dead_cli_run_sends_nothing(project, webhook, tmp_path):
    settings = project / "adops.yaml"
    settings.write_text(
        settings.read_text().replace(f"alert_webhook_env: {WEBHOOK_VARIABLE}\n", "")
    )

    kill_a_cli_run(load_definitions(environ(project)), tmp_path, "stage")

    assert webhook.requests == []


ACCEPTED_RECORD = "pipeline: shop_sync\ntable: orders\nchanges: [customer_id dropped]\n"
RELEASE_MARKER = re.compile(r"^# release (\w+)$", re.MULTILINE)


def make_release(project: Path, releases: Path, name: str) -> Path:
    folder = releases / name
    shutil.copytree(project, folder, symlinks=True)
    for relative in ("adops.yaml", "pipelines/shop_sync.yaml"):
        path = folder / relative
        path.write_text(f"{path.read_text()}# release {name}\n")
    (folder / ".env").write_text(
        f"RELEASE_MARKER={name}\nWAREHOUSE_PASSWORD={SENTINEL}\nSHOP_PASSWORD={SENTINEL}\n"
    )
    (folder / "pipelines" / "accepted").mkdir()
    (folder / "pipelines" / "accepted" / f"from_{name}.yaml").write_text(ACCEPTED_RECORD)
    (folder / "dbt" / "release.txt").write_text(name)
    return folder.resolve()


def switch_current(server_dir: Path, release: str) -> None:
    (server_dir / "current.new").symlink_to(Path("releases") / release)
    os.replace(server_dir / "current.new", server_dir / "current")


class ReleaseServer:
    """A Server folder with releases/A and releases/B and a relative 'current' link to A."""

    def __init__(self, project: Path) -> None:
        self.dir = project.parent / "server"
        releases = self.dir / "releases"
        self.folders = {name: make_release(project, releases, name) for name in "AB"}
        switch_current(self.dir, "A")
        self.reads: list[dict[str, object]] = []
        self.resumes: list[str | None] = []
        self.backfill_tables: list[str | None] = []
        self.heavy_slots: list[object] = []
        self.free_spaces: list[object] = []
        self.baselines_are_history: list[bool] = []
        self.switch_to: str | None = None
        self.failed_step = "sync_shop"

    def record(
        self,
        pipeline_text,
        settings_text,
        *args,
        records,
        deploy,
        load_history,
        telemetry,
        resume_from,
        segment,
        load_baseline,
        backfill_table,
        heavy_slot,
        free_space,
        on_unapproved_reads,
    ) -> RunResult:
        self.heavy_slots.append(heavy_slot)
        self.free_spaces.append(free_space)
        self.resumes.append(resume_from)
        self.backfill_tables.append(backfill_table)
        self.baselines_are_history.append(load_baseline is load_history)
        named = signature(run_pipeline).bind(pipeline_text, settings_text, *args)
        env = named.arguments["env"]
        transform = named.arguments["transform"]
        dbt = named.arguments["fingerprinting"].files.read_tree("dbt")
        self.reads.append(
            {
                "adops.yaml": RELEASE_MARKER.findall(settings_text),
                "pipelines/shop_sync.yaml": RELEASE_MARKER.findall(pipeline_text),
                ".env": env["RELEASE_MARKER"],
                "pipelines/accepted/": [record.id for record in records],
                "dbt tree": dbt["release.txt"].decode(),
                "dbt runner": transform.transform.project_root,
            }
        )
        if self.switch_to is None:
            return RunResult("shop_sync", "stage", (StepReport("sync_shop", StepStatus.PASSED),))
        switch_current(self.dir, self.switch_to)
        self.switch_to = None
        return RunResult("shop_sync", "stage", self._failed_at(self.failed_step))

    @staticmethod
    def _failed_at(step: str) -> tuple[StepReport, ...]:
        unreachable = StepReport(step, StepStatus.FAILED, error="down", retryable=True)
        if step == "sync_shop":
            return (unreachable,)
        return (StepReport("sync_shop", StepStatus.PASSED), unreachable)

    def expected_reads(self, release: str) -> dict[str, object]:
        return {
            "adops.yaml": [release],
            "pipelines/shop_sync.yaml": [release],
            ".env": release,
            "pipelines/accepted/": [f"from_{release}"],
            "dbt tree": release,
            "dbt runner": self.folders[release],
        }


@pytest.fixture
def release_server(project, locks, monkeypatch) -> Iterator[ReleaseServer]:
    for name in ("RELEASE_MARKER", "WAREHOUSE_PASSWORD", "SHOP_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    served = ReleaseServer(project)
    monkeypatch.setattr(run_lifecycle, "run_pipeline", served.record)
    monkeypatch.setattr(
        server, "build_server_definitions", partial(build_server_definitions, retry_delay_seconds=0)
    )
    monkeypatch.setenv("ADOPS_PROJECT", str(served.dir / "current"))
    monkeypatch.setenv("ADOPS_ENVIRONMENT", "stage")
    yield served


def run_through_dagster_loader(instance: DagsterInstance) -> dict[str, str]:
    """Loads `adops.interface.server:defs` the way a new Dagster run worker does, runs shop_sync.

    Each run worker is a new process; Dagster memoises the loaded job per process, so the cache
    is cleared here to stand in for that new process.
    """
    ReconstructableJob.get_definition.cache_clear()
    ReconstructableJob.get_repository_definition.cache_clear()
    repository = ReconstructableRepository.for_module("adops.interface.server", "defs")
    with execute_job(repository.get_reconstructable_job("shop_sync"), instance) as result:
        assert result.success
        stored = instance.get_run_by_id(result.run_id)
    assert stored is not None
    return dict(stored.tags)


def test_a_run_and_its_retry_read_only_the_release_current_named_at_start(release_server):
    release_server.switch_to = "B"

    with instance_for_test() as instance:
        tags = run_through_dagster_loader(instance)

    assert (release_server.dir / "current").resolve() == release_server.folders["B"]
    assert release_server.reads == [release_server.expected_reads("A")] * 2
    assert release_server.resumes == [None, "sync_shop"]
    assert tags[RELEASE_TAG] == str(release_server.folders["A"])
    assert all(SENTINEL not in value for value in tags.values())


def test_a_scheduled_stage_run_judges_volumes_and_marks_no_backfill(release_server):
    with instance_for_test() as instance:
        run_through_dagster_loader(instance)

    assert release_server.baselines_are_history == [True]
    assert release_server.backfill_tables == [None]


def test_a_scheduled_run_waits_two_hours_for_the_heavy_read_slot(release_server):
    with instance_for_test() as instance:
        run_through_dagster_loader(instance)

    [access] = release_server.heavy_slots
    assert access.wait == HEAVY_SLOT_WAIT == 2 * 60 * 60


def test_a_scheduled_run_measures_free_disk_in_the_server_project(release_server):
    with instance_for_test() as instance:
        run_through_dagster_loader(instance)

    [free_space] = release_server.free_spaces
    assert isinstance(free_space, DiskSpace)


def test_a_retry_that_starts_at_a_later_step_still_reads_the_release_named_at_start(
    release_server,
):
    release_server.switch_to = "B"
    release_server.failed_step = "transform_shop"

    with instance_for_test() as instance:
        tags = run_through_dagster_loader(instance)
        stored = [instance.all_logs(run.run_id) for run in instance.get_runs()]

    assert release_server.resumes == [None, "transform_shop"]
    assert release_server.reads == [release_server.expected_reads("A")] * 2
    assert tags[RELEASE_TAG] == str(release_server.folders["A"])
    assert all(SENTINEL not in value for value in tags.values())
    assert stored
    assert all(SENTINEL not in str(event) for events in stored for event in events)


def test_a_run_worker_started_after_the_switch_reads_the_new_release(release_server):
    with instance_for_test() as instance:
        first = run_through_dagster_loader(instance)
        switch_current(release_server.dir, "B")
        second = run_through_dagster_loader(instance)

    assert release_server.reads == [
        release_server.expected_reads("A"),
        release_server.expected_reads("B"),
    ]
    assert first[RELEASE_TAG] == str(release_server.folders["A"])
    assert second[RELEASE_TAG] == str(release_server.folders["B"])


CUSTOMERS_MODE = "        mode: full_refresh\n"
LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)
STAGE_POSTGRES = """  stage:
    warehouse:
      type: postgres
      host: localhost
      port: 15433
      database: warehouse_stage
      user: warehouse
      password_env: WAREHOUSE_PASSWORD
"""
STAGE_DUCKDB = """  stage:
    warehouse:
      type: duckdb
      path: .adops/warehouse_stage.duckdb
"""


@pytest.fixture
def stale_limited(project: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    pipeline = project / "pipelines" / "shop_sync.yaml"
    text = pipeline.read_text()
    assert text.count(CUSTOMERS_MODE) == 1
    pipeline.write_text(text.replace(CUSTOMERS_MODE, CUSTOMERS_MODE + "        stale_after: 1h\n"))
    monkeypatch.delenv(WEBHOOK_VARIABLE, raising=False)
    monkeypatch.delenv(FRESHNESS_INTERVAL_VARIABLE, raising=False)
    return project


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> FakeFreshnessStore:
    fake = FakeFreshnessStore()
    monkeypatch.setattr(environment_warehouse, "WarehouseFreshnessStore", fake.build)
    return fake


def checker(project: Path, captured: dict[str, object], environment: str = "stage"):
    load_definitions(environ(project, environment))
    check = captured["check_freshness"]
    assert callable(check)
    return check


def stale_customers(store: FakeFreshnessStore) -> None:
    store.states["shop_sync"] = {"customers": AlertedState("shop_sync", "customers", LONG_AGO)}


def use_duckdb_stage(project: Path) -> ResolvedDuckDb:
    settings = project / "adops.yaml"
    text = settings.read_text()
    assert text.count(STAGE_POSTGRES) == 1
    settings.write_text(text.replace(STAGE_POSTGRES, STAGE_DUCKDB))
    return ResolvedDuckDb(".adops/warehouse_stage.duckdb")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, DEFAULT_FRESHNESS_INTERVAL_SECONDS),
        ("", DEFAULT_FRESHNESS_INTERVAL_SECONDS),
        ("10", 10),
    ],
)
def test_the_freshness_interval_comes_from_its_variable(project, captured, value, expected):
    values = environ(project)
    if value is not None:
        values[FRESHNESS_INTERVAL_VARIABLE] = value

    load_definitions(values)

    assert captured["freshness_interval_seconds"] == expected
    assert DEFAULT_FRESHNESS_INTERVAL_SECONDS == 60


@pytest.mark.parametrize("value", ["0", "abc", "-5", "1.5"])
def test_a_bad_freshness_interval_is_refused(project, value):
    values = {**environ(project), FRESHNESS_INTERVAL_VARIABLE: value}

    with pytest.raises(ServerConfigError) as raised:
        load_definitions(values)

    assert str(raised.value) == BAD_FRESHNESS_INTERVAL


def test_the_freshness_interval_leaves_the_settings_marker_unchanged(project, monkeypatch):
    settings = load_project_settings((project / "adops.yaml").read_text())
    monkeypatch.delenv(FRESHNESS_INTERVAL_VARIABLE, raising=False)
    without = settings_marker(settings, "stage")
    monkeypatch.setenv(FRESHNESS_INTERVAL_VARIABLE, "10")

    assert settings_marker(settings, "stage") == without


@pytest.mark.parametrize(
    ("value", "expected"), [(None, DEFAULT_DEAD_RUN_INTERVAL_SECONDS), ("10", 10)]
)
def test_the_dead_run_interval_comes_from_its_variable(project, captured, value, expected):
    values = environ(project)
    if value is not None:
        values[DEAD_RUN_INTERVAL_VARIABLE] = value

    load_definitions(values)

    assert captured["dead_run_interval_seconds"] == expected
    assert DEFAULT_DEAD_RUN_INTERVAL_SECONDS == 60


@pytest.mark.parametrize("value", ["0", "-5", "abc", "", "1.5"])
def test_a_bad_dead_run_interval_is_refused_with_a_plain_message(project, value):
    values = {**environ(project), DEAD_RUN_INTERVAL_VARIABLE: value}

    with pytest.raises(ServerConfigError) as raised:
        load_definitions(values)

    assert str(raised.value) == BAD_DEAD_RUN_INTERVAL
    assert "Traceback" not in str(raised.value)


def test_the_dead_run_interval_leaves_the_settings_marker_unchanged(project, monkeypatch):
    settings = load_project_settings((project / "adops.yaml").read_text())
    monkeypatch.delenv(DEAD_RUN_INTERVAL_VARIABLE, raising=False)
    without = settings_marker(settings, "stage")
    monkeypatch.setenv(DEAD_RUN_INTERVAL_VARIABLE, "10")

    assert settings_marker(settings, "stage") == without


@pytest.mark.parametrize(("value", "expected"), [(None, DEFAULT_RUN_HISTORY_DAYS), ("7", 7)])
def test_the_retention_period_comes_from_its_variable(project, captured, value, expected):
    values = environ(project)
    if value is not None:
        values[RUN_HISTORY_DAYS_VARIABLE] = value

    load_definitions(values)

    assert captured["run_history_days"] == expected
    assert DEFAULT_RUN_HISTORY_DAYS == 30


@pytest.mark.parametrize("value", ["0", "-1", "3.5", "x", ""])
def test_a_bad_retention_period_is_refused_with_a_plain_message(project, value):
    values = {**environ(project), RUN_HISTORY_DAYS_VARIABLE: value}

    with pytest.raises(ServerConfigError) as raised:
        load_definitions(values)

    assert str(raised.value) == BAD_RUN_HISTORY_DAYS
    assert "Traceback" not in str(raised.value)


def test_the_retention_period_leaves_the_settings_marker_unchanged(project, monkeypatch):
    settings = load_project_settings((project / "adops.yaml").read_text())
    monkeypatch.delenv(RUN_HISTORY_DAYS_VARIABLE, raising=False)
    without = settings_marker(settings, "stage")
    monkeypatch.setenv(RUN_HISTORY_DAYS_VARIABLE, "7")

    assert settings_marker(settings, "stage") == without


def test_a_served_environment_gets_the_history_purge_sensor(project):
    definitions = load_definitions({**environ(project), RUN_HISTORY_DAYS_VARIABLE: "7"})

    sensor = definitions.get_repository_def().get_sensor_def(HISTORY_PURGE_SENSOR)
    assert sensor.minimum_interval_seconds == 3600


@pytest.mark.parametrize("environment", ["stage", "prod"])
def test_stage_and_prod_servers_get_a_dead_run_sensor(project, environment, monkeypatch):
    monkeypatch.setenv(DEAD_RUN_INTERVAL_VARIABLE, "10")
    definitions = load_definitions(
        {**environ(project, environment), DEAD_RUN_INTERVAL_VARIABLE: "10"}
    )

    sensor = definitions.get_repository_def().get_sensor_def(DEAD_RUN_SENSOR)
    assert sensor.minimum_interval_seconds == 10
    Definitions.validate_loadable(definitions)


@pytest.mark.parametrize("environment", ["stage", "prod"])
def test_stage_and_prod_servers_get_a_freshness_sensor(stale_limited, environment):
    definitions = load_definitions(environ(stale_limited, environment))

    sensor = definitions.get_repository_def().get_sensor_def("adops_freshness_check")
    assert sensor.minimum_interval_seconds == DEFAULT_FRESHNESS_INTERVAL_SECONDS
    Definitions.validate_loadable(definitions)


@pytest.mark.usefixtures("secrets_set")
def test_a_stale_table_posts_one_stale_alert_without_a_lock_on_postgres(
    stale_limited, captured, store, locks, monkeypatch, webhook
):
    stale_customers(store)
    check = checker(stale_limited, captured)
    monkeypatch.setenv(WEBHOOK_VARIABLE, webhook.url(TOKEN_PATH))

    assert check() is None

    [(path, _, body)] = webhook.requests
    assert path == TOKEN_PATH
    sent = json.loads(body)
    assert sent["text"] == (
        "Pipeline shop_sync table customers in Environment stage is stale: "
        "never Loaded, Stale Limit 1h"
    )
    assert SENTINEL not in body.decode()
    assert store.states["shop_sync"]["customers"].alerted_at is not None
    assert store.built == [("postgres", "stage")]
    assert locks.timeouts == []
    assert locks.events == []


@pytest.mark.usefixtures("secrets_set")
def test_without_a_webhook_a_tick_sends_nothing_but_records_first_seen(
    stale_limited, captured, store, webhook
):
    check = checker(stale_limited, captured)

    assert check() is None

    assert webhook.requests == []
    assert store.states["shop_sync"]["customers"].alerted_at is None


@pytest.mark.usefixtures("secrets_set")
def test_the_webhook_and_secrets_are_read_on_each_tick(
    stale_limited, captured, store, monkeypatch, webhook
):
    stale_customers(store)
    monkeypatch.delenv("WAREHOUSE_PASSWORD")
    check = checker(stale_limited, captured)
    assert check() == "freshness check failed (MissingSecretError)"

    monkeypatch.setenv("WAREHOUSE_PASSWORD", SENTINEL)
    (stale_limited / ".env").write_text(f"{WEBHOOK_VARIABLE}={webhook.url()}\n")

    assert check() is None
    assert len(webhook.requests) == 1


@pytest.mark.usefixtures("secrets_set")
def test_a_failing_webhook_becomes_a_problem_line_naming_the_table(
    stale_limited, captured, store, monkeypatch, webhook
):
    stale_customers(store)
    webhook.status = 500
    monkeypatch.setenv(WEBHOOK_VARIABLE, webhook.url(TOKEN_PATH))

    line = checker(stale_limited, captured)()

    assert line == "freshness of shop_sync.customers: alert could not be sent (HTTPError)"
    assert store.states["shop_sync"]["customers"].alerted_at is None


@pytest.mark.usefixtures("secrets_set")
def test_a_broken_warehouse_becomes_a_type_only_line(stale_limited, captured, store):
    store.error = RuntimeError(f"postgresql://warehouse:{SENTINEL}@localhost/warehouse_stage")

    line = checker(stale_limited, captured)()

    assert line == "freshness check failed (RuntimeError)"
    assert SENTINEL not in line


def test_a_duckdb_tick_skips_while_a_run_holds_the_warehouse_lock(stale_limited, captured, store):
    warehouse = use_duckdb_stage(stale_limited)
    check = checker(stale_limited, captured)

    with warehouse_lock(warehouse, stale_limited, "stage", timeout=0):
        assert check() == WAREHOUSE_BUSY

    assert (store.loads, store.reads, store.saves) == ([], [], [])
    assert store.built == [("duckdb", "stage")]


@pytest.mark.usefixtures("secrets_set")
def test_a_busy_read_opening_gives_the_busy_reply(stale_limited, captured, warehouses, monkeypatch):
    monkeypatch.setattr(server, "build_environment_warehouse", warehouses.build)
    warehouses.pieces.busy = True

    assert checker(stale_limited, captured)() == "skipped: a run holds the Warehouse lock"
    assert warehouses.calls == [("stage", None, Opener.SERVER)]


@pytest.mark.usefixtures("secrets_set")
def test_a_postgres_tick_takes_no_lock_while_a_run_holds_the_pipeline_lock(
    stale_limited, captured, store, locks
):
    locks.error = WarehouseLocked("stage", 0)

    assert checker(stale_limited, captured)() is None

    assert locks.events == []
    assert store.saves


def test_a_duckdb_tick_with_no_lock_file_makes_none(stale_limited, captured):
    warehouse = use_duckdb_stage(stale_limited)
    lock_file = warehouse_lock_file(stale_limited, warehouse.path)
    check: Callable[[], str | None] = checker(stale_limited, captured)

    assert check() is None

    assert not lock_file.exists()
    with duckdb.connect(str(duckdb_file(stale_limited, warehouse.path))) as connection:
        rows = connection.execute(
            "SELECT pipeline, table_name, alerted_at FROM adops._adops_freshness_state"
        ).fetchall()
    assert rows == [("shop_sync", "customers", None)]


def test_a_duckdb_tick_tries_the_lock_once_per_record_read_and_closes_duckdb_before_release(
    stale_limited, captured, monkeypatch
):
    warehouse = use_duckdb_stage(stale_limited)
    with warehouse_lock(warehouse, stale_limited, "stage", timeout=0):
        pass
    timeouts: list[float] = []
    real_lock = environment_warehouse.warehouse_lock

    def spy(
        warehouse: ResolvedWarehouse, project: Path, environment: str, timeout: float
    ) -> AbstractContextManager[None]:
        timeouts.append(timeout)
        return real_lock(warehouse, project, environment, timeout)

    monkeypatch.setattr(environment_warehouse, "warehouse_lock", spy)
    check: Callable[[], str | None] = checker(stale_limited, captured)

    assert check() is None

    assert timeouts and set(timeouts) == {0}
    with duckdb.connect(str(duckdb_file(stale_limited, warehouse.path))) as connection:
        rows = connection.execute(
            "SELECT pipeline, table_name, alerted_at FROM adops._adops_freshness_state"
        ).fetchall()
    assert rows == [("shop_sync", "customers", None)]


@pytest.mark.usefixtures("secrets_set")
def test_a_tick_sends_its_alert_holding_no_lock(
    stale_limited, captured, store, locks, monkeypatch, webhook
):
    warehouse = use_duckdb_stage(stale_limited)
    with warehouse_lock(warehouse, stale_limited, "stage", timeout=0):
        pass
    stale_customers(store)

    class Watched(server.WebhookAlertSender):
        def send(self, alert: Alert) -> None:
            locks.mark("send")
            super().send(alert)

    monkeypatch.setattr(server, "WebhookAlertSender", Watched)
    monkeypatch.setenv(WEBHOOK_VARIABLE, webhook.url(TOKEN_PATH))

    assert checker(stale_limited, captured)() is None

    sent = locks.events.index(("send",))
    assert locks.events[sent - 1] == ("exit", "stage")
    assert locks.events[sent + 1] == ("enter", "stage")
    assert len(webhook.requests) == 1


HEADER_TOKEN = "otel-server-header-token"
OTEL_VALUES = {
    "WAREHOUSE_PASSWORD": SENTINEL,
    "SHOP_PASSWORD": f"{SENTINEL}-shop",
    "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector.internal:4318",
    "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Bearer {HEADER_TOKEN}",
}
RUN_ID = "11111111-2222-3333-4444-555555555555"
LEAK = f"Step sync_shop: password {SENTINEL} rejected"


@pytest.fixture
def otel(project, monkeypatch):
    (project / ".env").write_text("".join(f"{k}={v}\n" for k, v in OTEL_VALUES.items()))
    for name in OTEL_VALUES:
        monkeypatch.delenv(name, raising=False)
    endpoints = InMemoryEndpoints()
    monkeypatch.setattr(OtlpRunTelemetry, "to_endpoint", endpoints)
    return endpoints


@pytest.fixture
def leaking_run(locks, monkeypatch):
    def run_pipeline(*_, telemetry=None, **__):
        moment = datetime(2026, 11, 29, 6, tzinfo=UTC)
        record = LoadRecord(
            RUN_ID,
            "shop_sync",
            "stage",
            "sync_shop",
            "sync",
            "customers",
            LOADED,
            moment,
            moment,
            3,
        )
        if telemetry is not None:
            telemetry.export([record])
        failed = StepReport("sync_shop", StepStatus.FAILED, error=LEAK)
        return RunResult("shop_sync", "stage", (failed,), run_id=RUN_ID)

    monkeypatch.setattr(run_lifecycle, "run_pipeline", run_pipeline)


@pytest.mark.usefixtures("leaking_run")
def test_a_scheduled_run_exports_its_masked_result_lines_and_writes_no_run_log(
    project, captured, otel
):
    load_definitions(environ(project))

    result = captured["run"]("shop_sync", None)

    [run] = otel.runs
    [root] = root_spans(run)
    assert root.attributes["run_id"] == RUN_ID
    expected = [line.replace(SENTINEL, "***") for line in run_command.result_lines(result)]
    assert [log.log_record.body for log in run.logs] == expected
    assert "  Step sync_shop: password *** rejected" in expected
    for log in run.logs:
        assert log.log_record.attributes["run_id"] == RUN_ID
        assert log.log_record.trace_id == root.context.trace_id
    assert not (project / ".adops" / "logs").exists()
    secrets = [*OTEL_VALUES.values(), HEADER_TOKEN, SENTINEL]
    assert secret_scan(run, secrets) == []


@pytest.mark.usefixtures("leaking_run")
def test_each_scheduled_run_and_retry_builds_and_shuts_down_its_own_exporter(
    project, captured, otel
):
    load_definitions(environ(project))

    captured["run"]("shop_sync", None)
    captured["run"]("shop_sync", "sync_shop")

    assert len(otel.built) == len(otel.runs) == 2


def test_a_scheduled_run_that_fails_early_exports_nothing(project, captured, otel, locks):
    locks.error = WarehouseLocked("stage", 0)
    load_definitions(environ(project))

    result = captured["run"]("shop_sync", None)

    assert not result.succeeded
    [run] = otel.runs
    assert run.spans == () and run.logs == ()


@pytest.mark.usefixtures("leaking_run")
def test_an_unreachable_collector_leaves_the_scheduled_run_outcome_unchanged(
    project, captured, monkeypatch
):
    monkeypatch.setattr(run_command, "OTEL_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setenv("WAREHOUSE_PASSWORD", SENTINEL)
    monkeypatch.setenv("SHOP_PASSWORD", SENTINEL)
    load_definitions(environ(project))
    without = captured["run"]("shop_sync", None)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", f"http://127.0.0.1:{port}")

    down = captured["run"]("shop_sync", None)

    assert down == without


def heartbeat(project: Path, captured: dict[str, object]) -> Callable[[], str]:
    load_definitions(environ(project))
    beat = captured["heartbeat"]
    assert callable(beat)
    return beat


@pytest.mark.parametrize("line", ["", "ADOPS_HEARTBEAT_URL=\n"])
def test_heartbeat_unset_in_env_sends_nothing(project, captured, monkeypatch, webhook, line):
    monkeypatch.delenv("ADOPS_HEARTBEAT_URL", raising=False)
    with (project / ".env").open("a") as env:
        env.write(line)

    assert heartbeat(project, captured)() == "no heartbeat URL set"
    assert webhook.gets == []


def test_heartbeat_url_is_read_from_env_on_every_tick(project, captured, monkeypatch, webhook):
    monkeypatch.delenv("ADOPS_HEARTBEAT_URL", raising=False)
    dotenv = project / ".env"
    original = dotenv.read_text() if dotenv.exists() else ""
    beat = heartbeat(project, captured)

    dotenv.write_text(f"{original}ADOPS_HEARTBEAT_URL={webhook.url('/ping/first')}\n")
    assert beat() == "heartbeat sent"
    dotenv.write_text(f"{original}ADOPS_HEARTBEAT_URL={webhook.url('/ping/second')}\n")
    assert beat() == "heartbeat sent"

    assert webhook.gets == ["/ping/first", "/ping/second"]


def test_heartbeat_failure_names_only_the_error_type(project, captured, monkeypatch, webhook):
    webhook.status = 500
    monkeypatch.setenv("ADOPS_HEARTBEAT_URL", webhook.url("/ping/SENTINEL_TOKEN"))

    text = heartbeat(project, captured)()

    assert text == "heartbeat failed: HTTPError"
    assert webhook.gets == ["/ping/SENTINEL_TOKEN"]


def test_heartbeat_url_stays_out_of_the_served_definitions(project, monkeypatch):
    url = "https://hooks.example/ping/SENTINEL_TOKEN"
    monkeypatch.setenv("ADOPS_HEARTBEAT_URL", url)

    definitions = load_definitions(environ(project))

    repository = definitions.get_repository_def()
    sensor = repository.get_sensor_def(dagster_server.HEARTBEAT_SENSOR)
    snapshot = serialize_value(RepositorySnap.from_def(repository))
    assert sensor.minimum_interval_seconds == 60
    assert "SENTINEL_TOKEN" not in snapshot
    assert "hooks.example" not in snapshot


def disk_check(captured: dict[str, object]) -> dagster_server.DiskCheck:
    check = captured["check_disk"]
    assert isinstance(check, dagster_server.DiskCheck)
    return check


@pytest.mark.parametrize(
    ("value", "expected"), [(None, 85), ("", 85), ("70", 70), ("1", 1), ("99", 99)]
)
def test_the_disk_alert_level_comes_from_its_variable(project, captured, value, expected):
    values = environ(project)
    if value is not None:
        values[DISK_ALERT_PERCENT_VARIABLE] = value

    load_definitions(values)

    assert disk_check(captured).threshold == expected


@pytest.mark.parametrize("value", ["0", "100", "-5", "abc", "8.5", " 70"])
def test_a_bad_disk_alert_level_is_refused_with_a_plain_message(project, value):
    values = {**environ(project), DISK_ALERT_PERCENT_VARIABLE: value}

    with pytest.raises(ServerConfigError) as raised:
        load_definitions(values)

    assert str(raised.value) == BAD_DISK_ALERT_PERCENT
    assert DISK_ALERT_PERCENT_VARIABLE in str(raised.value)


def test_the_disk_is_measured_at_the_parent_of_the_project_as_written(tmp_path, captured):
    server_folder = tmp_path / "server"
    release = server_folder / "releases" / "4f2a9c1"
    result = runner.invoke(cli.app, ["init", "--no-git", "--demo", str(release)])
    assert result.exit_code == 0, result.output
    pipeline = release / "pipelines" / "shop_sync.yaml"
    pipeline.write_text(pipeline.read_text() + SCHEDULE)
    (server_folder / "current").symlink_to(Path("releases") / "4f2a9c1")

    load_definitions(environ(server_folder / "current"))

    assert disk_check(captured).folder == server_folder


def test_the_disk_alert_reads_the_webhook_url_on_every_tick(
    alerting, captured, monkeypatch, webhook
):
    load_definitions(environ(alerting))
    sender = disk_check(captured).sender

    assert sender() is None
    monkeypatch.setenv(WEBHOOK_VARIABLE, webhook.url())
    found = sender()
    assert found is not None
    found.send(DiskAlert(91, 85))

    [(_, _, body)] = webhook.requests
    assert json.loads(body)["used_percent"] == 91


def test_without_a_webhook_setting_the_disk_alert_has_no_sender(project, captured):
    settings = project / "adops.yaml"
    settings.write_text(
        settings.read_text().replace(f"alert_webhook_env: {WEBHOOK_VARIABLE}\n", "")
    )

    load_definitions(environ(project))

    assert disk_check(captured).sender() is None


# The Heavy Read Alert

HUGE = HeavyFacts(rows=5_000_000, bytes=3_000_000_000, cursor_indexed=True)
HUGE_TEXT = "5,000,000 rows and 3.0 GB, limit 1,000,000 rows or 1.0 GB"
CUSTOMERS_ITEM = "      - name: customers\n"
HEAVY_PIPELINE = """name: shop_sync
steps:
  - name: sync_shop
    source: shop
    tables:
      - name: customers
        mode: full_refresh
        primary_key: id
"""
OTHER_PIPELINE = """name: other_sync
steps:
  - name: sync_products
    source: shop
    tables:
      - {name: products, mode: full_refresh, primary_key: sku}
"""
TWO_STEPS = """name: shop
steps:
  - name: customers
    source: shop
    tables:
      - {name: customers, mode: full_refresh, primary_key: id}
  - name: orders
    source: shop
    tables:
      - {name: orders, mode: full_refresh, primary_key: id}
"""


@pytest.fixture
def heavy_sync(project, secrets_set, warehouses, webhook, monkeypatch) -> RecordingSync:
    """The Sync of a stage whose customers table is an unapproved Heavy Read."""
    (project / "pipelines" / "shop_sync.yaml").write_text(HEAVY_PIPELINE)
    monkeypatch.setenv(WEBHOOK_VARIABLE, webhook.url(TOKEN_PATH))
    monkeypatch.setattr(run_command, "build_orchestrator", lambda _: InOrderOrchestrator())
    warehouses.pieces.sync.heavy = {"customers": HUGE}
    return warehouses.pieces.sync


def heavy_alerts(webhook) -> list[dict[str, str]]:
    sent = [json.loads(body) for _, _, body in webhook.requests]
    return [alert for alert in sent if "tables" in alert]


def served_run(project: Path, captured: dict[str, object]) -> Callable[..., RunResult]:
    load_definitions(environ(project))
    run = captured["run"]
    assert callable(run)
    return run


def test_an_unapproved_heavy_read_alerts_and_the_run_passes(project, captured, heavy_sync, webhook):
    result = served_run(project, captured)("shop_sync", None)

    assert result.succeeded
    tables = f"customers: {HUGE_TEXT}, no Heavy Approval"
    assert [path for path, _, _ in webhook.requests] == [TOKEN_PATH]
    assert heavy_alerts(webhook) == [
        {
            "text": "Pipeline shop_sync in Environment stage starts a Heavy Read without a valid "
            "Heavy Approval at Step sync_shop; the run goes on. "
            f"Add or renew heavy: on each table: {tables}",
            "pipeline": "shop_sync",
            "environment": "stage",
            "step": "sync_shop",
            "tables": tables,
        }
    ]


def test_a_switched_run_alerts_once_naming_the_warehouse_change(
    project, captured, heavy_sync, webhook
):
    heavy_sync.heavy = {"customers": replace(HUGE, warehouse_switched=True)}
    run = served_run(project, captured)

    assert run("shop_sync", None).succeeded
    assert run("shop_sync", "sync_shop").succeeded

    tables = (
        f"customers: {HUGE_TEXT} (reloaded whole because the Warehouse changed), no Heavy Approval"
    )
    [alert] = heavy_alerts(webhook)
    assert alert["tables"] == tables
    assert alert["text"].endswith(f"Add or renew heavy: on each table: {tables}")


def test_a_stale_approval_alerts_without_the_reason_its_author_wrote(
    project, captured, heavy_sync, webhook
):
    pipeline = project / "pipelines" / "shop_sync.yaml"
    approval = f"        heavy: {{reason: {SENTINEL}, approved_at_size: 5 rows}}\n"
    text = pipeline.read_text()
    assert text.count(CUSTOMERS_ITEM) == 1
    pipeline.write_text(text.replace(CUSTOMERS_ITEM, CUSTOMERS_ITEM + approval))

    assert served_run(project, captured)("shop_sync", None).succeeded

    [alert] = heavy_alerts(webhook)
    assert alert["tables"] == f"customers: {HUGE_TEXT}, Stale Approval for 5 rows"
    assert SENTINEL not in json.dumps(alert)


def fail_the_read(sync: RecordingSync, project: Path, monkeypatch) -> None:
    sync.fail_preflight_of = {"sync_shop": SourceUnreachable("shop")}


def fail_a_check(sync: RecordingSync, project: Path, monkeypatch) -> None:
    sync.load_facts = {"customers": healthy_load(duplicate_keys=2)}


def fill_the_disk(sync: RecordingSync, project: Path, monkeypatch) -> None:
    use_duckdb_stage(project)
    monkeypatch.setattr(DiskSpace, "free_bytes", lambda *_: 1)


@pytest.mark.parametrize("breaks", [fail_the_read, fail_a_check, fill_the_disk])
def test_a_step_that_then_fails_has_already_alerted(
    project, captured, heavy_sync, webhook, monkeypatch, breaks
):
    breaks(heavy_sync, project, monkeypatch)

    result = served_run(project, captured)("shop_sync", None)

    assert not result.succeeded
    assert [alert["step"] for alert in heavy_alerts(webhook)] == ["sync_shop"]


def test_the_retries_of_a_failed_first_step_do_not_repeat_the_alert(
    project, heavy_sync, webhook, monkeypatch
):
    heavy_sync.fail_preflight_of = {"sync_shop": SourceUnreachable("shop")}
    monkeypatch.setattr(
        server, "build_server_definitions", partial(build_server_definitions, retry_delay_seconds=0)
    )

    outcome = run_shop_sync(project)

    assert not outcome.success
    assert heavy_sync.calls == [("preflight", "sync_shop")] * (dagster_server.MAX_RETRIES + 1)
    assert len(heavy_alerts(webhook)) == 1
    run = outcome.dagster_run
    assert "SENTINEL_TOKEN" not in f"{run.run_config} {run.tags}"


def test_each_fresh_run_of_a_renamed_pipeline_file_alerts_again(
    project, captured, heavy_sync, webhook
):
    (project / "pipelines" / "shop_sync.yaml").rename(project / "pipelines" / "nightly.yaml")
    run = served_run(project, captured)

    run("nightly", None)
    run("nightly", "sync_shop")
    run("nightly", None)

    assert [alert["pipeline"] for alert in heavy_alerts(webhook)] == ["shop_sync"] * 2


def test_an_alert_that_failed_is_sent_by_the_retry(project, captured, heavy_sync, webhook, capsys):
    run = served_run(project, captured)
    webhook.status = 500
    run("shop_sync", None)
    webhook.status = 200

    run("shop_sync", "sync_shop")
    run("shop_sync", "sync_shop")

    assert len(heavy_alerts(webhook)) == 2
    assert capsys.readouterr().err == "alert could not be sent (HTTPError)\n"


def test_two_heavy_steps_send_two_alerts(project, captured, heavy_sync, webhook):
    heavy_sync.heavy = {"customers": HUGE, "orders": HUGE}
    (project / "pipelines" / "shop_sync.yaml").write_text(TWO_STEPS)

    served_run(project, captured)("shop_sync", None)

    assert [alert["step"] for alert in heavy_alerts(webhook)] == ["customers", "orders"]


def test_starting_one_pipeline_keeps_anothers_retry_silent(project, captured, heavy_sync, webhook):
    heavy_sync.heavy = {"customers": HUGE, "products": HUGE}
    (project / "pipelines" / "other.yaml").write_text(OTHER_PIPELINE)
    run = served_run(project, captured)

    run("shop_sync", None)
    run("other", None)
    run("shop_sync", "sync_shop")

    assert [alert["pipeline"] for alert in heavy_alerts(webhook)] == ["shop_sync", "other_sync"]


def no_setting(project: Path, monkeypatch, webhook) -> None:
    settings = project / "adops.yaml"
    line = f"alert_webhook_env: {WEBHOOK_VARIABLE}\n"
    settings.write_text(settings.read_text().replace(line, ""))


def empty_variable(project: Path, monkeypatch, webhook) -> None:
    monkeypatch.setenv(WEBHOOK_VARIABLE, "")


def failing_webhook(project: Path, monkeypatch, webhook) -> None:
    webhook.status = 500


def unreadable_setting(project: Path, monkeypatch, webhook) -> None:
    def unreadable(_: Path) -> dict[str, str]:
        raise OSError(f"bad line: {webhook.url(TOKEN_PATH)}")

    monkeypatch.setattr(server, "project_env", unreadable)


@pytest.mark.parametrize(
    ("breaks", "line"),
    [
        (no_setting, ""),
        (empty_variable, ""),
        (failing_webhook, "alert could not be sent (HTTPError)\n"),
        (unreadable_setting, "alert webhook could not be read (OSError)\n"),
    ],
)
def test_a_missing_or_broken_webhook_leaves_the_result_as_without_alerts(
    project, captured, heavy_sync, webhook, monkeypatch, capsys, breaks, line
):
    without_alerts = run_command.run_project(project, "shop_sync", "stage")
    if breaks is no_setting:
        no_setting(project, monkeypatch, webhook)
    run = served_run(project, captured)
    if breaks is not no_setting:
        breaks(project, monkeypatch, webhook)
    capsys.readouterr()

    result = run("shop_sync", None)

    assert result.succeeded
    assert result.steps == without_alerts.steps
    assert capsys.readouterr().err == line


def test_a_cli_run_in_stage_notes_the_heavy_read_and_sends_nothing(project, heavy_sync, webhook):
    outcome = runner.invoke(
        cli.app, ["run", "shop_sync", "--env", "stage", "--project", str(project)]
    )

    assert outcome.exit_code == 0, outcome.output
    assert "customers: heavy read of 5,000,000 rows" in outcome.output
    assert webhook.requests == []
