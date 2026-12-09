import pytest

from adops.domain.branch_environment import canonical_step_json, step_fingerprint
from adops.domain.checks import SourceFacts
from adops.domain.document_shape import CollectionKind, DocumentFacts, TableFacts
from adops.domain.errors import PipelineValidationError
from adops.domain.loader import ensure_sources_defined, load_pipeline, load_project_settings
from adops.domain.pii import (
    EnvironmentKind,
    PiiTreatment,
    environment_kind,
    first_keep_sync_index,
    has_keep_column,
    likely_pii_name,
    loaded_shape,
    parse_pii_settings,
    source_column_names,
    table_treatments,
    tightened_columns,
    treatment,
    unmarked_likely_pii,
    unmarked_source_pii,
    whole_column_treatments,
    written_column_names,
)
from adops.domain.pipeline import Pipeline, SyncStep, SyncTable
from adops.domain.redaction import (
    BUILTIN_RULES,
    Redaction,
    RedactionRule,
    RedactSetting,
    UnknownRedactionRule,
    merge_rules,
    resolve,
)
from adops.domain.schema_snapshot import TableShape

DROP, HASH, RAW = PiiTreatment.DROP, PiiTreatment.HASH, PiiTreatment.RAW
STAGE, PROD, DEV, BRANCH, OTHER = (
    EnvironmentKind.STAGE,
    EnvironmentKind.PROD,
    EnvironmentKind.DEV,
    EnvironmentKind.BRANCH,
    EnvironmentKind.OTHER,
)
PRIMARY_KEY = "is the primary key; merge loads need it as it is, so pii cannot be set on it"
CURSOR = "is the Incremental cursor; Incremental reads need it as it is, so pii cannot be set on it"
MONGODB_ID = "is the document _id; merge loads need it as it is, so pii cannot be set on it"
TYPE_PIN = "has a type pin in columns; remove the pin or the pii setting"
RENAME_TARGET = "is a renamed column; remove the rename or the pii setting"
# step_fingerprint of STEP_WITHOUT_PII, computed before SyncTable had a pii field.
FINGERPRINT_BEFORE_PII = "38e1ce7234aaf7a629c7d49c681f4053e0c9b864c510dd629206e17464135cad"


@pytest.mark.parametrize(
    ("setting", "kind", "expected"),
    [
        ("drop", STAGE, DROP),
        ("drop", PROD, DROP),
        ("drop", DEV, DROP),
        ("drop", BRANCH, DROP),
        ("hash", STAGE, HASH),
        ("hash", PROD, HASH),
        ("hash", DEV, HASH),
        ("hash", BRANCH, HASH),
        ("keep", STAGE, RAW),
        ("keep", PROD, RAW),
        ("keep", DEV, HASH),
        ("keep", BRANCH, HASH),
    ],
)
def test_each_setting_gets_its_treatment_in_each_environment_kind(setting, kind, expected):
    assert treatment(setting, kind) is expected


@pytest.mark.parametrize(
    ("name", "is_branch", "kind"),
    [
        ("stage", False, STAGE),
        ("prod", False, PROD),
        ("dev", False, DEV),
        ("stage", True, BRANCH),
        ("br_feature_x", True, BRANCH),
        ("br_feature_x", False, OTHER),
        ("qa", False, OTHER),
        ("production", False, OTHER),
        ("Stage", False, OTHER),
        ("prod2", False, OTHER),
    ],
)
def test_the_environment_kind_comes_from_the_exact_name_and_the_branch_flag(name, is_branch, kind):
    assert environment_kind(name, is_branch) is kind


@pytest.mark.parametrize(
    ("name", "is_branch"),
    [("stage", True), ("br_feature_x", True), ("qa", False), ("production", False)],
)
def test_keep_is_hashed_outside_a_non_branch_stage_or_prod(name, is_branch):
    assert treatment("keep", environment_kind(name, is_branch)) is HASH


def customers(**settings: object) -> SyncTable:
    return SyncTable(name="customers", mode="full_refresh", primary_key="id", **settings)


