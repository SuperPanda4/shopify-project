"""Metric-math tests: prove that view_daily_summary, view_customer_metrics and
view_channel_summary compute OUR OWN formulas (written down for merchants in
docs/metrics-for-merchants.md and in each view's header).

Why this file exists:
  The ETL tests (test_extract_shopify.py) check that the right ROWS are
  loaded. Nothing checked that the VIEWS turn those rows into the right
  NUMBERS. A wrong JOIN, a missing status filter or a sum() over unknown costs
  would still load fine and pass every other test, but show merchants wrong
  figures. Here we insert a small, made-up store whose correct answers were
  worked out BY HAND from those formulas, read the views, and compare. If a
  view's SQL stops following the formulas, a test here fails.

What it does NOT prove: that our formulas match Shopify's own reports. That
is a separate check on a dev store (docs/todo.md "Compare our numbers with
Shopify's own reports").

Where it runs (TEST database only, rules.md section 1):
  * Needs TEST_DATABASE_URL (from .env locally). Without it every test is
    SKIPPED, so the offline CI job (no database on purpose) still passes.
  * Refuses to run if TEST_DATABASE_URL equals PROD_DATABASE_URL.
  * Everything happens inside ONE transaction that is ROLLED BACK at the end:
    nothing is committed, the test DB keeps exactly the rows it had.
  * The views are loaded FROM THE FILES in sql/repeatable/ inside that
    transaction, so the test checks the SQL on disk, even if you forgot to run
    scripts/migrate.py after editing a view. The rollback puts the test DB's
    own views back. While the test runs (a few seconds), other readers of
    those views on the test DB wait (DROP VIEW holds a lock until rollback).
  * Uses merchant ids 990001 / 990002, which no seed or real store uses; the
    setup stops if they already exist.

Schema dependencies (sql/tables.sql, sql/repeatable/R__*.sql):
  dim_merchants, dim_customers, fact_orders, fact_refunds,
  fact_ad_spend_daily, view_daily_summary, view_customer_metrics,
  view_channel_summary (fact_orders.last_visit_* columns).

The made-up store (merchant A = 990001, shop currency EUR):

  10 Jan 2026
    O1  Anna   paid->partially_refunded  gross 100, discount 10, cogs 30,
               shipping charged 5 / cost 4, fee 3.20
    O2  guest  paid                      gross 50,  cogs 20,
               shipping charged 5 / cost 4, fee 1.75
    O3  Ben    pending                   gross 999  (took no money: ignored)
    ads Meta 40 EUR + Google 20 EUR + TikTok 15 USD (USD is not the shop's
        currency, so it is listed apart and NOT counted)
  5 Mar 2026
    refund of 30 on O1 (no orders that day)
  6 Mar 2026
    O4  Anna   paid  gross 40, product cost UNKNOWN (NULL), shipping 0 / 0
    O5  Ben    paid  gross 60, cogs 18, shipping charged 3 / cost 3
    ads Meta 100 EUR
  7 Mar 2026  (channel day: each order's LAST visit decides its channel)
    O6  Cleo   paid  gross 80   via a Google ad click (gclid)         -> Google
    O7  guest  paid  gross 50   tagged Meta ad (utm facebook / paid_social),
                                refunded 10 the same day              -> Meta
    O8  guest  paid  gross 30   only fbclid (could be an unpaid post) -> Other
    O9  guest  paid  gross 20   direct visit                          -> Other
    O10 guest  paid  gross 10   gclid, but visit data not ready yet   -> Unknown
    O11 guest  paid  gross 15   utm facebook / "unpaid" (organic post) -> Other
    O12 guest  paid  gross 5    utm google / "prepaid" (not an ad)    -> Other
    ads Google 40 EUR (1,000 views, 20 clicks, claims 3 sales worth 150)
        Meta   25 EUR (2,000 views, 50 clicks, claims 2 sales worth 120)
        TikTok 10 USD (500 views, 5 clicks, claims 1 sale worth 40 USD):
               not the shop's currency, so listed apart
  O1-O5 have no visit data, so they count as Unknown.

  Merchant B (990002, USD) reuses the SAME order id 1 and customer id 1 on
  the same days, with much bigger amounts, to prove it never leaks into A.

Run:  python -m pytest tests/test_metric_views.py -v
"""
import os
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

