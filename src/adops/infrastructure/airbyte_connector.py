"""Installs a pinned Airbyte connector into its own virtual environment and runs it as a separate
program over the Airbyte protocol: one program per verb, JSON-line messages on stdout.

A registry connector `source-x` installs as `airbyte-source-x==<version>` and runs its own
`source-x` script. A YAML manifest installs `airbyte-cdk==<version>` and runs the CDK's own
`source-declarative-manifest` script with `--manifest-path <file>`; in airbyte-cdk 7.51.0 that flag,
accepted by check, discover and read, loads the YAML and injects it into the config as
`__injected_declarative_manifest`.

An install is built in a sibling folder and renamed into place, which leaves every script's shebang
pointing at the old path, so scripts run as `<venv>/bin/python <venv>/bin/<script>`.

Every check, discover and read holds a shared lock on its install and touches the install's
last-used marker. After an install, the other installs of the same package that no run holds and
whose last-used marker is more than 30 days old are deleted. An install with no last-used marker
is kept: folder times change with bytecode writes and say nothing about use.
"""

import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adops.application.ports import ConnectorNotInstalledError, ResolvedCommunitySource
from adops.application.secrets import redact_secret_values

CONNECTORS_FOLDER = Path(".adops") / "connectors"
INSTALLED_MARKER = ".adops-installed"
LAST_USED_MARKER = ".adops-last-used"
INSTALL_LIMIT_SECONDS = 15 * 60
CHECK_LIMIT_SECONDS = 10.0
DISCOVER_LIMIT_SECONDS = 120.0
READ_LIMIT_SECONDS = 6 * 60 * 60
PRUNE_AFTER_SECONDS = 30 * 24 * 60 * 60
MANIFEST_PACKAGE = "airbyte-cdk"
MANIFEST_SCRIPT = "source-declarative-manifest"
PIP_FAILED = "pip exited with an error"
PIP_ENV_PREFIXES = ("PIP_",)
PIP_ENV_KEYS = frozenset(
    {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"}
    | {"SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE"}
)


@dataclass(frozen=True)
class ConnectorState:
    """A STATE message a read gave for its stream: a STREAM state's `stream_state`, or a GLOBAL or
    LEGACY state message whole. Passed back as a bookmark, it starts the next read where this left.
    """

    kind: str
    value: Any


@dataclass(frozen=True)
class IncrementalRead:
    """Read a stream from `bookmark` on, by the connector's names for its cursor and key."""

    cursor_field: str
    primary_key: str
    bookmark: ConnectorState | None = None


@dataclass(frozen=True)
class ProgramCall:
    argv: tuple[str, ...]
    env: Mapping[str, str] = field(repr=False)
    limit_seconds: float
    cwd: Path
    merge_stderr: bool = False


class ProgramTimedOut(Exception):
    """The program ran past its limit; its whole process group was killed."""


class ProgramFailed(Exception):
    def __init__(self, exit_code: int) -> None:
        super().__init__(exit_code)
        self.exit_code = exit_code


type ProcessRunner = Callable[[ProgramCall], Generator[str]]


class ConnectorInstallFailed(Exception):
    """'connector <label> <version> could not be installed: <reason>', with secrets masked."""


class ConnectorRunError(Exception):
    """A connector verb failed; the text is fixed and never quotes the connector's output."""


def popen_runner(call: ProgramCall) -> Generator[str]:
    """Yields stdout lines; kills the process group at the limit and when the caller stops early."""
    process = subprocess.Popen(
        call.argv,
        env=dict(call.env),
        cwd=call.cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if call.merge_stderr else subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    timed_out = threading.Event()

    def kill_at_limit() -> None:
        timed_out.set()
        _kill_group(process.pid)

    timer = threading.Timer(call.limit_seconds, kill_at_limit)
    timer.start()
    assert process.stdout is not None
    try:
        for line in process.stdout:
            yield line.rstrip("\n")
        exit_code = process.wait()
    finally:
        timer.cancel()
        _kill_group(process.pid)
        process.wait()
        process.stdout.close()
    if timed_out.is_set():
        raise ProgramTimedOut()
    if exit_code != 0:
        raise ProgramFailed(exit_code)


def _kill_group(group: int) -> None:
    try:
        os.killpg(group, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        # macOS answers EPERM for a group whose only members are exited but not yet reaped.
        pass


class ConnectorInstall:
    """One pinned connector's virtual environment under <project>/.adops/connectors/."""

    def __init__(
        self,
        project_dir: Path,
        source: ResolvedCommunitySource,
        runner: ProcessRunner = popen_runner,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.project_dir = project_dir
        self.source = source
        self._runner = runner
        self._now = now
        self.package = (
            f"airbyte-{source.connector}" if source.connector is not None else MANIFEST_PACKAGE
        )
        python = f"py{sys.version_info.major}.{sys.version_info.minor}"
        self.root = project_dir / CONNECTORS_FOLDER
        self.folder = self.root / f"{self.package}-{source.version}-{python}"

    @property
    def python(self) -> Path:
        return self.folder / "bin" / "python"

    def installed(self) -> bool:
        return (self.folder / INSTALLED_MARKER).is_file()

    def install(self) -> None:
        """Installs once across threads and processes, then prunes stale installs."""
        if self.installed():
            return
        self.root.mkdir(parents=True, exist_ok=True)
        with _flock(_install_lock(self.folder), fcntl.LOCK_EX):
            if self.installed():
                return
            self._build()
        self._prune()

    @contextmanager
    def use(self) -> Iterator[None]:
        """Holds the install against pruning and marks it used now."""
        self.root.mkdir(parents=True, exist_ok=True)
        with _flock(_use_lock(self.folder), fcntl.LOCK_SH):
            if not self.installed():
                raise ConnectorNotInstalledError(self.source.label, self.source.version)
            (self.folder / LAST_USED_MARKER).touch()
            yield

    def _build(self) -> None:
        staging = self.folder.with_name(self.folder.name + ".installing")
        shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(self.folder, ignore_errors=True)
        try:
            self._install_step((sys.executable, "-m", "venv", str(staging)))
            self._install_step(
                (
                    str(staging / "bin" / "python"),
                    "-m",
                    "pip",
                    "install",
                    "--disable-pip-version-check",
                    "--no-input",
                    f"{self.package}=={self.source.version}",
                )
            )
            (staging / LAST_USED_MARKER).touch()
            (staging / INSTALLED_MARKER).touch()
            os.rename(staging, self.folder)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _install_step(self, argv: tuple[str, ...]) -> None:
        output: deque[str] = deque(maxlen=50)
        call = ProgramCall(argv, _pip_env(), INSTALL_LIMIT_SECONDS, self.root, merge_stderr=True)
        try:
            output.extend(self._runner(call))
        except ProgramTimedOut:
            raise self._install_failed("timed out after 15 minutes") from None
        except ProgramFailed:
            raise self._install_failed(_last_error_line(output)) from None

    def _install_failed(self, reason: str) -> ConnectorInstallFailed:
        text = (
            f"connector {self.source.label} {self.source.version} could not be installed: {reason}"
        )
        return ConnectorInstallFailed(redact_secret_values(text, self.source.secret_values()))

    def _prune(self) -> None:
        sibling = re.compile(re.escape(self.package) + r"-[0-9]+\.[0-9]+\.[0-9]+-py[0-9]+\.[0-9]+")
        for folder in sorted(self.root.iterdir()):
            if folder != self.folder and folder.is_dir() and sibling.fullmatch(folder.name):
                self._prune_one(folder)

    def _prune_one(self, folder: Path) -> None:
        with _use_lock(folder).open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            marker = folder / LAST_USED_MARKER
            if marker.is_file() and self._now() - marker.stat().st_mtime > PRUNE_AFTER_SECONDS:
                shutil.rmtree(folder)


def _install_lock(folder: Path) -> Path:
    return folder.with_name(folder.name + ".install.lock")


def _use_lock(folder: Path) -> Path:
    # Beside the folder, not in it, so deleting or renaming the folder never takes the lock away.
    return folder.with_name(folder.name + ".lock")


@contextmanager
def _flock(path: Path, operation: int) -> Iterator[None]:
    with path.open("a") as handle:
        fcntl.flock(handle, operation)
        yield


def _pip_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key in PIP_ENV_KEYS or key.startswith(PIP_ENV_PREFIXES)
    }
    env |= {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": os.environ.get("HOME", tempfile.gettempdir()),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "TMPDIR": tempfile.gettempdir(),
        "DO_NOT_TRACK": "1",
    }
    return env


def _last_error_line(output: deque[str]) -> str:
    lines = [line.strip() for line in output if line.strip()]
    errors = [line for line in lines if line.startswith("ERROR:")]
    return (errors or lines or [PIP_FAILED])[-1]


class ConnectorProgram:
    """check, discover and read on an installed connector, each with a wall-clock limit."""

    def __init__(
        self,
        install: ConnectorInstall,
        runner: ProcessRunner = popen_runner,
        check_limit: float = CHECK_LIMIT_SECONDS,
        discover_limit: float = DISCOVER_LIMIT_SECONDS,
        read_limit: float = READ_LIMIT_SECONDS,
    ) -> None:
        self._install = install
        self._runner = runner
        self._limits = {"check": check_limit, "discover": discover_limit, "read": read_limit}

    def check(self) -> str:
        """The CONNECTION_STATUS status: SUCCEEDED or FAILED."""
        status = self._single("check", "CONNECTION_STATUS", "connectionStatus")
        return str(status.get("status"))

    def discover(self) -> dict[str, Any]:
        """The CATALOG message's catalog."""
        return self._single("discover", "CATALOG", "catalog")

    def read(
        self, stream: Mapping[str, Any], incremental: IncrementalRead | None = None
    ) -> Iterator[dict[str, Any] | ConnectorState]:
        """The data of every RECORD of `stream`, a stream object from discover, as Full Refresh.

        An `incremental` read also yields, in the order the connector printed them, the
        ConnectorState of each STATE message for this stream and of each GLOBAL or LEGACY one.
        """
        configured: dict[str, Any] = {
            "stream": dict(stream),
            "sync_mode": "full_refresh",
            "destination_sync_mode": "overwrite",
        }
        state = None
        if incremental is not None:
            configured |= {
                "sync_mode": "incremental",
                "destination_sync_mode": "append_dedup",
                "cursor_field": [incremental.cursor_field],
                "primary_key": [[incremental.primary_key]],
            }
            if incremental.bookmark is not None:
                state = _state_messages(incremental.bookmark, stream)
        with closing(self._messages("read", {"streams": [configured]}, state)) as messages:
            for message in messages:
                data = _record_data(message, stream.get("name"))
                if data is not None:
                    yield data
                elif incremental is not None and (found := _stream_state(message, stream)):
                    yield found

    def _single(self, verb: str, kind: str, key: str) -> dict[str, Any]:
        with closing(self._messages(verb, None)) as messages:
            for message in messages:
                if message.get("type") == kind and isinstance(message.get(key), dict):
                    return message[key]
        raise self._error(verb, f"gave no {kind} message")

    def _messages(
        self,
        verb: str,
        catalog: Mapping[str, Any] | None,
        state: list[dict[str, Any]] | None = None,
    ) -> Generator[dict[str, Any]]:
        with self._install.use(), _private_folder() as folder:
            call = self._call(verb, folder, catalog, state)
            try:
                with closing(self._runner(call)) as lines:
                    for line in lines:
                        message = self._message(verb, line)
                        if _is_trace_error(message):
                            raise self._error(verb, "reported an error")
                        yield message
            except ProgramTimedOut:
                raise self._error(verb, f"timed out after {self._limits[verb]:g} s") from None
            except ProgramFailed as failed:
                raise self._error(verb, f"exited with code {failed.exit_code}") from None
            except OSError:
                raise self._error(verb, "could not be started") from None

    def _call(
        self,
        verb: str,
        folder: Path,
        catalog: Mapping[str, Any] | None,
        state: list[dict[str, Any]] | None,
    ) -> ProgramCall:
        source = self._install.source
        bin_folder = self._install.folder / "bin"
        script = source.connector if source.connector is not None else MANIFEST_SCRIPT
        argv = [str(self._install.python), str(bin_folder / script), verb]
        argv += ["--config", str(_private_file(folder / "config.json", dict(source.config)))]
        if catalog is not None:
            argv += ["--catalog", str(_private_file(folder / "catalog.json", catalog))]
        if state is not None:
            argv += ["--state", str(_private_file(folder / "state.json", state))]
        if source.manifest is not None:
            argv += ["--manifest-path", str(self._install.project_dir / source.manifest)]
        env = {
            "PATH": f"{bin_folder}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            "HOME": str(folder),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "TMPDIR": str(folder),
            "DO_NOT_TRACK": "1",
        }
        return ProgramCall(tuple(argv), env, self._limits[verb], folder)

    def _message(self, verb: str, line: str) -> dict[str, Any]:
        try:
            message = json.loads(line)
        except ValueError:
            message = None
        if not isinstance(message, dict):
            raise self._error(verb, "printed output that is not an Airbyte message")
        return message

    def _error(self, verb: str, what: str) -> ConnectorRunError:
        source = self._install.source
        return ConnectorRunError(f"connector {source.label} {source.version} {verb} {what}")


def _record_data(message: Mapping[str, Any], stream: object) -> dict[str, Any] | None:
    record = message.get("record")
    if message.get("type") != "RECORD" or not isinstance(record, dict):
        return None
    data = record.get("data")
    return data if record.get("stream") == stream and isinstance(data, dict) else None


def _stream_state(message: Mapping[str, Any], stream: Mapping[str, Any]) -> ConnectorState | None:
    """An old LEGACY state may carry only `data`, with no `type`."""
    state = message.get("state")
    if message.get("type") != "STATE" or not isinstance(state, dict):
        return None
    kind = state.get("type", "LEGACY")
    if kind in ("GLOBAL", "LEGACY"):
        return ConnectorState(kind, state)
    per_stream = state.get("stream")
    if kind == "STREAM" and isinstance(per_stream, dict) and _names(per_stream, stream):
        return ConnectorState("STREAM", per_stream.get("stream_state"))
    return None


def _names(per_stream: Mapping[str, Any], stream: Mapping[str, Any]) -> bool:
    """A state that leaves out the namespace names the stream that has one."""
    descriptor = per_stream.get("stream_descriptor")
    if not isinstance(descriptor, dict):
        return False
    namespace = descriptor.get("namespace") or stream.get("namespace")
    return descriptor.get("name") == stream.get("name") and namespace == stream.get("namespace")


def _state_messages(bookmark: ConnectorState, stream: Mapping[str, Any]) -> list[dict[str, Any]]:
    if bookmark.kind != "STREAM":
        return [bookmark.value]
    descriptor = {"name": stream.get("name")}
    if stream.get("namespace"):
        descriptor["namespace"] = stream["namespace"]
    per_stream = {"stream_descriptor": descriptor, "stream_state": bookmark.value}
    return [{"type": "STREAM", "stream": per_stream}]


def _is_trace_error(message: Mapping[str, Any]) -> bool:
    trace = message.get("trace")
    is_trace = message.get("type") == "TRACE" and isinstance(trace, dict)
    return is_trace and trace.get("type") == "ERROR"


@contextmanager
def _private_folder() -> Iterator[Path]:
    folder = Path(tempfile.mkdtemp(prefix="adops-connector-"))
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _private_file(path: Path, content: Mapping[str, Any] | list[dict[str, Any]]) -> Path:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(content, handle)
    return path
