"""Cloudflare Web Analytics for the admin dashboard.

Reads the same RUM numbers the Cloudflare dashboard shows
(visits + page views) via the GraphQL API and caches them
server-side for one hour. Any failure (no token, API error,
network error) returns None — the admin panel shows
"Analytics not available" instead of a 500.

Notes from live verification (2026-12-05):
- count = page views, sum.visits = visits.
- Ranges longer than 7 days return NO rows (the dashboard does
  the same), so 28-day totals are four 7-day windows summed.
- Top pages dimension is ``requestPath`` (``pathname`` and
  ``page`` are unknown fields). Rows come back unordered and
  days with no traffic are absent — both are fixed here.

Resilience (2026-12-05 audit fixes):
- The 4 window queries + the top-pages query run in parallel
  (ThreadPoolExecutor, 5s timeout each) — a cold cache costs
  one slow call, not five in a row.
- A top-pages failure only empties the top-pages list; the
  totals and daily breakdown still return.
- A total failure is remembered for 5 minutes so a Cloudflare
  outage does not make every dashboard load retry all 5 calls;
  ``clear_analytics_cache()`` (the Refresh button) clears the
  marker so a manual refresh always retries.
"""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import requests
from flask import current_app

GRAPHQL_URL = "https://api.cloudflare.com/client/v4/graphql"
# Web Analytics site for paid2match.work (account paid2match@gmail.com).
ACCOUNT_TAG = os.getenv(
    "CLOUDFLARE_ACCOUNT_TAG", "f3b26995df5a057725755a6a3add1658")
SITE_TAG = os.getenv(
    "CLOUDFLARE_SITE_TAG", "95eafc4fe8bd4d989cd98b1187dad3e9")
CACHE_TTL_SECONDS = 3600
FAILURE_TTL_SECONDS = 300
TOP_PAGES_LIMIT = 10

_CACHE = {"data": None, "fetched_at": None, "failed_at": None}


def _build_query(start, end, dimension):
    """One rumPageloadEventsAdaptiveGroups query for a date window."""
    return (
        '{ viewer { accounts(filter: {accountTag: "%s"}) { '
        'rumPageloadEventsAdaptiveGroups(limit: 100, filter: '
        '{siteTag: "%s", datetime_geq: "%s", datetime_leq: "%s"}) { '
        'count dimensions { %s } sum { visits } } } } }'
        % (ACCOUNT_TAG, SITE_TAG, start, end, dimension)
    )


def _post_graphql(token, query):
    """POST one GraphQL query; return the groups list (or [] )."""
    resp = requests.post(
        GRAPHQL_URL,
        json={"query": query},
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        },
        timeout=5,
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("errors"):
        raise ValueError(payload["errors"][0].get("message", "GraphQL error"))
    accounts = payload.get("data", {}).get("viewer", {}).get("accounts") or []
    if not accounts:
        return []
    return accounts[0].get("rumPageloadEventsAdaptiveGroups") or []


def _window_bounds(days_ago):
    """(start, end) ISO datetimes for the 7-day window ending
    ``days_ago`` days before today (0 = the last 7 days)."""
    today = datetime.now(timezone.utc).date()
    end = today - timedelta(days=7 * days_ago)
    start = end - timedelta(days=6)
    return (
        start.isoformat() + "T00:00:00Z",
        end.isoformat() + "T23:59:59Z",
    )


def _daily_rows(token, days_ago):
    """Rows for one 7-day window: [{date, views, visits}]."""
    start, end = _window_bounds(days_ago)
    groups = _post_graphql(token, _build_query(start, end, "date"))
    rows = []
    for g in groups:
        if not isinstance(g, dict):
            continue
        dims = g.get("dimensions")
        if not isinstance(dims, dict):
            continue
        try:
            day = date.fromisoformat(dims.get("date", ""))
        except (ValueError, TypeError):
            continue
        rows.append({
            "date": day,
            "views": g.get("count") or 0,
            "visits": (g.get("sum") or {}).get("visits") or 0,
        })
    return rows


def _top_pages(token):
    """Top pages for the last 7 days: [{path, views}], most first."""
    start, end = _window_bounds(0)
    groups = _post_graphql(
        token, _build_query(start, end, "requestPath"))
    pages = []
    for g in groups:
        if not isinstance(g, dict):
            continue
        dims = g.get("dimensions")
        if not isinstance(dims, dict):
            continue
        path = dims.get("requestPath")
        if path is None:
            continue
        pages.append({"path": path, "views": g.get("count") or 0})
    pages.sort(key=lambda p: p["views"], reverse=True)
    return pages[:TOP_PAGES_LIMIT]


def clear_analytics_cache():
    """Drop the cached analytics and the failure marker (used by
    the manual refresh, so it always retries immediately)."""
    _CACHE["data"] = None
    _CACHE["fetched_at"] = None
    _CACHE["failed_at"] = None


def get_analytics(force_refresh=False):
    """Fetch cached analytics, or None when unavailable.

    Returns a dict with visits/pageviews for the last 7 and 28
    days, a 7-day daily breakdown (zero-filled, oldest first) and
    the top pages of the last 7 days. Never raises.
    """
    now = datetime.now(timezone.utc)
    if not force_refresh and _CACHE["data"] is not None:
        age = (now - _CACHE["fetched_at"]).total_seconds()
        if age < CACHE_TTL_SECONDS:
            return _CACHE["data"]
    if not force_refresh and _CACHE["failed_at"] is not None:
        age = (now - _CACHE["failed_at"]).total_seconds()
        if age < FAILURE_TTL_SECONDS:
            return None

    token = current_app.config.get("CLOUDFLARE_ANALYTICS_TOKEN")
    if not token:
        return None

    try:
        with ThreadPoolExecutor(max_workers=5) as pool:
            window_futures = [pool.submit(_daily_rows, token, n)
                              for n in range(4)]
            top_future = pool.submit(_top_pages, token)
            windows = [f.result() for f in window_futures]
        try:
            top_pages = top_future.result()
        except Exception as exc:  # noqa: BLE001 - top pages are optional
            current_app.logger.warning(
                "Cloudflare analytics top pages unavailable: %s", exc)
            top_pages = []
    except Exception as exc:  # noqa: BLE001 - any failure hides the panel
        current_app.logger.warning("Cloudflare analytics unavailable: %s", exc)
        _CACHE["failed_at"] = now
        return None

    today = now.date()
    by_date = {row["date"]: row for row in windows[0]}
    daily = []
    for i in range(6, -1, -1):
        day = today - timedelta(days=i)
        row = by_date.get(day, {"views": 0, "visits": 0})
        daily.append({
            "date": day.strftime("%b %d"),
            "visits": row["visits"],
            "pageviews": row["views"],
        })

    data = {
        "visits_7d": sum(r["visits"] for r in windows[0]),
        "pageviews_7d": sum(r["views"] for r in windows[0]),
        "visits_28d": sum(r["visits"] for w in windows for r in w),
        "pageviews_28d": sum(r["views"] for w in windows for r in w),
        "daily": daily,
        "top_pages": top_pages,
    }
    _CACHE["data"] = data
    _CACHE["fetched_at"] = now
    _CACHE["failed_at"] = None
    return data