try:  # psycopg2 / dotenv are project requirements; guard keeps a clear skip
    import psycopg2
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    psycopg2 = None

if psycopg2 is not None:
    load_dotenv()

TEST_DB_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    psycopg2 is None or not TEST_DB_URL,
    reason="TEST_DATABASE_URL not set: metric-math tests need the test database",
)

# Tenant ids reserved for this test (not used by the seed or any real store).
A = 990001
B = 990002

D_JAN10 = date(2026, 1, 10)
D_MAR05 = date(2026, 3, 5)
D_MAR06 = date(2026, 3, 6)
D_MAR07 = date(2026, 3, 7)


def _ts(d: date) -> datetime:
    """A timestamp at noon UTC on day d (the view reads only order_date /
    refund_date; the timestamp just has to be present and in order)."""
    return datetime(d.year, d.month, d.day, 12, 0, tzinfo=timezone.utc)


REPEATABLE_DIR = os.path.join(os.path.dirname(__file__), "..", "sql", "repeatable")


def _load_views_from_files(cur) -> None:
    """Run every sql/repeatable/R__*.sql inside the test's transaction (same
    order as scripts/migrate.py), so the test checks the files on disk."""
    for name in sorted(os.listdir(REPEATABLE_DIR)):
        if name.startswith("R__") and name.endswith(".sql"):
            with open(os.path.join(REPEATABLE_DIR, name), encoding="utf-8") as f:
                cur.execute(f.read())


