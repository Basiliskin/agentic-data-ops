from dataclasses import dataclass, field

import pytest

from adops.application.connection_check import (
    WAREHOUSE_UNREACHABLE,
    ConnectionKind,
    ConnectionResult,
    check_connections,
    source_unreachable,
    target_unreachable,
)
from adops.application.ports import (
    ConnectorNotInstalledError,
    ResolvedCommunitySource,
    ResolvedConnection,
    ResolvedMongo,
    ResolvedSource,
)
from adops.application.secrets import MissingSecretError
from adops.domain.environment import Environment

PASSWORD = "s3cr3t-pa55"


def postgres(host: str, password_env: str, kind: str = "postgres") -> dict:
    return {
        "type": kind,
        "host": host,
        "port": 5432,
        "database": "db",
        "user": "adops",
        "password_env": password_env,
    }


ENVIRONMENT = Environment.model_validate(
    {
        "warehouse": postgres("warehouse.internal", "WAREHOUSE_PASSWORD"),
        "sources": {
            "shop": postgres("shop.internal", "SHOP_PASSWORD"),
            "crm": postgres("crm.internal", "CRM_PASSWORD"),
        },
        "targets": {
            "hubspot": postgres("hubspot.internal", "HUBSPOT_PASSWORD"),
            "ads": postgres("ads.internal", "ADS_PASSWORD"),
        },
    }
)
ENV_VALUES = {
    name: PASSWORD
    for name in (
        "WAREHOUSE_PASSWORD",
        "SHOP_PASSWORD",
        "CRM_PASSWORD",
        "HUBSPOT_PASSWORD",
        "ADS_PASSWORD",
    )
}


@dataclass
class FakeProbe:
    unreachable_hosts: set[str] = field(default_factory=set)
    duckdb_ok: bool = True
    postgres_calls: list[ResolvedConnection] = field(default_factory=list)
    source_calls: list[ResolvedSource] = field(default_factory=list)
    duckdb_calls: list[str] = field(default_factory=list)

    def postgres(self, connection: ResolvedConnection) -> bool:
        self.postgres_calls.append(connection)
        return connection.host not in self.unreachable_hosts

    def source(self, connection: ResolvedSource) -> bool:
        self.source_calls.append(connection)
        if isinstance(connection, ResolvedMongo):
            return False
        return connection.host not in self.unreachable_hosts

    def duckdb(self, path: str) -> bool:
        self.duckdb_calls.append(path)
        return self.duckdb_ok


def ok(kind: ConnectionKind, name: str) -> ConnectionResult:
    return ConnectionResult(kind, name, True)


def test_every_connection_reachable_in_order_with_sources_sorted():
    probe = FakeProbe()

    results = check_connections(ENVIRONMENT, ["shop", "crm", "shop"], ENV_VALUES, probe)

    assert results == [
        ok(ConnectionKind.WAREHOUSE, "warehouse"),
        ok(ConnectionKind.SOURCE, "crm"),
        ok(ConnectionKind.SOURCE, "shop"),
        ok(ConnectionKind.TARGET, "hubspot"),
        ok(ConnectionKind.TARGET, "ads"),
    ]
    assert [c.host for c in probe.postgres_calls] == [
        "warehouse.internal",
        "hubspot.internal",
        "ads.internal",
    ]
    assert [(c.host, c.kind) for c in probe.source_calls] == [
        ("crm.internal", "postgres"),
        ("shop.internal", "postgres"),
    ]
    assert {c.password for c in [*probe.postgres_calls, *probe.source_calls]} == {PASSWORD}


def test_an_unreachable_warehouse_still_checks_every_source_and_target():
    probe = FakeProbe(unreachable_hosts={"warehouse.internal"})

    results = check_connections(ENVIRONMENT, ["shop", "crm"], ENV_VALUES, probe)

    assert [(r.kind, r.name, r.ok) for r in results] == [
        (ConnectionKind.WAREHOUSE, "warehouse", False),
        (ConnectionKind.SOURCE, "crm", True),
        (ConnectionKind.SOURCE, "shop", True),
        (ConnectionKind.TARGET, "hubspot", True),
        (ConnectionKind.TARGET, "ads", True),
    ]
    assert results[0].message == "Warehouse is unreachable" == WAREHOUSE_UNREACHABLE