def test_table_treatments_lists_only_the_columns_that_do_not_load_as_they_are():
    table = customers(pii={"email": "hash", "ssn": "drop", "name": "keep"})

    assert table_treatments(table, STAGE) == {"email": HASH, "ssn": DROP}
    assert table_treatments(table, DEV) == {"email": HASH, "ssn": DROP, "name": HASH}
    assert table_treatments(customers(), DEV) == {}


EMAIL_RULES = RedactSetting(redact=["email"])
EMAIL_REDACTION = Redaction((("email", BUILTIN_RULES["email"]),))


@pytest.mark.parametrize("kind", list(EnvironmentKind))
def test_a_redact_setting_is_the_same_redaction_in_every_environment_kind(kind):
    assert treatment(EMAIL_RULES, kind) == EMAIL_REDACTION


def test_table_treatments_maps_a_redact_column_to_its_redaction_never_to_a_hash():
    table = customers(pii={"notes": EMAIL_RULES, "ssn": "drop", "name": "keep"})

    for kind in (STAGE, DEV):
        treatments = table_treatments(table, kind)
        assert treatments["notes"] == EMAIL_REDACTION
        assert treatments["notes"] is not HASH
    assert "name" not in table_treatments(table, STAGE)


def test_table_treatments_resolves_redact_columns_against_the_given_rule_library():
    ticket = RedactionRule(pattern=r"TCK-\d+")
    library, _ = merge_rules({"ticket": ticket, "email": ticket})
    table = customers(pii={"notes": RedactSetting(redact=["ticket", "email"])})

    assert table_treatments(table, PROD, library) == {
        "notes": resolve(["ticket", "email"], library)
    }
    with pytest.raises(UnknownRedactionRule, match="ticket"):
        table_treatments(table, PROD)


def test_whole_column_treatments_leave_redact_columns_out_without_looking_up_their_rules():
    table = customers(
        pii={"notes": RedactSetting(redact=["not_a_rule"]), "ssn": "drop", "name": "keep"}
    )

    assert whole_column_treatments(table, STAGE) == {"ssn": DROP}
    assert whole_column_treatments(table, DEV) == {"ssn": DROP, "name": HASH}


def test_only_a_keep_entry_makes_a_keep_column():
    assert has_keep_column(customers(pii={"name": "keep"})) is True
    assert has_keep_column(customers(pii={"email": "hash", "ssn": "drop"})) is False
    assert has_keep_column(customers()) is False
    assert has_keep_column(customers(pii={"notes": RedactSetting(redact=["email"])})) is False


SHAPE = TableShape({"id": "bigint", "email": "text", "age": "bigint", "ssn": "text"})


def test_loaded_shape_removes_dropped_columns_and_types_hashed_ones_text():
    shape = loaded_shape(SHAPE, {"ssn": DROP, "age": HASH, "orders__items.x": HASH})

    assert dict(shape.columns) == {"id": "bigint", "email": "text", "age": "text"}


def test_loaded_shape_keeps_a_redact_columns_own_type():
    assert loaded_shape(SHAPE, {"email": EMAIL_REDACTION, "ssn": DROP}).columns == {
        "id": "bigint",
        "email": "text",
        "age": "bigint",
    }


def test_loaded_shape_is_unchanged_without_treatments():
    assert loaded_shape(SHAPE, {}) == SHAPE


def test_loaded_shape_applies_child_table_keys_to_that_child_table_only():
    child = TableShape({"_dlt_id": "text", "x": "bigint", "y": "bigint", "age": "bigint"})
    treatments = {"orders__items.x": HASH, "orders__items.y": DROP, "age": DROP}

    shape = loaded_shape(child, treatments, child_table="orders__items")

    assert dict(shape.columns) == {"_dlt_id": "text", "x": "text", "age": "bigint"}
    assert loaded_shape(child, treatments, child_table="orders__other") == child


def sync(name: str, pii: dict[str, str] | None = None) -> dict:
    table = {"name": "customers", "mode": "full_refresh", "primary_key": "id"}
    if pii is not None:
        table["pii"] = pii
    return {"type": "sync", "name": name, "source": "shop", "tables": [table]}


