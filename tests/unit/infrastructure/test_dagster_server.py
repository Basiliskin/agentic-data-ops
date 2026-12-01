import inspect
from collections.abc import Callable, Iterator
from pathlib import Path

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

from adops.application.alerts import notify_stale_run
from adops.application.ports import SUCCEEDED, RunResult, StepReport, StepStatus
from adops.domain.schedule import WEEKDAYS, Schedule
from adops.infrastructure.dagster_server import (
    DEFAULT_FRESHNESS_INTERVAL_SECONDS,
    FRESHNESS_SENSOR,
    NOTHING_TO_REPORT,
    PIPELINE_TAG,
    RELEASE_TAG,
    SERIAL_TAG,
    STALE_RUN_FAILURE,
    WORKER_LOST_SENSOR,
    ServedPipeline,
    build_server_definitions,
    clear_stale_runs,
    worker_lost,
)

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


def test_without_a_freshness_check_there_is_no_sensor():
    assert list(freshness_definitions(None).sensors or []) == []
    assert list(two_pipelines().sensors or []) == []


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
