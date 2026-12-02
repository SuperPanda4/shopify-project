"""Tests for the decision logic of scripts/compare_with_shopify.py.

The script labels every number OK / EXPLAINED (unpaid) / DIFF, and its exit
code (1 on any DIFF) is what a nightly job will alert on. A mistake here
would either hide a real problem (a silent alarm) or raise false alarms.

These tests feed made-up numbers whose right answer we already know. They
need no database and no Shopify: only the pure functions are called
(verdict, compare, parse_report).

Run:  python -m pytest tests -v
"""
import importlib.util
from decimal import Decimal
from pathlib import Path

import pytest

# scripts/ is not a package: load the script file as a module by its path.
_PATH = Path(__file__).resolve().parent.parent / "scripts" / "compare_with_shopify.py"
_spec = importlib.util.spec_from_file_location("compare_with_shopify", _PATH)
cmp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cmp)

D = Decimal


def _shop(orders=0, gross="0", discounts="0", returns="0", net="0"):
    """One day as shopify_report returns it (discounts/returns already positive)."""
    return {"orders": orders, "gross": D(gross), "discounts": D(discounts),
            "returns": D(returns), "net": D(net)}


def _ours(orders=0, gross="0", discounts="0", returns="0", net="0",
          unpaid_orders=0, unpaid_gross="0", unpaid_discounts="0"):
    """One day as our_report returns it, with the unpaid orders of that day."""
    return {"orders": orders, "gross": D(gross), "discounts": D(discounts),
            "returns": D(returns), "net": D(net), "unpaid_orders": unpaid_orders,
            "unpaid_gross": D(unpaid_gross), "unpaid_discounts": D(unpaid_discounts)}


# --- verdict: one number ------------------------------------------------------

def test_same_value_is_ok():
    assert cmp.verdict(D("100.00"), D("100.00"), D("0")) == "OK"


def test_difference_equal_to_unpaid_orders_is_explained():
    """Shopify 1,025 higher, and we have a 1,025 unpaid order that day."""
    assert cmp.verdict(D("5764.70"), D("4739.70"), D("1025.00")) == "EXPLAINED (unpaid)"


def test_difference_without_unpaid_orders_is_diff():
    """No unpaid orders: a gap can never be excused (no silent alarm)."""
    assert cmp.verdict(D("100.00"), D("90.00"), D("0")) == "DIFF"


def test_difference_not_matching_unpaid_amount_is_diff():
    """There is an unpaid order, but it does not explain THIS gap."""
    assert cmp.verdict(D("200.00"), D("100.00"), D("50.00")) == "DIFF"


def test_refund_lag_is_diff():
    """Shopify's report still shows no refund (it lags): the alarm must ring."""
    assert cmp.verdict(D("0"), D("1579.90"), 0) == "DIFF"


# --- compare: a whole day -----------------------------------------------------

def test_day_with_only_an_unpaid_order_difference_has_no_diff(capsys):
    """The real 29 Nov dev store day: orders, gross and net are explained by
    Leo's unpaid 1,025 order; discounts and refunds are equal."""
    shop = {"2026-11-29": _shop(6, "5764.70", "72.99", "1579.90", "4111.81")}
    ours = {"2026-11-29": _ours(5, "4739.70", "72.99", "1579.90", "3086.81",
                                unpaid_orders=1, unpaid_gross="1025.00")}
    assert cmp.compare(shop, ours) == 0
    out = capsys.readouterr().out
    assert out.count("EXPLAINED (unpaid)") == 3        # orders, gross, net
    assert "DIFF" not in out


def test_refunds_missing_in_shopify_report_give_diffs():
    """Refunds not yet in Shopify's report: returns AND net sales differ."""
    shop = {"2026-11-29": _shop(5, "4739.70", "72.99", "0", "4666.71")}
    ours = {"2026-11-29": _ours(5, "4739.70", "72.99", "1579.90", "3086.81")}
    assert cmp.compare(shop, ours) == 2


def test_day_only_in_shopify_is_compared_not_skipped():
    """Shopify has sales on a day we have nothing for (e.g. not synced)."""
    shop = {"2026-11-30": _shop(1, "50.00", net="50.00")}
    assert cmp.compare(shop, {}) == 3                  # orders, gross, net


def test_day_only_on_our_side_is_compared_not_skipped():
    ours = {"2026-11-30": _ours(1, "50.00", net="50.00")}
    assert cmp.compare({}, ours) == 3


def test_matching_days_give_no_diff():
    shop = {"2026-11-23": _shop(1, "2629.95", net="2629.95")}
    ours = {"2026-11-23": _ours(1, "2629.95", net="2629.95")}
    assert cmp.compare(shop, ours) == 0


# --- parse_report: Shopify's answer -----------------------------------------

COLUMNS = [{"name": n} for n in
           ("day", "orders", "gross_sales", "discounts", "returns", "net_sales")]


def test_negative_discounts_and_returns_become_positive():
    """Shopify sends -72.99 / -1579.9; we compare positive amounts."""
    table = {"columns": COLUMNS, "rows": [
        {"day": "2026-11-29", "orders": "6", "gross_sales": "5764.7",
         "discounts": "-72.99", "returns": "-1579.9", "net_sales": "4111.81"}]}
    day = cmp.parse_report(table)["2026-11-29"]
    assert day["discounts"] == D("72.99")
    assert day["returns"] == D("1579.9")
    assert day["orders"] == 6 and day["net"] == D("4111.81")


def test_rows_as_positional_lists_are_read_by_column_name():
    """Should an API version send rows as lists, match them to `columns`."""
    table = {"columns": COLUMNS,
             "rows": [["2026-11-23", "1", "2629.95", "0", "0", "2629.95"]]}
    assert cmp.parse_report(table)["2026-11-23"]["gross"] == D("2629.95")


def test_missing_column_gives_a_clear_error():
    table = {"columns": COLUMNS[:3], "rows": [{"day": "2026-11-23", "orders": "1"}]}
    with pytest.raises(RuntimeError, match="no column"):
        cmp.parse_report(table)


def test_empty_report_is_empty():
    assert cmp.parse_report({}) == {}
