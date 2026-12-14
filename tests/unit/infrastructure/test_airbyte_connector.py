import ast
import fcntl
import os
import shutil
import stat
import sys
import threading
import time
from collections.abc import Generator
from dataclasses import replace
from pathlib import Path

import pytest

import adops
from adops.application.ports import ConnectorNotInstalledError, ResolvedCommunitySource
from adops.infrastructure.airbyte_connector import (
    INSTALL_LIMIT_SECONDS,
    INSTALLED_MARKER,
    LAST_USED_MARKER,
    PIP_FAILED,
    ConnectorInstall,
    ConnectorInstallFailed,
    ConnectorProgram,
    ConnectorRunError,
    ProgramCall,
    ProgramFailed,
    ProgramTimedOut,
    popen_runner,
)

FAKE = Path(__file__).with_name("fake_connector.py")
SECRET = "s3cr3t-api-key-value"
DAY = 24 * 60 * 60
PYTHON = f"py{sys.version_info.major}.{sys.version_info.minor}"
ALLOWED_ENV = {"PATH", "HOME", "LANG", "TMPDIR", "DO_NOT_TRACK"}


def faker(**config) -> ResolvedCommunitySource:
    secrets = (config["api_key"],) if "api_key" in config else ()
    return ResolvedCommunitySource(
        connector="source-faker", manifest=None, version="7.2.4", config=config, secrets=secrets
    )


def manifest_source() -> ResolvedCommunitySource:
    return ResolvedCommunitySource(
        connector=None, manifest="connectors/shop.yaml", version="7.51.0", config={}
    )


def installed(project: Path, source: ResolvedCommunitySource) -> ConnectorInstall:
    install = ConnectorInstall(project, source)
    bin_folder = install.folder / "bin"
    bin_folder.mkdir(parents=True)
    (bin_folder / "python").symlink_to(sys.executable)
    script = source.connector or "source-declarative-manifest"
    shutil.copy(FAKE, bin_folder / script)
    (install.folder / INSTALLED_MARKER).touch()
    return install


class InstallRunner:
    """Builds the venv folder on `-m venv`; on pip, prints `pip_output` then raises `pip_error`."""

    def __init__(self, pip_output=(), pip_error=None, pip_delay=0.0):
        self.calls: list[ProgramCall] = []
        self.pip_output = pip_output
        self.pip_error = pip_error
        self.pip_delay = pip_delay

    def pip_calls(self) -> list[ProgramCall]:
        return [call for call in self.calls if "pip" in call.argv]

    def __call__(self, call: ProgramCall) -> Generator[str]:
        self.calls.append(call)
        return self._run(call)

    def _run(self, call: ProgramCall) -> Generator[str]:
        if "venv" in call.argv:
            (Path(call.argv[-1]) / "bin").mkdir(parents=True)
            return
        time.sleep(self.pip_delay)
        yield from self.pip_output
        if self.pip_error is not None:
            raise self.pip_error


class Recording:
    """Delegates to the real runner and keeps what each call was given while it ran."""

    def __init__(self):
        self.calls: list[ProgramCall] = []
        self.config_modes: list[int] = []

    def __call__(self, call: ProgramCall) -> Generator[str]:
        self.calls.append(call)
        config = Path(call.argv[call.argv.index("--config") + 1])
        self.config_modes.append(stat.S_IMODE(config.stat().st_mode))
        return popen_runner(call)


def private_folder(call: ProgramCall) -> Path:
    return Path(call.env["TMPDIR"])


def age(path: Path, days: float) -> None:
    moment = time.time() - days * DAY
    os.utime(path, (moment, moment))


def sibling(project: Path, version: str, package="airbyte-source-faker", used_days=None) -> Path:
    folder = project / ".adops" / "connectors" / f"{package}-{version}-{PYTHON}"
    folder.mkdir(parents=True)
    (folder / INSTALLED_MARKER).touch()
    if used_days is not None:
        (folder / LAST_USED_MARKER).touch()
        age(folder / LAST_USED_MARKER, used_days)
    return folder


def group_gone(group: int, within: float) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            pass
        time.sleep(0.05)
    return False


def test_an_install_folder_is_keyed_by_package_version_and_python_outside_the_dlt_state(
    tmp_path,
):
    install = ConnectorInstall(tmp_path, faker())

    assert install.folder == (
        tmp_path / ".adops" / "connectors" / f"airbyte-source-faker-7.2.4-{PYTHON}"
    )
    assert not install.folder.is_relative_to(tmp_path / ".adops" / "dlt")


