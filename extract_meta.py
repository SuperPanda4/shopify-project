import os
import requests
import psycopg2
from psycopg2.extras import execute_values
from datetime import datetime, timedelta
from dotenv import load_dotenv

load_dotenv()

ACCESS_TOKEN = os.getenv("META_ACCESS_TOKEN")
AD_ACCOUNT_ID = os.getenv("META_AD_ACCOUNT_ID")
API_VERSION = os.getenv("META_API_VERSION", "v19.0")
DATABASE_URL = os.getenv("DATABASE_URL")

def get_db_connection():
    return psycopg2.connect(DATABASE_URL)

def extract_and_load_meta_spend(days_back=7):
    end_date = datetime.utcnow().date()
    start_date = end_date - timedelta(days=days_back)
    
    url = f"https://graph.facebook.com/{API_VERSION}/{AD_ACCOUNT_ID}/insights"
    
    params = {
        "access_token": ACCESS_TOKEN,
        "level": "campaign",
        "time_range": f"{{'since':'{start_date.isoformat()}','until':'{end_date.isoformat()}'}}",
        "time_increment": 1, # Daily breakdown
        "fields": "campaign_id,campaign_name,spend,impressions,clicks,actions,action_values",
        "limit": 100
    }

    conn = get_db_connection()
    cur = conn.cursor()

    while url:
        response = requests.get(url, params=params)
        response.raise_for_status()
        res_data = response.json()
        insights = res_data.get("data", [])

        if not insights:
            break

        records = []
        for row in insights:
            spend_date = row["date_start"]
            campaign_id = row["campaign_id"]
            spend_id = f"{spend_date}_{campaign_id}"
            ad_spend = float(row.get("spend", 0.00))
            impressions = int(row.get("impressions", 0))
            clicks = int(row.get("clicks", 0))

            # Parse attributed purchases from actions array
            conversions = 0
            for action in row.get("actions", []):
                if action.get("action_type") in ["purchase", "omni_purchase"]:
                    conversions = int(action.get("value", 0))
                    break

            # Parse attributed revenue
            revenue = 0.00
            for val in row.get("action_values", []):
                if val.get("action_type") in ["purchase", "omni_purchase"]:
                    revenue = float(val.get("value", 0.00))
                    break

            records.append((
                spend_id,
                spend_date,
                "Meta",
                campaign_id,
                row.get("campaign_name", "Unknown Campaign"),
                ad_spend,
                impressions,
                clicks,
                conversions,
                revenue
            ))

        upsert_query = """
        INSERT INTO fact_ad_spend_daily (
            spend_id, spend_date, channel, campaign_id, campaign_name,
            ad_spend, impressions, clicks, meta_reported_conv, meta_reported_rev
        ) VALUES %s
        ON CONFLICT (spend_id) DO UPDATE SET
            ad_spend = EXCLUDED.ad_spend,
            impressions = EXCLUDED.impressions,
            clicks = EXCLUDED.clicks,
            meta_reported_conv = EXCLUDED.meta_reported_conv,
            meta_reported_rev = EXCLUDED.meta_reported_rev;
        """
        execute_values(cur, upsert_query, records)
        conn.commit()

        # Handle Meta paging
        url = res_data.get("paging", {}).get("next")
        params = {} # params already embedded in next URL

    cur.close()
    conn.close()
    print(f"Meta spend sync complete for the last {days_back} days.")

if __name__ == "__main__":
    extract_and_load_meta_spend(days_back=30)