from __future__ import annotations

import os
import re
import warnings
from datetime import datetime
from html import escape
from typing import Any, Callable

from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

from .clients import (
    get_weekly_earnings,
    get_sec_downloader,
    sec_download_filing_url,
    sec_get_exhibit_urls,
    sec_get_filing_html,
    sec_get_filing_metadatas,
)

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)


# ----------------------------
# 기본 스키마
# ----------------------------

def init_schema():
    return {
        "meta": {
            "company_name": None,
            "ticker": None,
            "report_type": None,
            "period_end": None,
            "filing_date": None,
            "unit": None,
            "accession_number": None,
            "source_url": None,
        },
        "metrics": {},
        "sections": {},
        "tables": {
            "income_statement": None,
            "balance_sheet": None,
            "cash_flow": None,
        },
        "last_updated": datetime.now().isoformat(),
    }


# ----------------------------
# 숫자 파싱
# ----------------------------

_number_re = re.compile(r"-?\d[\d,]*\.?\d*")


def parse_number(text: str) -> float | None:
    text = text.strip()
    if not text:
        return None
    if text in {"—", "-", "–", "— —"}:
        return None

    neg = ("(" in text and ")" in text) or text.lstrip().startswith("(")
    m = _number_re.search(text.replace(" ", ""))
    if not m:
        return None

    try:
        val = float(m.group(0).replace(",", ""))
    except ValueError:
        return None

    return -val if neg else val


def _ix_nonfraction_is_negative(tag) -> bool:
    return str(tag.attrs.get("sign") or "").strip() == "-"


def _apply_ix_sign_markers(soup: BeautifulSoup) -> None:
    for ix in soup.find_all("ix:nonfraction"):
        if not _ix_nonfraction_is_negative(ix):
            continue
        text = ix.get_text(" ", strip=True)
        if not text or text.startswith("-") or text.startswith("("):
            continue
        if parse_number(text) is None:
            continue
        ix.string = f"({text})"


def pct_change(curr: float, prev: float) -> float | None:
    if abs(prev) < 1e-9:
        return None
    return (curr - prev) / abs(prev) * 100.0


def _iter_row_numeric_cells(row):
    # iXBRL 공시는 모든 실제 재무 숫자를 <ix:nonfraction>으로 태깅하므로,
    # 라벨 셀의 각주 번호 "(1)"이 음수로 잘못 잡히지 않도록 그 시그널을 우선 신뢰한다.
    has_ix = bool(row.find("ix:nonfraction"))
    for td in row.find_all("td"):
        if has_ix and not td.find("ix:nonfraction"):
            continue
        ix = td.find("ix:nonfraction")
        txt = td.get_text(" ", strip=True)
        val = parse_number(txt)
        if val is not None and ix is not None and _ix_nonfraction_is_negative(ix):
            val = -abs(val)
        if val is None:
            continue
        yield td, val


def _row_contains_percentage_metric(row) -> bool:
    for cell in row.find_all(["td", "th"]):
        if "%" in cell.get_text(" ", strip=True):
            return True
    return False


_month_name_re = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\b",
    re.I,
)


def _row_is_period_header(row) -> bool:
    text = row.get_text(" ", strip=True).replace("\xa0", " ")
    if not text:
        return True
    if _month_name_re.search(text) and _year_re.search(text):
        return True
    return bool(re.search(r"\b(months ended|quarter ended|year ended|years ended)\b", text, re.I))


# ----------------------------
# Income Statement Badge
# ----------------------------

