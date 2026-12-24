import json
import os
import re
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import dlt
import pytest

from adops.domain.names import IDENTIFIER
from adops.infrastructure import dlt_state_folder
from adops.infrastructure.dlt_state_folder import (
    IDENTITY_FILE,
    ensure_warehouse_identity,
    switched_away,
)

OLD = "1" * 64
NEW = "2" * 64
MOMENT = datetime(2026, 12, 2, 10, 30, 0, 123456, tzinfo=UTC)


def at_moment() -> datetime:
    return MOMENT


def recorded(state_dir: Path) -> str:
    return json.loads((state_dir / IDENTITY_FILE).read_text())["identity"]


def moved_siblings(state_dir: Path) -> list[Path]:
    return sorted(state_dir.parent.glob(f"{state_dir.name}.moved-*"))


def snapshot(folder: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file()
    }


@pytest.fixture
def state_dir(tmp_path) -> Path:
    return tmp_path / ".adops" / "dlt" / "stage"


def test_a_missing_folder_is_created_and_stamped(state_dir):
    assert ensure_warehouse_identity(state_dir, NEW) is None

    assert recorded(state_dir) == NEW
    assert moved_siblings(state_dir) == []


def test_a_folder_without_an_identity_is_adopted_not_moved(state_dir):
    (state_dir / "shop").mkdir(parents=True)
    (state_dir / "shop" / "state.json").write_text("cursor")

    assert ensure_warehouse_identity(state_dir, NEW) is None

    assert recorded(state_dir) == NEW
    assert (state_dir / "shop" / "state.json").read_text() == "cursor"
    assert moved_siblings(state_dir) == []


def unstamped_folder_with_state(state_dir: Path) -> dict[str, bytes]:
    (state_dir / "shop" / "nested").mkdir(parents=True)
    (state_dir / "shop" / "nested" / "state.json").write_bytes(b"\x00cursor\xff")
    return snapshot(state_dir)


def never_called() -> bool:
    raise AssertionError("the table probe was called")


def test_an_unstamped_folder_whose_tables_are_all_gone_is_moved_aside_intact(state_dir):
    before = unstamped_folder_with_state(state_dir)

    moved = ensure_warehouse_identity(state_dir, NEW, now=at_moment, tables_absent=lambda: True)

    assert moved == state_dir.with_name("stage.moved-20261202T103000123456Z")
    assert snapshot(moved) == before
    assert snapshot(state_dir) == {IDENTITY_FILE: (state_dir / IDENTITY_FILE).read_bytes()}
    assert recorded(state_dir) == NEW


@pytest.mark.parametrize("label", ["all tables present", "some tables present"])
def test_an_unstamped_folder_with_any_table_in_the_warehouse_is_adopted(state_dir, label):
    before = unstamped_folder_with_state(state_dir)
    probes: list[str] = []

    def tables_absent() -> bool:
        probes.append(label)
        return False

    assert ensure_warehouse_identity(state_dir, NEW, tables_absent=tables_absent) is None

    assert probes == [label]
    assert recorded(state_dir) == NEW
    assert {k: v for k, v in snapshot(state_dir).items() if k != IDENTITY_FILE} == before
    assert moved_siblings(state_dir) == []


@pytest.mark.parametrize("identity", [OLD, NEW])
def test_a_stamped_folder_never_calls_the_table_probe(state_dir, identity):
    ensure_warehouse_identity(state_dir, OLD)

    ensure_warehouse_identity(state_dir, identity, tables_absent=never_called)

    assert recorded(state_dir) == identity


@pytest.mark.parametrize("stamp", ["{not json", '{"identity": ""}'])
def test_a_corrupt_stamp_is_moved_aside_without_calling_the_table_probe(state_dir, stamp):
    state_dir.mkdir(parents=True)
    (state_dir / IDENTITY_FILE).write_text(stamp)

    moved = ensure_warehouse_identity(state_dir, NEW, tables_absent=never_called)

    assert moved is not None and (moved / IDENTITY_FILE).read_text() == stamp


def test_a_missing_folder_never_calls_the_table_probe(state_dir):
    assert ensure_warehouse_identity(state_dir, NEW, tables_absent=never_called) is None

    assert recorded(state_dir) == NEW


def test_the_table_probe_runs_inside_the_folder_lock(state_dir, monkeypatch):
    unstamped_folder_with_state(state_dir)
    events: list[str] = []
    real_lock = dlt_state_folder._folder_lock

    @contextmanager
    def recording_lock(folder):
        with real_lock(folder):
            events.append("locked")
            yield
            events.append("unlocked")

    monkeypatch.setattr(dlt_state_folder, "_folder_lock", recording_lock)

    def tables_absent() -> bool:
        events.append("probe")
        return True

    ensure_warehouse_identity(state_dir, NEW, tables_absent=tables_absent)

    assert events == ["locked", "probe", "unlocked"]


