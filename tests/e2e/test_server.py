import itertools
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import psycopg
import pytest
import yaml
from dagster import DagsterEventType
from demo_project import (
    ADOPS,
    WAREHOUSE_DATABASES,
    Demo,
    connect,
    dagster_meta,
    init_demo,
    shop,
    warehouse,
)
from dotenv import dotenv_values

import adops
from adops.application.alerts import (
    DEAD_RUN_MESSAGE,
    TABLE_RECOVERED_MESSAGE,
    TABLE_STALE_MESSAGE,
)
from adops.application.ports import LOADED, StepStatus
from adops.application.run_pipeline import current_fingerprints
from adops.domain.loader import load_pipeline
from adops.domain.redaction import BUILTIN_RULES
from adops.infrastructure.adops_store import FINGERPRINT_TABLE, LOAD_HISTORY_TABLE
from adops.infrastructure.dagster_server import DEAD_RUN_FAILURE, PIPELINE_TAG, RELEASE_TAG
from adops.infrastructure.project_tree import ProjectTree
from adops.infrastructure.release_folders import KEEP_NEWEST
from adops.infrastructure.run_liveness import LIVENESS_HELD, LIVENESS_TAG
from adops.infrastructure.warehouse_connections import DEFAULT_LAYOUT
from adops.infrastructure.warehouse_lock import pipeline_lock_key

pytestmark = pytest.mark.e2e

REPO = Path(__file__).resolve().parents[2]
EVERY_MINUTE = "* * * * *"
SCHEDULE = "shop_sync_schedule"
SCHEDULED_RUN_DEADLINE_SECONDS = 240
POLL_SECONDS = 5
SCHEDULE_RETRY_SECONDS = 5
SCHEDULE_RETRY_INTERVAL = 1
FINISHED_UNSUCCESSFULLY = ("FAILURE", "CANCELED")
SERVER_SERVICES = ("dagster_daemon", "dagster_webserver")
PIPELINE = "shop_sync"
LOCK_HELD_DEADLINE_SECONDS = 30
OVERRIDE = "server-image.override.yml"


def write_image_override(project, image):
    services = {service: {"image": image} for service in SERVER_SERVICES}
    (project / OVERRIDE).write_text(yaml.safe_dump({"services": services}))


def server_compose(project, name):
    return ["docker", "compose", "-p", name, "-f", "docker-compose.yml", "-f", OVERRIDE]