def test_each_unreachable_kind_has_its_fixed_message():
    probe = FakeProbe(unreachable_hosts={"warehouse.internal", "shop.internal", "ads.internal"})

    results = check_connections(ENVIRONMENT, ["shop"], ENV_VALUES, probe)

    assert [r.message for r in results] == [
        "Warehouse is unreachable",
        "Source shop is unreachable",
        None,
        "Target ads is unreachable",
    ]
    assert source_unreachable("shop") == "Source shop is unreachable"
    assert target_unreachable("ads") == "Target ads is unreachable"


def test_a_missing_secret_fails_only_that_source_with_the_existing_text():
    env_values = {k: v for k, v in ENV_VALUES.items() if k != "SHOP_PASSWORD"}
    probe = FakeProbe()

    results = check_connections(ENVIRONMENT, ["shop", "crm"], env_values, probe)

    assert [r.ok for r in results] == [True, True, False, True, True]
    assert results[2] == ConnectionResult(
        ConnectionKind.SOURCE, "shop", False, str(MissingSecretError(["SHOP_PASSWORD"]))
    )
    assert "shop.internal" not in [c.host for c in probe.source_calls]


def test_a_missing_secret_on_the_warehouse_or_a_target_fails_only_that_entry():
    env_values = {
        k: v for k, v in ENV_VALUES.items() if k not in {"WAREHOUSE_PASSWORD", "ADS_PASSWORD"}
    }

    results = check_connections(ENVIRONMENT, [], env_values, FakeProbe())

    assert [(r.name, r.message) for r in results] == [
        ("warehouse", str(MissingSecretError(["WAREHOUSE_PASSWORD"]))),
        ("hubspot", None),
        ("ads", str(MissingSecretError(["ADS_PASSWORD"]))),
    ]


def test_a_source_not_in_the_environment_is_a_failed_result():
    probe = FakeProbe()

    results = check_connections(ENVIRONMENT, ["billing", "shop"], ENV_VALUES, probe)

    assert results[1] == ConnectionResult(
        ConnectionKind.SOURCE, "billing", False, "Source billing is unreachable"
    )
    assert results[2] == ok(ConnectionKind.SOURCE, "shop")


def test_a_duckdb_warehouse_is_probed_by_path_and_zero_targets_report_nothing_more():
    environment = Environment.model_validate(
        {
            "warehouse": {"type": "duckdb", "path": "warehouse.duckdb"},
            "sources": {"shop": postgres("shop.internal", "SHOP_PASSWORD")},
        }
    )
    probe = FakeProbe(duckdb_ok=False)

    results = check_connections(environment, ["shop"], ENV_VALUES, probe)

    assert results == [
        ConnectionResult(ConnectionKind.WAREHOUSE, "warehouse", False, WAREHOUSE_UNREACHABLE),
        ok(ConnectionKind.SOURCE, "shop"),
    ]
    assert probe.duckdb_calls == ["warehouse.duckdb"]
    assert probe.postgres_calls == []


def test_no_message_carries_a_password_host_or_dsn():
    env_values = {k: v for k, v in ENV_VALUES.items() if k != "CRM_PASSWORD"}
    probe = FakeProbe(unreachable_hosts={"warehouse.internal", "shop.internal", "hubspot.internal"})

    results = check_connections(ENVIRONMENT, ["shop", "crm", "billing"], env_values, probe)

    messages = [r.message for r in results if r.message]
    assert len(messages) == 5
    for message in messages:
        assert PASSWORD not in message
        assert "postgresql://" not in message
        assert ".internal" not in message


MIXED = Environment.model_validate(
    {
        "warehouse": postgres("warehouse.internal", "WAREHOUSE_PASSWORD"),
        "sources": {
            "app": postgres("app.internal", "APP_PASSWORD"),
            "erp": postgres("erp.internal", "ERP_PASSWORD", "mssql"),
            "shopdb": postgres("shopdb.internal", "SHOPDB_PASSWORD", "mysql"),
        },
        "targets": {"hubspot": postgres("hubspot.internal", "HUBSPOT_PASSWORD")},
    }
)
MIXED_VALUES = {
    name: PASSWORD
    for name in (
        "WAREHOUSE_PASSWORD",
        "APP_PASSWORD",
        "ERP_PASSWORD",
        "SHOPDB_PASSWORD",
        "HUBSPOT_PASSWORD",
    )
}