def test_the_same_identity_leaves_the_folder_untouched(state_dir):
    ensure_warehouse_identity(state_dir, OLD)
    (state_dir / "state.json").write_text("cursor")
    stamp = (state_dir / IDENTITY_FILE).stat().st_mtime_ns

    assert ensure_warehouse_identity(state_dir, OLD) is None

    assert (state_dir / "state.json").read_text() == "cursor"
    assert (state_dir / IDENTITY_FILE).stat().st_mtime_ns == stamp
    assert moved_siblings(state_dir) == []


def test_a_changed_identity_moves_the_old_folder_aside_intact(state_dir):
    ensure_warehouse_identity(state_dir, OLD)
    (state_dir / "shop" / "nested").mkdir(parents=True)
    (state_dir / "shop" / "nested" / "state.json").write_bytes(b"\x00cursor\xff")
    before = snapshot(state_dir)

    moved = ensure_warehouse_identity(state_dir, NEW, now=at_moment)

    assert moved == state_dir.with_name("stage.moved-20261202T103000123456Z")
    assert snapshot(moved) == before
    assert snapshot(state_dir) == {IDENTITY_FILE: (state_dir / IDENTITY_FILE).read_bytes()}
    assert recorded(state_dir) == NEW
    assert moved_siblings(state_dir) == [moved]


def test_the_same_identity_right_after_a_move_moves_nothing(state_dir):
    ensure_warehouse_identity(state_dir, OLD)
    ensure_warehouse_identity(state_dir, NEW)

    assert ensure_warehouse_identity(state_dir, NEW) is None

    assert len(moved_siblings(state_dir)) == 1


@pytest.mark.parametrize("environment", ["stage", "prod", "stage__feature_x"])
def test_a_moved_folder_name_is_never_an_environment_or_branch_name(tmp_path, environment):
    state_dir = tmp_path / environment
    ensure_warehouse_identity(state_dir, OLD)

    moved = ensure_warehouse_identity(state_dir, NEW)

    assert moved is not None
    assert re.fullmatch(IDENTIFIER, environment) is not None
    assert re.fullmatch(IDENTIFIER, moved.name) is None


@pytest.mark.parametrize("stamp", ["not json", "[]", "{}", '{"identity": 5}'])
def test_an_unreadable_stamp_is_moved_aside_not_adopted(state_dir, stamp):
    state_dir.mkdir(parents=True)
    (state_dir / IDENTITY_FILE).write_text(stamp)

    moved = ensure_warehouse_identity(state_dir, NEW)

    assert moved is not None
    assert (moved / IDENTITY_FILE).read_text() == stamp
    assert recorded(state_dir) == NEW


def test_the_identity_file_holds_only_the_hash(state_dir):
    ensure_warehouse_identity(state_dir, NEW)

    text = (state_dir / IDENTITY_FILE).read_text()

    assert json.loads(text) == {"identity": NEW}
    for leak in ("adops", "WAREHOUSE_PASSWORD", "warehouse.internal", "duckdb", "/"):
        assert leak not in text


def test_an_interrupted_stamp_keeps_the_old_identity_file_and_leaves_no_partial_file(
    state_dir, monkeypatch
):
    ensure_warehouse_identity(state_dir, OLD)
    original = (state_dir / IDENTITY_FILE).read_bytes()

    def fail_mid_write(self, data, *args, **kwargs):
        Path.write_bytes(self, data[:10].encode())
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", fail_mid_write)
    with pytest.raises(OSError, match="disk full"):
        dlt_state_folder._stamp(state_dir, NEW)

    assert (state_dir / IDENTITY_FILE).read_bytes() == original
    assert sorted(path.name for path in state_dir.iterdir()) == [IDENTITY_FILE]


def test_a_folder_that_vanishes_before_the_rename_is_started_fresh(state_dir, monkeypatch):
    ensure_warehouse_identity(state_dir, OLD)
    real_rename = os.rename

    def vanish_then_rename(source, target):
        (Path(source) / IDENTITY_FILE).unlink()
        Path(source).rmdir()
        real_rename(source, target)

    monkeypatch.setattr(dlt_state_folder.os, "rename", vanish_then_rename)

    assert ensure_warehouse_identity(state_dir, NEW) is None

    assert recorded(state_dir) == NEW
    assert moved_siblings(state_dir) == []


def test_two_concurrent_callers_make_exactly_one_move(state_dir):
    ensure_warehouse_identity(state_dir, OLD)
    (state_dir / "state.json").write_text("cursor")
    barrier = threading.Barrier(2)
    results: list[Path | None] = []
    errors: list[BaseException] = []

    def check() -> None:
        barrier.wait()
        try:
            results.append(ensure_warehouse_identity(state_dir, NEW))
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=check) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    moved = [result for result in results if result is not None]
    assert len(results) == 2 and len(moved) == 1
    assert moved_siblings(state_dir) == moved
    assert (moved[0] / "state.json").read_text() == "cursor"
    assert recorded(state_dir) == NEW


def test_the_lock_file_lives_beside_the_folder_not_in_it(state_dir):
    ensure_warehouse_identity(state_dir, OLD)
    moved = ensure_warehouse_identity(state_dir, NEW)

    assert moved is not None
    assert (state_dir.parent / "stage.identity.lock").is_file()
    assert not list(state_dir.glob("*.lock")) and not list(moved.glob("*.lock"))