def annotate_income_html(income_html: str) -> str:
    if not income_html:
        return income_html

    soup = BeautifulSoup(income_html, "lxml")

    # 표 전체에서 연도 헤더 순서를 한 번 결정 — 컬럼이 ascending([2024, 2025]) 인 경우
    # 첫 numeric 셀이 previous, 두 번째가 current 가 됨 (AMZN 같은 케이스).
    year_order = _infer_year_order(soup)
    ascending = len(year_order) >= 2 and year_order[0] < year_order[1]

    def is_expense_like_row(tr) -> bool:
        label = ""
        for cell in tr.find_all(["td", "th"]):
            text = cell.get_text(" ", strip=True).replace("\xa0", " ")
            if text and parse_number(text) is None:
                label = text
                break
        normalized = " ".join(label.lower().split())
        if not normalized:
            return False
        if re.search(r"\bother income\s*\(expense\)", normalized):
            return False
        if re.search(r"\bincome\s*\(loss\)", normalized):
            return False
        if re.search(r"\bincome\s*\(expense\)", normalized):
            return False
        return any(
            keyword in normalized
            for keyword in [
                "cost of",
                "cost of sales",
                "total cost",
                "expense",
                "expenses",
                "research and development",
                "selling, general",
                "general and administrative",
                "marketing, general",
                "amortization",
                "depreciation",
                "income tax provision",
                "provision for income taxes",
                "tax provision",
            ]
        )

    def expense_direction(current: float, previous: float) -> float:
        current_magnitude = abs(current)
        previous_magnitude = abs(previous)
        if current_magnitude == previous_magnitude:
            return 0.0
        return previous_magnitude - current_magnitude

    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        if not tds:
            continue

        numeric_cells = list(_iter_row_numeric_cells(tr))

        # 반드시 4개 (3M curr / prev, 9M curr / prev)
        if len(numeric_cells) < 4:
            continue
        if _row_contains_percentage_metric(tr):
            continue
        if _row_is_period_header(tr):
            continue

        # 연도 헤더 행(예: 2024 | 2025 | 2024 | 2025) 에는 배지를 박지 않는다.
        # 모든 numeric 값이 1900~2099 범위의 정수이면 헤더 행으로 간주.
        if all(1900 <= v <= 2099 and float(v).is_integer() for _td, v in numeric_cells):
            continue

        if ascending:
            # [3M-prev, 3M-curr, 9M-prev, 9M-curr]
            (_, v3p) = numeric_cells[0]
            (td_3m_curr, v3c) = numeric_cells[1]
            (_, v9p) = numeric_cells[2]
            (td_9m_curr, v9c) = numeric_cells[3]
        else:
            # [3M-curr, 3M-prev, 9M-curr, 9M-prev]
            (td_3m_curr, v3c) = numeric_cells[0]
            (_, v3p) = numeric_cells[1]
            (td_9m_curr, v9c) = numeric_cells[2]
            (_, v9p) = numeric_cells[3]

        expense_like = is_expense_like_row(tr)

        def make_badge(pct, direction=None):
            span = soup.new_tag("span")

            existing = span.get("class")
            if isinstance(existing, list):
                class_str = " ".join(str(c) for c in existing)
            elif isinstance(existing, str):
                class_str = existing
            else:
                class_str = ""

            def add_class(class_name: str) -> None:
                nonlocal class_str
                classes = [c for c in class_str.split(" ") if c]
                if class_name not in classes:
                    classes.append(class_name)
                class_str = " ".join(classes)

            add_class("delta-badge")
            if pct is None:
                add_class("delta-na")
                span["class"] = class_str
                span.string = "N/A"
                return span
            direction = pct if direction is None else direction
            arrow = "▲" if direction > 0 else "▼" if direction < 0 else "•"
            add_class("delta-up" if direction > 0 else "delta-down" if direction < 0 else "delta-flat")
            span["class"] = class_str
            span.string = f"{arrow} {pct:+.1f}%"
            return span

        pc3 = pct_change(v3c, v3p)
        pc9 = pct_change(v9c, v9p)
        direction_3m = expense_direction(v3c, v3p) if expense_like else pc3
        direction_9m = expense_direction(v9c, v9p) if expense_like else pc9

        td_3m_curr.append(" ")
        td_3m_curr.append(make_badge(pc3, direction_3m))

        td_9m_curr.append(" ")
        td_9m_curr.append(make_badge(pc9, direction_9m))

    return str(soup)


# ----------------------------
# META 추출
# ----------------------------

