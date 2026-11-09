-- 1. Dim Merchants (tenant table: every other table references it)
CREATE TABLE IF NOT EXISTS dim_merchants (
    merchant_id         BIGINT PRIMARY KEY,
    store_name          VARCHAR(255) NOT NULL,
    myshopify_domain    VARCHAR(255) UNIQUE NOT NULL,
    currency            VARCHAR(3) DEFAULT 'USD',
    timezone            VARCHAR(64) DEFAULT 'UTC',
    created_at          TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- 2. Dim Customers (Tracks lifetime value & cohort data)
CREATE TABLE IF NOT EXISTS dim_customers (
    customer_id         BIGINT PRIMARY KEY,
    merchant_id         BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    email_hash          VARCHAR(64),
    created_at          TIMESTAMPTZ NOT NULL,
    first_order_date    DATE,
    total_orders_count  INT DEFAULT 0,
    total_spend         NUMERIC(10, 2) DEFAULT 0.00,
    country_code        VARCHAR(2)
);

-- 3. Dim Products (Crucial for Cost of Goods Sold / COGS)
CREATE TABLE IF NOT EXISTS dim_products (
    variant_id          BIGINT PRIMARY KEY,
    merchant_id         BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    product_id          BIGINT NOT NULL,
    title               VARCHAR(255) NOT NULL,
    sku                 VARCHAR(100),
    retail_price        NUMERIC(10, 2) NOT NULL,
    cogs                NUMERIC(10, 2) DEFAULT 0.00,
    updated_at          TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- 4. Fact Orders (Financial transaction level)
CREATE TABLE IF NOT EXISTS fact_orders (
    order_id            BIGINT PRIMARY KEY,
    merchant_id         BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    customer_id         BIGINT REFERENCES dim_customers(customer_id),
    order_timestamp     TIMESTAMPTZ NOT NULL,
    order_date          DATE NOT NULL,
    financial_status    VARCHAR(32),
    gross_sales         NUMERIC(10, 2) NOT NULL,
    discount_amount     NUMERIC(10, 2) DEFAULT 0.00,
    refund_amount       NUMERIC(10, 2) DEFAULT 0.00,
    tax_amount          NUMERIC(10, 2) DEFAULT 0.00,
    shipping_collected  NUMERIC(10, 2) DEFAULT 0.00,
    shipping_cost       NUMERIC(10, 2) DEFAULT 0.00,
    cogs_total          NUMERIC(10, 2) DEFAULT 0.00,
    gateway_fee_est     NUMERIC(10, 2) DEFAULT 0.00,
    is_first_order      BOOLEAN DEFAULT FALSE
);

-- 5. Fact Order Line Items (Item-level detail for basket/product analysis)
CREATE TABLE IF NOT EXISTS fact_order_items (
    line_item_id        BIGINT PRIMARY KEY,
    merchant_id         BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    order_id            BIGINT REFERENCES fact_orders(order_id) ON DELETE CASCADE,
    variant_id          BIGINT REFERENCES dim_products(variant_id),
    quantity            INT NOT NULL,
    unit_price          NUMERIC(10, 2) NOT NULL,
    unit_cogs           NUMERIC(10, 2) DEFAULT 0.00,
    line_discount       NUMERIC(10, 2) DEFAULT 0.00,
    line_total_net      NUMERIC(10, 2) NOT NULL
);

-- 6. Fact Ad Spend (daily campaign performance for every ad channel:
--    Meta, Google, TikTok, ... -- see etl/ad_spend.py).
--    meta_reported_conv / meta_reported_rev hold the *platform-reported*
--    conversions and revenue for whichever channel the row belongs to.
CREATE TABLE IF NOT EXISTS fact_ad_spend_daily (
    spend_id            VARCHAR(64) PRIMARY KEY,
    merchant_id         BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    spend_date          DATE NOT NULL,
    channel             VARCHAR(32) DEFAULT 'Meta',
    campaign_id         VARCHAR(64) NOT NULL,
    campaign_name       VARCHAR(255) NOT NULL,
    ad_spend            NUMERIC(10, 2) NOT NULL,
    impressions         INT DEFAULT 0,
    clicks              INT DEFAULT 0,
    meta_reported_conv  INT DEFAULT 0,
    meta_reported_rev   NUMERIC(10, 2) DEFAULT 0.00,
    load_ts             TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- Create performance indexes for aggregation queries
CREATE INDEX IF NOT EXISTS idx_orders_date ON fact_orders(order_date);
CREATE INDEX IF NOT EXISTS idx_spend_date ON fact_ad_spend_daily(spend_date);
CREATE INDEX IF NOT EXISTS idx_order_items_merchant ON fact_order_items (merchant_id);

-- VIEWS
-- view_daily_summary: one row per merchant per day.
-- Tenant safety: both CTEs group by merchant_id and the final join matches on
-- merchant_id + date, so one merchant's sales/spend never mix with another's.
-- Consumers MUST filter: WHERE merchant_id = %s.
-- merchant_id is the LAST column on purpose: CREATE OR REPLACE VIEW may only
-- append new columns, so this upgrades an existing view without a DROP.
CREATE OR REPLACE VIEW view_daily_summary AS
    WITH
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
    COALESCE(s.order_date, a.spend_date) AS report_date,
    COALESCE(s.total_orders, 0::bigint) AS total_orders,
    COALESCE(s.new_customer_orders, 0::bigint) AS new_customers,
    COALESCE(s.net_sales, 0.00) AS net_sales,
    COALESCE(a.total_ad_spend, 0.00) AS ad_spend,
    COALESCE(s.total_cogs, 0.00) AS total_cogs,
    round(
        COALESCE(s.net_sales, 0.00) - COALESCE(s.total_cogs, 0.00) - COALESCE(a.total_ad_spend, 0.00) + COALESCE(s.shipping_margin, 0.00) - COALESCE(s.total_gateway_fees, 0.00),
        2
    ) AS contribution_margin,
    CASE
        WHEN COALESCE(a.total_ad_spend, 0::numeric) > 0::numeric THEN round(
        COALESCE(s.net_sales, 0::numeric) / a.total_ad_spend,
        2
        )
        ELSE NULL::numeric
    END AS blended_mer,
    CASE
        WHEN COALESCE(s.new_customer_orders, 0::bigint) > 0 THEN round(
        COALESCE(a.total_ad_spend, 0::numeric) / s.new_customer_orders::numeric,
        2
        )
        ELSE NULL::numeric
    END AS blended_cac,
    -- Tenant key (appended last, see note above the view).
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
