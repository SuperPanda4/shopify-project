"""Create the schema and seed fake multi-tenant data into the test database.

Run:  python scripts/seed_mock_data.py   (also nightly via .github/workflows/daily_seed.yml)

Required env vars (set in .env locally or GitHub Secrets in CI):
  TEST_DATABASE_URL   test Postgres to seed (repo secret used by daily_seed.yml)
Fallback:
  DATABASE_URL        used only if TEST_DATABASE_URL is unset. Never point this
                      at production when running the seed.
"""
import os
import random
import psycopg2
from psycopg2.extras import execute_values
from faker import Faker
from datetime import datetime, timedelta
from dotenv import load_dotenv

load_dotenv()
fake = Faker()

# Point to TEST_DATABASE_URL first to protect production
DATABASE_URL = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")

DDL_QUERIES = """
CREATE TABLE IF NOT EXISTS dim_merchants (
    merchant_id BIGINT PRIMARY KEY,
    store_name VARCHAR(255) NOT NULL,
    myshopify_domain VARCHAR(255) UNIQUE NOT NULL,
    currency VARCHAR(3) DEFAULT 'USD',
    timezone VARCHAR(64) DEFAULT 'UTC',
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS dim_customers (
    customer_id BIGINT PRIMARY KEY,
    merchant_id BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    email_hash VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL,
    first_order_date DATE,
    total_orders_count INT DEFAULT 0,
    total_spend NUMERIC(10, 2) DEFAULT 0.00,
    country_code VARCHAR(2)
);

CREATE TABLE IF NOT EXISTS dim_products (
    variant_id BIGINT PRIMARY KEY,
    merchant_id BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    product_id BIGINT NOT NULL,
    title VARCHAR(255) NOT NULL,
    sku VARCHAR(100),
    retail_price NUMERIC(10, 2) NOT NULL,
    cogs NUMERIC(10, 2) DEFAULT 0.00,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS fact_orders (
    order_id BIGINT PRIMARY KEY,
    merchant_id BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    customer_id BIGINT REFERENCES dim_customers(customer_id),
    order_timestamp TIMESTAMPTZ NOT NULL,
    order_date DATE NOT NULL,
    financial_status VARCHAR(32),
    gross_sales NUMERIC(10, 2) NOT NULL,
    discount_amount NUMERIC(10, 2) DEFAULT 0.00,
    refund_amount NUMERIC(10, 2) DEFAULT 0.00,
    tax_amount NUMERIC(10, 2) DEFAULT 0.00,
    shipping_collected NUMERIC(10, 2) DEFAULT 0.00,
    shipping_cost NUMERIC(10, 2) DEFAULT 0.00,
    cogs_total NUMERIC(10, 2) DEFAULT 0.00,
    gateway_fee_est NUMERIC(10, 2) DEFAULT 0.00,
    is_first_order BOOLEAN DEFAULT FALSE
);

CREATE TABLE IF NOT EXISTS fact_order_items (
    line_item_id        BIGINT PRIMARY KEY,
    merchant_id         BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    order_id            BIGINT REFERENCES fact_orders(order_id) ON DELETE CASCADE,
    variant_id          BIGINT REFERENCES dim_products(variant_id),
    quantity            INT NOT NULL,
    unit_price          NUMERIC(10, 2) NOT NULL,
    unit_cogs           NUMERIC(10, 2) DEFAULT 0.00,
    line_discount       NUMERIC(10, 2) DEFAULT 0.00,
    line_total_net      NUMERIC(10, 2) NOT NULL
);

CREATE TABLE IF NOT EXISTS fact_ad_spend_daily (
    spend_id VARCHAR(64) PRIMARY KEY,
    merchant_id BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    spend_date DATE NOT NULL,
    channel VARCHAR(32) DEFAULT 'Meta',
    campaign_id VARCHAR(64) NOT NULL,
    campaign_name VARCHAR(255) NOT NULL,
    ad_spend NUMERIC(10, 2) NOT NULL,
    impressions INT DEFAULT 0,
    clicks INT DEFAULT 0,
    meta_reported_conv INT DEFAULT 0,
    meta_reported_rev NUMERIC(10, 2) DEFAULT 0.00,
    load_ts TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_orders_date ON fact_orders(order_date);
CREATE INDEX IF NOT EXISTS idx_spend_date ON fact_ad_spend_daily(spend_date);
CREATE INDEX IF NOT EXISTS idx_order_items_merchant ON fact_order_items (merchant_id);
"""

def setup_and_seed_database():
    if not DATABASE_URL:
        raise ValueError("DATABASE_URL / TEST_DATABASE_URL not found in environment.")

    print(f"Connecting to database...")
    conn = psycopg2.connect(DATABASE_URL)
    cur = conn.cursor()

    print("Running DDL migration with multi-tenant architecture...")
    cur.execute(DDL_QUERIES)
    conn.commit()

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
    conn.close()
    print("✅ Seed completed successfully with multi-tenant isolation and ON CONFLICT upsert rules.")

if __name__ == "__main__":
    setup_and_seed_database()