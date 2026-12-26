import hashlib
import hmac
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import duckdb
import pytest
from bson import ObjectId
from mongo_fakes import FakeCollection, FakeMongo

from adops.application.pii_plan import PiiPlan
from adops.application.ports import (
    ResolvedConnection,
    ResolvedDuckDb,
    ResolvedMongo,
    StepStatus,
)
from adops.application.run_pipeline import PlannedStep, SyncFailedError, run_step
from adops.domain.checks import CheckName, CheckStatus, evaluate_load_checks
from adops.domain.environment import DuckDbConnection
from adops.domain.heavy_read import HeavyFacts
from adops.domain.pii import PiiTreatment
from adops.domain.pipeline import SyncStep
from adops.domain.warehouse_identity import warehouse_identity
from adops.infrastructure.adops_store import WarehouseSnapshotStore
from adops.infrastructure.dlt_state_folder import ensure_warehouse_identity
from adops.infrastructure.dlt_sync import CursorRewind, DltSync
from adops.infrastructure.mongo_cursor import rewind_start, saved_cursor
from adops.infrastructure.mongo_feed import MongoFeed

MONGO_SOURCE = ResolvedMongo("mongodb://adops:secret@mongo.example/shop", "shop")
INCREMENTAL = {
    "name": "orders",
    "mode": "incremental",
    "primary_key": "_id",
    "cursor": "updated_at",
}
FULL_REFRESH = {"name": "orders", "mode": "full_refresh", "primary_key": "_id"}
DROPPED_ORDERS = (
    "Dropped an unfinished load for orders, orders__items: its tables are not in this "
    "Warehouse; the rows will be read again",
)


def at(day: int) -> datetime:
    return datetime(2026, 3, day, 12, 0, tzinfo=UTC)


def order(order_id: str, day: int | None, *skus: str) -> dict[str, Any]:
    document: dict[str, Any] = {"_id": order_id, "items": [{"sku": sku} for sku in skus]}
    if day is not None:
        document["updated_at"] = at(day)
    return document


def step(table: dict[str, object] = INCREMENTAL) -> SyncStep:
    return SyncStep.model_validate({"name": "orders", "source": "shop", "tables": [table]})


class FixedNow:
    def now(self) -> datetime:
        return datetime(2031, 1, 1, tzinfo=UTC)


@dataclass
class MongoShop:
    """A fake MongoDB Source and a real DuckDB or Postgres Warehouse."""

    project: Path
    kind: str
    warehouse: ResolvedDuckDb | ResolvedConnection
    rows: Callable[[str], list[tuple]]
    mongo: FakeMongo

    def adapter(self, rewind: CursorRewind | None = None, pii: PiiPlan | None = None) -> DltSync:
        return DltSync(
            self.project,
            "shop",
            environment="dev",
            warehouse_kind=self.kind,
            rewind=rewind,
            documents=MongoFeed(self.mongo.factory),
            pii=pii,
        )

    def seed(self, *documents: dict[str, Any]) -> FakeCollection:
        return self.mongo.add("orders", list(documents))

    def run(self, sync_step: SyncStep | None = None, adapter: DltSync | None = None):
        sync_step = sync_step or step()
        adapter = adapter or self.adapter()
        facts = adapter.preflight(sync_step, MONGO_SOURCE, self.warehouse)
        return facts, adapter.sync(sync_step, MONGO_SOURCE, self.warehouse)

    def run_step(self, sync_step: SyncStep | None = None, adapter: DltSync | None = None):
        store = WarehouseSnapshotStore(self.project, self.kind, environment="dev")
        planned = PlannedStep(
            sync_step or step(), MONGO_SOURCE, self.warehouse, "shop", store, FixedNow()
        )
        return run_step(planned, adapter or self.adapter())

    def pipeline(self, sync_step: SyncStep | None = None):
        return self.adapter()._warehouse_pipeline(sync_step or step(), self.warehouse)

    def saved_cursor(self, sync_step: SyncStep | None = None) -> Any:
        sync_step = sync_step or step()
        return saved_cursor(self.pipeline(sync_step), sync_step.tables[0])

    def backfill(self, start: datetime) -> DltSync:
        return self.adapter(CursorRewind("orders", start))

    def has_orders_table(self) -> bool:
        found = self.rows(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema = 'raw_shop' AND table_name = 'orders'"
        )
        return found == [(1,)]

    def items_of(self, order_id: str) -> list[str]:
        found = self.rows(
            "SELECT i.sku FROM raw_shop.orders__items i "
            "JOIN raw_shop.orders o ON o._dlt_id = i._dlt_root_id "
            f"WHERE o._id = '{order_id}' ORDER BY i.sku"
        )
        return [sku for (sku,) in found]

    def ids(self) -> list[str]:
        return [found for (found,) in self.rows("SELECT _id FROM raw_shop.orders ORDER BY _id")]

    def state_dir(self) -> Path:
        return self.project / ".adops" / "dlt" / "dev"


