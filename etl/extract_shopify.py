"""Shopify GraphQL Admin API orders -> dim_customers, fact_orders, fact_refunds.

How the data arrives (GraphQL):
  Every request goes to ONE address, /admin/api/<version>/graphql.json, as a
  POST whose body is a query ("the shopping list": exactly the fields we
  want) plus variables (e.g. which page). The store is chosen by the domain
  in that address and the access token in the headers, so one request always
  reads ONE store. Shopify answers with JSON shaped like the query.

Per page, in one transaction: the orders' customers, then the orders, then
their refunds (each step's rows are referenced by the next step's FKs).

Run:  python -m etl.extract_shopify
"""
import os
import time
import psycopg2
import requests
from decimal import ROUND_HALF_UP, Decimal
from psycopg2.extras import execute_values
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Shared helpers: DB connection from DATABASE_URL, tenant id from MERCHANT_ID.
from etl.db import get_db_connection, get_merchant_id

SHOPIFY_DOMAIN = os.getenv("SHOPIFY_STORE_DOMAIN")
# Shopify supports each version ~12 months; update it every few months.
API_VERSION = os.getenv("SHOPIFY_API_VERSION", "2026-10")
GRAPHQL_URL = f"https://{SHOPIFY_DOMAIN}/admin/api/{API_VERSION}/graphql.json"


# --- Access token -------------------------------------------------------------
# Every request carries an access token (X-Shopify-Access-Token). Two ways to
# get one, picked by what is set in the environment:
#   1. SHOPIFY_CLIENT_ID + SHOPIFY_CLIENT_SECRET (the Dev Dashboard app's
#      credentials): the "client credentials" grant. We POST them to the
#      store and get a token valid for 24 hours (expires_in 86399). It works
#      for apps used only by stores in the app's own organization, e.g. our
#      dev store. No refresh token: asking again gives a new one.
#      https://shopify.dev/docs/apps/build/dev-dashboard/get-api-access-tokens
#   2. SHOPIFY_ADMIN_ACCESS_TOKEN: a fixed token (older custom apps). Used
#      instead of 1 when it is set and not empty.
# Neither the secret nor any token is ever printed or logged.
# Public apps installed by other merchants get their token through the
# install flow instead (docs/todo.md "Launch: app install, store tokens").
STATIC_ACCESS_TOKEN = os.getenv("SHOPIFY_ADMIN_ACCESS_TOKEN") or None
CLIENT_ID = os.getenv("SHOPIFY_CLIENT_ID")
CLIENT_SECRET = os.getenv("SHOPIFY_CLIENT_SECRET")
TOKEN_URL = f"https://{SHOPIFY_DOMAIN}/admin/oauth/access_token"
# Ask for a new token this long BEFORE the old one expires, so a token never
# runs out in the middle of a sync (a page takes seconds, a run minutes).
TOKEN_REFRESH_MARGIN_SECONDS = 600
# What the sync needs. The token carries whatever the store GRANTED to the
# app (Shopify ignores a "scope" sent in the request), so we check the
# granted list in the answer and warn early instead of failing on page 1.
REQUIRED_SCOPES = ("read_orders", "read_customers")
# The cached token: {"token": str or None, "renew_at": time.monotonic() value}.
_token_cache = {"token": None, "renew_at": 0.0}


def access_token() -> str:
    """The token for the next request: the fixed one if set, otherwise a
    cached client-credentials token, fetched again shortly before it expires.

    Example: fetched at 09:00 with expires_in 86399 -> reused until about
    08:50 the next day (24 h minus TOKEN_REFRESH_MARGIN_SECONDS), then a new
    one is fetched."""
    if STATIC_ACCESS_TOKEN:
        return STATIC_ACCESS_TOKEN
    if _token_cache["token"] and time.monotonic() < _token_cache["renew_at"]:
        return _token_cache["token"]
    if not (SHOPIFY_DOMAIN and CLIENT_ID and CLIENT_SECRET):
        raise ValueError(
            "Set SHOPIFY_STORE_DOMAIN, SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET "
            "(or SHOPIFY_ADMIN_ACCESS_TOKEN) in .env; see README 'Environment Variables'."
        )
    # Form-encoded, as Shopify's docs show. No "scope" field on purpose.
    form = {
        "grant_type": "client_credentials",
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
    }
    # Same retry rule as graphql_request: a temporary problem (429 / 5xx /
    # network error / timeout) is retried with the same waits, up to
    # MAX_ATTEMPTS tries. Without this, one 503 at the start of a run or at
    # the daily renewal would stop the whole sync. Other answers (400/401
    # wrong id/secret, 404 wrong domain) are not retried: trying again
    # cannot fix them.
    for attempt in range(MAX_ATTEMPTS):
        last_attempt = attempt == MAX_ATTEMPTS - 1
        try:
            response = requests.post(TOKEN_URL, data=form, timeout=60)
        except (requests.ConnectionError, requests.Timeout) as exc:
            if last_attempt:
                raise
            problem, wait = type(exc).__name__, _retry_wait(attempt)
        else:
            if response.status_code in RETRY_HTTP_STATUSES and not last_attempt:
                problem, wait = f"HTTP {response.status_code}", _retry_wait(attempt, response)
            else:
                break
        print(f"[shopify] token request to {SHOPIFY_DOMAIN}: {problem}, retrying in "
              f"{wait:.1f}s (attempt {attempt + 2}/{MAX_ATTEMPTS})")
        time.sleep(wait)
    if response.status_code != 200:
        # Status only: the body is not needed to act, and nothing secret is
        # echoed. 400/401 usually = wrong id/secret, or the app is not
        # installed on this store; 404 = wrong SHOPIFY_STORE_DOMAIN.
        raise RuntimeError(
            f"[shopify] token request to {SHOPIFY_DOMAIN} failed: HTTP {response.status_code}. "
            "Check SHOPIFY_CLIENT_ID / SHOPIFY_CLIENT_SECRET, SHOPIFY_STORE_DOMAIN, and that "
            "the app is installed on this store."
        )
    # A 200 answer we cannot use gets a clear error naming the store (never
    # the body, which would contain the token).
    try:
        body = response.json()
        token = body["access_token"]
    except (ValueError, KeyError, TypeError):
        raise RuntimeError(f"[shopify] token answer from {SHOPIFY_DOMAIN} is not usable "
                           "(not JSON, or no access_token).") from None
    # Without a real lifetime the cache would expire at once and a new token
    # would be fetched before EVERY request. Stop instead of doing that silently.
    try:
        expires_in = float(body.get("expires_in") or 0)
    except (TypeError, ValueError):
        expires_in = 0.0
    if expires_in <= TOKEN_REFRESH_MARGIN_SECONDS:
        raise RuntimeError(f"[shopify] token answer from {SHOPIFY_DOMAIN} has no usable "
                           f"expires_in (got {body.get('expires_in')!r}).")
    granted = {s.strip() for s in (body.get("scope") or "").split(",") if s.strip()}
    missing = [s for s in REQUIRED_SCOPES if s not in granted]
    if missing:
        print(f"[shopify] WARNING the store granted this app {sorted(granted)}; missing "
              f"{missing}. Add them to the app version and approve them on the store.")
    _token_cache["token"] = token
    _token_cache["renew_at"] = time.monotonic() + expires_in - TOKEN_REFRESH_MARGIN_SECONDS
    return _token_cache["token"]


def _headers() -> dict:
    """Request headers with the current access token."""
    return {"X-Shopify-Access-Token": access_token(), "Content-Type": "application/json"}


CENT = Decimal("0.01")
# Estimated payment fee per order: 2.9% of the total + 0.30 (standard
# Stripe / Shopify Payments card rate). Decimal so the cents are exact.
GATEWAY_FEE_RATE = Decimal("0.029")
GATEWAY_FEE_FIXED = Decimal("0.30")


