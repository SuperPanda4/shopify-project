import os
import random
import sys
from pathlib import Path

import psycopg2
from psycopg2.extras import execute_values
from faker import Faker
from datetime import datetime, timedelta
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
            myshopify_domain = EXCLUDED.myshopify_domain;
        """,
        merchants
    )

    end_date = datetime.utcnow()

    for merchant_id, store_name, _, _, _ in merchants:
        print(f"Seeding data for merchant {merchant_id} ({store_name})...")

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
            ON CONFLICT (variant_id) DO UPDATE SET
                retail_price = EXCLUDED.retail_price,
                cogs = EXCLUDED.cogs;
            """,
            products
        )

        # --- 3. Seed Customers & Orders ---
        customers = []
        orders = []

        for _ in range(75):
            customer_id = int(f"{merchant_id}{fake.random_int(min=1000, max=9999)}")
            order_date_obj = end_date - timedelta(days=random.randint(0, 30))
            retail = round(random.uniform(30.0, 160.0), 2)

            customers.append((
                customer_id,
                merchant_id,
                fake.sha256()[:64],
                order_date_obj,
                order_date_obj.date(),
                1,
                retail,
                fake.country_code()
            ))

            cogs_total = round(retail * 0.32, 2)
            gateway_fee = round((retail * 0.029) + 0.30, 2)
            tax = round(retail * 0.08, 2)
            shipping_collected = 6.00
            shipping_cost = 5.20

            status = random.choices(["paid", "refunded"], weights=[0.92, 0.08])[0]
            refund = retail if status == "refunded" else 0.00
            order_id = int(f"{merchant_id}{fake.random_int(min=10000, max=99999)}")

            orders.append((
                order_id,
                merchant_id,
                customer_id,
                order_date_obj,
                order_date_obj.date(),
                status,
                retail,
                0.00,
                refund,
                tax,
                shipping_collected,
                shipping_cost,
                cogs_total,
                gateway_fee,
                True
            ))

        execute_values(
            cur,
            """
            INSERT INTO dim_customers (customer_id, merchant_id, email_hash, created_at, first_order_date, total_orders_count, total_spend, country_code)
            VALUES %s
            ON CONFLICT (customer_id) DO UPDATE SET
                total_spend = EXCLUDED.total_spend,
                total_orders_count = EXCLUDED.total_orders_count;
            """,
            customers
        )

        execute_values(
            cur,
            """
            INSERT INTO fact_orders (
                order_id, merchant_id, customer_id, order_timestamp, order_date, financial_status,
                gross_sales, discount_amount, refund_amount, tax_amount, shipping_collected,
                shipping_cost, cogs_total, gateway_fee_est, is_first_order
            )
            VALUES %s
            ON CONFLICT (order_id) DO UPDATE SET
                financial_status = EXCLUDED.financial_status,
                refund_amount = EXCLUDED.refund_amount;
            """,
            orders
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
            ON CONFLICT (line_item_id) DO UPDATE SET
                quantity = EXCLUDED.quantity,
                line_total_net = EXCLUDED.line_total_net;
            """,
            order_items
        )

        # --- 5. Seed Ad Spend ---
        ad_spend = []
        for days_ago in range(31):
            spend_date = (end_date - timedelta(days=days_ago)).date()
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
                impressions,
                clicks,
                meta_conv,
                meta_rev
            ))

        execute_values(
            cur,
            """
            INSERT INTO fact_ad_spend_daily (
                spend_id, merchant_id, spend_date, channel, campaign_id, campaign_name,
                ad_spend, impressions, clicks, meta_reported_conv, meta_reported_rev
            )
            VALUES %s
            ON CONFLICT (spend_id) DO UPDATE SET
                ad_spend = EXCLUDED.ad_spend,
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