-- =============================================================================
-- R__view_customer_metrics.sql  (REPEATABLE script)
-- =============================================================================
-- What:  Defines view_customer_metrics: one row per customer with lifetime
--        figures (first / last order date, order count, net spend, refunds).
--
-- Why a view instead of columns on dim_customers:
--   These figures are derived from fact_orders and fact_refunds. Stored
--   copies (the old dim_customers.first_order_date, total_orders_count and
--   total_spend) went stale whenever an order or refund arrived without the
--   customer row being rewritten. A view computes them on every read, so they
--   always match the fact tables. Being a view it holds no data and can be
--   dropped and recreated at any time (see docs/database-sop.md §3).
--
-- When to run: AFTER sql/tables.sql. Safe to re-run any time. Normally
--   applied by scripts/migrate.py in ONE transaction (no BEGIN/COMMIT here).
--   Manual run: psql "$TEST_DATABASE_URL" -v ON_ERROR_STOP=1 --single-transaction -f <this file>
--
-- Schema dependencies:
--   dim_customers  (merchant_id, customer_id)
--   fact_orders    (merchant_id, order_id, customer_id, order_date,
--                   financial_status, gross_sales, discount_amount)
--   fact_refunds   (merchant_id, order_id, refund_amount)
--
-- Definitions (same order set as view_daily_summary: only orders that took
-- money, i.e. paid / partially_refunded / refunded):
--   total_orders_count = number of such orders
--   total_spend        = sum(gross_sales - discount_amount) - all refunds of
--                        those orders (net of refunds, excluding tax/shipping)
--   Customers with no such orders appear with 0 / NULL dates.
--
-- Tenant safety: every join matches on merchant_id AND the entity id, so a
--   customer id that exists for two merchants never mixes their orders.
--   Consumers MUST filter: WHERE merchant_id = %s.
-- =============================================================================

-- DROP + CREATE (not CREATE OR REPLACE) so columns can be renamed or removed
-- later. No CASCADE: if another view comes to depend on this one, the DROP
-- fails loudly instead of deleting it. Re-runs remove GRANTs; re-grant here
-- once a read-only role exists (docs/todo.md).
DROP VIEW IF EXISTS view_customer_metrics;

CREATE VIEW view_customer_metrics AS
    WITH
    -- Orders per customer (guest orders have no customer_id and are skipped).
    customer_orders AS (
        SELECT
            o.merchant_id,
            o.customer_id,
            min(o.order_date)                         AS first_order_date,
            max(o.order_date)                         AS last_order_date,
            count(*)                                  AS total_orders_count,
            sum(o.gross_sales - o.discount_amount)    AS order_sales
        FROM fact_orders o
        WHERE o.customer_id IS NOT NULL
          AND o.financial_status IN ('paid', 'partially_refunded', 'refunded')
        GROUP BY o.merchant_id, o.customer_id
    ),
    -- Refunds per customer, through the refunded order (tenant + order id).
    customer_refunds AS (
        SELECT
            o.merchant_id,
            o.customer_id,
            sum(r.refund_amount)                      AS total_refunds
        FROM fact_refunds r
        JOIN fact_orders o
          ON o.merchant_id = r.merchant_id
         AND o.order_id    = r.order_id
        WHERE o.customer_id IS NOT NULL
          AND o.financial_status IN ('paid', 'partially_refunded', 'refunded')
        GROUP BY o.merchant_id, o.customer_id
    )
    SELECT
        c.merchant_id,
        c.customer_id,
        co.first_order_date,
        co.last_order_date,
        COALESCE(co.total_orders_count, 0)                             AS total_orders_count,
        COALESCE(co.order_sales, 0.00) - COALESCE(cr.total_refunds, 0.00) AS total_spend,
        COALESCE(cr.total_refunds, 0.00)                               AS total_refunds
    FROM dim_customers c
    LEFT JOIN customer_orders co
           ON co.merchant_id = c.merchant_id AND co.customer_id = c.customer_id
    LEFT JOIN customer_refunds cr
           ON cr.merchant_id = c.merchant_id AND cr.customer_id = c.customer_id;