# --- Page sizes and query cost ---------------------------------------------
# Shopify limits us in "points", not in number of requests. Before running a
# query it reserves points based on the page sizes we ask for (not on the
# data); one query may reserve at most 1,000. Afterwards it keeps only what
# the query really used and gives the rest back. A standard store's budget
# refills 100 points per second.
# Shopify's rules: https://shopify.dev/docs/apps/build/apis/graphql-admin/rate-limits
# Careful: a list inside a list (line items inside each order) costs far
# less than "orders per page x line items per order". Do not size pages
# with that sum; use the measured table below.
# Measured on the dev store (2026-12-19), not guessed, with
# LINE_ITEMS_PER_ORDER = 20 and MAX_REFUNDS_PER_ORDER = 10. Before running a
# query, Shopify "reserves" points based only on the sizes we ask for (how
# many orders per page, how many line items per order), not on what the
# orders really contain. So the reserved amount is the same for a page of 3
# small orders as for a page full of big ones. It also grows much more
# slowly than the page size:
#   orders per page   8 -> 62 points reserved
#                    50 -> 107
#                   100 -> 137
#                   250 -> 167 (250 is the most Shopify allows per page)
# (Our old hand estimate said ~715 for 8 orders: about 11x too high.)
# What a page REALLY uses depends on the orders (e.g. 45 for 8 small ones)
# and comes out of the refilling budget, not the 1,000 cap per query.
# Why 100 and not 250: 100 orders already means 12x fewer requests than 8
# (a store with 50,000 orders: ~500 requests instead of ~6,250), and a
# smaller page keeps each save to the database small, so a failure in the
# middle loses less work.
# If a page ever reserves more than 1,000, Shopify rejects EVERY page (not
# retried). When you add a field or change a size here, run the sync once
# and read the printed "query cost X (asked Y)" line: Y must stay well
# under 1,000.
ORDERS_PER_PAGE = 100
LINE_ITEMS_PER_ORDER = 20
# Refunds are a plain list (no "next page"). Each page asks for up to this
# many per order (cheap, and almost every order has 0 to 2). An order that
# fills all of them may have more, so refund_records asks again for that ONE
# order with room for ALL_REFUNDS_PER_ORDER (query 4). Raising this number
# instead would make every page dearer for a case almost no order hits.
MAX_REFUNDS_PER_ORDER = 10
ALL_REFUNDS_PER_ORDER = 250

# Query 1: one page of orders changed since a moment, with everything a row
# needs. Line items come only partly (first LINE_ITEMS_PER_ORDER); query 2
# fetches the rest of a big order. Refund amounts come from query 3.
# Field mapping from the old REST payload:
#   id                          -> legacyResourceId (same number; `id` is the
#                                  "gid://shopify/Order/123" form used by query 2)
#   created_at                  -> createdAt
#   financial_status ("paid")   -> displayFinancialStatus ("PAID"), lowercased
#   total_line_items_price      -> sum of lineItems.originalTotalSet
#   total_discounts             -> totalDiscountsSet
#   total_tax                   -> totalTaxSet
#   total_shipping_price_set    -> totalShippingPriceSet
#   total_price                 -> totalPriceSet
#   customer (null for guests)  -> customer (null for guests)
#   default_address.country_code-> defaultAddress.countryCodeV2
#   refunds[]                   -> refunds (amounts via query 3)
#   test                        -> test: TRUE for test orders (test card /
#                                  Bogus Gateway, payment test mode). Skipped,
#                                  see TEST ORDERS below.
#   (new, no REST field)        -> customerJourneySummary: first / last visit
#                                  before the order (source, UTM tags, landing
#                                  page). Needs read_orders, already granted.
# Every ...Set field holds shopMoney (shop currency) and presentmentMoney (the
# buyer's currency). We always read shopMoney, as REST's plain fields did.
ORDERS_QUERY = """
query OrdersChangedSince($first: Int!, $after: String, $query: String!, $lineItemsFirst: Int!,
                         $sortKey: OrderSortKeys = UPDATED_AT) {
  orders(first: $first, after: $after, query: $query, sortKey: $sortKey) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      legacyResourceId
      createdAt
      test
      displayFinancialStatus
      totalDiscountsSet { shopMoney { amount } }
      totalTaxSet { shopMoney { amount } }
      totalShippingPriceSet { shopMoney { amount } }
      totalPriceSet { shopMoney { amount } }
      customer { legacyResourceId createdAt defaultAddress { countryCodeV2 } }
      lineItems(first: $lineItemsFirst) {
        pageInfo { hasNextPage endCursor }
        nodes { originalTotalSet { shopMoney { amount } } }
      }
      refunds(first: %d) { id legacyResourceId createdAt note }
      customerJourneySummary {
        ready
        firstVisit { source landingPage utmParameters { source medium campaign } }
        lastVisit { source landingPage utmParameters { source medium campaign } }
      }
    }
  }
}
""" % MAX_REFUNDS_PER_ORDER

# Query 2: the remaining line items of ONE order, 100 at a time.
ORDER_LINE_ITEMS_QUERY = """
query OrderLineItems($id: ID!, $after: String) {
  order(id: $id) {
    lineItems(first: 100, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { originalTotalSet { shopMoney { amount } } }
    }
  }
}
"""

# Query 3: the refunded line items of ONE refund, 100 at a time, plus its
# order adjustments (money refunded without an item, see refund_records).
# Adjustments are a plain list, read from the first answer only; a refund
# with more than REFUND_ADJUSTMENTS of them gets a warning (never seen).
REFUND_ADJUSTMENTS = 20
REFUND_LINE_ITEMS_QUERY = """
query RefundLineItems($id: ID!, $after: String) {
  refund(id: $id) {
    refundLineItems(first: 100, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { subtotalSet { shopMoney { amount } } }
    }
    orderAdjustments(first: %d) { nodes { reason amountSet { shopMoney { amount } } } }
  }
}
""" % REFUND_ADJUSTMENTS

# Order adjustment reasons that count as refunded merchandise money.
# REFUND_DISCREPANCY = the merchant typed a refund amount instead of (or as
# well as) picking items. Shopify sends it as the NEGATIVE of the extra money
# refunded: a 749.95 refund with no item -> amount -749.95. Shopify's own
# sales report counts it under Returns, and so do we. Shipping refunds
# (SHIPPING_REFUND) stay out: Shopify reports them under shipping.
REFUND_MONEY_REASONS = ("REFUND_DISCREPANCY",)


# Query 4: ALL refunds of ONE order, used only when query 1 came back with a
# full refunds list (MAX_REFUNDS_PER_ORDER), so refunds after the 10th are not
# lost. ~250 points, and it runs almost never.
ORDER_REFUNDS_QUERY = """
query OrderRefunds($id: ID!) {
  order(id: $id) {
    refunds(first: %d) { id legacyResourceId createdAt note }
  }
}
""" % ALL_REFUNDS_PER_ORDER


def to_money(value) -> Decimal:
    """Shopify sends money as strings ("25.00"); missing or null means 0.

    Decimal(str(...)) keeps the exact cents. float("25.10") would not.
    """
    if value in (None, ""):
        return Decimal("0.00")
    return Decimal(str(value))


def money(money_bag) -> Decimal:
    """Shop-currency amount of a GraphQL MoneyBag, e.g.
    {"shopMoney": {"amount": "25.00"}} -> Decimal("25.00"). A null bag is 0."""
    return to_money(((money_bag or {}).get("shopMoney") or {}).get("amount"))


# --- Retries and rate limits -----------------------------------------------
# Three kinds of "try again later":
#   * HTTP 429 / 5xx: Shopify is busy or had a temporary problem. A
#     Retry-After header may say how many seconds to wait.
#   * Connection error / timeout: the network hiccuped.
#   * GraphQL "THROTTLED": HTTP says 200 OK, but the body carries
#     errors[].extensions.code == "THROTTLED" because our points bucket is
#     empty. The body also says how many points we have and how fast they
#     refill, so we wait exactly long enough.
# Anything else (401 bad token, a GraphQL error in our query) will not fix
# itself, so it fails at once.
MAX_ATTEMPTS = 5
RETRY_HTTP_STATUSES = {429, 500, 502, 503, 504}
MAX_RETRY_WAIT_SECONDS = 60   # never trust a huge wait blindly


