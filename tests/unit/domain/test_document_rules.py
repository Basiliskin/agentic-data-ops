import pytest

from adops.domain.checks import CheckName, CheckStatus, SyncMode
from adops.domain.document_rules import (
    CHILD_TABLE_CHECKS,
    DocumentVerdict,
    collection_kind_refusal,
    evaluate_child_table_checks,
    judge_document_shape,
)
from adops.domain.document_shape import (
    ChildLoadFacts,
    CollectionKind,
    DocumentSettings,
    DocumentTally,
    document_label,
)
from adops.domain.schema_snapshot import BreakingChangeKind, TableShape

FULL = SyncMode.FULL_REFRESH
INCREMENTAL = SyncMode.INCREMENTAL
HEX = "65f0a1b2c3d4e5f601234567"
SENTINEL = "S3NTINEL"


def measure(*outlines, **settings):
    tally = DocumentTally(DocumentSettings(table="orders", **settings))
    for index, outline in enumerate(outlines, start=1):
        tally.add(outline, document_label("objectid", HEX, index))
    return tally.facts(CollectionKind.NORMAL)


def messages(verdict: DocumentVerdict) -> dict[str, list[str]]:
    return {table: [c.message for c in found] for table, found in verdict.changes.items()}


ORDER = {"_id": "objectid", "qty": "int32", "items": [{"sku": "string"}]}
SNAPSHOT = {
    "orders": TableShape({"_id": "text", "qty": "bigint", "_dlt_id": "text"}),
    "orders__items": TableShape(
        {"_adops_parent_id": "text", "_adops_position_1": "bigint", "sku": "text"}
    ),
}


@pytest.mark.parametrize(
    ("kind", "mode", "refusal"),
    [
        (CollectionKind.NORMAL, FULL, None),
        (CollectionKind.NORMAL, INCREMENTAL, None),
        (CollectionKind.VIEW, FULL, None),
        (CollectionKind.TIME_SERIES, FULL, None),
        (CollectionKind.VIEW, INCREMENTAL, "view collections can only be synced by Full Refresh"),
        (
            CollectionKind.TIME_SERIES,
            INCREMENTAL,
            "time-series collections can only be synced by Full Refresh",
        ),
        (CollectionKind.CAPPED, FULL, "capped collections cannot be synced"),
        (CollectionKind.CAPPED, INCREMENTAL, "capped collections cannot be synced"),
    ],
)
def test_collection_kind_refusal(kind, mode, refusal):
    assert collection_kind_refusal(kind, mode) == refusal


@pytest.mark.parametrize("mode", [FULL, INCREMENTAL])
def test_the_same_documents_measured_twice_have_no_breaking_change(mode):
    first = measure(ORDER)
    stored = {name: TableShape(t.column_types) for name, t in first.tables.items()}

    verdict = judge_document_shape(stored, measure(ORDER), mode)

    assert verdict == DocumentVerdict()
    assert not verdict.halts


def test_a_numeric_pin_matches_a_numeric_snapshot():
    snapshot = {"orders": TableShape({"_id": "text", "price": "decimal"})}

    verdict = judge_document_shape(
        snapshot, measure({"_id": "objectid", "price": "int32"}, pins={"price": "numeric"}), FULL
    )

    assert not verdict.halts


@pytest.mark.parametrize("mode", [FULL, INCREMENTAL])
def test_a_retyped_column_always_counts(mode):
    verdict = judge_document_shape(
        SNAPSHOT, measure({**ORDER, "qty": "string", "items": [{"sku": "int64"}]}), mode
    )

    assert messages(verdict) == {
        "orders": ["qty retyped (bigint -> text)"],
        "orders__items": ["sku retyped (text -> bigint)"],
    }
    assert verdict.halts


def test_a_column_missing_from_every_document_is_dropped_on_full_refresh_only():
    documents = [{"_id": "objectid", "items": [{"sku": "string"}]}] * 10

    assert messages(judge_document_shape(SNAPSHOT, measure(*documents), FULL)) == {
        "orders": ["qty dropped"]
    }
    assert not judge_document_shape(SNAPSHOT, measure(*documents), INCREMENTAL).halts


