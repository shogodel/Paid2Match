"""Tests for Cloudflare Web Analytics in the admin dashboard.

The Cloudflare GraphQL call is mocked throughout — no test ever
hits the live API.
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
import requests

from utils import cloudflare_analytics as ca


@pytest.fixture(autouse=True)
def _clear_cache():
    ca.clear_analytics_cache()
    yield
    ca.clear_analytics_cache()


def _today():
    return datetime.now(timezone.utc).date()


def _window_geq(days_ago):
    end = _today() - timedelta(days=7 * days_ago)
    return (end - timedelta(days=6)).isoformat() + "T00:00:00Z"


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def _groups_payload(rows):
    return {"data": {"viewer": {"accounts": [
        {"rumPageloadEventsAdaptiveGroups": rows}]}}}


def _fake_post(url, json=None, headers=None, timeout=None):
    """Route mocked GraphQL calls by their query content."""
    query = (json or {}).get("query", "")
    if "requestPath" in query:
        return _FakeResponse(_groups_payload([
            {"count": 3, "dimensions": {"requestPath": "/needs/"}},
            {"count": 21, "dimensions": {"requestPath": "/"}},
            {"count": 2, "dimensions": {"requestPath": "/help"}},
        ]))
    today = _today()
    if _window_geq(0) in query:
        return _FakeResponse(_groups_payload([
            {"count": 15, "dimensions": {"date": str(today - timedelta(days=2))},
             "sum": {"visits": 2}},
            {"count": 9, "dimensions": {"date": str(today)},
             "sum": {"visits": 4}},
        ]))
    if _window_geq(1) in query:
        return _FakeResponse(_groups_payload([
            {"count": 10, "dimensions": {"date": str(today - timedelta(days=10))},
             "sum": {"visits": 5}},
        ]))
    return _FakeResponse(_groups_payload([]))


def _with_token(app):
    app.config["CLOUDFLARE_ANALYTICS_TOKEN"] = "test-token"


class TestGetAnalytics:
    def test_no_token_returns_none(self, app):
        with app.app_context():
            assert ca.get_analytics() is None

    def test_fetches_totals_daily_and_top_pages(self, app):
        _with_token(app)
        with app.app_context(), patch.object(
                ca.requests, "post", side_effect=_fake_post) as post:
            data = ca.get_analytics()
            assert post.call_count == 5  # 4 weekly windows + top pages
        assert data["visits_7d"] == 6
        assert data["pageviews_7d"] == 24
        assert data["visits_28d"] == 11
        assert data["pageviews_28d"] == 34
        assert [p["path"] for p in data["top_pages"]] == [
            "/", "/needs/", "/help"]
        assert [p["views"] for p in data["top_pages"]] == [21, 3, 2]

    def test_daily_zero_fills_missing_days_oldest_first(self, app):
        _with_token(app)
        with app.app_context(), patch.object(
                ca.requests, "post", side_effect=_fake_post):
            data = ca.get_analytics()
        assert len(data["daily"]) == 7
        today = _today()
        assert data["daily"][0]["date"] == (today - timedelta(days=6)).strftime("%b %d")
        assert data["daily"][0]["visits"] == 0  # no traffic that day
        assert data["daily"][0]["pageviews"] == 0
        assert data["daily"][-1]["date"] == today.strftime("%b %d")
        assert data["daily"][-1]["visits"] == 4
        assert data["daily"][-1]["pageviews"] == 9

    def test_caches_within_one_hour(self, app):
        _with_token(app)
        with app.app_context(), patch.object(
                ca.requests, "post", side_effect=_fake_post) as post:
            first = ca.get_analytics()
            second = ca.get_analytics()
            assert first is second
            assert post.call_count == 5

    def test_clear_cache_refetches(self, app):
        _with_token(app)
        with app.app_context(), patch.object(
                ca.requests, "post", side_effect=_fake_post) as post:
            ca.get_analytics()
            ca.clear_analytics_cache()
            ca.get_analytics()
            assert post.call_count == 10

    def test_force_refresh_refetches(self, app):
        _with_token(app)
        with app.app_context(), patch.object(
                ca.requests, "post", side_effect=_fake_post) as post:
            ca.get_analytics()
            ca.get_analytics(force_refresh=True)
            assert post.call_count == 10

    def test_network_error_returns_none(self, app):
        _with_token(app)
        with app.app_context(), patch.object(
                ca.requests, "post",
                side_effect=requests.RequestException("down")):
            assert ca.get_analytics() is None

    def test_graphql_error_returns_none(self, app):
        _with_token(app)
        err = _FakeResponse({"data": None, "errors": [{"message": "bad"}]})
        with app.app_context(), patch.object(
                ca.requests, "post", return_value=err):
            assert ca.get_analytics() is None

    def test_http_error_returns_none(self, app):
        _with_token(app)

        class _BadResponse(_FakeResponse):
            def raise_for_status(self):
                raise requests.HTTPError("403")

        with app.app_context(), patch.object(
                ca.requests, "post",
                return_value=_BadResponse({"data": None})):
            assert ca.get_analytics() is None


class TestAnalyticsResilience:
    """Audit fixes (2026-12-05): top-pages isolation, malformed
    rows, and failure caching."""

    def test_top_pages_failure_still_returns_totals_and_daily(self, app):
        def _top_pages_down(url, json=None, headers=None, timeout=None):
            if "requestPath" in (json or {}).get("query", ""):
                raise requests.RequestException("top pages down")
            return _fake_post(url, json=json, headers=headers,
                              timeout=timeout)

        _with_token(app)
        with app.app_context(), patch.object(
                ca.requests, "post", side_effect=_top_pages_down):
            data = ca.get_analytics()
        assert data is not None
        assert data["visits_7d"] == 6
        assert data["pageviews_7d"] == 24
        assert data["visits_28d"] == 11
        assert data["pageviews_28d"] == 34
        assert data["top_pages"] == []
        assert len(data["daily"]) == 7

    def test_malformed_date_rows_skipped(self, app):
        today = _today()

        def _mixed_rows(url, json=None, headers=None, timeout=None):
            query = (json or {}).get("query", "")
            if _window_geq(0) in query:
                return _FakeResponse(_groups_payload([
                    {"count": 9, "dimensions": {"date": str(today)},
                     "sum": {"visits": 4}},
                    {"count": 5, "dimensions": {"date": None},
                     "sum": {"visits": 1}},
                    {"count": 7, "dimensions": {"date": "not-a-date"},
                     "sum": {"visits": 2}},
                    "garbage",
                    {"count": 3, "dimensions": "oops",
                     "sum": {"visits": 1}},
                ]))
            return _FakeResponse(_groups_payload([]))

        _with_token(app)
        with app.app_context(), patch.object(
                ca.requests, "post", side_effect=_mixed_rows):
            data = ca.get_analytics()
        assert data is not None
        assert data["visits_7d"] == 4
        assert data["pageviews_7d"] == 9
        assert data["visits_28d"] == 4
        assert data["pageviews_28d"] == 9
        assert data["daily"][-1]["visits"] == 4
        assert data["daily"][-1]["pageviews"] == 9

    def test_failure_is_cached_for_five_minutes(self, app):
        _with_token(app)
        with app.app_context(), patch.object(
                ca.requests, "post",
                side_effect=requests.RequestException("down")) as post:
            assert ca.get_analytics() is None
            assert post.call_count == 5  # all 5 queries attempted once
            assert ca.get_analytics() is None
            assert post.call_count == 5  # no retry while marker fresh
            ca.clear_analytics_cache()
            assert ca.get_analytics() is None
            assert post.call_count == 10  # manual refresh retries
            # Marker expired: next load retries again.
            ca._CACHE["failed_at"] = (
                datetime.now(timezone.utc) - timedelta(seconds=301))
            assert ca.get_analytics() is None
            assert post.call_count == 15

    def test_force_refresh_bypasses_failure_marker(self, app):
        _with_token(app)
        with app.app_context(), patch.object(
                ca.requests, "post",
                side_effect=requests.RequestException("down")) as post:
            assert ca.get_analytics() is None
            assert post.call_count == 5
            assert ca.get_analytics(force_refresh=True) is None
            assert post.call_count == 10

    def test_success_clears_failure_marker(self, app):
        _with_token(app)
        with app.app_context(), patch.object(
                ca.requests, "post",
                side_effect=requests.RequestException("down")) as post:
            assert ca.get_analytics() is None
            assert post.call_count == 5
            post.side_effect = _fake_post
            ca.clear_analytics_cache()
            data = ca.get_analytics()
            assert data is not None
            assert data["visits_7d"] == 6
            assert ca._CACHE["failed_at"] is None


class TestAdminDashboardAnalytics:
    def test_dashboard_without_token_shows_unavailable(
            self, logged_in_admin, client):
        r = logged_in_admin.get("/admin/")
        assert r.status_code == 200
        assert b"Analytics not available" in r.data

    def test_dashboard_with_analytics_shows_numbers(
            self, logged_in_admin, client):
        data = {
            "visits_7d": 17, "pageviews_7d": 35,
            "visits_28d": 17, "pageviews_28d": 35,
            "daily": [{"date": "Dec 05", "visits": 4, "pageviews": 9}],
            "top_pages": [{"path": "/", "views": 21}],
        }
        with patch("blueprints.admin.routes.get_analytics",
                   return_value=data):
            r = logged_in_admin.get("/admin/")
        assert r.status_code == 200
        assert b"Website Traffic" in r.data
        assert b"17" in r.data
        assert b"35" in r.data
        assert b"Dec 05" in r.data
        assert b"Analytics not available" not in r.data

    def test_refresh_route_redirects_to_dashboard(
            self, logged_in_admin, client):
        with patch("blueprints.admin.routes.get_analytics",
                   return_value=None):
            r = logged_in_admin.post("/admin/analytics/refresh",
                                     follow_redirects=False)
        assert r.status_code == 302
        assert r.headers["Location"].endswith("/admin/")

    def test_refresh_route_requires_admin(self, client, sample_user):
        r = client.post("/admin/analytics/refresh", follow_redirects=False)
        assert r.status_code == 302