def reads(collection: FakeCollection) -> list[Any]:
    return [query for call, query in collection.filters if call == "find"]


def duckdb_rows(path: Path) -> Callable[[str], list[tuple]]:
    def rows(sql: str) -> list[tuple]:
        with duckdb.connect(str(path)) as connection:
            return connection.execute(sql).fetchall()

    return rows


@pytest.fixture
def duckdb_shop(tmp_path: Path) -> MongoShop:
    path = tmp_path / "warehouse.duckdb"
    return MongoShop(tmp_path, "duckdb", ResolvedDuckDb(str(path)), duckdb_rows(path), FakeMongo())


@pytest.fixture(params=["duckdb", "postgres"])
def shop(request, tmp_path: Path) -> MongoShop:
    if request.param == "duckdb":
        return request.getfixturevalue("duckdb_shop")
    postgres = request.getfixturevalue("postgres_warehouse")
    return MongoShop(tmp_path, "postgres", postgres.connection, postgres.rows, FakeMongo())


def test_the_first_run_replaces_with_root_keys_and_the_next_merges_on_id(shop):
    shop.seed(order("A", 1, "a1", "a2", "a3"), order("B", 2, "b1", "b2", "b3"))
    _, first = shop.run()
    first_schema = shop.pipeline().default_schema.tables
    assert first_schema["orders"]["write_disposition"] == "replace"
    assert "_dlt_root_id" in first_schema["orders__items"]["columns"]
    orders = shop.seed(order("A", 3, "a9"), order("B", 2, "b1", "b2", "b3"), order("C", 3, "c1"))

    _, second = shop.run()

    assert first.rows_loaded == {"orders": 2}
    assert reads(orders) == [{"updated_at": {"$gte": at(2)}}]
    assert second.rows_loaded == {"orders": 3}
    assert shop.ids() == ["A", "B", "C"]
    assert shop.items_of("A") == ["a9"]
    assert shop.items_of("B") == ["b1", "b2", "b3"]
    assert shop.rows("SELECT count(*) FROM raw_shop.orders__items") == [(5,)]
    tables = shop.pipeline().default_schema.tables
    assert tables["orders"]["write_disposition"] == "merge"
    assert [c for c, h in tables["orders"]["columns"].items() if h.get("primary_key")] == ["_id"]


def test_a_list_emptied_by_an_update_leaves_no_child_rows_for_its_parent(shop):
    shop.seed(order("A", 1, "a1", "a2"), order("B", 1, "b1"))
    shop.run()
    shop.seed(order("A", 2), order("B", 1, "b1"))

    _, result = shop.run()

    assert shop.items_of("A") == []
    assert shop.items_of("B") == ["b1"]
    assert result.rows_loaded == {"orders": 2}


def test_a_boundary_parent_read_again_keeps_one_row_and_its_child_rows(shop):
    shop.seed(order("A", 1, "a1"), order("B", 2, "b1", "b2"))
    shop.run_step()
    orders = shop.seed(order("A", 1, "a1"), order("B", 2, "b1", "b2"), order("D", 3, "d1"))

    outcome = shop.run_step()

    assert outcome.status is StepStatus.PASSED
    assert reads(orders) == [{"updated_at": {"$gte": at(2)}}]
    assert outcome.rows_loaded == {"orders": 2}
    child = {(c.check, c.status) for c in outcome.checks if c.table == "orders__items"}
    assert (CheckName.ROWS_MATCH_LIST_ITEMS, CheckStatus.PASS) in child
    assert (CheckName.KEY_UNIQUE, CheckStatus.PASS) in child
    assert shop.ids() == ["A", "B", "D"]
    assert shop.items_of("B") == ["b1", "b2"]
    state = shop.pipeline().state["sources"]
    [saved] = [s["resources"]["orders"]["incremental"]["updated_at"] for s in state.values()]
    assert saved["unique_hashes"] == []
    columns = shop.pipeline().default_schema.tables["orders"]["columns"]
    assert columns["_id"].get("primary_key") is True


