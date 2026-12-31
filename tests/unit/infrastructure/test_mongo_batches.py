from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import dlt
import duckdb
import pytest
from bson import ObjectId
from fakes import FakeLoadBaselineReader
from mongo_fakes import FakeMongo

from adops.application.pii_plan import PiiPlan
from adops.application.ports import ResolvedConnection, ResolvedDuckDb, ResolvedMongo, StepStatus
from adops.application.run_pipeline import PlannedStep, SyncFailedError, run_step
from adops.domain.accepted_change_record import AcceptedChangeRecord, parse_change
from adops.domain.branch_environment import SchemaLayout
from adops.domain.checks import CheckName, CheckStatus
from adops.domain.document_shape import ChildLoadFacts, CollectionKind, DocumentTally
from adops.domain.leftover_staging import StagingVerdict, judge_schema
from adops.domain.pii import PiiTreatment, SampledPiiCount
from adops.domain.pipeline import SyncStep
from adops.infrastructure import dlt_sync, pii_sample, staging_load
from adops.infrastructure.adops_store import WarehouseSnapshotStore
from adops.infrastructure.dlt_sync import DltSync
from adops.infrastructure.mongo_batches import (
    MONGO_BATCH_SIZE,
    BatchedRead,
    in_batches,
    tally_shapes,
)
from adops.infrastructure.mongo_feed import MongoFeed, document_settings
from adops.infrastructure.mongo_source import read_document
from adops.infrastructure.pii_rows import hash_value
from adops.infrastructure.staging_load import staging_schema

SOURCE = ResolvedMongo("mongodb://adops:s3cret@mongo.example/shop", "shop")
ORDERS = {"name": "orders", "mode": "full_refresh", "primary_key": "_id"}
KEYED_ORDERS = {**ORDERS, "child_keys": {"orders__items": ["_id", "sku"]}}
INCREMENTAL = {
    "name": "orders",
    "mode": "incremental",
    "primary_key": "_id",
    "cursor": "updated_at",
}
STAGED = frozenset({"orders"})
COPY = staging_schema(SchemaLayout.default(), "shop", "shop", "orders")
BIG_STATS = [{"count": 5_000_000, "size": 10 * 10**9}]
HEAVY_APPROVAL = {"reason": "nightly full copy", "approved_at_size": "5M rows"}
SALT = "pepper-for-batch-tests"
UPDATED = datetime(2026, 5, 1, tzinfo=UTC)


def step(table: dict[str, object] = ORDERS) -> SyncStep:
    return SyncStep.model_validate({"name": "orders", "source": "shop", "tables": [table]})


ORDERS_STEP = step()


def order(n: int, **fields: object) -> dict[str, object]:
    return {
        "_id": ObjectId(f"{n:024x}"),
        "n": n,
        "updated_at": UPDATED + timedelta(days=n),
        "items": [{"sku": f"s{n}", "q": 1}, {"sku": f"t{n}", "q": 2}],
        **fields,
    }


def orders(count: int, start: int = 1, **fields: object) -> list[dict[str, object]]:
    return [order(n, **fields) for n in range(start, start + count)]


@dataclass
class Shop:
    """A fake MongoDB Source and a real Warehouse of either kind."""

    project: Path
    kind: str
    warehouse: ResolvedDuckDb | ResolvedConnection
    rows: Callable[[str], list[tuple]]
    execute: Callable[[str], object]
    mongo: FakeMongo

    def adapter(self, batch_size: int = 2, pii: PiiPlan | None = None) -> DltSync:
        return DltSync(
            self.project,
            "shop",
            environment="dev",
            warehouse_kind=self.kind,
            documents=MongoFeed(self.mongo.factory, batch_size=batch_size),
            pii=pii,
        )

    def light(self, sync_step: SyncStep = ORDERS_STEP):
        adapter = self.adapter()
        adapter.preflight(sync_step, SOURCE, self.warehouse)
        return adapter.sync(sync_step, SOURCE, self.warehouse)

    def staged(
        self,
        sync_step: SyncStep = ORDERS_STEP,
        adapter: DltSync | None = None,
        batched: frozenset[str] = STAGED,
    ):
        adapter = adapter or self.adapter()
        adapter.preflight(sync_step, SOURCE, self.warehouse, batched)
        return adapter, adapter.sync(sync_step, SOURCE, self.warehouse, STAGED)

    def count(self, table: str) -> int:
        return self.rows(f"SELECT count(*) FROM {table}")[0][0]

    def schemas(self) -> set[str]:
        return {
            name for (name,) in self.rows("SELECT schema_name FROM information_schema.schemata")
        }

    def planned(self, sync_step: SyncStep) -> PlannedStep:
        store = WarehouseSnapshotStore(self.project, self.kind, environment="dev")
        return PlannedStep(sync_step, SOURCE, self.warehouse, "shop", store, FixedNow())


