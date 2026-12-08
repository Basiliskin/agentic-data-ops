import pytest
from fakes import FakeSnapshotStore

from adops.application.document_step import (
    DocumentTable,
    SnapshotScope,
    load_document_table,
    load_document_tables,
    load_one_table,
    owning_table,
    records_for,
)
from adops.application.ports import ResolvedDuckDb
from adops.domain.accepted_change_record import AcceptedChangeRecord
from adops.domain.checks import CheckName, CheckStatus
from adops.domain.document_shape import (
    ChildLoadFacts,
    CollectionKind,
    DocumentSettings,
    DocumentTally,
    document_label,
)
from adops.domain.pii import EnvironmentKind, PiiTreatment
from adops.domain.pipeline import SyncTable
from adops.domain.schema_snapshot import BreakingChange, BreakingChangeKind, TableShape

WAREHOUSE = ResolvedDuckDb("warehouse.duckdb")
HEX = "65f0a1b2c3d4e5f601234567"
FULL = SyncTable(name="orders", mode="full_refresh", primary_key="_id")
INCREMENTAL = SyncTable(name="orders", mode="incremental", primary_key="_id", cursor="updated_at")
ORDER = {"_id": "objectid", "qty": "int32", "items": [{"sku": "string"}, {"sku": "string"}]}
ITEMS_KEYS = {"_adops_parent_id": "text", "_adops_position_1": "bigint"}
STAGE = EnvironmentKind.STAGE


def measure(*outlines, table="orders", **settings):
    tally = DocumentTally(DocumentSettings(table=table, **settings))
    for index, outline in enumerate(outlines, start=1):
        tally.add(outline, document_label("objectid", HEX, index))
    return tally.facts(CollectionKind.NORMAL)


def scope(store: FakeSnapshotStore, source: str = "docs") -> SnapshotScope:
    return SnapshotScope(store, WAREHOUSE, "shop", source)


def stored(**shapes: dict[str, str]) -> FakeSnapshotStore:
    return FakeSnapshotStore(
        {("shop", "docs", name): TableShape(columns) for name, columns in shapes.items()}
    )


def test_a_scope_finds_only_the_child_tables_saved_for_its_main_table():
    store = stored(orders={}, orders__items={}, orders__items__options={}, orders_archive__x={})
    store.shapes[("shop", "other", "orders__notes")] = TableShape({})
    store.shapes[("other", "docs", "orders__tags")] = TableShape({})

    assert scope(store).child_tables_of("orders") == ("orders__items", "orders__items__options")


def test_loading_reads_the_main_table_and_every_saved_child_table():
    store = stored(orders={"qty": "bigint"}, orders__gone={"note": "text"})

    document = load_document_table(scope(store), FULL, measure(ORDER), STAGE)

    assert document.previous == {
        "orders": TableShape({"qty": "bigint"}),
        "orders__gone": TableShape({"note": "text"}),
    }
    assert document.child_tables == ("orders__items",)


def test_a_first_run_has_no_previous_shapes_and_no_changes():
    document = load_document_table(scope(FakeSnapshotStore()), FULL, measure(ORDER), STAGE)

    assert document.previous == {}
    assert not document.verdict.halts


def test_a_child_table_missing_from_every_document_on_full_refresh_is_all_dropped():
    store = stored(orders={"_id": "text"}, orders__gone={"note": "text"})

    verdict = load_document_table(scope(store), FULL, measure(ORDER), STAGE).verdict

    assert [c.message for c in verdict.changes["orders__gone"]] == ["note dropped"]


def test_one_table_loads_only_the_named_snapshot():
    store = stored(orders={"qty": "bigint"}, orders__items={"sku": "bigint"})

    document = load_one_table(scope(store), FULL, measure(ORDER), "orders__items", STAGE)

    assert document.previous == {"orders__items": TableShape({"sku": "bigint"})}
    assert [c.message for c in document.verdict.changes["orders__items"]] == [
        "sku retyped (bigint -> text)"
    ]
    assert (
        load_one_table(scope(FakeSnapshotStore()), FULL, measure(ORDER), "orders", STAGE).previous
        == {}
    )


def test_shapes_after_a_first_run_hold_every_measured_table():
    document = DocumentTable(FULL, measure(ORDER), {})

    assert document.shapes_after({}) == {
        "orders": TableShape({"_id": "text", "qty": "bigint"}),
        "orders__items": TableShape({**ITEMS_KEYS, "sku": "text"}),
    }


def test_a_null_only_field_keeps_its_last_accepted_type():
    previous = {"orders": TableShape({"_id": "text", "qty": "bigint", "note": "text"})}
    document = DocumentTable(
        FULL, measure({"_id": "objectid", "qty": "int64", "note": "null"}), previous
    )

    assert not document.verdict.halts
    assert document.shapes_after({})["orders"] == previous["orders"]


