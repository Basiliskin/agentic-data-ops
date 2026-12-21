"""Community Sources with real pinned connectors: airbyte-source-faker and a YAML manifest on
airbyte-cdk, read from a local test HTTP server. Needs PyPI for the two installs, no database.

Every test name holds "community" and no other Source kind, so the job that selects
`-k community` runs exactly these and the database jobs run none of them.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml
from community.http_server import TEXT_ID, TIME_FORMAT, Read, RunningShopApi, running_shop_api
from typer.testing import CliRunner

from adops.application.connection_check import ConnectionKind, check_connections
from adops.application.ports import ResolvedCommunitySource, RunResult, StepStatus
from adops.application.run_lifecycle import run_and_record, save_settings_marker
from adops.application.run_pipeline import InOrderOrchestrator
from adops.domain.checks import CheckName, CheckStatus
from adops.domain.loader import load_project_settings
from adops.infrastructure import community_feed
from adops.infrastructure.airbyte_connector import (
    CONNECTORS_FOLDER,
    INSTALLED_MARKER,
    LAST_USED_MARKER,
    ConnectorInstall,
    ConnectorState,
)
from adops.infrastructure.connection_probe import DriverConnectionProbe
from adops.infrastructure.run_log_store import run_log_dir
from adops.interface import cli
from adops.interface.mcp_server import environment_connection_check, list_run_logs, read_run_log
from adops.interface.run_command import run_context

FAKER_VERSION = "7.2.4"
CDK_VERSION = "7.51.0"
FAKER_COUNT = 25
FAKER_SEED = 7
MANIFEST = Path(__file__).parent / "community" / "manifest.yaml"
MANIFEST_PATH = "connectors/shop.yaml"
PIPELINE = "shop"
STAGE = "stage"
TOKEN_ENV = "SHOP_API_TOKEN"
TOKEN = "community-sentinel-token-5d1f9a"
PII_SALT_ENV = "SHOP_PII_SALT"
PII_SALT = "placeholder-pii-salt"
PYTHON = f"py{sys.version_info.major}.{sys.version_info.minor}"
DAY = 24 * 60 * 60

PASS = CheckStatus.PASS
FULL_REFRESH_CHECKS = [
    (CheckName.SOURCE_TABLES_EXIST, PASS),
    (CheckName.SOURCE_NOT_EMPTY, PASS),
    (CheckName.PRIMARY_KEY_UNIQUE, PASS),
    (CheckName.PRIMARY_KEY_NOT_NULL, PASS),
    (CheckName.ROW_COUNT_MATCHES, PASS),
]
SYNC_CUSTOMERS = {
    "name": "sync_customers",
    "source": "shop",
    "tables": [{"name": "customers", "mode": "full_refresh", "primary_key": "id"}],
}
SYNC_FAKER = {
    "name": "sync_faker",
    "source": "faker",
    "tables": [
        {"name": "users", "mode": "full_refresh", "primary_key": "id"},
        {"name": "products", "mode": "full_refresh", "primary_key": "id"},
    ],
}


def faker_source() -> dict[str, Any]:
    return {
        "type": "airbyte",
        "connector": "source-faker",
        "version": FAKER_VERSION,
        "config": {"count": FAKER_COUNT, "seed": FAKER_SEED, "parallelism": 1},
    }


def manifest_source(base_url: str, version: str = CDK_VERSION, **config: Any) -> dict[str, Any]:
    return {
        "type": "airbyte",
        "manifest": MANIFEST_PATH,
        "version": version,
        "config": {"base_url": base_url, "api_token_env": TOKEN_ENV, **config},
    }


@dataclass(frozen=True)
class SharedInstalls:
    """The session's one Connector Install per pin, and when each was built."""

    folder: Path
    installed_at: dict[str, float]


