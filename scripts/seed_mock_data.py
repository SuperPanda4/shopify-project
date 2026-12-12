import hashlib
import os
import random
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg2
from dotenv import load_dotenv
from psycopg2.extras import execute_values

# The schema comes from the migration runner (scripts/migrate.py), which
# applies sql/tables.sql and sql/repeatable/*.sql (post-launch:
# sql/migrations/V*.sql). This script no longer keeps its own copy of the
# table DDL, so the test DB can never drift from the real schema. Make
# scripts/ importable however this file is started.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from migrate import run_migrations, to_direct_dsn  # noqa: E402

load_dotenv()

# The seed writes fake data AND runs the migration runner, so it may only
# ever touch the test database. There is deliberately NO fallback to
# DATABASE_URL (the ETL/production database): if TEST_DATABASE_URL is
# missing, the seed stops (docs/rules.md section 1).
TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

# -----------------------------------------------------------------------------
# Same data on every run (idempotent seed)
# -----------------------------------------------------------------------------
# Every fake value comes from a random generator started from a fixed text
# such as "1001:2026-12-01:orders" (shop, day, part), never from the global
# `random` or the clock. So a run today and a run tomorrow produce the SAME
# orders for the same day, with the same ids and amounts: the upserts update
# those rows instead of adding new ones. Each run (re)writes the last
# SEED_DAYS shop-local days; older days stay as an earlier run wrote them,
# so the history grows by one day per day, like a real shop.
# The daily GitHub job (.github/workflows/daily_seed.yml) relies on this:
# before, random ids added 75 new orders per shop on every run.
SEED_DAYS = 90
# Each shop's customers are numbered 1..CUSTOMER_POOL; an order picks one, so
# some customers order more than once (returning customers, view_customer_metrics).
CUSTOMER_POOL = 3000

# Ad campaigns of the seed (spend rows in section 5). Orders from tagged ad
# links carry the matching utm_campaign:
#   Google: the campaign ID (our Google tracking template sends {campaignid});
#   Meta / TikTok: the campaign NAME ({{campaign.name}} / __CAMPAIGN_NAME__).
GOOGLE_CAMPAIGN_ID = "CAMP03"
META_CAMPAIGN_ID = "CAMP01"
TIKTOK_CAMPAIGN_ID = "CAMP02"
# Only this shop runs TikTok ads, from an ad account billed in CAD, so the
# test DB exercises the foreign-currency path of the views.
TIKTOK_MERCHANT_ID = 1002


def meta_campaign_name(store_name):
    return f"{store_name} - Retargeting & Lookalike"


def tiktok_campaign_name(store_name):
    return f"{store_name} - TikTok Spark Ads (CAD account)"


def seeded_rng(*parts):
    """A random generator that gives the same numbers every run for the same
    parts, e.g. seeded_rng(1001, date(2026, 12, 1), "orders"). A text seed is
    hashed by Python the same way on every machine and every run."""
    return random.Random(":".join(str(p) for p in parts))


def pick_visit(merchant_id, store_name, rng=random):
    """Fake 'last visit before the order' for one seed order.

    Returns (source, utm_source, utm_medium, utm_campaign, attribution_ready),
    the raw values Shopify's customerJourneySummary gives (see the visit
    columns in sql/tables.sql). view_channel_summary turns them into a
    channel; the comment after each kind says which one it should land in,
    so the seed covers every rule of that view:
      - tagged ads              -> Google / Meta / TikTok
      - unpaid visits and ads
        without UTM tags        -> Other
      - no visit data, or data
        Shopify hasn't finished -> Unknown
    `rng` is the generator to draw from (the seed passes a seeded one).
    """
    kinds = [
        # (weight, source, utm_source, utm_medium, utm_campaign, ready)
        (22, "Google", "google", "cpc", GOOGLE_CAMPAIGN_ID, True),          # Google
        (25, "Facebook", "facebook", "paid",
         meta_campaign_name(store_name), True),                              # Meta
        (15, "Google", None, None, None, True),                              # Other: unpaid search
        (10, "Klaviyo", "klaviyo", "email", "Weekly newsletter", True),     # Other: email
        (13, "direct", None, None, None, True),                              # Other: typed address
        (5, "Facebook", None, None, None, True),                             # Other: ad without UTM tags
        (7, None, None, None, None, None),                                   # Unknown: no visit data
        (3, None, None, None, None, False),                                  # Unknown: not ready yet
    ]
    # The TikTok shop also gets orders from tagged TikTok links.
    if merchant_id == TIKTOK_MERCHANT_ID:
        kinds.append((6, "TikTok", "tiktok", "paid",
                      tiktok_campaign_name(store_name), True))               # TikTok
    weights = [k[0] for k in kinds]
    return rng.choices(kinds, weights=weights)[0][1:]


