from datetime import timedelta

import pytest

from adops.domain.branch_environment import canonical_step_json, step_fingerprint
from adops.domain.checks import CHECKS_BY_MODE, CheckName, SyncMode
from adops.domain.errors import PipelineValidationError
from adops.domain.loader import load_pipeline
from adops.domain.pipeline import FreshnessCheck, Pipeline, SyncStep, SyncTable

VALID = """
name: shop_sync
steps:
  - name: sync_shop
    source: shop
    tables:
      - name: customers
        mode: full_refresh
        primary_key: id
      - name: orders
        mode: incremental
        primary_key: id
        cursor: updated_at
"""


def problems_of(text: str) -> tuple[str, ...]:
    with pytest.raises(PipelineValidationError) as caught:
        load_pipeline(text)
    return caught.value.problems


def pipeline_with_tables(tables: str) -> str:
    return f"""
name: shop_sync
steps:
  - name: sync_shop
    source: shop
    tables:
{tables}
"""


def test_valid_pipeline_loads_into_steps_and_tables():
    pipeline = load_pipeline(VALID)

    assert isinstance(pipeline, Pipeline)
    step = pipeline.steps[0]
    assert (step.name, step.source) == ("sync_shop", "shop")
    assert [(t.name, t.mode, t.primary_key, t.cursor) for t in step.tables] == [
        ("customers", SyncMode.FULL_REFRESH, "id", None),
        ("orders", SyncMode.INCREMENTAL, "id", "updated_at"),
    ]


def test_unknown_key_is_rejected_at_its_path():
    text = VALID.replace(
        "        cursor: updated_at", "        cursor: updated_at\n        where: x"
    )

    assert problems_of(text) == ("steps[0].tables[1].where: Extra inputs are not permitted",)


def test_empty_table_list_is_rejected():
    text = pipeline_with_tables("      []")

    assert problems_of(text)[0].startswith("steps[0].tables: List should have at least 1 item")


def test_pipeline_without_steps_is_rejected():
    assert problems_of("name: shop_sync\nsteps: []")[0].startswith("steps: List should have")


@pytest.mark.parametrize("mode", ["full_refresh", "incremental"])
def test_table_without_primary_key_is_rejected(mode):
    text = pipeline_with_tables(f"      - {{name: t, mode: {mode}, cursor: updated_at}}")

    assert problems_of(text) == ("steps[0].tables[0].primary_key: Field required",)


def test_incremental_table_without_cursor_is_rejected():
    text = pipeline_with_tables("      - {name: t, mode: incremental, primary_key: id}")

    assert problems_of(text) == ("steps[0].tables[0].cursor: required for an incremental table",)


def test_mode_other_than_full_refresh_or_incremental_is_rejected():
    text = pipeline_with_tables("      - {name: t, mode: cdc, primary_key: id}")

    assert problems_of(text) == (
        "steps[0].tables[0].mode: Input should be 'full_refresh' or 'incremental'",
    )


def test_duplicate_step_names_are_rejected_at_each_duplicate():
    text = (
        VALID
        + """  - name: sync_shop
    source: shop
    tables:
      - {name: t, mode: full_refresh, primary_key: id}
"""
    )

    assert problems_of(text) == (
        "steps[0].name: another Step already has this name",
        "steps[1].name: another Step already has this name",
    )


@pytest.mark.parametrize("name", ["Sync-Shop", "1st", ""])
def test_step_name_must_be_a_lowercase_identifier(name):
    text = VALID.replace("name: sync_shop", f"name: '{name}'")

    assert problems_of(text)[0].startswith("steps[0].name: String should match pattern")


def test_skip_checks_with_a_reason_is_accepted():
    text = pipeline_with_tables(
        "      - name: t\n"
        "        mode: full_refresh\n"
        "        primary_key: id\n"
        "        skip_checks: {checks: [primary_key_unique], reason: keys repeat by design}"
    )

    table = load_pipeline(text).steps[0].tables[0]

    assert table.skip_reason(CheckName.PRIMARY_KEY_UNIQUE) == "keys repeat by design"
    assert table.skip_reason(CheckName.PRIMARY_KEY_NOT_NULL) is None


