# Project Rules

Critical rules for writing to existing files or creating new ones.
These rules must be consulted before every action in this repository.

## 1. Database & Environment Safety (CRITICAL)
* **Never query, modify, or drop tables on the Production Database.** Always use `TEST_DATABASE_URL` or local test branches.
  *Sole exception:* a manual schema deploy run by the project owner per docs/database-sop.md §2. AI agents and CI/CD never run it.
* **Never execute destructive SQL statements** (`DROP TABLE`, `TRUNCATE`, `DELETE FROM`) without explicit user confirmation.
* **Idempotency First:** All data ingestion and seeding scripts must use idempotent upsert logic (`ON CONFLICT (...) DO UPDATE`) to prevent duplicate key errors or data corruption.

## 2. Multi-Tenant Architecture Rules
* **Strict Isolation:** Every table (dimensions and facts) must maintain a foreign key reference to `dim_merchants(merchant_id)` with `ON DELETE CASCADE`.
  *Sole exception:* `schema_migrations` (migration-runner bookkeeping, no tenant data; see docs/database-sop.md §2).
* **Tenant Scoping:** All analytical queries, API extractions, and dashboard views must be explicitly filtered or partitioned by `merchant_id` to prevent cross-tenant data leakage.

## 3. Data Model & Schema Standards
* Adhere strictly to the established Core Schema:
  * **Dimensions:** `dim_merchants`, `dim_customers`, `dim_products`
  * **Facts:** `fact_orders`, `fact_order_items`, `fact_ad_spend_daily`
* **Unified Ad Spend:** All external marketing platforms (Meta, TikTok, Google Ads) must normalize metrics into `fact_ad_spend_daily`, differentiated only by the `channel` column.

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
