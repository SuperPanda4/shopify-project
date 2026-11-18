"""Shopify Admin API orders -> dim_customers, fact_orders, fact_refunds.

Per page, in one transaction: the orders' customers, then the orders, then
their refunds (each step's rows are referenced by the next step's FKs).

Run:  python -m etl.extract_shopify
"""
import os
import time
import psycopg2
import requests
from decimal import ROUND_HALF_UP, Decimal
from psycopg2.extras import execute_values
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# Shared helpers: DB connection from DATABASE_URL, tenant id from MERCHANT_ID.
from etl.db import get_db_connection, get_merchant_id

SHOPIFY_DOMAIN = os.getenv("SHOPIFY_STORE_DOMAIN")
ACCESS_TOKEN = os.getenv("SHOPIFY_ADMIN_ACCESS_TOKEN")
API_VERSION = os.getenv("SHOPIFY_API_VERSION", "2024-04")

HEADERS = {
    "X-Shopify-Access-Token": ACCESS_TOKEN,
    "Content-Type": "application/json"
}


CENT = Decimal("0.01")
# Estimated payment fee per order: 2.9% of the total + 0.30 (standard
# Stripe / Shopify Payments card rate). Decimal so the cents are exact.
GATEWAY_FEE_RATE = Decimal("0.029")
GATEWAY_FEE_FIXED = Decimal("0.30")


def to_money(value) -> Decimal:
    """Shopify sends money as strings ("25.00"); missing or null means 0.

    Decimal(str(...)) keeps the exact cents. float("25.10") would not.
    """
    if value in (None, ""):
        return Decimal("0.00")
    return Decimal(str(value))


# --- Retries ---------------------------------------------------------------
# Shopify's REST API allows about 2 requests per second per store and answers
# "429 Too Many Requests" when a run goes faster, with a Retry-After header
# saying how many seconds to wait (e.g. "2.0"). 5xx means a temporary problem
# on Shopify's side. Both are worth waiting for; anything else (401 bad token,
# 404 wrong URL) will not fix itself, so it fails at once.
MAX_ATTEMPTS = 5
RETRY_HTTP_STATUSES = {429, 500, 502, 503, 504}
MAX_RETRY_WAIT_SECONDS = 60   # never trust a huge Retry-After blindly


def _retry_wait(attempt: int, response=None) -> float:
    """Seconds to wait before the next try.

    Uses Shopify's Retry-After when it is a number (Shopify sends e.g. "2.0",
    so float, not isdigit), capped at MAX_RETRY_WAIT_SECONDS. Otherwise waits
    1, 2, 4, 8 s for attempts 0..3 (each failure doubles the wait).
    """
    retry_after = response.headers.get("Retry-After") if response is not None else None
    try:
        return min(float(retry_after), MAX_RETRY_WAIT_SECONDS)
    except (TypeError, ValueError):
        return float(2 ** attempt)


def shopify_get(url: str, merchant_id: int):
    """GET one page of the Shopify Admin API, retrying temporary failures.

    The order of steps matters:
      1. send the request;
      2. on 429 / 5xx / connection error / timeout: wait and try again, up to
         MAX_ATTEMPTS in total;
      3. only then call raise_for_status(). If it were called first, the very
         first 429 would stop the run and the retry would never happen.
    After the last attempt the error is raised, the current page is rolled
    back by the caller, and pages committed before it stay loaded.
    The access token travels in HEADERS and is never printed.
    """
    for attempt in range(MAX_ATTEMPTS):
        last_attempt = attempt == MAX_ATTEMPTS - 1
        response = None
        try:
            response = requests.get(url, headers=HEADERS, timeout=60)
        except (requests.ConnectionError, requests.Timeout) as exc:
            if last_attempt:
                raise
            problem = type(exc).__name__
        else:
            if response.status_code not in RETRY_HTTP_STATUSES or last_attempt:
                # Success, a non-temporary error, or retries used up:
                # raise_for_status() passes a 2xx and raises everything else.
                response.raise_for_status()
                return response
            problem = f"HTTP {response.status_code}"

        wait = _retry_wait(attempt, response)
        print(f"[shopify] {problem} for merchant {merchant_id}, retrying in {wait:.0f}s "
              f"(attempt {attempt + 2}/{MAX_ATTEMPTS})")
        time.sleep(wait)
    raise AssertionError("unreachable")  # every path above returns or raises


