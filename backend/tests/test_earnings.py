from __future__ import annotations

# pyright: basic, reportMissingImports=false

import threading
from datetime import date

import pytest

import backend.clients as clients


class _FakeResponse:
    def __init__(self, *, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def test_sec_company_filings_url_uses_cik_mapping(monkeypatch):
    monkeypatch.setattr(clients, "_limiter_acquire", lambda *_args, **_kwargs: None)

    def _fake_get(_url, *, headers, timeout):
        assert "User-Agent" in headers
        assert timeout
        return _FakeResponse(
            status_code=200,
            payload={
                "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
                "1": {"cik_str": 1067983, "ticker": "BRK-B", "title": "Berkshire Hathaway Inc."},
            },
        )

    monkeypatch.setattr(clients.requests, "get", _fake_get)

    url = clients.sec_company_filings_url(ticker="AAPL", form_type="8-K")
    assert url is not None
    assert "CIK=0000320193" in url
    assert "type=8-K" in url

    url2 = clients.sec_company_filings_url(ticker="brk.b", form_type="8-K")
    assert url2 is not None
    assert "CIK=0001067983" in url2


@pytest.mark.parametrize("data", [
    {"rows": []},
    {"rows": None, "totalRecords": 0},
    {"rows": None, "totalRecords": "0"},
])
def test_confirmed_empty_earnings_calendar(monkeypatch, data):
    monkeypatch.setattr(clients, "_limiter_acquire", lambda *args: None)
    response = _FakeResponse(status_code=200, payload={"data": data})
    monkeypatch.setattr(clients.requests, "get", lambda *args, **kwargs: response)
    assert clients.nasdaq_get_earnings_for_date(date(2026, 3, 11)) == []


@pytest.mark.parametrize("data", [
    None, {}, {"rows": None}, {"rows": "invalid"}, {"rows": [None]},
    {"rows": [], "totalRecords": 1},
])
def test_malformed_earnings_response_is_not_empty_success(monkeypatch, data):
    monkeypatch.setattr(clients, "_limiter_acquire", lambda *args: None)
    response = _FakeResponse(status_code=200, payload={"data": data})
    monkeypatch.setattr(clients.requests, "get", lambda *args, **kwargs: response)
    with pytest.raises(clients.EarningsCollectionError):
        clients.nasdaq_get_earnings_for_date(date(2026, 3, 11))


@pytest.mark.parametrize("failed_days", [{2}, set(range(5))])
def test_strict_earnings_rejects_partial_and_total_failure(monkeypatch, failed_days):
    def fetch(day, **kwargs):
        if day.weekday() in failed_days:
            raise TimeoutError("Nasdaq timeout")
        return [{"ticker": "ABC", "report_date": day.isoformat()}]

    monkeypatch.setattr(clients, "nasdaq_get_earnings_for_date", fetch)
    monkeypatch.setattr(clients, "get_logical_today", lambda: date(2026, 3, 11))
    with pytest.raises(clients.EarningsCollectionError) as caught:
        clients.get_weekly_earnings(limit=6, include_links=False, require_complete=True)
    assert isinstance(caught.value.__cause__, TimeoutError)
    if len(failed_days) == 1:
        assert "2026-03-11" in str(caught.value)


def test_nasdaq_get_earnings_for_date_reported(monkeypatch):
    monkeypatch.setattr(clients, "_limiter_acquire", lambda *_args, **_kwargs: None)

    def _fake_get(_url, *, headers, timeout):
        assert "User-Agent" in headers
        assert timeout
        return _FakeResponse(
            status_code=200,
            payload={
                "data": {
                    "rows": [
                        {
                            "symbol": "ABCD",
                            "name": "ABCD Corp",
                            "time": "time-after-hours",
                            "epsForecast": "$1.23",
                            "eps": "$1.30",
                            "revenueForecast": "$2.40B",
                            "revenue": "$2.55B",
                            "surprise": "5.69%",
                        }
                    ]
                }
            },
        )

    monkeypatch.setattr(clients.requests, "get", _fake_get)

    items = clients.nasdaq_get_earnings_for_date(date(2026, 3, 11))
    assert len(items) == 1
    it = items[0]
    assert it["ticker"] == "ABCD"
    assert it["company"] == "ABCD Corp"
    assert it["release_time"] == "After Hours"
    assert it["eps_estimate"] == "$1.23"
    assert it["eps_actual"] == "$1.30"
    assert it["revenue_estimate"] == "$2.40B"
    assert it["revenue_actual"] == "$2.55B"
    assert it["status"] == "reported"
    assert it["report_date"] == "2026-03-11"
    assert it["source"] == "nasdaq"
    assert it["transcript_search_url"] == "https://seekingalpha.com/symbol/ABCD/earnings/transcripts"


def test_nasdaq_get_earnings_for_date_upcoming(monkeypatch):
    monkeypatch.setattr(clients, "_limiter_acquire", lambda *_args, **_kwargs: None)

    def _fake_get(_url, *, headers, timeout):
        assert "User-Agent" in headers
        assert timeout
        return _FakeResponse(
            status_code=200,
            payload={
                "data": {
                    "rows": [
                        {
                            "symbol": "EFGH",
                            "name": "EFGH Inc.",
                            "time": "time-pre-market",
                            "epsForecast": "$0.50",
                            "lastYearRptDt": "3/12/2025",
                            "lastYearEPS": "$0.42",
                        }
                    ]
                }
            },
        )

    monkeypatch.setattr(clients.requests, "get", _fake_get)

    items = clients.nasdaq_get_earnings_for_date(date(2026, 3, 12))
    assert len(items) == 1
    it = items[0]
    assert it["ticker"] == "EFGH"
    assert it["release_time"] == "Before Market Open"
    assert it["eps_actual"] is None
    assert it["status"] == "upcoming"
    assert it["last_year_report_date"] == "3/12/2025"
    assert it["last_year_eps"] == "$0.42"
    assert it["transcript_search_url"] == "https://seekingalpha.com/symbol/EFGH/earnings/transcripts"


def test_weekly_earnings_merges_marketbeat_revenue_estimate(monkeypatch):
    nasdaq_item = {
        "ticker": "ABCD",
        "company": "ABCD Corp",
        "eps_estimate": "$1.23",
        "eps_actual": "$1.30",
        "revenue_estimate": None,
        "revenue_actual": None,
        "status": "reported",
    }
    marketbeat_item = {
        "ticker": "ABCD",
        "revenue_estimate": "$2.40B",
        "revenue_actual": "$2.55B",
        "eps_estimate": "$1.20",
        "eps_actual": "$1.30",
        "status": "reported",
    }

    monkeypatch.setattr(clients, "nasdaq_get_weekly_earnings", lambda: [dict(nasdaq_item)])
    monkeypatch.setattr(clients, "marketbeat_get_weekly_earnings", lambda: [dict(marketbeat_item)])

    items = clients.get_weekly_earnings()
    assert len(items) == 1
    assert items[0]["revenue_estimate"] == "$2.40B"
    assert items[0]["revenue_actual"] == "$2.55B"


def test_nasdaq_economic_calendar_sets_status_and_importance(monkeypatch):
    monkeypatch.setattr(clients, "_limiter_acquire", lambda *_args, **_kwargs: None)

    def _fake_get(_url, *, headers, timeout):
        assert "User-Agent" in headers
        assert timeout
        return _FakeResponse(
            status_code=200,
            payload={
                "data": {
                    "rows": [
                        {
                            "gmt": "08:30",
                            "country": "United States",
                            "eventName": "Consumer Price Index",
                            "actual": " ",
                            "consensus": "0.2%",
                            "previous": "0.1%",
                        }
                    ]
                }
            },
        )

    monkeypatch.setattr(clients.requests, "get", _fake_get)

    items = clients.nasdaq_get_economic_calendar_for_date(date(2026, 3, 12))
    assert len(items) == 1
    assert items[0]["status"] == "upcoming"
    assert items[0]["importance"] == "high"
    assert items[0]["actual"] is None
    assert items[0]["consensus"] == "0.2%"


def test_limited_weekly_earnings_fetches_days_concurrently(monkeypatch):
    barrier = threading.Barrier(2)
    concurrent_fetch = threading.Event()
    monkeypatch.setenv("CALENDAR_FETCH_WORKERS", "2")

    def _fake_fetch(report_date, **_kwargs):
        try:
            barrier.wait(timeout=0.5)
            concurrent_fetch.set()
        except threading.BrokenBarrierError:
            pass
        return [{"ticker": report_date.isoformat(), "report_date": report_date.isoformat(), "status": "upcoming"}]

    monkeypatch.setattr(clients, "nasdaq_get_earnings_for_date", _fake_fetch)

    items = clients.nasdaq_get_weekly_earnings(anchor_date=date(2026, 3, 11), limit=2, include_links=False)

    assert concurrent_fetch.is_set()
    assert len(items) == 2


def test_limited_weekly_economic_calendar_fetches_days_concurrently(monkeypatch):
    barrier = threading.Barrier(2)
    concurrent_fetch = threading.Event()
    monkeypatch.setenv("CALENDAR_FETCH_WORKERS", "2")

    def _fake_fetch(report_date):
        try:
            barrier.wait(timeout=0.5)
            concurrent_fetch.set()
        except threading.BrokenBarrierError:
            pass
        return [{"event": report_date.isoformat(), "event_date": report_date.isoformat(), "status": "upcoming"}]

    monkeypatch.setattr(clients, "nasdaq_get_economic_calendar_for_date", _fake_fetch)

    items = clients.nasdaq_get_weekly_economic_calendar(anchor_date=date(2026, 3, 11), limit=2)

    assert concurrent_fetch.is_set()
    assert len(items) == 2


def test_limited_weekly_earnings_keeps_partial_results(monkeypatch):
    def _fake_fetch(report_date, **_kwargs):
        if report_date == date(2026, 3, 11):
            raise TimeoutError("provider timeout")
        return [{"ticker": "OK", "report_date": report_date.isoformat(), "status": "upcoming"}]

    monkeypatch.setattr(clients, "nasdaq_get_earnings_for_date", _fake_fetch)

    items = clients.nasdaq_get_weekly_earnings(anchor_date=date(2026, 3, 11), limit=2, include_links=False)

    assert len(items) == 2
    assert all(item["ticker"] == "OK" for item in items)


def test_limited_weekly_economic_calendar_allows_empty_results(monkeypatch):
    monkeypatch.setattr(clients, "nasdaq_get_economic_calendar_for_date", lambda _report_date: [])

    items = clients.nasdaq_get_weekly_economic_calendar(anchor_date=date(2026, 3, 11), limit=2)

    assert items == []


def test_seekingalpha_transcripts_url_preserves_colon():
    url = clients.seekingalpha_transcripts_url("tsla:ca")
    assert url == "https://seekingalpha.com/symbol/TSLA:CA/earnings/transcripts"
