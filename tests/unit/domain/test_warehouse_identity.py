import os

import pytest

from adops.domain.environment import DuckDbConnection, PostgresConnection
from adops.domain.warehouse_identity import warehouse_identity


def postgres(**changes) -> PostgresConnection:
    fields = {
        "type": "postgres",
        "host": "warehouse.internal",
        "port": 5432,
        "database": "analytics",
        "user": "adops",
        "password_env": "WAREHOUSE_PASSWORD",
    }
    return PostgresConnection(**(fields | changes))


def duckdb(path: str) -> DuckDbConnection:
    return DuckDbConnection(type="duckdb", path=path)


def test_postgres_identity_ignores_user_and_password_env():
    same = warehouse_identity(postgres())

    assert warehouse_identity(postgres(user="someone_else")) == same
    assert warehouse_identity(postgres(password_env="ROTATED_PASSWORD")) == same


@pytest.mark.parametrize(
    "change", [{"host": "other.internal"}, {"database": "other"}, {"port": 6543}]
)
def test_postgres_identity_changes_with_where_the_warehouse_is(change):
    assert warehouse_identity(postgres(**change)) != warehouse_identity(postgres())


def test_postgres_and_duckdb_identities_differ():
    assert warehouse_identity(postgres()) != warehouse_identity(duckdb("warehouse.duckdb"))


def test_duckdb_identity_changes_with_the_file():
    assert warehouse_identity(duckdb("a.duckdb")) != warehouse_identity(duckdb("b.duckdb"))


def test_duckdb_path_is_normalized_as_written():
    assert warehouse_identity(duckdb("./data//w.duckdb")) == warehouse_identity(
        duckdb("data/w.duckdb")
    )


def test_relative_duckdb_path_is_the_same_under_two_release_roots(tmp_path, monkeypatch):
    identities = []
    for release in ("releases/aaaa111", "releases/bbbb222"):
        root = tmp_path / release
        root.mkdir(parents=True)
        monkeypatch.chdir(root)
        identities.append(warehouse_identity(duckdb("warehouse.duckdb")))

    assert os.getcwd().endswith("bbbb222")
    assert identities[0] == identities[1]


def test_identity_is_a_sha256_hex_digest():
    identity = warehouse_identity(postgres())

    assert len(identity) == 64 and int(identity, 16) >= 0
