"""Offline regression tests for etl/extract_shopify.py (Shopify GraphQL orders ->
dim_customers, fact_orders, fact_refunds).

No network, no database: the Shopify call (requests.post), the DB
connection, the tenant and timezone lookups and execute_values are all
mocked, and the rows that would be upserted are captured per target table.

How the fake Shopify works: every request is a POST of a GraphQL query.
_FakeShopify looks at WHICH query was sent and answers like Shopify would:
  * OrdersChangedSince -> the next page of orders (pages given by the test);
  * OrderLineItems     -> the remaining line items of one big order;
  * RefundLineItems    -> the refunded items of one refund, and its order
                          adjustments (money refunded without an item);
  * HistoryAccess      -> the app's permissions and the store's opening date
                          (first sync: whole order history).

What it covers:
* Customer handling: guest ("customer": null), customer missing, known customer.
* A guest order in the middle of a page does not stop the other orders.
* Each loaded row carries the merchant_id from the mocked tenant lookup.
* order_date is the merchant's LOCAL date (timestamp + merchant timezone).
* Refunds become fact_refunds rows, one per refund, dated on the refund day,
  with refund_amount = sum of refundLineItems[].subtotalSet minus
  REFUND_DISCREPANCY adjustments (amount typed by hand, no item picked).
* Field mapping: GraphQL ids/money/status -> the same columns as before
  (numeric ids, Decimal money, lowercase financial_status).
* gross_sales sums ALL line items, also those past the first page.
* Paging over several order pages with endCursor.
* Retries: HTTP 429 / 5xx / network errors, and GraphQL THROTTLED (HTTP 200
  with an error in the body); other GraphQL errors fail at once.

What it does not cover:
* The SQL statements themselves (captured, not run against a database).
* Real query costs (only a real store can tell; the sync prints them).

Run:  python -m pytest tests -v
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

import pytest

import etl.extract_shopify as shopify

# Column positions in each fact_orders record tuple built by order_record
# (must match the INSERT column order there):
# (order_id, merchant_id, customer_id, order_timestamp, order_date,
#  financial_status, gross_sales, discount_amount,
#  tax_amount, shipping_collected, gateway_fee_est,
#  first_visit_source, first_visit_utm_source, first_visit_utm_medium,
#  first_visit_utm_campaign, first_visit_ad_click,
#  last_visit_source, ..._utm_source, ..._utm_medium, ..._utm_campaign,
#  last_visit_ad_click, attribution_ready)
ORDER_ROW_LEN = 22
COL_ORDER_ID = 0
COL_MERCHANT_ID = 1
COL_CUSTOMER_ID = 2
COL_ORDER_DATE = 4
COL_STATUS = 5
COL_GROSS_SALES = 6
COL_DISCOUNT = 7
COL_TAX = 8
COL_SHIPPING = 9
COL_GATEWAY_FEE = 10
COL_FIRST_VISIT = slice(11, 16)   # source, utm source/medium/campaign, ad click
COL_LAST_VISIT = slice(16, 21)
COL_ATTRIBUTION_READY = 21

# fact_refunds record tuple: (refund_id, merchant_id, order_id,
# refund_timestamp, refund_date, refund_amount, note)
REF_REFUND_ID = 0
REF_MERCHANT_ID = 1
REF_ORDER_ID = 2
REF_DATE = 4
REF_AMOUNT = 5
REF_NOTE = 6

# Fake merchant timezone returned by the mocked dim_merchants lookup.
TEST_TIMEZONE = "America/New_York"

# Fake tenant id; every row must carry it (multi-tenant rule, docs/rules.md §2).
TEST_MERCHANT_ID = 42


@pytest.fixture(autouse=True)
def _fixed_test_token():
    """Every sync test uses a fixed token, so no token request is made and
    _FakeShopify only sees GraphQL queries. The token tests below switch to
    the client-credentials path themselves."""
    with mock.patch.object(shopify, "STATIC_ACCESS_TOKEN", "test-token"):
        yield


# --- Fake GraphQL payloads ---------------------------------------------------
def _money(amount):
    """A GraphQL MoneyBag: {"shopMoney": {"amount": "25.00"}}."""
    return {"shopMoney": {"amount": amount}}


def _items(*amounts, has_next=False, cursor=None):
    """A line-item list as GraphQL returns it: nodes + pageInfo."""
    return {"pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
            "nodes": [{"originalTotalSet": _money(a)} for a in amounts]}


def _customer(customer_id, created_at=None, country=None):
    return {"legacyResourceId": str(customer_id), "createdAt": created_at,
            "defaultAddress": {"countryCodeV2": country} if country else None}


def _refund(refund_id, created_at, note=None):
    return {"id": f"gid://shopify/Refund/{refund_id}", "legacyResourceId": str(refund_id),
            "createdAt": created_at, "note": note}


def _order(order_id, **extra):
    """Minimal GraphQL order with only the fields the extractor reads.
    Ids come as strings ("1001"), like Shopify's legacyResourceId."""
    base = {
        "id": f"gid://shopify/Order/{order_id}",
        "legacyResourceId": str(order_id),
        "createdAt": "2026-11-01T10:00:00Z",
        "displayFinancialStatus": "PAID",
        "totalDiscountsSet": _money("0.00"),
        "totalTaxSet": _money("0.00"),
        "totalShippingPriceSet": _money("0.00"),
        "totalPriceSet": _money("25.00"),
        "customer": None,
        "lineItems": _items("25.00"),
        "refunds": [],
    }
    base.update(extra)
    return base


def _visit(source, landing_page=None, utm=None):
    """A GraphQL CustomerVisit with the fields the extractor reads."""
    return {"source": source, "landingPage": landing_page, "utmParameters": utm}


def _journey(first=None, last=None, ready=True):
    """A GraphQL CustomerJourneySummary."""
    return {"ready": ready, "firstVisit": first, "lastVisit": last}


def _ok(body):
    """A fake HTTP 200 response carrying a GraphQL body."""
    response = mock.Mock(status_code=200, headers={})
    response.json.return_value = body
    return response


class _FakeShopify:
    """Answers each POST according to the query it carries (see module doc).

    pages:            list of order lists, one per page of OrdersChangedSince
    refund_lines:     {refund gid: [subtotal, ...]} for RefundLineItems
    refund_adjustments: {refund gid: [(reason, amount), ...]} for RefundLineItems
    more_line_items:  {order gid: [amount, ...]} for OrderLineItems
    all_refunds:      {order gid: [refund, ...]} for OrderRefunds
    pages_by_query:   {search filter: pages} when windows differ (full history)
    history_access:   answer to HistoryAccess (scopes, store opening date)
    """

    def __init__(self, pages, refund_lines=None, more_line_items=None, all_refunds=None,
                 shop=None, refund_adjustments=None, pages_by_query=None,
                 history_access=None):
        self.pages = pages
        # Answer to StoreSettings (check_store_settings). The default matches
        # the merchant row of tests/test_extract_shopify_db.py.
        self.shop = shop if shop is not None else {
            "myshopifyDomain": "sync-db-test.myshopify.com",
            "currencyCode": "EUR", "ianaTimezone": "Europe/Athens"}
        self.refund_lines = refund_lines or {}
        self.refund_adjustments = refund_adjustments or {}
        self.more_line_items = more_line_items or {}
        self.all_refunds = all_refunds or {}
        self.pages_by_query = pages_by_query or {}
        self.history_access = history_access
        self.history_requests = 0    # HistoryAccess calls
        self.order_requests = []     # variables of every OrdersChangedSince call
        self.refund_list_requests = []   # order gids sent to OrderRefunds

    def __call__(self, url, headers=None, json=None, timeout=None):
        query, variables = json["query"], json["variables"]
        if "StoreSettings" in query:
            return _ok({"data": {"shop": self.shop}})
        if "OrderRefunds" in query:
            self.refund_list_requests.append(variables["id"])
            return _ok({"data": {"order": {"refunds": self.all_refunds[variables["id"]]}}})
        if "HistoryAccess" in query:
            self.history_requests += 1
            return _ok({"data": self.history_access})
        if "OrdersChangedSince" in query:
            self.order_requests.append(dict(variables))
            pages = self.pages_by_query.get(variables["query"], self.pages)
            index = int(variables["after"] or 0)          # cursor = page number
            has_next = index + 1 < len(pages)
            return _ok({"data": {"orders": {
                "pageInfo": {"hasNextPage": has_next, "endCursor": str(index + 1) if has_next else None},
                "nodes": pages[index] if pages else []}}})
        if "RefundLineItems" in query:
            lines = self.refund_lines.get(variables["id"], [])
            adjustments = self.refund_adjustments.get(variables["id"], [])
            return _ok({"data": {"refund": {
                "refundLineItems": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{"subtotalSet": _money(a)} for a in lines]},
                "orderAdjustments": {
                    "nodes": [{"reason": r, "amountSet": _money(a)} for r, a in adjustments]}}}})
        if "OrderLineItems" in query:
            return _ok({"data": {"order": {"lineItems": _items(*self.more_line_items[variables["id"]])}}})
        raise AssertionError(f"unexpected query: {query[:40]}")


