from __future__ import annotations

import time
import os
import concurrent.futures
import threading
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional, TypeVar

def get_logical_today() -> date:
    kst = timezone(timedelta(hours=9))
    now_kst = datetime.now(kst)
    # If Sunday after 9:00 AM KST, advance to next Monday to load next week's calendar logically
    if now_kst.weekday() == 6 and now_kst.hour >= 9:
        return (now_kst + timedelta(days=1)).date()
    return now_kst.date()

def convert_et_to_kst(date_str: str, time_str: str) -> tuple[str, str]:
    from zoneinfo import ZoneInfo
    date_str = (date_str or "").strip()
    time_str = (time_str or "").strip()
    if not date_str or not time_str:
        return date_str, time_str
    try:
        et_tz = ZoneInfo("America/New_York")
        kst_tz = ZoneInfo("Asia/Seoul")
        dt_str = f"{date_str} {time_str}"
        et_dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M").replace(tzinfo=et_tz)
        kst_dt = et_dt.astimezone(kst_tz)
        return kst_dt.date().isoformat(), kst_dt.strftime("%H:%M")
    except Exception:
        return date_str, time_str

import requests
from bs4 import BeautifulSoup
from pyrate_limiter import Duration, Limiter, Rate
from sec_downloader import Downloader
from sec_downloader.types import RequestedFilings

from .cache import TTLCache


SEC_RPS = int(os.getenv("SEC_RPS", "5"))
MARKETBEAT_RPS = int(os.getenv("MARKETBEAT_RPS", "2"))
NASDAQ_RPS = int(os.getenv("NASDAQ_RPS", "2"))
SEC_429_BASE_SLEEP_S = float(os.getenv("SEC_429_BASE_SLEEP_S", "5"))
SEC_429_MAX_SLEEP_S = float(os.getenv("SEC_429_MAX_SLEEP_S", "60"))

SEC_LIMITER = Limiter(Rate(SEC_RPS, Duration.SECOND))
MARKETBEAT_LIMITER = Limiter(Rate(MARKETBEAT_RPS, Duration.SECOND))
NASDAQ_LIMITER = Limiter(Rate(NASDAQ_RPS, Duration.SECOND))


T = TypeVar("T")


def _limiter_acquire(limiter: Limiter, name: str) -> None:
    fn: Any = limiter.try_acquire
    while True:
        try:
            try:
                fn(name, blocking=True)
            except TypeError:
                fn(name)
            return
        except Exception as e:
            if type(e).__name__ != "BucketFullException":
                raise
            time.sleep(0.25)


class HttpStatusError(RuntimeError):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


def _exception_status_code(exc: Exception) -> int | None:
    if isinstance(exc, HttpStatusError):
        return exc.status_code
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    if isinstance(status_code, int):
        return status_code
    text = str(exc)
    if "429" in text and "Too Many Requests" in text:
        return 429
    return None


def _exception_retry_after_s(exc: Exception) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    retry_after = headers.get("Retry-After") if hasattr(headers, "get") else None
    if not retry_after:
        return None
    try:
        return max(0.0, float(retry_after))
    except ValueError:
        return None


def _retry(
    fn: Callable[[], T],
    *,
    attempts: int,
    base_sleep_s: float,
    max_sleep_s: float,
    label: str,
) -> T:
    last_exc: Optional[Exception] = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as e:
            status_code = _exception_status_code(e)
            if isinstance(e, HttpStatusError) and status_code != 429:
                raise
            last_exc = e
            if attempt == attempts:
                break
            if status_code == 429:
                retry_after_s = _exception_retry_after_s(e)
                sleep_s = retry_after_s if retry_after_s is not None else min(
                    SEC_429_MAX_SLEEP_S,
                    SEC_429_BASE_SLEEP_S * (2 ** (attempt - 1)),
                )
                print(f"[{label}] retry attempt={attempt} sleep_s={sleep_s:.2f} status=429")
            else:
                sleep_s = min(max_sleep_s, base_sleep_s * (2 ** (attempt - 1)))
                print(f"[{label}] retry attempt={attempt} sleep_s={sleep_s:.2f} error={type(e).__name__}: {e}")
            time.sleep(sleep_s)
    if last_exc is None:
        raise RuntimeError(f"[{label}] failed without an exception")
    raise last_exc


_SEC_DOWNLOADER_LOCK = threading.Lock()
_SEC_DOWNLOADER: Downloader | None = None


def get_sec_downloader() -> Downloader:
    global _SEC_DOWNLOADER
    with _SEC_DOWNLOADER_LOCK:
        if _SEC_DOWNLOADER is not None:
            return _SEC_DOWNLOADER

        def _call() -> Downloader:
            t0 = time.time()
            _limiter_acquire(SEC_LIMITER, "sec")
            waited_s = time.time() - t0
            rate_limited = waited_s >= 0.01
            print(f"[sec_downloader] init rate_limited={rate_limited} waited_s={waited_s:.3f}")
            return Downloader(
                company_name=os.getenv("SEC_COMPANY_NAME", "Stock Analysis MVP"),
                email_address=os.getenv("SEC_EMAIL_ADDRESS", "korea7030.jhl@gmail.com"),
            )

        _SEC_DOWNLOADER = _retry(
            _call,
            attempts=int(os.getenv("SEC_DOWNLOADER_INIT_ATTEMPTS", "4")),
            base_sleep_s=1.0,
            max_sleep_s=10.0,
            label="sec_downloader_init",
        )
        return _SEC_DOWNLOADER


