import os
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from dagster import DagsterInstance, DagsterRunStatus
from dagster._core.remote_origin import RegisteredCodeLocationOrigin, RemoteRepositoryOrigin
from dagster._core.test_utils import create_run_for_test
from typer.testing import CliRunner

from adops.application.environment_warehouse import Opener
from adops.application.ports import ResolvedDuckDb, WarehouseLocked, WarehouseUnreachable
from adops.infrastructure.deploy_state_store import WarehouseDeployStateStore
from adops.infrastructure.release_folders import prepare_release, switch_current
from adops.infrastructure.run_liveness import ENVIRONMENT_TAG
from adops.infrastructure.step_fingerprint_store import WarehouseFingerprintStore
from adops.infrastructure.warehouse_lock import warehouse_lock
from adops.interface import cli, rollback_command, run_command
from adops.interface.release_command import CONFIG_SECTION, UPGRADE_PLAYBOOK

runner = CliRunner()

REPO = Path(__file__).parents[3]
WAREHOUSE_PATH = ".adops/warehouse.duckdb"
SETTINGS = f"""
environments:
  dev:
    warehouse: {{type: duckdb, path: dev.duckdb}}
    sources: {{}}
  prod:
    warehouse: {{type: duckdb, path: {WAREHOUSE_PATH}}}
    sources: {{}}
"""
DOCKERFILE = "FROM python:3.12-slim\nARG ADOPS_PACKAGE=adops==0.7.0\n"
ORIGIN = RemoteRepositoryOrigin(RegisteredCodeLocationOrigin("server"), "repo").get_job_origin(
    "shop_sync"
)


@pytest.fixture(autouse=True)
def dagster_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    home = tmp_path / "dagster_home"
    home.mkdir()
    monkeypatch.setenv("DAGSTER_HOME", str(home))
    yield home


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    path = tmp_path / "checkout"
    (path / "server").mkdir(parents=True)
    (path / "Dockerfile").write_text(DOCKERFILE)
    (path / "docker-compose.yml").write_text("services: {}\n")
    (path / "server" / "dagster.yaml").write_text("storage: {}\n")
    (path / "adops.yaml").write_text(SETTINGS)
    return path


@pytest.fixture
def server(tmp_path: Path, checkout: Path) -> Path:
    path = tmp_path / "server_folder"
    (path / "server").mkdir(parents=True)
    (path / ".env").write_text("")
    for name in ("Dockerfile", "docker-compose.yml", "server/dagster.yaml"):
        (path / name).write_text((checkout / name).read_text())
    return path


def add_release(server: Path, checkout: Path, name: str, *, created: int) -> None:
    prepare_release(server, checkout, name)
    os.utime(server / "releases" / name / ".adops", (created, created), follow_symlinks=False)
    switch_current(server, name)


@pytest.fixture
def released(server: Path, checkout: Path) -> Path:
    for created, name in enumerate(["first", "second", "third"], start=1):
        add_release(server, checkout, name, created=created)
    return server


def warehouse(server: Path) -> ResolvedDuckDb:
    return ResolvedDuckDb(WAREHOUSE_PATH)


def stores(server: Path) -> tuple[WarehouseFingerprintStore, WarehouseDeployStateStore]:
    project = server / "current"
    return (
        WarehouseFingerprintStore(project, "duckdb", warehouse(server), environment="prod"),
        WarehouseDeployStateStore(project, "duckdb", warehouse(server), environment="prod"),
    )


def fill_stores(server: Path) -> None:
    fingerprints, deploy_state = stores(server)
    fingerprints.save("shop", "load_orders", "f1")
    deploy_state.save_marker("marker-1")
    deploy_state.save_seen_records("shop", ["record-1"])


def state(server: Path) -> tuple[str, dict, object, list[str]]:
    fingerprints, deploy_state = stores(server)
    return (
        os.readlink(server / "current"),
        dict(fingerprints.load("shop")),
        deploy_state.load(),
        sorted(os.listdir(server / "releases")),
    )


def add_run(status: DagsterRunStatus, environment: str | None) -> None:
    tags = {} if environment is None else {ENVIRONMENT_TAG: environment}
    with DagsterInstance.get() as instance:
        create_run_for_test(
            instance, job_name="shop_sync", status=status, tags=tags, remote_job_origin=ORIGIN
        )


