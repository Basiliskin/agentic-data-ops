from pathlib import Path

import pytest
from typer.testing import CliRunner

from adops import __version__
from adops.interface import cli
from adops.interface.compose_blocks import upgraded_compose
from adops.interface.project_files import TEMPLATES, adops_owned_files
from adops.interface.project_pin import is_newer, read_pin

runner = CliRunner()

SKILL = ".claude/skills/adops-build/SKILL.md"
INSTALLED_PIN = f"ARG ADOPS_PACKAGE=adops=={__version__}"
UNREADABLE = "could not be read"


def init(path, *args):
    result = runner.invoke(cli.app, ["init", str(path), "--no-git", *args])
    assert result.exit_code == 0, result.output
    return path


def upgrade(path):
    return runner.invoke(cli.app, ["upgrade", "--project", str(path)])


def snapshot(root):
    return {
        str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def backups(root):
    return sorted(str(path.relative_to(root)) for path in root.rglob("*.before-upgrade"))


def set_dockerfile_pin(project, line):
    dockerfile = project / "Dockerfile"
    lines = [
        line if text.startswith("ARG ADOPS_PACKAGE=") else text
        for text in dockerfile.read_text().splitlines()
    ]
    dockerfile.write_text("\n".join(lines) + "\n")


@pytest.fixture
def aged(tmp_path):
    project = init(tmp_path / "project")
    set_dockerfile_pin(project, "ARG ADOPS_PACKAGE=adops==0.0.1")
    (project / SKILL).write_text("an older adops-build Skill\n")
    return project


@pytest.mark.parametrize("flags", [[], ["--demo"]], ids=["plain", "demo"])
def test_upgrade_right_after_init_changes_nothing(tmp_path, flags):
    project = init(tmp_path / "project", *flags)
    before = snapshot(project)

    result = upgrade(project)

    assert result.exit_code == 0, result.output
    assert result.output == "Already up to date.\n"
    assert snapshot(project) == before
    assert backups(project) == []


def test_init_writes_exactly_the_owned_files_upgrade_compares_against(tmp_path):
    project = init(tmp_path / "project")

    for relative, content in adops_owned_files().items():
        assert (project / relative).read_bytes() == content, relative


def test_upgrade_backs_up_each_changed_file_and_installs_the_release(aged):
    old_skill = (aged / SKILL).read_bytes()
    old_dockerfile = (aged / "Dockerfile").read_bytes()

    result = upgrade(aged)

    assert result.exit_code == 0, result.output
    assert backups(aged) == [f"{SKILL}.before-upgrade", "Dockerfile.before-upgrade"]
    assert (aged / f"{SKILL}.before-upgrade").read_bytes() == old_skill
    assert (aged / "Dockerfile.before-upgrade").read_bytes() == old_dockerfile
    assert (aged / SKILL).read_bytes() == adops_owned_files()[SKILL]
    assert read_pin(aged) == __version__
    lines = result.output.splitlines()
    assert lines[:2] == [
        f"Updated {SKILL}; the old version is in {SKILL}.before-upgrade.",
        "Updated Dockerfile; the old version is in Dockerfile.before-upgrade.",
    ]
    assert "only with `adops init`" in lines[2]
    assert "docs/playbooks/upgrade-a-server.md" in lines[3]
    assert len(lines) == 4
    assert UNREADABLE not in result.output


def test_a_second_upgrade_changes_nothing(aged):
    upgrade(aged)
    before = snapshot(aged)

    result = upgrade(aged)

    assert result.output == "Already up to date.\n"
    assert snapshot(aged) == before


def test_an_older_workflow_pin_is_replaced_with_a_backup(aged):
    workflow = aged / ".github" / "workflows" / "adops-pull-request.yml"
    workflow.write_text(workflow.read_text().replace(__version__, "0.0.1"))

    upgrade(aged)

    assert workflow.read_bytes() == adops_owned_files()[".github/workflows/adops-pull-request.yml"]
    assert "adops==0.0.1" in (aged / f"{workflow.relative_to(aged)}.before-upgrade").read_text()


def test_user_files_and_unowned_skills_and_workflows_are_never_touched(aged):
    user_files = {
        ".claude/skills/my-skill/SKILL.md": "mine\n",
        ".github/workflows/mine.yml": "name: mine\n",
        "pipelines/extra.yaml": "name: extra\n",
        "dbt/models/mine.sql": "select 1\n",
        "adops.yaml": "environments: {}\n",
        ".env": "SECRET=1\n",
        ".env.example": "SECRET=\n",
        ".gitignore": "custom\n",
        ".adops/state.txt": "kept\n",
    }
    for relative, text in user_files.items():
        (aged / relative).parent.mkdir(parents=True, exist_ok=True)
        (aged / relative).write_text(text)
    before = {relative: (aged / relative).read_bytes() for relative in user_files}

    upgrade(aged)

    assert {relative: (aged / relative).read_bytes() for relative in user_files} == before
    assert not any(name.startswith(tuple(user_files)) for name in backups(aged))


def test_only_the_pin_line_of_the_dockerfile_changes(aged):
    dockerfile = aged / "Dockerfile"
    dockerfile.write_text(dockerfile.read_text() + "RUN echo hi\n")
    old_lines = dockerfile.read_text().splitlines()

    upgrade(aged)

    new_lines = dockerfile.read_text().splitlines()
    changed = [(old, new) for old, new in zip(old_lines, new_lines, strict=True) if old != new]
    assert changed == [("ARG ADOPS_PACKAGE=adops==0.0.1", INSTALLED_PIN)]
    assert new_lines[-1] == "RUN echo hi"


@pytest.mark.parametrize(
    "relative",
    [".mcp.json", "Dockerfile", "server/dagster.yaml", ".github/workflows/adops-prod-rollback.yml"],
)
def test_a_missing_owned_file_is_created_without_a_backup(tmp_path, relative):
    project = init(tmp_path / "project")
    (project / relative).unlink()

    result = upgrade(project)

    assert result.exit_code == 0, result.output
    assert (project / relative).read_bytes() == adops_owned_files()[relative]
    assert backups(project) == []
    assert f"Created {relative}." in result.output.splitlines()
    assert UNREADABLE not in result.output


def test_upgrade_outside_a_project_is_refused_and_writes_nothing(tmp_path):
    result = upgrade(tmp_path)

    assert result.exit_code == 1
    assert "adops.yaml" in result.stderr
    assert list(tmp_path.iterdir()) == []


def test_a_project_pinned_to_a_newer_adops_is_refused_and_unchanged(aged):
    major = int(__version__.split(".")[0])
    set_dockerfile_pin(aged, f"ARG ADOPS_PACKAGE=adops=={major + 1}.0.0")
    before = snapshot(aged)

    result = upgrade(aged)

    assert result.exit_code == 1
    assert f"adops=={major + 1}.0.0" in result.stderr
    assert snapshot(aged) == before
    assert backups(aged) == []


@pytest.mark.parametrize(
    ("version", "than", "newer"),
    [("0.10.0", "0.9.0", True), ("0.9.0", "0.10.0", False), ("1.0.0", "1.0.0", False)],
)
def test_versions_compare_by_number_not_by_text(version, than, newer):
    assert is_newer(version, than) is newer


def test_an_unreadable_pin_is_backed_up_and_replaced_with_the_installed_pin(tmp_path):
    project = init(tmp_path / "project")
    set_dockerfile_pin(project, "ARG ADOPS_PACKAGE=/build/adops-0.0.1-py3-none-any.whl")
    old = (project / "Dockerfile").read_bytes()

    result = upgrade(project)

    assert result.exit_code == 0, result.output
    assert (project / "Dockerfile.before-upgrade").read_bytes() == old
    old_lines = old.decode().splitlines()
    new_lines = (project / "Dockerfile").read_text().splitlines()
    assert [line for line in new_lines if line not in old_lines] == [INSTALLED_PIN]
    assert len(new_lines) == len(old_lines)
    assert [line for line in result.output.splitlines() if UNREADABLE in line] == [
        f"The previous adops Pin in Dockerfile {UNREADABLE}; it now pins adops=={__version__}."
    ]


@pytest.mark.parametrize(
    ("dockerfile", "expected"),
    [
        (
            'FROM python:3.12-slim\nRUN pip install "$ADOPS_PACKAGE"\n',
            f'FROM python:3.12-slim\n{INSTALLED_PIN}\nRUN pip install "$ADOPS_PACKAGE"\n',
        ),
        (
            "FROM python:3.12-slim\nWORKDIR /p\n",
            f"FROM python:3.12-slim\n{INSTALLED_PIN}\nWORKDIR /p\n",
        ),
        ("WORKDIR /p\n", f"{INSTALLED_PIN}\nWORKDIR /p\n"),
    ],
    ids=["before-the-install", "after-from", "at-the-top"],
)
def test_a_missing_pin_line_is_inserted_where_the_template_has_it(tmp_path, dockerfile, expected):
    project = init(tmp_path / "project")
    (project / "Dockerfile").write_text(dockerfile)

    result = upgrade(project)

    assert result.exit_code == 0, result.output
    assert (project / "Dockerfile").read_text() == expected
    assert (project / "Dockerfile.before-upgrade").read_text() == dockerfile
    assert sum(UNREADABLE in line for line in result.output.splitlines()) == 1


def test_an_unreadable_pin_keeps_its_line_ending(tmp_path):
    project = init(tmp_path / "project")
    (project / "Dockerfile").write_bytes(b"FROM x\r\nARG ADOPS_PACKAGE=/w.whl\r\nRUN y\r\n")

    upgrade(project)

    assert (
        project / "Dockerfile"
    ).read_bytes() == f"FROM x\r\n{INSTALLED_PIN}\r\nRUN y\r\n".encode()


COMPOSE = "docker-compose.yml"
COMPOSE_FIXTURES = Path(__file__).parent / "fixtures" / "compose"
OLD_LAYOUT = "still reads the Project from /project"


def with_compose(project, fixture):
    (project / COMPOSE).write_bytes((COMPOSE_FIXTURES / f"{fixture}.yml").read_bytes())
    return project


@pytest.mark.parametrize("flags", [[], ["--demo"]], ids=["plain", "demo"])
def test_an_older_compose_file_gets_its_own_template_blocks_and_a_backup(tmp_path, flags):
    flavour = "demo" if flags else "plain"
    project = with_compose(init(tmp_path / "project", *flags), f"{flavour}-before-h26")
    old = (project / COMPOSE).read_bytes()

    result = upgrade(project)

    assert result.exit_code == 0, result.output
    assert backups(project) == [f"{COMPOSE}.before-upgrade"]
    assert (project / f"{COMPOSE}.before-upgrade").read_bytes() == old
    template = (TEMPLATES / flavour / COMPOSE).read_text()
    assert (project / COMPOSE).read_text() == upgraded_compose(old.decode(), template)
    assert f"Updated {COMPOSE}; the old version is in {COMPOSE}.before-upgrade." in result.output
    assert OLD_LAYOUT not in result.output


def test_a_demo_project_keeps_the_demo_anchor_its_server_services_use(tmp_path):
    project = with_compose(init(tmp_path / "project", "--demo"), "demo-before-h17")

    upgrade(project)

    assert "healthcheck: *pg_ready" in (project / COMPOSE).read_text()


def test_the_old_project_layout_is_named_once_with_the_promotion_playbook(tmp_path):
    project = with_compose(init(tmp_path / "project"), "plain-before-h17")

    result = upgrade(project)

    assert [line for line in result.output.splitlines() if OLD_LAYOUT in line] == [
        "This Server still reads the Project from /project; move it to releases/ + current"
        " as docs/playbooks/promotion.md describes before the new Server services can work."
    ]
    assert "ADOPS_PROJECT: /project/current" in (project / COMPOSE).read_text()


def test_a_refused_compose_file_is_untouched_and_other_files_still_upgrade(aged):
    unclean = (COMPOSE_FIXTURES / "plain-before-h26.yml").read_text()
    (aged / COMPOSE).write_text(unclean.replace("  dagster_meta:\n", "  meta_db:\n", 1))
    before = (aged / COMPOSE).read_bytes()

    result = upgrade(aged)

    assert result.exit_code == 0, result.output
    assert (aged / COMPOSE).read_bytes() == before
    assert not (aged / f"{COMPOSE}.before-upgrade").exists()
    assert result.output.splitlines()[0] == (
        f"{COMPOSE} was left unchanged because it has no `dagster_meta:` block; copy the"
        " dagster_meta, dagster_daemon and dagster_webserver services from a fresh"
        " `adops init` by hand."
    )
    assert (aged / SKILL).read_bytes() == adops_owned_files()[SKILL]
    assert f"{SKILL}.before-upgrade" in backups(aged)


def test_a_refusal_alone_is_reported_without_claiming_up_to_date(tmp_path):
    project = init(tmp_path / "project")
    (project / COMPOSE).write_text("services: {}\n")

    result = upgrade(project)

    assert result.exit_code == 0, result.output
    assert "was left unchanged because" in result.output
    assert "Already up to date." not in result.output
    assert backups(project) == []


def test_a_project_without_a_compose_file_upgrades_the_rest(aged):
    (aged / COMPOSE).unlink()

    result = upgrade(aged)

    assert result.exit_code == 0, result.output
    assert not (aged / COMPOSE).exists()
    assert f"{SKILL}.before-upgrade" in backups(aged)
