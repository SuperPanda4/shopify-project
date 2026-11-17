# To-Do: Deferred Work

This file lists work we have agreed on but scheduled for later. When an item
is finished, tick it and add the PR link. Remove it once it has been merged
for a while.

How schema changes are deployed is described in
[database-sop.md](database-sop.md).

---

## 🚀 Launch day: switch to versioned migrations

These tasks run once, when the first real merchant data goes live.

- [ ] **Freeze the baseline.** Copy `sql/tables.sql` to
  `sql/migrations/V001__baseline.sql`. From then on, never edit
  `tables.sql` or `V001`.
- [x] **Build the migration runner.** Done: `scripts/migrate.py`
  (see SOP §2).
- [x] **Single DDL source.** `scripts/seed_mock_data.py` now calls the runner
  instead of keeping its own inline DDL copy.
- [x] `scripts/check_schema_rules.py` `DDL_FILES` now also scans
  `sql/migrations/*.sql`.
- [ ] **Mark the baseline on existing databases.** Production and test
  already have the tables, so record `V001` as applied on each without
  running it:
  - test: `python scripts/migrate.py --mark-applied-through 1`
  - production (manual): `python scripts/migrate.py --db-env PROD_DATABASE_URL --confirm-target --mark-applied-through 1`
- [x] **Direct (non-pooled) host for migrations.** The runner and seed switch
  Neon `-pooler` hosts to direct automatically, so no new secrets are needed.
- [ ] **CI job (on PR).** Add a `postgres` service container (an empty DB) to
  `pr_review.yml`. Run `python scripts/migrate.py` against it, then run it a
  **second time**, which should apply nothing for `V` files. This proves the
  chain builds from zero and is idempotent.
- [ ] **CD job (test DB only).** On merge to `main`, run
  `python scripts/migrate.py` against `TEST_DATABASE_URL` automatically.
  **Production stays a manual deploy** (SOP §2), and no workflow gets the
  production secret.
- [ ] **Release process (idea).** Consider a `release` branch. Merging
  `main` → `release` would be the signal to run the manual production deploy
  for the schema changes in that release.
- [x] **Runner unit tests.** Done: `tests/test_migrate.py` covers the
  offline logic (ordering, edited/missing/duplicate `V` files, transaction
  control rejection, CRLF checksums, statement splitting, the lock and
  hidden connection-string errors) and runs in CI on every PR.
- [ ] Extend `scripts/check_schema_rules.py` `DDL_FILES` to also scan
  `sql/repeatable/*.sql` (it already scans `sql/migrations/*.sql`), in case a
  table is ever created there.
- [ ] Update README and `database-sop.md` §1 to say the project is in the
  post-launch phase.

---

## 🔐 Deferred until the first real reader of the view

- [ ] **Read-only access role and view grants.**
  > **Why this is deferred:** today the only user is `neondb_owner`, which
  > owns every table and view and so already has full rights on them. Grants
  > only matter once a *second* role connects: a dashboard or BI tool, the
  > read API, or a teammate. Setting this up now would do no harm, but it is
  > work for a consumer that doesn't exist yet. Do it when the first real
  > reader appears.

  What to add then:
  - **Group role** `analytics_readonly` (`NOLOGIN`). Create it in a re-runnable
    `DO $$ ... IF NOT EXISTS (SELECT 1 FROM pg_roles ...) $$` block: pre-launch
    at the end of `tables.sql`, post-launch as a `V` file.
  - **Schema access:** `GRANT USAGE ON SCHEMA public TO analytics_readonly;`
  - **Default privileges:**
    `ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO analytics_readonly;`
    Every table or view `neondb_owner` creates afterwards, including views
    recreated by `DROP` + `CREATE`, then automatically gets `SELECT`.
  - **In each `R__` view script**, right after `CREATE VIEW`:
    `GRANT SELECT ON <view> TO analytics_readonly;`. The drop and recreate
    loses the old grants, and this re-adds them in the same transaction.
  - **One login role per consumer**, for example `dashboard_reader`, then
    `GRANT analytics_readonly TO dashboard_reader;`.
    - Create it with **SQL**, by hand in the Neon SQL editor. Never put the
      password in the repo.
    - Don't create it in the Neon console: console roles appear to join
      `neon_superuser`, which has `pg_read_all_data` and `pg_write_all_data`
      (confirmed in our role check). That would make a "read-only" role
      able to write.
  - **Never** point dashboards or tools at `neondb_owner`.
  - **If row-level security is added** (`security_invoker` views, below),
    readers also need `SELECT` on the underlying tables.