def test_skip_checks_without_reason_is_rejected():
    text = pipeline_with_tables(
        "      - {name: t, mode: full_refresh, primary_key: id,"
        " skip_checks: {checks: [primary_key_unique]}}"
    )

    assert problems_of(text) == ("steps[0].tables[0].skip_checks.reason: Field required",)


@pytest.mark.parametrize("reason", ["''", "'   '"])
def test_skip_checks_with_blank_reason_is_rejected(reason):
    text = pipeline_with_tables(
        "      - {name: t, mode: full_refresh, primary_key: id,"
        f" skip_checks: {{checks: [primary_key_unique], reason: {reason}}}}}"
    )

    assert problems_of(text) == (
        "steps[0].tables[0].skip_checks.reason: must explain why these Checks are skipped",
    )


def test_skip_checks_with_an_empty_check_list_is_rejected():
    text = pipeline_with_tables(
        "      - {name: t, mode: full_refresh, primary_key: id,"
        " skip_checks: {checks: [], reason: r}}"
    )

    assert problems_of(text)[0].startswith("steps[0].tables[0].skip_checks.checks: List should")


def test_unknown_check_name_is_rejected_listing_the_allowed_names_without_echoing_it():
    text = pipeline_with_tables(
        "      - {name: t, mode: full_refresh, primary_key: id,"
        " skip_checks: {checks: [primary_key_unique, LEAK-7c1e], reason: r}}"
    )

    (problem,) = problems_of(text)

    assert problem == (
        "steps[0].tables[0].skip_checks.checks[1]: must be a Check declared on this table or one"
        " of: source_tables_exist, source_not_empty, primary_key_unique, primary_key_not_null,"
        " row_count_matches, volume_anomaly"
    )
    assert "LEAK-7c1e" not in problem


@pytest.mark.parametrize(
    ("mode", "check"),
    [
        ("incremental", "row_count_matches"),
        ("full_refresh", "no_row_loss"),
        ("full_refresh", "cursor_not_backwards"),
        ("full_refresh", "rows_match_list_items"),
        ("incremental", "rows_match_list_items"),
    ],
)
def test_skipping_a_check_that_does_not_apply_to_the_mode_is_rejected(mode, check):
    text = pipeline_with_tables(
        f"      - {{name: t, mode: {mode}, primary_key: id, cursor: updated_at,"
        f" skip_checks: {{checks: [primary_key_unique, {check}], reason: r}}}}"
    )

    assert problems_of(text) == (
        f"steps[0].tables[0].skip_checks.checks[1]: does not apply to a {mode} table",
    )


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        (
            SyncMode.FULL_REFRESH,
            (
                "source_tables_exist",
                "source_not_empty",
                "primary_key_unique",
                "primary_key_not_null",
                "row_count_matches",
                "volume_anomaly",
            ),
        ),
        (
            SyncMode.INCREMENTAL,
            (
                "source_tables_exist",
                "source_not_empty",
                "primary_key_unique",
                "primary_key_not_null",
                "no_row_loss",
                "cursor_not_backwards",
                "volume_anomaly",
            ),
        ),
    ],
)
def test_every_applicable_check_is_on_by_default_in_a_fixed_order(mode, expected):
    table = SyncTable(name="t", mode=mode, primary_key="id", cursor="updated_at")

    assert table.applicable_checks() == expected
    assert all(table.skip_reason(check) is None for check in CheckName)


def test_listing_volume_anomaly_changes_no_sync_step_fingerprint():
    step = load_pipeline(VALID).steps[0]

    assert set(SyncTable.model_fields) == {
        "name",
        "mode",
        "primary_key",
        "cursor",
        "checks",
        "skip_checks",
        "stale_after",
        "heavy",
        "columns",
        "rename",
        "max_depth",
        "child_keys",
        "pii",
    }
    assert step_fingerprint(canonical_step_json(step), {}) == (
        "3ce9727214fefb8b90922223d5b63da547caf5a864cb9a7a700a665876e40ff6"
    )


def test_required_columns_are_the_primary_key_and_the_cursor_when_declared():
    assert SyncTable(name="t", mode="full_refresh", primary_key="id").required_columns() == ("id",)
    assert SyncTable(
        name="t", mode="incremental", primary_key="id", cursor="updated_at"
    ).required_columns() == ("id", "updated_at")