def sec_get_filing_html(dl: Any, *, ticker: str, form: str, timeout_s: int = 30) -> str:
    def _call() -> str:
        t0 = time.time()
        _limiter_acquire(SEC_LIMITER, "sec")
        waited_s = time.time() - t0
        rate_limited = waited_s >= 0.01
        print(
            f"[sec_download] ticker={ticker} form={form} rate_limited={rate_limited} waited_s={waited_s:.3f}"
        )
        call_timeout_s = int(os.getenv("SEC_CALL_TIMEOUT_S", "90"))
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            fut = ex.submit(dl.get_filing_html, ticker=ticker, form=form)
            try:
                html = fut.result(timeout=call_timeout_s)
            except concurrent.futures.TimeoutError as e:
                raise TimeoutError(f"SEC download timed out after {call_timeout_s}s") from e
        if isinstance(html, bytes):
            return html.decode("utf-8", errors="ignore")
        return html

    return _retry(_call, attempts=3, base_sleep_s=0.5, max_sleep_s=4.0, label="sec_download")


_SEC_INDEX_CACHE: TTLCache[dict[str, Any]] = TTLCache()

_SEC_TICKER_MAP_CACHE: TTLCache[dict[str, str]] = TTLCache()


def _sec_headers() -> dict[str, str]:
    return {"User-Agent": "Stock Analysis MVP korea7030.jhl@gmail.com"}


def _normalize_ticker_for_sec(symbol: str) -> str:
    return symbol.strip().upper().replace(".", "-").replace("/", "-")


def sec_ticker_to_cik(ticker: str | None) -> str | None:
    if ticker is None:
        return None
    normalized = _normalize_ticker_for_sec(ticker)
    if not normalized:
        return None

    cache_key = "sec_company_tickers"
    mapping = _SEC_TICKER_MAP_CACHE.get(cache_key)
    if mapping is None:
        url = "https://www.sec.gov/files/company_tickers.json"

        def _call() -> dict[str, str]:
            t0 = time.time()
            _limiter_acquire(SEC_LIMITER, "sec")
            waited_s = time.time() - t0
            rate_limited = waited_s >= 0.01
            print(f"[sec_ticker_map] fetch rate_limited={rate_limited} waited_s={waited_s:.3f}")
            r = requests.get(url, headers=_sec_headers(), timeout=20)
            if r.status_code != 200:
                raise HttpStatusError(r.status_code, f"HTTP {r.status_code}")
            payload = r.json()
            out: dict[str, str] = {}
            if isinstance(payload, dict):
                for item in payload.values():
                    if not isinstance(item, dict):
                        continue
                    t = item.get("ticker")
                    c = item.get("cik_str")
                    if not t or c is None:
                        continue
                    key = _normalize_ticker_for_sec(str(t))
                    out[key] = str(c).zfill(10)
            return out

        mapping = _retry(_call, attempts=3, base_sleep_s=0.5, max_sleep_s=4.0, label="sec_ticker_map")
        _SEC_TICKER_MAP_CACHE.set(cache_key, mapping, ttl_s=86400)

    cik = mapping.get(normalized)
    if cik:
        return cik
    return mapping.get(ticker.strip().upper())


def sec_company_filings_url(*, ticker: str | None, form_type: str) -> str | None:
    cik = sec_ticker_to_cik(ticker)
    if cik is None:
        return None
    params = {
        "action": "getcompany",
        "CIK": cik,
        "type": form_type,
        "owner": "exclude",
        "count": "40",
    }
    return "https://www.sec.gov/cgi-bin/browse-edgar?" + urllib.parse.urlencode(params)


@dataclass(frozen=True)
class _SecMetadataCacheEntry:
    items: tuple[Any, ...]
    fetched_limit: int


_SEC_METADATA_CACHE: TTLCache[_SecMetadataCacheEntry] = TTLCache(max_entries=512)
_SEC_METADATA_RATE_LIMIT_FALLBACK: TTLCache[_SecMetadataCacheEntry] = TTLCache(max_entries=512)
_SEC_METADATA_LOCKS = tuple(threading.Lock() for _ in range(64))


def sec_get_filing_metadatas(
    dl: Any,
    *,
    ticker: str,
    form: str,
    limit: int,
) -> list[Any]:
    cache_key = f"{ticker.strip().upper()}:{form.strip().upper()}"
    cached = _SEC_METADATA_CACHE.get(cache_key)
    if cached is not None and cached.fetched_limit >= limit:
        return list(cached.items[:limit])

    cache_lock = _SEC_METADATA_LOCKS[hash(cache_key) % len(_SEC_METADATA_LOCKS)]
    with cache_lock:
        cached = _SEC_METADATA_CACHE.get(cache_key)
        if cached is not None and cached.fetched_limit >= limit:
            return list(cached.items[:limit])

        fetch_limit = max(limit, int(os.getenv("SEC_MAX_FILINGS", "5")))

        def _call() -> list[Any]:
            t0 = time.time()
            _limiter_acquire(SEC_LIMITER, "sec")
            waited_s = time.time() - t0
            rate_limited = waited_s >= 0.01
            print(
                f"[sec_metadata] ticker={ticker} form={form} limit={fetch_limit} "
                f"rate_limited={rate_limited} waited_s={waited_s:.3f}"
            )
            query = RequestedFilings(ticker_or_cik=ticker, form_type=form, limit=fetch_limit)
            return list(dl.get_filing_metadatas(query))

        try:
            metadatas = _retry(_call, attempts=3, base_sleep_s=0.5, max_sleep_s=4.0, label="sec_metadata")
        except Exception as exc:
            # Use only a recent successful lookup when SEC throttles us. Never
            # extend its lifetime on failure or hide unrelated provider errors.
            if _exception_status_code(exc) == 429:
                fallback = _SEC_METADATA_RATE_LIMIT_FALLBACK.get(cache_key)
                if fallback is not None and fallback.fetched_limit >= limit:
                    print(f"[sec_metadata] rate_limit_cache_fallback=true key={cache_key}")
                    return list(fallback.items[:limit])
            raise

        if metadatas:
            entry = _SecMetadataCacheEntry(items=tuple(metadatas), fetched_limit=fetch_limit)
            _SEC_METADATA_CACHE.set(cache_key, entry, ttl_s=300)
            _SEC_METADATA_RATE_LIMIT_FALLBACK.set(cache_key, entry, ttl_s=3600)
        return metadatas[:limit]