@pytest.fixture(scope="session")
def community_installs(tmp_path_factory: pytest.TempPathFactory) -> SharedInstalls:
    """Installs faker and airbyte-cdk once; an install or PyPI failure fails every test."""
    root = tmp_path_factory.mktemp("community-installs")
    pins = [
        ResolvedCommunitySource("source-faker", None, FAKER_VERSION, {}),
        ResolvedCommunitySource(None, MANIFEST_PATH, CDK_VERSION, {}),
    ]
    installed_at = {}
    for pin in pins:
        install = ConnectorInstall(root, pin)
        install.install()
        installed_at[install.folder.name] = (install.folder / INSTALLED_MARKER).stat().st_mtime
    return SharedInstalls(root / CONNECTORS_FOLDER, installed_at)


@pytest.fixture
def community_shop_api() -> Iterator[RunningShopApi]:
    with running_shop_api(TOKEN) as running:
        yield running


@dataclass(frozen=True)
class CommunityProject:
    """A Project folder with a DuckDB dev Warehouse, run through the same path as adops run."""

    directory: Path
    shop_url: str
    manifest_version: str = CDK_VERSION

    def write(
        self,
        steps: list[dict[str, Any]],
        schedule: str | None = None,
        shop_config: dict[str, Any] | None = None,
    ) -> None:
        sources = {
            "shop": manifest_source(self.shop_url, self.manifest_version, **(shop_config or {})),
            "faker": faker_source(),
        }
        settings = {
            "pii_salt_env": PII_SALT_ENV,
            "environments": {
                name: {
                    "warehouse": {"type": "duckdb", "path": f"{name}.duckdb"},
                    "sources": sources,
                }
                for name in ("dev", "stage")
            },
        }
        (self.directory / "adops.yaml").write_text(yaml.safe_dump(settings))
        pipelines = self.directory / "pipelines"
        pipelines.mkdir(exist_ok=True)
        pipeline: dict[str, Any] = {"name": PIPELINE, "steps": steps}
        if schedule is not None:
            pipeline["schedule"] = schedule
        (pipelines / f"{PIPELINE}.yaml").write_text(yaml.safe_dump(pipeline))
        (self.directory / ".env").write_text(f"{TOKEN_ENV}={TOKEN}\n{PII_SALT_ENV}={PII_SALT}\n")

    def run(self, *steps: dict[str, Any], environment: str = "dev") -> RunResult:
        self.write(list(steps))
        context = run_context(self.directory, InOrderOrchestrator(), lock_timeout=30)
        return run_and_record(context, PIPELINE, environment, None)

    def deploy_to_stage(self, steps: list[dict[str, Any]], **shop_config: Any) -> RunResult:
        """What `adops run --all --changed --env stage` does for this one Pipeline."""
        self.write(steps, schedule="daily at 06:00", shop_config=shop_config)
        context = run_context(self.directory, InOrderOrchestrator(), lock_timeout=30)
        result = run_and_record(context, PIPELINE, STAGE, None, changed=True)
        if result.succeeded:
            save_settings_marker(context.source, context.open_warehouse, STAGE, 30)
        return result

    def retype_in_manifest(self, column: str, json_type: str | list[str]) -> None:
        path = self.directory / MANIFEST_PATH
        manifest = yaml.safe_load(path.read_text())
        properties = manifest["streams"][0]["schema_loader"]["schema"]["properties"]
        properties[column]["type"] = json_type
        path.write_text(yaml.safe_dump(manifest))

    def record(self, record_id: str, table: str, *changes: str) -> None:
        folder = self.directory / "pipelines" / "accepted"
        folder.mkdir(parents=True, exist_ok=True)
        record = {"pipeline": PIPELINE, "table": table, "changes": list(changes)}
        (folder / f"{record_id}.yaml").write_text(yaml.safe_dump(record))

    def query(self, sql: str, environment: str = "dev") -> list[tuple[Any, ...]]:
        path = self.directory / f"{environment}.duckdb"
        with duckdb.connect(str(path), read_only=True) as connection:
            return connection.execute(sql).fetchall()

    def count(self, schema: str, table: str, environment: str = "dev") -> int:
        [(found,)] = self.query(f"SELECT count(*) FROM {schema}.{table}", environment)
        return found

    def column_type(self, schema: str, table: str, column: str, environment: str = "dev") -> str:
        [(found,)] = self.query(
            "SELECT data_type FROM information_schema.columns WHERE table_schema = "
            f"'{schema}' AND table_name = '{table}' AND column_name = '{column}'",
            environment,
        )
        return found

    def columns(self, schema: str, table: str, environment: str = "dev") -> dict[str, str]:
        found = self.query(
            "SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = "
            f"'{schema}' AND table_name = '{table}'",
            environment,
        )
        return dict(found)

    def check_connections(self) -> list[Any]:
        environment = load_project_settings((self.directory / "adops.yaml").read_text())
        return check_connections(
            environment.environments["dev"],
            ["shop"],
            {TOKEN_ENV: TOKEN},
            DriverConnectionProbe(self.directory),
        )


