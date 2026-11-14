"""Unified ad-spend model shared by every ad-platform connector.

Every ad network reports the same core metrics per campaign per day:
cost, impressions, clicks, and platform-attributed conversions / revenue.
Each connector (Meta, Google Ads, TikTok, ...) only has to translate its own
JSON into an ``AdSpendRow``; validation, ID building and the upsert into
``fact_ad_spend_daily`` live here, so all channels land in the same shape.

Currency: ``currency`` is the ad account's billing currency (ISO 4217), which
can differ from the shop's. It is required: ``to_currency`` raises if a
platform response lacks it, so a row is never silently labelled with a
default such as 'USD'. view_daily_summary only nets spend against sales when
this matches dim_merchants.currency.

Column note: ``meta_reported_conv`` / ``meta_reported_rev`` predate the
multi-channel design. They hold the platform-reported conversions and revenue
for whatever channel the row belongs to.
"""
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable, List

from psycopg2.extras import execute_values

# Canonical channel labels stored in fact_ad_spend_daily.channel.
META = "Meta"
GOOGLE_ADS = "Google"
TIKTOK = "TikTok"


@dataclass(frozen=True)
class AdSpendRow:
    merchant_id: int
    spend_date: date
    channel: str
    campaign_id: str
    campaign_name: str
    ad_spend: Decimal
    currency: str  # ISO 4217 code of ad_spend (the ad account's currency)
    impressions: int = 0
    clicks: int = 0
    platform_conversions: int = 0
    platform_revenue: Decimal = Decimal("0.00")

    @property
    def spend_id(self) -> str:
        # Channel is part of the key so campaign IDs from different
        # platforms can never collide. Fits VARCHAR(64) for real-world IDs.
        return f"{self.merchant_id}_{self.channel}_{self.spend_date.isoformat()}_{self.campaign_id}"


def to_money(value) -> Decimal:
    """Parse a platform's money value (str/float/int/None) to 2-dp Decimal."""
    if value in (None, ""):
        return Decimal("0.00")
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def to_currency(value) -> str:
    """Validate a platform's ISO 4217 currency code ('eur' -> 'EUR').

    Raises instead of defaulting: a wrong currency would silently distort
    MER / CAC, while a failed sync is noticed and fixed.
    """
    code = str(value or "").strip().upper()
    if len(code) != 3 or not code.isalpha():
        raise ValueError(f"Missing or invalid ad account currency: {value!r}")
    return code


def to_count(value) -> int:
    """Parse a count. Some platforms (Google) report fractional conversions."""
    if value in (None, ""):
        return 0
    return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def to_date(value) -> date:
    """Accept 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM:SS' (TikTok's stat_time_day)."""
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


UPSERT_SQL = """
INSERT INTO fact_ad_spend_daily (
    spend_id, merchant_id, spend_date, channel, campaign_id, campaign_name,
    ad_spend, currency, impressions, clicks, meta_reported_conv, meta_reported_rev
) VALUES %s
ON CONFLICT (spend_id) DO UPDATE SET
    campaign_name      = EXCLUDED.campaign_name,
    ad_spend           = EXCLUDED.ad_spend,
    currency           = EXCLUDED.currency,
    impressions        = EXCLUDED.impressions,
    clicks             = EXCLUDED.clicks,
    meta_reported_conv = EXCLUDED.meta_reported_conv,
    meta_reported_rev  = EXCLUDED.meta_reported_rev,
    load_ts            = CURRENT_TIMESTAMP;
"""


def upsert_ad_spend(conn, rows: Iterable[AdSpendRow]) -> int:
    """Upsert rows into fact_ad_spend_daily. Returns the number written."""
    records: List[tuple] = [
        (
            r.spend_id,
            r.merchant_id,
            r.spend_date,
            r.channel,
            r.campaign_id,
            r.campaign_name[:255],
            r.ad_spend,
            r.currency,
            r.impressions,
            r.clicks,
            r.platform_conversions,
            r.platform_revenue,
        )
        for r in rows
    ]
    if not records:
        return 0
    with conn.cursor() as cur:
        execute_values(cur, UPSERT_SQL, records)
    conn.commit()
    return len(records)