def _insert_store(cur) -> None:
    """Insert the made-up store described in the module docstring."""
    # Merchants. B uses USD so its USD ad spend DOES count for B.
    cur.executemany(
        "INSERT INTO dim_merchants (merchant_id, store_name, myshopify_domain, currency, timezone)"
        " VALUES (%s, %s, %s, %s, %s)",
        [
            (A, "Metric test A", "metric-test-a.myshopify.com", "EUR", "Europe/Athens"),
            (B, "Metric test B", "metric-test-b.myshopify.com", "USD", "America/New_York"),
        ],
    )
    # Customers: Anna = 1, Ben = 2 for A; customer 1 also exists for B.
    cur.executemany(
        "INSERT INTO dim_customers (merchant_id, customer_id, created_at) VALUES (%s, %s, %s)",
        [(A, 1, _ts(D_JAN10)), (A, 2, _ts(D_JAN10)), (A, 3, _ts(D_MAR07)),
         (B, 1, _ts(D_JAN10))],
    )
    # Orders: (merchant, order_id, customer, day, status, gross, discount,
    #          shipping_collected, shipping_cost, cogs_total, gateway_fee_est)
    orders = [
        (A, 1, 1,    D_JAN10, "partially_refunded", "100", "10", "5", "4", "30", "3.20"),
        (A, 2, None, D_JAN10, "paid",               "50",  "0",  "5", "4", "20", "1.75"),
        (A, 3, 2,    D_JAN10, "pending",            "999", "0",  "0", "0", "0",  "0"),
        (A, 4, 1,    D_MAR06, "paid",               "40",  "0",  "0", "0", None, "0"),
        (A, 5, 2,    D_MAR06, "paid",               "60",  "0",  "3", "3", "18", "0"),
        # Channel day (7 Mar): costs known, so only the channels matter.
        (A, 6, 3,    D_MAR07, "paid",               "80",  "0",  "0", "0", "20", "0"),
        (A, 7, None, D_MAR07, "partially_refunded", "50",  "0",  "0", "0", "10", "0"),
        (A, 8, None, D_MAR07, "paid",               "30",  "0",  "0", "0", "5",  "0"),
        (A, 9, None, D_MAR07, "paid",               "20",  "0",  "0", "0", "5",  "0"),
        (A, 10, None, D_MAR07, "paid",              "10",  "0",  "0", "0", "2",  "0"),
        (A, 11, None, D_MAR07, "paid",              "15",  "0",  "0", "0", "3",  "0"),
        (A, 12, None, D_MAR07, "paid",              "5",   "0",  "0", "0", "1",  "0"),
        # Merchant B: same ids, different tenant, big numbers.
        (B, 1, 1,    D_JAN10, "partially_refunded", "1000", "0", "0", "0", "100", "0"),
    ]
    cur.executemany(
        "INSERT INTO fact_orders (merchant_id, order_id, customer_id, order_timestamp, order_date,"
        " financial_status, gross_sales, discount_amount, shipping_collected, shipping_cost,"
        " cogs_total, gateway_fee_est)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        [(m, o, c, _ts(d), d, s, *money) for (m, o, c, d, s, *money) in orders],
    )
    # Refunds, dated on the day the money went back.
    cur.executemany(
        "INSERT INTO fact_refunds (merchant_id, refund_id, order_id, refund_timestamp,"
        " refund_date, refund_amount) VALUES (%s, %s, %s, %s, %s, %s)",
        [(A, 1, 1, _ts(D_MAR05), D_MAR05, "30"), (A, 2, 7, _ts(D_MAR07), D_MAR07, "10"),
         (B, 1, 1, _ts(D_MAR05), D_MAR05, "500")],
    )
    # Last visit of the channel-day orders:
    # (order_id, source, utm_source, utm_medium, ad_click, ready)
    visits = [
        (6,  "Google",   None,       None,          "gclid",  True),
        (7,  "Facebook", "facebook", "paid_social", "fbclid", True),
        (8,  "Facebook", None,       None,          "fbclid", True),
        (9,  "direct",   None,       None,          None,     True),
        # Not ready yet, but already carrying a Google click: must stay
        # Unknown, because Shopify hasn't finished this order's visit data.
        (10, "Google",   None,       None,          "gclid",  False),
        # "unpaid" ends with "paid" but is NOT a paid medium.
        (11, "Facebook", "facebook", "unpaid",      None,     True),
        # "prepaid" ends with "paid" too, and is not an ad either.
        (12, "Google",   "google",   "prepaid",     None,     True),
    ]
    cur.executemany(
        "UPDATE fact_orders SET last_visit_source = %s, last_visit_utm_source = %s,"
        " last_visit_utm_medium = %s, last_visit_ad_click = %s, attribution_ready = %s"
        " WHERE merchant_id = %s AND order_id = %s",
        [(src, us, um, click, ready, A, oid) for (oid, src, us, um, click, ready) in visits],
    )
    # Ad spend. spend_id follows <merchant>_<channel>_<date>_<campaign>.
    spend = [
        (A, "Meta",   D_JAN10, "c1", "40",  "EUR"),
        (A, "Google", D_JAN10, "c2", "20",  "EUR"),
        (A, "TikTok", D_JAN10, "c3", "15",  "USD"),
        (A, "Meta",   D_MAR06, "c1", "100", "EUR"),
        (B, "Meta",   D_JAN10, "c9", "500", "USD"),
    ]
    # Platform figures: (impressions, clicks, claimed sales, claimed revenue).
    # Rows without them get zeros.
    platform = {
        (A, "Google", D_MAR07): (1000, 20, 3, "150"),
        (A, "Meta",   D_MAR07): (2000, 50, 2, "120"),
        (A, "TikTok", D_MAR07): (500,  5,  1, "40"),
    }
    spend += [(A, "Google", D_MAR07, "c2", "40", "EUR"),
              (A, "Meta",   D_MAR07, "c1", "25", "EUR"),
              (A, "TikTok", D_MAR07, "c3", "10", "USD")]
    cur.executemany(
        "INSERT INTO fact_ad_spend_daily (spend_id, merchant_id, spend_date, channel,"
        " campaign_id, campaign_name, ad_spend, currency, impressions, clicks,"
        " meta_reported_conv, meta_reported_rev)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        [(f"{m}_{ch}_{d}_{c}", m, d, ch, c, c, amt, cur_,
          *platform.get((m, ch, d), (0, 0, 0, "0")))
         for (m, ch, d, c, amt, cur_) in spend],
    )


@pytest.fixture(scope="module")
def cur():
    """A cursor on the TEST database with the made-up store inserted.
    Nothing is ever committed: the transaction is rolled back afterwards."""
    prod = os.getenv("PROD_DATABASE_URL")
    if prod and prod == TEST_DB_URL:
        pytest.fail("TEST_DATABASE_URL equals PROD_DATABASE_URL: refusing to run.")
    conn = psycopg2.connect(TEST_DB_URL)
    try:
        c = conn.cursor()
        c.execute("SELECT count(*) FROM dim_merchants WHERE merchant_id IN (%s, %s)", (A, B))
        if c.fetchone()[0]:
            pytest.fail(f"merchant ids {A}/{B} already exist on the test DB; pick other ids.")
        _load_views_from_files(c)
        _insert_store(c)
        yield c
    finally:
        conn.rollback()   # undo every insert above
        conn.close()