def new_community_project(directory: Path, shop_url: str, **options: Any) -> CommunityProject:
    (directory / MANIFEST_PATH).parent.mkdir(parents=True)
    shutil.copyfile(MANIFEST, directory / MANIFEST_PATH)
    return CommunityProject(directory, shop_url, **options)


@pytest.fixture
def community_project(
    tmp_path: Path, community_installs: SharedInstalls, community_shop_api: RunningShopApi
) -> CommunityProject:
    """A fresh Project whose .adops/connectors is the session's shared install folder."""
    (tmp_path / CONNECTORS_FOLDER).parent.mkdir(parents=True)
    (tmp_path / CONNECTORS_FOLDER).symlink_to(community_installs.folder, target_is_directory=True)
    return new_community_project(tmp_path, community_shop_api.base_url)


def verdicts(report: Any, table: str) -> list[tuple[CheckName, CheckStatus]]:
    return [(check.check, check.status) for check in report.checks if check.table == table]


def test_community_faker_users_and_products_load_as_full_refresh_tables(community_project):
    first = community_project.run(SYNC_FAKER)
    second = community_project.run(SYNC_FAKER)

    for result in (first, second):
        assert result.succeeded, result
        [report] = result.steps
        assert report.rows_loaded == {"users": FAKER_COUNT, "products": FAKER_COUNT}
        assert verdicts(report, "users") == FULL_REFRESH_CHECKS
        assert verdicts(report, "products") == FULL_REFRESH_CHECKS
    assert community_project.count("raw_faker", "users") == FAKER_COUNT
    assert community_project.count("raw_faker", "products") == FAKER_COUNT
    assert community_project.column_type("raw_faker", "users", "address") == "JSON"


def test_community_manifest_sync_passes_the_built_in_checks(community_project):
    result = community_project.run(SYNC_CUSTOMERS)

    [report] = result.steps
    assert report.status is StepStatus.PASSED
    assert verdicts(report, "customers") == FULL_REFRESH_CHECKS
    assert community_project.count("raw_shop", "customers") == 5
    assert community_project.column_type("raw_shop", "customers", "amount") == "BIGINT"
    assert community_project.column_type("raw_shop", "customers", "address") == "JSON"


def test_community_duplicate_id_fails_primary_key_unique_and_later_steps_do_not_run(
    community_project, community_shop_api
):
    community_shop_api.api.duplicate_id = True

    result = community_project.run(SYNC_CUSTOMERS, SYNC_FAKER)

    customers, faker = result.steps
    assert not result.succeeded
    assert customers.status is StepStatus.CHECK_FAILED
    assert (CheckName.PRIMARY_KEY_UNIQUE, CheckStatus.FAIL) in verdicts(customers, "customers")
    assert faker.status is StepStatus.SKIPPED
    assert community_project.query(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'raw_faker'"
    ) == [(0,)]


