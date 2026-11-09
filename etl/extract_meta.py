"""Meta (Facebook/Instagram) Ads -> fact_ad_spend_daily.

Run:  python -m etl.extract_meta [--days 30]

Required env vars (set in .env locally or GitHub Secrets in CI):
  META_ACCESS_TOKEN    system-user or long-lived token with the ads_read scope
  META_AD_ACCOUNT_ID   ad account id in act_1234567890 form
  MERCHANT_ID          dim_merchants.merchant_id this account belongs to (etl.db)
  DATABASE_URL         target Postgres (etl.db)
Optional:
  META_API_VERSION     defaults to v19.0
"""
import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from typing import List
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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
    # Token goes in a header, never the URL: URLs end up in HTTPError
    # messages, tracebacks and CI logs.
    headers = {"Authorization": f"Bearer {access_token}"}
    params = {
        "level": "campaign",
        "time_range": json.dumps({"since": start_date.isoformat(), "until": end_date.isoformat()}),
        "time_increment": 1,  # daily breakdown
        "fields": "campaign_id,campaign_name,spend,impressions,clicks,actions,action_values",
        "limit": 100,
    }

    rows: List[dict] = []
    while url:
        response = requests.get(url, headers=headers, params=params, timeout=60)
        if not response.ok:
            # Build our own error: raise_for_status() would embed the URL.
            # Meta puts a readable reason under {"error": {"message": ...}}.
            try:
                reason = response.json().get("error", {}).get("message")
            except ValueError:
                reason = None
            raise RuntimeError(
                f"Meta API error {response.status_code} "
                f"(channel={META}, account={ad_account_id}): {reason or 'no details'}"
            )
        payload = response.json()
        rows.extend(payload.get("data", []))
        url = _strip_access_token(payload.get("paging", {}).get("next"))
        params = None  # the "next" URL already carries every other parameter
    return rows


def _strip_access_token(url):
    """Remove any access_token query param Meta echoes into paging URLs.

    Auth is sent via the Authorization header, so the token is not needed in
    the URL and must not leak into logs if a later page request fails.
    """
    if not url:
        return url
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "access_token"]
    return urlunsplit(parts._replace(query=urlencode(query)))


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