def test_an_incremental_merge_passes_every_load_check_with_real_facts(shop):
    shop.seed(order("A", 1, "a1"), order("B", 2, "b1"))
    shop.run_step()
    shop.seed(order("A", 4, "a2"), order("B", 2, "b1"), order("C", 3))

    outcome = shop.run_step()

    main = {c.check: c.status for c in outcome.checks if c.table == "orders"}
    for check in (
        CheckName.NO_ROW_LOSS,
        CheckName.CURSOR_NOT_BACKWARDS,
        CheckName.PRIMARY_KEY_UNIQUE,
        CheckName.PRIMARY_KEY_NOT_NULL,
        CheckName.CURSOR_FIELD_PRESENT,
    ):
        assert main[check] is CheckStatus.PASS


def test_load_facts_on_a_merge_count_the_whole_table_and_its_cursor(shop):
    shop.seed(order("A", 1, "a1"), order("B", 2, "b1"))
    shop.run()
    shop.seed(order("A", 4, "a2"), order("B", 2, "b1"), order("C", 3))

    _, result = shop.run()

    facts = result.load_facts["orders"]
    assert facts.cursor_max_before == at(2)
    assert facts.cursor_max_after == at(4)
    assert facts.warehouse_rows_before == 2
    assert facts.warehouse_rows_after == 3
    assert facts.duplicate_keys == 0
    assert facts.null_keys == 0
    assert shop.rows("SELECT count(DISTINCT _id) FROM raw_shop.orders") == [(3,)]


def test_an_objectid_cursor_reads_from_the_saved_id_and_its_max_moves_forward(duckdb_shop):
    first, second, third = (ObjectId(f"65f0c0ffee000000000000{n:02x}") for n in (1, 2, 3))
    by_id = {**INCREMENTAL, "cursor": "_id"}
    duckdb_shop.seed({"_id": first, "n": 1}, {"_id": second, "n": 2})
    duckdb_shop.run(step(by_id))
    orders = duckdb_shop.seed({"_id": first, "n": 1}, {"_id": second, "n": 2}, {"_id": third})

    _, result = duckdb_shop.run(step(by_id))

    assert reads(orders) == [{"_id": {"$gte": second}}]
    assert result.rows_loaded == {"orders": 2}
    assert result.load_facts["orders"].cursor_max_before == str(second)
    assert result.load_facts["orders"].cursor_max_after == str(third)


def test_a_switch_from_full_refresh_replaces_once_then_merges(shop):
    shop.seed(order("A", 1, "a1", "a2"), order("B", 2, "b1"))
    shop.run(step(FULL_REFRESH))
    assert "_dlt_root_id" not in shop.pipeline().default_schema.tables["orders__items"]["columns"]
    shop.seed(order("A", 1, "a1", "a2"), order("B", 3, "b2"))

    _, switched = shop.run()
    shop.seed(order("A", 1, "a1", "a2"), order("B", 4, "b3"), order("C", 4, "c1"))
    _, merged = shop.run()

    assert switched.rows_loaded == {"orders": 2}
    assert merged.rows_loaded == {"orders": 2}
    assert shop.ids() == ["A", "B", "C"]
    assert shop.items_of("A") == ["a1", "a2"]
    assert shop.items_of("B") == ["b3"]
    assert shop.rows("SELECT count(*) FROM raw_shop.orders__items") == [(4,)]


def test_a_quiet_run_reads_only_the_boundary_documents_and_passes(shop):
    shop.seed(order("A", 1, "a1"), order("B", 2, "b1"), order("C", 2))
    shop.run_step()
    orders = shop.seed(order("A", 1, "a1"), order("B", 2, "b1"), order("C", 2))

    outcome = shop.run_step()

    assert outcome.status is StepStatus.PASSED
    assert reads(orders) == [{"updated_at": {"$gte": at(2)}}]
    assert outcome.rows_loaded == {"orders": 2}
    source = {c.check: c.status for c in outcome.checks if c.table == "orders"}
    assert source[CheckName.SOURCE_TABLES_EXIST] is CheckStatus.PASS
    assert source[CheckName.SOURCE_NOT_EMPTY] is CheckStatus.PASS
    assert shop.ids() == ["A", "B", "C"]


