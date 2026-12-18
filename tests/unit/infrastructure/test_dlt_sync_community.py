import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import dlt
import duckdb
import pytest
from community_fakes import PEOPLE, PURCHASES, SECRET, STREAMS, USERS, FakePyPI, faker

from adops.application.accept_schema import accept_schema, find_schema_changes
from adops.application.pii_plan import PiiPlan, build_pii_plan
from adops.application.ports import (
    ResolvedCommunitySource,
    ResolvedConnection,
    ResolvedDuckDb,
    SourceUnreachable,
    StepStatus,
)
from adops.application.run_pipeline import (
    BreakingChangeError,
    PlannedStep,
    SyncFailedError,
    run_step,
)
from adops.domain.checks import CheckName, CheckStatus
from adops.domain.heavy_read import HeavyFacts
from adops.domain.pii import SampledPiiCount
from adops.domain.pipeline import SyncStep
from adops.domain.redaction import RuleTimedOut
from adops.domain.schema_snapshot import BreakingChange, BreakingChangeKind, normalize_column_type
from adops.domain.secret_reference import SecretReference
from adops.infrastructure import dlt_sync
from adops.infrastructure.adops_store import WarehouseSnapshotStore
from adops.infrastructure.airbyte_connector import ProgramFailed
from adops.infrastructure.community_feed import CommunityFeed
from adops.infrastructure.dlt_sync import DltSync
from adops.infrastructure.pii_redact import Match, hash_value

RAW = "raw_faker"
WAREHOUSE_FILE = "warehouse.duckdb"
PIPELINE = """
name: shop
steps:
  - name: faker
    source: faker
    tables:
      - {name: users, mode: full_refresh, primary_key: id}
"""


def step(*tables: str) -> SyncStep:
    return SyncStep.model_validate(
        {
            "name": "faker",
            "source": "faker",
            "tables": [
                {"name": table, "mode": "full_refresh", "primary_key": "id"} for table in tables
            ],
        }
    )


def duckdb_rows(path: Path) -> Callable[[str], list[tuple]]:
    def rows(sql: str) -> list[tuple]:
        with duckdb.connect(str(path)) as connection:
            return connection.execute(sql).fetchall()

    return rows


class FixedNow:
    def now(self) -> datetime:
        return datetime(2031, 1, 1, tzinfo=UTC)


@dataclass
class CommunityShop:
    """A fake connector behind a fake PyPI, and a real DuckDB or Postgres Warehouse."""

    project: Path
    kind: str
    warehouse: ResolvedDuckDb | ResolvedConnection
    rows: Callable[[str], list[tuple]]
    pypi: FakePyPI

    def adapter(self, pii: PiiPlan | None = None) -> DltSync:
        return DltSync(
            self.project,
            "shop",
            environment="dev",
            warehouse_kind=self.kind,
            community=CommunityFeed(self.project, self.pypi),
            pii=pii,
        )

    def run(
        self,
        sync_step: SyncStep,
        source: ResolvedCommunitySource | None = None,
        pii: PiiPlan | None = None,
    ):
        source = source or faker()
        adapter = self.adapter(pii)
        facts = adapter.preflight(sync_step, source, self.warehouse)
        return facts, adapter.sync(sync_step, source, self.warehouse)

    def planned(self, sync_step: SyncStep, source: ResolvedCommunitySource) -> PlannedStep:
        store = WarehouseSnapshotStore(self.project, self.kind, environment="dev")
        return PlannedStep(sync_step, source, self.warehouse, "shop", store, FixedNow())

    def count(self, table: str) -> int:
        return self.rows(f"SELECT count(*) FROM {RAW}.{table}")[0][0]

    def tables(self) -> set[str]:
        found = self.rows(
            f"SELECT table_name FROM information_schema.tables WHERE table_schema = '{RAW}'"
        )
        return {name for (name,) in found if not name.startswith("_dlt")}

    def column_types(self, table: str) -> dict[str, str]:
        found = self.rows(
            "SELECT column_name, data_type FROM information_schema.columns "
            f"WHERE table_schema = '{RAW}' AND table_name = '{table}'"
        )
        return {
            name: normalize_column_type(kind) for name, kind in found if not name.startswith("_dlt")
        }


@pytest.fixture
def duckdb_shop(tmp_path: Path) -> CommunityShop:
    path = tmp_path / WAREHOUSE_FILE
    return CommunityShop(
        tmp_path, "duckdb", ResolvedDuckDb(WAREHOUSE_FILE), duckdb_rows(path), FakePyPI()
    )


