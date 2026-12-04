import inspect
import logging
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
import yaml
from dagster import (
    DagsterInstance,
    DagsterRunStatus,
    DefaultScheduleStatus,
    DefaultSensorStatus,
    Definitions,
    JobDefinition,
    RunsFilter,
    ScheduleDefinition,
    SensorDefinition,
    build_run_status_sensor_context,
    build_schedule_context,
    build_sensor_context,
    in_process_executor,
)
from dagster._core.definitions.sensor_definition import SensorExecutionData
from dagster._core.errors import DagsterInvalidConfigError
from dagster._core.events import DagsterEvent, DagsterEventType
from dagster._core.remote_origin import (
    InProcessCodeLocationOrigin,
    RemoteJobOrigin,
    RemoteRepositoryOrigin,
)
from dagster._core.remote_representation.external_data import RepositorySnap
from dagster._core.test_utils import create_run_for_test
from dagster._core.types.loadable_target_origin import LoadableTargetOrigin
from dagster._utils.schedules import is_valid_cron_string
from pydantic import ValidationError

from adops.application.alerts import (
    DEAD_RUN_MESSAGE,
    Alert,
    DiskAlert,
    DiskRecoveredNotice,
    notify_stale_run,
)
from adops.application.ports import (
    SUCCEEDED,
    RunResult,
    StepReport,
    StepStatus,
    WarehouseLocked,
)
from adops.domain.schedule import WEEKDAYS, Schedule
from adops.infrastructure import dagster_server
from adops.infrastructure.dagster_server import (
    DEAD_RUN_FAILURE,
    DEAD_RUN_SENSOR,
    DEFAULT_DEAD_RUN_INTERVAL_SECONDS,
    DEFAULT_FRESHNESS_INTERVAL_SECONDS,
    DISK_ALERTED,
    DISK_INTERVAL_SECONDS,
    DISK_SENSOR,
    FRESHNESS_SENSOR,
    HEARTBEAT_INTERVAL_SECONDS,
    HEARTBEAT_SENSOR,
    HISTORY_PURGE_SENSOR,
    NO_DEAD_RUNS,
    NOTHING_TO_REPORT,
    PIPELINE_TAG,
    RELEASE_TAG,
    SERIAL_TAG,
    STALE_RUN_FAILURE,
    WORKER_LOST_SENSOR,
    DiskCheck,
    ServedPipeline,
    build_server_definitions,
    clear_stale_runs,
    disk_used_percent,
    probe_run,
    worker_lost,
)
from adops.infrastructure.run_liveness import (
    ENVIRONMENT_TAG,
    LIVENESS_HELD,
    LIVENESS_TAG,
    LivenessUnavailable,
    hold_liveness_lock,
    probe_dead,
)
from adops.infrastructure.warehouse_lock import dbt_lock

SECRET = "s3cr3t-server-sentinel"
UNREACHABLE = "Step extract: the Source shop is unreachable"
CHECK_FAILED = "Step extract: Check not_null failed on orders.id"
RELEASE = "/srv/adops/releases/4f2a9c1"
SHIPPED_DAGSTER_YAML = (
    Path(__file__).parents[3] / "src" / "adops" / "templates" / "server" / "dagster.yaml"
)


def passed() -> RunResult:
    return RunResult(
        "orders",
        "prod",
        (
            StepReport("extract", StepStatus.PASSED),
            StepReport("model", StepStatus.PASSED),
        ),
    )


def unreachable() -> RunResult:
    return RunResult(
        "orders",
        "prod",
        (
            StepReport("extract", StepStatus.FAILED, error=UNREACHABLE, retryable=True),
            StepReport("model", StepStatus.SKIPPED),
        ),
    )


def check_failed(error: str | None = CHECK_FAILED) -> RunResult:
    return RunResult(
        "orders",
        "prod",
        (
            StepReport("extract", StepStatus.CHECK_FAILED, error=error),
            StepReport("model", StepStatus.SKIPPED),
        ),
    )


def three_steps(*statuses: StepStatus, retryable: bool = True) -> RunResult:
    """orders with Steps extract, transform, reverse; the first non-passed status fails."""
    steps = tuple(
        StepReport(
            name,
            status,
            error=None if status in SUCCEEDED else f"Step {name}: down",
            retryable=retryable and status not in SUCCEEDED,
        )
        for name, status in zip(("extract", "transform", "reverse"), statuses, strict=True)
    )
    return RunResult("orders", "prod", steps)


PASS, FAIL, SKIP, EARLIER = (
    StepStatus.PASSED,
    StepStatus.FAILED,
    StepStatus.SKIPPED,
    StepStatus.PASSED_EARLIER,
)


class Server:
    """Plays the run worker: hands out results in order and records every call."""

    def __init__(self, *results: RunResult) -> None:
        self.results = list(results)
        self.runs: list[str] = []
        self.resumes: list[str | None] = []
        self.alerts: list[RunResult] = []
        self.resume_points: dict[str, str | None] = {}

    def run(self, name: str, resume_from: str | None) -> RunResult:
        self.runs.append(name)
        self.resumes.append(resume_from)
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]

    def definitions(
        self, pipelines: list[ServedPipeline] | None = None, warehouse_type: str = "postgres"
    ) -> Definitions:
        return build_server_definitions(
            pipelines or [ServedPipeline("orders", "orders", Schedule.parse("daily at 02:00"))],
            "Europe/Berlin",
            run=self.run,
            on_failure=self.alerts.append,
            release=RELEASE,
            warehouse_type=warehouse_type,
            retry_delay_seconds=0,
            resume_points=self.resume_points,
        )


def execute(server: Server, instance: DagsterInstance | None = None):
    job = server.definitions().resolve_job_def("orders")
    return job.execute_in_process(
        instance=instance or DagsterInstance.ephemeral(), raise_on_error=False
    )


def two_pipelines(warehouse_type: str = "postgres") -> Definitions:
    return Server(passed()).definitions(
        [
            ServedPipeline("orders", "orders", Schedule.parse("daily at 02:00")),
            ServedPipeline("customers", "crm_customers", None),
        ],
        warehouse_type,
    )


def job_tags(definitions: Definitions) -> dict[str, dict[str, str]]:
    return {
        job.name: dict(job.tags) for job in definitions.jobs or [] if isinstance(job, JobDefinition)
    }


def test_postgres_jobs_are_tagged_with_the_pipeline_name_only():
    assert job_tags(two_pipelines("postgres")) == {
        "orders": {PIPELINE_TAG: "orders"},
        "customers": {PIPELINE_TAG: "crm_customers"},
    }


def test_duckdb_jobs_are_also_tagged_serial():
    assert job_tags(two_pipelines("duckdb")) == {
        "orders": {PIPELINE_TAG: "orders", SERIAL_TAG: "true"},
        "customers": {PIPELINE_TAG: "crm_customers", SERIAL_TAG: "true"},
    }


