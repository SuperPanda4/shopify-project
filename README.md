# Shopify Profit Analytics

A small multi-tenant data warehouse for Shopify merchants. It pulls orders from
Shopify and daily ad spend from Meta, Google Ads and TikTok into a
**Neon Postgres** database. A summary view then computes the daily numbers
that matter: net sales, ad spend, contribution margin, blended MER and blended CAC.

## Repository layout

```
.
├── etl/                          # Extract-and-load pipelines
│   ├── db.py                     # DB connection + MERCHANT_ID helper
│   ├── ad_spend.py               # Shared ad-spend model + upsert into fact_ad_spend_daily
│   ├── extract_shopify.py        # Shopify Admin API  -> fact_orders
│   ├── extract_meta.py           # Meta Marketing API -> fact_ad_spend_daily
│   ├── extract_google_ads.py     # Google Ads API     -> fact_ad_spend_daily
│   └── extract_tiktok.py         # TikTok Business API -> fact_ad_spend_daily
├── scripts/
│   └── seed_mock_data.py         # Creates tables + seeds fake data into the test DB
├── sql/
│   └── tables.sql                # Schema: dims, facts, indexes, view_daily_summary
├── tests/
│   └── test_ad_spend_normalize.py
├── docs/
│   └── Database Object Glossary.xlsx
├── .github/workflows/daily_seed.yml   # Nightly mock-data seed (02:00 UTC)
├── .github/workflows/pr_review.yml    # PR checks: tests, rule guard, AI review
└── requirements.txt
```

## Data model

| Object | Grain | Notes |
|---|---|---|
| `dim_merchants` | one row per store | Tenant table. Every other table has a `merchant_id`. |
| `dim_customers` | one row per customer | Lifetime orders and spend. |
| `dim_products` | one row per variant | Retail price and **COGS**. |
| `fact_orders` | one row per order | Gross sales, discounts, refunds, shipping, fees. |
| `fact_order_items` | one row per line item | Basket and product analysis. |
| `fact_ad_spend_daily` | merchant × channel × campaign × day | Holds every ad platform, told apart by `channel`. |
| `view_daily_summary` | one row per merchant per day (filter by `merchant_id`) | Net sales, ad spend, contribution margin, MER, CAC. |

The full column-level glossary is in `docs/Database Object Glossary.xlsx`.

## One table for all ad platforms

Every ad network reports the same core metrics: **cost, impressions, clicks,
and platform-attributed conversions and revenue**. Each connector only
translates its own JSON into an `AdSpendRow` (`etl/ad_spend.py`). The shared
`upsert_ad_spend()` writes every channel the same way.

| `fact_ad_spend_daily` | Meta (`/insights`) | Google Ads (GAQL) | TikTok (`report/integrated/get`) |
|---|---|---|---|
| `channel` | `Meta` | `Google` | `TikTok` |
| `spend_date` | `date_start` | `segments.date` | `stat_time_day` |
| `campaign_id` / `_name` | `campaign_id` / `campaign_name` | `campaign.id` / `campaign.name` | `campaign_id` / `campaign_name` |
| `ad_spend` | `spend` | `metrics.cost_micros / 1e6` | `spend` |
| `impressions`, `clicks` | `impressions`, `clicks` | `metrics.impressions`, `metrics.clicks` | `impressions`, `clicks` |
| `meta_reported_conv` | `actions[purchase]` | `metrics.conversions` (rounded) | `complete_payment` |
| `meta_reported_rev` | `action_values[purchase]` | `metrics.conversions_value` | `total_complete_payment_rate` |

- `spend_id` = `{merchant_id}_{channel}_{date}_{campaign_id}`. Re-running a sync
  for the same days updates rows in place and never duplicates them.
- `meta_reported_conv` / `meta_reported_rev` keep their original names. They
  store the **platform-reported** figures for whichever channel the row is from.
- Spend is stored in each ad account's own currency.

To add another platform (Pinterest, Snapchat, ...), write a
`fetch_*` + `normalize_*` pair that returns `AdSpendRow`s and call
`upsert_ad_spend()`.

## Setup

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

Create a `.env` file in the repo root (it is git-ignored) with the variables
below. No env file of any kind is committed to the repo.

### Environment variables

