"""Offline tests: each connector's sample JSON -> the same unified row shape.

What it covers:
* Pure normalization only: each test passes a small fictional payload
  (shaped like that platform's API response) into a normalize_* function
  and checks the AdSpendRow it returns. No network, no database, no mocks.
* Meta: spend rounded to 2 decimals (123.456 -> 123.46), purchases counted
  from "actions", purchase revenue taken from "action_values", and the
  spend_id format "<merchant>_Meta_<date>_<campaign>".
* Google Ads: cost in micros converted to currency (45670000 -> 45.67),
  fractional conversions rounded (7.6 -> 8), revenue as Decimal, and the
  spend_id format "<merchant>_Google_<date>_<campaign id>".
* Google Ads with empty metrics: spend, impressions and clicks default to 0.
* TikTok: the "2026-11-03 00:00:00" timestamp becomes a plain date, conversions
  and revenue are mapped, and spend_id stays within the VARCHAR(64) limit.
* TikTok date_windows: a long date range is split into windows shorter than
  30 days, starting at the first date and ending at the last date.
* Currency: each platform's ad-account currency lands on the row (Meta
  account_currency, Google customer.currencyCode, TikTok advertiser currency),
  lower case is upper-cased, and a missing currency raises instead of
  defaulting (fact_ad_spend_daily.currency is NOT NULL with no default).
* Tenant tagging: the Meta test checks the full row, including merchant_id,
  and the Meta and Google spend_id values start with the merchant id. The
  Google and TikTok tests do not check merchant_id directly.
* TikTok retries (tiktok_get), with requests.get and time.sleep mocked (no
  network, no real waiting): 429 / 5xx / timeouts / TikTok rate-limit code
  40100 are retried and then succeed; Retry-After is honored; a 400 or a
  non-rate-limit TikTok code fails at once without retrying; giving up after
  5 attempts raises an error naming the channel and merchant, with no sleep
  after the last attempt.

What it does not cover:
* The Meta / Google fetch functions (the API calls themselves) and the
  database load into fact_ad_spend_daily.

Run:  python -m pytest tests -v
"""
import os
import unittest
from datetime import date
from decimal import Decimal
from unittest import mock

import requests

import etl.extract_tiktok as tiktok
from etl.ad_spend import AdSpendRow, to_currency
from etl.extract_google_ads import normalize_google_ads_rows
from etl.extract_meta import normalize_meta_rows
from etl.extract_tiktok import date_windows, normalize_tiktok_rows

MERCHANT = 1001


class NormalizeTests(unittest.TestCase):
    def test_meta(self):
        [row] = normalize_meta_rows(
            [{
                "date_start": "2026-11-01", "campaign_id": "238", "campaign_name": "Retargeting",
                "spend": "123.456", "account_currency": "EUR", "impressions": "10000", "clicks": "220",
                "actions": [{"action_type": "link_click", "value": "220"},
                            {"action_type": "purchase", "value": "9"}],
                "action_values": [{"action_type": "purchase", "value": "450.10"}],
            }],
            MERCHANT,
        )
        self.assertEqual(row, AdSpendRow(MERCHANT, date(2026, 11, 1), "Meta", "238", "Retargeting",
                                         Decimal("123.46"), "EUR", 10000, 220, 9, Decimal("450.10")))
        self.assertEqual(row.spend_id, "1001_Meta_2026-11-01_238")

    def test_google_ads(self):
        [row] = normalize_google_ads_rows(
            [{
                "customer": {"currencyCode": "GBP"},
                "campaign": {"resourceName": "customers/1/campaigns/555", "id": "555", "name": "Search - Brand"},
                "metrics": {"costMicros": "45670000", "impressions": "3000", "clicks": "150",
                            "conversions": 7.6, "conversionsValue": 389.5},
                "segments": {"date": "2026-11-02"},
            }],
            MERCHANT,
        )
        self.assertEqual(row.ad_spend, Decimal("45.67"))
        self.assertEqual(row.currency, "GBP")
        self.assertEqual(row.platform_conversions, 8)  # fractional conversions rounded
        self.assertEqual(row.platform_revenue, Decimal("389.50"))
        self.assertEqual(row.spend_id, "1001_Google_2026-11-02_555")

    def test_google_ads_missing_metrics_default_to_zero(self):
        [row] = normalize_google_ads_rows(
            [{"customer": {"currencyCode": "USD"}, "campaign": {"id": "1", "name": "Paused"},
              "metrics": {}, "segments": {"date": "2026-11-02"}}],
            MERCHANT,
        )
        self.assertEqual((row.ad_spend, row.impressions, row.clicks), (Decimal("0.00"), 0, 0))

    def test_tiktok(self):
        [row] = normalize_tiktok_rows(
            [{
                "dimensions": {"campaign_id": "1789012345678901234", "stat_time_day": "2026-11-03 00:00:00"},
                "metrics": {"campaign_name": "Spark Ads", "spend": "80.00", "impressions": "25000",
                            "clicks": "400", "complete_payment": "12", "total_complete_payment_rate": "600.25"},
            }],
            MERCHANT,
            "usd",  # advertiser currency; lower case is normalized
        )
        self.assertEqual(row.spend_date, date(2026, 11, 3))
        self.assertEqual(row.currency, "USD")
        self.assertEqual((row.platform_conversions, row.platform_revenue), (12, Decimal("600.25")))
        self.assertLessEqual(len(row.spend_id), 64)  # VARCHAR(64)

    def test_missing_currency_raises(self):
        # No silent default: a row without a currency must stop the sync.
        for bad in (None, "", "US", "12$"):
            with self.assertRaises(ValueError):
                to_currency(bad)
        with self.assertRaises(ValueError):
            normalize_meta_rows([{"date_start": "2026-11-01", "campaign_id": "1", "spend": "1"}], MERCHANT)

    def test_tiktok_date_windows(self):
        windows = list(date_windows(date(2026, 1, 1), date(2026, 3, 1)))
        self.assertEqual(windows[0], (date(2026, 1, 1), date(2026, 1, 30)))
        self.assertEqual(windows[-1][1], date(2026, 3, 1))
        self.assertTrue(all((end - start).days < 30 for start, end in windows))