def assert_no_staging_left(shop: Shop) -> None:
    assert not any("heavy_" in name for name in shop.schemas())


class FixedNow:
    def now(self) -> datetime:
        return datetime(2031, 1, 1, tzinfo=UTC)


def duckdb_shop_at(project: Path) -> Shop:
    path = project / "warehouse.duckdb"

    def rows(query: str) -> list[tuple]:
        with duckdb.connect(str(path)) as connection:
            return connection.execute(query).fetchall()

    return Shop(project, "duckdb", ResolvedDuckDb(str(path)), rows, rows, FakeMongo())


@pytest.fixture
def duckdb_shop(tmp_path: Path) -> Shop:
    return duckdb_shop_at(tmp_path)


@pytest.fixture(params=["duckdb", "postgres"])
def shop(request, tmp_path: Path) -> Shop:
    if request.param == "duckdb":
        return duckdb_shop_at(tmp_path)
    postgres = request.getfixturevalue("postgres_warehouse")
    return Shop(
        tmp_path, "postgres", postgres.connection, postgres.rows, postgres.execute, FakeMongo()
    )


class Counted:
    """An iterable that counts how many of its items have been taken."""

    def __init__(self, count: int) -> None:
        self.count = count
        self.taken = 0

    def __iter__(self) -> Iterator[int]:
        for item in range(self.count):
            self.taken += 1
            yield item


# One cursor per pass, one Batch held


def test_the_batch_size_is_a_fixed_internal_constant():
    assert MONGO_BATCH_SIZE == 10_000
    assert BatchedRead(SOURCE, "orders", None, FakeMongo().factory).batch_size == 10_000


def test_batches_end_with_the_last_partial_batch_and_are_read_only_when_asked_for():
    items = Counted(7)
    batches = in_batches(items, 2)

    assert next(batches) == [0, 1]
    assert items.taken == 2
    assert list(batches) == [[2, 3], [4, 5], [6]]
    assert list(in_batches([], 2)) == []


def test_a_batched_read_is_one_cursor_with_batch_size_holding_one_batch_at_a_time():
    mongo = FakeMongo()
    collection = mongo.add("orders", orders(7))
    held, seen, sizes = [], 0, []

    for batch in BatchedRead(SOURCE, "orders", None, mongo.factory, batch_size=2).batches():
        held.append(collection.cursors[0].yielded - seen)
        seen += len(batch)
        sizes.append(len(batch))

    assert sizes == [2, 2, 2, 1]
    assert max(held) == 2
    assert collection.find_calls == 1 and collection.batch_sizes == [2]
    assert mongo.closed == 1


def test_the_shape_pass_tallies_every_document_and_keeps_none():
    mongo = FakeMongo()
    collection = mongo.add("orders", orders(7))
    feed = MongoFeed(mongo.factory, batch_size=2)

    facts = feed.preflight(step(), step().tables[0], SOURCE, batched=True, pii={})
    fed = feed.take(step(), step().tables[0])

    assert facts.has_rows is True
    assert facts.document is not None and facts.document.documents_read == 7
    assert facts.document.child_tables == ("orders__items",)
    assert fed.documents == ()
    assert fed.reread == BatchedRead(SOURCE, "orders", None, mongo.factory, 2)
    assert collection.batch_sizes == [2] and collection.cursors[0].yielded == 7


def test_tallying_without_a_walk_only_adds_shapes():
    tally = DocumentTally(document_settings(step().tables[0]))

    tally_shapes([read_document(order(1)), read_document(order(2))], tally)

    assert tally.facts(CollectionKind.NORMAL).documents_read == 2


def test_the_load_holds_at_most_one_batch_while_dlt_reads_it():
    mongo = FakeMongo()
    collection = mongo.add("orders", orders(7))
    feed = MongoFeed(mongo.factory, batch_size=2)
    feed.preflight(step(), step().tables[0], SOURCE, batched=True, pii={})
    fed = feed.take(step(), step().tables[0])
    held, seen = [], 0

    for _row in fed.resource({}):
        seen += 1
        held.append(collection.cursors[1].yielded - seen + 1)

    assert seen == 7 and max(held) <= 2
    assert collection.find_calls == 2 and collection.batch_sizes == [2, 2]
    assert fed.documents_read == 7


def test_the_fake_cursor_refuses_paging():
    cursor = FakeMongo().add("orders", []).find()

    for page in (cursor.sort, cursor.skip, cursor.limit):
        with pytest.raises(AssertionError, match="must never"):
            page(1)


# Main and Child tables staged, Checked, then swapped together


