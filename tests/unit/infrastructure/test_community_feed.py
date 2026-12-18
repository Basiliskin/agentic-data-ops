import time
from collections.abc import Iterator, Mapping
from typing import Any

import pytest
from community_fakes import STREAMS, FakePyPI, faker

from adops.application.ports import ResolvedCommunitySource, SourceUnreachable
from adops.domain.checks import CheckStatus, evaluate_preflight_checks
from adops.domain.pii import PII_SAMPLE_ROWS, PiiTreatment, SampledPiiCount
from adops.domain.pipeline import SyncStep
from adops.infrastructure.airbyte_connector import ConnectorInstall, ConnectorRunError
from adops.infrastructure.community_feed import (
    CommunityFeed,
    CountedRead,
    column_hints,
    column_type,
    stream_facts,
)
from adops.infrastructure.dlt_sync import sample_counter
from adops.infrastructure.pii_redact import hash_value
from adops.infrastructure.pii_sample import PiiSampleCounter


def step(*tables: str, name: str = "faker") -> SyncStep:
    return SyncStep.model_validate(
        {
            "name": name,
            "source": "faker",
            "tables": [
                {"name": table, "mode": "full_refresh", "primary_key": "id"} for table in tables
            ],
        }
    )


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": ["null", "integer"]}, "bigint"),
        ({"type": "integer"}, "bigint"),
        ({"type": "string", "format": "date-time"}, "timestamp"),
        ({"type": ["null", "string"], "format": "date"}, "date"),
        ({"type": "string", "format": "email"}, "text"),
        ({"type": "string"}, "text"),
        ({"type": "number"}, "double"),
        ({"type": "boolean"}, "bool"),
        ({"type": "object"}, "json"),
        ({"type": ["array", "null"]}, "json"),
        ({"type": "uuid-ish"}, "json"),
        ({"type": ["string", "integer"]}, "json"),
        ({"type": "null"}, "json"),
        ({}, "json"),
    ],
)
def test_json_schema_types_map_to_warehouse_types(schema, expected):
    assert column_type(schema) == expected


def test_stream_facts_use_dlt_names_and_leave_rows_unmeasured():
    facts = stream_facts({"name": "users", "json_schema": STREAMS["users"]["schema"]})

    assert facts.table_exists
    assert facts.column_types == {
        "id": "bigint",
        "created_at": "timestamp",
        "name": "text",
        "address": "json",
        "tags": "json",
    }
    assert facts.columns == frozenset(facts.column_types)
    assert facts.row_count is None
    assert facts.pii_supported is True


def test_a_stream_without_properties_or_with_a_malformed_one_has_only_its_typed_columns():
    schema = {"properties": {"id": {"type": "integer"}, "odd": True}}

    assert stream_facts({"name": "a", "json_schema": schema}).column_types == {"id": "bigint"}
    assert stream_facts({"name": "b"}).columns == frozenset()


def test_preflight_installs_then_reads_facts_from_the_catalog(tmp_path):
    pypi = FakePyPI()

    facts = CommunityFeed(tmp_path, pypi).preflight(step("users", "purchases"), faker())

    assert pypi.installs == 1
    assert facts["users"].column_types["created_at"] == "timestamp"
    assert facts["purchases"].column_types == {
        "id": "bigint",
        "amount": "double",
        "paid": "bool",
        "day": "date",
    }
    assert all(f.row_count is None and f.pii_supported is True for f in facts.values())


def test_preflight_on_an_installed_connector_installs_nothing(tmp_path):
    CommunityFeed(tmp_path, FakePyPI()).preflight(step("users"), faker())
    pypi = FakePyPI()

    CommunityFeed(tmp_path, pypi).preflight(step("users"), faker())

    assert pypi.installs == 0


def test_a_table_missing_from_the_catalog_fails_the_table_exists_check(tmp_path):
    facts = CommunityFeed(tmp_path, FakePyPI()).preflight(step("users", "refunds"), faker())

    assert facts["refunds"].table_exists is False
    assert facts["refunds"].pii_supported is False
    assert facts["refunds"].row_count is None
    checks = evaluate_preflight_checks(step("refunds").tables[0], facts["refunds"])
    [check] = [c for c in checks if c.status is CheckStatus.FAIL]
    assert check.message == "refunds: source_tables_exist failed — table not found in the Source"


