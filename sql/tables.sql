-- =============================================================================
-- tables.sql - core schema: tables and indexes only.
-- =============================================================================
-- Views live in sql/repeatable/ (e.g. R__view_daily_summary.sql) and must be
-- run AFTER this file. See docs/database-sop.md for the deploy procedure.
--
-- NOTE: CREATE TABLE IF NOT EXISTS never alters a table that already exists.
-- Editing a column here does nothing on an existing database until the table
-- is recreated (pre-launch) or a versioned migration changes it (post-launch).
--
-- Composite tenant keys: every child table's primary key is
-- (merchant_id, <id>), and every foreign key between tenant tables includes
-- merchant_id. The database itself therefore rejects a row of merchant A that
-- points at a customer, product or order of merchant B.
--
-- ON DELETE SET NULL (<column>): a composite foreign key with plain SET NULL
-- would also null merchant_id (which is NOT NULL, so the delete would fail).
-- The column list (PostgreSQL 15+) nulls only the entity id and keeps the
-- tenant key.
-- =============================================================================

-- 1. Dim Merchants (tenant table: every other table references it)
--    currency and timezone are required and have NO default: a default such as
--    'USD' / 'UTC' would silently mislabel a merchant whose ETL forgot to set
--    them. A missing value now fails the insert instead.
CREATE TABLE IF NOT EXISTS dim_merchants (
    merchant_id         BIGINT PRIMARY KEY,
    store_name          VARCHAR(255) NOT NULL,
    myshopify_domain    VARCHAR(255) UNIQUE NOT NULL,
    currency            VARCHAR(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),  -- ISO 4217, e.g. 'EUR'
    timezone            VARCHAR(64) NOT NULL,   -- IANA name, e.g. 'America/New_York'; drives order_date / refund_date
    created_at          TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    -- When the sync finished loading the store's WHOLE order history (all
    -- months since the store opened, etl/extract_shopify.py). NULL = not yet:
    -- the next sync loads it first, and the dashboard should say "history
    -- still loading" instead of showing incomplete totals as final.
    -- Example: merchant added 1 Dec, first sync done 1 Dec 10:42 -> that time.
    history_loaded_at   TIMESTAMPTZ
);
-- Existing databases: CREATE TABLE IF NOT EXISTS above skips a table that is
-- already there, so it would never get a column added later. This line adds
-- it (scripts/migrate.py runs this file on every deploy before launch). It
-- does nothing where the column exists and deletes nothing.
ALTER TABLE dim_merchants ADD COLUMN IF NOT EXISTS history_loaded_at TIMESTAMPTZ;

-- 2. Dim Customers (who the customer is; NOT lifetime metrics)
--    first_order_date, total_orders_count and total_spend are derived from
--    fact_orders / fact_refunds and would go stale if stored here. They are
--    computed on read by view_customer_metrics (sql/repeatable/).
CREATE TABLE IF NOT EXISTS dim_customers (
    customer_id         BIGINT NOT NULL,
    merchant_id         BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    email_hash          VARCHAR(64),
    created_at          TIMESTAMPTZ NOT NULL,
    country_code        VARCHAR(2),
    PRIMARY KEY (merchant_id, customer_id)
);

-- 3. Dim Products (Crucial for Cost of Goods Sold / COGS)
--    Never hard-delete a product row in production (docs/rules.md §1): order
--    line items would lose their product link and COGS history.
CREATE TABLE IF NOT EXISTS dim_products (
    variant_id          BIGINT NOT NULL,
    merchant_id         BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    product_id          BIGINT NOT NULL,
    title               VARCHAR(255) NOT NULL,
    sku                 VARCHAR(100),
    retail_price        NUMERIC(10, 2) NOT NULL,
    cogs                NUMERIC(10, 2),         -- NULL = cost not known yet (never 0 by default:
                                                -- 0 would mean "free", rules.md No Silent Defaults)
    updated_at          TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (merchant_id, variant_id)
);

