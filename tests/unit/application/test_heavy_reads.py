from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace

import pytest
from fakes import (
    ENV,
    PIPELINE,
    SETTINGS,
    TABLE_TYPES,
    FakeEnvironmentWarehouse,
    FakeFreeSpace,
    FakeLoadBaselineReader,
    FakeLoadHistory,
    FakeSnapshotStore,
    FakeTelemetry,
    FixedClock,
    RecordingHeavyReadSlot,
    RecordingSync,
    facts_with_types,
    healthy_load,
    with_approval,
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
    ResolvedDuckDb,
    SourceUnreachable,
    StepStatus,
)
from adops.application.run_lifecycle import run_and_record
from adops.application.run_pipeline import (
    RETRYABLE_ERRORS,
    BreakingChangeError,
    CheckFailedError,
    HeavyReadSlotUnavailable,
    HeavyReadStopError,
    PlannedStep,
    StepError,
    SyncFailedError,
    run_pipeline,
    run_step,
)
from adops.domain.heavy_read import HeavyFacts, HeavyLimit, HeavyOutcome, ReadKind, judge_heavy_read
from adops.domain.loader import load_pipeline
from adops.domain.pii import EnvironmentKind, SampledPiiCount
from adops.domain.pipeline import SyncStep
from adops.domain.schema_snapshot import TableShape
from adops.interface.mcp_server import run_reply
from adops.interface.run_command import result_lines

STAGE_KIND = EnvironmentKind.STAGE
STAGE_BLOCK = SETTINGS.split("  dev:\n")[1].split("  prod:\n")[0]
STAGE_SETTINGS = SETTINGS.replace("  prod:\n", "  stage:\n" + STAGE_BLOCK + "  prod:\n")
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
SWITCHED = HeavyFacts(warehouse_switched=True)
SWITCHED_CURSOR = HeavyFacts(saved_cursor=True, warehouse_switched=True)
SWITCHED_BIG = replace(BIG, warehouse_switched=True)
SWITCH_CAUSE = " (reloaded whole because the Warehouse changed)"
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


def run(
    sync: RecordingSync,
    pipeline: str = PIPELINE,
    settings: str = STAGE_SETTINGS,
    environment: str = "stage",
    env: Mapping[str, str] = ENV,
    **options,
):
    return run_pipeline(
        pipeline, settings, environment, env, sync, FakeSnapshotStore(), FixedClock(), **options
    )


def judged(step_index: int, facts: Mapping[str, HeavyFacts], **options) -> HeavyReads:
    return HeavyReads(steps()[step_index], facts, STAGE_KIND, **options)