| Group | Variables |
|---|---|
| Database (Neon Postgres) | `DATABASE_URL`, `TEST_DATABASE_URL` |
| Tenant | `MERCHANT_ID` (the `dim_merchants.merchant_id` the API credentials belong to) |
| Shopify | `SHOPIFY_STORE_DOMAIN`, `SHOPIFY_ADMIN_ACCESS_TOKEN`, `SHOPIFY_API_VERSION` |
| Meta Ads | `META_ACCESS_TOKEN`, `META_AD_ACCOUNT_ID`, `META_API_VERSION` |
| Google Ads | `GOOGLE_ADS_DEVELOPER_TOKEN`, `GOOGLE_ADS_CLIENT_ID`, `GOOGLE_ADS_CLIENT_SECRET`, `GOOGLE_ADS_REFRESH_TOKEN`, `GOOGLE_ADS_CUSTOMER_ID`, `GOOGLE_ADS_LOGIN_CUSTOMER_ID`, `GOOGLE_ADS_API_VERSION`; optional `GOOGLE_ADS_API_BASE_URL`, `GOOGLE_OAUTH_TOKEN_URL` |
| TikTok Ads | `TIKTOK_ACCESS_TOKEN`, `TIKTOK_ADVERTISER_ID`; optional `TIKTOK_API_BASE_URL` (sandbox: `https://sandbox-ads.tiktok.com`), `TIKTOK_CONVERSION_METRIC`, `TIKTOK_REVENUE_METRIC` |

Create the schema with `sql/tables.sql`. Running the seed script also creates it.

## Running

All pipelines run from the repo root as modules, and each takes `--days`
(default 30):

```bash
python -m etl.extract_shopify
python -m etl.extract_meta --days 30
python -m etl.extract_google_ads --days 30
python -m etl.extract_tiktok --days 30
python scripts/seed_mock_data.py          # fake data -> TEST_DATABASE_URL
python -m unittest discover tests         # offline normalization tests
```

## API credentials

### Google Ads
Reporting docs: [Google Ads API Reporting Overview](https://developers.google.com/google-ads/api/docs/reporting/overview).
1. A **developer token** from API Center in a Google Ads *manager* account. A
   test-access token works only on test accounts. Production data needs Basic access.
2. An OAuth2 **client ID / secret** from a Google Cloud project with the Google Ads API enabled.
3. A **refresh token** for the `https://www.googleapis.com/auth/adwords` scope.
4. `GOOGLE_ADS_CUSTOMER_ID` is the ad account. If you get access through a
   manager account, also set `GOOGLE_ADS_LOGIN_CUSTOMER_ID`.
5. Google retires API versions about a year after release. Bump
   `GOOGLE_ADS_API_VERSION` when one is sunset.
6. Optional: `GOOGLE_ADS_API_BASE_URL` and `GOOGLE_OAUTH_TOKEN_URL` override
   the API and OAuth endpoints. The defaults are Google's production addresses.

### TikTok
This uses the **TikTok Business (Marketing) API** endpoint
`/open_api/v1.3/report/integrated/get/`. You need a TikTok for Business
developer app approved for reporting, plus a long-lived access token and the
advertiser ID. To test against TikTok's sandbox, set
`TIKTOK_API_BASE_URL=https://sandbox-ads.tiktok.com` in `.env` (the default is
production, `https://business-api.tiktok.com`).

> The Research API endpoint `/v2/research/adlib/ad/report/` is TikTok's
> public ad library for researchers. It does not return your own spend or
> conversions, so it can't feed this table.

### Meta
`META_ACCESS_TOKEN` must be a system-user or long-lived token with the
`ads_read` permission. `META_AD_ACCOUNT_ID` takes the `act_...` form.

## Automation

`.github/workflows/daily_seed.yml` reseeds the **test** database every night
at 02:00 UTC. You can also start it by hand from the Actions tab. It reads the
`TEST_DATABASE_URL` repository secret.

## Roadmap

- [ ] Shopify credentials and a live order sync (also set `merchant_id` in `extract_shopify.py`)
- [x] Google Ads connector
- [x] TikTok connector
- [ ] Schedule the ad-platform syncs in GitHub Actions
- [ ] Optional: rename `meta_reported_*` to `platform_reported_*`
