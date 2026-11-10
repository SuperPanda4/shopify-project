"""Shopify Admin API orders -> fact_orders.

Run:  python -m etl.extract_shopify
"""
import os
import requests
from psycopg2.extras import execute_values
from datetime import datetime, timedelta

# Shared helpers: DB connection from DATABASE_URL, tenant id from MERCHANT_ID.
from etl.db import get_db_connection, get_merchant_id

SHOPIFY_DOMAIN = os.getenv("SHOPIFY_STORE_DOMAIN")
ACCESS_TOKEN = os.getenv("SHOPIFY_ADMIN_ACCESS_TOKEN")
API_VERSION = os.getenv("SHOPIFY_API_VERSION", "2024-04")

HEADERS = {
    "X-Shopify-Access-Token": ACCESS_TOKEN,
    "Content-Type": "application/json"
}

def extract_and_load_orders(days_back=7):
    # Tenant this store belongs to. fact_orders.merchant_id is NOT NULL and
    # every row must carry it, or the insert fails / data loses its tenant.
    merchant_id = get_merchant_id()

    created_at_min = (datetime.utcnow() - timedelta(days=days_back)).isoformat()
    url = f"https://{SHOPIFY_DOMAIN}/admin/api/{API_VERSION}/orders.json?status=any&created_at_min={created_at_min}&limit=250"

    conn = get_db_connection()
    cur = conn.cursor()

    while url:
        # timeout so a stalled Shopify call cannot hang the job forever
        response = requests.get(url, headers=HEADERS, timeout=60)
        response.raise_for_status()
        data = response.json()
        orders = data.get("orders", [])

        if not orders:
            break

        order_records = []
        for order in orders:
            # Guest checkouts arrive as "customer": null. order.get("customer", {})
            # would then return None (the key exists), so `or {}` normalizes both
            # "missing" and "null" to an empty dict and the sync never crashes.
            # A guest order loads with customer_id = NULL (allowed by fact_orders).
            customer = order.get("customer") or {}
            customer_id = customer.get("id")
            order_date = order["created_at"][:10]
            gross_sales = float(order.get("total_line_items_price", 0.00))
            discount_amount = float(order.get("total_discounts", 0.00))
            tax_amount = float(order.get("total_tax", 0.00))
            shipping_collected = float(order.get("total_shipping_price_set", {}).get("shop_money", {}).get("amount", 0.00))
            
            # Simple payment gateway estimation (2.9% + 0.30 standard Stripe/Shopify Pay rate)
            total_price = float(order.get("total_price", 0.00))
            est_fee = round((total_price * 0.029) + 0.30, 2) if total_price > 0 else 0.00
            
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
                0.00, # refund_amount updated via webhook or separate refund sync
                tax_amount,
                shipping_collected,
                est_fee,
                is_first_order
            ))

        # Upsert into PostgreSQL
        upsert_query = """
        INSERT INTO fact_orders (
            order_id, merchant_id, customer_id, order_timestamp, order_date,
            financial_status, gross_sales, discount_amount, refund_amount, 
            tax_amount, shipping_collected, gateway_fee_est, is_first_order
        ) VALUES %s
        ON CONFLICT (order_id) DO UPDATE SET
            financial_status = EXCLUDED.financial_status,
            gross_sales = EXCLUDED.gross_sales,
            discount_amount = EXCLUDED.discount_amount,
            tax_amount = EXCLUDED.tax_amount;
        """
        execute_values(cur, upsert_query, order_records)
        conn.commit()

        # Handle Shopify cursor pagination
        link_header = response.headers.get("Link")
        url = None
        if link_header:
            links = link_header.split(",")
            for link in links:
                if 'rel="next"' in link:
                    url = link.split(";")[0].strip("<> ")

    cur.close()
    conn.close()
    print(f"Shopify sync complete for the last {days_back} days.")

if __name__ == "__main__":
    extract_and_load_orders(days_back=30)