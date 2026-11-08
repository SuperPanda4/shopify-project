import os
import requests
import psycopg2
from psycopg2.extras import execute_values
from datetime import datetime, timedelta
from dotenv import load_dotenv

load_dotenv()

SHOPIFY_DOMAIN = os.getenv("SHOPIFY_STORE_DOMAIN")
ACCESS_TOKEN = os.getenv("SHOPIFY_ADMIN_ACCESS_TOKEN")
API_VERSION = os.getenv("SHOPIFY_API_VERSION", "2024-04")
DATABASE_URL = os.getenv("DATABASE_URL")

HEADERS = {
    "X-Shopify-Access-Token": ACCESS_TOKEN,
    "Content-Type": "application/json"
}

def get_db_connection():
    return psycopg2.connect(DATABASE_URL)

def extract_and_load_orders(days_back=7):
    created_at_min = (datetime.utcnow() - timedelta(days=days_back)).isoformat()
    url = f"https://{SHOPIFY_DOMAIN}/admin/api/{API_VERSION}/orders.json?status=any&created_at_min={created_at_min}&limit=250"
    
    conn = get_db_connection()
    cur = conn.cursor()

    while url:
        response = requests.get(url, headers=HEADERS)
        response.raise_for_status()
        data = response.json()
        orders = data.get("orders", [])

        if not orders:
            break

        order_records = []
        for order in orders:
            customer_id = order.get("customer", {}).get("id") if order.get("customer") else None
            order_date = order["created_at"][:10]
            gross_sales = float(order.get("total_line_items_price", 0.00))
            discount_amount = float(order.get("total_discounts", 0.00))
            tax_amount = float(order.get("total_tax", 0.00))
            shipping_collected = float(order.get("total_shipping_price_set", {}).get("shop_money", {}).get("amount", 0.00))
            
            # Simple payment gateway estimation (2.9% + 0.30 standard Stripe/Shopify Pay rate)
            total_price = float(order.get("total_price", 0.00))
            est_fee = round((total_price * 0.029) + 0.30, 2) if total_price > 0 else 0.00
            
            is_first_order = order.get("customer", {}).get("orders_count", 1) == 1

            order_records.append((
                order["id"],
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
            order_id, customer_id, order_timestamp, order_date, 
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