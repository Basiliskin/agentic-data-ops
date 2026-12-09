from typing import Any

import pytest

from adops.application.pii_cleanup import (
    in_step_order,
    snapshot_treatments,
    tables_to_reload,
    tables_to_reload_for_redaction,
    tables_to_reload_for_tightening,
)
from adops.domain.pii import EnvironmentKind, PiiTreatment
from adops.domain.pipeline import SyncStep, SyncTable
from adops.domain.redaction import BUILTIN_RULES, RedactionRule, merge_rules, resolve
from adops.domain.schema_snapshot import BreakingChange, BreakingChangeKind

STAGE, PROD, DEV, BRANCH, OTHER = (
    EnvironmentKind.STAGE,
    EnvironmentKind.PROD,
    EnvironmentKind.DEV,
    EnvironmentKind.BRANCH,
    EnvironmentKind.OTHER,
)


def dropped(column: str, previous: str = "text") -> BreakingChange:
    return BreakingChange(column, BreakingChangeKind.DROPPED, previous)


def retyped(column: str, current: str = "text", previous: str = "bigint") -> BreakingChange:
    return BreakingChange(column, BreakingChangeKind.RETYPED, previous, current)


def table(name: str, pii: dict[str, Any] | None = None) -> SyncTable:
    return SyncTable(name=name, mode="full_refresh", primary_key="id", pii=pii)


def step(*tables: SyncTable) -> SyncStep:
    return SyncStep(name="shop", source="shop", tables=list(tables))


def test_an_accepted_drop_of_a_drop_column_reloads_its_table():
    found = {"customers": (dropped("email"),)}

    assert tables_to_reload(step(table("customers", {"email": "drop"})), found, STAGE) == (
        "customers",
    )


def test_an_accepted_retype_to_text_of_a_hash_column_reloads_its_table():
    found = {"orders": (retyped("amount"),)}

    assert tables_to_reload(step(table("orders", {"amount": "hash"})), found, PROD) == ("orders",)


def test_a_column_the_source_removed_does_not_reload_the_table():
    found = {"customers": (dropped("phone"),)}

    assert tables_to_reload(step(table("customers", {"email": "drop"})), found, STAGE) == ()


def test_a_table_without_pii_never_reloads():
    assert tables_to_reload(step(table("customers")), {"customers": (dropped("email"),)}, DEV) == ()


@pytest.mark.parametrize("kind", [STAGE, PROD])
def test_keep_loads_raw_in_stage_and_prod_so_nothing_reloads(kind):
    found = {"customers": (retyped("email", previous="varchar"),)}

    assert tables_to_reload(step(table("customers", {"email": "keep"})), found, kind) == ()


@pytest.mark.parametrize("kind", [DEV, BRANCH, OTHER])
def test_keep_hashes_outside_stage_and_prod_so_its_retype_reloads(kind):
    found = {"customers": (retyped("email", previous="varchar"),)}

    assert tables_to_reload(step(table("customers", {"email": "keep"})), found, kind) == (
        "customers",
    )


def test_a_child_table_change_reloads_its_main_table_once():
    orders = table("orders", {"orders__items.x": "hash", "orders__items.y": "drop"})
    found = {"orders__items": (retyped("x"), dropped("y"))}

    assert tables_to_reload(step(orders), found, STAGE) == ("orders",)


def test_a_main_and_child_change_on_one_table_reloads_it_once():
    orders = table("orders", {"email": "drop", "orders__items.x": "hash"})
    found = {"orders": (dropped("email"),), "orders__items": (retyped("x"),)}

    assert tables_to_reload(step(orders), found, STAGE) == ("orders",)


def test_a_child_column_named_like_a_main_column_is_not_the_main_column():
    orders = table("orders", {"x": "hash"})

    assert tables_to_reload(step(orders), {"orders__items": (retyped("x"),)}, STAGE) == ()


def test_a_table_with_a_pii_change_and_a_plain_drop_is_reloaded_once():
    found = {"customers": (dropped("phone"), dropped("email"))}

    assert tables_to_reload(step(table("customers", {"email": "drop"})), found, STAGE) == (
        "customers",
    )


def test_a_hash_column_retyped_to_something_other_than_text_does_not_reload():
    found = {"orders": (retyped("amount", current="double", previous="bigint"),)}

    assert tables_to_reload(step(table("orders", {"amount": "hash"})), found, STAGE) == ()


def test_a_hash_column_dropped_by_the_source_does_not_reload():
    found = {"orders": (dropped("amount"),)}

    assert tables_to_reload(step(table("orders", {"amount": "hash"})), found, STAGE) == ()


def test_a_drop_column_that_was_retyped_does_not_reload():
    found = {"orders": (retyped("amount"),)}

    assert tables_to_reload(step(table("orders", {"amount": "drop"})), found, STAGE) == ()


