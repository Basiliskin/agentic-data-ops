from contextlib import contextmanager
from dataclasses import dataclass, field, replace

import pytest
from fakes import (
    ENV,
    PIPELINE,
    SETTINGS,
    TABLE_TYPES,
    FakeEnvironmentWarehouse,
    FakeLoadBaselineReader,
    FakeLoadHistory,
    FakeSnapshotStore,
    FakeTelemetry,
    FixedClock,
    RecordingHeavyReadSlot,
    RecordingSync,
    healthy_load,
)
from run_lifecycle_fakes import FakeProjectSource, FakeRunLogWriter, NoticeRecorder, run_context

from adops.application.heavy_reads import (
    HEAVY_SLOT_WAIT,
    UNMEASURED,
    HeavyReads,
    HeavySlotAccess,
    heavy_notes,
    measure,
    needs_slot,
    read_kind_for,
    reload_causes,
    wait_text,
)
from adops.application.ports import (
    ResolvedConnection,
    SourceUnreachable,
    StepStatus,
)
from adops.application.run_lifecycle import run_and_record
from adops.application.run_pipeline import (
    RETRYABLE_ERRORS,
    BreakingChangeError,
    CheckFailedError,
    HeavyReadSlotUnavailable,
    PlannedStep,
    StepError,
    SyncFailedError,
    run_pipeline,
    run_step,
)
from adops.domain.heavy_read import HeavyFacts, HeavyLimit, ReadKind, judge_heavy_read
from adops.domain.loader import load_pipeline
from adops.domain.pii import SampledPiiCount
from adops.domain.pipeline import SyncStep
from adops.domain.schema_snapshot import TableShape
from adops.interface.mcp_server import run_reply
from adops.interface.run_command import result_lines

LIMIT_TEXT = "limit 1,000,000 rows or 1.0 GB"
BIG = HeavyFacts(rows=2_000_000, bytes=3_400_000_000, cursor_indexed=True)
BIG_CUSTOMERS = (
    f"customers: heavy read of 2,000,000 rows, 3.4 GB ({LIMIT_TEXT}) has no heavy: approval; "
    "add heavy: {reason: ..., approved_at_size: ...} to the table"
)
UNKNOWN_PRODUCTS = (
    "products: size unknown; Source statistics could not be read, "
    f"so it is treated as a heavy read ({LIMIT_TEXT})"
)
LIKELY_PII = "Columns that look like personal data have no pii: setting: customers.email"
UNINDEXED_ORDERS = (
    "orders: cursor updated_at has no index on the Source; every Incremental run "
    "scans the whole table to find changed rows"
)
APPROVED_ITEMS = PIPELINE.replace(
    "      - name: order_items\n        mode: full_refresh\n",
    "      - name: order_items\n        mode: full_refresh\n"
    "        heavy: {reason: nightly full copy, approved_at_size: 1M rows}\n",
)
EVERY_OUTCOME = {
    "customers": BIG,
    "orders": HeavyFacts(
        rows=50_000_000,
        bytes=9_000_000_000,
        cursor_indexed=False,
        saved_cursor=True,
        cursor_match_rows=5_000_000,
    ),
    "order_items": HeavyFacts(rows=9_000_000, bytes=None, cursor_indexed=True),
    "products": UNMEASURED,
}
EVERY_OUTCOME_NOTES = {
    "customers": (BIG_CUSTOMERS, LIKELY_PII),
    "orders": (
        "orders: 5,000,000 rows changed this run (limit 1,000,000 rows); "
        "read as an unplanned big Incremental",
        UNINDEXED_ORDERS,
        "order_items: heavy: approval is stale: 9,000,000 rows, unknown is more than "
        "3x approved_at_size 1,000,000 rows; renew the approval",
    ),
    "products": (UNKNOWN_PRODUCTS,),
}


def steps() -> tuple[SyncStep, ...]:
    return tuple(load_pipeline(PIPELINE).steps)  # type: ignore[arg-type]