def _day(cur, merchant_id: int, d: date) -> dict:
    """One view_daily_summary row as {column: value}, tenant-filtered."""
    cur.execute(
        "SELECT * FROM view_daily_summary WHERE merchant_id = %s AND report_date = %s",
        (merchant_id, d),
    )
    rows = cur.fetchall()
    assert len(rows) == 1, f"expected one row for {merchant_id} on {d}, got {len(rows)}"
    return dict(zip([col.name for col in cur.description], rows[0]))


def _customer(cur, merchant_id: int, customer_id: int) -> dict:
    """One view_customer_metrics row as {column: value}, tenant-filtered."""
    cur.execute(
        "SELECT * FROM view_customer_metrics WHERE merchant_id = %s AND customer_id = %s",
        (merchant_id, customer_id),
    )
    rows = cur.fetchall()
    assert len(rows) == 1
    return dict(zip([col.name for col in cur.description], rows[0]))


# --- view_daily_summary -------------------------------------------------------

def test_full_day_every_number(cur):
    """10 Jan: two counted orders with all costs known.
    Net sales   = (100 - 10) + 50                     = 140
                  (the 30 refund is NOT here: it belongs to 5 Mar)
    Ad spend    = 40 + 20 EUR (the 15 USD is left out) = 60
    COGS        = 30 + 20                              = 50
    Shipping    = (5 - 4) + (5 - 4)                    = +2
    Fees        = 3.20 + 1.75                          = 4.95
    Margin      = 140 - 50 - 60 + 2 - 4.95             = 27.05
    MER         = 140 / 60                             = 2.33
    CAC         = 60 / 1 new customer (Anna)           = 60.00"""
    row = _day(cur, A, D_JAN10)
    assert row["total_orders"] == 2              # the pending order O3 is ignored
    assert row["new_customers"] == 1             # Anna; the guest is not "new"
    assert row["guest_orders"] == 1
    assert row["net_sales"] == Decimal("140.00")
    assert row["total_refunds"] == Decimal("0.00")
    assert row["ad_spend"] == Decimal("60.00")
    assert row["foreign_ad_spend"] == {"USD": 15}
    assert row["total_cogs"] == Decimal("50.00")
    assert row["orders_with_product_cost"] == 2
    assert row["orders_with_shipping_cost"] == 2
    assert row["contribution_margin"] == Decimal("27.05")
    assert row["blended_mer"] == Decimal("2.33")
    assert row["blended_cac"] == Decimal("60.00")


def test_refund_counts_on_refund_day_not_order_day(cur):
    """5 Mar: only the 30 refund of the January order. March goes down by 30;
    January (test above) keeps its 140. No ads, no new customers -> MER and
    CAC are blank, not 0 or a division error."""
    row = _day(cur, A, D_MAR05)
    assert row["total_orders"] == 0
    assert row["net_sales"] == Decimal("-30.00")
    assert row["total_refunds"] == Decimal("30.00")
    assert row["blended_mer"] is None
    assert row["blended_cac"] is None
    # No orders that day = no costs to be unknown, so the margin is shown.
    assert row["total_cogs"] == Decimal("0.00")
    assert row["contribution_margin"] == Decimal("-30.00")


def test_unknown_product_cost_blanks_the_margin(cur):
    """6 Mar: O4 has no product cost. sum() would quietly use only O5's 18 and
    show a margin as if O4 cost nothing. The view must leave it blank and say
    how many orders have a cost (1 of 2)."""
    row = _day(cur, A, D_MAR06)
    assert row["total_orders"] == 2
    assert row["orders_with_product_cost"] == 1
    assert row["orders_with_shipping_cost"] == 2
    assert row["total_cogs"] is None
    assert row["contribution_margin"] is None
    # Numbers that need no cost are still there: net 40 + 60, ads 100.
    assert row["net_sales"] == Decimal("100.00")
    assert row["blended_mer"] == Decimal("1.00")


def test_returning_customer_is_not_new_again(cur):
    """6 Mar: Anna's second order does not count as new; Ben's first PAID
    order does (his pending January order took no money, so it is not his
    first). CAC = 100 / 1 = 100."""
    row = _day(cur, A, D_MAR06)
    assert row["new_customers"] == 1
    assert row["blended_cac"] == Decimal("100.00")


