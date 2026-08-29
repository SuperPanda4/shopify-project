import os
import random
import psycopg2
from psycopg2.extras import execute_values
from faker import Faker
from datetime import datetime, timedelta
from dotenv import load_dotenv

load_dotenv()
fake = Faker()

DATABASE_URL = os.getenv("DATABASE_URL")

# --- 1. Full Production DDL Statements ---
DDL_QUERIES = """
CREATE TABLE IF NOT EXISTS dim_customers (
    customer_id BIGINT PRIMARY KEY,
    email_hash VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL,
    first_order_date DATE,
    total_orders_count INT DEFAULT 0,
    total_spend NUMERIC(10, 2) DEFAULT 0.00,
    country_code VARCHAR(2)
);

CREATE TABLE IF NOT EXISTS dim_products (
    variant_id BIGINT PRIMARY KEY,
    product_id BIGINT NOT NULL,
    title VARCHAR(255) NOT NULL,
    sku VARCHAR(100),
    retail_price NUMERIC(10, 2) NOT NULL,
    cogs NUMERIC(10, 2) DEFAULT 0.00,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS fact_orders (
    order_id BIGINT PRIMARY KEY,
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

CREATE TABLE IF NOT EXISTS fact_ad_spend_daily (
    spend_id VARCHAR(64) PRIMARY KEY,
    spend_date DATE NOT NULL,
    channel VARCHAR(32) DEFAULT 'Meta',
    campaign_id VARCHAR(64) NOT NULL,
    campaign_name VARCHAR(255) NOT NULL,
    ad_spend NUMERIC(10, 2) NOT NULL,
    impressions INT DEFAULT 0,
    clicks INT DEFAULT 0,
    meta_reported_conv INT DEFAULT 0,
    meta_reported_rev NUMERIC(10, 2) DEFAULT 0.00
);

-- Note: skipping fact_order_items for the mock data to keep the seed fast, 
-- but you can add it later for deeper product analytics.
"""

def setup_and_seed_database():
    print("Connecting to Neon database...")
    conn = psycopg2.connect(DATABASE_URL)
    cur = conn.cursor()

    print("Creating schema...")
    cur.execute(DDL_QUERIES)
    conn.commit()

    print("Seeding mock products...")
    products = []
    for i in range(1, 6):
        retail = round(random.uniform(20.0, 100.0), 2)
        cogs = round(retail * random.uniform(0.2, 0.4), 2)
        sku = f"SKU-{fake.random_int(min=1000, max=9999)}"
        products.append((i, i*10, f"Mock Product {i}", sku, retail, cogs))
    
    execute_values(cur, "INSERT INTO dim_products (variant_id, product_id, title, sku, retail_price, cogs) VALUES %s ON CONFLICT DO NOTHING", products)

    print("Seeding mock customers and orders...")
    end_date = datetime.utcnow()
    customers = []
    orders = []

    for i in range(1, 201):
        customer_id = fake.random_int(min=1000, max=9999)
        order_date_obj = end_date - timedelta(days=random.randint(0, 30))
        
        retail = round(random.uniform(20.0, 150.0), 2)
        customers.append((customer_id, fake.sha256()[:64], order_date_obj, order_date_obj.date(), 1, retail, fake.country_code()))
        
        cogs_total = round(retail * 0.3, 2)
        gateway_fee = round((retail * 0.029) + 0.30, 2)
        tax = round(retail * 0.20, 2)
        shipping_collected = 5.00
        shipping_cost = 4.50
        
        status = random.choices(["paid", "refunded"], weights=[0.9, 0.1])[0]
        refund = retail if status == "refunded" else 0.00
        
        orders.append((
            fake.random_int(min=10000, max=99999), customer_id, order_date_obj, order_date_obj.date(),
            status, retail, 0.00, refund, tax, shipping_collected, shipping_cost, cogs_total, gateway_fee, True
        ))

    execute_values(cur, "INSERT INTO dim_customers (customer_id, email_hash, created_at, first_order_date, total_orders_count, total_spend, country_code) VALUES %s ON CONFLICT DO NOTHING", customers)
    execute_values(cur, "INSERT INTO fact_orders (order_id, customer_id, order_timestamp, order_date, financial_status, gross_sales, discount_amount, refund_amount, tax_amount, shipping_collected, shipping_cost, cogs_total, gateway_fee_est, is_first_order) VALUES %s ON CONFLICT DO NOTHING", orders)

    print("Seeding mock Meta Ad spend...")
    ad_spend = []
    for days_ago in range(31):
        spend_date = (end_date - timedelta(days=days_ago)).date()
        daily_spend = round(random.uniform(50.0, 200.0), 2)
        impressions = int(daily_spend * random.uniform(80, 120))
        clicks = int(impressions * 0.02)
        meta_conv = int(clicks * 0.05)
        meta_rev = round(meta_conv * random.uniform(30.0, 80.0), 2)
        
        ad_spend.append((
            f"{spend_date}_CAMP123", spend_date, "Meta", "CAMP123", "Prospecting - Broad", 
            daily_spend, impressions, clicks, meta_conv, meta_rev
        ))
    
    execute_values(cur, "INSERT INTO fact_ad_spend_daily (spend_id, spend_date, channel, campaign_id, campaign_name, ad_spend, impressions, clicks, meta_reported_conv, meta_reported_rev) VALUES %s ON CONFLICT DO NOTHING", ad_spend)

    conn.commit()
    cur.close()
    conn.close()
    print("✅ Database successfully seeded with 30 days of production-ready mock data!")

if __name__ == "__main__":
    setup_and_seed_database()