def test_an_incremental_field_absent_from_this_batch_keeps_its_last_accepted_type():
    previous = {"orders": TableShape({"_id": "text", "qty": "bigint", "note": "text"})}
    document = DocumentTable(INCREMENTAL, measure({"_id": "objectid", "qty": "int64"}), previous)

    assert not document.verdict.halts
    assert document.shapes_after({})["orders"] == previous["orders"]


def test_accepted_changes_replace_retyped_columns_and_forget_dropped_ones():
    previous = {
        "orders": TableShape({"_id": "text", "qty": "bigint", "note": "text"}),
        "orders__gone": TableShape({"x": "text"}),
    }
    document = DocumentTable(FULL, measure({"_id": "objectid", "qty": "string"}), previous)
    accepted = dict(document.verdict.changes)

    assert [c.message for c in accepted["orders"]] == [
        "note dropped",
        "qty retyped (bigint -> text)",
    ]
    assert document.shapes_after(accepted) == {
        "orders": TableShape({"_id": "text", "qty": "text"}),
        "orders__gone": TableShape({}),
    }


def test_a_dropped_change_for_a_column_not_kept_is_ignored():
    document = DocumentTable(FULL, measure({"_id": "objectid"}), {})
    dropped = BreakingChange("ghost", BreakingChangeKind.DROPPED, "text")

    assert document.shape_after("orders", [dropped]) == TableShape({"_id": "text"})


def test_tables_of_one_step_judge_and_keep_shapes_together():
    store = stored(orders={"qty": "text"}, refunds={"_id": "text"})
    facts = {
        "orders": measure(ORDER),
        "refunds": measure(
            {"_id": "objectid", "amount": "bool"}, table="refunds", pins={"amount": "numeric"}
        ),
    }
    refunds = SyncTable(name="refunds", mode="full_refresh", primary_key="_id")

    documents = load_document_tables(scope(store), [FULL, refunds], facts, STAGE)
    verdict = documents.verdict()

    assert {t: [c.message for c in found] for t, found in verdict.changes.items()} == {
        "orders": ["qty retyped (text -> bigint)"]
    }
    assert verdict.problems == (f"refunds.amount is pinned numeric but _id {HEX} has a bool there",)
    assert set(documents.shapes_after({})) == {"orders", "orders__items", "refunds"}


def test_child_checks_pass_on_a_clean_load_and_name_unreported_children():
    documents = load_document_tables(
        scope(FakeSnapshotStore()), [FULL], {"orders": measure(ORDER, ORDER)}, STAGE
    )
    clean = {"orders__items": ChildLoadFacts(rows_written=4, duplicate_keys=0, null_keys=0)}

    assert documents.unreported_children(clean) == ()
    assert documents.unreported_children({}) == ("orders__items",)
    results = documents.child_checks(clean)
    assert [r.check for r in results] == [
        CheckName.KEY_UNIQUE,
        CheckName.KEY_NOT_NULL,
        CheckName.SOURCE_NOT_EMPTY,
        CheckName.ROWS_MATCH_LIST_ITEMS,
    ]
    assert {r.status for r in results} == {CheckStatus.PASS}
    assert {r.table for r in results} == {"orders__items"}


def test_child_checks_fail_on_lost_rows_and_bad_keys():
    documents = load_document_tables(
        scope(FakeSnapshotStore()), [FULL], {"orders": measure(ORDER, ORDER, ORDER)}, STAGE
    )
    loads = {"orders__items": ChildLoadFacts(rows_written=5, duplicate_keys=1, null_keys=2)}

    failed = [r.message for r in documents.child_checks(loads) if r.status is CheckStatus.FAIL]

    assert failed == [
        "orders__items: key_unique failed — 1 duplicate Child key values in the Warehouse",
        "orders__items: key_not_null failed — 2 rows with an empty Child key in the Warehouse",
        "orders__items: rows_match_list_items failed"
        " — 5 rows written, the documents had 6 list items",
    ]


def test_a_main_table_allowed_to_be_empty_skips_the_child_not_empty_check_too():
    table = SyncTable(
        name="orders",
        mode="full_refresh",
        primary_key="_id",
        skip_checks={"checks": ["source_not_empty"], "reason": "orders arrive in batches"},
    )
    document = DocumentTable(table, measure(ORDER), {})
    loads = {"orders__items": ChildLoadFacts(rows_written=2, duplicate_keys=0, null_keys=0)}

    [skipped] = [r for r in document.child_checks(loads) if r.status is CheckStatus.SKIPPED]
    assert skipped.message == "orders__items: source_not_empty skipped — orders arrive in batches"


