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
  mutable columns on conflict: refunds, customer, shipping, fees and first
  order. Sync with `updated_at_min` instead of `created_at_min`. Parse money
  with `Decimal`. Close connections in `try/finally`. Retry on HTTP 429.
- [ ] **Tenant-first indexes** (agreed). Replace `idx_orders_date` and
  `idx_spend_date` with `(merchant_id, order_date)` and
  `(merchant_id, spend_date)`. Add `(merchant_id, order_id)` on
  `fact_order_items`.
- [ ] **Composite tenant keys.** Change the PKs and FKs to
  `(merchant_id, <id>)` and update the ETL `ON CONFLICT` targets in the same
  release.
- [ ] **Missing loads.** Load line items, customers and products from
  Shopify, and compute `cogs_total` and `shipping_cost`.
- [ ] **Money types.** Change `NUMERIC(10,2)` to `NUMERIC(14,4)`, and add a
  `currency` column on `fact_orders`.
- [ ] **Sync state and run log.** Add `sync_state` (a watermark per merchant
  and source) and `sync_runs` (status, row counts and errors per run).
- [ ] **Connector interface.** Put a shared runner and retries behind one
  interface for Shopify, Meta, Google and TikTok.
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
