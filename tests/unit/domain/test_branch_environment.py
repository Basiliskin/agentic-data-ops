import dataclasses
import re

import pytest

from adops.domain.branch_environment import (
    SchemaLayout,
    StepReads,
    branch_environment_name,
    canonical_source_json,
    canonical_step_json,
    drop_prefix,
    first_changed_step,
    read_layout,
    saves_stage_fingerprint,
    step_fingerprint,
    uses_raw_schema_var,
)
from adops.domain.environment import CommunitySourceConnection
from adops.domain.errors import PipelineValidationError
from adops.domain.names import IDENTIFIER
from adops.domain.pii import used_rules
from adops.domain.pipeline import Pipeline, Step
from adops.domain.redaction import BUILTIN_RULES, RedactionRule, merge_rules
from adops.infrastructure.staging_load import staging_schema


def loader_companion(name: str, source: str) -> str:
    return SchemaLayout.for_branch(name).raw(source) + "_staging"


@pytest.mark.parametrize(
    ("branch", "expected"),
    [
        ("feature/ABC-12.fix", "br_feature_abc_12_fix"),
        ("main", "br_main"),
        ("--/Hotfix//", "br_hotfix"),
        ("release/1.2.3", "br_release_1_2_3"),
        ("fix-über-bug", "br_fix_ber_bug"),
        ("a__b", "br_a_b"),
        ("Café.Menu ☕", "br_caf_menu"),
    ],
)
def test_branch_names_are_sanitized_into_identifiers(branch, expected):
    name = branch_environment_name(branch, "shop")

    assert name == expected
    assert re.fullmatch(IDENTIFIER, name)


@pytest.mark.parametrize("branch", ["///", "", "---", "☕"])
def test_a_branch_name_without_letters_or_digits_is_a_usage_error(branch):
    with pytest.raises(PipelineValidationError) as error:
        branch_environment_name(branch, "shop")

    assert error.value.problems == (
        "--branch: the branch name has no letters or digits to name a Branch Environment",
    )


@pytest.mark.parametrize("source", ["s", "shop", "x" * 30])
@pytest.mark.parametrize(
    "branch",
    ["a" * 200, "feature/" + "very-long-name-" * 12, "Ünïcødé/" * 30, "x" * 48 + "/" + "y" * 10],
)
def test_long_names_are_cut_so_the_longest_branch_schema_fits_63_bytes(branch, source):
    name = branch_environment_name(branch, source)

    assert len(loader_companion(name, source).encode()) <= 63
    assert re.fullmatch(IDENTIFIER, name)
    assert re.fullmatch(IDENTIFIER, loader_companion(name, source))
    assert not name.endswith("_")
    assert "___" not in loader_companion(name, source)


@pytest.mark.parametrize("source", ["s", "shop", "x" * 30])
def test_a_steps_private_staging_schema_is_as_long_as_the_name_the_budget_reserves(source):
    name = branch_environment_name("a" * 200, source)

    private = staging_schema(
        SchemaLayout.for_branch(name), source, "a_long_pipeline", "a_long_step"
    )

    assert len(private.encode()) == len(loader_companion(name, source).encode()) <= 63
    assert f"__heavy_{source}_" in private


def test_a_name_that_exactly_fits_is_kept_whole():
    source = "shop"
    room = 63 - len("__raw_shop_staging")
    branch = "b" * (room - len("br_"))

    assert branch_environment_name(branch, source) == "br_" + branch
    assert branch_environment_name(branch + "b", source) != "br_" + branch + "b"


def test_two_long_names_differing_only_in_their_last_character_stay_distinct():
    first = branch_environment_name("f" * 199 + "a", "x" * 30)
    second = branch_environment_name("f" * 199 + "b", "x" * 30)

    assert first != second
    assert re.fullmatch(r"br_f+_[0-9a-f]{8}", first)


def test_truncation_never_leaves_a_separator_before_the_hash_suffix():
    branch = "a" * 34 + "/" + "b" * 48
    name = branch_environment_name(branch, "shop")

    assert re.fullmatch(r"br_a+_[0-9a-f]{8}", name)


def test_the_same_branch_always_gets_the_same_name():
    branch = "feature/" + "z" * 100

    assert branch_environment_name(branch, "shop") == branch_environment_name(branch, "shop")


def test_a_source_too_long_to_leave_room_for_a_branch_name_is_reported():
    with pytest.raises(PipelineValidationError) as error:
        branch_environment_name("feature/" + "a" * 40, "s" * 40)

    assert error.value.problems == (
        "sources: a Source name is too long to fit in a Branch Schema of 63 bytes",
    )