def test_postgres_mysql_and_mssql_sources_each_go_through_the_source_probe():
    probe = FakeProbe()

    results = check_connections(MIXED, ["shopdb", "erp", "app"], MIXED_VALUES, probe)

    assert results == [
        ok(ConnectionKind.WAREHOUSE, "warehouse"),
        ok(ConnectionKind.SOURCE, "app"),
        ok(ConnectionKind.SOURCE, "erp"),
        ok(ConnectionKind.SOURCE, "shopdb"),
        ok(ConnectionKind.TARGET, "hubspot"),
    ]
    assert [(c.host, c.kind) for c in probe.source_calls] == [
        ("app.internal", "postgres"),
        ("erp.internal", "mssql"),
        ("shopdb.internal", "mysql"),
    ]
    assert [c.host for c in probe.postgres_calls] == ["warehouse.internal", "hubspot.internal"]


@pytest.mark.parametrize(("name", "kind"), [("shopdb", "mysql"), ("erp", "mssql")])
def test_a_mysql_or_mssql_source_follows_the_source_probe_answer(name, kind):
    for reachable in (True, False):
        unreachable = set() if reachable else {f"{name}.internal"}
        probe = FakeProbe(unreachable_hosts=unreachable)

        [result] = check_connections(MIXED, [name], MIXED_VALUES, probe)[1:2]

        expected_message = None if reachable else source_unreachable(name)
        assert result == ConnectionResult(ConnectionKind.SOURCE, name, reachable, expected_message)
        assert [(c.host, c.kind) for c in probe.source_calls] == [(f"{name}.internal", kind)]
        assert all(c.host != f"{name}.internal" for c in probe.postgres_calls)


@pytest.mark.parametrize(
    ("name", "variable"), [("shopdb", "SHOPDB_PASSWORD"), ("erp", "ERP_PASSWORD")]
)
def test_a_mysql_or_mssql_source_without_its_password_is_reported_and_not_dialed(name, variable):
    env_values = {k: v for k, v in MIXED_VALUES.items() if k != variable}
    alone = FakeProbe()

    [source_result] = check_connections(MIXED, [name], env_values, alone)[1:2]

    missing = ConnectionResult(
        ConnectionKind.SOURCE, name, False, str(MissingSecretError([variable]))
    )
    assert source_result == missing
    assert alone.source_calls == []

    beside = FakeProbe()
    results = check_connections(MIXED, ["app", name], env_values, beside)

    assert results[1:3] == [ok(ConnectionKind.SOURCE, "app"), missing]
    assert [c.host for c in beside.source_calls] == ["app.internal"]
    for result in results:
        assert PASSWORD not in (result.message or "")


MONGO_URI = "mongodb://adops:S3NTINEL@mongo.example:27017/shop"
MONGO_ENVIRONMENT = Environment.model_validate(
    {
        "warehouse": postgres("warehouse.internal", "WAREHOUSE_PASSWORD"),
        "sources": {
            "events": {
                "type": "mongodb",
                "connection_string_env": "EVENTS_MONGO",
                "database": "shop",
            }
        },
    }
)


def test_a_mongodb_source_is_probed_with_its_resolved_connection_string():
    probe = FakeProbe()

    results = check_connections(
        MONGO_ENVIRONMENT,
        ["events"],
        {"WAREHOUSE_PASSWORD": PASSWORD, "EVENTS_MONGO": MONGO_URI},
        probe,
    )

    assert probe.source_calls == [ResolvedMongo(connection_string=MONGO_URI, database="shop")]
    assert results[1] == ConnectionResult(
        ConnectionKind.SOURCE, "events", False, "Source events is unreachable"
    )
    assert "S3NTINEL" not in repr(results)


def test_a_mongodb_source_with_its_variable_unset_names_the_variable():
    probe = FakeProbe()

    results = check_connections(
        MONGO_ENVIRONMENT, ["events"], {"WAREHOUSE_PASSWORD": PASSWORD}, probe
    )

    assert results[1] == ConnectionResult(
        ConnectionKind.SOURCE,
        "events",
        False,
        str(MissingSecretError(["EVENTS_MONGO"])),
    )
    assert probe.source_calls == []