def get_merchant_timezone(cur, merchant_id: int) -> str:
    """The merchant's IANA timezone from dim_merchants (e.g. 'America/New_York').

    Business dates (order_date, refund_date) are the merchant's LOCAL dates,
    so they are derived from this timezone, never from whatever offset an API
    happens to send. Raises if the merchant is missing: loading orders for an
    unknown tenant would fail on the foreign key anyway.
    """
    cur.execute("SELECT timezone FROM dim_merchants WHERE merchant_id = %s", (merchant_id,))
    row = cur.fetchone()
    if not row or not row[0]:
        raise ValueError(f"Merchant {merchant_id} not found in dim_merchants (or has no timezone).")
    return row[0]


def local_date(timestamp: str, tz_name: str) -> date:
    """Convert an ISO-8601 timestamp to its calendar date in `tz_name`.

    Example: "2026-01-31T23:30:00-05:00" is 2026-02-01 04:30 UTC.
      - shop in America/New_York -> 2026-01-31 (the merchant's day)
      - shop in Europe/Berlin    -> 2026-02-01
    Slicing the string (timestamp[:10]) only gives the right answer when the
    API happens to send shop-local offsets; this does not depend on that.
    """
    moment = datetime.fromisoformat(timestamp)  # Python 3.11+: accepts "Z" too
    if moment.tzinfo is None:
        # Without an offset the instant is ambiguous; refuse instead of guessing.
        raise ValueError(f"Timestamp without UTC offset: {timestamp!r}")
    return moment.astimezone(ZoneInfo(tz_name)).date()


def refund_records(order: dict, merchant_id: int, tz_name: str) -> list:
    """fact_refunds rows for one Shopify order payload (one row per refund).

    refund_amount = merchandise value refunded: the sum of
    refund_line_items[].subtotal (after discounts, excluding tax). That is the
    figure net sales subtracts. Shipping refunds and order adjustments are not
    included yet (docs/todo.md).
    """
    records = []
    for refund in order.get("refunds") or []:
        amount = sum(
            (Decimal(str(item.get("subtotal") or "0")) for item in refund.get("refund_line_items") or []),
            Decimal("0.00"),
        )
        records.append((
            refund["id"],
            merchant_id,
            order["id"],
            refund["created_at"],
            # Dated when the money went back, in the shop's timezone, so a
            # later refund never rewrites the order day's figures.
            local_date(refund["created_at"], tz_name),
            amount,
            refund.get("note"),
        ))
    return records


def customer_record(order: dict, merchant_id: int):
    """dim_customers row for the customer embedded in an order, or None for a guest.

    fact_orders has a foreign key (merchant_id, customer_id) -> dim_customers,
    so every non-guest order's customer must exist BEFORE the order is
    inserted. The order payload already carries the fields we need:
      - created_at: when the customer was created (falls back to the order's
        created_at if Shopify omits it, since the column is NOT NULL);
      - default_address.country_code: may be missing -> NULL.
    email_hash is not filled here (no email is read or stored by this ETL).
    """
    customer = order.get("customer") or {}
    if not customer.get("id"):
        return None
    address = customer.get("default_address") or {}
    return (
        customer["id"],
        merchant_id,
        customer.get("created_at") or order["created_at"],
        address.get("country_code"),
    )


