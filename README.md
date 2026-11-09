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