def test_install_builds_a_venv_installs_the_pin_and_renames_it_into_place(tmp_path):
    runner = InstallRunner()
    install = ConnectorInstall(tmp_path, faker(), runner)

    install.install()

    venv, pip = runner.calls
    assert venv.argv == (sys.executable, "-m", "venv", str(install.folder) + ".installing")
    assert pip.argv[-1] == "airbyte-source-faker==7.2.4"
    assert pip.argv[0] == str(install.folder) + ".installing/bin/python"
    assert {venv.limit_seconds, pip.limit_seconds} == {INSTALL_LIMIT_SECONDS} == {15 * 60}
    assert install.installed()
    assert (install.folder / LAST_USED_MARKER).is_file()
    assert not Path(str(install.folder) + ".installing").exists()


def test_a_manifest_installs_the_airbyte_cdk_and_never_the_declarative_manifest_package(
    tmp_path,
):
    runner = InstallRunner()

    ConnectorInstall(tmp_path, manifest_source(), runner).install()

    (pip,) = runner.pip_calls()
    assert pip.argv[-1] == "airbyte-cdk==7.51.0"
    assert not any("airbyte-source-declarative-manifest" in arg for arg in pip.argv)


def test_an_installed_pin_is_not_installed_again(tmp_path):
    runner = InstallRunner()
    install = ConnectorInstall(tmp_path, faker(), runner)
    install.install()

    install.install()

    assert len(runner.pip_calls()) == 1


def test_two_threads_installing_one_pin_run_pip_once(tmp_path):
    runner = InstallRunner(pip_delay=0.3)
    errors = []

    def install():
        try:
            ConnectorInstall(tmp_path, faker(), runner).install()
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=install) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(runner.pip_calls()) == 1
    assert ConnectorInstall(tmp_path, faker()).installed()


def test_a_failed_pip_leaves_nothing_that_looks_installed(tmp_path):
    runner = InstallRunner(
        pip_output=(
            "Collecting airbyte-source-faker==7.2.4",
            "ERROR: Could not find a version that satisfies the requirement",
            "ERROR: No matching distribution found for airbyte-source-faker==7.2.4",
            "",
        ),
        pip_error=ProgramFailed(1),
    )
    install = ConnectorInstall(tmp_path, faker(), runner)

    with pytest.raises(ConnectorInstallFailed) as failed:
        install.install()

    assert str(failed.value) == (
        "connector source-faker 7.2.4 could not be installed: "
        "ERROR: No matching distribution found for airbyte-source-faker==7.2.4"
    )
    assert failed.value.__cause__ is None
    assert not install.installed()
    assert not install.folder.exists()
    assert not Path(str(install.folder) + ".installing").exists()


def test_a_failed_install_masks_a_secret_in_pip_s_error_line(tmp_path):
    runner = InstallRunner(pip_output=(f"ERROR: bad index {SECRET}",), pip_error=ProgramFailed(1))

    with pytest.raises(ConnectorInstallFailed) as failed:
        ConnectorInstall(tmp_path, faker(api_key=SECRET), runner).install()

    assert SECRET not in str(failed.value)
    assert str(failed.value).endswith("ERROR: bad index ***")


@pytest.mark.parametrize(
    ("output", "reason"),
    [(("Building wheel", "  exit status 1  "), "exit status 1"), ((), PIP_FAILED)],
)
def test_a_failed_install_without_an_error_line_names_the_last_line(tmp_path, output, reason):
    runner = InstallRunner(pip_output=output, pip_error=ProgramFailed(1))

    with pytest.raises(ConnectorInstallFailed, match=f"could not be installed: {reason}$"):
        ConnectorInstall(tmp_path, faker(), runner).install()


def test_an_install_past_its_limit_says_it_timed_out(tmp_path):
    runner = InstallRunner(pip_error=ProgramTimedOut())

    with pytest.raises(ConnectorInstallFailed, match="timed out after 15 minutes$"):
        ConnectorInstall(tmp_path, faker(), runner).install()


def test_an_interrupted_install_is_cleared_before_a_new_one(tmp_path):
    install = ConnectorInstall(tmp_path, faker(), InstallRunner())
    leftover = Path(str(install.folder) + ".installing")
    (leftover / "bin").mkdir(parents=True)
    install.folder.mkdir(parents=True)

    install.install()

    assert install.installed()
    assert not leftover.exists()


