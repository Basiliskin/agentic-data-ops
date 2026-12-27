from collections.abc import Iterator
from pathlib import Path
from typing import Any

import dlt
import pytest
from dlt.destinations.sql_client import SqlClientBase

from adops.application.ports import ResolvedDuckDb
from adops.infrastructure.raw_tables import (
    ColumnType,
    child_tables,
    drop_loaded_table,
    visible_types,
)
from adops.infrastructure.warehouse_connections import warehouse_client, warehouse_destination

CHILD = "sku text, _dlt_parent_id text"
MAIN = "sku text"


@pytest.fixture(params=["duckdb", "postgres"])
def client(request, tmp_path: Path) -> Iterator[SqlClientBase[Any]]:
    """An open Warehouse whose dataset raw_shop does not exist yet."""
    connection: Any = ResolvedDuckDb(str(tmp_path / "warehouse.duckdb"))
    if request.param == "postgres":
        connection = request.getfixturevalue("postgres_warehouse").connection
    pipeline = dlt.pipeline(
        pipeline_name="raw_tables",
        pipelines_dir=str(tmp_path / "pipelines"),
        destination=warehouse_destination(request.param, connection, tmp_path),
        dataset_name="raw_shop",
    )
    with warehouse_client(pipeline) as opened:
        yield opened


def create(client: SqlClientBase[Any], schema: str, **tables: str) -> None:
    client.execute_sql(f"CREATE SCHEMA IF NOT EXISTS {schema}")
    for table, columns in tables.items():
        client.execute_sql(f"CREATE TABLE {schema}.{table} ({columns})")


def tables(client: SqlClientBase[Any], schema: str = "raw_shop") -> set[str]:
    query = "SELECT table_name FROM information_schema.tables WHERE table_schema = %s"
    return {name for (name,) in client.execute_sql(query, schema)}


def test_child_tables_are_found_at_every_depth(client):
    create(client, "raw_shop", orders=MAIN, orders__items=CHILD, orders__items__opts=CHILD)

    assert child_tables(client, "orders") == {"orders__items", "orders__items__opts"}


def test_a_matching_main_table_and_its_own_child_tables_are_not_child_tables(client):
    create(
        client,
        "raw_shop",
        orders=MAIN,
        orders__items=MAIN,
        orders__items__tags=CHILD,
        orders__items_old=CHILD,
        orders__notes=MAIN,
        orders_archive=CHILD,
        ordersx__items=CHILD,
    )

    assert child_tables(client, "orders") == {"orders__items_old"}


def test_only_the_clients_own_dataset_is_searched(client):
    create(client, "raw_shop", orders=MAIN)
    create(client, "raw_other", orders=MAIN, orders__items=CHILD)

    assert child_tables(client, "orders") == frozenset()
    drop_loaded_table(client, "orders")

    assert tables(client) == set()
    assert tables(client, "raw_other") == {"orders", "orders__items"}


def test_a_view_is_neither_a_child_table_nor_dropped(client):
    create(client, "raw_shop", source=CHILD)
    client.execute_sql("CREATE VIEW raw_shop.orders__items AS SELECT * FROM raw_shop.source")

    drop_loaded_table(client, "orders")

    assert tables(client) == {"source", "orders__items"}


def test_a_table_is_dropped_with_its_child_tables_under_its_normalized_name(client):
    create(client, "raw_shop", order_lines=MAIN, order_lines__items=CHILD, orders=MAIN)

    drop_loaded_table(client, "OrderLines")

    assert tables(client) == {"orders"}


def test_a_double_underscore_table_is_dropped_apart_from_its_neighbour(client):
    create(
        client,
        "raw_shop",
        orders__items=MAIN,
        orders__items__tags=CHILD,
        orders_items=MAIN,
        orders_items__tags=CHILD,
    )

    assert child_tables(client, "orders__items") == {"orders__items__tags"}
    drop_loaded_table(client, "orders__items")

    assert tables(client) == {"orders_items", "orders_items__tags"}


def test_a_dropped_table_leaves_a_separately_synced_double_underscore_table(client):
    create(client, "raw_shop", orders=MAIN, orders__items=MAIN)

    drop_loaded_table(client, "orders")

    assert tables(client) == {"orders__items"}


def test_child_tables_left_without_their_main_table_are_dropped(client):
    create(client, "raw_shop", orders__items=CHILD)

    drop_loaded_table(client, "orders")

    assert tables(client) == set()


def test_dropping_twice_or_from_a_missing_schema_changes_nothing(client):
    drop_loaded_table(client, "orders")
    create(client, "raw_shop", orders=MAIN, customers=MAIN)

    drop_loaded_table(client, "orders")
    drop_loaded_table(client, "orders")

    assert tables(client) == {"customers"}


def test_visible_types_are_dlts_names_and_only_decimals_carry_a_size(client):
    create(
        client,
        "raw_shop",
        orders="small smallint, words varchar(20), seen timestamp, price numeric(6,2), "
        "whole numeric(38,0), doc json",
        customers="id bigint",
    )
    create(client, "raw_other", orders="price text")

    assert visible_types(client, ["orders", "missing"]) == {
        "orders": {
            "small": ColumnType("bigint"),
            "words": ColumnType("text"),
            "seen": ColumnType("timestamp"),
            "price": ColumnType("decimal", 6, 2),
            "whole": ColumnType("decimal", 38, 0),
            "doc": ColumnType("json"),
        }
    }


def test_a_column_of_a_type_dlt_does_not_know_has_no_visible_type(client):
    create(client, "raw_shop", orders="id bigint, code uuid, spans interval, many integer[]")

    assert visible_types(client, ["orders"]) == {"orders": {"id": ColumnType("bigint")}}


def test_postgres_network_addresses_have_no_visible_type(postgres_warehouse, tmp_path):
    postgres_warehouse.execute(
        "CREATE SCHEMA raw_shop", "CREATE TABLE raw_shop.orders (id bigint, host inet)"
    )
    pipeline = dlt.pipeline(
        pipeline_name="raw_tables",
        pipelines_dir=str(tmp_path / "pipelines"),
        destination=warehouse_destination("postgres", postgres_warehouse.connection, tmp_path),
        dataset_name="raw_shop",
    )

    with warehouse_client(pipeline) as opened:
        assert visible_types(opened, ["orders"]) == {"orders": {"id": ColumnType("bigint")}}


@pytest.mark.parametrize(
    ("held", "new", "fits"),
    [
        ((6, 2), (6, 2), True),
        ((6, 2), (5, 1), True),
        ((6, 2), (12, 2), False),
        ((6, 2), (6, 4), False),
        ((6, 2), (6, 1), False),
        ((6, 2), (None, None), True),
        ((None, None), (12, 2), True),
        ((6, 2), (12, None), True),
    ],
)
def test_a_decimal_holds_another_only_when_whole_and_fraction_digits_fit(held, new, fits):
    assert ColumnType("decimal", *held).holds(ColumnType("decimal", *new)) is fits


def test_a_hint_gives_dlts_type_with_wei_read_as_decimal():
    assert ColumnType.of({"name": "note"}) is None
    assert ColumnType.of({"data_type": "text", "precision": 20}) == ColumnType("text")
    wei = ColumnType.of({"data_type": "wei"})
    assert wei == ColumnType("decimal")
    assert ColumnType("decimal", 38, 0).holds(wei)
    assert not ColumnType("text").holds(wei)


def test_a_column_type_reads_as_its_name_with_the_size_it_declares():
    assert str(ColumnType("decimal", 6, 2)) == "decimal(6,2)"
    assert str(ColumnType("decimal")) == "decimal"