ALL_DECLARED = """\
        checks:
          - {type: not_null, column: email}
          - {type: accepted_values, column: status, values: [active, closed, 3]}
          - {type: min_rows, count: 5}
          - {type: freshness, column: updated_at, max_age_hours: 24}"""


def table_with_checks(checks: str, extra: str = "") -> str:
    return pipeline_with_tables(
        f"      - name: t\n        mode: full_refresh\n        primary_key: id\n{extra}{checks}"
    )


def test_a_table_without_declared_checks_has_none():
    table = load_pipeline(VALID).steps[0].tables[0]

    assert table.checks == []
    assert table.declared_check_names() == ()


def test_all_four_declared_check_kinds_load_with_distinct_display_names():
    table = load_pipeline(table_with_checks(ALL_DECLARED)).steps[0].tables[0]

    assert [check.type for check in table.checks] == [
        "not_null",
        "accepted_values",
        "min_rows",
        "freshness",
    ]
    assert table.declared_check_names() == (
        "not_null(email)",
        "accepted_values(status)",
        "min_rows",
        "freshness(updated_at)",
    )
    assert table.checks[1].values == ["active", "closed", 3]
    assert (table.checks[2].count, table.checks[3].max_age_hours) == (5, 24)


def test_declared_checks_on_different_columns_are_both_accepted():
    text = table_with_checks(
        "        checks:\n"
        "          - {type: not_null, column: email}\n"
        "          - {type: not_null, column: status}"
    )

    names = load_pipeline(text).steps[0].tables[0].declared_check_names()

    assert names == ("not_null(email)", "not_null(status)")


def test_the_same_declared_check_on_two_tables_is_accepted():
    text = pipeline_with_tables(
        "      - {name: a, mode: full_refresh, primary_key: id,"
        " checks: [{type: not_null, column: email}]}\n"
        "      - {name: b, mode: full_refresh, primary_key: id,"
        " checks: [{type: not_null, column: email}]}"
    )

    tables = load_pipeline(text).steps[0].tables

    assert [t.declared_check_names() for t in tables] == [("not_null(email)",)] * 2


@pytest.mark.parametrize(
    ("checks", "duplicate_index", "first_index"),
    [
        (
            "[{type: not_null, column: email}, {type: not_null, column: email}]",
            1,
            0,
        ),
        (
            "[{type: min_rows, count: 1}, {type: not_null, column: x}, {type: min_rows, count: 9}]",
            2,
            0,
        ),
        (
            "[{type: accepted_values, column: s, values: [a]},"
            " {type: accepted_values, column: s, values: [b]}]",
            1,
            0,
        ),
        (
            "[{type: freshness, column: u, max_age_hours: 1},"
            " {type: freshness, column: u, max_age_hours: 2}]",
            1,
            0,
        ),
    ],
)
def test_a_repeated_declared_check_is_rejected_at_its_own_index(
    checks, duplicate_index, first_index
):
    text = pipeline_with_tables(
        f"      - {{name: t, mode: full_refresh, primary_key: id, checks: {checks}}}"
    )

    assert problems_of(text) == (
        f"steps[0].tables[0].checks[{duplicate_index}]: the same Check as checks[{first_index}]",
    )


@pytest.mark.parametrize(
    ("check", "problem"),
    [
        (
            "{type: not_null, column: email, where: x}",
            "steps[0].tables[0].checks[0].where: Extra inputs are not permitted",
        ),
        (
            "{type: accepted_values, column: s, values: []}",
            "steps[0].tables[0].checks[0].values: List should have at least 1 item"
            " after validation, not 0",
        ),
        (
            "{type: accepted_values, column: s, values: [a, b, a]}",
            "steps[0].tables[0].checks[0].values[2]: repeats an earlier value",
        ),
        (
            "{type: min_rows, count: 0}",
            "steps[0].tables[0].checks[0].count: Input should be greater than or equal to 1",
        ),
        (
            "{type: freshness, column: u, max_age_hours: 0}",
            "steps[0].tables[0].checks[0].max_age_hours:"
            " Input should be greater than or equal to 1",
        ),
        (
            "{type: not_null}",
            "steps[0].tables[0].checks[0].column: Field required",
        ),
        (
            "{type: freshness, max_age_hours: 1}",
            "steps[0].tables[0].checks[0].column: Field required",
        ),
        (
            "{type: not_null, column: ''}",
            "steps[0].tables[0].checks[0].column: String should have at least 1 character",
        ),
        (
            "{type: unique, column: id}",
            "steps[0].tables[0].checks[0]: type must be one of:"
            " not_null, accepted_values, min_rows, freshness",
        ),
        (
            "{column: id}",
            "steps[0].tables[0].checks[0]: type must be one of:"
            " not_null, accepted_values, min_rows, freshness",
        ),
        (
            "not_null",
            "steps[0].tables[0].checks[0]: type must be one of:"
            " not_null, accepted_values, min_rows, freshness",
        ),
    ],
)
def test_a_malformed_declared_check_is_rejected_at_its_path(check, problem):
    text = pipeline_with_tables(
        f"      - {{name: t, mode: full_refresh, primary_key: id, checks: [{check}]}}"
    )

    assert problems_of(text) == (problem,)


