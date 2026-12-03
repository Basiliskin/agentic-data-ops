import duckdb
import pytest
import yaml
from typer.testing import CliRunner

from adops.domain.loader import load_pipeline
from adops.domain.transform import TransformStep
from adops.interface import cli
from adops.interface.validate_command import validate_project

runner = CliRunner()

STARTER_ROWS = [(1, "hello from adops")]


@pytest.fixture
def plain(tmp_path, monkeypatch):
    project = tmp_path / "project"
    result = runner.invoke(cli.app, ["init", "--no-git", str(project)])
    assert result.exit_code == 0, result.output
    monkeypatch.delenv("DAGSTER_HOME", raising=False)
    return project


def use_dev_warehouse(project, warehouse):
    path = project / "adops.yaml"
    settings = yaml.safe_load(path.read_text())
    settings["environments"]["dev"]["warehouse"] = warehouse
    path.write_text(yaml.safe_dump(settings))


def run_all(project):
    return runner.invoke(cli.app, ["run", "--all", "--project", str(project)])


def test_a_new_plain_project_validates_with_no_problems(plain):
    report = validate_project(plain, None)

    assert report.problems == []


def test_the_starter_pipeline_is_one_transform_step_on_the_shipped_dbt_project(plain):
    pipeline = load_pipeline((plain / "pipelines" / "starter.yaml").read_text())

    [step] = pipeline.steps
    assert isinstance(step, TransformStep)
    assert step.name != "transform"
    assert (plain / step.project / "dbt_project.yml").is_file()
    assert "stale_after" not in (plain / "pipelines" / "starter.yaml").read_text()
    assert (
        yaml.safe_load((plain / "adops.yaml").read_text())["environments"]["dev"]["sources"] == {}
    )


def test_the_starter_model_reads_no_source_and_no_profile_is_shipped(plain):
    model = (plain / "dbt" / "models" / "starter.sql").read_text()

    assert "source(" not in model
    assert "ref(" not in model
    assert not (plain / "dbt" / "profiles.yml").exists()


def test_run_all_runs_the_starter_pipeline_on_an_empty_duckdb_warehouse(plain, tmp_path):
    database = tmp_path / "warehouse.duckdb"
    use_dev_warehouse(plain, {"type": "duckdb", "path": str(database)})

    result = run_all(plain)

    assert result.exit_code == 0, result.output
    assert "No Pipelines" not in result.output
    assert "step transform_starter: passed" in result.output
    with duckdb.connect(str(database)) as connection:
        rows = connection.execute("SELECT id, message FROM analytics.starter").fetchall()
    assert rows == STARTER_ROWS


def test_run_all_runs_the_starter_pipeline_on_an_empty_postgres_warehouse(
    plain, postgres_warehouse, monkeypatch
):
    connection = postgres_warehouse.connection
    assert postgres_warehouse.schemas().isdisjoint({"analytics"})
    use_dev_warehouse(
        plain,
        {
            "type": "postgres",
            "host": connection.host,
            "port": connection.port,
            "database": connection.database,
            "user": connection.user,
            "password_env": "WAREHOUSE_PASSWORD",
        },
    )
    monkeypatch.setenv("WAREHOUSE_PASSWORD", connection.password)

    result = run_all(plain)

    assert result.exit_code == 0, result.output
    assert "step transform_starter: passed" in result.output
    assert postgres_warehouse.rows("SELECT id, message FROM analytics.starter") == STARTER_ROWS
