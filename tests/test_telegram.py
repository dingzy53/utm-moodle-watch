"""Exercise the real HTTP client with a loopback Bot API and synthetic secrets."""

import io
import json
import threading
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from utm_moodle import notify, telegram
from utm_moodle.config import Config
from utm_moodle.telegram import Bot, TelegramError

TOKEN = "12345:synthetic-secret"
CHAT = "123456789123"


@pytest.fixture
def api(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get_content_type() == "application/json":
                body = json.loads(body)
            else:
                mime = f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode() + body
                body = BytesParser(policy=default).parsebytes(mime)
            method = self.path.removeprefix(f"/bot{TOKEN}/")
            server.calls.append((method, body))
            self.send_response(server.status)
            if server.status == 302:
                self.send_header("Location", "/redirect")
            self.end_headers()
            self.wfile.write(server.response)

        def do_GET(self):
            server.calls.append(("redirected!", {}))
            self.send_error(400)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.calls = []
        server.status = 200
        server.response = b'{"ok":true,"result":true}'
        monkeypatch.setattr(telegram, "_API", f"http://127.0.0.1:{server.server_port}")
        worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        yield server
        server.shutdown()
        worker.join()


def test_menu_messages_poll_and_setup(api):
    bot = Bot(TOKEN, CHAT)
    bot.menu({"scan": "Check now"})
    bot.menu({})
    notify.send_telegram(TOKEN, CHAT, "<b>Hi</b>")
    keys = [[{"text": "next", "callback_data": "p:2"}]]
    bot.message("Page two", keyboard=keys, edit=123)
    bot.answer("abc", "Loading")
    api.response = b'{"ok":true,"result":[{"message":{"chat":{"id":123456789123,"type":"private"}}}]}'
    assert bot.updates(303)[0]["message"]["chat"]["id"] == int(CHAT)
    assert notify.find_chat_id(TOKEN) == CHAT
    api.response = b'{"ok":true,"result":{"username":"Example_bot"}}'
    assert notify.bot_username(TOKEN) == "Example_bot"
    menu, clear, text, edit, answer, poll, setup, me = api.calls
    scope = {"type": "chat", "chat_id": CHAT}
    assert menu == ("setMyCommands", {"scope": scope, "commands": [
        {"command": "scan", "description": "Check now"}]})
    assert clear == ("deleteMyCommands", {"scope": scope})
    assert text[0] == "sendMessage" and text[1]["text"] == "<b>Hi</b>"
    assert text[1]["chat_id"] == CHAT and text[1]["parse_mode"] == "HTML"
    assert text[1]["link_preview_options"]["is_disabled"]
    assert edit[0] == "editMessageText" and edit[1]["message_id"] == 123
    assert edit[1]["reply_markup"]["inline_keyboard"] == keys
    assert answer == ("answerCallbackQuery", {"callback_query_id": "abc", "text": "Loading"})
    assert poll == ("getUpdates", {"offset": 303, "timeout": telegram.POLL_SECONDS,
                                   "allowed_updates": ["message", "callback_query"]})
    assert setup == ("getUpdates", {"timeout": 0}) and me == ("getMe", {})


def test_document_is_multipart_and_checks_actual_bytes(api, monkeypatch):
    class Stream(io.BytesIO):
        def read(self, size=-1):
            assert 0 < size <= 65536
            return super().read(size)

    content = b"abc\x00\r\n" * 30000
    monkeypatch.setattr(telegram, "DOCUMENT_LIMIT", len(content))
    Bot(TOKEN, CHAT).document('Lécture"/\r\nattack.pdf', Stream(content))
    method, mime = api.calls[0]
    assert method == "sendDocument"
    chat, doc = mime.iter_parts()
    assert chat.get_payload() == CHAT
    assert doc.get_param("name", header="content-disposition") == "document"
    assert doc.get_filename() == "Lécture____attack.pdf"
    assert doc.get_payload(decode=True) == content
    with pytest.raises(TelegramError) as error:
        Bot(TOKEN, CHAT).document("too big", Stream(content + b"!"))
    assert error.value.code == 413 and len(api.calls) == 1


@pytest.mark.parametrize("status, code", [(200, 429), (429, 429), (302, 302), (401, 401), (502, 502)])
def test_redacts_errors_and_never_follows_redirects(api, status, code, monkeypatch):
    api.status = status
    api.response = json.dumps({"ok": False, "error_code": code,
                               "parameters": {"retry_after": 11}, "description": TOKEN}).encode()
    bot = Bot(TOKEN, CHAT)
    waits = []
    monkeypatch.setattr(telegram.time, "sleep", waits.append)
    with pytest.raises(TelegramError) as error:
        bot.message("test")
    assert error.value.code == code and error.value.retry_after == 11
    assert waits == ([11] if code == 429 else [])
    assert len(api.calls) == (2 if code == 429 else 1)
    assert TOKEN not in str(error.value) + repr(bot) + repr(Config(telegram_bot_token=TOKEN))
    if code == 401:
        assert "setup --telegram-only" in str(error.value)


@pytest.mark.parametrize("body", [b"no JSON!", b"[]", b'{"ok":true}', b'{"ok":true,"result":{}}'])
def test_malformed_poll_reply(api, body):
    api.response = body
    with pytest.raises(TelegramError):
        Bot(TOKEN, CHAT).updates(0)