def test_a_failed_connection_check_is_the_first_table_unreachable(tmp_path):
    refused = ResolvedCommunitySource("source-faker", None, "7.2.4", {"mode": "refused"})

    with pytest.raises(SourceUnreachable) as raised:
        CommunityFeed(tmp_path, FakePyPI()).preflight(step("purchases", "users"), refused)

    assert raised.value.table == "purchases"


def test_an_install_pruned_between_install_and_use_is_installed_again(tmp_path, monkeypatch):
    real_install = ConnectorInstall.install
    calls = []

    def install_later(self):
        calls.append(self.folder)
        if len(calls) > 1:
            real_install(self)

    monkeypatch.setattr(ConnectorInstall, "install", install_later)
    pypi = FakePyPI()

    facts = CommunityFeed(tmp_path, pypi).preflight(step("users"), faker())

    assert len(calls) == 2
    assert pypi.installs == 1
    assert facts["users"].table_exists


def test_a_check_that_times_out_is_the_first_table_unreachable(tmp_path):
    feed = CommunityFeed(tmp_path, FakePyPI(), check_limit=1)
    started = time.monotonic()

    with pytest.raises(SourceUnreachable) as raised:
        feed.preflight(step("purchases", "users"), faker(mode="hang"))

    assert time.monotonic() - started < 1 + 2
    assert raised.value.table == "purchases"


def test_a_check_that_crashes_is_the_first_table_unreachable(tmp_path):
    with pytest.raises(SourceUnreachable) as raised:
        CommunityFeed(tmp_path, FakePyPI()).preflight(step("users"), faker(mode="crash"))

    assert raised.value.table == "users"


def test_a_check_that_crashes_after_a_reinstall_is_still_unreachable(tmp_path, monkeypatch):
    real_install = ConnectorInstall.install
    calls = []

    def install_later(self):
        calls.append(self.folder)
        if len(calls) > 1:
            real_install(self)

    monkeypatch.setattr(ConnectorInstall, "install", install_later)

    with pytest.raises(SourceUnreachable):
        CommunityFeed(tmp_path, FakePyPI()).preflight(step("users"), faker(mode="crash"))

    assert len(calls) == 2


def test_a_discover_that_crashes_is_not_a_down_source(tmp_path):
    with pytest.raises(ConnectorRunError):
        CommunityFeed(tmp_path, FakePyPI()).preflight(step("users"), faker(discover_mode="crash"))


