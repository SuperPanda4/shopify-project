"""Offline tests for scripts/seed_mock_data.py: the fake visits (pick_visit)
and the "same data on every run" rule (fake_orders, fake_ad_spend).

pick_visit() fakes "where did the buyer come from" for each seed order: the
raw visit values (Shopify source label, utm_source, utm_medium, utm_campaign)
and attribution_ready. view_channel_summary later turns those into a channel.
These tests guard the SHAPE of what the seed writes, so a later edit can't
quietly produce rows that real Shopify data never has, e.g. UTM tags on an
order that has "no visit data".

What is NOT tested here: the channel each visit lands in. That rule lives in
SQL (sql/repeatable/R__view_channel_summary.sql) and is tested against
Postgres in tests/test_metric_views.py.

fake_orders() / fake_ad_spend() build every seed row from generators seeded
by (shop, day), so the daily seed run UPDATES the same rows instead of adding
new ones. The tests below check that: same day -> same rows, a later run
only adds what time has since revealed, no rows from the future, no
duplicate ids in one batch.

No network, no database. Importing the seed script only reads .env (if any);
it connects nowhere until setup_and_seed_database() runs.
Run:  python -m pytest tests -v
"""
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

# scripts/ is not a package: put it on the path, as tests/test_migrate.py does.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from seed_mock_data import (  # noqa: E402
    GOOGLE_CAMPAIGN_ID,
    SEED_DAYS,
    fake_ad_spend,
    fake_orders,
    fake_products,
    pick_visit,
    tiktok_campaign_name,
)

# Enough draws that every kind (the rarest has weight 3 of 100) shows up.
DRAWS = 2000


def draw(merchant_id):
    """DRAWS visits for one merchant, from a generator of its own with a
    fixed seed: a failure can be reproduced, and the global `random` that
    other tests use is never touched."""
    rng = random.Random(merchant_id)
    return [pick_visit(merchant_id, "Test Shop", rng) for _ in range(DRAWS)]


@pytest.mark.parametrize("merchant_id", [1001, 1002])
def test_every_visit_has_a_valid_shape(merchant_id):
    for source, utm_source, utm_medium, utm_campaign, ready in draw(merchant_id):
        # attribution_ready is Shopify's ready flag: TRUE, FALSE or NULL.
        assert ready in (True, False, None)
        if ready is not True:
            # NULL = the order has no visit data; FALSE = Shopify hasn't
            # finished it. Either way there are no visit values yet.
            assert (source, utm_source, utm_medium, utm_campaign) == (None, None, None, None)
        else:
            # A finished visit always has Shopify's own source label.
            assert source is not None
        # A tagged link always has source AND medium: half a tag would be a
        # typo case the seed does not mean to cover.
        assert (utm_source is None) == (utm_medium is None)


@pytest.mark.parametrize("merchant_id", [1001, 1002])
def test_every_kind_shows_up(merchant_id):
    """Each visit kind is drawn at least once, so the seed really covers
    every channel rule (tagged ads, unpaid visits, untagged ad, no data)."""
    # Shopify's source label is part of the key: without it the three
    # untagged "Other" kinds would all look the same.
    seen = {(source, utm_source, utm_medium, ready)
            for source, utm_source, utm_medium, _, ready in draw(merchant_id)}
    expected = {
        ("Google", "google", "cpc", True),        # Google ad
        ("Facebook", "facebook", "paid", True),   # Meta ad
        ("Klaviyo", "klaviyo", "email", True),    # email -> Other
        ("Google", None, None, True),             # unpaid search -> Other
        ("direct", None, None, True),             # typed address -> Other
        ("Facebook", None, None, True),           # ad without UTM tags -> Other
        (None, None, None, None),                 # no visit data -> Unknown
        (None, None, None, False),                # not ready yet -> Unknown
    }
    assert expected <= seen


def test_tiktok_only_for_the_merchant_with_a_tiktok_account():
    # Only 1002 runs TikTok ads in the seed (its CAD ad account).
    assert any(v[1] == "tiktok" for v in draw(1002))
    assert not any(v[1] == "tiktok" for v in draw(1001))


def test_google_orders_carry_the_seeded_campaign_id():
    # utm_campaign of a Google order is the campaign id of the seeded Google
    # Ads spend rows, as the Google tracking template sends ({campaignid}).
    google = [v for v in draw(1001) if v[1] == "google"]
    assert google
    assert all(v[3] == GOOGLE_CAMPAIGN_ID for v in google)


# ------------------------------------------------- same data on every run
NY = ZoneInfo("America/New_York")
# A fixed "now" (UTC) so the tests never depend on the real clock.
NOW = datetime(2026, 12, 12, 7, 0, tzinfo=timezone.utc)


def orders_at(now, merchant_id=1001):
    products = fake_products(merchant_id, "Test Shop")
    return fake_orders(merchant_id, "Test Shop", NY, now, products)


def test_same_inputs_give_the_same_rows():
    # The core of the idempotent seed: two runs at the same moment write
    # exactly the same rows, so the upserts change nothing.
    assert orders_at(NOW) == orders_at(NOW)
    assert fake_ad_spend(1002, "Test Shop", "USD", NY, NOW) == fake_ad_spend(1002, "Test Shop", "USD", NY, NOW)


# Later the same day, and the next day (as the nightly job does): the shop
# day changes, so anything keyed to "days back from today" would show up.
LATER = [timedelta(hours=6), timedelta(days=1)]


