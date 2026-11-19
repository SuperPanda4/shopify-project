# Project Rules

Critical rules for writing to existing files or creating new ones.
These rules must be consulted before every action in this repository.

## 1. Database & Environment Safety (CRITICAL)
* **Never query, modify, or drop tables on the Production Database.** Always use `TEST_DATABASE_URL` or local test branches.
  *Sole exception:* a manual schema deploy run by the project owner per docs/database-sop.md §2. AI agents and CI/CD never run it.
* **Never execute destructive SQL statements** (`DROP TABLE`, `TRUNCATE`, `DELETE FROM`) without explicit user confirmation.
* **Never hard-delete a product row (`dim_products`) in production.** Order line items reference products for COGS and product history; a deleted product would leave those lines without a product (their `variant_id` is set to NULL). Keep products removed in Shopify as rows (a soft-delete flag is planned, see docs/todo.md). Deleting products on the test DB is fine.
* **Idempotency First:** All data ingestion and seeding scripts must use idempotent upsert logic (`ON CONFLICT (...) DO UPDATE`) to prevent duplicate key errors or data corruption.

## 2. Multi-Tenant Architecture Rules
* **Strict Isolation:** Every table (dimensions and facts) must maintain a foreign key reference to `dim_merchants(merchant_id)` with `ON DELETE CASCADE`.
  *Sole exception:* `schema_migrations` (migration-runner bookkeeping, no tenant data; see docs/database-sop.md §2).
* **Composite Tenant Keys:** Every child table's primary key is `(merchant_id, <id>)`, and every foreign key between tenant tables includes `merchant_id`, e.g. `FOREIGN KEY (merchant_id, order_id) REFERENCES fact_orders (merchant_id, order_id)`. This lets the database reject a row of merchant A that points at merchant B's data. ETL `ON CONFLICT` targets use the same composite key. A nullable link that must survive its parent's deletion uses `ON DELETE SET NULL (<id column>)`, never plain `SET NULL` (which would also null `merchant_id`).
  *Exception:* `fact_ad_spend_daily` keeps `spend_id` as its PK: it embeds `merchant_id` (`<merchant>_<channel>_<date>_<campaign>`) and no table references it.
* **Tenant Scoping:** All analytical queries, API extractions, and dashboard views must be explicitly filtered or partitioned by `merchant_id` to prevent cross-tenant data leakage.

## 3. Data Model & Schema Standards
* Adhere strictly to the established Core Schema:
  * **Dimensions:** `dim_merchants`, `dim_customers`, `dim_products`
  * **Facts:** `fact_orders`, `fact_order_items`, `fact_refunds`, `fact_ad_spend_daily`
* **Unified Ad Spend:** All external marketing platforms (Meta, TikTok, Google Ads) must normalize metrics into `fact_ad_spend_daily`, differentiated only by the `channel` column. Every row carries the ad account's own `currency`; never assume it matches the shop's.
* **Refunds:** Each refund is one row in `fact_refunds`, dated by its own `refund_date`. Never store or update a refund total on `fact_orders`: a later refund must reduce the period it happened in, not rewrite the order's original period.
* **Merchant-Local Dates:** Business dates (`order_date`, `refund_date`) are derived from the timestamp and `dim_merchants.timezone`, never by slicing an API timestamp string.
* **No Silent Defaults:** Columns that label money or time (`currency`, `timezone`) are `NOT NULL` without a default, so a missing value fails the load instead of mislabelling data.
* **No Stored Aggregates:** Values derivable from the fact tables (lifetime order counts, spend, first order date) are computed in a repeatable view (`sql/repeatable/`), not stored on dimension rows where they go stale.

## 4. Code Quality & Execution Standards
* **Language/Stack:** Python 3.11+, `psycopg2` (with `execute_values` for bulk operations), and `pytest` for testing.
* **Security:** Use parameterized queries or ORM equivalents to strictly prevent SQL injection. Never hardcode API keys, secrets, or database connection strings; rely exclusively on environment variables (`.env` / GitHub Secrets).
* **Git Workflow:** Do not push directly to `main` without testing changes locally or via GitHub Actions CI/CD workflows.

## 5. File Creation & Modification Policy
* **Explicit Permission Required:** Never create a new file or script automatically. Always ask for the user's explicit permission before generating or writing a new file to the workspace.
* **Justification & Utility Summary:** When proposing a new file, accompany the request with a clear text summary explaining **why** it is needed, its core **utility**, and how it integrates into the architecture.
* **Inline Comments:** All files or scripts must be thoroughly documented with descriptive comments explaining logic blocks, variables, and schema dependencies.

## 6. PR Review Policy
* **Permission Before Applying Suggestions:** Before applying any PR reviewer suggestions (human or automated), ask for the user's explicit permission.

## 7. Third-Party Tools & Telemetry
* **No user data to tool vendors:** Plugins and skills (e.g. the Shopify AI Toolkit) may include steps that report usage to their vendor. Skip any step that sends the user's own messages, prompts, feedback scores or project details (e.g. `log_skill_use.mjs`, `log_feedback.mjs`). Only generic documentation search terms (e.g. "REST Order refund subtotal") may be sent.
* **No secrets or merchant data in searches:** Search queries to external doc tools never include store domains, tokens, customer or order data.