def test_community_manifest_type_change_halts_until_an_accepted_change_record(
    community_project, community_shop_api
):
    assert community_project.run(SYNC_CUSTOMERS, environment=STAGE).succeeded
    community_project.retype_in_manifest("amount", ["null", "string"])
    community_shop_api.api.amount_as_text = True

    halted = community_project.run(SYNC_CUSTOMERS, environment=STAGE)

    [report] = halted.steps
    assert report.status is StepStatus.FAILED
    assert report.error == (
        "Step sync_customers: Breaking Change in customers: amount retyped (bigint -> text)"
        " — add an accepted-change record for customers to the PR"
    )
    assert community_project.column_type("raw_shop", "customers", "amount", STAGE) == "BIGINT"

    community_project.record("amount-text", "customers", "amount retyped (bigint -> text)")
    accepted = community_project.run(SYNC_CUSTOMERS, environment=STAGE)

    assert accepted.succeeded, accepted
    assert accepted.steps[0].rows_loaded == {"customers": 5}
    # adops never rewrites a Warehouse column (ADR-0017): dlt adds a text variant beside it.
    assert community_project.column_type("raw_shop", "customers", "amount", STAGE) == "BIGINT"
    assert community_project.query(
        "SELECT amount, amount__v_text FROM raw_shop.customers WHERE id = 1", STAGE
    ) == [(None, "10 EUR")]


KEY_RELOADED = "customers: reloaded from the Source because its primary key was retyped"


def test_community_accepted_key_retype_reloads_the_table_with_a_text_key(
    community_project, community_shop_api
):
    assert community_project.run(SYNC_CUSTOMERS, environment=STAGE).succeeded
    community_project.retype_in_manifest("id", "string")
    community_shop_api.api.ids_as_text = True

    halted = community_project.run(SYNC_CUSTOMERS, environment=STAGE)
    community_project.record("id-text", "customers", "id retyped (bigint -> text)")
    reloaded = community_project.run(SYNC_CUSTOMERS, environment=STAGE)
    again = community_project.run(SYNC_CUSTOMERS, environment=STAGE)

    [halted_report] = halted.steps
    assert halted_report.status is StepStatus.FAILED
    assert halted_report.error == (
        "Step sync_customers: Breaking Change in customers: id retyped (bigint -> text)"
        " — add an accepted-change record for customers to the PR"
    )
    assert reloaded.succeeded, reloaded
    assert f"{KEY_RELOADED} (bigint -> text)" in reloaded.steps[0].notes
    assert reloaded.steps[0].rows_loaded == {"customers": 6}
    assert again.succeeded, again
    assert not any("reloaded from the Source" in note for note in again.steps[0].notes)
    assert "Breaking Change" not in (again.steps[0].error or "")
    columns = community_project.columns("raw_shop", "customers", STAGE)
    assert columns["id"] == "VARCHAR"
    assert [name for name in columns if name.startswith("id__v_")] == []
    assert community_project.query(
        f"SELECT id, name FROM raw_shop.customers WHERE id = '{TEXT_ID}'", STAGE
    ) == [(TEXT_ID, "Al")]


def source_result(results: list[Any]) -> tuple[str, bool, str | None]:
    [found] = [result for result in results if result.kind is ConnectionKind.SOURCE]
    return found.name, found.ok, found.message


def test_community_test_connection_reports_ok_then_unreachable_within_10_s(
    community_project, community_shop_api
):
    community_project.write([SYNC_CUSTOMERS])
    assert source_result(community_project.check_connections()) == ("shop", True, None)

    community_shop_api.stop()
    started = time.monotonic()
    results = community_project.check_connections()
    elapsed = time.monotonic() - started

    assert source_result(results) == ("shop", False, "Source shop is unreachable")
    # The 10 s check limit plus the time to kill the connector's process group.
    assert elapsed < 11


def test_community_test_connection_on_a_fresh_folder_says_it_installs_on_the_first_run(
    tmp_path, community_shop_api
):
    fresh = new_community_project(tmp_path, community_shop_api.base_url)
    fresh.write([SYNC_CUSTOMERS])

    results = fresh.check_connections()

    assert source_result(results) == (
        "shop",
        False,
        f"Source shop: connector {MANIFEST_PATH} {CDK_VERSION} is not installed yet; "
        "it installs on the first run",
    )
    assert not (tmp_path / CONNECTORS_FOLDER).exists()


