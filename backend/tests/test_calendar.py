import concurrent.futures
import json
import threading
from datetime import date
from unittest.mock import Mock

import pytest

from backend import api, clients
from backend.cache import TTLCache


def _calendar_request(*, ticker=None):
    return api.calendar(
        None,
        weeks=1,
        kind=None,
        status=None,
        country=None,
        importance=None,
        ticker=ticker,
    )


@pytest.fixture
def calendar_api(monkeypatch):
    monkeypatch.setattr(api, "_calendar_cache", TTLCache())
    monkeypatch.setattr(api, "_check_rate_limit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(api, "load_response_cache", lambda **_kwargs: None)
    monkeypatch.setattr(api, "save_response_cache", lambda **_kwargs: None)
    monkeypatch.setattr(api, "_load_calendar_filter_config", lambda: {"earnings": 6, "desired_total": 23})
    monkeypatch.setattr(api, "_load_economic_items_from_cron", lambda limit=None: [])


@pytest.fixture
def live_calendar(calendar_api, monkeypatch):
    monkeypatch.setattr(api, "get_logical_today", lambda: date(2026, 12, 30))
    monkeypatch.setattr(api, "_load_json_from_env_path", lambda *args: None)
    monkeypatch.setenv("CALENDAR_ALLOW_LIVE_EARNINGS_FALLBACK", "true")
    provider = Mock(return_value=[])
    monkeypatch.setattr(clients, "get_weekly_earnings", provider)
    return provider


def test_calendar_empty_success_is_cached(live_calendar):
    assert _calendar_request() == []
    assert _calendar_request() == []
    assert live_calendar.call_count == 1
    assert live_calendar.call_args.kwargs["require_complete"] is True


@pytest.fixture
def earnings_only(live_calendar, monkeypatch):
    for name in ("_daily_earnings", "_daily_failures", "_sec_results_cache"):
        monkeypatch.setattr(clients, name, TTLCache())
    day = Mock(side_effect=TimeoutError)
    sec = Mock(return_value=[dict(ticker="ABC", event_date="2026-12-29", source="sec-8k",
                                  status="filed", source_url="https://www.sec.gov/Archives/edgar/data/1/")])
    monkeypatch.setattr(clients, "nasdaq_get_earnings_for_date", day)
    monkeypatch.setattr(clients, "_sec_results_filings", sec)

    def fetch(include=True, status=None):
        return api.calendar(None, weeks=1, kind="earnings", status=status, country=None,
                            importance=None, ticker=None, include_filings=include)

    return fetch, day, sec


def test_filings_opt_in_and_no_false_announcement(earnings_only):
    fetch, _, sec = earnings_only
    assert fetch(False).status_code == 503
    sec.assert_not_called()
    response = fetch()
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert len(response.headers["X-Earnings-Failed-Dates"].split(",")) == 5
    row, = json.loads(response.body)
    assert row["status"] == "filed" and row["report_date"] is None
    assert row["event_date"] == "2026-12-29"
    assert fetch(status="upcoming").status_code == 503
    sec.side_effect = clients.requests.Timeout()
    assert fetch().status_code == 503


def test_confirmed_empty_does_not_trigger_filings(earnings_only):
    fetch, day, sec = earnings_only
    day.side_effect = None
    day.return_value = []
    assert fetch() == []
    sec.assert_not_called()


def test_partial_earnings_preserve_results(earnings_only):
    fetch, day, sec = earnings_only

    def daily(d, **kwargs):
        if d.day == 29:
            return [dict(ticker="ABC", report_date=d.isoformat(), eps_actual="0", status="reported")]
        raise TimeoutError

    day.side_effect = daily
    response = fetch()
    assert len(response.headers["X-Earnings-Failed-Dates"].split(",")) == 4
    assert json.loads(response.body)[0]["eps_actual"] == "0"
    sec.assert_not_called()


@pytest.fixture
def weekly(calendar_api, monkeypatch):
    monkeypatch.setattr(api, "get_logical_today", lambda: date(2025, 1, 1))
    monkeypatch.setattr(api, "_ff_cache", TTLCache())
    monkeypatch.setattr(api, "_actual_cache", TTLCache())
    feed = Mock()
    monkeypatch.setattr(clients.requests, "get", feed)

    def fetch(tasks=None, importance=None):
        return api.calendar(None, weeks=1, kind="economic", weekly_feed=True, status=None,
                            importance=importance, country=None, ticker=None, background_tasks=tasks)

    return feed, fetch


def test_weekly_unknown_indicators_and_korean_week(weekly):
    feed, fetch = weekly
    row = dict(country="USD", date="2024-12-29T20:00:00-05:00", impact="Medium")
    feed.return_value.json.return_value = [
        *[dict(row, title=f"New {i}") for i in range(30)],
        dict(row, title="New 0", actual=0), dict(row, title="New 0"),
        dict(row, title="Other", country="CAD"),
        dict(row, title="Next week", date="2025-01-05T20:00:00-05:00"),
    ]
    rows = fetch(api.BackgroundTasks())
    assert len(rows) == 30
    assert rows[0]["event_date"] == "2024-12-30"
    assert rows[0]["actual"] == "0"
    assert fetch(importance="high") == []
    assert feed.call_count == 1


def test_weekly_document_without_numeric_actual(weekly, monkeypatch):
    feed, fetch = weekly
    feed.return_value.json.return_value = [
        dict(country="USD", date="2025-01-01T14:00:00-05:00", title="FOMC Meeting Minutes")
    ]
    link = "https://www.federalreserve.gov/monetarypolicy/fomcminutes20241211.htm"
    verifier = Mock(return_value={"status": "reported", "actual_source_url": link})
    monkeypatch.setattr(clients, "collect_official_actual", verifier)
    tasks = api.BackgroundTasks()
    assert fetch(tasks)[0]["verification_pending"]
    task, = tasks.tasks
    task.func(*task.args)
    task.func(*task.args)
    row, = fetch(api.BackgroundTasks())
    assert row["status"] == "reported" and row["actual"] is None
    assert row["actual_source_url"] == link
    assert verifier.call_count == 1


def test_weekly_unavailable_is_not_empty_and_has_cooldown(weekly):
    feed, fetch = weekly
    feed.side_effect = TimeoutError
    assert fetch().status_code == 503
    assert fetch().status_code == 503
    assert feed.call_count == 1


def test_calendar_failure_is_not_cached_and_recovers(live_calendar, monkeypatch):
    save = Mock()
    monkeypatch.setattr(api, "save_response_cache", save)
    live_calendar.side_effect = [TimeoutError(), [{"ticker": "ABC", "report_date": "2026-12-30"}]]
    response = _calendar_request()
    assert response.status_code == 503
    assert b"earnings_unavailable" in response.body
    save.assert_not_called()
    assert _calendar_request()[0]["ticker"] == "ABC"


@pytest.mark.parametrize("restart", [False, True])
def test_calendar_snapshot_is_scoped_to_week_and_filter(live_calendar, monkeypatch, restart):
    snapshots = {}

    def save(*, cache_key, payload, ttl_s):
        if cache_key.startswith("last:"):
            snapshots[cache_key] = payload

    monkeypatch.setattr(api, "save_response_cache", save)
    monkeypatch.setattr(api, "load_response_cache", lambda cache_key: snapshots.get(cache_key))
    monkeypatch.setattr(api, "EARNINGS_CACHE_TTL_S", 0)
    live_calendar.return_value = [{"ticker": "ABC", "report_date": "2026-12-30"}]
    expected = _calendar_request(ticker="ABC")
    assert expected[0]["ticker"] == "ABC"
    if restart:
        monkeypatch.setattr(api, "_calendar_cache", TTLCache())
    else:
        monkeypatch.setattr(api, "load_response_cache", lambda **kwargs: None)
    monkeypatch.setattr(api, "save_response_cache", Mock())
    live_calendar.side_effect = TimeoutError()
    assert _calendar_request(ticker="ABC") == expected
    assert _calendar_request(ticker="XYZ").status_code == 503
    monkeypatch.setattr(api, "get_logical_today", lambda: date(2027, 1, 4))
    assert _calendar_request(ticker="ABC").status_code == 503
    api.save_response_cache.assert_not_called()


def test_calendar_coalesces_concurrent_requests_for_same_key(calendar_api, monkeypatch):
    provider_entered = threading.Event()
    release_provider = threading.Event()
    duplicate_provider_call = threading.Event()
    second_started = threading.Event()
    calls = []

    def _fetch_earnings(limit=None):
        calls.append(1)
        if len(calls) >= 2:
            duplicate_provider_call.set()
        provider_entered.set()
        release_provider.wait(timeout=2)
        return []

    def _second_request():
        second_started.set()
        return _calendar_request()

    monkeypatch.setattr(api, "_fetch_earnings_items", _fetch_earnings)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(_calendar_request)
        assert provider_entered.wait(timeout=2)
        second = executor.submit(_second_request)
        assert second_started.wait(timeout=2)
        assert not duplicate_provider_call.wait(timeout=0.2)
        release_provider.set()
        assert first.result(timeout=2) == []
        assert second.result(timeout=2) == []

    assert len(calls) == 1


def test_calendar_releases_singleflight_lock_after_failure(calendar_api, monkeypatch):
    calls = []

    def _fetch_earnings(_limit):
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutError("provider timeout")
        return []

    monkeypatch.setattr(api, "_fetch_earnings_items", _fetch_earnings)

    with pytest.raises(TimeoutError, match="provider timeout"):
        _calendar_request()

    assert _calendar_request() == []
    assert len(calls) == 2


def test_calendar_allows_different_keys_to_fetch_concurrently(calendar_api, monkeypatch):
    first_ticker = "AAPL"
    first_key = f"calendar:v5:w1:k=:s=:c=:i=:t={first_ticker}"
    first_index = hash(first_key) % len(api._calendar_locks)
    second_ticker = next(
        ticker
        for ticker in (f"T{index}" for index in range(256))
        if hash(f"calendar:v5:w1:k=:s=:c=:i=:t={ticker}") % len(api._calendar_locks) != first_index
    )
    barrier = threading.Barrier(2)
    concurrent_fetch = threading.Event()

    def _fetch_earnings(limit=None):
        try:
            barrier.wait(timeout=0.5)
            concurrent_fetch.set()
        except threading.BrokenBarrierError:
            pass
        return []

    monkeypatch.setattr(api, "_fetch_earnings_items", _fetch_earnings)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(_calendar_request, ticker=first_ticker)
        second = executor.submit(_calendar_request, ticker=second_ticker)
        assert first.result(timeout=2) == []
        assert second.result(timeout=2) == []

    assert concurrent_fetch.is_set()
