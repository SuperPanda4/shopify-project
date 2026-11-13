"""Offline regression tests for etl/extract_shopify.py (Shopify orders -> fact_orders, fact_refunds).

Guards the guest-checkout fix: Shopify sends "customer": null for guest
orders, which used to crash the whole sync with AttributeError.

No network, no database: the Shopify API call (requests.get), the DB
connection, the tenant and timezone lookups and execute_values are all
mocked, and the rows that would be upserted are captured per target table.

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
* order_date is the merchant's LOCAL date, derived from the timestamp and the
  merchant's timezone (mocked dim_merchants lookup), not the string's offset.
* Refunds embedded in an order become fact_refunds rows, one per refund,
  dated on the refund day in the shop's timezone, with refund_amount = sum of
  refund_line_items[].subtotal.

What it does not cover:
* Pagination (the Link header loop), HTTP errors, and the SQL statement
  itself. The upsert is captured, not run against a database.

Run:  python -m pytest tests -v
"""
from decimal import Decimal
from unittest import mock

import pytest

import etl.extract_shopify as shopify

# Column positions in each fact_orders record tuple built by
# extract_and_load_orders (must match the INSERT column order there):
# (order_id, merchant_id, customer_id, order_timestamp, order_date,
#  financial_status, gross_sales, discount_amount,
#  tax_amount, shipping_collected, gateway_fee_est, is_first_order)
# Refunds are no longer a column here; they go to fact_refunds.
COL_ORDER_ID = 0
COL_MERCHANT_ID = 1
COL_CUSTOMER_ID = 2
COL_ORDER_DATE = 4
COL_IS_FIRST_ORDER = 11

# fact_refunds record tuple: (refund_id, merchant_id, order_id,
# refund_timestamp, refund_date, refund_amount, note)
REF_REFUND_ID = 0
REF_MERCHANT_ID = 1
REF_ORDER_ID = 2
REF_DATE = 4
REF_AMOUNT = 5

# Fake merchant timezone returned by the mocked dim_merchants lookup.
TEST_TIMEZONE = "America/New_York"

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


def _run_sync(orders, timezone=TEST_TIMEZONE, table="fact_orders"):
    """Run extract_and_load_orders against a mocked one-page Shopify response.

    Returns the record tuples passed to execute_values for `table`, i.e. the
    rows that would be upserted into it ("fact_orders" or "fact_refunds").
    """
    # One page of orders and no Link header, so pagination stops after it.
    response = mock.Mock(headers={})
    response.json.return_value = {"orders": orders}

    captured = {"fact_orders": [], "fact_refunds": []}

    def _capture(cur, query, rows):
        # Route each upsert's rows by the table named in its INSERT.
        target = "fact_refunds" if "INSERT INTO fact_refunds" in query else "fact_orders"
        captured[target].extend(rows)

    with mock.patch.object(shopify.requests, "get", return_value=response), \
         mock.patch.object(shopify, "get_db_connection", return_value=mock.MagicMock()), \
         mock.patch.object(shopify, "get_merchant_id", return_value=TEST_MERCHANT_ID), \
         mock.patch.object(shopify, "get_merchant_timezone", return_value=timezone), \
         mock.patch.object(shopify, "execute_values", side_effect=_capture):
        shopify.extract_and_load_orders(days_back=1)
    return captured[table]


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


@pytest.mark.parametrize(
    "created_at, timezone, expected",
    [
        # Shopify-style shop-local offset: same day as the string says.
        pytest.param("2026-01-31T23:30:00-05:00", "America/New_York", "2026-01-31", id="shop-local-offset"),
        # Same instant (04:30 UTC on Feb 1) for a Berlin shop: already Feb 1
        # there. Slicing the string ([:10]) would wrongly give Jan 31.
        pytest.param("2026-01-31T23:30:00-05:00", "Europe/Berlin", "2026-02-01", id="other-timezone"),
        # UTC timestamp ("Z") late in the evening: still the previous day in New York.
        pytest.param("2026-02-01T03:00:00Z", "America/New_York", "2026-01-31", id="utc-input"),
    ],
)
def test_order_date_is_merchant_local_date(created_at, timezone, expected):
    """order_date comes from the instant plus the merchant's timezone."""
    [row] = _run_sync([_order(20, created_at=created_at)], timezone=timezone)
    assert row[COL_ORDER_DATE].isoformat() == expected


def test_timestamp_without_offset_is_rejected():
    """A timestamp with no UTC offset is ambiguous, so the sync refuses it."""
    with pytest.raises(ValueError):
        _run_sync([_order(21, created_at="2026-01-31T23:30:00")])


def test_refunds_become_fact_refunds_rows():
    """Each refund is its own row, dated on the refund day (shop timezone)."""
    order = _order(
        30,
        refunds=[
            # Two partial refunds on different days: both dates are kept.
            {"id": 501, "created_at": "2026-02-02T10:00:00-05:00", "note": "damaged",
             "refund_line_items": [{"subtotal": "10.00"}]},
            # 01:00 UTC on Mar 6 is still Mar 5 in New York.
            {"id": 502, "created_at": "2026-03-06T01:00:00Z",
             "refund_line_items": [{"subtotal": "20.00"}, {"subtotal": 10}]},
        ],
    )
    refunds = _run_sync([order], table="fact_refunds")

    assert [r[REF_REFUND_ID] for r in refunds] == [501, 502]
    assert all(r[REF_MERCHANT_ID] == TEST_MERCHANT_ID for r in refunds)
    assert all(r[REF_ORDER_ID] == 30 for r in refunds)
    assert [r[REF_DATE].isoformat() for r in refunds] == ["2026-02-02", "2026-03-05"]
    assert [r[REF_AMOUNT] for r in refunds] == [Decimal("10.00"), Decimal("30.00")]


def test_order_without_refunds_writes_no_refund_rows():
    """No refunds key (or an empty list) loads the order and no refund rows."""
    assert _run_sync([_order(31), _order(32, refunds=[])], table="fact_refunds") == []
