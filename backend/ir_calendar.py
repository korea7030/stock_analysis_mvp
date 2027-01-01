"""Discover earnings notices from configured issuer feeds, not on the HTTP request path."""
from __future__ import annotations

import math
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Optional
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from dateutil.parser import parse
from lxml import etree

from .cache import TTLCache

IR_FEEDS = {
    "AMD": "https://ir.amd.com/news-events/press-releases/rss",
    "INTC": "https://www.intc.com/news-events/press-releases/rss",
    "KLAC": "https://ir.kla.com/news-events/press-releases/rss",
    "NKE": "https://investors.nike.com/news-events/press-releases/rss",
    "KO": "https://investors.coca-colacompany.com/news-events/press-releases/rss",
    "STZ": "https://ir.cbrands.com/news-events/press-releases/rss",
    "XOM": "https://investor.exxonmobil.com/company-information/press-releases/rss",
    "META": "https://investor.atmeta.com/rss/pressrelease.aspx",
    "NFLX": "https://ir.netflix.net/rss/PressRelease.aspx",
    "BAC": "https://newsroom.bankofamerica.com/rssfeed",
    "RBLX": "https://ir.roblox.com/rss/pressrelease.aspx",
    "ABNB": "https://investors.airbnb.com/rss/pressrelease.aspx",
    "MU": "https://investors.micron.com/rss/pressrelease.aspx",
    "BLK": "https://ir.blackrock.com/rss/pressrelease.aspx",
    "CAT": "https://investors.caterpillar.com/rss/pressrelease.aspx",
    "VLO": "https://investorvalero.com/rss/pressrelease.aspx",
}
_NOTICE = re.compile(
    r"\b(?:(?:to|will) (?:announce|report|release|host)|sets?|(?:re)?schedules?|"
    r"announces? .*\b(?:dates?|timing|schedule|conference call|webcast))\b",
    re.I,
)
_RESULTS = re.compile(
    r"\b(?:earnings|financial reporting dates?|financial results|"
    r"(?:quarter|year|Q[1-4])(?: (?:fiscal |FY ?)?\d{4})? results)\b",
    re.I,
)


@dataclass(frozen=True)
class IRNotice:
    ticker: str
    title: str
    url: str
    published_at: datetime  # Publication of the notice, NOT the scheduled release.


_cache: TTLCache[tuple[IRNotice, ...]] = TTLCache(max_entries=128)


def _download(url: str) -> bytes:
    with requests.get(url, timeout=(2, 5), stream=True, allow_redirects=False,
                      headers={"User-Agent": "Finnblog IR calendar (+https://finnblog.pe.kr/)"}) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_content(65536):
            body.extend(chunk)
            if len(body) > 2_000_000:
                raise ValueError("Oversized IR document")
        return bytes(body)


def _read_feed(ticker: str) -> tuple[IRNotice, ...]:
    url = IR_FEEDS[ticker]
    key = f"{ticker}:{url}"
    cached = _cache.get(key)
    if cached is not None:
        return cached
    root = etree.fromstring(_download(url), etree.XMLParser(resolve_entities=False, no_network=True))
    items = root.findall("./channel/item")
    if root.tag != "rss" or not items:
        raise ValueError("Missing RSS items")
    notices = {}
    for item in items:
        title = " ".join(item.findtext("title", "").split())
        if not (_NOTICE.search(title) and _RESULTS.search(title)):
            continue
        target = urlsplit(item.findtext("link", "").strip())
        if target.scheme not in {"https", "http"} or target.netloc != urlsplit(url).netloc:
            continue
        # Some HTTPS feeds still publish same-host HTTP permalinks.
        link = target._replace(scheme="https", fragment="").geturl()
        try:
            stamp = parsedate_to_datetime(item.findtext("pubDate", ""))
            if stamp.utcoffset() is not None:
                notices[link] = IRNotice(ticker, title, link, stamp.astimezone(timezone.utc))
        except (TypeError, ValueError, OverflowError):
            continue
    result = tuple(notices.values())
    _cache.set(key, result, 3600)
    return result


def collect_ir_notices() -> tuple[list[IRNotice], list[str]]:
    """Return announcement candidates and tickers whose feeds could not be verified."""
    notices, failed = [], []
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {ticker: pool.submit(_read_feed, ticker) for ticker in IR_FEEDS}
        for ticker, job in jobs.items():
            try:
                notices.extend(job.result())
            except (requests.RequestException, etree.XMLSyntaxError, ValueError, OverflowError):
                failed.append(ticker)
    return notices, failed


@dataclass(frozen=True)
class IRRelease:
    notice: IRNotice
    release_date: date  # Issuer date, not a midnight timestamp.
    fiscal_quarter: int
    fiscal_year: Optional[int]


