import fcntl
import hashlib
from pathlib import Path

import duckdb
import psycopg
import pytest
from fakes import FakeStagingCopies
from typer.testing import CliRunner

from adops.application.clean_staging import DropOutcome
from adops.application.ports import WarehouseLocked
from adops.infrastructure.staging_copy_admin import WarehouseStagingCopies
from adops.infrastructure.warehouse_lock import warehouse_lock
from adops.interface import clean_staging_command, cli

runner = CliRunner()

MARKER = "adops_daily_orders_heavy"
SENTINEL = "s3cr3t-clean-staging-sentinel"
DUCKDB_SETTINGS = """
environments:
  dev:
    warehouse: {type: duckdb, path: data/dev.duckdb}
    sources: {}
  stage:
    warehouse: {type: duckdb, path: data/stage.duckdb}
    sources: {}
  prod:
    warehouse: {type: duckdb, path: data/prod.duckdb}
    sources: {}
"""


def postgres_settings(host: str, port: int, database: str, user: str) -> str:
    return "environments:\n" + "".join(
        f"  {name}:\n    warehouse: {{type: postgres, host: {host}, port: {port}, "
        f"database: {database}, user: {user}, password_env: CLEAN_WAREHOUSE_PASSWORD}}\n"
        "    sources: {}\n"
        for name in ("dev", "stage", "prod")
    )


def schema_statements(name: str, marker: str) -> list[str]:
    return [
        f"CREATE SCHEMA {name}",
        f"CREATE TABLE {name}._dlt_version (schema_name VARCHAR)",
        f"INSERT INTO {name}._dlt_version VALUES ('{marker}')",
    ]


SCHEMAS = [
    *schema_statements("raw_shop", "adops_daily_orders"),
    *schema_statements("heavy_shop_abcde", MARKER),
    *schema_statements("br_x__heavy_shop_abcde", MARKER),
    *schema_statements("heavy_users", "users"),
]


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "adops.yaml").write_text(DUCKDB_SETTINGS)
    return tmp_path


def fill_duckdb(path: Path, statements: list[str] = SCHEMAS) -> Path:
    path.parent.mkdir(exist_ok=True)
    with duckdb.connect(str(path)) as connection:
        for statement in statements:
            connection.execute(statement)
    return path


@pytest.fixture
def postgres_project(tmp_path, postgres_warehouse, monkeypatch) -> Path:
    c = postgres_warehouse.connection
    (tmp_path / "adops.yaml").write_text(postgres_settings(c.host, c.port, c.database, c.user))
    monkeypatch.setenv("CLEAN_WAREHOUSE_PASSWORD", c.password)
    return tmp_path


def files(project: Path) -> dict[str, str | None]:
    return {
        str(path.relative_to(project)): (
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        )
        for path in project.rglob("*")
    }


def invoke(project: Path, *arguments: str):
    return runner.invoke(cli.app, ["clean-staging", "--project", str(project), *arguments])


def listing(environment: str) -> str:
    return f"""\
Looked through the whole {environment} Warehouse, including schemas of other Environments and \
Projects that share it.

Staging Copies that adops can prove it made:
  br_x__heavy_shop_abcde
  heavy_shop_abcde
A listed copy may be in use by a load that is running now. Add --delete to drop the ones no run is \
using.

Not proven: named like a Staging Copy, but adops cannot prove it made them, or this database user \
may not read the proof. adops never deletes these, so check them yourself:
  heavy_users
"""


@pytest.mark.parametrize("environment", ["dev", "stage", "prod"])
def test_a_duckdb_warehouse_is_listed_and_nothing_changes(project, environment):
    fill_duckdb(project / "data" / f"{environment}.duckdb")
    state = project / ".adops" / "dlt" / environment / "pipeline"
    state.mkdir(parents=True)
    (state / "state.json").write_text("{}")
    before = files(project)

    result = invoke(project, "--env", environment)

    assert result.exit_code == 0, result.output
    assert result.output == listing(environment)
    assert files(project) == before