def test_pip_gets_its_own_settings_and_proxies_but_no_other_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("PIP_INDEX_URL", "https://mirror.example/simple")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("SHOP_DB_PASSWORD", "hunter2")
    runner = InstallRunner()

    ConnectorInstall(tmp_path, faker(), runner).install()

    (pip,) = runner.pip_calls()
    assert pip.env["PIP_INDEX_URL"] == "https://mirror.example/simple"
    assert pip.env["HTTPS_PROXY"] == "http://proxy.example:3128"
    assert "SHOP_DB_PASSWORD" not in pip.env
    assert pip.env["DO_NOT_TRACK"] == "1"
    assert pip.merge_stderr is True


def test_prune_removes_only_unlocked_installs_of_the_package_unused_for_30_days(tmp_path):
    stale = sibling(tmp_path, "7.0.0", used_days=31)
    recent = sibling(tmp_path, "7.1.0", used_days=2)
    held = sibling(tmp_path, "7.1.5", used_days=31)
    never_used = sibling(tmp_path, "6.0.0")
    other_package = sibling(tmp_path, "1.0.0", package="airbyte-source-github", used_days=90)
    interrupted = Path(str(sibling(tmp_path, "5.0.0", used_days=90)) + ".installing")
    os.rename(interrupted.with_suffix(""), interrupted)
    held_install = ConnectorInstall(tmp_path, replace(faker(), version="7.1.5"))
    assert held_install.folder == held

    with held_install.use():
        age(held / LAST_USED_MARKER, 31)
        install = ConnectorInstall(tmp_path, faker(), InstallRunner())
        install.install()

    assert not stale.exists()
    assert recent.exists() and held.exists() and never_used.exists()
    assert other_package.exists() and interrupted.exists()
    assert install.installed()