@pytest.fixture(params=["duckdb", "postgres"])
def shop(request, tmp_path: Path) -> CommunityShop:
    if request.param == "duckdb":
        return request.getfixturevalue("duckdb_shop")
    postgres = request.getfixturevalue("postgres_warehouse")
    return CommunityShop(tmp_path, "postgres", postgres.connection, postgres.rows, FakePyPI())


def test_streams_load_as_full_refresh_tables_with_source_rows_equal_to_records_read(shop):
    _, result = shop.run(step("users", "purchases"))

    assert result.rows_loaded == {"users": 2, "purchases": 3}
    for table, stream in (("users", USERS), ("purchases", PURCHASES)):
        facts = result.load_facts[table]
        read = len(stream["records"])
        assert facts.source_rows == read
        assert facts.warehouse_rows_after == read == shop.count(table)
    assert result.sampled_pii == ()


def test_a_second_run_replaces_the_tables_instead_of_appending(shop):
    shop.run(step("users", "purchases"))

    _, result = shop.run(step("users", "purchases"))

    assert result.load_facts["users"].warehouse_rows_before == 2
    assert (shop.count("users"), shop.count("purchases")) == (2, 3)
    assert result.load_facts["purchases"].source_rows == 3


def test_nested_objects_and_lists_land_as_json_columns_with_no_child_tables(shop):
    shop.run(step("users", "purchases"))

    assert shop.tables() == {"users", "purchases"}
    types = shop.column_types("users")
    json_type = "json" if shop.kind == "duckdb" else "jsonb"
    assert (types["address"], types["tags"]) == (json_type, json_type)
    assert types["created_at"] == "timestamptz"


def test_a_community_step_passes_row_count_matches_through_the_run(duckdb_shop):
    report = run_step(duckdb_shop.planned(step("users"), faker()), duckdb_shop.adapter())

    assert report.status is StepStatus.PASSED
    (check,) = [c for c in report.checks if c.check == CheckName.ROW_COUNT_MATCHES]
    assert check.status is CheckStatus.PASS


def test_a_retyped_catalog_column_halts_the_step_as_a_breaking_change(duckdb_shop):
    duckdb_shop.planned(step("users"), faker())(duckdb_shop.adapter())
    retyped = retyped_users()

    with pytest.raises(BreakingChangeError) as raised:
        duckdb_shop.planned(step("users"), faker(retyped))(duckdb_shop.adapter())

    assert raised.value.changes == {
        "users": (BreakingChange("id", BreakingChangeKind.RETYPED, "bigint", "text"),)
    }
    assert duckdb_shop.count("users") == 2


def retyped_users() -> dict[str, dict]:
    schema = USERS["schema"]
    properties = {**schema["properties"], "id": {"type": "string"}}
    return {"users": {**USERS, "schema": {**schema, "properties": properties}}}


def test_a_fresh_project_installs_the_connector_once_for_a_two_table_step(duckdb_shop):
    duckdb_shop.run(step("users", "purchases"))
    assert duckdb_shop.pypi.installs == 1

    duckdb_shop.run(step("users", "purchases"))

    assert duckdb_shop.pypi.installs == 1


def test_a_refused_connection_check_passes_through_as_source_unreachable(duckdb_shop):
    refused = ResolvedCommunitySource("source-faker", None, "7.2.4", {"mode": "refused"})

    with pytest.raises(SourceUnreachable) as raised:
        duckdb_shop.adapter().preflight(step("purchases", "users"), refused, duckdb_shop.warehouse)

    assert type(raised.value) is SourceUnreachable
    assert raised.value.table == "purchases"


def test_a_crashing_read_gives_the_fixed_load_failed_text_without_the_secret(duckdb_shop):
    with pytest.raises(SyncFailedError) as raised:
        duckdb_shop.run(step("users"), faker(read_mode="crash"))

    assert str(raised.value) == "Pipeline shop, Step faker, table users: load failed"
    assert SECRET not in repr(raised.value)
    assert raised.value.__cause__ is None


def test_a_failed_install_gives_a_fixed_message_without_pip_output(tmp_path):
    pypi = FakePyPI(pip_error=ProgramFailed(1))
    adapter = DltSync(
        tmp_path,
        "shop",
        environment="dev",
        warehouse_kind="duckdb",
        community=CommunityFeed(tmp_path, pypi),
    )

    with pytest.raises(SyncFailedError) as raised:
        adapter.preflight(step("users"), faker(), ResolvedDuckDb(WAREHOUSE_FILE))

    assert str(raised.value) == (
        "Pipeline shop, Step faker, table users: its Community connector could not be installed"
    )