def _run(fake, timezone=TEST_TIMEZONE, conn=None, execute_side_effect=None):
    """Run extract_and_load_orders against `fake`. Returns the captured rows per table
    ("dim_customers", "fact_orders", "fact_refunds"), the queries, and "_order":
    the tables in the order they were written (to check FK ordering)."""
    captured = {"dim_customers": [], "fact_orders": [], "fact_refunds": [], "_order": [], "_queries": []}

    def _capture(cur, query, rows):
        # Route each upsert's rows by the table named in its INSERT.
        target = next(t for t in ("dim_customers", "fact_refunds", "fact_orders")
                      if f"INSERT INTO {t}" in query)
        captured[target].extend(rows)
        captured["_order"].append(target)
        captured["_queries"].append(query)

    with mock.patch.object(shopify.requests, "post", side_effect=fake), \
         mock.patch.object(shopify, "get_db_connection", return_value=conn or mock.MagicMock()), \
         mock.patch.object(shopify, "get_merchant_id", return_value=TEST_MERCHANT_ID), \
         mock.patch.object(shopify, "check_store_settings", return_value=timezone), \
         mock.patch.object(shopify, "execute_values", side_effect=execute_side_effect or _capture):
        shopify.extract_and_load_orders(days_back=1)
    return captured


def _run_sync(orders, timezone=TEST_TIMEZONE, table="fact_orders", **fake_kwargs):
    """One page of `orders`; returns the rows captured for `table`."""
    return _run(_FakeShopify([orders], **fake_kwargs), timezone=timezone)[table]


# --- Full order history (first sync of a store) -------------------------------
# dim_merchants.history_loaded_at NULL = the store's history was never loaded:
# the sync loads every month since the store opened, then sets the date.

def _history_conn(history_loaded_at):
    """A mock DB connection whose SELECT history_loaded_at returns the value."""
    conn = mock.MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.return_value = (history_loaded_at,)
    return conn, cur


def _history_access(opened, scopes=("read_orders", "read_all_orders")):
    return {"shop": {"createdAt": opened.strftime("%Y-%m-%dT%H:%M:%SZ")},
            "currentAppInstallation": {"accessScopes": [{"handle": h} for h in scopes]}}


def _history_set(cur):
    """True if the sync ran the UPDATE that marks the history as loaded."""
    return any("history_loaded_at = now()" in str(c.args[0]) for c in cur.execute.call_args_list)


def test_month_windows_dev_store_example():
    """Store opened 23 Nov, today 5 Dec: November (and earlier), then December."""
    windows = shopify.month_windows(datetime(2026, 11, 23, 14, 22, tzinfo=timezone.utc),
                                    datetime(2026, 12, 5, 18, 0, tzinfo=timezone.utc))
    assert windows == ["created_at:<'2026-12-01T00:00:00Z'",
                       "created_at:>='2026-12-01T00:00:00Z'"]


def test_month_windows_cross_the_new_year_without_gaps():
    """Dec 2025 -> Feb 2026: 3 windows, each starting where the last ended."""
    windows = shopify.month_windows(datetime(2025, 12, 10, tzinfo=timezone.utc),
                                    datetime(2026, 2, 3, tzinfo=timezone.utc))
    assert windows == ["created_at:<'2026-01-01T00:00:00Z'",
                       "created_at:>='2026-01-01T00:00:00Z' created_at:<'2026-02-01T00:00:00Z'",
                       "created_at:>='2026-02-01T00:00:00Z'"]


def test_month_windows_same_month_is_one_unfiltered_window():
    assert shopify.month_windows(datetime(2026, 12, 1, tzinfo=timezone.utc),
                                 datetime(2026, 12, 5, tzinfo=timezone.utc)) == [""]


def test_first_sync_loads_recent_window_then_every_month_then_marks_history_loaded():
    """history_loaded_at NULL: the usual recent window FIRST (today's orders
    never wait for the history), then one window per month, then
    history_loaded_at is set."""
    opened = datetime.now(timezone.utc) - timedelta(days=70)    # 3 or 4 months
    windows = shopify.month_windows(opened, datetime.now(timezone.utc))
    fake = _FakeShopify([[_order(799)]], history_access=_history_access(opened),
                        pages_by_query={w: [[_order(800 + i)]] for i, w in enumerate(windows)})
    conn, cur = _history_conn(None)

    rows = _run(fake, conn=conn)["fact_orders"]

    queries = [v["query"] for v in fake.order_requests]
    assert queries[0].startswith("updated_at:>=")
    assert queries[1:] == windows
    assert sorted(r[0] for r in rows) == [799] + [800 + i for i in range(len(windows))]
    assert _history_set(cur)


def test_first_sync_without_read_all_orders_keeps_the_daily_sync(capsys):
    """Without read_all_orders Shopify would return only 60 days, so the
    history is NOT loaded and NOT marked as loaded (it would LOOK complete).
    The usual recent window still loads, so a store whose permission is
    pending (e.g. during Shopify's review) keeps its daily numbers."""
    opened = datetime.now(timezone.utc) - timedelta(days=400)
    fake = _FakeShopify([[_order(810)]],
                        history_access=_history_access(opened, scopes=("read_orders",)))
    conn, cur = _history_conn(None)

    rows = _run(fake, conn=conn)["fact_orders"]

    assert len(fake.order_requests) == 1
    assert fake.order_requests[0]["query"].startswith("updated_at:>=")
    assert [r[0] for r in rows] == [810]
    assert not _history_set(cur)
    out = capsys.readouterr().out
    assert "read_all_orders" in out and "NOT loaded" in out


def test_missing_store_opening_date_postpones_the_history(capsys):
    """No shop.createdAt: a clear warning naming the merchant (not a bare
    KeyError), today's orders still load, the history stays pending."""
    fake = _FakeShopify([[_order(811)]], history_access={
        "shop": {}, "currentAppInstallation": {"accessScopes": [{"handle": "read_all_orders"}]}})
    conn, cur = _history_conn(None)

    rows = _run(fake, conn=conn)["fact_orders"]

    assert [r[0] for r in rows] == [811]
    assert not _history_set(cur)
    out = capsys.readouterr().out
    assert "opening date" in out and "merchant" in out


def test_failed_permission_check_still_loads_todays_orders(capsys):
    """The permission check itself fails (a Shopify error): the recent window
    was already loaded before it, and the history stays pending."""
    fake = _FakeShopify([[_order(812)]])

    def failing_history_check(url, headers=None, json=None, timeout=None):
        if "HistoryAccess" in json["query"]:
            return _ok({"errors": [{"message": "Internal error"}]})
        return fake(url, headers=headers, json=json, timeout=timeout)

    conn, cur = _history_conn(None)
    rows = _run(failing_history_check, conn=conn)["fact_orders"]

    assert [r[0] for r in rows] == [812]
    assert not _history_set(cur)
    assert "stays pending" in capsys.readouterr().out


def test_day_windows_split_a_closed_month():
    """November 2025 -> 30 day windows, first 1 Nov, last 30 Nov, no gaps."""
    days = shopify.day_windows(
        "created_at:>='2025-11-01T00:00:00Z' created_at:<'2025-12-01T00:00:00Z'",
        datetime(2026, 12, 6, tzinfo=timezone.utc))
    assert len(days) == 30
    assert days[0] == "created_at:>='2025-11-01T00:00:00Z' created_at:<'2025-11-02T00:00:00Z'"
    assert days[-1] == "created_at:>='2025-11-30T00:00:00Z' created_at:<'2025-12-01T00:00:00Z'"


