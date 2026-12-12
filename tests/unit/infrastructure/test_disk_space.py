from collections import namedtuple
from pathlib import Path

import pytest

from adops.application.ports import ResolvedDuckDb
from adops.infrastructure import disk_space
from adops.infrastructure.disk_space import DiskSpace, nearest_existing

Usage = namedtuple("Usage", "total used free")


def faking_disk(monkeypatch, free_by_folder: dict[Path, int]) -> list[Path]:
    asked: list[Path] = []

    def disk_usage(folder: Path) -> Usage:
        asked.append(folder)
        if folder not in free_by_folder:
            raise FileNotFoundError(folder)
        return Usage(0, 0, free_by_folder[folder])

    monkeypatch.setattr(disk_space.shutil, "disk_usage", disk_usage)
    return asked


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / ".adops" / "dlt" / "dev").mkdir(parents=True)
    return tmp_path


@pytest.mark.parametrize(("by_file", "by_state"), [(5, 9), (9, 5)])
def test_the_smaller_free_space_of_the_two_folders_wins(monkeypatch, project, by_file, by_state):
    asked = faking_disk(
        monkeypatch, {project / "data": by_file, project / ".adops" / "dlt" / "dev": by_state}
    )

    free = DiskSpace(project).free_bytes(ResolvedDuckDb("data/warehouse.duckdb"), "dev")

    assert free == 5
    assert asked == [project / "data", project / ".adops" / "dlt" / "dev"]


def test_a_first_run_measures_the_nearest_folder_that_exists(monkeypatch, tmp_path):
    asked = faking_disk(monkeypatch, {tmp_path: 7})

    free = DiskSpace(tmp_path).free_bytes(ResolvedDuckDb("warehouse.duckdb"), "stage")

    assert free == 7
    assert asked == [tmp_path, tmp_path]
    assert not (tmp_path / ".adops").exists()


def test_a_disk_that_cannot_be_measured_is_unknown(monkeypatch, project):
    faking_disk(monkeypatch, {project / "data": 5})

    assert DiskSpace(project).free_bytes(ResolvedDuckDb("data/w.duckdb"), "dev") is None


def test_nearest_existing_climbs_to_an_existing_parent(tmp_path):
    assert nearest_existing(tmp_path / "a" / "b") == tmp_path
    assert nearest_existing(tmp_path) == tmp_path
    assert nearest_existing(Path("/no-such-folder-adops")) == Path("/")