def run_count() -> int:
    with DagsterInstance.get() as instance:
        return len(instance.get_runs())


def rollback(server: Path, *extra: str):
    return runner.invoke(cli.app, ["server-rollback", "--server-dir", str(server), *extra])


def assert_refused_unchanged(server: Path, *expected: str) -> str:
    fill_stores(server)
    before = state(server)

    result = rollback(server)

    assert result.exit_code != 0
    assert result.stdout == ""
    for text in expected:
        assert text in result.stderr
    assert result.stderr.rstrip().endswith("Nothing was changed.")
    assert state(server) == before
    return result.stderr


def test_a_single_release_has_nothing_to_roll_back_to(server, checkout):
    add_release(server, checkout, "only", created=1)

    assert_refused_unchanged(server, "no release older than the current one")


def test_an_old_commit_deployed_again_has_nothing_to_roll_back_to(released, checkout):
    switch_current(released, "first")

    assert_refused_unchanged(released, "no release older than the current one")


def test_a_server_folder_without_current_is_refused(server, checkout):
    prepare_release(server, checkout, "first")

    result = rollback(server)

    assert result.exit_code != 0
    assert not os.path.lexists(server / "current")
    assert result.stderr.rstrip().endswith("Nothing was changed.")


def test_a_previous_release_with_other_server_config_is_refused(server, checkout, monkeypatch):
    add_release(server, checkout, "first", created=1)
    newer = DOCKERFILE.replace("0.7.0", "0.8.0")
    (checkout / "Dockerfile").write_text(newer)
    (server / "Dockerfile").write_text(newer)
    add_release(server, checkout, "second", created=2)
    monkeypatch.setattr(rollback_command, "_unfinished_runs", pytest.fail)

    err = assert_refused_unchanged(server, "Dockerfile", CONFIG_SECTION, UPGRADE_PLAYBOOK)

    assert "first" in err


@pytest.mark.parametrize("environment", ["prod", None])
def test_an_unfinished_run_of_the_environment_is_refused(released, environment, warehouses):
    add_run(DagsterRunStatus.STARTED, environment)
    warehouses.pieces.locks.error = AssertionError("the Warehouse must not be opened")

    assert_refused_unchanged(released, "not finished")


def test_a_queued_run_is_refused(released):
    add_run(DagsterRunStatus.QUEUED, "prod")

    assert_refused_unchanged(released, "not finished")


def test_a_busy_warehouse_is_refused_at_once(released):
    fill_stores(released)
    with warehouse_lock(warehouse(released), released / "current", "prod", timeout=0):
        before = state(released)
        started = time.monotonic()

        result = rollback(released)

        assert time.monotonic() - started < 5
        assert state(released) == before
    assert result.exit_code != 0
    assert "Another run is using the prod Warehouse" in result.stderr
    assert result.stderr.rstrip().endswith("Nothing was changed.")


def test_an_unreachable_warehouse_is_refused(released, warehouses):
    warehouses.pieces.locks.error = WarehouseUnreachable()

    err = assert_refused_unchanged(released, "Could not reach the prod Warehouse")

    assert err.strip() == "Could not reach the prod Warehouse. Nothing was changed."


def test_a_locked_repair_opening_is_refused_with_one_line(released, warehouses):
    warehouses.pieces.locks.error = WarehouseLocked("prod", 0)

    err = assert_refused_unchanged(released, "Another run is using the prod Warehouse")

    assert err.strip() == (
        "Another run is using the prod Warehouse; roll back later. Nothing was changed."
    )
    assert warehouses.pieces.locks.timeouts == [0]


def test_the_rollback_clears_through_a_repair_opening_that_does_not_wait(released, warehouses):
    pieces = warehouses.pieces

    result = rollback(released)

    assert result.exit_code == 0, result.stderr
    assert warehouses.calls == [("prod", None, Opener.PERSON)]
    assert pieces.locks.timeouts == [0]
    assert pieces.locks.pipelines == [None]
    assert pieces.locks.events == [("enter", "prod"), ("exit", "prod")]
    assert pieces.fingerprints.calls == [("clear",)]
    assert pieces.deploy_state.clears == 1
    assert os.readlink(released / "current") == "releases/second"


