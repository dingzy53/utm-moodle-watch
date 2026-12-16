"""Local mute list: hides handled-elsewhere items, never touches Moodle."""
import time

import pytest

from utm_moodle import app, cli
from utm_moodle import mute as mute_mod
from utm_moodle.client import ALLOWED
from utm_moodle.notify import format_report
from utm_moodle.scan import run_check

DAY = 86400


def _setup(env):
    cfg, m, conn = env
    now = int(time.time())
    m.assigns = [
        {"id": 7, "cmid": 21, "name": "Group Assignment 2", "duedate": now - 20 * DAY,
         "teamsubmission": 0},
        {"id": 8, "cmid": 22, "name": "Group Assignment 3", "duedate": now + DAY,
         "teamsubmission": 0},
        {"id": 9, "cmid": 23, "name": "Lab 1", "duedate": now + 2 * DAY},
    ]
    run_check(m, conn, cfg)
    return cfg, m, conn, now


def test_resolve_unique_ambiguous_none(env):
    cfg, m, conn, _ = _setup(env)
    cands = mute_mod.candidates(conn, m.base_url)
    assert mute_mod.resolve(cands, "lab")["key"] == 9
    assert mute_mod.resolve(cands, "assign:8")["name"] == "Group Assignment 3"
    assert mute_mod.resolve(cands, "7")["key"] == 7
    with pytest.raises(mute_mod.MuteError, match="matches 2 items"):
        mute_mod.resolve(cands, "group assignment")
    with pytest.raises(mute_mod.MuteError, match="Nothing matches"):
        mute_mod.resolve(cands, "essay")


def test_muted_hidden_from_assignments_and_deadlines(env):
    cfg, m, conn, now = _setup(env)
    m.statuses = {"7": {"lastattempt": {"submissionsenabled": True}}}
    mute_mod.mute(conn, m.base_url, mute_mod.resolve(mute_mod.candidates(conn, m.base_url),
                                                     "assign:7"), "groupmate submits")
    muted = mute_mod.load_muted(conn, m.base_url)
    rows = app.assignment_status(m, days_back=30, muted=muted, include_muted=False)
    assert [r["name"] for r in rows] == ["Group Assignment 3", "Lab 1"]
    rows = app.assignment_status(m, days_back=30, muted=muted, group_hint=True)
    g2 = rows[0]
    assert g2["muted"] == "groupmate submits" and g2["days_late"] == 20
    assert g2["submission_mode"] == "individual" and "mute" in g2["hint"]
    # a calendar event for the same assignment is matched by instance, or by cmid in its URL
    m.events = [
        {"id": 500, "name": "GA2 is due", "timesort": now - 20 * DAY, "modulename": "assign",
         "instance": 7, "course": {"shortname": "SECJ1013"}, "action": {"actionable": True}},
        {"id": 501, "name": "GA2 again", "timesort": now - DAY,
         "url": f"{m.base_url}/mod/assign/view.php?id=21", "course": {"shortname": "SECJ1013"}},
        {"id": 502, "name": "Quiz", "timesort": now + DAY, "modulename": "quiz", "instance": 3},
    ]
    ev = app.upcoming(m, 14, 30, muted=muted)
    assert [e["muted"] for e in ev] == ["groupmate submits", "groupmate submits", None]
    assert ev[0]["days_late"] == 20
    assert set(m.calls) <= ALLOWED


def test_muted_skips_reminder_but_not_deadline_change(env):
    cfg, m, conn, now = _setup(env)
    item = mute_mod.resolve(mute_mod.candidates(conn, m.base_url), "assign:8")
    mute_mod.mute(conn, m.base_url, item, None)
    m.events = [{"id": 600, "name": "GA3 is due", "timesort": now + DAY, "modulename": "assign",
                 "instance": 8, "course": {"id": 1}},
                {"id": 601, "name": "Lab 1 is due", "timesort": now + DAY,
                 "modulename": "assign", "instance": 9, "course": {"id": 1}}]
    m.assigns[1]["duedate"] = now + 3 * DAY
    rep = run_check(m, conn, cfg)
    assert [d["name"] for d in rep.due_soon] == ["Lab 1 is due"]
    assert [d["name"] for d in rep.deadline_changes] == ["Group Assignment 3"]
    assert "Deadline changed" in format_report(rep)


def test_cli_mute_unmute_and_quiz_from_calendar(env, monkeypatch, capsys):
    cfg, m, conn, now = _setup(env)
    monkeypatch.setattr(cli.app, "open_all", lambda: (cfg, m, conn))
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "connect", lambda: conn)
    assert cli.main(["mute", "Group Assignment", "--reason", "x"]) == 1  # ambiguous
    assert "matches 2 items" in capsys.readouterr().err
    assert cli.main(["mute", "Group Assignment 2", "--reason", "groupmate submits"]) == 0
    m.events = [{"id": 700, "name": "Quiz 1 closes", "timesort": now + DAY,
                 "modulename": "quiz", "instance": 4, "course": {"shortname": "SECJ1013"}}]
    assert cli.main(["mute", "quiz 1"]) == 0
    cli.main(["muted"])
    out = capsys.readouterr().out
    assert "assign:7" in out and "groupmate submits" in out and "quiz:4" in out
    assert cli.main(["unmute", "quiz:4"]) == 0
    assert [r["kind"] for r in mute_mod.list_muted(conn, m.base_url)] == ["assign"]
    cli.main(["deadlines"])
    out = capsys.readouterr().out
    assert "Quiz 1 closes" in out
    m.events.append({"id": 701, "name": "GA2 is due", "timesort": now - 20 * DAY,
                     "modulename": "assign", "instance": 7})
    cli.main(["deadlines"])
    out = capsys.readouterr().out
    assert "GA2" not in out and "1 muted item(s) hidden" in out
    cli.main(["deadlines", "--all"])
    assert "20 days late  (muted: groupmate submits)" in capsys.readouterr().out
