import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from adops.infrastructure.background_runs import (
    KEPT_STATUS_FILES,
    BackgroundRunRefused,
    hold_alive,
    is_alive,
    prune_statuses,
    read_status,
    runs_dir,
    write_status,
)

RUN_ID = "0123456789abcdef0123456789abcdef"
OTHER_ID = "fedcba9876543210fedcba9876543210"

HOLD_ALIVE = (
    "import sys; from pathlib import Path;"
    " from adops.infrastructure.background_runs import hold_alive;"
    " cm = hold_alive(Path(sys.argv[1]), sys.argv[2]); cm.__enter__();"
    " print('alive', flush=True); sys.stdin.read()"
)


def start_holder(project: Path, run_id: str = RUN_ID) -> subprocess.Popen[str]:
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_ALIVE, str(project), run_id],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout is not None
    assert holder.stdout.readline().strip() == "alive"
    return holder


def stop(holder: subprocess.Popen[str]) -> None:
    holder.wait(timeout=10)
    assert holder.stdout is not None and holder.stdin is not None
    holder.stdout.close()
    holder.stdin.close()


def test_a_written_status_reads_back(tmp_path):
    status = {"run_id": RUN_ID, "state": "succeeded", "result": {"steps": []}}

    write_status(tmp_path, RUN_ID, status)

    assert read_status(tmp_path, RUN_ID) == status
    assert [path.name for path in runs_dir(tmp_path).iterdir()] == [f"{RUN_ID}.json"]


def test_a_rewrite_replaces_the_whole_file(tmp_path):
    write_status(tmp_path, RUN_ID, {"state": "running", "padding": "x" * 1000})

    write_status(tmp_path, RUN_ID, {"state": "succeeded"})

    assert json.loads((runs_dir(tmp_path) / f"{RUN_ID}.json").read_text()) == {"state": "succeeded"}


def test_a_failed_write_leaves_no_partial_file(tmp_path):
    write_status(tmp_path, RUN_ID, {"state": "running"})

    with pytest.raises(TypeError):
        write_status(tmp_path, RUN_ID, {"state": object()})

    assert [path.name for path in runs_dir(tmp_path).iterdir()] == [f"{RUN_ID}.json"]
    assert read_status(tmp_path, RUN_ID) == {"state": "running"}


def test_a_missing_status_reads_as_none(tmp_path):
    assert read_status(tmp_path, RUN_ID) is None


@pytest.mark.parametrize("run_id", ["../x", "/tmp/x", "A" * 32, "a" * 31, "a" * 33])
def test_a_bad_run_id_touches_no_file(tmp_path, run_id):
    for call in (
        lambda: write_status(tmp_path, run_id, {}),
        lambda: read_status(tmp_path, run_id),
        lambda: is_alive(tmp_path, run_id),
    ):
        with pytest.raises(BackgroundRunRefused):
            call()
    with pytest.raises(BackgroundRunRefused), hold_alive(tmp_path, run_id):
        pass

    assert list(tmp_path.iterdir()) == []