def test_a_short_branch_name_fits_beside_a_long_source():
    assert branch_environment_name("ab", "s" * 40) == "br_ab"


def test_the_default_layout_keeps_dev_and_stage_schema_names():
    layout = SchemaLayout.default()

    assert layout.raw("shop") == "raw_shop"
    assert layout.analytics == "analytics"
    assert layout.adops == "adops"


def test_a_branch_layout_prefixes_every_schema_with_the_drop_prefix():
    layout = SchemaLayout.for_branch("br_feature")

    assert layout.raw("shop") == "br_feature__raw_shop"
    assert layout.analytics == "br_feature__analytics"
    assert layout.adops == "br_feature__adops"
    assert drop_prefix("br_feature") == "br_feature__"
    for schema in (layout.raw("shop"), layout.analytics, layout.adops):
        assert schema.startswith(drop_prefix("br_feature"))


def test_a_schema_layout_is_frozen():
    layout = SchemaLayout.default()

    with pytest.raises(dataclasses.FrozenInstanceError):
        layout.prefix = "br_x__"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        layout.analytics = "elsewhere"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("name", "saves"),
    [
        ("stage", True),
        ("Stage", False),
        ("br_stage", False),
        ("stage_test", False),
        ("prod", True),
        ("Prod", False),
        ("br_prod", False),
        ("dev", False),
    ],
)
def test_only_the_environments_named_exactly_stage_or_prod_save_fingerprints(name, saves):
    assert saves_stage_fingerprint(name) is saves


def shop_pipeline(*step_names: str) -> Pipeline:
    steps = {
        "sync_shop": {
            "type": "sync",
            "name": "sync_shop",
            "source": "shop",
            "tables": [{"name": "orders", "mode": "full_refresh", "primary_key": "id"}],
        },
        "sync_crm": {
            "type": "sync",
            "name": "sync_crm",
            "source": "crm",
            "tables": [{"name": "leads", "mode": "full_refresh", "primary_key": "id"}],
        },
        "transform": {"type": "transform", "name": "transform", "project": "dbt"},
        "push": {
            "type": "reverse_sync",
            "name": "push",
            "model": "customer_stats",
            "target": "crm",
            "target_table": "customers",
            "key": "id",
            "mapping": {"id": "id"},
        },
    }
    return Pipeline.model_validate({"name": "shop", "steps": [steps[name] for name in step_names]})


BRANCH = SchemaLayout.for_branch("br_x")


def test_rebuilding_from_the_first_step_reads_only_branch_schemas_after_each_rebuild():
    steps = shop_pipeline("sync_shop", "transform", "push").steps

    assert read_layout(BRANCH, 0, steps) == {
        "sync_shop": StepReads({"shop": "raw_shop"}, "analytics"),
        "transform": StepReads({"shop": "br_x__raw_shop"}, "analytics"),
        "push": StepReads({"shop": "br_x__raw_shop"}, "br_x__analytics"),
    }


def test_a_transform_after_an_unchanged_sync_reads_stage_raw_then_push_reads_branch_analytics():
    steps = shop_pipeline("sync_shop", "transform", "push").steps

    assert read_layout(BRANCH, 1, steps) == {
        "transform": StepReads({"shop": "raw_shop"}, "analytics"),
        "push": StepReads({"shop": "raw_shop"}, "br_x__analytics"),
    }


def test_a_reverse_sync_after_an_unchanged_transform_reads_stage_analytics():
    steps = shop_pipeline("sync_shop", "transform", "push").steps

    assert read_layout(BRANCH, 2, steps) == {
        "push": StepReads({"shop": "raw_shop"}, "analytics"),
    }


def test_only_the_rebuilt_sources_move_to_branch_raw_schemas():
    steps = shop_pipeline("sync_shop", "sync_crm", "transform").steps

    assert read_layout(BRANCH, 1, steps)["transform"] == StepReads(
        {"shop": "raw_shop", "crm": "br_x__raw_crm"}, "analytics"
    )


def test_nothing_runs_when_the_first_changed_index_is_past_the_last_step():
    steps = shop_pipeline("sync_shop", "transform").steps

    assert read_layout(BRANCH, 2, steps) == {}


def test_canonical_step_json_sorts_keys_and_includes_defaults():
    (step,) = shop_pipeline("push").steps

    text = canonical_step_json(step)

    assert text.startswith('{"delete_missing":false,"key":"id",')
    assert '"max_change_share":0.5' in text


STEP_JSON = '{"name":"transform","project":"dbt","type":"transform"}'
FILES = {"models/a.sql": b"select 1\n", "dbt_project.yml": b"name: shop\n"}


