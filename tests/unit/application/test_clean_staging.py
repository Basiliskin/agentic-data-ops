import pytest
from fakes import FakeEnvironmentWarehouse, FakeLocks, FakeStagingCopies

from adops.application.clean_staging import (
    DeletedStagingCopies,
    DropOutcome,
    FoundStagingCopies,
    SchemaInUse,
    StagingCopies,
    delete_staging_copies,
    list_staging_copies,
)
from adops.application.ports import WarehouseBusy, WarehouseLocked, WarehouseUnreachable

MARKER = "adops_daily_orders_heavy"


def test_the_fake_plays_the_port():
    assert isinstance(FakeStagingCopies(), StagingCopies)


def test_schemas_are_sorted_into_proven_not_proven_and_in_use():
    copies = FakeStagingCopies(
        {
            "raw_shop": ["adops_daily_x_heavy"],
            "heavy_b": [MARKER],
            "br_x__heavy_a": [MARKER],
            "heavy_users": ["users"],
            "heavy_empty": [],
            "heavy_locked": SchemaInUse(),
            "heavy_gone": None,
        }
    )

    found = list_staging_copies(FakeEnvironmentWarehouse(), copies)

    assert found == FoundStagingCopies(
        proven=("br_x__heavy_a", "heavy_b"),
        not_proven=("heavy_empty", "heavy_users"),
        in_use=("heavy_locked",),
    )
    assert "raw_shop" not in copies.read


def test_a_warehouse_with_no_staging_copies_finds_nothing():
    copies = FakeStagingCopies({"raw_shop": [], "analytics": []})

    assert list_staging_copies(FakeEnvironmentWarehouse(), copies) == FoundStagingCopies()


def test_a_missing_warehouse_is_never_opened():
    copies = FakeStagingCopies(exists=False)
    opening = FakeEnvironmentWarehouse(busy=True)

    assert list_staging_copies(opening, copies) is None
    assert copies.listed == 0


def test_a_busy_warehouse_is_not_read():
    copies = FakeStagingCopies()

    with pytest.raises(WarehouseBusy):
        list_staging_copies(FakeEnvironmentWarehouse(busy=True), copies)

    assert copies.listed == 0


def test_an_unreachable_warehouse_is_not_a_schema_in_use():
    copies = FakeStagingCopies({"heavy_a": WarehouseUnreachable()})

    with pytest.raises(WarehouseUnreachable):
        list_staging_copies(FakeEnvironmentWarehouse(), copies)


def test_listing_takes_no_repair_or_run_lock():
    opening = FakeEnvironmentWarehouse()

    list_staging_copies(opening, FakeStagingCopies({"heavy_a": [MARKER]}))

    assert opening.locks.events == []


WAIT = 300
ENTER, EXIT = ("enter", "dev"), ("exit", "dev")


def deleting(schemas, lost_after=None, **options):
    locks = FakeLocks(lost_after=lost_after)
    copies = FakeStagingCopies(schemas, locks=locks, **options)
    result = delete_staging_copies(FakeEnvironmentWarehouse(locks=locks), copies, WAIT)
    return result, locks


def test_a_warehouse_readable_during_a_run_is_listed_before_and_again_under_the_lock():
    result, locks = deleting({"heavy_a": [MARKER]})

    assert result == DeletedStagingCopies(dropped=("heavy_a",))
    assert locks.events == [("list",), ENTER, ("list",), ("drop heavy_a",), EXIT]
    assert locks.timeouts == [WAIT]


def test_a_warehouse_a_run_keeps_to_itself_is_listed_once_under_the_lock():
    result, locks = deleting({"heavy_a": [MARKER]}, readable=False)

    assert result == DeletedStagingCopies(dropped=("heavy_a",))
    assert locks.events == [ENTER, ("list",), ("drop heavy_a",), EXIT]


@pytest.mark.parametrize(
    ("schemas", "expected"),
    [
        ({}, DeletedStagingCopies()),
        ({"heavy_users": ["users"]}, DeletedStagingCopies(not_proven=("heavy_users",))),
        ({"heavy_a": SchemaInUse()}, DeletedStagingCopies(in_use=("heavy_a",))),
    ],
)
def test_the_lock_is_never_asked_for_with_nothing_proven(schemas, expected):
    result, locks = deleting(schemas)

    assert result == expected
    assert locks.events == [("list",)] and locks.timeouts == []


def test_only_what_is_proven_under_the_lock_is_dropped():
    first = {"heavy_changed": [MARKER], "heavy_gone": [MARKER], "heavy_stays": [MARKER]}
    second = {
        "heavy_changed": [MARKER, "users"],
        "heavy_new": [MARKER],
        "heavy_new_users": ["users"],
        "heavy_stays": [MARKER],
    }

    result, _ = deleting(first, later=second)

    assert result == DeletedStagingCopies(
        dropped=("heavy_new", "heavy_stays"), not_proven=("heavy_changed", "heavy_new_users")
    )