def test_a_heavy_collection_and_its_child_table_load_into_staging_copies_then_swap(shop):
    shop.mongo.add("orders", orders(2))
    shop.light()
    collection = shop.mongo.add("orders", orders(7, start=11))

    adapter, result = shop.staged()

    assert collection.find_calls == 2 and collection.batch_sizes == [2, 2]
    assert shop.count("raw_shop.orders") == 2 and shop.count("raw_shop.orders__items") == 4
    assert shop.count(f"{COPY}.orders") == 7 and shop.count(f"{COPY}.orders__items") == 14
    assert result.rows_loaded == {"orders": 7}
    facts = result.load_facts["orders"]
    assert (facts.warehouse_rows_before, facts.warehouse_rows_after, facts.source_rows) == (2, 7, 7)
    assert result.child_load_facts == {"orders__items": ChildLoadFacts(14, 0, 0)}

    adapter.swap(step(), shop.warehouse, STAGED)

    assert shop.rows("SELECT min(n), max(n), count(*) FROM raw_shop.orders") == [(11, 17, 7)]
    assert shop.count("raw_shop.orders__items") == 14
    assert shop.rows("SELECT min(sku) FROM raw_shop.orders__items") == [("s11",)]
    assert_no_staging_left(shop)


def test_a_staged_collection_leaves_a_marker_that_proves_its_staging_copy(shop):
    shop.mongo.add("orders", orders(2))

    shop.staged()

    found = shop.rows(f"SELECT DISTINCT schema_name FROM {COPY}._dlt_version")
    assert found == [("adops_shop_orders_heavy",)]
    assert judge_schema(COPY, [name for (name,) in found]) is StagingVerdict.PROVEN


def test_a_staged_double_underscore_collection_becomes_visible_with_its_rows(shop):
    name = "web__orders"
    documents = orders(3)
    for document in documents:
        del document["items"]
    shop.mongo.add(name, documents)
    sync_step, staged = step({**ORDERS, "name": name}), frozenset({name})
    adapter = shop.adapter()
    adapter.preflight(sync_step, SOURCE, shop.warehouse, staged)

    result = adapter.sync(sync_step, SOURCE, shop.warehouse, staged)
    adapter.swap(sync_step, shop.warehouse, staged)

    assert result.rows_loaded == {name: 3}
    assert shop.count("raw_shop.web__orders") == 3


def test_discarding_keeps_yesterdays_main_and_child_rows_and_drops_both_copies(shop):
    shop.mongo.add("orders", orders(2))
    shop.light()
    shop.mongo.add("orders", orders(7, start=11))

    adapter, _ = shop.staged()
    adapter.discard(step(), shop.warehouse, STAGED)

    assert shop.rows("SELECT max(n), count(*) FROM raw_shop.orders") == [(2, 2)]
    assert shop.count("raw_shop.orders__items") == 4
    assert_no_staging_left(shop)


def test_a_child_table_left_by_a_killed_run_is_cleared_before_the_next_staged_load(duckdb_shop):
    duckdb_shop.mongo.add("orders", orders(3))
    duckdb_shop.staged()
    duckdb_shop.mongo.add("orders", orders(2, start=11, items=[]))

    adapter, result = duckdb_shop.staged()
    adapter.swap(step(), duckdb_shop.warehouse, STAGED)

    assert result.child_load_facts == {}
    assert duckdb_shop.count("raw_shop.orders") == 2
    assert_no_staging_left(duckdb_shop)


def test_an_empty_heavy_collection_empties_the_visible_main_and_child_tables(duckdb_shop):
    duckdb_shop.mongo.add("orders", orders(2))
    duckdb_shop.light()
    duckdb_shop.mongo.add("orders", [])

    adapter, result = duckdb_shop.staged()
    adapter.swap(step(), duckdb_shop.warehouse, STAGED)

    assert result.rows_loaded == {"orders": 0}
    assert duckdb_shop.count("raw_shop.orders") == 0
    assert duckdb_shop.count("raw_shop.orders__items") == 0


@pytest.mark.parametrize("lost", ["orders", "orders__items"])
def test_a_lost_main_or_child_copy_fails_the_swap_and_keeps_all_yesterdays_rows(shop, lost):
    shop.mongo.add("orders", orders(2))
    shop.light()
    shop.mongo.add("orders", orders(7, start=11))
    adapter, _ = shop.staged()
    shop.execute(f"DROP TABLE {COPY}.{lost}")

    with pytest.raises(SyncFailedError) as caught:
        adapter.swap(step(), shop.warehouse, STAGED)

    assert str(caught.value) == "Pipeline shop, Step orders: swap failed"
    assert shop.rows("SELECT max(n), count(*) FROM raw_shop.orders") == [(2, 2)]
    assert shop.count("raw_shop.orders__items") == 4


