"""Real-database test of the Shopify sync (etl/extract_shopify.py).

Why this file exists:
  test_extract_shopify.py fakes BOTH Shopify and the database: it captures
  the rows the sync would write, but the INSERT ... ON CONFLICT statements
  themselves never run. An SQL mistake (a typo in a column name, a wrong
  CASE in the 22-column order upsert, a foreign key written in the wrong
  order) would pass every one of those tests and only show up on the first
  real run. Here only Shopify's answers are faked; the sync's own SQL runs
  against Postgres, twice, the second time with changed data, and we read the
  rows back.

Where it runs (TEST database only, rules.md section 1):
  * Needs TEST_DATABASE_URL (from .env locally); every test is SKIPPED
    without it, so the offline CI job still passes.
  * Refuses to run if TEST_DATABASE_URL equals PROD_DATABASE_URL.
  * ONE transaction for the whole module, ROLLED BACK at the end. The sync
    normally commits after every page; here it gets a connection whose
    commit() does nothing, so nothing is ever committed.
  * Uses merchant id 990101 (reserved for this test; setup stops if it
    exists).

The two runs (merchant timezone Europe/Athens, UTC+2 in November):

  Run 1
    O1  customer 501, paid, line 100, discount 10, shipping 5,
        created 2026-11-01 23:30 UTC (= 2 Nov in Athens), refund R1 of 30,
        last visit: Google ad click (gclid), visit data ready
    O2  guest, paid, visit data not ready yet
    O3  customer 501 again (same customer twice on one page)
    O4  customer 502, no address
  Run 2 (same orders come back changed)
    O1  partially refunded, shipping 7, second refund R2 of 20,
        visit data now "not ready" (must NOT wipe the Google click)
    O2  visit data now ready (direct visit), and Shopify now shows
        customer 503 (must stay a guest here: an empty customer is never
        filled back in, see extract_shopify.py)
    O3  moved to customer 502

Run:  python -m pytest tests/test_extract_shopify_db.py -v
"""
import os
from datetime import date
from decimal import Decimal
from unittest import mock

import pytest

try:  # project requirements; the guard keeps a clear skip without them
    import psycopg2
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    psycopg2 = None

if psycopg2 is not None:
    load_dotenv()

import etl.extract_shopify as shopify
# Fake Shopify answers, shared with the offline tests (same payload shapes).
from test_extract_shopify import (_FakeShopify, _customer, _items, _journey,
                                  _money, _order, _refund, _visit)

TEST_DB_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    psycopg2 is None or not TEST_DB_URL,
    reason="TEST_DATABASE_URL not set: the real-database sync test needs the test database",
)

M = 990101                      # tenant id reserved for this test


class _NoCommitConnection:
    """Wraps a real connection for the sync: real cursors and SQL, but
    commit() and close() do nothing, so everything stays in the test's one
    transaction and is rolled back at the end. rollback() is real: if the
    sync fails it undoes the page, and the test fails anyway."""

    def __init__(self, conn):
        self._conn = conn

    def cursor(self, *args, **kwargs):
        return self._conn.cursor(*args, **kwargs)

    def commit(self):
        pass

    def rollback(self):
        self._conn.rollback()

    def close(self):
        pass


def _sync(conn, pages, **fake_kwargs):
    """Run the REAL extract_and_load_orders: only Shopify (requests.post), the
    tenant id and the access token are faked; the SQL runs on `conn`."""
    fake = _FakeShopify(pages, **fake_kwargs)
    with mock.patch.object(shopify.requests, "post", side_effect=fake), \
         mock.patch.object(shopify, "get_db_connection", return_value=_NoCommitConnection(conn)), \
         mock.patch.object(shopify, "get_merchant_id", return_value=M), \
         mock.patch.object(shopify, "STATIC_ACCESS_TOKEN", "test-token"):
        shopify.extract_and_load_orders(days_back=7)


