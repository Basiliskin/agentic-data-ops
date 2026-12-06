import pytest
from dlt.common.normalizers.naming.snake_case import NamingConvention

from adops.domain.document_shape import (
    DOCUMENT_TYPES,
    TYPE_TAGS,
    WAREHOUSE_TYPES,
    CollectionKind,
    Collision,
    DocumentFacts,
    DocumentSettings,
    DocumentTally,
    Misfit,
    TableFacts,
    child_table_name,
    column_name,
    document_label,
    is_child_table,
    pin_fits,
    snake_case,
    warehouse_type,
)
from adops.domain.schema_snapshot import normalize_column_type

HEX = "65f0a1b2c3d4e5f601234567"


def measure(*outlines, kind=CollectionKind.NORMAL, **settings) -> DocumentFacts:
    tally = DocumentTally(DocumentSettings(table="orders", **settings))
    for index, outline in enumerate(outlines, start=1):
        tally.add(outline, document_label("int32", None, index))
    return tally.facts(kind)


def test_every_mapped_warehouse_type_is_already_normalized():
    for tag, kind in WAREHOUSE_TYPES.items():
        assert normalize_column_type(kind) == kind, tag


def test_type_map_covers_every_tag_and_uses_the_normalized_spellings():
    assert {tag: warehouse_type(tag) for tag in TYPE_TAGS} == {
        "objectid": "text",
        "string": "text",
        "int32": "bigint",
        "int64": "bigint",
        "double": "double precision",
        "decimal128": "numeric",
        "bool": "boolean",
        "date": "timestamp",
        "null": None,
    }
    assert warehouse_type("json") == "json"
    assert DOCUMENT_TYPES == {
        "text",
        "bigint",
        "double precision",
        "numeric",
        "boolean",
        "timestamp",
        "json",
    }


def test_unknown_tag_is_refused():
    with pytest.raises(ValueError, match="unknown document type tag 'binary'"):
        warehouse_type("binary")


@pytest.mark.parametrize(
    ("pinned", "fitting", "misfitting"),
    [
        ("text", {"objectid", "string"}, {"int32", "date", "object"}),
        ("bigint", {"int32", "int64"}, {"double", "string"}),
        ("double precision", {"int32", "int64", "double"}, {"decimal128", "string"}),
        ("numeric", {"int32", "int64", "double", "decimal128"}, {"string", "bool"}),
        ("boolean", {"bool"}, {"int32"}),
        ("timestamp", {"date"}, {"string"}),
        ("json", {"string", "object", "list", "json", "int64"}, set()),
    ],
)
def test_pin_fit(pinned, fitting, misfitting):
    assert all(pin_fits(pinned, tag) for tag in fitting | {"null"})
    assert not any(pin_fits(pinned, tag) for tag in misfitting)


@pytest.mark.parametrize(
    "name",
    [
        "userName",
        "user_name",
        "UserID",
        "HTTPServer",
        "price ",
        "a-b",
        "a+b*c",
        "x@y|z",
        "1st",
        "trailing__",
        "a__b",
        "naïve",
        "already_snake",
    ],
)
def test_snake_case_matches_dlt_naming(name):
    assert snake_case(name) == NamingConvention().normalize_identifier(name)


def test_names_for_columns_and_child_tables():
    assert column_name(("customer", "address", "zipCode")) == "customer__address__zip_code"
    assert child_table_name("Orders", ("items", "options")) == "orders__items__options"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("orders__items", True),
        ("orders__items__options", True),
        ("orders_items", False),
        ("ordersx__items", False),
        ("orders__", False),
        ("orders____x", False),
        ("orders_archive__x", False),
        ("orders", False),
    ],
)
def test_is_child_table(name, expected):
    assert is_child_table(name, "orders") is expected


def test_is_child_table_uses_the_snake_case_main_table():
    assert is_child_table("user_events__items", "userEvents")


@pytest.mark.parametrize(
    ("id_tag", "id_hex", "expected"),
    [
        ("objectid", HEX, f"_id {HEX}"),
        ("objectid", None, "document #7 in this run"),
        ("objectid", "alice@example.com", "document #7 in this run"),
        ("string", HEX, "document #7 in this run"),
        ("int64", None, "document #7 in this run"),
    ],
)
def test_document_label(id_tag, id_hex, expected):
    assert document_label(id_tag, id_hex, 7) == expected