def table(name: str):
    return next(t for step in steps() for t in step.tables if t.name == name)


def run(sync: RecordingSync, pipeline: str = PIPELINE, settings: str = SETTINGS, **options):
    return run_pipeline(
        pipeline, settings, "dev", ENV, sync, FakeSnapshotStore(), FixedClock(), **options
    )


def planned(step_index: int = 1, **options: object) -> PlannedStep:
    return PlannedStep(
        steps()[step_index],
        ResolvedConnection("h", 1, "d", "u", "p"),
        ResolvedConnection("h", 1, "d", "u", "w"),
        "shop",
        FakeSnapshotStore(),
        FixedClock(),
        **options,  # type: ignore[arg-type]
    )


# Read kinds


@pytest.mark.parametrize(
    ("name", "facts", "cause", "backfill", "kind"),
    [
        ("customers", BIG, None, None, ReadKind.FULL_REFRESH),
        ("orders", HeavyFacts(saved_cursor=False), None, None, ReadKind.INCREMENTAL_FIRST_RUN),
        ("orders", HeavyFacts(saved_cursor=True), None, None, ReadKind.INCREMENTAL_CURSOR),
        ("orders", HeavyFacts(saved_cursor=True), None, "orders", ReadKind.BACKFILL),
        ("orders", HeavyFacts(saved_cursor=True), None, "order_items", ReadKind.INCREMENTAL_CURSOR),
        (
            "orders",
            HeavyFacts(saved_cursor=True),
            ReadKind.RELOAD_PII_CLEANUP,
            "orders",
            ReadKind.RELOAD_PII_CLEANUP,
        ),
        (
            "customers",
            BIG,
            ReadKind.RELOAD_REDACTION_CHANGE,
            None,
            ReadKind.RELOAD_REDACTION_CHANGE,
        ),
    ],
    ids=[
        "full-refresh",
        "incremental-first-run",
        "incremental-cursor",
        "backfill",
        "other-table-backfilled",
        "reload-wins-over-backfill",
        "reload-of-full-refresh",
    ],
)
def test_each_path_gets_its_read_kind(name, facts, cause, backfill, kind):
    assert read_kind_for(table(name), facts, cause, backfill) is kind


def test_reload_causes_keep_step_order_and_the_first_cause():
    orders = steps()[1]

    causes = reload_causes(orders, {"order_items"}, {"orders", "order_items"}, {"orders"})

    assert list(causes.items()) == [
        ("orders", ReadKind.RELOAD_PII_TIGHTENING),
        ("order_items", ReadKind.RELOAD_PII_CLEANUP),
    ]
    assert reload_causes(orders, (), (), ("order_items",)) == {
        "order_items": ReadKind.RELOAD_REDACTION_CHANGE
    }
    assert reload_causes(orders, (), (), ()) == {}


# Notes


def test_light_and_approved_tables_have_no_note():
    approved = load_pipeline(APPROVED_ITEMS).steps[1].tables[1]  # type: ignore[union-attr]

    assert heavy_notes(table("customers"), HeavyFacts(rows=3, bytes=3), ReadKind.FULL_REFRESH) == ()
    assert heavy_notes(approved, HeavyFacts(rows=2_000_000, bytes=1), ReadKind.FULL_REFRESH) == ()


def test_an_unindexed_cursor_is_noted_only_for_incremental_reads():
    unindexed = HeavyFacts(rows=3, bytes=3, cursor_indexed=False)

    assert heavy_notes(table("orders"), unindexed, ReadKind.INCREMENTAL_FIRST_RUN) == (
        UNINDEXED_ORDERS,
    )
    assert heavy_notes(table("orders"), unindexed, ReadKind.RELOAD_PII_CLEANUP) == ()