def test_a_sync_built_without_a_community_feed_fails_with_a_fixed_message(tmp_path):
    adapter = DltSync(tmp_path, "shop", environment="dev", warehouse_kind="duckdb")

    with pytest.raises(SyncFailedError) as raised:
        adapter.preflight(step("users"), faker(), ResolvedDuckDb(WAREHOUSE_FILE))

    assert str(raised.value) == "Pipeline shop, Step faker, table users: preflight failed"


def test_heavy_facts_of_a_community_source_are_not_judged_and_measure_nothing(
    duckdb_shop, monkeypatch
):
    def no_engine(*_):
        raise AssertionError("a Community Source has no SQL engine")

    monkeypatch.setattr(dlt_sync, "source_engine", no_engine)
    sync_step = step("users")

    facts = duckdb_shop.adapter().heavy_facts(
        sync_step, sync_step.tables[0], faker(), duckdb_shop.warehouse
    )

    assert facts == HeavyFacts(not_judged=True)
    assert duckdb_shop.pypi.installs == 0


def settings(streams: dict[str, dict]) -> str:
    source = {
        "type": "airbyte",
        "connector": "source-faker",
        "version": "7.2.4",
        "config": {"streams": streams},
    }
    return f"""
environments:
  dev:
    warehouse:
      type: duckdb
      path: {WAREHOUSE_FILE}
    sources:
      faker: {json.dumps(source)}
"""


def test_accept_schema_reads_the_catalog_facts_through_the_same_sync(duckdb_shop):
    users_only = {"users": STREAMS["users"]}
    duckdb_shop.planned(step("users"), faker(users_only))(duckdb_shop.adapter())
    store = WarehouseSnapshotStore(duckdb_shop.project, "duckdb", environment="dev")
    changed = settings(retyped_users())

    found = find_schema_changes(PIPELINE, changed, "dev", "users", {}, duckdb_shop.adapter(), store)
    accepted = accept_schema(PIPELINE, changed, "dev", "users", {}, duckdb_shop.adapter(), store)

    assert found.relaxes_dropped
    assert found.changes == (BreakingChange("id", BreakingChangeKind.RETYPED, "bigint", "text"),)
    assert accepted.changes == found.changes
    report = run_step(
        duckdb_shop.planned(step("users"), faker(retyped_users())), duckdb_shop.adapter()
    )
    assert report.status is StepStatus.PASSED


def orders(amount_type: str, *amounts: object) -> dict[str, dict]:
    schema = {"properties": {"id": {"type": "integer"}, "amount": {"type": amount_type}}}
    records = [{"id": index, "amount": amount} for index, amount in enumerate(amounts, 1)]
    return {"users": USERS, "orders": {"schema": schema, "records": records}}


def test_a_retyped_column_loads_into_its_variant_and_keeps_the_stored_column(shop):
    shop.run(step("users", "orders"), faker(orders("integer", 10)))

    _, result = shop.run(step("users", "orders"), faker(orders("string", "10 EUR")))

    assert result.rows_loaded == {"users": 2, "orders": 1}
    types = shop.column_types("orders")
    text = shop.column_types("users")["name"]
    assert (types["amount"], types["amount__v_text"]) == ("bigint", text)
    assert shop.rows(f"SELECT amount, amount__v_text FROM {RAW}.orders") == [(None, "10 EUR")]
    assert "id__v_text" not in shop.column_types("users")
    assert shop.count("users") == 2


def test_a_second_retyped_sync_still_loads_into_the_variant_column(shop):
    shop.run(step("orders"), faker(orders("integer", 10)))
    shop.run(step("orders"), faker(orders("string", "10 EUR")))

    shop.run(step("orders"), faker(orders("string", "12 USD", "3 EUR")))

    assert sorted(shop.rows(f"SELECT amount, amount__v_text FROM {RAW}.orders")) == [
        (None, "12 USD"),
        (None, "3 EUR"),
    ]


@pytest.mark.parametrize("mode", ["hang", "crash"])
def test_a_check_that_hangs_or_crashes_fails_the_step_as_source_unreachable(tmp_path, mode):
    adapter = DltSync(
        tmp_path,
        "shop",
        environment="dev",
        warehouse_kind="duckdb",
        community=CommunityFeed(tmp_path, FakePyPI(), check_limit=1),
    )
    store = WarehouseSnapshotStore(tmp_path, "duckdb", environment="dev")
    planned = PlannedStep(
        step("users"), faker(mode=mode), ResolvedDuckDb(WAREHOUSE_FILE), "shop", store, FixedNow()
    )

    report = run_step(planned, adapter)

    assert report.status is StepStatus.FAILED
    assert report.error == "Pipeline shop, Step faker, table users: Source is unreachable"


