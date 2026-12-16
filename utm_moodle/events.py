"""The notification outbox: findings recorded by the scan, sent by `check`.

Scanning and notifying are separate, so a scan started from Claude (MCP
whats_new) shows the findings without consuming the next Telegram alert, and a
failed Telegram send simply leaves the events pending for the next run."""

from __future__ import annotations

import json
import sqlite3
import time

from .config import Config
from .scan import EVENT_KINDS, Report, course_label


def _courses(conn: sqlite3.Connection, site: str, cfg: Config) -> dict[int, str]:
    latest = conn.execute("SELECT MAX(last_seen) FROM courses WHERE site=?", (site,)).fetchone()[0]
    return {r["courseid"]: course_label({"id": r["courseid"], **dict(r)}, cfg.course_names)
            for r in conn.execute("SELECT courseid, shortname, fullname FROM courses "
                                  "WHERE site=? AND last_seen=?", (site, latest))}


def report_from(conn: sqlite3.Connection, site: str, cfg: Config, rows: list[sqlite3.Row],
                now: int | None = None) -> Report:
    """Rebuild a Report (for format_report) from event rows."""
    now = int(now or time.time())
    rep = Report(site=site, courses=_courses(conn, site, cfg))
    for r in rows:
        item = json.loads(r["payload"])
        if r["kind"] == "baseline":
            rep.baseline = True
        elif r["kind"] == "due_soon" and (item.get("timesort") or 0) < now:
            continue  # the reminder is moot once the deadline has passed
        elif r["kind"] in EVENT_KINDS:
            getattr(rep, r["kind"]).append(item)
    rep.pending_count = conn.execute(
        "SELECT COUNT(*) FROM files WHERE site=? AND pending IS NOT NULL", (site,)).fetchone()[0]
    rep.tracked_files = conn.execute(
        "SELECT COUNT(*) FROM files WHERE site=?", (site,)).fetchone()[0]
    return rep


def pending(conn: sqlite3.Connection, site: str) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM events WHERE site=? AND notified_at IS NULL "
                        "ORDER BY id", (site,)).fetchall()


def recent(conn: sqlite3.Connection, site: str, since: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM events WHERE site=? AND created>=? ORDER BY id",
                        (site, since)).fetchall()


def mark_notified(conn: sqlite3.Connection, ids: list[int], now: int | None = None) -> None:
    with conn:
        conn.executemany("UPDATE events SET notified_at=? WHERE id=?",
                         [(int(now or time.time()), i) for i in ids])
