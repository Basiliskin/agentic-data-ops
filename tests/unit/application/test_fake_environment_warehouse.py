from dataclasses import fields, is_dataclass
from datetime import UTC, datetime

import pytest
from fakes import FakeEnvironmentWarehouse, FakeLocks

from adops.application.environment_warehouse import (
    ReadWarehouse,
    RepairWarehouse,
    RunWarehouse,
    SyncRewind,
)
from adops.application.ports import WarehouseBusy, WarehouseLocked
from adops.domain.loader import load_pipeline
from adops.infrastructure.environment_warehouse import ReadHandle, RepairHandle, RunHandle

PIPELINE = load_pipeline(
    """
name: shop_sync
steps:
  - name: sync_shop
    source: shop
    tables:
      - {name: customers, mode: full_refresh, primary_key: id}
"""
)


def public_names(handle: object) -> set[str]:
    names = {name for name in dir(handle) if not name.startswith("_")}
    if is_dataclass(handle):
        names |= {f.name for f in fields(handle) if not f.name.startswith("_")}
    return names


@pytest.mark.parametrize(
    ("opening", "real", "port"),
    [
        (lambda fake: fake.for_run(PIPELINE), RunHandle, RunWarehouse),
        (lambda fake: fake.for_read(), ReadHandle, ReadWarehouse),
        (lambda fake: fake.for_repair(0), RepairHandle, RepairWarehouse),
    ],
)
def test_each_stand_in_handle_has_the_real_handles_names(opening, real, port):
    with opening(FakeEnvironmentWarehouse()) as handle:
        assert public_names(handle) == public_names(real) == public_names(port)


def test_a_run_records_its_wait_and_hands_out_the_same_fakes():
    fake = FakeEnvironmentWarehouse()
    rewind = SyncRewind("orders", datetime(2026, 1, 1, tzinfo=UTC))
    with fake.for_run(PIPELINE, 0) as run:
        assert run.environment == "dev"
        assert run.warehouse == fake.warehouse
        assert run.layout == fake.layout
        assert run.fingerprints is run.fingerprinting.store is fake.fingerprints
        assert run.fingerprinting.files is fake.files
        assert run.deploy_state is fake.deploy_state
        assert run.snapshots is fake.snapshots
        assert (run.load_history, run.load_baseline, run.state_folder_message) == (None,) * 3
        assert run.sync("shop_sync", rewind) is fake.sync
        assert run.transform(2) is fake.transform
        assert run.reverse_sync() is fake.reverse_sync
    assert fake.locks.timeouts == [0]
    assert fake.locks.pipelines == ["shop_sync"]
    assert fake.sync_calls == [("shop_sync", rewind)]
    assert fake.first_changed == [2, None]


def test_a_repairs_lock_is_held_until_the_named_event():
    locks = FakeLocks(lost_after="drop heavy_a")
    with FakeEnvironmentWarehouse(locks=locks).for_repair(0) as repair:
        assert repair.lock_is_held()
        locks.mark("drop heavy_a")
        assert not repair.lock_is_held()


def test_a_locked_run_or_repair_is_refused():
    fake = FakeEnvironmentWarehouse(locks=FakeLocks(error=WarehouseLocked("dev", 0)))
    with pytest.raises(WarehouseLocked), fake.for_run(PIPELINE):
        pass
    with pytest.raises(WarehouseLocked), fake.for_repair(0):
        pass


def test_a_repair_hands_out_the_fingerprints_and_deploy_state():
    fake = FakeEnvironmentWarehouse()
    with fake.for_repair(5) as repair:
        assert (repair.environment, repair.warehouse) == ("dev", fake.warehouse)
        assert repair.fingerprints is fake.fingerprints
        assert repair.deploy_state is fake.deploy_state
    assert fake.locks.timeouts == [5]
    assert fake.locks.events == [("enter", "dev"), ("exit", "dev")]


def test_a_read_hands_out_its_stores_and_a_sync():
    fake = FakeEnvironmentWarehouse()
    with fake.for_read() as read, read.hold():
        assert read.snapshots is fake.snapshots
        assert read.alerted_state is fake.alerted_state
        assert read.last_loaded is fake.last_loaded
        assert read.sync("shop_sync") is fake.sync
    assert fake.sync_calls == [("shop_sync", None)]


def test_a_busy_read_raises_warehouse_busy():
    with pytest.raises(WarehouseBusy), FakeEnvironmentWarehouse(busy=True).for_read():
        pass
    fake = FakeEnvironmentWarehouse()
    with fake.for_read() as read:
        fake.busy = True
        with pytest.raises(WarehouseBusy), read.hold():
            pass
