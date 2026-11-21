# How we calculate your numbers

> **DRAFT** for the merchant-facing "How we calculate" page (docs/todo.md,
> "Merchant page: how we calculate your numbers"). Written 2026-11-20 from
> what `view_daily_summary` and `view_customer_metrics` compute today. When a
> view's formula changes, update this page in the same PR. Internal notes are
> in blockquotes like this one and are not shown to merchants.

*All amounts are in your store's currency. Days follow your store's time zone, as set in Shopify. Ad spend uses each ad account's own day, which can differ if the account is set to another time zone.*

> Internal: ad platforms send spend per day, already cut at midnight in the
> ad account's time zone, so it can't be converted afterwards. See
> docs/todo.md "Ad spend days: line up with the store's time zone".

## Which orders count

We count orders that **took money**: paid, partially refunded and refunded.
Unpaid, pending and cancelled-before-payment orders are left out of every
number.

## Refunds count on the day they happen

A refund lowers the day **the money went back**, not the day of the order.

*Example: a 100 order on 10 January is refunded 30 on 5 March. January keeps
its 100. March shows −30.*

This way, a month's figures don't change after it has closed.

---

### Net Sales

What you actually earned from products after discounts and refunds.

**= Product sales at full price − discounts − refunds issued that day**

*Example: sold 1,000, gave 100 in discounts, refunded 50 → 850.*

Not included: tax and shipping fees. Refunds count only the product value,
not refunded shipping or tax.

### Orders

How many orders took money that day.

### New Customers

People buying from you for the first time.

*Example: Anna's first order in March counts in March. Her second order in
May doesn't count again.*

Guest checkouts (no customer account) are **not** counted, because we can't
tell whether that person bought before. We show how many guest orders there
were next to this number. If your store has more history than we've loaded,
someone who bought before that history may count as new once.

We recognise a returning customer by their Shopify customer profile, which
Shopify links by email address. Someone who buys again with a **different
email address** gets a second profile, so they count as new a second time.

> Internal: guest = order with no customer profile at all (Shopify creates a
> profile for guest checkouts that give an email). Merged profiles: see
> docs/todo.md "Customer profile merges".

### Ad Spend

Everything spent on ads across Meta, Google and TikTok that day.

Spend billed in another currency than your store's is shown separately and
isn't added in, because we don't convert currencies yet.

### MER (Marketing Efficiency Ratio)

Sales earned for each 1 spent on ads, counting **all** sales, not only the
ones the ad platforms claim.

**= Net Sales ÷ Ad Spend**

*Example: 850 sales, 200 on ads → 4.25.*

Blank on days with no ad spend.

### CAC (Customer Acquisition Cost)

What it cost in ads, on average, to win one new customer.

**= Ad Spend ÷ New Customers**

*Example: 1,000 on ads, 20 new customers → 50.*

Blank on days with no new customers. Because guest checkouts aren't counted
as new customers, CAC can look a little higher than reality on stores with
many guest orders.

### Contribution Margin

What's left from sales after every cost that grows with each order.

**= Net Sales − product costs − Ad Spend + (shipping charged − shipping cost) − payment fees**

*Example: 850 − 300 − 200 + 10 − 25 → 335.*

**Payment fees are estimated** at 2.9% + 0.30 per order.

*Not available yet:* we show this once your product costs and shipping costs
are loaded. Without them, the number would look better than reality.

> Internal: `cogs_total` and `shipping_cost` are not loaded yet, so they are
> NULL (unknown) and `view_daily_summary` returns `contribution_margin` and
> `total_cogs` as NULL for any day where a counted order lacks a cost.
> `orders_with_product_cost` / `orders_with_shipping_cost` give the coverage
> to show next to it. See docs/todo.md "Product and shipping costs: plan".

### Customer Spend (lifetime)

How much one customer has spent with you in total.

**= All their orders after discounts − all their refunds**

*Example: Anna bought for 40, 60 and 50, and got 20 back → 130.*

Guest orders don't belong to any customer.

---

## What we don't show yet, and why

- **Product costs and gross margin:** these need the cost per item, entered
  in Shopify. Shopify only keeps the current cost, so we have to save it as
  orders come in.
- **Real shipping costs:** they come from your carrier or fulfilment company,
  not from Shopify.
- **Conversion rate:** it needs store visits, which we don't load yet.

> Internal: AOV, Refund Rate and Discount Rate can be added from the same
> data once the app shows them (definitions in docs/e-commerce-metrics.md).