def test_accepted_values_compares_values_by_type_and_reports_each_repeat():
    text = table_with_checks(
        "        checks:\n          - {type: accepted_values, column: s, values: [1, '1', 2, 1]}"
    )

    (problem,) = problems_of(text)

    assert problem == "steps[0].tables[0].checks[0].values[3]: repeats an earlier value"


def test_declared_check_models_are_accepted_as_objects():
    table = SyncTable(
        name="t",
        mode="full_refresh",
        primary_key="id",
        checks=[FreshnessCheck(type="freshness", column="u", max_age_hours=2)],
    )

    assert table.declared_check_names() == ("freshness(u)",)


def test_a_declared_check_can_be_skipped_by_its_display_name():
    text = table_with_checks(
        ALL_DECLARED,
        extra="        skip_checks: {checks: [not_null(email), primary_key_unique], reason: r}\n",
    )

    table = load_pipeline(text).steps[0].tables[0]

    assert table.skip_reason("not_null(email)") == "r"
    assert table.skip_reason(CheckName.PRIMARY_KEY_UNIQUE) == "r"
    assert table.skip_reason("min_rows") is None


@pytest.mark.parametrize("name", ["not_null(emial)", "min_rows", "freshness"])
def test_skipping_a_check_not_declared_on_the_table_is_rejected(name):
    text = pipeline_with_tables(
        "      - {name: t, mode: full_refresh, primary_key: id,"
        " checks: [{type: not_null, column: email}],"
        f" skip_checks: {{checks: ['{name}'], reason: r}}}}"
    )

    (problem,) = problems_of(text)

    assert problem.startswith(
        "steps[0].tables[0].skip_checks.checks[0]: must be a Check declared on this table"
    )
    assert name not in problem


def test_skipping_a_check_declared_only_on_another_table_is_rejected():
    text = pipeline_with_tables(
        "      - {name: a, mode: full_refresh, primary_key: id,"
        " checks: [{type: min_rows, count: 1}]}\n"
        "      - {name: b, mode: full_refresh, primary_key: id,"
        " skip_checks: {checks: [min_rows], reason: r}}"
    )

    (problem,) = problems_of(text)

    assert problem.startswith("steps[0].tables[1].skip_checks.checks[0]: must be a Check")


def test_a_pipeline_without_a_schedule_has_none():
    assert load_pipeline(VALID).schedule is None


def test_a_pipeline_schedule_is_parsed_into_text_and_cron():
    schedule = load_pipeline(VALID + "schedule: daily at 02:00\n").schedule

    assert schedule is not None
    assert (schedule.text, schedule.cron) == ("daily at 02:00", "0 2 * * *")


@pytest.mark.parametrize(
    "line",
    [
        'schedule: "SENTINEL_9f3 daily"',
        "schedule: daily at SENTINEL_9f3",
        "schedule: 0 0 31 2 SENTINEL_9f3",
        "schedule: 5",
        "schedule: [SENTINEL_9f3]",
    ],
)
def test_a_bad_schedule_is_one_value_free_problem_at_the_schedule_field(line):
    (problem,) = problems_of(VALID + line + "\n")

    assert problem.startswith("schedule: ")
    assert "SENTINEL_9f3" not in problem


SCHEDULED = "schedule: hourly\n"


def stale_table(stale_after: str) -> str:
    return pipeline_with_tables(
        "      - name: orders\n"
        "        mode: full_refresh\n"
        "        primary_key: id\n"
        f"        stale_after: {stale_after!r}\n"
    )


