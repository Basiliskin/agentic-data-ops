import json
import sys

import pytest
import test_mcp_server
from mcp_harness import secret_values
from test_mcp_server import steps_with_a_reverse_sync
from typer.testing import CliRunner

import adops
from adops.application.environment_warehouse import Opener
from adops.application.ports import (
    PreviewSample,
    ReverseSyncPreview,
    RunResult,
    StepReport,
    StepStatus,
    WarehouseLocked,
)
from adops.infrastructure.background_runs import KEPT_STATUS_FILES, runs_dir, write_status
from adops.infrastructure.run_log_store import write_run_log
from adops.interface import cli, mcp_server, run_command

seams = test_mcp_server.seams
project = test_mcp_server.project

runner = CliRunner()


def test_version_flag_prints_package_version():
    result = runner.invoke(cli.app, ["--version"])

    assert result.exit_code == 0
    assert result.stdout.strip() == adops.__version__


def test_no_arguments_shows_help():
    result = runner.invoke(cli.app, [])

    assert "--version" in result.stdout


def test_version_callback_ignores_unset_flag():
    cli._print_version(False)


def test_main_runs_the_cli(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["adops", "--version"])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == adops.__version__


def test_run_help_shows_the_all_option():
    result = runner.invoke(cli.app, ["run", "--help"], env={"COLUMNS": "200"})

    assert result.exit_code == 0
    assert "--all" in result.output
    assert "Run every Pipeline after the Pipelines whose tables its Transform" in result.output
    assert "(name order breaks ties); stop at the first failure." in result.output
    assert "in name order;" not in result.output


def test_help_lists_the_server_commands():
    result = runner.invoke(cli.app, ["--help"], env={"COLUMNS": "200"})

    for command in ("server-recover", "server-release", "server-rollback"):
        assert command in result.output


RUN_ID = "0123456789abcdef0123456789abcdef"


def run_child(project, *arguments):
    return runner.invoke(
        cli.app,
        ["assistant-run", "--run-id", RUN_ID, "--project", str(project), *arguments],
    )


def stored_status(project) -> dict:
    text = (runs_dir(project) / f"{RUN_ID}.json").read_text()
    leaked = [name for name, value in secret_values().items() if value in text]
    assert not leaked, f"the status file carries the value of {leaked}"
    return json.loads(text)


def assert_finished_cleanly(project) -> None:
    assert sorted(path.name for path in runs_dir(project).iterdir()) == [f"{RUN_ID}.json"]


def test_the_child_command_is_hidden_from_help():
    result = runner.invoke(cli.app, ["--help"], env={"COLUMNS": "200"})

    assert "assistant-run" not in result.output


def test_a_child_run_stores_the_run_reply_and_clears_its_liveness_file(
    project, seams, locks, monkeypatch
):
    monkeypatch.setattr(run_command, "build_run_log_writer", lambda: write_run_log)

    result = run_child(project, "--pipeline", "shop_sync")

    assert result.exit_code == 0, result.output
    status = stored_status(project)
    expected = mcp_server.run_reply(RunResult("shop_sync", "dev", seams.orchestrator.steps))
    [run_log] = [path.name for path in (project / ".adops" / "logs" / "dev").iterdir()]
    assert status == {
        "run_id": RUN_ID,
        "state": "succeeded",
        "kind": "run",
        "environment": "dev",
        "run_log": run_log,
        "result": json.loads(json.dumps(expected)),
    }
    assert locks.timeouts == [0]
    assert_finished_cleanly(project)


def test_a_child_preview_keeps_the_sample_keys(project, seams, locks):
    seams.orchestrator.steps = steps_with_a_reverse_sync()

    result = run_child(project, "--pipeline", "shop_sync", "--preview")

    assert result.exit_code == 0, result.output
    status = stored_status(project)
    expected = mcp_server.preview_reply(RunResult("shop_sync", "dev", seams.orchestrator.steps))
    assert status["kind"] == "preview"
    assert status["result"] == expected
    assert status["result"]["previews"][0]["preview"]["sample_insert_keys"] == [
        "1",
        "2",
        "3",
        "4",
        "5",
    ]


def test_a_child_branch_run_names_the_branch_environment(project, seams, locks):
    result = run_child(project, "--pipeline", "shop_sync", "--branch", "feat")

    assert result.exit_code == 0, result.output
    assert stored_status(project)["environment"] == "br_feat"
    assert locks.events == [("enter", "stage"), ("exit", "stage")]


def test_a_failed_step_is_a_failed_run_with_the_run_reply(project, seams, locks):
    seams.orchestrator.steps = (
        StepReport("sync_shop", StepStatus.FAILED, error="customers: row count differs"),
    )

    result = run_child(project, "--pipeline", "shop_sync")

    assert result.exit_code == 0, result.output
    status = stored_status(project)
    expected = mcp_server.run_reply(RunResult("shop_sync", "dev", seams.orchestrator.steps))
    assert status["state"] == "failed"
    assert status["result"] == json.loads(json.dumps(expected))
    assert_finished_cleanly(project)


