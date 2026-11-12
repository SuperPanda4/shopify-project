-- =============================================================================
-- R__view_daily_summary.sql  (REPEATABLE script)
-- =============================================================================
-- What:  Defines view_daily_summary: one row per merchant per day with net
--        sales, ad spend, contribution margin, blended MER and blended CAC.
--
-- Why a separate "R__" file:
--   A view stores no data - it is only a saved query. It can therefore be
--   dropped and recreated at any time without losing anything. Keeping it out
--   of sql/tables.sql means a change to the view never requires touching or
--   redeploying the tables. See docs/database-sop.md.
--
-- When to run: AFTER sql/tables.sql (the view reads fact_orders and
--   fact_ad_spend_daily, which must already exist). Safe to re-run any time.
--   Normally applied by scripts/migrate.py, which runs this whole file in ONE
--   transaction (so there is no BEGIN/COMMIT here; the runner rejects them).
--   Manual run: psql "$TEST_DATABASE_URL" -v ON_ERROR_STOP=1 --single-transaction -f <this file>
--
-- Schema dependencies:
--   fact_orders          (merchant_id, order_id, order_date, financial_status,
--                         is_first_order, gross_sales, discount_amount,
--                         refund_amount, cogs_total, shipping_collected,
--                         shipping_cost, gateway_fee_est)
--   fact_ad_spend_daily  (merchant_id, spend_date, ad_spend, impressions, clicks)
--
-- Tenant safety: both CTEs group by merchant_id and the final join matches on
--   merchant_id + date, so one merchant's sales/spend never mix with another's.
--   Consumers MUST filter: WHERE merchant_id = %s.
-- =============================================================================

-- Runs in one transaction (runner / --single-transaction): if CREATE fails,
-- the DROP is rolled back and the old view stays in place, so consumers never
-- see the view missing.

-- DROP + CREATE instead of CREATE OR REPLACE: CREATE OR REPLACE VIEW can only
-- append new columns at the end, so removing, renaming or reordering a column
-- would fail. No CASCADE on purpose: if another view depends on this one, the
-- DROP fails loudly instead of silently deleting the dependent view.
--
-- Side effects of DROP + CREATE (acceptable: the view holds no data):
--   1. Every re-run REMOVES ALL GRANTs on this view. Once a second role reads
--      it, re-grant HERE, right after CREATE VIEW, in this same transaction
--      (see docs/todo.md "Read-only access role and view grants").
--   2. DROP VIEW takes an ACCESS EXCLUSIVE lock: queries on the view wait
--      until this script commits (very briefly - nothing is rebuilt).
DROP VIEW IF EXISTS view_daily_summary;

CREATE VIEW view_daily_summary AS
    WITH
    -- Shopify side: per merchant per day order counts and money totals.
    -- Only orders that actually took money (paid / refunded variants) count.
    daily_shopify AS (
        SELECT
        fact_orders.merchant_id,
        fact_orders.order_date,
        count(DISTINCT fact_orders.order_id) AS total_orders,
        count(
            DISTINCT CASE
            WHEN fact_orders.is_first_order THEN fact_orders.order_id
            ELSE NULL::bigint
            END
        ) AS new_customer_orders,
        count(
            DISTINCT CASE
            WHEN NOT fact_orders.is_first_order THEN fact_orders.order_id
            ELSE NULL::bigint
            END
        ) AS repeat_orders,
        sum(
            fact_orders.gross_sales - fact_orders.discount_amount - fact_orders.refund_amount
        ) AS net_sales,
        sum(fact_orders.cogs_total) AS total_cogs,
        sum(
            fact_orders.shipping_collected - fact_orders.shipping_cost
        ) AS shipping_margin,
        sum(fact_orders.gateway_fee_est) AS total_gateway_fees,
        sum(fact_orders.refund_amount) AS total_refunds
        FROM
        fact_orders
        WHERE
        fact_orders.financial_status::text = ANY (
            ARRAY[
            'paid'::character varying,
            'partially_refunded'::character varying,
            'refunded'::character varying
            ]::text[]
        )
        GROUP BY
        fact_orders.merchant_id,
        fact_orders.order_date
    ),
    -- Ad side: per merchant per day totals across ALL channels
    -- (Meta, Google, TikTok, ... are rows of the same table).
    daily_ads AS (
        SELECT
        fact_ad_spend_daily.merchant_id,
        fact_ad_spend_daily.spend_date,
        sum(fact_ad_spend_daily.ad_spend) AS total_ad_spend,
        sum(fact_ad_spend_daily.impressions) AS total_impressions,
        sum(fact_ad_spend_daily.clicks) AS total_clicks
        FROM
        fact_ad_spend_daily
        GROUP BY
        fact_ad_spend_daily.merchant_id,
        fact_ad_spend_daily.spend_date
    )
    SELECT
    -- A day can have sales but no ads, or ads but no sales: take whichever exists.
    COALESCE(s.order_date, a.spend_date) AS report_date,
    COALESCE(s.total_orders, 0::bigint) AS total_orders,
    COALESCE(s.new_customer_orders, 0::bigint) AS new_customers,
    COALESCE(s.net_sales, 0.00) AS net_sales,
    COALESCE(a.total_ad_spend, 0.00) AS ad_spend,
    COALESCE(s.total_cogs, 0.00) AS total_cogs,
    -- Contribution margin = net sales - COGS - ad spend + shipping margin - fees.
    round(
        COALESCE(s.net_sales, 0.00) - COALESCE(s.total_cogs, 0.00) - COALESCE(a.total_ad_spend, 0.00) + COALESCE(s.shipping_margin, 0.00) - COALESCE(s.total_gateway_fees, 0.00),
        2
    ) AS contribution_margin,
    -- Blended MER = net sales / ad spend (NULL when there was no spend).
    CASE
        WHEN COALESCE(a.total_ad_spend, 0::numeric) > 0::numeric THEN round(
        COALESCE(s.net_sales, 0::numeric) / a.total_ad_spend,
        2
        )
        ELSE NULL::numeric
    END AS blended_mer,
    -- Blended CAC = ad spend / new-customer orders (NULL when there were none).
    CASE
        WHEN COALESCE(s.new_customer_orders, 0::bigint) > 0 THEN round(
        COALESCE(a.total_ad_spend, 0::numeric) / s.new_customer_orders::numeric,
        2
        )
        ELSE NULL::numeric
    END AS blended_cac,
    -- Tenant key. Kept as the last column so the column order consumers
    -- already rely on does not change.
    COALESCE(s.merchant_id, a.merchant_id) AS merchant_id
    FROM
    daily_shopify s
    -- Join on tenant AND date: a date-only join would pair merchant A's
    -- sales with merchant B's ad spend.
    FULL JOIN daily_ads a
        ON s.merchant_id = a.merchant_id
        AND s.order_date = a.spend_date
    ORDER BY
    (COALESCE(s.merchant_id, a.merchant_id)),
    (COALESCE(s.order_date, a.spend_date)) DESC;