@pytest.mark.parametrize("lost", [".adops/dlt/dev", ".adops"])
def test_after_losing_local_state_the_cursor_comes_back_from_the_warehouse(shop, lost):
    shop.seed(order("A", 1, "a1"), order("B", 2, "b1"), order("C", 2))
    shop.run()
    shutil.rmtree(shop.project / lost)
    orders = shop.seed(order("A", 1, "a1"), order("B", 2, "b1"), order("C", 2), order("D", 3))

    _, result = shop.run()

    assert reads(orders) == [{"updated_at": {"$gte": at(2)}}]
    assert result.rows_loaded == {"orders": 3}
    assert shop.rows("SELECT count(*), count(DISTINCT _id) FROM raw_shop.orders") == [(4, 4)]


def leave_an_unfinished_load(shop: MongoShop, sync_step: SyncStep | None = None) -> None:
    """What a run killed after extracting, before its load finished, leaves behind."""
    sync_step = sync_step or step()
    adapter = shop.adapter()
    adapter.preflight(sync_step, MONGO_SOURCE, shop.warehouse)
    fed = adapter._documents.take(sync_step, sync_step.tables[0])
    pipeline = shop.pipeline(sync_step)
    pipeline.extract(fed.resource({}))
    pipeline.normalize()
    assert pipeline.has_pending_data


def test_a_killed_first_load_is_dropped_in_preflight_and_its_documents_read_again(duckdb_shop):
    duckdb_shop.seed(order("A", 1, "a1"), order("B", 2, "b1"))
    leave_an_unfinished_load(duckdb_shop)
    orders = duckdb_shop.seed(order("A", 1, "a1"), order("B", 2, "b1"), order("C", 3))

    _, result = duckdb_shop.run()

    assert reads(orders) == [None]
    assert result.notes == DROPPED_ORDERS
    assert result.rows_loaded == {"orders": 3}
    assert duckdb_shop.ids() == ["A", "B", "C"]


def test_a_killed_load_into_existing_tables_is_replayed_before_the_cursor_is_read(shop):
    shop.seed(order("A", 1, "a1"), order("B", 2, "b1"))
    shop.run()
    shop.seed(order("A", 1, "a1"), order("B", 2, "b1"), order("C", 3, "c1"))
    leave_an_unfinished_load(shop)
    orders = shop.seed(order("A", 1, "a1"), order("B", 2, "b1"), order("C", 3, "c1"))

    _, result = shop.run()

    assert reads(orders) == [{"updated_at": {"$gte": at(3)}}]
    assert result.notes == ()
    assert shop.ids() == ["A", "B", "C"]
    assert shop.items_of("C") == ["c1"]


def retyped_order(order_id: str, day: int, qty: object) -> dict[str, Any]:
    return {**order(order_id, day), "qty": qty, "items": [{"sku": "s", "size": qty}]}


@pytest.mark.parametrize("mode", [INCREMENTAL, FULL_REFRESH], ids=["incremental", "full_refresh"])
@pytest.mark.parametrize("changed", ["both", "child"])
def test_a_load_killed_with_a_changed_type_is_dropped_and_its_documents_read_again(
    shop, mode, changed
):
    shop.seed(retyped_order("A", 1, 1))
    shop.run(step(mode))
    documents = [retyped_order("A", 1, "one"), retyped_order("B", 2, "two")]
    if changed == "child":
        documents = [{**document, "qty": 5} for document in documents]
    shop.seed(*documents)
    leave_an_unfinished_load(shop, step(mode))
    shop.seed(*documents)

    _, result = shop.run(step(mode))
    shop.seed(*documents)
    _, again = shop.run(step(mode))

    tables = "orders, orders__items" if changed == "both" else "orders__items"
    assert result.notes == (
        f"Dropped an unfinished load for {tables}: a column type changed since the table was "
        "loaded; the rows will be read again",
    )
    assert again.notes == ()
    assert shop.ids() == ["A", "B"]
    sizes = shop.rows("SELECT size, size__v_text FROM raw_shop.orders__items ORDER BY 2")
    assert sizes == [(None, "one"), (None, "two")]


def test_a_retyped_document_key_still_fails_primary_key_not_null(shop):
    shop.seed(order("A", 1))
    shop.run()
    shop.seed({"_id": 7, "updated_at": at(2)})

    _, result = shop.run()

    [table] = step().tables
    judged = {r.check: r.status for r in evaluate_load_checks(table, result.load_facts["orders"])}
    assert judged[CheckName.PRIMARY_KEY_NOT_NULL] is CheckStatus.FAIL