def nested_orders(items: list[dict[str, object]]) -> list[dict[str, object]]:
    return [order(1, items=items)]


def swap_only_shop_with_empty_lists_next(shop: Shop) -> None:
    shop.mongo.add("orders", nested_orders([{"sku": "u", "opts": [{"k": 1}, {"k": 2}]}]))
    adapter, _ = shop.staged()
    adapter.swap(step(), shop.warehouse, STAGED)
    assert shop.count("raw_shop.orders__items") == 1
    assert shop.count("raw_shop.orders__items__opts") == 2
    shop.mongo.add("orders", nested_orders([]))


def test_lists_now_empty_empty_child_tables_only_a_swap_ever_filled(shop):
    swap_only_shop_with_empty_lists_next(shop)

    adapter, _ = shop.staged()
    adapter.swap(step(), shop.warehouse, STAGED)

    assert shop.count("raw_shop.orders") == 1
    assert shop.count("raw_shop.orders__items") == 0
    assert shop.count("raw_shop.orders__items__opts") == 0


def test_a_discarded_load_of_empty_lists_keeps_swap_only_child_rows(shop):
    swap_only_shop_with_empty_lists_next(shop)

    adapter, _ = shop.staged()
    adapter.discard(step(), shop.warehouse, STAGED)

    assert shop.rows("SELECT sku FROM raw_shop.orders__items") == [("u",)]
    assert sorted(shop.rows("SELECT k FROM raw_shop.orders__items__opts")) == [(1,), (2,)]


def swapped(shop: Shop, documents: list[dict[str, object]], table: dict[str, object] = ORDERS):
    shop.mongo.add(str(table["name"]), documents)
    names = frozenset({str(table["name"])})
    adapter = shop.adapter()
    adapter.preflight(step(table), SOURCE, shop.warehouse, names)
    result = adapter.sync(step(table), SOURCE, shop.warehouse, names)
    adapter.swap(step(table), shop.warehouse, names)
    return result


@pytest.mark.parametrize("value", ["2 kg", "2"])
def test_a_field_retyped_in_a_swap_only_collection_loads_beside_the_old_one(shop, value):
    swapped(shop, [order(1, items=[{"sku": "a", "q": 1}])])
    retyped = [{**order(1, items=[{"sku": "a", "q": value}]), "n": value}]

    for _ in range(3):
        swapped(shop, retyped)

        assert shop.rows("SELECT n, n__v_text FROM raw_shop.orders") == [(None, value)]
        assert shop.rows("SELECT q, q__v_text FROM raw_shop.orders__items") == [(None, value)]
        assert "n__v_text__v_text" not in data_of(shop, "orders")[0]

    swapped(shop, [order(3, items=[{"sku": "a", "q": 4}])])

    assert shop.rows("SELECT n, n__v_text FROM raw_shop.orders") == [(3, None)]
    assert shop.rows("SELECT q, q__v_text FROM raw_shop.orders__items") == [(4, None)]


def test_a_field_retyped_in_a_collection_with_a_mixed_case_name_loads_beside(shop):
    lines = {**ORDERS, "name": "OrderLines"}
    swapped(shop, [{"_id": "a", "n": 1}], lines)

    swapped(shop, [{"_id": "a", "n": "one"}], lines)

    assert shop.rows("SELECT n, n__v_text FROM raw_shop.order_lines") == [(None, "one")]


def test_a_retyped_document_key_still_leaves_the_old_key_empty(shop):
    swapped(shop, [{"_id": "a", "n": 1}])

    result = swapped(shop, [{"_id": 7, "n": 1}])

    assert result.load_facts["orders"].null_keys == 1
    assert shop.rows("SELECT _id, _id__v_bigint FROM raw_shop.orders") == [(None, 7)]


def test_a_staged_load_writes_what_a_light_load_writes(tmp_path: Path):
    documents = [
        *orders(4),
        order(5, items=[], note={"by": "x", "tags": ["a", "b"]}),
        order(6, total="six"),
        order(8, total=6),
        order(7, items=[{"sku": "u", "opts": [{"k": 1}]}]),
    ]
    light, staged = duckdb_shop_at(tmp_path / "a"), duckdb_shop_at(tmp_path / "b")
    for shop in (light, staged):
        shop.project.mkdir()
    light_collection = light.mongo.add("orders", documents)
    staged.mongo.add("orders", documents)

    light.light()
    adapter, _ = staged.staged()
    adapter.swap(step(), staged.warehouse, STAGED)

    assert light_collection.find_calls == 1 and light_collection.batch_sizes == [None]
    tables = ("orders", "orders__items", "orders__items__opts", "orders__note__tags")
    for table in tables:
        assert data_of(staged, table) == data_of(light, table)


