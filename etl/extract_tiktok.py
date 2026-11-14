"""TikTok Ads -> fact_ad_spend_daily.

Uses the TikTok *Business* (Marketing) API synchronous report endpoint:
  GET https://business-api.tiktok.com/open_api/v1.3/report/integrated/get/

Note: /v2/research/adlib/ad/report/ is TikTok's *Research API* (the public
Commercial Content Library for academic researchers). It does not return an
advertiser's own spend, so it can't feed this table.

Run:  python -m etl.extract_tiktok [--days 30]

Required env vars (see README "Environment Variables"):
  TIKTOK_ACCESS_TOKEN    long-lived token from your TikTok for Business developer app
  TIKTOK_ADVERTISER_ID   the ad account to report on
Optional:
  TIKTOK_API_BASE_URL        default https://business-api.tiktok.com
                             (sandbox: https://sandbox-ads.tiktok.com)
  TIKTOK_CONVERSION_METRIC   default "complete_payment"            (purchase count)
  TIKTOK_REVENUE_METRIC      default "total_complete_payment_rate" (purchase value; yes,
                             TikTok names the value metric "..._rate")
"""
import argparse
import json
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Iterator, List, Tuple

import requests

from etl.ad_spend import TIKTOK, AdSpendRow, to_count, to_currency, to_date, to_money, upsert_ad_spend
from etl.db import get_db_connection, get_merchant_id

# Override TIKTOK_API_BASE_URL with https://sandbox-ads.tiktok.com to test against the sandbox.
API_BASE_URL = os.getenv("TIKTOK_API_BASE_URL", "https://business-api.tiktok.com").rstrip("/")
REPORT_URL = f"{API_BASE_URL}/open_api/v1.3/report/integrated/get/"
# Advertiser details; used only to read the ad account's billing currency.
ADVERTISER_INFO_URL = f"{API_BASE_URL}/open_api/v1.3/advertiser/info/"
MAX_DAYS_PER_REQUEST = 30  # TikTok's limit when grouping by stat_time_day
PAGE_SIZE = 1000

# --- Retry policy for every TikTok API call (see tiktok_get) -----------------
MAX_ATTEMPTS = 5
# HTTP statuses that mean "temporary, try again": rate limit and server errors.
RETRY_HTTP_STATUSES = {429, 500, 502, 503, 504}
# TikTok usually reports errors as HTTP 200 with a non-zero `code` in the
# body. 40100 = "requests made too frequently" (rate limit). Any other
# non-zero code is treated as a real error and raised at once.
RETRY_TIKTOK_CODES = {40100}
MAX_RETRY_WAIT_SECONDS = 60  # cap for a server-sent Retry-After header


def _metric_names() -> Tuple[str, str]:
    return (
        os.getenv("TIKTOK_CONVERSION_METRIC", "complete_payment"),
        os.getenv("TIKTOK_REVENUE_METRIC", "total_complete_payment_rate"),
    )


def date_windows(start_date, end_date, size=MAX_DAYS_PER_REQUEST) -> Iterator[tuple]:
    """Split [start, end] (inclusive) into windows of at most `size` days."""
    cursor = start_date
    while cursor <= end_date:
        window_end = min(cursor + timedelta(days=size - 1), end_date)
        yield cursor, window_end
        cursor = window_end + timedelta(days=1)


def _retry_wait(attempt: int, response=None) -> float:
    """Seconds to wait before the next attempt.

    Honors a numeric Retry-After header (capped), otherwise exponential
    backoff: 1, 2, 4, 8 s for attempts 0..3.
    """
    retry_after = response.headers.get("Retry-After") if response is not None else None
    if retry_after and retry_after.isdigit():
        return min(float(retry_after), MAX_RETRY_WAIT_SECONDS)
    return float(2 ** attempt)


