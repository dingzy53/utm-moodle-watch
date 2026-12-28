"""The phone and the timer share both the scan and delivery decisions."""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from conftest import file_entry

from utm_moodle import check, cli, events, state
from utm_moodle.client import AuthError, MoodleError
from utm_moodle.scan import run_check
from utm_moodle.telegram import TelegramError


def test_delayed_baseline_does_not_hide_newer_alerts(env, monkeypatch):
    cfg, client, db = env
    cfg.telegram_bot_token, cfg.telegram_chat_id = "bot", "42"
    sent = []
    run_check(client, db, cfg)  # findings from MCP, not yet sent
    client.sections[0]["modules"][0]["contents"].append(file_entry("later.pdf"))
    check.run(cfg, client, db, sent.append, interactive=True)
    assert "watcher is on" in sent[0] and "later.pdf" in sent[0]
    assert not events.pending(db, cfg.base_url)
    monkeypatch.setattr(cli.app, "open_all", lambda: (cfg, client, db))
    monkeypatch.setattr(cli, "send_telegram", lambda b, c, t: sent.append(t))
    assert cli.main(["check", "--quiet"]) == 0 and len(sent) == 1
    check.run(cfg, client, db, sent.append, interactive=True)
    assert sent[1:] == [check.NO_CHANGES]


def test_partial_delivery_resumes_and_preserves_new_arrivals(env):
    cfg, client, db = env
    sent = []
    check.run(cfg, client, db, sent.append)
    client.discussions = [
        {"discussion": 200 + i, "subject": f"Notice {i:02d}", "message": "x" * 710}
        for i in range(15)
    ]

    def fail_after_first(text):
        if len(sent) == 2:
            raise TelegramError(502)
        sent.append(text)

    result = check.run(cfg, client, db, fail_after_first, interactive=True)
    assert result.telegram_error and len(events.pending(db, cfg.base_url)) == 15
    client.assigns[0]["duedate"] += 1000
    check.run(cfg, client, db, sent.append)
    assert not events.pending(db, cfg.base_url)
    assert "Deadline changed" in sent[-1]
    for i in range(15):
        assert "".join(sent).count(f"Notice {i:02d}") == 1
    assert all(0 < len(text) <= 4000 for text in sent)


def test_long_names_do_not_split_markup_or_reorder_alerts():
    from html import escape
    from xml.etree import ElementTree

    from utm_moodle.notify import _chunks

    name = "A <&> B\n" + "&" * 2000 + ".pdf"
    parts = _chunks(f"<i>first</i>\n<b>{escape(name)}</b>\nlast")
    assert all(0 < len(text) <= 4000 for text in parts)
    plain = "".join("".join(ElementTree.fromstring(f"<x>{t}</x>").itertext()) for t in parts)
    assert plain == "first" + name + "\nlast"


@pytest.mark.parametrize("changes", [True, False])
def test_interactive_scan_joins_timer_through_delivery(env, tmp_path, monkeypatch, changes):
    cfg, client, db = env
    sent = []
    check.run(cfg, client, db, sent.append)
    sent.clear()
    client.calls.clear()
    if changes:
        client.assigns[0]["duedate"] += 1000
    entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
    original = client.courses

    def slow_courses(userid):
        entered.set()
        assert release.wait(5)
        return original(userid)

    def send(text):
        sent.append(text)
        # The lock is still held while Telegram receives the report.
        with pytest.raises(BlockingIOError), state.exclusive("check", wait=False):
            pytest.fail("delivery raced a second check")

    def timer():
        with closing(state.connect(tmp_path / "state.db")) as other:
            check.run(cfg, client, other, send)

    import fcntl
    real_flock = fcntl.flock

    def observe(fd, op):
        if op == fcntl.LOCK_EX:
            waiting.set()
            release.set()
        real_flock(fd, op)

    monkeypatch.setattr(fcntl, "flock", observe)
    monkeypatch.setattr(client, "courses", slow_courses)
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(timer)
        assert entered.wait(5)
        check.run(cfg, client, db, sent.append, interactive=True)
        task.result()
    assert waiting.is_set()
    assert client.calls.count("core_webservice_get_site_info") == 1
    assert not events.pending(db, cfg.base_url)
    if changes:
        assert len(sent) == 2 and "running check" in sent[-1]
        assert sum("Deadline changed" in text for text in sent) == 1
    else:
        assert sent == [check.NO_CHANGES]


@pytest.mark.parametrize("failure, hint", [
    (AuthError("SECRET-TOKEN"), "setup --moodle-only"),
    (MoodleError("SECRET-TOKEN"), "Moodle check failed"),
    (OSError("SECRET-TOKEN"), "connection"),
])
def test_explicit_checks_always_answer_safely(env, monkeypatch, failure, hint):
    cfg, client, db = env
    sent = []

    def fail():
        raise failure

    monkeypatch.setattr(client, "site_info", fail)
    for _ in range(2):
        result = check.run(cfg, client, db, sent.append, interactive=True)
        assert result.error and "SECRET-TOKEN" not in result.message
    assert len(sent) == 2 and all(hint in s and "SECRET-TOKEN" not in s for s in sent)


def test_partial_course_error_never_says_nothing_new(env, monkeypatch):
    cfg, client, db = env
    sent = []
    check.run(cfg, client, db, sent.append)

    def fail(*_):
        raise MoodleError("SECRET-TOKEN")

    monkeypatch.setattr(client, "course_contents", fail)
    check.run(cfg, client, db, sent.append, interactive=True)
    assert sent[-1] == check.PARTIAL and "SECRET-TOKEN" not in "".join(sent)