def data_of(shop: Shop, table: str) -> tuple[list[str], list[tuple]]:
    columns = [
        name
        for (name,) in shop.rows(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'raw_shop' "
            f"AND table_name = '{table}' ORDER BY ordinal_position"
        )
        if not name.startswith("_dlt")
    ]
    names = ", ".join(columns)
    return columns, shop.rows(f"SELECT {names} FROM raw_shop.{table} ORDER BY {names}")


# Through the Step: Checks run on the Staging Copies before the Swap


def heavy_run(shop: Shop, table: dict[str, object], documents: list[dict[str, object]]):
    collection = shop.mongo.add("orders", documents)
    collection.storage_stats = BIG_STATS
    approved = {**table, "heavy": HEAVY_APPROVAL}
    return run_step(shop.planned(step(approved)), shop.adapter()), collection


def test_a_heavy_step_checks_main_and_child_copies_then_swaps(duckdb_shop):
    duckdb_shop.mongo.add("orders", orders(2))
    run_step(duckdb_shop.planned(step(KEYED_ORDERS)), duckdb_shop.adapter())

    report, collection = heavy_run(duckdb_shop, KEYED_ORDERS, orders(5, start=11))

    assert report.status is StepStatus.PASSED
    assert collection.batch_sizes == [2, 2]
    child = {(c.check, c.status) for c in report.checks if c.table == "orders__items"}
    assert (CheckName.ROWS_MATCH_LIST_ITEMS, CheckStatus.PASS) in child
    assert duckdb_shop.rows("SELECT min(n), count(*) FROM raw_shop.orders") == [(11, 5)]
    assert duckdb_shop.count("raw_shop.orders__items") == 10


def test_a_failed_child_check_keeps_yesterdays_main_and_child_rows(duckdb_shop):
    duckdb_shop.mongo.add("orders", orders(2))
    run_step(duckdb_shop.planned(step(KEYED_ORDERS)), duckdb_shop.adapter())
    repeated = [{"sku": "same", "q": 1}, {"sku": "same", "q": 2}]

    report, _ = heavy_run(duckdb_shop, KEYED_ORDERS, orders(5, start=11, items=repeated))

    assert report.status is StepStatus.CHECK_FAILED
    failed = {(c.table, c.check) for c in report.checks if c.status is CheckStatus.FAIL}
    assert failed == {("orders__items", CheckName.KEY_UNIQUE)}
    assert duckdb_shop.rows("SELECT max(n), count(*) FROM raw_shop.orders") == [(2, 2)]
    assert duckdb_shop.rows("SELECT min(sku), count(*) FROM raw_shop.orders__items") == [("s1", 4)]
    assert_no_staging_left(duckdb_shop)


def test_a_failed_main_check_keeps_yesterdays_main_and_child_rows(duckdb_shop):
    duckdb_shop.mongo.add("orders", orders(2))
    run_step(duckdb_shop.planned(step(KEYED_ORDERS)), duckdb_shop.adapter())
    twice = [order(11), order(11), order(12)]

    report, _ = heavy_run(duckdb_shop, KEYED_ORDERS, twice)

    assert report.status is StepStatus.CHECK_FAILED
    failed = {(c.table, c.check) for c in report.checks if c.status is CheckStatus.FAIL}
    assert ("orders", CheckName.PRIMARY_KEY_UNIQUE) in failed
    assert duckdb_shop.rows("SELECT max(n), count(*) FROM raw_shop.orders") == [(2, 2)]
    assert duckdb_shop.count("raw_shop.orders__items") == 4
    assert_no_staging_left(duckdb_shop)


# PII and Incremental first runs


def test_the_sampled_pii_warning_counts_only_the_first_rows_across_batches(
    duckdb_shop, monkeypatch
):
    monkeypatch.setattr(pii_sample, "PII_SAMPLE_ROWS", 3)
    duckdb_shop.mongo.add("orders", orders(7, items=[], contact="someone@example.com"))

    _, result = duckdb_shop.staged()

    assert result.sampled_pii == (SampledPiiCount("orders", "contact", "email", 3, 3, False),)


def test_a_hashed_column_is_hashed_in_every_batch(duckdb_shop):
    duckdb_shop.mongo.add(
        "orders", [order(n, items=[], email=f"e{n}@example.com") for n in range(1, 6)]
    )
    plan = PiiPlan({("orders", "orders"): {"email": PiiTreatment.HASH}}, SALT)

    adapter, _ = duckdb_shop.staged(adapter=duckdb_shop.adapter(pii=plan))
    adapter.swap(step(), duckdb_shop.warehouse, STAGED)

    emails = dict(duckdb_shop.rows("SELECT n, email FROM raw_shop.orders"))
    assert emails == {n: hash_value(SALT, f"e{n}@example.com") for n in range(1, 6)}