@pytest.mark.parametrize("mode", [FULL, INCREMENTAL])
def test_a_column_in_only_some_documents_never_counts(mode):
    documents = [ORDER] * 3 + [{"_id": "objectid", "items": [{"sku": "string"}]}] * 7

    assert not judge_document_shape(SNAPSHOT, measure(*documents), mode).halts


def test_a_column_seen_only_as_null_is_neither_dropped_nor_retyped():
    verdict = judge_document_shape(SNAPSHOT, measure({**ORDER, "qty": "null"}), FULL)

    assert not verdict.halts


def test_a_missing_child_table_on_full_refresh_drops_all_its_columns():
    verdict = judge_document_shape(SNAPSHOT, measure({"_id": "objectid", "qty": "int64"}), FULL)

    assert messages(verdict) == {
        "orders__items": ["_adops_parent_id dropped", "_adops_position_1 dropped", "sku dropped"]
    }


def test_a_missing_child_table_on_incremental_is_not_counted():
    verdict = judge_document_shape(
        SNAPSHOT, measure({"_id": "objectid", "qty": "int64"}), INCREMENTAL
    )

    assert not verdict.halts


@pytest.mark.parametrize(
    ("documents", "table"),
    [
        ([{"_id": "objectid", "qty": "int64"}], "orders__items"),
        ([{"_id": "objectid", "items": [{"sku": "string"}]}] * 10, "orders"),
    ],
    ids=["absent-child-table", "missing-column"],
)
def test_what_an_incremental_batch_lacks_is_dropped_only_on_full_refresh(documents, table):
    incremental = judge_document_shape(SNAPSHOT, measure(*documents), INCREMENTAL)
    full_refresh = judge_document_shape(SNAPSHOT, measure(*documents), FULL)

    assert (incremental.changes, incremental.halts) == ({}, False)
    assert list(full_refresh.changes) == [table]
    assert {change.kind for change in full_refresh.changes[table]} == {BreakingChangeKind.DROPPED}
    assert full_refresh.halts


def test_added_columns_and_new_child_tables_are_fine():
    verdict = judge_document_shape(
        SNAPSHOT, measure({**ORDER, "note": "string", "tags": ["string"]}), FULL
    )

    assert not verdict.halts


def test_collisions_misfits_and_mixed_types_are_problems_even_without_a_snapshot():
    facts = measure(
        {"_id": "objectid", "userName": "string", "user_name": "string", "price": "string"},
        {"_id": "objectid", "price": "string", "qty": "int32", "items": [{"n": "bool"}]},
        {"_id": "objectid", "qty": "double", "items": [{"n": "string"}]},
        pins={"price": "numeric"},
    )

    verdict = judge_document_shape({}, facts, FULL)

    assert verdict.changes == {}
    assert verdict.problems == (
        "orders: fields userName and user_name all become column user_name;"
        " give them different names with rename:",
        f"orders.price is pinned numeric but _id {HEX} has a string there (2 rows in all)",
        "orders.qty has more than one type in this run (bigint, double precision);"
        " pin one with columns:",
        "orders__items.n has more than one type in this run (boolean, text); pin one with columns:",
    )
    assert verdict.halts


def test_a_three_way_collision_lists_every_field():
    facts = measure(
        {"_id": "objectid", "userName": "string", "user_name": "string", "UserName": "string"}
    )

    (problem,) = judge_document_shape({}, facts, FULL).problems
    assert problem.startswith("orders: fields userName, user_name and UserName all become")


def test_a_single_misfit_names_its_document_without_a_count():
    tally = DocumentTally(DocumentSettings(table="orders", pins={"price": "numeric"}))
    tally.add({"_id": "string", "price": "bool"}, document_label("string", None, 4))

    (problem,) = judge_document_shape({}, tally.facts(CollectionKind.NORMAL), FULL).problems
    assert problem == "orders.price is pinned numeric but document #4 in this run has a bool there"