def extract_and_load_orders(days_back=7):
    # Tenant this store belongs to. fact_orders.merchant_id is NOT NULL and
    # every row must carry it, or the insert fails / data loses its tenant.
    merchant_id = get_merchant_id()

    # Ask for orders CHANGED in the window, not only orders created in it.
    # Shopify refreshes an order's updated_at when it gets a refund, an edit or a
    # status change, so an old order that changed yesterday comes back and its
    # new state (and its refunds) is upserted. With created_at_min such an
    # order was never requested again. The "Z" marks the time as UTC, so
    # Shopify does not have to guess a timezone.
    updated_at_min = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = f"https://{SHOPIFY_DOMAIN}/admin/api/{API_VERSION}/orders.json?status=any&updated_at_min={updated_at_min}&limit=250"

    conn = get_db_connection()
    # Progress, reported on failure so a partial load is explicit: pages
    # committed before the failing one stay in the database.
    pages_committed = 0
    orders_committed = 0
    try:
        with conn.cursor() as cur:
            # Read once per run: every order of this store uses the same timezone.
            tz_name = get_merchant_timezone(cur, merchant_id)

            while url:
                # timeout so a stalled Shopify call cannot hang the job forever
                # Retries 429 / 5xx / network errors; raises if they persist.
                response = shopify_get(url, merchant_id)
                data = response.json()
                orders = data.get("orders", [])

                if not orders:
                    break

                order_records = []
                refund_rows = []
                # Keyed by customer id: one customer can place several orders on the
                # same page, and a duplicate key inside one INSERT ... ON CONFLICT
                # DO UPDATE fails ("cannot affect row a second time").
                customer_rows = {}
                for order in orders:
                    customer_row = customer_record(order, merchant_id)
                    if customer_row:
                        # Keep the FIRST row seen: a later order of the same customer
                        # may carry fewer details and must not overwrite them.
                        customer_rows.setdefault(customer_row[0], customer_row)

                    # Guest checkouts arrive as "customer": null. order.get("customer", {})
                    # would then return None (the key exists), so `or {}` normalizes both
                    # "missing" and "null" to an empty dict and the sync never crashes.
                    # A guest order loads with customer_id = NULL (allowed by fact_orders).
                    customer = order.get("customer") or {}
                    customer_id = customer.get("id")
                    # The merchant's local date, derived from the instant + the shop's
                    # timezone (see local_date), not from the string's own offset.
                    order_date = local_date(order["created_at"], tz_name)
                    # Money as Decimal, never float: float stores 0.1 as
                    # 0.1000000000000000055..., so sums and rounding drift by a cent.
                    gross_sales = to_money(order.get("total_line_items_price"))
                    discount_amount = to_money(order.get("total_discounts"))
                    tax_amount = to_money(order.get("total_tax"))
                    shipping_collected = to_money(
                        ((order.get("total_shipping_price_set") or {}).get("shop_money") or {}).get("amount")
                    )

                    # Simple payment gateway estimation (2.9% + 0.30 standard Stripe/Shopify Pay rate),
                    # rounded half-up to cents. With float, 15.00 * 0.029 + 0.30 = 0.735 is stored
                    # as 0.73499999... and rounds to 0.73 instead of 0.74.
                    total_price = to_money(order.get("total_price"))
                    est_fee = (
                        (total_price * GATEWAY_FEE_RATE + GATEWAY_FEE_FIXED).quantize(CENT, rounding=ROUND_HALF_UP)
                        if total_price > 0 else Decimal("0.00")
                    )

                    # Uses the null-safe `customer` dict above. A guest has no order
                    # history, so orders_count defaults to 1 and the order counts as first.
                    is_first_order = customer.get("orders_count", 1) == 1

                    order_records.append((
                        order["id"],
                        merchant_id,
                        customer_id,
                        order["created_at"],
                        order_date,
                        order["financial_status"],
                        gross_sales,
                        discount_amount,
                        tax_amount,
                        shipping_collected,
                        est_fee,
                        is_first_order
                    ))
                    # Refunds come embedded in the order payload; each becomes its
                    # own fact_refunds row dated on the refund day.
                    refund_rows.extend(refund_records(order, merchant_id, tz_name))

                # 1. Customers first: the orders below reference them through the
                #    (merchant_id, customer_id) foreign key. Same transaction as the
                #    orders and refunds, so a page commits all together or not at all.
                #    On conflict, keep a known country if Shopify now sends none.
                #
                # TODO(redact): REQUIRED before any customers/redact handler ships.
                # This upsert writes every customer embedded in a fetched order, with
                # no check. Because the sync re-fetches any order CHANGED in the
                # window (updated_at_min), a customer we deleted comes back here as
                # soon as one of their old orders changes in Shopify (a tag, a
                # fulfillment, a refund). The orders upsert below keeps such orders
                # unlinked (empty customer_id stays empty), but this row is
                # re-created. Fix: before building customer_rows, drop every
                # customer id on the do-not-restore list (redact log) and load that
                # order as a guest. See docs/todo.md "Redact requests".
                if customer_rows:
                    customer_upsert = """
                    INSERT INTO dim_customers (customer_id, merchant_id, created_at, country_code)
                    VALUES %s
                    ON CONFLICT (merchant_id, customer_id) DO UPDATE SET
                        country_code = COALESCE(EXCLUDED.country_code, dim_customers.country_code);
                    """
                    execute_values(cur, customer_upsert, list(customer_rows.values()))

                # 2. Orders. The conflict target is the composite tenant key
                #    (merchant_id, order_id), matching the primary key.
                #
                # When an order we already have comes back, overwrite every column
                # that can change after the order was placed:
                #   financial_status      paid -> partially_refunded -> refunded
                #   gross/discount/tax    order edits
                #   customer_id           moved to another customer, or removed.
                #                         RULE: once OUR row has no customer
                #                         (customer_id NULL), it stays NULL. NULL
                #                         in our table means "guest" or "customer
                #                         deleted here" (ON DELETE SET NULL,
                #                         customers/redact), and we cannot tell the
                #                         two apart, so Shopify must never fill it
                #                         back in: that would silently undo a
                #                         deletion (sql/tables.sql, README).
                #                         Accepted cost: a guest order that later
                #                         gets a customer attached in Shopify stays
                #                         a guest order here. A permanent rule,
                #                         independent of the do-not-restore list
                #                         (docs/todo.md "Redact requests"), which
                #                         also stops the dim_customers row and
                #                         freshly inserted orders coming back.
                #   shipping_collected    shipping edited
                #   gateway_fee_est       estimated from total_price, which can change
                # NOT updated on purpose: order_timestamp / order_date (fixed once
                # placed) and is_first_order. Shopify's orders_count is the
                # customer's count TODAY, so re-reading it would flip a customer's
                # first order to "repeat" as soon as they place a second one.
                upsert_query = """
                INSERT INTO fact_orders (
                    order_id, merchant_id, customer_id, order_timestamp, order_date,
                    financial_status, gross_sales, discount_amount,
                    tax_amount, shipping_collected, gateway_fee_est, is_first_order
                ) VALUES %s
                ON CONFLICT (merchant_id, order_id) DO UPDATE SET
                    customer_id = CASE
                        WHEN fact_orders.customer_id IS NULL THEN NULL
                        ELSE EXCLUDED.customer_id
                    END,
                    financial_status = EXCLUDED.financial_status,
                    gross_sales = EXCLUDED.gross_sales,
                    discount_amount = EXCLUDED.discount_amount,
                    tax_amount = EXCLUDED.tax_amount,
                    shipping_collected = EXCLUDED.shipping_collected,
                    gateway_fee_est = EXCLUDED.gateway_fee_est;
                """
                execute_values(cur, upsert_query, order_records)

                # 3. Refunds after their orders (the foreign key needs the order row).
                # Same transaction, so a page's orders and refunds commit together.
                if refund_rows:
                    refund_upsert = """
                    INSERT INTO fact_refunds (
                        refund_id, merchant_id, order_id, refund_timestamp, refund_date,
                        refund_amount, note
                    ) VALUES %s
                    ON CONFLICT (merchant_id, refund_id) DO UPDATE SET
                        refund_timestamp = EXCLUDED.refund_timestamp,
                        refund_date = EXCLUDED.refund_date,
                        refund_amount = EXCLUDED.refund_amount,
                        note = EXCLUDED.note;
                    """
                    execute_values(cur, refund_upsert, refund_rows)
                conn.commit()
                pages_committed += 1
                orders_committed += len(order_records)

                # Handle Shopify cursor pagination
                link_header = response.headers.get("Link")
                url = None
                if link_header:
                    links = link_header.split(",")
                    for link in links:
                        if 'rel="next"' in link:
                            url = link.split(";")[0].strip("<> ")
    except Exception:
        # Roll back the failing page (its customers, orders and refunds) so the
        # connection is not left in an aborted transaction. Earlier pages are
        # already committed and stay: every upsert is idempotent, so simply
        # re-running the sync completes the load.
        try:
            conn.rollback()
        except psycopg2.Error:
            pass  # connection already broken; keep the original error below
        print(
            f"[shopify] sync FAILED for merchant {merchant_id} after {pages_committed} "
            f"committed page(s) ({orders_committed} orders). Those stay loaded; the "
            f"failing page was rolled back. Re-running the sync is safe."
        )
        raise
    finally:
        conn.close()

    print(
        f"[shopify] sync complete for merchant {merchant_id}: {pages_committed} page(s), "
        f"{orders_committed} orders (last {days_back} days)."
    )

if __name__ == "__main__":
    extract_and_load_orders(days_back=30)