def test_an_incremental_first_run_reads_in_batches_and_its_next_run_reads_from_the_cursor(
    duckdb_shop,
):
    collection = duckdb_shop.mongo.add("orders", orders(5))
    adapter = duckdb_shop.adapter()

    adapter.preflight(step(INCREMENTAL), SOURCE, duckdb_shop.warehouse, STAGED)
    first = adapter.sync(step(INCREMENTAL), SOURCE, duckdb_shop.warehouse, frozenset())

    assert first.rows_loaded == {"orders": 5}
    assert collection.batch_sizes == [2, 2]
    assert duckdb_shop.count("raw_shop.orders") == 5
    assert duckdb_shop.count("raw_shop.orders__items") == 10
    assert_no_staging_left(duckdb_shop)

    collection.documents.append(order(9))
    duckdb_shop.light(step(INCREMENTAL))
    finds = [query for call, query in collection.filters if call == "find"]

    assert finds[-1] == {"updated_at": {"$gte": UPDATED + timedelta(days=5)}}
    assert duckdb_shop.rows("SELECT max(n), count(*) FROM raw_shop.orders") == [(9, 6)]


# An unfinished direct load left by a killed run

EVENTS = {**INCREMENTAL, "name": "events"}
MIXED = SyncStep.model_validate({"name": "orders", "source": "shop", "tables": [EVENTS, ORDERS]})


def dropped_for_staging(tables: str) -> tuple[str, ...]:
    return (
        f"Dropped an unfinished load for {tables}: staged tables load through a Staging Copy; "
        "the rows will be read again",
    )


def leave_an_unfinished_direct_load(
    shop: Shop, sync_step: SyncStep, *tables: str, normalized: bool = True
) -> dlt.Pipeline:
    adapter = shop.adapter()
    adapter.preflight(sync_step, SOURCE, shop.warehouse)
    pipeline = adapter._warehouse_pipeline(sync_step, shop.warehouse)
    left = [t for t in sync_step.tables if t.name in tables]
    pipeline.extract([adapter._documents.take(sync_step, t).resource({}) for t in left])
    if normalized:
        pipeline.normalize()
    assert pipeline.has_pending_data
    return pipeline


@pytest.mark.parametrize("normalized", [False, True], ids=["extracted", "normalized"])
def test_a_leftover_of_a_staged_collection_never_reaches_the_visible_tables(shop, normalized):
    shop.mongo.add("orders", orders(2))
    shop.light()
    shop.mongo.add("orders", [order(99)])
    leave_an_unfinished_direct_load(shop, ORDERS_STEP, "orders", normalized=normalized)
    shop.mongo.add("orders", orders(3))

    adapter, result = shop.staged()

    assert shop.rows("SELECT n FROM raw_shop.orders ORDER BY n") == [(1,), (2,)]
    assert shop.rows("SELECT min(sku), max(sku), count(*) FROM raw_shop.orders__items") == [
        ("s1", "t2", 4)
    ]
    assert not adapter._warehouse_pipeline(ORDERS_STEP, shop.warehouse).has_pending_data
    named = "orders, orders__items" if normalized else "orders"
    assert result.notes == dropped_for_staging(named)
    adapter.swap(ORDERS_STEP, shop.warehouse, STAGED)
    assert shop.rows("SELECT n FROM raw_shop.orders ORDER BY n") == [(1,), (2,), (3,)]


def test_a_leftover_holding_only_a_child_table_is_dropped_too(shop):
    shop.mongo.add("orders", orders(2))
    shop.light()
    shop.mongo.add("orders", [order(99)])
    pipeline = leave_an_unfinished_direct_load(shop, ORDERS_STEP, "orders")
    for job in Path(pipeline.working_dir).glob("load/normalized/*/new_jobs/*"):
        if not job.name.startswith("orders__items"):
            job.unlink()
    shop.mongo.add("orders", orders(2))

    _, result = shop.staged()

    assert result.notes == dropped_for_staging("orders__items")
    skus = shop.rows("SELECT sku FROM raw_shop.orders__items ORDER BY sku")
    assert skus == [("s1",), ("s2",), ("t1",), ("t2",)]


BATCHED_OR_LIGHT = pytest.mark.parametrize("batched", [STAGED, frozenset()], ids=["heavy", "light"])


