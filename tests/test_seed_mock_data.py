"""Offline tests for pick_visit() in scripts/seed_mock_data.py.

pick_visit() fakes "where did the buyer come from" for each seed order: the
raw visit values (Shopify source label, utm_source, utm_medium, utm_campaign)
and attribution_ready. view_channel_summary later turns those into a channel.
These tests guard the SHAPE of what the seed writes, so a later edit can't
quietly produce rows that real Shopify data never has, e.g. UTM tags on an
order that has "no visit data".

What is NOT tested here: the channel each visit lands in. That rule lives in
SQL (sql/repeatable/R__view_channel_summary.sql) and is tested against
Postgres in tests/test_metric_views.py.

No network, no database. Importing the seed script only reads .env (if any)
and creates a Faker; it connects nowhere until setup_and_seed_database() runs.
Run:  python -m pytest tests -v
"""
import random
import sys
from pathlib import Path

import pytest

# scripts/ is not a package: put it on the path, as tests/test_migrate.py does.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from seed_mock_data import GOOGLE_CAMPAIGN_ID, pick_visit  # noqa: E402

# Enough draws that every kind (the rarest has weight 3 of 100) shows up.
DRAWS = 2000


def draw(merchant_id):
    """DRAWS visits for one merchant, from a fixed random seed so a failure
    can be reproduced (the seed script itself uses the global `random`).
    The generator's state is put back afterwards, so tests that run later
    don't inherit a fixed "random" stream."""
    state = random.getstate()
    try:
        random.seed(merchant_id)
        return [pick_visit(merchant_id, "Test Shop") for _ in range(DRAWS)]
    finally:
        random.setstate(state)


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
