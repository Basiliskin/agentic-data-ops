import pytest

from adops.application.ports import ResolvedConnection, ResolvedMongo
from adops.application.secrets import (
    MissingSecretError,
    own_environment_env,
    redact_secret_values,
    resolve_connection,
    resolve_secret_references,
    resolve_source,
    secret_reference_status,
    secret_references,
)
from adops.domain.environment import (
    DuckDbConnection,
    MongoDbConnection,
    MsSqlConnection,
    MySqlConnection,
    PostgresConnection,
    ProjectSettings,
)
from adops.domain.secret_reference import SecretReference


def refs(*names: str) -> list[SecretReference]:
    return [SecretReference(name=name) for name in names]


def test_returns_value_of_every_reference():
    env = {"A_PASSWORD": "a-value", "B_PASSWORD": "b-value", "UNRELATED": "x"}

    assert resolve_secret_references(env, refs("A_PASSWORD", "B_PASSWORD")) == {
        "A_PASSWORD": "a-value",
        "B_PASSWORD": "b-value",
    }


def test_reports_every_missing_name_sorted_in_one_error():
    with pytest.raises(MissingSecretError) as raised:
        resolve_secret_references({}, refs("Z_PASSWORD", "A_PASSWORD", "Z_PASSWORD"))

    assert raised.value.names == ("A_PASSWORD", "Z_PASSWORD")
    assert str(raised.value) == (
        "these environment variables are not set or are empty: A_PASSWORD, Z_PASSWORD"
    )


def test_error_names_missing_variable_but_never_shows_a_set_value():
    env = {"SET_PASSWORD": "visible-sentinel"}

    with pytest.raises(MissingSecretError) as raised:
        resolve_secret_references(env, refs("SET_PASSWORD", "UNSET_PASSWORD"))

    assert raised.value.names == ("UNSET_PASSWORD",)
    assert "visible-sentinel" not in str(raised.value)
    assert "visible-sentinel" not in repr(raised.value)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_variable_set_to_empty_string_counts_as_missing():
    with pytest.raises(MissingSecretError) as raised:
        resolve_secret_references({"EMPTY_PASSWORD": ""}, refs("EMPTY_PASSWORD"))

    assert raised.value.names == ("EMPTY_PASSWORD",)


def test_no_references_resolves_to_nothing():
    assert resolve_secret_references({"A": "1"}, []) == {}


def sql_connection(model, kind: str, password_env: str):
    return model.model_validate(
        {
            "type": kind,
            "host": "h",
            "port": 5432,
            "database": "d",
            "user": "u",
            "password_env": password_env,
        }
    )


def postgres(password_env: str) -> PostgresConnection:
    return sql_connection(PostgresConnection, "postgres", password_env)


@pytest.mark.parametrize(
    ("model", "kind"),
    [(PostgresConnection, "postgres"), (MySqlConnection, "mysql"), (MsSqlConnection, "mssql")],
)
def test_a_resolved_connection_carries_its_source_type(model, kind):
    connection = sql_connection(model, kind, "SRC_PASSWORD")

    resolved = resolve_connection(connection, {"SRC_PASSWORD": "pw"})

    assert resolved.kind == kind
    assert (resolved.host, resolved.port, resolved.database, resolved.user) == ("h", 5432, "d", "u")
    assert resolved.password == "pw"


def test_a_resolved_connection_repr_names_its_kind_and_masks_the_password():
    connection = sql_connection(MsSqlConnection, "mssql", "SRC_PASSWORD")

    resolved = resolve_connection(connection, {"SRC_PASSWORD": "mssql-secret-sentinel"})

    assert "kind='mssql'" in repr(resolved)
    assert "mssql-secret-sentinel" not in repr(resolved)


def test_mysql_and_mssql_source_passwords_are_secret_references():
    found = secret_references(
        postgres("WH_PASSWORD"),
        [
            sql_connection(MySqlConnection, "mysql", "MYSQL_PASSWORD"),
            sql_connection(MsSqlConnection, "mssql", "MSSQL_PASSWORD"),
        ],
    )

    assert [ref.name for ref in found] == ["WH_PASSWORD", "MYSQL_PASSWORD", "MSSQL_PASSWORD"]


def mongo(connection_string_env: str) -> MongoDbConnection:
    return MongoDbConnection.model_validate(
        {"type": "mongodb", "connection_string_env": connection_string_env, "database": "shop"}
    )


def test_a_mongodb_connection_string_is_a_secret_reference_beside_sql_passwords():
    found = secret_references(
        postgres("WH_PASSWORD"),
        [mongo("SHOP_MONGO"), sql_connection(MySqlConnection, "mysql", "MYSQL_PASSWORD")],
    )

    assert [ref.name for ref in found] == ["WH_PASSWORD", "SHOP_MONGO", "MYSQL_PASSWORD"]


