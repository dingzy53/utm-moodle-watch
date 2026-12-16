"""check: one Telegram alert per failure kind until it recovers."""
import urllib.error

import pytest

from utm_moodle import cli
from utm_moodle.client import MoodleError
from utm_moodle.scan import run_check


@pytest.fixture
def tg(env, monkeypatch):
    cfg, m, conn = env
    cfg.telegram_bot_token, cfg.telegram_chat_id = "123:abc", "42"
    sent = []
    monkeypatch.setattr(cli, "send_telegram", lambda bot, chat, text: sent.append(text))
    monkeypatch.setattr(cli.app, "open_all", lambda: (cfg, m, conn))
    return cfg, m, conn, sent


def _break(m, exc):
    def boom(*a, **k):
        raise exc
    m._transport = boom


def test_redirect_alerts_once_then_recovers(tg):
    cfg, m, conn, sent = tg
    cli.main(["check"])            # baseline
    good = m._transport
    sent.clear()
    _break(m, MoodleError("Moodle redirected the request (HTTP 303) to https://x/y"))
    assert cli.main(["check"]) == 1
    assert cli.main(["check"]) == 1
    assert len(sent) == 1 and "redirected" in sent[0] and "setup --moodle-only" in sent[0]
    m._transport = good
    assert cli.main(["check"]) == 0
    assert sent[-1].startswith("✅") and len(sent) == 2
    cli.main(["check"])
    assert len(sent) == 2          # nothing more once recovered


def test_network_alert_after_three_failures(tg):
    cfg, m, conn, sent = tg
    cli.main(["check"])
    sent.clear()
    _break(m, urllib.error.URLError("timed out"))
    for _ in range(2):
        cli.main(["check"])
    assert sent == []
    cli.main(["check"])
    cli.main(["check"])
    assert len(sent) == 1 and "last 3 checks" in sent[0]


def test_semester_change_notice(env):
    cfg, m, conn = env
    run_check(m, conn, cfg)
    assert not run_check(m, conn, cfg).notices
    m._transport_orig = m._transport

    def other_courses(url, body):
        import json
        raw = m._transport_orig(url, body)
        if b"core_enrol_get_users_courses" in body:
            return json.dumps([{"id": 99, "shortname": "NEW1", "fullname": "New"}]).encode()
        return raw
    m._transport = other_courses
    rep = run_check(m, conn, cfg)
    assert rep.notices and "New semester?" in rep.notices[0] and rep.has_changes


def test_links_group_note_and_morning_digest(tg, monkeypatch):
    import time
    cfg, m, conn, sent = tg
    now = int(time.time())
    m.assigns = [{"id": 7, "cmid": 21, "name": "Group Assignment 3", "duedate": now + 3600,
                  "teamsubmission": 0}]
    cli.main(["check"])
    sent.clear()
    m.sections[0]["modules"][0]["contents"].append(
        {**m.sections[0]["modules"][0]["contents"][0], "filename": "L1b.pdf"})
    m.events = [{"id": 900, "name": "GA3 is due", "timesort": now + 3600, "url": "u",
                 "modulename": "assign", "instance": 7, "course": {"id": 1}}]
    cli.main(["check"])
    assert 'href="https://elearning.example.edu/26271/mod/resource/view.php?id=11"' in sent[0]
    assert "individual submission in Moodle" in sent[0]
    # digest mode: no 48 h reminders; one morning digest per day
    sent.clear()
    cfg.digest_hour = 0
    m.events = [{"id": 901, "name": "Quiz closes", "timesort": now + 1800, "url": "u",
                 "modulename": "quiz", "instance": 3, "course": {"id": 1, "shortname": "SECJ1013"}},
                {"id": 902, "name": "Late lab", "timesort": now - 2 * 86400, "url": "u",
                 "modulename": "assign", "instance": 8, "course": {"id": 1}}]
    cli.main(["check"])
    assert len(sent) == 1 and "today and tomorrow" in sent[0]
    assert "Overdue" in sent[0] and "Quiz closes" in sent[0] and "⏰" not in sent[0]
    cli.main(["check"])
    assert len(sent) == 1
