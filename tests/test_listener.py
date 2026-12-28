"""Sleep, crash and network recovery, without Telegram, Moodle or systemd."""

import sqlite3
import threading
from contextlib import closing

import pytest

from utm_moodle import commands, inbox, listener, telegram
from utm_moodle.commands import Request
from utm_moodle.config import NotConfigured, save_config
from utm_moodle.telegram import POLL_SECONDS, TelegramError

TOKEN = "98765:fake-secret"
KEY = "abcdef0123456789"


def update(uid, text, chat=42):
    return {"update_id": uid, "message": {"chat": {"id": chat}, "from": {"id": chat}, "text": text}}


def tap(uid, action, chat=42):
    return {"update_id": uid, "callback_query": {
        "id": str(uid), "message": {"message_id": 22, "chat": {"id": chat}},
        "from": {"id": chat}, "data": f"{KEY}:{action}",
    }}


class PollBot:
    def __init__(self, *batches):
        self.batches = iter(batches)
        self.calls, self.messages, self.answers, self.menus = [], [], [], []

    def username(self):
        return "test_bot"

    def menu(self, commands):
        self.menus.append(commands)

    def updates(self, offset, timeout):
        self.calls.append((offset, timeout))
        result = next(self.batches)
        if isinstance(result, BaseException):
            raise result
        return result

    def message(self, text):
        self.messages.append(text)

    def answer(self, qid, text):
        self.answers.append(qid)


@pytest.fixture
def cfg(env):
    cfg, _, _ = env
    cfg.telegram_bot_token, cfg.telegram_chat_id = TOKEN, "42"
    save_config(cfg)
    return cfg


def receive(bot, cfg, db):
    return listener._receive(bot, cfg, db, bot.username(), threading.Event())


def test_sleep_drains_short_and_full_batches_and_confirms_every_chat(cfg):
    bot = PollBot(
        [update(1, "/scan")],  # response in flight at suspend
        [update(i, "/scan", 7) for i in range(2, 102)],  # full unrelated backlog
        [update(102, "/scan"), update(103, "/files"), update(104, "/scan"), update(105, "/scan")],
        [update(106, "/scan@test_bot"), update(107, "/help"), update(108, "/help"), tap(109, "all", 7)],
        [],
    )
    with closing(inbox.connect()) as db:
        inbox.prepare(db, cfg)
        assert receive(bot, cfg, db)
        assert bot.calls == [(0, POLL_SECONDS), (2, 0), (102, 0), (106, 0), (110, 0)]
        assert bot.messages == ["Looking up files…", "Checking Moodle…", commands.HELP]
        assert not bot.answers
        assert inbox.claim(db) == Request("files")
        assert inbox.claim(db) == Request("scan")
        assert inbox.claim(db) is None
        assert inbox.offset(db, cfg) == 110


def test_only_repeated_taps_collapse_and_all_covers_individual_taps(cfg):
    with closing(inbox.connect()) as db:
        inbox.prepare(db, cfg)
        bot = PollBot([tap(1, "f2"), tap(2, "f3"), tap(3, "f2")], [])
        receive(bot, cfg, db)
        assert bot.answers == ["2", "3"]
        assert inbox.claim(db).data == f"{KEY}:f3"
        assert inbox.claim(db).data == f"{KEY}:f2"
        assert inbox.claim(db) is None
        bot = PollBot([tap(4, "f3"), tap(5, "all")], [tap(6, "f4"), tap(7, "all")], [])
        receive(bot, cfg, db)
        assert bot.answers == ["7"]
        assert inbox.claim(db).data == f"{KEY}:all" and inbox.claim(db) is None


def test_reboot_before_and_after_claim(cfg):
    with closing(inbox.connect()) as db:
        inbox.prepare(db, cfg)
        bot = PollBot([tap(100, "f1"), update(101, "/scan")], TelegramError())
        with pytest.raises(TelegramError):
            receive(bot, cfg, db)
        assert inbox.offset(db, cfg) == 102
        assert inbox.claim(db) is None  # partially drained, not ready yet
    with closing(inbox.connect()) as db:
        inbox.prepare(db, cfg)
        bot = PollBot([update(102, "/scan")], [])
        assert receive(bot, cfg, db)
        assert bot.calls[0] == (102, 0)
        assert inbox.claim(db) == Request("download", f"{KEY}:f1", 22)
        # Crash after starting the download but before the scan.
    with closing(inbox.connect()) as db:
        inbox.prepare(db, cfg)
        bot = PollBot([tap(100, "f1"), update(103, "/unknown")], [])
        assert receive(bot, cfg, db)
        assert bot.calls[0] == (103, 0) and not bot.answers
        assert inbox.claim(db) == Request("scan")
        assert inbox.claim(db) is None
        assert TOKEN not in "".join(db.iterdump())


