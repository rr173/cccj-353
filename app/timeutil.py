"""Time helpers.

All instants in the database use one fixed-width UTC representation so that
text comparison is chronological comparison, both in SQL and in Python.
"""
from __future__ import annotations

from datetime import datetime, timezone

DB_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def parse_instant(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_db(value: str | datetime) -> str:
    return parse_instant(value).strftime(DB_FORMAT)