def test_a_fingerprint_ignores_file_order():
    reordered = dict(reversed(list(FILES.items())))

    assert step_fingerprint(STEP_JSON, FILES) == step_fingerprint(STEP_JSON, reordered)


def test_a_fingerprint_ignores_crlf_line_endings():
    windows = {"models/a.sql": b"select 1\r\n", "dbt_project.yml": b"name: shop\r\n"}

    assert step_fingerprint(STEP_JSON, FILES) == step_fingerprint(STEP_JSON, windows)


def test_a_fingerprint_is_a_sha256_hex_digest_and_stable():
    fingerprint = step_fingerprint(STEP_JSON, FILES)

    assert re.fullmatch(r"[0-9a-f]{64}", fingerprint)
    assert fingerprint == step_fingerprint(STEP_JSON, dict(FILES))


@pytest.mark.parametrize(
    ("step_json", "files"),
    [
        (STEP_JSON, {**FILES, "models/a.sql": b"select 2\n"}),
        (STEP_JSON, {"models/b.sql": b"select 1\n", "dbt_project.yml": b"name: shop\n"}),
        (STEP_JSON.replace('"dbt"', '"dbt2"'), FILES),
        (STEP_JSON, {**FILES, "macros/m.sql": b""}),
        (STEP_JSON, {"dbt_project.yml": b"name: shop\n"}),
    ],
    ids=["changed byte", "renamed file", "changed step field", "added empty file", "removed file"],
)
def test_a_fingerprint_changes_with_any_real_change(step_json, files):
    assert step_fingerprint(step_json, files) != step_fingerprint(STEP_JSON, FILES)


def test_moving_bytes_across_a_file_boundary_changes_the_fingerprint():
    before = {"a.sql": b"select 1; select", "b.sql": b" 2"}
    after = {"a.sql": b"select 1;", "b.sql": b" select 2"}

    assert step_fingerprint(STEP_JSON, before) != step_fingerprint(STEP_JSON, after)


def test_moving_bytes_between_a_path_and_its_content_changes_the_fingerprint():
    assert step_fingerprint(STEP_JSON, {"a.sq": b"lselect"}) != step_fingerprint(
        STEP_JSON, {"a.sql": b"select"}
    )


def test_moving_bytes_between_the_step_json_and_a_file_changes_the_fingerprint():
    assert step_fingerprint("{}a", {"b": b""}) != step_fingerprint("{}", {"ab": b""})


STAGE_FINGERPRINTS = {"sync_shop": "f1", "transform": "f2", "push": "f3"}


def test_no_step_changed_when_every_step_matches_stage():
    current = [("sync_shop", "f1"), ("transform", "f2"), ("push", "f3")]

    assert first_changed_step(current, STAGE_FINGERPRINTS) is None


def test_the_first_step_with_a_different_fingerprint_is_the_first_changed_step():
    current = [("sync_shop", "f1"), ("transform", "f2-edited"), ("push", "f3-edited")]

    assert first_changed_step(current, STAGE_FINGERPRINTS) == 1


def test_a_step_stage_has_never_run_is_changed():
    current = [("sync_shop", "f1"), ("new_step", "f9"), ("transform", "f2"), ("push", "f3")]

    assert first_changed_step(current, STAGE_FINGERPRINTS) == 1


def test_a_renamed_step_is_changed():
    current = [("sync_shop", "f1"), ("transform_v2", "f2"), ("push", "f3")]

    assert first_changed_step(current, STAGE_FINGERPRINTS) == 1


def test_two_swapped_steps_with_unchanged_content_are_changed_from_the_first_moved_one():
    current = [("transform", "f2"), ("sync_shop", "f1"), ("push", "f3")]

    assert first_changed_step(current, STAGE_FINGERPRINTS) == 0


def test_every_step_is_changed_when_stage_has_no_fingerprints():
    assert first_changed_step([("sync_shop", "f1")], {}) == 0


def test_a_step_appended_after_stage_last_step_is_changed():
    current = [("sync_shop", "f1"), ("transform", "f2"), ("push", "f3"), ("extra", "f4")]

    assert first_changed_step(current, STAGE_FINGERPRINTS) == 3


def test_removing_stage_trailing_steps_leaves_nothing_to_rebuild():
    current = [("sync_shop", "f1"), ("transform", "f2")]

    assert first_changed_step(current, STAGE_FINGERPRINTS) is None


def test_removing_a_middle_step_changes_the_steps_after_it():
    current = [("sync_shop", "f1"), ("push", "f3")]

    assert first_changed_step(current, STAGE_FINGERPRINTS) == 1