def test_offset_and_work_are_atomic(cfg):
    with closing(inbox.connect()) as db:
        inbox.prepare(db, cfg)
        db.execute("CREATE TRIGGER fail BEFORE INSERT ON cursor BEGIN SELECT RAISE(ABORT, 'full'); END")
        with pytest.raises(sqlite3.DatabaseError):
            inbox.stage(db, cfg, "test_bot", [update(1, "/scan")], 0)
        assert not inbox.staged(db) and inbox.offset(db, cfg) == 0


def test_older_update_id_after_long_inactivity_and_scope_changes(cfg):
    with closing(inbox.connect()) as db:
        inbox.prepare(db, cfg)
        receive(PollBot([tap(9000, "all")], []), cfg, db)
        cfg.telegram_chat_id = "76"
        inbox.prepare(db, cfg)
        assert not inbox.staged(db) and inbox.offset(db, cfg) == 9001
        cfg.telegram_bot_token = "123:other"
        assert inbox.offset(db, cfg) == 0
        cfg.telegram_bot_token = TOKEN
        save_config(cfg)
        with db:
            db.execute("UPDATE cursor SET updated=0")
        assert inbox.offset(db, cfg) == 0
        receive(PollBot([update(9, "/files", 76)], []), cfg, db)
        assert inbox.claim(db) == Request("files")


def test_stale_callback_answer_does_not_cancel_a_valid_tap(cfg):
    class Expired(PollBot):
        def answer(self, qid, text):
            raise TelegramError(400)

    with closing(inbox.connect()) as db:
        inbox.prepare(db, cfg)
        bot = Expired([tap(100, "f1")], [])
        receive(bot, cfg, db)
        assert bot.messages == ["File request received…"]
        assert inbox.claim(db).name == "download"


def test_changed_chat_during_a_poll_gets_no_reply(cfg):
    with closing(inbox.connect()) as db:
        inbox.prepare(db, cfg)
        saved = listener.configured()
        saved.telegram_chat_id = "8"
        save_config(saved)
        bot = PollBot([update(1, "/scan"), tap(2, "all")], [])
        with pytest.raises(NotConfigured):
            receive(bot, cfg, db)
        assert not bot.answers and not bot.messages
        inbox.prepare(db, saved)
        assert not inbox.staged(db) and inbox.claim(db) is None


def test_rate_limit_network_loss_and_recovery_do_not_busy_poll(cfg, capsys):
    class Stop(threading.Event):
        def __init__(self):
            super().__init__()
            self.waits = []

        def wait(self, delay):
            self.waits.append(delay)
            if len(self.waits) == 4:
                self.set()

    with closing(inbox.connect()) as db:
        inbox.prepare(db, cfg)
    bot = PollBot(TelegramError(), TelegramError(429, 18), TelegramError(409),
                  [update(44, "/scan")], [], TelegramError(401))
    stop, ready = Stop(), threading.Event()
    listener._poll(bot, cfg, ready, stop)
    assert bot.menus == [commands.COMMANDS]
    assert ready.is_set() and bot.messages == ["Checking Moodle…"]
    assert stop.waits == [2, 18, 8, 2]
    assert bot.calls[-1] == (45, POLL_SECONDS)
    err = capsys.readouterr().err
    assert TOKEN not in err and "setup --telegram-only" in err and "webhook" in err


def test_rate_limited_send_retries_only_an_explicit_refusal(monkeypatch):
    waits = []
    attempts = iter([TelegramError(429, 6), {"result": True}, TelegramError()])

    def fake(*args, **kwargs):
        result = next(attempts)
        if isinstance(result, TelegramError):
            raise result
        return result

    monkeypatch.setattr(telegram, "_tg", fake)
    monkeypatch.setattr(telegram.time, "sleep", waits.append)
    bot = telegram.Bot(TOKEN, "42")
    bot.message("hello")
    assert waits == [6]
    with pytest.raises(TelegramError):
        bot.message("no automatic second send")