MetaDict = dict[str, "str | None"]


def extract_meta(html: str, ticker: str, form: str) -> MetaDict:
    soup = BeautifulSoup(html, "lxml-xml")
    company = None
    period_end = None

    for tag in soup.find_all(True):
        nm = str(tag.attrs.get("name") or "").lower()
        if "entityregistrantname" in nm:
            company = tag.get_text(strip=True)
        elif "documentperiodenddate" in nm:
            period_end = tag.get_text(strip=True)

    lower_html = html.lower()
    unit = None
    if "(in millions" in lower_html:
        unit = "(in millions)"
    elif "(in thousands" in lower_html:
        unit = "(in thousands)"
    elif "(in billions" in lower_html:
        unit = "(in billions)"

    return {
        "company_name": company,
        "ticker": ticker,
        "report_type": form,
        "period_end": period_end,
        "filing_date": None,
        "unit": unit,
        "accession_number": None,
        "source_url": None,
    }


# ----------------------------
# 테이블 추출
# ----------------------------


INCOME_MIN_SCORE = 5
BALANCE_MIN_SCORE = 4
CASHFLOW_MIN_SCORE = 4


def _table_text_with_context(table) -> str:
    table_text = table.get_text(" ", strip=True).lower()
    prev = table.find_previous(
        [
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "p",
            "div",
            "center",
            "b",
            "strong",
        ]
    )
    prev_text = prev.get_text(" ", strip=True).lower() if prev else ""
    if len(prev_text) > 200:
        prev_text = ""
    return f"{prev_text} {table_text}".strip()


def _table_features(table) -> dict[str, float | int | bool | str]:
    text = _table_text_with_context(table)
    link_count = len(table.find_all("a"))
    ix_count = len(table.find_all("ix:nonfraction"))

    numeric_cells_total = 0
    numeric_rows_with_2 = 0
    nonempty_cells = 0
    for tr in table.find_all("tr"):
        row_numeric = 0
        for td in tr.find_all("td"):
            cell_text = td.get_text(" ", strip=True)
            if cell_text:
                nonempty_cells += 1
            if parse_number(cell_text) is not None:
                numeric_cells_total += 1
                row_numeric += 1
        if row_numeric >= 2:
            numeric_rows_with_2 += 1

    numeric_ratio = (numeric_cells_total / nonempty_cells) if nonempty_cells else 0.0
    toc_flag = (
        ("table of contents" in text)
        or ("contents" in text and "table" in text)
        or (re.search(r"\bpart\s+[ivx]+\b", text) is not None)
        or ((re.search(r"\bitem\s+\d+[a-z]?\b", text) is not None) and (text.count("item ") >= 3))
    )
    period_cue = any(
        substr in text
        for substr in [
            "three months ended",
            "six months ended",
            "nine months ended",
            "year ended",
            "years ended",
            "as of",
            "unaudited",
        ]
    )
    non_primary_flag = any(
        substr in text
        for substr in [
            "selected financial data",
            "quarterly data",
            "supplementary",
            # Avoid matching unrelated strings like "S&P 500 Index".
            "index to financial",
        ]
    )

    return {
        "text": text,
        "link_count": link_count,
        "ix_count": ix_count,
        "numeric_cells_total": numeric_cells_total,
        "numeric_rows_with_2": numeric_rows_with_2,
        "nonempty_cells": nonempty_cells,
        "numeric_ratio": numeric_ratio,
        "toc_flag": toc_flag,
        "period_cue": period_cue,
        "non_primary_flag": non_primary_flag,
    }