def sec_download_filing_url(dl: Any, *, url: str) -> str:
    def _call() -> str:
        t0 = time.time()
        _limiter_acquire(SEC_LIMITER, "sec")
        waited_s = time.time() - t0
        rate_limited = waited_s >= 0.01
        print(f"[sec_download_url] rate_limited={rate_limited} waited_s={waited_s:.3f} url={url}")
        call_timeout_s = int(os.getenv("SEC_CALL_TIMEOUT_S", "90"))
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            fut = ex.submit(dl.download_filing, url=url)
            try:
                html = fut.result(timeout=call_timeout_s)
            except concurrent.futures.TimeoutError as e:
                raise TimeoutError(f"SEC download timed out after {call_timeout_s}s") from e
        if isinstance(html, bytes):
            return html.decode("utf-8", errors="ignore")
        return html

    return _retry(_call, attempts=3, base_sleep_s=0.5, max_sleep_s=4.0, label="sec_download_url")


def sec_get_exhibit_urls(*, cik: str, accession_number: str) -> list[str]:
    accession_dir = accession_number.replace("-", "")
    cache_key = f"sec_index:{cik}:{accession_dir}"
    cached = _SEC_INDEX_CACHE.get(cache_key)
    if cached is None:
        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession_dir}/index.json"
        r = requests.get(
            url,
            headers={"User-Agent": "Stock Analysis MVP korea7030.jhl@gmail.com"},
            timeout=20,
        )
        r.raise_for_status()
        cached = r.json()
        _SEC_INDEX_CACHE.set(cache_key, cached, ttl_s=86400)

    items = (cached.get("directory") or {}).get("item") or []
    ranked: list[tuple[int, str]] = []
    positive_keywords = [
        "press",
        "release",
        "earn",
        "result",
        "financial",
        "statement",
        "operations",
        "income",
        "cash",
        "mda",
        "mdaq",
        "interim",
        "quarter",
        "q1",
        "q2",
        "q3",
        "q4",
        "fy",
    ]
    negative_keywords = [
        "executive",
        "director",
        "share",
        "dealing",
        "transaction",
        "notice",
        "proxy",
        "govern",
        "compliance",
        "signature",
    ]
    for it in items:
        name = str(it.get("name") or "")
        if not name:
            continue
        size_raw = it.get("size")
        try:
            size = int(size_raw) if size_raw not in (None, "") else 0
        except Exception:
            size = 0

        lower = name.lower()
        if lower.endswith(".htm") or lower.endswith(".html"):
            is_index = "-index" in lower or lower.endswith(".txt")
            if is_index:
                continue
            is_ex99 = lower.startswith("ex99") or "dex99" in lower
            score = size
            if is_ex99:
                score += 1_000_000
            if any(k in lower for k in positive_keywords):
                score += 250_000
            if any(k in lower for k in negative_keywords):
                score -= 500_000
            ranked.append((score, name))

    ranked.sort(reverse=True)
    urls: list[str] = []
    for _score, name in ranked[:5]:
        urls.append(
            f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession_dir}/{name}"
        )
    return urls


def marketbeat_get_weekly_earnings(timeout_s: int = 10) -> list[dict[str, Any]]:
    url = "https://www.marketbeat.com/earnings/weekly/"

    def _call() -> list[dict[str, Any]]:
        t0 = time.time()
        _limiter_acquire(MARKETBEAT_LIMITER, "marketbeat")
        waited_s = time.time() - t0
        rate_limited = waited_s >= 0.01
        print(f"[marketbeat_fetch] url={url} rate_limited={rate_limited} waited_s={waited_s:.3f}")

        r = requests.get(
            url,
            headers={"User-Agent": "Stock Analysis MVP"},
            timeout=timeout_s,
        )
        if r.status_code != 200:
            raise HttpStatusError(r.status_code, f"HTTP {r.status_code}")

        soup = BeautifulSoup(r.text, "html.parser")
        table = soup.select_one("table.scroll-table")
        if not table:
            return []

        earnings: list[dict[str, Any]] = []
        for tr in table.select("tbody tr"):
            tds = tr.select("td")
            if len(tds) < 6:
                continue

            company_cell = tds[0]
            ticker_el = company_cell.select_one(".ticker-area")
            company_el = company_cell.select_one(".title-area")

            ticker = ticker_el.text.strip().upper() if ticker_el else None
            company = company_el.text.strip() if company_el else None
            release_time = tds[1].text.strip()
            eps_estimate = tds[2].text.strip()
            eps_actual = tds[3].text.strip()
            revenue_estimate = tds[4].text.strip()
            revenue_actual = tds[5].text.strip()

            def _is_missing(value: str | None) -> bool:
                if value is None:
                    return True
                cleaned = value.strip()
                return cleaned in {"", "-", "—", "N/A"}

            status = "reported" if (not _is_missing(eps_actual) or not _is_missing(revenue_actual)) else "upcoming"
            earnings_release_url = sec_company_filings_url(ticker=ticker, form_type="8-K")
            transcript_search_url = seekingalpha_transcripts_url(ticker)

            earnings.append(
                {
                    "ticker": ticker,
                    "company": company,
                    "release_time": release_time,
                    "eps_estimate": eps_estimate,
                    "eps_actual": eps_actual,
                    "revenue_estimate": revenue_estimate,
                    "revenue_actual": revenue_actual,
                    "status": status,
                    "earnings_release_url": earnings_release_url,
                    "transcript_search_url": transcript_search_url,
                    "source_url": url,
                }
            )

        return earnings

    return _retry(_call, attempts=2, base_sleep_s=0.5, max_sleep_s=2.0, label="marketbeat_fetch")


def _nasdaq_headers() -> dict[str, str]:
    return {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://www.nasdaq.com",
        "Referer": "https://www.nasdaq.com/market-activity/earnings",
    }


def _nasdaq_time_label(value: str | None) -> str:
    cleaned = value.strip() if value else ""
    if not cleaned:
        return "TBD"
    mapping: dict[str, str] = {
        "time-before-market-open": "Before Market Open",
        "time-pre-market": "Before Market Open",
        "time-after-hours": "After Hours",
        "time-not-supplied": "Time Not Supplied",
    }
    return mapping.get(cleaned, cleaned)


