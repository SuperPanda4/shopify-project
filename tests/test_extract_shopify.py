"""Offline regression tests for etl/extract_shopify.py (Shopify orders -> fact_orders).

Guards the guest-checkout fix: Shopify sends "customer": null for guest
orders, which used to crash the whole sync with AttributeError.

No network, no database: the Shopify API call (requests.get), the DB
connection, the tenant lookup and execute_values are all mocked, and the
rows that would be upserted into fact_orders are captured and checked.

What it covers:
* Only Shopify orders (not products, collections, or carts).
* Fictional order payloads, each with just the fields the extractor reads
  (id, created_at, financial_status, total_price, and customer).
* Customer handling in extract_and_load_orders, with three cases:
  - guest checkout, where "customer" is null (no crash, customer_id is None,
    counted as a first order);
  - "customer" key missing entirely (same result as the guest case);
  - returning customer with prior orders (customer_id set, not a first order).
* A guest order in the middle of a page does not stop the other orders on
  that page from loading.
* Each loaded row carries the merchant_id from the mocked tenant lookup.

What it does not cover:
* Pagination (the Link header loop), HTTP errors, and the SQL statement
  itself. The upsert is captured, not run against a database.

Run:  python -m pytest tests -v
"""
from unittest import mock

import pytest

import etl.extract_shopify as shopify

# Column positions in each fact_orders record tuple built by
# extract_and_load_orders (must match the INSERT column order there):
# (order_id, merchant_id, customer_id, order_timestamp, order_date,
#  financial_status, gross_sales, discount_amount, refund_amount,
#  tax_amount, shipping_collected, gateway_fee_est, is_first_order)
COL_ORDER_ID = 0
COL_MERCHANT_ID = 1
COL_CUSTOMER_ID = 2
COL_IS_FIRST_ORDER = 12

# Fake tenant id; every row must carry it (multi-tenant rule, docs/rules.md §2).
TEST_MERCHANT_ID = 42


def _order(order_id, **extra):
    """Minimal Shopify order payload with only the fields the extractor needs."""
    base = {
        "id": order_id,
        "created_at": "2026-11-01T10:00:00Z",
        "financial_status": "paid",
        "total_price": "25.00",
    }
    base.update(extra)
    return base


def _run_sync(orders):
    """Run extract_and_load_orders against a mocked one-page Shopify response.

    Returns the list of record tuples passed to execute_values, i.e. the rows
    that would be upserted into fact_orders.
    """
    # One page of orders and no Link header, so pagination stops after it.
    response = mock.Mock(headers={})
    response.json.return_value = {"orders": orders}

    captured = []
    with mock.patch.object(shopify.requests, "get", return_value=response), \
         mock.patch.object(shopify, "get_db_connection", return_value=mock.MagicMock()), \
         mock.patch.object(shopify, "get_merchant_id", return_value=TEST_MERCHANT_ID), \
         mock.patch.object(shopify, "execute_values",
                           side_effect=lambda cur, query, rows: captured.extend(rows)):
        shopify.extract_and_load_orders(days_back=1)
    return captured


@pytest.mark.parametrize(
    "order, expected_customer_id, expected_first_order",
    [
        # 1. Guest checkout: Shopify sends the key with a null value.
        pytest.param(_order(1, customer=None), None, True, id="guest-customer-null"),
        # 2. Payload with no "customer" key at all.
        pytest.param(_order(2), None, True, id="customer-key-missing"),
        # 3. Returning customer with prior orders -> not a first order.
        pytest.param(_order(3, customer={"id": 9001, "orders_count": 3}),
                     9001, False, id="returning-customer"),
    ],
)
def test_customer_handling(order, expected_customer_id, expected_first_order):
    """Each case loads exactly one row without crashing, with the right customer fields."""
    rows = _run_sync([order])

    assert len(rows) == 1
    row = rows[0]
    assert row[COL_ORDER_ID] == order["id"]
    # Tenant scoping: the row is tagged with the merchant it belongs to.
    assert row[COL_MERCHANT_ID] == TEST_MERCHANT_ID
    assert row[COL_CUSTOMER_ID] == expected_customer_id
    assert row[COL_IS_FIRST_ORDER] is expected_first_order


def test_guest_order_does_not_block_rest_of_page():
    """A guest order mixed into a page must not stop the other orders from loading."""
    rows = _run_sync([
        _order(10, customer={"id": 1, "orders_count": 1}),
        _order(11, customer=None),
        _order(12, customer={"id": 2, "orders_count": 5}),
    ])

    assert [r[COL_ORDER_ID] for r in rows] == [10, 11, 12]