def test_a_dlt_pipeline_runs_in_a_stamped_folder(state_dir):
    ensure_warehouse_identity(state_dir, NEW)

    pipeline = dlt.pipeline(
        pipeline_name="stamped",
        pipelines_dir=str(state_dir),
        destination=dlt.destinations.duckdb(str(state_dir.parent / "w.duckdb")),
        dataset_name="raw",
    )
    pipeline.run([{"id": 1}], table_name="rows")

    assert recorded(state_dir) == NEW
    assert (state_dir / "stamped").is_dir()
    with pipeline.sql_client() as client:
        assert client.execute_sql("SELECT count(*) FROM rows") == [(1,)]


# A Step whose dlt folder was moved aside by a Warehouse Switch

STEP_FOLDER = "adops_shop_orders"


def kept_folder(folder: Path, identity: str | None, *pipelines: str) -> Path:
    folder.mkdir(parents=True)
    if identity is not None:
        (folder / IDENTITY_FILE).write_text(json.dumps({"identity": identity}))
    for pipeline in pipelines:
        (folder / pipeline).mkdir()
    return folder


def moved(state_dir: Path, stamp: str) -> Path:
    return state_dir.with_name(f"{state_dir.name}.moved-{stamp}")


def test_no_moved_aside_folder_is_no_switch(state_dir):
    kept_folder(state_dir, NEW)

    assert not switched_away(state_dir, STEP_FOLDER, NEW)


def test_a_missing_dlt_folder_is_no_switch(state_dir):
    assert not switched_away(state_dir, STEP_FOLDER, NEW)


def test_the_newest_moved_folder_holding_the_step_is_a_switch(state_dir):
    kept_folder(state_dir, NEW)
    kept_folder(moved(state_dir, "20261202T103000000000Z"), OLD, STEP_FOLDER)

    assert switched_away(state_dir, STEP_FOLDER, NEW)


def test_only_an_older_moved_folder_holding_the_step_is_still_a_switch(state_dir):
    kept_folder(state_dir, NEW)
    kept_folder(moved(state_dir, "20261201T000000000000Z"), OLD, STEP_FOLDER)
    kept_folder(moved(state_dir, "20261202T000000000000Z"), "3" * 64, "adops_shop_customers")

    assert switched_away(state_dir, STEP_FOLDER, NEW)


def test_a_step_folder_already_in_the_current_folder_is_no_switch(state_dir):
    kept_folder(state_dir, NEW, STEP_FOLDER)
    kept_folder(moved(state_dir, "20261202T103000000000Z"), OLD, STEP_FOLDER)

    assert not switched_away(state_dir, STEP_FOLDER, NEW)


def test_a_moved_folder_without_the_step_is_no_switch(state_dir):
    kept_folder(state_dir, NEW)
    kept_folder(moved(state_dir, "20261202T103000000000Z"), OLD, "adops_shop_customers")

    assert not switched_away(state_dir, STEP_FOLDER, NEW)


def test_a_moved_aside_branch_folder_holding_the_step_is_a_switch(tmp_path):
    branch = tmp_path / ".adops" / "dlt" / "br_feat"
    kept_folder(branch, NEW)
    kept_folder(moved(branch, "20261202T103000000000Z"), OLD, STEP_FOLDER)

    assert switched_away(branch, STEP_FOLDER, NEW)


def test_a_folder_of_another_environment_whose_name_starts_the_same_never_counts(tmp_path):
    dev = tmp_path / ".adops" / "dlt" / "dev"
    kept_folder(dev, NEW)
    kept_folder(dev.with_name("dev2"), OLD, STEP_FOLDER)
    kept_folder(moved(dev.with_name("dev2"), "20261202T103000000000Z"), OLD, STEP_FOLDER)

    assert not switched_away(dev, STEP_FOLDER, NEW)


def test_a_moved_folder_stamped_for_the_current_warehouse_is_no_switch(state_dir):
    """A Branch dropped and made again, or a State Folder deleted by hand, on one Warehouse."""
    kept_folder(state_dir, NEW)
    kept_folder(moved(state_dir, "20261202T103000000000Z"), NEW, STEP_FOLDER)

    assert not switched_away(state_dir, STEP_FOLDER, NEW)


def test_an_unstamped_moved_folder_holding_the_step_is_a_switch(state_dir):
    kept_folder(state_dir, NEW)
    kept_folder(moved(state_dir, "20261202T103000000000Z"), None, STEP_FOLDER)

    assert switched_away(state_dir, STEP_FOLDER, NEW)


def test_a_moved_folder_whose_stamp_cannot_be_read_does_not_count(state_dir):
    kept_folder(state_dir, NEW)
    unreadable = kept_folder(moved(state_dir, "20261202T103000000000Z"), None, STEP_FOLDER)
    (unreadable / IDENTITY_FILE).mkdir()

    assert not switched_away(state_dir, STEP_FOLDER, NEW)