class Records:
    def __init__(self, *records: dict[str, Any]) -> None:
        self._records = records

    def read(self, _stream: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
        yield from self._records


def stream(**properties: dict[str, Any]) -> dict[str, Any]:
    return {"name": "orders", "json_schema": {"properties": properties}}


def loaded(stream_: dict[str, Any], loaded_types: Mapping[str, str], *records: dict[str, Any]):
    resource = CountedRead(Records(*records), stream_, "orders", "id").resource(loaded_types)
    return resource.columns, list(resource)


def test_a_column_loaded_with_another_type_loads_into_its_variant_column():
    orders = stream(id={"type": "integer"}, amount={"type": "string"})
    record = {"id": 1, "amount": "10 EUR"}

    hints, rows = loaded(orders, {"id": "bigint", "amount": "bigint"}, record)

    assert hints["amount__v_text"]["data_type"] == "text"
    assert "amount" not in hints
    assert hints["id"]["data_type"] == "bigint"
    assert rows == [{"id": 1, "amount__v_text": "10 EUR"}]


def test_a_retyped_camel_case_property_is_matched_and_renamed_under_its_dlt_name():
    orders = stream(createdAt={"type": "string"})

    hints, rows = loaded(orders, {"created_at": "timestamp"}, {"createdAt": "yesterday"})

    assert hints["created_at__v_text"]["data_type"] == "text"
    assert "createdAt" not in hints
    assert rows == [{"created_at__v_text": "yesterday"}]


def test_a_column_whose_loaded_type_matches_keeps_its_name():
    orders = stream(amount={"type": "integer"})

    hints, rows = loaded(orders, {"amount": "bigint"}, {"amount": 10})

    assert hints["amount"]["data_type"] == "bigint"
    assert rows == [{"amount": 10}]


def test_a_table_with_nothing_loaded_gets_the_plain_hints():
    orders = stream(id={"type": "integer"}, createdAt={"type": "string", "format": "date"})
    resource = CountedRead(Records(), orders, "orders", "id").resource({})

    assert {name: hint["data_type"] for name, hint in resource.columns.items()} == {
        name: hint["data_type"] for name, hint in column_hints(orders).items()
    }


def test_a_record_without_the_retyped_property_or_with_none_loads():
    orders = stream(id={"type": "integer"}, amount={"type": "string"})

    _, rows = loaded(orders, {"amount": "bigint"}, {"id": 1}, {"id": 2, "amount": None})

    assert rows == [{"id": 1}, {"id": 2, "amount__v_text": None}]


def test_a_retyped_primary_key_keeps_its_column_and_new_type_hint():
    orders = stream(id={"type": "string"}, amount={"type": "string"})

    hints, rows = loaded(orders, {"id": "bigint", "amount": "bigint"}, {"id": "1", "amount": "x"})

    assert hints["id"]["data_type"] == "text"
    assert "id__v_text" not in hints
    assert rows == [{"id": "1", "amount__v_text": "x"}]


SALT = "feed-salt"
HASH, DROP = PiiTreatment.HASH, PiiTreatment.DROP


def treated(
    stream_: dict[str, Any],
    loaded_types: Mapping[str, str],
    treatments: Mapping[str, PiiTreatment],
    *records: dict[str, Any],
):
    read = CountedRead(Records(*records), stream_, "orders", "id")
    resource = read.resource(loaded_types, treatments, SALT)
    return resource.columns, list(resource)


def test_a_camel_case_property_is_treated_by_its_dlt_column_name():
    orders = stream(id={"type": "integer"}, firstName={"type": "string"})

    hints, rows = treated(orders, {}, {"first_name": HASH}, {"id": 1, "firstName": "Ada"})

    assert rows == [{"id": 1, "first_name": hash_value(SALT, "Ada")}]
    assert hints["first_name"]["data_type"] == "text"
    assert "firstName" not in hints


def test_a_dropped_column_leaves_both_the_record_and_the_column_hints():
    orders = stream(id={"type": "integer"}, phone={"type": "string"})

    hints, rows = treated(orders, {}, {"phone": DROP}, {"id": 1, "phone": "+972"})

    assert rows == [{"id": 1}]
    assert set(hints) == {"id"}


def test_a_hashed_number_column_gets_a_text_hint_and_hashes_like_the_sql_text_form():
    orders = stream(id={"type": "integer"}, amount={"type": "integer"})

    hints, rows = treated(orders, {}, {"amount": HASH}, {"id": 1, "amount": 10})

    assert hints["amount"]["data_type"] == "text"
    assert rows == [{"id": 1, "amount": hash_value(SALT, "10")}]


def test_a_pii_entry_for_a_column_the_catalog_lacks_adds_no_hint():
    orders = stream(id={"type": "integer"})

    hints, _ = treated(orders, {}, {"email": HASH})

    assert set(hints) == {"id"}


def test_a_hashed_number_column_already_loaded_as_text_makes_no_variant():
    orders = stream(id={"type": "integer"}, amount={"type": "integer"})

    hints, rows = treated(orders, {"amount": "text"}, {"amount": HASH}, {"id": 1, "amount": 10})

    assert set(hints) == {"id", "amount"}
    assert rows == [{"id": 1, "amount": hash_value(SALT, "10")}]


def test_a_hashed_column_whose_catalog_type_changed_still_loads_hashed_in_place():
    orders = stream(id={"type": "integer"}, amount={"type": "string"})

    hints, rows = treated(orders, {"amount": "text"}, {"amount": HASH}, {"id": 1, "amount": "x"})

    assert "amount__v_text" not in hints
    assert rows == [{"id": 1, "amount": hash_value(SALT, "x")}]


def test_a_dropped_column_whose_loaded_type_differs_makes_no_variant():
    orders = stream(id={"type": "integer"}, amount={"type": "string"})

    hints, rows = treated(orders, {"amount": "bigint"}, {"amount": DROP}, {"id": 1, "amount": "x"})

    assert set(hints) == {"id"}
    assert rows == [{"id": 1}]


def test_a_number_column_newly_hashed_over_a_loaded_number_goes_to_a_named_text_variant():
    orders = stream(id={"type": "integer"}, amount={"type": "integer"})

    hints, rows = treated(orders, {"amount": "bigint"}, {"amount": HASH}, {"id": 1, "amount": 10})

    assert hints["amount__v_text"]["name"] == "amount__v_text"
    assert hints["amount__v_text"]["data_type"] == "text"
    assert rows == [{"id": 1, "amount__v_text": hash_value(SALT, "10")}]


class SeenSample(PiiSampleCounter):
    """Records every value the read offers it."""

    def __init__(self) -> None:
        super().__init__("orders", lambda _column: True)
        self.seen: list[tuple[str, object]] = []

    def observe(self, column_key: str, value: object) -> None:
        self.seen.append((column_key, value))
        super().observe(column_key, value)


def test_the_sample_sees_each_raw_value_by_dlt_name_before_it_is_treated():
    orders = stream(id={"type": "integer"}, firstName={"type": "string"})
    sample = SeenSample()
    read = CountedRead(Records({"id": 1, "firstName": "Ada"}), orders, "orders", "id")

    rows = list(read.resource({}, {"first_name": HASH}, SALT, sample))

    assert sample.seen == [("first_name", "Ada")]
    assert rows == [{"id": 1, "first_name": hash_value(SALT, "Ada")}]


def test_a_primary_key_spelled_as_the_connector_does_is_never_sampled():
    orders = stream(orderId={"type": "string"}, note={"type": "string"})
    sample = SeenSample()
    read = CountedRead(
        Records({"orderId": "a@example.com", "note": "b@example.com"}), orders, "orders", "orderId"
    )

    list(read.resource({}, {}, None, sample))

    assert sample.seen == [("note", "b@example.com")]


def orders_table(pii: dict[str, Any] | None = None, primary_key: str = "id") -> Any:
    return SyncStep.model_validate(
        {
            "name": "shop",
            "source": "shop",
            "tables": [
                {"name": "orders", "mode": "full_refresh", "primary_key": primary_key, "pii": pii}
            ],
        }
    ).tables[0]


def test_only_the_first_sampled_rows_count_and_every_row_still_loads():
    orders = stream(id={"type": "integer"}, note={"type": "string"})
    records = [{"id": n, "note": f"user{n}@example.com"} for n in range(PII_SAMPLE_ROWS + 200)]
    read = CountedRead(Records(*records), orders, "orders", "id")
    sample = sample_counter(orders_table())

    rows = list(read.resource({}, {}, None, sample))

    assert len(rows) == read.records == PII_SAMPLE_ROWS + 200
    assert sample.counts() == (
        SampledPiiCount("orders", "note", "email", PII_SAMPLE_ROWS, PII_SAMPLE_ROWS, False),
    )


def test_counts_name_unmarked_columns_by_dlt_name_and_skip_covered_ones():
    orders = stream(
        id={"type": "string"},
        emailAddress={"type": "string"},
        backupEmail={"type": "string"},
    )
    record = {"id": "a@example.com", "emailAddress": "b@example.com", "backupEmail": "c@x.io"}
    read = CountedRead(Records(record), orders, "orders", "id")
    sample = sample_counter(orders_table({"backup_email": "hash"}))

    rows = list(read.resource({}, {"backup_email": HASH}, SALT, sample))

    assert rows[0]["backup_email"] == hash_value(SALT, "c@x.io")
    assert sample.counts() == (SampledPiiCount("orders", "email_address", "email", 1, 1, False),)
