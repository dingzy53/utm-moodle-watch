"""A phone-sized view of the last scan. Buttons select a version in this list."""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import time
from html import escape

from . import telegram
from .client import MoodleClient
from .config import Config
from .download import download_files, safe_name, select_files
from .notify import fmt_size
from .scan import course_short
from .state import get_meta, set_meta
from .telegram import Bot, TelegramError

PAGE_SIZE = 5
RECENT = 10
BUTTON = re.compile(r"([0-9a-f]{16}):(all|[fp][1-9][0-9]{0,7})")
EXPIRED = "That file list has changed or expired. Use /files for a fresh list."


def _version(row: dict) -> list:
    return [row["id"], row["timemodified"], row["filesize"], row["courseid"]]


def _label(value: str, width: int) -> str:
    text = " ".join(value.split())
    if len(text) > width:
        text = text[:width // 2] + "…" + text[-(width // 2 - 1):]
    return escape(text, quote=False)


def _page(bot, cfg, rows, listing, page, edit=None):
    total = len(listing["versions"])
    first = (page - 1) * PAGE_SIZE
    end = first + len(rows)
    title = "New or updated" if listing["pending"] else "Most recent"
    lines = [f"<b>{title} · {first + 1}–{end} of {total}</b>"]

    def button(label, action):
        return {"text": label, "callback_data": f"{listing['key']}:{action}"}

    choices = []
    for index, row in enumerate(rows, first + 1):
        name = _label(row["filename"], 80)
        course = course_short({**row, "id": row["courseid"]}, cfg.course_names)
        size = fmt_size(row["filesize"]) if row["filesize"] else "size unknown"
        lines += [f"\n<b>{index}.</b> {name}", f"<i>{_label(course, 32)} · {size}</i>"]
        choices.append(button(f"↓ {index}", f"f{index}"))
    keys = [choices]
    if total > 1:
        keys.append([button(f"Download all {total}", "all")])
    nav = []
    if first:
        nav.append(button("‹ Previous", f"p{page - 1}"))
    if end < total:
        nav.append(button("Next ›", f"p{page + 1}"))
    if nav:
        keys.append(nav)
    return bot.message("\n".join(lines), keyboard=keys, edit=edit)


def show(bot: Bot, cfg: Config, conn: sqlite3.Connection) -> None:
    rows = select_files(conn, cfg.base_url, new=True)
    pending = bool(rows)
    if not rows:
        rows = select_files(conn, cfg.base_url, everything=True)
    if not rows:
        bot.message("No files tracked yet. Use /scan to check Moodle.")
        return
    rows.sort(key=lambda r: (r["last_changed"] or 0, r["timemodified"] or 0, r["id"]), reverse=True)
    if not pending:
        rows = rows[:RECENT]
    listing = {"key": secrets.token_hex(8), "chat": bot.chat_id, "created": int(time.time()),
               "pending": pending, "versions": [_version(r) for r in rows]}
    listing["message"] = _page(bot, cfg, rows[:PAGE_SIZE], listing, 1)
    with conn:
        set_meta(conn, cfg.base_url, "telegram_files", json.dumps(listing))


def select(bot: Bot, cfg: Config, client: MoodleClient, conn: sqlite3.Connection,
           data: str, message_id: int) -> None:
    """Revalidate the exact chat, message, selection and file versions for every tap."""
    listing = json.loads(get_meta(conn, cfg.base_url, "telegram_files") or "null")
    match = BUTTON.fullmatch(data)
    if (not listing or not match or listing["key"] != match[1] or listing["chat"] != bot.chat_id
            or listing["message"] != message_id or time.time() - listing["created"] > 2 * 86400):
        bot.message(EXPIRED)
        return
    action = match[2]
    versions = listing["versions"]
    if action != "all":
        index = int(action[1:]) - 1
        count = PAGE_SIZE if action.startswith("p") else 1
        versions = versions[index * count:(index + 1) * count]
    # Use only database IDs from our snapshot. A new scan or download can change
    # the sort order or waiting list while the keyboard is on screen.
    # "All" can exceed SQLite's bound-parameter limit on older installations.
    ids = None if action == "all" else [v[0] for v in versions]
    by_id = {r["id"]: r for r in select_files(conn, cfg.base_url, ids=ids, everything=ids is None)}
    if not versions or any(v[0] not in by_id or _version(by_id[v[0]]) != v for v in versions):
        bot.message(EXPIRED)
        return
    rows = [by_id[v[0]] for v in versions]
    if action.startswith("p"):
        _page(bot, cfg, rows, listing, index + 1, edit=message_id)
    else:
        _download(bot, cfg, client, conn, rows)


def _download(bot, cfg, client, conn, rows):
    saved = sent = existing = 0
    notes = []

    def share(file):
        nonlocal sent
        if file.seek(0, 2) > telegram.DOCUMENT_LIMIT:
            notes.append(f"{label} — laptop only (Telegram’s 50 MB limit).")
            return
        file.seek(0)
        try:
            bot.document(safe_name(row["filename"], "file"), file)
            sent += 1
        except TelegramError as exc:
            reason = "Telegram’s 50 MB limit" if exc.code == 413 else "Telegram delivery failed"
            notes.append(f"{label} — laptop only ({reason}).")

    for row in rows:
        label = _label(row["filename"], 60)
        too_large = (row["filesize"] or 0) > telegram.DOCUMENT_LIMIT
        result = download_files(client, conn, cfg, [row], on_file=None if too_large else share)
        saved += len(result.saved)
        existing += len(result.skipped)
        if result.too_big:
            notes.append(f"{label} — skipped (laptop limit {cfg.max_file_mb} MB).")
        elif result.failed:
            notes.append(f"{label} — download failed. Try /scan and /files again.")
        elif too_large:
            notes.append(f"{label} — laptop only (Telegram’s 50 MB limit).")
    summary = f"Saved {saved} · already on laptop {existing} · sent {sent}"
    if len(notes) > PAGE_SIZE:
        notes = [*notes[:PAGE_SIZE], f"… and {len(notes) - PAGE_SIZE} more not sent."]
    bot.message("\n".join([summary, *notes]))
