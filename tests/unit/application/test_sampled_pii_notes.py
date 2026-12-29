import random
from dataclasses import dataclass, field, replace

import pytest
from fakes import (
    ENV,
    PIPELINE,
    SETTINGS,
    FakeEnvironmentWarehouse,
    FakeLoadBaselineReader,
    FakeLoadHistory,
    FakeSnapshotStore,
    FakeTelemetry,
    FixedClock,
    RecordingSync,
    healthy_load,
)
from run_lifecycle_fakes import FakeProjectSource, FakeRunLogWriter, run_context

from adops.application.ports import (
    ResolvedConnection,
    ResolvedWarehouse,
    StepStatus,
    SyncResult,
)
from adops.application.run_lifecycle import run_and_record, save_settings_marker
from adops.application.run_pipeline import (
    CheckFailedError,
    PlannedStep,
    VolumeAnomalyError,
    run_pipeline,
    run_step,
)
from adops.domain.checks import SourceFacts
from adops.domain.loader import load_pipeline
from adops.domain.pii import SampledPiiCount
from adops.domain.pipeline import SyncStep
from adops.infrastructure.pii_sample import PiiSampleCounter
from adops.interface.mcp_server import run_reply
from adops.interface.run_command import result_lines

SAMPLED_START = (
    "Sampled values in columns with no pii: setting match personal data rules (counts only): "
)
LIKELY_PII = "Columns that look like personal data have no pii: setting: customers.email"
SENTINEL = "jane.sentinel@example.com"
PROD = "prod"
PROD_SECRET = "s3cr3t-prod-warehouse-sentinel"
STEADY = [20, 20, 20, 20, 20]

TWO_TABLES = (
    SampledPiiCount("orders", "notes", "phone", 4, 1000, False),
    SampledPiiCount("customers", "notes", "email", 12, 1000, False),
    SampledPiiCount("customers", "bio", "card", 0, 1000, True),
    SampledPiiCount("customers", "notes", "card", 1, 1000, False),
)
TWO_TABLES_NOTE = SAMPLED_START + (
    "customers.bio card rule skipped on column (time limit); "
    "customers.notes card 1 of 1000; "
    "customers.notes email 12 of 1000; "
    "orders.notes phone 4 of 1000"
)


@dataclass
class SamplingSync(RecordingSync):
    """Feeds each table's rows to a real Built-in Rule counter and reports its Match Counts."""

    rows: dict[str, list[dict[str, object]]] = field(default_factory=dict)

    def sync(
        self, step: SyncStep, source, warehouse: ResolvedWarehouse, staged: frozenset[str]
    ) -> SyncResult:
        counts: list[SampledPiiCount] = []
        for table in step.tables:
            counter = PiiSampleCounter(table.name, lambda _: True)
            for row in self.rows.get(table.name, []):
                counter.row_seen()
                for column, value in row.items():
                    counter.observe(column, value)
            counts += counter.counts()
        self.sampled_pii = tuple(counts)
        return super().sync(step, source, warehouse, staged)


def sampling_sync(**options: object) -> SamplingSync:
    rows = [{"id": 1, "email": SENTINEL}, {"id": 2, "email": "plain text"}]
    return SamplingSync(rows={"customers": rows}, **options)  # type: ignore[arg-type]


def run(sync: RecordingSync):
    return run_pipeline(PIPELINE, SETTINGS, "dev", ENV, sync, FakeSnapshotStore(), FixedClock())


def customers_step(**options: object) -> PlannedStep:
    return PlannedStep(
        load_pipeline(PIPELINE).steps[0],
        ResolvedConnection("h", 1, "d", "u", "p"),
        ResolvedConnection("h", 1, "d", "u", "w"),
        "shop",
        FakeSnapshotStore(),
        FixedClock(),
        **options,  # type: ignore[arg-type]
    )


# The note


def test_match_counts_from_two_tables_give_one_note_sorted_by_table_column_and_rule():
    result = run(RecordingSync(sampled_pii=TWO_TABLES))

    customers = result.steps[0]
    assert customers.status is StepStatus.PASSED
    assert customers.notes == (LIKELY_PII, TWO_TABLES_NOTE)


def test_the_note_is_the_same_whatever_order_the_counts_arrive_in():
    shuffled = list(TWO_TABLES)
    random.Random(7).shuffle(shuffled)

    notes = run(RecordingSync(sampled_pii=tuple(reversed(shuffled)))).steps[0].notes

    assert notes[-1] == TWO_TABLES_NOTE


def test_a_timed_out_rule_names_its_column_and_rule_with_no_hit_numbers():
    timed_out = (SampledPiiCount("customers", "bio", "card", 3, 1000, True),)

    [_, note] = run(RecordingSync(sampled_pii=timed_out)).steps[0].notes

    assert note == SAMPLED_START + "customers.bio card rule skipped on column (time limit)"
    assert "3" not in note.removeprefix(SAMPLED_START)


def test_no_match_counts_add_no_sampled_note_and_leave_the_likely_pii_note():
    assert run(RecordingSync()).steps[0].notes == (LIKELY_PII,)


