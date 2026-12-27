import pytest

from adops.infrastructure.warehouse_connections import loaded_table_name


@pytest.mark.parametrize(
    ("table", "loaded"),
    [
        ("orders", "orders"),
        ("order_lines", "order_lines"),
        ("ORDERS", "orders"),
        ("OrderLines", "order_lines"),
        ("order lines", "order_lines"),
        ("order-lines", "order_lines"),
        ("sales.orders", "sales_orders"),
        ("2024orders", "_2024orders"),
        ("orders__items", "orders__items"),
        ("Orders__LineItems", "orders__line_items"),
    ],
)
def test_a_table_is_loaded_under_the_name_dlt_creates(table, loaded):
    assert loaded_table_name(table) == loaded
