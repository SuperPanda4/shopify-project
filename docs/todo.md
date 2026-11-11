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
  already have the tables. Run
  `python scripts/migrate.py --mark-applied-through 1` on each, so `V001`
  is recorded as applied without running.
- [x] **Direct (non-pooled) host for migrations.** The runner and seed switch
  Neon `-pooler` hosts to direct automatically, so no new secrets are needed.
- [ ] **CI job (on PR).** Add a `postgres` service container (an empty DB) to
  `pr_review.yml`. Run `python scripts/migrate.py` against it, then run it a
  **second time**, which should apply nothing for `V` files. This proves the
  chain builds from zero and is idempotent.
- [ ] **CD job (on merge to `main`).** Run the runner on the **test DB**
  first. Then run it on **production**
  (`--db-env DATABASE_URL --confirm-target`), gated by a GitHub
  `production` environment with required reviewers (manual approval).
- [ ] **Runner unit tests.** Add `tests/test_migrate.py` for the
  offline planning logic: ordering, edited/missing `V` file, duplicate
  versions, `BEGIN`/`COMMIT` rejection, CRLF checksum, statement split.
- [ ] Update README and `database-sop.md` §1 to say the project is in the
  post-launch phase.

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
- [ ] **Rename columns.** Rename `meta_reported_conv` and `meta_reported_rev`
  to platform-neutral names using expand, then contract. See SOP §4b,
  example 3.
