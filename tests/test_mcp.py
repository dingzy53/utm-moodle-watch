"""MCP tools: small results, explanations, version check, closed connections."""
import sqlite3
import time

import pytest
from conftest import file_entry

from utm_moodle import mcp_server
from utm_moodle.client import ALLOWED
from utm_moodle.scan import run_check
from utm_moodle.state import connect


@pytest.fixture
def mcp(env, monkeypatch, tmp_path):
    cfg, m, conn = env
    m.sections[0]["modules"][0]["contents"] = [file_entry(f"f{i:03}.pdf") for i in range(130)]
    m.assigns = [{"id": 7, "cmid": 21, "name": "Group Assignment 2", "teamsubmission": 0,
                  "duedate": int(time.time()) - 3 * 86400,
                  "configs": [{"plugin": "file", "subtype": "assignsubmission",
                               "name": "enabled", "value": "1"}]}]
    m.discussions[0]["message"] = "<p>" + "x" * 3000 + "</p>"
    run_check(m, conn, cfg)
    opened = []

    def open_all():
        c = connect(tmp_path / "state.db")
        opened.append(c)
        return cfg, m, c
    monkeypatch.setattr(mcp_server.app, "open_all", open_all)
    return cfg, m, opened


def test_course_files_pages_and_summary(mcp):
    cfg, m, opened = mcp
    first = mcp_server.course_files("SECJ")
    assert first["total"] == 130 and first["returned"] == 100 and first["truncated"]
    assert "offset=100" in first["hint"]
    rest = mcp_server.course_files("SECJ", offset=100)
    assert rest["returned"] == 30 and not rest["truncated"]
    s = mcp_server.files_summary()
    assert s[0]["files"] == 130 and s[0]["course"] == "SECJ1013 — Programming"
    assert mcp_server.find_files("f12", file_type="pdf")["total"] == 10
    with pytest.raises(sqlite3.ProgrammingError):  # every tool call closes its connection
        opened[0].execute("SELECT 1")


def test_announcements_capped_and_marked_as_moodle_text(mcp):
    a = mcp_server.announcements()[0]
    assert a["truncated"] and len(a["moodle_text"]) == 1501 and "message" not in a
    assert len(mcp_server.announcements(full=True)[0]["moodle_text"]) == 3000


def test_assignment_detail_explains_individual_group_assignment(mcp):
    cfg, m, _ = mcp
    m.statuses = {"7": {"lastattempt": {"submissionsenabled": True}}}
    d = mcp_server.assignment_detail("group assignment")
    assert d["submission_mode"] == "individual" and "groupmate" in d["explanation"]
    assert d["submitted"] is False and d["accepts_files"] and not d["accepts_online_text"]
    assert d["due_in_days"] == -3 and "T" in d["due"]
    assert not {"grade", "feedback", "gradingstatus"} & set(d)
    assert set(m.calls) <= ALLOWED
    assert "error" in mcp_server.assignment_detail("nothing like this")


def test_server_info_reports_stale_code(mcp, monkeypatch):
    info = mcp_server.server_info()
    assert not info["restart_needed"] and info["files"]["tracked"] == 130
    assert "Student" not in str(info)                    # no personal details
    monkeypatch.setattr(mcp_server, "_LOADED_VERSION", "old")
    assert "restart Claude Code" in mcp_server.server_info()["message"]


def test_cli_json_matches_mcp_shapes(mcp, monkeypatch, capsys):
    import json

    from utm_moodle import cli
    cfg, m, _ = mcp
    monkeypatch.setattr(mcp_server, "CLOSE_CONNECTIONS", False)
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "connect", lambda: mcp_server.app.open_all()[2])
    now = int(time.time())
    m.events = [{"id": 1, "name": "Lab", "timesort": now + 86400, "modulename": "quiz",
                 "instance": 2, "course": {"id": 1, "shortname": "SECJ1013"}}]
    m.statuses = {"7": {"lastattempt": {"submissionsenabled": True}}}
    cfg.group_hint = True  # MCP always includes the hint; the CLI only when configured

    def cli_json(*argv):
        assert cli.main([*argv, "--json"]) in (0, 1)
        return json.loads(capsys.readouterr().out)
    assert cli_json("deadlines") == mcp_server.upcoming_deadlines()
    assert cli_json("assignments") == mcp_server.assignment_status()
    assert cli_json("files") == mcp_server.files_summary()
    assert cli_json("files", "--detail") == mcp_server.course_files("SECJ", limit=1000)["items"]
    st = cli_json("status", "--brief")
    assert "user" not in st and st["files"]["tracked"] == 130
    chk = cli_json("check", "--no-notify")
    assert chk["ok"] and "new_files" in chk and "deadline_changes" in chk