def test_day_windows_keep_open_sides_open():
    """First month window ("before 1 Dec") -> "before 1 Nov" + 30 November
    days. Last month window ("from 1 Dec on", today 6 Dec) -> 1..5 Dec, then
    an open "from 6 Dec on" window. Nothing is lost at either end."""
    now = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)
    first = shopify.day_windows("created_at:<'2026-12-01T00:00:00Z'", now)
    assert first[0] == "created_at:<'2026-11-01T00:00:00Z'"
    assert first[1] == "created_at:>='2026-11-01T00:00:00Z' created_at:<'2026-11-02T00:00:00Z'"
    assert len(first) == 31
    last = shopify.day_windows("created_at:>='2026-12-01T00:00:00Z'", now)
    assert last[-1] == "created_at:>='2026-12-06T00:00:00Z'"
    assert len(last) == 6


def test_cut_off_month_is_loaded_again_day_by_day():
    """A month returns as many orders as Shopify's paging limit: it is loaded
    again one day at a time, right after it, and then the history counts as
    loaded (no endless nightly reload)."""
    opened = datetime.now(timezone.utc) - timedelta(days=70)
    windows = shopify.month_windows(opened, datetime.now(timezone.utc))
    pages = {windows[0]: [[_order(840), _order(841)]]}          # hits the limit of 2
    pages.update({w: [[_order(850 + i)]] for i, w in enumerate(windows[1:])})
    fake = _FakeShopify([[_order(839)]], history_access=_history_access(opened),
                        pages_by_query=pages)   # any day window: 1 order (below 2)
    conn, cur = _history_conn(None)

    # Limit lowered to 2 for the test (really 25,000).
    with mock.patch.object(shopify, "MAX_ORDERS_PER_WINDOW", 2):
        _run(fake, conn=conn)

    queries = [v["query"] for v in fake.order_requests]
    days = shopify.day_windows(windows[0], datetime.now(timezone.utc))
    at = queries.index(windows[0])
    assert queries[at + 1: at + 1 + len(days)] == days        # right after the month
    assert queries[at + 1 + len(days)] == windows[1]          # then the next month
    assert _history_set(cur)


def test_cut_off_day_keeps_history_pending(capsys):
    """Even a single day reaches the limit: the history may be incomplete,
    so history_loaded_at stays NULL and a warning says why."""
    opened = datetime.now(timezone.utc) - timedelta(days=70)
    fake = _FakeShopify([[_order(870)]], history_access=_history_access(opened))
    conn, cur = _history_conn(None)

    # Limit 1: every window with an order hits it (months, then their days).
    with mock.patch.object(shopify, "MAX_ORDERS_PER_WINDOW", 1):
        _run(fake, conn=conn)

    assert not _history_set(cur)
    assert "NOT marked as loaded" in capsys.readouterr().out


def test_recent_window_never_counts_as_cut_off():
    """A busy store with as many recent changes as the limit still gets its
    history marked loaded: the recent window is not part of the history."""
    opened = datetime.now(timezone.utc) - timedelta(days=70)
    windows = shopify.month_windows(opened, datetime.now(timezone.utc))
    fake = _FakeShopify([[_order(880), _order(881)]], history_access=_history_access(opened),
                        pages_by_query={w: [[_order(890 + i)]] for i, w in enumerate(windows)})
    conn, cur = _history_conn(None)

    with mock.patch.object(shopify, "MAX_ORDERS_PER_WINDOW", 2):
        _run(fake, conn=conn)

    assert _history_set(cur)


def test_history_windows_sort_by_creation_date():
    """The recent window sorts by UPDATED_AT, history windows by CREATED_AT
    (matching their filter, as Shopify advises for large stores)."""
    opened = datetime.now(timezone.utc) - timedelta(days=70)
    fake = _FakeShopify([[_order(900)]], history_access=_history_access(opened))
    conn, cur = _history_conn(None)

    _run(fake, conn=conn)

    sort_keys = [v["sortKey"] for v in fake.order_requests]
    assert sort_keys[0] == "UPDATED_AT"
    assert set(sort_keys[1:]) == {"CREATED_AT"}


def test_history_prints_progress_per_month(capsys):
    """Each month's log line says how far the history load is, so a long
    first sync of an old store does not look stuck."""
    opened = datetime.now(timezone.utc) - timedelta(days=70)
    total = len(shopify.month_windows(opened, datetime.now(timezone.utc)))
    fake = _FakeShopify([[_order(905)]], history_access=_history_access(opened))
    conn, cur = _history_conn(None)

    _run(fake, conn=conn)

    out = capsys.readouterr().out
    assert f"month 1 of {total}" in out and f"month {total} of {total}" in out
    assert "min left" in out


def test_summary_counts_each_order_once(capsys):
    """An order in the recent window AND its month is one order in the
    final summary line."""
    opened = datetime.now(timezone.utc) - timedelta(days=70)
    fake = _FakeShopify([[_order(910)]], history_access=_history_access(opened))
    conn, cur = _history_conn(None)       # every window returns order 910

    _run(fake, conn=conn)

    assert "1 orders (last" in capsys.readouterr().out


# --- Test orders ---------------------------------------------------------------
# Orders paid with a test card (Shopify's "test": true) are not real sales and
# Shopify's own reports leave them out, so the sync writes nothing for them.

def test_test_order_writes_no_order_refund_or_customer(capsys):
    test_order = _order(90, test=True, customer=_customer(590, "2026-10-01T09:00:00Z"),
                        refunds=[_refund(9090, "2026-11-02T10:00:00Z")])
    real_order = _order(91, test=False, customer=_customer(591, "2026-10-01T09:00:00Z"))
    captured = _run(_FakeShopify([[test_order, real_order]]))
    assert [r[0] for r in captured["fact_orders"]] == [91]
    assert [r[0] for r in captured["dim_customers"]] == [591]
    assert captured["fact_refunds"] == []
    assert "1 test order(s) skipped" in capsys.readouterr().out


def test_page_with_only_test_orders_writes_nothing():
    captured = _run(_FakeShopify([[_order(92, test=True), _order(93, test=True)]]))
    assert captured["fact_orders"] == [] and captured["_order"] == []


def test_orders_without_test_flag_still_load():
    """Older payloads (and our fakes) may not carry the field: load them."""
    captured = _run(_FakeShopify([[_order(94)]]))
    assert [r[0] for r in captured["fact_orders"]] == [94]


def test_orders_query_asks_for_the_test_flag():
    lines = [line.strip() for line in shopify.ORDERS_QUERY.splitlines()]
    assert "test" in lines


# --- Customers ---------------------------------------------------------------
@pytest.mark.parametrize(
    "order, expected_customer_id",
    [
        # 1. Guest checkout: Shopify sends the key with a null value.
        pytest.param(_order(1, customer=None), None, id="guest-customer-null"),
        # 2. Payload with no "customer" key at all.
        pytest.param({k: v for k, v in _order(2).items() if k != "customer"}, None,
                     id="customer-key-missing"),
        # 3. Known customer: the string id becomes a number.
        pytest.param(_order(3, customer=_customer(9001)), 9001, id="known-customer"),
    ],
)
def test_customer_handling(order, expected_customer_id):
    """Each case loads exactly one row without crashing, with the right customer."""
    rows = _run_sync([order])

    assert len(rows) == 1
    row = rows[0]
    assert row[COL_ORDER_ID] == int(order["legacyResourceId"])
    # Tenant scoping: the row is tagged with the merchant it belongs to.
    assert row[COL_MERCHANT_ID] == TEST_MERCHANT_ID
    assert row[COL_CUSTOMER_ID] == expected_customer_id
    # One value per INSERT column; no first-order flag is written.
    assert len(row) == ORDER_ROW_LEN


def test_guest_order_does_not_block_rest_of_page():
    """A guest order mixed into a page must not stop the other orders from loading."""
    rows = _run_sync([
        _order(10, customer=_customer(1)),
        _order(11, customer=None),
        _order(12, customer=_customer(2)),
    ])
    assert [r[COL_ORDER_ID] for r in rows] == [10, 11, 12]