class ShopifyGraphQLError(RuntimeError):
    """Shopify answered, but with errors (other than throttling) in the body."""


def _retry_wait(attempt: int, response=None) -> float:
    """Seconds to wait before the next try after an HTTP/network problem.

    Uses Shopify's Retry-After when it is a number (Shopify sends e.g. "2.0",
    so float, not isdigit), capped at MAX_RETRY_WAIT_SECONDS. Otherwise waits
    1, 2, 4, 8 s for attempts 0..3 (each failure doubles the wait).
    """
    retry_after = response.headers.get("Retry-After") if response is not None else None
    try:
        return min(float(retry_after), MAX_RETRY_WAIT_SECONDS)
    except (TypeError, ValueError):
        return float(2 ** attempt)


def _throttle_wait(body: dict, attempt: int) -> float:
    """Seconds to wait after a THROTTLED answer.

    Example: the query needs 700 points, 100 are left, 100 refill per second
    -> wait (700 - 100) / 100 = 6 s. Falls back to 1, 2, 4, 8 s if Shopify
    did not include the numbers.
    """
    cost = (body.get("extensions") or {}).get("cost") or {}
    status = cost.get("throttleStatus") or {}
    try:
        missing = float(cost["requestedQueryCost"]) - float(status["currentlyAvailable"])
        wait = max(missing, 0) / float(status["restoreRate"])
        return min(max(wait, 1.0), MAX_RETRY_WAIT_SECONDS)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return float(2 ** attempt)


# --- Pacing: wait BEFORE a request that would not fit ----------------------
# Shopify: "regulate the rate of your requests". The sync mixes expensive
# requests (a page of 100 orders reserves ~137 points) with cheap ones (one
# refund's items, ~19 points), so we remember:
#   _bucket[merchant_id] = (points left, refill per second, bucket size, when)
#                          from the last answer of that store;
#   _asked_cost[query]   = what that kind of request asked for last time.
# Before each request: points now = points left + refill x seconds since,
# and wait only if THIS request asks for more than that.
_bucket: dict = {}
# Keyed by query text: valid while each query's page-size variables (first,
# lineItemsFirst) are constants. If page sizes ever change per call, key by
# query + sizes instead, or the remembered cost goes stale.
_asked_cost: dict = {}


def _remember_cost(body: dict, query: str, merchant_id: int) -> None:
    """Store the bucket state and this query's asked-for cost from an answer."""
    cost = (body.get("extensions") or {}).get("cost") or {}
    status = cost.get("throttleStatus") or {}
    try:
        _asked_cost[query] = float(cost["requestedQueryCost"])
        _bucket[merchant_id] = (float(status["currentlyAvailable"]),
                                float(status["restoreRate"]),
                                float(status.get("maximumAvailable") or "inf"),
                                time.monotonic())
    except (KeyError, TypeError, ValueError):
        pass  # numbers missing: keep what we knew, no pacing from this answer


def _pace_wait(query: str, merchant_id: int) -> float:
    """Seconds to wait before sending `query` so it fits in the bucket.

    Example: 50 points were left 0.5 s ago, 100 refill per second -> ~100
    now. The next orders page asks 137 -> wait (137 - 100) / 100 = 0.37 s.
    A refund query asking 19 -> fits, no wait. (137 and 19 are the real
    figures measured on the dev store, 2026-12-19.) First request of a kind, or
    nothing known about the store yet -> 0 (THROTTLED retry still covers it).
    """
    asked = _asked_cost.get(query)
    state = _bucket.get(merchant_id)
    if asked is None or state is None:
        return 0.0
    left, restore, maximum, at = state
    # A request bigger than the whole bucket can never fit: waiting would
    # only delay Shopify's error, so send it and let that error come back.
    if restore <= 0 or asked > maximum:
        return 0.0
    now_left = min(maximum, left + restore * (time.monotonic() - at))
    missing = asked - now_left
    if missing <= 0:
        return 0.0
    return min(missing / restore, MAX_RETRY_WAIT_SECONDS)


def _is_throttled(body: dict) -> bool:
    return any((err.get("extensions") or {}).get("code") == "THROTTLED"
               for err in body.get("errors") or [])


def graphql_request(query: str, variables: dict, merchant_id: int) -> dict:
    """POST one GraphQL query to the store, retrying temporary failures.
    Returns the response's "data" part.

    The order of steps matters:
      1. send the request;
      2. on 429 / 5xx / connection error / timeout / THROTTLED: wait and try
         again, up to MAX_ATTEMPTS in total;
      3. only then raise for a bad HTTP status, then for GraphQL errors.
         GraphQL reports most problems with HTTP 200 and an "errors" list,
         so checking the status alone would miss them.
    After the last attempt the error is raised, the current page is rolled
    back by the caller, and pages committed before it stay loaded.
    The access token travels in the headers (_headers) and is never printed.
    """
    # Slow down BEFORE the bucket runs dry, instead of waiting for Shopify
    # to refuse this request with THROTTLED.
    pause = _pace_wait(query, merchant_id)
    if pause > 0:
        print(f"[shopify] few points left for merchant {merchant_id}, "
              f"pausing {pause:.1f}s before the next request")
        time.sleep(pause)

    for attempt in range(MAX_ATTEMPTS):
        last_attempt = attempt == MAX_ATTEMPTS - 1
        response = None
        # Get the token OUTSIDE the try: access_token() already retries its own
        # temporary errors. Inside the try, its final network error would be
        # caught here and retried again (5 x 5 = 25 token requests).
        headers = _headers()
        try:
            response = requests.post(GRAPHQL_URL, headers=headers,
                                     json={"query": query, "variables": variables}, timeout=60)
        except (requests.ConnectionError, requests.Timeout) as exc:
            if last_attempt:
                raise
            problem, wait = type(exc).__name__, _retry_wait(attempt)
        else:
            if response.status_code in RETRY_HTTP_STATUSES and not last_attempt:
                problem, wait = f"HTTP {response.status_code}", _retry_wait(attempt, response)
            else:
                # Success, a non-temporary error, or retries used up:
                # raise_for_status() passes a 2xx and raises everything else.
                response.raise_for_status()
                body = response.json()
                if _is_throttled(body) and not last_attempt:
                    problem, wait = "THROTTLED", _throttle_wait(body, attempt)
                else:
                    if body.get("errors"):
                        # Only the messages: they describe our query, never data or the token.
                        messages = "; ".join(e.get("message", "?") for e in body["errors"])
                        raise ShopifyGraphQLError(f"Shopify GraphQL errors: {messages}")
                    cost = (body.get("extensions") or {}).get("cost") or {}
                    if "actualQueryCost" in cost:
                        print(f"[shopify] query cost {cost['actualQueryCost']} "
                              f"(asked {cost.get('requestedQueryCost')})")
                    # Remember the bucket and this query's cost for pacing.
                    _remember_cost(body, query, merchant_id)
                    return body["data"]

        print(f"[shopify] {problem} for merchant {merchant_id}, retrying in {wait:.0f}s "
              f"(attempt {attempt + 2}/{MAX_ATTEMPTS})")
        time.sleep(wait)
    raise AssertionError("unreachable")  # every path above returns or raises


# --- Store settings check -----------------------------------------------------
# dim_merchants keeps a copy of two store settings that label our numbers:
# the currency (what every amount is in) and the time zone (which day an
# order belongs to). A merchant can change both in Shopify (Settings ->
# General -> Store defaults), and our copy would silently go stale. So every
# run asks Shopify first (~1 query point) and compares:
#   - other store       -> STOP. SHOPIFY_STORE_DOMAIN (which store we read)
#                          and MERCHANT_ID (which label our rows get) are two
#                          separate settings. If they don't belong together
#                          (e.g. a copied .env), we would load store A's
#                          orders as merchant B's and overwrite B's time
#                          zone. The store's address must equal
#                          dim_merchants.myshopify_domain before anything is
#                          written.
#   - currency changed  -> STOP. Old rows are in the old currency, new rows
#                          would be in the new one, and nothing tells them
#                          apart; adding them up would be wrong. A person
#                          must decide what to do (docs/todo.md).
#   - time zone changed -> follow Shopify: update dim_merchants and warn.
#                          New orders and refunds get dates in the new
#                          zone. Orders and refunds already loaded keep
#                          their dates (order_date and refund_date are fixed
#                          once loaded), so days around the switch may be
#                          cut differently; the warning says so.
STORE_SETTINGS_QUERY = """
query StoreSettings {
  shop { myshopifyDomain currencyCode ianaTimezone }
}
"""