@pytest.mark.parametrize("environment", ["dev", "stage", "prod"])
def test_a_postgres_warehouse_is_listed_and_nothing_changes(
    postgres_project, postgres_warehouse, environment
):
    postgres_warehouse.execute(*SCHEMAS)
    state = postgres_project / ".adops" / "dlt" / environment
    state.mkdir(parents=True)
    before, schemas = files(postgres_project), postgres_warehouse.schemas()

    result = invoke(postgres_project, "--env", environment)

    assert result.exit_code == 0, result.output
    assert result.output == listing(environment)
    assert files(postgres_project) == before
    assert postgres_warehouse.schemas() == schemas


def test_dev_is_the_default_environment(project):
    fill_duckdb(project / "data" / "dev.duckdb")

    assert invoke(project).output == listing("dev")


def test_nothing_found_does_not_claim_the_warehouse_is_clean(project):
    fill_duckdb(project / "data" / "dev.duckdb", ["CREATE SCHEMA raw_shop"])

    result = invoke(project)

    assert result.exit_code == 0
    assert result.output.splitlines()[-1] == (
        "No leftover Staging Copy that adops can prove it made was found among the schemas this "
        "database user can see."
    )
    assert "clean" not in result.output


def test_a_missing_duckdb_file_lists_nothing_and_creates_nothing(project):
    before = files(project)

    result = invoke(project)

    assert result.exit_code == 0, result.output
    assert result.output == (
        "The dev Warehouse file does not exist yet, so there is nothing to list.\n"
    )
    assert files(project) == before


def test_a_locked_copy_is_reported_as_in_use(postgres_project, postgres_warehouse, monkeypatch):
    postgres_warehouse.execute(*SCHEMAS)
    monkeypatch.setattr(
        clean_staging_command,
        "build_staging_copies",
        lambda *args, **options: WarehouseStagingCopies(*args, **options, schema_lock_seconds=0.3),
    )

    with psycopg.connect(postgres_warehouse.dsn) as holder:
        holder.execute("LOCK TABLE heavy_shop_abcde._dlt_version IN ACCESS EXCLUSIVE MODE")
        result = invoke(postgres_project)

    assert result.exit_code == 0, result.output
    assert result.output.endswith(
        "In use: another database session kept these locked for 10 seconds, so adops could not "
        "check them:\n  heavy_shop_abcde\n"
    )
    assert "made:\n  br_x__heavy_shop_abcde\nA listed" in result.output


def test_a_postgres_listing_does_not_wait_for_the_warehouse_lock(
    postgres_project, postgres_warehouse
):
    postgres_warehouse.execute(*SCHEMAS)

    with warehouse_lock(postgres_warehouse.connection, postgres_project, "dev", 0):
        result = invoke(postgres_project)

    assert result.output == listing("dev")


def test_a_held_duckdb_warehouse_lock_is_busy(project):
    path = fill_duckdb(project / "data" / "dev.duckdb")
    lock = path.with_name(path.name + ".lock")

    with lock.open("ab") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        result = invoke(project)

    assert result.exit_code == 1
    assert result.output == "Environment dev: warehouse busy, try again later\n"


def test_a_duckdb_file_held_by_another_process_is_busy(project, duckdb_held_by_another_process):
    path = fill_duckdb(project / "data" / "dev.duckdb")

    with duckdb_held_by_another_process(path):
        result = invoke(project)

    assert result.exit_code == 1
    assert result.output == "Environment dev: warehouse busy, try again later\n"


def test_an_unreachable_postgres_prints_no_secret_or_host(tmp_path, monkeypatch):
    (tmp_path / "adops.yaml").write_text(postgres_settings("127.0.0.1", 1, "wh", "adops"))
    monkeypatch.setenv("CLEAN_WAREHOUSE_PASSWORD", SENTINEL)

    result = invoke(tmp_path)

    assert result.exit_code == 1
    assert result.output == "Environment dev: Warehouse is unreachable\n"


def test_a_missing_secret_names_the_variable(tmp_path, monkeypatch):
    (tmp_path / "adops.yaml").write_text(postgres_settings("127.0.0.1", 1, "wh", "adops"))
    monkeypatch.delenv("CLEAN_WAREHOUSE_PASSWORD", raising=False)

    result = invoke(tmp_path)

    assert result.exit_code == 1
    assert "CLEAN_WAREHOUSE_PASSWORD" in result.output


