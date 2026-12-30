"""Run python -m backend.scripts.publish_calendar with boto3 and R2 credentials."""
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.scripts.collect_calendar import collect_week


def validate(data: dict, week: date, kind: str) -> None:
    if data["week_start"] != week.isoformat() or data["kind"] != kind:
        raise ValueError("Unexpected calendar week or kind")
    if not isinstance(data["items"], list) or not isinstance(data["failed_dates"], list):
        raise ValueError("Invalid snapshot")
    for row in data["items"]:
        if row["kind"] != kind or any(
            not week <= date.fromisoformat(row[field]) < week + timedelta(days=7)
            for field in ("source_date", "event_date")
        ):
            raise ValueError("Out-of-week calendar row")


def publish(client, bucket: str, week: date, kind: str) -> str:
    if week.weekday() != 0 or kind not in {"earnings", "economic"}:
        raise ValueError("Invalid calendar key")
    key = f"calendar/{week.isoformat()}/{kind}.json"
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        # Read before collection so a competing writer cannot be silently overwritten.
        try:
            obj = client.get_object(Bucket=bucket, Key=key)
        except client.exceptions.NoSuchKey:
            condition = {"IfNoneMatch": "*"}
        else:
            condition = {"IfMatch": obj["ETag"]}
            with obj["Body"] as stream:
                raw = stream.read()
            validate(json.loads(raw), week, kind)
            prior = root / week.isoformat() / f"{kind}.json"
            prior.parent.mkdir()
            prior.write_bytes(raw)

        snapshot = collect_week(root, week, kind)
        validate(snapshot, week, kind)
        if snapshot["failed_dates"] and not snapshot["items"]:
            raise ValueError("Refusing to publish incomplete empty calendar")
        client.put_object(
            Bucket=bucket, Key=key, ContentType="application/json",
            Body=json.dumps(snapshot, ensure_ascii=False, allow_nan=False).encode("utf-8"),
            **condition,
        )
        return key


if __name__ == "__main__":
    import boto3

    account = os.environ["R2_ACCOUNT_ID"]
    if not re.fullmatch(r"[0-9a-f]{32}", account):
        raise ValueError("Invalid R2 account ID")
    r2 = boto3.client(
        "s3", region_name="auto", endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
    )
    today = datetime.now(timezone(timedelta(hours=9))).date()
    monday = today - timedelta(days=today.weekday())
    failures = []
    for category in ("earnings", "economic"):
        try:
            print("Published", publish(r2, os.environ["R2_BUCKET"], monday, category))
        except Exception as exc:
            print(category, type(exc).__name__, getattr(exc, "response", {}).get("Error", {}).get("Code"))
            failures.append(category)
    if failures:
        raise SystemExit("Failed to publish: " + ", ".join(failures))