@pytest.mark.parametrize(
    ("stale_after", "limit"),
    [
        ("1m", timedelta(minutes=1)),
        ("30m", timedelta(minutes=30)),
        ("6h", timedelta(hours=6)),
        ("2d", timedelta(days=2)),
        ("90m", timedelta(minutes=90)),
    ],
)
def test_a_stale_limit_is_parsed_into_a_timedelta(stale_after, limit):
    (table,) = load_pipeline(stale_table(stale_after) + SCHEDULED).steps[0].tables

    assert table.stale_after == stale_after
    assert table.stale_limit == limit


def test_a_table_without_a_stale_limit_has_none():
    (table,) = load_pipeline(VALID).steps[0].tables[:1]

    assert (table.stale_after, table.stale_limit) == (None, None)


@pytest.mark.parametrize(
    "stale_after",
    ["0m", "00h", "01h", "1.5h", "6", "6w", "-1h", "6hx", "6h30m", "16h ", " 6h", "6H", "", "h"],
)
def test_a_malformed_stale_limit_is_rejected_at_its_path_without_echoing_it(stale_after):
    assert problems_of(stale_table(stale_after) + SCHEDULED) == (
        "steps[0].tables[0].stale_after: stale_after must look like 30m, 6h or 2d",
    )


def test_a_stale_limit_that_is_not_text_is_rejected():
    text = stale_table("6h").replace("'6h'", "6")

    (problem,) = problems_of(text + SCHEDULED)

    assert problem.startswith("steps[0].tables[0].stale_after: ")


def test_a_stale_limit_without_a_schedule_is_rejected_at_each_table_that_has_one():
    text = """
name: shop_sync
steps:
  - name: sync_crm
    source: crm
    tables:
      - {name: leads, mode: full_refresh, primary_key: id}
  - name: build
    type: transform
    project: dbt
  - name: sync_shop
    source: shop
    tables:
      - {name: customers, mode: full_refresh, primary_key: id}
      - {name: orders, mode: full_refresh, primary_key: id, stale_after: 6h}
      - {name: items, mode: full_refresh, primary_key: id, stale_after: 2d}
"""

    problems = problems_of(text)

    assert problems == (
        "steps[2].tables[1].stale_after: stale_after needs a Schedule on this Pipeline",
        "steps[2].tables[2].stale_after: stale_after needs a Schedule on this Pipeline",
    )
    assert all("stale_after needs a Schedule on this Pipeline" in p for p in problems)


def test_a_stale_limit_with_a_schedule_is_accepted():
    pipeline = load_pipeline(stale_table("6h") + SCHEDULED)

    assert pipeline.schedule is not None
    assert pipeline.steps[0].tables[0].stale_limit == timedelta(hours=6)


def test_a_freshness_check_and_a_stale_limit_live_side_by_side():
    text = pipeline_with_tables(
        "      - name: orders\n"
        "        mode: full_refresh\n"
        "        primary_key: id\n"
        "        stale_after: 6h\n"
        "        checks: [{type: freshness, column: updated_at, max_age_hours: 24}]\n"
    )

    (table,) = load_pipeline(text + SCHEDULED).steps[0].tables

    assert table.declared_check_names() == ("freshness(updated_at)",)
    assert table.stale_limit == timedelta(hours=6)


def orders_table(**settings: object) -> SyncTable:
    return SyncTable(name="orders", mode="full_refresh", primary_key="_id", **settings)


def table_problems(settings: str) -> tuple[str, ...]:
    return problems_of(
        pipeline_with_tables(
            "      - name: orders\n        mode: full_refresh\n        primary_key: _id\n"
            + settings
        )
    )


def test_pin_types_are_stored_in_their_warehouse_spelling():
    table = orders_table(
        columns={
            "price": "decimal",
            "paid": "bool",
            "at": "timestamp",
            "seen": "Timestamp Without Time Zone",
            "orders__items.qty": "bigint",
        }
    )

    assert table.columns == {
        "price": "numeric",
        "paid": "boolean",
        "at": "timestamp",
        "seen": "timestamp",
        "orders__items.qty": "bigint",
    }


