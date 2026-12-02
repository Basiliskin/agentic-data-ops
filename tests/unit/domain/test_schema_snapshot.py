import pytest

from adops.domain.schema_snapshot import (
    BreakingChange,
    BreakingChangeKind,
    TableShape,
    find_breaking_changes,
    normalize_column_type,
)

DROPPED = BreakingChangeKind.DROPPED
RETYPED = BreakingChangeKind.RETYPED


@pytest.mark.parametrize(
    ("alias", "canonical"),
    [
        ("character varying", "varchar"),
        ("CHARACTER VARYING(255)", "varchar(255)"),
        ("int4", "integer"),
        ("int8", "bigint"),
        ("timestamp with time zone", "timestamptz"),
        ("timestamp(6) with time zone", "timestamptz(6)"),
        ("timestamp without time zone", "timestamp"),
        ("bool", "boolean"),
        ("float8", "double precision"),
        ("decimal(10,2)", "numeric(10, 2)"),
        ("int4[]", "integer[]"),
        ("  Text  ", "text"),
    ],
)
def test_aliases_normalize_to_one_spelling(alias, canonical):
    assert normalize_column_type(alias) == canonical


@pytest.mark.parametrize(
    ("previous", "current"),
    [
        ("character varying", "varchar"),
        ("int4", "integer"),
        ("int8", "bigint"),
        ("timestamp with time zone", "timestamptz"),
        ("bool", "boolean"),
        ("NUMERIC(10,2)", "numeric(10, 2)"),
        ("numeric( 10 , 2 )", "numeric(10,2)"),
    ],
)
def test_alias_spellings_are_not_a_breaking_change(previous, current):
    assert find_breaking_changes(TableShape({"c": previous}), TableShape({"c": current})) == ()


def test_no_change_gives_nothing():
    shape = TableShape({"id": "integer", "email": "text"})

    assert find_breaking_changes(shape, shape) == ()


def test_added_column_is_not_a_breaking_change():
    previous = TableShape({"id": "integer"})
    current = TableShape({"id": "integer", "email": "text"})

    assert find_breaking_changes(previous, current) == ()


def test_dropped_column_is_reported():
    previous = TableShape({"id": "integer", "email": "text"})

    assert find_breaking_changes(previous, TableShape({"id": "integer"})) == (
        BreakingChange("email", DROPPED, "text"),
    )


def test_rename_is_exactly_one_drop_of_the_old_name():
    previous = TableShape({"id": "integer", "email": "text"})
    current = TableShape({"id": "integer", "email_address": "text"})

    assert find_breaking_changes(previous, current) == (BreakingChange("email", DROPPED, "text"),)


def test_retyped_column_is_reported_with_both_normalized_types():
    previous = TableShape({"id": "int4"})
    current = TableShape({"id": "int8"})

    assert find_breaking_changes(previous, current) == (
        BreakingChange("id", RETYPED, "integer", "bigint"),
    )


def test_precision_change_is_a_retype():
    previous = TableShape({"total": "numeric(10, 2)"})
    current = TableShape({"total": "numeric(12, 2)"})

    (change,) = find_breaking_changes(previous, current)

    assert change.kind is RETYPED
    assert change.message == "total retyped (numeric(10, 2) -> numeric(12, 2))"


def test_dlt_columns_are_ignored():
    previous = TableShape({"id": "integer", "_dlt_load_id": "text", "_dlt_id": "text"})
    current = TableShape({"id": "integer"})

    assert find_breaking_changes(previous, current) == ()


def test_several_changes_come_back_in_one_sorted_order():
    previous = TableShape({"zip": "text", "amount": "integer", "city": "text", "name": "text"})
    current = TableShape({"name": "varchar", "amount": "bigint"})

    assert find_breaking_changes(previous, current) == (
        BreakingChange("amount", RETYPED, "integer", "bigint"),
        BreakingChange("city", DROPPED, "text"),
        BreakingChange("name", RETYPED, "text", "varchar"),
        BreakingChange("zip", DROPPED, "text"),
    )