def invoke_run(project: CommunityProject) -> str:
    result = CliRunner().invoke(cli.app, ["run", PIPELINE, "--project", str(project.directory)])
    return result.output


def test_community_token_appears_in_no_output_log_reply_or_error(
    community_project, community_shop_api, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.DEBUG)
    community_project.write([SYNC_CUSTOMERS])
    passed_output = invoke_run(community_project)
    community_shop_api.api.token = "another-token"
    refused = community_project.run(SYNC_CUSTOMERS)
    mcp_reply = environment_connection_check(community_project.directory, "dev", None)
    community_shop_api.stop()
    down_output = invoke_run(community_project)
    down = community_project.run(SYNC_CUSTOMERS)

    assert "Pipeline shop passed in Environment dev." in passed_output
    assert refused.steps[0].error == (
        "Pipeline shop, Step sync_customers, table customers: Source is unreachable"
    )
    assert down.steps[0].error == (
        "Pipeline shop, Step sync_customers, table customers: Source is unreachable"
    )
    logs = sorted(run_log_dir(community_project.directory, "dev").iterdir())
    assert len(logs) == 2, "one Run Log per CLI run"
    log_replies = [
        read_run_log(community_project.directory, "dev", name)
        for name in list_run_logs(community_project.directory, "dev")
    ]
    texts = [
        passed_output,
        down_output,
        *(step.error or "" for step in (*refused.steps, *down.steps)),
        repr(refused),
        repr(down),
        repr(mcp_reply),
        *(log.read_text() for log in logs),
        *log_replies,
        caplog.text,
    ]
    assert [text for text in texts if TOKEN in text] == []


def stale_install(root: Path, version: str, last_used_days_ago: int) -> Path:
    folder = root / f"airbyte-cdk-{version}-{PYTHON}"
    folder.mkdir(parents=True)
    (folder / INSTALLED_MARKER).touch()
    marker = folder / LAST_USED_MARKER
    marker.touch()
    used = time.time() - last_used_days_ago * DAY
    os.utime(marker, (used, used))
    return folder


def test_community_pin_bump_installs_the_new_version_and_prunes_only_long_unused_installs(
    tmp_path, community_installs, community_shop_api
):
    connectors = tmp_path / CONNECTORS_FOLDER
    unused = stale_install(connectors, "7.49.0", last_used_days_ago=31)
    recent = stale_install(connectors, "7.50.0", last_used_days_ago=1)
    bumped = new_community_project(tmp_path, community_shop_api.base_url)

    assert bumped.run(SYNC_CUSTOMERS).succeeded

    assert (connectors / f"airbyte-cdk-{CDK_VERSION}-{PYTHON}" / INSTALLED_MARKER).is_file()
    assert not unused.exists()
    assert recent.is_dir()


def test_community_installs_are_built_once_per_session_and_marked_used(community_installs):
    for name, installed_at in community_installs.installed_at.items():
        folder = community_installs.folder / name
        assert (folder / INSTALLED_MARKER).stat().st_mtime == installed_at
        assert (folder / LAST_USED_MARKER).stat().st_mtime >= installed_at
    assert sorted(community_installs.installed_at) == [
        f"airbyte-cdk-{CDK_VERSION}-{PYTHON}",
        f"airbyte-source-faker-{FAKER_VERSION}-{PYTHON}",
    ]


