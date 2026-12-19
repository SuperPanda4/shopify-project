# To-Do: Deferred Work

This file lists work we have agreed on but scheduled for later. When an item
is finished, tick it and add the PR link. Remove it once it has been merged
for a while.

How schema changes are deployed is described in
[database-sop.md](database-sop.md).

---

## 🚀 Launch day: switch to versioned migrations

These tasks run once, when the first real merchant data goes live.

- [ ] **Clean test orders out of the database (before launch).** Since
  PR #20 the sync skips Shopify test orders (`test` flag), but orders
  loaded BEFORE that change stay in `fact_orders` / `fact_refunds` (with
  their customers) and would count as sales. We do not store the flag, so:
  for each merchant already synced, ask Shopify for the `test` flag of the
  loaded order ids (read-only), list the test ones, and delete them (with
  their refunds and customers left without orders) only after explicit
  confirmation (rules.md §1). Dev store merchant 2001: done on 2026-11-29
  (11 orders, 10 customers). Then run `scripts/compare_with_shopify.py`:
  no DIFF may remain.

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

- [ ] **Fix the lossy orders upsert** (`etl/extract_shopify.py`).
  - [x] The sync asks for orders by `updated_at_min` instead of
    `created_at_min`, so a refund on an order older than the window is picked
    up (subject to the 60-day limit below).
  - [x] On conflict the upsert refreshes `customer_id`, `shipping_collected`
    and `gateway_fee_est` as well as status and amounts.
  - [x] **First orders are derived, not stored.** Shopify's `orders_count`
    is the customer's count *today*, so a stored flag went wrong for any
    order loaded after the customer ordered again. `fact_orders` no longer
    has `is_first_order`; `view_daily_summary` counts an order as a new
    customer when it is that customer's earliest order in `fact_orders`.
    Guest checkouts are excluded from `new_customers` / CAC and reported in
    `guest_orders`. Exact once a merchant's full history is loaded (first
    load, `read_all_orders`). Existing databases keep a leftover
    `is_first_order` column until the pre-launch rebuild (SOP §4a); nothing
    reads or writes it. Dropped from the test DB on 2026-11-23
    (`ALTER TABLE fact_orders DROP COLUMN IF EXISTS is_first_order`).
  - [x] Money is parsed with `Decimal`, and requests retry on HTTP 429 / 5xx
    and network errors (`shopify_get`, honoring `Retry-After`).
  (Connections are now closed in `try/finally`, with rollback on failure.)
- [x] **Shopify 60-day order limit.** Done 2026-12-05: a store's first
  sync loads the recent window, then its whole history month by month. It
  needs `read_all_orders` (checked; if missing, only the recent window
  loads and the history stays pending). A month that may have been cut off
  by Shopify's paging limit also keeps the history pending. `dim_merchants.history_loaded_at`
  records when it finished (README, "Full order history"). Follow-ups:
  - **Public app: ask Shopify for `read_all_orders`** (Dev Dashboard ->
    app -> Settings -> Access requests, with a reason) before launch.
    Until approved, a merchant's sync loads the last 30 days only and
    warns; the history loads on the first run after approval. The
    dashboard must then show "history still loading" (below), or the
    merchant sees 30 days as if it were everything.
  - **Existing databases get the column automatically.** `tables.sql`
    has an idempotent `ALTER TABLE dim_merchants ADD COLUMN IF NOT EXISTS
    history_loaded_at TIMESTAMPTZ;` right after the table, so
    `scripts/migrate.py` adds it wherever it is missing (test DB and
    production already have it, added by hand 2026-12-06). Every existing
    merchant then has NULL, so its next sync loads its whole history
    (usually wanted: 30-day syncs never loaded older orders). Only for a
    merchant whose whole history is known to be loaded already, skip that
    reload: `UPDATE dim_merchants SET history_loaded_at = now() WHERE
    merchant_id = ...;`.
  - **Resume point for the history load.** A failure in a late month
    makes the next run start again from the first month (every finished
    month is loaded again; correct thanks to upserts, but slow and costly
    for a store with years of orders). Store the last finished window
    (e.g. in the planned `sync_state` table, see "Sync state and run log")
    and continue from there.
  - **Very big stores: bulk export.** A month with 25,000+ orders is
    already split into day windows (done 2026-12-06); only a single DAY
    with 25,000+ orders keeps the history pending (the sync warns).
    Shopify's bulk operations (`bulkOperationRunQuery`) export everything
    as one file with no paging; use them for such stores.
  - **Dashboard:** show "history still loading" while `history_loaded_at`
    is NULL.
  - **Dev store (2026-12-06):** without `read_all_orders` the sync stopped
    with the clear message and loaded nothing. Granting it took a new app
    version in the Dev Dashboard AND approving the "All orders" permission
    on the store (Dev Dashboard -> Install app -> Update); opening the app
    did not ask. Then: 2 windows (November and earlier: 18 orders, 11 test
    skipped; December: 0), `history_loaded_at` set, the next run went back
    to 30 days. Compare: all OK.
  - **Prove orders older than 60 days really come (dated check).** Today
    every dev store order is younger than 60 days, so they would come even
    WITHOUT `read_all_orders`: the permission's effect is not proven yet.
    On or after **2027-01-23** (the 23 Nov orders pass 60 days; late
    February gives a clear margin, ~3 months):
    1. Set `history_loaded_at` back to NULL for merchant 2001 (test DB).
    2. Run `python -m etl.extract_shopify`: the 23 Nov orders must be in
       the "November and earlier" window (the €2,629.95 order).
    3. Run `scripts/compare_with_shopify.py --since 2026-11-23 --until
       2026-11-30`: all OK or explained.
    Fake orders in our database would not prove this: the sync reads from
    Shopify, so only orders that are really old IN SHOPIFY test the limit.
  - **Refunds after the history load:** an old order refunded later comes
    back through the daily `updated_at` window, which also needs
    `read_all_orders` for orders older than 60 days (granted by then).