def _resp(status=200, body=None, headers=None):
    """Fake requests.Response with just what tiktok_get reads."""
    r = mock.Mock(status_code=status, ok=status < 400, headers=headers or {})
    r.json.return_value = body if body is not None else {"code": 0, "data": {"ok": True}}
    return r


# Fake credentials so tiktok_get can build headers; never sent anywhere.
@mock.patch.dict(os.environ, {"TIKTOK_ACCESS_TOKEN": "test-token", "TIKTOK_ADVERTISER_ID": "adv-1"})
class TikTokRetryTests(unittest.TestCase):
    def _call(self, responses):
        """Run tiktok_get against a scripted sequence of responses/exceptions.

        Returns (result or raised exception, number of GETs, list of sleeps).
        """
        with mock.patch.object(tiktok.requests, "get", side_effect=responses) as get, \
             mock.patch.object(tiktok.time, "sleep") as sleep:
            try:
                result = tiktok.tiktok_get("https://example.test/x", {}, MERCHANT)
            except Exception as exc:  # returned so each test can assert on it
                result = exc
        return result, get.call_count, [c.args[0] for c in sleep.call_args_list]

    def test_temporary_errors_are_retried_then_succeed(self):
        result, calls, sleeps = self._call([
            _resp(429),
            _resp(503),
            requests.Timeout("slow"),
            _resp(200, {"code": 40100, "message": "Too many requests"}),  # TikTok-style throttle
            _resp(200),
        ])
        self.assertEqual(result, {"code": 0, "data": {"ok": True}})
        self.assertEqual(calls, 5)
        self.assertEqual(sleeps, [1, 2, 4, 8])  # exponential backoff

    def test_retry_after_header_is_honored(self):
        _, _, sleeps = self._call([_resp(429, headers={"Retry-After": "7"}), _resp(200)])
        self.assertEqual(sleeps, [7])

    def test_permanent_errors_fail_without_retry(self):
        for bad in (_resp(400), _resp(200, {"code": 40001, "message": "bad param"})):
            result, calls, sleeps = self._call([bad])
            self.assertIsInstance(result, RuntimeError)
            self.assertEqual((calls, sleeps), (1, []))

    def test_gives_up_after_max_attempts_and_names_merchant(self):
        result, calls, sleeps = self._call([_resp(502)] * tiktok.MAX_ATTEMPTS)
        self.assertIsInstance(result, RuntimeError)
        self.assertIn("merchant=1001", str(result))
        self.assertIn("channel=TikTok", str(result))
        self.assertNotIn("test-token", str(result))  # token never in messages
        self.assertEqual(calls, tiktok.MAX_ATTEMPTS)
        self.assertEqual(len(sleeps), tiktok.MAX_ATTEMPTS - 1)  # no sleep after the last try


if __name__ == "__main__":
    unittest.main()