def test_messages_name_column_and_types_only():
    dropped = BreakingChange("email", DROPPED, "text")
    retyped = BreakingChange("id", RETYPED, "integer", "bigint")

    assert (dropped.message, retyped.message) == (
        "email dropped",
        "id retyped (integer -> bigint)",
    )


def test_table_shape_is_immutable_and_compares_by_columns():
    shape = TableShape({"id": "INT4"})

    assert shape == TableShape({"id": "integer"})
    assert dict(shape.columns) == {"id": "integer"}
    assert TableShape() == TableShape({})
    with pytest.raises(TypeError):
        shape.columns["id"] = "text"  # type: ignore[index]
    with pytest.raises(AttributeError):
        shape.columns = {}  # type: ignore[misc]


@pytest.mark.parametrize(
    "noisy",
    [
        "VARCHAR(255) COLLATE utf8mb4_unicode_ci",
        "VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci",
        "varchar(255) charset latin1",
    ],
)
def test_mysql_collation_and_charset_are_dropped(noisy):
    assert normalize_column_type(noisy) == normalize_column_type("varchar(255)")


def test_mysql_charset_is_dropped_from_text():
    assert normalize_column_type("TEXT CHARSET latin1") == normalize_column_type("text")


@pytest.mark.parametrize(
    ("with_width", "bare"),
    [
        ("int(11)", "int"),
        ("integer(11)", "integer"),
        ("bigint(20)", "bigint"),
        ("smallint(6)", "smallint"),
        ("mediumint(9)", "mediumint"),
        ("INT(10) UNSIGNED", "int unsigned"),
    ],
)
def test_mysql_integer_display_width_is_dropped(with_width, bare):
    assert normalize_column_type(with_width) == normalize_column_type(bare)


def test_integer_widths_keep_the_integer_kind():
    assert normalize_column_type("int(11)") == "integer"
    assert normalize_column_type("bigint(20)") == "bigint"
    assert normalize_column_type("int(10) unsigned") == "int unsigned"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("int unsigned", "int"),
        ("tinyint(1)", "tinyint(4)"),
        ("tinyint(1)", "tinyint"),
        ("decimal(10,2)", "decimal(12,2)"),
        ("varchar(255)", "varchar(100)"),
        ("bigint(20)", "int(11)"),
    ],
)
def test_real_mysql_type_differences_survive(first, second):
    assert normalize_column_type(first) != normalize_column_type(second)


def test_table_shape_applies_mysql_rules_on_load():
    assert TableShape({"a": "int(11)"}) == TableShape({"a": "int"})
    assert TableShape({"a": "varchar(9) COLLATE utf8mb4_bin"}) == TableShape({"a": "varchar(9)"})


def test_mysql_retype_is_still_reported():
    previous = TableShape({"id": "int(11)", "name": "varchar(50) collate utf8mb4_bin"})
    current = TableShape({"id": "varchar(20)", "name": "varchar(50)"})

    assert find_breaking_changes(previous, current) == (
        BreakingChange("id", RETYPED, "integer", "varchar(20)"),
    )


def test_mysql_noise_alone_is_not_a_breaking_change():
    previous = TableShape(
        {"id": "INT(11)", "name": "VARCHAR(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"}
    )
    current = TableShape({"id": "int", "name": "varchar(50)"})

    assert find_breaking_changes(previous, current) == ()


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("NVARCHAR(max)", "nvarchar(max)"),
        ("DATETIME2", "datetime2"),
        ("BIT", "bit"),
        ("MONEY", "money"),
        ("NVARCHAR(50) COLLATE SQL_Latin1_General_CP1_CI_AS", "nvarchar(50)"),
    ],
)
def test_sql_server_types_pass_through_lowercased(raw, normalized):
    assert normalize_column_type(raw) == normalized


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("character varying(20)[]", "varchar(20)[]"),
        ("timestamp with time zone", "timestamptz"),
        ("bit(8)", "bit(8)"),
        ("numeric(10)", "numeric(10)"),
        ("character(3)", "char(3)"),
    ],
)
def test_postgres_output_is_unchanged_by_mysql_rules(raw, normalized):
    assert normalize_column_type(raw) == normalized