def test_a_discover_that_crashes_still_fails_preflight(duckdb_shop):
    with pytest.raises(SyncFailedError) as raised:
        duckdb_shop.run(step("users"), faker(discover_mode="crash"))

    assert str(raised.value) == "Pipeline shop, Step faker, table users: preflight failed"


PII_SALT = "community-salt"
PEOPLE_PII = {"first_name": "hash", "phone": "drop", "notes": {"redact": ["email"]}, "age": "keep"}


def pii_step(table: str, pii: dict) -> SyncStep:
    return SyncStep.model_validate(
        {
            "name": "faker",
            "source": "faker",
            "tables": [{"name": table, "mode": "full_refresh", "primary_key": "id", "pii": pii}],
        }
    )


def plan_for(sync_step: SyncStep, environment: str = "dev") -> PiiPlan:
    salt_env = SecretReference(name="PII_SALT")
    return build_pii_plan([sync_step], environment, False, salt_env, {"PII_SALT": PII_SALT})


def people(*records: dict) -> dict[str, dict]:
    return {"people": {**PEOPLE, "records": list(records) or PEOPLE["records"]}}


def test_treated_columns_load_dropped_hashed_and_redacted_and_keep_hashes_in_dev(shop):
    sync_step = pii_step("people", PEOPLE_PII)

    _, result = shop.run(sync_step, faker(people()), plan_for(sync_step))

    assert result.rows_loaded == {"people": 2}
    types = shop.column_types("people")
    assert "phone" not in types
    assert (types["first_name"], types["age"]) == (types["notes"], types["notes"])
    assert shop.rows(f"SELECT id, first_name, notes, age FROM {RAW}.people ORDER BY id") == [
        (1, hash_value(PII_SALT, "Ada"), "mail <email> now", hash_value(PII_SALT, "36")),
        (2, None, None, None),
    ]


def test_keep_loads_raw_in_prod_while_the_other_treatments_still_apply(shop):
    sync_step = pii_step("people", PEOPLE_PII)

    shop.run(sync_step, faker(people()), plan_for(sync_step, "prod"))

    assert shop.column_types("people")["age"] == "bigint"
    assert shop.rows(f"SELECT first_name, age FROM {RAW}.people WHERE id = 1") == [
        (hash_value(PII_SALT, "Ada"), 36)
    ]


@pytest.mark.parametrize("setting", ["hash", "keep"])
def test_a_number_column_hashed_in_dev_makes_no_variant_on_a_later_run(shop, setting):
    sync_step = pii_step("people", {"age": setting})
    plan = plan_for(sync_step)
    shop.run(sync_step, faker(people()), plan)

    shop.run(sync_step, faker(people()), plan)

    assert not [c for c in shop.column_types("people") if "__v_" in c]
    assert shop.rows(f"SELECT age FROM {RAW}.people WHERE id = 1") == [
        (hash_value(PII_SALT, "36"),)
    ]


def leave_an_unfinished_load(shop: CommunityShop, sync_step: SyncStep, plan: PiiPlan) -> None:
    """A killed run's package, extracted under `plan` with its marker saved."""
    source = faker(people())
    adapter = shop.adapter(plan)
    adapter.preflight(sync_step, source, shop.warehouse)
    pipeline = adapter._warehouse_pipeline(sync_step, shop.warehouse)
    table = sync_step.tables[0]
    read = adapter._community_read(sync_step, table, source)
    dlt_sync._save_marker(pipeline, adapter._marker(sync_step))
    treatments = plan.treatments(sync_step.name, table.name)
    pipeline.extract(read.resource({}, treatments, plan.salt))
    pipeline.normalize()
    assert pipeline.has_pending_data


def test_a_pending_raw_load_is_dropped_before_a_run_that_hashes(shop):
    sync_step = pii_step("people", {"first_name": "hash"})
    shop.run(sync_step, faker(people()))
    leave_an_unfinished_load(shop, sync_step, PiiPlan())

    _, result = shop.run(sync_step, faker(people()), plan_for(sync_step))

    assert result.notes == (
        "Dropped an unfinished load: it was read under different pii: settings; "
        "the rows will be read again",
    )
    assert shop.rows(f"SELECT first_name FROM {RAW}.people WHERE id = 1") == [
        (hash_value(PII_SALT, "Ada"),)
    ]