def test_other_merchant_never_changes_these_numbers(cur):
    """Merchant B uses the same order id, customer id and days. Its own row
    shows only its own figures, and A's figures above already proved B's
    1000 sale / 500 refund / 500 spend are not mixed into A."""
    row = _day(cur, B, D_JAN10)
    assert row["total_orders"] == 1
    assert row["net_sales"] == Decimal("1000.00")
    assert row["ad_spend"] == Decimal("500.00")      # USD is B's shop currency
    assert row["foreign_ad_spend"] is None
    assert _day(cur, B, D_MAR05)["net_sales"] == Decimal("-500.00")
    cur.execute("SELECT count(*) FROM view_daily_summary WHERE merchant_id = %s", (A,))
    assert cur.fetchone()[0] == 4                     # A has exactly its 4 days


# --- view_customer_metrics ----------------------------------------------------

def test_customer_lifetime_spend(cur):
    """Anna: (100 - 10) + 40 - 30 refunded = 100 over 2 orders.
    Ben: only his paid 60 (the pending 999 is ignored)."""
    anna = _customer(cur, A, 1)
    assert anna["total_orders_count"] == 2
    assert anna["total_spend"] == Decimal("100.00")
    assert anna["total_refunds"] == Decimal("30.00")
    assert anna["first_order_date"] == D_JAN10
    assert anna["last_order_date"] == D_MAR06

    ben = _customer(cur, A, 2)
    assert ben["total_orders_count"] == 1
    assert ben["total_spend"] == Decimal("60.00")
    assert ben["first_order_date"] == D_MAR06

    # Merchant B's customer 1 is a different person with B's numbers only.
    other = _customer(cur, B, 1)
    assert other["total_spend"] == Decimal("500.00")


# --- view_channel_summary -----------------------------------------------------

def _channels(cur, merchant_id: int, d: date) -> dict:
    """{channel: row as {column: value}} of view_channel_summary for one day."""
    cur.execute(
        "SELECT * FROM view_channel_summary WHERE merchant_id = %s AND report_date = %s",
        (merchant_id, d),
    )
    names = [col.name for col in cur.description]
    return {row[names.index("channel")]: dict(zip(names, row)) for row in cur.fetchall()}


def test_each_order_lands_in_its_channel(cur):
    """7 Mar: gclid -> Google; tagged paid Facebook -> Meta; fbclid alone,
    "unpaid" and direct -> Other (not proof of an ad); not ready -> Unknown."""
    ch = _channels(cur, A, D_MAR07)
    assert set(ch) == {"Google", "Meta", "TikTok", "Other", "Unknown"}
    assert ch["Google"]["orders"] == 1
    assert ch["Meta"]["orders"] == 1
    assert ch["Other"]["orders"] == 4
    assert ch["Unknown"]["orders"] == 1
    assert ch["TikTok"]["orders"] == 0          # spend but no order proven


def test_google_row_every_number(cur):
    """Google: spend 40, 1,000 views, 20 clicks, claims 3 sales worth 150.
    CTR 20 / 1000 = 0.02; CPC 40 / 20 = 2.00; platform ROAS 150 / 40 = 3.75.
    Shopify: Cleo's 80 order, her first -> cost per order 40, CAC 40,
    ROAS 80 / 40 = 2.00."""
    g = _channels(cur, A, D_MAR07)["Google"]
    assert g["ad_spend"] == Decimal("40.00")
    assert (g["impressions"], g["clicks"]) == (1000, 20)
    assert g["ctr"] == Decimal("0.0200")
    assert g["cpc"] == Decimal("2.00")
    assert g["platform_conversions"] == 3
    assert g["platform_revenue"] == Decimal("150.00")
    assert g["platform_roas"] == Decimal("3.75")
    assert g["new_customers"] == 1
    assert g["net_sales"] == Decimal("80.00")
    assert g["cost_per_order"] == Decimal("40.00")
    assert g["cac"] == Decimal("40.00")
    assert g["roas"] == Decimal("2.00")