RUN1 = [[
    _order(1, createdAt="2026-11-01T23:30:00Z",
           customer=_customer(501, "2026-10-01T09:00:00Z", "GR"),
           totalDiscountsSet=_money("10.00"), totalShippingPriceSet=_money("5.00"),
           totalPriceSet=_money("95.00"), lineItems=_items("100.00"),
           refunds=[_refund(9001, "2026-11-03T10:00:00Z", note="too small")],
           customerJourneySummary=_journey(
               first=_visit("Google", "https://shop.test/?gclid=abc",
                            {"source": "google", "medium": "cpc", "campaign": "brand"}),
               last=_visit("Google", "https://shop.test/p/x?gclid=def",
                           {"source": "google", "medium": "cpc", "campaign": "brand"}))),
    _order(2, customer=None, customerJourneySummary=_journey(ready=False)),
    _order(3, customer=_customer(501, "2026-10-01T09:00:00Z", "GR")),
    _order(4, customer=_customer(502, "2026-10-05T09:00:00Z")),
]]
RUN1_REFUND_LINES = {"gid://shopify/Refund/9001": ["30.00"]}

RUN2 = [[
    _order(1, createdAt="2026-11-01T23:30:00Z",
           displayFinancialStatus="PARTIALLY_REFUNDED",
           customer=_customer(501, "2026-10-01T09:00:00Z", "GR"),
           totalDiscountsSet=_money("10.00"), totalShippingPriceSet=_money("7.00"),
           totalPriceSet=_money("97.00"), lineItems=_items("100.00"),
           refunds=[_refund(9001, "2026-11-03T10:00:00Z", note="too small"),
                    _refund(9002, "2026-11-04T21:30:00Z")],
           customerJourneySummary=_journey(ready=False)),
    _order(2, customer=_customer(503, "2026-11-05T09:00:00Z"),
           customerJourneySummary=_journey(last=_visit("direct"))),
    _order(3, customer=_customer(502, "2026-10-05T09:00:00Z")),
    _order(4, customer=_customer(502, "2026-10-05T09:00:00Z")),
]]
RUN2_REFUND_LINES = {"gid://shopify/Refund/9001": ["30.00"],
                     "gid://shopify/Refund/9002": ["20.00"]}


@pytest.fixture(scope="module")
def db():
    """TEST DB connection with merchant M; after run 1 and after run 2 the
    test reads the rows back. Everything is rolled back at the end."""
    prod = os.getenv("PROD_DATABASE_URL")
    if prod and prod == TEST_DB_URL:
        pytest.fail("TEST_DATABASE_URL equals PROD_DATABASE_URL: refusing to run.")
    conn = psycopg2.connect(TEST_DB_URL)
    try:
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM dim_merchants WHERE merchant_id = %s", (M,))
        if cur.fetchone()[0]:
            pytest.fail(f"merchant id {M} already exists on the test DB; pick another id.")
        # history_loaded_at set: these runs are the DAILY sync (orders changed
        # recently). With NULL the sync would first load the whole history
        # (tested offline in test_extract_shopify.py).
        cur.execute(
            "INSERT INTO dim_merchants (merchant_id, store_name, myshopify_domain, currency,"
            " timezone, history_loaded_at)"
            " VALUES (%s, 'Sync DB test', 'sync-db-test.myshopify.com', 'EUR', 'Europe/Athens', now())",
            (M,),
        )
        yield conn
    finally:
        conn.rollback()     # undo both runs and the merchant row
        conn.close()


def _rows(conn, sql, *params):
    """Rows of a tenant-filtered query as a list of {column: value}."""
    with conn.cursor() as cur:
        cur.execute(sql, (M, *params))
        names = [c.name for c in cur.description]
        return [dict(zip(names, r)) for r in cur.fetchall()]


def _order_row(conn, order_id):
    [row] = _rows(conn, "SELECT * FROM fact_orders WHERE merchant_id = %s AND order_id = %s",
                  order_id)
    return row


# Tests run in file order: run 1 is checked, then run 2 changes the data.

def test_run1_writes_customers_orders_refunds(db):
    _sync(db, RUN1, refund_lines=RUN1_REFUND_LINES)
    customers = _rows(db, "SELECT customer_id, country_code FROM dim_customers"
                          " WHERE merchant_id = %s ORDER BY customer_id")
    # Customer 501 came twice on the page: one row (no "affect row twice").
    assert customers == [{"customer_id": 501, "country_code": "GR"},
                         {"customer_id": 502, "country_code": None}]
    orders = _rows(db, "SELECT order_id, customer_id FROM fact_orders"
                       " WHERE merchant_id = %s ORDER BY order_id")
    assert [(o["order_id"], o["customer_id"]) for o in orders] == [
        (1, 501), (2, None), (3, 501), (4, 502)]