def _score_base(f: dict[str, float | int | bool | str]) -> int:
    """Base score shared across all statement kinds."""
    score = 0
    if bool(f["toc_flag"]):
        score -= 6
    if bool(f["non_primary_flag"]):
        score -= 2
    if int(f["link_count"]) >= 10 and float(f["numeric_ratio"]) < 0.20:
        score -= 3

    numeric_cells_total = int(f["numeric_cells_total"])
    numeric_rows_with_2 = int(f["numeric_rows_with_2"])
    ix_count = int(f["ix_count"])

    if numeric_cells_total >= 10:
        score += 2
    elif numeric_cells_total >= 6:
        score += 1
    if numeric_rows_with_2 >= 3:
        score += 2
    elif numeric_rows_with_2 >= 2:
        score += 1
    if ix_count >= 8:
        score += 2
    elif ix_count >= 4:
        score += 1

    return score


def _score_income(f: dict[str, float | int | bool | str]) -> int:
    text = str(f["text"])
    score = _score_base(f)

    if any(
        k in text
        for k in [
            "statements of operations",
            "statement of operations",
            "income statement",
            "statements of income",
            "statements of earnings",
        ]
    ):
        score += 3

    line_score = 0
    if "revenue" in text or "net sales" in text:
        line_score += 1
    if "net income" in text or "net loss" in text:
        line_score += 1
    if "gross profit" in text:
        line_score += 1
    if "operating income" in text:
        line_score += 1
    if "earnings per share" in text:
        line_score += 1
    if "cost of revenue" in text or "cost of sales" in text:
        line_score += 1
    score += min(line_score, 4)

    if bool(f["period_cue"]):
        score += 1
    return score


def _score_balance(f: dict[str, float | int | bool | str]) -> int:
    text = str(f["text"])
    score = _score_base(f)

    if any(k in text for k in ["balance sheet", "statement of financial position"]):
        score += 3

    line_score = 0
    if "total assets" in text:
        line_score += 1
    if "total liabilities" in text:
        line_score += 1
    if (
        "total equity" in text
        or "stockholders" in text
        # U+0027 (straight apostrophe) vs U+2019 (curly quote)
        or "shareholders' equity" in text
        or "shareholders’ equity" in text
    ):
        line_score += 1
    if "cash and cash equivalents" in text:
        line_score += 1
    score += min(line_score, 4)

    if "as of" in text:
        score += 1
    return score


def _score_cashflow(f: dict[str, float | int | bool | str]) -> int:
    text = str(f["text"])
    score = _score_base(f)

    if any(k in text for k in ["statement of cash flows", "statements of cash flows", "cash flows"]):
        score += 3

    line_score = 0
    if "operating activities" in text:
        line_score += 1
    if "investing activities" in text:
        line_score += 1
    if "financing activities" in text:
        line_score += 1
    if "net cash" in text or "net cash provided" in text:
        line_score += 1
    score += min(line_score, 4)

    if bool(f["period_cue"]):
        score += 1
    return score


_text_value_re = re.compile(r"\$?\s*(?:\([\d,.]+\)|[\d,.]+|—|-)")
_text_row_re = re.compile(
    r"([^\.]{3,220}?)\s*\.{5,}\s*"
    r"((?:\$?\s*(?:\([\d,.]+\)|[\d,.]+|—|-))"
    r"(?:\s+\$?\s*(?:\([\d,.]+\)|[\d,.]+|—|-)){1,3})"
)


def _normalize_statement_text(soup: BeautifulSoup) -> str:
    return re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()


def _slice_between(text: str, start_markers: list[str], end_markers: list[str]) -> str:
    lower = text.lower()
    starts = [lower.find(marker.lower()) for marker in start_markers]
    starts = [idx for idx in starts if idx >= 0]
    if not starts:
        return ""
    start = min(starts)

    ends = [lower.find(marker.lower(), start + 1) for marker in end_markers]
    ends = [idx for idx in ends if idx >= 0]
    end = min(ends) if ends else len(text)
    return text[start:end]