def test_the_note_follows_the_syncs_own_notes():
    sync = RecordingSync(notes=("dlt note",), sampled_pii=TWO_TABLES)

    assert run(sync).steps[0].notes == (LIKELY_PII, "dlt note", TWO_TABLES_NOTE)


# A failed load Check keeps the note


def test_a_step_failing_a_load_check_still_shows_the_sampled_note_after_the_likely_pii_note():
    sync = RecordingSync(
        load_facts={"customers": healthy_load(duplicate_keys=2)}, sampled_pii=TWO_TABLES
    )

    step = run(sync).steps[0]

    assert step.status is StepStatus.CHECK_FAILED
    assert step.notes == (LIKELY_PII, TWO_TABLES_NOTE)


def test_a_volume_anomaly_still_shows_the_sampled_note():
    task = customers_step(load_baseline=FakeLoadBaselineReader({"customers": STEADY}))
    sync = RecordingSync(load_facts={"customers": healthy_load(5000)}, sampled_pii=TWO_TABLES)

    with pytest.raises(VolumeAnomalyError) as raised:
        task(sync)
    report = run_step(task, sync)

    assert raised.value.notes == (LIKELY_PII, TWO_TABLES_NOTE)
    assert report.status is StepStatus.CHECK_FAILED
    assert report.notes == (LIKELY_PII, TWO_TABLES_NOTE)


def test_a_preflight_check_failure_happens_before_sampling_so_it_has_no_sampled_note():
    empty = SourceFacts(True, frozenset({"id", "email"}), {"id": "integer"}, has_rows=False)
    sync = RecordingSync(source_facts={"customers": empty}, sampled_pii=TWO_TABLES)

    with pytest.raises(CheckFailedError) as raised:
        customers_step()(sync)

    assert raised.value.notes == (LIKELY_PII,)


# Sampling never changes the outcome


def test_a_step_with_match_counts_has_the_same_outcome_as_one_without():
    facts = {"customers": healthy_load(duplicate_keys=2)}
    plain = run(RecordingSync(load_facts=facts))
    sampled = run(RecordingSync(load_facts=facts, sampled_pii=TWO_TABLES))

    for without, with_counts in zip(plain.steps, sampled.steps, strict=True):
        assert with_counts.status is without.status
        assert with_counts.checks == without.checks
        assert with_counts.rows_loaded == without.rows_loaded
        assert with_counts.error == without.error
        assert with_counts.retryable == without.retryable
    assert (sampled.succeeded, sampled.retryable) == (plain.succeeded, plain.retryable)
    assert not any("sampled" in str(check.check) for s in sampled.steps for check in s.checks)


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


def prod_run(sync: RecordingSync, **context_options: object):
    """A prod run with load history, so it gets a run_id and exports its lines."""
    warehouse = FakeEnvironmentWarehouse(environment=PROD, sync=sync)
    warehouse.load_history = FakeLoadHistory()
    source = FakeProjectSource(
        settings=PROD_SETTINGS, variables={**ENV, "PROD_WAREHOUSE_PASSWORD": PROD_SECRET}
    )
    context = replace(
        run_context(warehouse, source=source, **context_options),  # type: ignore[arg-type]
        result_lines=result_lines,
    )
    return warehouse, source, context, run_and_record(context, "shop", PROD)


def test_match_counts_change_no_step_fingerprint_and_no_settings_marker():
    plain, _, plain_context, _ = prod_run(RecordingSync())
    sampled, _, sampled_context, result = prod_run(RecordingSync(sampled_pii=TWO_TABLES))
    for context in (plain_context, sampled_context):
        save_settings_marker(context.source, context.open_warehouse, PROD, 1)

    assert result.steps[0].notes[-1] == TWO_TABLES_NOTE
    assert sampled.fingerprints.fingerprints == plain.fingerprints.fingerprints != {}
    assert sampled.deploy_state.marker_saves == plain.deploy_state.marker_saves != []


# Every surface carries the note and no value


def test_the_note_reaches_the_cli_lines_the_run_log_otel_and_mcp_without_any_value():
    """MCP run and run_status replies are both built by run_reply, so it stands for both."""
    writer, telemetry = FakeRunLogWriter(), FakeTelemetry()

    _, _, context, result = prod_run(
        sampling_sync(), run_log=writer, telemetry_for=lambda _: telemetry
    )

    note = SAMPLED_START + "customers.email email 1 of 2"
    cli = result_lines(result)
    assert cli[cli.index("step customers: passed — customers 3 rows") + 2] == f"  {note}"
    [(_, _, _, run_log)] = writer.writes
    assert f"  {note}\n" in run_log
    [sent] = telemetry.result_lines
    assert f"  {note}" in sent.lines
    mcp = run_reply(result)
    assert mcp["steps"][0]["notes"] == [LIKELY_PII, note]
    for surface in (str(cli), run_log, str(sent.lines), str(mcp)):
        assert SENTINEL not in surface and "jane" not in surface