def compare_store_settings(merchant_id: int, stored_domain: str, stored_currency: str,
                           stored_timezone: str, shop: dict) -> str:
    """Decide what to do when our copy and Shopify's settings differ.

    Returns the time zone to use for this run (Shopify's). Raises
    RuntimeError if the store is not this merchant's, the currency differs,
    or Shopify sent no value.
    Example: stored ('a.myshopify.com', 'EUR', 'Europe/Athens'), Shopify
    ('a.myshopify.com', 'EUR', 'Europe/Berlin') -> returns 'Europe/Berlin';
    Shopify ('b.myshopify.com', ...) or (..., 'USD', ...) -> raises.
    """
    # Checked FIRST: if this is another merchant's store, nothing else about
    # the answer may be used. Shopify domains are lowercase; compare that way.
    shop_domain = (shop.get("myshopifyDomain") or "").lower()
    if shop_domain != (stored_domain or "").lower():
        raise RuntimeError(
            f"Merchant {merchant_id}: SHOPIFY_STORE_DOMAIN points at store "
            f"{shop_domain or '(none)'}, but dim_merchants says this merchant is "
            f"{stored_domain}. Not loading: check SHOPIFY_STORE_DOMAIN and MERCHANT_ID.")
    shop_currency = shop.get("currencyCode")
    shop_timezone = shop.get("ianaTimezone")
    if not shop_currency or not shop_timezone:
        raise RuntimeError(f"Merchant {merchant_id}: Shopify sent no currency or time zone; "
                           "not loading (amounts or dates could be mislabelled).")
    if shop_currency != stored_currency:
        raise RuntimeError(
            f"Merchant {merchant_id}: store currency changed from {stored_currency} to "
            f"{shop_currency} in Shopify. Not loading, because new orders would be mixed "
            f"with {stored_currency} orders. Decide how to handle it first (docs/todo.md).")
    # Check that Python knows the zone BEFORE it is saved to dim_merchants;
    # otherwise the bad name would be stored and fail later in local_date.
    try:
        ZoneInfo(shop_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise RuntimeError(f"Merchant {merchant_id}: Shopify's time zone {shop_timezone!r} "
                           "is unknown to Python; not loading.") from None
    return shop_timezone


def check_store_settings(cur, merchant_id: int) -> str:
    """Compare dim_merchants with Shopify's current settings; return the time zone.

    Asks Shopify (STORE_SETTINGS_QUERY) FIRST, then reads our copy (domain,
    currency, timezone) and applies compare_store_settings. That order matters: the
    SELECT opens a database transaction, and it must not stay open while we
    wait for Shopify (token fetch, retries), which can take a minute; the
    caller commits right after this returns. If only the time zone changed,
    it is updated in dim_merchants (the caller commits) and a warning is
    printed.
    """
    shop = graphql_request(STORE_SETTINGS_QUERY, {}, merchant_id).get("shop") or {}
    cur.execute("SELECT myshopify_domain, currency, timezone FROM dim_merchants"
                " WHERE merchant_id = %s", (merchant_id,))
    row = cur.fetchone()
    if not row or not all(row):
        raise ValueError(f"Merchant {merchant_id} not found in dim_merchants "
                         "(or has no domain/currency/timezone).")
    stored_domain, stored_currency, stored_timezone = row
    tz_name = compare_store_settings(merchant_id, stored_domain, stored_currency,
                                     stored_timezone, shop)
    if tz_name != stored_timezone:
        print(f"[shopify] WARNING merchant {merchant_id}: time zone changed from "
              f"{stored_timezone} to {tz_name} in Shopify. Updated dim_merchants; new "
              f"orders and refunds use {tz_name}; those already loaded keep their dates.")
        cur.execute("UPDATE dim_merchants SET timezone = %s WHERE merchant_id = %s",
                    (tz_name, merchant_id))
    return tz_name


def local_date(timestamp: str, tz_name: str) -> date:
    """Convert an ISO-8601 timestamp to its calendar date in `tz_name`.

    Example: "2026-01-31T23:30:00-05:00" is 2026-02-01 04:30 UTC.
      - shop in America/New_York -> 2026-01-31 (the merchant's day)
      - shop in Europe/Berlin    -> 2026-02-01
    Slicing the string (timestamp[:10]) only gives the right answer when the
    API happens to send shop-local offsets; this does not depend on that.
    """
    moment = datetime.fromisoformat(timestamp)  # Python 3.11+: accepts "Z" too
    if moment.tzinfo is None:
        # Without an offset the instant is ambiguous; refuse instead of guessing.
        raise ValueError(f"Timestamp without UTC offset: {timestamp!r}")
    return moment.astimezone(ZoneInfo(tz_name)).date()


# --- Nested lists ------------------------------------------------------------
# An order's line items are a list INSIDE the order. Query 1 brings only the
# first LINE_ITEMS_PER_ORDER of them, plus pageInfo.hasNextPage saying whether
# more exist. Example: an order with 45 items arrives with 20 and
# hasNextPage=true; without the loop below, gross_sales would silently count
# only 20 of the 45 items. Refunds' line items work the same way (query 3).
def _all_amounts(first_page: dict, query: str, gid: str, list_field: str,
                 owner_field: str, amount_field: str, merchant_id: int) -> Decimal:
    """Sum `amount_field` over every node of a nested list, following
    pageInfo.endCursor until hasNextPage is false."""
    page = first_page or {}
    total = Decimal("0.00")
    while True:
        total += sum((money(node.get(amount_field)) for node in page.get("nodes") or []),
                     Decimal("0.00"))
        info = page.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return total
        data = graphql_request(query, {"id": gid, "after": info["endCursor"]}, merchant_id)
        page = ((data.get(owner_field) or {}).get(list_field)) or {}


def gross_sales(order: dict, merchant_id: int) -> Decimal:
    """Price x quantity of every line item, before discounts: the GraphQL
    equivalent of REST's total_line_items_price."""
    return _all_amounts(order.get("lineItems"), ORDER_LINE_ITEMS_QUERY, order.get("id"),
                        "lineItems", "order", "originalTotalSet", merchant_id)


def refund_records(order: dict, merchant_id: int, tz_name: str) -> list:
    """fact_refunds rows for one Shopify order (one row per refund).

    refund_amount = merchandise money refunded, the figure net sales
    subtracts (after discounts, excluding tax):
      sum of refundLineItems[].subtotalSet      (items picked in the refund)
      minus REFUND_DISCREPANCY adjustments       (amount typed by hand)
    Examples: 1 item of 656.96 picked -> 656.96. No item, 749.95 typed ->
    adjustment -749.95 -> 0 - (-749.95) = 749.95. Shipping refunds and other
    adjustment reasons are not included (docs/todo.md). Costs one extra
    small query per refund (query 3); most orders have no refunds.
    """
    refunds = order.get("refunds") or []
    if len(refunds) >= MAX_REFUNDS_PER_ORDER:
        # The page's list is full, so there may be more: fetch them all for
        # this one order. Example: 12 refunds -> the page shows 10, this
        # returns all 12.
        data = graphql_request(ORDER_REFUNDS_QUERY, {"id": order["id"]}, merchant_id)
        refunds = (data.get("order") or {}).get("refunds") or refunds
        if len(refunds) >= ALL_REFUNDS_PER_ORDER:
            print(f"[shopify] WARNING merchant {merchant_id} order "
                  f"{order.get('legacyResourceId')} has "
                  f"{len(refunds)}+ refunds; only the first {ALL_REFUNDS_PER_ORDER} are loaded.")
    records = []
    for refund in refunds:
        detail = graphql_request(REFUND_LINE_ITEMS_QUERY, {"id": refund["id"], "after": None},
                                 merchant_id).get("refund") or {}
        amount = _all_amounts(detail.get("refundLineItems"), REFUND_LINE_ITEMS_QUERY, refund["id"],
                              "refundLineItems", "refund", "subtotalSet", merchant_id)
        adjustments = (detail.get("orderAdjustments") or {}).get("nodes") or []
        if len(adjustments) >= REFUND_ADJUSTMENTS:
            print(f"[shopify] WARNING merchant {merchant_id} refund "
                  f"{refund.get('legacyResourceId')} has "
                  f"{len(adjustments)}+ order adjustments; only the first "
                  f"{REFUND_ADJUSTMENTS} are counted.")
        amount -= sum((money(a.get("amountSet")) for a in adjustments
                       if a.get("reason") in REFUND_MONEY_REASONS), Decimal("0.00"))
        if amount < 0:
            # A refund gives money back, so below 0 means our sign rule for
            # adjustments is wrong for this case (not seen on a real store
            # yet, docs/todo.md). Kept as Shopify's numbers say, but loud.
            print(f"[shopify] WARNING merchant {merchant_id} refund "
                  f"{refund.get('legacyResourceId')}: refund amount {amount} is below 0; "
                  "check its order adjustments (docs/todo.md, Refund detail).")
        records.append((
            int(refund["legacyResourceId"]),
            merchant_id,
            int(order["legacyResourceId"]),
            refund["createdAt"],
            # Dated when the money went back, in the shop's timezone, so a
            # later refund never rewrites the order day's figures.
            local_date(refund["createdAt"], tz_name),
            amount,
            refund.get("note"),
        ))
    return records


def customer_record(order: dict, merchant_id: int):
    """dim_customers row for the customer on an order, or None for a guest.

    fact_orders has a foreign key (merchant_id, customer_id) -> dim_customers,
    so every non-guest order's customer must exist BEFORE the order is
    inserted. The order already carries the fields we need:
      - createdAt: when the customer was created (falls back to the order's
        createdAt if missing, since the column is NOT NULL);
      - defaultAddress.countryCodeV2: may be missing -> NULL.
    email_hash is not filled here (no email is read or stored by this ETL).
    Guest checkouts arrive as "customer": null; `or {}` turns both "null" and
    "missing" into an empty dict, so they return None instead of crashing.
    """
    customer = order.get("customer") or {}
    if not customer.get("legacyResourceId"):
        return None
    address = customer.get("defaultAddress") or {}
    return (
        int(customer["legacyResourceId"]),
        merchant_id,
        customer.get("createdAt") or order["createdAt"],
        address.get("countryCodeV2"),
    )


# --- Where the buyer came from (customerJourneySummary) ----------------------
# Ad click ids that ad platforms add to the link a buyer clicks, checked in
# this order. Only the parameter NAME is stored (never its value or the URL):
# it is enough to say "this visit came from a Google / TikTok ad click".
# fbclid is stored too, but Facebook adds it to unpaid post links as well, so
# view_channel_summary does not treat it alone as proof of a Meta ad.
# Backup only: Shopify strips the query string from landingPage (dev store
# checks 2026-11-23 / 2026-11-29: "?gclid=test123&utm_source=google" was
# stored as "https://<shop>/"), so ad_click_id() almost always returns None.
# What actually works is the UTM tags in visit.utmParameters, which Shopify
# keeps; merchants must tag their ads (docs/metrics-for-merchants.md).
AD_CLICK_PARAMS = ("gclid", "gbraid", "wbraid", "ttclid", "fbclid")
# Longest text kept per visit field (the columns are VARCHAR(255)). UTM tags
# are free text typed by the merchant, so a long one is cut, not rejected.
VISIT_TEXT_MAX = 255


def ad_click_id(landing_page):
    """Name of the first ad click id in a landing page URL, or None.
    Example: "https://shop.com/p/x?gclid=abc&utm_source=google" -> "gclid"."""
    if not landing_page:
        return None
    try:
        params = parse_qs(urlsplit(landing_page).query)
    except ValueError:
        # A malformed URL (e.g. "https://[shop.com/?gclid=1": "Invalid IPv6
        # URL") must not stop the merchant's whole sync: no click id known.
        return None
    for name in AD_CLICK_PARAMS:
        if params.get(name):
            return name
    return None


def _visit_text(value):
    """A visit text value, trimmed and cut to VISIT_TEXT_MAX; '' -> None."""
    if value is None:
        return None
    value = str(value).strip()
    return value[:VISIT_TEXT_MAX] or None


def _visit_fields(visit) -> tuple:
    """(source, utm_source, utm_medium, utm_campaign, ad_click) of one visit;
    all None when there is no visit."""
    if not visit:
        return (None, None, None, None, None)
    utm = visit.get("utmParameters") or {}
    return (
        _visit_text(visit.get("source")),
        _visit_text(utm.get("source")),
        _visit_text(utm.get("medium")),
        _visit_text(utm.get("campaign")),
        ad_click_id(visit.get("landingPage")),
    )


def attribution_fields(order: dict) -> tuple:
    """First visit (5) + last visit (5) + ready (1) for fact_orders.
    No journey at all (POS, draft or API orders) -> all None.
    ready False -> Shopify has not finished the visit data yet; the order is
    read again on every sync while it is in the updated-in-the-last-7-days
    window, so a later run fills it in."""
    journey = order.get("customerJourneySummary")
    if not journey:
        return (None,) * 11
    ready = journey.get("ready")
    return (
        *_visit_fields(journey.get("firstVisit")),
        *_visit_fields(journey.get("lastVisit")),
        bool(ready) if ready is not None else None,
    )


def order_record(order: dict, merchant_id: int, tz_name: str) -> tuple:
    """fact_orders row for one GraphQL order (column order = the INSERT below)."""
    customer = order.get("customer") or {}
    customer_id = customer.get("legacyResourceId")
    # Money as Decimal, never float: float stores 0.1 as
    # 0.1000000000000000055..., so sums and rounding drift by a cent.
    total_price = money(order.get("totalPriceSet"))
    # Simple payment gateway estimation (2.9% + 0.30 standard Stripe/Shopify Pay rate),
    # rounded half-up to cents. With float, 15.00 * 0.029 + 0.30 = 0.735 is stored
    # as 0.73499999... and rounds to 0.73 instead of 0.74.
    est_fee = (
        (total_price * GATEWAY_FEE_RATE + GATEWAY_FEE_FIXED).quantize(CENT, rounding=ROUND_HALF_UP)
        if total_price > 0 else Decimal("0.00")
    )
    # GraphQL says "PARTIALLY_REFUNDED", REST said "partially_refunded". The
    # views filter on the lowercase words, so store them lowercase as before.
    status = order.get("displayFinancialStatus")
    # No "first order" flag here: Shopify's orders count is the customer's
    # count TODAY, so it is wrong for any order loaded after the customer
    # ordered again. view_daily_summary works it out from fact_orders.
    return (
        int(order["legacyResourceId"]),
        merchant_id,
        int(customer_id) if customer_id else None,
        order["createdAt"],
        # The merchant's local date, derived from the instant + the shop's
        # timezone (see local_date), not from the string's own offset.
        local_date(order["createdAt"], tz_name),
        status.lower() if status else None,
        gross_sales(order, merchant_id),
        money(order.get("totalDiscountsSet")),
        money(order.get("totalTaxSet")),
        money(order.get("totalShippingPriceSet")),
        est_fee,
        # 11 columns: first_visit_* (5), last_visit_* (5), attribution_ready.
        *attribution_fields(order),
    )


# --- Full order history (first sync of a store) ------------------------------
# The daily sync asks for orders CHANGED in the last `days_back` days. A new
# merchant with 3 years of orders would then see only the last month. So the
# FIRST sync of a store (dim_merchants.history_loaded_at is NULL) loads every
# order since the store opened instead, one calendar month at a time:
#   store opened 2024-03-10, today 2026-12-05 ->
#     created_at:<'2024-04-01'                        (March 2024 and earlier)
#     created_at:>='2024-04-01' created_at:<'2024-05-01'
#     ...
#     created_at:>='2026-12-01'                       (December, up to now)
# Why months, not one big list: Shopify pages through at most 25,000 objects
# per search ("Shopify limits pagination of arrays of objects to 25,000
# objects", https://shopify.dev/docs/api/usage/pagination-graphql), and a
# failure then costs at most one month (pages already committed stay;
# re-running is safe, every write is an upsert).
# A month that still reaches 25,000 orders (e.g. a huge Black Friday) may
# have been cut off, so it is split into DAY windows, loaded right after it:
#   created_at:>='2025-11-01' created_at:<'2025-12-01'  -> 40,000, cut off
#   -> created_at:>='2025-11-01' created_at:<'2025-11-02', ... (30 windows)
# Only a single DAY with 25,000+ orders keeps the history pending (such a
# store needs Shopify's bulk export, docs/todo.md). The recent window never
# counts: it is the daily freshness load, not part of the history.
# Filter syntax (date in quotes, :>= / :<): https://shopify.dev/docs/api/usage/search-syntax
# History windows are sorted by CREATED_AT to match their created_at filter:
# Shopify warns a range search on another field than the sort key "might
# timeout or return an error" on large stores (same page).
# The first window has no lower bound and the last no upper bound, so an
# order created before the opening date (imported) or during the run is not
# missed. Boundaries are UTC midnights: the windows only need to touch each
# other without gaps; order_date still comes from the store's time zone.
# Each order arrives with its CURRENT refunds, so old refunds load too.
#
# The usual "changed in the last days_back days" window runs FIRST, then the
# months: if an old month keeps failing, today's orders are still loaded
# (the run then reports the failure, and the next run tries the history
# again, because history_loaded_at stays NULL).
#
# Needs the read_all_orders permission: without it Shopify quietly returns
# only the last 60 days, and the load would LOOK complete. So it is checked
# (after the recent window) before any month loads. If it is missing, or the
# check fails, the history is NOT loaded and NOT marked as loaded: the run
# keeps the recent window only and prints a warning.
# A store's daily sync keeps working while the permission is pending (e.g.
# while Shopify reviews the public app's request), and the history loads
# on the first run after it is granted.
HISTORY_ACCESS_QUERY = """
query HistoryAccess {
  shop { createdAt }
  currentAppInstallation { accessScopes { handle } }
}
"""
FULL_HISTORY_SCOPE = "read_all_orders"
# A window that returns this many orders may have been cut off by Shopify's
# paging limit: a month is then split into days, a day keeps the history
# pending (see above).
MAX_ORDERS_PER_WINDOW = 25_000
DAY = timedelta(days=1)


def _created_filter(start, end) -> str:
    """Search filter for orders created in [start, end); None = open side."""
    parts = []
    if start is not None:
        parts.append(f"created_at:>='{start.strftime('%Y-%m-%dT%H:%M:%SZ')}'")
    if end is not None:
        parts.append(f"created_at:<'{end.strftime('%Y-%m-%dT%H:%M:%SZ')}'")
    return " ".join(parts)


def _filter_bounds(window: str):
    """(start, end) of a filter built by _created_filter / month_windows."""
    def find(op):
        marker = f"created_at:{op}'"
        if marker not in window:
            return None
        value = window.split(marker, 1)[1].split("'", 1)[0]
        return datetime.fromisoformat(value)
    return find(">="), find("<")


def day_windows(window: str, now: datetime) -> list:
    """Split a month window into one window per day, without gaps.

    Example: "created_at:>='2025-11-01T00:00:00Z' created_at:<'2025-12-01T00:00:00Z'"
      -> 30 windows, 1 Nov to 30 Nov.
    An open side stays open: the first month window ("everything before
    1 Dec") becomes "before 1 Nov" + one window per November day; the last
    one ("from 1 Dec on") ends with an open "from today on" window.
    """
    now = now.astimezone(timezone.utc)
    start, end = _filter_bounds(window)
    if start is None:   # month = the one before `end` (or this month)
        ref = (end - DAY) if end is not None else now
        first = datetime(ref.year, ref.month, 1, tzinfo=timezone.utc)
    else:
        first = start
    last = end if end is not None else datetime(now.year, now.month, now.day,
                                                 tzinfo=timezone.utc) + DAY
    edges = []
    day = first
    while day < last:
        edges.append(day)
        day += DAY
    edges.append(last)
    pairs = list(zip(edges, edges[1:]))
    if start is None:
        pairs.insert(0, (None, first))          # everything before that month
    if end is None:
        pairs[-1] = (pairs[-1][0], None)        # today and anything after
    return [_created_filter(a, b) for a, b in pairs]


def month_windows(opened: datetime, now: datetime) -> list:
    """Search filters, one per calendar month from `opened` to `now` (UTC).

    Example: opened 2026-11-23, now 2026-12-05 ->
      ["created_at:<'2026-12-01T00:00:00Z'", "created_at:>='2026-12-01T00:00:00Z'"]
    Same month -> [""] (no filter: every order).
    """
    opened, now = opened.astimezone(timezone.utc), now.astimezone(timezone.utc)
    # The first day of every month after the opening month, up to this month.
    starts = []
    year, month = opened.year, opened.month
    while (year, month) < (now.year, now.month):
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        starts.append(datetime(year, month, 1, tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    if not starts:
        return [""]
    windows = [f"created_at:<'{starts[0]}'"]
    windows += [f"created_at:>='{a}' created_at:<'{b}'" for a, b in zip(starts, starts[1:])]
    windows.append(f"created_at:>='{starts[-1]}'")
    return windows


def full_history_windows(merchant_id: int):
    """month_windows from the store's opening date to now, or None if the
    app lacks read_all_orders (a warning is printed; nothing is raised, so
    the caller still runs the usual recent window).
    Raises RuntimeError if Shopify sends no opening date."""
    data = graphql_request(HISTORY_ACCESS_QUERY, {}, merchant_id)
    scopes = {s.get("handle") for s in
              ((data.get("currentAppInstallation") or {}).get("accessScopes") or [])}
    if FULL_HISTORY_SCOPE not in scopes:
        print(f"[shopify] WARNING merchant {merchant_id}: the app lacks the "
              f"{FULL_HISTORY_SCOPE} permission, so Shopify would return only the last 60 "
              f"days. Whole history NOT loaded (history_loaded_at stays empty; the next run "
              f"tries again); loading the recent window only. Add {FULL_HISTORY_SCOPE} to "
              f"the app (README, 'Full order history').")
        return None
    created_at = (data.get("shop") or {}).get("createdAt")
    if not created_at:
        raise RuntimeError(f"Merchant {merchant_id}: Shopify sent no store opening date "
                           "(shop.createdAt); cannot plan the history load.")
    return month_windows(datetime.fromisoformat(created_at), datetime.now(timezone.utc))


def extract_and_load_orders(days_back=7):
    # Tenant this store belongs to. fact_orders.merchant_id is NOT NULL and
    # every row must carry it, or the insert fails / data loses its tenant.
    merchant_id = get_merchant_id()

    # Ask for orders CHANGED in the window, not only orders created in it.
    # Shopify refreshes an order's updated_at when it gets a refund, an edit or a
    # status change, so an old order that changed yesterday comes back and its
    # new state (and its refunds) is upserted. With created_at such an
    # order was never requested again. The "Z" marks the time as UTC, so
    # Shopify does not have to guess a timezone.
    # Note: without the read_all_orders permission Shopify only shows the
    # last 60 days of orders, whatever the window says.
    updated_since = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Normally ONE window: orders changed recently. The first sync of a store
    # replaces it with one window per month of its history (see above).
    # Each entry: (search filter, kind). kind = "recent" / "month" / "day";
    # kept next to its filter because two windows can have the same text
    # (on the 1st of a month the last month window and its last day window).
    windows = [(f"updated_at:>='{updated_since}'", "recent")]
    history_needed = False      # history_loaded_at is NULL (read from the DB)
    history_planned = False     # months planned (after the recent window)
    full_history = False        # loading the whole history in THIS run
    history_pending = False     # history needed but could not be planned
    history_truncated = False   # a window may have been cut off by Shopify
    variables = {
        "first": ORDERS_PER_PAGE,
        "after": None,                       # None = start at the first page
        "query": windows[0][0],
        "lineItemsFirst": LINE_ITEMS_PER_ORDER,
    }

    conn = get_db_connection()
    # Progress, reported on failure so a partial load is explicit: pages
    # committed before the failing one stay in the database.
    pages_committed = 0
    orders_committed = 0
    orders_seen = set()         # distinct order ids loaded (a window can repeat one)
    months_done = months_total = 0      # progress of the history load
    history_started = 0.0
    test_orders_skipped = 0     # test orders seen and left out (see TEST ORDERS)
    try:
        with conn.cursor() as cur:
            # Read once per run: every order of this store uses the same timezone.
            # Also checks our copy against Shopify's settings (stops if the
            # currency changed, follows a time zone change).
            tz_name = check_store_settings(cur, merchant_id)
            # Has this store's whole history been loaded yet? (NULL = no.)
            cur.execute("SELECT history_loaded_at FROM dim_merchants WHERE merchant_id = %s",
                        (merchant_id,))
            history_needed = (cur.fetchone() or [None])[0] is None
            # End the read's transaction now (and save a time zone update).
            # Otherwise the connection sits "idle in transaction" through the first page's Shopify requests
            # and pauses (up to a minute), which some databases cut off.
            conn.commit()
            # `windows` starts with the recent window only. When the history is
            # needed, the months are planned AFTER it has loaded and appended
            # to the list; a cut-off month gets its days inserted right after
            # it. So today's orders are loaded even if planning fails.
            position = 0
            while position < len(windows):
                window, kind = windows[position]
                position += 1
                variables["query"], variables["after"] = window, None
                # Sort by the field the window filters on (see above).
                variables["sortKey"] = "UPDATED_AT" if kind == "recent" else "CREATED_AT"
                window_orders = 0       # orders seen in this window (test orders too)
                loaded_before, skipped_before = orders_committed, test_orders_skipped
                while True:
                    # Retries 429 / 5xx / network errors / THROTTLED; raises if they persist.
                    connection = graphql_request(ORDERS_QUERY, variables, merchant_id).get("orders") or {}
                    orders = connection.get("nodes") or []
                    window_orders += len(orders)

                    if not orders:
                        break

                    order_records = []
                    refund_rows = []
                    # Keyed by customer id: one customer can place several orders on the
                    # same page, and a duplicate key inside one INSERT ... ON CONFLICT
                    # DO UPDATE fails ("cannot affect row a second time").
                    customer_rows = {}
                    for order in orders:
                        # TEST ORDERS: orders paid with a test card (e.g. the Bogus
                        # Gateway, or a payment provider in test mode) are not real
                        # sales. Shopify leaves them out of its own reports, so we
                        # do too: no order, refund or customer row is written. The
                        # flag is fixed once the order is placed.
                        # Example: a merchant tries their checkout with card "1"
                        # -> that 600 order is skipped, not counted as revenue.
                        if order.get("test"):
                            test_orders_skipped += 1
                            continue
                        customer_row = customer_record(order, merchant_id)
                        if customer_row:
                            # Keep the FIRST row seen: a later order of the same customer
                            # may carry fewer details and must not overwrite them.
                            customer_rows.setdefault(customer_row[0], customer_row)

                        # A guest order loads with customer_id = NULL (allowed by fact_orders).
                        order_records.append(order_record(order, merchant_id, tz_name))
                        # Each refund becomes its own fact_refunds row dated on the refund day.
                        refund_rows.extend(refund_records(order, merchant_id, tz_name))

                    # 1. Customers first: the orders below reference them through the
                    #    (merchant_id, customer_id) foreign key. Same transaction as the
                    #    orders and refunds, so a page commits all together or not at all.
                    #    On conflict, keep a known country if Shopify now sends none.
                    #
                    # TODO(redact): REQUIRED before any customers/redact handler ships.
                    # This upsert writes every customer embedded in a fetched order, with
                    # no check. Because the sync re-fetches any order CHANGED in the
                    # window (updated_at), a customer we deleted comes back here as
                    # soon as one of their old orders changes in Shopify (a tag, a
                    # fulfillment, a refund). The orders upsert below keeps such orders
                    # unlinked (empty customer_id stays empty), but this row is
                    # re-created. Fix: before building customer_rows, drop every
                    # customer id on the do-not-restore list (redact log) and load that
                    # order as a guest. See docs/todo.md "Redact requests".
                    if customer_rows:
                        customer_upsert = """
                        INSERT INTO dim_customers (customer_id, merchant_id, created_at, country_code)
                        VALUES %s
                        ON CONFLICT (merchant_id, customer_id) DO UPDATE SET
                            country_code = COALESCE(EXCLUDED.country_code, dim_customers.country_code);
                        """
                        execute_values(cur, customer_upsert, list(customer_rows.values()))

                    # 2. Orders. The conflict target is the composite tenant key
                    #    (merchant_id, order_id), matching the primary key.
                    #
                    # When an order we already have comes back, overwrite every column
                    # that can change after the order was placed:
                    #   financial_status      paid -> partially_refunded -> refunded
                    #   gross/discount/tax    order edits
                    #   customer_id           moved to another customer, or removed.
                    #                         RULE: once OUR row has no customer
                    #                         (customer_id NULL), it stays NULL. NULL
                    #                         in our table means "guest" or "customer
                    #                         deleted here" (ON DELETE SET NULL,
                    #                         customers/redact), and we cannot tell the
                    #                         two apart, so Shopify must never fill it
                    #                         back in: that would silently undo a
                    #                         deletion (sql/tables.sql, README).
                    #                         Accepted cost: a guest order that later
                    #                         gets a customer attached in Shopify stays
                    #                         a guest order here. A permanent rule,
                    #                         independent of the do-not-restore list
                    #                         (docs/todo.md "Redact requests"), which
                    #                         also stops the dim_customers row and
                    #                         freshly inserted orders coming back.
                    #   shipping_collected    shipping edited
                    #   gateway_fee_est       estimated from total_price, which can change
                    #   first_/last_visit_*,  replaced only by READY visit data, or
                    #   attribution_ready     while we have none ready yet. So a
                    #                         later "not ready" or empty answer never
                    #                         wipes visit data we already have, and the
                    #                         11 columns always come from ONE answer
                    #                         (never a mix of two).
                    # NOT updated on purpose: order_timestamp / order_date (fixed once
                    # placed).
                    upsert_query = """
                    INSERT INTO fact_orders (
                        order_id, merchant_id, customer_id, order_timestamp, order_date,
                        financial_status, gross_sales, discount_amount,
                        tax_amount, shipping_collected, gateway_fee_est,
                        first_visit_source, first_visit_utm_source, first_visit_utm_medium,
                        first_visit_utm_campaign, first_visit_ad_click,
                        last_visit_source, last_visit_utm_source, last_visit_utm_medium,
                        last_visit_utm_campaign, last_visit_ad_click,
                        attribution_ready
                    ) VALUES %s
                    ON CONFLICT (merchant_id, order_id) DO UPDATE SET
                        customer_id = CASE
                            WHEN fact_orders.customer_id IS NULL THEN NULL
                            ELSE EXCLUDED.customer_id
                        END,
                        financial_status = EXCLUDED.financial_status,
                        gross_sales = EXCLUDED.gross_sales,
                        discount_amount = EXCLUDED.discount_amount,
                        tax_amount = EXCLUDED.tax_amount,
                        shipping_collected = EXCLUDED.shipping_collected,
                        gateway_fee_est = EXCLUDED.gateway_fee_est,
                        -- Take the new visit data if it is ready, or if ours is not.
                        first_visit_source = CASE WHEN EXCLUDED.attribution_ready IS TRUE OR fact_orders.attribution_ready IS NOT TRUE THEN EXCLUDED.first_visit_source ELSE fact_orders.first_visit_source END,
                        first_visit_utm_source = CASE WHEN EXCLUDED.attribution_ready IS TRUE OR fact_orders.attribution_ready IS NOT TRUE THEN EXCLUDED.first_visit_utm_source ELSE fact_orders.first_visit_utm_source END,
                        first_visit_utm_medium = CASE WHEN EXCLUDED.attribution_ready IS TRUE OR fact_orders.attribution_ready IS NOT TRUE THEN EXCLUDED.first_visit_utm_medium ELSE fact_orders.first_visit_utm_medium END,
                        first_visit_utm_campaign = CASE WHEN EXCLUDED.attribution_ready IS TRUE OR fact_orders.attribution_ready IS NOT TRUE THEN EXCLUDED.first_visit_utm_campaign ELSE fact_orders.first_visit_utm_campaign END,
                        first_visit_ad_click = CASE WHEN EXCLUDED.attribution_ready IS TRUE OR fact_orders.attribution_ready IS NOT TRUE THEN EXCLUDED.first_visit_ad_click ELSE fact_orders.first_visit_ad_click END,
                        last_visit_source = CASE WHEN EXCLUDED.attribution_ready IS TRUE OR fact_orders.attribution_ready IS NOT TRUE THEN EXCLUDED.last_visit_source ELSE fact_orders.last_visit_source END,
                        last_visit_utm_source = CASE WHEN EXCLUDED.attribution_ready IS TRUE OR fact_orders.attribution_ready IS NOT TRUE THEN EXCLUDED.last_visit_utm_source ELSE fact_orders.last_visit_utm_source END,
                        last_visit_utm_medium = CASE WHEN EXCLUDED.attribution_ready IS TRUE OR fact_orders.attribution_ready IS NOT TRUE THEN EXCLUDED.last_visit_utm_medium ELSE fact_orders.last_visit_utm_medium END,
                        last_visit_utm_campaign = CASE WHEN EXCLUDED.attribution_ready IS TRUE OR fact_orders.attribution_ready IS NOT TRUE THEN EXCLUDED.last_visit_utm_campaign ELSE fact_orders.last_visit_utm_campaign END,
                        last_visit_ad_click = CASE WHEN EXCLUDED.attribution_ready IS TRUE OR fact_orders.attribution_ready IS NOT TRUE THEN EXCLUDED.last_visit_ad_click ELSE fact_orders.last_visit_ad_click END,
                        attribution_ready = CASE WHEN EXCLUDED.attribution_ready IS TRUE OR fact_orders.attribution_ready IS NOT TRUE THEN EXCLUDED.attribution_ready ELSE fact_orders.attribution_ready END;
                    """
                    if order_records:   # a page can hold only test orders
                        execute_values(cur, upsert_query, order_records)

                    # 3. Refunds after their orders (the foreign key needs the order row).
                    # Same transaction, so a page's orders and refunds commit together.
                    # NOT updated on purpose: refund_timestamp / refund_date. Like
                    # order_date, a refund's day is fixed once loaded, so a closed
                    # month never changes (e.g. after a store time zone change).
                    if refund_rows:
                        refund_upsert = """
                        INSERT INTO fact_refunds (
                            refund_id, merchant_id, order_id, refund_timestamp, refund_date,
                            refund_amount, note
                        ) VALUES %s
                        ON CONFLICT (merchant_id, refund_id) DO UPDATE SET
                            refund_amount = EXCLUDED.refund_amount,
                            note = EXCLUDED.note;
                        """
                        execute_values(cur, refund_upsert, refund_rows)
                    conn.commit()
                    pages_committed += 1
                    orders_committed += len(order_records)
                    orders_seen.update(record[0] for record in order_records)

                    # Next page: GraphQL hands back a bookmark (endCursor) for where
                    # this page ended; sending it as "after" gets the next one.
                    info = connection.get("pageInfo") or {}
                    if not info.get("hasNextPage"):
                        break
                    variables["after"] = info["endCursor"]

                if history_needed:
                    if window_orders >= MAX_ORDERS_PER_WINDOW and kind == "month":
                        # Shopify may have stopped paging: load the month again,
                        # one day at a time, right after this window.
                        days = day_windows(window, datetime.now(timezone.utc))
                        windows[position:position] = [(d, "day") for d in days]
                        print(f"[shopify] merchant {merchant_id}: window {window!r} returned "
                              f"{window_orders} orders (Shopify's limit); loading it again "
                              f"in {len(days)} day window(s).")
                    elif window_orders >= MAX_ORDERS_PER_WINDOW and kind == "day":
                        # Even one day is too big: the history may be incomplete,
                        # so it must NOT be marked loaded.
                        history_truncated = True
                        print(f"[shopify] WARNING merchant {merchant_id}: day window "
                              f"{window!r} returned {window_orders} orders; Shopify may "
                              "have cut it off, so the history is NOT marked as loaded "
                              "(docs/todo.md, bulk export).")
                    progress = ""
                    if kind == "month":
                        # "month 12 of 36, ~4 min left": a long first sync of
                        # an old store should not look stuck in the logs.
                        months_done += 1
                        per_month = (time.monotonic() - history_started) / months_done
                        left = per_month * (months_total - months_done) / 60
                        progress = f" (month {months_done} of {months_total}, ~{left:.0f} min left)"
                    print(f"[shopify]   {window or 'all orders'}: "
                          f"{orders_committed - loaded_before} loaded, "
                          f"{test_orders_skipped - skipped_before} test order(s) skipped"
                          f"{progress}")

                if history_needed and not history_planned:
                    # The recent window is loaded (and committed): now plan the
                    # months. Any problem here (missing permission, Shopify
                    # error, no opening date) only postpones the history.
                    history_planned = True
                    try:
                        months = full_history_windows(merchant_id)
                    except Exception as error:      # noqa: BLE001 (warn, keep daily data)
                        print(f"[shopify] WARNING merchant {merchant_id}: could not plan the "
                              f"history load ({error}); it stays pending for the next run.")
                        months = None
                    if months is None:
                        history_pending = True
                    else:
                        full_history = True
                        windows.extend((m, "month") for m in months)
                        months_total, history_started = len(months), time.monotonic()
                        print(f"[shopify] merchant {merchant_id}: first sync, loading the "
                              f"whole order history in {len(months)} monthly window(s).")

            if full_history and not history_truncated:
                # Only after EVERY window succeeded (a failure above skips this)
                # and none was cut off: the next run loads the history again
                # otherwise (safe: upserts).
                cur.execute("UPDATE dim_merchants SET history_loaded_at = now() "
                            "WHERE merchant_id = %s", (merchant_id,))
                conn.commit()
    except Exception:
        # Roll back the failing page (its customers, orders and refunds) so the
        # connection is not left in an aborted transaction. Earlier pages are
        # already committed and stay: every upsert is idempotent, so simply
        # re-running the sync completes the load.
        try:
            conn.rollback()
        except psycopg2.Error:
            pass  # connection already broken; keep the original error below
        print(
            f"[shopify] sync FAILED for merchant {merchant_id} after {pages_committed} "
            f"committed page(s) ({orders_committed} orders). Those stay loaded; the "
            f"failing page was rolled back. Re-running the sync is safe."
        )
        raise
    finally:
        conn.close()

    print(
        f"[shopify] sync complete for merchant {merchant_id}: {pages_committed} page(s), "
        f"{len(orders_seen)} orders "
        f"(last {days_back} days"
        f"{' + whole history' if full_history else ''}"
        f"{'; history NOT loaded, see warning above' if history_pending else ''}"
        f"{'; history possibly cut off, NOT marked loaded' if history_truncated else ''}); "
        f"{test_orders_skipped} test order(s) skipped."
    )

if __name__ == "__main__":
    extract_and_load_orders(days_back=30)