def test_customers_upserted_before_orders():
    """Non-guest customers go into dim_customers BEFORE the orders that reference them.

    fact_orders has a (merchant_id, customer_id) FK to dim_customers, so the
    order matters: orders first would fail the FK and roll back the page.
    """
    page = [
        _order(40, customer=_customer(777, "2025-06-01T09:00:00-04:00", "US")),
        _order(41, customer=None),                       # guest: no customer row
        _order(42, customer=_customer(777)),             # same customer again
        _order(43, customer=_customer(888)),             # no createdAt / address
    ]
    customers = _run_sync(page, table="dim_customers")

    # One row per customer (deduplicated), guests skipped, tagged with the tenant.
    assert [c[0] for c in customers] == [777, 888]
    # 777's first, detailed row wins; the sparser repeat must not overwrite it.
    assert customers[0] == (777, TEST_MERCHANT_ID, "2025-06-01T09:00:00-04:00", "US")
    # 888 has no createdAt/address: falls back to the order's createdAt
    # (column is NOT NULL) and a NULL country.
    assert customers[1] == (888, TEST_MERCHANT_ID, "2026-11-01T10:00:00Z", None)

    assert _run_sync(page, table="_order") == ["dim_customers", "fact_orders"]


def test_guest_only_page_writes_no_customers():
    """A page of guest orders writes no dim_customers rows at all."""
    assert _run_sync([_order(50), _order(51)], table="_order") == ["fact_orders"]


# --- Dates -------------------------------------------------------------------
@pytest.mark.parametrize(
    "created_at, timezone, expected",
    [
        pytest.param("2026-01-31T23:30:00-05:00", "America/New_York", "2026-01-31", id="shop-local-offset"),
        # Same instant (04:30 UTC on Feb 1) for a Berlin shop: already Feb 1
        # there. Slicing the string ([:10]) would wrongly give Jan 31.
        pytest.param("2026-01-31T23:30:00-05:00", "Europe/Berlin", "2026-02-01", id="other-timezone"),
        # GraphQL sends UTC ("Z"): late evening in New York is the previous day.
        pytest.param("2026-02-01T03:00:00Z", "America/New_York", "2026-01-31", id="utc-input"),
    ],
)
def test_order_date_is_merchant_local_date(created_at, timezone, expected):
    """order_date comes from the instant plus the merchant's timezone."""
    [row] = _run_sync([_order(20, createdAt=created_at)], timezone=timezone)
    assert row[COL_ORDER_DATE].isoformat() == expected


def test_timestamp_without_offset_is_rejected():
    """A timestamp with no UTC offset is ambiguous, so the sync refuses it."""
    with pytest.raises(ValueError):
        _run_sync([_order(21, createdAt="2026-01-31T23:30:00")])


# --- Refunds -----------------------------------------------------------------
def test_refunds_become_fact_refunds_rows():
    """Each refund is its own row, dated on the refund day (shop timezone),
    with the amount summed from its refunded line items (query 3)."""
    order = _order(30, refunds=[
        # Two partial refunds on different days: both dates are kept.
        _refund(501, "2026-02-02T15:00:00Z", note="damaged"),
        # 01:00 UTC on Mar 6 is still Mar 5 in New York.
        _refund(502, "2026-03-06T01:00:00Z"),
    ])
    refunds = _run_sync([order], table="fact_refunds", refund_lines={
        "gid://shopify/Refund/501": ["10.00"],
        "gid://shopify/Refund/502": ["20.00", "10"],
    })

    assert [r[REF_REFUND_ID] for r in refunds] == [501, 502]
    assert all(r[REF_MERCHANT_ID] == TEST_MERCHANT_ID for r in refunds)
    assert all(r[REF_ORDER_ID] == 30 for r in refunds)
    assert [r[REF_DATE].isoformat() for r in refunds] == ["2026-02-02", "2026-03-05"]
    assert [r[REF_AMOUNT] for r in refunds] == [Decimal("10.00"), Decimal("30.00")]
    assert [r[REF_NOTE] for r in refunds] == ["damaged", None]


def test_refund_by_typed_amount_counts_the_money():
    """The real dev store case (#1014, 5 Dec 2026): the merchant typed 749.95
    instead of picking the item. Shopify sends no refund line items, only an
    order adjustment REFUND_DISCREPANCY of -749.95, and counts 749.95 under
    Returns in its own report. Before the fix we stored 0.00."""
    order = _order(33, refunds=[_refund(510, "2026-12-05T18:14:55Z")])
    [refund] = _run_sync([order], table="fact_refunds", refund_adjustments={
        "gid://shopify/Refund/510": [("REFUND_DISCREPANCY", "-749.95")]})
    assert refund[REF_AMOUNT] == Decimal("749.95")


def test_refund_with_items_and_typed_extra_adds_both():
    """One item picked (50.00) plus 10.00 more typed by hand -> 60.00."""
    order = _order(34, refunds=[_refund(511, "2026-12-05T10:00:00Z")])
    [refund] = _run_sync([order], table="fact_refunds",
                         refund_lines={"gid://shopify/Refund/511": ["50.00"]},
                         refund_adjustments={"gid://shopify/Refund/511": [
                             ("REFUND_DISCREPANCY", "-10.00")]})
    assert refund[REF_AMOUNT] == Decimal("60.00")


def test_refund_with_items_and_smaller_typed_amount_subtracts():
    """Item of 50.00 picked, but only 40.00 refunded: Shopify sends a
    POSITIVE adjustment of +10.00 (money kept), so 50.00 - 10.00 = 40.00.
    Pins the sign: flipping it or adding abs() would give 60.00."""
    order = _order(36, refunds=[_refund(513, "2026-12-05T10:00:00Z")])
    [refund] = _run_sync([order], table="fact_refunds",
                         refund_lines={"gid://shopify/Refund/513": ["50.00"]},
                         refund_adjustments={"gid://shopify/Refund/513": [
                             ("REFUND_DISCREPANCY", "10.00")]})
    assert refund[REF_AMOUNT] == Decimal("40.00")


def test_refund_below_zero_is_loaded_with_a_warning(capsys):
    """Should Shopify ever send a sign we did not expect, the refund comes
    out below 0: it is loaded as computed, but the log says so."""
    order = _order(37, refunds=[_refund(514, "2026-12-05T10:00:00Z")])
    [refund] = _run_sync([order], table="fact_refunds",
                         refund_adjustments={"gid://shopify/Refund/514": [
                             ("REFUND_DISCREPANCY", "15.00")]})
    assert refund[REF_AMOUNT] == Decimal("-15.00")
    assert "below 0" in capsys.readouterr().out


def test_shipping_refund_adjustment_is_not_merchandise():
    """A refunded shipping fee is not a return of goods: Shopify reports it
    under shipping, so refund_amount (merchandise) leaves it out."""
    order = _order(35, refunds=[_refund(512, "2026-12-05T10:00:00Z")])
    [refund] = _run_sync([order], table="fact_refunds",
                         refund_lines={"gid://shopify/Refund/512": ["50.00"]},
                         refund_adjustments={"gid://shopify/Refund/512": [
                             ("SHIPPING_REFUND", "-5.00")]})
    assert refund[REF_AMOUNT] == Decimal("50.00")


def test_full_refund_list_fetches_all_refunds_of_that_order():
    """An order whose page list is full (10 refunds) may have more: all of them
    are fetched for that one order, so refunds 11 and 12 are not lost.
    An order with fewer refunds never triggers the extra request."""
    all_twelve = [_refund(600 + i, "2026-02-02T10:00:00Z") for i in range(12)]
    busy = _order(40, refunds=all_twelve[:shopify.MAX_REFUNDS_PER_ORDER])
    calm = _order(41, refunds=[_refund(700, "2026-02-02T10:00:00Z")])
    fake = _FakeShopify([[busy, calm]], all_refunds={busy["id"]: all_twelve})

    refunds = _run(fake)["fact_refunds"]

    assert fake.refund_list_requests == [busy["id"]]
    assert [r[REF_REFUND_ID] for r in refunds if r[REF_ORDER_ID] == 40] == list(range(600, 612))
    assert [r[REF_REFUND_ID] for r in refunds if r[REF_ORDER_ID] == 41] == [700]


def test_order_without_refunds_writes_no_refund_rows():
    """An empty or missing refunds list loads the order and no refund rows."""
    no_key = {k: v for k, v in _order(32).items() if k != "refunds"}
    assert _run_sync([_order(31), no_key], table="fact_refunds") == []


