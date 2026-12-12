import os
import random
import sys
from pathlib import Path

import psycopg2
from psycopg2.extras import execute_values
from faker import Faker
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

# The schema comes from the migration runner (scripts/migrate.py), which
# applies sql/tables.sql and sql/repeatable/*.sql (post-launch:
# sql/migrations/V*.sql). This script no longer keeps its own copy of the
# table DDL, so the test DB can never drift from the real schema. Make
# scripts/ importable however this file is started.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from migrate import run_migrations, to_direct_dsn  # noqa: E402

load_dotenv()
fake = Faker()

# The seed writes fake data AND runs the migration runner, so it may only
# ever touch the test database. There is deliberately NO fallback to
# DATABASE_URL (the ETL/production database): if TEST_DATABASE_URL is
# missing, the seed stops (docs/rules.md section 1).
TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

# Google Ads campaign of the seed (spend rows in section 5). Its id is also
# the orders' utm_campaign, because the Google tracking template we tell
# merchants to use sends the campaign id ({campaignid}), not its name.
GOOGLE_CAMPAIGN_ID = "CAMP03"


def pick_visit(merchant_id, store_name):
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
    """
    kinds = [
        # (weight, source, utm_source, utm_medium, utm_campaign, ready)
        (22, "Google", "google", "cpc", GOOGLE_CAMPAIGN_ID, True),          # Google
        (25, "Facebook", "facebook", "paid",
         f"{store_name} - Retargeting & Lookalike", True),                   # Meta
        (15, "Google", None, None, None, True),                              # Other: unpaid search
        (10, "Klaviyo", "klaviyo", "email", "Weekly newsletter", True),     # Other: email
        (13, "direct", None, None, None, True),                              # Other: typed address
        (5, "Facebook", None, None, None, True),                             # Other: ad without UTM tags
        (7, None, None, None, None, None),                                   # Unknown: no visit data
        (3, None, None, None, None, False),                                  # Unknown: not ready yet
    ]
    # Merchant 1002 also runs TikTok ads (its CAD account, section 5), so
    # some of its orders come from tagged TikTok links. utm_campaign is the
    # campaign's full name, as TikTok's __CAMPAIGN_NAME__ sends it, the same
    # name as the TikTok spend rows below.
    if merchant_id == 1002:
        kinds.append((6, "TikTok", "tiktok", "paid",
                      f"{store_name} - TikTok Spark Ads (CAD account)", True))  # TikTok
    weights = [k[0] for k in kinds]
    return random.choices(kinds, weights=weights)[0][1:]


def setup_and_seed_database():
    if not TEST_DATABASE_URL:
        raise ValueError(
            "TEST_DATABASE_URL is not set. The seed never falls back to DATABASE_URL "
            "(see README 'Environment Variables')."
        )

    print(f"Connecting to database...")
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
    """Apply the schema, then insert the fake multi-tenant data on `conn`."""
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

    # Timezone-aware "now" in UTC: order/refund timestamps are real instants
    # (TIMESTAMPTZ), and their business dates are derived per merchant below.
    end_date = datetime.now(timezone.utc)

    for merchant_id, store_name, _, currency, tz_name in merchants:
        print(f"Seeding data for merchant {merchant_id} ({store_name})...")
        # order_date / refund_date are the merchant's LOCAL dates (same rule
        # as etl/extract_shopify.py), not the UTC date of the timestamp.
        shop_tz = ZoneInfo(tz_name)

        # --- 2. Seed Products ---
        products = []
        for i in range(1, 6):
            variant_id = int(f"{merchant_id}{i}")
            product_id = int(f"{merchant_id}{i*10}")
            retail = round(random.uniform(25.0, 120.0), 2)
            cogs = round(retail * random.uniform(0.25, 0.40), 2)
            sku = f"SKU-{merchant_id}-{fake.random_int(min=100, max=999)}"
            products.append((variant_id, merchant_id, product_id, f"{store_name} Item {i}", sku, retail, cogs))

        execute_values(
            cur,
            """
            INSERT INTO dim_products (variant_id, merchant_id, product_id, title, sku, retail_price, cogs)
            VALUES %s
            ON CONFLICT (merchant_id, variant_id) DO UPDATE SET
                retail_price = EXCLUDED.retail_price,
                cogs = EXCLUDED.cogs;
            """,
            products
        )

        # --- 3. Seed Customers & Orders ---
        customers = []
        orders = []
        refunds = []

        # Distinct ids within this batch: a duplicate key inside one
        # INSERT ... ON CONFLICT DO UPDATE statement is an error
        # ("cannot affect row a second time"), so sample without replacement.
        customer_suffixes = random.sample(range(1000, 10000), 75)
        order_suffixes = random.sample(range(10000, 100000), 75)

        for customer_suffix, order_suffix in zip(customer_suffixes, order_suffixes):
            customer_id = int(f"{merchant_id}{customer_suffix}")
            order_ts = end_date - timedelta(days=random.randint(0, 30), minutes=random.randint(0, 1439))
            retail = round(random.uniform(30.0, 160.0), 2)

            # Lifetime metrics (first order, order count, spend) are no longer
            # stored here; view_customer_metrics derives them from the facts.
            customers.append((
                customer_id,
                merchant_id,
                fake.sha256()[:64],
                order_ts,
                fake.country_code()
            ))

            cogs_total = round(retail * 0.32, 2)
            gateway_fee = round((retail * 0.029) + 0.30, 2)
            tax = round(retail * 0.08, 2)
            shipping_collected = 6.00
            shipping_cost = 5.20

            status = random.choices(
                ["paid", "partially_refunded", "refunded"], weights=[0.86, 0.06, 0.08]
            )[0]
            order_id = int(f"{merchant_id}{order_suffix}")

            # Where the buyer came from. The seed fakes a single visit, so
            # the first visit (what found the buyer) is the same as the last
            # (what closed the sale). No ad click id: Shopify drops the
            # landing page's query string, so real orders almost never have
            # one either (see R__view_channel_summary.sql).
            source, utm_source, utm_medium, utm_campaign, ready = pick_visit(merchant_id, store_name)
            visit = (source, utm_source, utm_medium, utm_campaign, None)

            orders.append((
                order_id,
                merchant_id,
                customer_id,
                order_ts,
                order_ts.astimezone(shop_tz).date(),
                status,
                retail,
                0.00,
                tax,
                shipping_collected,
                shipping_cost,
                cogs_total,
                gateway_fee,
                *visit,   # first_visit_* (5 columns)
                *visit,   # last_visit_*  (5 columns)
                ready,    # attribution_ready
            ))

            # Refunds are their own rows, dated when the money went back
            # (1-10 days after the order, never in the future). A refunded
            # order returns everything; a partial refund 30-50%.
            if status != "paid":
                refund_ts = min(order_ts + timedelta(days=random.randint(1, 10)), end_date)
                amount = retail if status == "refunded" else round(retail * random.uniform(0.3, 0.5), 2)
                refunds.append((
                    int(f"{order_id}1"),
                    merchant_id,
                    order_id,
                    refund_ts,
                    refund_ts.astimezone(shop_tz).date(),
                    amount,
                    random.choice(["damaged", "wrong size", None]),
                ))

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
                financial_status = EXCLUDED.financial_status,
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
                    refund_amount = EXCLUDED.refund_amount,
                    refund_date = EXCLUDED.refund_date;
                """,
                refunds
            )

        # --- 4. Seed Order Items ---
        order_items = []
        
        for order in orders:
            order_id = order[0]
            num_items = random.randint(1, 3)
            selected_products = random.sample(products, num_items)
            
            for index, prod in enumerate(selected_products):
                variant_id = prod[0]
                unit_price = prod[5]
                unit_cogs = prod[6]
                
                quantity = random.randint(1, 2)
                line_total_net = round(unit_price * quantity, 2)
                line_item_id = int(f"{order_id}{index}")
                
                order_items.append((
                    line_item_id,
                    merchant_id,
                    order_id,
                    variant_id,
                    quantity,
                    unit_price,
                    unit_cogs,
                    0.00,
                    line_total_net
                ))

        execute_values(
            cur,
            """
            INSERT INTO fact_order_items (
                line_item_id, merchant_id, order_id, variant_id, 
                quantity, unit_price, unit_cogs, line_discount, line_total_net
            )
            VALUES %s
            ON CONFLICT (merchant_id, line_item_id) DO UPDATE SET
                quantity = EXCLUDED.quantity,
                line_total_net = EXCLUDED.line_total_net;
            """,
            order_items
        )

        # --- 5. Seed Ad Spend ---
        ad_spend = []
        for days_ago in range(31):
            spend_date = (end_date.astimezone(shop_tz) - timedelta(days=days_ago)).date()
            daily_spend = round(random.uniform(60.0, 220.0), 2)
            impressions = int(daily_spend * random.uniform(85, 115))
            clicks = int(impressions * 0.022)
            meta_conv = int(clicks * 0.045)
            meta_rev = round(meta_conv * random.uniform(35.0, 75.0), 2)
            spend_id = f"{merchant_id}_{spend_date}_CAMP01"

            ad_spend.append((
                spend_id,
                merchant_id,
                spend_date,
                "Meta",
                "CAMP01",
                f"{store_name} - Retargeting & Lookalike",
                daily_spend,
                currency,  # same as the shop: netted in view_daily_summary
                impressions,
                clicks,
                meta_conv,
                meta_rev
            ))

            # Google Ads search campaign, billed in the shop's currency, so
            # the Google row of view_channel_summary gets spend to set
            # against its tagged orders (MER, CAC, cost per order).
            # spend_id follows etl/ad_spend.py: <merchant>_<channel>_<date>_<campaign>.
            google_spend = round(random.uniform(30.0, 110.0), 2)
            google_impr = int(google_spend * random.uniform(40, 60))
            google_clicks = int(google_impr * 0.04)
            google_conv = int(google_clicks * 0.05)
            ad_spend.append((
                f"{merchant_id}_Google_{spend_date}_{GOOGLE_CAMPAIGN_ID}",
                merchant_id,
                spend_date,
                "Google",
                GOOGLE_CAMPAIGN_ID,
                f"{store_name} - Search",
                google_spend,
                currency,
                google_impr,
                google_clicks,
                google_conv,  # meta_reported_* hold every platform's numbers
                round(google_conv * random.uniform(40.0, 80.0), 2),
            ))

            # Merchant 1002 also runs a small TikTok account billed in CAD,
            # so the test DB exercises the foreign-currency path of
            # view_daily_summary (shown in foreign_ad_spend, not netted).
            if merchant_id == 1002 and days_ago % 3 == 0:
                tiktok_spend = round(random.uniform(15.0, 40.0), 2)
                ad_spend.append((
                    f"{merchant_id}_TikTok_{spend_date}_CAMP02",
                    merchant_id,
                    spend_date,
                    "TikTok",
                    "CAMP02",
                    f"{store_name} - TikTok Spark Ads (CAD account)",
                    tiktok_spend,
                    "CAD",
                    int(tiktok_spend * 300),
                    int(tiktok_spend * 4),
                    0,
                    0.00
                ))

        execute_values(
            cur,
            """
            INSERT INTO fact_ad_spend_daily (
                spend_id, merchant_id, spend_date, channel, campaign_id, campaign_name,
                ad_spend, currency, impressions, clicks, meta_reported_conv, meta_reported_rev
            )
            VALUES %s
            ON CONFLICT (spend_id) DO UPDATE SET
                ad_spend = EXCLUDED.ad_spend,
                currency = EXCLUDED.currency,
                impressions = EXCLUDED.impressions,
                clicks = EXCLUDED.clicks,
                meta_reported_conv = EXCLUDED.meta_reported_conv,
                meta_reported_rev = EXCLUDED.meta_reported_rev;
            """,
            ad_spend
        )

    conn.commit()
    cur.close()
    # Plain text only: a Windows console (cp1253 etc.) can't print emoji and
    # would crash here, after the commit, making a good run look failed.
    print("Seed completed successfully with multi-tenant isolation and ON CONFLICT upsert rules.")

if __name__ == "__main__":
    setup_and_seed_database()