TRANSFORM = {"type": "transform", "name": "models", "project": "dbt"}


def steps_of(*steps: dict) -> list:
    return Pipeline.model_validate({"name": "shop", "steps": list(steps)}).steps


def test_the_first_keep_sync_step_is_found_after_steps_before_it():
    steps = steps_of(
        sync("plain"), TRANSFORM, sync("hashed", {"email": "hash"}), sync("kept", {"n": "keep"})
    )

    assert first_keep_sync_index(steps) == 3


def test_no_keep_column_means_no_branch_resync():
    assert first_keep_sync_index(steps_of(sync("a", {"email": "hash", "ssn": "drop"}))) is None
    assert first_keep_sync_index(steps_of(sync("a", {"notes": {"redact": ["email"]}}))) is None
    assert first_keep_sync_index(steps_of(sync("a"), TRANSFORM)) is None


STEP_WITHOUT_PII = {
    "name": "sync_shop",
    "source": "shop",
    "tables": [
        {"name": "customers", "mode": "incremental", "primary_key": "id", "cursor": "updated_at"}
    ],
}


def fingerprint(step: dict, pii: dict[str, str] | None = None) -> str:
    data = {**step, "tables": [dict(table) for table in step["tables"]]}
    if pii is not None:
        data["tables"][0]["pii"] = pii
    return step_fingerprint(canonical_step_json(SyncStep.model_validate(data)), {})


def test_a_table_without_pii_dumps_no_pii_key_and_keeps_its_old_fingerprint():
    assert "pii" not in customers().model_dump()
    assert fingerprint(STEP_WITHOUT_PII) == FINGERPRINT_BEFORE_PII


def test_setting_or_changing_pii_changes_the_step_fingerprint():
    hashed = fingerprint(STEP_WITHOUT_PII, {"email": "hash"})
    dropped = fingerprint(STEP_WITHOUT_PII, {"email": "drop"})
    redacted = fingerprint(STEP_WITHOUT_PII, {"email": {"redact": ["email"]}})
    reordered = fingerprint(STEP_WITHOUT_PII, {"email": {"redact": ["phone", "email"]}})

    assert len({FINGERPRINT_BEFORE_PII, hashed, dropped, redacted, reordered}) == 5


# canonical_step_json of a Sync Step with pii: {email: hash}, as written before redact existed.
HASHED_STEP_JSON = (
    '{"name":"sync_shop","source":"shop","tables":[{"checks":[],"cursor":"updated_at",'
    '"mode":"incremental","name":"customers","pii":{"email":"hash"},"primary_key":"id",'
    '"skip_checks":null}],"type":"sync"}'
)
# step_fingerprint of HASHED_STEP_JSON, computed before redact existed.
FINGERPRINT_HASHED = "c846b72435659729f7d58e0a580a117d2b662d6c3edd12b29afb18b960fc3a2c"


def test_a_string_pii_setting_dumps_byte_identically_to_before_redact_existed():
    data = {
        **STEP_WITHOUT_PII,
        "tables": [{**STEP_WITHOUT_PII["tables"][0], "pii": {"email": "hash"}}],
    }
    step = SyncStep.model_validate(data)

    assert canonical_step_json(step) == HASHED_STEP_JSON
    assert fingerprint(STEP_WITHOUT_PII, {"email": "hash"}) == FINGERPRINT_HASHED


def table_yaml(settings: str, mode: str = "full_refresh", primary_key: str = "id") -> str:
    return (
        "name: shop_sync\nsteps:\n  - name: sync_shop\n    source: shop\n    tables:\n"
        f"      - name: orders\n        mode: {mode}\n        primary_key: {primary_key}\n"
        + settings
    )


def problems_of(text: str) -> tuple[str, ...]:
    with pytest.raises(PipelineValidationError) as caught:
        load_pipeline(text)
    return caught.value.problems


REDACT = "{redact: [email]}"


@pytest.mark.parametrize("setting", ["drop", "hash", "keep", REDACT])
def test_pii_on_the_primary_key_is_refused_for_every_setting(setting):
    assert problems_of(table_yaml(f"        pii: {{id: {setting}}}\n")) == (
        f"steps[0].tables[0].pii.id: {PRIMARY_KEY}",
    )