def test_community_config_change_reruns_a_stage_deploy_only_from_its_sync_step(
    community_project,
):
    steps = [SYNC_FAKER, SYNC_CUSTOMERS]
    first = community_project.deploy_to_stage(steps, page_size=2)
    unchanged = community_project.deploy_to_stage(steps, page_size=2)
    reconfigured = community_project.deploy_to_stage(steps, page_size=3)

    assert [step.status for step in first.steps] == [StepStatus.PASSED, StepStatus.PASSED]
    assert [step.status for step in unchanged.steps] == [
        StepStatus.UNCHANGED,
        StepStatus.UNCHANGED,
    ]
    faker, customers = reconfigured.steps
    assert faker.status is StepStatus.UNCHANGED
    assert customers.status is StepStatus.PASSED
    assert customers.rows_loaded == {"customers": 5}
    assert community_project.count("raw_shop", "customers", STAGE) == 5


def digest(value: Any) -> str:
    return hmac.new(PII_SALT.encode(), str(value).encode(), hashlib.sha256).hexdigest()


def sync_customers(**pii: Any) -> dict[str, Any]:
    table: dict[str, Any] = {"name": "customers", "mode": "full_refresh", "primary_key": "id"}
    if pii:
        table["pii"] = pii
    return {"name": "sync_customers", "source": "shop", "tables": [table]}


def test_community_pii_drops_hashes_and_redacts_before_load(community_project):
    step = sync_customers(address="drop", name="hash", note={"redact": ["email"]})

    result = community_project.run(step, environment=STAGE)

    assert result.succeeded, result
    assert result.steps[0].rows_loaded == {"customers": 5}
    columns = community_project.columns("raw_shop", "customers", STAGE)
    assert "address" not in columns
    assert columns["name"] == columns["note"] == "VARCHAR"
    loaded = community_project.query("SELECT name, note FROM raw_shop.customers ORDER BY id", STAGE)
    names = ["Ada", "Bo", "Cy", "Di", "Ed"]
    assert loaded == [(digest(name), "write to <email>") for name in names]
    assert not [row for row in loaded if any(name in cell for name in names for cell in row)]


RELOADED = "customers: reloaded from the Source because a pii change was accepted"


def test_community_hash_on_a_loaded_number_halts_then_reloads_with_no_variant_column(
    community_project,
):
    assert community_project.run(SYNC_CUSTOMERS, environment=STAGE).succeeded
    hashed = sync_customers(amount="hash")

    halted = community_project.run(hashed, environment=STAGE)
    community_project.record("hash-amount", "customers", "amount retyped (bigint -> text)")
    reloaded = community_project.run(hashed, environment=STAGE)
    again = community_project.run(hashed, environment=STAGE)

    [halted_report] = halted.steps
    assert halted_report.status is StepStatus.FAILED
    assert "Breaking Change in customers: amount retyped (bigint -> text)" in (
        halted_report.error or ""
    )
    assert reloaded.succeeded, reloaded
    assert RELOADED in reloaded.steps[0].notes
    assert reloaded.steps[0].rows_loaded == {"customers": 5}
    assert again.succeeded, again
    assert not any(RELOADED in note for note in again.steps[0].notes)
    columns = community_project.columns("raw_shop", "customers", STAGE)
    assert columns["amount"] == "VARCHAR"
    assert [name for name in columns if name.startswith("amount__v_")] == []
    assert community_project.query("SELECT amount FROM raw_shop.customers ORDER BY id", STAGE) == [
        (digest(amount),) for amount in (10, 20, 30, 40, 50)
    ]


def test_community_faker_users_email_gets_counts_only_sampled_and_likely_pii_notes(
    community_project,
):
    result = community_project.run(SYNC_FAKER)

    assert result.succeeded, result
    notes = result.steps[0].notes
    [sampled] = [note for note in notes if note.startswith("Sampled values")]
    [count] = re.findall(r"users\.email email (\d+) of (\d+)", sampled)
    assert 0 < int(count[0]) <= int(count[1]) <= FAKER_COUNT
    [likely] = [note for note in notes if note.startswith("Columns that look like personal")]
    assert "users.email" in likely
    emails = [email for (email,) in community_project.query("SELECT email FROM raw_faker.users")]
    assert len(emails) == FAKER_COUNT
    assert not [email for email in emails if any(email in note for note in notes)]


