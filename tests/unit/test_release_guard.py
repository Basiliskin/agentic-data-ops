import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "release.yml"
RELEASE = yaml.safe_load(WORKFLOW.read_text())
GUARD, PYPI = RELEASE["jobs"]["guard"], RELEASE["jobs"]["pypi"]
[STEP] = GUARD["steps"]
SHA = "c532af8ea33e79bd1a8d6669eb6db4fd021cec1d"
OTHER_SHA = "273c1319bcbe05f643273aac7dc7d73aa228eff3"
CHECKS = ["ci.yml", "pages.yml"]
QUERY_FAILS = "query fails"
FAKE_GH = """#!/bin/bash
printf '%s\\n' "$@" > "$FAKE_DIR/$4.args"
[ -e "$FAKE_DIR/$4" ] || { echo "HTTP 403" >&2; exit 1; }
jq -r "${@: -1}" "$FAKE_DIR/$4"
"""


def run_record(workflow, status="completed", conclusion="success", sha=SHA):
    url = f"https://github.com/runs/{workflow}"
    return [{"headSha": sha, "status": status, "conclusion": conclusion, "url": url}]


def run_guard(tmp_path, sha=SHA, **answers):
    (tmp_path / "gh").write_text(FAKE_GH)
    (tmp_path / "gh").chmod(0o755)
    for workflow in CHECKS:
        answer = answers.get(workflow.removesuffix(".yml"), run_record(workflow))
        if answer != QUERY_FAILS:
            (tmp_path / workflow).write_text(answer if answer == "" else json.dumps(answer))
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "FAKE_DIR": str(tmp_path)}
    if sha is not None:
        env["TAGGED_SHA"] = sha
    return subprocess.run(
        ["bash", "-e", "-c", STEP["run"]], env=env, capture_output=True, text=True
    )


def test_passes_when_both_are_green(tmp_path):
    result = run_guard(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ci.yml: green" in result.stdout and "pages.yml: green" in result.stdout


@pytest.mark.parametrize("workflow", CHECKS)
@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        pytest.param([], "no run found", id="missing"),
        pytest.param("", "no run found", id="empty output"),
        pytest.param(QUERY_FAILS, "query failed", id="query fails"),
        pytest.param({"status": "queued", "conclusion": ""}, "(queued)", id="queued"),
        pytest.param({"status": "in_progress", "conclusion": ""}, "(in_progress)", id="running"),
        pytest.param({"conclusion": "failure"}, "(completed/failure)", id="failed"),
        pytest.param({"conclusion": "cancelled"}, "(completed/cancelled)", id="cancelled"),
        pytest.param({"sha": OTHER_SHA}, "another commit", id="other commit"),
    ],
)
def test_refuses_when_one_is_not_green(tmp_path, workflow, answer, reason):
    answer = run_record(workflow, **answer) if isinstance(answer, dict) else answer
    result = run_guard(tmp_path, **{workflow.removesuffix(".yml"): answer})
    lines = {line.split(":")[0]: line for line in result.stdout.splitlines()}
    [other] = set(CHECKS) - {workflow}
    assert result.returncode == 1
    assert reason in lines[workflow] and ": green" in lines[other]
    assert not answer or answer == QUERY_FAILS or answer[0]["url"] in lines[workflow]


def test_refusal_names_both_and_says_how_to_recover(tmp_path):
    result = run_guard(tmp_path, ci=run_record("ci.yml", "in_progress", ""), pages=[])
    assert result.returncode == 1
    for text in [
        "ci.yml: not green", "pages.yml: no run found", "Nothing was published",
        "Do not move the tag", "re-run the failed or cancelled one", "re-run this release workflow",
        "manually started pages run does not count", "pushed to main just now", "will not help",
    ]:  # fmt: skip
        assert text in result.stdout


@pytest.mark.parametrize("sha", ["", None], ids=["empty", "unset"])
@pytest.mark.parametrize("found", [SHA, ""], ids=["real run", "run without commit"])
def test_refuses_without_a_commit_before_asking_github(tmp_path, sha, found):
    runs = {name: run_record(f"{name}.yml", sha=found) for name in ("ci", "pages")}
    result = run_guard(tmp_path, sha=sha, **runs)
    assert result.returncode == 1 and "no commit to check" in result.stdout
    assert not list(tmp_path.glob("*.args"))


@pytest.mark.parametrize("workflow", CHECKS)
def test_asks_for_the_newest_push_run_on_main(tmp_path, workflow):
    run_guard(tmp_path)
    args = (tmp_path / f"{workflow}.args").read_text().splitlines()
    options = dict(zip(args[2::2], args[3::2], strict=True))
    del options["--jq"]
    assert args[:2] == ["run", "list"]
    assert options == {
        "--workflow": workflow, "--commit": SHA, "--branch": "main", "--event": "push",
        "--limit": "1", "--json": "headSha,status,conclusion,url",
    }  # fmt: skip


def test_publishing_cannot_start_without_the_guard():
    assert RELEASE[True] == {"push": {"tags": ["v*"]}}
    assert set(RELEASE["jobs"]) == {"guard", "pypi"} and PYPI["needs"] == "guard"
    for block in [GUARD, PYPI, *GUARD["steps"], *PYPI["steps"]]:
        assert not {"if", "continue-on-error"} & set(block)


def test_guard_checks_the_tagged_commit_with_read_access_only():
    assert set(GUARD) == {"runs-on", "permissions", "steps"}
    assert GUARD["permissions"] == {"actions": "read"}
    assert STEP["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "GH_REPO": "${{ github.repository }}",
        "TAGGED_SHA": "${{ github.sha }}",
    }


def test_publishing_keeps_its_own_protections():
    names = [step.get("name") for step in PYPI["steps"]]
    assert names.index("Tag matches package version") < names.index("Build")
    assert '[ "v$version" = "$GITHUB_REF_NAME" ]' in PYPI["steps"][2]["run"]
    assert PYPI["environment"] == "pypi" and PYPI["permissions"] == {"id-token": "write"}