def test_only_the_tables_with_pii_changes_reload_in_step_order():
    tables = (
        table("orders", {"amount": "hash"}),
        table("customers", {"email": "drop"}),
        table("payments", {"card": "hash"}),
    )
    found = {"customers": (dropped("email"),), "orders": (retyped("amount"),)}

    assert tables_to_reload(step(*tables), found, STAGE) == ("orders", "customers")


def test_a_change_on_a_table_outside_the_step_reloads_nothing():
    found = {"payments": (dropped("email"),)}

    assert tables_to_reload(step(table("customers", {"email": "drop"})), found, STAGE) == ()


def test_no_accepted_changes_reload_nothing():
    assert tables_to_reload(step(table("customers", {"email": "drop"})), {}, STAGE) == ()


HASH, DROP = PiiTreatment.HASH, PiiTreatment.DROP


def test_a_column_newly_hashed_without_a_breaking_change_reloads_its_table():
    found = tables_to_reload_for_tightening(
        step(table("customers", {"email": "hash"})), {"customers": {}}, {}, STAGE
    )

    assert found == ("customers",)


def test_a_table_with_no_saved_snapshot_is_never_a_tightening():
    found = tables_to_reload_for_tightening(
        step(table("customers", {"email": "hash"})), {}, {}, STAGE
    )

    assert found == ()


def test_a_snapshot_saved_before_treatments_were_recorded_counts_as_no_treatment():
    customers = step(table("customers", {"email": "hash"}))

    assert tables_to_reload_for_tightening(customers, {"customers": None}, {}, STAGE) == (
        "customers",
    )
    assert (
        tables_to_reload_for_tightening(step(table("customers")), {"customers": None}, {}, STAGE)
        == ()
    )


@pytest.mark.parametrize("change", [dropped("email"), retyped("email")], ids=["dropped", "retyped"])
def test_a_tightened_column_with_a_breaking_change_stays_on_the_breaking_change_path(change):
    found = tables_to_reload_for_tightening(
        step(table("customers", {"email": "drop"})),
        {"customers": {"email": HASH}},
        {"customers": (change,)},
        STAGE,
    )

    assert found == ()


def test_a_breaking_change_on_another_column_does_not_hide_a_tightening():
    found = tables_to_reload_for_tightening(
        step(table("customers", {"email": "hash"})),
        {"customers": {}},
        {"customers": (dropped("phone"),)},
        STAGE,
    )

    assert found == ("customers",)


def test_a_loosened_or_unchanged_treatment_reloads_nothing():
    customers = step(table("customers", {"email": "hash", "phone": "drop"}))

    assert (
        tables_to_reload_for_tightening(
            customers, {"customers": {"email": HASH, "phone": DROP, "ssn": DROP}}, {}, STAGE
        )
        == ()
    )


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        (STAGE, ()),
        (PROD, ()),
        (DEV, ("customers",)),
        (BRANCH, ("customers",)),
        (OTHER, ("customers",)),
    ],
)
def test_keep_tightens_only_where_it_hashes(kind, expected):
    customers = step(table("customers", {"email": "keep"}))

    assert tables_to_reload_for_tightening(customers, {"customers": {}}, {}, kind) == expected


def test_two_tightened_child_tables_pick_their_main_table_once():
    orders = step(
        table(
            "orders",
            {"orders__items.sku": "hash", "orders__notes.text": "hash"},
        ),
        table("refunds"),
    )
    recorded = {"orders": {}, "orders__items": {}, "orders__notes": {}, "refunds": {}}

    assert tables_to_reload_for_tightening(orders, recorded, {}, STAGE) == ("orders",)


def test_a_child_table_breaking_change_is_matched_on_that_child_table():
    orders = step(table("orders", {"orders__items.sku": "hash", "email": "hash"}))
    recorded = {"orders": {"email": HASH}, "orders__items": {}}

    assert (
        tables_to_reload_for_tightening(
            orders, recorded, {"orders__items": (retyped("sku"),)}, STAGE
        )
        == ()
    )


def test_a_snapshot_of_another_steps_table_is_ignored():
    found = tables_to_reload_for_tightening(
        step(table("customers", {"email": "hash"})), {"suppliers": {}}, {}, STAGE
    )

    assert found == ()


def test_snapshot_treatments_are_each_loaded_tables_own_columns():
    orders = step(table("orders", {"email": "hash", "orders__items.sku": "drop"}))

    assert snapshot_treatments(orders, "orders", DEV) == {"email": HASH}
    assert snapshot_treatments(orders, "orders__items", DEV) == {"sku": DROP}
    assert snapshot_treatments(orders, "suppliers", DEV) == {}


def test_snapshot_treatments_prefer_the_table_named_exactly():
    tables = step(
        table("orders", {"orders__items.sku": "drop"}), table("orders__items", {"sku": "hash"})
    )

    assert snapshot_treatments(tables, "orders__items", DEV) == {"sku": HASH}