def test_the_project_limit_decides_what_is_heavy():
    small = HeavyLimit(rows=2)

    [note] = heavy_notes(
        table("customers"), HeavyFacts(rows=3, bytes=3), ReadKind.FULL_REFRESH, small
    )

    assert note.startswith("customers: heavy read of 3 rows, 3 bytes (limit 2 rows or 1.0 GB)")


def test_a_reloaded_table_is_judged_again_with_its_cause():
    heavy = HeavyReads(steps()[0], {"customers": BIG})
    assert heavy.notes == (BIG_CUSTOMERS,)

    heavy.rejudge_reloads({"customers": ReadKind.RELOAD_PII_TIGHTENING, "other": ReadKind.BACKFILL})

    assert heavy.notes == (BIG_CUSTOMERS + " (reloaded whole because a pii setting got stricter)",)


def test_a_table_the_adapter_did_not_report_counts_as_unmeasured():
    assert HeavyReads(steps()[2], {}).notes == (UNKNOWN_PRODUCTS,)


# Facts come first and never fail the Step


def test_facts_for_every_table_are_asked_before_preflight_and_sync():
    sync = RecordingSync()

    planned()(sync)

    assert sync.events == [
        ("heavy_facts", "orders"),
        ("heavy_facts", "order_items"),
        ("preflight", "orders"),
        ("sync", "orders"),
    ]


@pytest.mark.parametrize(
    "error",
    [RuntimeError("permission denied for pg_class"), SourceUnreachable("statistics view gone")],
)
def test_unreadable_statistics_give_a_size_unknown_note_and_a_passed_step(error):
    sync = RecordingSync(fail_heavy_facts=error)

    result = run(sync)

    products = result.steps[2]
    assert products.status is StepStatus.PASSED
    assert products.notes == (UNKNOWN_PRODUCTS,)
    assert products.error is None and products.retryable is False
    assert result.succeeded


def test_measure_returns_unmeasured_facts_for_a_failing_table():
    sync = RecordingSync(fail_heavy_facts=RuntimeError("boom"))
    customers = steps()[0]
    source = ResolvedConnection("h", 1, "d", "u", "p")

    assert measure(sync, customers, source, source) == {"customers": UNMEASURED}


# Warnings only


def test_every_heavy_outcome_warns_and_the_run_still_passes_like_a_light_one():
    light = run(RecordingSync(), APPROVED_ITEMS)
    heavy = run(RecordingSync(heavy=EVERY_OUTCOME), APPROVED_ITEMS)

    assert heavy.succeeded and heavy.retryable == light.retryable
    for plain, warned in zip(light.steps, heavy.steps, strict=True):
        assert warned.status is plain.status is StepStatus.PASSED
        assert warned.checks == plain.checks
        assert warned.rows_loaded == plain.rows_loaded
    assert {s.name: s.notes for s in heavy.steps if s.notes} == EVERY_OUTCOME_NOTES


def test_a_failed_check_still_carries_the_heavy_notes():
    sync = RecordingSync(
        heavy={"customers": BIG}, load_facts={"customers": healthy_load(duplicate_keys=2)}
    )

    with pytest.raises(CheckFailedError) as raised:
        planned(0)(sync)
    step = run(sync).steps[0]

    assert raised.value.notes[0] == BIG_CUSTOMERS
    assert step.status is StepStatus.CHECK_FAILED
    assert step.notes == (BIG_CUSTOMERS, LIKELY_PII)


def test_the_limit_comes_from_adops_yaml():
    result = run(RecordingSync(), settings="heavy_limit: {rows: 2}\n" + SETTINGS)

    assert result.succeeded
    assert result.steps[0].notes == (
        "customers: heavy read of 3 rows, 300 bytes (limit 2 rows or 1.0 GB) has no heavy: "
        "approval; add heavy: {reason: ..., approved_at_size: ...} to the table",
        LIKELY_PII,
    )


# Every surface