@pytest.mark.parametrize("pinned", ["varchar(20)", "timestamptz", "integer", "numeric(10, 2)"])
def test_a_pin_type_outside_the_document_types_is_refused(pinned):
    assert table_problems(f"        columns: {{price: '{pinned}'}}\n") == (
        "steps[0].tables[0].columns.price: must be one of: "
        "bigint, boolean, double precision, json, numeric, text, timestamp",
    )


@pytest.mark.parametrize(
    ("pin", "problem"),
    [
        ("customers__items.qty", "must name a Child table of this table, such as orders__items"),
        ("orders.items.qty", "must name a Child table of this table, such as orders__items"),
        ("orders_archive__x.qty", "must name a Child table of this table, such as orders__items"),
        ("orders__items.qty.n", "must look like <Child table>.<column>"),
        ("orders__items.", "must look like <Child table>.<column>"),
    ],
)
def test_a_dotted_pin_must_name_a_column_of_a_child_table(pin, problem):
    assert table_problems(f"        columns: {{'{pin}': bigint}}\n") == (
        f"steps[0].tables[0].columns.{pin}: {problem}",
    )


def test_child_keys_must_name_a_child_table_and_not_repeat_a_field():
    problems = table_problems(
        "        child_keys: {orders__items: [_id, sku, _id], customers__x: [id]}\n"
    )

    assert problems == (
        "steps[0].tables[0].child_keys.orders__items[2]: repeats an earlier key field",
        "steps[0].tables[0].child_keys.customers__x: "
        "must name a Child table of this table, such as orders__items",
    )


@pytest.mark.parametrize(
    ("settings", "problem"),
    [
        ("        max_depth: -1\n", "steps[0].tables[0].max_depth: "),
        (
            "        child_keys: {orders__items: []}\n",
            "steps[0].tables[0].child_keys.orders__items:",
        ),
        ("        rename: {userName: ''}\n", "steps[0].tables[0].rename.userName: "),
        ("        flatten: true\n", "steps[0].tables[0].flatten: "),
    ],
)
def test_malformed_document_settings_are_refused_at_their_yaml_path(settings, problem):
    (found,) = table_problems(settings)

    assert found.startswith(problem)


def test_document_settings_load_and_report_which_are_set():
    table = orders_table(
        rename={"customer.userName": "customer_name"},
        max_depth=0,
        child_keys={"orders__items": ["_id", "sku"]},
    )

    assert table.document_settings_set() == ("rename", "max_depth", "child_keys")
    assert orders_table().document_settings_set() == ()
    assert orders_table(columns=None).document_settings_set() == ()


def test_an_incremental_mongodb_table_still_needs_a_cursor():
    assert problems_of(
        pipeline_with_tables(
            "      - name: orders\n        mode: incremental\n        primary_key: _id\n"
        )
    ) == ("steps[0].tables[0].cursor: required for an incremental table",)


def cursor_step(source: str = "docs", **table: object) -> SyncStep:
    settings = {"name": "orders", "mode": "incremental", "primary_key": "_id"}
    settings["cursor"] = "updated_at"
    settings.update(table)
    return SyncStep(name="sync_docs", source=source, tables=[SyncTable(**settings)])


SKIP_CURSOR_FIELD = {"checks": ["primary_key_unique", "cursor_field_present"], "reason": "r"}


def test_a_mongodb_incremental_table_may_skip_cursor_field_present():
    step = cursor_step(skip_checks=SKIP_CURSOR_FIELD)

    assert step.source_type_problems("mongodb") == []
    assert step.tables[0].skip_reason("cursor_field_present") == "r"


def test_skipping_cursor_field_present_on_a_full_refresh_table_is_rejected():
    text = pipeline_with_tables(
        "      - {name: t, mode: full_refresh, primary_key: _id,"
        " skip_checks: {checks: [cursor_field_present], reason: r}}"
    )

    assert problems_of(text) == (
        "steps[0].tables[0].skip_checks.checks[0]: does not apply to a full_refresh table",
    )


def test_skipping_cursor_field_present_is_rejected_for_a_sql_source():
    step = cursor_step(source="shop", primary_key="id", skip_checks=SKIP_CURSOR_FIELD)

    assert step.source_type_problems("postgres") == [
        (
            ("tables", 0, "skip_checks", "checks", 1),
            "only for mongodb Sources; Source shop is postgres",
        )
    ]