def tiktok_get(url: str, params: dict, merchant_id: int) -> dict:
    """GET a TikTok Business API endpoint with retries; return the JSON payload.

    Retried (up to MAX_ATTEMPTS, waiting between tries):
      - connection errors and timeouts (requests raises, no response at all);
      - HTTP 429 / 5xx;
      - HTTP 200 with a rate-limit `code` (RETRY_TIKTOK_CODES).
    Raised at once (retrying would not help): any other HTTP error (e.g. 400,
    401) and any other non-zero TikTok `code`.
    Error messages name the channel, merchant and advertiser so a failure in a
    multi-merchant run can be traced. The access token travels in a header
    and is never part of a message.
    """
    where = f"channel={TIKTOK}, merchant={merchant_id}, advertiser={os.environ['TIKTOK_ADVERTISER_ID']}"
    headers = {"Access-Token": os.environ["TIKTOK_ACCESS_TOKEN"]}

    for attempt in range(MAX_ATTEMPTS):
        last_attempt = attempt == MAX_ATTEMPTS - 1
        response = None
        try:
            response = requests.get(url, headers=headers, params=params, timeout=60)
        except (requests.ConnectionError, requests.Timeout) as exc:
            if last_attempt:
                raise RuntimeError(f"TikTok API unreachable after {MAX_ATTEMPTS} attempts ({where}): {exc}") from exc
            problem = type(exc).__name__
        else:
            if response.status_code in RETRY_HTTP_STATUSES:
                if last_attempt:
                    raise RuntimeError(
                        f"TikTok API HTTP {response.status_code} after {MAX_ATTEMPTS} attempts ({where})"
                    )
                problem = f"HTTP {response.status_code}"
            elif not response.ok:
                # 4xx other than 429: a request or auth problem, not temporary.
                raise RuntimeError(f"TikTok API HTTP {response.status_code} ({where})")
            else:
                payload = response.json()
                code = payload.get("code")
                if code == 0:
                    return payload
                if code not in RETRY_TIKTOK_CODES or last_attempt:
                    raise RuntimeError(f"TikTok API error {code} ({where}): {payload.get('message')}")
                problem = f"TikTok code {code}"

        # Only reached when another attempt follows (never after the last one).
        wait = _retry_wait(attempt, response)
        print(f"TikTok: {problem}, retrying in {wait:.0f}s (attempt {attempt + 2}/{MAX_ATTEMPTS}, {where})")
        time.sleep(wait)
    raise AssertionError("unreachable")  # every path above returns or raises


def fetch_advertiser_currency(merchant_id: int) -> str:
    """The ad account's billing currency (ISO 4217).

    The integrated report returns spend without a currency, so read it once
    from the advertiser itself. to_currency() raises if it is missing.
    """
    advertiser_id = os.environ["TIKTOK_ADVERTISER_ID"]
    payload = tiktok_get(
        ADVERTISER_INFO_URL,
        {"advertiser_ids": json.dumps([advertiser_id]), "fields": json.dumps(["currency"])},
        merchant_id,
    )
    advertisers = payload.get("data", {}).get("list", [])
    return to_currency(advertisers[0].get("currency") if advertisers else None)


def fetch_tiktok_rows(start_date, end_date, merchant_id: int) -> List[dict]:
    conv_metric, rev_metric = _metric_names()
    metrics = ["campaign_name", "spend", "impressions", "clicks", conv_metric, rev_metric]

    rows: List[dict] = []
    for window_start, window_end in date_windows(start_date, end_date):
        page = 1
        while True:
            params = {
                "advertiser_id": os.environ["TIKTOK_ADVERTISER_ID"],
                "report_type": "BASIC",
                "data_level": "AUCTION_CAMPAIGN",
                "dimensions": json.dumps(["campaign_id", "stat_time_day"]),
                "metrics": json.dumps(metrics),
                "start_date": window_start.isoformat(),
                "end_date": window_end.isoformat(),
                "page": page,
                "page_size": PAGE_SIZE,
            }
            # Retries and error checks (HTTP + TikTok `code`) live in tiktok_get.
            payload = tiktok_get(REPORT_URL, params, merchant_id)

            data = payload.get("data", {})
            rows.extend(data.get("list", []))
            total_pages = data.get("page_info", {}).get("total_page", 1)
            if page >= total_pages:
                break
            page += 1
    return rows


def normalize_tiktok_rows(report_rows: List[dict], merchant_id: int, currency: str) -> List[AdSpendRow]:
    """Map integrated-report rows to AdSpendRow. TikTok sends numbers as strings.

    `currency` is the advertiser's billing currency (fetch_advertiser_currency);
    every row of one advertiser shares it.
    """
    conv_metric, rev_metric = _metric_names()
    rows = []
    for r in report_rows:
        dims = r.get("dimensions", {})
        m = r.get("metrics", {})
        rows.append(
            AdSpendRow(
                merchant_id=merchant_id,
                spend_date=to_date(dims["stat_time_day"]),  # "2026-11-01 00:00:00"
                channel=TIKTOK,
                campaign_id=str(dims["campaign_id"]),
                campaign_name=m.get("campaign_name") or "Unknown Campaign",
                ad_spend=to_money(m.get("spend")),
                currency=to_currency(currency),
                impressions=to_count(m.get("impressions")),
                clicks=to_count(m.get("clicks")),
                platform_conversions=to_count(m.get(conv_metric)),
                platform_revenue=to_money(m.get(rev_metric)),
            )
        )
    return rows


def run(days_back: int = 7) -> int:
    merchant_id = get_merchant_id()
    end_date = datetime.now(timezone.utc).date()
    start_date = end_date - timedelta(days=days_back)

    # Currency first: one cheap call, so a bad account fails before the report pages.
    currency = fetch_advertiser_currency(merchant_id)
    rows = normalize_tiktok_rows(fetch_tiktok_rows(start_date, end_date, merchant_id), merchant_id, currency)
    conn = get_db_connection()
    try:
        written = upsert_ad_spend(conn, rows)
    finally:
        conn.close()
    print(f"TikTok: upserted {written} rows ({start_date} -> {end_date}).")
    return written


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--days", type=int, default=30, help="days of history to sync")
    run(days_back=parser.parse_args().days)