PROD_SETTINGS = SETTINGS.replace(
    "    sources: {}\n",
    "    sources:\n"
    "      shop:\n"
    "        type: postgres\n"
    "        host: shop.internal\n"
    "        port: 5432\n"
    "        database: shop\n"
    "        user: shop\n"
    "        password_env: SHOP_DB_PASSWORD\n",
)


def test_the_note_reaches_the_cli_lines_the_run_log_and_mcp():
    writer, telemetry = FakeRunLogWriter(), FakeTelemetry()
    warehouse = FakeEnvironmentWarehouse(
        environment="prod", sync=RecordingSync(heavy={"customers": BIG})
    )
    warehouse.load_history = FakeLoadHistory()
    source = FakeProjectSource(
        settings=PROD_SETTINGS, variables={**ENV, "PROD_WAREHOUSE_PASSWORD": "w"}
    )
    context = replace(
        run_context(warehouse, source=source, run_log=writer, telemetry_for=lambda _: telemetry),
        result_lines=result_lines,
    )

    result = run_and_record(context, "shop", "prod")

    assert result.succeeded
    assert f"  {BIG_CUSTOMERS}" in result_lines(result)
    [(_, _, _, run_log)] = writer.writes
    assert f"  {BIG_CUSTOMERS}\n" in run_log
    assert run_reply(result)["steps"][0]["notes"] == [BIG_CUSTOMERS, LIKELY_PII]


# The Heavy Read Slot


@dataclass
class RecordingStepAside:
    """A RunWarehouse.step_aside that marks each stand-aside in `events`."""

    events: list = field(default_factory=list)

    @contextmanager
    def __call__(self):
        self.events.append(("step aside", ""))
        try:
            yield
        finally:
            self.events.append(("step back", ""))


def slot_access(
    slot: RecordingHeavyReadSlot,
    wait: float = HEAVY_SLOT_WAIT,
    notice: NoticeRecorder | None = None,
    events: list | None = None,
) -> HeavySlotAccess:
    step_aside = RecordingStepAside() if events is None else RecordingStepAside(events)
    return HeavySlotAccess(slot, wait, notice or NoticeRecorder(), step_aside)


BOTH_ORDERS_TABLES_BIG = {"orders": BIG, "order_items": BIG}
SIZE_UNKNOWN_CURSOR_RUN = HeavyFacts(cursor_indexed=True, saved_cursor=True)


def test_a_step_with_two_heavy_tables_holds_the_slot_once_around_its_reads():
    sync = RecordingSync(heavy=BOTH_ORDERS_TABLES_BIG)
    slot = RecordingHeavyReadSlot(events=sync.events)

    planned(heavy_slot=slot_access(slot))(sync)

    assert slot.count("enter") == slot.count("exit") == 1
    assert sync.events == [
        ("heavy_facts", "orders"),
        ("heavy_facts", "order_items"),
        ("slot", "enter"),
        ("preflight", "orders"),
        ("sync", "orders"),
        ("swap", "orders"),
        ("slot", "exit"),
    ]


@pytest.mark.parametrize(
    ("failing", "error"),
    [("fail_sync_of", SyncFailedError("Step orders: load failed")), ("fail_preflight_of", None)],
    ids=["sync", "preflight"],
)
def test_a_failing_heavy_step_still_releases_the_slot(failing, error):
    sync = RecordingSync(heavy={"orders": BIG})
    getattr(sync, failing)["orders"] = error or SourceUnreachable("orders")
    slot = RecordingHeavyReadSlot(events=sync.events)

    with pytest.raises(StepError):
        planned(heavy_slot=slot_access(slot))(sync)

    assert sync.events[-1] == ("slot", "exit")
    assert slot.count("enter") == 1


