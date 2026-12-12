from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime

from fakes import (
    ENV,
    PIPELINE,
    SETTINGS,
    FakeEnvironmentWarehouse,
    FakeFreeSpace,
    FakeLocks,
    FixedClock,
    RecordingHeavyReadSlot,
)

from adops.application.environment_warehouse import Opener
from adops.application.heavy_reads import HEAVY_SLOT_WAIT, OnUnapprovedReads
from adops.application.ports import ProjectReadError, RunResult, RunTelemetry
from adops.application.run_lifecycle import RunContext
from adops.application.run_pipeline import InOrderOrchestrator
from adops.domain.accepted_change_record import AcceptedChangeRecord
from adops.domain.environment import ProjectSettings


@dataclass
class FakeProjectSource:
    """A Project in memory; a missing Pipeline raises ProjectReadError as a folder would."""

    settings: str = SETTINGS
    pipelines: dict[str, str] = field(default_factory=lambda: {"shop": PIPELINE})
    records: tuple[AcceptedChangeRecord, ...] = ()
    variables: dict[str, str] = field(default_factory=lambda: dict(ENV))
    locks: FakeLocks | None = None
    secrets: list[str] = field(default_factory=list)

    def settings_text(self) -> str:
        return self.settings

    def pipeline_stems(self) -> list[str]:
        return sorted(self.pipelines)

    def pipeline_text(self, stem: str) -> str:
        if stem not in self.pipelines:
            raise ProjectReadError(f"pipelines/{stem}.yaml: file not found")
        return self.pipelines[stem]

    def accepted_records(self) -> Sequence[AcceptedChangeRecord]:
        if self.locks is not None:
            self.locks.mark("records")
        return self.records

    def env(self) -> dict[str, str]:
        return dict(self.variables)

    def secret_values(self) -> list[str]:
        return list(self.secrets)


RunLogWrite = tuple[str, str, datetime, str]


@dataclass
class FakeRunLogWriter:
    """Keeps each write's (environment, pipeline, timestamp, text); names it unless told not to
    (`name=None`) or told to raise (`fail_with`)."""

    writes: list[RunLogWrite] = field(default_factory=list)
    name: str | None = "20260101T000000Z-shop_sync.log"
    fail_with: Exception | None = None

    def write(self, environment: str, pipeline: str, timestamp: datetime, text: str) -> str | None:
        self.writes.append((environment, pipeline, timestamp, text))
        if self.fail_with is not None:
            raise self.fail_with
        return self.name


def printed_lines(result: RunResult) -> list[str]:
    """A small stand-in for what an adapter prints for a finished run."""
    lines = []
    for step in result.steps:
        lines.append(f"step {step.name}: {step.status}")
        if step.error:
            lines.append(f"  {step.error}")
    outcome = "passed" if result.succeeded else "failed"
    return [*lines, f"Pipeline {result.pipeline} {outcome} in {result.environment}."]


def printed_error(error: Exception) -> list[str]:
    return [f"error: {error}"]


class KnownRunError(Exception):
    pass


KNOWN_ERRORS: tuple[type[Exception], ...] = (KnownRunError, ProjectReadError)


@dataclass
class NoticeRecorder:
    """Keeps every notice line, and marks each one in `locks.events` when given locks."""

    locks: FakeLocks | None = None
    lines: list[str] = field(default_factory=list)

    def __call__(self, line: str) -> None:
        self.lines.append(line)
        if self.locks is not None:
            self.locks.mark("notice")


@dataclass
class EnvironScopes:
    """Records each scope's own Environment, and marks entry and exit in `locks.events`."""

    locks: FakeLocks | None = None
    own_environments: list[str | None] = field(default_factory=list)

    @contextmanager
    def __call__(self, own_environment: str | None) -> Iterator[None]:
        self.own_environments.append(own_environment)
        self._mark("scope in")
        try:
            yield
        finally:
            self._mark("scope out")

    def _mark(self, event: str) -> None:
        if self.locks is not None:
            self.locks.mark(event)


Opening = tuple[str, str | None, Opener, dict[str, str]]


@dataclass
class WarehouseOpener:
    """Hands out one FakeEnvironmentWarehouse and records each opening's arguments."""

    warehouse: FakeEnvironmentWarehouse
    openings: list[Opening] = field(default_factory=list)

    def __call__(
        self,
        settings: ProjectSettings,
        environment: str,
        branch: str | None,
        opener: Opener,
        env: Mapping[str, str],
    ) -> FakeEnvironmentWarehouse:
        self.openings.append((environment, branch, opener, dict(env)))
        return self.warehouse


def run_context(
    warehouse: FakeEnvironmentWarehouse,
    *,
    source: FakeProjectSource | None = None,
    notice: NoticeRecorder | None = None,
    clock: FixedClock | None = None,
    orchestrator: object | None = None,
    lock_timeout: float = 60,
    environ_scope: EnvironScopes | None = None,
    run_log: FakeRunLogWriter | None = None,
    telemetry_for: Callable[[str], RunTelemetry | None] = lambda _: None,
    telemetry_timeout: float = 5.0,
    heavy_slot: RecordingHeavyReadSlot | None = None,
    heavy_slot_timeout: float = HEAVY_SLOT_WAIT,
    free_space: FakeFreeSpace | None = None,
    on_unapproved_reads: OnUnapprovedReads | None = None,
) -> RunContext:
    return RunContext(
        source=source or FakeProjectSource(),
        open_warehouse=WarehouseOpener(warehouse),
        clock=clock or FixedClock(),
        orchestrator=orchestrator or InOrderOrchestrator(),  # type: ignore[arg-type]
        notice=notice or NoticeRecorder(),
        lock_timeout=lock_timeout,
        environ_scope=environ_scope or EnvironScopes(),
        result_lines=printed_lines,
        error_lines=printed_error,
        known_errors=KNOWN_ERRORS,
        run_log=run_log,
        telemetry_for=telemetry_for,
        telemetry_timeout=telemetry_timeout,
        heavy_slot=heavy_slot,
        heavy_slot_timeout=heavy_slot_timeout,
        free_space=free_space,
        on_unapproved_reads=on_unapproved_reads,
    )
