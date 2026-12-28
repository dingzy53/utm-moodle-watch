"""Durable Telegram offset and coalesced work, independent of long Moodle scans.

Only the polling thread stages batches. One worker claims requests in order.
Both use short transactions on their own connections to this private database.
"""

from __future__ import annotations

import os
import sqlite3
import time

from .commands import Request, parse
from .config import Config, data_dir
from .telegram import TelegramError


def connect() -> sqlite3.Connection:
    path = data_dir() / "telegram.db"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    return sqlite3.connect(path)


def prepare(db: sqlite3.Connection, cfg: Config) -> None:
    """Called once at startup under the single-listener lock. Never store a token."""
    db.executescript("""
        CREATE TABLE IF NOT EXISTS cursor (
            bot TEXT PRIMARY KEY, offset INTEGER NOT NULL, updated INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS work (
            kind TEXT PRIMARY KEY, update_id INTEGER NOT NULL, name TEXT NOT NULL,
            data TEXT, message_id INTEGER, query_id TEXT, ready INTEGER NOT NULL,
            bot TEXT, chat TEXT, site TEXT
        );
    """)
    with db:
        db.execute("DELETE FROM work WHERE bot!=? OR chat!=? OR site!=?",
                   (_bot_id(cfg), cfg.telegram_chat_id, cfg.base_url))
        # Merge anything left unclaimed with the backlog before releasing it.
        db.execute("UPDATE work SET ready=0")


def _bot_id(cfg: Config) -> str:
    bot, sep, _ = cfg.telegram_bot_token.partition(":")
    if not sep or not bot.isdecimal():
        raise TelegramError(401)
    return bot


def offset(db: sqlite3.Connection, cfg: Config) -> int:
    row = db.execute("SELECT offset, updated FROM cursor WHERE bot=?", (_bot_id(cfg),)).fetchone()
    # Telegram randomizes update IDs after a week without updates. By two days
    # the last received update is already outside its 24-hour retention window.
    return row[0] if row and time.time() - row[1] < 2 * 86400 else 0


def stage(db: sqlite3.Connection, cfg: Config, username: str, batch: list, start: int) -> int:
    """Commit work AND the next offset before confirming anything to Telegram."""
    updates = [u for u in batch if isinstance(u, dict) and type(u.get("update_id")) is int
               and start <= u["update_id"] < 2**63 - 1]
    if not updates:
        raise TelegramError()  # no usable cursor, back off instead of spinning
    bot = _bot_id(cfg)
    with db:
        for update in sorted(updates, key=lambda u: u["update_id"]):
            request = parse(update, cfg.telegram_chat_id, username)
            if request:
                db.execute("INSERT OR REPLACE INTO work VALUES (?,?,?,?,?,?,0,?,?,?)",
                           (request.key, update["update_id"], request.name, request.data,
                            request.message_id, request.query_id, bot, cfg.telegram_chat_id, cfg.base_url))
        start = max(u["update_id"] for u in updates) + 1
        # "All" already covers individual taps on this same keyboard.
        db.execute("DELETE FROM work WHERE ready=0 AND name='download' AND data LIKE '%:f%' "
                   "AND substr(data, 1, 16)||':all' IN (SELECT kind FROM work WHERE ready=0)")
        db.execute("INSERT OR REPLACE INTO cursor VALUES (?,?,?)", (bot, start, int(time.time())))
    return start


def staged(db: sqlite3.Connection) -> list[Request]:
    return [Request(*row) for row in db.execute(
        "SELECT name, data, message_id, query_id FROM work WHERE ready=0 ORDER BY update_id")]


def release(db: sqlite3.Connection) -> None:
    with db:
        db.execute("DELETE FROM work WHERE name IN ('invalid', 'help')")
        db.execute("UPDATE work SET ready=1, query_id='' WHERE ready=0")


def claim(db: sqlite3.Connection) -> Request | None:
    """Commit removal before any side effect. A crash cannot replay a download."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT kind, name, data, message_id FROM work WHERE ready=1 "
                         "ORDER BY update_id LIMIT 1").fetchone()
        if row:
            db.execute("DELETE FROM work WHERE kind=?", (row[0],))
            return Request(*row[1:])
    return None
