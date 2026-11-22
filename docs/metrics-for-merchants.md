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

### Customer Spend (lifetime)

How much one customer has spent with you in total.

**= All their orders after discounts − all their refunds**

*Example: Anna bought for 40, 60 and 50, and got 20 back → 130.*

Guest orders don't belong to any customer.

---

## Ads by channel: where your buyers came from

For each ad channel (Meta, Google, TikTok) we show two sets of numbers side
by side.

**What the ad platform reports about itself:** spend, impressions (how often
your ad was shown), clicks, and the purchases and revenue the platform says it
brought.

- **CTR = Clicks ÷ Impressions.** *Example: 50 clicks from 2,000 views → 2.5%.*
- **CPC = Ad Spend ÷ Clicks.** *Example: 100 spent, 50 clicks → 2.00 per click.*
- **Platform ROAS = Revenue the platform claims ÷ Ad Spend.** Each platform
  gives itself full credit, so one sale can be claimed by Meta *and* Google.
  Added together, these can be more than your real sales.

**When an ad account uses another currency.** If your store sells in EUR
but, say, your TikTok account is billed in USD, we can't add or compare those
amounts yet, because we don't convert currencies. So for that channel:

- the spend and the revenue TikTok claims are shown **separately, in USD**
  (*for example: spend 10 USD, claimed revenue 40 USD*);
- they're **not** included in your EUR totals, and CPC, ROAS, cost per order
  and CAC for that channel stay **empty** instead of showing a misleading 0;
- views, clicks and the number of sales TikTok claims are shown as usual,
  because they don't depend on currency.

Tip: set your ad accounts to your store's currency where the platform allows
it, and every number is filled in.

**What your Shopify orders say:** we look at each order's **last visit
before the purchase** and give the whole order to exactly one channel, so
these add up to your real totals.

- **Orders, Net Sales, New Customers** per channel.
- **Cost per Order = Ad Spend ÷ Orders** from that channel.
- **CAC = Ad Spend ÷ New Customers** from that channel.
- **ROAS = Net Sales ÷ Ad Spend** of that channel.

*Example: Meta spent 300 and brought 10 orders worth 900 → cost per order 30,
ROAS 3.0.*

How we decide the channel: a link from an ad carries a marker. Google and
TikTok add one to every ad click automatically. For Meta, add URL parameters
to your ads (for example `utm_source=facebook&utm_medium=paid`). Without
them, we can't tell a Meta ad from an unpaid Facebook post, so those orders
show under **Other**. We'd rather show too few orders for an ad channel than
claim orders it didn't bring.

**Other** = visits from anywhere else (search results, email, typing your
address). **Unknown** = orders without visit data: orders made in person or
by your team, visits we couldn't track (for example a blocked tracker or
another device), or orders whose data Shopify is still preparing.

> Internal: rules in sql/repeatable/R__view_channel_summary.sql; follow-ups
> in docs/todo.md "Channel attribution: follow-ups".

---

## What we don't show yet, and why

- **Profit (product costs, shipping costs, margins):** coming later. We first
  make sure every number above is exact; profit needs your product and
  shipping costs, which most stores haven't entered.
- **Conversion rate:** it needs store visits, which we don't load yet.

> Internal: AOV, Refund Rate and Discount Rate can be added from the same
> data once the app shows them (definitions in docs/e-commerce-metrics.md).
> Profit plan parked in docs/todo.md "Product and shipping costs: plan".