@pytest.mark.parametrize(
    ("files", "uses"),
    [
        (
            {"models/sources.yml": b"schema: \"{{ var('adops_raw_schema_shop', 'raw_shop') }}\""},
            True,
        ),
        ({"models/sources.yaml": b"schema: \"{{ var('adops_raw_schema_shop') }}\""}, True),
        ({"models/sources.yml": b"schema: raw_shop"}, False),
        ({"models/sources.yml": b"var('adops_raw_schema_shop_eu')"}, False),
        ({"models/sources.yml": b"var('adops_raw_schema_sho')"}, False),
        ({"models/model.sql": b"var('adops_raw_schema_shop')"}, False),
        ({}, False),
    ],
    ids=["yml", "yaml", "hard-coded", "longer source", "shorter source", "sql file", "empty"],
)
def test_a_dbt_project_uses_the_raw_schema_var_only_from_a_yml_file(files, uses):
    assert uses_raw_schema_var(files, "shop") is uses


def test_the_raw_schema_var_check_escapes_the_source_name():
    files = {"sources.yml": b"var('adops_raw_schema_aXb')"}

    assert uses_raw_schema_var(files, "a.b") is False
    assert uses_raw_schema_var(files, "aXb") is True


ORDERS_SYNC_FINGERPRINT = "c4d33e5001482b8bc6bc3bc2052b12b4ee43c246fccbd14c367852a77ed9181a"


def orders_sync(**table: str) -> Step:
    (step,) = Pipeline.model_validate(
        {
            "name": "shop",
            "schedule": "hourly",
            "steps": [
                {
                    "type": "sync",
                    "name": "sync_shop",
                    "source": "shop",
                    "tables": [
                        {"name": "orders", "mode": "full_refresh", "primary_key": "id", **table}
                    ],
                }
            ],
        }
    ).steps
    return step


@pytest.mark.parametrize("stale_after", [None, "1m", "2d"])
def test_a_stale_limit_leaves_the_sync_step_fingerprint_unchanged(stale_after):
    table = {} if stale_after is None else {"stale_after": stale_after}
    step_json = canonical_step_json(orders_sync(**table))

    assert "stale_after" not in step_json
    assert '"cursor":null' in step_json
    assert '"skip_checks":null' in step_json
    assert step_fingerprint(step_json, {}) == ORDERS_SYNC_FINGERPRINT


ORDERS_SYNC_JSON = (
    '{"name":"sync_shop","source":"shop","tables":[{"checks":[],"cursor":null,'
    '"mode":"full_refresh","name":"orders","primary_key":"id","skip_checks":null}],'
    '"type":"sync"}'
)


def test_a_sql_sync_step_json_has_no_document_settings():
    assert canonical_step_json(orders_sync()) == ORDERS_SYNC_JSON


@pytest.mark.parametrize(
    "setting",
    [
        {"columns": {"price": "numeric"}},
        {"rename": {"userName": "user_name"}},
        {"max_depth": 0},
        {"child_keys": {"orders__items": ["sku"]}},
    ],
)
def test_a_document_setting_changes_the_sync_step_fingerprint(setting):
    step_json = canonical_step_json(orders_sync(**setting))

    assert step_fingerprint(step_json, {}) != ORDERS_SYNC_FINGERPRINT


# step_fingerprint(STEP_JSON, FILES), computed before Redaction Rules existed.
TRANSFORM_FINGERPRINT = "e6bda2cf39d0d094312b47b60388118986e11f8d9ce0ddb808614edaccf78ba1"


@pytest.mark.parametrize("no_rules", [None, {}])
def test_a_step_naming_no_rules_keeps_its_earlier_fingerprint(no_rules):
    assert step_fingerprint(STEP_JSON, FILES, no_rules) == TRANSFORM_FINGERPRINT
    assert step_fingerprint(ORDERS_SYNC_JSON, {}, no_rules) == ORDERS_SYNC_FINGERPRINT


def redacting_sync(*names: str) -> Step:
    return orders_sync(pii={"notes": {"redact": list(names)}})


def sync_fingerprint(step: Step, user_rules: dict[str, RedactionRule] | None = None) -> str:
    library, _ = merge_rules(user_rules)
    return step_fingerprint(canonical_step_json(step), {}, used_rules(step, library))


def test_editing_a_used_rules_pattern_changes_the_step_fingerprint():
    step = redacting_sync("ticket")
    before = sync_fingerprint(step, {"ticket": RedactionRule(pattern=r"TCK-\d+")})
    after = sync_fingerprint(step, {"ticket": RedactionRule(pattern=r"TCK-\d{4}")})

    assert before != after