@pytest.mark.parametrize(
    ("warehouse_type", "expected"),
    [
        ("postgres", {PIPELINE_TAG: "orders"}),
        ("duckdb", {PIPELINE_TAG: "orders", SERIAL_TAG: "true"}),
    ],
)
def test_a_run_of_the_job_carries_its_queue_tags(warehouse_type, expected):
    job = Server(passed()).definitions(warehouse_type=warehouse_type).resolve_job_def("orders")

    with DagsterInstance.ephemeral() as instance:
        outcome = job.execute_in_process(instance=instance)
        stored = instance.get_run_by_id(outcome.run_id)

    assert stored is not None
    assert {key: stored.tags[key] for key in expected} == expected
    assert (SERIAL_TAG in stored.tags) == (SERIAL_TAG in expected)


def dagster_home(tmp_path: Path, text: str) -> str:
    """The shipped file without its Postgres storage, which needs a database to load."""
    config = yaml.safe_load(text)
    del config["storage"]
    config["compute_logs"]["config"]["base_dir"] = str(tmp_path / "compute_logs")
    (tmp_path / "dagster.yaml").write_text(yaml.safe_dump(config))
    return str(tmp_path)


def test_the_shipped_dagster_yaml_limits_runs_per_pipeline_and_serial_jobs(tmp_path: Path):
    with DagsterInstance.from_config(
        dagster_home(tmp_path, SHIPPED_DAGSTER_YAML.read_text())
    ) as instance:
        queue = instance.run_coordinator.get_run_queue_config()

    assert queue.max_concurrent_runs == 4
    assert queue.tag_concurrency_limits == [
        {"key": PIPELINE_TAG, "value": {"applyLimitPerUniqueValue": True}, "limit": 1},
        {"key": SERIAL_TAG, "limit": 1},
    ]


def test_dagster_refuses_a_misspelled_per_pipeline_limit(tmp_path: Path):
    text = SHIPPED_DAGSTER_YAML.read_text()
    misspelled = text.replace("applyLimitPerUniqueValue", "apply_limit_per_unique_value")

    with (
        DagsterInstance.from_config(dagster_home(tmp_path, misspelled)) as instance,
        pytest.raises(DagsterInvalidConfigError, match="applyLimitPerUniqueValue"),
    ):
        instance.run_coordinator  # noqa: B018


def only_schedule(definitions: Definitions) -> ScheduleDefinition:
    (schedule,) = definitions.schedules or []
    assert isinstance(schedule, ScheduleDefinition)
    return schedule


def test_one_job_per_pipeline_and_one_schedule_per_scheduled_pipeline():
    definitions = two_pipelines()

    jobs = [job for job in definitions.jobs or [] if isinstance(job, JobDefinition)]
    assert sorted(job.name for job in jobs) == ["customers", "orders"]
    schedule = only_schedule(definitions)
    assert schedule.job_name == "orders"
    assert schedule.cron_schedule == "0 2 * * *"
    assert schedule.execution_timezone == "Europe/Berlin"
    assert schedule.default_status == DefaultScheduleStatus.RUNNING


def test_jobs_have_one_op_run_in_process_and_no_partitions():
    definitions = two_pipelines()

    for job in definitions.jobs or []:
        assert isinstance(job, JobDefinition)
        assert job.executor_def is in_process_executor
        assert [node.name for node in job.nodes] == [f"run_{job.name}"]
        assert job.partitions_def is None
    assert only_schedule(definitions).job.partitions_def is None


def test_a_server_with_several_pipelines_loads_as_one_code_location():
    repository = two_pipelines().get_repository_def()

    snapshot = RepositorySnap.from_def(repository)

    assert sorted(job.name for job in repository.get_all_jobs()) == ["customers", "orders"]
    assert sorted(job.name for job in snapshot.get_job_datas()) == ["customers", "orders"]


@pytest.fixture
def instance(tmp_path: Path) -> Iterator[DagsterInstance]:
    with DagsterInstance.local_temp(str(tmp_path)) as persistent:
        yield persistent


def add_run(instance: DagsterInstance, job_name: str, status: DagsterRunStatus) -> None:
    """A run as the daemon would store it; a QUEUED run needs the code location it came from."""
    location = InProcessCodeLocationOrigin(LoadableTargetOrigin(python_file=__file__))
    origin = RemoteJobOrigin(RemoteRepositoryOrigin(location, "__repository__"), job_name)
    create_run_for_test(instance, job_name=job_name, status=status, remote_job_origin=origin)


def tick(instance: DagsterInstance, definitions: Definitions):
    return only_schedule(definitions).evaluate_tick(build_schedule_context(instance=instance))


@pytest.mark.parametrize(
    "status",
    [
        DagsterRunStatus.QUEUED,
        DagsterRunStatus.NOT_STARTED,
        DagsterRunStatus.STARTING,
        DagsterRunStatus.STARTED,
    ],
)
def test_a_due_run_is_skipped_while_the_pipeline_is_in_progress(
    instance: DagsterInstance, status: DagsterRunStatus
):
    add_run(instance, "orders", status)

    data = tick(instance, two_pipelines())

    assert data.run_requests == []
    assert data.skip_message == "Pipeline orders is still running"


@pytest.mark.parametrize("status", [None, DagsterRunStatus.SUCCESS, DagsterRunStatus.FAILURE])
def test_a_due_run_is_requested_when_the_pipeline_is_not_in_progress(
    instance: DagsterInstance, status: DagsterRunStatus | None
):
    if status is not None:
        add_run(instance, "orders", status)

    data = tick(instance, two_pipelines())

    (request,) = data.run_requests or []
    assert data.skip_message is None
    assert request.run_config == {}
    assert all(key.startswith("dagster/") for key in request.tags)


def test_another_pipeline_in_progress_does_not_skip_this_one(instance: DagsterInstance):
    add_run(instance, "customers", DagsterRunStatus.STARTED)

    data = tick(instance, two_pipelines())

    assert data.skip_message is None
    assert len(data.run_requests or []) == 1


def test_an_unreachable_failure_retries_three_times_then_alerts_once():
    server = Server(unreachable())

    result = execute(server)

    assert not result.success
    assert server.runs == ["orders"] * 4
    assert server.alerts == [unreachable()]
    assert result.failure_data_for_node("run_orders").user_failure_data.description == (UNREACHABLE)


def test_a_retry_that_then_passes_never_alerts():
    server = Server(unreachable(), passed())

    result = execute(server)

    assert result.success
    assert server.runs == ["orders"] * 2
    assert server.alerts == []


def test_a_failed_check_is_not_retried_and_alerts_once():
    server = Server(check_failed())

    result = execute(server)

    assert not result.success
    assert server.runs == ["orders"]
    assert server.alerts == [check_failed()]


def test_a_retry_after_an_unreachable_transform_starts_at_the_transform():
    server = Server(three_steps(PASS, FAIL, SKIP), three_steps(EARLIER, PASS, PASS))

    result = execute(server)

    assert result.success
    assert server.resumes == [None, "transform"]
    assert server.alerts == []
    assert server.resume_points == {}


def test_a_retry_after_a_first_step_failure_starts_at_the_first_step():
    server = Server(three_steps(FAIL, SKIP, SKIP), three_steps(PASS, PASS, PASS))

    assert execute(server).success
    assert server.resumes == [None, "extract"]


