# Shopify Profit Analytics

![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-Neon-4169E1?logo=postgresql&logoColor=white)
![GitHub Actions](https://img.shields.io/badge/CI-GitHub%20Actions-2088FF?logo=githubactions&logoColor=white)
![Claude](https://img.shields.io/badge/AI%20Review-Claude-D97757?logo=anthropic&logoColor=white)

A small multi-tenant data warehouse for Shopify merchants. It pulls orders from
Shopify and daily ad spend from Meta, Google Ads and TikTok into a
**Neon Postgres** database. A summary view then computes the daily numbers
that matter: net sales, ad spend, contribution margin, blended MER and blended CAC.

---

## Features

- **Multi-tenant by design**: every table carries `merchant_id` with a cascading FK to `dim_merchants`, and every view is scoped per merchant.
- **Shopify orders**: Admin API sync into `fact_orders`, with an estimated payment-gateway fee.
- **Unified ad spend**: Meta, Google Ads and TikTok are normalized into one table, `fact_ad_spend_daily`, told apart by `channel`.
- **Daily metrics**: `view_daily_summary` gives net sales, ad spend, blended MER and blended CAC per merchant per day (contribution margin stays blank until product and shipping costs are loaded).
- **Ads by channel**: `view_channel_summary` puts each platform's own figures next to the orders Shopify credits to that channel (by each order's last visit before buying).
- **Idempotent loads**: every write is an upsert (`ON CONFLICT ... DO UPDATE`), so re-running a sync never duplicates rows.
- **Schema migrations**: `scripts/migrate.py` applies the tables and views in `sql/` and records what ran (see [docs/database-sop.md](docs/database-sop.md)).
- **Test data**: a seed script applies the schema through the migration runner and fills the test DB with fake multi-tenant data, nightly via GitHub Actions.
- **Automated PR review**: every pull request runs unit tests, a rule guard (tenant FKs, upserts, secrets) and an AI code review by Claude.

---

## Tech Stack

- **Language:** Python 3.11
- **Database:** PostgreSQL on Neon
- **DB driver:** `psycopg2` (`execute_values` for bulk upserts)
- **HTTP client:** `requests`
- **Config:** `python-dotenv` (`.env` file)
- **Test data:** `Faker`
- **Testing:** `pytest`
- **Data sources:** Shopify Admin API, Meta Marketing API, Google Ads API (REST + GAQL), TikTok Business API
- **CI/CD:** GitHub Actions (nightly seed, PR checks)
- **AI code review:** Claude via `anthropics/claude-code-action`

---

## Quick Start

### Prerequisites

- Python 3.11+
- A Postgres database (Neon recommended): one for **test**, one for production
- API credentials for the sources you want to sync (see [API Credentials](#api-credentials))

### Installation

**Clone the repository**
```bash
git clone https://github.com/SuperPanda4/shopify-project.git
cd shopify-project
```

**Create a virtual environment and install dependencies**
```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

**Environment setup**

Create a `.env` file in the repo root and fill in the variables from
[Environment Variables](#environment-variables). `.env` is git-ignored. Never
commit it, or any other env file.

**Create the schema**

The migration runner applies `sql/tables.sql` (tables and indexes), then
`sql/repeatable/R__view_daily_summary.sql` (the view). It is safe to re-run.
It targets `TEST_DATABASE_URL` by default.

```bash
python scripts/migrate.py --dry-run   # show what would run
python scripts/migrate.py             # apply
```

How to change tables or views safely, and how to target production: see
[docs/database-sop.md](docs/database-sop.md).

**(Optional) Seed fake data into the TEST database**

> ⚠️ Set `TEST_DATABASE_URL` first. The seed script only ever uses
> `TEST_DATABASE_URL`, and stops with an error if it is unset. It never falls
> back to `DATABASE_URL`.

```bash
python scripts/seed_mock_data.py   # runs the migration runner (tables + views), then seeds fake data
```

### Running the pipelines

All pipelines run from the repo root as modules. Each ad connector takes `--days`
(default 30). Shopify syncs the orders changed in the last 30 days, except
on a store's first sync, which loads its whole order history (see "Full
order history" below).

```bash
python -m etl.extract_shopify
python -m etl.extract_meta --days 30
python -m etl.extract_google_ads --days 30
python -m etl.extract_tiktok --days 30
```

---

## Repository Structure

```
.
├── etl/                          # Extract-and-load pipelines
│   ├── db.py                     # DB connection + MERCHANT_ID helper
│   ├── ad_spend.py               # Shared ad-spend model + upsert into fact_ad_spend_daily
│   ├── extract_shopify.py        # Shopify Admin API   -> fact_orders, fact_refunds
│   ├── extract_meta.py           # Meta Marketing API  -> fact_ad_spend_daily
│   ├── extract_google_ads.py     # Google Ads API      -> fact_ad_spend_daily
│   └── extract_tiktok.py         # TikTok Business API -> fact_ad_spend_daily
├── scripts/
│   ├── migrate.py                # Migration runner: applies sql/ to a DB, records what ran
│   ├── seed_mock_data.py         # Runs migrate.py, then seeds fake data into the test DB
│   ├── check_schema_rules.py     # CI rule guard: tenant FKs, upserts, secrets, env files
│   └── compare_with_shopify.py   # Our daily numbers vs Shopify's own sales report (read-only)
├── sql/
│   ├── tables.sql                # Schema: dims, facts, indexes
│   └── repeatable/
│       ├── R__view_channel_summary.sql   # View: ads and orders per channel per day
│       ├── R__view_customer_metrics.sql  # View: lifetime figures per customer
│       └── R__view_daily_summary.sql     # View: daily profit metrics per merchant
├── tests/
│   ├── test_ad_spend_normalize.py
│   └── test_extract_shopify.py   # Guest checkout, local dates, refunds (offline)
├── docs/
│   ├── rules.md                  # Project rules (also read by the AI reviewer)
│   ├── database-sop.md           # How to deploy / change tables and views
│   ├── todo.md                   # Deferred work (e.g. launch-day migration switch)
│   └── Database Object Glossary.xlsx
├── .claude/agents/pr-reviewer.md # AI code-review brief
├── .github/workflows/
│   ├── daily_seed.yml            # Nightly mock-data seed (02:00 UTC)
│   └── pr_review.yml             # PR checks: tests, rule guard, AI review
└── requirements.txt
```

---

## Architecture Overview

```
Shopify ─┐
Meta ────┤   etl/extract_*.py      ┌──────────── Neon Postgres ─────────────┐
Google ──┼─► normalize + upsert ─► │ dim_* + fact_*  ─►  view_daily_summary │
TikTok ──┘   (tagged merchant_id)  └────────────────────────────────────────┘
```

### Data model

| Object | Grain | Notes |
|---|---|---|
| `dim_merchants` | one row per store | Tenant table. Every other table has a `merchant_id`. `currency` and `timezone` are required. |
| `dim_customers` | one row per customer | Who the customer is. Lifetime figures are in `view_customer_metrics`. |
| `dim_products` | one row per variant | Retail price and **COGS**. |
| `fact_orders` | one row per order | Gross sales, discounts, shipping, fees. `order_date` is the shop-local date. |
| `fact_order_items` | one row per line item | Basket and product analysis. |
| `fact_refunds` | one row per refund | Refund amount, dated on the shop-local refund day. |
| `fact_ad_spend_daily` | merchant × channel × campaign × day | Holds every ad platform, told apart by `channel`. |
| `view_daily_summary` | one row per merchant per day | Net sales (refunds counted on their own day), ad spend, contribution margin, MER, CAC. `new_customers` counts each known customer's earliest order and **excludes guest checkouts**, which are shown in `guest_orders`. Always filter by `merchant_id`. |
| `view_customer_metrics` | one row per customer | First/last order date, order count, net spend, refunds. Always filter by `merchant_id`. |
| `view_channel_summary` | one row per merchant, day and channel | Ad platform figures (spend, clicks, CTR, CPC, platform-claimed purchases) next to Shopify's: orders, net sales and new customers credited to Meta / Google / TikTok / Other / Unknown by each order's last visit (`fact_orders.last_visit_*`). Always filter by `merchant_id`. |

> ⚠️ **Known gap: refunds on older orders are missing.** The Shopify sync only
> fetches orders *created* in its window (30 days by default) and reads refunds
> from them. A refund issued on an older order is not loaded, so `net_sales`,
> `total_refunds` and `view_customer_metrics.total_spend` can be **too high**.
> The fix (sync by `updated_at_min` and/or the `refunds/create` webhook) is in
> `docs/todo.md`.

Child-table keys are `(merchant_id, <id>)`, so a row can only reference data of
its own merchant (see `docs/rules.md` §2). Sole exception: `fact_ad_spend_daily`
keeps `spend_id`, which already embeds `merchant_id`.

#### Entity relationship diagram

Mirrors `sql/tables.sql`. Labels on the lines are the `ON DELETE` rule of each
foreign key: `cascade` removes the child rows, `set null` keeps them and clears
only the link (e.g. a redacted customer's orders stay, with `customer_id` NULL).
Update this diagram whenever a table changes.

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {'primaryColor': '#CECBF6', 'primaryTextColor': '#000000'}}}%%
erDiagram
  dim_merchants ||--o{ dim_customers : "cascade"
  dim_merchants ||--o{ dim_products : "cascade"
  dim_merchants ||--o{ fact_orders : "cascade"
  dim_merchants ||--o{ fact_order_items : "cascade"
  dim_merchants ||--o{ fact_refunds : "cascade"
  dim_merchants ||--o{ fact_ad_spend_daily : "cascade"
  dim_customers |o--o{ fact_orders : "set null"
  fact_orders ||--o{ fact_order_items : "cascade"
  fact_orders ||--o{ fact_refunds : "cascade"
  dim_products |o--o{ fact_order_items : "set null"
  dim_merchants {
    bigint merchant_id PK
    varchar store_name
    varchar myshopify_domain UK
    varchar currency "ISO 4217, required"
    varchar timezone "IANA, required"
    timestamptz created_at
  }
  dim_customers {
    bigint merchant_id PK, FK
    bigint customer_id PK
    varchar email_hash
    timestamptz created_at
    varchar country_code
  }
  dim_products {
    bigint merchant_id PK, FK
    bigint variant_id PK
    bigint product_id
    varchar title
    varchar sku
    numeric retail_price
    numeric cogs
    timestamptz updated_at
  }
  fact_orders {
    bigint merchant_id PK, FK
    bigint order_id PK
    bigint customer_id FK "nullable"
    timestamptz order_timestamp
    date order_date "shop-local"
    varchar financial_status
    numeric gross_sales
    numeric discount_amount
    numeric tax_amount
    numeric shipping_collected
    numeric shipping_cost
    numeric cogs_total
    numeric gateway_fee_est
  }
  fact_order_items {
    bigint merchant_id PK, FK
    bigint line_item_id PK
    bigint order_id FK
    bigint variant_id FK "nullable"
    int quantity
    numeric unit_price
    numeric unit_cogs
    numeric line_discount
    numeric line_total_net
  }
  fact_refunds {
    bigint merchant_id PK, FK
    bigint refund_id PK
    bigint order_id FK
    timestamptz refund_timestamp
    date refund_date "shop-local"
    numeric refund_amount
    text note
  }
  fact_ad_spend_daily {
    varchar spend_id PK
    bigint merchant_id FK
    date spend_date
    varchar channel "default Meta"
    varchar campaign_id
    varchar campaign_name
    numeric ad_spend
    varchar currency "ad account, required"
    int impressions
    int clicks
    int meta_reported_conv
    numeric meta_reported_rev
    timestamptz load_ts
  }
```

Not shown: the views (`view_daily_summary`, `view_customer_metrics`), which
have no foreign keys and only read these tables, and `schema_migrations`, the
migration runner's own bookkeeping table.

The full column-level glossary is in `docs/Database Object Glossary.xlsx`.

### One table for all ad platforms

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
- Spend is stored in each ad account's own currency, in the `currency` column
  (Meta `account_currency`, Google `customer.currency_code`, TikTok advertiser
  `currency`). `view_daily_summary` only nets spend in the shop's currency;
  other currencies are listed in its `foreign_ad_spend` column.

To add another platform (Pinterest, Snapchat, ...), write a
`fetch_*` + `normalize_*` pair that returns `AdSpendRow`s and call
`upsert_ad_spend()`.

### How the Shopify sync fetches orders (GraphQL)

`etl/extract_shopify.py` reads orders from Shopify's GraphQL Admin API.

**One request = one store.** Every request is a POST to
`https://<store>.myshopify.com/admin/api/<version>/graphql.json`. The
domain picks the store, the access token in the header proves that store
allowed us in, and the body is a query: the "shopping list" of fields we
want. Shopify answers with exactly those fields, for that one store.

**Paging.** Orders come 100 per page (`ORDERS_PER_PAGE`). Each page ends with
`pageInfo { hasNextPage endCursor }`: "there is more, and here is a bookmark".
The next request sends the bookmark as `after`, until `hasNextPage` is false.
Each page is saved (committed) on its own.

**Nested lists (line items).** An order holds a list of line items, and
Shopify will not send an unlimited list inside a list. So we ask for the
first 20 line items of each order (`LINE_ITEMS_PER_ORDER`). Every such list
carries its own `pageInfo`.

Example: an order with 45 items arrives with 20 items and
`hasNextPage: true`. If we stopped there, `gross_sales` would count only
20 of the 45 items: wrong revenue, with no error. So `_all_amounts()` keeps
asking (query `OrderLineItems`, 100 at a time, with the bookmark) until
all 45 are added up.

**Refunds.** The order brings its refunds as a short list (id, date, note;
up to `MAX_REFUNDS_PER_ORDER`, with a warning if an order reaches it). The
refunded amount needs each refund's own list of refunded items, so the sync
asks once per refund (query `RefundLineItems`) and adds up their
`subtotalSet` (after discounts, without tax). A merchant can also refund by
typing an amount instead of picking items: Shopify then sends no items, only
an "order adjustment" (`REFUND_DISCREPANCY`, e.g. -749.95), which the sync
adds too, as Shopify's own report does. Refunded shipping is left out (it is
not goods). Each refund becomes one
`fact_refunds` row, dated on the day the money went back (shop timezone),
so a March refund of a January order lowers March, not January.

Example: order 1001 (January, 50.00) gets a 10.00 refund on Feb 2 and a
30.00 refund on Mar 5 -> two `fact_refunds` rows, 10.00 on 2026-02-02 and
30.00 on 2026-03-05. Most orders have no refunds, so this costs nothing
for them.

**Points, not request counts.** Each query costs points. Before running it,
Shopify reserves points based on the page sizes we ask for, not on the
data; a list inside a list (line items inside orders) costs far less than
"orders x line items" (measured numbers below). A store's bucket refills
at 100 points per second on a standard plan, and one query may cost at most
1,000. When the bucket is empty Shopify still answers HTTP 200 but the
body says `THROTTLED`; `graphql_request()` then waits exactly long enough
(e.g. needs 700, has 100, refills 100/s -> waits 6 s). To avoid getting
there at all, the sync checks BEFORE each request: it remembers the points
left in the last answer and what each kind of request asked for last time,
adds what has refilled since, and pauses only if THIS request will not fit
(e.g. 50 left 0.5 s ago -> ~100 now; the next orders page asks 137 ->
pauses 0.37 s, while a refund query asking 19 goes at once). Shopify
checks the full asked-for cost before running a query but gives back the
unused part afterwards, so an orders page asked as `first: 100` that
returns 8 orders needs 137 points free but uses only ~20. Every request
prints its real cost (`query cost X (asked Y)`) so the page sizes can be
tuned.
Measured on the dev store (2026-12-19), with 20 line items and 10 refunds
asked per order (`LINE_ITEMS_PER_ORDER`, `MAX_REFUNDS_PER_ORDER`): the
reserved amount depends only on the page sizes we ask for, not on how big
the orders are, and grows slowly. A page of 8 orders reserved 62 points,
100 orders 137, and 250 (Shopify's largest page) 167, so all are far under
the 1,000 limit. If you change any of these sizes or add fields to the
query, run the sync once and check the `asked Y` number again.

**Full order history.** The daily sync asks for orders *changed* in the
last 30 days. A new merchant with 3 years of orders would then see only one
month, so a store's **first** sync loads everything since the store opened
instead. "First" means `dim_merchants.history_loaded_at` is empty (NULL).

- It first loads the usual "changed in the last 30 days" window, so
  today's orders never wait for the history (an old month that keeps
  failing cannot freeze the daily numbers).
- Then it loads one calendar month at a time (`created_at` windows, sorted
  by creation date). Shopify pages through at most 25,000 objects per
  search ([pagination limits](https://shopify.dev/docs/api/usage/pagination-graphql)),
  and a failure costs at most one month. A month that reaches 25,000
  orders may be cut off, so it is loaded again **one day at a time**
  (e.g. a 40,000-order November becomes 30 day searches of ~1,300). Only a
  single day with 25,000+ orders keeps the history pending (a warning says
  so; such a store needs Shopify's bulk export). Example: a store opened 2024-03-10 synced on
  2026-12-05 -> 34 windows, from "March 2024 and earlier" to "December 2026".
- Each order arrives with its current refunds, so old refunds load too.
- When every month has loaded, `history_loaded_at` gets the time, and later
  runs go back to the 30-day window. If a month fails, the date stays
  empty and the next run loads the history again (safe: every write is an
  upsert).
- It needs the **`read_all_orders`** permission. Without it Shopify quietly
  returns only the last 60 days, and the load would look complete. After
  the 30-day window, the sync checks the app's permissions. If it is
  missing (or the check fails), it loads nothing more, prints a warning,
  and leaves `history_loaded_at` empty, so the daily sync keeps working and the history loads on the
  first run after the permission is granted. On a dev store: add it to the
  app's access scopes in the Dev Dashboard, release a new version, then
  approve it on the store (Dev Dashboard -> Install app -> Update). A
  public app must ask Shopify for it (Dev Dashboard -> app -> Settings ->
  Access requests), with a reason.
- Until `history_loaded_at` is set, the dashboard should show "history
  still loading" instead of presenting incomplete totals as final.

**Field mapping** (REST name -> GraphQL name) is listed above
`ORDERS_QUERY` in the code.

---

## Environment Variables

Set these in your `.env` file.

### Core

| Variable | Required | Description |
|---|---|---|
| `DATABASE_URL` | ✅ | Postgres connection string the ETL jobs write to |
| `PROD_DATABASE_URL` | Manual prod deploys only | Production Postgres, used **only** when a person deploys schema changes to production by hand ([docs/database-sop.md](docs/database-sop.md) §2). No code connects to it automatically and no workflow gets it. `scripts/compare_with_shopify.py` only reads its value to refuse to run when `TEST_DATABASE_URL` equals it. |
| `TEST_DATABASE_URL` | ✅ for seeding | Test Postgres used by the seed script, the migration runner (default target) and `daily_seed.yml`. Required by the seed, which stops if it is unset and never falls back to `DATABASE_URL`. |
| `MERCHANT_ID` | ✅ | `dim_merchants.merchant_id` that the API credentials below belong to |

### Shopify

| Variable | Required | Description |
|---|---|---|
| `SHOPIFY_STORE_DOMAIN` | ✅ | e.g. `my-store.myshopify.com` |
| `SHOPIFY_CLIENT_ID` | ✅* | Client ID of the app in the Dev Dashboard. With the secret below, the sync fetches a 24-hour access token itself (client credentials grant; works for stores in the app's own organization, e.g. a dev store) |
| `SHOPIFY_CLIENT_SECRET` | ✅* | Client secret of that app. Never commit or print it |
| `SHOPIFY_ADMIN_ACCESS_TOKEN` | | Optional fixed token (older custom apps). When set and not empty it is used instead of the client ID / secret (*then those two are not needed) |
| (app permissions) | ✅ | Set on the app in the Dev Dashboard: `read_orders`, `read_customers` for the sync; `read_all_orders` for a store's first sync (whole order history; without it Shopify shows only 60 days); `read_reports` for `scripts/compare_with_shopify.py` (Shopify's own sales report) |
| `SHOPIFY_API_VERSION` | | Default `2026-10` (latest stable as of Nov 2026; Shopify supports each version ~12 months) |

### Meta Ads

| Variable | Required | Description |
|---|---|---|
| `META_ACCESS_TOKEN` | ✅ | System-user or long-lived token with `ads_read` |
| `META_AD_ACCOUNT_ID` | ✅ | `act_...` form |
| `META_API_VERSION` | | Default `v19.0` |

### Google Ads

| Variable | Required | Description |
|---|---|---|
| `GOOGLE_ADS_DEVELOPER_TOKEN` | ✅ | From API Center in a Google Ads manager account |
| `GOOGLE_ADS_CLIENT_ID` | ✅ | OAuth2 client (Google Cloud console) |
| `GOOGLE_ADS_CLIENT_SECRET` | ✅ | OAuth2 client secret |
| `GOOGLE_ADS_REFRESH_TOKEN` | ✅ | OAuth2 refresh token with the `adwords` scope |
| `GOOGLE_ADS_CUSTOMER_ID` | ✅ | Ad account to report on, digits only |
| `GOOGLE_ADS_LOGIN_CUSTOMER_ID` | | Manager (MCC) account ID, if access is via an MCC |
| `GOOGLE_ADS_API_VERSION` | | Default `v26`; versions sunset about a year after release |
| `GOOGLE_ADS_API_BASE_URL` | | Default `https://googleads.googleapis.com` |
| `GOOGLE_OAUTH_TOKEN_URL` | | Default `https://oauth2.googleapis.com/token` |

### TikTok Ads

| Variable | Required | Description |
|---|---|---|
| `TIKTOK_ACCESS_TOKEN` | ✅ | Long-lived Business API access token |
| `TIKTOK_ADVERTISER_ID` | ✅ | Advertiser account ID |
| `TIKTOK_API_BASE_URL` | | Default production; sandbox: `https://sandbox-ads.tiktok.com` |
| `TIKTOK_CONVERSION_METRIC` | | Default `complete_payment` |
| `TIKTOK_REVENUE_METRIC` | | Default `total_complete_payment_rate` |

---

## API Credentials

### Google Ads
Reporting docs: [Google Ads API Reporting Overview](https://developers.google.com/google-ads/api/docs/reporting/overview).
1. A **developer token** from API Center in a Google Ads *manager* account. A
   test-access token works only on test accounts. Production data needs Basic access.
2. An OAuth2 **client ID / secret** from a Google Cloud project with the Google Ads API enabled.
3. A **refresh token** for the `https://www.googleapis.com/auth/adwords` scope.
4. If you get access through a manager account, also set `GOOGLE_ADS_LOGIN_CUSTOMER_ID`.

### TikTok
Uses the **TikTok Business (Marketing) API** endpoint
`/open_api/v1.3/report/integrated/get/`. You need a TikTok for Business
developer app approved for reporting, plus a long-lived access token and the
advertiser ID.

> The Research API endpoint `/v2/research/adlib/ad/report/` is TikTok's
> public ad library for researchers. It does not return your own spend or
> conversions, so it can't feed this table.

### Meta
`META_ACCESS_TOKEN` must be a system-user or long-lived token with the
`ads_read` permission.

---

## Testing

Offline unit tests (no network, no database):

```bash
python -m pytest tests -v
```

Rule guard (tenant FKs, `ON CONFLICT` upserts, hardcoded secrets, committed env files):

```bash
python scripts/check_schema_rules.py
```

### Compare our numbers with Shopify's own report

Our promise is exact numbers, so after any change to the sync or a view,
check that what we show still matches what Shopify reports for the same
store and days.

**How it fits in.** `scripts/compare_with_shopify.py` is a read-only check
that sits after a sync: Shopify sync -> our tables -> `view_daily_summary`
-> this script compares that view (plus `fact_orders` for gross sales and
discounts) with Shopify's sales report. It reads Shopify's report through
ShopifyQL (`read_reports` permission) and writes nothing anywhere. It runs on
the **test** database only (`TEST_DATABASE_URL`, `MERCHANT_ID`, and the
Shopify settings from `.env`).

**Run it** (after `python -m etl.extract_shopify`):

```bash
python scripts/compare_with_shopify.py                                  # last 7 full days (to yesterday)
python scripts/compare_with_shopify.py --since 2026-11-01 --until 2026-11-30
```

Each number per day gets a verdict:

| Verdict | Meaning |
|---|---|
| `OK` | Same value on both sides |
| `EXPLAINED (unpaid)` | Differs only by unpaid orders: Shopify counts a sale when the order is placed, we count it once it took money |
| `DIFF` | Anything else: investigate. Shopify's reports can lag (minutes to hours) after refunds, so first run it again later |

Exit code 0 = everything `OK` or `EXPLAINED`, 1 = at least one `DIFF`.

**Compare by hand** (to double-check the script itself):

1. Shopify admin -> **Analytics** -> **Reports** -> open **Sales over time**.
2. Set the date range (e.g. 1-30 Nov) and group **by day**.
3. Read the columns **Orders, Gross sales, Discounts, Returns, Net sales**.
4. Run `SELECT report_date, total_orders, net_sales, total_refunds FROM
   view_daily_summary WHERE merchant_id = <id> ORDER BY report_date;` on the
   test database (Neon SQL editor) and compare day by day. Remember the two
   differences that are expected: unpaid orders (Shopify counts them) and
   test orders (neither side counts them).

**Could an agent do the comparison?** Yes, in two steps:

- **Nightly job (recommended first):** a scheduled GitHub Actions workflow
  runs the sync and then this script on the test store. Exit code 1 fails the
  job, and GitHub emails us. Simple, free, deterministic: the script decides,
  no AI involved.
- **Investigating agent (later):** when the job fails, a scheduled Claude
  agent could read the script's output, look at the orders and refunds of the
  day that differs, and write a short explanation ("refund of order #1017 not
  yet in Shopify's report"). Useful once real stores are connected; it needs
  read-only access to the test database and the store, and costs AI usage per
  run.

---

## Continuous Integration (CI)

| Workflow | Trigger | What it does |
|---|---|---|
| `pr_review.yml` | Every PR to `main` | 1. Unit tests → 2. Rule guard → 3. Claude reviews the diff with `.claude/agents/pr-reviewer.md` (always the copy on `main`) and posts a 🚨 / ⚠️ / 💡 comment. A `VERDICT: BLOCK` fails the check. |
| `daily_seed.yml` | Nightly 02:00 UTC, or by hand | Reseeds the **test** database with fake data |

> The AI review step skips itself on a PR that changes `pr_review.yml`, as a
> safety check. It runs again on the next PR after the change is merged.
>
> The review brief is protected the same way: CI always loads
> `.claude/agents/pr-reviewer.md` from `main`, so a PR cannot weaken the rules
> it is judged by. Changes to the brief take effect after they merge.

---

## Contributing

1. **Read the rules** in [`docs/rules.md`](docs/rules.md). The AI reviewer checks against them.
2. **Create a branch:** `git checkout -b feat/your-feature-name`
3. **Follow the project rules:**
   - Every new table gets `merchant_id ... REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE`
   - Every query is filtered or partitioned by `merchant_id`
   - Every write is an idempotent upsert (`ON CONFLICT ... DO UPDATE`)
   - Parameterized SQL only. No secrets in code or committed files
   - Never run against production. Use `TEST_DATABASE_URL`
4. **Run the checks locally:** `python -m pytest tests -v` + `python scripts/check_schema_rules.py`
5. **Open a pull request to `main`**, then address the AI review comment before merging.

---

## Roadmap

- [x] Shopify order sync with `merchant_id`
- [x] Google Ads connector
- [x] TikTok connector
- [x] Automated PR review (tests, rule guard, Claude)
- [ ] Live-test all connectors
- [ ] Retry/backoff on 429/5xx for all connectors
- [ ] Composite `(merchant_id, date)` indexes on fact tables
- [ ] Schedule the ad-platform syncs in GitHub Actions
- [ ] Optional: rename `meta_reported_*` to `platform_reported_*`