@pytest.mark.parametrize(
    ("name", "owner"),
    [
        ("orders", "orders"),
        ("orders__items", "orders"),
        ("orders__items__options", "orders"),
        ("refunds", "refunds"),
        ("orders_archive__x", None),
        ("customers", None),
    ],
)
def test_owning_table_matches_exact_names_and_child_tables(name, owner):
    assert owning_table(["orders", "refunds"], name) == owner


def test_records_for_keeps_records_naming_a_table_or_one_of_its_child_tables():
    def record(table: str) -> AcceptedChangeRecord:
        return AcceptedChangeRecord(f"r-{table}", "shop", table, ())

    records = [record("orders"), record("orders__items"), record("orders_archive__x")]

    assert records_for({"orders"}, records) == tuple(records[:2])


def pii_table(mode: str = "full_refresh", **pii: str) -> SyncTable:
    cursor = {"cursor": "updated_at"} if mode == "incremental" else {}
    return SyncTable(name="orders", mode=mode, primary_key="_id", pii=pii, **cursor)


def messages(document: DocumentTable) -> dict[str, list[str]]:
    return {t: [c.message for c in found] for t, found in document.verdict.changes.items()}


INT_ITEMS = {"_id": "objectid", "qty": "int32", "items": [{"sku": "int32"}]}


def test_hashing_a_child_table_column_is_its_retype_to_text_until_accepted():
    store = stored(orders={"_id": "text", "qty": "bigint"}, orders__items={"sku": "bigint"})
    table = pii_table(**{"orders__items.sku": "hash"})

    document = load_document_table(scope(store), table, measure(INT_ITEMS), STAGE)

    assert messages(document) == {"orders__items": ["sku retyped (bigint -> text)"]}
    after = document.shapes_after(document.verdict.changes)
    assert after["orders__items"].columns["sku"] == "text"
    assert not DocumentTable(table, measure(INT_ITEMS), after, document.pii).verdict.halts


@pytest.mark.parametrize("mode", ["full_refresh", "incremental"])
def test_dropping_a_main_table_field_is_its_drop_until_accepted(mode):
    previous = {"orders": TableShape({"_id": "text", "qty": "bigint"})}
    table = pii_table(mode, qty="drop")

    document = DocumentTable(table, measure(INT_ITEMS), previous, {"qty": PiiTreatment.DROP})

    assert messages(document) == {"orders": ["qty dropped"]}
    after = document.shapes_after(document.verdict.changes)
    assert after["orders"] == TableShape({"_id": "text"})
    assert "qty" not in after["orders__items"].columns
    assert not DocumentTable(table, measure(INT_ITEMS), after, document.pii).verdict.halts


def test_a_hashed_field_of_mixed_types_is_no_mixed_type_problem():
    mixed = measure({"_id": "objectid", "code": "int32"}, {"_id": "objectid", "code": "string"})

    assert DocumentTable(FULL, mixed, {}).verdict.problems
    hashed = DocumentTable(pii_table(code="hash"), mixed, {}, {"code": PiiTreatment.HASH})
    assert hashed.verdict.problems == ()
    assert hashed.shapes_after({})["orders"] == TableShape({"_id": "text", "code": "text"})


def test_a_hashed_field_absent_from_this_batch_is_still_its_retype_to_text():
    previous = {"orders": TableShape({"_id": "text", "qty": "bigint", "email": "varchar"})}
    table = pii_table("incremental", email="hash")
    document = DocumentTable(
        table, measure({"_id": "objectid", "qty": "int64"}), previous, {"email": PiiTreatment.HASH}
    )

    assert messages(document) == {"orders": ["email retyped (varchar -> text)"]}
    assert document.shape_after("orders", document.verdict.changes["orders"]).columns == {
        "_id": "text",
        "qty": "bigint",
        "email": "text",
    }


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        (EnvironmentKind.STAGE, {}),
        (EnvironmentKind.PROD, {}),
        (EnvironmentKind.DEV, {"orders": ["qty retyped (bigint -> text)"]}),
        (EnvironmentKind.BRANCH, {"orders": ["qty retyped (bigint -> text)"]}),
    ],
)
def test_a_kept_field_loads_raw_only_in_stage_and_prod(kind, expected):
    store = stored(orders={"_id": "text", "qty": "bigint"})

    document = load_document_table(scope(store), pii_table(qty="keep"), measure(INT_ITEMS), kind)

    assert messages(document) == expected


def test_one_table_applies_pii_to_the_named_child_table():
    store = stored(orders__items={"sku": "bigint"})
    table = pii_table(**{"orders__items.sku": "drop"})

    document = load_one_table(
        scope(store), table, measure(INT_ITEMS), "orders__items", EnvironmentKind.DEV
    )

    assert messages(document) == {"orders__items": ["sku dropped"]}