def test_an_unknown_environment_names_the_known_ones(project):
    result = invoke(project, "--env", "qa")

    assert result.exit_code == 1
    assert result.output == (
        "environments.qa: no Environment with this name (available: dev, prod, stage)\n"
    )


def test_a_folder_without_settings_is_refused(tmp_path):
    result = invoke(tmp_path)

    assert result.exit_code == 1
    assert "adops.yaml" in result.output
    assert files(tmp_path) == {}


def test_an_unexpected_error_prints_only_its_type(project, monkeypatch):
    def explode(*_args, **_options):
        raise KeyError(SENTINEL)

    monkeypatch.setattr(clean_staging_command, "build_staging_copies", explode)

    result = invoke(project)

    assert result.exit_code == 1
    assert result.output == "unexpected KeyError while listing Staging Copies\n"


def test_the_help_says_what_changes_nothing_and_where_branches_are():
    result = runner.invoke(cli.app, ["clean-staging", "--help"], env={"COLUMNS": "200"})

    assert result.exit_code == 0
    assert "Nothing is changed without --delete" in result.output
    assert "--env stage covers Branch Environments too" in result.output
    assert "[default: dev]" in result.output
    assert "clean-staging" in runner.invoke(cli.app, ["--help"]).output


def delete(project: Path, *arguments: str):
    return invoke(project, "--delete", *arguments)


def test_delete_drops_the_proven_copies_and_says_what_it_kept(project):
    path = fill_duckdb(project / "data" / "dev.duckdb")

    result = delete(project)

    assert result.exit_code == 0, result.output
    assert (
        result.output
        == """\
Looked through the whole dev Warehouse, including schemas of other Environments and Projects that \
share it.

Dropped Staging Copies:
  br_x__heavy_shop_abcde
  heavy_shop_abcde

Not proven: named like a Staging Copy, but adops cannot prove it made them, or this database user \
may not read the proof. adops never deletes these, so check them yourself:
  heavy_users
"""
    )
    with duckdb.connect(str(path)) as connection:
        assert connection.execute("SELECT * FROM raw_shop._dlt_version").fetchall() == [
            ("adops_daily_orders",)
        ]


def test_a_delete_with_a_missing_duckdb_file_creates_nothing(project):
    before = files(project)

    result = delete(project)

    assert result.exit_code == 0, result.output
    assert result.output == (
        "The dev Warehouse file does not exist yet, so there is nothing to delete.\n"
    )
    assert files(project) == before


def test_a_delete_waits_five_minutes_for_the_lock_and_says_so(project, warehouses, locks):
    fill_duckdb(project / "data" / "dev.duckdb")
    locks.error = WarehouseLocked("dev", clean_staging_command.DELETE_LOCK_SECONDS)

    result = delete(project)

    assert result.exit_code == 1
    assert locks.timeouts == [300]
    assert result.output == "Another run is using the dev Warehouse; gave up after 5 minutes.\n"


def test_a_delete_on_a_file_held_outside_adops_is_busy(
    project, duckdb_held_by_another_process, monkeypatch
):
    path = fill_duckdb(project / "data" / "dev.duckdb")
    monkeypatch.setattr("adops.infrastructure.warehouse_lock.DUCKDB_CLOSE_GRACE_SECONDS", 0)

    with duckdb_held_by_another_process(path):
        result = delete(project)

    assert result.exit_code == 1
    assert result.output == "Environment dev: warehouse busy, try again later\n"


def test_a_delete_on_an_unreachable_postgres_prints_no_secret_or_host(tmp_path, monkeypatch):
    (tmp_path / "adops.yaml").write_text(postgres_settings("127.0.0.1", 1, "wh", "adops"))
    monkeypatch.setenv("CLEAN_WAREHOUSE_PASSWORD", SENTINEL)

    result = delete(tmp_path)

    assert result.exit_code == 1
    assert result.output == "Environment dev: Warehouse is unreachable\n"