def seekingalpha_transcripts_url(ticker: str | None) -> str | None:
    if ticker is None:
        return None
    symbol = ticker.strip().upper()
    if not symbol:
        return None
    quoted = urllib.parse.quote(symbol, safe=":.")
    return f"https://seekingalpha.com/symbol/{quoted}/earnings/transcripts"


def _nasdaq_status(
    *,
    report_date: date,
    time_code: str | None,
    eps_actual: Any,
    today: date | None,
    now_et: datetime | None,
) -> str:
    if not _is_missing_text(eps_actual):
        return "reported"
    if today is None:
        return "upcoming"
    if report_date < today:
        return "reported"
    if report_date > today:
        return "upcoming"
    if now_et is None:
        return "upcoming"

    code = (time_code or "").strip()
    if code in {"time-pre-market", "time-before-market-open"}:
        deadline = now_et.replace(hour=11, minute=0, second=0, microsecond=0)
        return "reported" if now_et >= deadline else "upcoming"
    if code == "time-after-hours":
        deadline = now_et.replace(hour=18, minute=0, second=0, microsecond=0)
        return "reported" if now_et >= deadline else "upcoming"

    return "upcoming"


def _is_missing_text(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        cleaned = value.strip().replace("&nbsp;", "").replace("&nbsp", "")
        return cleaned in {"", "-", "—", "N/A", "null"}
    return False


class EarningsCollectionError(RuntimeError):
    """The source did not provide a complete earnings calendar."""


def nasdaq_get_earnings_for_date(
    report_date: date,
    *,
    today: date | None = None,
    now_et: datetime | None = None,
    timeout_s: int = 5,
    include_links: bool = True,
) -> list[dict[str, Any]]:
    date_str = report_date.isoformat()
    url = f"https://api.nasdaq.com/api/calendar/earnings?date={urllib.parse.quote_plus(date_str)}"

    def _call() -> list[dict[str, Any]]:
        t0 = time.time()
        _limiter_acquire(NASDAQ_LIMITER, "nasdaq")
        waited_s = time.time() - t0
        rate_limited = waited_s >= 0.01
        print(f"[nasdaq_fetch] url={url} rate_limited={rate_limited} waited_s={waited_s:.3f}")
        r = requests.get(url, headers=_nasdaq_headers(), timeout=timeout_s)
        if r.status_code != 200:
            raise HttpStatusError(r.status_code, f"HTTP {r.status_code}")
        payload = r.json()
        data = payload.get("data")
        if not isinstance(data, dict) or "rows" not in data:
            raise EarningsCollectionError("Missing Nasdaq earnings rows")
        rows = data["rows"]
        if rows is None and str(data.get("totalRecords")) == "0":
            return []
        if not isinstance(rows, list) or (not rows and str(data.get("totalRecords", 0)) != "0"):
            raise EarningsCollectionError("Invalid Nasdaq earnings rows")

        out: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                raise EarningsCollectionError("Invalid Nasdaq earnings row")
            ticker_raw = row.get("symbol")
            ticker = str(ticker_raw).strip().upper() if ticker_raw else None
            if not ticker or not isinstance(ticker_raw, str):
                raise EarningsCollectionError("Missing Nasdaq earnings symbol")
            company_raw = row.get("name")
            company = str(company_raw).strip() if company_raw else None

            eps_estimate = row.get("epsForecast")
            eps_actual = row.get("eps")
            revenue_estimate = row.get("revenueForecast") or row.get("revenueEstimate") or row.get("revenueForecastFormatted")
            revenue_actual = row.get("revenue") or row.get("revenueActual") or row.get("reportedRevenue")

            time_code = row.get("time")
            status = _nasdaq_status(
                report_date=report_date,
                time_code=str(time_code) if time_code is not None else None,
                eps_actual=eps_actual,
                today=today,
                now_et=now_et,
            )
            earnings_release_url = sec_company_filings_url(ticker=ticker, form_type="8-K") if include_links else None
            transcript_search_url = seekingalpha_transcripts_url(ticker) if include_links else None

            out.append(
                {
                    "ticker": ticker,
                    "company": company,
                    "release_time": _nasdaq_time_label(str(time_code) if time_code is not None else None),
                    "eps_estimate": str(eps_estimate).strip() if not _is_missing_text(eps_estimate) else None,
                    "eps_actual": str(eps_actual).strip() if not _is_missing_text(eps_actual) else None,
                    "revenue_estimate": str(revenue_estimate).strip() if not _is_missing_text(revenue_estimate) else None,
                    "revenue_actual": str(revenue_actual).strip() if not _is_missing_text(revenue_actual) else None,
                    "status": status,
                    "report_date": date_str,
                    "earnings_release_url": earnings_release_url,
                    "transcript_search_url": transcript_search_url,
                    "source_url": url,
                    "source": "nasdaq",
                    "last_year_eps": (str(row.get("lastYearEPS")).strip() if not _is_missing_text(row.get("lastYearEPS")) else None),
                    "last_year_report_date": (
                        str(row.get("lastYearRptDt")).strip() if not _is_missing_text(row.get("lastYearRptDt")) else None
                    ),
                }
            )
        return out

    return _retry(_call, attempts=1, base_sleep_s=0.5, max_sleep_s=4.0, label="nasdaq_fetch")


_daily_earnings: TTLCache[list[dict[str, Any]]] = TTLCache(max_entries=64)
_daily_failures: TTLCache[bool] = TTLCache(max_entries=64)
_daily_lock = threading.Lock()
_daily_pending: dict[str, concurrent.futures.Future] = {}
_daily_pool = concurrent.futures.ThreadPoolExecutor(
    max_workers=max(1, min(5, int(os.getenv("CALENDAR_FETCH_WORKERS", "4"))))
)


def _earnings_now_et() -> datetime | None:
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("America/New_York"))
    except (ImportError, KeyError):
        return None