def test_overriding_a_built_in_rule_changes_only_the_steps_that_name_it():
    email, phone = redacting_sync("email"), redacting_sync("phone")
    override = {"email": RedactionRule(pattern=r"[a-z]+@example[.]com")}

    assert sync_fingerprint(email, override) != sync_fingerprint(email)
    assert sync_fingerprint(phone, override) == sync_fingerprint(phone)


def test_a_rule_no_step_names_changes_no_fingerprint():
    unused = {"ticket": RedactionRule(pattern=r"TCK-\d+")}

    for step in (redacting_sync("email", "phone"), orders_sync()):
        assert sync_fingerprint(step, unused) == sync_fingerprint(step)


def test_the_used_rules_are_those_every_redact_column_names_child_tables_included():
    step = orders_sync(
        pii={
            "notes": {"redact": ["email", "card"]},
            "orders__items.note": {"redact": ["phone"]},
            "ssn": "drop",
        }
    )

    assert used_rules(step, BUILTIN_RULES) == {
        name: BUILTIN_RULES[name] for name in ("card", "email", "phone")
    }


def test_a_rule_missing_from_the_library_is_left_for_the_pii_plan_to_report():
    assert used_rules(redacting_sync("ticket", "email"), BUILTIN_RULES) == {
        "email": BUILTIN_RULES["email"]
    }


def test_a_transform_step_uses_no_rules():
    (transform,) = Pipeline.model_validate(
        {"name": "shop", "steps": [{"type": "transform", "name": "build", "project": "dbt"}]}
    ).steps

    assert used_rules(transform, BUILTIN_RULES) == {}


@pytest.mark.parametrize("no_source", [None, ""])
def test_a_step_without_a_community_source_keeps_its_earlier_fingerprint(no_source):
    assert step_fingerprint(ORDERS_SYNC_JSON, {}, None, no_source) == ORDERS_SYNC_FINGERPRINT
    assert step_fingerprint(STEP_JSON, FILES, source_json=no_source) == TRANSFORM_FINGERPRINT
    assert step_fingerprint(STEP_JSON, FILES) == step_fingerprint(
        STEP_JSON, FILES, source_json=None
    )


def test_a_community_source_part_changes_the_fingerprint():
    assert step_fingerprint(STEP_JSON, FILES, source_json="{}") != TRANSFORM_FINGERPRINT
    assert step_fingerprint(ORDERS_SYNC_JSON, {}, source_json="{}") != ORDERS_SYNC_FINGERPRINT


def test_the_source_part_comes_after_the_rules_so_rule_digests_stay_apart():
    rules = {"email": BUILTIN_RULES["email"]}
    with_rules = step_fingerprint(ORDERS_SYNC_JSON, {}, rules)

    assert step_fingerprint(ORDERS_SYNC_JSON, {}, rules, None) == with_rules
    assert step_fingerprint(ORDERS_SYNC_JSON, {}, rules, "{}") != with_rules


def faker(**settings: object) -> CommunitySourceConnection:
    return CommunitySourceConnection.model_validate(
        {
            "type": "airbyte",
            "connector": "source-faker",
            "version": "7.2.4",
            "config": {"count": 100, "seed": 1, "api_token_env": "FAKER_TOKEN"},
            **settings,
        }
    )


def test_canonical_source_json_is_sorted_compact_and_keeps_reference_names():
    assert canonical_source_json(faker()) == (
        '{"config":{"api_token_env":"FAKER_TOKEN","count":100,"seed":1},'
        '"connector":"source-faker","type":"airbyte","version":"7.2.4"}'
    )


def test_a_manifest_source_json_names_the_manifest_and_not_a_connector():
    manifest = CommunitySourceConnection.model_validate(
        {"type": "airbyte", "manifest": "connectors/api.yaml", "version": "6.48.0"}
    )

    assert canonical_source_json(manifest) == (
        '{"config":{},"manifest":"connectors/api.yaml","type":"airbyte","version":"6.48.0"}'
    )


def test_equal_settings_written_in_another_key_order_give_the_same_source_json():
    reordered = faker(config={"seed": 1, "api_token_env": "FAKER_TOKEN", "count": 100})

    assert canonical_source_json(reordered) == canonical_source_json(faker())


@pytest.mark.parametrize(
    "change",
    [
        {"version": "7.2.5"},
        {"connector": "source-faker-2"},
        {"config": {"count": 200, "seed": 1, "api_token_env": "FAKER_TOKEN"}},
        {"config": {"count": 100, "seed": 1, "api_token_env": "OTHER_TOKEN"}},
    ],
)
def test_any_community_setting_change_changes_the_source_json(change):
    assert canonical_source_json(faker(**change)) != canonical_source_json(faker())