def test_nested_fields_flatten_into_double_underscore_columns():
    facts = measure({"_id": "objectid", "customer": {"address": {"city": "string"}}})

    assert facts.tables["orders"].column_types == {
        "_id": "text",
        "customer__address__city": "text",
    }
    assert facts.documents_read == 1
    assert facts.child_tables == ()


def test_list_becomes_child_table_with_parent_id_and_position_keys():
    facts = measure(
        {"_id": "objectid", "items": [{"sku": "string", "qty": "int32"}, {"sku": "string"}]}
    )

    items = facts.tables["orders__items"]
    assert items.rows == 2
    assert facts.list_items_read("orders__items") == 2
    assert items.column_types == {
        "_adops_parent_id": "text",
        "_adops_position_1": "bigint",
        "sku": "text",
        "qty": "bigint",
    }
    assert items.presence == {
        "_adops_parent_id": 2,
        "_adops_position_1": 2,
        "sku": 2,
        "qty": 1,
    }
    assert "items" not in facts.tables["orders"].presence


def test_list_inside_a_list_item_is_a_depth_two_child_table():
    facts = measure({"_id": "int64", "items": [{"options": [{"code": "string"}]}]})

    assert facts.child_tables == ("orders__items", "orders__items__options")
    assert facts.tables["orders__items__options"].column_types == {
        "_adops_parent_id": "bigint",
        "_adops_position_1": "bigint",
        "_adops_position_2": "bigint",
        "code": "text",
    }


def test_lists_and_objects_past_max_depth_stay_json():
    facts = measure(
        {
            "_id": "objectid",
            "items": [{"options": [{"extras": [{"name": "string"}], "meta": {"a": "string"}}]}],
        }
    )

    options = facts.tables["orders__items__options"].column_types
    assert options["extras"] == "json"
    assert options["meta"] == "json"
    assert "orders__items__options__extras" not in facts.tables


def test_max_depth_zero_keeps_every_list_and_object_as_json():
    facts = measure(
        {"_id": "objectid", "customer": {"name": "string"}, "items": [{"sku": "string"}]},
        max_depth=0,
    )

    assert facts.tables["orders"].column_types == {
        "_id": "text",
        "customer": "json",
        "items": "json",
    }
    assert facts.child_tables == ()


def test_scalar_list_items_load_into_a_value_column_and_inner_lists_as_json():
    facts = measure({"_id": "objectid", "tags": ["string", "string", ["string"]]})

    tags = facts.tables["orders__tags"]
    assert tags.rows == 3
    assert tags.column_types["value"] == "text"
    assert tags.mixed_types == {"value": ("json", "text")}


def test_named_child_keys_replace_the_position_columns():
    facts = measure(
        {"_id": "objectid", "items": [{"sku": "string"}]},
        child_keys={"orders__items": ("_id", "sku")},
    )

    assert facts.tables["orders__items"].column_types == {
        "_adops_parent_id": "text",
        "sku": "text",
    }


def test_parent_id_type_follows_the_documents_id():
    without_id = measure({"items": ["int32"]})
    object_id = measure({"_id": {"region": "string"}, "items": ["int32"]})

    assert "_adops_parent_id" not in without_id.tables["orders__items"].column_types
    assert without_id.tables["orders__items"].presence["_adops_parent_id"] == 1
    assert object_id.tables["orders__items"].column_types["_adops_parent_id"] == "json"


def test_two_fields_with_the_same_snake_case_name_collide():
    facts = measure(
        {"_id": "objectid", "userName": "string"}, {"_id": "objectid", "user_name": "string"}
    )

    assert facts.collisions == (Collision("orders", "user_name", ("userName", "user_name")),)