def test_a_failure_that_is_not_retryable_runs_once_and_keeps_no_resume_step():
    server = Server(three_steps(PASS, FAIL, SKIP, retryable=False))

    assert not execute(server).success
    assert server.resumes == [None]
    assert server.resume_points == {}


def test_a_lock_time_failure_after_a_transform_failure_does_not_rewind_the_retry():
    server = Server(
        three_steps(PASS, FAIL, SKIP),
        three_steps(FAIL, SKIP, SKIP),
        three_steps(EARLIER, PASS, PASS),
    )

    assert execute(server).success
    assert server.resumes == [None, "transform", "transform"]


def test_retries_used_up_fail_the_run_and_keep_no_resume_step():
    server = Server(three_steps(PASS, FAIL, SKIP))

    with DagsterInstance.ephemeral() as instance:
        outcome = execute(server, instance)
        stored = instance.get_run_by_id(outcome.run_id)

    assert stored is not None
    assert stored.status is DagsterRunStatus.FAILURE
    assert server.resumes == [None, "transform", "transform", "transform"]
    assert server.resume_points == {}
    assert len(server.alerts) == 1


def test_each_run_starts_at_the_first_step_and_runs_share_no_resume_step():
    server = Server(three_steps(PASS, FAIL, SKIP))
    job = server.definitions().resolve_job_def("orders")

    with DagsterInstance.ephemeral() as instance:
        job.execute_in_process(instance=instance, raise_on_error=False)
        job.execute_in_process(instance=instance, raise_on_error=False)

    assert server.resumes == [None, "transform", "transform", "transform"] * 2
    assert server.resume_points == {}


def test_a_resume_step_kept_for_another_run_is_neither_used_nor_dropped():
    server = Server(three_steps(PASS, FAIL, SKIP), three_steps(EARLIER, PASS, PASS))
    server.resume_points["another-run"] = "reverse"

    assert execute(server).success
    assert server.resumes == [None, "transform"]
    assert server.resume_points == {"another-run": "reverse"}


def test_a_resumed_attempt_writes_no_resume_step_to_tags_or_metadata():
    server = Server(three_steps(PASS, FAIL, SKIP), three_steps(EARLIER, PASS, PASS))

    with DagsterInstance.ephemeral() as instance:
        outcome = execute(server, instance)
        stored = instance.get_run_by_id(outcome.run_id)

    assert stored is not None
    assert {key for key in stored.tags if not key.startswith("dagster/")} == {
        RELEASE_TAG,
        PIPELINE_TAG,
    }
    assert "transform" not in stored.tags.values()
    (output,) = [event for event in outcome.all_node_events if event.is_successful_output]
    stored_metadata = {key: v.value for key, v in output.step_output_data.metadata.items()}
    assert stored_metadata == {
        "extract": "passed_earlier",
        "transform": "passed",
        "reverse": "passed",
    }


def test_a_passing_run_never_alerts_and_stores_each_step_status_as_metadata():
    server = Server(passed())

    result = execute(server)

    assert result.success
    assert server.alerts == []
    (output,) = [event for event in result.all_node_events if event.is_successful_output]
    stored = {key: value.value for key, value in output.step_output_data.metadata.items()}
    assert stored == {"extract": "passed", "model": "passed"}


def test_the_failure_carries_the_step_error_and_step_statuses_only():
    result = execute(Server(check_failed()))

    failure = result.failure_data_for_node("run_orders").user_failure_data
    assert failure.description == CHECK_FAILED
    stored = {key: value.value for key, value in failure.metadata.items()}
    assert stored == {"extract": "check_failed", "model": "skipped"}


def test_a_failure_without_an_error_message_names_the_failing_step():
    result = execute(Server(check_failed(error=None)))

    failure = result.failure_data_for_node("run_orders").user_failure_data
    assert failure.description == "Pipeline orders: Step extract check_failed"


def resumed() -> Iterator[RunResult]:
    yield three_steps(PASS, FAIL, SKIP)
    yield three_steps(EARLIER, PASS, PASS)