@pytest.mark.parametrize(
    "heavy",
    [{}, {"orders": SIZE_UNKNOWN_CURSOR_RUN}],
    ids=["light", "size-unknown-cursor-run"],
)
def test_a_light_step_never_touches_the_slot_or_steps_aside(heavy):
    sync = RecordingSync(heavy=heavy)
    slot = RecordingHeavyReadSlot()
    access = slot_access(slot)

    outcome = planned(heavy_slot=access)(sync)

    assert slot.events == [] and slot.waits == []
    assert access.step_aside.events == []
    assert ("preflight", "orders") in sync.events and outcome.rows_loaded


def test_without_a_slot_a_heavy_step_runs_as_before():
    sync = RecordingSync(heavy=BOTH_ORDERS_TABLES_BIG)

    outcome = planned()(sync)

    assert [event for event, _ in sync.events] == [
        "heavy_facts",
        "heavy_facts",
        "preflight",
        "sync",
        "swap",
    ]
    assert len(outcome.notes) == 2


def test_needs_slot_is_true_when_any_verdict_needs_it():
    light = judge_heavy_read(HeavyFacts(rows=3, bytes=3), ReadKind.FULL_REFRESH, None)
    heavy = judge_heavy_read(BIG, ReadKind.FULL_REFRESH, None)
    cursor_run = judge_heavy_read(SIZE_UNKNOWN_CURSOR_RUN, ReadKind.INCREMENTAL_CURSOR, None)

    assert needs_slot([light, heavy])
    assert not needs_slot([light, cursor_run])
    assert not needs_slot([])


def test_the_slot_tables_are_the_heavy_ones_in_step_order():
    heavy = HeavyReads(steps()[1], {"order_items": BIG, "orders": BIG})
    assert heavy.slot_tables == ("orders", "order_items")

    light_orders = {"orders": HeavyFacts(rows=3, bytes=3, cursor_indexed=True), "order_items": BIG}
    assert HeavyReads(steps()[1], light_orders).slot_tables == ("order_items",)


# The wait stands aside from the Warehouse-wide lock


def test_each_busy_poll_happens_inside_one_step_aside_and_none_while_held():
    sync = RecordingSync(heavy={"orders": BIG})
    slot = RecordingHeavyReadSlot(busy_polls=3, events=sync.events)

    planned(heavy_slot=slot_access(slot, events=sync.events))(sync)

    held = sync.events[sync.events.index(("slot", "enter")) :]
    waiting = sync.events[: sync.events.index(("slot", "enter"))]
    assert waiting[-9:] == [("step aside", ""), ("slot", "poll"), ("step back", "")] * 3
    assert ("step aside", "") not in held


def test_the_wait_prints_one_waiting_line_naming_the_step_and_its_heavy_tables():
    notice = NoticeRecorder()
    slot = RecordingHeavyReadSlot(busy_polls=2)

    planned(heavy_slot=slot_access(slot, notice=notice))(RecordingSync(heavy={"orders": BIG}))

    assert notice.lines == [
        "Step orders: waiting for the Heavy Read Slot to read orders; another heavy read "
        "holds it (waits up to 2 hours)"
    ]
    assert slot.waits == [HEAVY_SLOT_WAIT]


# A wait that runs out


def test_a_wait_that_runs_out_fails_the_step_and_is_never_retried():
    sync = RecordingSync(heavy=BOTH_ORDERS_TABLES_BIG)
    slot = RecordingHeavyReadSlot(gives_up=True)

    report = run_step(planned(heavy_slot=slot_access(slot)), sync)

    assert report.status is StepStatus.FAILED
    assert report.error == (
        "Step orders: gave up waiting for the Heavy Read Slot to read orders, order_items "
        "after 2 hours; another heavy read held it the whole time"
    )
    assert report.retryable is False
    assert ("preflight", "orders") not in sync.events


def test_a_wait_of_zero_says_the_slot_is_busy_and_to_try_again_later():
    slot = RecordingHeavyReadSlot(gives_up=True)

    with pytest.raises(HeavyReadSlotUnavailable) as raised:
        planned(heavy_slot=slot_access(slot, wait=0))(RecordingSync(heavy={"orders": BIG}))

    assert str(raised.value) == (
        "Step orders: the Server's Heavy Read Slot is busy with another heavy read, "
        "so orders was not read; try again later"
    )
    assert raised.value.tables == ("orders",)
    assert slot.waits == [0]