# --- Field mapping and money -------------------------------------------------
def test_graphql_fields_map_to_the_same_columns():
    """Every GraphQL field lands in the column its REST twin used to fill."""
    [row] = _run_sync([_order(
        95,
        displayFinancialStatus="PARTIALLY_REFUNDED",
        totalDiscountsSet=_money("3.00"),
        totalTaxSet=_money("4.20"),
        totalShippingPriceSet=_money("4.99"),
        lineItems=_items("10.00", "15.10"),
    )])
    # Lowercase, because the views filter on 'paid', 'partially_refunded', ...
    assert row[COL_STATUS] == "partially_refunded"
    assert row[COL_GROSS_SALES] == Decimal("25.10")      # 10.00 + 15.10, before discounts
    assert row[COL_DISCOUNT] == Decimal("3.00")
    assert row[COL_TAX] == Decimal("4.20")
    assert row[COL_SHIPPING] == Decimal("4.99")
    assert isinstance(row[COL_ORDER_ID], int)


def test_gross_sales_includes_line_items_past_the_first_page():
    """A big order's first 20 items arrive with the order; the rest are fetched
    with query 2. Without that, gross_sales would silently miss them."""
    order = _order(96, lineItems=_items("10.00", "5.00", has_next=True, cursor="c1"))
    [row] = _run_sync([order], more_line_items={"gid://shopify/Order/96": ["2.50", "2.50"]})
    assert row[COL_GROSS_SALES] == Decimal("20.00")


def test_null_status_is_stored_as_null():
    [row] = _run_sync([_order(97, displayFinancialStatus=None)])
    assert row[COL_STATUS] is None


def test_money_is_exact_decimal_and_fee_rounds_half_up():
    """15.00 * 0.029 + 0.30 = 0.735 exactly -> 0.74. With float it is stored as
    0.73499999... and rounded to 0.73, a cent off on every such order."""
    [row] = _run_sync([_order(90, totalPriceSet=_money("15.00"))])
    assert row[COL_GATEWAY_FEE] == Decimal("0.74")
    assert all(isinstance(row[i], Decimal)
               for i in (COL_GROSS_SALES, COL_SHIPPING, COL_GATEWAY_FEE))


def test_missing_or_null_money_fields_are_zero():
    """Null money blocks and an order with no line items load as 0, without crashing."""
    [row] = _run_sync([_order(91, totalPriceSet=None, totalShippingPriceSet=None,
                              lineItems=None)])
    assert row[COL_GROSS_SALES] == Decimal("0.00")
    assert row[COL_SHIPPING] == Decimal("0.00")
    assert row[COL_GATEWAY_FEE] == Decimal("0.00")


# --- Request and paging ------------------------------------------------------
def test_request_asks_for_orders_changed_not_created():
    """The filter is on updated_at, so an old order that got a refund yesterday
    is fetched again. created_at would never return it."""
    fake = _FakeShopify([[]])
    _run(fake)
    [variables] = fake.order_requests
    search = variables["query"]
    assert search.startswith("updated_at:>='") and "created_at" not in search
    # UTC ("Z") with no fractional seconds: strptime raises if the format changes.
    value = search[len("updated_at:>='"):-1]
    sent = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    # days_back=1 -> about 24 hours ago (a minute of slack for a slow test run).
    age = datetime.now(timezone.utc) - sent
    assert timedelta(hours=24) <= age < timedelta(hours=24, minutes=1)


def test_follows_end_cursor_through_all_pages():
    """Page 2 is asked for with page 1's endCursor; the loop stops when
    hasNextPage is false. Each page commits on its own."""
    fake = _FakeShopify([[_order(1), _order(2)], [_order(3)]])
    conn = mock.MagicMock()
    rows = _run(fake, conn=conn)["fact_orders"]
    assert [r[COL_ORDER_ID] for r in rows] == [1, 2, 3]
    assert [v["after"] for v in fake.order_requests] == [None, "1"]
    # 1 after the timezone read + 1 per page.
    assert conn.commit.call_count == 3


# --- Upsert SQL --------------------------------------------------------------
def test_order_upsert_overwrites_changeable_columns_only():
    """A re-fetched order refreshes everything that can change after it was
    placed, and no first-order flag is written at all."""
    queries = _run(_FakeShopify([[_order(80)]]))["_queries"]
    order_query = next(q for q in queries if "INSERT INTO fact_orders" in q)
    update_part = order_query.split("DO UPDATE SET")[1]
    for column in ("financial_status", "gross_sales", "discount_amount",
                   "tax_amount", "shipping_collected", "gateway_fee_est"):
        assert f"{column} = EXCLUDED.{column}" in update_part
    assert "is_first_order" not in order_query
    assert "order_date" not in update_part


def test_refund_upsert_keeps_the_refund_day_once_loaded():
    """Like order_date: a refund's day never moves (closed months stay
    closed, e.g. after a store time zone change). Amount and note refresh."""
    order = _order(82, refunds=[_refund(9082, "2026-11-03T10:00:00Z")])
    queries = _run(_FakeShopify([[order]], refund_lines={
        "gid://shopify/Refund/9082": ["5.00"]}))["_queries"]
    refund_query = next(q for q in queries if "INSERT INTO fact_refunds" in q)
    update_part = refund_query.split("DO UPDATE SET")[1]
    assert "refund_amount = EXCLUDED.refund_amount" in update_part
    assert "refund_date" not in update_part
    assert "refund_timestamp" not in update_part


def test_empty_customer_on_our_order_is_never_filled_back_in():
    """customer_id is refreshed from Shopify EXCEPT when our row has none.

    NULL in fact_orders means guest checkout or a customer we deleted
    (ON DELETE SET NULL). A re-fetched order must not write the id back, or a
    deletion would be undone. Checked on the SQL text.
    """
    queries = _run(_FakeShopify([[_order(81)]]))["_queries"]
    order_query = next(q for q in queries if "INSERT INTO fact_orders" in q)
    update_part = " ".join(order_query.split("DO UPDATE SET")[1].split())
    assert ("customer_id = CASE WHEN fact_orders.customer_id IS NULL THEN NULL "
            "ELSE EXCLUDED.customer_id END") in update_part
    assert "customer_id = EXCLUDED.customer_id" not in update_part


# --- Retries and rate limits (graphql_request) -------------------------------
def _http(status, retry_after=None):
    """A fake HTTP response: raise_for_status() raises for 4xx/5xx, like requests."""
    response = mock.Mock(status_code=status,
                         headers={"Retry-After": retry_after} if retry_after else {})
    response.json.return_value = {"data": {"ok": True}}
    if status >= 400:
        response.raise_for_status.side_effect = shopify.requests.HTTPError(f"HTTP {status}")
    return response


def _throttled(requested=700, available=100, restore=100):
    """HTTP 200 whose body says THROTTLED, with Shopify's bucket numbers."""
    return _ok({"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}],
                "extensions": {"cost": {"requestedQueryCost": requested, "throttleStatus": {
                    "maximumAvailable": 1000, "currentlyAvailable": available,
                    "restoreRate": restore}}}})


def _graphql(responses):
    """Call graphql_request with requests.post returning `responses` in turn;
    sleep is mocked, so the test does not actually wait."""
    with mock.patch.object(shopify.requests, "post", side_effect=responses) as post, \
         mock.patch.object(shopify.time, "sleep") as sleep:
        result = shopify.graphql_request("query { shop { id } }", {}, TEST_MERCHANT_ID)
    return result, post, sleep


def test_429_waits_retry_after_then_succeeds():
    result, post, sleep = _graphql([_http(429, retry_after="2.0"), _http(200)])
    assert result == {"ok": True}
    assert post.call_count == 2
    sleep.assert_called_once_with(2.0)


def test_5xx_and_network_errors_use_growing_waits():
    """No Retry-After: waits 1, 2, 4 s; a timeout counts as a temporary failure too."""
    _, _, sleep = _graphql([_http(503), shopify.requests.Timeout("slow"), _http(500), _http(200)])
    assert [c.args[0] for c in sleep.call_args_list] == [1.0, 2.0, 4.0]


def test_gives_up_after_max_attempts():
    with pytest.raises(shopify.requests.HTTPError):
        _graphql([_http(429)] * shopify.MAX_ATTEMPTS)


def test_huge_retry_after_is_capped():
    _, _, sleep = _graphql([_http(429, retry_after="3600"), _http(200)])
    sleep.assert_called_once_with(shopify.MAX_RETRY_WAIT_SECONDS)