def _collect_earnings_day(day: date, anchor: date, key: str) -> None:
    try:
        rows = nasdaq_get_earnings_for_date(day, today=anchor, now_et=_earnings_now_et(), include_links=False)
        # A confirmed empty day must also replace its last successful snapshot.
        with _daily_lock:
            _daily_earnings.set(f"last:{key}", rows, 6 * 3600)
            _daily_earnings.set(key, rows, 300)
    except Exception as exc:
        _daily_failures.set(key, True, 30)
        print(f"[earnings] {day.isoformat()} failed: {type(exc).__name__} "
              f"http_status={_exception_status_code(exc)}")
    finally:
        with _daily_lock:
            _daily_pending.pop(key, None)


_sec_results_cache: TTLCache[list[dict[str, Any]]] = TTLCache(max_entries=8)
_sec_results_lock = threading.Lock()


def _sec_results_filings(monday: date) -> list[dict[str, Any]]:
    """Partial discovery only: an Item 2.02 filing is not an earnings calendar."""
    import re

    now = _earnings_now_et()
    if now is None or now.date() < monday:
        return []
    end = min(now.date(), monday + timedelta(days=4))
    key = f"{monday}:{end}"
    with _sec_results_lock:
        cached = _sec_results_cache.get(key)
        if cached is not None:
            return cached
        _sec_results_cache.set(key, [], 60)
        _limiter_acquire(SEC_LIMITER, "sec")
        response = requests.get(
            "https://efts.sec.gov/LATEST/search-index",
            params={"forms": "8-K", "dateRange": "custom", "startdt": monday.isoformat(),
                    "enddt": end.isoformat(), "q": '"results of operations and financial condition"'},
            headers=_sec_headers(), timeout=(1, 3),
        )
        response.raise_for_status()
        hits = response.json()["hits"]["hits"]
        results = {}
        for hit in hits:
            row = hit.get("_source") or {}
            if row.get("file_type") != "8-K" or "2.02" not in (row.get("items") or []):
                continue
            names, ciks = row.get("display_names"), row.get("ciks")
            if not names or not ciks or len(names) != 1 or len(ciks) != 1:
                continue
            match = re.fullmatch(r"(.+?)\s+\(([A-Z][A-Z0-9.-]{0,14})\)\s+\(CIK (\d{10})\)", names[0])
            accession = row.get("adsh") or ""
            if not match or match[3] != ciks[0] or not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession):
                continue
            try:
                filed = date.fromisoformat(row.get("file_date") or "")
            except ValueError:
                continue
            if not monday <= filed <= end:
                continue
            ticker = match[2]
            if ticker in results and results[ticker]["event_date"] >= filed.isoformat():
                continue
            folder = f"{int(match[3])}/{accession.replace('-', '')}"
            results[ticker] = {
                "ticker": ticker, "company": match[1], "source": "sec-8k",
                "event_date": filed.isoformat(), "status": "filed",
                "source_url": f"https://www.sec.gov/Archives/edgar/data/{folder}/{accession}-index.html",
            }
        rows = sorted(results.values(), key=lambda item: item["event_date"], reverse=True)
        _sec_results_cache.set(key, rows, 300)
        return rows


def collect_calendar_earnings(
    anchor_date: date | None = None, *, limit: int | None = None, wait_s: float = 1.5,
    include_filings: bool = False,
) -> tuple[list[dict[str, Any]], list[date]]:
    """Keep Nasdaq gaps explicit even when related SEC filings are available."""
    anchor = anchor_date or get_logical_today()
    monday = anchor - timedelta(days=anchor.weekday())
    days = [monday + timedelta(days=i) for i in range(5)]
    # Status depends on the logical day, even within the same week.
    keys = {d: f"{anchor.isoformat()}:{d.isoformat()}" for d in days}
    futures = []
    with _daily_lock:
        for day in sorted(days, key=lambda d: (abs((d - anchor).days), d)):
            key = keys[day]
            if _daily_earnings.get(key) is not None or _daily_failures.get(key):
                continue
            if key not in _daily_pending:
                _daily_pending[key] = _daily_pool.submit(_collect_earnings_day, day, anchor, key)
            futures.append(_daily_pending[key])
    if futures:
        concurrent.futures.wait(futures, timeout=wait_s)

    items, missing, fallback = [], [], []
    with _daily_lock:
        for day, key in keys.items():
            rows = _daily_earnings.get(key)
            if rows is None:
                missing.append(day)
                saved = _daily_earnings.get(f"last:{key}")
                if saved is None:
                    saved = _daily_earnings.get(f"last:{anchor - timedelta(days=1)}:{day}")
                fallback.extend(saved or [])
            else:
                items.extend(dict(row) for row in rows)

    # Keep gaps visible. A newer date for the same ticker supersedes stale schedules.
    seen = {row.get("ticker") for row in items}
    for row in fallback:
        ticker = row.get("ticker")
        if not ticker or ticker in seen:
            continue
        actual = any(not _is_missing_text(row.get(k)) for k in ("eps_actual", "revenue_actual"))
        if not actual and (row.get("status") != "upcoming" or row.get("report_date", "") < anchor.isoformat()):
            continue
        items.append({**row, "status": "reported"} if actual else dict(row))
        seen.add(ticker)
    if include_filings and not items and missing:
        try:
            filings = _sec_results_filings(monday)
            return [dict(row) for row in filings[:limit]], missing
        except (requests.RequestException, KeyError, TypeError, ValueError, AttributeError) as exc:
            print(f"[earnings] SEC fallback unavailable: {type(exc).__name__}")
    if limit is not None and limit > 0:
        items = _select_calendar_earnings(items, limit=limit, anchor_date=anchor)
    return items, missing


