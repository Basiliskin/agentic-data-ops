import pytest
from fakes import (
    DUCKDB_SETTINGS,
    ENV,
    PIPELINE,
    TABLE_TYPES,
    FakeEnvironmentWarehouse,
    FakeFreeSpace,
    FakeSnapshotStore,
    FixedClock,
    RecordingSync,
    facts_with_types,
    with_approval,
)
from run_lifecycle_fakes import FakeProjectSource, run_context

from adops.application.ports import ResolvedConnection, ResolvedDuckDb, StepStatus
from adops.application.run_lifecycle import run_and_record
from adops.application.run_pipeline import (
    RETRYABLE_ERRORS,
    NotEnoughDiskSpaceError,
    PlannedStep,
    StepError,
    run_step,
)
from adops.domain.heavy_read import HeavyFacts
from adops.domain.loader import load_pipeline
from adops.domain.schema_snapshot import TableShape

DUCKDB = ResolvedDuckDb("warehouse.duckdb")
POSTGRES = ResolvedConnection("h", 1, "d", "u", "w")
SOURCE = ResolvedConnection("h", 1, "d", "u", "p")
GB = 10**9
BIG = HeavyFacts(rows=2_000_000, bytes=4 * GB, cursor_indexed=True)
SMALL = HeavyFacts(rows=3, bytes=3)
SKIPPED = "Free-Space Check skipped on Postgres"
UNKNOWN = (
    "Free-Space Check could not measure the Source size or the free disk for {tables}; "
    "the read went ahead"
)


def step_of(index: int, pipeline: str = PIPELINE):
    return load_pipeline(pipeline).steps[index]


def planned(
    index: int,
    free_space: FakeFreeSpace | None,
    warehouse=DUCKDB,
    pipeline: str = PIPELINE,
    **options: object,
) -> PlannedStep:
    return PlannedStep(
        step_of(index, pipeline),  # type: ignore[arg-type]
        SOURCE,
        warehouse,
        "shop",
        options.pop("store", FakeSnapshotStore()),  # type: ignore[arg-type]
        FixedClock(),
        options.pop("environment", "stage"),  # type: ignore[arg-type]
        free_space=free_space,
        **options,  # type: ignore[arg-type]
    )


def space_notes(notes) -> list[str]:
    return [note for note in notes if note.startswith("Free-Space Check")]


# Refused before any row is read


def test_a_short_disk_refuses_the_step_before_preflight_reads_any_row():
    sync = RecordingSync(heavy={"customers": BIG})
    free_space = FakeFreeSpace([6 * GB - 1])

    with pytest.raises(NotEnoughDiskSpaceError) as raised:
        planned(0, free_space)(sync)

    assert sync.events == [("heavy_facts", "customers")]
    assert free_space.asked == [(DUCKDB, "stage")]
    assert str(raised.value) == (
        "Step customers: not enough free disk to read customers: needs 6.0 GB "
        "(1.5 x 4.0 GB Source size), 6.0 GB free; yesterday's table is kept"
    )
    assert raised.value.tables == ("customers",)


def test_exactly_enough_disk_lets_the_heavy_read_go_ahead_without_a_note():
    sync = RecordingSync(heavy={"customers": BIG})

    outcome = planned(0, FakeFreeSpace([6 * GB]))(sync)

    assert ("swap", "customers") in sync.events
    assert space_notes(outcome.notes) == []


def test_the_refusal_is_a_failed_step_the_server_does_not_retry():
    sync = RecordingSync(heavy={"customers": BIG})

    report = run_step(planned(0, FakeFreeSpace([GB])), sync)

    assert issubclass(NotEnoughDiskSpaceError, StepError)
    assert NotEnoughDiskSpaceError not in RETRYABLE_ERRORS
    assert report.status is StepStatus.FAILED and report.retryable is False
    assert "not enough free disk" in (report.error or "")


def test_only_the_staged_tables_are_counted():
    sync = RecordingSync(
        heavy={
            "orders": HeavyFacts(
                rows=50_000_000, bytes=900 * GB, cursor_indexed=True, saved_cursor=True
            ),
            "order_items": BIG,
        }
    )

    outcome = planned(1, FakeFreeSpace([6 * GB]))(sync)

    assert sync.staged[0] == ("sync", {"order_items"})
    assert space_notes(outcome.notes) == []


def test_every_staged_table_is_summed_and_named():
    sync = RecordingSync(heavy={"orders": BIG, "order_items": BIG})
    two_staged = PIPELINE.replace("        mode: incremental\n", "        mode: full_refresh\n")

    with pytest.raises(NotEnoughDiskSpaceError, match="orders, order_items: needs 12.0 GB"):
        planned(1, FakeFreeSpace([12 * GB - 1]), pipeline=two_staged)(sync)


# Skipped or unmeasured: a note, and the read goes ahead


def test_a_postgres_warehouse_skips_the_check_with_a_note():
    free_space = FakeFreeSpace([0])
    sync = RecordingSync(heavy={"customers": BIG})

    outcome = planned(0, free_space, POSTGRES)(sync)

    assert space_notes(outcome.notes) == [SKIPPED]
    assert free_space.asked == []
    assert ("swap", "customers") in sync.events


