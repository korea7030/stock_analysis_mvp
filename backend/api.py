from __future__ import annotations

import os
import re
import json
import queue
import threading
import concurrent.futures
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

from backend.analyzer import run_analysis
from backend.clients import EarningsCollectionError, get_logical_today, get_sec_downloader, sec_get_filing_metadatas
from backend.cache import TTLCache
from backend.rate_limiter import SlidingWindowRateLimiter
from backend.models import (
    AnalyzeMeta,
    AnalyzeMetrics,
    AnalyzeResponse,
    AnalyzeSections,
    AnalyzeTables,
    AiSummaryResponse,
    ApiError,
    EarningsItem,
    MetricHistoryEntry,
    MetricHistoryResponse,
)
from backend.postgres_store import (
    load_metric_history,
    load_response_cache,
    save_metric_history,
    save_response_cache,
)

try:
    from backend.analyzer import get_marketbeat_earnings
except ImportError:
    get_marketbeat_earnings = None


load_dotenv(Path(__file__).resolve().parents[1] / ".env")

app = FastAPI(
    title="SEC Filing Analyzer API",
    version="1.0.0"
)


EARNINGS_CACHE_TTL_S = int(os.getenv("EARNINGS_CACHE_TTL_S", "21600"))
ANALYZE_CACHE_TTL_S = int(os.getenv("ANALYZE_CACHE_TTL_S", "43200"))
ANALYZE_CACHE_VALIDATE_LATEST = os.getenv("ANALYZE_CACHE_VALIDATE_LATEST", "true").lower() not in {"0", "false", "no"}

_earnings_cache: TTLCache[list[dict[str, Any]]] = TTLCache()
_earnings_last_success: list[dict[str, Any]] | None = None
_calendar_cache: TTLCache[list[dict[str, Any]]] = TTLCache()
_calendar_locks = tuple(threading.Lock() for _ in range(64))
_ff_lock = threading.Lock()
_ff_cache: TTLCache[list[dict[str, Any]]] = TTLCache()
_analyze_cache: TTLCache[dict[str, Any]] = TTLCache()
_rate_limiter = SlidingWindowRateLimiter()

RATE_LIMIT_ENABLED = os.getenv("RATE_LIMIT_ENABLED", "true").lower() not in {"0", "false", "no"}
ANALYZE_IP_LIMIT = int(os.getenv("ANALYZE_IP_LIMIT", "20"))
ANALYZE_IP_WINDOW_S = int(os.getenv("ANALYZE_IP_WINDOW_S", "3600"))
ANALYZE_TICKER_LIMIT = int(os.getenv("ANALYZE_TICKER_LIMIT", "8"))
ANALYZE_TICKER_WINDOW_S = int(os.getenv("ANALYZE_TICKER_WINDOW_S", "900"))
SUMMARY_IP_LIMIT = int(os.getenv("SUMMARY_IP_LIMIT", "10"))
SUMMARY_IP_WINDOW_S = int(os.getenv("SUMMARY_IP_WINDOW_S", "86400"))
SUMMARY_TICKER_LIMIT = int(os.getenv("SUMMARY_TICKER_LIMIT", "3"))
SUMMARY_TICKER_WINDOW_S = int(os.getenv("SUMMARY_TICKER_WINDOW_S", "86400"))
CALENDAR_IP_LIMIT = int(os.getenv("CALENDAR_IP_LIMIT", "120"))
CALENDAR_IP_WINDOW_S = int(os.getenv("CALENDAR_IP_WINDOW_S", "600"))

raw_origins = os.getenv("ALLOWED_ORIGINS", "")
origins = [o.strip() for o in raw_origins.split(",") if o.strip()]
if not origins:
    origins = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
    print("[CORS] ALLOWED_ORIGINS not set; defaulting to localhost dev origins")

print(f"[CORS] allow_origins={origins}")

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Economic-Failed-Dates", "X-Earnings-Failed-Dates"],
)


def _exhibit_options(form: str, accession_number: str | None, document: str | None) -> dict[str, str]:
    if accession_number is None and document is None:
        return {}
    if (form != "8-K" or not accession_number or not document
            or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession_number)
            or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,190}\.html?", document)):
        raise ValueError("8-K 공시번호와 HTML 첨부 파일명을 함께 지정하세요.")
    return {"accession_number": accession_number, "document": document}


@app.get(
    "/analyze",
    response_model=AnalyzeResponse,
    response_model_exclude_none=True,
    responses={404: {"model": ApiError}, 422: {"model": ApiError}, 500: {"model": ApiError}},
)
async def analyze(
    request: Request,
    ticker: str = Query(...),
    form: str = Query("10-Q"),
    accession_number: Optional[str] = None,
    document: Optional[str] = None,
):
    """
    예시 요청:
    GET /analyze?ticker=AAPL&form=10-Q
    """
    try:
        normalized_ticker = _normalize_ticker(ticker)
        normalized_form = _normalize_form(form)
        exhibit = _exhibit_options(normalized_form, accession_number, document)
    except ValueError as validation_error:
        return _error_response(
            status_code=422,
            code="validation_error",
            message=str(validation_error),
        )

    cache_key = f"analyze:{normalized_ticker}:{normalized_form}"
    if exhibit:
        cache_key += f":exhibit:{accession_number}:{document}"
    cached_payload = _load_analyze_cache(cache_key)
    if cached_payload is not None and not exhibit:
        cached_payload = _prepare_cached_analyze_payload(
            cached_payload,
            ticker=normalized_ticker,
            form=normalized_form,
            cache_key=cache_key,
        )
    if cached_payload is not None:
        if not _has_financial_data(cached_payload):
            return _error_response(
                status_code=422,
                code="no_financial_data",
                message="해당 보고서에는 재무제표/지표 데이터가 없습니다. 다른 보고서를 선택해 주세요.",
            )
        print(f"[cache] kind=analyze cache_hit=true key={cache_key}")
        return cached_payload

    rate_limit_response = _check_analyze_rate_limit(
        request,
        ticker=normalized_ticker,
        form=normalized_form,
    )
    if rate_limit_response is not None:
        return rate_limit_response

    print(f"[cache] kind=analyze cache_hit=false key={cache_key}")

    try:
        schema = run_analysis(normalized_ticker, normalized_form, **exhibit)

        response_model = _build_analyze_response_model(schema, normalized_ticker, normalized_form)
        response_payload = _model_to_dict(response_model)

        if not _has_financial_data(schema):
            return _error_response(
                status_code=422,
                code="no_financial_data",
                message="해당 보고서에는 재무제표/지표 데이터가 없습니다. 다른 보고서를 선택해 주세요.",
            )

        _save_analyze_cache(cache_key, response_payload)
        if not exhibit:
            _save_metrics_to_history(normalized_ticker, normalized_form, schema)
        return response_payload

    except LookupError as e:
        if exhibit and type(e) is LookupError:
            return _error_response(status_code=404, code="not_found", message=str(e))
        raise
    except ValueError as e:
        message = str(e)
        if _is_unmapped_ticker(e, normalized_ticker):
            return _error_response(
                status_code=404,
                code="not_found",
                message="해당 종목을 찾을 수 없습니다",
            )
        if "Could not find any filings" in message or "Could not find filing for" in message:
            return _error_response(
                status_code=404,
                code="not_found",
                message="해당 보고서를 찾을 수 없습니다",
                details=message,
            )
        return _error_response(
            status_code=500,
            code="internal_error",
            message="Analysis failed",
            details=message,
        )
    except Exception as e:
        return _error_response(
            status_code=500,
            code="internal_error",
            message="Analysis failed",
            details=str(e),
        )