def test_a_state_folder_moved_aside_for_a_new_warehouse_reads_every_document(duckdb_shop):
    identity = warehouse_identity(DuckDbConnection(type="duckdb", path="warehouse.duckdb"))
    ensure_warehouse_identity(duckdb_shop.state_dir(), identity)
    duckdb_shop.seed(order("A", 1, "a1"), order("B", 2, "b1"))
    duckdb_shop.run()
    new = duckdb_shop.project / "new.duckdb"
    duckdb_shop.warehouse, duckdb_shop.rows = ResolvedDuckDb(str(new)), duckdb_rows(new)
    new_identity = warehouse_identity(DuckDbConnection(type="duckdb", path="new.duckdb"))

    moved = ensure_warehouse_identity(duckdb_shop.state_dir(), new_identity)
    orders = duckdb_shop.seed(order("A", 1, "a1"), order("B", 2, "b1"), order("C", 3))
    _, result = duckdb_shop.run()

    assert moved is not None
    assert reads(orders) == [None]
    assert result.rows_loaded == {"orders": 3}
    assert duckdb_shop.ids() == ["A", "B", "C"]


def test_preflight_twice_without_a_load_leaves_the_saved_cursor_where_it_was(shop):
    shop.seed(order("A", 1), order("B", 2))
    shop.run()
    before = shop.saved_cursor()
    shop.seed(order("A", 1), order("B", 2), order("C", 5))
    adapter = shop.adapter()

    adapter.preflight(step(), MONGO_SOURCE, shop.warehouse)
    adapter.preflight(step(), MONGO_SOURCE, shop.warehouse)

    assert before == at(2)
    assert shop.saved_cursor() == before


def test_documents_without_the_cursor_are_counted_in_preflight(duckdb_shop):
    duckdb_shop.seed(order("A", 1), order("B", None), {"_id": "C", "updated_at": None})

    facts = duckdb_shop.adapter().preflight(step(), MONGO_SOURCE, duckdb_shop.warehouse)

    assert facts["orders"].documents_without_cursor == 2


def test_documents_without_the_cursor_are_loaded_on_the_first_run(duckdb_shop):
    duckdb_shop.seed(order("A", 1), order("B", None))

    _, result = duckdb_shop.run()

    assert result.rows_loaded == {"orders": 2}
    assert duckdb_shop.saved_cursor() == at(1)


BY_SEQUENCE = {**INCREMENTAL, "cursor": "seq"}
NOT_A_DATE = (
    "Pipeline shop, Step orders, table orders: its cursor field seq is not a date or ObjectId, "
    "so it cannot be backfilled from a date"
)
NEVER_SYNCED = (
    "Pipeline shop, Step orders, table orders: it has never been synced Incrementally, "
    "so run it once before a backfill"
)
WHERE = "Pipeline shop, Step orders, table orders"


def test_a_date_cursor_is_rewound_to_the_start_itself():
    assert rewind_start("datetime", at(2), WHERE, "updated_at") == at(2)


def test_an_objectid_cursor_is_rewound_to_the_first_id_of_the_start_as_hex_text():
    start = datetime(2026, 1, 2, tzinfo=UTC)

    assert rewind_start("objectid", start, WHERE, "_id") == str(ObjectId.from_datetime(start))


def test_an_objectid_start_with_an_offset_is_the_same_instant_in_utc():
    in_utc = datetime(2026, 1, 2, 9, 0, tzinfo=UTC)
    with_offset = datetime(2026, 1, 2, 12, 0, tzinfo=timezone(timedelta(hours=3)))

    assert rewind_start("objectid", with_offset, WHERE, "_id") == str(
        ObjectId.from_datetime(in_utc)
    )


@pytest.mark.parametrize("kind", ["number", "other"])
def test_a_cursor_that_is_no_date_or_objectid_cannot_be_rewound(kind):
    with pytest.raises(SyncFailedError) as raised:
        rewind_start(kind, at(2), WHERE, "seq")

    assert str(raised.value) == NOT_A_DATE


def test_a_cursor_no_document_holds_rewinds_nothing():
    assert rewind_start(None, at(2), WHERE, "updated_at") is None


