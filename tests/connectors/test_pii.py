"""pii: on real MySQL and SQL Server Sources, run the way adops run runs a Project."""

import hashlib
import hmac
from typing import Any

import pytest
from conftest import (
    BRANCH,
    BRANCH_RAW_SCHEMA,
    PII_SALT,
    SOURCE,
    SQL_DIALECTS,
    ProjectOnDisk,
    SourceDatabase,
)
from dialects.sql import execute

from adops.application.ports import RunResult, StepReport, StepStatus
from adops.application.secrets import MissingSecretError

sql_only = pytest.mark.parametrize("source_kind", SQL_DIALECTS, indirect=True)
mysql_only = pytest.mark.parametrize("source_kind", ["mysql"], indirect=True)

STAGE = "stage"
RELOADED = "people: reloaded from the Source because a pii change was accepted"
DATETIME = {"mysql": "DATETIME", "mssql": "DATETIME2(0)"}
NOTE_TYPE = {"mysql": "TEXT", "mssql": "VARCHAR(200)"}
NOTES = (
    "write to ann@example.com, card 4111 1111 1111 1111",
    "bob@example.com typed 4111 1111 1111 1112",
    "cy@example.com and dee.x@mail.example.org",
)
CARDS = (4000000000000001, 4000000000000002, 4000000000000003)
PEOPLE = [
    (1, "2026-01-01 10:00:00", "ann@example.com", "555-0101", 10, "ann", CARDS[0], NOTES[0]),
    (2, "2026-01-02 10:00:00", "bob@example.com", "555-0102", None, "bob", CARDS[1], NOTES[1]),
    (3, "2026-01-03 10:00:00", "cy@example.com", "555-0103", 30, "cy", CARDS[2], NOTES[2]),
]
LATER = (4, "2026-01-04 10:00:00", "dee@example.com", "555-0104", 40, "dee", 4000000000000004, "n4")
RAW_EMAILS = ("ann@example.com", "bob@example.com", "cy@example.com", "dee.x@mail.example.org")


@pytest.fixture
def people(source: SourceDatabase) -> list[tuple[Any, ...]]:
    execute(
        source.connection,
        [
            "CREATE TABLE people (id INT PRIMARY KEY,"
            f" updated_at {DATETIME[source.kind]} NOT NULL, email VARCHAR(100),"
            " phone VARCHAR(30), amount INT NULL, nickname VARCHAR(30), card BIGINT,"
            f" note {NOTE_TYPE[source.kind]})"
        ],
    )
    insert(source, *PEOPLE)
    return list(PEOPLE)


def insert(source: SourceDatabase, *rows: tuple[Any, ...]) -> None:
    values = ", ".join(
        "(" + ", ".join("NULL" if value is None else repr(value) for value in row) + ")"
        for row in rows
    )
    execute(source.connection, [f"INSERT INTO people VALUES {values}"])


def digest(value: Any) -> str:
    return hmac.new(PII_SALT.encode(), str(value).encode(), hashlib.sha256).hexdigest()


def sync_people(mode: str = "incremental", **pii: Any) -> dict[str, Any]:
    table: dict[str, Any] = {"name": "people", "mode": mode, "primary_key": "id"}
    if mode == "incremental":
        table["cursor"] = "updated_at"
    if pii:
        table["pii"] = pii
    return {"name": "sync_people", "source": SOURCE, "tables": [table]}


def passed(result: RunResult) -> StepReport:
    [report] = result.steps
    assert report.status is StepStatus.PASSED, report.error
    return report


def failed(result: RunResult) -> str:
    [report] = result.steps
    assert report.status is StepStatus.FAILED
    assert report.error is not None
    return report.error


def hashed_rows(project: ProjectOnDisk, environment: str, column: str, **at: str) -> list:
    return [value for _, value in project.rows(environment, "people", "id", column, **at)]