@app.get(
    "/analyze/history",
    response_model=MetricHistoryResponse,
    response_model_exclude_none=True,
    responses={422: {"model": ApiError}},
)
async def analyze_history(
    request: Request,
    ticker: str = Query(...),
    form: str = Query("10-Q"),
    limit: int = Query(8, ge=1, le=20),
):
    rate_limit_response = _check_rate_limit(
        request,
        bucket="history",
        limit=CALENDAR_IP_LIMIT,
        window_s=CALENDAR_IP_WINDOW_S,
        message="조회 요청이 많습니다. 잠시 후 다시 시도해 주세요.",
    )
    if rate_limit_response is not None:
        return rate_limit_response

    try:
        normalized_ticker = _normalize_ticker(ticker)
        normalized_form = _normalize_form(form)
    except ValueError as validation_error:
        return _error_response(status_code=422, code="validation_error", message=str(validation_error))

    rows = load_metric_history(ticker=normalized_ticker, form=normalized_form, limit=limit)
    rows_asc = list(reversed(rows))

    entries = []
    for row in rows_asc:
        raw_metrics = row.get("metrics") or {}
        metrics = AnalyzeMetrics(**raw_metrics) if raw_metrics else None
        entries.append(
            MetricHistoryEntry(
                period_end=row["period_end"],
                filing_date=row.get("filing_date"),
                accession_number=row.get("accession_number"),
                source_url=row.get("source_url"),
                metrics=metrics,
            )
        )

    return MetricHistoryResponse(ticker=normalized_ticker, form=normalized_form, history=entries)


_summary_cache: TTLCache[str] = TTLCache()
SUMMARY_CACHE_TTL_S = int(os.getenv("SUMMARY_CACHE_TTL_S", "86400"))


@app.get(
    "/analyze/summary",
    response_model=AiSummaryResponse,
    responses={422: {"model": ApiError}, 500: {"model": ApiError}},
)
async def analyze_summary(
    request: Request,
    ticker: str = Query(...),
    form: str = Query("10-Q"),
):
    try:
        normalized_ticker = _normalize_ticker(ticker)
        normalized_form = _normalize_form(form)
    except ValueError as validation_error:
        return _error_response(status_code=422, code="validation_error", message=str(validation_error))

    rate_limit_response = _check_summary_rate_limit(
        request,
        ticker=normalized_ticker,
        form=normalized_form,
    )
    if rate_limit_response is not None:
        return rate_limit_response

    cache_key = f"summary:{normalized_ticker}:{normalized_form}"
    cached = _summary_cache.get(cache_key)
    if cached is not None:
        return AiSummaryResponse(ticker=normalized_ticker, form=normalized_form, summary=cached)
    cached_summary_payload = load_response_cache(cache_key=cache_key)
    if cached_summary_payload is not None:
        summary = str(cached_summary_payload.get("summary") or "")
        if summary:
            _summary_cache.set(cache_key, summary, SUMMARY_CACHE_TTL_S)
            return AiSummaryResponse(
                ticker=normalized_ticker,
                form=normalized_form,
                period_end=cached_summary_payload.get("period_end"),
                summary=summary,
            )

    analyze_cached = _load_analyze_cache(f"analyze:{normalized_ticker}:{normalized_form}")
    if analyze_cached is None:
        return _error_response(
            status_code=422,
            code="no_analysis",
            message="먼저 /analyze를 실행해 주세요.",
        )

    try:
        from backend.ai_summary import generate_summary
        meta = analyze_cached.get("meta") or {}
        metrics = analyze_cached.get("metrics") or {}
        summary = generate_summary(
            ticker=normalized_ticker,
            form=normalized_form,
            meta=meta,
            metrics=metrics,
        )
        _summary_cache.set(cache_key, summary, SUMMARY_CACHE_TTL_S)
        period_end = meta.get("period_end")
        save_response_cache(
            cache_key=cache_key,
            payload={"summary": summary, "period_end": period_end},
            ttl_s=SUMMARY_CACHE_TTL_S,
        )
        return AiSummaryResponse(
            ticker=normalized_ticker,
            form=normalized_form,
            period_end=period_end,
            summary=summary,
        )
    except Exception as e:
        return _error_response(status_code=500, code="ai_error", message=str(e))