_QUARTERS = ("first", "second", "third", "fourth")
_QUARTER = re.compile(r"\b(?:Q([1-4])|(first|second|third|fourth)[ -]quarter)\b", re.I)
_YEAR = re.compile(r"\b(?:and full[ -]year )?(?:FY\s*|fiscal (?:year )?)?(20\d{2})\b", re.I)
_RELEASE = re.compile(
    r"(?:\b(?:will|to) (?:report|release|post|announce|publish)\b"
    r"(?:(?!conference|webcast|call\b)[^.;]){0,100}?\b(?:results|earnings)\b"
    r"(?: for (?:its |the )?[^.;]{0,50}? ended [a-z]+ \d{1,2}, 20\d{2},?)?"
    r"(?: and business outlook on its investor relations website at [\w.-]+)?"
    r"|\b(?:financial results|earnings) will be (?:released|announced|published))"
    r"(?: after market close| before market open)?"
    r"(?: on)?(?: (?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?)? "
    r"([a-z]{3,9}\.? \d{1,2})(?:st|nd|rd|th)?\b(?:,? (20\d{2}))?", re.I,
)


def extract_ir_release(notice: IRNotice) -> Optional[IRRelease]:
    """Resolve one quarter only. Ignore conference-only and conflicting announcements."""
    title = notice.title
    matches = list(_QUARTER.finditer(title))
    if len(matches) != 1:
        return None
    q = matches[0]
    quarter = int(q[1]) if q[1] else _QUARTERS.index(q[2].lower()) + 1
    year = _YEAR.match(title[q.end():].strip()) or re.search(
        r"\b(?:FY\s*|fiscal (?:year )?)(20\d{2})\s*$", title[:q.start()], re.I
    )
    published = notice.published_at.astimezone(ZoneInfo("America/New_York")).date()
    text = [title]
    if not _RELEASE.search(title):
        if urlsplit(notice.url).scheme != "https" or urlsplit(notice.url).netloc != urlsplit(IR_FEEDS[notice.ticker]).netloc:
            return None
        page = BeautifulSoup(_download(notice.url), "html.parser")
        text.extend(" ".join(p.get_text(" ", strip=True).split()) for p in page.select("p"))
    dates = set()
    for paragraph in text:
        for day, explicit_year in _RELEASE.findall(paragraph):
            try:
                candidate = parse(f"{day} {explicit_year or published.year}").date()
                if not explicit_year and candidate < published:
                    candidate = candidate.replace(year=published.year + 1)
            except ValueError:
                continue
            # Do not roll stale notices into the next reporting cycle.
            if 0 <= (candidate - published).days <= 100:
                dates.add(candidate)
    if len(dates) != 1:
        return None
    return IRRelease(notice, dates.pop(), quarter, int(year[1]) if year else None)


IR_EVENT_PAGES = {
    "HD": "https://ir.homedepot.com/events-and-presentations",
    "UNH": "https://www.unitedhealthgroup.com/investors.html",
}


@dataclass(frozen=True)
class IREvent:
    ticker: str
    title: str
    url: str
    kind: str
    start: date | datetime  # Date-only entries must not be converted to midnight.


def _ics_events(ticker: str, url: str, data: bytes) -> list[IREvent]:
    """Read single-occurrence IR events only; never infer release time from a call."""
    text = re.sub(rb"\r?\n[ \t]", b"", data).decode("utf-8-sig").replace("\r\n", "\n")
    if not text.startswith("BEGIN:VCALENDAR\n") or not text.rstrip().endswith("END:VCALENDAR"):
        raise ValueError("Invalid IR calendar")
    if re.search(r"^METHOD:CANCEL$", text, re.M | re.I):
        return []
    events = []
    for block in re.findall(r"^BEGIN:VEVENT\n(.*?)^END:VEVENT$", text, re.M | re.S):
        block = block.split("BEGIN:VALARM", 1)[0]
        if re.search(r"^(?:STATUS:(?:CANCELLED|TENTATIVE)|RRULE|RECURRENCE-ID|RDATE)", block, re.M | re.I):
            continue
        titles = re.findall(r"^SUMMARY(?:;[^:\n]*)?:(.+)$", block, re.M)
        starts = re.findall(r"^DTSTART([^:\n]*):(.+)$", block, re.M)
        if len(titles) != 1 or len(starts) != 1 or not _RESULTS.search(titles[0]):
            continue
        title = titles[0].strip()
        if re.search(r"\b(?:call|webcast|interview|conference)\b", title, re.I):
            kind = "call"
        elif re.search(r"\b(?:release|announcement)\b", title, re.I):
            kind = "release"
        else:
            continue
        params, value = starts[0]
        try:
            if params == ";VALUE=DATE":
                start = datetime.strptime(value, "%Y%m%d").date()
            elif not params and value.endswith("Z"):
                start = datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            elif params.startswith(";TZID="):
                zone = params[6:].strip('"')
                tz = ZoneInfo("America/New_York" if zone == "Eastern Standard Time" else zone)
                start = datetime.strptime(value, "%Y%m%dT%H%M%S").replace(tzinfo=tz)
                if start.utcoffset() != start.replace(fold=1).utcoffset():
                    continue
            else:
                continue
        except (ValueError, KeyError):
            continue
        events.append(IREvent(ticker, title, url, kind, start))
    return events