@pytest.mark.parametrize("setting", ["hash", REDACT])
def test_pii_on_the_incremental_cursor_is_refused(setting):
    settings = f"        cursor: updated_at\n        pii: {{updated_at: {setting}}}\n"
    text = table_yaml(settings, "incremental")

    assert problems_of(text) == (f"steps[0].tables[0].pii.updated_at: {CURSOR}",)


@pytest.mark.parametrize("value", ["mask", "3", "[email]", "null"])
def test_a_pii_value_outside_its_two_forms_gets_one_problem(value):
    assert problems_of(table_yaml(f"        pii: {{email: {value}}}\n")) == (
        "steps[0].tables[0].pii.email: must be drop, hash, keep or {redact: [rule names]}",
    )


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ("{redact: []}", "pii.email.redact: List should have at least 1 item"),
        ("{redact: ['']}", "pii.email.redact[0]: String should have at least 1 character"),
        ("{redact: [email], extra: 1}", "pii.email.extra: Extra inputs are not permitted"),
        ("{}", "pii.email.redact: Field required"),
    ],
    ids=["no-rules", "empty-name", "extra-key", "no-redact-key"],
)
def test_a_redact_setting_needs_at_least_one_rule_name_and_nothing_else(value, problem):
    (found,) = problems_of(table_yaml(f"        pii: {{email: {value}}}\n"))

    assert found.startswith("steps[0].tables[0]." + problem)


def test_a_redact_setting_loads_in_its_listed_order_beside_the_string_settings():
    pipeline = load_pipeline(
        table_yaml("        pii: {notes: {redact: [phone, email]}, ssn: drop}\n")
    )

    assert pipeline.steps[0].tables[0].pii == {
        "notes": RedactSetting(redact=["phone", "email"]),
        "ssn": "drop",
    }


def test_pii_settings_that_are_not_a_mapping_are_left_to_the_model():
    assert parse_pii_settings(None) is None
    assert parse_pii_settings(["email"]) == ["email"]
    setting = RedactSetting(redact=["email"])
    assert parse_pii_settings({"notes": setting}) == {"notes": setting}


def test_a_dotted_pii_key_must_name_a_column_of_a_child_table():
    assert problems_of(table_yaml("        pii: {'customers__x.email': hash}\n")) == (
        "steps[0].tables[0].pii.customers__x.email: "
        "must name a Child table of this table, such as orders__items",
    )


SOURCES = """
environments:
  dev:
    warehouse: {type: duckdb, path: dev.duckdb}
    sources:
      docs: {type: mongodb, connection_string_env: DOCS_MONGO, database: d}
      shop: {type: mysql, host: h, port: 3306, database: d, user: u, password_env: SHOP_PW}
"""


def one_table(table: str, source: str = "docs") -> str:
    return f"name: p\nsteps:\n  - name: s\n    source: {source}\n    tables:\n      - {table}\n"


def source_problems(table: str, source: str = "docs") -> tuple[str, ...]:
    environment = load_project_settings(SOURCES).environments["dev"]
    pipeline = load_pipeline(one_table(table, source))
    try:
        ensure_sources_defined(pipeline, environment)
    except PipelineValidationError as error:
        return error.problems
    return ()


def test_a_mongodb_child_table_pii_key_passes_the_source_check():
    table = (
        "{name: orders, mode: full_refresh, primary_key: _id,"
        " pii: {'orders__items.x': hash, email: keep, phone: drop}}"
    )

    assert source_problems(table) == ()


def test_a_mongodb_incremental_cursor_with_pii_is_refused():
    table = "{name: orders, mode: incremental, primary_key: _id, cursor: at, pii: {at: hash}}"

    assert problems_of(one_table(table)) == (f"steps[0].tables[0].pii.at: {CURSOR}",)


@pytest.mark.parametrize("setting", ["hash", REDACT])
def test_pii_on_mongodb_id_is_refused_as_the_primary_key(setting):
    table = f"{{name: orders, mode: full_refresh, primary_key: _id, pii: {{_id: {setting}}}}}"

    assert problems_of(one_table(table)) == (f"steps[0].tables[0].pii._id: {PRIMARY_KEY}",)