@pytest.mark.parametrize(
    ("outcomes", "lost_after", "expected"),
    [
        (
            {"heavy_b": DropOutcome.UNKNOWN},
            None,
            """\
Dropped Staging Copies:
  heavy_a

Unknown: the drop ended with an error, and adops could not check whether the schema is gone:
  heavy_b

List the copies again to see whether these are still there.
""",
        ),
        (
            {"heavy_a": DropOutcome.UNKNOWN, "heavy_b": DropOutcome.FAILED},
            None,
            """\
Not dropped, because the Warehouse did not complete the drop:
  heavy_b

Unknown: the drop ended with an error, and adops could not check whether the schema is gone:
  heavy_a

List the copies again to see whether these are still there.

Run the same command again to try the ones that were not dropped.
""",
        ),
        (
            {},
            "drop heavy_a",
            """\
The Warehouse lock was lost before adops finished, so a run may have started meanwhile. adops \
dropped nothing more after it noticed. Check the runs that started in that time, and run a failed \
one again.

Dropped Staging Copies:
  heavy_a

Not dropped, because the Warehouse lock was lost:
  heavy_b

Run the same command again to try the ones that were not dropped.
""",
        ),
        (
            {},
            "drop heavy_b",
            """\
The Warehouse lock was lost before adops finished, so a run may have started meanwhile. adops \
dropped nothing more after it noticed. Check the runs that started in that time, and run a failed \
one again.

Dropped Staging Copies:
  heavy_a
  heavy_b
""",
        ),
    ],
)
def test_a_delete_that_ends_early_or_unsure_says_so(
    project, locks, monkeypatch, outcomes, lost_after, expected
):
    locks.lost_after = lost_after
    copies = FakeStagingCopies(
        {"heavy_a": [MARKER], "heavy_b": [MARKER]}, outcomes=outcomes, locks=locks
    )
    monkeypatch.setattr(
        clean_staging_command, "build_staging_copies", lambda *args, **options: copies
    )

    result = delete(project)

    assert result.exit_code == 1
    assert result.output.split("\n\n", 1)[1] == expected


def test_a_duckdb_view_is_not_named_and_stays_but_no_longer_works(project):
    path = fill_duckdb(
        project / "data" / "dev.duckdb",
        [*SCHEMAS, "CREATE VIEW totals AS SELECT * FROM heavy_shop_abcde._dlt_version"],
    )

    assert invoke(project).output == listing("dev")
    result = delete(project)

    assert result.exit_code == 0, result.output
    assert "Dropped Staging Copies:\n  br_x__heavy_shop_abcde\n  heavy_shop_abcde\n\n" in (
        result.output
    )
    with duckdb.connect(str(path)) as connection:
        names = connection.execute("SELECT view_name FROM duckdb_views() WHERE NOT internal")
        assert names.fetchall() == [("totals",)]
        with pytest.raises(duckdb.Error):
            connection.execute("SELECT * FROM totals")


OLD_SHARED_SCHEMA = (
    "    may be an old shared schema, which adops before 0.16.0 used for several Steps; do not use "
    "--delete while an older adops still loads into this Warehouse\n"
)


def test_views_and_possible_old_schemas_are_printed_under_their_copy(project, monkeypatch):
    copies = FakeStagingCopies(
        {
            "heavy_shop": [MARKER],
            "heavy_shop_abcde": [MARKER],
            "heavy_users": [MARKER],
            "heavy_users_daily": ["users"],
        },
        views={"heavy_shop": ("mart.a", "mart.b"), "heavy_shop_abcde": ("mart.b",)},
        removed={"heavy_shop": ("mart.a", "mart.b")},
    )
    monkeypatch.setattr(
        clean_staging_command, "build_staging_copies", lambda *args, **options: copies
    )

    listed = invoke(project)
    deleted = delete(project)

    assert listed.exit_code == deleted.exit_code == 0
    assert (
        "made:\n"
        "  heavy_shop\n"
        "    would also remove the view mart.a\n"
        "    would also remove the view mart.b\n"
        f"{OLD_SHARED_SCHEMA}"
        "  heavy_shop_abcde\n"
        "    would also remove the view mart.b\n"
        f"  heavy_users\n{OLD_SHARED_SCHEMA}"
        "A listed copy" in listed.output
    )
    assert listed.output.endswith("yourself:\n  heavy_users_daily\n")
    assert (
        "Dropped Staging Copies:\n"
        "  heavy_shop\n"
        "    also removed the view mart.a\n"
        "    also removed the view mart.b\n"
        "  heavy_shop_abcde\n"
        "  heavy_users\n\n" in deleted.output
    )
    assert "may be an old" not in deleted.output
