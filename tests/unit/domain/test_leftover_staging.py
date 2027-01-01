import pytest
from dlt.common.schema.utils import normalize_schema_name

from adops.domain.branch_environment import SchemaLayout
from adops.domain.leftover_staging import (
    StagingVerdict,
    has_staging_copy_name,
    judge_schema,
    may_be_old_shared_schema,
)
from adops.infrastructure.staging_load import staging_pipeline_name, staging_schema

MARKER = "adops_daily_orders_heavy"
BRANCH = SchemaLayout.for_branch("br_feature_x")


def marker(pipeline: str, step: str) -> str:
    """The name dlt writes into a schema that this Step's staging pipeline loaded."""
    return normalize_schema_name(staging_pipeline_name(pipeline, step))


@pytest.mark.parametrize("layout", [SchemaLayout.default(), BRANCH])
@pytest.mark.parametrize("source", ["shop", "Shop-DB", "s" * 63, "my shop\n"])
def test_a_staging_copy_with_its_marker_is_proven(layout, source):
    schema = staging_schema(layout, source, "daily", "orders")

    assert judge_schema(schema, [marker("daily", "orders")]) is StagingVerdict.PROVEN
    assert not may_be_old_shared_schema(schema)


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ("heavy_shop", True),
        ("heavy_users", True),
        ("br_feature_x__heavy_shop", True),
        ("br_feature_x__heavy_users", True),
        ("heavy_shop_abcd", True),
        ("heavy_shop_abcdef", True),
        ("heavy_shop_abc01", True),
        ("heavy_shop_ABCDE", True),
        ("heavy_shop_abcde", False),
        ("heavy_shop_ab234", False),
        ("br_feature_x__heavy_shop_abcde", False),
        ("heavy_shop_users", False),
    ],
)
def test_a_name_without_a_step_token_may_be_an_old_shared_schema(schema, expected):
    assert may_be_old_shared_schema(schema) is expected


@pytest.mark.parametrize("schema", ["heavy_shop", "br_feature_x__heavy_shop"])
def test_the_old_shared_schema_with_markers_of_several_steps_is_proven(schema):
    markers = [marker("daily", "orders"), marker("hourly", "Customers-EU")]

    assert judge_schema(schema, markers) is StagingVerdict.PROVEN


def test_a_marker_dlt_cut_to_fit_is_still_proof():
    long = marker("daily" * 10, "orders" * 10)

    assert len(long) <= 64 < len(staging_pipeline_name("daily" * 10, "orders" * 10))
    assert judge_schema("heavy_shop_abcde", [long]) is StagingVerdict.PROVEN


@pytest.mark.parametrize(
    "markers",
    [
        [],
        [None],
        [""],
        [MARKER, None],
        [MARKER, "users_daily"],
        ["users_heavy"],
        ["adops_daily_orders"],
        ["adops_daily_orders-heavy"],
        ["my_adops_daily_orders_heavy"],
        ["adops_daily_orders_heavy_2"],
        [7],
    ],
)
def test_a_staging_copy_name_without_full_proof_is_not_proven(markers):
    assert judge_schema("heavy_users_daily", markers) is StagingVerdict.NOT_PROVEN


@pytest.mark.parametrize(
    "schema",
    [
        "raw_shop",
        "raw_heavy_x",
        "br_x__raw_shop",
        "br_x__raw_heavy_x",
        "br_x__raw_shop__heavy_y",
        "br_x_heavy_shop",
        "br___heavy_shop",
        "br_X__heavy_shop",
        "my_heavy_shop",
        "x\nheavy_shop",
        "Heavy_shop",
        "heavy",
        "heavy_",
        "br_x__heavy_",
        "analytics",
        "adops",
        "",
    ],
)
def test_any_other_schema_is_ignored_even_with_a_staging_marker(schema):
    assert not has_staging_copy_name(schema)
    assert judge_schema(schema, [MARKER]) is StagingVerdict.IGNORED