def test_an_unknown_environment_is_refused(released):
    fill_stores(released)
    before = state(released)

    result = rollback(released, "--env", "qa")

    assert result.exit_code != 0
    assert "no Environment with this name" in result.stderr
    assert state(released) == before


def test_a_failed_clear_leaves_current_where_it_was(released, warehouses):
    warehouses.pieces.deploy_state.fail_clear = WarehouseUnreachable()

    result = rollback(released)

    assert result.exit_code != 0
    assert "current still points at releases/third" in result.stderr
    assert os.readlink(released / "current") == "releases/third"
    assert warehouses.pieces.locks.events == [("enter", "prod"), ("exit", "prod")]


def test_a_rollback_switches_current_and_clears_the_deploy_state(released, monkeypatch):
    fill_stores(released)
    add_run(DagsterRunStatus.STARTED, "stage")
    add_run(DagsterRunStatus.SUCCESS, "prod")
    runs = run_count()
    launched: list[str] = []
    monkeypatch.setattr(DagsterInstance, "submit_run", lambda *a, **k: launched.append("submit"))
    monkeypatch.setattr(DagsterInstance, "launch_run", lambda *a, **k: launched.append("launch"))
    folders = sorted(os.listdir(released / "releases"))

    result = rollback(released)

    assert result.exit_code == 0, result.stderr
    link = os.readlink(released / "current")
    assert link == "releases/second"
    assert not link.startswith("/")
    fingerprints, deploy_state = stores(released)
    assert dict(fingerprints.load("shop")) == {}
    assert deploy_state.load().settings_marker is None
    assert deploy_state.load().seen_record_ids == frozenset()
    assert "releases/third -> releases/second" in result.stdout
    assert "the next deploy reruns every Pipeline" in result.stdout
    assert "dagster_daemon" in result.stdout
    assert sorted(os.listdir(released / "releases")) == folders
    assert run_count() == runs
    assert launched == []


def test_the_clear_and_the_switch_run_while_the_warehouse_lock_is_held(released, monkeypatch):
    held: list[str] = []

    def lock_is_held(what: str) -> None:
        with pytest.raises(WarehouseLocked):
            with warehouse_lock(warehouse(released), released / "current", "prod", timeout=0):
                pass
        held.append(what)

    class Store:
        def __init__(self, name: str) -> None:
            self.name = name

        def clear(self) -> None:
            lock_is_held(self.name)

    switch = rollback_command.switch_current
    build = run_command.build_environment_warehouse

    def opening(*args, **kwargs):
        real = build(*args, **kwargs)

        @contextmanager
        def for_repair(wait: float):
            with real.for_repair(wait) as repair:
                yield replace(repair, fingerprints=Store("fp"), deploy_state=Store("ds"))

        return SimpleNamespace(for_repair=for_repair)

    monkeypatch.setattr(run_command, "build_environment_warehouse", opening)

    def switch_while_held(server_dir: Path, commit: str) -> None:
        lock_is_held("switch")
        switch(server_dir, commit)

    monkeypatch.setattr(rollback_command, "switch_current", switch_while_held)

    assert rollback(released).exit_code == 0
    assert held == ["fp", "ds", "switch"]


def test_rolling_back_twice_steps_back_one_release_each_time(released):
    assert rollback(released).exit_code == 0
    assert rollback(released).exit_code == 0

    assert os.readlink(released / "current") == "releases/first"
    assert rollback(released).exit_code != 0


def test_the_config_refusal_quotes_a_playbook_heading(server, checkout):
    add_release(server, checkout, "first", created=1)
    (server / "docker-compose.yml").write_text("services: {web: {}}\n")
    add_release(server, checkout, "second", created=2)

    err = rollback(server).stderr
    quoted = re.findall(r'see "([^"]+)" in (\S+)\.', err)

    assert quoted
    for section, playbook in quoted:
        headings = re.findall(r"^## (.+)$", (REPO / playbook).read_text(), flags=re.MULTILINE)
        assert section in headings


def test_help_lists_the_options():
    result = runner.invoke(cli.app, ["server-rollback", "--help"])

    for option in ("--server-dir", "--env"):
        assert option in result.stdout
