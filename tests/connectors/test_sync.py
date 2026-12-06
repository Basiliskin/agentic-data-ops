import pytest
from conftest import SQL_DIALECTS

from adops.application.ports import StepStatus
from adops.domain.pipeline import SyncStep
from adops.domain.schema_snapshot import TableShape

CUSTOMERS = {"name": "customers", "mode": "full_refresh", "primary_key": "id"}
sql_only = pytest.mark.parametrize("source_kind", SQL_DIALECTS, indirect=True)


def customers(dialect) -> dict[str, str]:
    return {**CUSTOMERS, "primary_key": dialect.PRIMARY_KEY}


def orders_by(cursor: str) -> dict[str, str]:
    return {"name": "orders", "mode": "incremental", "primary_key": "id", "cursor": cursor}


def step(name: str, *tables: dict[str, str]) -> dict:
    return {"name": name, "source": "shop", "tables": list(tables)}


def test_full_refresh_loads_every_row_on_every_run(source, project):
    sync_customers = step("sync_customers", customers(source.dialect))
    first = project.run(sync_customers)
    source.dialect.delete_row(source.connection, "customers", 3)
    second = project.run(sync_customers)

    assert [report.status for report in first.steps] == [StepStatus.PASSED]
    assert first.steps[0].rows_loaded == {"customers": 3}
    assert second.steps[0].rows_loaded == {"customers": 2}
    assert project.warehouse_count("customers") == 2


@pytest.mark.parametrize("cursor", ["id", "updated_at"])
@sql_only
def test_incremental_sync_loads_only_rows_added_since_the_last_run(source, project, cursor):
    first = project.run(step("sync_orders", orders_by(cursor)))
    source.dialect.insert_orders(
        source.connection, (4, "2026-01-04 10:00:00", 40), (5, "2026-01-05 10:00:00", 50)
    )
    second = project.run(step("sync_orders", orders_by(cursor)))
    third = project.run(step("sync_orders", orders_by(cursor)))

    assert first.steps[0].rows_loaded == {"orders": 3}
    assert second.steps[0].status is StepStatus.PASSED
    assert second.steps[0].rows_loaded == {"orders": 2}
    assert third.steps[0].rows_loaded == {"orders": 0}
    assert project.warehouse_count("orders") == 5


@sql_only
def test_an_unchanged_table_gives_the_same_schema_snapshot_twice(source, project):
    sync_step = SyncStep.model_validate(step("sync_orders", orders_by("updated_at"), CUSTOMERS))

    first = project.sync().preflight(sync_step, source.connection, project.warehouse)
    second = project.sync().preflight(sync_step, source.connection, project.warehouse)

    for table in ("orders", "customers"):
        assert TableShape(first[table].column_types) == TableShape(second[table].column_types)
    assert first["orders"].column_types["id"] == source.dialect.INTEGER_TYPE
    assert first["orders"].column_types["amount"] == source.dialect.INTEGER_TYPE
    assert set(first["orders"].column_types) == {"id", "updated_at", "amount"}