@pytest.mark.parametrize("status", [401, 404])
def test_permanent_errors_are_not_retried(status):
    """A bad token (401) or wrong URL (404) will not fix itself: fail at once."""
    with mock.patch.object(shopify.requests, "post", return_value=_http(status)) as post, \
         mock.patch.object(shopify.time, "sleep") as sleep:
        with pytest.raises(shopify.requests.HTTPError):
            shopify.graphql_request("query { shop { id } }", {}, TEST_MERCHANT_ID)
    assert post.call_count == 1
    sleep.assert_not_called()


def test_throttled_waits_until_enough_points_then_succeeds():
    """THROTTLED arrives as HTTP 200. Needs 700 points, has 100, refills 100/s
    -> waits (700 - 100) / 100 = 6 s, then the retry succeeds."""
    result, post, sleep = _graphql([_throttled(), _http(200)])
    assert result == {"ok": True}
    sleep.assert_called_once_with(6.0)


def test_throttled_on_every_attempt_fails():
    with pytest.raises(shopify.ShopifyGraphQLError, match="Throttled"):
        _graphql([_throttled()] * shopify.MAX_ATTEMPTS)


@pytest.fixture(autouse=True)
def _fresh_pacing_memory():
    """Pacing remembers the bucket between requests (module-level), so every
    test starts with an empty memory and leaves none behind."""
    shopify._bucket.clear()
    shopify._asked_cost.clear()
    yield
    shopify._bucket.clear()
    shopify._asked_cost.clear()


def _success_with_cost(requested, available, restore=100, maximum=1000):
    """HTTP 200 success that also reports how many points are left."""
    return _ok({"data": {"ok": True}, "extensions": {"cost": {
        "requestedQueryCost": requested, "actualQueryCost": 50, "throttleStatus": {
            "maximumAvailable": maximum, "currentlyAvailable": available,
            "restoreRate": restore}}}})


ORDERS_Q = "query OrdersChangedSince { orders }"
REFUND_Q = "query RefundLineItems { refund }"


def _paced(calls, clock):
    """Send `calls` = [(query, response), ...] one after another with
    time.monotonic returning the `clock` values in turn (2 per call: one
    when pacing checks, one when the answer is remembered). Returns the
    pauses taken, in order."""
    with mock.patch.object(shopify.requests, "post", side_effect=[r for _, r in calls]), \
         mock.patch.object(shopify.time, "monotonic", side_effect=clock), \
         mock.patch.object(shopify.time, "sleep") as sleep:
        for query, _ in calls:
            shopify.graphql_request(query, {}, TEST_MERCHANT_ID)
    return [c.args[0] for c in sleep.call_args_list]


def test_first_request_never_pauses():
    """Nothing is known about the store yet, so the first request goes at once
    (if it does not fit, the THROTTLED retry still covers it)."""
    assert _paced([(ORDERS_Q, _success_with_cost(675, 0))], clock=[0.0]) == []


@pytest.mark.parametrize(
    "seconds_later, expected_pauses",
    [
        # 300 left right after; next orders page asks 675 -> (675 - 300) / 100.
        pytest.param(0.0, [3.75], id="right-away"),
        # 2 s later ~500 have refilled back -> (675 - 500) / 100 = 1.75 s.
        pytest.param(2.0, [1.75], id="after-refill"),
        # 10 s later the bucket is full again -> no pause.
        pytest.param(10.0, [], id="refilled"),
    ],
)
def test_same_expensive_query_pauses_only_for_what_is_missing(seconds_later, expected_pauses):
    calls = [(ORDERS_Q, _success_with_cost(675, 300)), (ORDERS_Q, _success_with_cost(675, 900))]
    # monotonic: remember after call 1 at t=0, check before call 2, remember after it.
    assert _paced(calls, clock=[0.0, seconds_later, seconds_later]) == expected_pauses


def test_cheap_query_after_expensive_page_does_not_pause():
    """The case the old after-the-answer pause got wrong: after an orders page
    leaves 400 points, a refund query that asks 304 fits and goes at once,
    while the next orders page (675) waits for the missing points."""
    calls = [
        (REFUND_Q, _success_with_cost(304, 1000)),   # learn the refund query's cost
        (ORDERS_Q, _success_with_cost(675, 400)),    # first orders page: 400 left
        (REFUND_Q, _success_with_cost(304, 390)),    # 304 <= 400: no pause
        (ORDERS_Q, _success_with_cost(675, 900)),    # 675 > 390: pause 2.85 s
    ]
    clock = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    assert _paced(calls, clock) == [pytest.approx(2.85)]


def test_pause_is_capped():
    calls = [(ORDERS_Q, _success_with_cost(100_000, 0, maximum=200_000)),
             (ORDERS_Q, _success_with_cost(100_000, 0, maximum=200_000))]
    assert _paced(calls, clock=[0.0, 0.0, 0.0]) == [shopify.MAX_RETRY_WAIT_SECONDS]


def test_request_bigger_than_bucket_does_not_wait():
    """Asks 1,500 but the bucket only holds 1,000: it can never fit, so no
    60 s wait before Shopify's error."""
    calls = [(ORDERS_Q, _success_with_cost(1500, 0)), (ORDERS_Q, _success_with_cost(1500, 0))]
    assert _paced(calls, clock=[0.0, 0.0, 0.0]) == []


def test_answers_without_cost_numbers_never_pause():
    """No cost info in the answers: nothing to pace on, carry on at once."""
    with mock.patch.object(shopify.requests, "post", side_effect=[_http(200), _http(200)]), \
         mock.patch.object(shopify.time, "sleep") as sleep:
        shopify.graphql_request(ORDERS_Q, {}, TEST_MERCHANT_ID)
        shopify.graphql_request(ORDERS_Q, {}, TEST_MERCHANT_ID)
    sleep.assert_not_called()


def test_other_graphql_errors_fail_at_once():
    """An error in our query (e.g. a misspelt field) comes back as HTTP 200 with
    an "errors" list. Retrying would not help, so it fails immediately."""
    bad = _ok({"errors": [{"message": "Field 'x' doesn't exist on type 'Order'"}]})
    with mock.patch.object(shopify.requests, "post", return_value=bad) as post, \
         mock.patch.object(shopify.time, "sleep") as sleep:
        with pytest.raises(shopify.ShopifyGraphQLError, match="doesn't exist"):
            shopify.graphql_request("query { x }", {}, TEST_MERCHANT_ID)
    assert post.call_count == 1
    sleep.assert_not_called()


# --- Transactions ------------------------------------------------------------
def test_failure_rolls_back_closes_and_reraises(capsys):
    """A failing page is rolled back, the connection closed, the error re-raised,
    and the log says how many pages were already committed."""
    conn = mock.MagicMock()
    with pytest.raises(RuntimeError, match="FK violation"):
        _run(_FakeShopify([[_order(60)]]), conn=conn,
             execute_side_effect=RuntimeError("FK violation"))
    conn.rollback.assert_called_once()
    # Only the timezone read was committed; the failing page was not.
    assert conn.commit.call_count == 1
    conn.close.assert_called_once()
    assert "FAILED for merchant 42 after 0 committed page(s)" in capsys.readouterr().out


def test_success_commits_and_closes_without_rollback(capsys):
    conn = mock.MagicMock()
    _run(_FakeShopify([[_order(70), _order(71)]]), conn=conn)
    # 1 after the timezone read + 1 for the page.
    assert conn.commit.call_count == 2
    conn.rollback.assert_not_called()
    conn.close.assert_called_once()
    assert "1 page(s), 2 orders" in capsys.readouterr().out


# --- Store settings check (currency and time zone) ---------------------------
# check_store_settings compares our dim_merchants copy with Shopify's shop
# settings at the start of every run. A fake cursor returns our copy.

class _SettingsCursor:
    """Cursor stand-in: SELECT returns `stored`; UPDATEs are recorded."""

    def __init__(self, stored):
        self.stored = stored
        self.updates = []
        self._last = None

    def execute(self, sql, params=None):
        self._last = sql
        if sql.lstrip().startswith("UPDATE"):
            self.updates.append(params)

    def fetchone(self):
        return self.stored


SETTINGS_DOMAIN = "dev.myshopify.com"


