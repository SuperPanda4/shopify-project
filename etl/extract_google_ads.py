"""Google Ads -> fact_ad_spend_daily.

Uses the Google Ads API REST interface (googleAds:searchStream) with a GAQL
query, so the only dependency is `requests`.
Docs: https://developers.google.com/google-ads/api/docs/reporting/overview

Run:  python -m etl.extract_google_ads [--days 30]

Required env vars (see README "Environment Variables"):
  GOOGLE_ADS_DEVELOPER_TOKEN   from the Google Ads API Center of your manager account
  GOOGLE_ADS_CLIENT_ID         OAuth2 client (Google Cloud console)
  GOOGLE_ADS_CLIENT_SECRET
  GOOGLE_ADS_REFRESH_TOKEN     OAuth2 refresh token with the adwords scope
  GOOGLE_ADS_CUSTOMER_ID       the ad account to report on, digits only
Optional:
  GOOGLE_ADS_LOGIN_CUSTOMER_ID manager (MCC) account ID, if access is via an MCC
  GOOGLE_ADS_API_VERSION       defaults to v26; versions sunset ~1 year after release
  GOOGLE_ADS_API_BASE_URL      defaults to https://googleads.googleapis.com
  GOOGLE_OAUTH_TOKEN_URL       defaults to https://oauth2.googleapis.com/token
"""
import argparse
import os
from datetime import datetime, timedelta, timezone
from typing import List

import requests

from etl.ad_spend import GOOGLE_ADS, AdSpendRow, to_count, to_currency, to_date, to_money, upsert_ad_spend
from etl.db import get_db_connection, get_merchant_id

API_BASE_URL = os.getenv("GOOGLE_ADS_API_BASE_URL", "https://googleads.googleapis.com").rstrip("/")
TOKEN_URL = os.getenv("GOOGLE_OAUTH_TOKEN_URL", "https://oauth2.googleapis.com/token")

GAQL = """
SELECT
  segments.date,
  customer.currency_code,
  campaign.id,
  campaign.name,
  metrics.cost_micros,
  metrics.impressions,
  metrics.clicks,
  metrics.conversions,
  metrics.conversions_value
FROM campaign
WHERE segments.date BETWEEN '{start}' AND '{end}'
"""


def _digits(value: str) -> str:
    return value.replace("-", "").strip()


def get_access_token() -> str:
    response = requests.post(
        TOKEN_URL,
        data={
            "client_id": os.environ["GOOGLE_ADS_CLIENT_ID"],
            "client_secret": os.environ["GOOGLE_ADS_CLIENT_SECRET"],
            "refresh_token": os.environ["GOOGLE_ADS_REFRESH_TOKEN"],
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    response.raise_for_status()
    return response.json()["access_token"]


def fetch_google_ads_rows(start_date, end_date) -> List[dict]:
    """Return the flattened `results` of a searchStream call."""
    api_version = os.getenv("GOOGLE_ADS_API_VERSION", "v26")
    customer_id = _digits(os.environ["GOOGLE_ADS_CUSTOMER_ID"])

    headers = {
        "Authorization": f"Bearer {get_access_token()}",
        "developer-token": os.environ["GOOGLE_ADS_DEVELOPER_TOKEN"],
        "Content-Type": "application/json",
    }
    login_customer_id = os.getenv("GOOGLE_ADS_LOGIN_CUSTOMER_ID")
    if login_customer_id:
        headers["login-customer-id"] = _digits(login_customer_id)

    url = f"{API_BASE_URL}/{api_version}/customers/{customer_id}/googleAds:searchStream"
    query = GAQL.format(start=start_date.isoformat(), end=end_date.isoformat())
    response = requests.post(url, headers=headers, json={"query": query}, timeout=120)
    if not response.ok:
        # Google returns a detailed error body; surface it instead of a bare 400.
        raise RuntimeError(f"Google Ads API error {response.status_code}: {response.text}")

    # searchStream returns a JSON array of batches, each with its own `results`.
    rows: List[dict] = []
    for batch in response.json():
        rows.extend(batch.get("results", []))
    return rows


def normalize_google_ads_rows(results: List[dict], merchant_id: int) -> List[AdSpendRow]:
    """Map searchStream results to AdSpendRow.

    REST JSON uses camelCase and encodes int64 fields as strings.
    Cost comes in micros (1,000,000 = 1 unit of account currency).
    """
    rows = []
    for r in results:
        campaign = r.get("campaign", {})
        metrics = r.get("metrics", {})
        cost_micros = int(metrics.get("costMicros", 0) or 0)
        rows.append(
            AdSpendRow(
                merchant_id=merchant_id,
                spend_date=to_date(r["segments"]["date"]),
                channel=GOOGLE_ADS,
                campaign_id=str(campaign["id"]),
                campaign_name=campaign.get("name") or "Unknown Campaign",
                ad_spend=to_money(cost_micros / 1_000_000),
                # The ad account's billing currency (may differ from the shop's).
                currency=to_currency(r.get("customer", {}).get("currencyCode")),
                impressions=to_count(metrics.get("impressions")),
                clicks=to_count(metrics.get("clicks")),
                platform_conversions=to_count(metrics.get("conversions")),
                platform_revenue=to_money(metrics.get("conversionsValue")),
            )
        )
    return rows


def run(days_back: int = 7) -> int:
    merchant_id = get_merchant_id()
    end_date = datetime.now(timezone.utc).date()
    start_date = end_date - timedelta(days=days_back)

    rows = normalize_google_ads_rows(fetch_google_ads_rows(start_date, end_date), merchant_id)
    conn = get_db_connection()
    try:
        written = upsert_ad_spend(conn, rows)
    finally:
        conn.close()
    print(f"Google Ads: upserted {written} rows ({start_date} -> {end_date}).")
    return written


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--days", type=int, default=30, help="days of history to sync")
    run(days_back=parser.parse_args().days)