@app.get("/analyze/stream")
async def analyze_stream(
    request: Request,
    ticker: str = Query(...),
    form: str = Query("10-Q"),
    accession_number: Optional[str] = None,
    document: Optional[str] = None,
):
    try:
        normalized_ticker = _normalize_ticker(ticker)
        normalized_form = _normalize_form(form)
        exhibit = _exhibit_options(normalized_form, accession_number, document)
    except ValueError as validation_error:
        payload = json.dumps({"type": "error", "code": "validation_error", "message": str(validation_error)})

        async def _validation_err():
            yield f"data: {payload}\n\n"
        return StreamingResponse(_validation_err(), media_type="text/event-stream")

    cache_key = f"analyze:{normalized_ticker}:{normalized_form}"
    if exhibit:
        cache_key += f":exhibit:{accession_number}:{document}"
    cached_payload = _load_analyze_cache(cache_key)
    if cached_payload is not None and not exhibit:
        cached_payload = _prepare_cached_analyze_payload(
            cached_payload,
            ticker=normalized_ticker,
            form=normalized_form,
            cache_key=cache_key,
        )
    if cached_payload is not None:
        if not _has_financial_data(cached_payload):
            async def _no_data_cached():
                payload = json.dumps({"type": "error", "code": "no_financial_data", "message": "해당 보고서에는 재무제표/지표 데이터가 없습니다. 다른 보고서를 선택해 주세요."})
                yield f"data: {payload}\n\n"
            return StreamingResponse(_no_data_cached(), media_type="text/event-stream")

        async def _cached():
            yield f"data: {json.dumps({'type': 'progress', 'message': '캐시에서 로드 중...'})}\n\n"
            yield f"data: {json.dumps({'type': 'result', 'data': cached_payload})}\n\n"
        return StreamingResponse(_cached(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    rate_limit_error = _check_analyze_rate_limit_payload(
        request,
        ticker=normalized_ticker,
        form=normalized_form,
    )
    if rate_limit_error is not None:
        async def _rate_limited():
            yield f"data: {json.dumps(rate_limit_error)}\n\n"
        return StreamingResponse(
            _rate_limited(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    event_queue: queue.Queue[dict[str, Any]] = queue.Queue()

    def _run() -> None:
        try:
            def _on_progress(msg: str) -> None:
                event_queue.put({"type": "progress", "message": msg})

            schema = run_analysis(normalized_ticker, normalized_form, progress_cb=_on_progress, **exhibit)
            event_queue.put({"type": "_schema", "schema": schema})
        except Exception as exc:
            event_queue.put({"type": "_error", "exc": exc})

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()

    async def _stream():
        while True:
            try:
                event = event_queue.get(timeout=0.1)
            except queue.Empty:
                if not thread.is_alive():
                    break
                yield ": keep-alive\n\n"
                continue

            if event["type"] == "progress":
                yield f"data: {json.dumps({'type': 'progress', 'message': event['message']})}\n\n"

            elif event["type"] == "_error":
                exc = event["exc"]
                message = str(exc)
                if exhibit and type(exc) is LookupError:
                    code, status = "not_found", 404
                elif _is_unmapped_ticker(exc, normalized_ticker):
                    code, status = "not_found", 404
                    message = "해당 종목을 찾을 수 없습니다"
                elif "Could not find any filings" in message or "Could not find filing for" in message:
                    code, status = "not_found", 404
                    message = "해당 보고서를 찾을 수 없습니다"
                else:
                    code, status = "internal_error", 500
                yield f"data: {json.dumps({'type': 'error', 'code': code, 'status': status, 'message': message})}\n\n"
                break

            elif event["type"] == "_schema":
                schema = event["schema"]
                response_model = _build_analyze_response_model(schema, normalized_ticker, normalized_form)
                response_payload = _model_to_dict(response_model)

                if not _has_financial_data(schema):
                    yield f"data: {json.dumps({'type': 'error', 'code': 'no_financial_data', 'status': 422, 'message': '해당 보고서에는 재무제표/지표 데이터가 없습니다. 다른 보고서를 선택해 주세요.'})}\n\n"
                    break

                _save_analyze_cache(cache_key, response_payload)
                if not exhibit:
                    _save_metrics_to_history(normalized_ticker, normalized_form, schema)
                yield f"data: {json.dumps({'type': 'result', 'data': response_payload})}\n\n"
                break

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/")
async def root():
    return {"message": "SEC Analyzer API is running"}


@app.get("/health")
@app.get("/kaithhealthcheck")
@app.get("/kaithheathcheck")
async def health():
    return {"status": "ok"}


@app.get(
    "/earnings",
    response_model=list[EarningsItem],
    response_model_exclude_none=True,
    responses={500: {"model": ApiError}},
)
def earnings(request: Request):
    global _earnings_last_success
    rate_limit_response = _check_rate_limit(
        request,
        bucket="earnings",
        limit=CALENDAR_IP_LIMIT,
        window_s=CALENDAR_IP_WINDOW_S,
        message="실적 조회 요청이 많습니다. 잠시 후 다시 시도해 주세요.",
    )
    if rate_limit_response is not None:
        return rate_limit_response

    cache_key = "earnings"
    cached_payload = _earnings_cache.get(cache_key)
    if cached_payload is not None:
        print(f"[cache] kind=earnings cache_hit=true key={cache_key}")
        return cached_payload
    persistent_payload = load_response_cache(cache_key=cache_key)
    if isinstance(persistent_payload, list):
        _earnings_cache.set(cache_key, persistent_payload, EARNINGS_CACHE_TTL_S)
        _earnings_last_success = persistent_payload
        print(f"[cache] kind=earnings persistent_hit=true key={cache_key}")
        return persistent_payload

    print(f"[cache] kind=earnings cache_hit=false key={cache_key}")
    
    try:
        if get_marketbeat_earnings is None:
            payload: list[dict[str, Any]] = []
        else:
            payload = get_marketbeat_earnings() or []

        if not payload:
            empty_ttl_s = int(os.getenv("EARNINGS_EMPTY_TTL_S", "300"))
            if _earnings_last_success is not None:
                _earnings_cache.set(cache_key, _earnings_last_success, empty_ttl_s)
                print(f"[cache] kind=earnings cache_set=last_success ttl_s={empty_ttl_s} key={cache_key}")
                return _earnings_last_success
            _earnings_cache.set(cache_key, payload, empty_ttl_s)
            print(f"[cache] kind=earnings cache_set=empty ttl_s={empty_ttl_s} key={cache_key}")
            return payload

        _earnings_cache.set(cache_key, payload, EARNINGS_CACHE_TTL_S)
        save_response_cache(cache_key=cache_key, payload=payload, ttl_s=EARNINGS_CACHE_TTL_S)
        _earnings_last_success = payload
        return payload
    except Exception as e:
        print(f"[earnings] fetch_failed error={type(e).__name__}: {e}")
        error_ttl_s = int(os.getenv("EARNINGS_ERROR_TTL_S", "300"))
        if _earnings_last_success is not None:
            _earnings_cache.set(cache_key, _earnings_last_success, error_ttl_s)
            print(f"[cache] kind=earnings cache_set=last_success ttl_s={error_ttl_s} key={cache_key}")
            return _earnings_last_success
        payload: list[dict[str, Any]] = []
        _earnings_cache.set(cache_key, payload, error_ttl_s)
        print(f"[cache] kind=earnings cache_set=error ttl_s={error_ttl_s} key={cache_key}")
        return payload


_actual_cache: TTLCache[dict[str, str]] = TTLCache(max_entries=128)
_actual_locks = tuple(threading.Lock() for _ in range(16))


def _refresh_actual(key: str, event: str, start: datetime) -> None:
    from backend.clients import collect_official_actual

    with _actual_locks[hash(key) % len(_actual_locks)]:
        if _actual_cache.get(key) is not None:
            return
        _actual_cache.set(key, {}, 300)
    try:
        saved = load_response_cache(cache_key=key)
        if isinstance(saved, dict) and saved.get("status") == "reported":
            _actual_cache.set(key, saved, 86400)
            return
        result = collect_official_actual(event, start)
        if result:
            _actual_cache.set(key, result, 7 * 86400)
            save_response_cache(cache_key=key, payload=result, ttl_s=7 * 86400)
    except Exception as exc:
        print(f"[calendar] actual collection failed: {event} {type(exc).__name__}")


def _with_official_actuals(items: list[dict[str, Any]], tasks: BackgroundTasks | None) -> list[dict[str, Any]]:
    from backend.clients import official_report_key

    if tasks is None:
        return items
    output = []
    for item in items:
        event = official_report_key(str(item.get("event") or ""))
        if item.get("source") == "forexfactory" and not item.get("actual"):
            try:
                start = datetime.fromisoformat(str(item.get("start") or ""))
            except ValueError:
                start = None
            due = start and start.utcoffset() is not None and start <= datetime.now(start.tzinfo)
            if due and item.get("status") == "upcoming":
                item = {**item, "status": "unknown"}
            if due and event:
                key = f"official:v2:{event}:{int(start.timestamp())}"
                stored = _actual_cache.get(key)
                if stored is None:
                    tasks.add_task(_refresh_actual, key, event, start)
                elif stored.get("status") == "reported":
                    item = {**item, **stored}
                if not stored:
                    item = {**item, "verification_pending": True}
        output.append(item)
    return output


_ir_lock = threading.Lock()


def _refresh_ir(today: date) -> None:
    from backend import ir_calendar as ir

    key = f"ir:{today}"
    with _ir_lock:
        if _calendar_cache.get(key + ":busy") is not None:
            return
        _calendar_cache.set(key + ":busy", [], 900)
    week = today - timedelta(days=today.weekday())
    end = week + timedelta(days=6)
    rows = {r["ticker"]: r for r in _calendar_cache.get(key) or [] if r["status"] == "reported"}
    # Retry incomplete filings without losing verified values on a failed refresh.
    partial = {symbol: row for symbol, row in rows.items()
               if row.get("eps_actual") is None or row.get("revenue_actual") is None}
    for symbol in partial:
        del rows[symbol]
    try:
        notices, _ = ir.collect_ir_notices()
        for notice in sorted(notices, key=lambda n: n.published_at, reverse=True):
            if not week - timedelta(days=100) <= notice.published_at.date() <= end + timedelta(days=1):
                continue
            try:
                release = ir.extract_ir_release(notice)
                if not release or notice.ticker in rows or not week <= release.release_date <= end:
                    continue
                row = dict(ticker=notice.ticker, source="ir", source_url=notice.url,
                           report_date=release.release_date.isoformat(), status="upcoming")
                if release.release_date >= today:
                    rows[notice.ticker] = row
                if release.release_date <= today:
                    actual = ir.collect_sec_actual(release)
                    if actual and (actual.diluted_eps is not None or actual.revenue_usd is not None):
                        eps, revenue = actual.diluted_eps, actual.revenue_usd
                        rows[notice.ticker] = dict(row, status="reported", source="sec-xbrl",
                            accession=actual.accession, eps_basis="US-GAAP diluted" if eps is not None else None,
                            period_end=actual.period_end.isoformat(), filed=actual.filed.isoformat(),
                            eps_actual=str(eps) if eps is not None else None,
                            revenue_actual=f"${revenue:,}" if revenue is not None else None)
            except Exception as exc:
                print(f"[calendar] IR {notice.ticker}: {type(exc).__name__}")
        events, _ = ir.collect_ir_events()
        for event in events:
            if event.kind != "release":
                continue
            start = event.start
            timed = isinstance(start, datetime)
            local = start.astimezone(ir.ZoneInfo("America/New_York")) if timed else start
            day = local.date() if timed else local
            if today <= day <= end and (not timed or start > datetime.now(start.tzinfo)):
                rows.setdefault(event.ticker, dict(ticker=event.ticker, source="ir", source_url=event.url,
                    report_date=day.isoformat(), release_time=local.strftime("%H:%M ET") if timed else None,
                    status="upcoming"))
    except Exception as exc:
        print(f"[calendar] IR refresh: {type(exc).__name__}")
    for symbol, previous in partial.items():
        current = rows.get(symbol)
        if not current or current["status"] != "reported":
            rows[symbol] = previous
        elif (current["accession"], current["period_end"]) == (previous["accession"], previous["period_end"]):
            for field in ("eps_actual", "eps_basis", "revenue_actual"):
                if current.get(field) is None:
                    current[field] = previous.get(field)
    if rows:
        _calendar_cache.set(key, _normalize_earnings_items(list(rows.values())), 3600)


def _merge_weekly_earnings(*sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge normalized weekly batches, most authoritative first. Never splice metrics."""
    from backend.clients import _is_missing_text

    selected = {}
    separate = []
    for rows in sources:
        for row in rows:
            symbol = str(row.get("ticker") or "").strip().upper()
            status = row.get("status")
            if not symbol or status not in ("upcoming", "reported"):
                # Related filings are not release dates or results.
                separate.append(row)
                continue
            actual = status == "reported" and any(
                not _is_missing_text(row.get(field)) for field in ("eps_actual", "revenue_actual")
            )
            current = selected.get(symbol)
            if current is None or (actual and not current[0]):
                selected[symbol] = (actual, row)
            elif not actual and not current[0] and status == current[1]["status"] == "upcoming":
                # Retain a forecast batch only when it agrees with the issuer's date.
                previous = current[1]
                if not row.get("report_date") or row["report_date"] != previous.get("report_date"):
                    continue
                fields = ("eps_estimate", "revenue_estimate")
                if (all(_is_missing_text(previous.get(k)) for k in fields)
                        and any(not _is_missing_text(row.get(k)) for k in fields)):
                    selected[symbol] = (False, row)
    return [row for _, row in selected.values()] + separate


@app.get("/calendar", response_model=list[dict[str, Any]])
def calendar(
    request: Request,
    weeks: int = Query(1, ge=1, le=4),
    kind: Optional[str] = Query(None, description="earnings,economic"),
    status: Optional[str] = Query(None),
    country: Optional[str] = Query(None),
    importance: Optional[str] = Query(None),
    ticker: Optional[str] = Query(None),
    background_tasks: BackgroundTasks = None,
    weekly_feed: bool = False,
    include_filings: bool = False,
):
    rate_limit_response = _check_rate_limit(
        request,
        bucket="calendar",
        limit=CALENDAR_IP_LIMIT,
        window_s=CALENDAR_IP_WINDOW_S,
        message="캘린더 조회 요청이 많습니다. 잠시 후 다시 시도해 주세요.",
    )
    if rate_limit_response is not None:
        return rate_limit_response

    cache_key = f"calendar:v5:w{weeks}:k={kind or ''}:s={status or ''}:c={country or ''}:i={importance or ''}:t={ticker or ''}"
    cache_lock = _calendar_locks[hash(cache_key) % len(_calendar_locks)]
    today = get_logical_today()
    week = today - timedelta(days=today.weekday())
    cache_key = f"calendar:v8:{week.isoformat()}:{cache_key}"
    if include_filings and (weeks != 1 or _parse_csv_values(kind) != {"earnings"}):
        return _error_response(400, "invalid_query", "실적 관련 공시는 주간 실적 조회에서만 지원합니다.")

    if weekly_feed:
        if weeks != 1 or kind != "economic":
            return _error_response(400, "invalid_query", "주간 경제지표만 조회할 수 있습니다.")
        schedule = _weekly_schedule(week)
        if not schedule or get_logical_today() != today:
            return _error_response(503, "calendar_pending", "이번 주 경제지표 자료 준비 중입니다.")
        rows = _filter_calendar_items(
            _normalize_economic_items(schedule), start_date=week, end_date=week + timedelta(days=6),
            kind=kind, country=country, importance=importance, status=None, ticker=ticker,
        )
        rows.sort(key=lambda row: (row["event_date"], row.get("release_time") or "99:99", row["event"]))
        enriched = _with_official_actuals(rows, background_tasks)
        statuses = _parse_csv_values(status)
        return [row for row in enriched if not statuses or row["status"] in statuses]

    ir_rows = []
    if include_filings:
        key = f"ir:{today}"
        if background_tasks is not None and _calendar_cache.get(key + ":busy") is None:
            background_tasks.add_task(_refresh_ir, today)
        ir_rows = _filter_calendar_items(_calendar_cache.get(key) or [], start_date=week,
            end_date=week + timedelta(days=6), kind=kind, country=country, importance=importance,
            status=None, ticker=ticker)

    def present(rows):
        enriched = _with_official_actuals(rows, background_tasks)
        if include_filings:
            enriched = _merge_weekly_earnings(ir_rows, enriched)
        statuses = _parse_csv_values(status)
        if statuses:
            enriched = [row for row in enriched if str(row.get("status") or "").lower() in statuses]
        if statuses or ir_rows:
            cfg = _load_calendar_filter_config()
            total = int(cfg.get("desired_total", 23) or 23)
            if total > 0:
                return _cap_calendar_items(
                    enriched, desired_total=total, earnings_cap=int(cfg.get("earnings", 6) or 6)
                )
        return enriched

    cached_payload = _calendar_cache.get(cache_key)
    if cached_payload is not None:
        return present(cached_payload)
    persistent_payload = load_response_cache(cache_key=cache_key)
    if isinstance(persistent_payload, list):
        _calendar_cache.set(cache_key, persistent_payload, EARNINGS_CACHE_TTL_S)
        return present(persistent_payload)

    with cache_lock:
        cached_payload = _calendar_cache.get(cache_key)
        if cached_payload is not None:
            return present(cached_payload)
        persistent_payload = load_response_cache(cache_key=cache_key)
        if isinstance(persistent_payload, list):
            _calendar_cache.set(cache_key, persistent_payload, EARNINGS_CACHE_TTL_S)
            return present(persistent_payload)
        try:
            result = _fetch_calendar_payload(
                cache_key=cache_key, weeks=weeks, kind=kind, status=status,
                country=country, importance=importance, ticker=ticker,
                present=present, include_filings=include_filings,
                background_tasks=background_tasks,
            )
            return result if isinstance(result, JSONResponse) else present(result)
        except EarningsCollectionError as exc:
            print(f"[calendar] earnings unavailable: {exc}")
            snapshot = _calendar_cache.get("last:" + cache_key)
            if snapshot is None:
                snapshot = load_response_cache(cache_key="last:" + cache_key)
            if snapshot is None and ir_rows and present([]):
                snapshot = []
            if isinstance(snapshot, list):
                if _parse_csv_values(kind) == {"earnings"}:
                    return JSONResponse(
                        content=present(snapshot),
                        headers={
                            "X-Earnings-Failed-Dates": ",".join(
                                (week + timedelta(days=i)).isoformat() for i in range(5)
                            ),
                            "Cache-Control": "no-store",
                        },
                    )
                return present(snapshot)
            return _error_response(503, "earnings_unavailable", "실적 일정을 수집하지 못했습니다.")


def _fetch_calendar_payload(
    *,
    present,
    cache_key: str,
    weeks: int,
    kind: Optional[str],
    status: Optional[str],
    country: Optional[str],
    importance: Optional[str],
    ticker: Optional[str],
    include_filings: bool = False,
    background_tasks: BackgroundTasks | None = None,
) -> list[dict[str, Any]] | JSONResponse:
    today = get_logical_today()
    start_date = today - timedelta(days=today.weekday())
    end_date = start_date + timedelta(days=7 * weeks - 1)

    filter_cfg = _load_calendar_filter_config()

    earnings_cap = int(filter_cfg.get("earnings", 6) or 6)
    desired_total = int(filter_cfg.get("desired_total", 23) or 23)
    fast_earnings_limit = earnings_cap if desired_total > 0 and ticker is None and status is None else None
    economic_limit = None
    if desired_total > 0 and kind is None and status is None and country is None and importance is None and ticker is None:
        economic_limit = max(0, desired_total - earnings_cap)
    missing_earnings = []
    if _parse_csv_values(kind) == {"earnings"}:
        nonblocking = include_filings and background_tasks is not None
        previous = None
        if nonblocking:
            previous = _calendar_cache.get("last:" + cache_key)
            if previous is None:
                previous = load_response_cache(cache_key="last:" + cache_key)
        earnings_items, missing_earnings = _fetch_earnings_items(
            limit=fast_earnings_limit, allow_partial=True,
            include_filings=include_filings and not previous,
            background_tasks=background_tasks if nonblocking else None,
        )
        if missing_earnings and isinstance(previous, list):
            # Backfill only unavailable dates, never a confirmed empty date or a moved ticker.
            gaps = {day.isoformat() for day in missing_earnings}
            seen = {row.get("ticker") for row in earnings_items}
            earnings_items.extend(row for row in previous
                                  if row.get("event_date") in gaps and row.get("ticker") not in seen)
        # Older dashboards interpret every non-reported row as an upcoming result.
        if not include_filings:
            earnings_items = [row for row in earnings_items if row.get("status") != "filed"]
        if len(missing_earnings) == 5 and not earnings_items:
            raise EarningsCollectionError("All five Nasdaq earnings dates unavailable")
        economic_items = []
    elif _parse_csv_values(kind) == {"economic"}:
        earnings_items = []
        economic_items = _load_economic_items_from_cron(limit=economic_limit)
    elif fast_earnings_limit is not None and economic_limit is not None:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            earnings_future = executor.submit(_fetch_earnings_items, fast_earnings_limit)
            economic_future = executor.submit(_load_economic_items_from_cron, economic_limit)
            earnings_items = earnings_future.result()
            economic_items = economic_future.result()
    else:
        earnings_items = _fetch_earnings_items(limit=fast_earnings_limit)
        economic_items = _load_economic_items_from_cron(limit=economic_limit)
    # Static snapshots are lists; a live collection also carries failed source dates.
    failed_dates = []
    if isinstance(economic_items, tuple):
        economic_items, failed_dates = economic_items
    merged = earnings_items + economic_items

    filtered = _filter_calendar_items(
        merged,
        start_date=start_date,
        end_date=end_date,
        kind=kind,
        status=None,  # Apply status after merging published actuals.
        country=country,
        importance=importance,
        ticker=ticker,
    )
    filtered.sort(key=_calendar_sort_key)

    if desired_total > 0 and not _parse_csv_values(status):
        filtered = _cap_calendar_items(filtered, desired_total=desired_total, earnings_cap=earnings_cap)

    if get_logical_today() != today:
        raise EarningsCollectionError("Calendar date changed during collection")
    if missing_earnings or failed_dates:
        visible = present(filtered)
        if len(missing_earnings) == 5 and not visible:
            raise EarningsCollectionError("No matching filings for unavailable earnings dates")
        header = "X-Earnings-Failed-Dates" if missing_earnings else "X-Economic-Failed-Dates"
        return JSONResponse(
            content=visible,
            headers={
                header: ",".join(day.isoformat() for day in missing_earnings or failed_dates),
                "Cache-Control": "no-store",
            },
        )
    _calendar_cache.set("last:" + cache_key, filtered, 7 * 86400)
    save_response_cache(cache_key="last:" + cache_key, payload=filtered, ttl_s=7 * 86400)
    _calendar_cache.set(cache_key, filtered, EARNINGS_CACHE_TTL_S)
    save_response_cache(cache_key=cache_key, payload=filtered, ttl_s=EARNINGS_CACHE_TTL_S)
    return filtered


if __name__ == "__main__":
    port = int(os.getenv("PORT", 8000))
    uvicorn.run("api:app", host="0.0.0.0", port=port, reload=True)


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip() or "unknown"
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return real_ip.strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _check_rate_limit_payload(
    request: Request,
    *,
    bucket: str,
    limit: int,
    window_s: int,
    message: str,
) -> dict[str, Any] | None:
    if not RATE_LIMIT_ENABLED:
        return None

    ip = _client_ip(request)
    result = _rate_limiter.allow(
        f"{bucket}:ip:{ip}",
        limit=limit,
        window_s=window_s,
    )
    if result.allowed:
        return None

    return {
        "type": "error",
        "code": "rate_limited",
        "status": 429,
        "message": message,
        "retry_after_s": result.retry_after_s,
    }


def _check_rate_limit(
    request: Request,
    *,
    bucket: str,
    limit: int,
    window_s: int,
    message: str,
) -> JSONResponse | None:
    payload = _check_rate_limit_payload(
        request,
        bucket=bucket,
        limit=limit,
        window_s=window_s,
        message=message,
    )
    if payload is None:
        return None
    headers = {"Retry-After": str(payload.get("retry_after_s", 1))}
    return _error_response(
        status_code=429,
        code="rate_limited",
        message=message,
        details={"retry_after_s": payload.get("retry_after_s", 1)},
        headers=headers,
    )


def _check_ticker_rate_limit_payload(
    *,
    bucket: str,
    ticker: str,
    form: str,
    limit: int,
    window_s: int,
    message: str,
) -> dict[str, Any] | None:
    if not RATE_LIMIT_ENABLED:
        return None

    result = _rate_limiter.allow(
        f"{bucket}:ticker:{ticker}:{form}",
        limit=limit,
        window_s=window_s,
    )
    if result.allowed:
        return None

    return {
        "type": "error",
        "code": "rate_limited",
        "status": 429,
        "message": message,
        "retry_after_s": result.retry_after_s,
    }


def _check_analyze_rate_limit_payload(
    request: Request,
    *,
    ticker: str,
    form: str,
) -> dict[str, Any] | None:
    ip_payload = _check_rate_limit_payload(
        request,
        bucket="analyze",
        limit=ANALYZE_IP_LIMIT,
        window_s=ANALYZE_IP_WINDOW_S,
        message="분석 요청이 많습니다. 잠시 후 다시 시도해 주세요.",
    )
    if ip_payload is not None:
        return ip_payload

    return _check_ticker_rate_limit_payload(
        bucket="analyze",
        ticker=ticker,
        form=form,
        limit=ANALYZE_TICKER_LIMIT,
        window_s=ANALYZE_TICKER_WINDOW_S,
        message="같은 종목 분석 요청이 많습니다. 잠시 후 다시 시도해 주세요.",
    )


def _check_analyze_rate_limit(
    request: Request,
    *,
    ticker: str,
    form: str,
) -> JSONResponse | None:
    payload = _check_analyze_rate_limit_payload(request, ticker=ticker, form=form)
    if payload is None:
        return None
    headers = {"Retry-After": str(payload.get("retry_after_s", 1))}
    return _error_response(
        status_code=429,
        code="rate_limited",
        message=str(payload["message"]),
        details={"retry_after_s": payload.get("retry_after_s", 1)},
        headers=headers,
    )


def _check_summary_rate_limit(
    request: Request,
    *,
    ticker: str,
    form: str,
) -> JSONResponse | None:
    ip_payload = _check_rate_limit_payload(
        request,
        bucket="summary",
        limit=SUMMARY_IP_LIMIT,
        window_s=SUMMARY_IP_WINDOW_S,
        message="AI 요약 요청 한도를 초과했습니다. 나중에 다시 시도해 주세요.",
    )
    if ip_payload is not None:
        payload = ip_payload
    else:
        payload = _check_ticker_rate_limit_payload(
            bucket="summary",
            ticker=ticker,
            form=form,
            limit=SUMMARY_TICKER_LIMIT,
            window_s=SUMMARY_TICKER_WINDOW_S,
            message="같은 종목의 AI 요약 요청 한도를 초과했습니다. 나중에 다시 시도해 주세요.",
        )
    if payload is None:
        return None
    headers = {"Retry-After": str(payload.get("retry_after_s", 1))}
    return _error_response(
        status_code=429,
        code="rate_limited",
        message=str(payload["message"]),
        details={"retry_after_s": payload.get("retry_after_s", 1)},
        headers=headers,
    )


def _load_analyze_cache(cache_key: str) -> dict[str, Any] | None:
    cached_payload = _analyze_cache.get(cache_key)
    if cached_payload is not None:
        return cached_payload

    cached_payload = load_response_cache(cache_key=cache_key)
    if cached_payload is None:
        return None

    _analyze_cache.set(cache_key, cached_payload, ANALYZE_CACHE_TTL_S)
    print(f"[cache] kind=analyze persistent_hit=true key={cache_key}")
    return cached_payload


def _save_analyze_cache(cache_key: str, payload: dict[str, Any]) -> None:
    cache_payload = payload if ":exhibit:" in cache_key else _with_latest_cache_marker(payload)
    _analyze_cache.set(cache_key, cache_payload, ANALYZE_CACHE_TTL_S)
    save_response_cache(
        cache_key=cache_key,
        payload=cache_payload,
        ttl_s=ANALYZE_CACHE_TTL_S,
    )


def _with_latest_cache_marker(payload: dict[str, Any]) -> dict[str, Any]:
    if not ANALYZE_CACHE_VALIDATE_LATEST:
        return payload

    cache_payload = dict(payload)
    meta = dict(cache_payload.get("meta") or {})
    ticker = str(meta.get("ticker") or "").strip()
    form = str(meta.get("report_type") or "").strip()
    latest_accession = _latest_sec_accession(ticker=ticker, form=form)
    if latest_accession:
        cache_payload["_cache_latest_accession"] = latest_accession
    return cache_payload


def _prepare_cached_analyze_payload(
    cached_payload: dict[str, Any],
    *,
    ticker: str,
    form: str,
    cache_key: str,
) -> dict[str, Any] | None:
    payload = dict(cached_payload)
    payload.pop("_cache_latest_accession", None)
    cached_last_updated = _last_updated_if_today(payload.get("last_updated"))
    if cached_last_updated is None:
        payload.pop("last_updated", None)

    if not _cached_analyze_payload_is_latest(cached_payload, ticker=ticker, form=form):
        print(f"[cache] kind=analyze stale=true key={cache_key}")
        return None

    return payload


def _cached_analyze_payload_is_latest(payload: dict[str, Any], *, ticker: str, form: str) -> bool:
    if not ANALYZE_CACHE_VALIDATE_LATEST:
        return True

    cached_marker = str(payload.get("_cache_latest_accession") or "").strip()
    cached_result_accession = str(((payload.get("meta") or {}).get("accession_number") or "")).strip()
    compare_accession = cached_marker or cached_result_accession
    if not compare_accession:
        return False

    latest_accession = _latest_sec_accession(ticker=ticker, form=form)
    if not latest_accession:
        return True
    return latest_accession == compare_accession


def _latest_sec_accession(*, ticker: str, form: str) -> str | None:
    if not ticker or not form:
        return None
    try:
        dl = get_sec_downloader()
        metadatas = sec_get_filing_metadatas(dl, ticker=ticker, form=form, limit=1)
    except Exception as e:
        print(f"[cache] kind=analyze latest_check_failed ticker={ticker} form={form} error={type(e).__name__}: {e}")
        return None
    latest_meta = metadatas[0] if metadatas else None
    latest_accession = str(getattr(latest_meta, "accession_number", "") or "").strip()
    if not latest_accession:
        return None
    return latest_accession


def _error_response(
    status_code: int,
    code: str,
    message: str,
    details: Optional[Any] = None,
    headers: Optional[dict[str, str]] = None,
) -> JSONResponse:
    payload: dict[str, Any] = {
        "code": code,
        "message": message,
    }
    if details is not None:
        payload["details"] = details
    return JSONResponse(status_code=status_code, content=payload, headers=headers)


def _is_unmapped_ticker(exc: Exception, ticker: str) -> bool:
    return isinstance(exc, ValueError) and str(exc).startswith(
        f"Ticker {ticker!r} is invalid and cannot be mapped to a CIK."
    )


def _normalize_ticker(ticker: str) -> str:
    normalized = ticker.strip().upper()
    if not re.fullmatch(r"[A-Z]{1,10}", normalized):
        raise ValueError("Ticker must be 1-10 uppercase letters")
    return normalized


def _normalize_form(form: str) -> str:
    normalized = form.strip()
    if normalized not in {"10-Q", "10-K", "6-K", "8-K", "20-F"}:
        raise ValueError("Form must be 10-Q, 10-K, 6-K, 8-K, or 20-F")
    return normalized


def _build_analyze_response_model(schema: dict[str, Any], ticker: str, form: str) -> AnalyzeResponse:
    meta = schema.get("meta") or {}
    tables = schema.get("tables") or {}
    metrics = schema.get("metrics") or {}
    sections = schema.get("sections") or {}

    response_meta = AnalyzeMeta(
        company_name=meta.get("company_name"),
        ticker=meta.get("ticker") or ticker,
        report_type=meta.get("report_type") or form,
        period_end=meta.get("period_end"),
        filing_date=meta.get("filing_date"),
        unit=meta.get("unit"),
        accession_number=meta.get("accession_number"),
        source_url=meta.get("source_url"),
    )
    response_tables = AnalyzeTables(
        income_statement=tables.get("income_statement"),
        balance_sheet=tables.get("balance_sheet"),
        cash_flow=tables.get("cash_flow"),
    )
    response_metrics = AnalyzeMetrics(**metrics) if metrics else None
    response_sections = AnalyzeSections(**sections) if sections else None

    response = AnalyzeResponse(
        meta=response_meta,
        metrics=response_metrics,
        sections=response_sections,
        tables=response_tables,
    )
    last_updated = _last_updated_if_today(schema.get("last_updated"))
    if last_updated:
        response.last_updated = last_updated
    return response


def _has_financial_data(schema: dict[str, Any]) -> bool:
    tables = schema.get("tables") or {}
    if tables.get("income_statement") or tables.get("balance_sheet") or tables.get("cash_flow"):
        return True

    metrics = schema.get("metrics") or {}
    for val in metrics.values():
        if isinstance(val, dict) and val.get("current") is not None:
            return True

    sections = schema.get("sections") or {}
    if sections.get("mdna") or sections.get("risk_factors"):
        return True

    return False


def _model_to_dict(model: Any) -> dict[str, Any]:
    try:
        return model.model_dump(exclude_none=True)
    except AttributeError:
        return model.dict(exclude_none=True)


def _last_updated_if_today(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.date() != datetime.now().date():
        return None
    return value


def _save_metrics_to_history(ticker: str, form: str, schema: dict[str, Any]) -> None:
    meta = schema.get("meta") or {}
    period_end = meta.get("period_end")
    if not period_end:
        return
    metrics = schema.get("metrics") or {}
    try:
        save_metric_history(
            ticker=ticker,
            form=form,
            period_end=period_end,
            filing_date=meta.get("filing_date"),
            accession_number=meta.get("accession_number"),
            source_url=meta.get("source_url"),
            metrics=metrics,
        )
    except Exception as e:
        print("[history] save failed:", e)


def _fetch_earnings_items(
    limit: int | None = None, *, allow_partial: bool = False, include_filings: bool = False,
    background_tasks: BackgroundTasks | None = None,
) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], list[date]]:
    """Prefer weekly snapshots. Only the earnings-only calendar accepts partial data."""
    cron_payload = _load_json_from_env_path("CRON_EARNINGS_CALENDAR_PATH", "backend/data/earnings_calendar.json")
    today = get_logical_today()
    monday = today - timedelta(days=today.weekday())
    sunday = monday + timedelta(days=6)

    def current_week(rows):
        return [item for item in _normalize_earnings_items(rows)
                if monday.isoformat() <= str(item.get("event_date") or "")[:10] <= sunday.isoformat()]

    if isinstance(cron_payload, list) and cron_payload:
        direct = current_week(cron_payload)
        if direct:
            return (direct, []) if allow_partial else direct

    combined_payload = _load_json_from_env_path("CRON_CALENDAR_COMBINED_PATH", "backend/data/calendar_combined.json")
    if isinstance(combined_payload, dict):
        maybe_earnings = combined_payload.get("earnings")
        if isinstance(maybe_earnings, list) and maybe_earnings:
            combined = current_week(maybe_earnings)
            if combined:
                return (combined, []) if allow_partial else combined

    allow_live_fallback = os.getenv("CALENDAR_ALLOW_LIVE_EARNINGS_FALLBACK", "true").strip().lower() in {"1", "true", "yes", "on"}
    if not allow_live_fallback:
        raise EarningsCollectionError("No earnings snapshot and live fallback disabled")

    try:
        if allow_partial:
            from backend.clients import collect_calendar_earnings
            # The daily pool starts missing dates and coalesces concurrent requests.
            rows, missing = collect_calendar_earnings(
                today, limit=limit, include_filings=include_filings,
                wait_s=0 if background_tasks is not None else 1.5,
            )
            if missing and background_tasks is not None:
                # Keep request-scoped CPU available for pending jobs after sending the response.
                background_tasks.add_task(collect_calendar_earnings, today, wait_s=12)
            return _normalize_earnings_items(rows), missing
        from backend.clients import get_weekly_earnings
        payload = get_weekly_earnings(limit=limit, include_links=limit is None, require_complete=True)
    except Exception as e:
        raise EarningsCollectionError("Live earnings collection failed") from e

    return _normalize_earnings_items(payload)


def _weekly_schedule(anchor: date) -> list[dict[str, Any]]:
    from backend.clients import forexfactory_get_weekly_economic_calendar

    # Rate limits apply to the feed, not to individual calendar filters.
    week_key = (anchor - timedelta(days=anchor.weekday())).isoformat()
    with _ff_lock:
        events = _ff_cache.get(week_key)
        if events is None and _ff_cache.get("cooldown") is None:
            try:
                events = forexfactory_get_weekly_economic_calendar(anchor)
                _ff_cache.set(week_key, events, 3600)
            except Exception as exc:
                response = getattr(exc, "response", None)
                delay = 60
                if getattr(response, "status_code", None) == 429:
                    delay = 3600
                    retry = response.headers.get("Retry-After", "").strip()
                    if retry.isdigit() and len(retry) <= 8:
                        delay = max(delay, int(retry))
                    elif retry:
                        from email.utils import parsedate_to_datetime

                        try:
                            until = parsedate_to_datetime(retry)
                            delay = max(delay, int(until.timestamp() - datetime.now().timestamp()) + 1)
                        except (ValueError, TypeError, OverflowError):
                            pass
                _ff_cache.set("cooldown", [], delay)
                print(f"[calendar] Forex Factory unavailable: {type(exc).__name__}, cooldown={delay}s")
                return []
    return events or []


def _forexfactory_fallback(failed_dates: list[date]) -> list[dict[str, Any]]:
    missing = {day.isoformat() for day in failed_dates}
    return [item for item in _weekly_schedule(failed_dates[0]) if item["source_date"] in missing]


def _load_economic_items_from_cron(
    limit: int | None = None,
) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], list[date]]:
    direct_payload = _load_json_from_env_path("CRON_ECONOMIC_CALENDAR_PATH", "backend/data/economic_calendar.json")
    if isinstance(direct_payload, list) and direct_payload:
        return _normalize_economic_items(direct_payload)

    combined_payload = _load_json_from_env_path("CRON_CALENDAR_COMBINED_PATH", "backend/data/calendar_combined.json")
    if isinstance(combined_payload, dict):
        ff_raw = combined_payload.get("forexfactory_econ")
        nasdaq_raw = combined_payload.get("nasdaq_econ")
        ff_items = _normalize_economic_items(ff_raw if isinstance(ff_raw, list) else [])
        nasdaq_items = _normalize_economic_items(nasdaq_raw if isinstance(nasdaq_raw, list) else [])

        filter_cfg = combined_payload.get("filter") if isinstance(combined_payload.get("filter"), dict) else {}
        selected, _source = _apply_cron_selection_policy(ff_items, nasdaq_items, filter_cfg)
        if selected:
            return selected

    print("[calendar] economic cron files not found, starting live economic fallback")
    try:
        from backend.clients import nasdaq_collect_weekly_economic_calendar
        live_econ, failed_dates = nasdaq_collect_weekly_economic_calendar(limit=limit)
    except Exception as e:
        print(f"[calendar] live economic fallback failed: {e}")
        today = get_logical_today()
        monday = today - timedelta(days=today.weekday())
        live_econ, failed_dates = [], [monday + timedelta(days=i) for i in range(5)]

    # A secondary schedule cannot prove full coverage or supply Nasdaq actuals.
    if failed_dates:
        live_econ = live_econ + _forexfactory_fallback(failed_dates)
    return _normalize_economic_items(live_econ), failed_dates


def _load_json_from_env_path(env_key: str, default_rel_path: str) -> Any:
    configured_path = os.getenv(env_key, default_rel_path)
    path = Path(configured_path)
    if not path.is_absolute():
        repo_root = Path(__file__).resolve().parents[1]
        path = (repo_root / configured_path).resolve()

    if not path.exists():
        return None

    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[calendar] json_read_failed env={env_key} path={path} error={type(e).__name__}: {e}")
        return None


def _date_from_iso_start(value: str) -> str:
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value).date().isoformat()
    except ValueError:
        return ""


def _infer_importance(summary: str) -> str:
    s = summary.lower()
    if "high" in s or "major" in s:
        return "high"
    if "low" in s or "minor" in s:
        return "low"
    high_keywords = [
        "nonfarm",
        "payroll",
        "unemployment rate",
        "cpi",
        "consumer price",
        "pce",
        "fomc",
        "interest rate",
        "gdp",
        "retail sales",
        "ism",
        "pmi",
        "jolts",
    ]
    low_keywords = ["auction", "redbook", "mba"]
    if any(keyword in s for keyword in high_keywords):
        return "high"
    if any(keyword in s for keyword in low_keywords):
        return "low"
    return "medium"


def _clean_optional_text(value: Any) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    if cleaned in {"", "-", "—", "N/A", "n/a", "null", "None"}:
        return None
    return cleaned


def _normalize_economic_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        summary = str(row.get("summary") or row.get("event") or row.get("title") or "Economic Event")
        start = str(row.get("start") or "")
        actual = _clean_optional_text(row.get("actual"))
        consensus = _clean_optional_text(row.get("consensus") or row.get("forecast"))
        previous = _clean_optional_text(row.get("previous"))
        out.append(
            {
                **row,
                "kind": "economic",
                "event": summary,
                "event_date": str(row.get("event_date") or row.get("date") or _date_from_iso_start(start)).strip(),
                "country": row.get("country") or "US",
                "importance": row.get("importance") or _infer_importance(summary),
                "start": start or row.get("start_time"),
                "consensus": consensus,
                "previous": previous,
                "actual": actual,
                "status": row.get("status") or ("reported" if actual else "upcoming"),
            }
        )
    return out


def _normalize_earnings_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        if row.get("source") == "sec-8k" and row.get("status") == "filed":
            out.append({**row, "kind": "earnings", "event": "SEC 8-K Item 2.02",
                        "report_date": None, "release_time": None})
            continue
        start = str(row.get("start") or "")
        symbol = row.get("symbol") or row.get("ticker")
        out.append(
            {
                **row,
                "kind": "earnings",
                "ticker": symbol,
                "report_date": row.get("report_date") or _date_from_iso_start(start),
                "event_date": row.get("event_date") or row.get("report_date") or _date_from_iso_start(start),
                "release_time": row.get("report_time") or row.get("release_time"),
                "eps_estimate": row.get("eps_forecast") or row.get("eps_estimate"),
                "eps_actual": row.get("eps_actual"),
                "revenue_estimate": row.get("revenue_forecast") or row.get("revenue_estimate"),
                "revenue_actual": row.get("revenue_actual"),
                "event": "Earnings",
            }
        )
    return out


def _apply_cron_selection_policy(
    forexfactory_items: list[dict[str, Any]],
    nasdaq_items: list[dict[str, Any]],
    filter_cfg: dict[str, Any],
) -> tuple[list[dict[str, Any]], str]:
    ff_cap = int(filter_cfg.get("forexfactory_econ", 10) or 10)
    nasdaq_cap = int(filter_cfg.get("nasdaq_econ", 17) or 17)
    preferred = str(filter_cfg.get("effective_econ_source") or "nasdaq_economic").strip().lower()

    if preferred == "nasdaq_economic" and nasdaq_items:
        return nasdaq_items[:nasdaq_cap], "nasdaq_economic"
    if preferred == "forexfactory" and forexfactory_items:
        return forexfactory_items[:ff_cap], "forexfactory"
    if nasdaq_items:
        return nasdaq_items[:nasdaq_cap], "nasdaq_economic"
    return forexfactory_items[:ff_cap], "forexfactory"


def _load_calendar_filter_config() -> dict[str, Any]:
    defaults = {
        "forexfactory_econ": 10,
        "nasdaq_econ": 17,
        "earnings": 6,
        "effective_econ_source": "nasdaq_economic",
        "desired_total": 23,
    }

    payload = _load_json_from_env_path("CRON_CALENDAR_FILTER_PATH", "backend/data/calendar_filter.json")
    if isinstance(payload, dict):
        merged = {**defaults, **payload}
        return merged
    return defaults


def _calendar_sort_key(item: dict[str, Any]) -> tuple[str, int, str]:
    item_kind = str(item.get("kind") or "").strip().lower()
    kind_rank = 0 if item_kind == "earnings" else 1
    return (
        str(item.get("event_date") or "9999-99-99"),
        kind_rank,
        str(item.get("ticker") or item.get("event") or ""),
    )


def _cap_calendar_items(
    items: list[dict[str, Any]],
    *,
    desired_total: int,
    earnings_cap: int,
) -> list[dict[str, Any]]:
    if desired_total <= 0:
        return items

    earnings_items = [item for item in items if str(item.get("kind") or "").lower() == "earnings"]
    other_items = [item for item in items if str(item.get("kind") or "").lower() != "earnings"]

    selected_earnings = earnings_items[: max(0, min(earnings_cap, desired_total))]
    remaining = max(0, desired_total - len(selected_earnings))
    capped = selected_earnings + other_items[:remaining]
    capped.sort(key=_calendar_sort_key)
    return capped


def _parse_csv_values(value: Optional[str]) -> set[str]:
    if not value:
        return set()
    return {v.strip().lower() for v in value.split(",") if v.strip()}


def _importance_aliases(values: set[str]) -> set[str]:
    out = set(values)
    if "major" in values or "3" in values:
        out.add("high")
    if "normal" in values or "2" in values:
        out.add("medium")
    if "minor" in values or "1" in values:
        out.add("low")
    if "high" in values:
        out.update({"major", "3"})
    if "medium" in values:
        out.update({"normal", "2"})
    if "low" in values:
        out.update({"minor", "1"})
    return out


def _filter_calendar_items(
    items: list[dict[str, Any]],
    *,
    start_date: date,
    end_date: date,
    kind: Optional[str],
    status: Optional[str],
    country: Optional[str],
    importance: Optional[str],
    ticker: Optional[str],
) -> list[dict[str, Any]]:
    kinds = _parse_csv_values(kind)
    statuses = _parse_csv_values(status)
    countries = _parse_csv_values(country)
    importances = _importance_aliases(_parse_csv_values(importance))
    tickers = _parse_csv_values(ticker)

    out: list[dict[str, Any]] = []
    for item in items:
        event_date = str(item.get("event_date") or "").strip()
        if event_date:
            try:
                d = datetime.strptime(event_date, "%Y-%m-%d").date()
                if d < start_date or d > end_date:
                    continue
            except ValueError:
                continue

        item_kind = str(item.get("kind") or "").strip().lower()
        item_status = str(item.get("status") or "").strip().lower()
        item_country = str(item.get("country") or "").strip().lower()
        item_importance = str(item.get("importance") or "").strip().lower()
        item_ticker = str(item.get("ticker") or "").strip().lower()

        if kinds and item_kind not in kinds:
            continue
        if statuses and item_status not in statuses:
            continue
        if countries and item_country not in countries:
            continue
        if importances and item_kind == "economic" and item_importance not in importances:
            continue
        if tickers and item_ticker not in tickers:
            continue

        out.append(item)

    return out