def test_child_table_checks_are_the_key_and_list_item_checks_only():
    assert CHILD_TABLE_CHECKS == (
        CheckName.KEY_UNIQUE,
        CheckName.KEY_NOT_NULL,
        CheckName.SOURCE_NOT_EMPTY,
        CheckName.ROWS_MATCH_LIST_ITEMS,
    )
    assert CheckName.NO_ROW_LOSS not in CHILD_TABLE_CHECKS
    assert CheckName.ROW_COUNT_MATCHES not in CHILD_TABLE_CHECKS


def no_skip(_check: str) -> None:
    return None


def test_child_table_checks_pass():
    facts = measure({"_id": "objectid", "items": [{"sku": "string"}, {"sku": "string"}]})

    results = evaluate_child_table_checks(
        "orders__items",
        facts,
        ChildLoadFacts(rows_written=2, duplicate_keys=0, null_keys=0),
        no_skip,
    )

    assert [(r.check, r.table, r.status) for r in results] == [
        (check, "orders__items", CheckStatus.PASS) for check in CHILD_TABLE_CHECKS
    ]


def test_child_table_checks_fail_with_counts_only():
    facts = measure({"_id": "objectid"})

    results = evaluate_child_table_checks(
        "orders__items",
        facts,
        ChildLoadFacts(rows_written=3, duplicate_keys=2, null_keys=1),
        no_skip,
    )

    assert [r.message for r in results] == [
        "orders__items: key_unique failed — 2 duplicate Child key values in the Warehouse",
        "orders__items: key_not_null failed — 1 rows with an empty Child key in the Warehouse",
        "orders__items: source_not_empty failed — no list items in the Source",
        "orders__items: rows_match_list_items failed — 3 rows written,"
        " the documents had 0 list items",
    ]
    assert all(r.status is CheckStatus.FAIL for r in results)


def test_child_table_checks_can_be_skipped_with_a_reason():
    facts = measure({"_id": "objectid", "items": []})

    results = evaluate_child_table_checks(
        "orders__items",
        facts,
        ChildLoadFacts(rows_written=0, duplicate_keys=0, null_keys=0),
        lambda check: "carts may be empty" if check == CheckName.SOURCE_NOT_EMPTY else None,
    )

    statuses = {r.check: r.status for r in results}
    assert statuses[CheckName.SOURCE_NOT_EMPTY] is CheckStatus.SKIPPED


def every_message(verdict: DocumentVerdict, checks) -> list[str]:
    changed = [c.message for found in verdict.changes.values() for c in found]
    return [*changed, *verdict.problems, *(r.message for r in checks)]


@pytest.mark.parametrize("mode", [FULL, INCREMENTAL])
def test_no_message_ever_carries_a_document_value(mode):
    # The tally only ever sees type tags, so a value can reach a message only by being
    # passed where a tag or label belongs; feed the sentinel to every such slot.
    snapshot = {"orders": TableShape({"_id": "text", "qty": "bigint", "price": "numeric"})}
    tally = DocumentTally(DocumentSettings(table="orders", pins={"price": "numeric"}))
    tally.add(
        {"_id": "string", "qty": "string", "price": "string", "a": "int32", "A": "string"},
        document_label("string", SENTINEL, 1),
    )
    tally.add(
        {"_id": "objectid", "price": {"amount": "string"}, "items": [{"sku": "int32"}]},
        document_label("objectid", f"{SENTINEL}0000000000000000", 2),
    )
    facts = tally.facts(CollectionKind.NORMAL)
    verdict = judge_document_shape(snapshot, facts, mode)
    checks = evaluate_child_table_checks("orders__items", facts, ChildLoadFacts(5, 1, 1), no_skip)

    found = every_message(verdict, checks)
    assert len(found) >= 6
    assert not [message for message in found if SENTINEL in message]