def test_a_date_cursor_backfill_reloads_from_the_start_and_merges_on_id(shop):
    shop.seed(order("A", 1, "a1"), order("B", 2, "b1"), order("C", 3, "c1"))
    shop.run()
    shop.run()
    orders = shop.seed(order("A", 1, "a9"), order("B", 2, "b9"), order("C", 3, "c9"))

    _, result = shop.run(adapter=shop.backfill(at(2)))

    assert reads(orders) == [{"updated_at": {"$gte": at(2)}}]
    assert result.rows_loaded == {"orders": 2}
    assert shop.rows("SELECT count(*), count(DISTINCT _id) FROM raw_shop.orders") == [(3, 3)]
    assert shop.items_of("A") == ["a1"]
    assert shop.items_of("B") == ["b9"]
    assert shop.items_of("C") == ["c9"]
    assert shop.saved_cursor() == at(3)


def test_an_objectid_cursor_backfill_reads_from_the_first_id_of_the_start(duckdb_shop):
    first, second, third = (ObjectId.from_datetime(at(day)) for day in (1, 2, 3))
    by_id = step({**INCREMENTAL, "cursor": "_id"})
    duckdb_shop.seed({"_id": first, "n": 1}, {"_id": second, "n": 2}, {"_id": third, "n": 3})
    duckdb_shop.run(by_id)
    duckdb_shop.run(by_id)
    orders = duckdb_shop.seed({"_id": first, "n": 1}, {"_id": second, "n": 2}, {"_id": third})

    _, result = duckdb_shop.run(by_id, duckdb_shop.backfill(at(2)))

    assert reads(orders) == [{"_id": {"$gte": ObjectId.from_datetime(at(2))}}]
    assert result.rows_loaded == {"orders": 2}
    assert duckdb_shop.rows("SELECT count(*), count(DISTINCT _id) FROM raw_shop.orders") == [(3, 3)]
    assert duckdb_shop.saved_cursor(by_id) == str(third)


def test_a_number_cursor_backfill_is_refused_in_preflight_before_any_write(shop):
    by_sequence = step(BY_SEQUENCE)
    shop.seed({"_id": "A", "seq": 1}, {"_id": "B", "seq": 2})
    shop.run(by_sequence)
    state = shop.pipeline(by_sequence).state

    with pytest.raises(SyncFailedError) as raised:
        shop.backfill(at(2)).preflight(by_sequence, MONGO_SOURCE, shop.warehouse)

    assert str(raised.value) == NOT_A_DATE
    assert shop.saved_cursor(by_sequence) == 2
    assert shop.pipeline(by_sequence).state == state
    assert shop.rows("SELECT count(*) FROM raw_shop.orders") == [(2,)]


def test_a_number_cursor_backfill_leaves_an_unfinished_load_pending(duckdb_shop):
    by_sequence = step(BY_SEQUENCE)
    duckdb_shop.seed({"_id": "A", "seq": 1}, {"_id": "B", "seq": 2})
    duckdb_shop.run(by_sequence)
    duckdb_shop.seed({"_id": "A", "seq": 1}, {"_id": "B", "seq": 2}, {"_id": "C", "seq": 3})
    leave_an_unfinished_load(duckdb_shop, by_sequence)

    with pytest.raises(SyncFailedError) as raised:
        duckdb_shop.backfill(at(2)).preflight(by_sequence, MONGO_SOURCE, duckdb_shop.warehouse)

    assert str(raised.value) == NOT_A_DATE
    assert duckdb_shop.pipeline(by_sequence).has_pending_data
    assert duckdb_shop.rows("SELECT count(*) FROM raw_shop.orders") == [(2,)]
    assert duckdb_shop.saved_cursor(by_sequence) == 3


def test_a_table_never_synced_incrementally_is_refused_in_preflight(shop):
    shop.seed(order("A", 1, "a1"), order("B", 2, "b1"))

    with pytest.raises(SyncFailedError) as raised:
        shop.backfill(at(1)).preflight(step(), MONGO_SOURCE, shop.warehouse)

    assert str(raised.value) == NEVER_SYNCED
    assert not shop.has_orders_table()
    assert shop.saved_cursor() is None


def test_a_first_incremental_load_left_pending_is_settled_before_a_backfill_is_judged(duckdb_shop):
    duckdb_shop.seed(order("A", 1, "a1"), order("B", 2, "b1"))
    duckdb_shop.run(step(FULL_REFRESH))
    duckdb_shop.seed(order("A", 1, "a1"), order("B", 2, "b1"), order("C", 3, "c1"))
    leave_an_unfinished_load(duckdb_shop)
    orders = duckdb_shop.seed(order("A", 1, "a1"), order("B", 2, "b2"), order("C", 3, "c1"))

    _, result = duckdb_shop.run(adapter=duckdb_shop.backfill(at(2)))

    assert reads(orders) == [{"updated_at": {"$gte": at(2)}}]
    assert result.rows_loaded == {"orders": 2}
    assert duckdb_shop.ids() == ["A", "B", "C"]
    assert duckdb_shop.items_of("B") == ["b2"]