COMMUNITY_ENVIRONMENT = Environment.model_validate(
    {
        "warehouse": postgres("warehouse.internal", "WAREHOUSE_PASSWORD"),
        "sources": {
            "shop": {
                "type": "airbyte",
                "connector": "source-faker",
                "version": "7.2.4",
                "config": {"auth": {"token_env": "SHOP_TOKEN"}, "keys": [{"key_env": "SHOP_KEY"}]},
            },
            "crm": postgres("crm.internal", "CRM_PASSWORD"),
        },
        "targets": {"hubspot": postgres("hubspot.internal", "HUBSPOT_PASSWORD")},
    }
)
COMMUNITY_ENV = {**ENV_VALUES, "SHOP_TOKEN": "tok-S3NTINEL", "SHOP_KEY": "key-S3NTINEL"}


@dataclass
class CommunityProbe(FakeProbe):
    community: Exception | bool = True

    def source(self, connection: ResolvedSource) -> bool:
        if not isinstance(connection, ResolvedCommunitySource):
            return super().source(connection)
        self.source_calls.append(connection)
        if isinstance(self.community, Exception):
            raise self.community
        return self.community


def test_a_community_source_is_probed_with_every_config_secret_resolved():
    probe = CommunityProbe()

    results = check_connections(COMMUNITY_ENVIRONMENT, ["shop"], COMMUNITY_ENV, probe)

    [resolved] = probe.source_calls
    assert isinstance(resolved, ResolvedCommunitySource)
    assert resolved.config == {"auth": {"token": "tok-S3NTINEL"}, "keys": [{"key": "key-S3NTINEL"}]}
    assert results[1] == ok(ConnectionKind.SOURCE, "shop")


def test_a_community_source_missing_one_config_secret_names_it_and_is_not_probed():
    probe = CommunityProbe()
    env = {name: value for name, value in COMMUNITY_ENV.items() if name != "SHOP_KEY"}

    results = check_connections(COMMUNITY_ENVIRONMENT, ["shop"], env, probe)

    assert results[1] == ConnectionResult(
        ConnectionKind.SOURCE, "shop", False, str(MissingSecretError(["SHOP_KEY"]))
    )
    assert probe.source_calls == []


def test_a_connector_not_installed_yet_is_a_setup_message_and_the_rest_is_still_checked():
    probe = CommunityProbe(community=ConnectorNotInstalledError("source-faker", "7.2.4"))

    results = check_connections(COMMUNITY_ENVIRONMENT, ["crm", "shop"], COMMUNITY_ENV, probe)

    assert results == [
        ok(ConnectionKind.WAREHOUSE, "warehouse"),
        ok(ConnectionKind.SOURCE, "crm"),
        ConnectionResult(
            ConnectionKind.SOURCE,
            "shop",
            False,
            "Source shop: connector source-faker 7.2.4 is not installed yet; "
            "it installs on the first run",
        ),
        ok(ConnectionKind.TARGET, "hubspot"),
    ]
    assert "S3NTINEL" not in repr(results)


def test_an_unreachable_community_source_has_the_fixed_unreachable_message():
    probe = CommunityProbe(community=False)

    results = check_connections(COMMUNITY_ENVIRONMENT, ["shop"], COMMUNITY_ENV, probe)

    assert results[1] == ConnectionResult(
        ConnectionKind.SOURCE, "shop", False, source_unreachable("shop")
    )
    assert source_unreachable("shop") == "Source shop is unreachable"


def test_any_other_probe_error_is_not_mistaken_for_a_missing_install():
    probe = CommunityProbe(community=RuntimeError("probe bug"))

    with pytest.raises(RuntimeError, match="probe bug"):
        check_connections(COMMUNITY_ENVIRONMENT, ["shop"], COMMUNITY_ENV, probe)


def test_connector_not_installed_holds_only_the_connector_label_and_version():
    error = ConnectorNotInstalledError("source-faker", "7.2.4")

    assert error.args == ("source-faker", "7.2.4")
    assert (error.label, error.version) == ("source-faker", "7.2.4")
    assert str(error) == "('source-faker', '7.2.4')"
