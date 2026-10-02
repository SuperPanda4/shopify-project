-- 1. Dim Customers (Tracks lifetime value & cohort data)
CREATE OR REPLACE TABLE IF NOT EXISTS dim_customers (
    customer_id         BIGINT PRIMARY KEY,
    merchant_id         BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    email_hash          VARCHAR(64),
    created_at          TIMESTAMPTZ NOT NULL,
    first_order_date    DATE,
    total_orders_count  INT DEFAULT 0,
    total_spend         NUMERIC(10, 2) DEFAULT 0.00,
    country_code        VARCHAR(2)
);

-- 2. Dim Merchants  new addition for sellers
CREATE OR REPLACE TABLE IF NOT EXISTS dim_merchants (
    merchant_id         BIGINT PRIMARY KEY,
    store_name          VARCHAR(255) NOT NULL,
    myshopify_domain    VARCHAR(255) UNIQUE NOT NULL,
    currency            VARCHAR(3) DEFAULT 'USD',
    timezone            VARCHAR(64) DEFAULT 'UTC',
    created_at          TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- 3. Dim Products (Crucial for Cost of Goods Sold / COGS)
CREATE OR REPLACE TABLE IF NOT EXISTS dim_products (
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
CREATE OR REPLACE TABLE IF NOT EXISTS fact_orders (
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
CREATE OR REPLACE TABLE IF NOT EXISTS fact_order_items (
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

-- 6. Fact Ad Spend (Meta Ads daily campaign performance)
CREATE OR REPLACE TABLE IF NOT EXISTS fact_ad_spend_daily (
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
    meta_reported_rev   NUMERIC(10, 2) DEFAULT 0.00
);

-- Create performance indexes for aggregation queries
CREATE INDEX IF NOT EXISTS idx_orders_date ON fact_orders(order_date);
CREATE INDEX IF NOT EXISTS idx_spend_date ON fact_ad_spend_daily(spend_date);
CREATE INDEX IF NOT EXISTS idx_order_items_merchant ON fact_order_items (merchant_id);