def fake_products(merchant_id, store_name):
    """The shop's 5 products: (variant_id, merchant_id, product_id, title,
    sku, retail_price, cogs). Same prices on every run."""
    rng = seeded_rng(merchant_id, "products")
    products = []
    for i in range(1, 6):
        retail = round(rng.uniform(25.0, 120.0), 2)
        cogs = round(retail * rng.uniform(0.25, 0.40), 2)
        products.append((
            int(f"{merchant_id}{i}"),          # variant_id
            merchant_id,
            int(f"{merchant_id}{i * 10}"),     # product_id
            f"{store_name} Item {i}",
            f"SKU-{merchant_id}-{rng.randint(100, 999)}",
            retail,
            cogs,
        ))
    return products


def fake_customer(merchant_id, number):
    """Customer `number` (1..CUSTOMER_POOL) of a shop: (customer_id,
    email_hash, country_code). Always the same for the same number.
    customer_id = shop id + the number in 5 digits, e.g. 1001 + 00042."""
    rng = seeded_rng(merchant_id, "customer", number)
    email_hash = hashlib.sha256(f"seed-{merchant_id}-{number}@example.com".encode()).hexdigest()
    country = rng.choice(["US", "US", "US", "CA", "GB", "DE", "AU"])
    return int(f"{merchant_id}{number:05d}"), email_hash, country


def fake_orders(merchant_id, store_name, shop_tz, now, products):
    """All seed rows of one shop for the last SEED_DAYS shop-local days.

    Returns (customers, orders, refunds, order_items), each a list of row
    tuples in the column order of the INSERTs in seed(). Pure function: it
    reads no clock and no database, so tests can call it.

    Same output for the same day on every run, except for what `now` hides:
      - an order whose time is still in the future is left out;
      - a refund is left out until its time has passed, and until then the
        order is 'paid', as in Shopify (the status changes when the money
        goes back). A later run adds the refund and updates the status.
    Ids are built from the day, so they never collide with another day's
    or with the older random-id seed rows:
      order_id     = shop + yyyymmdd + order number in 3 digits (15 digits)
      refund_id    = order_id * 10 + 1
      line_item_id = order_id * 10 + line index
    """
    customers = {}  # customer_id -> row; one row per customer per batch
    orders, refunds, order_items = [], [], []
    today = now.astimezone(shop_tz).date()

    for days_back in range(SEED_DAYS):
        day = today - timedelta(days=days_back)
        rng = seeded_rng(merchant_id, day, "orders")
        day_start = datetime.combine(day, time(0), tzinfo=shop_tz)

        for number in range(rng.randint(15, 35)):
            # Draw EVERYTHING for this order first, always in the same order,
            # and only then decide whether `now` hides it. Skipping before
            # drawing would shift the next orders' numbers between runs.
            order_ts = (day_start + timedelta(seconds=rng.randint(0, 86399))).astimezone(timezone.utc)
            customer_number = rng.randint(1, CUSTOMER_POOL)
            status = rng.choices(["paid", "partially_refunded", "refunded"], weights=[0.86, 0.06, 0.08])[0]
            refund_ts = order_ts + timedelta(days=rng.randint(1, 10), minutes=rng.randint(0, 1439))
            refund_share = rng.uniform(0.3, 0.5)
            refund_note = rng.choice(["damaged", "wrong size", None])
            visit_source, utm_source, utm_medium, utm_campaign, ready = pick_visit(merchant_id, store_name, rng)
            lines = [(product, rng.randint(1, 2)) for product in rng.sample(products, rng.randint(1, 3))]

            if order_ts > now:
                continue

            # The order's totals are the sum of its line items, so order-level
            # and product-level numbers agree on the test DB.
            gross = round(sum(product[5] * quantity for product, quantity in lines), 2)
            cogs_total = round(sum(product[6] * quantity for product, quantity in lines), 2)

            order_id = int(f"{merchant_id}{day:%Y%m%d}{number:03d}")
            customer_id, email_hash, country = fake_customer(merchant_id, customer_number)
            # created_at = the customer's earliest order in this batch.
            if customer_id not in customers or order_ts < customers[customer_id][3]:
                customers[customer_id] = (customer_id, merchant_id, email_hash, order_ts, country)

            refunded = status != "paid" and refund_ts <= now
            # The seed fakes a single visit, so the first visit (what found the
            # buyer) is the same as the last (what closed the sale). No ad
            # click id: Shopify drops the landing page's query string, so real
            # orders almost never have one either (R__view_channel_summary.sql).
            visit = (visit_source, utm_source, utm_medium, utm_campaign, None)
            orders.append((
                order_id,
                merchant_id,
                customer_id,
                order_ts,
                order_ts.astimezone(shop_tz).date(),   # shop-local business date
                status if refunded else "paid",
                gross,                                  # gross_sales
                0.00,                                   # discount_amount
                round(gross * 0.08, 2),                 # tax_amount
                6.00,                                   # shipping_collected
                5.20,                                   # shipping_cost
                cogs_total,                             # cogs_total
                round(gross * 0.029 + 0.30, 2),         # gateway_fee_est
                *visit,                                 # first_visit_* (5 columns)
                *visit,                                 # last_visit_*  (5 columns)
                ready,                                  # attribution_ready
            ))

            # Refunds are their own rows, dated when the money went back
            # (1-10 days after the order). A refunded order returns
            # everything; a partial refund 30-50%.
            if refunded:
                refunds.append((
                    order_id * 10 + 1,
                    merchant_id,
                    order_id,
                    refund_ts,
                    refund_ts.astimezone(shop_tz).date(),
                    gross if status == "refunded" else round(gross * refund_share, 2),
                    refund_note,
                ))

            for index, (product, quantity) in enumerate(lines):
                variant_id, unit_price, unit_cogs = product[0], product[5], product[6]
                order_items.append((
                    order_id * 10 + index,
                    merchant_id,
                    order_id,
                    variant_id,
                    quantity,
                    unit_price,
                    unit_cogs,
                    0.00,                               # line_discount
                    round(unit_price * quantity, 2),    # line_total_net
                ))

    return list(customers.values()), orders, refunds, order_items


