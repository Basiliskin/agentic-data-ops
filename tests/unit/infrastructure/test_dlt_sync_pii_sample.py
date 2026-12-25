import hashlib
import hmac
import sqlite3
from pathlib import Path

import duckdb
import pytest

from adops.application.pii_plan import PiiPlan
from adops.application.ports import ResolvedConnection, ResolvedDuckDb, SyncResult
from adops.domain.pii import PiiTreatment, SampledPiiCount
from adops.domain.pipeline import SyncStep
from adops.domain.redaction import BUILTIN_RULES
from adops.infrastructure import sql_table_load
from adops.infrastructure.dlt_sync import DltSync
from adops.infrastructure.pii_redact import Match

PII_SALT = "sample-salt"


class Shop:
    """A SQLite Source and a DuckDB Warehouse in a temporary Project directory."""

    def __init__(self, project: Path) -> None:
        project.mkdir(exist_ok=True)
        self.project = project
        self.source_path = project / "shop.db"
        self.source = ResolvedConnection(
            host="", port=0, database=str(self.source_path), user="", password=""
        )
        self.warehouse_path = project / "warehouse.duckdb"
        self.warehouse = ResolvedDuckDb(str(self.warehouse_path))

    def execute(self, *statements: str) -> None:
        with sqlite3.connect(self.source_path) as connection:
            for statement in statements:
                connection.execute(statement)

    def warehouse_rows(self, sql: str) -> list[tuple]:
        with duckdb.connect(str(self.warehouse_path)) as connection:
            return connection.execute(sql).fetchall()

    def adapter(self, pii: PiiPlan | None = None) -> DltSync:
        return DltSync(
            self.project,
            "shop",
            environment="dev",
            source_kind="sqlite",
            warehouse_kind="duckdb",
            pii=pii,
        )

    def sync(self, sync_step: SyncStep, pii: PiiPlan | None = None) -> SyncResult:
        return self.adapter(pii).sync(sync_step, self.source, self.warehouse)


@pytest.fixture
def shop(tmp_path: Path) -> Shop:
    return Shop(tmp_path / "shop")


def step(*tables: dict[str, object], name: str = "people") -> SyncStep:
    return SyncStep.model_validate({"name": name, "source": "shop", "tables": list(tables)})


def full_refresh(name: str, **extra: object) -> dict[str, object]:
    return {"name": name, "mode": "full_refresh", "primary_key": "id", **extra}


def incremental(name: str, **extra: object) -> dict[str, object]:
    return {"name": name, "mode": "incremental", "primary_key": "id", "cursor": "at", **extra}


def count(table: str, column: str, rule: str, hits: int, rows: int) -> SampledPiiCount:
    return SampledPiiCount(table, column, rule, hits, rows, timed_out=False)


def hmac_hex(value: object) -> str:
    return hmac.new(PII_SALT.encode(), str(value).encode(), hashlib.sha256).hexdigest()


def with_people(shop: Shop) -> None:
    shop.execute(
        "CREATE TABLE people (id INTEGER PRIMARY KEY, remarks TEXT, city TEXT)",
        "INSERT INTO people VALUES (1, 'write to jane@example.com', 'Oslo'), "
        "(2, 'no contact', 'Rome'), (3, 'call +1 415 555 0100', 'Lima')",
    )


def test_a_table_with_no_pii_setting_returns_counts_for_its_text_columns(shop):
    with_people(shop)

    result = shop.sync(step(full_refresh("people")))

    assert result.sampled_pii == (
        count("people", "remarks", "email", 1, 3),
        count("people", "remarks", "phone", 1, 3),
    )


def test_a_marked_column_is_skipped_and_an_unmarked_one_in_the_same_table_is_counted(shop):
    shop.execute(
        "CREATE TABLE contacts (id INTEGER PRIMARY KEY, email TEXT, notes TEXT)",
        "INSERT INTO contacts VALUES (1, 'a@b.io', 'reach c@d.io'), (2, 'e@f.io', 'none')",
    )
    plan = PiiPlan({("contacts", "contacts"): {"email": PiiTreatment.HASH}}, PII_SALT)

    result = shop.sync(step(full_refresh("contacts", pii={"email": "hash"}), name="contacts"), plan)

    assert result.sampled_pii == (count("contacts", "notes", "email", 1, 2),)
    assert shop.warehouse_rows("SELECT id, email FROM raw_shop.contacts ORDER BY id") == [
        (1, hmac_hex("a@b.io")),
        (2, hmac_hex("e@f.io")),
    ]