def _parse_text_statement_rows(section_text: str, expected_values: int) -> list[tuple[str, list[str]]]:
    rows: list[tuple[str, list[str]]] = []
    for match in _text_row_re.finditer(section_text):
        raw_label = re.sub(r"\s+", " ", match.group(1)).strip()
        values = [v.strip() for v in _text_value_re.findall(match.group(2))]
        if len(values) < expected_values:
            continue
        values = values[:expected_values]
        label = raw_label
        # Text extracted from image-backed earnings slides can glue header copy to the first row.
        for marker in [
            "Revenue",
            "Cash and cash equivalents",
            "Operating activities",
            "Net cash provided by",
        ]:
            marker_idx = label.lower().rfind(marker.lower())
            if marker_idx > 0:
                label = label[marker_idx:]
                break
        rows.append((label, values))
    return rows


def _synthetic_table_html(title: str, years: list[str], rows: list[tuple[str, list[str]]]) -> str | None:
    if not rows:
        return None
    header_cells = "".join(f"<td>{escape(year)}</td>" for year in years)
    body_rows = [
        f"<tr><td>{escape(title)}</td>{header_cells}</tr>",
    ]
    for label, values in rows:
        value_cells = "".join(f"<td>{escape(value)}</td>" for value in values)
        body_rows.append(f"<tr><td>{escape(label)}</td>{value_cells}</tr>")
    return "<table>" + "".join(body_rows) + "</table>"


def _extract_text_statement_tables(soup: BeautifulSoup) -> tuple[str | None, str | None, str | None]:
    text = _normalize_statement_text(soup)
    if not text or "....." not in text:
        return None, None, None

    income_section = _slice_between(
        text,
        ["Consolidated Statements of Operations", "Consolidated Statements of Income"],
        ["Reconciliation of Net Loss", "Consolidated Balance Sheets"],
    )
    balance_section = _slice_between(
        text,
        ["Consolidated Balance Sheets", "Condensed Consolidated Balance Sheets"],
        ["Consolidated Statements of Cash", "Net cash provided by", "About "],
    )
    cashflow_section = _slice_between(
        text,
        ["Consolidated Statements of Cash", "Net cash provided by"],
        ["About ", "Forward Looking Statements"],
    )

    income_rows = _parse_text_statement_rows(income_section, expected_values=4)
    balance_rows = _parse_text_statement_rows(balance_section, expected_values=2)
    cashflow_rows = _parse_text_statement_rows(cashflow_section, expected_values=2)

    income_html = _synthetic_table_html(
        "Consolidated Statements of Operations",
        ["2026", "2025", "2026", "2025"],
        income_rows,
    )
    balance_html = _synthetic_table_html(
        "Consolidated Balance Sheets",
        ["2026", "2025"],
        balance_rows,
    )
    cashflow_html = _synthetic_table_html(
        "Consolidated Statements of Cash Flows",
        ["2026", "2025"],
        cashflow_rows,
    )
    return income_html, balance_html, cashflow_html

def extract_raw_tables(html):
    soup = BeautifulSoup(html, "lxml")
    _apply_ix_sign_markers(soup)

    best_income: tuple[int, str | None] = (-999, None)
    best_balance: tuple[int, str | None] = (-999, None)
    best_cashflow: tuple[int, str | None] = (-999, None)

    for table in soup.find_all("table"):
        f = _table_features(table)
        income_score = _score_income(f)
        balance_score = _score_balance(f)
        cashflow_score = _score_cashflow(f)

        if income_score > best_income[0]:
            best_income = (income_score, str(table))
        if balance_score > best_balance[0]:
            best_balance = (balance_score, str(table))
        if cashflow_score > best_cashflow[0]:
            best_cashflow = (cashflow_score, str(table))

    income_html = best_income[1] if best_income[0] >= INCOME_MIN_SCORE else None
    balance_html = best_balance[1] if best_balance[0] >= BALANCE_MIN_SCORE else None
    cashflow_html = best_cashflow[1] if best_cashflow[0] >= CASHFLOW_MIN_SCORE else None

    if not (income_html and balance_html and cashflow_html):
        text_income, text_balance, text_cashflow = _extract_text_statement_tables(soup)
        income_html = income_html or text_income
        balance_html = balance_html or text_balance
        cashflow_html = cashflow_html or text_cashflow

    return income_html, balance_html, cashflow_html