def installed_adops(image):
    script = (
        "import adops, importlib.metadata as m;"
        "print(adops.__version__);"
        "print(m.distribution('adops').read_text('direct_url.json'))"
    )
    result = subprocess.run(
        ["docker", "run", "--rm", "--entrypoint", "python", image, "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.splitlines()


@pytest.fixture(scope="session")
def server_image(tmp_path_factory):
    """Built once from this checkout's wheel, so the containers run the code under test."""
    dist = tmp_path_factory.mktemp("dist")
    subprocess.run(["uv", "build", "--wheel", "--out-dir", str(dist)], cwd=REPO, check=True)
    [wheel] = dist.glob("adops-*.whl")
    project = tmp_path_factory.mktemp("image") / "shop"
    init_demo(project)
    (project / wheel.name).write_bytes(wheel.read_bytes())
    image = f"adops-e2e-server:{uuid.uuid4().hex[:8]}"
    write_image_override(project, image)
    build = [*server_compose(project, "adops-e2e-image"), "--profile", "server", "build"]
    build += ["--build-arg", f"ADOPS_PACKAGE=/build/{wheel.name}", SERVER_SERVICES[0]]
    subprocess.run(build, cwd=project, check=True)
    try:
        version, direct_url = installed_adops(image)
        assert version == adops.__version__
        assert f"/build/{wheel.name}" in direct_url
        yield image
    finally:
        subprocess.run(["docker", "image", "rm", "-f", image], capture_output=True)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def set_env(project, **values):
    env_file = project / ".env"
    lines = [
        line for line in env_file.read_text().splitlines() if line.split("=", 1)[0] not in values
    ]
    lines += [f"{name}={value}" for name, value in values.items()]
    env_file.write_text("\n".join(lines) + "\n")


def add_schedule(pipeline, cron):
    pipeline.write_text(f'schedule: "{cron}"\n' + pipeline.read_text())


def create_dagster_database(env, name):
    with connect(env, "DAGSTER_PG", env["DAGSTER_PG_USER"], env["DAGSTER_PG_DB"]) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')


@dataclass(frozen=True)
class Server:
    demo: Demo
    compose: list

    def stop(self):
        subprocess.run([*self.compose, "down", "-v"], cwd=self.demo.project, check=True)

    def daemon_log_tail(self):
        logs = [*self.compose, "logs", "--no-color", "--tail", "60", SERVER_SERVICES[0]]
        result = subprocess.run(logs, cwd=self.demo.project, capture_output=True, text=True)
        return result.stdout + result.stderr


@pytest.fixture
def server(server_demo, server_image):
    """The demo's Server on stage, with its own Dagster database so no earlier run interferes."""
    demo = server_demo
    project = demo.project
    add_schedule(project / "current" / "pipelines" / "shop_sync.yaml", EVERY_MINUTE)
    dagster_db = f"dagster_{uuid.uuid4().hex[:8]}"
    create_dagster_database(demo.env, dagster_db)
    set_env(
        project,
        ADOPS_ENVIRONMENT="stage",
        # A full host disk must not add a Disk Alert to the alerts these tests count.
        ADOPS_DISK_ALERT_PERCENT="99",
        DAGSTER_PG_DB=dagster_db,
        DAGSTER_WEBSERVER_PORT=free_port(),
    )
    write_image_override(project, server_image)
    demo = replace(demo, env={**demo.env, "DAGSTER_PG_DB": dagster_db})
    compose = [*server_compose(project, f"adops-e2e-server-{uuid.uuid4().hex[:8]}")]
    compose += ["--profile", "server"]
    up = [*compose, "up", "-d", "--wait", "--no-build", "--no-deps", *SERVER_SERVICES]
    try:
        subprocess.run(up, cwd=project, check=True)
        yield Server(demo, compose)
    finally:
        subprocess.run([*compose, "down", "-v"], cwd=project, check=True)


def scheduled_runs(env):
    sql = (
        "SELECT r.run_id, r.pipeline_name, r.status FROM runs r"
        " JOIN run_tags t ON t.run_id = r.run_id"
        " WHERE t.key = 'dagster/schedule_name' AND t.value = %s"
    )
    try:
        return dagster_meta(env, sql, SCHEDULE)
    except psycopg.errors.UndefinedTable:
        return []


def wait_for_scheduled_success(server, ignoring=()):
    """Returns the id of the first successful scheduled run not in `ignoring`."""
    deadline = time.monotonic() + SCHEDULED_RUN_DEADLINE_SECONDS
    while True:
        runs = [run for run in scheduled_runs(server.demo.env) if run[0] not in ignoring]
        succeeded = [run for run, job, status in runs if (job, status) == (PIPELINE, "SUCCESS")]
        if succeeded:
            return succeeded[0]
        statuses = {status for _, job, status in runs if job == PIPELINE}
        if statuses & set(FINISHED_UNSUCCESSFULLY) or time.monotonic() > deadline:
            pytest.fail(
                f"no scheduled shop_sync run succeeded; runs seen: {runs}\n"
                f"dagster_daemon log tail:\n{server.daemon_log_tail()}"
            )
        time.sleep(POLL_SECONDS)


def test_schedule_launches_a_successful_stage_run(server):
    wait_for_scheduled_success(server)
    server.stop()

    served = replace(server.demo, project=server.demo.project / "current")
    loaded = {
        table: warehouse(served, f"SELECT count(*) FROM raw_shop.{table}", "stage")[0][0]
        for table in ("customers", "orders")
    }
    assert loaded == {"customers": 20, "orders": 100}


# Run in a container: on Docker Desktop a host flock is invisible to containers on the bind mount.
FLOCK_SCRIPT = """
import fcntl, os, sys, time
path, mode = sys.argv[1:]
os.makedirs(os.path.dirname(path), exist_ok=True)
handle = open(path, "ab")
if mode == "probe":
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("held")
    else:
        print("free")
    sys.exit()
fcntl.flock(handle, fcntl.LOCK_EX)
print("held", flush=True)
time.sleep(3600)
"""


def duckdb_lock_path(demo):
    settings = yaml.safe_load((demo.project / "current" / "adops.yaml").read_text())
    return f"/project/{settings['environments']['stage']['warehouse']['path']}.lock"


def flock_container(demo, image, mode):
    return [
        "docker", "run", "--rm", "-v", f"{demo.project}:/project", "--entrypoint", "python",
        image, "-c", FLOCK_SCRIPT, duckdb_lock_path(demo), mode,
    ]  # fmt: skip


def connect_stage_warehouse(env):
    return connect(env, "WAREHOUSE", "warehouse", WAREHOUSE_DATABASES["stage"])


@contextmanager
def held_postgres_lock(demo, pipeline=PIPELINE):
    with connect_stage_warehouse(demo.env) as conn:
        conn.execute("SELECT pg_advisory_lock(%s, %s)", pipeline_lock_key(pipeline))
        yield


@contextmanager
def held_duckdb_lock(demo, image):
    name = f"adops-e2e-lock-{uuid.uuid4().hex[:8]}"
    hold = flock_container(demo, image, "hold")
    try:
        subprocess.run([*hold[:3], "-d", "--name", name, *hold[3:]], check=True)
        deadline = time.monotonic() + LOCK_HELD_DEADLINE_SECONDS
        while "held" not in container_logs(name):
            if time.monotonic() > deadline:
                pytest.fail(f"lock holder never took the DuckDB lock:\n{container_logs(name)}")
            time.sleep(1)
        yield
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def container_logs(name):
    result = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
    return result.stdout + result.stderr


def stage_lock_is_free(demo, image):
    if demo.warehouse_kind == "duckdb":
        probe = flock_container(demo, image, "probe")
        return subprocess.run(probe, capture_output=True, text=True).stdout.strip() == "free"
    with connect_stage_warehouse(demo.env) as conn:
        [(acquired,)] = conn.execute(
            "SELECT pg_try_advisory_lock(%s, %s)", pipeline_lock_key(PIPELINE)
        ).fetchall()
    return acquired


@pytest.fixture
def stage_warehouse_lock(server_demo, server_image):
    """Held before the Server starts, so its first scheduled run waits on it in STARTED."""
    with ExitStack() as held:
        if server_demo.warehouse_kind == "duckdb":
            held.enter_context(held_duckdb_lock(server_demo, server_image))
        else:
            held.enter_context(held_postgres_lock(server_demo))
        yield held


def wait_for_started_run(server):
    deadline = time.monotonic() + SCHEDULED_RUN_DEADLINE_SECONDS
    while True:
        runs = scheduled_runs(server.demo.env)
        started = [run for run, job, status in runs if (job, status) == (PIPELINE, "STARTED")]
        if started:
            return started[0]
        if time.monotonic() > deadline:
            pytest.fail(
                f"no scheduled {PIPELINE} run reached STARTED; runs seen: {runs}\n"
                f"dagster_daemon log tail:\n{server.daemon_log_tail()}"
            )
        time.sleep(POLL_SECONDS)


def running_services(server):
    ps = [*server.compose, "ps", "--status", "running", "--services"]
    result = subprocess.run(ps, cwd=server.demo.project, capture_output=True, text=True, check=True)
    return set(result.stdout.split())


def crash_and_restart(server, held_lock, image):
    """SIGKILL both Server services, free the Warehouse lock, start them again; return when."""
    subprocess.run([*server.compose, "kill", *SERVER_SERVICES], cwd=server.demo.project, check=True)
    assert running_services(server).isdisjoint(SERVER_SERVICES)
    held_lock.close()
    assert stage_lock_is_free(server.demo, image), "the killed run worker still holds the lock"
    restarted_at = time.time()
    up = [*server.compose, "up", "-d", "--wait", "--no-build", "--no-deps", *SERVER_SERVICES]
    subprocess.run(up, cwd=server.demo.project, check=True)
    return restarted_at


@dataclass
class AlertReceiver:
    url: str
    bodies: list[bytes] = field(default_factory=list)


@pytest.fixture
def alert_receiver(server_demo):
    """A webhook on the host; the Server reaches it because it runs with host networking."""
    receiver = AlertReceiver("")

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            receiver.bodies.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    receiver.url = f"http://127.0.0.1:{httpd.server_address[1]}/hook"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    set_env(server_demo.project, ALERT_WEBHOOK_URL=receiver.url)
    try:
        yield receiver
    finally:
        httpd.shutdown()
        httpd.server_close()


def run_status_and_created(env, run_id):
    [(status, created)] = dagster_meta(
        env, "SELECT status, create_timestamp FROM runs WHERE run_id = %s", run_id
    )
    return status, created.replace(tzinfo=UTC)


def test_server_recovers_from_crash_and_next_tick_succeeds(
    alert_receiver, stage_warehouse_lock, server, server_image
):
    began = time.monotonic()
    try:
        stale_run = wait_for_started_run(server)
        assert alert_receiver.bodies == []
        restarted_at = crash_and_restart(server, stage_warehouse_lock, server_image)

        next_run = wait_for_scheduled_success(server, ignoring={stale_run})

        env = server.demo.env
        assert run_status_and_created(env, stale_run)[0] == "FAILURE"
        status, created = run_status_and_created(env, next_run)
        assert next_run != stale_run
        assert status == "SUCCESS"
        assert created > datetime.fromtimestamp(restarted_at, UTC)
        [body] = alert_receiver.bodies
        alert = json.loads(body)
        assert (alert["pipeline"], alert["environment"]) == (PIPELINE, "stage")
        assert "127.0.0.1" not in body.decode()
        assert "Traceback" not in body.decode()
    finally:
        took = time.monotonic() - began
        print(f"\nrecovery case [{server.demo.warehouse_kind}] took {took:.0f}s")


DEAD_RUN_CHECK_SECONDS = 10
DEAD_RUN_DEADLINE_SECONDS = 90
IN_PROGRESS = ("QUEUED", "NOT_STARTED", "STARTING", "STARTED")
BACKFILLED_TABLE = "orders"


@pytest.fixture
def fast_dead_run_check(server_demo):
    set_env(server_demo.project, ADOPS_DEAD_RUN_CHECK_SECONDS=DEAD_RUN_CHECK_SECONDS)


def wait_until_pipeline_idle(server):
    sql = "SELECT count(*) FROM runs WHERE pipeline_name = %s AND status = ANY(%s)"
    deadline = time.monotonic() + SCHEDULED_RUN_DEADLINE_SECONDS
    while dagster_meta(server.demo.env, sql, PIPELINE, list(IN_PROGRESS))[0][0]:
        if time.monotonic() > deadline:
            pytest.fail(f"a {PIPELINE} run was still going after {SCHEDULED_RUN_DEADLINE_SECONDS}s")
        time.sleep(POLL_SECONDS)


@contextmanager
def held_source_table(env):
    """Every read of the table waits, so a run that reaches its Sync stays STARTED."""
    with connect(env, "SHOP", "shop", "shop") as conn, conn.transaction():
        conn.execute(f"LOCK TABLE {BACKFILLED_TABLE} IN ACCESS EXCLUSIVE MODE")
        yield


def start_backfill(server, name, log):
    command = [
        *server.compose, "run", "--rm", "--no-deps", "-T", "--name", name, SERVER_SERVICES[0],
        "adops", "backfill", PIPELINE, BACKFILLED_TABLE, "--from", "2000-01-01",
        "--env", "stage", "--project", "/project/current",
    ]  # fmt: skip
    return subprocess.Popen(command, cwd=server.demo.project, stdout=log, stderr=subprocess.STDOUT)


def liveness_runs(env):
    sql = (
        "SELECT r.run_id, r.status FROM runs r JOIN run_tags t ON t.run_id = r.run_id"
        " WHERE r.pipeline_name = %s AND t.key = %s AND t.value = %s"
    )
    return dagster_meta(env, sql, PIPELINE, LIVENESS_TAG, LIVENESS_HELD)


def wait_for_live_backfill_run(server, backfill, log_path):
    deadline = time.monotonic() + SCHEDULED_RUN_DEADLINE_SECONDS
    while True:
        started = [run for run, status in liveness_runs(server.demo.env) if status == "STARTED"]
        if started:
            [run_id] = started
            return run_id
        if backfill.poll() is not None or time.monotonic() > deadline:
            pytest.fail(f"the backfill's run never reached STARTED:\n{log_path.read_text()}")
        time.sleep(1)


def container_state(container, field):
    inspect = ["docker", "inspect", "-f", f"{{{{.State.{field}}}}}", container]
    return subprocess.run(inspect, capture_output=True, text=True, check=True).stdout.strip()


def daemon_container(server):
    ps = [*server.compose, "ps", "-q", SERVER_SERVICES[0]]
    result = subprocess.run(ps, cwd=server.demo.project, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def wait_for_run_status(env, run_id, wanted):
    deadline = time.monotonic() + DEAD_RUN_DEADLINE_SECONDS
    while (status := run_status_and_created(env, run_id)[0]) != wanted:
        if time.monotonic() > deadline:
            pytest.fail(f"run {run_id} is {status}, not {wanted}, {DEAD_RUN_DEADLINE_SECONDS}s on")
        time.sleep(1)


def marked_dead_by_sensor(env, run_id):
    sql = (
        "SELECT count(*) FROM event_logs WHERE run_id = %s"
        " AND dagster_event_type = %s AND event LIKE %s"
    )
    failure = DagsterEventType.RUN_FAILURE.value
    return dagster_meta(env, sql, run_id, failure, f"%{DEAD_RUN_FAILURE}%")[0][0] == 1


def test_killed_cli_backfill_fails_alerts_once_and_frees_the_schedule(
    fast_dead_run_check, alert_receiver, server, tmp_path
):
    began = time.monotonic()
    env = server.demo.env
    name = f"adops-e2e-backfill-{uuid.uuid4().hex[:8]}"
    log_path = tmp_path / f"{name}.log"
    try:
        # Paused so no scheduled run takes the Pipeline Lock and waits at the held table first.
        set_schedule(server, "stop")
        wait_until_pipeline_idle(server)
        with ExitStack() as source_lock, log_path.open("w") as log:
            source_lock.enter_context(held_source_table(env))
            backfill = start_backfill(server, name, log)
            run_id = wait_for_live_backfill_run(server, backfill, log_path)
            set_schedule(server, "start")
            daemon = daemon_container(server)
            daemon_started = container_state(daemon, "StartedAt")
            before_kill = {run for run, _, _ in scheduled_runs(env)}

            assert run_status_and_created(env, run_id)[0] == "STARTED"
            assert container_state(name, "Running") == "true"
            killed_at = datetime.now(UTC)
            subprocess.run(["docker", "kill", name], capture_output=True, check=True)
            source_lock.close()
            backfill.wait(timeout=60)

        wait_for_run_status(env, run_id, "FAILURE")
        assert marked_dead_by_sensor(env, run_id)
        assert container_state(daemon, "StartedAt") == daemon_started
        wait_for_alert(server, alert_receiver, DEAD_RUN_MESSAGE, DEAD_RUN_DEADLINE_SECONDS)
        time.sleep(2 * DEAD_RUN_CHECK_SECONDS + POLL_SECONDS)
        [body] = alert_receiver.bodies
        alert = json.loads(body)
        assert (alert["pipeline"], alert["environment"]) == (PIPELINE, "stage")
        for leaked in ("127.0.0.1", "Traceback", *(env[k] for k in env if k.endswith("_PASSWORD"))):
            assert leaked not in body.decode()

        next_run = wait_for_scheduled_success(server, ignoring=before_kill)
        assert run_status_and_created(env, next_run)[1] > killed_at
        assert run_tag(env, next_run, LIVENESS_TAG) is None
        assert run_status_and_created(env, run_id)[0] == "FAILURE"
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        took = time.monotonic() - began
        print(f"\nkilled backfill case [{server.demo.warehouse_kind}] took {took:.0f}s")


DEPLOYED = "commit-b"
STEP_ONLY_IN_HELD_RELEASE = "reverse_sync_customer_stats"
STEP_ONLY_IN_DEPLOYED = "push_customer_stats"
CODE_LOCATION = "adops.interface.server:defs"
RELOAD_QUERY = (
    "mutation($name: String!) { reloadRepositoryLocation(repositoryLocationName: $name) {"
    " __typename ... on WorkspaceLocationEntry { loadStatus } } }"
)


def release_of(server_dir):
    return Path(os.readlink(server_dir / "current")).name


def add_releases_newer_than(server_dir, held, count):
    """Real-looking release folders whose age, read from their .adops link, falls after `held`'s."""
    releases = server_dir / "releases"
    base = (releases / held / ".adops").lstat().st_mtime
    os.utime(releases / held / ".adops", (base - 1000, base - 1000), follow_symlinks=False)
    names = [f"between-{index}" for index in range(1, count + 1)]
    for index, name in enumerate(names, start=1):
        (releases / name).mkdir()
        link = releases / name / ".adops"
        link.symlink_to(Path("..", "..", ".adops"))
        os.utime(link, (base - 1000 + index, base - 1000 + index), follow_symlinks=False)
    return names


def checkout_with_renamed_step(server_dir, held, checkout):
    shutil.copytree(server_dir / "releases" / held, checkout, symlinks=True)
    for shared in (".env", ".adops"):
        (checkout / shared).unlink()
    pipeline = checkout / "pipelines" / f"{PIPELINE}.yaml"
    renamed = pipeline.read_text().replace(
        f"name: {STEP_ONLY_IN_HELD_RELEASE}\n", f"name: {STEP_ONLY_IN_DEPLOYED}\n"
    )
    assert renamed != pipeline.read_text()
    pipeline.write_text(renamed)
    return checkout


def step_fingerprints(project):
    pipeline = load_pipeline((project / "pipelines" / f"{PIPELINE}.yaml").read_text())
    return dict(current_fingerprints(pipeline.steps, ProjectTree(project), BUILTIN_RULES))


def run_tag(env, run_id, key):
    rows = dagster_meta(
        env, "SELECT value FROM run_tags WHERE run_id = %s AND key = %s", run_id, key
    )
    return rows[0][0] if rows else None


def wait_for_release_tag(server, run_id):
    """The run worker tags the folder it resolved before reading any Project file."""
    deadline = time.monotonic() + LOCK_HELD_DEADLINE_SECONDS
    while (tag := run_tag(server.demo.env, run_id, RELEASE_TAG)) is None:
        if time.monotonic() > deadline:
            pytest.fail(f"run {run_id} never recorded its release folder")
        time.sleep(1)
    return tag


def server_release(server, checkout, commit):
    command = [
        *server.compose, "run", "--rm", "--no-deps", "-T", "-v", f"{checkout}:/checkout:ro",
        SERVER_SERVICES[0], "adops", "server-release",
        "--server-dir", "/project", "--from", "/checkout", "--commit", commit,
    ]  # fmt: skip
    result = subprocess.run(command, cwd=server.demo.project, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.splitlines()


def reload_code_location(server):
    port = dotenv_values(server.demo.project / ".env")["DAGSTER_WEBSERVER_PORT"]
    body = json.dumps({"query": RELOAD_QUERY, "variables": {"name": CODE_LOCATION}}).encode()
    request = Request(
        f"http://127.0.0.1:{port}/graphql", body, {"Content-Type": "application/json"}
    )
    with urlopen(request, timeout=60) as response:
        reloaded = json.load(response)["data"]["reloadRepositoryLocation"]
    assert reloaded == {"__typename": "WorkspaceLocationEntry", "loadStatus": "LOADED"}


def link_inside_container(server):
    readlink = [*server.compose, "exec", "-T", SERVER_SERVICES[0], "readlink", "/project/current"]
    result = subprocess.run(
        readlink, cwd=server.demo.project, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def reported_step_names(env, run_id, candidates):
    """Which of `candidates` the run's Dagster events name; its step output lists every Step."""
    events = " ".join(
        event
        for (event,) in dagster_meta(env, "SELECT event FROM event_logs WHERE run_id = %s", run_id)
    )
    return {name for name in candidates if f'"{name}"' in events}


def saved_stage_fingerprints(served):
    rows = warehouse(
        served,
        f"SELECT step, fingerprint FROM adops.{FINGERPRINT_TABLE} WHERE pipeline = '{PIPELINE}'",
        "stage",
    )
    return dict(rows)


def test_deploy_while_a_run_is_held_keeps_its_release_folder(
    stage_warehouse_lock, server, server_image, tmp_path
):
    began = time.monotonic()
    project = server.demo.project
    env = server.demo.env
    held_release = release_of(project)
    between = add_releases_newer_than(project, held_release, KEEP_NEWEST)
    checkout = checkout_with_renamed_step(project, held_release, tmp_path / "checkout")
    held_fingerprints = step_fingerprints(project / "releases" / held_release)
    deployed_fingerprints = step_fingerprints(checkout)
    assert STEP_ONLY_IN_HELD_RELEASE not in deployed_fingerprints
    try:
        held_run = wait_for_started_run(server)
        assert wait_for_release_tag(server, held_run) == f"/project/releases/{held_release}"

        released = server_release(server, checkout, DEPLOYED)
        reload_code_location(server)

        assert run_status_and_created(env, held_run)[0] == "STARTED"
        assert f"current: releases/{DEPLOYED}" in released
        assert link_inside_container(server) == f"releases/{DEPLOYED}"
        assert f"deleted: releases/{between[0]}" in released
        assert not (project / "releases" / between[0]).exists()
        assert (project / "releases" / held_release / "pipelines").is_dir()

        stage_warehouse_lock.close()
        assert wait_for_scheduled_success(server) == held_run
        next_run = wait_for_scheduled_success(server, ignoring={held_run})

        assert run_tag(env, next_run, RELEASE_TAG) == f"/project/releases/{DEPLOYED}"
        step_names = (STEP_ONLY_IN_HELD_RELEASE, STEP_ONLY_IN_DEPLOYED)
        assert reported_step_names(env, held_run, step_names) == {STEP_ONLY_IN_HELD_RELEASE}
        assert reported_step_names(env, next_run, step_names) == {STEP_ONLY_IN_DEPLOYED}
        server.stop()

        saved = saved_stage_fingerprints(replace(server.demo, project=project / "current"))
        only_held = STEP_ONLY_IN_HELD_RELEASE
        assert saved[only_held] == held_fingerprints[only_held]
        assert saved[STEP_ONLY_IN_DEPLOYED] == deployed_fingerprints[STEP_ONLY_IN_DEPLOYED]
        assert held_fingerprints[only_held] != deployed_fingerprints[STEP_ONLY_IN_DEPLOYED]
    finally:
        took = time.monotonic() - began
        print(f"\nheld-run deploy case [{server.demo.warehouse_kind}] took {took:.0f}s")


STALE_TABLE = "customers"
STALE_AFTER = "2m"
FRESHNESS_CHECK_SECONDS = 10
STALE_ALERT_DEADLINE_SECONDS = 200
RECOVERY_DEADLINE_SECONDS = 180


@pytest.fixture
def stale_limit(server_demo):
    """2m, not 1m: the normal ~60 s gap between every-minute loads must never pass the limit."""
    pipeline = server_demo.project / "current" / "pipelines" / f"{PIPELINE}.yaml"
    table = f"      - name: {STALE_TABLE}\n"
    limited = pipeline.read_text().replace(table, f"{table}        stale_after: {STALE_AFTER}\n")
    assert limited != pipeline.read_text()
    pipeline.write_text(limited)
    set_env(server_demo.project, ADOPS_FRESHNESS_CHECK_SECONDS=FRESHNESS_CHECK_SECONDS)


def received(receiver, message):
    alerts = [json.loads(body) for body in receiver.bodies]
    return [alert for alert in alerts if alert.get("message") == message]


def wait_for_alert(server, receiver, message, deadline_seconds):
    deadline = time.monotonic() + deadline_seconds
    while not (alerts := received(receiver, message)):
        if time.monotonic() > deadline:
            pytest.fail(
                f"no alert '{message}' within {deadline_seconds}s; bodies: {receiver.bodies}\n"
                f"dagster_daemon log tail:\n{server.daemon_log_tail()}"
            )
        time.sleep(POLL_SECONDS)
    return alerts


def set_schedule(server, action):
    command = [
        *server.compose, "exec", "-T", SERVER_SERVICES[0],
        "dagster", "schedule", action, SCHEDULE, "-w", "/project/server/workspace.yaml",
    ]  # fmt: skip
    deadline = time.monotonic() + SCHEDULE_RETRY_SECONDS
    while True:
        result = subprocess.run(command, cwd=server.demo.project, capture_output=True, text=True)
        if result.returncode == 0:
            return
        if time.monotonic() + SCHEDULE_RETRY_INTERVAL > deadline:
            break
        time.sleep(SCHEDULE_RETRY_INTERVAL)
    pytest.fail(
        f"dagster schedule {action} still failing after {SCHEDULE_RETRY_SECONDS}s of retries\n"
        f"command: {' '.join(command)}\n"
        f"return code: {result.returncode}\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}\n"
        f"dagster_daemon log tail:\n{server.daemon_log_tail()}"
    )


@pytest.mark.parametrize("demo", ["postgres"], indirect=True)
def test_paused_schedule_sends_one_stale_alert_then_a_recovery_notice(
    alert_receiver, stale_limit, server
):
    began = time.monotonic()
    try:
        wait_for_scheduled_success(server)
        assert received(alert_receiver, TABLE_STALE_MESSAGE) == []
        set_schedule(server, "stop")

        [stale] = wait_for_alert(
            server, alert_receiver, TABLE_STALE_MESSAGE, STALE_ALERT_DEADLINE_SECONDS
        )
        set_schedule(server, "start")
        [recovered] = wait_for_alert(
            server, alert_receiver, TABLE_RECOVERED_MESSAGE, RECOVERY_DEADLINE_SECONDS
        )

        assert len(received(alert_receiver, TABLE_STALE_MESSAGE)) == 1
        for alert in (stale, recovered):
            assert (alert["pipeline"], alert["table"]) == (PIPELINE, STALE_TABLE)
            assert (alert["environment"], alert["stale_limit"]) == ("stage", STALE_AFTER)
        assert stale["last_loaded"] is not None
        assert recovered["last_loaded"] > stale["last_loaded"]
        assert f"table {STALE_TABLE} in Environment stage is stale" in stale["text"]
    finally:
        took = time.monotonic() - began
        print(f"\nfreshness case [{server.demo.warehouse_kind}] took {took:.0f}s")


SYNC_STEP = "sync_shop"
LATER_STEPS = ("transform_shop", "reverse_sync_customer_stats")
SPIKED_TABLE = "customers"
SEEDED_LOADS = 5
SEEDED_ROWS = 20
SPIKED_ROWS = 1220
HALT_DEADLINE_SECONDS = 120
LOAD_HISTORY = f"{DEFAULT_LAYOUT.adops}.{LOAD_HISTORY_TABLE}"


def seed_load_history(env):
    """Older than any real load, so the Server's own loads stay the newest in the baseline."""
    with connect_stage_warehouse(env) as conn:
        for hours_ago in range(1, SEEDED_LOADS + 1):
            conn.execute(
                f"INSERT INTO {LOAD_HISTORY} (run_id, pipeline, environment, step, step_kind,"
                " table_name, outcome, started_at, finished_at, rows_loaded, is_backfill)"
                " VALUES (%s, %s, 'stage', %s, 'sync', %s, %s,"
                " now() - make_interval(hours => %s), now() - make_interval(hours => %s),"
                " %s, false)",
                (f"seeded-{hours_ago}", PIPELINE, SYNC_STEP, SPIKED_TABLE, LOADED, hours_ago,
                 hours_ago, SEEDED_ROWS),
            )  # fmt: skip


def spike_source_table(env):
    added = SPIKED_ROWS - SEEDED_ROWS
    shop(
        env,
        f"INSERT INTO {SPIKED_TABLE} (id, email, updated_at)"
        f" SELECT n, 'spike' || n || '@example.com', now()"
        f" FROM generate_series(1001, {1000 + added}) AS n",
    )


def wait_for_scheduled_run_created_after(server, after):
    """The first scheduled run created after `after` (UTC), once it has finished."""
    sql = (
        "SELECT r.run_id, r.status, r.create_timestamp FROM runs r"
        " JOIN run_tags t ON t.run_id = r.run_id"
        " WHERE t.key = 'dagster/schedule_name' AND t.value = %s ORDER BY r.create_timestamp"
    )
    deadline = time.monotonic() + HALT_DEADLINE_SECONDS
    while True:
        runs = dagster_meta(server.demo.env, sql, SCHEDULE)
        later = [
            (run, status) for run, status, created in runs if created.replace(tzinfo=UTC) > after
        ]
        if later and later[0][1] not in IN_PROGRESS:
            return later[0]
        if time.monotonic() > deadline:
            pytest.fail(
                f"no scheduled run created after the spike finished in {HALT_DEADLINE_SECONDS}s;"
                f" runs seen: {runs}\ndagster_daemon log tail:\n{server.daemon_log_tail()}"
            )
        time.sleep(POLL_SECONDS)


def step_failure_text(env, run_id):
    sql = "SELECT event FROM event_logs WHERE run_id = %s AND dagster_event_type = %s"
    failure = DagsterEventType.STEP_FAILURE.value
    return " ".join(event for (event,) in dagster_meta(env, sql, run_id, failure))


def newest_spiked_record(env):
    with connect_stage_warehouse(env) as conn:
        return conn.execute(
            f"SELECT run_id, outcome, rows_loaded FROM {LOAD_HISTORY}"
            " WHERE pipeline = %s AND environment = 'stage' AND step = %s AND table_name = %s"
            " ORDER BY finished_at DESC NULLS LAST LIMIT 1",
            (PIPELINE, SYNC_STEP, SPIKED_TABLE),
        ).fetchone()


def step_outcomes(env, run_id):
    with connect_stage_warehouse(env) as conn:
        rows = conn.execute(
            f"SELECT step, outcome FROM {LOAD_HISTORY} WHERE run_id = %s AND table_name IS NULL",
            (run_id,),
        ).fetchall()
    return dict(rows)


def remove_spike(env):
    shop(env, f"DELETE FROM {SPIKED_TABLE} WHERE id > 1000")
    with connect_stage_warehouse(env) as conn:
        conn.execute(f"DELETE FROM {LOAD_HISTORY} WHERE run_id LIKE 'seeded-%'")


@pytest.mark.parametrize("demo", ["postgres"], indirect=True)
def test_postgres_server_halts_a_load_far_above_the_table_history(server):
    began = time.monotonic()
    env = server.demo.env
    spiked = False
    try:
        wait_for_scheduled_success(server)
        seed_load_history(env)
        spiked = True
        spiked_at = datetime.now(UTC)
        spike_source_table(env)

        run_id, status = wait_for_scheduled_run_created_after(server, spiked_at)
        set_schedule(server, "stop")
        wait_until_pipeline_idle(server)

        assert status == "FAILURE"
        failure = step_failure_text(env, run_id)
        assert f"{SPIKED_TABLE}: volume_anomaly failed" in failure
        spike = f"spike: {SPIKED_ROWS} rows loaded, more than {10 * SEEDED_ROWS}"
        assert f"{spike} (10x the median {SEEDED_ROWS} of the last" in failure
        record_run, outcome, rows_loaded = newest_spiked_record(env)
        assert (outcome, rows_loaded) == (str(StepStatus.CHECK_FAILED), SPIKED_ROWS)
        outcomes = step_outcomes(env, record_run)
        assert {step: outcomes.get(step) for step in LATER_STEPS} == {
            step: str(StepStatus.SKIPPED) for step in LATER_STEPS
        }
    finally:
        if spiked:
            remove_spike(env)
        took = time.monotonic() - began
        print(f"\nvolume anomaly case [{server.demo.warehouse_kind}] took {took:.0f}s")


OTEL_SERVICES = ("otel_collector", "lgtm")
OTEL_DEADLINE_SECONDS = 180
DASHBOARD_UID = "adops-runs"
STEP_RUNS_METRIC = "adops_step_runs_total"


@dataclass(frozen=True)
class GrafanaProfile:
    project: Path
    compose: list
    url: str

    def logs(self):
        logs = [*self.compose, "logs", "--no-color", "--tail", "80", *OTEL_SERVICES]
        result = subprocess.run(logs, cwd=self.project, capture_output=True, text=True)
        return result.stdout + result.stderr

    def get(self, path, **query):
        url = f"{self.url}{path}"
        if query:
            url += "?" + urlencode(query)
        with urlopen(url, timeout=30) as response:
            return json.load(response)

    def proxy(self, datasource_type, path, **query):
        return self.get(
            f"/api/datasources/proxy/uid/{self.datasource_uid(datasource_type)}{path}", **query
        )

    def datasource_uid(self, datasource_type):
        [uid] = [ds["uid"] for ds in self.get("/api/datasources") if ds["type"] == datasource_type]
        return uid


@pytest.fixture
def grafana_profile(demo):
    """The demo's grafana profile on free ports, with adops pointed at its collector."""
    project = demo.project
    otlp_port, grafana_port = free_port(), free_port()
    set_env(
        project,
        ADOPS_OTLP_PORT=otlp_port,
        ADOPS_GRAFANA_PORT=grafana_port,
        OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{otlp_port}",
    )
    name = f"adops-e2e-otel-{uuid.uuid4().hex[:8]}"
    compose = ["docker", "compose", "-p", name, "--profile", "grafana"]
    profile = GrafanaProfile(project, compose, f"http://127.0.0.1:{grafana_port}")
    try:
        subprocess.run([*compose, "up", "-d", "--wait", *OTEL_SERVICES], cwd=project, check=True)
        poll_otel(profile, "Grafana", lambda: profile.get("/api/health")["database"] == "ok")
        yield profile
    finally:
        subprocess.run([*compose, "down", "-v"], cwd=project, check=True)


def poll_otel(profile, signal, read):
    deadline = time.monotonic() + OTEL_DEADLINE_SECONDS
    while True:
        try:
            if found := read():
                return found
        except (OSError, ValueError, KeyError):
            pass
        if time.monotonic() > deadline:
            pytest.fail(
                f"no {signal} within {OTEL_DEADLINE_SECONDS}s through Grafana\n"
                f"collector and lgtm logs:\n{profile.logs()}"
            )
        time.sleep(POLL_SECONDS)


def otlp_spans(trace):
    for batch in trace.get("batches") or trace.get("resourceSpans") or []:
        for scope in batch.get("scopeSpans") or batch.get("instrumentationLibrarySpans") or []:
            yield from scope["spans"]


def span_attribute(span, key):
    for attribute in span.get("attributes", []):
        if attribute["key"] == key:
            return attribute["value"].get("stringValue")
    return None


def traced_run_ids(profile):
    found = profile.proxy("tempo", "/api/search", q='{resource.service.name="adops"}', limit=20)
    run_ids = set()
    for summary in found.get("traces", []):
        trace = profile.proxy("tempo", f"/api/traces/{summary['traceID']}")
        roots = [span for span in otlp_spans(trace) if not span.get("parentSpanId")]
        run_ids |= {span_attribute(root, "run_id") for root in roots}
    return run_ids


def step_run_samples(profile):
    found = profile.proxy("prometheus", "/api/v1/query", query=STEP_RUNS_METRIC)
    return found["data"]["result"]


def logged_run_ids(profile):
    end = time.time_ns()
    found = profile.proxy(
        "loki",
        "/loki/api/v1/query_range",
        query='{service_name="adops"}',
        start=end - 3600 * 10**9,
        end=end,
    )
    streams = found["data"]["result"]
    return {stream["stream"].get("run_id") for stream in streams if stream["values"]}


@pytest.mark.parametrize("demo", ["postgres"], indirect=True)
def test_server_exports_otel_to_the_grafana_profile(demo, grafana_profile):
    began = time.monotonic()
    try:
        result = subprocess.run(
            [ADOPS, "run", "--all", "--env", "stage"],
            cwd=demo.project,
            capture_output=True,
            text=True,
            env={k: v for k, v in os.environ.items() if k != "DAGSTER_HOME"},
        )
        assert result.returncode == 0, result.stdout + result.stderr
        recorded = {
            run_id
            for (run_id,) in warehouse(
                demo, "SELECT DISTINCT run_id FROM adops._adops_load_history", "stage"
            )
        }
        assert len(recorded) == 1

        traced = poll_otel(grafana_profile, "trace", lambda: traced_run_ids(grafana_profile))
        samples = poll_otel(grafana_profile, "metric", lambda: step_run_samples(grafana_profile))
        logged = poll_otel(grafana_profile, "log", lambda: logged_run_ids(grafana_profile))

        assert traced == recorded
        assert {sample["metric"]["environment"] for sample in samples} == {"stage"}
        assert logged == recorded
        dashboard = grafana_profile.get(f"/api/dashboards/uid/{DASHBOARD_UID}")["dashboard"]
        exprs = json.dumps(dashboard["panels"])
        assert STEP_RUNS_METRIC in exprs
    finally:
        took = time.monotonic() - began
        print(f"\nOTel export case [{demo.warehouse_kind}] took {took:.0f}s")


SECOND_PIPELINE = "stats_sync"
STATS_SYNC = f"""name: {SECOND_PIPELINE}
schedule: "{EVERY_MINUTE}"
steps:
  - name: sync_customer_stats
    source: shop
    tables:
      - name: customer_stats
        mode: full_refresh
        primary_key: customer_id
"""
PARALLEL_DEADLINE_SECONDS = 300


@pytest.fixture
def stats_sync_held(server_demo):
    """A second Pipeline whose Pipeline Lock is held before the Server starts, so its first
    run stays in progress and never touches raw_shop before shop_sync has loaded it."""
    pipelines = server_demo.project / "current" / "pipelines"
    (pipelines / f"{SECOND_PIPELINE}.yaml").write_text(STATS_SYNC)
    with ExitStack() as held:
        held.enter_context(held_postgres_lock(server_demo, SECOND_PIPELINE))
        yield held


@dataclass(frozen=True)
class RunWindow:
    run_id: str
    pipeline: str
    status: str
    start: float | None
    end: float | None


def run_windows(env):
    sql = (
        "SELECT r.run_id, t.value, r.status, r.start_time, r.end_time FROM runs r"
        " JOIN run_tags t ON t.run_id = r.run_id WHERE t.key = %s"
    )
    return [RunWindow(*row) for row in dagster_meta(env, sql, PIPELINE_TAG)]


def wait_for_window(server, describe, found):
    deadline = time.monotonic() + PARALLEL_DEADLINE_SECONDS
    while True:
        windows = run_windows(server.demo.env)
        match = next((window for window in windows if found(window)), None)
        if match is not None:
            return match
        if time.monotonic() > deadline:
            pytest.fail(
                f"no run {describe}; runs seen: {windows}\n"
                f"dagster_daemon log tail:\n{server.daemon_log_tail()}"
            )
        time.sleep(POLL_SECONDS)


@pytest.mark.parametrize("demo", ["postgres"], indirect=True)
def test_postgres_server_runs_two_pipelines_at_once_but_never_one_twice(stats_sync_held, server):
    began = time.monotonic()
    try:
        served = server.demo.project / "current"
        validated = subprocess.run(
            ["uv", "run", "adops", "validate", "--project", str(served)],
            cwd=REPO, capture_output=True, text=True,
        )  # fmt: skip
        assert validated.returncode == 0, validated.stdout + validated.stderr

        held = wait_for_window(
            server,
            f"of {SECOND_PIPELINE} in STARTED",
            lambda w: (w.pipeline, w.status) == (SECOND_PIPELINE, "STARTED"),
        )
        overlapping = wait_for_window(
            server,
            f"of {PIPELINE} succeeded after {SECOND_PIPELINE} started",
            lambda w: (w.pipeline, w.status) == (PIPELINE, "SUCCESS") and w.start > held.start,
        )
        stats_sync_held.close()
        finished = wait_for_window(
            server,
            f"{held.run_id} finished",
            lambda w: w.run_id == held.run_id and w.end is not None,
        )
        windows = run_windows(server.demo.env)

        assert finished.status == "SUCCESS"
        assert held.start < overlapping.start < overlapping.end < finished.end
        by_pipeline = {}
        for window in windows:
            by_pipeline.setdefault(window.pipeline, []).append(window)
        assert set(by_pipeline) == {PIPELINE, SECOND_PIPELINE}
        for runs in by_pipeline.values():
            started = sorted((w for w in runs if w.start is not None), key=lambda w: w.start)
            for earlier, later in itertools.pairwise(started):
                assert earlier.end is not None and earlier.end <= later.start, (earlier, later)
    finally:
        took = time.monotonic() - began
        print(f"\nparallel Pipelines case [{server.demo.warehouse_kind}] took {took:.0f}s")
