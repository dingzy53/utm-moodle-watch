"""Telegram Bot API transport. Never forward a token, response body or exception."""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import BinaryIO

_API = "https://api.telegram.org"
# https://core.telegram.org/bots/api#senddocument (hosted Bot API)
DOCUMENT_LIMIT = 50 * 1024 * 1024
POLL_SECONDS = 45


class TelegramError(RuntimeError):
    """Only expose known hints and numeric error codes, even for a bad proxy."""

    def __init__(self, code: int = 0, retry_after: int = 0):
        self.code = code
        self.retry_after = retry_after
        hint = {
            401: "Invalid bot token. Run utm-moodle setup --telegram-only.",
            403: "Unblock the bot and check the configured chat.",
            404: "Check the bot token with utm-moodle setup --telegram-only.",
            409: "Another poller or webhook is active. Use a dedicated bot.",
            413: "File too large for Telegram.",
            429: "Rate limit reached. Try again later.",
        }.get(code, "Request failed. Check the connection and try again.")
        super().__init__(f"Telegram ({code}): {hint}" if code else f"Telegram: {hint}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _tg(bot_token: str, method: str, params: dict, *, timeout: int = 30,
        document: tuple[str, BinaryIO] | None = None) -> dict:
    if not re.fullmatch(r"[0-9]+:[a-zA-Z0-9_-]+", bot_token):
        raise TelegramError(401) from None
    status = 0
    try:
        if document is None:
            body = json.dumps(params).encode()
            headers = {"Content-Type": "application/json"}
        else:
            headers, body = _multipart(params["chat_id"], *document)
        req = urllib.request.Request(f"{_API}/bot{bot_token}/{method}", data=body, headers=headers)
        try:
            with urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as exc:
            status = exc.code
            with exc:
                data = json.loads(exc.read(8192))
        if not status and data.get("ok") is True and "result" in data:
            return data
        code = status or data.get("error_code")
        delay = (data.get("parameters") or {}).get("retry_after")
        raise TelegramError(code if type(code) is int else 0,
                            delay if type(delay) is int and delay > 0 else 0)
    except TelegramError:
        raise
    except Exception:
        # urllib, JSON and OS exceptions can include a URL, token or response text.
        raise TelegramError(status) from None


def _multipart(chat_id: str, name: str, file: BinaryIO) -> tuple[dict, Iterator[bytes]]:
    size = file.seek(0, 2)
    file.seek(0)
    if size > DOCUMENT_LIMIT:
        raise TelegramError(413)
    boundary = secrets.token_hex(24)
    name = re.sub(r'["/\\\x00-\x1f\x7f]', "_", name)
    start = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
        'Content-Type: application/octet-stream\r\n\r\n'
    ).encode()
    end = f"\r\n--{boundary}--\r\n".encode()

    def chunks():
        yield start
        while block := file.read(64 * 1024):
            yield block
        yield end

    return {"Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(start) + size + len(end))}, chunks()


class Bot:
    """All outgoing messages and the menu are bound to one configured chat."""

    def __init__(self, token: str, chat_id: str, *, interval: float = 0):
        self._token = token
        self.chat_id = chat_id
        self._interval = interval
        self._next_send = 0.0
        self._pacing = threading.Lock()

    def _send(self, method: str, params: dict, **kwargs):
        # Pace text and documents together, without delaying callback answers or polls.
        with self._pacing:
            delay = self._next_send - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self._next_send = time.monotonic() + self._interval
        try:
            return _tg(self._token, method, params, **kwargs)
        except TelegramError as exc:
            if exc.code != 429:
                raise  # never retry a delivery with an ambiguous outcome
            time.sleep(exc.retry_after or 2)
            return _tg(self._token, method, params, **kwargs)

    def username(self) -> str:
        user = _tg(self._token, "getMe", {})["result"]
        name = user.get("username") if isinstance(user, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", name):
            raise TelegramError()
        return name

    def menu(self, commands: dict[str, str]) -> None:
        params = {"scope": {"type": "chat", "chat_id": self.chat_id}}
        if commands:
            params["commands"] = [{"command": k, "description": v} for k, v in commands.items()]
            _tg(self._token, "setMyCommands", params)
        else:
            _tg(self._token, "deleteMyCommands", params)

    def updates(self, offset: int, timeout: int = POLL_SECONDS) -> list[dict]:
        updates = _tg(self._token, "getUpdates", {
            "offset": offset, "timeout": timeout, "allowed_updates": ["message", "callback_query"],
        }, timeout=timeout + 15)["result"]
        if not isinstance(updates, list):
            raise TelegramError()
        return updates

    def message(self, text: str, *, keyboard: list | None = None, edit: int | None = None) -> int | None:
        params = {"chat_id": self.chat_id, "text": text.replace(self._token, "[redacted]"),
                  "parse_mode": "HTML",
                  "link_preview_options": {"is_disabled": True}}
        if keyboard is not None:
            params["reply_markup"] = {"inline_keyboard": keyboard}
        if edit is not None:
            params["message_id"] = edit
        result = self._send("editMessageText" if edit is not None else "sendMessage", params)["result"]
        return result.get("message_id") if isinstance(result, dict) else None

    def answer(self, query_id: str, text: str) -> None:
        _tg(self._token, "answerCallbackQuery", {"callback_query_id": query_id, "text": text})

    def document(self, name: str, file: BinaryIO) -> None:
        name = name.replace(self._token, "[redacted]")
        self._send("sendDocument", {"chat_id": self.chat_id}, document=(name, file), timeout=90)