def test_a_symlinked_adops_folder_is_refused(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    (project / ".adops").symlink_to(elsewhere, target_is_directory=True)

    with pytest.raises(BackgroundRunRefused):
        write_status(project, RUN_ID, {"state": "succeeded"})

    assert list(elsewhere.iterdir()) == []


def test_a_symlinked_runs_folder_is_refused(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / ".adops").mkdir()
    runs_dir(tmp_path).symlink_to(elsewhere, target_is_directory=True)

    with pytest.raises(BackgroundRunRefused):
        write_status(tmp_path, RUN_ID, {"state": "succeeded"})
    with pytest.raises(BackgroundRunRefused), hold_alive(tmp_path, RUN_ID):
        pass

    assert list(elsewhere.iterdir()) == []


def test_a_symlinked_status_file_is_not_read(tmp_path):
    secret = tmp_path / "secret.json"
    secret.write_text('{"state": "succeeded"}')
    runs_dir(tmp_path).mkdir(parents=True)
    (runs_dir(tmp_path) / f"{RUN_ID}.json").symlink_to(secret)

    with pytest.raises(BackgroundRunRefused):
        read_status(tmp_path, RUN_ID)


def test_a_run_is_alive_only_while_its_lock_is_held(tmp_path):
    assert not is_alive(tmp_path, RUN_ID)

    with hold_alive(tmp_path, RUN_ID):
        assert (runs_dir(tmp_path) / f"{RUN_ID}.alive").exists()
        assert is_alive(tmp_path, RUN_ID)

    assert not (runs_dir(tmp_path) / f"{RUN_ID}.alive").exists()
    assert not is_alive(tmp_path, RUN_ID)


def test_the_liveness_file_is_deleted_when_the_run_fails(tmp_path):
    with pytest.raises(RuntimeError), hold_alive(tmp_path, RUN_ID):
        raise RuntimeError("step failed")

    assert list(runs_dir(tmp_path).iterdir()) == []


def test_the_same_run_cannot_be_held_twice(tmp_path):
    with hold_alive(tmp_path, RUN_ID):
        with pytest.raises(BackgroundRunRefused, match="already running"):
            with hold_alive(tmp_path, RUN_ID):
                pass
        assert is_alive(tmp_path, RUN_ID)


def test_another_process_sees_the_run_alive_until_it_exits(tmp_path):
    holder = start_holder(tmp_path)
    try:
        assert is_alive(tmp_path, RUN_ID)
        assert is_alive(tmp_path, RUN_ID)
    finally:
        assert holder.stdin is not None
        holder.stdin.close()
        stop(holder)

    assert not is_alive(tmp_path, RUN_ID)


def test_a_killed_holder_reads_as_dead_though_its_file_stays(tmp_path):
    holder = start_holder(tmp_path)
    assert is_alive(tmp_path, RUN_ID)

    os.kill(holder.pid, signal.SIGKILL)
    stop(holder)

    assert (runs_dir(tmp_path) / f"{RUN_ID}.alive").exists()
    assert not is_alive(tmp_path, RUN_ID)


def test_probing_never_keeps_the_lock(tmp_path):
    (runs_dir(tmp_path)).mkdir(parents=True)
    (runs_dir(tmp_path) / f"{RUN_ID}.alive").touch()

    assert not is_alive(tmp_path, RUN_ID)

    with hold_alive(tmp_path, RUN_ID):
        assert is_alive(tmp_path, RUN_ID)


def finished(project: Path, number: int, mtime: float) -> str:
    run_id = f"{number:032x}"
    write_status(project, run_id, {"run_id": run_id, "state": "succeeded"})
    os.utime(runs_dir(project) / f"{run_id}.json", (mtime, mtime))
    return run_id


def test_pruning_keeps_the_newest_finished_files_by_time_and_every_running_one(tmp_path):
    now = time.time()
    # Names sort the other way round from times, so a name-ordered prune would keep the oldest.
    ids = [finished(tmp_path, 100 - number, now - number) for number in range(21)]
    running = f"{999:032x}"
    write_status(tmp_path, running, {"state": "running"})
    os.utime(runs_dir(tmp_path) / f"{running}.json", (now - 1000, now - 1000))

    prune_statuses(tmp_path)

    left = {path.stem for path in runs_dir(tmp_path).glob("*.json")}
    assert left == {*ids[:KEPT_STATUS_FILES], running}


def test_pruning_keeps_a_finished_file_whose_run_is_still_alive(tmp_path):
    now = time.time()
    for number in range(KEPT_STATUS_FILES):
        finished(tmp_path, number, now)
    oldest = finished(tmp_path, 500, now - 1000)

    with hold_alive(tmp_path, oldest):
        prune_statuses(tmp_path, keep=1)
        assert (runs_dir(tmp_path) / f"{oldest}.json").exists()

    assert len(list(runs_dir(tmp_path).glob("*.json"))) == 2


def test_pruning_ignores_files_that_are_not_status_files(tmp_path):
    finished(tmp_path, 1, time.time())
    other = tmp_path / "other.json"
    other.write_text("{}")
    (runs_dir(tmp_path) / "notes.json").write_text("{}")
    (runs_dir(tmp_path) / f"{OTHER_ID}.json").symlink_to(other)

    prune_statuses(tmp_path, keep=0)

    assert sorted(path.name for path in runs_dir(tmp_path).iterdir()) == [
        f"{OTHER_ID}.json",
        "notes.json",
    ]


def test_pruning_with_no_runs_folder_does_nothing(tmp_path):
    prune_statuses(tmp_path)

    assert list(tmp_path.iterdir()) == []
