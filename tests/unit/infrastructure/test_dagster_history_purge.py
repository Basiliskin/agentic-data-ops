from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from dagster import (
    DagsterInstance,
    DagsterRunStatus,
    DefaultSensorStatus,
    Definitions,
    build_sensor_context,
)
from dagster._core.definitions.sensor_definition import SensorExecutionData
from dagster._core.remote_origin import (
    InProcessCodeLocationOrigin,
    RemoteInstigatorOrigin,
    RemoteJobOrigin,
    RemoteRepositoryOrigin,
)
from dagster._core.scheduler.instigation import (
    InstigatorState,
    InstigatorStatus,
    InstigatorType,
    ScheduleInstigatorData,
    SensorInstigatorData,
    TickData,
    TickStatus,
)
from dagster._core.storage.runs.schema import RunsTable
from dagster._core.test_utils import create_run_for_test
from dagster._core.types.loadable_target_origin import LoadableTargetOrigin

from adops.application.ports import RunResult
from adops.domain.schedule import Schedule
from adops.infrastructure.dagster_server import (
    DEFAULT_RUN_HISTORY_DAYS,
    HISTORY_PURGE_INTERVAL_SECONDS,
    HISTORY_PURGE_SENSOR,
    PURGE_BATCH_LIMIT,
    PurgedHistory,
    ServedPipeline,
    build_server_definitions,
    purge_history,
)

NOW = datetime.now(UTC)
CUTOFF = NOW - timedelta(days=30)
SECRET = "postgresql://adops:s3cr3t@db.internal/dagster"


@pytest.fixture
def instance(tmp_path: Path) -> Iterator[DagsterInstance]:
    with DagsterInstance.local_temp(str(tmp_path)) as persistent:
        yield persistent


def days_ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


def add_run(
    instance: DagsterInstance,
    status: DagsterRunStatus,
    *,
    created: datetime,
    ended: datetime | None,
    with_logs: bool = False,
) -> str:
    """A run of `status`, stored as if it was created and last updated at the given times."""
    run = create_run_for_test(
        instance, job_name="orders", status=status, remote_job_origin=job_origin()
    )
    if with_logs:
        instance.report_engine_event("step output", run)
        log = compute_log(instance, run.run_id)
        log.parent.mkdir(parents=True)
        log.write_text("output")
    updated = ended or created
    with instance.run_storage.connect() as connection:  # type: ignore[attr-defined]
        connection.execute(
            RunsTable.update()
            .where(RunsTable.c.run_id == run.run_id)
            .values(
                create_timestamp=created.replace(tzinfo=None),
                update_timestamp=updated.replace(tzinfo=None),
                end_time=ended.timestamp() if ended else None,
            )
        )
    return run.run_id


def compute_log(instance: DagsterInstance, folder: str) -> Path:
    manager = instance.compute_log_manager
    return Path(manager.get_captured_local_path([folder, "compute_logs", "run_orders"], "out"))  # type: ignore[attr-defined]


def run_folder(instance: DagsterInstance, run_id: str) -> Path:
    return compute_log(instance, run_id).parents[1]


def run_ids(instance: DagsterInstance) -> set[str]:
    return {run.run_id for run in instance.get_runs()}


def test_only_runs_that_finished_before_the_cutoff_are_deleted_with_their_logs(
    instance: DagsterInstance,
):
    old = [
        add_run(instance, status, created=days_ago(41), ended=days_ago(40), with_logs=True)
        for status in (
            DagsterRunStatus.SUCCESS,
            DagsterRunStatus.FAILURE,
            DagsterRunStatus.CANCELED,
        )
    ]
    kept = [
        add_run(
            instance,
            DagsterRunStatus.SUCCESS,
            created=days_ago(2),
            ended=days_ago(1),
            with_logs=True,
        ),
        add_run(
            instance, DagsterRunStatus.STARTED, created=days_ago(41), ended=None, with_logs=True
        ),
        add_run(
            instance, DagsterRunStatus.QUEUED, created=days_ago(41), ended=None, with_logs=True
        ),
        add_run(
            instance,
            DagsterRunStatus.SUCCESS,
            created=days_ago(40),
            ended=days_ago(2),
            with_logs=True,
        ),
    ]

    purged = purge_history(instance, CUTOFF, batch_limit=200)

    assert purged == PurgedHistory(runs=3, schedules=0)
    assert run_ids(instance) == set(kept)
    for run_id in old:
        assert instance.all_logs(run_id) == []
        assert not run_folder(instance, run_id).exists()
    for run_id in kept:
        assert instance.all_logs(run_id) != []
        assert compute_log(instance, run_id).read_text() == "output"