def nasdaq_get_weekly_earnings(
    anchor_date: date | None = None,
    *,
    limit: int | None = None,
    include_links: bool = True,
    require_complete: bool = False,
) -> list[dict[str, Any]]:
    if anchor_date is None:
        anchor_date = get_logical_today()

    week_start = anchor_date - timedelta(days=anchor_date.weekday())
    days = [week_start + timedelta(days=i) for i in range(5)]

    now_et = _earnings_now_et()
    earnings: list[dict[str, Any]] = []
    fetch_days = days
    if limit is not None and limit > 0:
        fetch_days = sorted(days, key=lambda d: (abs((d - anchor_date).days), d))

    max_workers = max(1, min(len(fetch_days), int(os.getenv("CALENDAR_FETCH_WORKERS", "4"))))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_day = {
            executor.submit(
                nasdaq_get_earnings_for_date,
                d,
                today=anchor_date,
                now_et=now_et,
                include_links=include_links,
            ): d
            for d in fetch_days
        }
        for future in concurrent.futures.as_completed(future_to_day):
            d = future_to_day[future]
            try:
                earnings.extend(future.result())
            except Exception as e:
                if require_complete:
                    raise EarningsCollectionError(f"Nasdaq earnings unavailable for {d.isoformat()}") from e
                print(f"[nasdaq_fetch] date={d.isoformat()} failed error={type(e).__name__}: {e}")

    if limit is not None and limit > 0:
        earnings = _select_calendar_earnings(earnings, limit=limit, anchor_date=anchor_date)
    return earnings


def _select_calendar_earnings(
    earnings: list[dict[str, Any]],
    *,
    limit: int,
    anchor_date: date,
) -> list[dict[str, Any]]:
    today_iso = anchor_date.isoformat()
    upcoming_target = (limit + 1) // 2
    reported_target = limit - upcoming_target

    upcoming_items = [
        item
        for item in earnings
        if str(item.get("status") or "").strip().lower() != "reported"
    ]
    reported_items = [
        item
        for item in earnings
        if str(item.get("status") or "").strip().lower() == "reported"
    ]

    def upcoming_sort_key(item: dict[str, Any]) -> tuple[int, str, str]:
        report_date = str(item.get("report_date") or "")
        rank = 0 if report_date >= today_iso else 1
        return (rank, report_date, str(item.get("ticker") or ""))

    def reported_sort_key(item: dict[str, Any]) -> tuple[str, str]:
        return (str(item.get("report_date") or ""), str(item.get("ticker") or ""))

    selected = (
        sorted(upcoming_items, key=upcoming_sort_key)[:upcoming_target]
        + sorted(reported_items, key=reported_sort_key, reverse=True)[:reported_target]
    )
    if len(selected) < limit:
        selected_keys = {(item.get("ticker"), item.get("report_date"), item.get("status")) for item in selected}
        backfill = [
            item
            for item in sorted(earnings, key=upcoming_sort_key)
            if (item.get("ticker"), item.get("report_date"), item.get("status")) not in selected_keys
        ]
        selected.extend(backfill[: limit - len(selected)])
    return selected[:limit]


def get_weekly_earnings(
    *, limit: int | None = None, include_links: bool = True, require_complete: bool = False
) -> list[dict[str, Any]]:
    if require_complete:
        return nasdaq_get_weekly_earnings(limit=limit, include_links=include_links, require_complete=True)
    nasdaq_list: list[dict[str, Any]] = []
    try:
        nasdaq_list = nasdaq_get_weekly_earnings(limit=limit, include_links=include_links)
    except Exception as e:
        print(f"[earnings] nasdaq_failed error={type(e).__name__}: {e}")

    marketbeat_list: list[dict[str, Any]] = []
    try:
        marketbeat_list = marketbeat_get_weekly_earnings() if limit is None else []
    except Exception as e:
        print(f"[earnings] marketbeat_failed error={type(e).__name__}: {e}")

    if not nasdaq_list and not marketbeat_list:
        return []

    merged: list[dict[str, Any]] = []
    seen_tickers = set()

    for item in nasdaq_list:
        ticker = (item.get("ticker") or "").strip().upper()
        if ticker:
            seen_tickers.add(ticker)
        merged.append(item)

    for item in marketbeat_list:
        ticker = (item.get("ticker") or "").strip().upper()
        if ticker in seen_tickers:
            for existing in merged:
                if (existing.get("ticker") or "").strip().upper() == ticker:
                    if item.get("status") == "reported" and existing.get("status") != "reported":
                        existing["status"] = "reported"
                    if item.get("eps_actual") and not existing.get("eps_actual"):
                        existing["eps_actual"] = item.get("eps_actual")
                    if item.get("eps_estimate") and not existing.get("eps_estimate"):
                        existing["eps_estimate"] = item.get("eps_estimate")
                    if item.get("revenue_actual") and not existing.get("revenue_actual"):
                        existing["revenue_actual"] = item.get("revenue_actual")
                    if item.get("revenue_estimate") and not existing.get("revenue_estimate"):
                        existing["revenue_estimate"] = item.get("revenue_estimate")
                    break
        else:
            if ticker:
                seen_tickers.add(ticker)
            merged.append(item)

    return merged