@sql_only
def test_a_dropped_column_is_absent_and_a_hashed_one_holds_the_salted_hmac(project_on_disk, people):
    step = sync_people("full_refresh", phone="drop", email="hash", amount="hash")

    report = passed(project_on_disk.run(step, environment=STAGE))

    assert report.rows_loaded == {"people": 3}
    columns = project_on_disk.columns(STAGE, "people")
    assert "phone" not in columns
    assert columns["email"] == columns["amount"] == "VARCHAR"
    assert hashed_rows(project_on_disk, STAGE, "email") == [digest(row[2]) for row in people]
    assert hashed_rows(project_on_disk, STAGE, "amount") == [digest(10), None, digest(30)]


@sql_only
def test_keep_is_raw_in_stage_and_hashed_in_a_branch_run(project_on_disk, people):
    step = sync_people(nickname="keep")

    passed(project_on_disk.run(step, branch=BRANCH))
    passed(project_on_disk.run(step, environment=STAGE))

    in_branch = hashed_rows(project_on_disk, STAGE, "nickname", schema=BRANCH_RAW_SCHEMA)
    assert in_branch == [digest(row[5]) for row in people]
    assert hashed_rows(project_on_disk, STAGE, "nickname") == [row[5] for row in people]


@sql_only
def test_a_hashing_run_without_the_salt_writes_no_rows(project_on_disk, people):
    with pytest.raises(MissingSecretError):
        project_on_disk.run(sync_people(email="hash"), environment=STAGE, salt=None)

    assert project_on_disk.columns(STAGE, "people") == {}


@sql_only
def test_an_accepted_hash_on_a_loaded_bigint_column_reloads_it_as_text(
    source, project_on_disk, people
):
    passed(project_on_disk.run(sync_people(), environment=STAGE))
    insert(source, LATER)
    hashed = sync_people(card="hash")

    error = failed(project_on_disk.run(hashed, environment=STAGE))
    project_on_disk.record("hash-card", "people", "card retyped (bigint -> text)")
    report = passed(project_on_disk.run(hashed, environment=STAGE))

    assert "Breaking Change in people: card retyped (bigint -> text)" in error
    assert RELOADED in report.notes
    assert report.rows_loaded == {"people": 4}
    assert project_on_disk.columns(STAGE, "people")["card"] == "VARCHAR"
    assert hashed_rows(project_on_disk, STAGE, "card") == [
        digest(row[6]) for row in [*people, LATER]
    ]


@sql_only
def test_an_accepted_drop_on_an_incremental_table_reloads_every_source_row(
    source, project_on_disk, people
):
    passed(project_on_disk.run(sync_people()))
    insert(source, LATER)
    dropped = sync_people(email="drop")

    error = failed(project_on_disk.run(dropped))
    accepted = project_on_disk.accept_in_dev("people")
    report = passed(project_on_disk.run(dropped))

    assert error == "Step sync_people: Breaking Change in people: email dropped"
    assert accepted.accepted is not None
    assert accepted.accepted.reloaded_tables == ("people",)
    assert "email" not in project_on_disk.columns("dev", "people")
    assert report.rows_loaded == {"people": 4}
    assert project_on_disk.rows("dev", "people", "id") == [(1,), (2,), (3,), (4,)]


@mysql_only
def test_a_hash_added_to_a_loaded_text_column_reloads_the_table_with_no_record(
    project_on_disk, people
):
    passed(project_on_disk.run(sync_people(), environment=STAGE))
    assert project_on_disk.columns(STAGE, "people")["note"] == "VARCHAR"
    hashed = sync_people(note="hash")

    report = passed(project_on_disk.run(hashed, environment=STAGE))
    again = passed(project_on_disk.run(hashed, environment=STAGE))

    assert not project_on_disk.has_records()
    assert RELOADED in report.notes
    assert report.rows_loaded == {"people": len(people)}
    assert hashed_rows(project_on_disk, STAGE, "note") == [digest(row[7]) for row in people]
    assert not any(RELOADED in note for note in again.notes)


