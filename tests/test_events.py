"""Scanning (e.g. from Claude) must not consume Telegram alerts."""
import argparse
import time

from utm_moodle import cli, events, mcp_server


def _tg(env, monkeypatch):
    cfg, m, conn = env
    cfg.telegram_bot_token, cfg.telegram_chat_id = "bot", "chat"
    sent = []
    monkeypatch.setattr(cli, "send_telegram", lambda b, c, t: sent.append(t))
    monkeypatch.setattr(cli.app, "open_all", lambda: (cfg, m, conn))
    monkeypatch.setattr(mcp_server.app, "open_all", lambda: (cfg, m, conn))
    monkeypatch.setattr(mcp_server, "CLOSE_CONNECTIONS", False)
    return cfg, m, conn, sent


ARGS = argparse.Namespace(no_notify=False, quiet=True, json=False)


def test_mcp_refresh_then_check_sends_each_item_once(env, monkeypatch):
    cfg, m, conn, sent = _tg(env, monkeypatch)
    first = mcp_server.whats_new(refresh=True)   # baseline found by Claude, not the timer
    assert first["first_run_baseline"]
    cli.cmd_check(ARGS)
    assert len(sent) == 1 and "watcher is on" in sent[0]
    m.discussions.insert(0, {"discussion": 103, "subject": "Room change", "created": 3000,
                             "userfullname": "Dr C", "message": "<p>N28</p>"})
    now = int(time.time())
    m.events = [{"id": 900, "name": "Lab 1 is due", "timesort": now + 3600, "url": "u",
                 "course": {"id": 1}, "modulename": "assign", "instance": 7}]
    res = mcp_server.whats_new(refresh=True)
    assert [a["subject"] for a in res["announcements"]] == ["Room change"]
    assert res["announcements"][0]["moodle_text"] == "N28"
    assert res["due_soon"][0]["due_in_days"] in (0, 1)
    mcp_server.whats_new(refresh=True)           # a second look shows it again, still unsent
    assert len(sent) == 1
    cli.cmd_check(ARGS)
    assert len(sent) == 2 and "Room change" in sent[1] and "Lab 1 is due" in sent[1]
    cli.cmd_check(ARGS)
    assert len(sent) == 2                        # exactly once


def test_no_notify_defers_and_expired_reminders_are_dropped(env, monkeypatch):
    cfg, m, conn, sent = _tg(env, monkeypatch)
    cli.cmd_check(ARGS)
    m.discussions.insert(0, {"discussion": 104, "subject": "Later", "created": 3000,
                             "userfullname": "Dr D", "message": "x"})
    cli.cmd_check(argparse.Namespace(no_notify=True, quiet=True, json=False))
    assert len(sent) == 1 and len(events.pending(conn, m.base_url)) == 1
    with conn:  # a reminder whose deadline has passed is not worth sending
        conn.execute("INSERT INTO events(site, kind, payload, created) VALUES "
                     "(?, 'due_soon', '{\"name\": \"old\", \"timesort\": 5, \"courseid\": 1,"
                     " \"url\": null}', 0)", (m.base_url,))
    cli.cmd_check(ARGS)
    assert "Later" in sent[-1] and "old" not in sent[-1]
    assert events.pending(conn, m.base_url) == []