@pytest.mark.parametrize(
    ("facts", "free"),
    [(HeavyFacts(rows=2_000_000, bytes=None), [GB]), (BIG, [None])],
    ids=["size-unknown", "disk-unknown"],
)
def test_an_unknown_size_or_disk_warns_and_the_read_goes_ahead(facts, free):
    sync = RecordingSync(heavy={"customers": facts})

    outcome = planned(0, FakeFreeSpace(free))(sync)

    assert space_notes(outcome.notes) == [UNKNOWN.format(tables="customers")]
    assert ("sync", "customers") in sync.events


@pytest.mark.parametrize("warehouse", [DUCKDB, POSTGRES], ids=["duckdb", "postgres"])
def test_a_light_step_gets_no_free_space_note_and_no_measurement(warehouse):
    free_space = FakeFreeSpace([0])
    sync = RecordingSync(heavy={"customers": SMALL})

    outcome = planned(0, free_space, warehouse)(sync)

    assert space_notes(outcome.notes) == []
    assert free_space.asked == []


def test_without_a_gauge_a_heavy_step_runs_as_before():
    sync = RecordingSync(heavy={"customers": BIG})

    outcome = planned(0, None, POSTGRES)(sync)

    assert space_notes(outcome.notes) == []


# Checked again after a pii reload

TEXT_CUSTOMERS = {"id": "integer", "email": "text"}
HASH_EMAIL = PIPELINE.replace(
    "      - name: customers\n        mode: full_refresh\n",
    "      - name: customers\n        mode: full_refresh\n        pii: {email: hash}\n",
)
# A backfill that matches few rows is light; the pii reload reads the whole table.
FEW_MATCHED = HeavyFacts(
    rows=2_000_000, bytes=4 * GB, cursor_indexed=True, saved_cursor=True, cursor_match_rows=5
)


def reloading(
    free_space: FakeFreeSpace, sync: RecordingSync, backfill: str | None = "customers"
) -> PlannedStep:
    store = FakeSnapshotStore(
        {("shop", "shop", name): TableShape(types) for name, types in TABLE_TYPES.items()}
    )
    store.shapes[("shop", "shop", "customers")] = TableShape(TEXT_CUSTOMERS)
    store.treatments[("shop", "shop", "customers")] = {}
    sync.source_facts["customers"] = facts_with_types(TEXT_CUSTOMERS)
    return planned(
        0,
        free_space,
        pipeline=HASH_EMAIL,
        store=store,
        heavy_backfill_table=backfill,
    )


def test_a_table_heavy_only_as_a_pii_reload_is_checked_before_its_second_read():
    free_space = FakeFreeSpace([GB])
    sync = RecordingSync(heavy={"customers": FEW_MATCHED})

    with pytest.raises(NotEnoughDiskSpaceError, match="customers: needs 6.0 GB"):
        reloading(free_space, sync)(sync)

    assert free_space.asked == [(DUCKDB, "stage")]
    assert sync.events == [
        ("heavy_facts", "customers"),
        ("preflight", "customers"),
        ("drop_tables_for_reload", "customers"),
    ]


def test_a_reload_that_fits_loads_through_the_staging_copy():
    free_space = FakeFreeSpace([6 * GB])
    sync = RecordingSync(heavy={"customers": FEW_MATCHED})

    outcome = reloading(free_space, sync)(sync)

    assert len(free_space.asked) == 1
    assert ("swap", "customers") in sync.events
    assert space_notes(outcome.notes) == []


def test_the_read_after_a_reload_is_told_the_rejudged_batched_tables():
    sync = RecordingSync(heavy={"customers": FEW_MATCHED})

    reloading(FakeFreeSpace([6 * GB]), sync)(sync)

    assert sync.batched == [frozenset(), {"customers"}]


def test_a_note_found_twice_is_shown_once():
    free_space = FakeFreeSpace([None])
    sync = RecordingSync(heavy={"customers": BIG})

    outcome = reloading(free_space, sync, backfill=None)(sync)

    assert len(free_space.asked) == 2
    assert space_notes(outcome.notes) == [UNKNOWN.format(tables="customers")]


# Threaded from the run context


def test_a_run_context_hands_its_gauge_to_every_sync_step():
    free_space = FakeFreeSpace([GB])
    warehouse = FakeEnvironmentWarehouse(sync=RecordingSync(heavy={"customers": BIG}))
    source = FakeProjectSource(
        settings=DUCKDB_SETTINGS,
        pipelines={"shop": with_approval(PIPELINE, "customers")},
        variables=dict(ENV),
    )

    result = run_and_record(
        run_context(warehouse, source=source, free_space=free_space), "shop", "dev"
    )

    assert not result.succeeded
    assert free_space.asked == [(ResolvedDuckDb("warehouse.duckdb"), "dev")]
    assert ("preflight", "customers") not in warehouse.sync.events