def fake_ad_spend(merchant_id, store_name, currency, shop_tz, now):
    """Daily ad spend rows of one shop for the last SEED_DAYS days, same
    numbers on every run. spend_id follows etl/ad_spend.py:
    <merchant>_<channel>_<date>_<campaign>."""
    rows = []
    today = now.astimezone(shop_tz).date()
    for days_back in range(SEED_DAYS):
        spend_date = today - timedelta(days=days_back)
        rng = seeded_rng(merchant_id, spend_date, "ads")
        # (channel, campaign id, campaign name, spend range, impressions per
        # unit of spend, click rate, conversion rate, revenue per conversion,
        # currency). meta_reported_conv / _rev hold EVERY platform's own
        # numbers despite the name (see etl/ad_spend.py).
        campaigns = [
            ("Meta", META_CAMPAIGN_ID, meta_campaign_name(store_name),
             (60.0, 220.0), (85, 115), 0.022, 0.045, (35.0, 75.0), currency),
            # Google Ads search, in the shop's currency: the Google row of
            # view_channel_summary gets spend to set against its tagged orders.
            ("Google", GOOGLE_CAMPAIGN_ID, f"{store_name} - Search",
             (30.0, 110.0), (40, 60), 0.04, 0.05, (40.0, 80.0), currency),
        ]
        # TikTok in CAD, every third CALENDAR day: shown in foreign_ad_spend,
        # never netted against sales (no currency conversion yet). Keyed to
        # the date itself, not to days_back: counting back from today would
        # pick other days on every run, and since the upsert never deletes,
        # every day would end up with a TikTok row. Drawn after Meta and
        # Google, so their numbers don't depend on it.
        if merchant_id == TIKTOK_MERCHANT_ID and spend_date.toordinal() % 3 == 0:
            campaigns.append(("TikTok", TIKTOK_CAMPAIGN_ID, tiktok_campaign_name(store_name),
                              (15.0, 40.0), (280, 320), 0.013, 0.0, (0.0, 0.0), "CAD"))
        for channel, campaign_id, name, spend_range, impr_range, ctr, cvr, rev_range, cur in campaigns:
            spend = round(rng.uniform(*spend_range), 2)
            impressions = int(spend * rng.uniform(*impr_range))
            clicks = int(impressions * ctr)
            conversions = int(clicks * cvr)
            revenue = round(conversions * rng.uniform(*rev_range), 2)
            rows.append((
                f"{merchant_id}_{channel}_{spend_date}_{campaign_id}",
                merchant_id, spend_date, channel, campaign_id, name,
                spend, cur, impressions, clicks, conversions, revenue,
            ))
    return rows