def _eia_crude_change(content: bytes, release: date, period: date) -> str | None:
    import re

    table = BeautifulSoup(content, "html.parser")
    stamp = table.select_one("td.Update")
    if not stamp or "Thousand Barrels" not in table.get_text(" ", strip=True):
        return None
    try:
        reported = datetime.strptime(stamp.get_text(strip=True), "Release Date: %m/%d/%Y")
        if reported.date() != release:
            return None
        # WCESTUS1 excludes strategic reserves. Never substitute a neighboring series.
        links = table.select('tr.DataRow a[href*="s=WCESTUS1&"]')
        if len(links) != 1:
            return None
        row = links[0].find_parent("tr", class_="DataRow")
        headers = [th.get_text(strip=True) for th in row.find_parent("table").find_all("th")]
        dates = [datetime.strptime(h, "%m/%d/%y").date() for h in headers
                 if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{2}", h)]
        values = [td.get_text(strip=True) for td in row.select("td.DataB, td.Current2")]
        if len(dates) != len(values) or dates[-2:] != [period - timedelta(days=7), period]:
            return None
        if not all(re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)", v) for v in values[-2:]):
            return None
        previous, current = (int(v.replace(",", "")) for v in values[-2:])
        return f"{(current - previous) / 1000:.3f}M"
    except ValueError:
        return None


def _fomc_minutes(content: bytes, release: date) -> dict[str, str] | None:
    import re
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    from zoneinfo import ZoneInfo

    eastern = ZoneInfo("America/New_York")
    origin = "https://www.federalreserve.gov"
    for item in ET.fromstring(content).findall("./channel/item"):
        title = item.findtext("title") or ""
        if not title.startswith("Minutes of the Federal Open Market Committee,"):
            continue
        try:
            published = parsedate_to_datetime(item.findtext("pubDate") or "")
        except (ValueError, TypeError, OverflowError):
            continue
        if published.utcoffset() is None or published > datetime.now(timezone.utc):
            continue
        # Match the US publication day, not the meeting date or the Korean day.
        if published.astimezone(eastern).date() != release:
            continue
        link = item.findtext("link") or ""
        prefix = f"{origin}/newsevents/pressreleases/monetary{release:%Y%m%d}"
        if not re.fullmatch(re.escape(prefix) + r"[a-z]\.htm", link):
            continue
        response = requests.get(link, timeout=(3, 5))
        response.raise_for_status()
        page = BeautifulSoup(response.content, "html.parser")
        paths = {a["href"] for a in page.select("a[href]")
                 if re.fullmatch(r"/monetarypolicy/fomcminutes\d{8}\.htm", a["href"])}
        if len(paths) == 1:
            return {"status": "reported", "actual_source_url": origin + paths.pop()}
    return None


def _claims_release(content: bytes, release: date) -> dict[str, str] | None:
    import io
    import re
    import pdfplumber

    period = release - timedelta(days=(release.weekday() - 5) % 7 or 7)
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        text = " ".join((pdf.pages[0].extract_text() or "").split())
    stamp = re.search(r"\(Eastern\) \w+, (\w+ \d{1,2}, \d{4})", text)
    if not stamp or datetime.strptime(stamp[1], "%B %d, %Y").date() != release:
        return None
    week = f"{period:%B} {period.day}"
    match = re.search(
        rf"week ending {week}, the advance figure for seasonally adjusted initial claims was ([\d,]+)\b",
        text, re.I,
    )
    if not match:
        return None
    actual = f"{int(match[1].replace(',', '')) / 1000:g}K"
    return {"actual": actual, "actual_period_end": period.isoformat()}


def _petroleum_release(content: bytes, release: date) -> dict[str, str] | None:
    period = release - timedelta(days=(release.weekday() - 4) % 7 or 7)
    actual = _eia_crude_change(content, release, period)
    return {"actual": actual, "actual_period_end": period.isoformat()} if actual else None


# Optional verification adapters, not an allowlist for the calendar itself.
_REPORTS = {
    "fomc meeting minutes": ("https://www.federalreserve.gov/feeds/press_monetary.xml", _fomc_minutes),
    "unemployment claims": ("https://www.dol.gov/ui/data.pdf", _claims_release),
    "crude oil inventories": ("https://www.eia.gov/dnav/pet/pet_stoc_wstk_dcu_nus_w.htm", _petroleum_release),
}


def official_report_key(event: str) -> str | None:
    key = " ".join(event.casefold().split())
    return key if key in _REPORTS else None


def collect_official_actual(event: str, start: datetime) -> dict[str, str] | None:
    from zoneinfo import ZoneInfo

    key = official_report_key(event)
    if not key or start.utcoffset() is None or start > datetime.now(timezone.utc):
        return None
    url, parse = _REPORTS[key]
    response = requests.get(url, timeout=(3, 5))
    response.raise_for_status()
    result = parse(response.content, start.astimezone(ZoneInfo("America/New_York")).date())
    if not result:
        return None
    return {"status": "reported", "actual_source_url": url, **result}


def forexfactory_get_weekly_economic_calendar(
    anchor_date: date | None = None, *, timeout_s: float = 5
) -> list[dict[str, Any]]:
    """Include all USD events in the Korean week, even without a known verifier."""
    from zoneinfo import ZoneInfo

    today = anchor_date or get_logical_today()
    monday = today - timedelta(days=today.weekday())
    korea = ZoneInfo("Asia/Seoul")
    eastern = ZoneInfo("America/New_York")
    response = requests.get(
        "https://nfs.faireconomy.media/ff_calendar_thisweek.json", timeout=timeout_s
    )
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list) or not rows:
        raise ValueError("Missing Forex Factory weekly calendar")

    events = {}
    now = datetime.now(korea)
    for row in rows:
        if not isinstance(row, dict) or not row.get("country"):
            raise ValueError("Invalid Forex Factory calendar row")
        if row["country"] != "USD":
            continue
        title = str(row.get("title") or "").strip()
        start = datetime.fromisoformat(str(row.get("date") or "").replace("Z", "+00:00"))
        if not title or start.utcoffset() is None:
            raise ValueError("Missing Forex Factory event name or timezone")
        local = start.astimezone(korea)
        if not monday <= local.date() < monday + timedelta(days=7):
            continue
        importance = str(row.get("impact") or "").strip().lower()
        actual = None
        if local <= now and not _is_missing_text(row.get("actual")):
            actual = str(row["actual"]).strip()
        identity = (local, " ".join(title.casefold().split()))
        if identity in events and actual is None:
            continue
        events[identity] = {
            "source": "forexfactory",
            "source_date": start.astimezone(eastern).date().isoformat(),
            "event": title,
            "country": "US",
            "start": local.isoformat(),
            "event_date": local.date().isoformat(),
            "release_time": local.strftime("%H:%M"),
            "importance": importance if importance in {"high", "medium", "low"} else infer_economic_importance(title),
            "consensus": None if _is_missing_text(row.get("forecast")) else str(row["forecast"]).strip(),
            "previous": None if _is_missing_text(row.get("previous")) else str(row["previous"]).strip(),
            "actual": actual,
            "status": "upcoming" if local > now else "reported" if actual else "unknown",
        }
    if not events:
        raise ValueError("No matching USD events for the requested week")
    return list(events.values())


