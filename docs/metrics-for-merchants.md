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

How we decide the channel: a link from an ad carries a small label at the
end of the web address, called a **UTM tag** (for example
`?utm_source=google&utm_medium=cpc`). Shopify saves these labels with the
order, and we read them. Google and TikTok also add their own click code to
every ad link (`gclid`, `ttclid`), but **Shopify does not keep those codes**,
so we can't use them. In short: **every ad needs UTM tags**, on all three
platforms. Without them the order shows under **Other**, never under the
ad channel. We'd rather show too few orders for an ad channel than claim
orders it didn't bring.

**Other** = visits from anywhere else (search results, email, typing your
address, ads without UTM tags). **Unknown** = orders without visit data:
orders made in person or by your team, visits we couldn't track (for
example a blocked tracker or another device), or orders whose data Shopify
is still preparing.

### Tag your ads (once per ad account, about 5 minutes)

Copy the text exactly. The part in braces, like `{campaignid}`, is filled
in by the platform with your campaign, so you can tell campaigns apart.

**Google Ads** (one setting covers every campaign):

1. Click **Admin** (the gear icon) → **Account settings** → **Tracking
   template**.
2. In the **Final URL suffix** field, paste (no `?` in front):
   `utm_source=google&utm_medium=cpc&utm_campaign={campaignid}`
3. Click **Save**.

Google shows the campaign as a number (its id), not its name. A campaign
can also have its own Final URL suffix (Campaigns → Settings → pencil in
the **Tracking template** column), which may replace the account one for
that campaign: leave it empty, or paste the same text there too.

**TikTok Ads Manager** (per ad):

1. Open the ad (new, or **Edit** an existing one) and go to the
   **Destination** part, where the website URL is.
2. Under **URL**, click **Build URL parameters**.
3. Fill in the UTM fields:

   | Field | Value |
   |---|---|
   | Source (`utm_source`) | `tiktok` |
   | Medium (`utm_medium`) | `paid` |
   | Campaign (`utm_campaign`) | `__CAMPAIGN_NAME__` |

   or, where you can type the whole text, paste:
   `utm_source=tiktok&utm_medium=paid&utm_campaign=__CAMPAIGN_NAME__`
4. Save or publish the ad.

TikTok can also add UTM tags by itself; if you use that, check (below) that
the link really shows `utm_medium=paid`, otherwise type the values above.

**Meta Ads Manager** (Facebook and Instagram, per ad):

1. Open the ad (new, or **Edit** an existing one) and scroll to
   **Tracking**.
2. In the **URL parameters** field, paste:
   `utm_source=facebook&utm_medium=paid&utm_campaign={{campaign.name}}`
3. Click **Publish**.

Meta may already add `utm_source=facebook&utm_medium=paid` to Shopify
stores by itself; pasting the text anyway does no harm.

**Check that it works** (do this once per platform):

1. Open your own ad (for example from the ad preview) and click its link.
2. Look at the address bar of the page that opens. It should contain your
   tags, for example
   `yourshop.com/products/mug?utm_source=google&utm_medium=cpc&utm_campaign=123456789`.
3. No `utm_` in the address? The tag is missing or in the wrong field; go
   back to the steps above.

Clicking your own ad can cost a few cents of ad money; one click is enough.
If you use other words (for example `utm_medium=social`), tell us: orders
are only counted for an ad channel when the medium says it was paid
(`paid`, `cpc`, `ppc`, `cpm`, `ad` or `ads`).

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