def events_after_a_killed_mixed_run(shop: Shop, batched: frozenset[str], *left: str):
    shop.mongo.add("orders", orders(2))
    shop.mongo.add("events", orders(2, items=[]))
    shop.light(MIXED)
    shop.mongo.add("orders", [{**order(1), "n": 99, "items": [{"sku": "leaked", "q": 9}]}])
    shop.mongo.add("events", orders(3, items=[]))
    leave_an_unfinished_direct_load(shop, MIXED, *left)
    full_refresh = shop.mongo.add("orders", orders(3))
    events = shop.mongo.add("events", orders(4, items=[]))

    adapter, result = shop.staged(MIXED, batched=batched)

    assert full_refresh.batch_sizes == ([2, 2] if batched else [None])
    assert shop.rows("SELECT n FROM raw_shop.orders ORDER BY n") == [(1,), (2,)]
    skus = shop.rows("SELECT sku FROM raw_shop.orders__items ORDER BY sku")
    assert skus == [("s1",), ("s2",), ("t1",), ("t2",)]
    assert shop.rows("SELECT n FROM raw_shop.events ORDER BY n") == [(1,), (2,), (3,), (4,)]
    adapter.swap(MIXED, shop.warehouse, STAGED)
    assert shop.count("raw_shop.orders") == 3
    return result, [query for call, query in events.filters if call == "find"]


def from_day(day: int) -> dict[str, object]:
    return {"updated_at": {"$gte": UPDATED + timedelta(days=day)}}


@BATCHED_OR_LIGHT
def test_dropping_a_mixed_leftover_reads_its_incremental_documents_again(shop, batched):
    result, finds = events_after_a_killed_mixed_run(shop, batched, "events", "orders")

    assert result.notes == dropped_for_staging("orders, orders__items")
    assert finds == [from_day(2)]
    assert result.rows_loaded["events"] == 3


@BATCHED_OR_LIGHT
def test_a_leftover_without_the_staged_collection_is_finished_as_before(shop, batched):
    result, finds = events_after_a_killed_mixed_run(shop, batched, "events")

    assert result.notes == ()
    assert finds == [from_day(3)]


@pytest.mark.parametrize("sync_step", [ORDERS_STEP, MIXED], ids=["full_refresh", "mixed"])
def test_a_staged_step_settles_once_before_the_staging_copy_is_opened(
    duckdb_shop, monkeypatch, sync_step
):
    duckdb_shop.mongo.add("orders", orders(2))
    duckdb_shop.mongo.add("events", orders(2, items=[]))
    order_of_calls: list[str] = []
    settle, open_staging = dlt_sync._finish_pending_load, staging_load.open_staging

    def settled(*args, **kwargs):
        order_of_calls.append("settled")
        return settle(*args, **kwargs)

    def opened(*args):
        order_of_calls.append("opened")
        return open_staging(*args)

    monkeypatch.setattr(dlt_sync, "_finish_pending_load", settled)
    monkeypatch.setattr(staging_load, "open_staging", opened)

    duckdb_shop.staged(sync_step)

    assert order_of_calls == ["settled", "opened"]


def test_a_light_full_refresh_collection_still_finishes_a_leftover(shop):
    shop.mongo.add("orders", orders(2))
    shop.light()
    leave_an_unfinished_direct_load(shop, ORDERS_STEP, "orders")

    assert shop.light().notes == ()
    assert shop.count("raw_shop.orders") == 2


# Light collections through a whole Step: staged, but read in one piece


@pytest.fixture
def staged_sets(monkeypatch) -> list[tuple[str, frozenset[str]]]:
    """The batched collections of every preflight and the staged ones of every load and Swap."""
    seen: list[tuple[str, frozenset[str]]] = []
    for name in ("preflight", "sync", "swap"):
        original = getattr(DltSync, name)

        def recorded(self, *args, original=original, name=name):
            seen.append((name, args[-1]))
            return original(self, *args)

        monkeypatch.setattr(DltSync, name, recorded)
    return seen


def light_run(shop: Shop, documents: list[dict[str, object]], table=KEYED_ORDERS, **options):
    """The fake's own statistics, 100 bytes a document, keep the collection light."""
    collection = shop.mongo.add("orders", documents)
    planned = replace(shop.planned(step(table)), **options)
    return run_step(planned, shop.adapter()), collection


def rows_of(shop: Shop) -> tuple[list[tuple], list[tuple]]:
    return (
        shop.rows("SELECT n FROM raw_shop.orders ORDER BY n"),
        shop.rows("SELECT sku, q FROM raw_shop.orders__items ORDER BY sku"),
    )


YESTERDAY = ([(1,), (2,)], [("s1", 1), ("s2", 1), ("t1", 2), ("t2", 2)])


def test_a_good_light_collection_and_its_child_table_are_shown_by_one_swap(shop, staged_sets):
    assert light_run(shop, orders(2))[0].status is StepStatus.PASSED
    assert rows_of(shop) == YESTERDAY
    staged_sets.clear()

    report, collection = light_run(shop, orders(1, start=11))

    assert report.status is StepStatus.PASSED, report.error
    assert collection.batch_sizes == [None]
    assert staged_sets == [("preflight", frozenset()), ("sync", STAGED), ("swap", STAGED)]
    assert rows_of(shop) == ([(11,)], [("s11", 1), ("t11", 2)])
    assert_no_staging_left(shop)


