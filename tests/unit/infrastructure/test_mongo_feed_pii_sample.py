from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from bson import ObjectId
from mongo_fakes import FakeMongo

from adops.application.pii_plan import PiiPlan
from adops.application.ports import ResolvedDuckDb, ResolvedMongo
from adops.domain.pii import PiiTreatment, SampledPiiCount
from adops.domain.pipeline import SyncStep
from adops.domain.redaction import BUILTIN_RULES, resolve
from adops.infrastructure.dlt_sync import DltSync
from adops.infrastructure.document_load import document_samples
from adops.infrastructure.mongo_feed import MongoFeed
from adops.infrastructure.pii_redact import Match

SOURCE = ResolvedMongo("mongodb://adops:secret@mongo.example/shop", "shop")
AT = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
EMAIL = resolve(["email"], BUILTIN_RULES)


def orders_step(**settings: object) -> SyncStep:
    table = {"name": "orders", "mode": "full_refresh", "primary_key": "_id", **settings}
    return SyncStep.model_validate({"name": "orders", "source": "shop", "tables": [table]})


def emails(table: str, column: str, hits: int, rows: int) -> SampledPiiCount:
    return SampledPiiCount(table, column, "email", hits, rows, timed_out=False)


class Collection:
    """A fake collection read once by preflight, then turned into rows with or without counting."""

    def __init__(self, documents: list[dict[str, Any]], **settings: object) -> None:
        self.mongo = FakeMongo()
        self.collection = self.mongo.add("orders", documents)
        self.step = orders_step(**settings)
        self.table = self.step.tables[0]

    def rows(self, pii: dict[str, Any] | None = None, counted: bool = True) -> list[Any]:
        feed = MongoFeed(self.mongo.factory)
        feed.preflight(self.step, self.table, SOURCE)
        fed = feed.take(self.step, self.table)
        self.samples = document_samples(self.table, fed) if counted else None
        return list(fed.resource({}, pii, "salt", self.samples))

    def counts(self, pii: dict[str, Any] | None = None) -> set[SampledPiiCount]:
        self.rows(pii)
        assert self.samples is not None
        return {count for sample in self.samples.values() for count in sample.counts()}


def test_a_main_field_and_an_array_item_are_counted_under_their_own_tables():
    orders = Collection(
        [{"_id": "o1", "memo": "mail a@example.com", "items": [{"note": "b@example.com"}]}]
    )

    assert orders.counts() == {
        emails("orders", "memo", 1, 1),
        emails("orders__items", "note", 1, 1),
    }


def test_an_array_of_plain_strings_is_counted_under_its_value_column():
    orders = Collection([{"_id": "o1", "tags": ["a@example.com", "plain", "c@example.com"]}])

    assert orders.counts() == {emails("orders__tags", "value", 2, 3)}


def test_each_table_stops_sampling_after_its_first_thousand_built_rows():
    documents = [
        {"_id": f"o{n}", "memo": "a@example.com", "items": [{"note": "b@example.com"}] * 2}
        for n in range(1200)
    ]

    assert Collection(documents).counts() == {
        emails("orders", "memo", 1000, 1000),
        emails("orders__items", "note", 1000, 1000),
    }


def test_the_id_the_cursor_and_child_key_columns_are_never_counted():
    orders = Collection(
        [{"_id": "a@example.com", "by": "b@example.com", "items": [{"sku": "x"}]}],
        mode="incremental",
        cursor="by",
    )

    rows = orders.rows()

    assert rows[0]["items"][0]["_adops_parent_id"] == "a@example.com"
    assert {count for sample in orders.samples.values() for count in sample.counts()} == set()


def test_a_field_under_a_pii_entry_on_its_object_is_never_counted():
    orders = Collection(
        [{"_id": "o1", "contact": {"email": "a@example.com"}, "memo": "b@example.com"}],
        pii={"contact": "hash"},
    )

    assert orders.counts({"contact": PiiTreatment.HASH}) == {emails("orders", "memo", 1, 1)}


def test_a_redacted_column_is_never_counted_before_or_after_its_redaction():
    orders = Collection(
        [{"_id": "o1", "items": [{"note": "a@example.com", "sku": "b@example.com"}]}],
        pii={"orders__items.note": {"redact": ["email"]}},
    )

    assert orders.counts({"orders__items.note": EMAIL}) == {emails("orders__items", "sku", 1, 1)}


def test_object_ids_and_dates_are_never_counted():
    orders = Collection([{"_id": "o1", "ref": ObjectId("65f0c0ffee0000000000abcd"), "at": AT}])

    assert orders.counts() == set()


def test_counting_adds_no_read_and_builds_the_same_rows():
    documents = [
        {"_id": "o1", "memo": "a@example.com", "items": [{"note": "b@example.com"}, {"note": "c"}]},
        {"_id": "o2", "memo": None, "tags": ["d@example.com"]},
    ]
    counted, plain = Collection(documents), Collection(documents)

    assert counted.rows() == plain.rows(counted=False)
    assert counted.collection.find_calls == plain.collection.find_calls == 1


@pytest.fixture
def shop(tmp_path: Path) -> tuple[DltSync, ResolvedDuckDb, FakeMongo]:
    mongo = FakeMongo()
    adapter = DltSync(
        tmp_path,
        "shop",
        environment="dev",
        warehouse_kind="duckdb",
        documents=MongoFeed(mongo.factory),
        pii=PiiPlan({("orders", "orders"): {"contact": PiiTreatment.HASH}}, "salt"),
    )
    return adapter, ResolvedDuckDb(str(tmp_path / "warehouse.duckdb")), mongo


def test_a_sync_returns_the_counts_of_the_main_and_child_tables(shop):
    adapter, warehouse, mongo = shop
    mongo.add(
        "orders",
        [
            {"_id": "o1", "memo": "a@example.com", "contact": "c@example.com", "items": ["x"]},
            {"_id": "o2", "memo": "none", "items": ["b@example.com"]},
        ],
    )
    sync_step = orders_step(pii={"contact": "hash"})

    adapter.preflight(sync_step, SOURCE, warehouse)
    result = adapter.sync(sync_step, SOURCE, warehouse)

    assert result.rows_loaded == {"orders": 2}
    assert set(result.sampled_pii) == {
        emails("orders", "memo", 1, 2),
        emails("orders__items", "value", 1, 2),
    }


def test_a_rule_time_limit_while_sampling_leaves_the_sync_successful(shop, monkeypatch):
    adapter, warehouse, mongo = shop
    mongo.add("orders", [{"_id": "o1", "memo": "a@example.com", "items": [{"note": "n"}]}])

    def slow_email(rule, value):
        return Match.TIMED_OUT if rule is BUILTIN_RULES["email"] else Match.MISS

    monkeypatch.setattr("adops.infrastructure.pii_sample.has_match", slow_email)
    sync_step = orders_step()

    adapter.preflight(sync_step, SOURCE, warehouse)
    result = adapter.sync(sync_step, SOURCE, warehouse)

    assert result.rows_loaded == {"orders": 1}
    assert {(c.table, c.column, c.rule, c.timed_out) for c in result.sampled_pii} == {
        ("orders", "memo", "email", True),
        ("orders__items", "note", "email", True),
    }