---

## 🛠 Schema and ETL improvements (from the Saleor gap analysis)

Ordered by priority. Pre-launch, these can go straight into `tables.sql`.
After launch, each becomes its own `V` file.

- [ ] **Fix the lossy orders upsert** (`etl/extract_shopify.py`). Update all
  mutable columns on conflict: customer, shipping, fees and first order.
  Sync with `updated_at_min` instead of `created_at_min`: refunds now load
  into `fact_refunds` from each order's `refunds` array, but a refund on an
  order older than the sync window is only picked up once the sync uses
  `updated_at_min`. Parse money with `Decimal`. Retry on HTTP 429.
  (Connections are now closed in `try/finally`, with rollback on failure.)
- [ ] **Shopify 60-day order limit.** Without the `read_all_orders` access
  scope, Shopify's Orders API only returns orders *created* in the last 60
  days, whatever filter is used (to be confirmed against Shopify's current
  docs). Even with `updated_at_min`, a refund on an older order (e.g. 90 days)
  would then never reach `fact_refunds`, so `net_sales` and
  `view_customer_metrics.total_spend` stay overstated. Check which scopes the
  app has. Fix: request `read_all_orders`, or receive refunds through the
  `refunds/create` webhook (see "Raw events and webhooks").
- [ ] **Tenant-first indexes** (agreed). Replace `idx_orders_date` and
  `idx_spend_date` with `(merchant_id, order_date)` and
  `(merchant_id, spend_date)`. Add `(merchant_id, order_id)` on
  `fact_order_items`.
- [x] **Composite tenant keys.** Done pre-launch in `tables.sql`: PKs and FKs
  are `(merchant_id, <id>)`, and the ETL and seed `ON CONFLICT` targets match
  (rules.md §2). `fact_ad_spend_daily` keeps its `spend_id` key, which
  already embeds `merchant_id`, and nothing references it.
- [ ] **Ad-account timezones.** Meta, Google and TikTok report days in the
  *ad account's* timezone, which can differ from the shop's
  (`dim_merchants.timezone`). The view joins sales and spend by date, so
  spend can land a few hours off the orders it paid for and distort daily
  MER and CAC. Read each account's timezone (Meta `timezone_name`, Google
  `customer.time_zone`, TikTok advertiser `timezone`), store it on
  `fact_ad_spend_daily`, and flag or align mismatches. Hourly breakdowns
  would be needed for an exact re-bucketing.
- [ ] **FX conversion for ad spend.** `view_daily_summary` leaves ad spend in
  a currency other than the shop's out of `ad_spend`, MER and CAC and lists
  it in `foreign_ad_spend`. Add a daily FX-rate table and convert it
  instead.
- [ ] **Refund detail.** Add `fact_refund_items` (which line items, quantity
  and amount each refund covered, for product-level return rates). Also
  capture shipping refunds and order adjustments, which `refund_amount`
  excludes today.
- [ ] **Product soft delete.** Add `dim_products.deleted_at` (or
  `is_active`) so products removed in Shopify are marked instead of deleted
  (rules.md §1 forbids hard deletes in production).