@pytest.mark.parametrize("setting", ["drop", REDACT])
def test_pii_on_mongodb_id_is_refused_when_another_column_is_the_primary_key(setting):
    table = f"{{name: orders, mode: full_refresh, primary_key: code, pii: {{_id: {setting}}}}}"

    assert source_problems(table) == (
        "steps[0].tables[0].primary_key: must be _id for a mongodb Source",
        f"steps[0].tables[0].pii._id: {MONGODB_ID}",
    )


@pytest.mark.parametrize("setting", ["hash", REDACT])
@pytest.mark.parametrize("key", ["price", "orders__items.qty"])
def test_pii_on_a_mongodb_type_pinned_column_is_refused(key, setting):
    table = (
        "{name: orders, mode: full_refresh, primary_key: _id,"
        f" columns: {{'{key}': bigint}}, pii: {{'{key}': {setting}}}}}"
    )

    assert source_problems(table) == (f"steps[0].tables[0].pii.{key}: {TYPE_PIN}",)


@pytest.mark.parametrize(
    ("rename", "key"),
    [
        ("{userName: login}", "login"),
        ("{customer.userName: login}", "customer__login"),
        ("{customer: buyer, customer.userName: login}", "buyer__login"),
        ("{items.skuCode: sku}", "orders__items.sku"),
    ],
)
@pytest.mark.parametrize("setting", ["hash", REDACT])
def test_pii_on_a_mongodb_rename_target_is_refused(rename, key, setting):
    table = (
        f"{{name: orders, mode: full_refresh, primary_key: _id, rename: {rename},"
        f" pii: {{'{key}': {setting}}}}}"
    )

    assert source_problems(table) == (f"steps[0].tables[0].pii.{key}: {RENAME_TARGET}",)


def test_a_child_table_pii_key_is_only_for_mongodb_sources():
    table = "{name: orders, mode: full_refresh, primary_key: id, pii: {'orders__x.y': hash}}"

    assert source_problems(table, source="shop") == (
        "steps[0].tables[0].pii.orders__x.y: only for mongodb Sources; Source shop is mysql",
    )


@pytest.mark.parametrize(
    "name",
    [
        "email",
        "user_email",
        "EmailAddress",
        "PHONE",
        "phone_number",
        "ssn",
        "home_address",
        "birth_date",
        "first_name",
        "last_name",
        "ip",
        "client_ip",
        "passport_no",
        "orders__items.email",
        "firstName",
        "IPAddress",
        "userIP",
        "customer.contact.mobile",
        "dob",
    ],
)
def test_a_name_with_a_personal_data_token_is_likely_pii(name):
    assert likely_pii_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "zip",
        "ship_date",
        "tip",
        "description",
        "recipient_id",
        "membership",
        "shipped",
        "id",
        "updated_at",
        "name",
        "file_name",
        "first_order",
        "",
    ],
)
def test_personal_data_letters_inside_another_word_are_not_likely_pii(name):
    assert not likely_pii_name(name)


def pii_table(**fields):
    return SyncTable(name="customers", mode="full_refresh", primary_key="id", **fields)


@pytest.mark.parametrize("setting", ["drop", "hash", "keep", RedactSetting(redact=["email"])])
def test_a_column_with_any_pii_setting_is_not_unmarked(setting):
    table = pii_table(pii={"email": setting})

    assert unmarked_likely_pii(table, ["id", "email", "phone"]) == ["phone"]


def test_unmarked_likely_pii_names_are_sorted_and_unique():
    table = pii_table()

    assert unmarked_likely_pii(table, ["phone", "amount", "email", "phone"]) == ["email", "phone"]


def test_a_pii_setting_on_an_object_covers_its_sub_columns_only():
    table = SyncTable(
        name="orders",
        mode="full_refresh",
        primary_key="_id",
        pii={"contact": "hash", "orders__items.who": "drop"},
    )
    names = [
        "contact__email",
        "contact_email",
        "orders__items.who__phone",
        "orders__items.phone",
        "address",
    ]

    assert unmarked_likely_pii(table, names) == ["address", "contact_email", "orders__items.phone"]