-- 4. Fact Orders (Financial transaction level)
--    order_date is the order's date in the MERCHANT's timezone
--    (dim_merchants.timezone), derived from order_timestamp by the ETL.
--    Refunds are NOT stored here: they live in fact_refunds, one row per
--    refund, dated when the money went back (see section 7).
--    order_id / customer_id: Shopify's numeric ids (GraphQL legacyResourceId,
--    the same numbers the REST API used).
--    Money columns are in the SHOP's currency (GraphQL shopMoney).
--    customer_id: deleting a customer (Shopify customers/redact webhook) keeps
--    the order and only clears the link (ON DELETE SET NULL (customer_id)).
CREATE TABLE IF NOT EXISTS fact_orders (
    order_id            BIGINT NOT NULL,
    merchant_id         BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    customer_id         BIGINT,                 -- NULL = guest checkout or redacted customer
    order_timestamp     TIMESTAMPTZ NOT NULL,
    order_date          DATE NOT NULL,          -- shop-local date of order_timestamp
    financial_status    VARCHAR(32),            -- lowercase, e.g. 'paid', 'partially_refunded'
                                                -- (GraphQL displayFinancialStatus, lowercased)
    gross_sales         NUMERIC(10, 2) NOT NULL, -- price x quantity of all line items, before
                                                -- discounts (sum of lineItems.originalTotalSet)
    discount_amount     NUMERIC(10, 2) DEFAULT 0.00,
    tax_amount          NUMERIC(10, 2) DEFAULT 0.00,
    shipping_collected  NUMERIC(10, 2) DEFAULT 0.00,
    -- Costs: NULL = not known yet (not loaded, or not entered by the merchant).
    -- No DEFAULT 0: an unknown cost must not look like a free one
    -- (rules.md No Silent Defaults). view_daily_summary leaves the margin
    -- blank on a day where any counted order has an unknown cost.
    shipping_cost       NUMERIC(10, 2),
    cogs_total          NUMERIC(10, 2),         -- NULL if any line item's unit_cogs is unknown
    gateway_fee_est     NUMERIC(10, 2) DEFAULT 0.00,
    -- Where the buyer came from (Shopify customerJourneySummary): the FIRST
    -- visit (what found the buyer, within Shopify's 30-day window) and the
    -- LAST visit before the order (what closed it). view_channel_summary
    -- turns these into a channel (Meta / Google / TikTok / Other / Unknown).
    -- Raw values are stored, not the channel, so a changed rule never needs
    -- a reload. All NULL = no visit data (POS / draft / API orders, or not
    -- loaded yet). No defaults: an unknown source must not look like one.
    --   *_source      Shopify's own label, e.g. "Facebook", "Google", "direct"
    --   *_utm_*       utm_source / utm_medium / utm_campaign from the link
    --   *_ad_click    ad click id found in the landing page URL:
    --                 'gclid' / 'gbraid' / 'wbraid' (Google), 'ttclid'
    --                 (TikTok), 'fbclid' (Facebook/Instagram, ads AND unpaid
    --                 posts). Only the parameter NAME is kept, never its value
    --                 or the URL.
    first_visit_source       VARCHAR(255),
    first_visit_utm_source   VARCHAR(255),
    first_visit_utm_medium   VARCHAR(255),
    first_visit_utm_campaign VARCHAR(255),
    first_visit_ad_click     VARCHAR(16),
    last_visit_source        VARCHAR(255),
    last_visit_utm_source    VARCHAR(255),
    last_visit_utm_medium    VARCHAR(255),
    last_visit_utm_campaign  VARCHAR(255),
    last_visit_ad_click      VARCHAR(16),
    -- customerJourneySummary.ready: TRUE = Shopify finished the visit data;
    -- FALSE = not yet (filled in on a later sync); NULL = order has none.
    attribution_ready        BOOLEAN,
    -- No is_first_order column: "is this the customer's first order?" is
    -- worked out from this table in view_daily_summary (earliest order per
    -- customer). A stored flag from Shopify's orders_count went wrong for
    -- orders loaded after the customer had ordered again.
    PRIMARY KEY (merchant_id, order_id),
    -- Same-tenant customer only. MATCH SIMPLE (the default) skips the check
    -- when customer_id is NULL, so guest orders are allowed.
    FOREIGN KEY (merchant_id, customer_id)
        REFERENCES dim_customers (merchant_id, customer_id)
        ON DELETE SET NULL (customer_id)
);

-- 5. Fact Order Line Items (Item-level detail for basket/product analysis)
CREATE TABLE IF NOT EXISTS fact_order_items (
    line_item_id        BIGINT NOT NULL,
    merchant_id         BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    order_id            BIGINT NOT NULL,
    variant_id          BIGINT,                 -- NULL = custom item or product no longer in dim_products
    quantity            INT NOT NULL,
    unit_price          NUMERIC(10, 2) NOT NULL,
    unit_cogs           NUMERIC(10, 2),         -- cost at order time; NULL = not known
    line_discount       NUMERIC(10, 2) DEFAULT 0.00,
    line_total_net      NUMERIC(10, 2) NOT NULL,
    PRIMARY KEY (merchant_id, line_item_id),
    -- Same-tenant order; the line item goes when its order goes.
    FOREIGN KEY (merchant_id, order_id)
        REFERENCES fact_orders (merchant_id, order_id)
        ON DELETE CASCADE,
    -- Same-tenant product. If a product row is ever deleted (test DB only:
    -- production never hard-deletes products), keep the line item and clear
    -- only the product link.
    FOREIGN KEY (merchant_id, variant_id)
        REFERENCES dim_products (merchant_id, variant_id)
        ON DELETE SET NULL (variant_id)
);

-- 6. Fact Ad Spend (daily campaign performance for every ad channel:
--    Meta, Google, TikTok, ... -- see etl/ad_spend.py).
--    meta_reported_conv / meta_reported_rev hold the *platform-reported*
--    conversions and revenue for whichever channel the row belongs to.
--    currency is the AD ACCOUNT's billing currency, which can differ from the
--    shop's (dim_merchants.currency). Required, no default: the view only
--    nets spend against sales when the two currencies match.
CREATE TABLE IF NOT EXISTS fact_ad_spend_daily (
    spend_id            VARCHAR(64) PRIMARY KEY,
    merchant_id         BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    spend_date          DATE NOT NULL,
    -- 'Meta' / 'Google' / 'TikTok' (etl/ad_spend.py). Required, no default:
    -- a loader that forgets it fails instead of mislabelling its rows
    -- (rules.md No Silent Defaults).
    channel             VARCHAR(32) NOT NULL,
    campaign_id         VARCHAR(64) NOT NULL,
    campaign_name       VARCHAR(255) NOT NULL,
    ad_spend            NUMERIC(10, 2) NOT NULL,
    currency            VARCHAR(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),  -- ISO 4217 code of ad_spend
    impressions         INT DEFAULT 0,
    clicks              INT DEFAULT 0,
    meta_reported_conv  INT DEFAULT 0,
    meta_reported_rev   NUMERIC(10, 2) DEFAULT 0.00,
    load_ts             TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- 7. Fact Refunds (one row per refund, dated when the money went back)
--    Why a separate table instead of a refund_amount column on fact_orders:
--    a refund issued in March for a January order must reduce MARCH, not
--    silently rewrite January's already-reported net sales. Multiple partial
--    refunds also each keep their own date and reason.
--    refund_amount = merchandise money refunded (Shopify GraphQL: sum of
--    refundLineItems[].subtotalSet.shopMoney, after discounts, excluding
--    tax, plus money refunded by typed amount: REFUND_DISCREPANCY order
--    adjustments). This is the amount net sales subtracts. Shipping refunds
--    and other adjustment reasons are not included (see docs/todo.md).
CREATE TABLE IF NOT EXISTS fact_refunds (
    refund_id           BIGINT NOT NULL,
    merchant_id         BIGINT NOT NULL REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE,
    order_id            BIGINT NOT NULL,
    refund_timestamp    TIMESTAMPTZ NOT NULL,
    refund_date         DATE NOT NULL,          -- shop-local date of refund_timestamp
    refund_amount       NUMERIC(10, 2) NOT NULL,
    note                TEXT,                   -- reason entered by the merchant, if any
    PRIMARY KEY (merchant_id, refund_id),
    -- Same-tenant order; refunds go when their order goes.
    FOREIGN KEY (merchant_id, order_id)
        REFERENCES fact_orders (merchant_id, order_id)
        ON DELETE CASCADE
);

-- Create performance indexes for aggregation queries
-- (Planned: switch to (merchant_id, date) composite indexes - see docs/todo.md.)
CREATE INDEX IF NOT EXISTS idx_orders_date ON fact_orders(order_date);
CREATE INDEX IF NOT EXISTS idx_spend_date ON fact_ad_spend_daily(spend_date);
CREATE INDEX IF NOT EXISTS idx_order_items_merchant ON fact_order_items (merchant_id);
-- Customer deletes (customers/redact) look up that customer's orders to
-- SET NULL their customer_id; without this index each delete scans fact_orders.
CREATE INDEX IF NOT EXISTS idx_orders_merchant_customer ON fact_orders (merchant_id, customer_id);
-- view_daily_summary groups refunds per merchant per refund day.
CREATE INDEX IF NOT EXISTS idx_refunds_merchant_date ON fact_refunds (merchant_id, refund_date);
-- Deleting an order cascades to its refunds: find them without a full scan.
CREATE INDEX IF NOT EXISTS idx_refunds_merchant_order ON fact_refunds (merchant_id, order_id);
