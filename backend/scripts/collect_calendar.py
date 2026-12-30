"""Local weekly snapshots: python -m backend.scripts.collect_calendar OUTPUT_DIR"""
import argparse
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from backend import clients


def _supplement_economic(items: list, failed: list, prior: list, monday: date) -> list:
    def identity(row):
        return row.get("source_date"), row.get("event"), row.get("start")

    if failed:
        try:
            feed = clients.forexfactory_get_weekly_economic_calendar(monday)
        except Exception as exc:
            print(f"Forex Factory unavailable: {type(exc).__name__}")
        else:
            # Keep recovered Nasdaq days intact, even if the fallback uses other titles.
            recovered = {row["source_date"] for row in items if row.get("source") != "forexfactory"}
            seen = {identity(row) for row in items}
            for row in feed:
                day = row["source_date"]
                if day in failed and day not in recovered and identity(row) not in seen:
                    items.append({**row, "kind": "economic"})
                    seen.add(identity(row))

    published = {identity(row): row for row in prior
                 if row.get("source") == "forexfactory" and row.get("actual")}
    for item in items:
        if item.get("source") != "forexfactory" or item.get("actual"):
            continue
        if item.get("event") not in {"Unemployment Claims", "Crude Oil Inventories"}:
            continue
        try:
            start = datetime.fromisoformat(item["start"])
            if start.utcoffset() is None or start > datetime.now(timezone.utc):
                continue
            saved = published.get(identity(item))
            if saved:
                actual = {key: saved[key] for key in ("actual", "actual_source_url", "actual_period_end")}
            else:
                actual = clients.collect_official_actual(item["event"], start)
            if actual and actual.get("actual"):
                item.update(actual, status="reported")
        except Exception as exc:
            print(f"Official report unavailable: {item.get('event')} {type(exc).__name__}")
    return items


def collect_week(root: Path, monday: date, kind: str) -> dict:
    if monday.weekday() != 0 or kind not in {"earnings", "economic"}:
        raise ValueError("Expected Monday and earnings or economic")
    directory = root / monday.isoformat()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{kind}.json"
    prior = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    if prior.get("week_start") != monday.isoformat() or prior.get("kind") != kind:
        prior = {}

    items, failed = [], []
    for offset in range(5):
        day = monday + timedelta(days=offset)
        key = day.isoformat()
        try:
            if kind == "earnings":
                rows = clients.nasdaq_get_earnings_for_date(day, include_links=False)
            else:
                rows = clients.nasdaq_get_economic_calendar_for_date(day)
            batch = []
            for row in rows:
                event_date = row.get("event_date") or row.get("report_date")
                local_day = date.fromisoformat(event_date)
                if monday <= local_day < monday + timedelta(days=7):
                    batch.append({**row, "kind": kind, "source_date": key, "event_date": event_date})
            items.extend(batch)
        except Exception as exc:
            print(f"{kind} {key}: {type(exc).__name__}")
            failed.append(key)
            items.extend(row for row in prior.get("items", []) if row.get("source_date") == key
                         and row.get("kind") == kind and monday <= date.fromisoformat(row["event_date"]) < monday + timedelta(days=7))

    if kind == "economic":
        items = _supplement_economic(items, failed, prior.get("items", []), monday)
    now = datetime.now(timezone.utc).isoformat()
    snapshot = {
        "kind": kind, "week_start": monday.isoformat(), "collected_at": now,
        "last_success_at": prior.get("last_success_at") if failed else now,
        "failed_dates": failed, "items": items,
    }
    with NamedTemporaryFile(dir=directory, mode="w", encoding="utf-8", delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            json.dump(snapshot, tmp, ensure_ascii=False, allow_nan=False)
            tmp.close()
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
    return snapshot


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--week-start", type=date.fromisoformat)
    args = parser.parse_args()
    today = datetime.now(timezone(timedelta(hours=9))).date()
    week = args.week_start or today - timedelta(days=today.weekday())
    for category in ("earnings", "economic"):
        result = collect_week(args.output, week, category)
        print(category, week, len(result["items"]), result["failed_dates"])
