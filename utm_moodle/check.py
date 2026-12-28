"""One check and one Telegram outbox for the timer, CLI and phone."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException

from . import app, events
from .client import AuthError, MoodleClient, MoodleError
from .config import Config
from .mute import load_muted
from .notify import _chunks, format_digest, format_report
from .scan import Report, run_check
from .state import exclusive, get_meta, set_meta
from .telegram import TelegramError

NETWORK_ALERT_AFTER = 3
AUTH_HINT = "Moodle token expired or invalid. Run <code>utm-moodle setup --moodle-only</code>."
NO_CHANGES = "Nothing new on Moodle."
PARTIAL = "Some Moodle sections could not be checked. Try /scan again later."


@dataclass
class Result:
    report: Report | None = None
    error: str = ""
    message: str = ""
    failures: int = 0
    telegram_error: str = ""


def run(cfg: Config, client: MoodleClient, conn: sqlite3.Connection,
        send: Callable[[str], None] | None, *, defer: bool = False, interactive: bool = False) -> Result:
    """Hold the lock through delivery and stamping, not just run_check's transaction.

    A phone request joining a scheduled check uses its completion status. If the
    other process crashed, deferred alerts or failed delivery, retry normally.
    """
    site = client.base_url
    result = Result()

    def notify(text: str) -> bool:
        if not send or result.telegram_error:
            return False
        try:
            send(text)
            return True
        except RuntimeError as exc:
            result.telegram_error = str(exc) if isinstance(exc, TelegramError) else "Telegram send failed."
            return False

    with exclusive("check") as waited:
        if waited and interactive:
            previous = get_meta(conn, site, "check_result")
            if previous:
                notify(previous)
                return result
        with conn:
            set_meta(conn, site, "check_result", "")
        if send:
            _flush(conn, site, notify)
        try:
            scan = run_check(client, conn, cfg)
            _recovered(conn, site, notify)
            rows = events.pending(conn, site)
            out = events.report_from(conn, site, cfg, rows)
            out.errors = scan.errors
            result.report = out
            if cfg.digest_hour is not None:
                out.due_soon = []  # the morning digest covers these instead
            changed = out.baseline or out.has_changes
            if changed and send:
                parts = _chunks(format_report(out, interactive=interactive))
                _deliver(conn, site, notify, parts, rows[-1]["id"])
            elif not changed or not defer:
                events.mark_notified(conn, [r["id"] for r in rows])
            if send and cfg.digest_hour is not None:
                _maybe_digest(cfg, client, conn, site, notify)
        except AuthError:
            result.error, result.message = "auth", AUTH_HINT
        except MoodleError as exc:
            reason = "Moodle redirected the request." if "redirected" in str(exc) else "Moodle check failed."
            result.error = "moodle"
            result.message = (f"{reason} If the semester changed, "
                              "run <code>utm-moodle setup --moodle-only</code>.")
        except (OSError, HTTPException):
            result.error = "network"
            result.failures = int(get_meta(conn, site, "net_failures") or 0) + 1
            with conn:
                set_meta(conn, site, "net_failures", str(result.failures))
            result.message = "Could not reach Moodle. Check the laptop’s connection and try again."

        if result.error:
            _alert(conn, site, notify, result, interactive)
            summary = result.message
        else:
            summary = "The running check sent its updates above." if changed else NO_CHANGES
            if scan.errors:
                summary = PARTIAL
            if interactive and (scan.errors or not changed):
                notify(summary)
        if send and not result.telegram_error:
            with conn:
                set_meta(conn, site, "check_result", summary)
        return result


def _deliver(conn, site, notify, parts: list[str], through: int) -> None:
    """After each confirmed part, keep only the unsent tail of a large report."""
    for index, part in enumerate(parts):
        if not notify(part):
            return
        with conn:
            if index + 1 < len(parts):
                set_meta(conn, site, "report_tail", json.dumps([through, parts[index + 1:]]))
            else:
                conn.execute("DELETE FROM meta WHERE site=? AND key='report_tail'", (site,))
                conn.execute("UPDATE events SET notified_at=? WHERE site=? AND id<=? AND notified_at IS NULL",
                             (int(time.time()), site, through))


def _flush(conn, site, notify) -> None:
    legacy = get_meta(conn, site, "outbox")  # text outbox from before the events table
    if legacy and notify("<i>(delayed from an earlier check)</i>\n" + legacy):
        with conn:
            conn.execute("DELETE FROM meta WHERE site=? AND key='outbox'", (site,))
    tail = get_meta(conn, site, "report_tail")
    if tail:
        through, parts = json.loads(tail)
        _deliver(conn, site, notify, parts, through)


def _alert(conn, site, notify, result: Result, interactive: bool) -> None:
    """One alert per failure kind, but always answer a direct request."""
    key = f"alerted:{result.error}"
    if not interactive:
        if get_meta(conn, site, key) or (result.error == "auth" and get_meta(conn, site, "auth_alerted")):
            return
        if result.error == "network" and result.failures < NETWORK_ALERT_AFTER:
            return
    text = result.message
    if result.error == "network" and not interactive:
        text = (f"The last {result.failures} checks could not reach Moodle. "
                "You’ll hear when checks recover.")
    if notify(f"⚠️ UTM eLearning watcher: {text}"):
        with conn:
            set_meta(conn, site, key, str(int(time.time())))


def _recovered(conn, site, notify) -> None:
    with conn:
        alerted = conn.execute("DELETE FROM meta WHERE site=? AND (key LIKE 'alerted:%' "
                               "OR key='auth_alerted')", (site,)).rowcount
        conn.execute("DELETE FROM meta WHERE site=? AND key='net_failures'", (site,))
    if alerted:
        notify("✅ UTM eLearning watcher: checks are working again.")


def _maybe_digest(cfg, client, conn, site, notify) -> None:
    lt = time.localtime()
    today = time.strftime("%Y-%m-%d", lt)
    if lt.tm_hour < cfg.digest_hour or get_meta(conn, site, "digest_date") == today:
        return
    with exclusive("moodle"):
        items = [e for e in app.upcoming(client, 2, cfg.overdue_days, cfg.course_names,
                                         muted=load_muted(conn, site)) if not e["muted"]]
    text = format_digest(items)
    if not text or notify(text):
        with conn:
            set_meta(conn, site, "digest_date", today)