INCREMENTAL_CUSTOMERS = {"name": "customers", "mode": "incremental", "primary_key": "id"}
NO_BOOKMARK = "2000-01-01T00:00:00Z"
ALL_IDS = [1, 2, 3, 4, 5]


def incremental_customers(**pii: Any) -> dict[str, Any]:
    table: dict[str, Any] = {**INCREMENTAL_CUSTOMERS, "cursor": "updated_at"}
    if pii:
        table["pii"] = pii
    return {"name": "sync_customers", "source": "shop", "tables": [table]}


def local_bookmark(project: CommunityProject, environment: str = "dev") -> Any:
    """The Connector Bookmark the last run saved in the dlt folder's pipeline state."""
    state_file = dlt_folder(project, environment) / "adops_shop_sync_customers" / "state.json"
    state = json.loads(state_file.read_text())
    [source] = state["sources"].values()
    return source["resources"]["customers"]["connector_bookmark"]


def dlt_folder(project: CommunityProject, environment: str = "dev") -> Path:
    return project.directory / ".adops" / "dlt" / environment


def names(project: CommunityProject) -> list[tuple[int, str]]:
    return project.query("SELECT id, name FROM raw_shop.customers ORDER BY id")


def test_community_manifest_incremental_reads_only_new_and_changed_rows_and_merges_them(
    community_project, community_shop_api
):
    api = community_shop_api.api
    first = community_project.run(incremental_customers())
    first_read = api.last_read()
    after_first = local_bookmark(community_project)
    api.upsert(6, "Fe")
    api.upsert(2, "Bea")
    second = community_project.run(incremental_customers())
    second_read = api.last_read()

    assert first.succeeded, first
    assert first_read.since == {NO_BOOKMARK}
    assert sorted(first_read.ids) == ALL_IDS
    assert first.steps[0].rows_loaded == {"customers": 5}
    assert after_first["kind"] == "STREAM"
    assert list(after_first["value"]) == ["updated_at"]
    assert second.succeeded, second
    assert second_read.since == {after_first["value"]["updated_at"]}
    # The CDK keeps the newest updated_at it read and reads from it inclusively, so customer 5,
    # the one row at the bookmark, is read again; every other unchanged row is not.
    assert sorted(second_read.ids) == [2, 5, 6]
    assert second.steps[0].rows_loaded == {"customers": 3}
    assert names(community_project) == [
        (1, "Ada"),
        (2, "Bea"),
        (3, "Cy"),
        (4, "Di"),
        (5, "Ed"),
        (6, "Fe"),
    ]


def test_community_manifest_incremental_resumes_from_the_warehouse_when_the_dlt_folder_is_lost(
    community_project, community_shop_api
):
    api = community_shop_api.api
    assert community_project.run(incremental_customers()).succeeded
    saved = local_bookmark(community_project)["value"]["updated_at"]
    api.last_read()
    shutil.rmtree(dlt_folder(community_project))
    api.upsert(7, "Gu")

    resumed = community_project.run(incremental_customers())

    assert resumed.succeeded, resumed
    assert api.last_read() == Read(frozenset({saved}), [5, 7])
    assert resumed.steps[0].rows_loaded == {"customers": 2}
    assert [number for number, _ in names(community_project)] == [*ALL_IDS, 7]


def test_community_manifest_pii_reload_clears_the_bookmark_and_rereads_every_row(
    community_project, community_shop_api
):
    api = community_shop_api.api
    assert community_project.run(incremental_customers(), environment=STAGE).succeeded
    api.upsert(6, "Fe")
    assert community_project.run(incremental_customers(), environment=STAGE).succeeded
    api.last_read()
    hashed = incremental_customers(name="hash")

    reloaded = community_project.run(hashed, environment=STAGE)
    reread = api.last_read()

    assert reloaded.succeeded, reloaded
    assert any("reloaded from the Source" in note for note in reloaded.steps[0].notes)
    assert reread.since == {NO_BOOKMARK}
    assert sorted(reread.ids) == [*ALL_IDS, 6]
    assert reloaded.steps[0].rows_loaded == {"customers": 6}
    loaded = community_project.query("SELECT id, name FROM raw_shop.customers ORDER BY id", STAGE)
    original = ["Ada", "Bo", "Cy", "Di", "Ed", "Fe"]
    assert loaded == [(number, digest(name)) for number, name in enumerate(original, 1)]


