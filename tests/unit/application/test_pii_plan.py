import pytest

from adops.application.pii_plan import NO_SALT_SETTING, PiiPlan, build_pii_plan
from adops.application.secrets import MissingSecretError
from adops.domain.errors import PipelineValidationError
from adops.domain.loader import load_pipeline
from adops.domain.pii import PiiTreatment
from adops.domain.redaction import BUILTIN_RULES, RedactionRule, resolve
from adops.domain.secret_reference import SecretReference
from adops.interface import run_command

SALT = "s3cr3t-pii-salt-sentinel"
SALT_ENV = SecretReference(name="PII_SALT")


def pipeline_steps(customers_pii: str = "", orders_pii: str = ""):
    return load_pipeline(f"""
name: shop
steps:
  - name: customers
    source: shop
    tables:
      - {{name: customers, mode: full_refresh, primary_key: id{customers_pii}}}
  - name: orders
    source: shop
    tables:
      - {{name: orders, mode: full_refresh, primary_key: id{orders_pii}}}
""").steps


class NoLookups(dict):
    def get(self, name, default=None):
        raise AssertionError(f"unexpected lookup of {name}")

    def __getitem__(self, name):
        raise AssertionError(f"unexpected lookup of {name}")


def test_a_pipeline_without_pii_plans_nothing_and_looks_up_no_salt():
    plan = build_pii_plan(pipeline_steps(), "dev", False, None, NoLookups())

    assert plan == PiiPlan()
    assert plan.salt is None
    assert plan.treatments("customers", "customers") == {}


def test_drop_alone_needs_no_salt():
    steps = pipeline_steps(", pii: {notes: drop}")

    plan = build_pii_plan(steps, "prod", False, None, NoLookups())

    assert plan.treatments("customers", "customers") == {"notes": PiiTreatment.DROP}
    assert plan.salt is None


def test_hash_plans_the_column_and_resolves_the_salt():
    steps = pipeline_steps(", pii: {email: hash, notes: drop}")

    plan = build_pii_plan(steps, "prod", False, SALT_ENV, {"PII_SALT": SALT})

    assert plan.treatments("customers", "customers") == {
        "email": PiiTreatment.HASH,
        "notes": PiiTreatment.DROP,
    }
    assert plan.treatments("orders", "orders") == {}
    assert plan.salt == SALT


@pytest.mark.parametrize("environment", ["stage", "prod"])
def test_keep_in_stage_or_prod_loads_raw_and_needs_no_salt(environment):
    steps = pipeline_steps(", pii: {email: keep}")

    plan = build_pii_plan(steps, environment, False, None, NoLookups())

    assert plan == PiiPlan()


@pytest.mark.parametrize(
    ("environment", "is_branch"), [("dev", False), ("qa", False), ("stage", True)]
)
def test_keep_hashes_everywhere_else_including_a_branch_of_stage(environment, is_branch):
    steps = pipeline_steps(orders_pii=", pii: {email: keep}")

    plan = build_pii_plan(steps, environment, is_branch, SALT_ENV, {"PII_SALT": SALT})

    assert plan.treatments("orders", "orders") == {"email": PiiTreatment.HASH}
    assert plan.salt == SALT


@pytest.mark.parametrize("env", [{}, {"PII_SALT": ""}])
def test_a_missing_or_empty_salt_is_a_missing_secret(env):
    steps = pipeline_steps(", pii: {email: hash}")

    with pytest.raises(MissingSecretError) as raised:
        build_pii_plan(steps, "dev", False, SALT_ENV, env)

    assert str(raised.value) == "these environment variables are not set or are empty: PII_SALT"


def test_hashing_without_pii_salt_env_in_adops_yaml_says_to_add_it():
    steps = pipeline_steps(", pii: {email: hash}")

    with pytest.raises(PipelineValidationError) as raised:
        build_pii_plan(steps, "dev", False, None, {"PII_SALT": SALT})

    assert raised.value.problems == (NO_SALT_SETTING,)
    assert NO_SALT_SETTING == (
        "adops.yaml: pii_salt_env: pii: hashes columns in this run; add pii_salt_env naming "
        "the environment variable that holds the PII salt"
    )


def test_both_salt_errors_print_without_a_traceback():
    assert MissingSecretError in run_command.RUN_ERRORS
    assert PipelineValidationError in run_command.RUN_ERRORS


def test_the_salt_never_prints():
    steps = pipeline_steps(", pii: {email: hash}")

    plan = build_pii_plan(steps, "dev", False, SALT_ENV, {"PII_SALT": SALT})

    assert SALT not in repr(plan)
    assert SALT not in str(plan)
    assert SALT not in f"{plan}"


# Redact columns: rules resolved before the Sync; the salt only for a rule that hashes

HASHED_TICKET = {"ticket": RedactionRule(pattern=r"TCK-\d+", replace="hash")}
REDACT_TICKET = ", pii: {notes: {redact: [ticket]}}"


def test_a_token_only_redact_plan_resolves_its_rules_and_looks_up_no_salt():
    steps = pipeline_steps(", pii: {notes: {redact: [email, phone]}}")

    plan = build_pii_plan(steps, "prod", False, SALT_ENV, NoLookups())

    assert plan.treatments("customers", "customers") == {
        "notes": resolve(["email", "phone"], BUILTIN_RULES)
    }
    assert plan.salt is None
    assert not plan.hashes


def test_a_redact_column_uses_the_projects_own_rules_over_the_built_ins():
    fixed = {"style": "fixed", "text": "[at]"}
    own = {"email": RedactionRule.model_validate({"pattern": "@", "replace": fixed})}

    plan = build_pii_plan(
        pipeline_steps(", pii: {notes: {redact: [email]}}"), "dev", False, None, NoLookups(), own
    )

    assert plan.treatments("customers", "customers") == {"notes": resolve(["email"], own)}
    assert plan.treatments("customers", "customers") != {"notes": resolve(["email"], BUILTIN_RULES)}


def test_a_hash_style_redact_rule_needs_the_salt_like_a_hashed_column():
    steps = pipeline_steps(REDACT_TICKET)

    plan = build_pii_plan(steps, "prod", False, SALT_ENV, {"PII_SALT": SALT}, HASHED_TICKET)

    assert plan.hashes
    assert plan.salt == SALT


def test_a_hash_style_redact_rule_without_pii_salt_env_says_to_add_it():
    steps = pipeline_steps(REDACT_TICKET)

    with pytest.raises(PipelineValidationError) as raised:
        build_pii_plan(steps, "prod", False, None, {"PII_SALT": SALT}, HASHED_TICKET)

    assert raised.value.problems == (NO_SALT_SETTING,)
    assert raised.value.problems[0].startswith(
        "adops.yaml: pii_salt_env: pii: hashes columns in this run"
    )


def test_a_hash_style_redact_rule_with_its_salt_variable_unset_is_a_missing_secret():
    steps = pipeline_steps(REDACT_TICKET)

    with pytest.raises(MissingSecretError, match="PII_SALT"):
        build_pii_plan(steps, "prod", False, SALT_ENV, {}, HASHED_TICKET)


def test_a_redact_column_naming_an_unknown_rule_stops_the_plan():
    steps = pipeline_steps(orders_pii=REDACT_TICKET)

    with pytest.raises(PipelineValidationError) as raised:
        build_pii_plan(steps, "prod", False, None, NoLookups())

    assert raised.value.problems == (
        "Step orders, table orders: pii: ticket is not a Built-in Rule or a pii_rules entry "
        "in adops.yaml",
    )
