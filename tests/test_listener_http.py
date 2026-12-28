"""Run the foreground service against loopback Telegram and Moodle endpoints."""

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Empty, Queue
from urllib.parse import parse_qs, urlsplit

import pytest
from conftest import FakeMoodle, fake_body

from utm_moodle import commands
from utm_moodle.client import ALLOWED
from utm_moodle.config import save_config, save_token


@pytest.mark.parametrize("interrupt_send", [False, True])
def test_phone_to_laptop_and_restart(env, monkeypatch, interrupt_send):
    cfg, _, _ = env
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    incoming, done = Queue(), threading.Event()
    stopped = threading.Event()
    messages, documents, files, offsets, menus = [], [], [], [], []
    fake = FakeMoodle()

    def command(uid, text):
        return {"update_id": uid, "message": {"from": {"id": 42}, "chat": {"id": 42}, "text": text}}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, body, mime="application/json"):
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlsplit(self.path)
            assert url.path == "/m/webservice/pluginfile.php/1/L1.pdf"
            assert parse_qs(url.query) == {"token": ["synthetic-moodle"]}
            files.append(url.path)
            self.reply(fake_body("L1.pdf"), "application/pdf")

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/m/webservice/rest/server.php":
                assert parse_qs(body.decode())["wstoken"] == ["synthetic-moodle"]
                self.reply(fake._transport(self.path, body))
                return
            assert self.path.startswith("/bot123:synthetic-telegram/")
            method = self.path.split("/")[-1]
            params = json.loads(body) if method != "sendDocument" else {}
            result = True
            if method == "getMe":
                result = {"username": "test_bot"}
            elif method == "setMyCommands":
                menus.append(params)
            elif method == "getUpdates":
                offsets.append(params["offset"])
                try:
                    result = incoming.get(timeout=30 if params["timeout"] else 0)
                    if result is None:
                        return  # the process holding this poll exited
                except Empty:
                    result = []
            elif method == "sendMessage":
                assert params["chat_id"] == "42"
                messages.append(params["text"])
                result = {"message_id": len(messages)}
                if "reply_markup" in params:
                    choice = params["reply_markup"]["inline_keyboard"][0][0]
                    incoming.put([{"update_id": 7, "callback_query": {
                        "id": "71", "from": {"id": 42}, "data": choice["callback_data"],
                        "message": {"chat": {"id": 42}, **result}}}])
            elif method == "sendDocument":
                documents.append(body)
                if interrupt_send:
                    # Stop after Telegram receives the document but before it
                    # acknowledges the HTTP request, an ambiguous delivery.
                    done.set()
                    stopped.wait(10)
                    return
            else:
                assert method == "answerCallbackQuery" and params["callback_query_id"] == "71"
            self.reply(json.dumps({"ok": True, "result": result}).encode())
            if method == "sendMessage" and ("Saved 1" in params["text"] or params["text"] == commands.HELP):
                done.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        cfg.base_url = origin + "/m"
        cfg.telegram_bot_token, cfg.telegram_chat_id = "123:synthetic-telegram", "42"
        save_config(cfg)
        save_token("synthetic-moodle")
        entry = fake.sections[0]["modules"][0]["contents"][0]
        entry["fileurl"] = cfg.base_url + "/pluginfile.php/1/L1.pdf"
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()

        def run_once():
            done.clear()
            code = (
                "from utm_moodle import cli, telegram\n"
                f"telegram._API = {origin!r}\n"
                "raise SystemExit(cli.main(['bot', '--run']))"
            )
            with subprocess.Popen([sys.executable, "-c", code],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
                finished = done.wait(15)
                proc.terminate()
                try:
                    out, err = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    raise
                assert finished and proc.returncode == 0
                assert not out and not err

        try:
            incoming.put([command(i, "/scan") for i in range(1, 6)] + [command(6, "/files")])
            run_once()
            stopped.set()
            assert fake.calls.count("core_webservice_get_site_info") == 1
            assert set(fake.calls) <= ALLOWED
            assert messages.count("Checking Moodle…") == 1
            assert "watcher is on" in "".join(messages)
            assert len(documents) == len(files) == 1
            assert fake_body("L1.pdf") in documents[0]
            assert next(cfg.download_path.rglob("L1.pdf")).read_bytes() == fake_body("L1.pdf")
            assert not list(cfg.download_path.rglob(".part-*"))
            incoming.put(None)
            incoming = Queue()
            offsets.clear()
            incoming.put([command(8, "/help")])
            run_once()
            assert offsets[0] == 8 and messages[-1] == commands.HELP
            assert len(documents) == len(files) == 1
            assert len(menus) == 2 and menus[0]["scope"] == {"type": "chat", "chat_id": "42"}
            assert "synthetic-" not in repr((messages, documents, menus))
        finally:
            stopped.set()
            incoming.put(None)
            server.shutdown()
            thread.join()