def test_run1_money_dates_and_status(db):
    o1 = _order_row(db, 1)
    # 23:30 UTC on 1 Nov is 01:30 on 2 Nov in Athens: the merchant's day.
    assert o1["order_date"] == date(2026, 11, 2)
    assert o1["financial_status"] == "paid"
    assert o1["gross_sales"] == Decimal("100.00")
    assert o1["discount_amount"] == Decimal("10.00")
    assert o1["shipping_collected"] == Decimal("5.00")
    assert o1["gateway_fee_est"] == Decimal("3.06")     # 95 x 2.9% + 0.30 = 3.055 -> 3.06
    # Costs are not loaded by the sync: unknown (NULL), never a fake 0.
    assert o1["cogs_total"] is None and o1["shipping_cost"] is None


def test_run1_refund_row(db):
    [r] = _rows(db, "SELECT * FROM fact_refunds WHERE merchant_id = %s")
    assert (r["refund_id"], r["order_id"]) == (9001, 1)
    assert r["refund_amount"] == Decimal("30.00")
    assert r["refund_date"] == date(2026, 11, 3)
    assert r["note"] == "too small"


def test_run1_visit_data(db):
    o1 = _order_row(db, 1)
    assert (o1["last_visit_source"], o1["last_visit_utm_source"], o1["last_visit_utm_medium"],
            o1["last_visit_utm_campaign"], o1["last_visit_ad_click"]) == (
        "Google", "google", "cpc", "brand", "gclid")
    assert o1["first_visit_ad_click"] == "gclid"
    assert o1["attribution_ready"] is True
    o2 = _order_row(db, 2)
    assert o2["attribution_ready"] is False
    assert o2["last_visit_source"] is None


def test_run2_updates_instead_of_duplicating(db):
    _sync(db, RUN2, refund_lines=RUN2_REFUND_LINES)
    [count] = _rows(db, "SELECT count(*) AS n FROM fact_orders WHERE merchant_id = %s")
    assert count["n"] == 4                      # same 4 orders, no duplicates
    o1 = _order_row(db, 1)
    assert o1["financial_status"] == "partially_refunded"
    assert o1["shipping_collected"] == Decimal("7.00")
    # order_date is fixed once placed.
    assert o1["order_date"] == date(2026, 11, 2)


def test_run2_refunds_added_once(db):
    refunds = _rows(db, "SELECT refund_id, refund_amount, refund_date FROM fact_refunds"
                        " WHERE merchant_id = %s ORDER BY refund_id")
    # R1 was re-sent: still one row. R2 is new: 21:30 UTC = 23:30 Athens, 4 Nov.
    assert refunds == [
        {"refund_id": 9001, "refund_amount": Decimal("30.00"), "refund_date": date(2026, 11, 3)},
        {"refund_id": 9002, "refund_amount": Decimal("20.00"), "refund_date": date(2026, 11, 4)},
    ]


def test_run2_not_ready_answer_keeps_the_visit_data(db):
    """O1's second answer said 'not ready' with no visits: the Google click
    stored in run 1 must survive (all 11 columns from the ready answer)."""
    o1 = _order_row(db, 1)
    assert o1["attribution_ready"] is True
    assert o1["last_visit_ad_click"] == "gclid"
    assert o1["last_visit_utm_campaign"] == "brand"


def test_run2_ready_answer_fills_in_missing_visit_data(db):
    o2 = _order_row(db, 2)
    assert o2["attribution_ready"] is True
    assert o2["last_visit_source"] == "direct"


def test_run2_customer_rules(db):
    """O3 moved to customer 502: updated. O2 was a guest and Shopify now
    shows customer 503: stays a guest (an empty customer is never filled
    back in, so a deletion can't be undone by a re-sync)."""
    assert _order_row(db, 3)["customer_id"] == 502
    assert _order_row(db, 2)["customer_id"] is None


def test_channel_view_sees_the_synced_orders(db):
    """End to end: the synced Google click shows up in view_channel_summary."""
    rows = _rows(db, "SELECT channel, orders FROM view_channel_summary"
                     " WHERE merchant_id = %s AND report_date = %s ORDER BY channel",
                 date(2026, 11, 2))
    assert {"channel": "Google", "orders": 1} in rows