def test_a_pending_load_under_the_same_pii_plan_is_replayed(duckdb_shop, monkeypatch):
    sync_step = pii_step("people", {"first_name": "hash"})
    plan = plan_for(sync_step)
    duckdb_shop.run(sync_step, faker(people()), plan)
    leave_an_unfinished_load(duckdb_shop, sync_step, plan)
    aborted = []
    real_abort = dlt.Pipeline.abort_packages
    monkeypatch.setattr(
        dlt.Pipeline, "abort_packages", lambda self: aborted.append(1) or real_abort(self)
    )

    _, result = duckdb_shop.run(sync_step, faker(people()), plan)

    assert result.notes == ()
    assert aborted == []
    assert duckdb_shop.count("people") == 2


def test_a_rule_timeout_fails_the_sync_naming_the_rule_and_loads_no_row(duckdb_shop, monkeypatch):
    def slow(value, rules, salt):
        raise RuleTimedOut(rules[0][0])

    monkeypatch.setattr("adops.infrastructure.pii_rows.redact", slow)
    sync_step = pii_step("people", {"notes": {"redact": ["email"]}})

    with pytest.raises(SyncFailedError) as raised:
        duckdb_shop.run(sync_step, faker(people()), plan_for(sync_step))

    assert str(raised.value) == (
        "Pipeline shop, Step faker, table people: "
        "Redaction Rule email ran past its time limit on one value"
    )
    chained: BaseException | None = raised.value
    while chained is not None:
        assert "ada@example.com" not in str(chained)
        chained = chained.__cause__ or chained.__context__
    assert "people" not in duckdb_shop.tables()


CONTACTS = {
    "schema": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "emailAddress": {"type": ["null", "string"]},
            "backupEmail": {"type": ["null", "string"]},
            "city": {"type": ["null", "string"]},
        },
    },
    "records": [
        {"id": "a@example.com", "emailAddress": "b@example.com", "backupEmail": "c@x.io"},
        {"id": "d@example.com", "emailAddress": "e@example.com", "backupEmail": None},
        {"id": "f@example.com", "emailAddress": None, "backupEmail": "g@x.io", "city": "Haifa"},
    ],
}
CONTACTS_STEP = pii_step("contacts", {"backup_email": "hash"})


def contacts() -> ResolvedCommunitySource:
    return faker({"contacts": CONTACTS, "users": USERS})


def test_a_run_counts_unmarked_matches_and_loads_every_row_from_one_read(shop):
    _, result = shop.run(CONTACTS_STEP, contacts(), plan_for(CONTACTS_STEP))

    assert result.sampled_pii == (
        SampledPiiCount("contacts", "email_address", "email", 2, 3, False),
    )
    assert result.rows_loaded == {"contacts": 3} and shop.count("contacts") == 3
    assert shop.pypi.reads == 1


def test_a_two_table_step_reads_each_stream_once_and_samples_each_table(duckdb_shop):
    sync_step = SyncStep.model_validate(
        {
            "name": "faker",
            "source": "faker",
            "tables": [
                {"name": "contacts", "mode": "full_refresh", "primary_key": "id"},
                {"name": "users", "mode": "full_refresh", "primary_key": "id"},
            ],
        }
    )

    _, result = duckdb_shop.run(sync_step, contacts())

    assert {(c.table, c.column) for c in result.sampled_pii} == {
        ("contacts", "email_address"),
        ("contacts", "backup_email"),
    }
    assert result.rows_loaded == {"contacts": 3, "users": 2}
    assert duckdb_shop.pypi.reads == 2


def test_a_run_reports_the_likely_pii_and_sampled_notes_and_still_passes(duckdb_shop):
    plan = plan_for(CONTACTS_STEP)

    report = run_step(duckdb_shop.planned(CONTACTS_STEP, contacts()), duckdb_shop.adapter(plan))

    assert report.status is StepStatus.PASSED
    assert report.rows_loaded == {"contacts": 3}
    (likely,) = [n for n in report.notes if n.startswith(LIKELY_PII_PREFIX)]
    assert "contacts.email_address" in likely
    assert "backup_email" not in likely
    assert "contacts.email_address email 2 of 3" in " ".join(report.notes)


LIKELY_PII_PREFIX = "Columns that look like personal data have no pii: setting"


def test_a_sample_rule_that_times_out_is_reported_and_every_row_still_loads(
    duckdb_shop, monkeypatch
):
    monkeypatch.setattr(
        "adops.infrastructure.pii_sample.has_match", lambda _rule, _value: Match.TIMED_OUT
    )

    _, result = duckdb_shop.run(CONTACTS_STEP, contacts(), plan_for(CONTACTS_STEP))

    assert result.rows_loaded == {"contacts": 3} and duckdb_shop.count("contacts") == 3
    assert result.sampled_pii
    assert all(count.timed_out and count.hits == 0 for count in result.sampled_pii)
    assert {count.column for count in result.sampled_pii} == {"email_address", "city"}
