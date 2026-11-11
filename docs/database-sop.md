# Database SOP: Deploying and Changing the Schema

This SOP covers how the database schema is organised, how to deploy it, and how
to change tables and views without losing data. It sits alongside
[rules.md](rules.md), and every rule there still applies. The key ones are:
test DB first, no destructive SQL without explicit confirmation, and a tenant
FK on every table.

---

## 1. Current architecture

### Phase: pre-launch

There is no real merchant data yet, and the test DB holds only reloadable mock
data. That is why we can still edit `sql/tables.sql` directly. Section 4
describes how this changes after launch.

### Files

| File | Holds | Runs | Data inside? |
|---|---|---|---|
| `sql/tables.sql` | Tables (`dim_*`, `fact_*`) and indexes | First | **Yes**. Tables hold data. |
| `sql/repeatable/R__view_daily_summary.sql` | `view_daily_summary` | After `tables.sql` | **No**. A view is only a saved query. |
| `scripts/seed_mock_data.py` | Inline copy of the table DDL and fake data | Nightly on the **test DB** (`daily_seed.yml`) | Mock only |

> ⚠️ `seed_mock_data.py` has its **own copy** of the table DDL. If you change a
> table in `tables.sql`, make the same change there too, or the test DB will
> drift from the real schema.

### Layers

```
Shopify / Meta / Google / TikTok APIs
            │  etl/*.py  (idempotent upserts)
            ▼
   dim_merchants ─┬─ dim_customers, dim_products        ← tables.sql (data)
                  └─ fact_orders, fact_order_items,
                     fact_ad_spend_daily
            │
            ▼
   view_daily_summary                                    ← sql/repeatable/ (no data)
```

### Why tables and views are split

- **Tables** hold data, so changing one carelessly can lose data.
- **Views** hold no data, so they can be dropped and recreated at any time. Any
  view change is a safe, re-runnable deploy that never touches a table.

---

## 2. Deploying from scratch

Always deploy to the **test DB** (`TEST_DATABASE_URL`) first. Deploy to
production only after the test DB has been checked.

```bash
psql "$TEST_DATABASE_URL" -v ON_ERROR_STOP=1 -f sql/tables.sql
```

```bash
psql "$TEST_DATABASE_URL" -v ON_ERROR_STOP=1 -f sql/repeatable/R__view_daily_summary.sql
```

`-v ON_ERROR_STOP=1` makes `psql` stop at the first error instead of carrying
on with a half-applied schema.

### Production: always a manual deploy

Production (`PROD_DATABASE_URL`) is deployed **by hand, by a person**, and
only after the same files have run cleanly on the test DB.

This is the sole exception to "never modify production", defined in
[rules.md §1](rules.md). AI agents and CI/CD never run it.

**Keep the production URL out of `.env`.** Every script that calls
`load_dotenv()` loads every `.env` variable into its process, and AI agents
on your machine can read the file. So give the production URL to your
terminal only for the length of the deploy:

1. Take a backup or snapshot of production first. On Neon, create a branch
   from production as a restore point.
2. Run the **same** files, in the **same** order, against production. In
   PowerShell:

   ```powershell
   # Paste the production URL from the Neon console. Read-Host input is not
   # saved in PowerShell's command history.
   $env:PROD_DATABASE_URL = Read-Host "Production URL"
   psql $env:PROD_DATABASE_URL -v ON_ERROR_STOP=1 -f sql/tables.sql
   psql $env:PROD_DATABASE_URL -v ON_ERROR_STOP=1 -f sql/repeatable/R__view_daily_summary.sql
   # Remove it from this terminal session as soon as you're done.
   Remove-Item Env:PROD_DATABASE_URL
   ```
3. Check the result. For example, query `view_daily_summary` for one
   merchant.

> ⚠️ **Deploy the schema by running SQL, never by copying branches.** A Neon
> branch holds *data* as well as schema. Promoting the test branch, or
> resetting production from it, would replace real merchant data with mock
> data. As far as we know, Neon has no "merge branch into production", so
> the only safe way to move a schema change to production is to run the same
> SQL files there.

---

## 3. Changing a view (any phase)

1. Edit `sql/repeatable/R__view_daily_summary.sql`.
2. Re-run that file on the test DB and check the output.
3. Re-run it on production.

The script drops and recreates the view inside one transaction. If the new
definition has an error, the old view stays in place.