def test_a_folder_named_like_a_deleted_run_but_longer_is_kept(instance: DagsterInstance):
    run_id = add_run(
        instance, DagsterRunStatus.SUCCESS, created=days_ago(41), ended=days_ago(40), with_logs=True
    )
    neighbour = compute_log(instance, f"{run_id}-other")
    neighbour.parent.mkdir(parents=True)
    neighbour.write_text("another run")

    purge_history(instance, CUTOFF, batch_limit=200)

    assert not run_folder(instance, run_id).exists()
    assert neighbour.read_text() == "another run"


def test_a_run_ending_exactly_at_the_cutoff_is_kept(instance: DagsterInstance):
    at_cutoff = add_run(instance, DagsterRunStatus.SUCCESS, created=days_ago(31), ended=CUTOFF)
    add_run(
        instance,
        DagsterRunStatus.SUCCESS,
        created=days_ago(31),
        ended=CUTOFF - timedelta(seconds=1),
    )

    assert purge_history(instance, CUTOFF, batch_limit=200).runs == 1
    assert run_ids(instance) == {at_cutoff}


def test_the_batch_limit_caps_the_runs_deleted_oldest_first(instance: DagsterInstance):
    for _ in range(3):
        add_run(instance, DagsterRunStatus.SUCCESS, created=days_ago(50), ended=days_ago(50))
    newest = add_run(instance, DagsterRunStatus.SUCCESS, created=days_ago(40), ended=days_ago(40))

    assert purge_history(instance, CUTOFF, batch_limit=3).runs == 3
    assert run_ids(instance) == {newest}


def test_old_runs_that_cannot_be_deleted_never_stall_the_batch(instance: DagsterInstance):
    # Stored before end times were recorded, or ended after the cutoff: listed, never deleted.
    blockers = [
        add_run(instance, DagsterRunStatus.SUCCESS, created=days_ago(60), ended=None)
        for _ in range(3)
    ]
    for _ in range(4):
        add_run(instance, DagsterRunStatus.SUCCESS, created=days_ago(41), ended=days_ago(40))

    assert purge_history(instance, CUTOFF, batch_limit=2).runs == 2
    assert purge_history(instance, CUTOFF, batch_limit=2).runs == 2
    assert purge_history(instance, CUTOFF, batch_limit=2).runs == 0
    assert run_ids(instance) == set(blockers)


def repository() -> RemoteRepositoryOrigin:
    location = InProcessCodeLocationOrigin(LoadableTargetOrigin(python_file=__file__))
    return RemoteRepositoryOrigin(location, "__repository__")


def job_origin() -> RemoteJobOrigin:
    """A QUEUED run needs the code location it came from."""
    return RemoteJobOrigin(repository(), "orders")


def origin(name: str) -> RemoteInstigatorOrigin:
    return RemoteInstigatorOrigin(repository(), name)


def add_instigator(
    instance: DagsterInstance, name: str, kind: InstigatorType, *tick_times: datetime
) -> InstigatorState:
    data = (
        ScheduleInstigatorData("0 2 * * *")
        if kind == InstigatorType.SCHEDULE
        else SensorInstigatorData()
    )
    state = InstigatorState(origin(name), kind, InstigatorStatus.RUNNING, data)
    instance.add_instigator_state(state)
    for at in tick_times:
        instance.create_tick(
            TickData(
                instigator_origin_id=state.instigator_origin_id,
                instigator_name=name,
                instigator_type=kind,
                status=TickStatus.SKIPPED,
                timestamp=at.timestamp(),
                selector_id=state.selector_id,
            )
        )
    return state


def tick_times(instance: DagsterInstance, state: InstigatorState) -> list[float]:
    ticks = instance.get_ticks(state.instigator_origin_id, state.selector_id)  # type: ignore[arg-type]
    return sorted(tick.timestamp for tick in ticks)


