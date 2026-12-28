"""The complete set of accepted Telegram inputs. No shell, MCP or free-form queries."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

from . import check, file_menu
from .client import AuthError, MoodleClient
from .config import Config
from .notify import _chunks
from .state import exclusive
from .telegram import Bot

COMMANDS = {
    "scan": "Check Moodle now and send any changes",
    "files": "Download new or recent files",
    "help": "Show these instructions",
}
HELP = "\n".join(f"/{name} — {description}" for name, description in COMMANDS.items()) + (
    "\n\n/files uses the last scan. Tap a number to save that file on the laptop "
    "and send it here. Download all covers every page. Files over 50 MB stay on the laptop."
)


@dataclass(frozen=True)
class Request:
    name: str
    data: str = ""
    message_id: int = 0
    query_id: str = ""

    @property
    def key(self) -> str:
        """Repeat commands and taps collapse. Distinct file choices survive."""
        return self.data if self.name == "download" else self.name


def parse(update: dict, chat_id: str, username: str) -> Request | None:
    """Authorize the Telegram-supplied chat before interpreting text or answering taps."""
    query = update.get("callback_query")
    if query is not None and not isinstance(query, dict):
        return None
    message = (query if query is not None else update).get("message")
    if not isinstance(message, dict):
        return None
    chat = message.get("chat")
    if not isinstance(chat, dict) or type(chat.get("id")) is not int or str(chat["id"]) != chat_id:
        return None
    sender = (query if query is not None else message).get("from")
    if (not isinstance(sender, dict) or type(sender.get("id")) is not int
            or sender.get("is_bot") or (chat["id"] > 0 and sender["id"] != chat["id"])):
        return None
    if query is not None:
        mid, qid, data = message.get("message_id"), query.get("id"), query.get("data")
        if (type(mid) is not int or not 0 < mid < 2**31 or not isinstance(qid, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", qid)):
            return None
        if not isinstance(data, str) or not file_menu.BUTTON.fullmatch(data):
            return Request("invalid", query_id=qid)
        name = "page" if ":p" in data else "download"
        return Request(name, data, mid, qid)

    text = message.get("text")
    if (not isinstance(text, str) or len(text) > 100 or "forward_origin" in message
            or "forward_date" in message or "via_bot" in message):
        return None
    match = re.fullmatch(r"/([a-z]+)(?:@([A-Za-z0-9_]+))?", text.strip())
    if not match or match[1] not in COMMANDS or (match[2] and match[2].lower() != username.lower()):
        return None
    return Request(match[1])


def acknowledge(bot: Bot, request: Request) -> None:
    """Give feedback before any slow work, even while another request is running."""
    if request.query_id:
        text = {"page": "Loading…", "download": "Downloading…", "invalid": file_menu.EXPIRED}
        bot.answer(request.query_id, text[request.name])
    elif request.name == "scan":
        bot.message("Checking Moodle…")
    elif request.name == "files":
        bot.message("Looking up files…")
    elif request.name == "help":
        bot.message(HELP)  # no need to wait behind a scan or a download


def handle(bot: Bot, cfg: Config, client: MoodleClient, conn: sqlite3.Connection, request: Request) -> None:
    def send(text):
        for part in _chunks(text):
            bot.message(part)

    try:
        if request.name == "scan":
            result = check.run(cfg, client, conn, send, interactive=True)
            if result.telegram_error:
                bot.message("Telegram delivery failed. Pending alerts will be retried at the next check.")
        elif request.name == "files":
            # A scan may hold SQLite's writer slot longer than its busy timeout.
            # Wait for its snapshot before offering buttons we need to persist.
            with exclusive("moodle"):
                file_menu.show(bot, cfg, conn)
        elif request.name in {"page", "download"}:
            file_menu.select(bot, cfg, client, conn, request.data, request.message_id)
    except AuthError:
        bot.message(check.AUTH_HINT)
    except (OSError, sqlite3.Error):
        bot.message("Could not access the laptop’s files or database. Check free space and permissions.")