def test_resolve_source_gives_a_mongodb_source_its_connection_string_and_database():
    resolved = resolve_source(mongo("SHOP_MONGO"), {"SHOP_MONGO": "mongodb://u:S3NTINEL@m/shop"})

    assert resolved == ResolvedMongo(
        connection_string="mongodb://u:S3NTINEL@m/shop", database="shop"
    )
    assert resolved.kind == "mongodb"
    assert "S3NTINEL" not in repr(resolved)


def test_resolve_source_gives_a_sql_source_the_same_connection_as_resolve_connection():
    connection = sql_connection(MySqlConnection, "mysql", "SRC_PASSWORD")
    secrets = {"SRC_PASSWORD": "pw"}

    resolved = resolve_source(connection, secrets)

    assert isinstance(resolved, ResolvedConnection)
    assert resolved == resolve_connection(connection, secrets)


def test_target_passwords_are_secret_references_beside_the_warehouse_and_sources():
    found = secret_references(
        postgres("WH_PASSWORD"), [postgres("SRC_PASSWORD")], [postgres("TGT_PASSWORD")]
    )

    assert [ref.name for ref in found] == ["WH_PASSWORD", "SRC_PASSWORD", "TGT_PASSWORD"]


def test_a_duckdb_warehouse_needs_only_the_target_password():
    duckdb = DuckDbConnection(type="duckdb", path="w.duckdb")

    found = secret_references(duckdb, [], [postgres("TGT_PASSWORD")])

    assert [ref.name for ref in found] == ["TGT_PASSWORD"]


def test_a_missing_target_password_is_named_and_its_value_never_shown():
    refs_needed = secret_references(postgres("WH_PASSWORD"), [], [postgres("TGT_PASSWORD")])

    with pytest.raises(MissingSecretError) as raised:
        resolve_secret_references({"WH_PASSWORD": "wh-secret-value"}, refs_needed)

    assert raised.value.names == ("TGT_PASSWORD",)
    assert "wh-secret-value" not in str(raised.value)


def test_status_reports_set_for_a_reference_with_a_value():
    env = {"A_PASSWORD": "a-value", "UNRELATED": "x"}

    assert secret_reference_status(env, refs("A_PASSWORD")) == {"A_PASSWORD": "set"}


def test_status_reports_missing_for_an_unset_or_empty_reference():
    env = {"EMPTY_PASSWORD": ""}

    assert secret_reference_status(env, refs("UNSET_PASSWORD", "EMPTY_PASSWORD")) == {
        "UNSET_PASSWORD": "missing",
        "EMPTY_PASSWORD": "missing",
    }


def test_status_agrees_with_resolution_on_an_empty_value():
    env = {"EMPTY_PASSWORD": ""}

    with pytest.raises(MissingSecretError):
        resolve_secret_references(env, refs("EMPTY_PASSWORD"))
    assert secret_reference_status(env, refs("EMPTY_PASSWORD")) == {"EMPTY_PASSWORD": "missing"}


def test_status_lists_a_name_referenced_twice_once():
    env = {"SHARED_PASSWORD": "shared-value"}

    status = secret_reference_status(env, refs("SHARED_PASSWORD", "SHARED_PASSWORD"))

    assert status == {"SHARED_PASSWORD": "set"}


def test_status_never_carries_a_value():
    env = {"A_PASSWORD": "a-distinctive-value"}

    status = secret_reference_status(env, refs("A_PASSWORD", "B_PASSWORD"))

    assert set(status.values()) <= {"set", "missing"}
    assert "a-distinctive-value" not in repr(status)


def test_redaction_replaces_one_value():
    assert redact_secret_values("password: hunter2\n", ["hunter2"]) == "password: ***\n"


def test_redaction_replaces_two_values():
    assert redact_secret_values("a=one b=two", ["one", "two"]) == "a=*** b=***"


def test_redaction_of_overlapping_values_leaves_neither():
    text = "long=prefix-secret-suffix short=secret"

    redacted = redact_secret_values(text, ["secret", "prefix-secret-suffix"])

    assert redacted == "long=*** short=***"
    assert "secret" not in redacted


def test_redaction_replaces_a_repeated_value_everywhere():
    assert redact_secret_values("x x x", ["x"]) == "*** *** ***"


def test_redaction_skips_an_empty_value():
    assert redact_secret_values("unchanged text", ["", ""]) == "unchanged text"


def test_redaction_without_values_leaves_the_text():
    assert redact_secret_values("unchanged text", []) == "unchanged text"