def test_a_schema_in_use_in_the_first_list_is_not_tried_again():
    first = {"heavy_a": [MARKER], "heavy_b": SchemaInUse()}

    result, locks = deleting(first, later={"heavy_a": [MARKER], "heavy_b": [MARKER]})

    assert result == DeletedStagingCopies(dropped=("heavy_a",), in_use=("heavy_b",))
    assert ("drop heavy_b",) not in locks.events
    assert not result.complete


@pytest.mark.parametrize("position", [0, 1, 2])
@pytest.mark.parametrize("outcome", [DropOutcome.FAILED, DropOutcome.IN_USE, DropOutcome.UNKNOWN])
def test_one_drop_that_does_not_succeed_leaves_the_others_dropped(position, outcome):
    names = ("heavy_a", "heavy_b", "heavy_c")

    result, locks = deleting(dict.fromkeys(names, [MARKER]), outcomes={names[position]: outcome})

    kept = (names[position],)
    assert result.dropped == tuple(name for name in names if name not in kept)
    ended = {
        DropOutcome.FAILED: result.failed,
        DropOutcome.IN_USE: result.in_use,
        DropOutcome.UNKNOWN: result.unknown,
    }
    assert ended == {**dict.fromkeys(ended, ()), outcome: kept}
    assert not result.complete
    assert locks.events[-4:] == [*((f"drop {name}",) for name in names), EXIT]


def test_a_drop_refused_for_lost_proof_is_kept_and_not_a_failure():
    result, _ = deleting(
        {"heavy_a": [MARKER], "heavy_users": ["users"]},
        outcomes={"heavy_a": DropOutcome.NOT_PROVEN},
    )

    assert result == DeletedStagingCopies(not_proven=("heavy_a", "heavy_users"))
    assert result.complete


def test_a_missing_warehouse_is_not_locked_for_a_delete():
    result, locks = deleting({}, exists=False)

    assert result is None
    assert locks.events == [] and locks.timeouts == []


@pytest.mark.parametrize("readable", [True, False])
def test_nothing_is_dropped_when_the_lock_never_comes_free(readable):
    locks = FakeLocks(error=WarehouseLocked("dev", WAIT))
    copies = FakeStagingCopies({"heavy_a": [MARKER]}, readable=readable, locks=locks)

    with pytest.raises(WarehouseLocked):
        delete_staging_copies(FakeEnvironmentWarehouse(locks=locks), copies, WAIT)

    assert ("drop heavy_a",) not in locks.events


THREE = {"heavy_a": [MARKER], "heavy_b": [MARKER], "heavy_c": [MARKER]}


@pytest.mark.parametrize(
    ("lost_after", "dropped", "not_tried"),
    [
        ("list", (), ("heavy_a", "heavy_b", "heavy_c")),
        ("drop heavy_a", ("heavy_a",), ("heavy_b", "heavy_c")),
        ("drop heavy_c", ("heavy_a", "heavy_b", "heavy_c"), ()),
    ],
)
def test_a_lost_lock_stops_the_drops_and_is_not_taken_again(lost_after, dropped, not_tried):
    result, locks = deleting(THREE, lost_after=lost_after)

    assert result == DeletedStagingCopies(dropped=dropped, not_tried=not_tried, lock_lost=True)
    assert not result.complete
    assert result.some_not_dropped == bool(not_tried)
    assert [event for (event, *_) in locks.events if event.startswith("drop")] == [
        f"drop {name}" for name in dropped
    ]
    assert locks.timeouts == [WAIT]


def test_a_lost_lock_does_not_matter_with_nothing_left_to_drop():
    result, _ = deleting({"heavy_a": [MARKER]}, later={}, lost_after="list")

    assert result == DeletedStagingCopies()
    assert result.complete


def test_the_list_names_the_views_of_proven_copies_that_have_some():
    copies = FakeStagingCopies(
        {"heavy_a": [MARKER], "heavy_b": [MARKER], "heavy_users": ["users"]},
        views={"heavy_a": ("mart.orders", "mart.totals"), "heavy_users": ("mart.users",)},
    )

    found = list_staging_copies(FakeEnvironmentWarehouse(), copies)

    assert found == FoundStagingCopies(
        proven=("heavy_a", "heavy_b"),
        not_proven=("heavy_users",),
        views={"heavy_a": ("mart.orders", "mart.totals")},
    )


def test_a_delete_names_the_views_each_drop_took_and_not_those_listed_before():
    result, locks = deleting(
        {"heavy_a": [MARKER], "heavy_b": [MARKER]},
        views={"heavy_a": ("mart.old",), "heavy_b": ("mart.old",)},
        removed={"heavy_a": ("mart.new",)},
    )

    assert result == DeletedStagingCopies(
        dropped=("heavy_a", "heavy_b"), views={"heavy_a": ("mart.new",)}
    )
    assert result.complete
    assert not any(event.startswith("views") for (event, *_) in locks.events)