def test_old_ticks_of_every_schedule_are_purged_and_newer_ones_stay(instance: DagsterInstance):
    old, new = days_ago(40), days_ago(1)
    orders = add_instigator(instance, "orders_schedule", InstigatorType.SCHEDULE, old, new)
    customers = add_instigator(instance, "customers_schedule", InstigatorType.SCHEDULE, old, new)

    purged = purge_history(instance, CUTOFF, batch_limit=200)

    assert purged == PurgedHistory(runs=0, schedules=2)
    assert tick_times(instance, orders) == [new.timestamp()]
    assert tick_times(instance, customers) == [new.timestamp()]


def test_sensor_ticks_are_left_to_dagster(instance: DagsterInstance):
    old = days_ago(40)
    sensor = add_instigator(instance, "adops_freshness_check", InstigatorType.SENSOR, old)

    purge_history(instance, CUTOFF, batch_limit=200)

    assert tick_times(instance, sensor) == [old.timestamp()]


def test_a_tick_one_second_after_the_cutoff_survives(instance: DagsterInstance):
    before, after = CUTOFF - timedelta(seconds=1), CUTOFF + timedelta(seconds=1)
    schedule = add_instigator(instance, "orders_schedule", InstigatorType.SCHEDULE, before, after)

    purge_history(instance, CUTOFF, batch_limit=200)

    assert tick_times(instance, schedule) == [after.timestamp()]


def definitions(**days: int) -> Definitions:
    return build_server_definitions(
        [ServedPipeline("orders", "orders", Schedule.parse("daily at 02:00"))],
        "Europe/Berlin",
        run=lambda pipeline, step: RunResult(pipeline, "stage", ()),
        on_failure=lambda _: None,
        release="/srv/adops/releases/1",
        warehouse_type="postgres",
        **days,
    )


def purge_tick(instance: DagsterInstance, **days: int) -> SensorExecutionData:
    sensor = definitions(**days).get_repository_def().get_sensor_def(HISTORY_PURGE_SENSOR)
    return sensor.evaluate_tick(build_sensor_context(instance=instance))


def test_every_server_has_an_hourly_purge_sensor_that_starts_by_itself():
    built = definitions()

    Definitions.validate_loadable(built)
    sensor = built.get_repository_def().get_sensor_def(HISTORY_PURGE_SENSOR)
    assert [sensor.name for sensor in built.sensors or []] == [HISTORY_PURGE_SENSOR]
    assert sensor.minimum_interval_seconds == HISTORY_PURGE_INTERVAL_SECONDS == 3600
    assert sensor.default_status == DefaultSensorStatus.RUNNING
    assert sensor.targets == []
    assert PURGE_BATCH_LIMIT == 200


def test_ticks_drain_a_backlog_bigger_than_the_batch_without_starting_a_run(
    instance: DagsterInstance,
):
    for _ in range(450):
        add_run(instance, DagsterRunStatus.SUCCESS, created=days_ago(41), ended=days_ago(40))
    template = "history purged: {} runs older than 30 days, ticks of 0 schedules"

    remaining = []
    for expected in (200, 200, 50, 0):
        data = purge_tick(instance)
        assert data.run_requests == []
        assert data.skip_message == template.format(expected)
        remaining.append(len(instance.get_runs()))

    assert remaining == [250, 50, 0, 0]


@pytest.mark.parametrize(
    ("days", "deleted_ended_days_ago", "kept_ended_days_ago"),
    [({}, 31, 29), ({"run_history_days": 7}, 8, 6)],
)
def test_the_retention_period_sets_the_cutoff(
    instance: DagsterInstance, days, deleted_ended_days_ago, kept_ended_days_ago
):
    add_run(
        instance,
        DagsterRunStatus.SUCCESS,
        created=days_ago(deleted_ended_days_ago),
        ended=days_ago(deleted_ended_days_ago),
    )
    kept = add_run(
        instance,
        DagsterRunStatus.SUCCESS,
        created=days_ago(kept_ended_days_ago),
        ended=days_ago(kept_ended_days_ago),
    )

    purge_tick(instance, **days)

    assert run_ids(instance) == {kept}
    assert DEFAULT_RUN_HISTORY_DAYS == 30


class StorageDown(Exception):
    pass


def test_a_failing_purge_skips_with_only_the_error_type(
    instance: DagsterInstance, monkeypatch: pytest.MonkeyPatch
):
    def unreachable(**_: object) -> None:
        raise StorageDown(SECRET)

    monkeypatch.setattr(instance, "all_instigator_state", unreachable)

    data = purge_tick(instance)

    assert data.skip_message == "StorageDown"
    assert data.run_requests == []
