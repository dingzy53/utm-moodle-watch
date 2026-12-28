from pathlib import Path

from conftest import fake_body, file_entry

from utm_moodle import check, commands, events, file_menu, telegram
from utm_moodle.client import ALLOWED
from utm_moodle.commands import Request, acknowledge, handle, parse
from utm_moodle.scan import run_check
from utm_moodle.telegram import TelegramError


class Chat:
    chat_id = "42"

    def __init__(self):
        self.messages, self.answers, self.files = [], [], []
        self.keyboard = None

    def message(self, text, *, keyboard=None, edit=None):
        assert 0 < len(text) <= 4000
        self.messages.append(text)
        if keyboard:
            self.keyboard = keyboard
        self.edit = edit
        return 71

    def answer(self, query_id, text):
        self.answers.append((query_id, text))

    def document(self, name, file):
        self.files.append((name, file.read()))

    def button(self, label):
        return next(b["callback_data"] for row in self.keyboard for b in row if b["text"] == label)


def message(text, chat=42):
    return {"message": {"chat": {"id": chat}, "from": {"id": 42}, "text": text}}


def callback(data, chat=42, sender=42, mid=71):
    return {"callback_query": {"id": "123", "from": {"id": sender}, "data": data,
                               "message": {"chat": {"id": chat}, "message_id": mid}}}


def dispatch(chat, env, update):
    request = parse(update, chat.chat_id, "my_bot")
    if request:
        acknowledge(chat, request)
        handle(chat, *env, request)


def test_exact_menu_help_and_addressing():
    assert set(commands.COMMANDS) == {"scan", "files", "help"}
    for name in commands.COMMANDS:
        assert f"/{name} " in commands.HELP
        assert parse(message(f"/{name}@My_Bot"), "42", "my_bot") == Request(name)
    for text in ("/due", "/mute", "/dismiss", "/start", "/scan@other", "/scan; echo hi",
                 "/scan\n/files", "/files ../", "scan", "/", None, ["scan"], "/x" * 5000):
        assert parse(message(text), "42", "my_bot") is None


def test_other_chats_and_untrusted_messages_are_silent(env):
    chat = Chat()
    forwarded = message("/scan")
    forwarded["message"]["forward_origin"] = {}
    for bad in [message("/scan", 43), message("/help", "42"), message("/files", -42),
                callback("a", 43), callback("a", sender=11), callback("a", mid=True),
                {"message": "text"}, {"callback_query": {"inline_message_id": "x"}},
                {"edited_message": message("/scan")["message"]}, {"callback_query": []}, forwarded]:
        dispatch(chat, env, bad)
    assert not (chat.messages or chat.answers or chat.files or env[1].calls)
    assert parse(message("/scan", -123), "-123", "my_bot") == Request("scan")


def test_scan_reports_once_and_checks_no_more_than_the_allowlist(env):
    cfg, client, db = env
    chat = Chat()
    dispatch(chat, env, message("/help"))
    assert chat.messages == [commands.HELP] and not client.calls
    dispatch(chat, env, message("/scan"))
    assert "Checking" in chat.messages[1] and "watcher is on" in chat.messages[2]
    client.sections[0]["modules"][0]["contents"].append(file_entry("a < b.pdf"))
    dispatch(chat, env, message("/scan"))
    assert "a &lt; b.pdf" in chat.messages[-1] and "/files" in chat.messages[-1]
    assert not events.pending(db, cfg.base_url)
    check.run(cfg, client, db, chat.message)
    dispatch(chat, env, message("/scan"))
    assert chat.messages[-1] == check.NO_CHANGES
    assert sum("&lt; b.pdf" in m for m in chat.messages) == 1
    assert set(client.calls) == ALLOWED - {
        "mod_assign_get_submission_status", "mod_forum_get_forum_discussions_paginated",
    }