def test_in_step_order_merges_table_names_once_in_step_order():
    tables = step(table("a"), table("b"), table("c"))

    assert in_step_order(tables, ("c",), ("a", "c")) == ("a", "c")


TICKET = RedactionRule(pattern=r"TCK-\d+")
RULES, _ = merge_rules({"ticket": TICKET})


def redacted(*names: str, rules=RULES):
    return resolve(names, rules)


def redact(*names: str) -> dict[str, list[str]]:
    return {"redact": list(names)}


def reload_for_redaction(tables: SyncStep, recorded, rules=RULES, kind=STAGE):
    return tables_to_reload_for_redaction(tables, recorded, kind, rules)


def test_snapshot_treatments_save_a_redact_columns_rules():
    customers = step(table("customers", {"note": redact("ticket", "email"), "ssn": "hash"}))

    assert snapshot_treatments(customers, "customers", STAGE, RULES) == {
        "note": redacted("ticket", "email"),
        "ssn": HASH,
    }


def test_a_redaction_identical_to_the_saved_one_reloads_nothing():
    customers = step(table("customers", {"note": redact("ticket", "email")}))
    recorded = {"customers": snapshot_treatments(customers, "customers", STAGE, RULES)}

    assert reload_for_redaction(customers, recorded) == ()


@pytest.mark.parametrize(
    ("saved", "current"),
    [
        (("email",), ("email", "ticket")),
        (("email", "ticket"), ("email",)),
        (("email", "ticket"), ("ticket", "email")),
    ],
    ids=["rule-added", "rule-removed", "rules-reordered"],
)
def test_any_change_to_a_redact_columns_rules_reloads_its_table(saved, current):
    customers = step(table("customers", {"note": redact(*current)}))

    assert reload_for_redaction(customers, {"customers": {"note": redacted(*saved)}}) == (
        "customers",
    )


def test_an_edited_rule_pattern_reloads_the_tables_that_use_it():
    customers = step(table("customers", {"note": redact("ticket")}), table("orders"))
    edited, _ = merge_rules({"ticket": RedactionRule(pattern=r"TICKET-\d+")})

    assert reload_for_redaction(customers, {"customers": {"note": redacted("ticket")}}, edited) == (
        "customers",
    )


def test_an_edited_built_in_replacement_reloads():
    customers = step(table("customers", {"note": redact("email")}))
    hashing = RedactionRule.model_validate(
        {**BUILTIN_RULES["email"].model_dump(), "replace": "hash"}
    )
    rules, _ = merge_rules({"email": hashing})

    assert reload_for_redaction(customers, {"customers": {"note": redacted("email")}}, rules) == (
        "customers",
    )


def test_a_removed_redaction_reloads_its_table():
    customers = step(table("customers"))

    assert reload_for_redaction(customers, {"customers": {"note": redacted("email")}}) == (
        "customers",
    )


@pytest.mark.parametrize("saved", [None, {}, {"note": HASH}], ids=["no-record", "empty", "hash"])
def test_a_redact_column_not_saved_as_redacted_reloads_its_table(saved):
    customers = step(table("customers", {"note": redact("email")}))

    assert reload_for_redaction(customers, {"customers": saved}) == ("customers",)


def test_a_redact_column_on_a_table_never_loaded_reloads_nothing():
    customers = step(table("customers", {"note": redact("email")}))

    assert reload_for_redaction(customers, {}) == ()


def test_a_child_table_rule_edit_reloads_its_main_table():
    orders = step(table("orders", {"orders__items.note": redact("ticket")}), table("refunds"))
    recorded = {"orders": {}, "orders__items": {"note": redacted("ticket")}, "refunds": {}}
    edited, _ = merge_rules({"ticket": RedactionRule(pattern=r"T-\d+")})

    assert reload_for_redaction(orders, recorded) == ()
    assert reload_for_redaction(orders, recorded, edited) == ("orders",)


def test_a_snapshot_of_another_steps_table_is_no_redaction_change():
    customers = step(table("customers", {"note": redact("email")}))

    assert reload_for_redaction(customers, {"suppliers": None}) == ()


def test_whole_column_treatments_play_no_part_in_the_redaction_comparison():
    customers = step(table("customers", {"email": "keep", "ssn": "drop"}))

    assert reload_for_redaction(customers, {"customers": {"email": HASH}}) == ()


def test_a_loosened_hash_column_still_reloads_nothing_beside_a_redact_column():
    customers = step(table("customers", {"email": "keep", "note": redact("email")}))
    recorded = {"customers": {"email": HASH, "note": redacted("email")}}

    assert tables_to_reload_for_tightening(customers, recorded, {}, STAGE) == ()
    assert reload_for_redaction(customers, recorded) == ()