- [ ] **`channel` default.** `fact_ad_spend_daily.channel` still defaults to
  `'Meta'`, which mislabels a row whose loader forgets the channel. Make it
  `NOT NULL` with no default, like `currency` (rules.md §3, "No Silent
  Defaults").
- [ ] **Missing loads.** Load line items, customers and products from
  Shopify, and compute `cogs_total` and `shipping_cost`.
- [ ] **Money types.** Change `NUMERIC(10,2)` to `NUMERIC(14,4)`, and add a
  `currency` column on `fact_orders` (`fact_ad_spend_daily` has one).
- [ ] **Sync state and run log.** Add `sync_state` (a watermark per merchant
  and source) and `sync_runs` (status, row counts and errors per run).
- [ ] **Connector interface.** Put a shared runner and retries behind one
  interface for Shopify, Meta, Google and TikTok. TikTok already has retries
  (`tiktok_get` in `etl/extract_tiktok.py`: 429/5xx, timeouts, TikTok code
  40100, `Retry-After`); generalize it for the other connectors.
- [ ] **Raw events and webhooks.** Add a `raw_events` table and a Shopify
  webhook receiver for `orders/updated` and `refunds/create`.
- [ ] **Database-enforced isolation.** Enable row-level security with
  `app.merchant_id`, and set `security_invoker` on the views.
- [ ] **Rollups.** Replace the heavy `view_daily_summary` with a per-merchant
  refreshed rollup or materialized view.
- [ ] **Read API.** Add a tenant-authenticated FastAPI or GraphQL layer over
  the views.
- [ ] **Partitioning.** Partition the fact tables by month once row counts
  justify it.
- [ ] **Drop the `ORDER BY` from `view_daily_summary`.** It sorts every
  tenant's rows on each query, even when a consumer filters by
  `merchant_id`. First check that no consumer relies on the order. Then
  remove it and let consumers add `ORDER BY report_date` themselves.
- [ ] **Rename columns.** Rename `meta_reported_conv` and `meta_reported_rev`
  to platform-neutral names using expand, then contract. See SOP §4b,
  example 3.

---

## 🔒 Privacy compliance (Shopify mandatory webhooks)

- [ ] **Redact requests: receive, notify, delete.** Shopify sends
  `shop/redact` about 48 hours after a merchant uninstalls the app, and
  `customers/redact` when a customer asks to be forgotten. Both are legally
  required deletions with a deadline (30 days at the time of writing;
  confirm against Shopify's current docs).
  - **Receive:** the webhook receiver (see "Raw events and webhooks")
    verifies the HMAC signature and records the request with its received
    time and deadline.
  - **Notify:** send an alert (email or Slack) on every redact request, plus
    a reminder if one is still open a few days before its deadline, so no
    deletion is missed.
  - **Delete:** `shop/redact` → `DELETE FROM dim_merchants WHERE merchant_id
    = ...` (the cascade removes all child rows). `customers/redact` → delete
    the `dim_customers` row; orders stay, with `customer_id` set to NULL
    (`ON DELETE SET NULL (customer_id)`). Start with a person running the
    delete after the alert (rules.md §1: destructive SQL needs explicit
    confirmation); automate it once the flow is trusted.
  - **Flaw to avoid:** if the request log has the usual
    `merchant_id ... ON DELETE CASCADE`, deleting the merchant also deletes
    the record that the deletion happened. The log needs `merchant_id`
    **without** a foreign key, and only non-personal fields (ids, request
    type, timestamps). That is a second exception to rules.md §2, so record
    it there before adding the table.
- [ ] **Uninstall without deleting.** On `app/uninstalled`, mark the merchant
  inactive (e.g. `dim_merchants.status` + `uninstalled_at`) and stop its
  syncs; only `shop/redact` deletes. A reinstall before then reactivates the
  same `merchant_id` with its history intact.

---

## 📊 Reporting: refunds across months and monthly statistics

- [ ] **Refund cohort view.** `view_daily_summary` counts a refund on the day
  it happened (an order on 28.11 refunded on 04.12 reduces December), which
  matches Shopify's own reports and keeps closed months stable. Add a second
  `R__` view grouped by the **order's** date (join `fact_refunds` to
  `fact_orders`, group by `fact_orders.order_date`) to answer "what share of
  November's orders were refunded". Label it "as of today" on the dashboard:
  its past months keep changing as late refunds arrive.
- [ ] **Monthly statistics: three aggregation rules.** Monthly figures are
  built from the daily, shop-local data with `date_trunc('month', ...)`:
  1. **Sums roll up.** Net sales, ad spend, orders and refunds can be summed
     from days to months.
  2. **Ratios do not roll up.** MER, CAC and margin % must be recomputed
     from the monthly sums (e.g. `sum(net_sales) / NULLIF(sum(ad_spend), 0)`),
     never averaged from daily values.
  3. **Distinct counts do not roll up.** Unique customers per month must be
     counted from `fact_orders` for the whole month; summing daily counts
     double-counts a customer who ordered on two days.
  Once data volumes justify it, serve months from a materialized view (see
  "Rollups").

---

## 🏗 Infrastructure

- [ ] **Investigate migrating from Neon to Supabase.** List the benefits and
  disadvantages before deciding. Points to compare: price at our expected
  data size; branching (Neon branches are our test DB and restore points);
  connection pooling and direct connections (the migration runner needs a
  direct host for its advisory lock, SOP §2); backups and point-in-time
  restore; row-level security and auth (useful for the planned read API and
  `app.merchant_id` isolation); built-in extras (auth, storage, edge
  functions, a REST API over the views); region/latency; and lock-in.
  **Hard requirement for any provider: PostgreSQL 15 or later.** The schema
  uses `ON DELETE SET NULL (customer_id)` / `(variant_id)` (sql/tables.sql),
  which older versions reject. Neon currently runs 18.