def test_a_two_table_step_returns_the_counts_of_both_tables(shop):
    with_people(shop)
    shop.execute(
        "CREATE TABLE leads (id INTEGER PRIMARY KEY, source TEXT)",
        "INSERT INTO leads VALUES (1, 'from x@y.io'), (2, 'from z@y.io')",
    )

    result = shop.sync(step(full_refresh("people"), full_refresh("leads")))

    assert result.sampled_pii == (
        count("people", "remarks", "email", 1, 3),
        count("people", "remarks", "phone", 1, 3),
        count("leads", "source", "email", 2, 2),
    )


def test_a_string_primary_key_and_cursor_are_never_counted(shop):
    shop.execute(
        "CREATE TABLE logins (id TEXT PRIMARY KEY, at TEXT, kind TEXT)",
        "INSERT INTO logins VALUES ('a@b.io', 'c@d.io', 'web'), ('e@f.io', 'g@h.io', 'app')",
    )

    result = shop.sync(step(incremental("logins"), name="logins"))

    assert result.rows_loaded == {"logins": 2}
    assert result.sampled_pii == ()


def with_messages(shop: Shop, first: int, last: int) -> None:
    shop.execute(
        "CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, at INTEGER, "
        "body TEXT, subject TEXT)",
        *(
            f"INSERT INTO messages VALUES ({n}, {n}, 'from u{n}@x.io', 'hello')"  # noqa: S608
            for n in range(first, last + 1)
        ),
    )


def test_an_incremental_run_counts_only_the_rows_it_loads_with_one_adapter(shop):
    messages, adapter = step(incremental("messages"), name="messages"), shop.adapter()
    with_messages(shop, 1, 5)
    first = adapter.sync(messages, shop.source, shop.warehouse)
    with_messages(shop, 6, 7)

    second = adapter.sync(messages, shop.source, shop.warehouse)

    assert first.sampled_pii == (count("messages", "body", "email", 5, 5),)
    assert second.rows_loaded == {"messages": 2}
    assert second.sampled_pii == (count("messages", "body", "email", 2, 2),)


def test_a_run_that_loads_no_rows_returns_no_counts(shop):
    messages = step(incremental("messages"), name="messages")
    with_messages(shop, 1, 3)
    shop.sync(messages)

    result = shop.sync(messages)

    assert result.rows_loaded == {"messages": 0}
    assert result.sampled_pii == ()


def with_typed_rows(shop: Shop) -> None:
    shop.execute(
        "CREATE TABLE typed (id INTEGER PRIMARY KEY, qty INTEGER, price REAL, "
        "note TEXT, gone TEXT)",
        "INSERT INTO typed VALUES (1, 4, 2.5, 'mail a@b.io', NULL), "
        "(2, NULL, 0.25, NULL, 'x'), (3, 7, NULL, 'plain', 'y')",
    )


def loaded_typed(shop: Shop) -> tuple[list[tuple], list[tuple]]:
    rows = shop.warehouse_rows("SELECT id, qty, price, note, gone FROM raw_shop.typed ORDER BY id")
    types = shop.warehouse_rows(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'raw_shop' AND table_name = 'typed' ORDER BY column_name"
    )
    return rows, types


def test_loaded_rows_and_types_are_the_same_with_and_without_sampling(tmp_path, monkeypatch):
    sampled, unsampled = Shop(tmp_path / "sampled"), Shop(tmp_path / "unsampled")
    typed = step(full_refresh("typed"), name="typed")
    for shop in (sampled, unsampled):
        with_typed_rows(shop)

    result = sampled.sync(typed)
    monkeypatch.setattr(sql_table_load, "_counted", lambda _sample, row: row)
    unsampled.sync(typed)

    assert result.sampled_pii == (count("typed", "note", "email", 1, 3),)
    assert loaded_typed(sampled) == loaded_typed(unsampled)
    assert loaded_typed(sampled)[0] == [
        (1, 4, 2.5, "mail a@b.io", None),
        (2, None, 0.25, None, "x"),
        (3, 7, None, "plain", "y"),
    ]


def test_a_rule_time_limit_while_sampling_leaves_the_sync_successful(shop, monkeypatch):
    with_people(shop)

    def slow_email(rule, value):
        return Match.TIMED_OUT if rule is BUILTIN_RULES["email"] else Match.MISS

    monkeypatch.setattr("adops.infrastructure.pii_sample.has_match", slow_email)

    result = shop.sync(step(full_refresh("people")))

    assert result.rows_loaded == {"people": 3}
    assert {(c.column, c.rule, c.timed_out) for c in result.sampled_pii} == {
        ("remarks", "email", True),
        ("city", "email", True),
    }
