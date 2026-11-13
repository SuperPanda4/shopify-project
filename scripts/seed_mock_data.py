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
                True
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
                shipping_cost, cogs_total, gateway_fee_est, is_first_order
            )
            VALUES %s
            ON CONFLICT (merchant_id, order_id) DO UPDATE SET
                financial_status = EXCLUDED.financial_status;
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
    print("✅ Seed completed successfully with multi-tenant isolation and ON CONFLICT upsert rules.")

if __name__ == "__main__":
    setup_and_seed_database()