@pytest.mark.parametrize(
    "outcomes",
    [lambda: iter([passed()]), lambda: iter([check_failed()]), lambda: iter([unreachable()] * 4)]
    + [resumed],
    ids=["passed", "check_failed", "unreachable", "resumed"],
)
def test_no_secret_reaches_dagster_storage(
    outcomes: Callable[[], Iterator[RunResult]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = tmp_path / "dagster_home"
    home.mkdir()
    monkeypatch.setenv("DAGSTER_HOME", str(home))
    secrets = {"SHOP_PASSWORD": SECRET}
    read: list[str] = []
    results = outcomes()

    def run(name: str, resume_from: str | None) -> RunResult:
        read.append(secrets["SHOP_PASSWORD"])
        return next(results)

    job = build_server_definitions(
        [ServedPipeline("orders", "orders", Schedule.parse("hourly"))],
        "UTC",
        run=run,
        on_failure=lambda result: None,
        release=RELEASE,
        warehouse_type="postgres",
        retry_delay_seconds=0,
    ).resolve_job_def("orders")
    with DagsterInstance.get() as instance:
        job.execute_in_process(instance=instance, raise_on_error=False)

    assert read
    files = [path.read_bytes() for path in home.rglob("*") if path.is_file()]
    assert files
    assert all(SECRET.encode() not in content for content in files)


def test_a_run_and_its_retries_are_tagged_with_the_release_folder():
    server = Server(unreachable(), passed())

    with DagsterInstance.ephemeral() as instance:
        outcome = execute(server, instance)
        stored = instance.get_run_by_id(outcome.run_id)

    assert outcome.success
    assert server.runs == ["orders", "orders"]
    assert stored is not None
    assert stored.tags[RELEASE_TAG] == RELEASE


def test_the_default_retry_delay_is_five_minutes():
    default = inspect.signature(build_server_definitions).parameters["retry_delay_seconds"].default

    assert default == 300


PLAIN_WORDS = [
    "hourly",
    "daily at 00:00",
    "daily at 02:00",
    "daily at 23:59",
    *(f"weekly on {day} at 06:30" for day in WEEKDAYS),
]
DOMAIN_CRONS = [
    "* * * * *",
    "*/15 * * * *",
    "0 */2 * * *",
    "0 9-17 * * 1-5",
    "0 9-17/2 * * *",
    "0,30 * * * *",
    "5,10,15 1,13 * * *",
    "0 0 1 * *",
    "0 0 1 1 *",
    "0 0 29 2 *",
    "0 0 31 1-12/2 *",
    "59 23 31 12 6",
    "0 0 1-7 * 0",
]
REJECTED_BY_BOTH = ["*/0 * * * *", "1,,2 * * * *", "0 0 30 2 *", "0 0 31 2 *"]


@pytest.mark.parametrize("text", PLAIN_WORDS + DOMAIN_CRONS)
def test_dagster_accepts_every_cron_the_domain_accepts(text: str):
    assert is_valid_cron_string(Schedule.parse(text).cron)


@pytest.mark.parametrize("cron", REJECTED_BY_BOTH)
def test_the_domain_and_dagster_both_reject_impossible_crons(cron: str):
    assert not is_valid_cron_string(cron)
    with pytest.raises(ValidationError):
        Schedule.parse(cron)


def status_of(instance: DagsterInstance, job_name: str) -> DagsterRunStatus:
    (run,) = instance.get_runs(filters=RunsFilter(job_name=job_name))
    return instance.get_run_by_id(run.run_id).status


def seed_every_status(instance: DagsterInstance) -> None:
    for status in DagsterRunStatus:
        add_run(instance, status.value.lower(), status)


def test_the_sweep_fails_only_starting_and_started_runs(instance: DagsterInstance):
    seed_every_status(instance)
    notified: list[str] = []

    cleared = clear_stale_runs(instance, notified.append)

    assert sorted(cleared) == ["started", "starting"]
    assert sorted(notified) == ["started", "starting"]
    for status in DagsterRunStatus:
        expected = (
            DagsterRunStatus.FAILURE
            if status in (DagsterRunStatus.STARTING, DagsterRunStatus.STARTED)
            else status
        )
        assert status_of(instance, status.value.lower()) == expected


def test_a_second_sweep_clears_nothing_and_alerts_nobody(instance: DagsterInstance):
    seed_every_status(instance)
    clear_stale_runs(instance, lambda pipeline: None)
    notified: list[str] = []

    assert clear_stale_runs(instance, notified.append) == []
    assert notified == []


def test_a_sweep_with_no_stale_runs_alerts_nobody(instance: DagsterInstance):
    add_run(instance, "orders", DagsterRunStatus.SUCCESS)
    add_run(instance, "customers", DagsterRunStatus.QUEUED)
    notified: list[str] = []

    assert clear_stale_runs(instance, notified.append) == []
    assert notified == []


def test_the_sweep_writes_a_run_failure_event_with_fixed_text(instance: DagsterInstance):
    add_run(instance, "orders", DagsterRunStatus.STARTED)

    clear_stale_runs(instance, lambda pipeline: None)

    (run,) = instance.get_runs()
    (failure,) = [
        entry.dagster_event
        for entry in instance.all_logs(run.run_id)
        if entry.is_dagster_event and entry.dagster_event.event_type_value == "PIPELINE_FAILURE"
    ]
    assert failure.message == STALE_RUN_FAILURE


def test_every_run_is_failed_before_the_first_alert(instance: DagsterInstance):
    add_run(instance, "orders", DagsterRunStatus.STARTED)
    add_run(instance, "customers", DagsterRunStatus.STARTING)
    seen: list[tuple[str, DagsterRunStatus, DagsterRunStatus]] = []

    def notify(pipeline: str) -> None:
        seen.append((pipeline, status_of(instance, "orders"), status_of(instance, "customers")))
        raise ConnectionRefusedError("https://hooks.example/token")

    with pytest.raises(ConnectionRefusedError):
        clear_stale_runs(instance, notify)

    assert len(seen) == 1
    assert seen[0][1:] == (DagsterRunStatus.FAILURE, DagsterRunStatus.FAILURE)
    assert status_of(instance, "orders") == DagsterRunStatus.FAILURE
    assert status_of(instance, "customers") == DagsterRunStatus.FAILURE


class SecretLeakingSender:
    def send(self, alert: object) -> None:
        raise ConnectionRefusedError(f"https://hooks.example/{SECRET}")


def test_no_secret_reaches_dagster_storage_or_the_line_after_a_sweep(tmp_path: Path):
    home = tmp_path / "dagster_home"
    home.mkdir()
    lines: list[str | None] = []
    with DagsterInstance.local_temp(str(home)) as instance:
        add_run(instance, "orders", DagsterRunStatus.STARTED)
        add_run(instance, "customers", DagsterRunStatus.STARTING)

        cleared = clear_stale_runs(
            instance,
            lambda pipeline: lines.append(
                notify_stale_run(pipeline, "prod", SecretLeakingSender())
            ),
        )

    assert sorted(cleared) == ["customers", "orders"]
    assert lines == ["alert could not be sent (ConnectionRefusedError)"] * 2
    files = [path.read_bytes() for path in home.rglob("*") if path.is_file()]
    assert files
    assert all(SECRET.encode() not in content for content in files)
    assert all(b"hooks.example" not in content for content in files)


def freshness_definitions(check: Callable[[], str | None] | None, **interval: int) -> Definitions:
    return build_server_definitions(
        [ServedPipeline("orders", "orders", Schedule.parse("daily at 02:00"))],
        "Europe/Berlin",
        run=Server(passed()).run,
        on_failure=lambda _: None,
        release=RELEASE,
        warehouse_type="postgres",
        check_freshness=check,
        **interval,
    )


def freshness_sensor(check: Callable[[], str | None]) -> SensorDefinition:
    return freshness_definitions(check).get_repository_def().get_sensor_def(FRESHNESS_SENSOR)


def freshness_tick(check: Callable[[], str | None]) -> SensorExecutionData:
    return freshness_sensor(check).evaluate_tick(build_sensor_context())


def sensor_names(definitions: Definitions) -> list[str]:
    return [sensor.name for sensor in definitions.sensors or []]


def test_without_a_freshness_check_the_history_purge_is_the_only_sensor():
    assert sensor_names(freshness_definitions(None)) == [HISTORY_PURGE_SENSOR]
    assert sensor_names(two_pipelines()) == [HISTORY_PURGE_SENSOR]


@pytest.mark.parametrize(
    ("interval", "expected"),
    [({}, DEFAULT_FRESHNESS_INTERVAL_SECONDS), ({"freshness_interval_seconds": 10}, 10)],
)
def test_the_freshness_sensor_starts_running_at_its_interval(interval, expected):
    sensor = (
        freshness_definitions(lambda: None, **interval)
        .get_repository_def()
        .get_sensor_def(FRESHNESS_SENSOR)
    )
    assert sensor.default_status == DefaultSensorStatus.RUNNING
    assert sensor.minimum_interval_seconds == expected
    assert DEFAULT_FRESHNESS_INTERVAL_SECONDS == 60
    assert sensor.targets == []


def test_definitions_with_the_jobless_freshness_sensor_load():
    definitions = freshness_definitions(lambda: None)

    Definitions.validate_loadable(definitions)
    repository = definitions.get_repository_def()
    assert repository.get_sensor_def(FRESHNESS_SENSOR).name == FRESHNESS_SENSOR
    assert [job.name for job in repository.get_all_jobs()] == ["orders"]
    assert repository.get_schedule_def("orders_schedule").job_name == "orders"


def test_a_tick_reports_the_checkers_text():
    data = freshness_tick(lambda: "freshness of orders.orders: alert could not be sent (URLError)")

    assert data.run_requests == []
    assert data.skip_message == "freshness of orders.orders: alert could not be sent (URLError)"


def test_a_tick_with_nothing_to_report_still_says_it_checked():
    calls: list[str] = []

    def check() -> None:
        calls.append("checked")

    data = freshness_tick(check)

    assert data.skip_message == NOTHING_TO_REPORT
    assert calls == ["checked"]


def test_a_raising_checker_becomes_a_type_only_line():
    def check() -> str:
        raise RuntimeError("postgresql://user:pw@host/warehouse")

    data = freshness_tick(check)

    assert data.skip_message == "freshness check failed (RuntimeError)"
    assert "pw" not in data.skip_message
    assert "postgresql" not in data.skip_message


SERVER_FOLDER = Path("/srv/adops")
WEBHOOK_URL = "https://hooks.example/services/SENTINEL_TOKEN"


class RecordingSender:
    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.attempts = 0
        self.sent: list[Alert] = []

    def send(self, alert: Alert) -> None:
        self.attempts += 1
        if self.failures:
            self.failures -= 1
            raise ConnectionError(WEBHOOK_URL)
        self.sent.append(alert)


@pytest.fixture
def disk(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Used percents the disk reports, one per measurement."""
    readings: list[int] = []

    def usage(_: object) -> SimpleNamespace:
        used = readings.pop(0)
        return SimpleNamespace(total=100, used=used, free=100 - used)

    monkeypatch.setattr(dagster_server.shutil, "disk_usage", usage)
    return readings


def disk_sensor(sender: RecordingSender | None, threshold: int = 85) -> SensorDefinition:
    definitions = build_server_definitions(
        [ServedPipeline("orders", "orders", Schedule.parse("daily at 02:00"))],
        "Europe/Berlin",
        run=Server(passed()).run,
        on_failure=lambda _: None,
        release=RELEASE,
        warehouse_type="postgres",
        check_disk=DiskCheck(SERVER_FOLDER, threshold, lambda: sender),
    )
    return definitions.get_repository_def().get_sensor_def(DISK_SENSOR)


def disk_ticks(sensor: SensorDefinition, ticks: int, cursor: str | None = None) -> list[str]:
    """Runs ticks the way the daemon does: each starts from the cursor the last one left."""
    messages = []
    for _ in range(ticks):
        data = sensor.evaluate_tick(build_sensor_context(cursor=cursor))
        assert data.run_requests == []
        cursor = data.cursor
        messages.append(data.skip_message or "")
    return messages


def test_the_disk_sensor_runs_every_minute_once_wired():
    sensor = disk_sensor(RecordingSender())

    assert sensor.minimum_interval_seconds == DISK_INTERVAL_SECONDS == 60
    assert sensor.default_status == DefaultSensorStatus.RUNNING
    assert sensor.targets == []
    assert sensor_names(freshness_definitions(None)) == [HISTORY_PURGE_SENSOR]


def test_a_filling_then_emptying_disk_sends_one_alert_then_one_recovery_notice(disk):
    sender = RecordingSender()
    disk.extend([50, 86, 90, 95, 70, 60])

    messages = disk_ticks(disk_sensor(sender), 6)

    assert sender.sent == [DiskAlert(86, 85), DiskRecoveredNotice(70, 85)]
    assert messages == [
        "disk 50% full, Disk Alert at 85%",
        "disk 86% full, Disk Alert at 85%: Disk Alert sent",
        "disk 90% full, Disk Alert at 85%",
        "disk 95% full, Disk Alert at 85%",
        "disk 70% full, Disk Alert at 85%: Recovery Notice sent",
        "disk 60% full, Disk Alert at 85%",
    ]


def test_a_disk_flapping_at_the_threshold_alerts_each_time_it_crosses(disk):
    sender = RecordingSender()
    disk.extend([85, 84, 85])

    disk_ticks(disk_sensor(sender), 3)

    assert sender.sent == [DiskAlert(85, 85), DiskRecoveredNotice(84, 85), DiskAlert(85, 85)]


def test_a_restart_with_an_alert_outstanding_sends_nothing_while_the_disk_stays_full(disk):
    sender = RecordingSender()
    disk.append(95)

    disk_ticks(disk_sensor(sender), 1, cursor=DISK_ALERTED)

    assert sender.attempts == 0


@pytest.mark.parametrize("cursor", [None, "garbage", '{"alerted": true}'])
def test_a_missing_or_unknown_cursor_reads_as_no_alert_outstanding(disk, cursor):
    sender = RecordingSender()
    disk.append(90)

    disk_ticks(disk_sensor(sender), 1, cursor=cursor)

    assert sender.sent == [DiskAlert(90, 85)]


def test_a_failed_send_keeps_the_cursor_and_is_retried_next_tick(disk):
    sender = RecordingSender(failures=1)
    disk.extend([90, 90])
    sensor = disk_sensor(sender)

    first = sensor.evaluate_tick(build_sensor_context())
    second = sensor.evaluate_tick(build_sensor_context(cursor=first.cursor))

    assert first.cursor is None
    assert first.skip_message == (
        "disk 90% full, Disk Alert at 85%: alert could not be sent (ConnectionError)"
    )
    assert WEBHOOK_URL not in (first.skip_message or "")
    assert str(SERVER_FOLDER) not in (first.skip_message or "")
    assert second.cursor == DISK_ALERTED
    assert sender.attempts == 2
    assert sender.sent == [DiskAlert(90, 85)]


def test_without_an_alert_webhook_a_tick_measures_nothing(disk):
    messages = disk_ticks(disk_sensor(None), 1)

    assert messages == ["no alert webhook set"]


def test_a_failed_measurement_reports_only_its_type(monkeypatch):
    def missing(path: object) -> SimpleNamespace:
        raise FileNotFoundError(str(path))

    monkeypatch.setattr(dagster_server.shutil, "disk_usage", missing)

    assert disk_ticks(disk_sensor(RecordingSender()), 1) == [
        "disk check failed (FileNotFoundError)"
    ]


def test_the_sensor_measures_the_server_folder(monkeypatch):
    paths: list[object] = []

    def usage(path: object) -> SimpleNamespace:
        paths.append(path)
        return SimpleNamespace(total=100, used=10, free=90)

    monkeypatch.setattr(dagster_server.shutil, "disk_usage", usage)

    disk_ticks(disk_sensor(RecordingSender()), 1)

    assert paths == [SERVER_FOLDER]


@pytest.mark.parametrize(
    ("total", "used", "free", "expected"),
    [(100, 80, 15, 85), (1000, 841, 159, 85), (1000, 850, 150, 85), (100, 0, 100, 0)],
)
def test_use_is_rounded_up_from_used_over_used_plus_free_as_df_does(
    monkeypatch, total, used, free, expected
):
    monkeypatch.setattr(
        dagster_server.shutil,
        "disk_usage",
        lambda _: SimpleNamespace(total=total, used=used, free=free),
    )

    assert disk_used_percent(Path("/srv/adops")) == expected


@pytest.mark.skipif(
    sys.platform == "darwin",
    reason="APFS df counts one volume's blocks while statvfs counts the whole container",
)
def test_the_measured_use_matches_df(tmp_path: Path):
    df = subprocess.run(
        ["df", "-P", str(tmp_path)], capture_output=True, text=True, check=True
    ).stdout
    reported = int(df.splitlines()[1].split()[4].rstrip("%"))

    assert abs(disk_used_percent(tmp_path) - reported) <= 1


def heartbeat_definitions(beat: Callable[[], str]) -> Definitions:
    return build_server_definitions(
        [ServedPipeline("orders", "orders", Schedule.parse("daily at 02:00"))],
        "Europe/Berlin",
        run=Server(passed()).run,
        on_failure=lambda _: None,
        release=RELEASE,
        warehouse_type="postgres",
        heartbeat=beat,
    )


def heartbeat_sensor(beat: Callable[[], str]) -> SensorDefinition:
    return heartbeat_definitions(beat).get_repository_def().get_sensor_def(HEARTBEAT_SENSOR)


def test_heartbeat_sensor_runs_every_minute_once_wired():
    definitions = heartbeat_definitions(lambda: "heartbeat sent")

    Definitions.validate_loadable(definitions)
    sensor = definitions.get_repository_def().get_sensor_def(HEARTBEAT_SENSOR)
    assert sensor_names(definitions) == [HISTORY_PURGE_SENSOR, HEARTBEAT_SENSOR]
    assert sensor.minimum_interval_seconds == HEARTBEAT_INTERVAL_SECONDS == 60
    assert sensor.default_status == DefaultSensorStatus.RUNNING
    assert sensor.targets == []


@pytest.mark.parametrize(
    "text", ["heartbeat sent", "no heartbeat URL set", "heartbeat failed: HTTPError"]
)
def test_heartbeat_tick_reports_the_pingers_text_and_requests_no_run(text):
    calls: list[int] = []

    def beat() -> str:
        calls.append(1)
        return text

    sensor = heartbeat_sensor(beat)
    assert calls == []
    data = sensor.evaluate_tick(build_sensor_context())

    assert calls == [1]
    assert data.run_requests == []
    assert data.skip_message == text


def test_heartbeat_failure_raised_by_the_callable_keeps_only_its_type():
    def beat() -> str:
        raise ValueError("https://hooks.example/ping/SENTINEL_TOKEN in .env")

    data = heartbeat_sensor(beat).evaluate_tick(build_sensor_context())

    assert data.skip_message == "heartbeat failed: ValueError"
    assert "SENTINEL_TOKEN" not in (data.skip_message or "")


def test_the_checker_runs_on_every_tick_not_at_load():
    calls: list[int] = []

    def check() -> None:
        calls.append(1)

    sensor = freshness_sensor(check)
    assert calls == []
    sensor.evaluate_tick(build_sensor_context())
    sensor.evaluate_tick(build_sensor_context())
    assert calls == [1, 1]


PROCESS_EXITED = "Run worker process exited unexpectedly."


def run_failure(instance: DagsterInstance, run_id: str):
    (failure,) = [
        entry.dagster_event
        for entry in instance.all_logs(run_id)
        if entry.is_dagster_event and entry.dagster_event.event_type_value == "PIPELINE_FAILURE"
    ]
    return failure


def lost_run(instance: DagsterInstance, message: str = PROCESS_EXITED) -> str:
    add_run(instance, "orders", DagsterRunStatus.STARTED)
    (run,) = instance.get_runs()
    instance.report_run_failed(run, message=message)
    return run.run_id


def test_a_run_that_failed_with_no_failed_step_lost_its_worker(instance: DagsterInstance):
    run_id = lost_run(instance)

    assert worker_lost(instance, run_id, run_failure(instance, run_id).message)


def test_a_run_the_sweep_marked_failed_did_not_lose_its_worker(instance: DagsterInstance):
    add_run(instance, "orders", DagsterRunStatus.STARTED)
    clear_stale_runs(instance, lambda pipeline: None)
    (run,) = instance.get_runs()

    assert run_failure(instance, run.run_id).message == STALE_RUN_FAILURE
    assert not worker_lost(instance, run.run_id, STALE_RUN_FAILURE)


def test_a_run_whose_step_failed_did_not_lose_its_worker():
    server = Server(check_failed())
    with DagsterInstance.ephemeral() as instance:
        outcome = execute(server, instance)
        message = run_failure(instance, outcome.run_id).message

        assert not outcome.success
        assert not worker_lost(instance, outcome.run_id, message)
    assert len(server.alerts) == 1


def worker_lost_definitions(notified: list[str]) -> Definitions:
    return build_server_definitions(
        [ServedPipeline("orders", "orders", Schedule.parse("daily at 02:00"))],
        "Europe/Berlin",
        run=Server(passed()).run,
        on_failure=lambda _: None,
        release=RELEASE,
        warehouse_type="postgres",
        on_worker_lost=notified.append,
    )


def evaluate_worker_lost(definitions: Definitions, instance: DagsterInstance, run_id: str) -> None:
    sensor = definitions.get_repository_def().get_sensor_def(WORKER_LOST_SENSOR)
    run = instance.get_run_by_id(run_id)
    assert run is not None
    context = build_run_status_sensor_context(
        sensor_name=WORKER_LOST_SENSOR,
        dagster_event=run_failure(instance, run_id),
        dagster_instance=instance,
        dagster_run=run,
    ).for_run_failure()
    sensor(context)


def test_the_worker_lost_sensor_starts_running_by_itself():
    definitions = worker_lost_definitions([])

    Definitions.validate_loadable(definitions)
    sensor = definitions.get_repository_def().get_sensor_def(WORKER_LOST_SENSOR)
    assert sensor.default_status == DefaultSensorStatus.RUNNING


def test_the_worker_lost_sensor_reports_a_run_whose_process_stopped(instance: DagsterInstance):
    notified: list[str] = []
    run_id = lost_run(instance)

    evaluate_worker_lost(worker_lost_definitions(notified), instance, run_id)

    assert notified == ["orders"]


def test_the_worker_lost_sensor_skips_a_run_the_sweep_already_alerted_for(
    instance: DagsterInstance,
):
    notified: list[str] = []
    run_id = lost_run(instance, STALE_RUN_FAILURE)

    evaluate_worker_lost(worker_lost_definitions(notified), instance, run_id)

    assert notified == []


def add_cli_run(
    instance: DagsterInstance, job_name: str = "orders", environment: str | None = "stage"
) -> str:
    """A STARTED run as `adops run` stores it once it holds its Run Liveness Lock."""
    tags = {LIVENESS_TAG: LIVENESS_HELD}
    if environment is not None:
        tags[ENVIRONMENT_TAG] = environment
    run = create_run_for_test(
        instance, job_name=job_name, status=DagsterRunStatus.STARTED, tags=tags
    )
    return run.run_id


class FakeProbe:
    """Answers dead for every run but those in `alive`; `during` runs while the lock is held."""

    def __init__(
        self,
        alive: frozenset[str] = frozenset(),
        during: Callable[[DagsterInstance, str], object] | None = None,
    ) -> None:
        self.alive = alive
        self.during = during
        self.calls: list[str] = []

    @contextmanager
    def __call__(self, instance: DagsterInstance, run_id: str) -> Iterator[bool]:
        self.calls.append(run_id)
        if self.during is not None:
            self.during(instance, run_id)
        yield run_id not in self.alive


def dead_run_definitions(
    notified: list[tuple[str, str]], probe: Callable, **interval: int
) -> Definitions:
    return build_server_definitions(
        [ServedPipeline("orders", "orders", Schedule.parse("daily at 02:00"))],
        "Europe/Berlin",
        run=Server(passed()).run,
        on_failure=lambda _: None,
        release=RELEASE,
        warehouse_type="postgres",
        on_dead_run=lambda pipeline, environment: notified.append((pipeline, environment)),
        probe=probe,
        **interval,
    )


def dead_run_tick(definitions: Definitions, instance: DagsterInstance) -> SensorExecutionData:
    sensor = definitions.get_repository_def().get_sensor_def(DEAD_RUN_SENSOR)
    return sensor.evaluate_tick(build_sensor_context(instance=instance))


def status_by_id(instance: DagsterInstance, run_id: str) -> DagsterRunStatus:
    run = instance.get_run_by_id(run_id)
    assert run is not None
    return run.status


def test_the_dead_run_sensor_starts_running_by_itself_at_its_interval():
    for interval, expected in (({}, 60), ({"dead_run_interval_seconds": 10}, 10)):
        definitions = dead_run_definitions([], FakeProbe(), **interval)

        Definitions.validate_loadable(definitions)
        sensor = definitions.get_repository_def().get_sensor_def(DEAD_RUN_SENSOR)
        assert sensor.default_status == DefaultSensorStatus.RUNNING
        assert sensor.minimum_interval_seconds == expected
        assert sensor.targets == []
    assert DEFAULT_DEAD_RUN_INTERVAL_SECONDS == 60


def test_a_dead_cli_run_is_marked_failed_and_alerted_once_over_three_ticks(
    instance: DagsterInstance,
):
    run_id = add_cli_run(instance)
    notified: list[tuple[str, str]] = []
    definitions = dead_run_definitions(notified, FakeProbe())

    messages = [dead_run_tick(definitions, instance).skip_message for _ in range(3)]

    assert notified == [("orders", "stage")]
    assert messages == [f"Pipeline orders: {DEAD_RUN_MESSAGE}", NO_DEAD_RUNS, NO_DEAD_RUNS]
    assert status_by_id(instance, run_id) == DagsterRunStatus.FAILURE
    assert run_failure(instance, run_id).message == DEAD_RUN_FAILURE


def test_the_alert_names_the_environment_from_the_runs_own_tag(instance: DagsterInstance):
    add_cli_run(instance, "orders", "prod")
    add_cli_run(instance, "customers", None)
    notified: list[tuple[str, str]] = []

    dead_run_tick(dead_run_definitions(notified, FakeProbe()), instance)

    assert sorted(notified) == [("customers", "unknown"), ("orders", "prod")]


def test_untagged_daemon_and_dev_runs_are_never_probed(instance: DagsterInstance):
    add_run(instance, "orders", DagsterRunStatus.STARTED)
    dev = create_run_for_test(instance, job_name="dev", status=DagsterRunStatus.STARTED)
    probe = FakeProbe()
    notified: list[tuple[str, str]] = []

    data = dead_run_tick(dead_run_definitions(notified, probe), instance)

    assert probe.calls == []
    assert notified == []
    assert data.skip_message == NO_DEAD_RUNS
    assert status_of(instance, "orders") == DagsterRunStatus.STARTED
    assert status_by_id(instance, dev.run_id) == DagsterRunStatus.STARTED


def test_only_started_tagged_runs_are_listed(instance: DagsterInstance):
    for status in DagsterRunStatus:
        if status not in (DagsterRunStatus.STARTED, DagsterRunStatus.QUEUED):
            create_run_for_test(
                instance,
                job_name=status.value.lower(),
                status=status,
                tags={LIVENESS_TAG: LIVENESS_HELD},
            )
    started = add_cli_run(instance)
    probe = FakeProbe()

    dead_run_tick(dead_run_definitions([], probe), instance)

    assert probe.calls == [started]


def finish(instance: DagsterInstance, run_id: str) -> None:
    run = instance.get_run_by_id(run_id)
    assert run is not None
    instance.report_dagster_event(
        DagsterEvent(DagsterEventType.RUN_SUCCESS.value, job_name=run.job_name), run_id
    )


def test_a_run_that_finished_before_the_probe_answered_stays_as_it_finished(
    instance: DagsterInstance,
):
    run_id = add_cli_run(instance)
    notified: list[tuple[str, str]] = []

    data = dead_run_tick(dead_run_definitions(notified, FakeProbe(during=finish)), instance)

    assert status_by_id(instance, run_id) == DagsterRunStatus.SUCCESS
    assert notified == []
    assert data.skip_message == NO_DEAD_RUNS


def test_a_run_deleted_before_the_probe_answered_is_skipped(instance: DagsterInstance):
    add_cli_run(instance)
    notified: list[tuple[str, str]] = []

    def delete(instance: DagsterInstance, run_id: str) -> None:
        instance.delete_run(run_id)

    dead_run_tick(dead_run_definitions(notified, FakeProbe(during=delete)), instance)

    assert notified == []


def lock_probe(dsn: str) -> Callable:
    return lambda _instance, run_id: probe_dead(dsn, run_id)


def test_a_live_run_waiting_on_the_dbt_lock_is_never_marked(
    instance: DagsterInstance, postgres_warehouse
):
    run_id = add_cli_run(instance)
    notified: list[tuple[str, str]] = []
    definitions = dead_run_definitions(notified, lock_probe(postgres_warehouse.dsn))
    waits: list[str | None] = []
    clock = iter(range(100))

    def tick_while_waiting(_seconds: float) -> None:
        waits.append(dead_run_tick(definitions, instance).skip_message)

    with (
        dbt_lock(postgres_warehouse.connection, timeout=1, environment="stage"),
        hold_liveness_lock(postgres_warehouse.dsn, run_id),
        pytest.raises(WarehouseLocked),
        dbt_lock(
            postgres_warehouse.connection,
            timeout=4,
            sleep=tick_while_waiting,
            monotonic=lambda: next(clock),
            environment="stage",
        ),
    ):
        pass

    assert waits == [NO_DEAD_RUNS] * 3
    assert status_by_id(instance, run_id) == DagsterRunStatus.STARTED
    assert notified == []


def test_a_live_run_in_a_long_sync_is_never_marked(instance: DagsterInstance, postgres_warehouse):
    run_id = add_cli_run(instance)
    notified: list[tuple[str, str]] = []
    definitions = dead_run_definitions(notified, lock_probe(postgres_warehouse.dsn))

    with hold_liveness_lock(postgres_warehouse.dsn, run_id):
        for _ in range(3):
            postgres_warehouse.rows("SELECT pg_sleep(0.05)")
            assert dead_run_tick(definitions, instance).skip_message == NO_DEAD_RUNS

    assert status_by_id(instance, run_id) == DagsterRunStatus.STARTED
    assert notified == []


def test_a_cli_run_whose_lock_holder_exited_is_marked_on_the_next_tick(
    instance: DagsterInstance, postgres_warehouse
):
    run_id = add_cli_run(instance)
    notified: list[tuple[str, str]] = []
    definitions = dead_run_definitions(notified, lock_probe(postgres_warehouse.dsn))
    with hold_liveness_lock(postgres_warehouse.dsn, run_id):
        dead_run_tick(definitions, instance)

    dead_run_tick(definitions, instance)

    assert status_by_id(instance, run_id) == DagsterRunStatus.FAILURE
    assert notified == [("orders", "stage")]


def test_the_schedule_runs_again_once_the_dead_run_is_marked(instance: DagsterInstance):
    add_cli_run(instance)
    definitions = dead_run_definitions([], FakeProbe())

    assert isinstance(tick(instance, definitions).skip_message, str)
    assert tick(instance, definitions).run_requests == []

    dead_run_tick(definitions, instance)

    assert len(tick(instance, definitions).run_requests or []) == 1


def test_the_worker_lost_sensor_sends_nothing_for_a_run_the_dead_run_sensor_failed(
    instance: DagsterInstance,
):
    run_id = add_cli_run(instance)
    dead_run_tick(dead_run_definitions([], FakeProbe()), instance)
    lost: list[str] = []

    evaluate_worker_lost(worker_lost_definitions(lost), instance, run_id)

    assert run_failure(instance, run_id).message == DEAD_RUN_FAILURE
    assert not worker_lost(instance, run_id, DEAD_RUN_FAILURE)
    assert lost == []


def test_the_sensor_then_the_sweep_alert_exactly_once_in_total(instance: DagsterInstance):
    run_id = add_cli_run(instance)
    by_sensor: list[tuple[str, str]] = []
    by_sweep: list[str] = []

    dead_run_tick(dead_run_definitions(by_sensor, FakeProbe()), instance)
    clear_stale_runs(instance, by_sweep.append, FakeProbe())

    assert len(by_sensor) + len(by_sweep) == 1
    assert status_by_id(instance, run_id) == DagsterRunStatus.FAILURE


def test_the_sweep_leaves_a_cli_run_whose_lock_is_held(instance: DagsterInstance):
    run_id = add_cli_run(instance)
    probe = FakeProbe(alive=frozenset({run_id}))
    notified: list[str] = []

    assert clear_stale_runs(instance, notified.append, probe) == []
    assert notified == []
    assert probe.calls == [run_id]
    assert status_by_id(instance, run_id) == DagsterRunStatus.STARTED


def test_the_sweep_fails_a_dead_cli_run_and_probes_no_daemon_run(instance: DagsterInstance):
    cli = add_cli_run(instance, "customers")
    add_run(instance, "orders", DagsterRunStatus.STARTED)
    probe = FakeProbe()
    notified: list[str] = []

    cleared = clear_stale_runs(instance, notified.append, probe)

    assert sorted(cleared) == ["customers", "orders"]
    assert sorted(notified) == ["customers", "orders"]
    assert probe.calls == [cli]
    assert run_failure(instance, cli).message == STALE_RUN_FAILURE


def test_the_sweep_leaves_a_cli_run_it_cannot_probe(instance: DagsterInstance):
    run_id = add_cli_run(instance)
    notified: list[str] = []

    assert clear_stale_runs(instance, notified.append) == []
    assert notified == []
    assert status_by_id(instance, run_id) == DagsterRunStatus.STARTED


def test_probe_run_needs_postgres_run_storage(instance: DagsterInstance):
    with pytest.raises(LivenessUnavailable):
        probe_run(instance, "any")


def test_probe_run_probes_the_run_storage_postgres(postgres_warehouse):
    storage = SimpleNamespace(run_storage=SimpleNamespace(postgres_url=postgres_warehouse.dsn))
    on_postgres = cast(DagsterInstance, storage)
    run_id = "6a1f3c2e-0b7d-4e59-8c14-3d2e9f7a5b60"

    with probe_run(on_postgres, run_id) as dead:
        assert dead is True
    with hold_liveness_lock(postgres_warehouse.dsn, run_id), probe_run(on_postgres, run_id) as dead:
        assert dead is False


DSN_SECRET = "postgresql://liveness_user:s3cr3t-dead-run@liveness-host.invalid/dagster"


def test_a_raising_probe_becomes_its_type_name_and_other_runs_still_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    home = tmp_path / "dagster_home"
    home.mkdir()
    notified: list[tuple[str, str]] = []
    with DagsterInstance.local_temp(str(home)) as instance:
        broken = add_cli_run(instance, "orders")
        healthy = add_cli_run(instance, "customers")

        @contextmanager
        def probe(_instance: DagsterInstance, run_id: str) -> Iterator[bool]:
            if run_id == broken:
                raise ConnectionRefusedError(DSN_SECRET)
            yield True

        with caplog.at_level(logging.DEBUG):
            data = dead_run_tick(dead_run_definitions(notified, probe), instance)
        assert status_by_id(instance, broken) == DagsterRunStatus.STARTED
        assert status_by_id(instance, healthy) == DagsterRunStatus.FAILURE
        texts = [
            f"{run.tags} {entry.message}"
            for run in instance.get_runs()
            for entry in instance.all_logs(run.run_id)
        ]

    assert notified == [("customers", "stage")]
    assert sorted((data.skip_message or "").splitlines()) == sorted(
        ["ConnectionRefusedError", f"Pipeline customers: {DEAD_RUN_MESSAGE}"]
    )
    files = [path.read_bytes() for path in home.rglob("*") if path.is_file()]
    assert files
    for secret in ("s3cr3t", "liveness-host", "liveness_user"):
        assert all(secret.encode() not in content for content in files)
        assert all(secret not in text for text in texts)
        assert secret not in caplog.text


def test_a_lone_raising_probe_skips_with_exactly_its_type_name(instance: DagsterInstance):
    add_cli_run(instance)

    @contextmanager
    def probe(_instance: DagsterInstance, _run_id: str) -> Iterator[bool]:
        raise LivenessUnavailable()
        yield True

    data = dead_run_tick(dead_run_definitions([], probe), instance)

    assert data.skip_message == "LivenessUnavailable"


def test_a_raising_notifier_still_leaves_the_run_failed(instance: DagsterInstance):
    run_id = add_cli_run(instance)

    def notify(pipeline: str, environment: str) -> None:
        raise ConnectionRefusedError("https://hooks.example/token")

    definitions = build_server_definitions(
        [ServedPipeline("orders", "orders", None)],
        "Europe/Berlin",
        run=Server(passed()).run,
        on_failure=lambda _: None,
        release=RELEASE,
        warehouse_type="postgres",
        on_dead_run=notify,
        probe=FakeProbe(),
    )
    data = dead_run_tick(definitions, instance)

    assert data.skip_message == "ConnectionRefusedError"
    assert status_by_id(instance, run_id) == DagsterRunStatus.FAILURE
