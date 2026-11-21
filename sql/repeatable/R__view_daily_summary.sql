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
-- When to run: AFTER sql/tables.sql (the view reads fact_orders,
--   fact_refunds, fact_ad_spend_daily and dim_merchants, which must already
--   exist). Safe to re-run any time.
--   Normally applied by scripts/migrate.py, which runs this whole file in ONE
--   transaction (so there is no BEGIN/COMMIT here; the runner rejects them).
--   Manual run: psql "$TEST_DATABASE_URL" -v ON_ERROR_STOP=1 --single-transaction -f <this file>
--
-- Schema dependencies:
--   dim_merchants        (merchant_id, currency)
--   fact_orders          (merchant_id, order_id, customer_id, order_timestamp,
--                         order_date, financial_status, gross_sales,
--                         discount_amount, cogs_total, shipping_collected,
--                         shipping_cost, gateway_fee_est)
--   fact_refunds         (merchant_id, order_id, refund_date, refund_amount)
--   fact_ad_spend_daily  (merchant_id, spend_date, ad_spend, currency)
--
-- How refunds are dated:
--   An order's sales count on its order_date. Each refund counts on its OWN
--   refund_date. A March refund of a January order lowers March's net sales;
--   January's figures never change after the fact.
--
-- How new customers are counted (new_customers, the CAC denominator):
--   An order is a "new customer" order when it is that customer's EARLIEST
--   order in fact_orders (by order_timestamp, then order_id), among orders
--   that took money. It is worked out here from our own data on every read,
--   never stored and never taken from Shopify's orders_count (that is the
--   customer's count TODAY, so it changes after the fact).
--   Guest checkouts (customer_id NULL: no customer account, or a customer we
--   deleted) are NOT counted as new customers: without an id we cannot tell
--   whether the same person bought before, and counting every guest order as
--   "new" would inflate the number and flatter CAC. They are reported
--   separately in guest_orders, so a report can say "new customers exclude
--   guest checkouts (N guest orders)".
--   Limitation: "earliest" means earliest order we HAVE. A returning customer
--   whose real first order predates our loaded history counts as new once.
--   Loading the full order history for a merchant (docs/todo.md, first load
--   and read_all_orders) makes this exact; the logic does not change.
--
-- How ad-spend currency is handled (no FX table yet, see docs/todo.md):
--   Only spend billed in the SHOP's currency (dim_merchants.currency) goes
--   into ad_spend, contribution margin, MER and CAC. Spend in any other
--   currency cannot be subtracted from sales without conversion, so it is NOT
--   mixed in; it is listed per currency in foreign_ad_spend instead, e.g.
--   {"EUR": 120.50}. A non-NULL foreign_ad_spend means that day's ad_spend,
--   MER and CAC leave out that spend.
--
-- How unknown costs are handled (cogs_total, shipping_cost):
--   NULL in fact_orders means "cost not known yet", never "free". Postgres
--   sum() silently SKIPS NULLs, so a plain sum over a day with 10 orders of
--   which 2 have a cost would return only those 2 costs, and the margin would
--   look far better than reality. Instead:
--     - orders_with_product_cost / orders_with_shipping_cost count how many
--       counted orders that day have the cost (coverage);
--     - total_cogs, shipping_margin and contribution_margin are NULL (blank)
--       unless EVERY counted order that day has the cost they need.
--   A day with no orders (only refunds or ad spend) has nothing unknown, so
--   its margin is shown. Showing a partial margin ("based on 82% of orders")
--   is an open decision, see docs/todo.md "Product and shipping costs: plan".
--
-- Tenant safety: every CTE groups by merchant_id and every join matches on
--   merchant_id + date (or merchant_id + order_id), so one merchant's sales,
--   refunds or spend never mix with another's.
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
    -- Each known customer's first order: one row per (merchant, customer),
    -- the earliest by time (order_id breaks a tie). Same order set as
    -- daily_orders. Guests (customer_id NULL) have no row here.
    first_orders AS (
        SELECT DISTINCT ON (o.merchant_id, o.customer_id)
            o.merchant_id,
            o.order_id
        FROM fact_orders o
        WHERE o.customer_id IS NOT NULL
          AND o.financial_status IN ('paid', 'partially_refunded', 'refunded')
        ORDER BY o.merchant_id, o.customer_id, o.order_timestamp, o.order_id
    ),
    -- Shopify orders: per merchant per ORDER day. Only orders that actually
    -- took money (paid / refunded variants) count. Refunds are NOT subtracted
    -- here; they are dated separately in daily_refunds.
    daily_orders AS (
        SELECT
            o.merchant_id,
            o.order_date                                        AS report_date,
            count(*)                                            AS total_orders,
            -- Orders that are their customer's first (guests excluded).
            count(f.order_id)                                   AS new_customer_orders,
            count(*) FILTER (WHERE o.customer_id IS NULL)       AS guest_orders,
            sum(o.gross_sales - o.discount_amount)              AS order_sales,
            -- Coverage: count() of a column counts only non-NULL values.
            count(o.cogs_total)                                 AS orders_with_product_cost,
            count(o.shipping_cost)                              AS orders_with_shipping_cost,
            -- Cost sums: NULL unless every order of the day has the cost
            -- (sum() alone would skip the unknown ones, see header).
            CASE WHEN count(o.cogs_total) = count(*)
                 THEN sum(o.cogs_total) END                     AS total_cogs,
            CASE WHEN count(o.shipping_cost) = count(*)
                 THEN sum(o.shipping_collected - o.shipping_cost) END AS shipping_margin,
            sum(o.gateway_fee_est)                              AS total_gateway_fees
        FROM fact_orders o
        -- Tenant AND order id: a first order of merchant A never matches B.
        LEFT JOIN first_orders f
               ON f.merchant_id = o.merchant_id
              AND f.order_id    = o.order_id
        WHERE o.financial_status IN ('paid', 'partially_refunded', 'refunded')
        GROUP BY o.merchant_id, o.order_date
    ),
    -- Refunds: per merchant per REFUND day. Joined to the order (on tenant AND
    -- order id) only to apply the same status filter as daily_orders, so a
    -- refund is counted exactly when its order's sales are counted.
    daily_refunds AS (
        SELECT
            r.merchant_id,
            r.refund_date                                       AS report_date,
            sum(r.refund_amount)                                AS total_refunds
        FROM fact_refunds r
        JOIN fact_orders o
          ON o.merchant_id = r.merchant_id
         AND o.order_id    = r.order_id
        WHERE o.financial_status IN ('paid', 'partially_refunded', 'refunded')
        GROUP BY r.merchant_id, r.refund_date
    ),
    -- Ad spend per merchant, day and currency, across ALL channels (Meta,
    -- Google, TikTok, ... are rows of the same table), flagged by whether the
    -- currency matches the shop's.
    ads_by_currency AS (
        SELECT
            a.merchant_id,
            a.spend_date,
            a.currency,
            (a.currency = m.currency)                           AS is_shop_currency,
            sum(a.ad_spend)                                     AS spend
        FROM fact_ad_spend_daily a
        JOIN dim_merchants m ON m.merchant_id = a.merchant_id
        GROUP BY a.merchant_id, a.spend_date, a.currency, m.currency
    ),
    daily_ads AS (
        SELECT
            merchant_id,
            spend_date                                          AS report_date,
            -- Shop-currency spend: safe to net against sales.
            sum(spend) FILTER (WHERE is_shop_currency)          AS total_ad_spend,
            -- Other currencies: shown per currency, never summed together.
            jsonb_object_agg(currency, spend) FILTER (WHERE NOT is_shop_currency)
                                                                AS foreign_ad_spend
        FROM ads_by_currency
        GROUP BY merchant_id, spend_date
    ),
    -- Every (merchant, day) that has orders, refunds or ad spend. A day can
    -- have any one of them without the others (e.g. only a refund).
    report_days AS (
        SELECT merchant_id, report_date FROM daily_orders
        UNION
        SELECT merchant_id, report_date FROM daily_refunds
        UNION
        SELECT merchant_id, report_date FROM daily_ads
    )
    SELECT
    d.report_date,
    COALESCE(o.total_orders, 0)                                 AS total_orders,
    COALESCE(o.new_customer_orders, 0)                          AS new_customers,
    -- Net sales = that day's (gross - discounts) minus that day's refunds.
    COALESCE(o.order_sales, 0.00) - COALESCE(r.total_refunds, 0.00) AS net_sales,
    COALESCE(a.total_ad_spend, 0.00)                            AS ad_spend,
    -- NULL = at least one counted order that day has no product cost yet.
    -- 0.00 on a day without orders (nothing to cost).
    CASE WHEN o.merchant_id IS NULL THEN 0.00 ELSE o.total_cogs END AS total_cogs,
    -- Contribution margin = net sales - COGS - ad spend + shipping margin - fees.
    -- NULL (blank) when the day has orders and any of them lacks its product
    -- or shipping cost: o.total_cogs / o.shipping_margin are then NULL, and
    -- NULL in the sum makes the whole result NULL. Not COALESCEd to 0 on
    -- purpose: an unknown cost must not count as free. A day without orders
    -- (o.merchant_id IS NULL: only refunds or ad spend) has no costs to know.
    CASE
        WHEN o.merchant_id IS NULL
          OR (o.total_cogs IS NOT NULL AND o.shipping_margin IS NOT NULL)
        THEN round(
            COALESCE(o.order_sales, 0.00) - COALESCE(r.total_refunds, 0.00)
            - COALESCE(o.total_cogs, 0.00)
            - COALESCE(a.total_ad_spend, 0.00)
            + COALESCE(o.shipping_margin, 0.00)
            - COALESCE(o.total_gateway_fees, 0.00),
            2
        )
    END                                                         AS contribution_margin,
    -- Blended MER = net sales / ad spend (NULL when there was no shop-currency spend).
    CASE
        WHEN COALESCE(a.total_ad_spend, 0) > 0 THEN round(
            (COALESCE(o.order_sales, 0.00) - COALESCE(r.total_refunds, 0.00)) / a.total_ad_spend,
            2
        )
    END                                                         AS blended_mer,
    -- Blended CAC = ad spend / new customers (NULL when there were none).
    -- New customers exclude guest checkouts (see guest_orders).
    CASE
        WHEN COALESCE(o.new_customer_orders, 0) > 0 THEN round(
            COALESCE(a.total_ad_spend, 0.00) / o.new_customer_orders,
            2
        )
    END                                                         AS blended_cac,
    -- Tenant key. Kept in this position so the column order consumers
    -- already rely on does not change; new columns are appended after it.
    d.merchant_id,
    -- Refunds issued on this day (any order date). Already included in net_sales.
    COALESCE(r.total_refunds, 0.00)                             AS total_refunds,
    -- Ad spend NOT in the shop's currency, per currency (NULL = none).
    -- Excluded from ad_spend, contribution_margin, MER and CAC above.
    a.foreign_ad_spend,
    -- Orders without a customer id (guest checkout, or customer deleted).
    -- Included in total_orders and sales, NOT in new_customers / CAC.
    -- Show it next to new_customers so the exclusion is visible in reports.
    COALESCE(o.guest_orders, 0)                                 AS guest_orders,
    -- Cost coverage: how many of total_orders have a known product cost /
    -- shipping cost. Equal to total_orders = the margin above is complete.
    -- Show them next to the margin ("Product costs known for 8 of 10 orders").
    COALESCE(o.orders_with_product_cost, 0)                     AS orders_with_product_cost,
    COALESCE(o.orders_with_shipping_cost, 0)                    AS orders_with_shipping_cost
    FROM report_days d
    -- Every join matches on tenant AND date: a date-only join would pair
    -- merchant A's sales with merchant B's refunds or ad spend.
    LEFT JOIN daily_orders  o ON o.merchant_id = d.merchant_id AND o.report_date = d.report_date
    LEFT JOIN daily_refunds r ON r.merchant_id = d.merchant_id AND r.report_date = d.report_date
    LEFT JOIN daily_ads     a ON a.merchant_id = d.merchant_id AND a.report_date = d.report_date
    ORDER BY
    d.merchant_id,
    d.report_date DESC;