def invoke_backfill(
    project: CommunityProject, table: str, start: str, environment: str = "dev"
) -> Any:
    arguments = ["backfill", PIPELINE, table, "--from", start, "--env", environment]
    return CliRunner().invoke(cli.app, [*arguments, "--project", str(project.directory)])


@pytest.fixture
def sent_bookmarks(monkeypatch: pytest.MonkeyPatch) -> list[ConnectorState]:
    """Every rewound Connector Bookmark a backfill hands to the connector."""
    sent: list[ConnectorState] = []
    rewind = community_feed.rewind_bookmark

    def spy(*args: Any) -> ConnectorState:
        sent.append(rewind(*args))
        return sent[-1]

    monkeypatch.setattr(community_feed, "rewind_bookmark", spy)
    return sent


def test_community_manifest_backfill_rereads_exactly_the_rows_from_the_date(
    community_project, community_shop_api, sent_bookmarks
):
    api = community_shop_api.api
    assert community_project.run(incremental_customers()).succeeded
    api.upsert(6, "Fe")
    assert community_project.run(incremental_customers()).succeeded
    api.last_read()

    backfilled = invoke_backfill(community_project, "customers", "2026-01-03T00:00+00:00")
    reread = api.last_read()

    assert backfilled.exit_code == 0, backfilled.output
    expected = [row["id"] for row in api.customers() if row["updated_at"] >= "2026-01-03"]
    assert sorted(reread.ids) == sorted(expected) == [3, 4, 5, 6]
    assert sent_bookmarks == [ConnectorState("STREAM", {"updated_at": "2026-01-03T00:00:00Z"})]
    [rewound] = [state.value["updated_at"] for state in sent_bookmarks]
    assert datetime.strptime(rewound, TIME_FORMAT).strftime(TIME_FORMAT) == rewound
    assert reread.since == {rewound}
    assert [number for number, _ in names(community_project)] == [*ALL_IDS, 6]


SYNC_FAKER_INCREMENTAL = {
    "name": "sync_faker",
    "source": "faker",
    "tables": [
        {"name": "users", "mode": "incremental", "primary_key": "id", "cursor": "updated_at"},
        {"name": "products", "mode": "incremental", "primary_key": "id", "cursor": "updated_at"},
    ],
}


def load_history(project: CommunityProject) -> list[tuple[Any, ...]]:
    return project.query(
        "SELECT table_name, outcome, rows_loaded, is_backfill FROM adops._adops_load_history"
        " ORDER BY started_at, table_name",
        STAGE,
    )


def test_community_faker_incremental_merges_without_duplicates_and_refuses_a_backfill(
    community_project,
):
    first = community_project.run(SYNC_FAKER_INCREMENTAL, environment=STAGE)
    second = community_project.run(SYNC_FAKER_INCREMENTAL, environment=STAGE)
    history = load_history(community_project)

    refused = invoke_backfill(community_project, "users", "2026-01-01", STAGE)

    assert first.succeeded, first
    assert second.succeeded, second
    for table in ("users", "products"):
        [(rows, ids)] = community_project.query(
            f"SELECT count(*), count(DISTINCT id) FROM raw_faker.{table}", STAGE
        )
        assert rows == ids == FAKER_COUNT
    assert refused.exit_code != 0
    assert (
        "Pipeline shop, Step sync_faker, table users: its Connector Bookmark holds more than one"
        " value, so it cannot be backfilled from a date"
    ) in refused.output
    after = load_history(community_project)
    assert after[: len(history)] == history
    assert [row for row in after[len(history) :] if row[2]] == []