def _check_settings(stored, shop):
    """Run check_store_settings with our copy `stored` (currency, timezone) and
    Shopify answering `shop`. Both sides get SETTINGS_DOMAIN unless `shop`
    names its own myshopifyDomain."""
    cur = _SettingsCursor((SETTINGS_DOMAIN, *stored))
    shop = dict(shop)
    shop.setdefault("myshopifyDomain", SETTINGS_DOMAIN)
    fake = _FakeShopify([], shop=shop)
    with mock.patch.object(shopify.requests, "post", side_effect=fake):
        tz = shopify.check_store_settings(cur, TEST_MERCHANT_ID)
    return tz, cur.updates


def test_settings_unchanged_returns_timezone_and_updates_nothing():
    tz, updates = _check_settings(("EUR", "Europe/Athens"),
                                  {"currencyCode": "EUR", "ianaTimezone": "Europe/Athens"})
    assert tz == "Europe/Athens"
    assert updates == []


def test_settings_timezone_change_is_followed_and_saved(capsys):
    """The merchant moved the store to Berlin time: use it and update our copy."""
    tz, updates = _check_settings(("EUR", "Europe/Athens"),
                                  {"currencyCode": "EUR", "ianaTimezone": "Europe/Berlin"})
    assert tz == "Europe/Berlin"
    assert updates == [("Europe/Berlin", TEST_MERCHANT_ID)]
    assert "time zone changed" in capsys.readouterr().out


def test_settings_currency_change_stops_the_sync():
    """EUR store switched to USD: loading would mix USD orders with EUR ones."""
    with pytest.raises(RuntimeError, match="currency changed from EUR to USD"):
        _check_settings(("EUR", "Europe/Athens"),
                        {"currencyCode": "USD", "ianaTimezone": "Europe/Athens"})


@pytest.mark.parametrize("shop", [{}, {"currencyCode": "EUR"}, {"ianaTimezone": "Europe/Athens"}])
def test_settings_missing_values_stop_the_sync(shop):
    with pytest.raises(RuntimeError, match="no currency or time zone"):
        _check_settings(("EUR", "Europe/Athens"), shop)


def test_settings_unknown_merchant_stops_the_sync():
    fake = _FakeShopify([])
    with mock.patch.object(shopify.requests, "post", side_effect=fake), \
         pytest.raises(ValueError, match="not found in dim_merchants"):
        shopify.check_store_settings(_SettingsCursor(None), TEST_MERCHANT_ID)


def test_settings_asks_shopify_before_opening_a_db_transaction():
    """The SELECT starts a transaction; it must not stay open while we wait
    for Shopify. So the Shopify question comes first."""
    steps = []
    cur = _SettingsCursor(("sync-db-test.myshopify.com", "EUR", "Europe/Athens"))
    real_execute = cur.execute
    cur.execute = lambda sql, params=None: (steps.append("db"), real_execute(sql, params))
    fake = _FakeShopify([])

    def post(*args, **kwargs):
        steps.append("shopify")
        return fake(*args, **kwargs)

    with mock.patch.object(shopify.requests, "post", side_effect=post):
        shopify.check_store_settings(cur, TEST_MERCHANT_ID)
    assert steps == ["shopify", "db"]


@pytest.mark.parametrize("shop_domain", ["other-store.myshopify.com", None])
def test_settings_other_store_stops_before_anything_is_written(shop_domain):
    """SHOPIFY_STORE_DOMAIN points at another store than MERCHANT_ID's: stop,
    even though currency matches and only the time zone differs (which would
    otherwise be written to this merchant's row)."""
    shop = {"myshopifyDomain": shop_domain, "currencyCode": "EUR",
            "ianaTimezone": "Europe/Berlin"}
    cur = _SettingsCursor((SETTINGS_DOMAIN, "EUR", "Europe/Athens"))
    with mock.patch.object(shopify.requests, "post", side_effect=_FakeShopify([], shop=shop)):
        with pytest.raises(RuntimeError, match="SHOPIFY_STORE_DOMAIN"):
            shopify.check_store_settings(cur, TEST_MERCHANT_ID)
    assert cur.updates == []


def test_settings_domain_is_compared_ignoring_case():
    tz, _ = _check_settings(("EUR", "Europe/Athens"),
                            {"myshopifyDomain": SETTINGS_DOMAIN.upper(),
                             "currencyCode": "EUR", "ianaTimezone": "Europe/Athens"})
    assert tz == "Europe/Athens"


def test_settings_unknown_timezone_is_not_saved():
    """A zone name Python cannot load stops the run BEFORE it is written."""
    with pytest.raises(RuntimeError, match="unknown to Python"):
        _check_settings(("EUR", "Europe/Athens"),
                        {"currencyCode": "EUR", "ianaTimezone": "Mars/Olympus_Mons"})


# --- Where the buyer came from (customerJourneySummary) -----------------------

@pytest.mark.parametrize("url, expected", [
    ("https://shop.com/p/x?gclid=abc", "gclid"),
    ("https://shop.com/p/x?utm_source=tiktok&ttclid=E.1", "ttclid"),
    ("https://shop.com/?fbclid=IwAR0", "fbclid"),
    ("https://shop.com/?wbraid=1", "wbraid"),
    # gclid wins over fbclid (checked in AD_CLICK_PARAMS order).
    ("https://shop.com/?fbclid=1&gclid=2", "gclid"),
    # No click id, an empty one, or no URL at all.
    ("https://shop.com/p/x?utm_source=google", None),
    ("https://shop.com/?gclid=", None),
    (None, None),
    # Malformed URL: no click id, and above all no crash of the whole sync.
    ("https://[shop.com/?gclid=1", None),
])
def test_ad_click_id_finds_the_parameter_name(url, expected):
    assert shopify.ad_click_id(url) == expected


def test_first_and_last_visit_land_in_their_columns():
    """Raw visit values are stored; the channel is worked out in the view."""
    journey = _journey(
        first=_visit("Google", "https://shop.com/?gclid=abc",
                     {"source": "google", "medium": "cpc", "campaign": "brand"}),
        last=_visit("Facebook", "https://shop.com/p/x?fbclid=1",
                    {"source": "facebook", "medium": "paid", "campaign": "bf-sale"}),
    )
    [row] = _run_sync([_order(70, customerJourneySummary=journey)])
    assert row[COL_FIRST_VISIT] == ("Google", "google", "cpc", "brand", "gclid")
    assert row[COL_LAST_VISIT] == ("Facebook", "facebook", "paid", "bf-sale", "fbclid")
    assert row[COL_ATTRIBUTION_READY] is True


def test_order_without_journey_has_no_visit_data():
    """POS, draft and API orders have no online visit: all 11 columns NULL."""
    [row] = _run_sync([_order(71, customerJourneySummary=None)])
    assert row[11:] == (None,) * 11


def test_journey_not_ready_yet_is_flagged():
    """ready False: stored as False so the view can count it as Unknown;
    a later sync (the order is still in the 7-day window) fills it in."""
    [row] = _run_sync([_order(72, customerJourneySummary=_journey(ready=False))])
    assert row[COL_FIRST_VISIT] == (None,) * 5
    assert row[COL_ATTRIBUTION_READY] is False


def test_visit_without_utm_tags_keeps_shopify_source():
    """A direct visit has no UTM tags and no click id, only Shopify's label."""
    [row] = _run_sync([_order(73, customerJourneySummary=_journey(last=_visit("direct")))])
    assert row[COL_LAST_VISIT] == ("direct", None, None, None, None)


def test_long_or_blank_utm_values_are_cut_or_dropped():
    """UTM tags are free text: cut to 255 characters, blanks become NULL."""
    journey = _journey(last=_visit("Google", None,
                                   {"source": "  ", "medium": "cpc", "campaign": "x" * 300}))
    [row] = _run_sync([_order(74, customerJourneySummary=journey)])
    source, utm_source, medium, campaign, click = row[COL_LAST_VISIT]
    assert utm_source is None
    assert len(campaign) == shopify.VISIT_TEXT_MAX
    assert click is None


def test_visit_data_is_replaced_only_by_ready_data():
    """A re-fetched order must not wipe visit data we have with a 'not ready'
    or empty answer, and the 11 columns must come from ONE answer."""
    queries = _run(_FakeShopify([[_order(75)]]))["_queries"]
    order_query = next(q for q in queries if "INSERT INTO fact_orders" in q)
    update_part = " ".join(order_query.split("DO UPDATE SET")[1].split())
    take_new = ("CASE WHEN EXCLUDED.attribution_ready IS TRUE OR "
                "fact_orders.attribution_ready IS NOT TRUE THEN EXCLUDED.{0} "
                "ELSE fact_orders.{0} END")
    for column in ("first_visit_source", "first_visit_ad_click", "last_visit_utm_source",
                   "last_visit_utm_campaign", "attribution_ready"):
        assert f"{column} = " + take_new.format(column) in update_part