@mysql_only
def test_keep_added_to_a_text_column_a_branch_loaded_raw_reloads_it_hashed(project_on_disk, people):
    passed(project_on_disk.run(sync_people(), branch=BRANCH))
    raw = hashed_rows(project_on_disk, STAGE, "note", schema=BRANCH_RAW_SCHEMA)
    kept = sync_people(note="keep")

    report = passed(project_on_disk.run(kept, branch=BRANCH))
    again = passed(project_on_disk.run(kept, branch=BRANCH))

    assert raw == [row[7] for row in people]
    assert not project_on_disk.has_records()
    assert RELOADED in report.notes
    assert report.rows_loaded == {"people": len(people)}
    in_branch = hashed_rows(project_on_disk, STAGE, "note", schema=BRANCH_RAW_SCHEMA)
    assert in_branch == [digest(row[7]) for row in people]
    assert not any(RELOADED in note for note in again.notes)


def notes(project: ProjectOnDisk) -> list[str]:
    return hashed_rows(project, STAGE, "note")


@sql_only
def test_redact_replaces_emails_and_luhn_valid_cards_before_load(project_on_disk, people):
    step = sync_people(note={"redact": ["email", "card"]})

    report = passed(project_on_disk.run(step, environment=STAGE))

    assert report.rows_loaded == {"people": 3}
    loaded = notes(project_on_disk)
    assert loaded == [
        "write to <email>, card <card>",
        "<email> typed 4111 1111 1111 1112",
        "<email> and <email>",
    ]
    raw_values = [*RAW_EMAILS, "4111 1111 1111 1111"]
    assert not [raw for raw in raw_values if any(raw in note for note in loaded)]


@sql_only
def test_editing_a_used_rule_reloads_the_table_with_the_new_redaction(
    source, project_on_disk, people
):
    step = sync_people(note={"redact": ["contact"]})
    domain_only = {"contact": {"pattern": r"@example\.com", "replace": "token"}}
    whole_address = {"contact": {"pattern": r"[\w.]+@[\w.]+\.\w+", "replace": "token"}}

    passed(project_on_disk.run(step, environment=STAGE, pii_rules=domain_only))
    first = notes(project_on_disk)
    insert(source, LATER)
    report = passed(project_on_disk.run(step, environment=STAGE, pii_rules=whole_address))

    assert first[0] == "write to ann<contact>, card 4111 1111 1111 1111"
    assert not project_on_disk.has_records()
    assert RELOADED in report.notes
    assert report.rows_loaded == {"people": 4}
    assert notes(project_on_disk) == [
        "write to <contact>, card 4111 1111 1111 1111",
        "<contact> typed 4111 1111 1111 1112",
        "<contact> and <contact>",
        "n4",
    ]


@sql_only
def test_a_runaway_rule_fails_the_sync_naming_the_rule_and_not_the_value(
    source, project_on_disk, people
):
    secret = "a" * 60 + "!"
    execute(source.connection, [f"UPDATE people SET note = '{secret}' WHERE id = 1"])
    runaway = {"runaway": {"pattern": "(a|aa)+$"}}

    error = failed(
        project_on_disk.run(
            sync_people(note={"redact": ["runaway"]}), environment=STAGE, pii_rules=runaway
        )
    )

    assert "Redaction Rule runaway ran past its time limit on one value" in error
    assert secret not in error
    assert project_on_disk.columns(STAGE, "people") == {}


SAMPLED_NOTE = (
    "Sampled values in columns with no pii: setting match personal data rules "
    "(counts only): people.note card 1 of 3; people.note email 3 of 3"
)


@sql_only
def test_an_unmarked_text_column_holding_emails_gets_a_counts_only_note(project_on_disk, people):
    step = sync_people("full_refresh", email="drop", phone="drop")

    report = passed(project_on_disk.run(step, environment=STAGE))

    assert SAMPLED_NOTE in report.notes
    seeded = [*RAW_EMAILS, "4111 1111 1111 1111", *(row[3] for row in people)]
    assert not [value for value in seeded if any(value in note for note in report.notes)]