**Example: add `total_refunds` to the view**

```sql
-- in the final SELECT of R__view_daily_summary.sql
COALESCE(s.total_refunds, 0.00) AS total_refunds,
```

Then re-run the file. No table is touched.

**If another view starts depending on this one:** the `DROP VIEW` will fail
on purpose, with no `CASCADE`. Drop and recreate the dependent view in the
same script, in the right order.

---

## 4. Changing a table

### 4a. Pre-launch (now): edit `tables.sql` and recreate

`CREATE TABLE IF NOT EXISTS` **never changes an existing table**. Editing a
column in `tables.sql` does nothing on its own. The table must be recreated.

1. Edit `sql/tables.sql` and make the same change in `scripts/seed_mock_data.py`.
2. On the **test DB**, drop the view and **all** tables in one statement.
   This is destructive SQL, so get explicit confirmation first, per
   rules.md §1.

   ```sql
   -- Views first: they depend on the tables.
   DROP VIEW IF EXISTS view_daily_summary;
   -- All six tables in ONE statement: Postgres works out the order itself
   -- (children before parents). No CASCADE, so nothing outside this list
   -- can be dropped by accident.
   DROP TABLE fact_order_items, fact_orders, fact_ad_spend_daily,
              dim_customers, dim_products, dim_merchants;
   ```
3. Re-run `tables.sql`, then `sql/repeatable/*.sql`, then the seed or ETL.
   The foreign keys come back automatically, because they are part of each
   `CREATE TABLE`.
4. Run `pytest` and `python scripts/check_schema_rules.py`.

This is acceptable **only** because the data can be reloaded.

> ⚠️ **Never drop only some of the tables, and never use `DROP ... CASCADE`.**
> `ON DELETE CASCADE` applies to **deleting rows**, not to dropping tables:
>
> - `DELETE FROM dim_merchants WHERE merchant_id = 1001;` deletes that
>   merchant's rows in every child table. This is tenant offboarding, as
>   designed.
> - `DROP TABLE dim_merchants;` **fails**, because other tables depend on it.
> - `DROP TABLE dim_merchants CASCADE;` drops **only** `dim_merchants` and the
>   foreign-key *constraints* pointing at it. The child tables and all their
>   rows stay.
>
> In the last case, re-running `tables.sql` recreates `dim_merchants` empty
> but **skips** the child tables, because `IF NOT EXISTS` sees they still
> exist. They keep their old data **without the tenant foreign key**, which
> is a silent breach of rules.md §2.

#### Data-only refresh (schema unchanged, any phase)

If only the data needs resetting, **don't drop anything**:

```sql
-- TRUNCATE ... CASCADE (unlike DROP ... CASCADE) DOES empty every table that
-- references dim_merchants. Tables, keys, indexes, the view and any grants
-- all stay intact.
TRUNCATE dim_merchants CASCADE;
```

Then re-run the seed or ETL. This is still destructive, so use the test DB
only and get explicit confirmation first.

### 4b. Post-launch: versioned migrations only

(For a data-only refresh with no schema change, see "Data-only refresh" in
§4a. Use it on the test DB only.)

Once real merchant data exists, tables are **never dropped to change them**.
Every change is a new, numbered, one-time script.

```
sql/
  migrations/
    V001__baseline.sql            ← frozen copy of tables.sql at launch
    V002__composite_keys.sql
    V003__add_order_currency.sql
  repeatable/
    R__view_daily_summary.sql     ← re-run whenever its content changes
```

**Rules:**

- **Naming.** Use `V<3-digit number>__<what_it_does>.sql`. The number sets the
  order.
- **Immutable.** Once a `V` file has run anywhere, **never edit it**. Fix
  mistakes with a new `V` file.
- **Tracked.** A `schema_migrations` table records each applied version and a
  checksum of its file. The migration runner skips versions already applied
  and fails if an applied file was edited. See [todo.md](todo.md).
- **Order.** All pending `V` files run first, in number order. Then any `R`
  files whose content changed run.
- **Forward-only.** There are no "down" scripts. Undo a change with a new `V`
  file, and take a backup or snapshot before every production run.
- **`tables.sql` after launch.** It becomes `V001__baseline.sql` and is no
  longer edited. The schema is the sum of all `V` files.

#### Example 1: add a column (safe, no data loss)

`V003__add_order_currency.sql`