def test_a_sql_incremental_table_without_the_mongodb_check_has_no_source_problems():
    step = cursor_step(
        source="shop", primary_key="id", skip_checks={"checks": ["no_row_loss"], "reason": "r"}
    )

    assert step.source_type_problems("postgres") == []


def test_cursor_field_present_stays_out_of_the_incremental_applicable_checks():
    table = cursor_step(skip_checks=SKIP_CURSOR_FIELD).tables[0]

    assert table.applicable_checks() == CHECKS_BY_MODE[SyncMode.INCREMENTAL]
    assert CheckName.CURSOR_FIELD_PRESENT not in table.applicable_checks()


@pytest.mark.parametrize(
    "table",
    [
        {"cursor": "meta.updated_at"},
        {"rename": {"updated_at": "changed"}},
    ],
)
def test_a_mongodb_incremental_cursor_must_be_a_top_level_field_that_is_not_renamed(table):
    assert cursor_step(**table).source_type_problems("mongodb") == [
        (("tables", 0, "cursor"), "must be a top-level field that is not renamed")
    ]


@pytest.mark.parametrize(
    ("source_type", "table"),
    [
        ("mongodb", {"rename": {"customer.name": "customer_name"}}),
        ("mongodb", {"mode": "full_refresh", "cursor": "meta.updated_at"}),
        ("postgres", {"primary_key": "id", "cursor": "meta.updated_at"}),
    ],
)
def test_a_plain_renamed_elsewhere_full_refresh_or_sql_cursor_is_accepted(source_type, table):
    assert cursor_step(**table).source_type_problems(source_type) == []


def heavy_table(heavy: str = "") -> str:
    return pipeline_with_tables(
        "      - name: orders\n"
        "        mode: full_refresh\n"
        "        primary_key: id\n" + (f"        heavy: {heavy}\n" if heavy else "")
    )


def test_a_heavy_approval_is_read_onto_the_table():
    (table,) = (
        load_pipeline(heavy_table("{reason: finance copy, approved_at_size: 40 GB}"))
        .steps[0]
        .tables
    )

    assert table.heavy is not None
    assert table.heavy.reason == "finance copy"
    assert (table.heavy.approved_at_size.amount, table.heavy.approved_at_size.unit) == (
        40 * 10**9,
        "bytes",
    )


def test_a_bad_heavy_approval_is_reported_at_its_yaml_path():
    assert problems_of(heavy_table("{reason: '  ', approved_at_size: lots}")) == (
        "steps[0].tables[0].heavy.reason: required: say why this table may be read whole",
        "steps[0].tables[0].heavy.approved_at_size: "
        "must be a row count such as 2000000 or 2M rows, or a size such as 40 GB",
    )


@pytest.mark.parametrize(
    "heavy",
    [
        "{reason: finance copy, approved_at_size: 2M rows}",
        "{reason: finance copy, approved_at_size: 40 GB}",
        "{reason: renewed after growth, approved_at_size: 9M rows}",
    ],
)
def test_adding_changing_or_removing_a_heavy_approval_keeps_the_step_fingerprint(heavy):
    without = load_pipeline(heavy_table()).steps[0]
    with_heavy = load_pipeline(heavy_table(heavy)).steps[0]

    assert "heavy" not in canonical_step_json(with_heavy)
    assert step_fingerprint(canonical_step_json(with_heavy), {}) == step_fingerprint(
        canonical_step_json(without), {}
    )


NOT_MONGODB = "only for mongodb Sources; Source faker is airbyte"
HEAVY_REFUSED = "Community Source tables are not judged as heavy reads; remove heavy:"
CURSOR_NEEDS_INCREMENTAL = "only an incremental table has a cursor; use mode incremental"
INCREMENTAL = {"mode": "incremental", "cursor": "updated_at"}
PLAIN_TABLE = {"name": "users", "mode": "full_refresh", "primary_key": "id"}


def community_step(**second_table: object) -> SyncStep:
    settings = {"name": "products", "mode": "full_refresh", "primary_key": "id"}
    settings.update(second_table)
    return SyncStep(
        name="sync_faker",
        source="faker",
        tables=[SyncTable(**PLAIN_TABLE), SyncTable(**settings)],
    )