def test_latest_when_nothing_is_waiting_and_navigation_is_bounded(env):
    cfg, client, db = env
    chat = Chat()
    dispatch(chat, env, message("/files"))
    assert "No files" in chat.messages[-1] and not client.calls
    client.sections[0]["modules"][0]["contents"] = [file_entry(f"{i}.pdf", tm=i) for i in range(50)]
    run_check(client, db, cfg)
    client.calls.clear()
    dispatch(chat, env, message("/files"))
    assert "1–5 of 10" in chat.messages[-1] and "49.pdf" in chat.messages[-1]
    assert "44.pdf" not in chat.messages[-1] and not client.calls
    dispatch(chat, env, callback(chat.button("Next ›")))
    assert chat.edit == 71 and "6–10 of 10" in chat.messages[-1]
    assert "40.pdf" in chat.messages[-1] and "39.pdf" not in chat.messages[-1]
    back = chat.button("‹ Previous")
    dispatch(chat, env, callback(chat.button("↓ 6")))
    assert chat.files == [("44.pdf", fake_body("44.pdf"))]
    dispatch(chat, env, callback(back))
    assert "1–5" in chat.messages[-1] and len(chat.answers) == 3


def test_waiting_files_have_priority_and_all_includes_other_pages(env):
    cfg, client, db = env
    chat = Chat()
    cfg.number_sections = True
    cfg.course_names = {"1": "A < B & C"}
    run_check(client, db, cfg)
    client.sections[0]["modules"][0]["contents"] += [file_entry(f"new&{i}.pdf") for i in range(13)]
    run_check(client, db, cfg)
    client.calls.clear()
    dispatch(chat, env, message("/files"))
    text = chat.messages[-1]
    assert "New or updated" in text and "1–5 of 13" in text and "L1.pdf" not in text
    assert "A &lt; B &amp; C" in text and "new&amp;12.pdf" in text
    for row in chat.keyboard:
        for button in row:
            data = button["callback_data"]
            assert 0 < len(data.encode()) <= 64 and "pdf" not in data
    dispatch(chat, env, callback(chat.button("Download all 13")))
    assert "Saved 13" in chat.messages[-1] and "sent 13" in chat.messages[-1]
    assert len(chat.files) == 13 and len(chat.answers) == 1
    for name, content in chat.files:
        assert content == (cfg.download_path / "SECJ1013/00 Week 1" / name).read_bytes()
    assert not client.calls  # /files did not perform an implicit scan


def test_long_hostile_names_fit_on_a_phone_and_stay_in_the_download_root(env):
    cfg, client, db = env
    chat = Chat()
    cfg.course_names = {"1": "<" * 200}
    client.sections[0]["name"] = "../../top"
    name = "../<b>hi</b>&" + "&" * 500 + ".pdf"
    client.sections[0]["modules"][0]["contents"] = [
        {**file_entry("L1.pdf"), "filename": name + str(i)} for i in range(5)]
    run_check(client, db, cfg)
    dispatch(chat, env, message("/files"))
    assert "<b>hi</b>" not in chat.messages[-1] and ".pdf4" in chat.messages[-1]
    dispatch(chat, env, callback(chat.button("↓ 1")))
    name, content = chat.files[0]
    assert "/" not in name and content == fake_body("L1.pdf")
    assert len(list(cfg.download_path.rglob(name))) == 1


def test_unknown_buttons_and_wrong_or_stale_lists_cannot_download(env):
    cfg, client, db = env
    chat = Chat()
    run_check(client, db, cfg)
    dispatch(chat, env, message("/files"))
    data = chat.button("↓ 1")
    for invalid in ("../../private", "file:1", 1, data + "\n", "all", "x" * 1000, [], None):
        dispatch(chat, env, callback(invalid))
        assert "/files" in chat.answers[-1][1]
    for bad in (callback(data, mid=70), callback("0" * 16 + ":all"),
                callback(data[:-1] + "99999999")):
        dispatch(chat, env, bad)
        assert chat.messages[-1] == file_menu.EXPIRED
    # Never silently include changes that arrived after the user saw this list.
    client.sections[0]["modules"][0]["contents"][0]["timemodified"] += 1
    run_check(client, db, cfg)
    dispatch(chat, env, callback(data))
    assert chat.messages[-1] == file_menu.EXPIRED
    dispatch(chat, env, message("/files"))
    recent = chat.button("↓ 1")
    dispatch(chat, env, message("/files"))
    dispatch(chat, env, callback(recent))
    assert chat.messages[-1] == file_menu.EXPIRED
    assert not chat.files and not cfg.download_path.exists()