_event_cache: TTLCache[tuple[IREvent, ...]] = TTLCache(max_entries=128)


def collect_ir_events() -> tuple[list[IREvent], list[str]]:
    events, failed = {}, set()
    for ticker, page in IR_EVENT_PAGES.items():
        key = f"{ticker}:{page}"
        cached = _event_cache.get(key)
        if cached is not None:
            for event in cached:
                events[ticker, event.kind, event.start] = event
            continue
        try:
            html = BeautifulSoup(_download(page), "html.parser")
            host = urlsplit(page).netloc
            links = set()
            for anchor in html.select("a[href]"):
                link = urlsplit(urljoin(page, anchor["href"]))
                if (link.scheme == "https" and link.netloc in (host, host.removeprefix("www."))
                        and link.path.lower().endswith(".ics")):
                    links.add(link._replace(netloc=host, fragment="").geturl())
        except (requests.RequestException, ValueError):
            failed.add(ticker)
            continue
        if not links or len(links) > 12:
            failed.add(ticker)
        for url in sorted(links)[:12]:
            try:
                for event in _ics_events(ticker, url, _download(url)):
                    events[ticker, event.kind, event.start] = event
            except (requests.RequestException, ValueError):
                failed.add(ticker)
        if ticker not in failed:
            _event_cache.set(key, tuple(e for e in events.values() if e.ticker == ticker), 3600)
    return list(events.values()), sorted(failed)


@dataclass(frozen=True)
class SECActual:
    ticker: str
    period_end: date
    filed: date
    accession: str
    diluted_eps: Optional[float]
    revenue_usd: Optional[float]


_actual_cache: TTLCache[SECActual] = TTLCache(max_entries=256)


def collect_sec_actual(release: IRRelease) -> Optional[SECActual]:
    """Background collection only. Missing facts are not evidence of a pending release."""
    from . import clients

    ticker = release.notice.ticker
    year, quarter = release.fiscal_year, release.fiscal_quarter
    today = datetime.now(ZoneInfo("America/New_York")).date()
    if not year or quarter not in (1, 2, 3, 4) or release.release_date > today:
        return None
    key = f"{ticker}:{year}:{quarter}:{release.release_date}"
    cached = _actual_cache.get(key)
    if cached is not None:
        return cached
    cik = clients.sec_ticker_to_cik(ticker)
    if not cik:
        return None
    clients._limiter_acquire(clients.SEC_LIMITER, "sec")
    response = requests.get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json",
                            headers=clients._sec_headers(), timeout=(2, 8))
    response.raise_for_status()
    payload = response.json()
    if str(payload.get("cik", "")).zfill(10) != cik:
        raise ValueError("SEC issuer mismatch")
    facts = payload["facts"].get("us-gaap", {})
    form, fp = ("10-K", "FY") if quarter == 4 else ("10-Q", f"Q{quarter}")
    groups = {}
    for tag, unit in (("EarningsPerShareDiluted", "USD/shares"),
                      ("RevenueFromContractWithCustomerExcludingAssessedTax", "USD"),
                      ("Revenues", "USD"), ("SalesRevenueNet", "USD")):
        for row in facts.get(tag, {}).get("units", {}).get(unit, []):
            if (row.get("form"), row.get("fy"), row.get("fp")) != (form, year, fp):
                continue
            try:
                start, end, filed = (date.fromisoformat(row[k]) for k in ("start", "end", "filed"))
            except (KeyError, TypeError, ValueError):
                continue
            # SEC repeats prior-year comparatives under the filing's fiscal year.
            if not (80 <= (end - start).days <= 100 and 0 <= (release.release_date - end).days <= 90
                    and release.release_date <= filed <= today and (filed - end).days <= 120):
                continue
            accn, value = row.get("accn"), row.get("val")
            if not isinstance(accn, str) or not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accn):
                continue
            if type(value) in (int, float) and math.isfinite(value):
                group = groups.setdefault((start, end, filed, accn), {"USD/shares": set(), "USD": set()})
                group[unit].add(value)
    if len(groups) != 1:
        return None
    (_, end, filed, accn), amounts = next(iter(groups.items()))
    # Only a unique value per metric is usable within this filing and period.
    eps = next(iter(amounts["USD/shares"])) if len(amounts["USD/shares"]) == 1 else None
    revenue = next(iter(amounts["USD"])) if len(amounts["USD"]) == 1 else None
    if eps is None and revenue is None:
        return None
    result = SECActual(ticker, end, filed, accn, eps, revenue)
    _actual_cache.set(key, result, 900 if eps is None or revenue is None else 3600)
    return result
