"""Dates that can't be misread: the year when it isn't this year, relative hints,
and ISO-8601 with the timezone for agents."""

from __future__ import annotations

import time
from datetime import datetime

RELATIVE_WITHIN_DAYS = 30


def _local(ts: int) -> datetime:
    return datetime.fromtimestamp(ts).astimezone()


def days_from_now(ts: int, now: int | None = None) -> int:
    """Calendar days from today (local time) to ts: 0 today, 1 tomorrow, -1 yesterday."""
    now = int(time.time() if now is None else now)
    return (_local(ts).date() - _local(now).date()).days


def relative(ts: int, now: int | None = None) -> str:
    d = days_from_now(ts, now)
    if d == 0:
        return "today"
    if d == 1:
        return "tomorrow"
    if d == -1:
        return "yesterday"
    return f"in {d} days" if d > 0 else f"{-d} days ago"


def fmt_time(ts: int | None, now: int | None = None, rel: bool = False) -> str:
    """'Mon 04 Jan 18:00', with the year if it isn't the current year, and with
    rel=True a hint such as '(in 2 days)' for dates within a month."""
    if not ts:
        return "no due date"
    now = int(time.time() if now is None else now)
    dt = _local(ts)
    fmt = "%a %d %b %H:%M" if dt.year == _local(now).year else "%a %d %b %Y %H:%M"
    out = dt.strftime(fmt)
    if rel and abs(days_from_now(ts, now)) <= RELATIVE_WITHIN_DAYS:
        out += f" ({relative(ts, now)})"
    return out


def iso(ts: int | None) -> str | None:
    """'2027-01-04T18:00:00+08:00', or None."""
    return _local(ts).isoformat(timespec="seconds") if ts else None
