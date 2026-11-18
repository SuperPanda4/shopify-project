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
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock
from urllib.parse import parse_qs, urlparse

import pytest

import etl.extract_shopify as shopify

# Column positions in each fact_orders record tuple built by
# extract_and_load_orders (must match the INSERT column order there):
# (order_id, merchant_id, customer_id, order_timestamp, order_date,
#  financial_status, gross_sales, discount_amount,
#  tax_amount, shipping_collected, gateway_fee_est)
# Refunds are no longer a column here; they go to fact_refunds. There is no
# is_first_order column either: view_daily_summary derives first orders.
ORDER_ROW_LEN = 11
COL_ORDER_ID = 0
COL_MERCHANT_ID = 1
COL_CUSTOMER_ID = 2
COL_ORDER_DATE = 4
COL_GROSS_SALES = 6
COL_SHIPPING = 9
COL_GATEWAY_FEE = 10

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
    rows that would be upserted into it ("dim_customers", "fact_orders" or
    "fact_refunds"). table="_order" returns the tables in the order they
    were written, to check FK ordering.
    """
    # One page of orders and no Link header, so pagination stops after it.
    response = mock.Mock(headers={})
    response.json.return_value = {"orders": orders}

    captured = {"dim_customers": [], "fact_orders": [], "fact_refunds": [], "_order": []}

    def _capture(cur, query, rows):
        # Route each upsert's rows by the table named in its INSERT.
        target = next(t for t in ("dim_customers", "fact_refunds", "fact_orders")
                      if f"INSERT INTO {t}" in query)
        captured[target].extend(rows)
        captured["_order"].append(target)

    with mock.patch.object(shopify.requests, "get", return_value=response), \
         mock.patch.object(shopify, "get_db_connection", return_value=mock.MagicMock()), \
         mock.patch.object(shopify, "get_merchant_id", return_value=TEST_MERCHANT_ID), \
         mock.patch.object(shopify, "get_merchant_timezone", return_value=timezone), \
         mock.patch.object(shopify, "execute_values", side_effect=_capture):
        shopify.extract_and_load_orders(days_back=1)
    return captured[table]


@pytest.mark.parametrize(
    "order, expected_customer_id",
    [
        # 1. Guest checkout: Shopify sends the key with a null value.
        pytest.param(_order(1, customer=None), None, id="guest-customer-null"),
        # 2. Payload with no "customer" key at all.
        pytest.param(_order(2), None, id="customer-key-missing"),
        # 3. Returning customer with prior orders.
        pytest.param(_order(3, customer={"id": 9001, "orders_count": 3}),
                     9001, id="returning-customer"),
    ],
)
def test_customer_handling(order, expected_customer_id):
    """Each case loads exactly one row without crashing, with the right customer fields."""
    rows = _run_sync([order])

    assert len(rows) == 1
    row = rows[0]
    assert row[COL_ORDER_ID] == order["id"]
    # Tenant scoping: the row is tagged with the merchant it belongs to.
    assert row[COL_MERCHANT_ID] == TEST_MERCHANT_ID
    assert row[COL_CUSTOMER_ID] == expected_customer_id
    # One value per INSERT column; no first-order flag is written.
    assert len(row) == ORDER_ROW_LEN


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


def test_customers_upserted_before_orders():
    """Non-guest customers go into dim_customers BEFORE the orders that reference them.

    fact_orders has a (merchant_id, customer_id) FK to dim_customers, so the
    order matters: orders first would fail the FK and roll back the page.
    """
    page = [
        _order(40, customer={"id": 777, "created_at": "2025-06-01T09:00:00-04:00",
                             "default_address": {"country_code": "US"}}),
        _order(41, customer=None),                       # guest: no customer row
        _order(42, customer={"id": 777}),                # same customer again
        _order(43, customer={"id": 888}),                # no created_at / address
    ]
    customers = _run_sync(page, table="dim_customers")

    # One row per customer (deduplicated), guests skipped, tagged with the tenant.
    assert [c[0] for c in customers] == [777, 888]
    assert all(c[1] == TEST_MERCHANT_ID for c in customers)
    # 777's first, detailed row wins; the sparser repeat on order 42 must not
    # overwrite its created_at or country.
    assert customers[0] == (777, TEST_MERCHANT_ID, "2025-06-01T09:00:00-04:00", "US")
    # 888 has no created_at/address: falls back to the order's created_at
    # (column is NOT NULL) and a NULL country.
    assert customers[1] == (888, TEST_MERCHANT_ID, "2026-11-01T10:00:00Z", None)

    assert _run_sync(page, table="_order") == ["dim_customers", "fact_orders"]


def test_guest_only_page_writes_no_customers():
    """A page of guest orders writes no dim_customers rows at all."""
    assert _run_sync([_order(50, customer=None), _order(51)], table="_order") == ["fact_orders"]


def test_request_asks_for_orders_changed_not_created():
    """The first request filters on updated_at_min, so an old order that got a
    refund yesterday is fetched again. created_at_min would never return it."""
    response = mock.Mock(headers={})
    response.json.return_value = {"orders": []}
    with mock.patch.object(shopify.requests, "get", return_value=response) as get, \
         mock.patch.object(shopify, "get_db_connection", return_value=mock.MagicMock()), \
         mock.patch.object(shopify, "get_merchant_id", return_value=TEST_MERCHANT_ID), \
         mock.patch.object(shopify, "get_merchant_timezone", return_value=TEST_TIMEZONE):
        shopify.extract_and_load_orders(days_back=1)

    url = get.call_args.args[0]
    params = parse_qs(urlparse(url).query)
    assert "created_at_min" not in params
    # Exactly one updated_at_min, in UTC ("Z") with no fractional seconds:
    # strptime raises if the format ever changes.
    [value] = params["updated_at_min"]
    sent = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    # days_back=1 -> about 24 hours ago (a minute of slack for a slow test run).
    age = datetime.now(timezone.utc) - sent
    assert timedelta(hours=24) <= age < timedelta(hours=24, minutes=1)


def test_money_is_exact_decimal_and_fee_rounds_half_up():
    """Amounts are Decimal (exact cents), and the estimated fee rounds half-up.

    15.00 * 0.029 + 0.30 = 0.735 exactly -> 0.74. With float it is stored as
    0.73499999... and rounded to 0.73, a cent off on every such order.
    """
    [row] = _run_sync([_order(90, total_price="15.00", total_line_items_price="25.10",
                              total_shipping_price_set={"shop_money": {"amount": "4.99"}})])
    assert row[COL_GROSS_SALES] == Decimal("25.10")
    assert row[COL_SHIPPING] == Decimal("4.99")
    assert row[COL_GATEWAY_FEE] == Decimal("0.74")
    assert all(isinstance(row[i], Decimal)
               for i in (COL_GROSS_SALES, COL_SHIPPING, COL_GATEWAY_FEE))


def test_missing_or_null_money_fields_are_zero():
    """Absent amounts and a null shipping block load as 0, without crashing."""
    [row] = _run_sync([_order(91, total_price=None, total_shipping_price_set=None)])
    assert row[COL_GROSS_SALES] == Decimal("0.00")
    assert row[COL_SHIPPING] == Decimal("0.00")
    assert row[COL_GATEWAY_FEE] == Decimal("0.00")


def test_order_upsert_overwrites_changeable_columns_only():
    """A re-fetched order refreshes everything that can change after it was
    placed, and no first-order flag is written at all: Shopify's orders_count
    is the customer's count TODAY, so view_daily_summary derives first orders
    from fact_orders instead."""
    queries = []

    def _capture(cur, query, rows):
        queries.append(query)

    with mock.patch.object(shopify.requests, "get",
                           return_value=mock.Mock(headers={}, json=lambda: {"orders": [_order(80)]})), \
         mock.patch.object(shopify, "get_db_connection", return_value=mock.MagicMock()), \
         mock.patch.object(shopify, "get_merchant_id", return_value=TEST_MERCHANT_ID), \
         mock.patch.object(shopify, "get_merchant_timezone", return_value=TEST_TIMEZONE), \
         mock.patch.object(shopify, "execute_values", side_effect=_capture):
        shopify.extract_and_load_orders(days_back=1)

    order_query = next(q for q in queries if "INSERT INTO fact_orders" in q)
    update_part = order_query.split("DO UPDATE SET")[1]
    for column in ("financial_status", "gross_sales", "discount_amount",
                   "tax_amount", "shipping_collected", "gateway_fee_est"):
        assert f"{column} = EXCLUDED.{column}" in update_part
    assert "is_first_order" not in order_query
    assert "order_date" not in update_part


def test_empty_customer_on_our_order_is_never_filled_back_in():
    """customer_id is refreshed from Shopify EXCEPT when our row has none.

    NULL in fact_orders means guest checkout or a customer we deleted
    (ON DELETE SET NULL). A re-fetched order must not write the id back, or a
    deletion would be undone. Checked on the SQL text: the tests have no
    database, so the CASE's behaviour itself was verified once on the test DB.
    """
    queries = []
    with mock.patch.object(shopify.requests, "get",
                           return_value=mock.Mock(status_code=200, headers={},
                                                  json=lambda: {"orders": [_order(81)]})), \
         mock.patch.object(shopify, "get_db_connection", return_value=mock.MagicMock()), \
         mock.patch.object(shopify, "get_merchant_id", return_value=TEST_MERCHANT_ID), \
         mock.patch.object(shopify, "get_merchant_timezone", return_value=TEST_TIMEZONE), \
         mock.patch.object(shopify, "execute_values",
                           side_effect=lambda cur, q, rows: queries.append(q)):
        shopify.extract_and_load_orders(days_back=1)

    order_query = next(q for q in queries if "INSERT INTO fact_orders" in q)
    update_part = " ".join(order_query.split("DO UPDATE SET")[1].split())
    assert ("customer_id = CASE WHEN fact_orders.customer_id IS NULL THEN NULL "
            "ELSE EXCLUDED.customer_id END") in update_part
    # No plain overwrite anywhere else in the update list.
    assert "customer_id = EXCLUDED.customer_id" not in update_part


# --- Retries (shopify_get) -------------------------------------------------
def _http(status, retry_after=None):
    """A fake HTTP response: raise_for_status() raises for 4xx/5xx, like requests."""
    response = mock.Mock(status_code=status,
                         headers={"Retry-After": retry_after} if retry_after else {})
    if status >= 400:
        response.raise_for_status.side_effect = shopify.requests.HTTPError(f"HTTP {status}")
    return response


def _shopify_get(responses):
    """Call shopify_get with requests.get returning `responses` in turn; sleep is
    mocked, so the test does not actually wait. Returns (result, get, sleep)."""
    with mock.patch.object(shopify.requests, "get", side_effect=responses) as get, \
         mock.patch.object(shopify.time, "sleep") as sleep:
        result = shopify.shopify_get("https://example/orders.json", TEST_MERCHANT_ID)
    return result, get, sleep


def test_429_waits_retry_after_then_succeeds():
    """A 429 with Retry-After: 2.0 waits 2 seconds, then the retry succeeds."""
    ok = _http(200)
    result, get, sleep = _shopify_get([_http(429, retry_after="2.0"), ok])
    assert result is ok
    assert get.call_count == 2
    sleep.assert_called_once_with(2.0)


def test_5xx_and_network_errors_use_growing_waits():
    """No Retry-After: waits 1, 2, 4 s; a timeout counts as a temporary failure too."""
    ok = _http(200)
    result, get, sleep = _shopify_get(
        [_http(503), shopify.requests.Timeout("slow"), _http(500), ok])
    assert result is ok
    assert [c.args[0] for c in sleep.call_args_list] == [1.0, 2.0, 4.0]


def test_gives_up_after_max_attempts():
    """Five 429s in a row: the error is raised (the run stops; pages before stay)."""
    with pytest.raises(shopify.requests.HTTPError):
        _shopify_get([_http(429)] * shopify.MAX_ATTEMPTS)


def test_huge_retry_after_is_capped():
    """A Retry-After of an hour is capped, so one response cannot stall the job."""
    _, _, sleep = _shopify_get([_http(429, retry_after="3600"), _http(200)])
    sleep.assert_called_once_with(shopify.MAX_RETRY_WAIT_SECONDS)


@pytest.mark.parametrize("status", [401, 404])
def test_permanent_errors_are_not_retried(status):
    """A bad token (401) or wrong URL (404) will not fix itself: fail at once."""
    with mock.patch.object(shopify.requests, "get", return_value=_http(status)) as get, \
         mock.patch.object(shopify.time, "sleep") as sleep:
        with pytest.raises(shopify.requests.HTTPError):
            shopify.shopify_get("https://example/orders.json", TEST_MERCHANT_ID)
    assert get.call_count == 1
    sleep.assert_not_called()


def _run_with_conn(conn, orders, execute_side_effect=None):
    """Like _run_sync, but on a caller-supplied mock connection, so the test
    can inspect commit / rollback / close even when the sync raises."""
    response = mock.Mock(headers={})
    response.json.return_value = {"orders": orders}
    with mock.patch.object(shopify.requests, "get", return_value=response), \
         mock.patch.object(shopify, "get_db_connection", return_value=conn), \
         mock.patch.object(shopify, "get_merchant_id", return_value=TEST_MERCHANT_ID), \
         mock.patch.object(shopify, "get_merchant_timezone", return_value=TEST_TIMEZONE), \
         mock.patch.object(shopify, "execute_values", side_effect=execute_side_effect):
        shopify.extract_and_load_orders(days_back=1)


def test_failure_rolls_back_closes_and_reraises(capsys):
    """A failing page is rolled back, the connection closed, the error re-raised,
    and the log says how many pages were already committed."""
    conn = mock.MagicMock()
    # Simulate the DB rejecting the page (e.g. a foreign-key violation).
    with pytest.raises(RuntimeError, match="FK violation"):
        _run_with_conn(conn, [_order(60)], execute_side_effect=RuntimeError("FK violation"))

    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()
    conn.close.assert_called_once()
    assert "FAILED for merchant 42 after 0 committed page(s)" in capsys.readouterr().out


def test_success_commits_and_closes_without_rollback(capsys):
    conn = mock.MagicMock()
    _run_with_conn(conn, [_order(70), _order(71)])
    conn.commit.assert_called_once()
    conn.rollback.assert_not_called()
    conn.close.assert_called_once()
    assert "1 page(s), 2 orders" in capsys.readouterr().out