@pytest.mark.parametrize("later", LATER)
def test_a_later_run_keeps_earlier_orders_unchanged(later):
    # Every order the first run wrote is written again with the same id and
    # amounts, except what time is allowed to change (a refund that has now
    # happened turns 'paid' into a refund status). New orders may appear;
    # the only ones that may disappear are from the oldest day, which
    # dropped out of the SEED_DAYS window.
    _, first, _, _ = orders_at(NOW)
    _, again_all, _, _ = orders_at(NOW + later)
    again_by_id = {row[0]: row for row in again_all}
    oldest_kept = min(row[4] for row in again_all)
    for row in first:
        if row[0] not in again_by_id:
            assert row[4] < oldest_kept   # dropped out of the window
            continue
        again = again_by_id[row[0]]
        assert again[:5] == row[:5]       # id, shop, customer, time, date
        assert again[6:] == row[6:]       # amounts, visit data
        assert row[5] == again[5] or row[5] == "paid"


@pytest.mark.parametrize("later", LATER)
def test_a_later_run_keeps_earlier_ad_spend_unchanged(later):
    # Same for ad spend, compared by spend_id on the dates both runs cover.
    # Also guards the TikTok days: they are fixed calendar days, so a later
    # run neither moves them nor adds TikTok rows to other days.
    first = {r[0]: r for r in fake_ad_spend(1002, "Test Shop", "USD", NY, NOW)}
    again = {r[0]: r for r in fake_ad_spend(1002, "Test Shop", "USD", NY, NOW + later)}
    shared_dates = {r[2] for r in first.values()} & {r[2] for r in again.values()}
    in_first = {k for k, r in first.items() if r[2] in shared_dates}
    in_again = {k for k, r in again.items() if r[2] in shared_dates}
    assert in_first == in_again
    assert all(first[k] == again[k] for k in in_first)


@pytest.mark.parametrize("merchant_id", [1001, 1002])
def test_nothing_from_the_future_and_no_duplicate_ids(merchant_id):
    customers, orders, refunds, items = orders_at(NOW, merchant_id)
    assert orders
    assert all(o[3] <= NOW for o in orders)
    assert all(r[3] <= NOW for r in refunds)
    # A duplicate key inside one INSERT ... ON CONFLICT DO UPDATE is an error.
    for rows in (customers, orders, refunds, items):
        ids = [r[0] for r in rows]
        assert len(ids) == len(set(ids))
    # Every refund and line item belongs to an order of the batch.
    order_ids = {o[0] for o in orders}
    assert {r[2] for r in refunds} <= order_ids
    assert {i[2] for i in items} <= order_ids
    # A refunded order has its refund row; a 'paid' one has none.
    refunded = {o[0] for o in orders if o[5] != "paid"}
    assert refunded == {r[2] for r in refunds}


def test_orders_cover_the_seed_window():
    _, orders, _, _ = orders_at(NOW)
    days = {o[4] for o in orders}
    today = NOW.astimezone(NY).date()
    assert min(days) == today - timedelta(days=SEED_DAYS - 1)
    assert max(days) <= today


def test_ad_spend_ids_follow_the_etl_format():
    # <merchant>_<channel>_<date>_<campaign>, as etl/ad_spend.py builds it.
    rows = fake_ad_spend(1002, "Test Shop", "USD", NY, NOW)
    for spend_id, merchant_id, spend_date, channel, campaign_id, *_ in rows:
        assert spend_id == f"{merchant_id}_{channel}_{spend_date}_{campaign_id}"
        assert len(spend_id) <= 64        # fact_ad_spend_daily.spend_id VARCHAR(64)
    assert {r[3] for r in rows} == {"Meta", "Google", "TikTok"}
    assert {r[7] for r in rows if r[3] == "TikTok"} == {"CAD"}


def test_tiktok_orders_name_the_seeded_tiktok_campaign():
    # Orders from TikTok links carry the campaign name of the TikTok spend
    # rows (TikTok sends __CAMPAIGN_NAME__), so the two always match.
    _, orders, _, _ = orders_at(NOW, 1002)
    campaigns = {o[21] for o in orders if o[19] == "tiktok"}   # last_visit_utm_*
    spend_names = {r[5] for r in fake_ad_spend(1002, "Test Shop", "USD", NY, NOW) if r[3] == "TikTok"}
    assert campaigns == spend_names == {tiktok_campaign_name("Test Shop")}


def test_order_totals_equal_their_line_items():
    # gross_sales and cogs_total are the sums of the order's line items, so
    # order-level and product-level views agree on the test DB.
    products = {p[0]: p for p in fake_products(1001, "Test Shop")}
    _, orders, _, items = orders_at(NOW)
    gross, cogs = {}, {}
    for line_id, _, order_id, variant_id, quantity, unit_price, unit_cogs, _, line_total in items:
        assert line_total == round(unit_price * quantity, 2)
        assert (unit_price, unit_cogs) == products[variant_id][5:7]
        gross[order_id] = gross.get(order_id, 0) + unit_price * quantity
        cogs[order_id] = cogs.get(order_id, 0) + unit_cogs * quantity
    for o in orders:
        assert o[6] == round(gross[o[0]], 2)    # gross_sales
        assert o[11] == round(cogs[o[0]], 2)    # cogs_total