def setup_and_seed_database():
    if not TEST_DATABASE_URL:
        raise ValueError(
            "TEST_DATABASE_URL is not set. The seed never falls back to DATABASE_URL "
            "(see README 'Environment Variables')."
        )

    print("Connecting to database...")
    # Direct (non-pooled) Neon host: the migration runner below needs one
    # stable server session for its advisory lock (see scripts/migrate.py).
    conn = psycopg2.connect(to_direct_dsn(TEST_DATABASE_URL))
    try:
        seed(conn)
    finally:
        # Always close, also when the runner or an insert fails. Closing
        # without commit rolls back any half-written seed data.
        conn.close()


def seed(conn):
    """Apply the schema, then upsert the fake multi-tenant data on `conn`."""
    # Bring the schema (tables, indexes, views) up to date before seeding.
    print("Applying schema via scripts/migrate.py...")
    run_migrations(conn)

    # The runner leaves the connection in autocommit mode. Switch it back so
    # all seed inserts below commit together at the end (all or nothing).
    conn.autocommit = False
    cur = conn.cursor()

    # --- 1. Seed Merchants ---
    merchants = [
        (1001, "Pulse Apparel", "pulse-apparel.myshopify.com", "USD", "America/New_York"),
        (1002, "Peak Supplements", "peak-supplements.myshopify.com", "USD", "America/Chicago"),
    ]
    execute_values(
        cur,
        """
        INSERT INTO dim_merchants (merchant_id, store_name, myshopify_domain, currency, timezone)
        VALUES %s
        ON CONFLICT (merchant_id) DO UPDATE SET
            store_name = EXCLUDED.store_name,
            myshopify_domain = EXCLUDED.myshopify_domain,
            currency = EXCLUDED.currency,
            timezone = EXCLUDED.timezone;
        """,
        merchants
    )

    # Timezone-aware "now" in UTC, read once: order/refund timestamps are
    # real instants (TIMESTAMPTZ); their business dates are shop-local.
    now = datetime.now(timezone.utc)

    for merchant_id, store_name, _, currency, tz_name in merchants:
        print(f"Seeding data for merchant {merchant_id} ({store_name})...")
        # order_date / refund_date are the merchant's LOCAL dates (same rule
        # as etl/extract_shopify.py), not the UTC date of the timestamp.
        shop_tz = ZoneInfo(tz_name)

        # --- 2. Seed Products ---
        products = fake_products(merchant_id, store_name)
        execute_values(
            cur,
            """
            INSERT INTO dim_products (variant_id, merchant_id, product_id, title, sku, retail_price, cogs)
            VALUES %s
            ON CONFLICT (merchant_id, variant_id) DO UPDATE SET
                product_id = EXCLUDED.product_id,
                title = EXCLUDED.title,
                sku = EXCLUDED.sku,
                retail_price = EXCLUDED.retail_price,
                cogs = EXCLUDED.cogs;
            """,
            products
        )

        # --- 3. Seed Customers, Orders and Refunds ---
        # Ids within one batch are distinct (customers are de-duplicated in
        # fake_orders): a duplicate key inside one INSERT ... ON CONFLICT DO
        # UPDATE is an error ("cannot affect row a second time").
        customers, orders, refunds, order_items = fake_orders(merchant_id, store_name, shop_tz, now, products)

        # Lifetime metrics (first order, order count, spend) are not stored
        # here; view_customer_metrics derives them from the facts.
        # created_at is not updated: the first run that saw the customer wins.
        execute_values(
            cur,
            """
            INSERT INTO dim_customers (customer_id, merchant_id, email_hash, created_at, country_code)
            VALUES %s
            ON CONFLICT (merchant_id, customer_id) DO UPDATE SET
                email_hash = EXCLUDED.email_hash,
                country_code = EXCLUDED.country_code;
            """,
            customers
        )

        # Re-running updates EVERY column of an existing order, so a changed
        # seed rule (amounts, dates, visit) reaches the rows already written.
        # Upserts never delete, though: a row a changed rule STOPS producing
        # (an order that now has 2 line items instead of 3, a refund the rule
        # dropped) stays behind. After such a change, clean the seed shops'
        # rows on the test DB before the next run.
        execute_values(
            cur,
            """
            INSERT INTO fact_orders (
                order_id, merchant_id, customer_id, order_timestamp, order_date, financial_status,
                gross_sales, discount_amount, tax_amount, shipping_collected,
                shipping_cost, cogs_total, gateway_fee_est,
                first_visit_source, first_visit_utm_source, first_visit_utm_medium,
                first_visit_utm_campaign, first_visit_ad_click,
                last_visit_source, last_visit_utm_source, last_visit_utm_medium,
                last_visit_utm_campaign, last_visit_ad_click,
                attribution_ready
            )
            VALUES %s
            ON CONFLICT (merchant_id, order_id) DO UPDATE SET
                customer_id = EXCLUDED.customer_id,
                order_timestamp = EXCLUDED.order_timestamp,
                order_date = EXCLUDED.order_date,
                financial_status = EXCLUDED.financial_status,
                gross_sales = EXCLUDED.gross_sales,
                discount_amount = EXCLUDED.discount_amount,
                tax_amount = EXCLUDED.tax_amount,
                shipping_collected = EXCLUDED.shipping_collected,
                shipping_cost = EXCLUDED.shipping_cost,
                cogs_total = EXCLUDED.cogs_total,
                gateway_fee_est = EXCLUDED.gateway_fee_est,
                first_visit_source = EXCLUDED.first_visit_source,
                first_visit_utm_source = EXCLUDED.first_visit_utm_source,
                first_visit_utm_medium = EXCLUDED.first_visit_utm_medium,
                first_visit_utm_campaign = EXCLUDED.first_visit_utm_campaign,
                first_visit_ad_click = EXCLUDED.first_visit_ad_click,
                last_visit_source = EXCLUDED.last_visit_source,
                last_visit_utm_source = EXCLUDED.last_visit_utm_source,
                last_visit_utm_medium = EXCLUDED.last_visit_utm_medium,
                last_visit_utm_campaign = EXCLUDED.last_visit_utm_campaign,
                last_visit_ad_click = EXCLUDED.last_visit_ad_click,
                attribution_ready = EXCLUDED.attribution_ready;
            """,
            orders
        )

        # After the orders: each refund's foreign key needs its order row.
        if refunds:
            execute_values(
                cur,
                """
                INSERT INTO fact_refunds (
                    refund_id, merchant_id, order_id, refund_timestamp, refund_date,
                    refund_amount, note
                )
                VALUES %s
                ON CONFLICT (merchant_id, refund_id) DO UPDATE SET
                    order_id = EXCLUDED.order_id,
                    refund_timestamp = EXCLUDED.refund_timestamp,
                    refund_date = EXCLUDED.refund_date,
                    refund_amount = EXCLUDED.refund_amount,
                    note = EXCLUDED.note;
                """,
                refunds
            )

        # --- 4. Seed Order Items ---
        execute_values(
            cur,
            """
            INSERT INTO fact_order_items (
                line_item_id, merchant_id, order_id, variant_id,
                quantity, unit_price, unit_cogs, line_discount, line_total_net
            )
            VALUES %s
            ON CONFLICT (merchant_id, line_item_id) DO UPDATE SET
                order_id = EXCLUDED.order_id,
                variant_id = EXCLUDED.variant_id,
                quantity = EXCLUDED.quantity,
                unit_price = EXCLUDED.unit_price,
                unit_cogs = EXCLUDED.unit_cogs,
                line_discount = EXCLUDED.line_discount,
                line_total_net = EXCLUDED.line_total_net;
            """,
            order_items
        )

        # --- 5. Seed Ad Spend (Meta + Google; TikTok in CAD for 1002) ---
        execute_values(
            cur,
            """
            INSERT INTO fact_ad_spend_daily (
                spend_id, merchant_id, spend_date, channel, campaign_id, campaign_name,
                ad_spend, currency, impressions, clicks, meta_reported_conv, meta_reported_rev
            )
            VALUES %s
            -- spend_id already contains the shop, channel, date and campaign
            -- id, so those four columns can't differ and are not updated.
            ON CONFLICT (spend_id) DO UPDATE SET
                campaign_name = EXCLUDED.campaign_name,
                ad_spend = EXCLUDED.ad_spend,
                currency = EXCLUDED.currency,
                impressions = EXCLUDED.impressions,
                clicks = EXCLUDED.clicks,
                meta_reported_conv = EXCLUDED.meta_reported_conv,
                meta_reported_rev = EXCLUDED.meta_reported_rev;
            """,
            fake_ad_spend(merchant_id, store_name, currency, shop_tz, now)
        )

    conn.commit()
    cur.close()
    # Plain text only: a Windows console (cp1253 etc.) can't print emoji and
    # would crash here, after the commit, making a good run look failed.
    print("Seed completed successfully with multi-tenant isolation and ON CONFLICT upsert rules.")


if __name__ == "__main__":
    setup_and_seed_database()
