"""Compare our daily numbers with Shopify's own sales report, day by day.

Why: our core promise is exact numbers. After any change to the sync or the
report views, this proves (or disproves) that what we show still matches
what Shopify itself reports for the same store and days.

What it does (read-only, writes nothing anywhere):
  1. Asks Shopify for its daily sales report with ShopifyQL
     (`FROM sales SHOW orders, gross_sales, discounts, returns, net_sales
     GROUP BY day`). Needs the app's `read_reports` permission. Shopify
     groups days in the store's own time zone, as we do.
  2. Reads the same days from our database: `view_daily_summary` (orders,
     net sales, refunds) and `fact_orders` (gross sales, discounts).
  3. Prints both side by side per day, with one verdict per number:
       OK         same value
       EXPLAINED  differs only by orders that have not taken money yet
                  (unpaid / pending). Shopify counts a sale when the order
                  is PLACED; we count it once it is PAID (a monthly report
                  of real earnings cannot include money not received).
       DIFF       anything else: investigate before trusting the numbers.

Known reasons for a DIFF that is not a bug:
  * Shopify's reports can lag behind (minutes to hours), above all right
    after a refund. Run the script again later.
  * Our sync only loads orders changed in its window (default 30 days when
    run by hand); older days may be incomplete on our side.
  * Test orders (test card / Bogus Gateway): both sides leave them out.

Run (after a sync, against the TEST database only):
    python scripts/compare_with_shopify.py                 # last 7 full days (to yesterday)
    python scripts/compare_with_shopify.py --since 2026-11-01 --until 2026-11-30

Uses from .env: TEST_DATABASE_URL, MERCHANT_ID, SHOPIFY_STORE_DOMAIN and the
Shopify credentials (SHOPIFY_CLIENT_ID / SHOPIFY_CLIENT_SECRET, or
SHOPIFY_ADMIN_ACCESS_TOKEN). Refuses to run if TEST_DATABASE_URL equals
PROD_DATABASE_URL.

Exit code: 0 = every number OK or EXPLAINED, 1 = at least one DIFF. So a
nightly job can run it and alert on failure.
"""
import argparse
import os
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

# Make `etl` importable when run as `python scripts/compare_with_shopify.py`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg2  # noqa: E402
from dotenv import find_dotenv, load_dotenv  # noqa: E402

load_dotenv(find_dotenv(usecwd=True))

from etl import extract_shopify as shopify  # noqa: E402  (reads .env at import)

# Orders that took money: the same list view_daily_summary counts.
PAID_STATUSES = ("paid", "partially_refunded", "refunded")


def parse_report(table: dict) -> dict:
    """Turn ShopifyQL's tableData into {day: {"orders", "gross", ...}}.

    Rows are read by COLUMN NAME: as a dict per row (what API 2026-10
    returns, e.g. {"day": "2026-11-29", "orders": "6", ...}) or, should a
    version send positional lists, matched to `columns` by position. A
    missing column gives a clear error instead of a KeyError deep inside.
    Shopify sends discounts and returns as NEGATIVE amounts (-72.99); they
    are made positive here, so both sides use the same sign.
    """
    names = [c["name"] for c in (table.get("columns") or [])]
    needed = ("day", "orders", "gross_sales", "discounts", "returns", "net_sales")
    report = {}
    for raw in table.get("rows") or []:
        row = raw if isinstance(raw, dict) else dict(zip(names, raw))
        missing = [n for n in needed if n not in row]
        if missing:
            raise RuntimeError(f"Shopify's report has no column(s) {missing}; got {sorted(row)}")
        report[str(row["day"])[:10]] = {
            "orders": int(row["orders"] or 0),
            "gross": Decimal(str(row["gross_sales"] or 0)),
            "discounts": abs(Decimal(str(row["discounts"] or 0))),
            "returns": abs(Decimal(str(row["returns"] or 0))),
            "net": Decimal(str(row["net_sales"] or 0)),
        }
    return report


def shopify_report(merchant_id: int, since: date, until: date) -> dict:
    """{day: {"orders", "gross", "discounts", "returns", "net"}} from Shopify."""
    # Safe to build with an f-string: `since` / `until` are real `date`
    # objects (parsed by date.fromisoformat in main), so they can only print
    # as YYYY-MM-DD. Never pass raw user text into this query.
    query = (
        "FROM sales SHOW orders, gross_sales, discounts, returns, net_sales "
        f"GROUP BY day SINCE {since.isoformat()} UNTIL {until.isoformat()}"
    )
    gql = """query Report($q: String!) {
      shopifyqlQuery(query: $q) { tableData { columns { name } rows } parseErrors }
    }"""
    data = shopify.graphql_request(gql, {"q": query}, merchant_id)["shopifyqlQuery"]
    if data.get("parseErrors"):
        raise RuntimeError(f"ShopifyQL could not read the query: {data['parseErrors']}")
    return parse_report(data.get("tableData") or {})