def environment(warehouse_env: str, source_env: str, target_env: str | None = None) -> dict:
    connection = {"type": "postgres", "host": "h", "port": 5432, "database": "d", "user": "u"}
    shape = {
        "warehouse": {**connection, "password_env": warehouse_env},
        "sources": {"shop": {**connection, "password_env": source_env}},
    }
    if target_env is not None:
        shape["targets"] = {"crm": {**connection, "password_env": target_env}}
    return shape


SETTINGS = ProjectSettings.model_validate(
    {
        "alert_webhook_env": "ALERT_WEBHOOK_URL",
        "environments": {
            "dev": environment("DEV_PASSWORD", "SHARED_SOURCE_PASSWORD"),
            "stage": environment("STAGE_PASSWORD", "SHARED_SOURCE_PASSWORD", "STAGE_CRM_PASSWORD"),
            "prod": environment("PROD_PASSWORD", "PROD_SOURCE_PASSWORD", "PROD_CRM_PASSWORD"),
        },
    }
)
ALL_ENV = {
    "DEV_PASSWORD": "dev-secret",
    "SHARED_SOURCE_PASSWORD": "shared-secret",
    "STAGE_PASSWORD": "stage-secret",
    "STAGE_CRM_PASSWORD": "stage-crm-secret",
    "PROD_PASSWORD": "prod-secret",
    "PROD_SOURCE_PASSWORD": "prod-source-secret",
    "PROD_CRM_PASSWORD": "prod-crm-secret",
}


def test_own_environment_drops_another_environments_mongodb_connection_string():
    prod = environment("PROD_PASSWORD", "PROD_SOURCE_PASSWORD")
    prod["sources"]["events"] = {
        "type": "mongodb",
        "connection_string_env": "PROD_MONGO_URI",
        "database": "events",
    }
    settings = ProjectSettings.model_validate(
        {"environments": {"dev": environment("DEV_PASSWORD", "DEV_SOURCE"), "prod": prod}}
    )
    env = {"DEV_PASSWORD": "x", "PROD_MONGO_URI": "mongodb://u:S3NTINEL@prod-mongo/events"}

    assert own_environment_env(settings, "dev", env) == {"DEV_PASSWORD": "x"}
    assert own_environment_env(settings, "prod", env)["PROD_MONGO_URI"].endswith("/events")


def test_own_environment_keeps_its_own_only_name():
    assert own_environment_env(SETTINGS, "dev", ALL_ENV)["DEV_PASSWORD"] == "dev-secret"


def test_own_environment_drops_names_only_other_environments_reference():
    filtered = own_environment_env(SETTINGS, "dev", ALL_ENV)

    for name in (
        "STAGE_PASSWORD",
        "STAGE_CRM_PASSWORD",
        "PROD_PASSWORD",
        "PROD_SOURCE_PASSWORD",
        "PROD_CRM_PASSWORD",
    ):
        assert name not in filtered


def test_own_environment_keeps_a_name_shared_with_another_environment():
    assert own_environment_env(SETTINGS, "dev", ALL_ENV)["SHARED_SOURCE_PASSWORD"] == (
        "shared-secret"
    )


def test_stage_keeps_its_target_and_loses_prod_names():
    filtered = own_environment_env(SETTINGS, "stage", ALL_ENV)

    assert filtered["STAGE_PASSWORD"] == "stage-secret"
    assert filtered["STAGE_CRM_PASSWORD"] == "stage-crm-secret"
    assert "PROD_PASSWORD" not in filtered and "PROD_CRM_PASSWORD" not in filtered
    assert "DEV_PASSWORD" not in filtered


def test_own_environment_keeps_names_that_are_not_environment_secret_references():
    kept = {
        "PATH": "/usr/bin",
        "HOME": "/home/me",
        "DAGSTER_HOME": "/project",
        "DAGSTER_PG_PASSWORD": "dagster-secret",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "endpoint",
        "HEARTBEAT_URL": "heartbeat",
        "ALERT_WEBHOOK_URL": "webhook",
    }

    assert own_environment_env(SETTINGS, "dev", {**ALL_ENV, **kept}).items() >= kept.items()


def test_an_unknown_own_environment_owns_no_names():
    filtered = own_environment_env(SETTINGS, "missing", {**ALL_ENV, "PATH": "/usr/bin"})

    assert filtered == {"PATH": "/usr/bin"}


def test_own_environment_returns_a_new_dict_and_leaves_its_input_unchanged():
    env = dict(ALL_ENV)

    filtered = own_environment_env(SETTINGS, "dev", env)

    assert env == ALL_ENV
    assert filtered is not env
