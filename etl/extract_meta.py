"""Meta (Facebook/Instagram) Ads -> fact_ad_spend_daily.

Run:  python -m etl.extract_meta [--days 30]
"""
import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from typing import List

import requests

from etl.ad_spend import META, AdSpendRow, to_count, to_date, to_money, upsert_ad_spend
from etl.db import get_db_connection, get_merchant_id

PURCHASE_ACTIONS = ("purchase", "omni_purchase")


def _first_action_value(actions, wanted=PURCHASE_ACTIONS):
    for action in actions or []:
        if action.get("action_type") in wanted:
            return action.get("value")
    return None


def normalize_meta_rows(insights: List[dict], merchant_id: int) -> List[AdSpendRow]:
    """Map Meta /insights rows (level=campaign, time_increment=1) to AdSpendRow."""
    return [
        AdSpendRow(
            merchant_id=merchant_id,
            spend_date=to_date(row["date_start"]),
            channel=META,
            campaign_id=str(row["campaign_id"]),
            campaign_name=row.get("campaign_name") or "Unknown Campaign",
            ad_spend=to_money(row.get("spend")),
            impressions=to_count(row.get("impressions")),
            clicks=to_count(row.get("clicks")),
            platform_conversions=to_count(_first_action_value(row.get("actions"))),
            platform_revenue=to_money(_first_action_value(row.get("action_values"))),
        )
        for row in insights
    ]


def fetch_meta_insights(start_date, end_date) -> List[dict]:
    access_token = os.environ["META_ACCESS_TOKEN"]
    ad_account_id = os.environ["META_AD_ACCOUNT_ID"]  # e.g. act_1234567890
    api_version = os.getenv("META_API_VERSION", "v19.0")

    url = f"https://graph.facebook.com/{api_version}/{ad_account_id}/insights"
    params = {
        "access_token": access_token,
        "level": "campaign",
        "time_range": json.dumps({"since": start_date.isoformat(), "until": end_date.isoformat()}),
        "time_increment": 1,  # daily breakdown
        "fields": "campaign_id,campaign_name,spend,impressions,clicks,actions,action_values",
        "limit": 100,
    }

    rows: List[dict] = []
    while url:
        response = requests.get(url, params=params, timeout=60)
        response.raise_for_status()
        payload = response.json()
        rows.extend(payload.get("data", []))
        url = payload.get("paging", {}).get("next")
        params = None  # the "next" URL already carries every parameter
    return rows


def run(days_back: int = 7) -> int:
    merchant_id = get_merchant_id()
    end_date = datetime.now(timezone.utc).date()
    start_date = end_date - timedelta(days=days_back)

    rows = normalize_meta_rows(fetch_meta_insights(start_date, end_date), merchant_id)
    conn = get_db_connection()
    try:
        written = upsert_ad_spend(conn, rows)
    finally:
        conn.close()
    print(f"Meta: upserted {written} rows ({start_date} -> {end_date}).")
    return written


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=30, help="days of history to sync")
    run(days_back=parser.parse_args().days)