def our_report(cur, merchant_id: int, since: date, until: date) -> dict:
    """{day: numbers} from our database, plus the unpaid orders per day.

    "unpaid_*" holds orders we load but do not count yet (pending etc.), so
    a difference that equals them can be labelled EXPLAINED.
    """
    cur.execute(
        """
        SELECT order_date,
               count(*)             FILTER (WHERE financial_status = ANY(%(paid)s)),
               sum(gross_sales)     FILTER (WHERE financial_status = ANY(%(paid)s)),
               sum(discount_amount) FILTER (WHERE financial_status = ANY(%(paid)s)),
               count(*)             FILTER (WHERE NOT financial_status = ANY(%(paid)s)),
               sum(gross_sales)     FILTER (WHERE NOT financial_status = ANY(%(paid)s)),
               sum(discount_amount) FILTER (WHERE NOT financial_status = ANY(%(paid)s))
        FROM fact_orders
        WHERE merchant_id = %(m)s AND order_date BETWEEN %(since)s AND %(until)s
        GROUP BY order_date
        """,
        {"paid": list(PAID_STATUSES), "m": merchant_id, "since": since, "until": until},
    )
    report = {}
    zero = Decimal("0")
    for day, n, gross, disc, un_n, un_gross, un_disc in cur.fetchall():
        report[day.isoformat()] = {
            "orders": n, "gross": gross or zero, "discounts": disc or zero,
            "returns": zero, "net": zero,
            "unpaid_orders": un_n, "unpaid_gross": un_gross or zero,
            "unpaid_discounts": un_disc or zero,
        }
    # Net sales and refunds come from the view the app shows, so the check
    # covers the view's own math, not a copy of it.
    cur.execute(
        """
        SELECT report_date, net_sales, total_refunds
        FROM view_daily_summary
        WHERE merchant_id = %s AND report_date BETWEEN %s AND %s
        """,
        (merchant_id, since, until),
    )
    for day, net, refunds in cur.fetchall():
        entry = report.setdefault(day.isoformat(), {
            "orders": 0, "gross": zero, "discounts": zero, "unpaid_orders": 0,
            "unpaid_gross": zero, "unpaid_discounts": zero})
        entry["net"] = net or zero
        entry["returns"] = refunds or zero
    return report


def verdict(shop_value, ours_value, unpaid_value) -> str:
    """OK / EXPLAINED / DIFF for one number (see the module docstring)."""
    if shop_value == ours_value:
        return "OK"
    if unpaid_value and shop_value == ours_value + unpaid_value:
        return "EXPLAINED (unpaid)"
    return "DIFF"


def compare(shop: dict, ours: dict) -> int:
    """Print the side-by-side table; return the number of DIFF verdicts."""
    zero = Decimal("0")
    empty = {"orders": 0, "gross": zero, "discounts": zero, "returns": zero, "net": zero,
             "unpaid_orders": 0, "unpaid_gross": zero, "unpaid_discounts": zero}
    diffs = 0
    for day in sorted(set(shop) | set(ours)):
        s, o = shop.get(day, empty), ours.get(day, empty)
        unpaid_net = o["unpaid_gross"] - o["unpaid_discounts"]
        rows = [
            ("Orders", s["orders"], o["orders"], o["unpaid_orders"]),
            ("Gross sales", s["gross"], o["gross"], o["unpaid_gross"]),
            ("Discounts", s["discounts"], o["discounts"], o["unpaid_discounts"]),
            ("Returns (refunds)", s["returns"], o["returns"], 0),
            ("Net sales", s["net"], o["net"], unpaid_net),
        ]
        print(f"\n== {day}")
        print(f"   {'':20} {'Shopify':>12} {'Ours':>12}   Verdict")
        for name, shop_value, ours_value, unpaid_value in rows:
            result = verdict(shop_value, ours_value, unpaid_value)
            diffs += result == "DIFF"
            print(f"   {name:20} {shop_value!s:>12} {ours_value!s:>12}   {result}")
        if o["unpaid_orders"]:
            print(f"   ({o['unpaid_orders']} unpaid order(s) this day: Shopify counts "
                  "them when placed, we count them once paid.)")
    return diffs


def main() -> int:
    # Default: the last 7 FULL days, ending yesterday. Today is not finished
    # and Shopify's report lags, so including it would raise false DIFFs.
    # (date.today() is this machine's date; on CI that is UTC. Close enough
    # for a 7-day window; pass --since/--until for exact store days.)
    yesterday = date.today() - timedelta(days=1)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--since", type=date.fromisoformat,
                        default=yesterday - timedelta(days=6),
                        help="first day, YYYY-MM-DD (default: 7 full days ago)")
    parser.add_argument("--until", type=date.fromisoformat, default=yesterday,
                        help="last day, YYYY-MM-DD (default: yesterday)")
    args = parser.parse_args()

    db_url = os.getenv("TEST_DATABASE_URL")
    if not db_url:
        raise SystemExit("TEST_DATABASE_URL is not set: this check runs on the test database.")
    if db_url == os.getenv("PROD_DATABASE_URL"):
        raise SystemExit("TEST_DATABASE_URL equals PROD_DATABASE_URL: refusing to run.")
    merchant_id = int(os.environ["MERCHANT_ID"])

    conn = psycopg2.connect(db_url)
    try:
        with conn.cursor() as cur:
            # Same guard as the sync: the store we ask must be this merchant's.
            cur.execute("SELECT myshopify_domain FROM dim_merchants WHERE merchant_id = %s",
                        (merchant_id,))
            row = cur.fetchone()
            if not row or (row[0] or "").lower() != (shopify.SHOPIFY_DOMAIN or "").lower():
                raise SystemExit(f"Merchant {merchant_id} is not the store in "
                                 "SHOPIFY_STORE_DOMAIN; check .env.")
            ours = our_report(cur, merchant_id, args.since, args.until)
        conn.rollback()     # read-only: end the transaction before asking Shopify
    finally:
        conn.close()

    shop = shopify_report(merchant_id, args.since, args.until)
    print(f"Merchant {merchant_id}, {args.since} to {args.until} "
          "(store time zone; Shopify's reports can lag after refunds).")
    diffs = compare(shop, ours)
    print(f"\n{'All numbers match or are explained.' if not diffs else f'{diffs} DIFF(s): investigate.'}")
    return 1 if diffs else 0


if __name__ == "__main__":
    sys.exit(main())