def test_collision_inside_one_document_and_inside_a_child_table():
    facts = measure(
        {
            "_id": "objectid",
            "userName": "string",
            "user_name": "string",
            "items": [{"_adops_parent_id": "string"}],
        }
    )

    assert facts.collisions == (
        Collision("orders", "user_name", ("userName", "user_name")),
        Collision("orders__items", "_adops_parent_id", ("(Child key)", "items._adops_parent_id")),
    )


def test_rename_is_applied_before_naming_so_it_resolves_a_collision():
    facts = measure(
        {"_id": "objectid", "userName": "string", "user_name": "string"},
        rename={"userName": "user_name_camel"},
    )

    assert facts.collisions == ()
    assert set(facts.tables["orders"].column_types) == {"_id", "user_name", "user_name_camel"}


def test_rename_reaches_nested_fields_and_list_fields():
    facts = measure(
        {"_id": "objectid", "customer": {"eMail": "string"}, "lines": [{"skuCode": "string"}]},
        rename={"customer.eMail": "contact", "lines": "items", "lines.skuCode": "sku"},
    )

    assert "customer__contact" in facts.tables["orders"].column_types
    assert "sku" in facts.tables["orders__items"].column_types


def test_partly_present_fields_are_counted_per_document():
    facts = measure(
        {"_id": "objectid", "note": "string"},
        {"_id": "objectid"},
        {"_id": "objectid", "note": "null"},
    )

    main = facts.tables["orders"]
    assert main.rows == 3
    assert main.presence["note"] == 2
    assert main.column_types["note"] == "text"


def test_a_field_seen_only_as_null_is_present_without_a_type():
    facts = measure({"_id": "objectid", "deleted_at": "null"})

    assert facts.tables["orders"].presence["deleted_at"] == 1
    assert "deleted_at" not in facts.tables["orders"].column_types


def test_mixed_types_in_one_run_are_recorded():
    facts = measure({"_id": "objectid", "price": "int32"}, {"_id": "objectid", "price": "double"})

    assert facts.tables["orders"].mixed_types == {"price": ("bigint", "double precision")}
    assert facts.tables["orders"].column_types["price"] == "bigint"


def test_a_pin_sets_the_column_type_and_accepts_fitting_tags():
    facts = measure(
        {"_id": "objectid", "price": "int32", "items": [{"qty": "int64"}]},
        {"_id": "objectid", "price": "decimal128", "items": [{"qty": "double"}]},
        pins={"price": "numeric", "orders__items.qty": "double precision"},
    )

    assert facts.tables["orders"].column_types["price"] == "numeric"
    assert facts.tables["orders"].mixed_types == {}
    assert facts.tables["orders__items"].column_types["qty"] == "double precision"
    assert facts.misfits == ()


def test_pin_misfits_name_the_document_by_label_and_count_rows():
    tally = DocumentTally(DocumentSettings(table="orders", pins={"price": "numeric"}))
    tally.add({"_id": "objectid", "price": "string"}, document_label("objectid", HEX, 1))
    tally.add({"_id": "objectid", "price": "string"}, document_label("objectid", HEX, 2))

    assert tally.facts(CollectionKind.NORMAL).misfits == (
        Misfit("orders", "price", "numeric", "string", f"_id {HEX}", 2),
    )


def test_a_json_pin_keeps_an_object_or_list_whole_and_others_misfit():
    facts = measure(
        {"_id": "objectid", "address": {"city": "string"}, "items": [{"sku": "string"}]},
        {"_id": "objectid", "address": "string", "tags": ["string"]},
        pins={"address": "json", "items": "json", "tags": "text"},
    )

    assert facts.tables["orders"].column_types == {
        "_id": "text",
        "address": "json",
        "items": "json",
        "tags": "text",
    }
    assert facts.child_tables == ()
    assert facts.misfits == (
        Misfit("orders", "tags", "text", "list", "document #2 in this run", 1),
    )


def test_facts_record_the_collection_kind_and_an_empty_collection():
    facts = DocumentTally(DocumentSettings(table="events")).facts(CollectionKind.TIME_SERIES)

    assert facts.kind is CollectionKind.TIME_SERIES
    assert facts.documents_read == 0
    assert facts.list_items_read("events__items") == 0
    assert facts.tables == {"events": TableFacts(rows=0, column_types={}, presence={})}