def test_the_slot_error_is_a_step_error_the_server_does_not_retry():
    assert issubclass(HeavyReadSlotUnavailable, StepError)
    assert HeavyReadSlotUnavailable not in RETRYABLE_ERRORS


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (7200, "2 hours"),
        (3600, "1 hour"),
        (1800, "30 minutes"),
        (90, "90 seconds"),
        (5, "5 seconds"),
    ],
)
def test_the_wait_is_written_in_the_largest_whole_unit(seconds, text):
    assert wait_text(seconds) == text


# Threaded from the run context


def test_a_run_hands_the_slot_the_opened_warehouses_step_aside():
    warehouse = FakeEnvironmentWarehouse(sync=RecordingSync(heavy={"customers": BIG}))
    slot = RecordingHeavyReadSlot(events=warehouse.locks.events)
    context = run_context(warehouse, heavy_slot=slot, heavy_slot_timeout=600)

    assert run_and_record(context, "shop", "dev").succeeded
    [step_aside] = slot.step_asides
    with step_aside():
        pass

    assert slot.waits == [600]
    assert warehouse.locks.events == [
        ("enter", "dev"),
        ("slot", "enter"),
        ("slot", "exit"),
        ("exit", "dev"),
        ("step aside",),
        ("step back",),
    ]


def test_a_waiting_run_stands_aside_from_its_warehouse_once_per_busy_poll():
    warehouse = FakeEnvironmentWarehouse(sync=RecordingSync(heavy={"customers": BIG}))
    slot = RecordingHeavyReadSlot(busy_polls=3, events=warehouse.locks.events)
    notice = NoticeRecorder()

    result = run_and_record(run_context(warehouse, heavy_slot=slot, notice=notice), "shop", "dev")

    assert result.succeeded
    poll = [("step aside",), ("slot", "poll"), ("step back",)]
    assert warehouse.locks.events == [
        ("enter", "dev"),
        *poll * 3,
        ("slot", "enter"),
        ("slot", "exit"),
        ("exit", "dev"),
    ]
    assert len(notice.lines) == 1 and "waiting for the Heavy Read Slot" in notice.lines[0]


def test_a_light_run_never_stands_aside_from_its_warehouse():
    warehouse = FakeEnvironmentWarehouse()
    slot = RecordingHeavyReadSlot(busy_polls=3, events=warehouse.locks.events)

    assert run_and_record(run_context(warehouse, heavy_slot=slot), "shop", "dev").succeeded

    assert warehouse.locks.events == [("enter", "dev"), ("exit", "dev")]


def test_a_timed_out_slot_fails_only_its_step_through_run_and_record():
    warehouse = FakeEnvironmentWarehouse(sync=RecordingSync(heavy={"orders": BIG}))
    slot = RecordingHeavyReadSlot(gives_up=True)

    result = run_and_record(run_context(warehouse, heavy_slot=slot), "shop", "dev")

    assert [step.status for step in result.steps] == [
        StepStatus.PASSED,
        StepStatus.FAILED,
        StepStatus.SKIPPED,
    ]
    assert "2 hours" in result.steps[1].error and not result.retryable


# Staged loads: Checks first, then the Swap


@dataclass
class OrderedSnapshotStore(FakeSnapshotStore):
    """Writes each snapshot save into the Sync's events, so its order against swap shows."""

    events: list[tuple[str, str]] = field(default_factory=list)

    def save(self, warehouse, pipeline, source, table, shape, **options) -> None:
        self.events.append(("save_snapshot", table))
        super().save(warehouse, pipeline, source, table, shape, **options)


