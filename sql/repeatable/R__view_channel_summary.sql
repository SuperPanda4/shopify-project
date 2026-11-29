-- =============================================================================
-- R__view_channel_summary.sql  (REPEATABLE script)
-- =============================================================================
-- What:  Defines view_channel_summary: one row per merchant, day and channel
--        (Meta, Google, TikTok, Other, Unknown), putting two kinds of numbers
--        side by side:
--          1. What the AD PLATFORM reports about itself (fact_ad_spend_daily):
--             spend, impressions, clicks, CTR, CPC and the purchases /
--             revenue the platform claims (platform_*). Each platform takes
--             full credit, so the same sale can be claimed by Meta AND
--             Google: platform_* figures can add up to more than real sales.
--          2. What SHOPIFY's order data says (fact_orders visit columns):
--             each counted order is credited to exactly ONE channel by its
--             LAST visit before the purchase, so orders / net_sales /
--             new_customers add up across channels to the shop's real totals
--             (view_daily_summary).
--        Ratios that combine both: cost_per_order, cac, roas.
--        Tagging health: orders_with_utm, tagged_share (see the SELECT).
--
-- Why a separate "R__" file: a view stores no data; see docs/database-sop.md.
-- When to run: AFTER sql/tables.sql. Applied by scripts/migrate.py (one
--   transaction, so no BEGIN/COMMIT here). Safe to re-run any time.
--
-- Schema dependencies:
--   dim_merchants        (merchant_id, currency)
--   fact_orders          (merchant_id, order_id, customer_id, order_timestamp,
--                         order_date, financial_status, gross_sales,
--                         discount_amount, last_visit_source,
--                         last_visit_utm_source, last_visit_utm_medium,
--                         last_visit_utm_campaign, last_visit_ad_click,
--                         attribution_ready)
--   fact_refunds         (merchant_id, order_id, refund_date, refund_amount)
--   fact_ad_spend_daily  (merchant_id, spend_date, channel, ad_spend, currency,
--                         impressions, clicks, meta_reported_conv,
--                         meta_reported_rev)
--   meta_reported_conv / _rev hold EVERY platform's own conversions and
--   revenue despite the name (see etl/ad_spend.py).
--
-- Channel rules (an order's LAST visit; first match wins). "Paid medium" =
-- utm_medium is cpc, ppc, cpm, ad, ads, or starts or ends with "paid"
-- (paid, paid_social, paidsearch, social_paid, ...), any letter case, but
-- NOT a negation or another word (unpaid, nonpaid, non_paid, non-paid,
-- not_paid, prepaid, ...).
--   Google   ad click id gclid / gbraid / wbraid (Google adds these only to
--            AD clicks), or utm_source google / youtube with a paid medium.
--   TikTok   ad click id ttclid (TikTok ads only), or utm_source tiktok with
--            a paid medium.
--   Meta     utm_source facebook / fb / instagram / ig / meta / an / msg /
--            messenger with a paid medium. fbclid ALONE is not enough:
--            Facebook adds it to unpaid post links too. Meta ads therefore
--            need URL tags (docs/todo.md "Channel attribution: follow-ups").
--   Other    a visit exists but matches none of the above (unpaid search,
--            email, direct, unpaid social, untagged ads, ...).
--   Unknown  no usable visit data: POS / draft / API orders, journey not
--            ready yet (attribution_ready FALSE), or loaded before the visit
--            columns existed.
-- In practice UTM tags decide Google and TikTok too: Shopify stores
-- landingPage WITHOUT its query string (dev store checks 2026-11-23 and
-- 2026-11-29, orders #1001-#1012: "?gclid=test123&utm_source=google..." was
-- stored as "https://<shop>/", UTMs kept in utmParameters, gclid lost), so
-- last_visit_ad_click is almost always NULL and the click-id rules rarely or
-- never match. They stay as a harmless backup in case Shopify ever keeps
-- the query. Merchants are told to tag every ad with UTMs
-- (docs/metrics-for-merchants.md "Tag your ads").
-- On purpose the rules UNDER-count rather than over-claim: an ad click that
-- can't be proven lands in Other, never in an ad channel. Unknown is a row of
-- its own so the merchant can see how much is unattributed.
--
-- Same counting rules as view_daily_summary: only orders that took money
-- (paid, partially_refunded, refunded); refunds count on their own
-- refund_date, in the channel of the refunded order; new customer = the
-- customer's earliest counted order (guests excluded); only spend in the
-- shop's currency goes into ad_spend and the ratios, other currencies are
-- listed in foreign_ad_spend. The same for the revenue a platform claims:
-- claimed in another currency -> foreign_platform_revenue (e.g.
-- {"USD": 40.00}), and platform_revenue stays NULL rather than a fake 0.00.
--
-- Daily ratios are noisy (an ad clicked on Monday can sell on Tuesday):
-- for months, sum the parts and divide again, never average daily ratios
-- (docs/todo.md "Monthly statistics: three aggregation rules").
--
-- Tenant safety: every CTE groups by merchant_id and every join matches on
--   merchant_id. Consumers MUST filter: WHERE merchant_id = %s.
-- =============================================================================

-- DROP + CREATE (not CREATE OR REPLACE), no CASCADE: same reasons and side
-- effects as in R__view_daily_summary.sql (GRANTs must be re-added here once
-- a second role reads the view).
DROP VIEW IF EXISTS view_channel_summary;

CREATE VIEW view_channel_summary AS
    WITH
    -- Every order that took money, with its channel (rules in the header).
    -- lower(): UTM tags are typed by merchants in any letter case.
    order_channels AS (
        SELECT
            o.merchant_id,
            o.order_id,
            o.customer_id,
            o.order_timestamp,
            o.order_date,
            o.gross_sales - o.discount_amount                   AS order_sales,
            CASE
                WHEN o.attribution_ready IS NOT TRUE
                  OR (o.last_visit_source IS NULL
                      AND o.last_visit_utm_source IS NULL
                      AND o.last_visit_ad_click IS NULL)        THEN 'Unknown'
                WHEN o.last_visit_ad_click IN ('gclid', 'gbraid', 'wbraid')
                  OR (lower(o.last_visit_utm_source) IN ('google', 'youtube')
                      AND p.is_paid)                            THEN 'Google'
                WHEN o.last_visit_ad_click = 'ttclid'
                  OR (lower(o.last_visit_utm_source) = 'tiktok'
                      AND p.is_paid)                            THEN 'TikTok'
                WHEN lower(o.last_visit_utm_source) IN
                       ('facebook', 'fb', 'instagram', 'ig', 'meta', 'an', 'msg', 'messenger')
                  AND p.is_paid                                 THEN 'Meta'
                ELSE 'Other'
            END                                                 AS channel,
            -- Tagging health: did the last visit carry ANY UTM tag? Only
            -- counted once Shopify's visit data is ready.
            (o.attribution_ready IS TRUE
             AND (o.last_visit_utm_source IS NOT NULL
                  OR o.last_visit_utm_medium IS NOT NULL
                  OR o.last_visit_utm_campaign IS NOT NULL)) AS has_utm
        FROM fact_orders o
        -- "Paid medium" worked out once per order (rules in the header).
        -- m = the medium in lower case (NULL when the link had none).
        CROSS JOIN LATERAL (
            SELECT COALESCE(
                m IN ('cpc', 'ppc', 'cpm', 'ad', 'ads')
                OR ((m LIKE 'paid%' OR m LIKE '%paid')
                    -- "unpaid", "non_paid", "not-paid", "prepaid" end
                    -- with "paid" too.
                    AND m !~ '(un|non|not|pre)[ _-]?paid'),
                FALSE)                                          AS is_paid
            FROM (SELECT lower(o.last_visit_utm_medium) AS m) medium
        ) p
        WHERE o.financial_status IN ('paid', 'partially_refunded', 'refunded')
    ),
    -- Each known customer's first counted order (same rule as
    -- view_daily_summary: earliest by time, order_id breaks a tie).
    first_orders AS (
        SELECT DISTINCT ON (merchant_id, customer_id)
            merchant_id,
            order_id
        FROM order_channels
        WHERE customer_id IS NOT NULL
        ORDER BY merchant_id, customer_id, order_timestamp, order_id
    ),
    -- Orders per merchant, ORDER day and channel.
    daily_orders AS (
        SELECT
            oc.merchant_id,
            oc.order_date                                       AS report_date,
            oc.channel,
            count(*)                                            AS orders,
            count(f.order_id)                                   AS new_customers,
            sum(oc.order_sales)                                 AS order_sales,
            count(*) FILTER (WHERE oc.has_utm)                  AS orders_with_utm
        FROM order_channels oc
        LEFT JOIN first_orders f
               ON f.merchant_id = oc.merchant_id
              AND f.order_id    = oc.order_id
        GROUP BY oc.merchant_id, oc.order_date, oc.channel
    ),
    -- Refunds per merchant, REFUND day and the refunded order's channel.
    -- Joining order_channels also applies its status filter, exactly as
    -- view_daily_summary does.
    daily_refunds AS (
        SELECT
            r.merchant_id,
            r.refund_date                                       AS report_date,
            oc.channel,
            sum(r.refund_amount)                                AS refunds
        FROM fact_refunds r
        JOIN order_channels oc
          ON oc.merchant_id = r.merchant_id
         AND oc.order_id    = r.order_id
        GROUP BY r.merchant_id, r.refund_date, oc.channel
    ),
    -- Ad platform rows per merchant, day, channel and currency.
    ads_by_currency AS (
        SELECT
            a.merchant_id,
            a.spend_date,
            a.channel,
            a.currency,
            (a.currency = m.currency)                           AS is_shop_currency,
            sum(a.ad_spend)                                     AS spend,
            sum(a.impressions)                                  AS impressions,
            sum(a.clicks)                                       AS clicks,
            sum(a.meta_reported_conv)                           AS platform_conversions,
            sum(a.meta_reported_rev)                            AS platform_revenue
        FROM fact_ad_spend_daily a
        JOIN dim_merchants m ON m.merchant_id = a.merchant_id
        GROUP BY a.merchant_id, a.spend_date, a.channel, a.currency, m.currency
    ),
    daily_ads AS (
        SELECT
            merchant_id,
            spend_date                                          AS report_date,
            channel,
            -- Money: shop currency only (safe to compare with sales).
            sum(spend) FILTER (WHERE is_shop_currency)          AS ad_spend,
            sum(platform_revenue) FILTER (WHERE is_shop_currency) AS platform_revenue,
            jsonb_object_agg(currency, spend) FILTER (WHERE NOT is_shop_currency)
                                                                AS foreign_ad_spend,
            -- Revenue the platform claims in another currency, per currency.
            jsonb_object_agg(currency, platform_revenue) FILTER (WHERE NOT is_shop_currency)
                                                                AS foreign_platform_revenue,
            -- Counts have no currency: every row counts.
            sum(impressions)                                    AS impressions,
            sum(clicks)                                         AS clicks,
            sum(platform_conversions)                           AS platform_conversions
        FROM ads_by_currency
        GROUP BY merchant_id, spend_date, channel
    ),
    -- Every (merchant, day, channel) with orders, refunds or ad rows.
    report_keys AS (
        SELECT merchant_id, report_date, channel FROM daily_orders
        UNION
        SELECT merchant_id, report_date, channel FROM daily_refunds
        UNION
        SELECT merchant_id, report_date, channel FROM daily_ads
    )
    SELECT
    k.merchant_id,
    k.report_date,
    k.channel,
    -- 1. What the ad platform reports (its own numbers).
    COALESCE(a.ad_spend, 0.00)                                  AS ad_spend,
    a.foreign_ad_spend,
    COALESCE(a.impressions, 0)                                  AS impressions,
    COALESCE(a.clicks, 0)                                       AS clicks,
    -- CTR = clicks / impressions (share of people who saw the ad and clicked).
    CASE WHEN COALESCE(a.impressions, 0) > 0
         THEN round(a.clicks::numeric / a.impressions, 4) END   AS ctr,
    -- CPC = spend / clicks. a.ad_spend is NULL when there is no spend in the
    -- shop's currency (none at all, or only foreign spend): then every money
    -- ratio is NULL, never a fake 0.00 that reads as "free".
    CASE WHEN COALESCE(a.clicks, 0) > 0 AND a.ad_spend IS NOT NULL
         THEN round(a.ad_spend / a.clicks, 2) END               AS cpc,
    COALESCE(a.platform_conversions, 0)                         AS platform_conversions,
    -- NULL = nothing claimed in the shop's currency (no ad rows, or only
    -- foreign ones: see foreign_platform_revenue). Never a fake 0.00.
    a.platform_revenue,
    a.foreign_platform_revenue,
    -- Platform ROAS = the revenue the platform CLAIMS / spend.
    CASE WHEN COALESCE(a.ad_spend, 0) > 0
         THEN round(COALESCE(a.platform_revenue, 0.00) / a.ad_spend, 2) END AS platform_roas,
    -- 2. What Shopify's orders say (each order in exactly one channel).
    COALESCE(o.orders, 0)                                       AS orders,
    COALESCE(o.new_customers, 0)                                AS new_customers,
    -- Net sales = that day's (gross - discounts) of this channel's orders
    -- minus that day's refunds of this channel's orders.
    COALESCE(o.order_sales, 0.00) - COALESCE(r.refunds, 0.00)   AS net_sales,
    COALESCE(r.refunds, 0.00)                                   AS refunds,
    -- Tagging health: how many of this channel's orders came from a link
    -- with UTM tags, and what share that is (0.25 = 1 order in 4). Example:
    -- Other has 40 orders and only 2 with tags while you run ads -> your
    -- ads are probably untagged and their sales hide in Other. NULL share
    -- when there are no orders. For a whole day, add orders_with_utm and
    -- orders over the channels (leave out Unknown: no visit data) and divide.
    COALESCE(o.orders_with_utm, 0)                              AS orders_with_utm,
    CASE WHEN COALESCE(o.orders, 0) > 0
         THEN round(o.orders_with_utm::numeric / o.orders, 4) END AS tagged_share,
    -- 3. Ratios combining both. NULL when the divisor is 0 or there is no
    -- shop-currency spend (Other / Unknown have none: their orders are not
    -- "free", they just have no ad cost we know).
    -- Cost per order = spend / orders credited to this channel.
    CASE WHEN COALESCE(o.orders, 0) > 0 AND a.ad_spend IS NOT NULL
         THEN round(a.ad_spend / o.orders, 2) END               AS cost_per_order,
    -- CAC = spend / new customers credited to this channel.
    CASE WHEN COALESCE(o.new_customers, 0) > 0 AND a.ad_spend IS NOT NULL
         THEN round(a.ad_spend / o.new_customers, 2) END        AS cac,
    -- ROAS = net sales credited to this channel / spend.
    CASE WHEN COALESCE(a.ad_spend, 0) > 0
         THEN round((COALESCE(o.order_sales, 0.00) - COALESCE(r.refunds, 0.00))
                    / a.ad_spend, 2) END                        AS roas
    FROM report_keys k
    -- Every join matches on tenant, day AND channel.
    LEFT JOIN daily_orders  o ON o.merchant_id = k.merchant_id AND o.report_date = k.report_date AND o.channel = k.channel
    LEFT JOIN daily_refunds r ON r.merchant_id = k.merchant_id AND r.report_date = k.report_date AND r.channel = k.channel
    LEFT JOIN daily_ads     a ON a.merchant_id = k.merchant_id AND a.report_date = k.report_date AND a.channel = k.channel
    ORDER BY
    k.merchant_id,
    k.report_date DESC,
    k.channel;
