from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
from fakes import FakeEnvironmentWarehouse, FakeLocks

from adops.application.environment_warehouse import Opener
from adops.application.run_pipeline import pick_environment, stage_branch_name, stage_environment
from adops.domain.branch_environment import FINGERPRINT_ENVIRONMENTS, STAGE
from adops.domain.environment import ProjectSettings
from adops.infrastructure import environment_warehouse
from adops.infrastructure.environment_warehouse import ProjectEnvironmentWarehouse
from adops.infrastructure.step_fingerprint_store import ProjectTree
from adops.interface import run_command

__all__ = ["OpenedWarehouses"]


@pytest.fixture
def locks(monkeypatch: pytest.MonkeyPatch) -> FakeLocks:
    fake = FakeLocks()
    monkeypatch.setattr(environment_warehouse, "warehouse_lock", fake.build)
    return fake


@dataclass
class OpenedWarehouses:
    """Stands in for run_command.build_environment_warehouse with the in-memory `pieces`.

    Each call first makes the real module's refusals (unknown Environment, no stage, a
    missing secret), then hands out `pieces` under the Environment or Branch it names: a
    Branch takes stage's lock and has no Deploy State; only stage and prod keep Load Records.
    """

    pieces: FakeEnvironmentWarehouse
    calls: list[tuple[str, str | None, Opener]] = field(default_factory=list)
    envs: list[Mapping[str, str]] = field(default_factory=list)

    def build(
        self,
        project: Path,
        settings: ProjectSettings,
        environment: str,
        branch: str | None,
        opener: Opener,
        *,
        env: Mapping[str, str],
    ) -> FakeEnvironmentWarehouse:
        ProjectEnvironmentWarehouse(project, settings, environment, branch, opener, env=env)
        if branch is None:
            owner = pick_environment(settings.environments, environment)
            name = environment
        else:
            owner = stage_environment(settings.environments)
            name = stage_branch_name(owner, branch)
        self.calls.append((name, branch, opener))
        self.envs.append(dict(env))
        kept = name in FINGERPRINT_ENVIRONMENTS
        return replace(
            self.pieces,
            environment=name,
            lock_environment=environment if branch is None else STAGE,
            warehouse=run_command.resolve_environment_warehouse(owner, env),
            opener=opener,
            files=ProjectTree(project),
            deploy_state=self.pieces.deploy_state if branch is None else None,
            load_history=self.pieces.load_history if kept else None,
            load_baseline=self.pieces.load_baseline if kept else None,
        )


@pytest.fixture
def warehouses(monkeypatch: pytest.MonkeyPatch, locks: FakeLocks) -> OpenedWarehouses:
    opened = OpenedWarehouses(FakeEnvironmentWarehouse(locks=locks))
    monkeypatch.setattr(run_command, "build_environment_warehouse", opened.build)
    return opened
