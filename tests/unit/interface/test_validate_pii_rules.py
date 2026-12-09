import pytest
from typer.testing import CliRunner

from adops.interface import cli

runner = CliRunner()

SETTINGS = """
environments:
  dev:
    warehouse: {type: postgres, host: localhost, port: 5432, database: w, user: w,
                password_env: WAREHOUSE_PASSWORD}
    sources:
      shop: {type: postgres, host: localhost, port: 5432, database: s, user: s,
             password_env: SHOP_PASSWORD}
      docs: {type: mongodb, connection_string_env: DOCS_MONGO, database: d}
"""

ORDER_REF = """
  order_ref:
    pattern: 'ORD-\\d{6}'
    match: ['ORD-123456', 'see ORD-654321 today']
    no_match: ['ORD-12']
"""

UNKNOWN = "is not a Built-in Rule or a pii_rules entry in adops.yaml"


@pytest.fixture
def project(tmp_path):
    (tmp_path / "pipelines").mkdir()
    return tmp_path


def write_settings(project, pii_rules=None):
    text = SETTINGS if pii_rules is None else SETTINGS + "pii_rules:" + pii_rules
    (project / "adops.yaml").write_text(text)


def write_pipeline(project, pii, source="shop", primary_key="id"):
    (project / "pipelines" / "p.yaml").write_text(
        f"name: p\nsteps:\n  - name: sync\n    source: {source}\n    tables:\n"
        f"      - name: orders\n        mode: full_refresh\n        primary_key: {primary_key}\n"
        f"        pii: {pii}\n"
    )


def validate(project):
    return runner.invoke(cli.app, ["validate", "--project", str(project)])


def problem_lines(result):
    return [line for line in result.stderr.splitlines() if not line.startswith("Warning: ")]


def warning_lines(result):
    return [line for line in result.stderr.splitlines() if line.startswith("Warning: ")]


def test_a_no_match_example_the_pattern_matches_fails_naming_rule_and_example(project):
    write_settings(project, ORDER_REF.replace("'ORD-\\d{6}'", "'ORD-\\d+'"))
    write_pipeline(project, "{notes: {redact: [order_ref]}}")

    result = validate(project)

    assert result.exit_code == 1
    assert problem_lines(result) == [
        "adops.yaml: Redaction Rule order_ref: no_match example 'ORD-12' is matched"
    ]


def test_a_match_example_the_pattern_misses_fails(project):
    write_settings(project, ORDER_REF.replace("'ORD-\\d{6}'", "'ORD-\\d{7}'"))
    write_pipeline(project, "{notes: {redact: [order_ref]}}")

    result = validate(project)

    assert result.exit_code == 1
    assert problem_lines(result) == [
        "adops.yaml: Redaction Rule order_ref: match example 'ORD-123456' is not matched",
        "adops.yaml: Redaction Rule order_ref: match example 'see ORD-654321 today' is not matched",
    ]


def test_a_match_example_that_fails_the_validator_fails(project):
    write_settings(
        project,
        "\n  card_no:\n    pattern: '\\d{16}'\n    validator: luhn\n"
        "    match: ['4111111111111112']\n",
    )
    write_pipeline(project, "{notes: {redact: [card_no]}}")

    result = validate(project)

    assert result.exit_code == 1
    assert problem_lines(result) == [
        "adops.yaml: Redaction Rule card_no: match example '4111111111111112' is matched "
        "but fails the luhn check"
    ]


def test_a_pattern_that_does_not_compile_is_a_problem_not_a_traceback(project):
    write_settings(project, ORDER_REF.replace("'ORD-\\d{6}'", "'ORD-(\\d'"))
    write_pipeline(project, "{notes: {redact: [order_ref]}}")

    result = validate(project)

    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    [line] = problem_lines(result)
    assert line.startswith("adops.yaml: Redaction Rule order_ref: pattern does not compile: ")


def test_a_mask_without_its_keep_count_is_an_adops_yaml_settings_problem(project):
    write_settings(project, ORDER_REF + "    replace: {style: mask}\n")
    write_pipeline(project, "{notes: {redact: [order_ref, zip_code]}}")

    result = validate(project)

    assert result.exit_code == 1
    [line] = problem_lines(result)
    assert line.startswith("adops.yaml: ")
    assert "pii_rules.order_ref.replace.mask.keep" in line
    assert UNKNOWN not in result.stderr


def test_a_broken_rule_used_by_a_column_is_reported_once_and_not_as_unknown(project):
    write_settings(project, ORDER_REF.replace("'ORD-\\d{6}'", "'ORD-\\d+'"))
    write_pipeline(project, "{notes: {redact: [order_ref]}}")

    result = validate(project)

    assert len(problem_lines(result)) == 1
    assert UNKNOWN not in result.stderr


def test_an_override_of_a_built_in_rule_is_checked_against_its_own_examples(project):
    write_settings(
        project,
        "\n  email:\n    pattern: '[A-Z]+@example'\n    match: ['jane.doe@example.com']\n",
    )
    write_pipeline(project, "{notes: {redact: [email]}}")

    result = validate(project)

    assert result.exit_code == 1
    assert problem_lines(result) == [
        "adops.yaml: Redaction Rule email: match example 'jane.doe@example.com' is not matched"
    ]


def test_a_valid_override_of_a_built_in_rule_warns_and_passes(project):
    write_settings(
        project,
        "\n  email:\n    pattern: '[a-z.]+@example\\.com'\n"
        "    match: ['jane.doe@example.com']\n    no_match: ['jane@example.org']\n",
    )
    write_pipeline(project, "{notes: {redact: [email]}}")

    result = validate(project)

    assert result.exit_code == 0, result.output
    assert warning_lines(result) == [
        "Warning: adops.yaml: pii_rules: email replaces the Built-in Rule email "
        "in every column that names it"
    ]


def test_a_column_naming_an_unknown_rule_fails_with_the_pipeline_file(project):
    write_settings(project)
    write_pipeline(project, "{notes: {redact: [email, zip_code, tax_id]}}")

    result = validate(project)

    assert result.exit_code == 1
    assert problem_lines(result) == [
        f"pipelines/p.yaml: Step sync, table orders: notes: zip_code {UNKNOWN}",
        f"pipelines/p.yaml: Step sync, table orders: notes: tax_id {UNKNOWN}",
    ]


def test_a_child_table_column_naming_an_unknown_rule_fails(project):
    write_settings(project)
    write_pipeline(
        project,
        "{orders__items.note: {redact: [zip_code]}, buyer: {redact: [email]}}",
        source="docs",
        primary_key="_id",
    )

    result = validate(project)

    assert result.exit_code == 1
    assert problem_lines(result) == [
        f"pipelines/p.yaml: Step sync, table orders: orders__items.note: zip_code {UNKNOWN}"
    ]


def test_a_column_naming_a_rule_defined_only_in_pii_rules_passes(project):
    write_settings(project, ORDER_REF)
    write_pipeline(project, "{notes: {redact: [order_ref, phone]}}")

    result = validate(project)

    assert result.exit_code == 0, result.output
    assert result.stderr == ""


def test_a_built_in_rule_passes_without_any_pii_rules_section(project):
    write_settings(project)
    write_pipeline(project, "{notes: {redact: [email, phone, card, ip, iban]}}")

    result = validate(project)

    assert result.exit_code == 0, result.output
    assert result.stderr == ""


def test_a_redacted_likely_pii_column_does_not_warn(project):
    write_settings(project)
    write_pipeline(project, "{email: {redact: [email]}}")

    result = validate(project)

    assert result.exit_code == 0, result.output
    assert warning_lines(result) == []