def test_meta_refund_and_guest(cur):
    """Meta: a 50 guest order refunded 10 the same day -> net 40. Spend 25.
    The guest is not a new customer, so CAC is blank (not 0 or infinite).
    ROAS 40 / 25 = 1.60; platform claims 120 -> platform ROAS 4.80."""
    m = _channels(cur, A, D_MAR07)["Meta"]
    assert m["net_sales"] == Decimal("40.00")
    assert m["refunds"] == Decimal("10.00")
    assert m["new_customers"] == 0
    assert m["cac"] is None
    assert m["roas"] == Decimal("1.60")
    assert m["platform_roas"] == Decimal("4.80")
    assert m["ctr"] == Decimal("0.0250")
    assert m["cpc"] == Decimal("0.50")


def test_foreign_currency_spend_gives_no_money_ratios(cur):
    """TikTok's 10 USD can't be compared with EUR sales: it is listed apart,
    and CPC / ROAS are blank rather than a fake 0.00. The 40 USD revenue
    TikTok claims is listed apart too, and platform_revenue is blank (not 0).
    Clicks, views and the claimed sale count have no currency, so they show."""
    t = _channels(cur, A, D_MAR07)["TikTok"]
    assert t["ad_spend"] == Decimal("0.00")
    assert t["foreign_ad_spend"] == {"USD": 10}
    assert (t["impressions"], t["clicks"], t["platform_conversions"]) == (500, 5, 1)
    assert t["ctr"] == Decimal("0.0100")
    assert t["cpc"] is None
    assert t["platform_roas"] is None
    assert t["platform_revenue"] is None              # nothing claimed in EUR
    assert t["foreign_platform_revenue"] == {"USD": 40}


def test_channels_without_ads_have_no_cost_ratios(cur):
    """Other / Unknown have orders but no spend: cost per order and CAC are
    blank, not 0.00 (0.00 would read as 'free customers')."""
    ch = _channels(cur, A, D_MAR07)
    for name in ("Other", "Unknown"):
        assert ch[name]["ad_spend"] == Decimal("0.00")
        assert ch[name]["cost_per_order"] is None
        assert ch[name]["roas"] is None
        assert ch[name]["platform_revenue"] is None     # no platform row at all
    assert ch["Other"]["net_sales"] == Decimal("70.00")     # 30 + 20 + 15 + 5
    assert ch["Unknown"]["net_sales"] == Decimal("10.00")


def test_orders_without_visit_data_count_as_unknown(cur):
    """O1/O2 (10 Jan) have no visit data: Unknown, even on a day with ads."""
    ch = _channels(cur, A, D_JAN10)
    assert ch["Unknown"]["orders"] == 2
    assert ch["Meta"]["orders"] == 0 and ch["Meta"]["ad_spend"] == Decimal("40.00")


def test_tagging_health_counts_orders_with_utm_tags(cur):
    """7 Mar: UTM tags on O7 (Meta), O11 and O12 (Other, not paid media);
    O6 has only a gclid (no UTM), O8/O9 none, O10 not ready -> not counted.
    Share = tagged orders / orders of that channel; blank with no orders."""
    ch = _channels(cur, A, D_MAR07)
    expected = {               # channel: (orders_with_utm, tagged_share)
        "Meta":    (1, Decimal("1.0000")),
        "Other":   (2, Decimal("0.5000")),     # 2 of 4
        "Google":  (0, Decimal("0.0000")),
        "Unknown": (0, Decimal("0.0000")),
        "TikTok":  (0, None),                  # ad spend, but no orders
    }
    for name, (tagged, share) in expected.items():
        assert (ch[name]["orders_with_utm"], ch[name]["tagged_share"]) == (tagged, share), name
    # Days without visit data: nothing tagged.
    assert all(r["orders_with_utm"] == 0 for r in _channels(cur, A, D_JAN10).values())


@pytest.mark.parametrize("d", [D_JAN10, D_MAR05, D_MAR06, D_MAR07])
def test_channels_add_up_to_the_daily_totals(cur, d):
    """Each order is in exactly ONE channel, so the channels must add up to
    view_daily_summary: orders, net sales, new customers and ad spend."""
    rows = _channels(cur, A, d).values()
    day = _day(cur, A, d)
    assert sum(r["orders"] for r in rows) == day["total_orders"]
    assert sum(r["net_sales"] for r in rows) == day["net_sales"]
    assert sum(r["new_customers"] for r in rows) == day["new_customers"]
    assert sum(r["ad_spend"] for r in rows) == day["ad_spend"]