def _row_numeric_values(row) -> list[float]:
    return [val for _td, val in _iter_row_numeric_cells(row)]


_year_re = re.compile(r"\b(19|20)\d{2}\b")


def _infer_year_order(table_soup: BeautifulSoup) -> list[int]:
    rows = table_soup.find_all("tr")
    for row in rows[:10]:
        years: list[int] = []
        for cell in row.find_all(["th", "td"]):
            txt = cell.get_text(" ", strip=True)
            for m in _year_re.finditer(txt):
                try:
                    years.append(int(m.group(0)))
                except ValueError:
                    continue
        distinct: list[int] = []
        for y in years:
            if y not in distinct:
                distinct.append(y)
        if len(distinct) >= 2:
            return distinct
    return []


def _maybe_reverse_by_year_order(values: list[float], year_order: list[int]) -> list[float]:
    if len(values) < 2:
        return values
    if len(year_order) < 2:
        return values
    if year_order[0] < year_order[1]:
        return list(reversed(values))
    return values


def _quarter_values(soup: BeautifulSoup, row) -> list[float]:
    # SEC headers often span multiple cells for currency symbols and spacing.
    def spans(tr):
        start = 0
        for cell in tr.find_all(["td", "th"], recursive=False):
            width = str(cell.get("colspan", "1"))
            if not re.fullmatch(r"[1-9][0-9]{0,3}", width) or cell.get("rowspan", "1") != "1":
                return
            end = start + int(width)
            yield start, end, cell
            start = end

    groups = []
    for header in soup.find_all("tr")[:10]:
        for left, right, cell in spans(header):
            label = " ".join(cell.stripped_strings).lower()
            if re.match(r"^(?:(?:three|3)\s+months|quarter)\s+ended\b", label):
                groups.append((left, right))
    if len(groups) != 1:
        return []
    left, right = groups[0]
    numbers = {id(cell): value for cell, value in _iter_row_numeric_cells(row)}
    values = [numbers[id(cell)] for start, end, cell in spans(row)
              if left <= start and end <= right and id(cell) in numbers]
    for header in soup.find_all("tr")[:10]:
        years = [int(cell.get_text(strip=True)) for start, end, cell in spans(header)
                 if left <= start and end <= right and _year_re.fullmatch(cell.get_text(strip=True))]
        if len(years) == 2 and len(values) == 2 and years[0] != years[1]:
            return _maybe_reverse_by_year_order(values, years)
    return []


def _find_row_values(table_html: str | None, keywords: list[str], *, quarterly: bool = False) -> list[float]:
    if not table_html:
        return []
    soup = BeautifulSoup(table_html, "lxml")
    year_order = _infer_year_order(soup)
    for row in soup.find_all("tr"):
        text = row.get_text(" ", strip=True).lower()
        if not text:
            continue
        if any(k in text for k in keywords):
            if quarterly:
                if _row_numeric_values(row):
                    return _quarter_values(soup, row)
                continue
            values = _row_numeric_values(row)
            if values:
                return _maybe_reverse_by_year_order(values, year_order)
    return []


def _metric_payload(values: list[float]) -> dict[str, float | None]:
    current = values[0] if len(values) > 0 else None
    previous = values[1] if len(values) > 1 else None
    change = None
    if current is not None and previous is not None:
        change = pct_change(current, previous)
    return {
        "current": current,
        "previous": previous,
        "change_pct": change,
    }


MetricPayload = dict[str, "float | None"]
MetricsDict = dict[str, MetricPayload]