def test_a_busy_warehouse_stores_the_busy_reply(project, seams, locks):
    locks.error = WarehouseLocked("dev", 0)

    result = run_child(project, "--pipeline", "shop_sync")

    assert result.exit_code == 0, result.output
    status = stored_status(project)
    assert status["state"] == "failed"
    assert status["environment"] == "dev"
    assert status["result"] == {
        "error": "The dev Warehouse is busy with another run; try again later."
    }
    assert seams.orchestrator.plans == []
    assert_finished_cleanly(project)


def test_an_unexpected_error_stores_only_its_type(project, seams, locks):
    secret = secret_values()["ADOPS_MCP_DEV_WAREHOUSE_PASSWORD"]
    seams.errors["build_environment_warehouse"] = RuntimeError(
        f"connect failed with password {secret}"
    )

    result = run_child(project, "--pipeline", "shop_sync")

    assert result.exit_code == 0, result.output
    assert secret not in (runs_dir(project) / f"{RUN_ID}.json").read_text()
    assert stored_status(project)["result"] == {"error": "unexpected RuntimeError"}
    assert_finished_cleanly(project)


def test_a_refused_target_is_stored_without_running(project, seams, locks):
    result = run_child(project, "--pipeline", "../shop_sync")

    assert result.exit_code == 0, result.output
    status = stored_status(project)
    assert status["state"] == "failed"
    assert status["run_log"] is None
    assert "plain" in status["result"]["error"]
    assert seams.calls == []


def test_a_failed_run_records_its_run_log(project, seams, locks, monkeypatch):
    monkeypatch.setattr(run_command, "build_run_log_writer", lambda: write_run_log)
    locks.error = WarehouseLocked("dev", 0)

    run_child(project, "--pipeline", "shop_sync")

    [run_log] = [path.name for path in (project / ".adops" / "logs" / "dev").iterdir()]
    assert stored_status(project)["run_log"] == run_log


def test_the_child_runs_with_the_assistant_guards(project, monkeypatch):
    calls = []

    def fake_run_project(*arguments, **options):
        calls.append(options)
        return RunResult("shop_sync", "dev", ())

    monkeypatch.setattr(run_command, "run_project", fake_run_project)

    result = run_child(project, "--pipeline", "shop_sync")

    assert result.exit_code == 0, result.output
    [options] = calls
    assert options["lock_timeout"] == 0
    assert options["opener"] is Opener.ASSISTANT


def test_a_reported_write_is_stored_as_refused(project, seams, locks):
    sample = PreviewSample(inserts=(), updates=(), deletes=(), kept=())
    written = ReverseSyncPreview(3, 0, 0, 0, sample, written=True)
    seams.orchestrator.steps = (StepReport("push_crm", StepStatus.PASSED, preview=written),)

    run_child(project, "--pipeline", "shop_sync")

    assert "the Assistant only Previews" in stored_status(project)["result"]["error"]


@pytest.mark.parametrize("run_id", ["../../etc", "/tmp/x", "A" * 32, "a" * 31])
def test_a_bad_run_id_is_refused_before_any_file(project, monkeypatch, run_id):
    before = sorted(project.rglob("*"))
    called = []
    monkeypatch.setattr(run_command, "run_project", lambda *a, **k: called.append(a))

    result = runner.invoke(
        cli.app,
        ["assistant-run", "--run-id", run_id, "--pipeline", "shop_sync", "--project", str(project)],
    )

    assert result.exit_code != 0
    assert sorted(project.rglob("*")) == before
    assert called == []


def test_a_symlinked_adops_folder_is_refused(project, tmp_path_factory, seams, locks):
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    (project / ".adops").symlink_to(elsewhere, target_is_directory=True)

    result = run_child(project, "--pipeline", "shop_sync")

    assert result.exit_code == 1
    assert "symlink" in result.output
    assert list(elsewhere.iterdir()) == []
    assert seams.calls == []


def test_a_finished_child_prunes_old_status_files(project, seams, locks):
    for number in range(KEPT_STATUS_FILES + 3):
        write_status(project, f"{number:032x}", {"state": "succeeded"})

    run_child(project, "--pipeline", "shop_sync")

    assert len(list(runs_dir(project).glob("*.json"))) == KEPT_STATUS_FILES
    assert (runs_dir(project) / f"{RUN_ID}.json").exists()


def test_a_prune_problem_does_not_fail_the_child(project, seams, locks, monkeypatch):
    def broken_prune(project):
        raise OSError("disk went away")

    monkeypatch.setattr(mcp_server, "prune_statuses", broken_prune)

    result = run_child(project, "--pipeline", "shop_sync")

    assert result.exit_code == 0
    assert stored_status(project)["state"] == "succeeded"