@pytest.mark.parametrize(
    ("documents", "table", "baseline", "failed"),
    [
        ([order(11), order(11)], {}, None, ("orders", CheckName.PRIMARY_KEY_UNIQUE)),
        (
            orders(3, start=11, items=[{"sku": "same", "q": 1}, {"sku": "same", "q": 2}]),
            {},
            None,
            ("orders__items", CheckName.KEY_UNIQUE),
        ),
        (
            orders(3, start=11),
            {"checks": [{"type": "min_rows", "count": 100}]},
            None,
            ("orders", "min_rows"),
        ),
        (orders(3, start=11), {}, [5000] * 5, ("orders", CheckName.VOLUME_ANOMALY)),
    ],
    ids=["main-key", "child-key", "declared-check", "volume-check"],
)
def test_a_light_collection_failing_a_check_keeps_yesterdays_main_and_child_rows(
    shop, staged_sets, documents, table, baseline, failed
):
    light_run(shop, orders(2))
    staged_sets.clear()

    report, collection = light_run(
        shop,
        documents,
        {**KEYED_ORDERS, **table},
        load_baseline=baseline and FakeLoadBaselineReader({"orders": baseline}),
    )

    assert report.status is StepStatus.CHECK_FAILED, report.error
    assert failed in {(c.table, c.check) for c in report.checks if c.status is CheckStatus.FAIL}
    assert collection.batch_sizes == [None]
    assert staged_sets == [("preflight", frozenset()), ("sync", STAGED)]
    assert rows_of(shop) == YESTERDAY
    assert_no_staging_left(shop)


def test_a_light_collection_whose_load_breaks_keeps_yesterdays_main_and_child_rows(
    shop, monkeypatch
):
    light_run(shop, orders(2))
    load = DltSync.sync

    def break_after_loading(self, *args):
        load(self, *args)
        assert shop.count(f"{COPY}.orders") == 3
        raise RuntimeError("connection reset")

    monkeypatch.setattr(DltSync, "sync", break_after_loading)

    report, _ = light_run(shop, orders(3, start=11))

    assert report.status is StepStatus.FAILED
    assert "connection reset" in (report.error or "")
    assert rows_of(shop) == YESTERDAY
    assert_no_staging_left(shop)


def test_a_breaking_change_in_a_light_collection_keeps_yesterdays_main_and_child_rows(
    shop, staged_sets
):
    light_run(shop, orders(2))
    staged_sets.clear()

    report, _ = light_run(shop, [{**order(11), "n": "eleven"}])

    assert "Breaking Change in orders: n retyped" in (report.error or "")
    assert staged_sets == [("preflight", frozenset())]
    assert rows_of(shop) == YESTERDAY
    assert_no_staging_left(shop)


EMPTY_ALLOWED = {
    **KEYED_ORDERS,
    "skip_checks": {
        # An empty collection shows no fields, so its missing _id needs a skip as well.
        "checks": ["source_not_empty", "source_tables_exist"],
        "reason": "may be empty",
    },
}
ALL_FIELDS_DROPPED = tuple(
    AcceptedChangeRecord(
        f"empty-{table}", "shop", table, tuple(parse_change(f"{name} dropped") for name in fields)
    )
    for table, fields in {
        "orders": ("_id", "n", "updated_at"),
        "orders__items": ("_adops_parent_id", "q", "sku"),
    }.items()
)


def test_a_light_collection_now_empty_keeps_yesterdays_main_and_child_rows(shop):
    light_run(shop, orders(2))

    report, _ = light_run(shop, [])

    failed = {c.check for c in report.checks if c.status is CheckStatus.FAIL}
    assert CheckName.SOURCE_NOT_EMPTY in failed
    assert rows_of(shop) == YESTERDAY


def test_an_accepted_empty_light_collection_empties_the_main_and_child_tables(shop, staged_sets):
    light_run(shop, orders(2), EMPTY_ALLOWED, environment="stage")
    halted, _ = light_run(shop, [], EMPTY_ALLOWED, environment="stage")
    assert "Breaking Change in orders" in (halted.error or "")
    assert rows_of(shop) == YESTERDAY
    staged_sets.clear()

    report, _ = light_run(shop, [], EMPTY_ALLOWED, environment="stage", records=ALL_FIELDS_DROPPED)

    assert report.status is StepStatus.PASSED, report.error
    assert staged_sets[-1] == ("swap", STAGED)
    assert rows_of(shop) == ([], [])
    assert_no_staging_left(shop)