```sql
-- Adds the order's currency (multi-currency stores). Existing rows keep their
-- data and are filled from THEIR merchant's currency, never from a hardcoded
-- default such as 'USD' (that would mislabel every non-USD merchant's orders).
BEGIN;
-- 1. Add the column as nullable, so existing rows may be empty for a moment.
ALTER TABLE fact_orders ADD COLUMN currency VARCHAR(3);
-- 2. Backfill each order from its own merchant (joined on the tenant key).
UPDATE fact_orders o
   SET currency = m.currency
  FROM dim_merchants m
 WHERE m.merchant_id = o.merchant_id;
-- 3. Only now make it required. If any merchant has no currency, this step
--    fails and the whole transaction rolls back: nothing is half-applied.
ALTER TABLE fact_orders ALTER COLUMN currency SET NOT NULL;
COMMIT;
```

`ALTER TABLE ... ADD COLUMN` keeps every existing row. Then update the ETL to
fill the new column for new orders. On a very large table the `UPDATE`
rewrites every row and holds locks while it runs, so do it in a maintenance
window, or in batches.

#### Example 2: change indexes (the agreed `(merchant_id, date)` change)

`V004__tenant_date_indexes.sql`

```sql
-- Replace date-only indexes with tenant-first composite ones so a single
-- merchant's date range is read directly instead of scanning all tenants.
-- CONCURRENTLY = no write lock on a live table, but it CANNOT run inside a
-- transaction block, so this file has no BEGIN/COMMIT.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_orders_merchant_date
    ON fact_orders (merchant_id, order_date);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_spend_merchant_date
    ON fact_ad_spend_daily (merchant_id, spend_date);
-- Drop the old indexes only after the new ones exist. Indexes hold no data,
-- but still confirm before running, per rules.md.
DROP INDEX CONCURRENTLY IF EXISTS idx_orders_date;
DROP INDEX CONCURRENTLY IF EXISTS idx_spend_date;
```

#### Example 3: rename or replace a column (expand, then contract)

Never break a column in a single step. Running ETL jobs and views would fail.
Here is how to rename `meta_reported_conv` to `platform_conversions`:

| Step | Script / code | What happens |
|---|---|---|
| 1. Expand | `V005__add_platform_conversions.sql` | `ADD COLUMN platform_conversions INT DEFAULT 0;` then `UPDATE ... SET platform_conversions = meta_reported_conv;` |
| 2. Dual-write | `etl/ad_spend.py` | Upsert writes **both** columns |
| 3. Switch readers | `R__view_daily_summary.sql`, dashboards | Read the new column only |
| 4. Contract | `V006__drop_meta_reported_conv.sql` | `DROP COLUMN meta_reported_conv;` (after confirmation, once nothing reads it) |

Each step is deployed and checked before the next one starts.

#### Example 4: change a primary key (composite tenant keys)

PK and FK changes rewrite and lock the table. Plan a maintenance window, and
test on a copy of production-sized data first.

```sql
-- V002__composite_keys.sql (sketch - full script to be written and reviewed)
BEGIN;
ALTER TABLE fact_order_items DROP CONSTRAINT fact_order_items_order_id_fkey;
ALTER TABLE fact_orders DROP CONSTRAINT fact_orders_pkey;
ALTER TABLE fact_orders ADD PRIMARY KEY (merchant_id, order_id);
ALTER TABLE fact_order_items
    ADD FOREIGN KEY (merchant_id, order_id)
    REFERENCES fact_orders (merchant_id, order_id) ON DELETE CASCADE;
COMMIT;
```

The ETL `ON CONFLICT (order_id)` clauses must change to
`ON CONFLICT (merchant_id, order_id)` **in the same release**.

---

## 5. Pre-deploy checklist

- [ ] The change is on a branch, not `main`.
- [ ] It ran on the **test DB** first.
- [ ] `pytest` and `python scripts/check_schema_rules.py` pass.
- [ ] Any new table has `merchant_id ... REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE`.
- [ ] Any `DROP`, `TRUNCATE` or `DELETE` was explicitly confirmed.
- [ ] Post-launch: it is a **new** `V` file, and no applied `V` file was edited.
- [ ] A backup or snapshot was taken before running it on production. The
  production deploy is manual (§2).
- [ ] Pre-launch rebuild: the view and **all** tables were dropped together,
  with no `CASCADE` (§4a).
- [ ] `scripts/seed_mock_data.py` DDL is in sync with any table change.