def test_prune_skips_a_held_install_without_waiting_for_it(tmp_path):
    held = sibling(tmp_path, "7.0.0", used_days=31)
    with (held.parent / f"{held.name}.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_SH)
        started = time.monotonic()
        ConnectorInstall(tmp_path, faker(), InstallRunner()).install()

    assert time.monotonic() - started < 2
    assert held.exists()


def test_a_run_marks_its_install_used(tmp_path):
    install = installed(tmp_path, faker())
    (install.folder / LAST_USED_MARKER).touch()
    age(install.folder / LAST_USED_MARKER, 40)

    ConnectorProgram(install).check()

    assert time.time() - (install.folder / LAST_USED_MARKER).stat().st_mtime < 60


def test_a_run_of_a_missing_install_says_it_is_not_installed(tmp_path):
    install = ConnectorInstall(tmp_path, faker())

    with pytest.raises(ConnectorNotInstalledError) as missing:
        ConnectorProgram(install).check()

    assert (missing.value.label, missing.value.version) == ("source-faker", "7.2.4")


@pytest.mark.parametrize(("mode", "status"), [("ok", "SUCCEEDED"), ("refused", "FAILED")])
def test_check_returns_the_connection_status(tmp_path, mode, status):
    install = installed(tmp_path, faker(mode=mode))

    assert ConnectorProgram(install).check() == status


def test_discover_returns_the_catalog(tmp_path):
    install = installed(tmp_path, faker())

    catalog = ConnectorProgram(install).discover()

    assert [stream["name"] for stream in catalog["streams"]] == ["users"]


def test_read_yields_only_the_requested_stream_s_records_as_full_refresh(tmp_path):
    install = installed(tmp_path, faker())
    runner = Recording()
    program = ConnectorProgram(install, runner)
    stream = program.discover()["streams"][0]

    records = list(program.read(stream))

    assert records == [{"id": 1}, {"id": 2}]
    read_call = runner.calls[-1]
    assert read_call.argv[2] == "read"
    assert "--catalog" in read_call.argv


def test_a_manifest_runs_the_cdk_script_with_the_project_manifest(tmp_path):
    install = installed(tmp_path, manifest_source())
    runner = Recording()

    ConnectorProgram(install, runner).check()

    (call,) = runner.calls
    assert call.argv[:3] == (
        str(install.folder / "bin" / "python"),
        str(install.folder / "bin" / "source-declarative-manifest"),
        "check",
    )
    assert call.argv[-2:] == ("--manifest-path", str(tmp_path / "connectors" / "shop.yaml"))


def test_a_secret_the_connector_echoes_reaches_no_error(tmp_path):
    install = installed(tmp_path, faker(mode="echo-secret", api_key=SECRET))

    with pytest.raises(ConnectorRunError) as failed:
        ConnectorProgram(install).check()

    assert str(failed.value) == "connector source-faker 7.2.4 check reported an error"
    assert SECRET not in str(failed.value) and SECRET not in repr(failed.value.args)
    assert failed.value.__cause__ is None and failed.value.__context__ is None


def test_the_connector_gets_only_five_variables_and_the_config_only_by_path(tmp_path, monkeypatch):
    monkeypatch.setenv("ADOPS_SECRET_TOKEN", "adops-token")
    monkeypatch.setenv("SHOP_DB_PASSWORD", "hunter2")
    install = installed(tmp_path, faker(api_key=SECRET))
    runner = Recording()

    ConnectorProgram(install, runner).check()

    (call,) = runner.calls
    assert set(call.env) == ALLOWED_ENV
    assert call.env["DO_NOT_TRACK"] == "1"
    assert not any(SECRET in arg for arg in call.argv)
    assert runner.config_modes == [0o600]
    assert not private_folder(call).exists()


def test_a_hung_connector_is_killed_with_its_children_at_the_limit(tmp_path):
    pid_file = tmp_path / "connector.pid"
    install = installed(tmp_path, faker(mode="hang", pid_file=str(pid_file)))
    runner = Recording()
    started = time.monotonic()

    with pytest.raises(ConnectorRunError) as failed:
        ConnectorProgram(install, runner, check_limit=1).check()

    assert time.monotonic() - started < 1 + 2
    assert str(failed.value) == "connector source-faker 7.2.4 check timed out after 1 s"
    assert group_gone(int(pid_file.read_text()), within=2)
    assert not private_folder(runner.calls[0]).exists()


@pytest.mark.parametrize(
    ("mode", "what"),
    [
        ("crash", "exited with code 3"),
        ("not-json", "printed output that is not an Airbyte message"),
        ("silent", "gave no CONNECTION_STATUS message"),
    ],
)
def test_a_misbehaving_connector_gives_a_fixed_text(tmp_path, mode, what):
    install = installed(tmp_path, faker(mode=mode))

    with pytest.raises(ConnectorRunError) as failed:
        ConnectorProgram(install).check()

    assert str(failed.value) == f"connector source-faker 7.2.4 check {what}"


def test_a_json_line_that_is_not_a_message_is_bad_output(tmp_path):
    install = installed(tmp_path, faker())

    def runner(call):
        yield "[1, 2]"

    with pytest.raises(ConnectorRunError, match="not an Airbyte message$"):
        ConnectorProgram(install, runner).discover()


def test_a_connector_that_cannot_start_gives_a_fixed_text(tmp_path):
    install = installed(tmp_path, faker())
    (install.folder / "bin" / "python").unlink()

    with pytest.raises(ConnectorRunError, match="discover could not be started$"):
        ConnectorProgram(install).discover()


def test_stopping_a_read_early_kills_the_connector(tmp_path):
    pid_file = tmp_path / "connector.pid"
    install = installed(tmp_path, faker(mode="slow-read", pid_file=str(pid_file)))
    program = ConnectorProgram(install)
    stream = program.discover()["streams"][0]

    started = time.monotonic()
    records = program.read(stream)
    assert next(records) == {"id": 1}
    records.close()

    assert time.monotonic() - started < 5
    assert group_gone(int(pid_file.read_text()), within=2)


def test_the_runner_can_merge_stderr_and_reports_the_exit_code(tmp_path):
    script = "import sys; print('out'); print('ERROR: on stderr', file=sys.stderr); sys.exit(2)"
    call = ProgramCall(
        (sys.executable, "-c", script), {"PATH": os.defpath}, 10, tmp_path, merge_stderr=True
    )
    lines = []

    with pytest.raises(ProgramFailed) as failed:
        lines.extend(popen_runner(call))

    assert failed.value.exit_code == 2
    assert sorted(lines) == ["ERROR: on stderr", "out"]


def test_only_the_connector_module_starts_connector_programs():
    package = Path(adops.__file__).parent
    importers = set()
    for source in package.rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_text())):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            if any(name.split(".")[0] == "subprocess" for name in names):
                importers.add(source.relative_to(package).as_posix())

    assert importers == {
        "interface/mcp_server.py",
        "infrastructure/git_start.py",
        "infrastructure/airbyte_connector.py",
    }