def test_a_full_refresh_community_table_with_a_key_and_checks_has_no_source_problems():
    step = community_step(
        checks=[{"type": "not_null", "column": "name"}],
        skip_checks={"checks": ["source_not_empty"], "reason": "r"},
        stale_after="6h",
    )

    assert step.source_type_problems("airbyte") == []


REFUSED_COMMUNITY_SETTINGS = [
    (
        {"heavy": {"reason": "nightly copy", "approved_at_size": "2M rows"}},
        "heavy",
        HEAVY_REFUSED,
    ),
    ({"columns": {"price": "numeric"}}, "columns", NOT_MONGODB),
    ({"rename": {"a": "b"}}, "rename", NOT_MONGODB),
    ({"max_depth": 1}, "max_depth", NOT_MONGODB),
    ({"child_keys": {"products__tags": ["id"]}}, "child_keys", NOT_MONGODB),
]


@pytest.mark.parametrize("mode", [{"mode": "full_refresh"}, INCREMENTAL])
@pytest.mark.parametrize(("table", "location", "problem"), REFUSED_COMMUNITY_SETTINGS)
def test_each_setting_a_community_table_cannot_have_is_refused_once_at_its_place(
    mode, table, location, problem
):
    step = community_step(**mode, **table)

    assert step.source_type_problems("airbyte") == [(("tables", 1, location), problem)]


def test_a_full_refresh_community_table_with_a_cursor_is_refused_at_its_cursor():
    step = community_step(mode="full_refresh", cursor="updated_at")

    assert step.source_type_problems("airbyte") == [
        (("tables", 1, "cursor"), CURSOR_NEEDS_INCREMENTAL)
    ]


@pytest.mark.parametrize("setting", ["drop", "hash", "keep", {"redact": ["email"]}])
def test_each_pii_setting_on_a_community_table_has_no_source_problem(setting):
    step = community_step(pii={"email": setting, "first_name": "hash"})

    assert step.source_type_problems("airbyte") == []


def test_a_dotted_pii_key_on_a_community_table_is_refused_at_its_key():
    step = community_step(pii={"products__tags.name": "drop", "email": "hash"})

    assert step.source_type_problems("airbyte") == [
        (
            ("tables", 1, "pii", "products__tags.name"),
            "only for mongodb Sources; Source faker is airbyte",
        )
    ]


def test_a_mongodb_setting_on_a_community_table_names_the_source_and_its_type():
    assert community_step(max_depth=1).source_type_problems("airbyte") == [
        (("tables", 1, "max_depth"), "only for mongodb Sources; Source faker is airbyte")
    ]


def test_an_incremental_community_table_with_a_cursor_has_no_source_problems():
    step = community_step(**INCREMENTAL, pii={"email": "hash"})

    assert step.source_type_problems("airbyte") == []


def test_skipping_cursor_field_present_on_a_community_table_is_refused_at_its_position():
    step = community_step(
        **INCREMENTAL,
        skip_checks={"checks": ["no_row_loss", "cursor_field_present"], "reason": "r"},
    )

    assert step.source_type_problems("airbyte") == [
        (("tables", 1, "skip_checks", "checks", 1), NOT_MONGODB)
    ]


COMMUNITY_PIPELINE = (
    "name: fake\nsteps:\n  - name: sync_faker\n    source: faker\n    tables:\n"
    "      - {name: users, mode: incremental, primary_key: id%s}\n"
)


def test_an_incremental_community_table_without_a_cursor_is_refused_at_its_cursor():
    assert problems_of(COMMUNITY_PIPELINE % "") == (
        "steps[0].tables[0].cursor: required for an incremental table",
    )


@pytest.mark.parametrize(
    ("pii", "problem"),
    [
        (
            "updated_at: hash",
            "steps[0].tables[0].pii.updated_at: is the Incremental cursor; "
            "Incremental reads need it as it is, so pii cannot be set on it",
        ),
        (
            "id: drop",
            "steps[0].tables[0].pii.id: is the primary key; "
            "merge loads need it as it is, so pii cannot be set on it",
        ),
    ],
)
def test_pii_on_the_key_or_cursor_of_an_incremental_community_table_is_refused_once(pii, problem):
    text = COMMUNITY_PIPELINE % f", cursor: updated_at, pii: {{{pii}}}"

    assert problems_of(text) == (problem,)