def extract_metrics(
    income_html: str | None,
    balance_html: str | None,
    cashflow_html: str | None,
    *,
    quarterly: bool = False,
) -> MetricsDict:
    revenue_vals = _find_row_values(
        income_html,
        [
            "total revenue",
            "revenue",
            "net sales",
            "total net sales",
            "sales",
            "turnover",
        ],
        quarterly=quarterly,
    )
    gross_profit_vals = _find_row_values(income_html, ["gross profit", "gross margin"], quarterly=quarterly)
    operating_income_vals = _find_row_values(
        income_html,
        [
            "operating income",
            "income from operations",
            "operating profit",
        ],
        quarterly=quarterly,
    )
    net_income_vals = _find_row_values(
        income_html,
        [
            "net income",
            "net earnings",
            "net loss",
            "profit for the period",
            "loss for the period",
            "profit attributable",
            "loss attributable",
        ],
        quarterly=quarterly,
    )
    eps_vals = _find_row_values(income_html, ["earnings per share", "basic earnings per share", "eps"], quarterly=quarterly)

    cash_vals = _find_row_values(balance_html, ["cash and cash equivalents", "cash equivalents", "cash"])
    assets_vals = _find_row_values(balance_html, ["total assets"])
    liabilities_vals = _find_row_values(balance_html, ["total liabilities"])
    equity_vals = _find_row_values(balance_html, ["total shareholders' equity", "stockholders' equity", "total equity"])
    debt_vals = _find_row_values(
        balance_html,
        [
            "long-term debt",
            "long term debt",
            "longterm debt",
            "borrowings",
        ],
    )

    cfo_vals = _find_row_values(cashflow_html, [
        "net cash provided by operating activities",
        "net cash from operating activities",
        "net cash used in operating activities",
        "operating activities",
    ], quarterly=quarterly)
    capex_vals = _find_row_values(cashflow_html, [
        "capital expenditures",
        "purchase of property",
        "purchases of property",
        "additions to property",
        "capex",
    ], quarterly=quarterly)

    metrics = {
        "revenue": _metric_payload(revenue_vals),
        "gross_profit": _metric_payload(gross_profit_vals),
        "operating_income": _metric_payload(operating_income_vals),
        "net_income": _metric_payload(net_income_vals),
        "eps_basic": _metric_payload(eps_vals),
        "cash_and_equivalents": _metric_payload(cash_vals),
        "total_assets": _metric_payload(assets_vals),
        "total_liabilities": _metric_payload(liabilities_vals),
        "total_equity": _metric_payload(equity_vals),
        "long_term_debt": _metric_payload(debt_vals),
        "operating_cash_flow": _metric_payload(cfo_vals),
        "capex": _metric_payload(capex_vals),
    }

    if cfo_vals and capex_vals:
        fcf_current = cfo_vals[0] + capex_vals[0] if len(cfo_vals) > 0 and len(capex_vals) > 0 else None
        fcf_previous = cfo_vals[1] + capex_vals[1] if len(cfo_vals) > 1 and len(capex_vals) > 1 else None
        change = None
        if fcf_current is not None and fcf_previous is not None:
            change = pct_change(fcf_current, fcf_previous)
        metrics["free_cash_flow"] = {
            "current": fcf_current,
            "previous": fcf_previous,
            "change_pct": change,
        }

    return metrics


def extract_sections(
    _html: str,
    _form: str,
    _ticker: str,
    _meta: MetaDict | None = None,
) -> dict[str, str | None]:
    return {
        "mdna": None,
        "risk_factors": None,
        "mdna_diff": None,
        "risk_factors_diff": None,
    }


# ----------------------------
# 메인 분석
# ----------------------------