def test_size_limits_and_password_errors(env, monkeypatch):
    cfg, client, db = env
    chat = Chat()
    cfg.max_file_mb = 1
    monkeypatch.setattr(telegram, "DOCUMENT_LIMIT", 4)
    client.sections[0]["modules"][0]["contents"] = [
        file_entry("fits.pdf", size=4), file_entry("large.pdf", size=5),
        file_entry("unlisted.pdf", size=0), file_entry("huge.pdf", size=2**21)]
    client.files.update({"fits.pdf": (b"1234", "application/pdf"), "large.pdf": (b"12345", "text/plain")})
    run_check(client, db, cfg)
    dispatch(chat, env, message("/files"))
    dispatch(chat, env, callback(chat.button("Download all 4")))
    assert chat.files == [("fits.pdf", b"1234")]
    assert chat.messages[-1].count("50 MB") == 2
    assert "laptop limit 1 MB" in chat.messages[-1]
    assert {p.name for p in cfg.download_path.rglob("*.pdf")} == {"fits.pdf", "large.pdf", "unlisted.pdf"}
    client.files["fits.pdf"] = (b"error SECRET-TOKEN", "text/html")
    dispatch(chat, env, callback(chat.button("↓ 4")))
    assert "setup --moodle-only" in chat.messages[-1] and "SECRET-TOKEN" not in str(chat.messages)


def test_send_failure_reports_laptop_save_and_allows_an_explicit_new_tap(env, monkeypatch):
    cfg, client, db = env
    run_check(client, db, cfg)
    chat = Chat()
    dispatch(chat, env, message("/files"))
    tap = callback(chat.button("↓ 1"))

    def fail(*_):
        raise TelegramError(502)

    with monkeypatch.context() as patch:
        patch.setattr(chat, "document", fail)
        dispatch(chat, env, tap)
    assert "Telegram delivery failed" in chat.messages[-1] and "laptop only" in chat.messages[-1]
    local = Path(db.execute("SELECT downloaded_path FROM files").fetchone()[0])
    local.write_bytes(b"my private notes")
    dispatch(chat, env, tap)
    assert chat.files == [("L1.pdf", fake_body("L1.pdf"))]
    assert local.read_bytes() == b"my private notes"


def test_files_acknowledges_then_waits_for_in_progress_scan(env, tmp_path, monkeypatch):
    import fcntl
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing

    from utm_moodle import state

    cfg, client, db = env
    run_check(client, db, cfg)
    chat = Chat()
    waiting = threading.Event()
    flock = fcntl.flock

    def observe(fd, op):
        if op == fcntl.LOCK_EX:
            waiting.set()
        flock(fd, op)

    def request_files():
        with closing(state.connect(tmp_path / "state.db")) as reader:
            reader.execute("PRAGMA busy_timeout=1")
            dispatch(chat, (cfg, client, reader), message("/files"))

    monkeypatch.setattr(fcntl, "flock", observe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with state.exclusive("moodle"), db:
            db.execute("UPDATE files SET filename='after-scan.pdf'")
            task = pool.submit(request_files)
            assert waiting.wait(5)
            assert chat.messages == ["Looking up files…"]
        task.result()
    assert "after-scan.pdf" in chat.messages[-1]
    assert state.get_meta(db, cfg.base_url, "telegram_files")