def staged_step(sync: RecordingSync, step_index: int = 0, **options: object):
    store = OrderedSnapshotStore(events=sync.events)
    return replace(planned(step_index, **options), snapshot_store=store), store


def load_events(sync: RecordingSync) -> list[tuple[str, str]]:
    return [event for event in sync.events if event[0] not in ("heavy_facts", "preflight")]


SMALL = HeavyFacts(rows=3, bytes=3)
SAMPLED_EMAIL = SampledPiiCount("customers", "email", "email", 3, 3, False)
FIRST_CUSTOMERS = {("shop", "shop", "customers"): TableShape(TABLE_TYPES["customers"])}


def test_the_staged_tables_are_the_heavy_full_refresh_ones():
    assert HeavyReads(steps()[1], BOTH_ORDERS_TABLES_BIG).staged_tables == {"order_items"}
    assert HeavyReads(steps()[1], {"orders": BIG, "order_items": SMALL}).staged_tables == (
        frozenset()
    )
    assert HeavyReads(steps()[0], {"customers": SMALL}).staged_tables == frozenset()
    assert HeavyReads(steps()[2], {}).staged_tables == {"products"}


def test_the_staged_tables_are_judged_again_after_a_pii_reload():
    backfilled = HeavyFacts(rows=2_000_000, bytes=1, cursor_indexed=True, cursor_match_rows=5)
    heavy = HeavyReads(steps()[0], {"customers": backfilled}, backfill_table="customers")
    assert heavy.staged_tables == frozenset()

    heavy.rejudge_reloads({"customers": ReadKind.RELOAD_PII_TIGHTENING})

    assert heavy.staged_tables == {"customers"}


def test_heavy_incremental_first_runs_are_read_in_batches_but_not_staged():
    heavy = HeavyReads(steps()[1], BOTH_ORDERS_TABLES_BIG)

    assert heavy.batched_tables == {"orders", "order_items"}
    assert heavy.staged_tables == {"order_items"}
    assert HeavyReads(steps()[1], {"orders": SMALL, "order_items": SMALL}).batched_tables == (
        frozenset()
    )


def test_a_cursor_run_is_never_read_in_batches():
    cursor_run = replace(BIG, saved_cursor=True)

    assert HeavyReads(steps()[1], {"orders": cursor_run, "order_items": SMALL}).batched_tables == (
        frozenset()
    )


def test_preflight_is_told_the_batched_tables():
    sync = RecordingSync(heavy={"customers": BIG})

    planned(0)(sync)

    assert sync.batched == [{"customers"}]


def test_a_reloaded_incremental_table_never_loads_through_a_staging_copy():
    heavy = HeavyReads(steps()[1], {"orders": BIG, "order_items": SMALL})

    heavy.rejudge_reloads({"orders": ReadKind.RELOAD_PII_CLEANUP})

    assert heavy.staged_tables == frozenset()


def test_a_heavy_table_is_swapped_after_every_check_and_before_its_snapshot_is_saved():
    sync = RecordingSync(heavy={"customers": BIG})
    step, store = staged_step(sync)

    step(sync)

    assert load_events(sync) == [
        ("sync", "customers"),
        ("swap", "customers"),
        ("save_snapshot", "customers"),
    ]
    assert sync.staged == [("sync", {"customers"}), ("swap", {"customers"})]
    assert store.saves == [("shop", "shop", "customers")]


def test_a_failed_declared_check_discards_the_staging_copy_and_keeps_the_snapshot():
    sync = RecordingSync(
        heavy={"customers": BIG},
        load_facts={"customers": healthy_load(duplicate_keys=2)},
        sampled_pii=(SAMPLED_EMAIL,),
    )
    step, store = staged_step(sync)

    with pytest.raises(CheckFailedError) as raised:
        step(sync)

    assert load_events(sync) == [("sync", "customers"), ("discard", "customers")]
    assert sync.staged[-1] == ("discard", {"customers"})
    assert store.saves == [] and store.shapes == {}
    assert type(raised.value) is CheckFailedError
    assert "key_unique failed" in str(raised.value)
    assert any("customers.email" in note for note in raised.value.notes)
    assert raised.value.notes[0] == BIG_CUSTOMERS