def test_a_backfill_stopped_by_a_failed_preflight_check_leaves_the_cursor_where_it_was(shop):
    shop.seed(order("A", 1, "a1"), order("B", 3, "b1"))
    shop.run_step()
    shop.seed(order("A", 1, "a1"), order("B", 3, "b1"), order("C", None, "c1"))

    outcome = shop.run_step(adapter=shop.backfill(at(2)))

    assert outcome.status is StepStatus.CHECK_FAILED
    failed = {c.check for c in outcome.checks if c.status is CheckStatus.FAIL}
    assert CheckName.CURSOR_FIELD_PRESENT in failed
    assert shop.saved_cursor() == at(3)
    assert shop.rows("SELECT count(*) FROM raw_shop.orders") == [(2,)]


def test_hashing_a_string_field_already_loaded_raw_reloads_from_the_first_document(shop):
    collection = shop.seed(
        {**order("A", 1, "a1"), "email": "a@x"}, {**order("B", 2, "b1"), "email": "b@x"}
    )
    hashed = step({**INCREMENTAL, "pii": {"email": "hash"}})
    salt = "pepper-for-tests"
    plan = PiiPlan({("orders", "orders"): {"email": PiiTreatment.HASH}}, salt)
    shop.run_step()
    collection.filters.clear()

    tightened = shop.run_step(hashed, shop.adapter(pii=plan))
    first_reads = reads(collection)
    third = shop.run_step(hashed, shop.adapter(pii=plan))

    assert tightened.status is StepStatus.PASSED
    assert "orders: reloaded from the Source because a pii change was accepted" in tightened.notes
    assert first_reads[-1] is None
    assert third.status is StepStatus.PASSED
    assert not any("reloaded" in note for note in third.notes)
    digest = {
        value: hmac.new(salt.encode(), value.encode(), hashlib.sha256).hexdigest()
        for value in ("a@x", "b@x")
    }
    assert shop.rows("SELECT _id, email FROM raw_shop.orders ORDER BY _id") == [
        ("A", digest["a@x"]),
        ("B", digest["b@x"]),
    ]


def heavy_facts(shop: MongoShop, adapter: DltSync | None = None, table=INCREMENTAL) -> HeavyFacts:
    sync_step = step(table)
    adapter = adapter or shop.adapter()
    return adapter.heavy_facts(sync_step, sync_step.tables[0], MONGO_SOURCE, shop.warehouse)


def test_a_first_incremental_run_is_measured_without_a_saved_cursor_or_a_count(duckdb_shop):
    orders = duckdb_shop.seed(order("A", 1, "a1"), order("B", 2, "b1"))
    orders.indexes["by_cursor"] = {"key": [("updated_at", 1)]}

    facts = heavy_facts(duckdb_shop)

    assert facts == HeavyFacts(2, 200, True, False, None)
    assert not [call for call in orders.filters if call[0] == "count_documents"]


def test_a_cursor_run_counts_from_the_saved_cursor_when_the_cursor_is_indexed(shop):
    shop.seed(order("A", 1, "a1"), order("B", 2, "b1"))
    shop.run()
    orders = shop.seed(order("A", 1), order("B", 2), order("C", 3), order("D", 4))
    orders.indexes["by_cursor"] = {"key": [("updated_at", 1)]}

    facts = heavy_facts(shop)

    assert facts == HeavyFacts(4, 400, True, True, 3)
    assert ("count_documents", {"updated_at": {"$gte": at(2)}}) in orders.filters


def test_an_unindexed_cursor_is_never_counted(duckdb_shop):
    duckdb_shop.seed(order("A", 1, "a1"))
    duckdb_shop.run()
    orders = duckdb_shop.seed(order("A", 1), order("B", 2))
    orders.indexes["by_other"] = {"key": [("customer_id", 1), ("updated_at", 1)]}

    facts = heavy_facts(duckdb_shop)

    assert facts == HeavyFacts(2, 200, False, True, None)
    assert not [call for call in orders.filters if call[0] == "count_documents"]


