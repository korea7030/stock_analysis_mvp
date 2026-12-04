import asyncio
import json

import pytest
from fastapi import Request

from backend import api


async def _stream_events(ticker, form):
    response = await api.analyze_stream(Request({"type": "http"}), ticker=ticker, form=form)
    assert response.status_code == 200
    assert response.media_type == "text/event-stream"
    body = "".join([chunk async for chunk in response.body_iterator])
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]


def _unexpected_lookup(*args, **kwargs):
    pytest.fail("Unexpected analysis or cache lookup")


@pytest.mark.parametrize(("ticker", "form"), [("@@@@", "10-Q"), ("AAPL", "INVALID")])
def test_stream_validation_error_is_delivered(ticker, form, monkeypatch):
    monkeypatch.setattr(api, "_load_analyze_cache", _unexpected_lookup)
    event, = asyncio.run(_stream_events(ticker, form))
    assert event["type"] == "error"
    assert event["code"] == "validation_error"
    assert event["message"]


def test_cached_stream_still_returns_progress_and_result(monkeypatch):
    cached = {"meta": {"ticker": "AAPL"}, "metrics": {"revenue": {"current": 1}}}
    monkeypatch.setattr(api, "_load_analyze_cache", lambda key: cached)
    monkeypatch.setattr(api, "_prepare_cached_analyze_payload", lambda payload, **kwargs: payload)
    monkeypatch.setattr(api, "run_analysis", _unexpected_lookup)

    progress, result = asyncio.run(_stream_events("AAPL", "10-Q"))
    assert progress["type"] == "progress"
    assert result == {"type": "result", "data": cached}


@pytest.mark.parametrize(
    ("error", "status", "code", "message_part"),
    [
        (ValueError("Ticker 'ZZZXQ' is invalid and cannot be mapped to a CIK. "
                    "Please enter a valid ticker or CIK."), 404, "not_found", "종목"),
        (ValueError("Could not find filing for ZZZXQ"), 404, "not_found", "보고서"),
        (TimeoutError("SEC timed out"), 500, "internal_error", None),
        (ValueError("Invalid SEC response"), 500, "internal_error", None),
    ],
    ids=["unknown-ticker", "missing-filing", "sec-timeout", "other-value-error"],
)
def test_analyze_and_stream_distinguish_missing_data_from_errors(
    error, status, code, message_part, monkeypatch,
):
    def fail_analysis(*args, **kwargs):
        raise error

    monkeypatch.setattr(api, "_load_analyze_cache", lambda key: None)
    monkeypatch.setattr(api, "_check_analyze_rate_limit", lambda *args, **kwargs: None)
    monkeypatch.setattr(api, "_check_analyze_rate_limit_payload", lambda *args, **kwargs: None)
    monkeypatch.setattr(api, "run_analysis", fail_analysis)

    response = asyncio.run(api.analyze(Request({"type": "http"}), ticker="ZZZXQ", form="10-Q"))
    ordinary = json.loads(response.body)
    streamed, = asyncio.run(_stream_events("ZZZXQ", "10-Q"))
    assert response.status_code == streamed["status"] == status
    assert ordinary["code"] == streamed["code"] == code
    assert streamed["type"] == "error"
    if message_part:
        assert message_part in ordinary["message"]
        assert message_part in streamed["message"]