def test_a_failed_volume_check_discards_the_staging_copy_too():
    sync = RecordingSync(heavy={"customers": BIG}, load_facts={"customers": healthy_load(5000)})
    baseline = FakeLoadBaselineReader({"customers": [20, 20, 20, 20, 20]})
    step, store = staged_step(sync, load_baseline=baseline)

    with pytest.raises(CheckFailedError) as raised:
        step(sync)

    assert "spike: 5000 rows loaded" in str(raised.value)
    assert load_events(sync) == [("sync", "customers"), ("discard", "customers")]
    assert store.saves == []


def test_a_failed_load_discards_whatever_reached_the_staging_copy():
    sync = RecordingSync(
        heavy={"customers": BIG}, fail_sync_of={"customers": RuntimeError("connection reset")}
    )
    step, store = staged_step(sync)

    with pytest.raises(SyncFailedError, match="connection reset"):
        step(sync)

    assert load_events(sync) == [("sync", "customers"), ("discard", "customers")]
    assert store.saves == []


def test_a_failed_swap_discards_the_staging_copy_and_saves_no_snapshot():
    sync = RecordingSync(heavy={"customers": BIG}, fail_swap=RuntimeError("lock timeout"))
    step, store = staged_step(sync)

    with pytest.raises(SyncFailedError, match="lock timeout"):
        step(sync)

    assert load_events(sync) == [
        ("sync", "customers"),
        ("swap", "customers"),
        ("discard", "customers"),
    ]
    assert store.saves == []


def test_a_failing_discard_never_hides_the_steps_own_error():
    sync = RecordingSync(
        heavy={"customers": BIG},
        load_facts={"customers": healthy_load(duplicate_keys=2)},
        fail_discard=RuntimeError("schema heavy_shop is locked"),
    )
    step, _ = staged_step(sync)

    with pytest.raises(CheckFailedError) as raised:
        step(sync)

    assert "key_unique failed" in str(raised.value)
    assert ("discard", "customers") in sync.events


def test_a_breaking_change_stops_before_anything_is_staged():
    sync = RecordingSync(heavy={"customers": BIG})
    step, store = staged_step(sync)
    widened = {**TABLE_TYPES["customers"], "phone": "text"}
    store.shapes[("shop", "shop", "customers")] = TableShape(widened)

    with pytest.raises(BreakingChangeError):
        step(sync)

    assert load_events(sync) == []
    assert store.saves == []
    assert store.shapes[("shop", "shop", "customers")] == TableShape(widened)


def test_a_light_step_makes_no_swap_or_discard_call():
    sync = RecordingSync()
    step, store = staged_step(sync)

    step(sync)

    assert load_events(sync) == [("sync", "customers"), ("save_snapshot", "customers")]
    assert sync.staged == [("sync", frozenset())]
    assert store.shapes == FIRST_CUSTOMERS


def test_a_failing_light_step_makes_no_discard_call():
    sync = RecordingSync(load_facts={"customers": healthy_load(duplicate_keys=2)})
    step, _ = staged_step(sync)

    with pytest.raises(CheckFailedError):
        step(sync)

    assert load_events(sync) == [("sync", "customers")]


def test_only_the_heavy_full_refresh_table_of_a_mixed_step_is_swapped():
    sync = RecordingSync(heavy={"order_items": BIG})
    step, _ = staged_step(sync, 1)

    step(sync)

    assert load_events(sync) == [
        ("sync", "orders"),
        ("swap", "orders"),
        ("save_snapshot", "orders"),
        ("save_snapshot", "order_items"),
    ]
    assert sync.staged == [("sync", {"order_items"}), ("swap", {"order_items"})]