- [ ] **Dev store test: runbook (do the steps in order).** Until now the
  sync has run only against fake Shopify answers. Since 2026-11-22
  `tests/test_extract_shopify_db.py` runs its real SQL on the test DB (two
  syncs, changed data, rolled back), so a failure below is about what
  Shopify really sends, not our SQL. Write every finding into the todo item
  it belongs to and fix the extractor, the mocks or a view where they
  differ.

  **Status 2026-12-19:** A, B1, B2, B3, B4, C1 and C3 done; C2 partly
  done (the one-visit question cannot be tested on a password-protected
  dev store); B5 and C4 not started. Each step below says what is still
  open.

  **A. Set up (once)** ✅ Done 2026-11-23 (merchant 2001; `read_reports`
  for C3 on 2026-11-29, `read_all_orders` on 2026-12-06).
  1. Create a free development store from a Shopify Partner / Dev Dashboard
     account (test orders there cost nothing).
  2. Create the app for that one store **in the Dev Dashboard** (Shopify's
     docs: "If you're building a solution for a single store, then create
     your custom app in the Dev Dashboard"). Scopes: `read_orders`,
     `read_customers` (and `read_reports` for step C3). Get the Admin API
     access token as Shopify's docs describe at the time
     (https://shopify.dev/docs/apps/build/authentication-authorization);
     the process has changed in 2025-26, so check it rather than follow an
     old tutorial.
  3. Put the store domain and token in `.env` only
     (`SHOPIFY_STORE_DOMAIN`, `SHOPIFY_ADMIN_ACCESS_TOKEN`), never in code,
     chat or commits. Point `DATABASE_URL` at the TEST database.
  4. Add the store as a merchant on the test DB with its REAL currency and
     time zone (Shopify admin > Settings > General), and set `MERCHANT_ID`
     to the same id:
     `INSERT INTO dim_merchants (merchant_id, store_name, myshopify_domain,
     currency, timezone) VALUES (2001, 'Dev store', '<shop>.myshopify.com',
     'EUR', 'Europe/Athens');`
     A wrong time zone puts every order on the wrong day.

  **B. Orders, refunds, customers**
  1. In the dev store, place test orders: one with a customer account, one
     as a guest WITH an email, one with a discount, one with shipping.
     Open some through links you build yourself, e.g.
     `https://<shop>/?utm_source=facebook&utm_medium=paid&utm_campaign=t1`,
     `...?gclid=test123`, `...?fbclid=test456`, and one by typing the address.
     ✅ **Done.** Orders #1001–#1014 (2026-11-23 to 2026-11-29): customer
     account, discount (Olga's order) and the UTM / gclid links.
     Order #1019 (2026-12-19, "order A"): guest checkout WITH an email,
     Express shipping, link `?utm_source=facebook&utm_medium=paid&utm_campaign=onevisit`.
     How to place a REAL (non-test) order on the dev store: storefront
     checkout in a private window, US address (the store's markets are US
     and Canada only), payment "Cash on Delivery", then in the admin
     "Collect payment -> Mark as paid". The test card (Bogus Gateway) makes a
     test order, which the sync skips. Do NOT use a draft order from the
     admin: staff attach its customer by hand and it has no visit data.
     Shipping: Express $15 arrived as `shipping_collected` = 13.98, the
     shop-currency (EUR) amount Shopify shows on the order.
  2. `python -m etl.extract_shopify`, then check `dim_customers`,
     `fact_orders`, `fact_refunds`: right local dates, amounts, statuses?
     Does the guest WITH an email arrive with a customer id (Shopify creates
     a profile for it)? Note the printed `query cost` lines (tune
     `ORDERS_PER_PAGE` / `LINE_ITEMS_PER_ORDER` if a page gets near 1,000).
     ✅ **Done.** Dates, amounts and statuses checked with
     `scripts/compare_with_shopify.py` (23 Nov, 29 Nov, 5 Dec: all OK or
     explained).
     - **Guest with an email (2026-12-19):** order #1019 arrived WITH a
       customer id and a new `dim_customers` row (Shopify creates a profile
       for the email). So such guests count in `new_customers` and CAC;
       only orders with no email at all stay guests (`customer_id` NULL).
     - **Query cost (2026-12-19, 19 orders incl. test ones):** a page of 8
       orders asked for 62 points and used 45-46; a page of 3 asked 62 and
       used 17-18; each refund lookup (query 3) asked 19 and used 10-15;
       store settings 1. Our estimate in `extract_shopify.py` ("~715 of the
       1,000 cap") is about 11x too high: Shopify charges roughly 8 points
       per order here. Page sizes NOT changed yet. The asked cost depends
       on the query's page sizes (`ORDERS_PER_PAGE`, `LINE_ITEMS_PER_ORDER`),
       not on the orders: 62 for a page of 3 and for a page of 8. Only the
       used cost depends on the data: it is taken from the store's points
       budget, which refills 100 points per second; 1,000 is the most a
       single query may ASK (reserve). So try `ORDERS_PER_PAGE = 50` on
       the dev store, note the asked cost, then fix the comment in
       `extract_shopify.py` (far fewer requests for a big history load).
       **Done 2026-12-19:** asked cost 50 orders -> 107, 100 -> 137,
       250 (Shopify's maximum) -> 167. `ORDERS_PER_PAGE` raised from 8 to
       100 and the comment rewritten with these numbers.
  3. Refund part of an order in the admin, run again: does the order come
     back (does its `updatedAt` change on a refund)? One new
     `fact_refunds` row, status updated, nothing duplicated?
     ✅ **Done 2026-12-05:** two refunds of 29 Nov orders (#1014 and Olga's
     order) were picked up by the next sync, so a refund does change the
     order's `updatedAt`. Each landed as its own row on 5 Dec, 29 Nov
     unchanged, compare all OK. Found and fixed the typed-amount refund bug
     (`REFUND_DISCREPANCY`, see "Refund detail").
  4. Edit an order's shipping or customer, run again: refreshed?
     ✅ **Done 2026-12-19** on order 19070342136038 (paid, 729.95): in the
     admin the customer was changed (Kate test -> Bob test) and a product
     added with "Edit" (Ski wax 49.95, extra amount NOT collected). After
     one sync: `customer_id` 31508701577446 -> 31474462851302,
     `gross_sales` 729.95 -> 779.90, `financial_status` paid ->
     `partially_paid`. Finding: a `partially_paid` order is left out of our
     sales until the rest is paid (same rule as unpaid orders: we count
     money received), while Shopify's report probably still counts it. Say
     so on the merchant page; check it with `compare_with_shopify.py` for
     29 Nov (expect a DIFF explained by this order).
     Note: the first try edited a TEST order (Ivan test), which never
     reaches our database; pick real orders for these checks.
  5. Redaction: create a customer with an order, delete the customer /
     request data erasure, change the order (add a tag), run again. Is the
     `customer` object still in the order, or null? (Decides whether the
     do-not-restore list in "Redact requests" is enough on its own.)
     ❌ **Not done yet.** Most important open step before launch: the
     answer shapes the redact handler.

  **C. Visit data and reports**
  1. For the link orders of B1: what do `source`, the UTM tags,
     `*_ad_click` and `attribution_ready` hold? Which channel does
     `view_channel_summary` show? Do test orders get visit data at all
     (Shopify's docs leave test orders out of one journey field)?
     ✅ **Done 2026-11-29:** UTM tags arrive and set the channel; click ids
     never arrive (Shopify drops the query string from `landingPage`).
     Decided: UTMs on every ad. Details in "Channel attribution:
     follow-ups", item 1.
  2. How long until `ready` turns true, and does the order's `updatedAt`
     change when it does? Does a one-visit order have `lastVisit` filled, or
     only `firstVisit`? If only first, add a first-visit fallback to the
     view ("Channel attribution: follow-ups").
     🟡 **Partly done:** `ready` turns true ~5-15 min after the order
     (2026-11-29; #1019 on 2026-12-19: false on the sync right after the
     order, true on a sync ~15 min later, visit columns then filled).
     - **`updatedAt` question: low stakes, left open.** The daily sync
       re-reads every order changed in the last 30 days, and an order's own
       creation counts, so it is re-read for 30 days anyway; visit data
       ready after 15 minutes is always caught.
     - **One-visit question: cannot be tested on a dev store.** #1019 was
       meant to be one visit, but Shopify counted 2 sessions: entering the
       store password was the first ("direct", no UTM), the tagged link the
       second (`facebook` / `onevisit`, source label "an unknown source").
       A dev store always has a password, so check it with the first real
       store, or add the first-visit fallback to `view_channel_summary`
       now (harmless if `lastVisit` is always filled).
  3. Compare our Net Sales and Orders with Shopify Analytics for the same
     days ("Compare our numbers with Shopify's own reports").
     ✅ **Done 2026-11-29 to 2026-12-05** with
     `scripts/compare_with_shopify.py`: all OK or explained (unpaid orders,
     Shopify's report lagging after refunds). Shipping covered by #1019
     (2026-12-19); tax still to cover (the dev store has no tax).
  4. Merge two customer profiles that both have orders, run again
     ("Customer profile merges").
     ❌ **Not done yet.**

  Keep the dev store: re-run this list after any change to the sync or a
  view.
- [ ] **Move the Shopify ETL from the REST to the GraphQL Admin API (launch
  blocker).** CODE DONE 2026-11-19 (offline tests pass, queries validated
  against the 2026-10 schema). Still open, needs a dev store:
  - Run the sync on real orders and check the printed `query cost` lines;
    tune `ORDERS_PER_PAGE` / `LINE_ITEMS_PER_ORDER` so a page stays well
    under 1,000 points. **Checked 2026-12-19:** a page of 8 orders asks
    62 points (far under 1,000; details in the runbook, B2). Done
    2026-12-19: raised to 100 orders per page (asks 137 points).
  - Check the stored totals against Shopify's own reports for the same days.
  - Shopify shows only the last 60 days of orders unless the app has the
    `read_all_orders` permission; request it before any backfill longer than that.
  Original notes, kept for reference: `etl/extract_shopify.py` called the REST endpoint `orders.json`.
  Shopify's REST docs (https://shopify.dev/docs/api/admin-rest, checked
  2026-11-18): "The REST Admin API is a legacy API as of October 1, 2024" and
  "Starting April 1, 2025, all new public apps must be built exclusively with
  the GraphQL Admin API". No shutdown date is given, so REST is fine for
  learning and dev-store testing, but a public app must use GraphQL.
  - Same query, new shape: orders filtered by `updated_at` (GraphQL search
    syntax, e.g. `query: "updated_at:>=2026-11-17T00:00:00Z"`), with their
    customer, refunds and money fields.
  - Paging changes: GraphQL returns `pageInfo { hasNextPage endCursor }`
    instead of the REST `Link` header.
  - Rate limit changes: GraphQL charges each query in points from a bucket
    that refills over time (not "about 2 requests per second"). Read the cost
    in the response's `extensions.cost` and slow down before running out;
    `shopify_get`'s retry still covers 429 / 5xx.
  - Ids change shape: GraphQL ids look like `gid://shopify/Order/1001`. Store
    only the number so `order_id`, `customer_id` and `refund_id` keep their
    current values and keys.
  - Keep the existing tests' behaviour (guests, local dates, refunds, Decimal
    money, which columns the upsert refreshes) and swap the mocked payloads to GraphQL.
  - Do it together with the "Dev store test: runbook" above, so the two
    versions can be compared on the same orders.
  - Tip: Shopify's Dev MCP server (docs search and GraphQL query validation
    for AI agents, no account needed) helps here:
    `claude mcp add --transport stdio shopify-dev-mcp -- npx -y @shopify/dev-mcp@latest`
- [ ] **Shopify API limits: check the sync against them** (reviewed
  2026-11-20 from Shopify's "API limits" page; rate limits handled first).
  - **Input arrays max 250 items.** Not affected today: the sync sends no
    list inputs, only single values (a cursor, a search text, page sizes of
    8 / 20 / 100). Recheck if we ever look up many records by id in one
    request (e.g. `nodes(ids: [...])`): split the ids into groups of 250.
  - **Paging stops at 25,000 objects.** A daily 7-day sync is far below it,
    but a first full load of a big store (e.g. 2 years of orders) could
    reach it. Read https://shopify.dev/docs/api/usage/pagination-graphql#pagination-limits
    to see what Shopify returns at the cap, then make the sync notice it
    instead of stopping silently. Example: 40,000 orders changed in the
    window -> paging ends around 25,000 and the rest never load. Fix by
    splitting the window into smaller date ranges, or with bulk operations
    (below).
  - **Idempotency keys.** Not needed today: they are for requests that
    CHANGE things in Shopify (payments, billing, inventory), and the sync
    only reads. A failed run is already safe to repeat on our side: each
    page commits on its own and every insert is an upsert. Recheck if the
    app ever writes to Shopify, e.g. app billing charges.
  - **Bulk operations for big loads.** Use a bulk query for the first
    history load at install (and any long backfill): Shopify runs the whole
    query itself, with no 1,000-point or rate limit, and returns one file to
    download. Keep the normal paged query for the small daily sync. Needs:
    "Bulk queries" enabled for the app in the Dev Dashboard (it switches off
    again after 31 days unused), `read_all_orders` for more than 60 days, and
    code to start the job, wait for it, then load the JSONL file. API
    2026-01+ allows up to five bulk queries per store at once.
    https://shopify.dev/docs/apps/build/apis/graphql-admin/bulk-operations/queries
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
  capture shipping refunds and the other order adjustment reasons
  (restocking fee, return shipping fee), which `refund_amount` excludes
  today. Refunds by typed amount (`REFUND_DISCREPANCY`) are included since
  2026-12-05. Refunds of that kind loaded BEFORE that fix are stored as
  0.00 and are corrected only when their order is synced again: reload
  that merchant's history once (set `dim_merchants.history_loaded_at`
  back to NULL; the next sync reloads every month). Done on the dev store
  2026-12-06: 0.00 -> 749.95.
  Not checked on a real store yet:
  - items picked AND a SMALLER amount typed (we expect a positive
    adjustment, subtracted; the sync warns if a refund comes out below 0);
  - a typed amount on a store with TAX, above all one whose prices are
    shown before tax (e.g. US): an adjustment keeps its tax apart
    (`taxAmountSet`), while refunded items follow the store's tax
    setting, so `refund_amount` could be off by that tax. The dev store
    has no tax.
- [ ] **Product soft delete.** Add `dim_products.deleted_at` (or
  `is_active`) so products removed in Shopify are marked instead of deleted
  (rules.md §1 forbids hard deletes in production).
- [x] **`channel` default.** Done 2026-11-22: `fact_ad_spend_daily.channel`
  is `NOT NULL` with no default, like `currency` (rules.md §3, "No Silent
  Defaults").
- [ ] **Missing loads.** Load line items, customers and products from
  Shopify, and compute `cogs_total` and `shipping_cost` (see "Product and
  shipping costs: plan" under Reporting: they change the dashboard's numbers).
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
  - **The redact log: a small config/reference table in the database.** It
    records every redact request (merchant id, customer id for
    `customers/redact`, request type, received time, deadline, done time).
    It is not Shopify data; it is our own bookkeeping, like
    `schema_migrations`. It has two jobs: proof that we deleted, and the
    **do-not-restore list** (next bullet).
    - **Flaw to avoid:** if the log has the usual
      `merchant_id ... ON DELETE CASCADE`, deleting the merchant also deletes
      the record that the deletion happened. The log needs `merchant_id`
      **without** a foreign key, and only non-personal fields (ids, request
      type, timestamps). That is a second exception to rules.md §2, so record
      it there before adding the table.
  - **Do-not-restore list (required before the redact handler ships).**
    Re-fetching an order (the sync asks Shopify for orders by `updated_at`)
    can bring a deleted customer back: the customer upsert re-creates the
    `dim_customers` row, and `customer_id = EXCLUDED.customer_id` in the
    orders upsert re-links the order. So at the start of each sync, read the
    redacted customer ids for the merchant from the redact log (the daily job
    remembers nothing between runs, so the list must live in the database).
    For every incoming order whose customer id is on the list: set
    `customer_id = None` (treat it as a guest checkout) and do not write a
    `dim_customers` row. Add a test with a redacted id in the payload.
    Already in place (permanent rule, not a stopgap): the orders upsert never
    fills an empty `customer_id` back in, so an order unlinked by a deletion
    stays unlinked when re-fetched. The list is still needed for what that
    rule cannot see: the `dim_customers` row being re-created, and orders
    inserted fresh (e.g. after a data refresh), where there is no old row.
- [ ] **Uninstall without deleting.** On `app/uninstalled`, mark the merchant
  inactive (e.g. `dim_merchants.status` + `uninstalled_at`) and stop its
  syncs; only `shop/redact` deletes. A reinstall before then reactivates the
  same `merchant_id` with its history intact.

---

## 🔑 Launch: app install, store tokens and scheduled syncs

Today nothing does this: one store's domain and token sit in `.env`, and
the sync is started by hand (`python -m etl.extract_shopify`). The sync
itself already works per store (one GraphQL request = one store, picked
by the domain in the URL and the token in the header; see README "How the
Shopify sync fetches orders").

**Open decision first: is this a web app?** A Shopify app that merchants
install needs a small web server for at least the install step (Shopify
redirects the merchant to our URL to hand over the token) and the
mandatory webhooks (see "Privacy compliance"). Whether the dashboard is
also a web app (embedded in the Shopify admin or stand-alone) is not
decided yet. Discuss before starting the items below.

- [ ] **Install flow (OAuth).** When a merchant clicks Install, Shopify
  sends them to our app's URL; the app exchanges the code it receives for
  an **access token** for that shop. Create or reactivate the
  `dim_merchants` row (domain, currency, timezone read from the shop) and
  save the token. Use Shopify's official library for the chosen language
  instead of hand-written OAuth. Ask only for the permissions we use
  (`read_orders`, `read_customers`, `read_products`; `read_all_orders` for
  backfills older than 60 days).
- [ ] **Table for store tokens: `merchant_credentials`.** The token is a
  password to the merchant's store, so it is stored encrypted and apart
  from the analytics tables. Suggested shape (follows docs/rules.md §2):
  ```sql
  CREATE TABLE merchant_credentials (
      merchant_id      BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
      provider         VARCHAR(32) NOT NULL,   -- 'shopify', later 'meta', 'google_ads', 'tiktok'
      token_encrypted  BYTEA NOT NULL,         -- encrypted with a key from an env var, never plain text
      scopes           TEXT NOT NULL,          -- permissions granted, e.g. 'read_orders,read_customers'
      installed_at     TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
      updated_at       TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY (merchant_id, provider)
  );
  ```
  The shop domain already lives in `dim_merchants.myshopify_domain`.
  Decide between an encrypted column like this (key in an env var / GitHub
  Secret) and a secrets manager; docs/rules.md §4 forbids plain-text
  secrets. Delete the row on `app/uninstalled` (the token is dead anyway)
  and on `shop/redact`. Only the sync job and the install handler may read
  it, never the dashboard's read-only role.
- [ ] **Sync every store on a schedule.** A scheduled job (e.g. GitHub
  Actions cron, or the web app's own scheduler) loops over active
  merchants: for each, read its domain and token, run
  `extract_and_load_orders` for that `merchant_id`. One store failing
  must not stop the others. Needs `extract_shopify.py` to take the
  merchant, domain and token as arguments instead of reading them from
  `.env`.
  - When one process syncs many stores (or runs for hours), the cached
    token in `_token_cache` must be per store, and dropped on an HTTP 401
    from GraphQL (token revoked mid-run), then fetched again once. Today
    each run is one store and exits, so a 401 just fails that run (PR #18
    review, 2026-11-24). The token messages then also need the
    `merchant_id` (today they name only the store domain).
  - Refund days are fixed once loaded (like `order_date`), so a refund row
    stored with a wrong day (e.g. by an old bug) is not corrected by a
    re-sync; fixing it takes a manual UPDATE of that row.
- [ ] **Each store has its own rate-limit bucket**, so stores can sync side
  by side without slowing each other down; one store's syncs still run one
  at a time.

---

## 📊 Reporting: refunds across months and monthly statistics

- [ ] **Refund and month-over-month KPIs (idea 2026-12-05).** Why: today a
  refund counts on the day it happened (matches Shopify, keeps closed months
  stable). Dev store example: 29 Nov net sales +3,086.81, then two refunds of
  those orders on 5 Dec make December -1,406.91, so the merchant thinks
  "December is losing money" while December had no bad sales. Keep the
  current numbers; ADD these next to them:
  1. **Where this month's refunds come from** (easy). Split a month's
     refunds into "for this month's orders" and "for earlier months'
     orders" (join `fact_refunds` to `fact_orders`, compare the months of
     `refund_date` and `order_date`). Example: "December refunds 1,406.91,
     100% for earlier orders."
  2. **Each month's sales after their later refunds** (refund cohort view).
     A second `R__` view grouped by the ORDER's month: net sales minus every
     refund those orders ever got. Example: "November orders: sold 3,086.81,
     refunded later 1,406.91, really earned 1,679.90." Label it "after
     refunds so far": past months keep changing as late refunds arrive.
  3. **Share of sales lost to refunds** (easy). Refunds / (gross sales -
     discounts), per ORDER month (from 2) so it is a true quality signal.
     Example: November 1,406.91 / 4,466.81 = 31%. Per refund month it mixes
     old and new orders and can scare for no reason.
  4. **Better or worse than last month** (easy, once months exist). For
     each monthly figure (net sales, orders, refunds, MER, AOV), the change
     vs the previous month, in amount and %: "net sales +12% vs November".
     Ratios are recomputed from monthly sums first (see "Monthly
     statistics" below), then compared. Show "n/a" when last month is 0,
     and maybe also vs the same month last year (seasonality: December vs
     November is always up for most shops).
  Later, with product costs (see "Product and shipping costs: plan"): the
  REAL loss of a refund depends on whether the goods came back.
  `refundLineItems.restockType` tells it: Olga's board was restocked (small
  loss), Kate kept hers (loss = full product cost). Needs COGS first.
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
- [x] **Test that proves the metric math (launch blocker).** Done
  2026-11-22: tests/test_metric_views.py (all three views). No test checks
  that `view_daily_summary` and `view_customer_metrics` compute the formulas
  in docs/metrics-for-merchants.md. On the TEST database only: insert a few
  known orders, refunds and ad spend for two merchants, read both views, and
  assert every column. Example: a 100 order on 10 Jan, refunded 30 on 5 Mar
  -> January net sales 100, March -30; ad spend 200 and 4 new customers ->
  CAC 50; a guest order counts in orders and guest_orders but not in
  new_customers; merchant B's rows never change merchant A's numbers. If the
  docs and the SQL ever disagree, this test fails.
- [ ] **Compare our numbers with Shopify's own reports (dev store).** The
  metric-math test proves the SQL follows OUR formulas; it cannot prove the
  formulas match what the merchant sees in Shopify. On a dev store with real
  test orders (including a refund in a later month, a discount and a guest
  order), put our Net Sales and Orders per day and per month next to
  Shopify Analytics for the same period (ShopifyQL `FROM sales`, needs
  `read_reports`). Every difference is either a bug or a definition we must
  explain on the merchant page (e.g. Shopify counts shipping or tax in a
  total we leave out). Repeat after any change to a view's formula.
  **Started 2026-11-29:** `scripts/compare_with_shopify.py` does it per day
  (README "Compare our numbers with Shopify's own report"). Findings:
  - **Test orders** (test card / Bogus Gateway) are left out of Shopify's
    reports; the sync now skips them too (`test` flag).
  - **Unpaid orders:** Shopify counts a sale when the order is placed, we
    once it took money (decided 2026-11-29: keep ours, a report of real
    earnings cannot count money not received). Shown as EXPLAINED; say it
    on the merchant page.
  - 23 Nov: all numbers equal. 29 Nov: discounts and refunds (1,579.90)
    equal, orders / gross / net differ only by the unpaid order. Shopify's
    report LAGS after refunds: 0 at first, the first refund after ~45 min,
    both by 2026-12-02. So a DIFF on refunds right after a refund is not a
    bug: run the script again later.
  - 5 Dec: refund of a 29 Nov order (#1014, 749.95) lands on 5 Dec, 29 Nov
    unchanged, Shopify's report updated at once. It found a bug: the
    merchant typed the amount instead of picking the item, so Shopify sent
    no refunded items, only an order adjustment `REFUND_DISCREPANCY`
    (-749.95), and we stored 0.00. Fixed: those adjustments count too; all
    numbers OK after a re-sync.
  - 5 Dec: item refund of Olga's discounted order (656.96 = 729.95 minus
    the 72.99 discount) with the reason "Broken product": amount, day and
    `note` all right, Shopify's report matched ~5 min later.
  - 19 Dec: #1019 with Express shipping (13.98) stored as Shopify shows
    it. Order 19070342136038 (29 Nov) became `partially_paid` after an
    edit and is no longer counted by us; expect a DIFF on 29 Nov
    explained by it (runbook B4).
  - Still to cover: tax (the dev store has none). Refund method (original
    payment / store credit) is not stored: it does not change any number we
    show; add it only if a "store credit outstanding" figure is ever wanted.
- [ ] **Automate the comparison with Shopify's report.** Two steps (today the tests run on every PR only, not nightly):
  1. **Nightly job (first):** a scheduled GitHub Actions workflow runs the
     Shopify sync and then `scripts/compare_with_shopify.py` every night.
     If anything differs (exit code 1), the job fails and GitHub emails us.
     Free and predictable, no AI needed. Needs the test store's Shopify
     credentials and `TEST_DATABASE_URL` as GitHub secrets.
  2. **Investigating agent (later):** when the nightly job fails, a Claude
     agent looks at that day's orders and refunds and writes a short
     explanation (e.g. "refund of order #1017 not yet in Shopify's
     report"). Most useful once real stores are connected. It costs AI
     usage per run and needs read-only access to the test DB and the store.
- [ ] **Merchant page: how we calculate your numbers.** Once the web-app
  decision is made (see "Launch: app install"), show each number's meaning,
  formula, example and what is included, left out or estimated, as a page
  or an (i) tooltip next to the number. Draft: docs/metrics-for-merchants.md
  (update it in the same PR as any change to a view's formula).
- [ ] **Store visits for Conversion Rate.** Does not change any number shown
  today; without it, Conversion Rate (orders / visits) simply cannot be
  shown. Shopify gives daily sessions through ShopifyQL (`shopifyqlQuery`,
  `FROM sessions`, needs the `read_reports` permission); GA4 is the
  alternative. Add a daily table per merchant (e.g.
  `fact_sessions_daily (merchant_id, session_date, sessions)`, FK to
  `dim_merchants` ON DELETE CASCADE), load it with the order sync, and add
  the rate to the view.
- [ ] **Ad spend days: line up with the store's time zone.** Orders and
  refunds are placed on the store's day (we read the store's time zone).
  Ad spend is not: Meta (`date_start`), TikTok (`stat_time_day`) and Google
  Ads (`segments.date`) send one total per day, cut at midnight in the
  *ad account's* time zone. Converting to UTC can't fix this, because the
  day is already summed. *Example:* store in Athens, Meta account in New
  York (7 h behind): spend at 02:00 Athens on 11 March lands on Meta's
  10 March, so the daily MER and CAC mix two different days. Steps:
  1. **Detect.** Save each ad account's time zone when it is connected (new
     column on the ad account / connection row). When it differs from the
     store's, show a note on the dashboard ("Your Meta account uses New York
     time, so daily ad figures are shifted by 7 hours"). Monthly totals are
     barely affected; daily figures are.
  2. **Fix (only if step 1 shows real merchants with a mismatch).** Ask each
     platform for spend per hour instead of per day, and place each hour on
     the store's day ourselves. Costs about 24x more rows and API calls, and
     each extractor needs its own change.
- [ ] **Customer profile merges (check on a dev store).** A merchant can
  merge two customer profiles (admin "Merge customer", or the
  `customerMerge` mutation). Shopify moves the orders to the surviving
  profile and the other profile is gone; this cannot be undone. Our data
  would keep the older orders under the vanished `customer_id`, so that
  person still counts as two customers (two "new customers", split lifetime
  spend) until those orders are loaded again. On a dev store: create two
  profiles with orders, merge them, then check (a) whether those orders'
  `updatedAt` changes, so our "orders changed since" sync reloads them
  with the new `customer_id`; (b) whether a merge webhook exists that we
  could subscribe to. Then decide: reload the merged customer's orders and
  delete the vanished `dim_customers` row (test DB first; rules.md section
  1). Not covered on purpose: one person using two different emails gets two
  profiles in Shopify too, so nobody can tell; the merchant page says so.

- [ ] **Channel attribution: follow-ups.** `fact_orders` now stores each
  order's first and last visit (Shopify `customerJourneySummary`) and
  `view_channel_summary` credits each order to Meta / Google / TikTok /
  Other / Unknown by its LAST visit (rules in that view's header).
  1. ~~**Check on a dev store:**~~ **Done 2026-11-29** (click-id question
     answered; one real-ad check still open, see 1a). Place orders through links with UTM tags and
     with `gclid` / `fbclid` / `ttclid`, and confirm the stored values and
     the channel. Also check how soon `ready` turns true (an order is
     re-read on every sync while it was updated in the last 7 days, so a
     journey that is not ready yet is filled in on a later run).
     **Dev store run 2026-11-23 (orders #1001–#1010):**
     - UTM tags work: `utm_source=facebook&utm_medium=paid` arrived in
       `lastVisit.utmParameters` and the order was credited to Meta.
     - **Click ids did NOT arrive:** Shopify stored `landingPage` WITHOUT the
       query string (`https://<shop>/`), also for the UTM order, so
       `?gclid=test123` was lost and the Google order shows as Other. Find
       out whether Shopify always strips the query from `landingPage` (then
       Google/TikTok detection by click id never works and we need another
       field or UTMs for Google too) or only on a password-protected dev
       store / without cookie consent.
     - The dev store password page becomes the first visit's landing page
       (`/password`); enter the password first, then open the test link.
     - `ready` was still false ~30 minutes after two orders; re-sync later.
     **Dev store run 2026-11-29 (#1011, #1012), cause confirmed:** every
     stored `landingPage` lacks its query string, even where Shopify read
     the UTMs from it, and Shopify's CustomerVisit docs list no field for
     click ids. `?gclid=test123&utm_source=google&utm_medium=cpc` -> UTMs
     kept, gclid gone, channel **Google** (via UTMs).
     `?utm_source=google&utm_medium=cpc&utm_campaign=brand` -> Google, campaign
     `brand` stored. Ready ~5-10 min after the order.
     **Decided:** UTMs on every ad, all three platforms; the click-id rule
     stays as a harmless backup (comments in `view_channel_summary` and
     near `AD_CLICK_PARAMS` in `etl/extract_shopify.py`).
  1a. [ ] **Still open: a REAL ad click.** What does a real Google / TikTok
     ad click (referrer google.com, tiktok.com) give in `source` /
     `sourceType`? If Shopify labels it reliably (e.g. source "Google" plus a
     paid type), it could catch untagged ads; needs a live ad with a few
     euros of budget.
  2. ~~**Tell merchants to tag their ads.**~~ **Done 2026-11-29:**
     docs/metrics-for-merchants.md "Tag your ads", one block per platform.
     Settings checked 2026-11-29 in the official help pages:
     - Google Ads "Final URL suffix" (Admin → Account settings → Tracking
       template; campaign level in Campaigns → Settings), ValueTrack
       `{campaignid}` (Google has no campaign-name ValueTrack):
       https://support.google.com/google-ads/answer/9054021,
       https://support.google.com/google-ads/answer/6305348
     - TikTok "Build URL parameters" under the ad's URL, macro
       `__CAMPAIGN_NAME__`; read from the search excerpts of
       https://ads.tiktok.com/resources/help/article/how-to-add-url-parameters-to-your-website-url-in-tiktok-ads-manager
       and https://ads.tiktok.com/help/article/track-offsite-web-events-with-utm-parameters
       (the site could not be opened directly: re-check the labels once).
     - Meta "Tracking" → "URL parameters" field, macro `{{campaign.name}}`:
       https://www.facebook.com/business/help/1016122818401732,
       https://www.facebook.com/business/help/2360940870872492 . Meta says it
       may auto-add `utm_source=facebook&utm_medium=paid` for Shopify stores.
  3. ~~**Merchant page:** explain the channel rules and the "Unknown" share
     (POS, draft orders, blocked tracking, other device).~~ Done (same
     section).
  3a. [ ] **Tagging health.** CODE DONE 2026-11-29: `view_channel_summary`
     has `orders_with_utm` (orders whose last visit had any UTM tag, once
     the visit data is ready) and `tagged_share` (that / orders, NULL with
     no orders); test in `tests/test_metric_views.py`. Still open: redeploy
     the view on the TEST DB (`python scripts/migrate.py`), and later the
     app warning "most orders show as Other, your ads may be missing tags"
     (e.g. when Other has many orders, a low share, and there is ad spend).
  4. **Check real UTM spellings with the first real store.** UTM tags are
     free text typed by merchants and their tools, so a dev store can't show
     what real stores use. Read-only, per merchant: `SELECT
     lower(last_visit_utm_source), lower(last_visit_utm_medium), count(*)
     FROM fact_orders WHERE merchant_id = %s GROUP BY 1, 2 ORDER BY 3 DESC`.
     Check every common pair lands in the right channel (e.g. is "social"
     paid or not?) and adjust the rules in `view_channel_summary`.
  5. **Later:** first-visit model ("which channel FOUND the customer") next
     to last visit; the data is already stored. And a currency table, so
     foreign-currency spend and claimed revenue can be converted instead of
     listed apart.

---

## 🔭 Later: profit metrics (after the standard metrics are exact)

- [ ] **Product and shipping costs: plan.** *Parked (decided 2026-11-21):
  COGS and Contribution Margin are not shown to merchants until the
  standard metrics are exact; the cost columns and their NULL handling stay
  in the schema, ready for later.*
  Without them these metrics are wrong: Total COGS (shows 0), Gross Profit
  and Gross Margin % (too high / 100%), Shipping Margin (all shipping fees
  look like profit) and **Contribution Margin** (too high twice over; the
  only one already in `view_daily_summary`, next to `total_cogs` = 0).
  Later also profit-based LTV and LTV:CAC. Not affected: Net Sales, Gross
  Sales, Orders, AOV, New Customers, Ad Spend, MER, CAC, revenue LTV,
  Repeat / Refund / Discount Rate, Units per Order, Shipping Collected.
  Deeper problem: every cost column defaults to 0 (`fact_orders.cogs_total`,
  `fact_orders.shipping_cost`, `fact_order_items.unit_cogs`,
  `dim_products.cogs`), so "unknown" looks like "free" (rules.md §3, No
  Silent Defaults).
  1. ~~**Stop showing wrong numbers (do first).**~~ **Done:** the four cost
     columns have no DEFAULT 0 any more (NULL = unknown), and
     `view_daily_summary` has `orders_with_product_cost` /
     `orders_with_shipping_cost` and returns `total_cogs` and
     `contribution_margin` as NULL unless every
     counted order that day has the cost. Still open: cover both cases
     (complete day, one cost missing) in the metric-math test (above), and
     *decision:* keep blank, or later show a partial margin "based on 82%
     of orders"?
  2. **Product costs.** Sync products/variants with `inventoryItem.unitCost`
     into `dim_products` as a SEPARATE sync (check the scope: probably
     `read_inventory`). Not in the order query: ~60 more points per order
     would push a page over the 1,000 cap. Load order line items into
     `fact_order_items` and COPY the cost at that moment into `unit_cogs`
     (Shopify keeps only today's cost, so old months must not change after
     a price change). `cogs_total` = sum(quantity x unit_cogs), NULL if any
     line has no cost. Fallback: a cost % per product or for the store,
     marked estimated. Orders loaded from history get today's cost, marked
     approximate. *Decision:* when a refunded item goes back to stock, take
     its cost back off COGS?
  3. **Shipping costs.** Not in Shopify's order data. Sources by effort:
     (a) merchant-entered rule first (e.g. 8 per order, 6% of value, per
     country), works for every store; (b) Shopify Shipping label costs, if
     the API exposes them (unverified); (c) carrier / 3PL connections
     later. Store `shipping_cost_source` (rule / label / 3pl).
  4. **Show it to merchants.** Coverage hints ("Product costs known for 82%
     of orders. Add missing costs ->"), a label on each margin saying real
     or estimated, and update docs/metrics-for-merchants.md in the same PR
     as each step.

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