def test_orders_query_asks_for_the_journey():
    assert "customerJourneySummary" in shopify.ORDERS_QUERY
    for field in ("ready", "firstVisit", "lastVisit", "landingPage", "utmParameters"):
        assert field in shopify.ORDERS_QUERY


# --- Access token (client credentials) ----------------------------------------

def _token_answer(token="tok-1", scope="read_orders,read_customers,read_reports",
                  expires_in=86399, status=200):
    response = mock.Mock(status_code=status)
    response.json.return_value = {"access_token": token, "scope": scope, "expires_in": expires_in}
    return response


@pytest.fixture
def client_credentials():
    """Client-credentials mode: no fixed token, an id + secret, empty cache."""
    with mock.patch.object(shopify, "STATIC_ACCESS_TOKEN", None), \
         mock.patch.object(shopify, "CLIENT_ID", "id-123"), \
         mock.patch.object(shopify, "CLIENT_SECRET", "secret-xyz"), \
         mock.patch.object(shopify, "SHOPIFY_DOMAIN", "dev.myshopify.com"), \
         mock.patch.object(shopify, "TOKEN_URL", "https://dev.myshopify.com/admin/oauth/access_token"), \
         mock.patch.dict(shopify._token_cache, {"token": None, "renew_at": 0.0}):
        yield


def test_fixed_token_is_used_without_a_token_request():
    with mock.patch.object(shopify.requests, "post") as post:
        assert shopify.access_token() == "test-token"
    post.assert_not_called()


def test_token_request_sends_the_credentials_as_a_form(client_credentials):
    with mock.patch.object(shopify.requests, "post", return_value=_token_answer()) as post:
        assert shopify.access_token() == "tok-1"
    url = post.call_args.args[0]
    form = post.call_args.kwargs["data"]
    assert url == "https://dev.myshopify.com/admin/oauth/access_token"
    assert form == {"grant_type": "client_credentials",
                    "client_id": "id-123", "client_secret": "secret-xyz"}
    assert "scope" not in form          # Shopify ignores it; we never send it


def test_token_is_cached_until_shortly_before_it_expires(client_credentials):
    """Fetched at t=0, valid 86399 s: reused at t=1 h, renewed 10 min early."""
    answers = [_token_answer("tok-1"), _token_answer("tok-2")]
    with mock.patch.object(shopify.requests, "post", side_effect=answers) as post, \
         mock.patch.object(shopify.time, "monotonic") as clock:
        clock.return_value = 0.0
        assert shopify.access_token() == "tok-1"
        clock.return_value = 3600.0
        assert shopify.access_token() == "tok-1"          # cached, no new request
        assert post.call_count == 1
        clock.return_value = 86399 - shopify.TOKEN_REFRESH_MARGIN_SECONDS + 1
        assert shopify.access_token() == "tok-2"          # renewed before expiry
        assert post.call_count == 2


def test_failed_token_request_names_the_cause_not_the_secret(client_credentials):
    with mock.patch.object(shopify.requests, "post", return_value=_token_answer(status=401)):
        with pytest.raises(RuntimeError) as err:
            shopify.access_token()
    assert "HTTP 401" in str(err.value)
    assert "secret-xyz" not in str(err.value) and "id-123" not in str(err.value)


def test_token_request_retries_a_temporary_error(client_credentials):
    """One 503 from Shopify, then the token: the sync goes on after a short wait."""
    answers = [_token_answer(status=503), _token_answer("tok-ok")]
    with mock.patch.object(shopify.requests, "post", side_effect=answers) as post, \
         mock.patch.object(shopify.time, "sleep") as sleep:
        assert shopify.access_token() == "tok-ok"
    assert post.call_count == 2
    sleep.assert_called_once()


def test_token_request_does_not_retry_wrong_credentials(client_credentials):
    """401 = wrong id/secret: trying again cannot help, so stop at once."""
    with mock.patch.object(shopify.requests, "post",
                           return_value=_token_answer(status=401)) as post, \
         mock.patch.object(shopify.time, "sleep") as sleep:
        with pytest.raises(RuntimeError, match="HTTP 401"):
            shopify.access_token()
    assert post.call_count == 1
    sleep.assert_not_called()


def test_token_request_gives_up_after_max_attempts(client_credentials):
    """Shopify answers 503 every time: stop after MAX_ATTEMPTS with the status."""
    with mock.patch.object(shopify.requests, "post",
                           return_value=_token_answer(status=503)) as post, \
         mock.patch.object(shopify.time, "sleep"):
        with pytest.raises(RuntimeError, match="HTTP 503") as err:
            shopify.access_token()
    assert post.call_count == shopify.MAX_ATTEMPTS
    assert "dev.myshopify.com" in str(err.value)          # names the store


def test_token_request_retries_a_network_error(client_credentials):
    answers = [shopify.requests.ConnectionError("down"), _token_answer("tok-ok")]
    with mock.patch.object(shopify.requests, "post", side_effect=answers), \
         mock.patch.object(shopify.time, "sleep"):
        assert shopify.access_token() == "tok-ok"


def test_token_network_failure_is_retried_once_not_five_times_five(client_credentials):
    """Network down: access_token() tries MAX_ATTEMPTS times and gives up.
    graphql_request must not retry that again (5 x 5 = 25 token requests)."""
    with mock.patch.object(shopify.requests, "post",
                           side_effect=shopify.requests.ConnectionError("down")) as post, \
         mock.patch.object(shopify.time, "sleep"):
        with pytest.raises(shopify.requests.ConnectionError):
            shopify.graphql_request("query { shop { id } }", {}, TEST_MERCHANT_ID)
    assert post.call_count == shopify.MAX_ATTEMPTS


@pytest.mark.parametrize("answer", [
    {"scope": "read_orders,read_customers", "expires_in": 86399},            # no token
    {"access_token": "tok", "scope": "read_orders,read_customers"},           # no lifetime
    {"access_token": "tok", "scope": "read_orders,read_customers", "expires_in": 0},
])
def test_unusable_token_answer_fails_clearly(client_credentials, answer):
    response = mock.Mock(status_code=200)
    response.json.return_value = answer
    with mock.patch.object(shopify.requests, "post", return_value=response):
        with pytest.raises(RuntimeError, match="dev.myshopify.com") as err:
            shopify.access_token()
    assert "tok" not in str(err.value).replace("token", "")   # the token is never shown


def test_token_answer_that_is_not_json_fails_clearly(client_credentials):
    response = mock.Mock(status_code=200)
    response.json.side_effect = ValueError("not json")
    with mock.patch.object(shopify.requests, "post", return_value=response):
        with pytest.raises(RuntimeError, match="not usable"):
            shopify.access_token()


def test_missing_credentials_fail_with_a_clear_message(client_credentials):
    with mock.patch.object(shopify, "CLIENT_SECRET", None), \
         mock.patch.object(shopify.requests, "post") as post:
        with pytest.raises(ValueError, match="SHOPIFY_CLIENT_SECRET"):
            shopify.access_token()
    post.assert_not_called()


def test_missing_scope_is_warned_about(client_credentials, capsys):
    with mock.patch.object(shopify.requests, "post",
                           return_value=_token_answer(scope="read_orders")):
        shopify.access_token()
    out = capsys.readouterr().out
    assert "WARNING" in out and "read_customers" in out
    assert "tok-1" not in out                             # the token is never printed


def test_graphql_request_sends_the_fetched_token(client_credentials):
    calls = []

    def fake_post(url, headers=None, json=None, data=None, timeout=None):
        calls.append((url, headers))
        if url.endswith("/oauth/access_token"):
            return _token_answer("tok-9")
        return _ok({"data": {"shop": {"name": "x"}}})

    with mock.patch.object(shopify.requests, "post", side_effect=fake_post):
        shopify.graphql_request("query { shop { name } }", {}, TEST_MERCHANT_ID)
    graphql_headers = [h for (u, h) in calls if u.endswith("graphql.json")][0]
    assert graphql_headers["X-Shopify-Access-Token"] == "tok-9"
