import pytest
from conftest import SQL_DIALECTS
from dialects.sql import recorded_sql

from adops.application.ports import StepStatus
from adops.application.run_pipeline import EmptySourceTableError
from adops.domain.checks import CheckName, CheckStatus
from adops.domain.pipeline import SyncStep

CUSTOMERS = {"name": "customers", "mode": "full_refresh", "primary_key": "id"}
ORDERS = {"name": "orders", "mode": "incremental", "primary_key": "id", "cursor": "updated_at"}
SYNC_ORDERS = {"name": "sync_orders", "source": "shop", "tables": [ORDERS]}
SYNC_CUSTOMERS = {"name": "sync_customers", "source": "shop", "tables": [CUSTOMERS]}

PASS = CheckStatus.PASS
FULL_REFRESH_CHECKS = [
    (CheckName.SOURCE_TABLES_EXIST, PASS),
    (CheckName.SOURCE_NOT_EMPTY, PASS),
    (CheckName.PRIMARY_KEY_UNIQUE, PASS),
    (CheckName.PRIMARY_KEY_NOT_NULL, PASS),
    (CheckName.ROW_COUNT_MATCHES, PASS),
]
INCREMENTAL_CHECKS = [
    (CheckName.SOURCE_TABLES_EXIST, PASS),
    (CheckName.SOURCE_NOT_EMPTY, PASS),
    (CheckName.PRIMARY_KEY_UNIQUE, PASS),
    (CheckName.PRIMARY_KEY_NOT_NULL, PASS),
    (CheckName.NO_ROW_LOSS, PASS),
    (CheckName.CURSOR_NOT_BACKWARDS, PASS),
]


sql_only = pytest.mark.parametrize("source_kind", SQL_DIALECTS, indirect=True)


def verdicts(checks, table):
    return [(check.check, check.status) for check in checks if check.table == table]


@sql_only
def test_built_in_checks_pass_on_a_healthy_sync(project):
    result = project.run(
        {"name": "sync_shop", "source": "shop", "tables": [CUSTOMERS, ORDERS]},
    )

    report = result.steps[0]
    assert report.status is StepStatus.PASSED
    assert verdicts(report.checks, "customers") == FULL_REFRESH_CHECKS
    assert verdicts(report.checks, "orders") == INCREMENTAL_CHECKS


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("drop_column", "Breaking Change in orders: amount dropped"),
        ("retype_column", "Breaking Change in orders: amount retyped ({old} -> {new})"),
    ],
)
@sql_only
def test_a_breaking_change_halts_its_step_and_later_steps_do_not_run(
    source, project, change, message
):
    assert project.run(SYNC_ORDERS, SYNC_CUSTOMERS).succeeded
    source.dialect.insert_orders(source.connection, (4, "2026-01-04 10:00:00", 40))
    getattr(source.dialect, change)(source.connection, "orders", "amount")

    halted = project.run(SYNC_ORDERS, SYNC_CUSTOMERS)

    orders, customers = halted.steps
    assert orders.status is StepStatus.FAILED
    expected = message.format(old=source.dialect.INTEGER_TYPE, new=source.dialect.RETYPED_TYPE)
    assert orders.error == f"Step sync_orders: {expected}"
    assert orders.rows_loaded == {}
    assert customers.status is StepStatus.SKIPPED
    assert project.warehouse_count("orders") == 3


@sql_only
def test_preflight_asks_for_one_row_of_each_table_and_never_counts(source, project):
    refunds = {**CUSTOMERS, "name": "refunds"}
    tables = [CUSTOMERS, ORDERS, refunds]
    step = SyncStep.model_validate({"name": "sync_shop", "source": "shop", "tables": tables})
    source.dialect.truncate(source.connection, "customers")

    with recorded_sql() as sent:
        facts = project.sync().preflight(step, source.connection, project.warehouse)

    assert {table: found.has_rows for table, found in facts.items()} == {
        "customers": False,
        "orders": True,
        "refunds": None,
    }
    from_tables = [sql for sql in sent if "FROM customers" in sql or "FROM orders" in sql]
    assert len(from_tables) == 2
    assert not [sql for sql in sent if "count(" in sql.lower().replace(" ", "")]


@sql_only
def test_an_empty_source_table_raises_empty_source_table_error(source, project):
    source.dialect.truncate(source.connection, "orders")

    with pytest.raises(EmptySourceTableError) as raised:
        project.planned(SYNC_ORDERS, source.connection)(project.sync())

    assert raised.value.table == "orders"
    assert (
        str(raised.value) == "Pipeline shop, Step sync_orders, table orders: Source table is empty"
    )