def test_a_backfill_counts_from_its_rewind_start_not_the_saved_cursor(duckdb_shop):
    duckdb_shop.seed(order("A", 1), order("B", 2), order("C", 3))
    duckdb_shop.run()
    orders = duckdb_shop.seed(order("A", 1), order("B", 2), order("C", 3), order("D", 4))
    orders.indexes["by_cursor"] = {"key": [("updated_at", 1)]}

    facts = heavy_facts(duckdb_shop, duckdb_shop.backfill(at(2)))

    assert facts.cursor_match_rows == 3
    assert ("count_documents", {"updated_at": {"$gte": at(2)}}) in orders.filters


def test_a_backfill_of_an_objectid_cursor_counts_from_the_start_as_an_objectid(duckdb_shop):
    table = {**INCREMENTAL, "cursor": "_id"}
    ids = [ObjectId.from_datetime(at(day)) for day in (1, 2, 3)]
    orders = duckdb_shop.seed(*({"_id": found} for found in ids))
    duckdb_shop.run(step(table))

    facts = heavy_facts(duckdb_shop, duckdb_shop.backfill(at(2)), table)

    assert facts.cursor_match_rows == 2
    assert ("count_documents", {"_id": {"$gte": ids[1]}}) in orders.filters


def test_a_backfill_of_a_cursor_that_is_not_a_date_is_not_counted(duckdb_shop):
    numbered = [{"_id": str(n), "updated_at": n} for n in (1, 2, 3)]
    duckdb_shop.seed(*numbered)
    duckdb_shop.run()
    duckdb_shop.seed(*numbered).indexes["by_cursor"] = {"key": [("updated_at", 1)]}

    facts = heavy_facts(duckdb_shop, duckdb_shop.backfill(at(2)))

    assert facts == HeavyFacts(3, 300, True, True, None)


def test_a_full_refresh_collection_is_only_sized(duckdb_shop):
    orders = duckdb_shop.seed(order("A", 1, "a1", "a2"), order("B", 2, "b1"))

    assert heavy_facts(duckdb_shop, table=FULL_REFRESH) == HeavyFacts(2, 200)
    assert orders.commands == [("aggregate", [{"$collStats": {"storageStats": {}}}])]


def test_child_tables_are_covered_by_their_collection_and_never_measured_alone(duckdb_shop):
    orders = duckdb_shop.seed(order("A", 1, "a1", "a2"), order("B", 2, "b1"))
    duckdb_shop.run()
    sync_step = step()
    adapter = duckdb_shop.adapter()

    for table in sync_step.tables:
        adapter.heavy_facts(sync_step, table, MONGO_SOURCE, duckdb_shop.warehouse)

    stats_calls = [call for call in orders.commands if call[0] == "aggregate"]
    assert len(stats_calls) == len(sync_step.tables) == 1
    assert duckdb_shop.mongo.database.collections.keys() == {"orders"}


def test_measuring_leaves_an_unfinished_load_for_the_sync_to_settle(duckdb_shop):
    duckdb_shop.seed(order("A", 1, "a1"), order("B", 2, "b1"))
    leave_an_unfinished_load(duckdb_shop)
    before = sorted(
        path.relative_to(duckdb_shop.state_dir()) for path in duckdb_shop.state_dir().rglob("*")
    )

    heavy_facts(duckdb_shop)

    after = sorted(
        path.relative_to(duckdb_shop.state_dir()) for path in duckdb_shop.state_dir().rglob("*")
    )
    assert after == before
    _, result = duckdb_shop.run()
    assert result.notes == DROPPED_ORDERS


def test_a_retyped_cursor_is_measured_where_its_new_values_load(shop):
    by_sequence = {**INCREMENTAL, "cursor": "seq"}
    shop.seed({"_id": "A", "seq": 1}, {"_id": "B", "seq": 2})
    shop.run(step(by_sequence))
    pinned = step({**by_sequence, "columns": {"seq": "numeric"}})
    shop.seed({"_id": "B", "seq": 2}, {"_id": "C", "seq": 3})

    _, first = shop.run(pinned)
    shop.seed({"_id": "B", "seq": 2}, {"_id": "C", "seq": 3}, {"_id": "D", "seq": 4})
    _, second = shop.run(pinned)

    facts = [result.load_facts["orders"] for result in (first, second)]
    assert [(f.cursor_max_before, f.cursor_max_after) for f in facts] == [(None, 3), (3, 4)]
    assert shop.rows("SELECT _id, seq, seq__v_decimal FROM raw_shop.orders ORDER BY _id") == [
        ("A", 1, None),
        ("B", None, 2),
        ("C", None, 3),
        ("D", None, 4),
    ]