def test_written_column_names_gathers_every_name_the_yaml_writes():
    table = SyncTable.model_validate(
        {
            "name": "orders",
            "mode": "incremental",
            "primary_key": "_id",
            "cursor": "updated_at",
            "checks": [
                {"type": "not_null", "column": "email"},
                {"type": "min_rows", "count": 1},
                {"type": "freshness", "column": "updated_at", "max_age_hours": 1},
            ],
            "columns": {"price": "decimal", "orders__items.qty": "bigint"},
            "rename": {"customer.Phone": "tel"},
            "child_keys": {"orders__items": ["sku", "ip"]},
        }
    )

    assert written_column_names(table) == {
        "_id",
        "updated_at",
        "email",
        "price",
        "orders__items.qty",
        "customer__tel",
        "orders__items.sku",
        "orders__items.ip",
    }


def document_source_facts():
    facts = DocumentFacts(
        "orders",
        CollectionKind.NORMAL,
        {
            "orders": TableFacts(2, {"_id": "text", "email": "text"}, {"_id": 2, "email": 2}),
            "orders__items": TableFacts(3, {"phone": "text"}, {"phone": 3, "qty": 3}),
        },
    )
    return SourceFacts(True, frozenset({"_id", "email"}), document=facts)


def test_source_column_names_keys_child_table_columns_by_their_child_table():
    assert source_column_names(document_source_facts()) == {
        "_id",
        "email",
        "orders__items.phone",
        "orders__items.qty",
    }


def test_unmarked_source_pii_qualifies_main_table_columns_and_skips_unreported_tables():
    orders = SyncTable(name="orders", mode="full_refresh", primary_key="_id")
    missing = SyncTable(name="customers", mode="full_refresh", primary_key="id")

    found = unmarked_source_pii([orders, missing], {"orders": document_source_facts()})

    assert found == ["orders.email", "orders__items.phone"]


HASH, DROP, RAW = PiiTreatment.HASH, PiiTreatment.DROP, PiiTreatment.RAW


@pytest.mark.parametrize(
    ("recorded", "current", "expected"),
    [
        ({}, {"email": HASH}, {"email"}),
        ({}, {"email": DROP}, {"email"}),
        ({"email": HASH}, {"email": DROP}, {"email"}),
        ({"email": RAW}, {"email": HASH}, {"email"}),
        ({"email": HASH}, {}, set()),
        ({"email": DROP}, {"email": HASH}, set()),
        ({"email": HASH}, {"email": HASH}, set()),
        (None, {"email": HASH}, {"email"}),
        (None, {}, set()),
        ({"phone": DROP}, {"email": HASH, "phone": DROP}, {"email"}),
    ],
    ids=[
        "raw-to-hash",
        "raw-to-drop",
        "hash-to-drop",
        "recorded-raw-to-hash",
        "hash-to-raw",
        "drop-to-hash",
        "unchanged",
        "none-record",
        "none-record-no-pii",
        "column-missing-from-record",
    ],
)
def test_tightened_columns_are_the_ones_now_treated_more_strictly(recorded, current, expected):
    assert tightened_columns(recorded, current) == expected


@pytest.mark.parametrize(
    ("recorded", "current", "expected"),
    [
        ({"notes": EMAIL_REDACTION}, {"notes": EMAIL_REDACTION}, set()),
        ({}, {"notes": EMAIL_REDACTION}, set()),
        (None, {"notes": EMAIL_REDACTION, "email": HASH}, {"email"}),
        ({"notes": EMAIL_REDACTION}, {"notes": HASH}, {"notes"}),
        ({"notes": DROP}, {"notes": EMAIL_REDACTION}, set()),
    ],
    ids=[
        "redaction-both",
        "redaction-new",
        "beside-hash",
        "redaction-to-hash",
        "drop-to-redaction",
    ],
)
def test_tightened_columns_never_ranks_a_redaction(recorded, current, expected):
    assert tightened_columns(recorded, current) == expected