def nasdaq_get_economic_calendar_for_date(
    report_date: date,
    timeout_s: int = 5,
) -> list[dict[str, Any]]:
    date_str = report_date.isoformat()
    url = f"https://api.nasdaq.com/api/calendar/economicevents?date={urllib.parse.quote_plus(date_str)}"

    def _call() -> list[dict[str, Any]]:
        t0 = time.time()
        _limiter_acquire(NASDAQ_LIMITER, "nasdaq")
        waited_s = time.time() - t0
        rate_limited = waited_s >= 0.01
        print(f"[nasdaq_econ_fetch] url={url} rate_limited={rate_limited} waited_s={waited_s:.3f}")
        r = requests.get(url, headers=_nasdaq_headers(), timeout=timeout_s)
        if r.status_code != 200:
            raise HttpStatusError(r.status_code, f"HTTP {r.status_code}")
        payload = r.json()
        data = payload.get("data")
        if not isinstance(data, dict) or "rows" not in data:
            raise ValueError("Missing Nasdaq economic rows")
        rows = data["rows"]
        if rows is None and str(data.get("totalRecords")) == "0":
            return []
        if not isinstance(rows, list) or (not rows and str(data.get("totalRecords", 0)) != "0"):
            raise ValueError("Invalid Nasdaq economic rows")

        out: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict) or not str(row.get("eventName") or "").strip():
                raise ValueError("Invalid Nasdaq economic event")
            event_name = row["eventName"]

            country = str(row.get("country") or "").strip()
            # Filter for US indicators only
            if country.lower() not in {"united states", "us"}:
                continue

            gmt_time = str(row.get("gmt") or "").strip()
            kst_date_str, kst_time_str = convert_et_to_kst(date_str, gmt_time)
            actual = str(row.get("actual") or "").strip() if not _is_missing_text(row.get("actual")) else None
            consensus = str(row.get("consensus") or "").strip() if not _is_missing_text(row.get("consensus")) else None
            previous = str(row.get("previous") or "").strip() if not _is_missing_text(row.get("previous")) else None

            out.append({
                "event": str(event_name).strip(),
                "event_date": kst_date_str,
                "country": country,
                "importance": infer_economic_importance(str(event_name).strip()),
                "actual": actual,
                "consensus": consensus,
                "previous": previous,
                "release_time": kst_time_str,
                "status": "reported" if actual else "upcoming",
            })
        return out

    return _retry(_call, attempts=1, base_sleep_s=0.5, max_sleep_s=4.0, label="nasdaq_econ_fetch")


def nasdaq_get_weekly_economic_calendar(anchor_date: date | None = None, *, limit: int | None = None) -> list[dict[str, Any]]:
    events, _ = nasdaq_collect_weekly_economic_calendar(anchor_date, limit=limit)
    return events


def nasdaq_collect_weekly_economic_calendar(
    anchor_date: date | None = None, *, limit: int | None = None
) -> tuple[list[dict[str, Any]], list[date]]:
    """Return available events and failed source dates before KST conversion."""
    if anchor_date is None:
        anchor_date = get_logical_today()

    week_start = anchor_date - timedelta(days=anchor_date.weekday())
    days = [week_start + timedelta(days=i) for i in range(5)]

    econ_events: list[dict[str, Any]] = []
    failed_dates: list[date] = []
    fetch_days = days
    if limit is not None and limit > 0:
        fetch_days = sorted(days, key=lambda d: (abs((d - anchor_date).days), d))

    max_workers = max(1, min(len(fetch_days), int(os.getenv("CALENDAR_FETCH_WORKERS", "4"))))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_day = {
            executor.submit(nasdaq_get_economic_calendar_for_date, d): d
            for d in fetch_days
        }
        for future in concurrent.futures.as_completed(future_to_day):
            d = future_to_day[future]
            try:
                econ_events.extend(future.result())
            except Exception as e:
                failed_dates.append(d)
                print(f"[nasdaq_econ_fetch] date={d.isoformat()} failed error={type(e).__name__}: {e}")

    if limit is not None and limit > 0:
        econ_events = _select_economic_events(econ_events, limit=limit, anchor_date=anchor_date)
    return econ_events, sorted(failed_dates)


def _select_economic_events(
    events: list[dict[str, Any]],
    *,
    limit: int,
    anchor_date: date,
) -> list[dict[str, Any]]:
    today_iso = anchor_date.isoformat()
    importance_rank = {"high": 0, "medium": 1, "low": 2}

    def sort_key(item: dict[str, Any]) -> tuple[int, str, int, str]:
        event_date = str(item.get("event_date") or "")
        status = str(item.get("status") or "").strip().lower()
        date_rank = 0 if event_date >= today_iso else 1
        status_rank = 0 if status == "upcoming" else 1
        return (
            date_rank,
            event_date,
            importance_rank.get(str(item.get("importance") or "").lower(), 3),
            str(item.get("event") or ""),
        )

    return sorted(events, key=sort_key)[:limit]


def infer_economic_importance(event_name: str) -> str:
    name = event_name.lower()
    high_keywords = [
        "nonfarm",
        "payroll",
        "unemployment rate",
        "cpi",
        "consumer price",
        "pce",
        "fed interest rate",
        "fomc",
        "interest rate decision",
        "gdp",
        "gross domestic product",
        "retail sales",
        "ism manufacturing",
        "ism services",
        "pmi",
        "jolts",
    ]
    low_keywords = [
        "bill auction",
        "note auction",
        "bond auction",
        "redbook",
        "mba",
        "api weekly",
    ]
    if any(keyword in name for keyword in high_keywords):
        return "high"
    if any(keyword in name for keyword in low_keywords):
        return "low"
    return "medium"