def run_analysis(
    ticker: str,
    form: str = "10-Q",
    progress_cb: "Callable[[str], None] | None" = None,
    *,
    accession_number: str | None = None,
    document: str | None = None,
) -> dict[str, Any]:
    def _emit(msg: str) -> None:
        if progress_cb is not None:
            progress_cb(msg)

    dl = get_sec_downloader()

    _emit("SEC EDGAR에서 공시 검색 중...")
    if accession_number is None and document is None:
        html, filing_meta, source_url = _get_best_filing_html(dl, ticker=ticker, form=form)
    else:
        html, filing_meta, source_url = _get_exact_exhibit(
            dl, ticker=ticker, form=form, accession_number=accession_number, document=document
        )

    _emit("재무제표 파싱 중...")
    income_html, balance_html, cashflow_html = extract_raw_tables(html)

    if income_html:
        income_html = annotate_income_html(income_html)

    _emit("메트릭 추출 중...")
    schema: dict[str, Any] = init_schema()
    meta = extract_meta(html, ticker, form)
    schema["meta"] = meta
    if filing_meta is not None:
        meta["filing_date"] = getattr(filing_meta, "filing_date", None)
        meta["accession_number"] = getattr(filing_meta, "accession_number", None)
    if source_url:
        meta["source_url"] = source_url
    schema["metrics"] = extract_metrics(
        income_html, balance_html, cashflow_html, quarterly=accession_number is not None
    )
    schema["sections"] = extract_sections(html, form, ticker, meta)
    schema["tables"] = {
        "income_statement": income_html,
        "balance_sheet": balance_html,
        "cash_flow": cashflow_html,
    }

    _emit("완료")
    return schema


def _get_exact_exhibit(
    dl: object, *, ticker: str, form: str, accession_number: str | None, document: str | None
) -> tuple[str, object, str]:
    if (
        form != "8-K"
        or not accession_number
        or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession_number)
        or not document
        or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,190}\.html?", document)
    ):
        raise ValueError("8-K 공시번호와 HTML 첨부 파일명을 함께 지정하세요.")

    # Resolve through the ticker's SEC records, never a caller-supplied URL.
    filings = sec_get_filing_metadatas(dl, ticker=ticker, form=form, limit=100)
    for filing in filings:
        if filing.accession_number != accession_number:
            continue
        cik = str(filing.cik)
        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession_number.replace('-', '')}/{document}"
        primary = getattr(filing, "primary_doc_url", None)
        if not primary or primary.split("?")[0].endswith("/" + document):
            break
        if url not in sec_get_exhibit_urls(cik=cik, accession_number=accession_number):
            break
        return sec_download_filing_url(dl, url=url), filing, url
    raise LookupError("지정한 공시 또는 첨부 문서를 찾을 수 없습니다.")


def _get_best_filing_html(
    dl: object,
    *,
    ticker: str,
    form: str,
) -> tuple[str, object | None, str | None]:
    max_filings = int(os.getenv("SEC_MAX_FILINGS", "5"))
    try:
        metadatas = sec_get_filing_metadatas(dl, ticker=ticker, form=form, limit=max_filings)
    except Exception:
        if form not in {"6-K", "8-K"}:
            return sec_get_filing_html(dl, ticker=ticker, form=form), None, None
        raise

    if form not in {"6-K", "8-K"}:
        latest_meta = metadatas[0] if metadatas else None
        primary = str(getattr(latest_meta, "primary_doc_url", "") or "") if latest_meta is not None else ""
        if primary:
            return sec_download_filing_url(dl, url=primary), latest_meta, primary
        return sec_get_filing_html(dl, ticker=ticker, form=form), latest_meta, None

    # For 6-K/8-K, the latest filing is often non-financial. Try multiple recent filings and exhibits.
    for meta in metadatas:
        cik = str(getattr(meta, "cik", "") or "")
        accession = str(getattr(meta, "accession_number", "") or "")
        primary = str(getattr(meta, "primary_doc_url", "") or "")

        urls: list[str] = []
        if cik and accession:
            urls.extend(sec_get_exhibit_urls(cik=cik, accession_number=accession))
        if primary:
            urls.append(primary)

        # De-dupe while preserving order
        urls = list(dict.fromkeys(urls))

        for url in urls:
            try:
                html = sec_download_filing_url(dl, url=url)
            except Exception:
                continue

            income_html, balance_html, cashflow_html = extract_raw_tables(html)
            if income_html or balance_html or cashflow_html:
                return html, meta, url

    # Fall back to latest single filing; API layer will handle "no_financial_data" if needed.
    return (
        sec_get_filing_html(dl, ticker=ticker, form=form),
        metadatas[0] if metadatas else None,
        None,
    )


def get_marketbeat_earnings():
    return get_weekly_earnings()