def planned(
    step_index: int = 1, step: SyncStep | None = None, environment: str = "stage", **options: object
) -> PlannedStep:
    return PlannedStep(
        step or steps()[step_index],
        ResolvedConnection("h", 1, "d", "u", "p"),
        ResolvedConnection("h", 1, "d", "u", "w"),
        "shop",
        FakeSnapshotStore(),
        FixedClock(),
        environment,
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
        ("customers", SWITCHED_BIG, None, None, ReadKind.RELOAD_WAREHOUSE_SWITCH),
        ("orders", SWITCHED, None, None, ReadKind.RELOAD_WAREHOUSE_SWITCH),
        ("orders", SWITCHED_CURSOR, None, None, ReadKind.INCREMENTAL_CURSOR),
        ("orders", SWITCHED, None, "orders", ReadKind.BACKFILL),
        ("customers", SWITCHED_BIG, None, "customers", ReadKind.BACKFILL),
        ("orders", SWITCHED, None, "order_items", ReadKind.RELOAD_WAREHOUSE_SWITCH),
        (
            "customers",
            SWITCHED_BIG,
            ReadKind.RELOAD_PII_CLEANUP,
            None,
            ReadKind.RELOAD_PII_CLEANUP,
        ),
        (
            "orders",
            SWITCHED,
            ReadKind.RELOAD_REDACTION_CHANGE,
            None,
            ReadKind.RELOAD_REDACTION_CHANGE,
        ),
        ("orders", SWITCHED, ReadKind.RELOAD_KEY_RETYPE, "orders", ReadKind.RELOAD_KEY_RETYPE),
    ],
    ids=[
        "full-refresh",
        "incremental-first-run",
        "incremental-cursor",
        "backfill",
        "other-table-backfilled",
        "reload-wins-over-backfill",
        "reload-of-full-refresh",
        "switched-full-refresh",
        "switched-incremental-no-saved-cursor",
        "switched-incremental-saved-cursor",
        "switched-backfill",
        "switched-full-refresh-backfill",
        "switched-other-table-backfilled",
        "pii-cleanup-wins-over-switch",
        "redaction-wins-over-switch",
        "key-retype-wins-over-switch-and-backfill",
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


def test_a_key_retype_is_its_own_cause_and_never_drops_a_table_twice():
    orders = steps()[1]

    assert reload_causes(orders, (), (), (), ("orders",)) == {
        "orders": ReadKind.RELOAD_KEY_RETYPE
    }
    causes = reload_causes(orders, (), ("orders",), (), ("orders", "order_items"))
    assert list(causes.items()) == [
        ("orders", ReadKind.RELOAD_PII_TIGHTENING),
        ("order_items", ReadKind.RELOAD_KEY_RETYPE),
    ]


# Notes


def test_light_and_approved_tables_have_no_note():
    approved = load_pipeline(APPROVED_ITEMS).steps[1].tables[1]  # type: ignore[union-attr]

    assert (
        heavy_notes(
            table("customers"), HeavyFacts(rows=3, bytes=3), ReadKind.FULL_REFRESH, STAGE_KIND
        )
        == ()
    )
    assert (
        heavy_notes(
            approved, HeavyFacts(rows=2_000_000, bytes=1), ReadKind.FULL_REFRESH, STAGE_KIND
        )
        == ()
    )


def test_an_unindexed_cursor_is_noted_only_for_incremental_reads():
    unindexed = HeavyFacts(rows=3, bytes=3, cursor_indexed=False)

    assert heavy_notes(table("orders"), unindexed, ReadKind.INCREMENTAL_FIRST_RUN, STAGE_KIND) == (
        UNINDEXED_ORDERS,
    )
    assert heavy_notes(table("orders"), unindexed, ReadKind.RELOAD_PII_CLEANUP, STAGE_KIND) == ()


def test_the_project_limit_decides_what_is_heavy():
    small = HeavyLimit(rows=2)

    [note] = heavy_notes(
        table("customers"), HeavyFacts(rows=3, bytes=3), ReadKind.FULL_REFRESH, STAGE_KIND, small
    )

    assert note.startswith("customers: heavy read of 3 rows, 3 bytes (limit 2 rows or 1.0 GB)")


def test_a_reloaded_table_is_judged_again_with_its_cause():
    heavy = judged(0, {"customers": BIG})
    assert heavy.notes == (BIG_CUSTOMERS,)

    heavy.rejudge_reloads({"customers": ReadKind.RELOAD_PII_TIGHTENING, "other": ReadKind.BACKFILL})

    assert heavy.notes == (BIG_CUSTOMERS + " (reloaded whole because a pii setting got stricter)",)


def test_a_switched_table_names_the_warehouse_change_until_an_explicit_cause_replaces_it():
    heavy = judged(0, {"customers": SWITCHED_BIG})
    assert heavy.notes == (BIG_CUSTOMERS + SWITCH_CAUSE,)
    assert [read.verdict.kind for read in heavy.unapproved] == [ReadKind.RELOAD_WAREHOUSE_SWITCH]

    heavy.rejudge_reloads({"customers": ReadKind.RELOAD_KEY_RETYPE})

    assert [read.verdict.kind for read in heavy.unapproved] == [ReadKind.RELOAD_KEY_RETYPE]
    assert heavy.notes == (
        BIG_CUSTOMERS + " (reloaded whole because its primary key was retyped)",
    )


def test_a_switched_incremental_table_keeps_its_cursor_index_note():
    unindexed = HeavyFacts(rows=3, bytes=3, cursor_indexed=False, warehouse_switched=True)
    switch = ReadKind.RELOAD_WAREHOUSE_SWITCH

    assert heavy_notes(table("orders"), unindexed, switch, STAGE_KIND) == (UNINDEXED_ORDERS,)
    assert heavy_notes(table("order_items"), unindexed, switch, STAGE_KIND) == ()
    assert judged(1, {"orders": unindexed, "order_items": unindexed}).notes == (UNINDEXED_ORDERS,)
    indexed = replace(unindexed, cursor_indexed=True)
    assert heavy_notes(table("orders"), indexed, switch, STAGE_KIND) == ()


def test_a_switched_community_table_stays_not_judged():
    community = HeavyFacts(not_judged=True, warehouse_switched=True)
    heavy = judged(0, {"customers": community})

    kind = read_kind_for(table("customers"), community)
    assert judge_heavy_read(community, kind, None).outcome is HeavyOutcome.NOT_JUDGED
    assert heavy.notes == () and heavy.unapproved == () and heavy.refused == ()
    assert not heavy.needs_slot and heavy.staged_tables == frozenset()


def test_a_table_the_adapter_did_not_report_counts_as_unmeasured():
    assert judged(2, {}).notes == (UNKNOWN_PRODUCTS,)


# Facts come first and never fail the Step


def test_facts_for_every_table_are_asked_before_preflight_and_sync():
    sync = RecordingSync()

    planned()(sync)

    assert sync.events == [
        ("heavy_facts", "orders"),
        ("heavy_facts", "order_items"),
        ("preflight", "orders"),
        ("sync", "orders"),
        ("swap", "orders"),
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


# Stage and prod keep running with their notes


@pytest.mark.parametrize("environment", ["stage", "prod"])
def test_every_heavy_outcome_warns_and_the_run_still_passes_like_a_light_one(environment):
    options = {"settings": STAGE_SETTINGS}
    if environment == "prod":
        options = {"settings": PROD_SETTINGS, "env": {**ENV, "PROD_WAREHOUSE_PASSWORD": "w"}}
    light = run(RecordingSync(), APPROVED_ITEMS, environment=environment, **options)
    heavy_sync = RecordingSync(heavy=EVERY_OUTCOME)
    heavy = run(heavy_sync, APPROVED_ITEMS, environment=environment, **options)

    assert heavy.succeeded and heavy.retryable == light.retryable
    for plain, warned in zip(light.steps, heavy.steps, strict=True):
        assert warned.status is plain.status is StepStatus.PASSED
        assert warned.checks == plain.checks
        assert warned.rows_loaded == plain.rows_loaded
    assert {s.name: s.notes for s in heavy.steps if s.notes} == EVERY_OUTCOME_NOTES
    assert load_events(heavy_sync) == [
        (event, step) for step in ("customers", "orders", "products") for event in ("sync", "swap")
    ]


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
    result = run(RecordingSync(), settings="heavy_limit: {rows: 2}\n" + STAGE_SETTINGS)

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
    heavy = judged(1, {"order_items": BIG, "orders": BIG})
    assert heavy.slot_tables == ("orders", "order_items")

    light_orders = {"orders": HeavyFacts(rows=3, bytes=3, cursor_indexed=True), "order_items": BIG}
    assert judged(1, light_orders).slot_tables == ("order_items",)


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


def approving(table: str) -> FakeProjectSource:
    return FakeProjectSource(pipelines={"shop": with_approval(PIPELINE, table)})


def test_a_run_hands_the_slot_the_opened_warehouses_step_aside():
    warehouse = FakeEnvironmentWarehouse(sync=RecordingSync(heavy={"customers": BIG}))
    slot = RecordingHeavyReadSlot(events=warehouse.locks.events)
    context = run_context(
        warehouse, source=approving("customers"), heavy_slot=slot, heavy_slot_timeout=600
    )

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

    context = run_context(warehouse, source=approving("customers"), heavy_slot=slot, notice=notice)
    result = run_and_record(context, "shop", "dev")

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

    context = run_context(warehouse, source=approving("orders"), heavy_slot=slot)
    result = run_and_record(context, "shop", "dev")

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


def test_the_staged_tables_are_the_full_refresh_ones_light_or_heavy():
    assert judged(1, BOTH_ORDERS_TABLES_BIG).staged_tables == {"order_items"}
    assert judged(1, {"orders": BIG, "order_items": SMALL}).staged_tables == {"order_items"}
    assert judged(0, {"customers": SMALL}).staged_tables == {"customers"}
    assert judged(2, {}).staged_tables == {"products"}


@pytest.mark.parametrize(
    ("name", "step_index", "facts", "backfill"),
    [
        ("customers", 0, replace(SMALL, not_judged=True), None),
        ("orders", 1, SMALL, None),
        ("orders", 1, replace(SMALL, warehouse_switched=True), None),
        (
            "orders",
            1,
            replace(SMALL, cursor_indexed=True, saved_cursor=True, cursor_match_rows=1),
            None,
        ),
        ("orders", 1, replace(SMALL, saved_cursor=True), "orders"),
        ("customers", 0, SMALL, "customers"),
    ],
    ids=[
        "community",
        "incremental-first-run",
        "incremental-after-a-switch",
        "cursor-run",
        "backfill",
        "full-refresh-backfill",
    ],
)
def test_a_small_table_that_is_not_a_plain_full_refresh_is_not_staged(
    name, step_index, facts, backfill
):
    heavy = judged(step_index, {name: facts}, backfill_table=backfill)

    assert name not in heavy.staged_tables


@pytest.mark.parametrize(
    ("facts", "heavy_too"),
    [
        ({"orders": SMALL, "order_items": SMALL}, False),
        ({"orders": BIG, "order_items": SMALL}, False),
        ({"orders": SMALL, "order_items": BIG}, True),
        ({"orders": SMALL, "order_items": UNMEASURED}, True),
    ],
    ids=["all-light", "heavy-incremental", "heavy", "size-unknown"],
)
def test_a_step_stages_a_heavy_table_only_when_a_full_refresh_one_is_heavy(facts, heavy_too):
    heavy = judged(1, facts)

    assert heavy.staged_tables == {"order_items"}
    assert heavy.stages_a_heavy_table is heavy_too


def test_a_light_table_after_a_warehouse_switch_is_staged_until_a_pii_reload_drops_it():
    heavy = judged(0, {"customers": replace(SMALL, warehouse_switched=True)})
    assert heavy.staged_tables == {"customers"}

    heavy.rejudge_reloads({"customers": ReadKind.RELOAD_PII_TIGHTENING})

    assert heavy.staged_tables == frozenset()


def test_the_staged_tables_are_judged_again_after_a_pii_reload():
    backfilled = HeavyFacts(rows=2_000_000, bytes=1, cursor_indexed=True, cursor_match_rows=5)
    heavy = judged(0, {"customers": backfilled}, backfill_table="customers")
    assert heavy.staged_tables == frozenset()

    heavy.rejudge_reloads({"customers": ReadKind.RELOAD_PII_TIGHTENING})

    assert heavy.staged_tables == {"customers"}


def test_heavy_incremental_first_runs_are_read_in_batches_but_not_staged():
    heavy = judged(1, BOTH_ORDERS_TABLES_BIG)

    assert heavy.batched_tables == {"orders", "order_items"}
    assert heavy.staged_tables == {"order_items"}
    assert judged(1, {"orders": SMALL, "order_items": SMALL}).batched_tables == (frozenset())


def test_a_switch_keeps_the_staging_copy_and_batches_an_unswitched_step_gets():
    switched = {"orders": SWITCHED_BIG, "order_items": SWITCHED_BIG}
    heavy = judged(1, switched)

    assert heavy.staged_tables == {"order_items"}
    assert heavy.batched_tables == {"orders", "order_items"}
    assert heavy.batched_tables == judged(1, BOTH_ORDERS_TABLES_BIG).batched_tables
    assert [read.verdict.kind for read in heavy.unapproved] == [
        ReadKind.RELOAD_WAREHOUSE_SWITCH,
        ReadKind.RELOAD_WAREHOUSE_SWITCH,
    ]


def test_a_cursor_run_is_never_read_in_batches():
    cursor_run = replace(BIG, saved_cursor=True)

    assert judged(1, {"orders": cursor_run, "order_items": SMALL}).batched_tables == (frozenset())


def test_preflight_is_told_the_batched_tables():
    sync = RecordingSync(heavy={"customers": BIG})

    planned(0)(sync)

    assert sync.batched == [{"customers"}]


def test_a_reloaded_incremental_table_never_loads_through_a_staging_copy():
    heavy = judged(1, {"orders": BIG, "order_items": SMALL})

    heavy.rejudge_reloads({"orders": ReadKind.RELOAD_PII_CLEANUP})

    assert heavy.staged_tables == {"order_items"}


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


def test_a_light_table_is_swapped_after_every_check_and_before_its_snapshot_is_saved():
    sync = RecordingSync()
    step, store = staged_step(sync)

    step(sync)

    assert load_events(sync) == [
        ("sync", "customers"),
        ("swap", "customers"),
        ("save_snapshot", "customers"),
    ]
    assert sync.staged == [("sync", {"customers"}), ("swap", {"customers"})]
    assert store.shapes == FIRST_CUSTOMERS


def test_a_failing_light_step_discards_its_staging_copy_and_keeps_the_snapshot():
    sync = RecordingSync(load_facts={"customers": healthy_load(duplicate_keys=2)})
    step, store = staged_step(sync)

    with pytest.raises(CheckFailedError):
        step(sync)

    assert load_events(sync) == [("sync", "customers"), ("discard", "customers")]
    assert sync.staged[-1] == ("discard", {"customers"})
    assert store.saves == []


INCREMENTAL_ONLY = SyncStep.model_validate(
    {
        "name": "orders",
        "source": "shop",
        "tables": [
            {
                "name": "orders",
                "mode": "incremental",
                "primary_key": "id",
                "cursor": "updated_at",
            }
        ],
    }
)


def test_a_light_step_with_only_incremental_tables_makes_no_swap_call():
    sync = RecordingSync()
    step, _ = staged_step(sync, step=INCREMENTAL_ONLY)

    step(sync)

    assert load_events(sync) == [("sync", "orders"), ("save_snapshot", "orders")]
    assert sync.staged == [("sync", frozenset())]


def test_a_failing_light_step_with_only_incremental_tables_makes_no_discard_call():
    sync = RecordingSync(load_facts={"orders": healthy_load(duplicate_keys=2)})
    step, _ = staged_step(sync, step=INCREMENTAL_ONLY)

    with pytest.raises(CheckFailedError):
        step(sync)

    assert load_events(sync) == [("sync", "orders")]


BOTH_FULL_REFRESH = PIPELINE.replace("        mode: incremental\n", "        mode: full_refresh\n")


def test_a_step_of_light_tables_is_swapped_once_with_no_heavy_treatment():
    both: SyncStep = load_pipeline(BOTH_FULL_REFRESH).steps[1]  # type: ignore[assignment]
    sync = RecordingSync(heavy={"orders": SMALL, "order_items": SMALL})
    slot = RecordingHeavyReadSlot(events=sync.events)
    reports: list[object] = []
    step, _ = staged_step(
        sync,
        step=both,
        environment="dev",
        heavy_slot=slot_access(slot),
        on_unapproved_reads=lambda *report: reports.append(report),
    )

    outcome = step(sync)

    assert load_events(sync) == [
        ("sync", "orders"),
        ("swap", "orders"),
        ("save_snapshot", "orders"),
        ("save_snapshot", "order_items"),
    ]
    both_tables = {"orders", "order_items"}
    assert sync.staged == [("sync", both_tables), ("swap", both_tables)]
    assert sync.batched == [frozenset()]
    assert slot.waits == [] and reports == []
    assert outcome.notes == ()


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


# Outside stage and prod an unapproved or stale Heavy Read stops the Step


OUTSIDE_STAGE_AND_PROD = pytest.mark.parametrize(
    ("environment", "is_branch"),
    [("dev", False), ("stage", True), ("br_feat", True), ("qa", False), ("staging", False)],
    ids=["dev", "branch-on-stage-settings", "branch", "qa", "staging"],
)
REFUSED_START = (
    "Step {step}: Heavy Read refused. Once a person agrees to the read, put the heavy: line shown "
    "on the table in its Pipeline:\n"
)
REFUSED_BIG = (
    "  {table}: 2,000,000 rows and 3.4 GB, " + LIMIT_TEXT + "; it has no Heavy Approval; "
    "add: heavy: {{reason: <why it may be read whole>, approved_at_size: 2000000 rows}}"
)


def refused(sync: RecordingSync, **options: object):
    """Runs a refused Step with every collaborator a heavy read would otherwise touch."""
    slot = RecordingHeavyReadSlot(events=sync.events)
    free_space = FakeFreeSpace([10**15])
    step = planned(heavy_slot=slot_access(slot), free_space=free_space, **options)  # type: ignore[arg-type]
    step = replace(step, warehouse=ResolvedDuckDb("warehouse.duckdb"))

    report = run_step(step, sync)

    assert slot.events is sync.events and slot.waits == [] and free_space.asked == []
    assert step.snapshot_store.saves == []
    return report


@OUTSIDE_STAGE_AND_PROD
@pytest.mark.parametrize(
    "pipeline", [PIPELINE, with_approval(PIPELINE, "customers", size="5 rows")]
)
def test_an_unapproved_or_stale_read_stops_before_anything_is_touched(
    environment, is_branch, pipeline
):
    sync = RecordingSync(heavy={"customers": BIG})
    customers = load_pipeline(pipeline).steps[0]

    report = refused(sync, step=customers, environment=environment, is_branch=is_branch)

    assert report.status is StepStatus.FAILED
    assert (report.error or "").startswith(REFUSED_START.format(step="customers"))
    assert sync.events == [("heavy_facts", "customers")]
    assert sync.calls == []


def test_the_stop_is_a_plain_step_failure_with_the_full_text_and_no_retry():
    sync = RecordingSync(heavy={"customers": BIG})

    with pytest.raises(HeavyReadStopError) as raised:
        planned(0, environment="dev")(sync)
    report = run_step(planned(0, environment="dev"), sync)

    assert raised.value.tables == ("customers",)
    assert not isinstance(raised.value, CheckFailedError)
    assert HeavyReadStopError not in RETRYABLE_ERRORS
    assert report.status is StepStatus.FAILED and report.retryable is False
    assert report.error == (
        REFUSED_START.format(step="customers") + REFUSED_BIG.format(table="customers")
    )


def test_one_message_names_every_refused_table_in_step_order_and_no_other():
    approval = {"reason": "nightly full copy", "approved_at_size": "2M rows"}
    outgrown = {**approval, "approved_at_size": "10k rows"}
    full_refresh = {"mode": "full_refresh", "primary_key": "id"}
    mixed = SyncStep.model_validate(
        {
            "name": "mixed",
            "source": "shop",
            "tables": [
                {"name": "light", **full_refresh},
                {"name": "stale", **full_refresh, "heavy": outgrown},
                {"name": "approved", **full_refresh, "heavy": approval},
                {**full_refresh, "name": "rewound", "mode": "incremental", "cursor": "updated_at"},
            ],
        }
    )
    sync = RecordingSync(
        heavy={"light": SMALL, "stale": BIG, "approved": BIG, "rewound": BIG},
    )

    report = refused(sync, step=mixed, environment="dev", heavy_backfill_table="rewound")

    start, stale, rewound = (report.error or "").split("\n")
    assert start + "\n" == REFUSED_START.format(step="mixed")
    assert stale.startswith("  stale: 2,000,000 rows") and "Stale Approval" in stale
    assert rewound.startswith("  rewound: 2,000,000 rows") and "no Heavy Approval" in rewound
    assert "(a backfill reads it again from the backfill start)" in rewound
    assert sync.events == [("heavy_facts", table.name) for table in mixed.tables]


def test_one_refused_table_stops_its_approved_neighbour_and_every_later_step():
    sync = RecordingSync(heavy=BOTH_ORDERS_TABLES_BIG)

    result = run(sync, with_approval(PIPELINE, "orders"), SETTINGS, "dev")

    assert [step.status for step in result.steps] == [
        StepStatus.PASSED,
        StepStatus.FAILED,
        StepStatus.SKIPPED,
    ]
    assert result.steps[1].error == (
        REFUSED_START.format(step="orders") + REFUSED_BIG.format(table="order_items")
    )
    assert load_events(sync) == [("sync", "customers"), ("swap", "customers")]
    assert not result.succeeded and not result.retryable


@OUTSIDE_STAGE_AND_PROD
def test_approved_heavy_reads_run_everywhere(environment, is_branch):
    sync = RecordingSync(heavy=BOTH_ORDERS_TABLES_BIG)
    orders = load_pipeline(with_approval(PIPELINE, "orders", "order_items")).steps[1]

    outcome = planned(step=orders, environment=environment, is_branch=is_branch)(sync)  # type: ignore[arg-type]

    assert load_events(sync) == [("sync", "orders"), ("swap", "orders")]
    assert outcome.notes == ()


@OUTSIDE_STAGE_AND_PROD
def test_the_other_heavy_outcomes_and_a_missing_cursor_index_stay_notes(environment, is_branch):
    orders, products = EVERY_OUTCOME["orders"], EVERY_OUTCOME["products"]
    sync = RecordingSync(heavy={"orders": orders, "products": products})
    options = {"environment": environment, "is_branch": is_branch}

    assert planned(1, **options)(sync).notes == EVERY_OUTCOME_NOTES["orders"][:2]
    assert planned(2, **options)(sync).notes == (UNKNOWN_PRODUCTS,)


def test_the_unapproved_reads_can_be_read_where_nothing_is_refused():
    stale_items = load_pipeline(APPROVED_ITEMS).steps[1]
    facts = {"orders": BIG, "order_items": EVERY_OUTCOME["order_items"]}
    in_stage = HeavyReads(stale_items, facts, STAGE_KIND)  # type: ignore[arg-type]
    in_dev = HeavyReads(stale_items, facts, EnvironmentKind.DEV)  # type: ignore[arg-type]

    assert [(read.table, read.verdict.outcome) for read in in_stage.unapproved] == [
        ("orders", HeavyOutcome.UNAPPROVED),
        ("order_items", HeavyOutcome.STALE),
    ]
    assert in_stage.refused == ()
    assert in_dev.refused == in_dev.unapproved == in_stage.unapproved
    assert judged(1, {"orders": SMALL, "order_items": UNMEASURED}).unapproved == ()


# Stage and prod tell the caller before the read


@dataclass
class OrderedFreeSpace(FakeFreeSpace):
    """Writes each measurement into the Sync's events."""

    events: list = field(default_factory=list)

    def free_bytes(self, warehouse, environment):
        self.events.append(("free_space", environment))
        return super().free_bytes(warehouse, environment)


@dataclass
class ReadReports:
    """An on_unapproved_reads that marks each report in `events`."""

    events: list = field(default_factory=list)
    reports: list[tuple[str, str, str, list[str]]] = field(default_factory=list)

    def __call__(self, pipeline, environment, step, reads) -> None:
        self.events.append(("report", step))
        self.reports.append((pipeline, environment, step, [read.table for read in reads]))


def test_unapproved_reads_are_reported_before_the_disk_the_slot_and_the_source():
    sync = RecordingSync(heavy={"customers": BIG})
    reports = ReadReports(sync.events)
    step = planned(
        0,
        heavy_slot=slot_access(RecordingHeavyReadSlot(events=sync.events)),
        free_space=OrderedFreeSpace([10**15], events=sync.events),
        on_unapproved_reads=reports,
    )

    replace(step, warehouse=ResolvedDuckDb("warehouse.duckdb"))(sync)

    assert sync.events == [
        ("heavy_facts", "customers"),
        ("report", "customers"),
        ("free_space", "stage"),
        ("slot", "enter"),
        ("preflight", "customers"),
        ("sync", "customers"),
        ("swap", "customers"),
        ("slot", "exit"),
    ]
    assert reports.reports == [("shop", "stage", "customers", ["customers"])]


def test_unapproved_and_stale_tables_of_a_step_are_reported_together_and_no_others():
    reports = ReadReports()
    facts = {**EVERY_OUTCOME, "orders": BIG}

    run(RecordingSync(heavy=facts), APPROVED_ITEMS, on_unapproved_reads=reports)
    quiet = ReadReports()
    run(
        RecordingSync(heavy={**EVERY_OUTCOME, "customers": BIG, "order_items": BIG}),
        with_approval(PIPELINE, "customers", "order_items"),
        on_unapproved_reads=quiet,
    )

    assert reports.reports == [
        ("shop", "stage", "customers", ["customers"]),
        ("shop", "stage", "orders", ["orders", "order_items"]),
    ]
    assert quiet.reports == []


def test_a_refused_step_is_not_reported():
    reports = ReadReports()

    refused(
        RecordingSync(heavy={"customers": BIG}),
        step_index=0,
        environment="dev",
        on_unapproved_reads=reports,
    )

    assert reports.reports == []


def test_without_the_callback_a_stage_run_keeps_only_its_note():
    result = run(RecordingSync(heavy={"customers": BIG}))

    assert result.succeeded
    assert result.steps[0].notes == (BIG_CUSTOMERS, LIKELY_PII)


def test_a_table_heavy_only_as_a_reload_is_reported_once_before_its_drop():
    few_changed = replace(BIG, saved_cursor=True, cursor_match_rows=5)
    sync = reloading_sync({"orders": few_changed, "order_items": BIG})
    reports = ReadReports(sync.events)

    assert reloading_run(sync, reports).succeeded

    assert [event for event in sync.events if event[0] != "heavy_facts"] == [
        ("report", "orders"),
        ("preflight", "orders"),
        ("report", "orders"),
        ("drop_tables_for_reload", "orders"),
        ("preflight", "orders"),
        ("sync", "orders"),
        ("swap", "orders"),
    ]
    assert [tables for *_, tables in reports.reports] == [["order_items"], ["orders"]]


def test_a_reloaded_table_reported_at_the_start_is_not_reported_again():
    sync = reloading_sync({"orders": BIG})
    reports = ReadReports(sync.events)

    assert reloading_run(sync, reports).succeeded

    assert [tables for *_, tables in reports.reports] == [["orders"]]
    assert sync.reloaded == [("orders", ("orders",))]


NOTED_ORDERS = {**TABLE_TYPES["orders"], "note": "text"}
HASHED_NOTE = PIPELINE[: PIPELINE.index("  - name: products")].replace(
    "      - name: orders\n", "      - name: orders\n        pii: {note: hash}\n"
)


def reloading_sync(heavy: dict[str, HeavyFacts]) -> RecordingSync:
    return RecordingSync(source_facts={"orders": facts_with_types(NOTED_ORDERS)}, heavy=heavy)


def reloading_run(sync: RecordingSync, reports: ReadReports, pipeline: str = HASHED_NOTE):
    """Runs only the orders Step, whose note column was loaded raw and is hashed from now on."""
    key = ("shop", "shop", "orders")
    store = FakeSnapshotStore({key: TableShape(NOTED_ORDERS)})
    store.treatments[key] = {}
    return run_pipeline(
        pipeline,
        STAGE_SETTINGS,
        "stage",
        ENV,
        sync,
        store,
        FixedClock(),
        resume_from="orders",
        on_unapproved_reads=reports,
    )


def test_a_light_pii_reload_is_dropped_and_loaded_directly_beside_a_swapped_neighbour():
    sync = reloading_sync({"orders": SMALL, "order_items": SMALL})
    pipeline = HASHED_NOTE.replace("        mode: incremental\n", "        mode: full_refresh\n")

    assert reloading_run(sync, ReadReports(), pipeline).succeeded

    assert load_events(sync) == [
        ("drop_tables_for_reload", "orders"),
        ("sync", "orders"),
        ("swap", "orders"),
    ]
    assert sync.reloaded == [("orders", ("orders",))]
    assert sync.staged == [("sync", {"order_items"}), ("swap", {"order_items"})]
    assert sync.batched == [frozenset(), frozenset()]


def test_a_note_from_the_swap_reaches_the_step_report():
    sync = RecordingSync(heavy={"customers": BIG}, swap_notes=("the copy could not be dropped",))
    step, _ = staged_step(sync)

    assert "the copy could not be dropped" in step(sync).notes
