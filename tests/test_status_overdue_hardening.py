import http.server
import threading
import time

import pytest

from utm_moodle import app
from utm_moodle.client import ALLOWED, MoodleClient, MoodleError
from utm_moodle.download import download_files, select_files
from utm_moodle.scan import run_check

DAY = 86400


def status(state=None, team=False, enabled=True):
    last = {"submissionsenabled": enabled}
    if state:
        last["teamsubmission" if team else "submission"] = {"status": state}
    return {"lastattempt": last}


@pytest.mark.parametrize("resp, expected", [
    (status("submitted"), (True, "submitted")),
    (status("submitted", team=True), (True, "submitted")),
    (status("draft"), (False, "draft saved, NOT submitted")),
    (status("reopened"), (False, "reopened, needs a new submission")),
    (status(), (False, "not submitted")),
    (status(enabled=False), (None, "no online submission")),
    ({}, (False, "not submitted")),
])
def test_submission_state(resp, expected):
    assert app.submission_state(resp) == expected


def test_assignment_status_lists_only_submitted_flag(env):
    cfg, m, conn = env
    now = int(time.time())
    m.assigns = [
        {"id": 1, "cmid": 31, "name": "Old lab", "duedate": now - 30 * DAY},
        {"id": 2, "cmid": 32, "name": "Late lab", "duedate": now - 2 * DAY},
        {"id": 3, "cmid": 33, "name": "Next lab", "duedate": now + 3 * DAY},
        {"id": 4, "cmid": 34, "name": "Reflection", "duedate": 0},
        {"id": 5, "cmid": 35, "name": "Presentation", "duedate": now - DAY},
    ]
    m.statuses = {"2": status("draft"), "3": status("submitted"),
                  "5": status(enabled=False),
                  "4": {"exception": "x", "errorcode": "nopermissions", "message": "no"}}
    rows = app.assignment_status(m, days_back=14)
    assert [r["name"] for r in rows] == ["Late lab", "Presentation", "Next lab", "Reflection"]
    late, pres, nxt, refl = rows
    assert pres["submitted"] is None and not pres["overdue"]
    assert late["submitted"] is False and late["overdue"] and "NOT submitted" in late["status"]
    assert nxt["submitted"] is True and not nxt["overdue"]
    assert refl["submitted"] is None and refl["status"].startswith("unknown")
    assert nxt["url"].endswith("/mod/assign/view.php?id=33")
    assert not {"grade", "feedback", "gradingstatus"} & set().union(*rows)
    assert set(m.calls) <= ALLOWED
    assert app.assignment_status(m, course="NOPE") == []
    assert len(app.assignment_status(m, course="secj", days_back=14)) == 4
    assert len(app.assignment_status(m, course="secj", days_back=None)) == 5


def test_upcoming_includes_overdue_and_pages(env, monkeypatch):
    cfg, m, conn = env
    now = int(time.time())
    m.events = [
        {"id": 1, "name": "Lab 1 is due", "timesort": now - DAY, "modulename": "assign",
         "course": {"shortname": "SECJ1013"}, "action": {"actionable": False}},
        {"id": 2, "name": "Quiz 1 closes", "timesort": now + DAY, "modulename": "quiz",
         "course": {"shortname": "SECJ1013"}, "action": {"actionable": True}},
    ]
    late, soon = app.upcoming(m, days=14, overdue_days=7)
    assert late["overdue"] and late["can_still_submit"] is False
    assert not soon["overdue"] and soon["can_still_submit"] is True
    assert int(m.last_params["timesortfrom"]) <= now - 7 * DAY

    # more than one page of 50: keeps asking with aftereventid
    pages = {None: [{"id": i, "timesort": now + i} for i in range(50)],
             49: [{"id": 50, "timesort": now + 50}]}
    seen = []
    monkeypatch.setattr(m, "action_events",
                        lambda a, b, limit, after_event_id: seen.append(after_event_id)
                        or pages[after_event_id])
    assert len(app.upcoming(m, 14)) == 51 and seen == [None, 49]


def test_size_mismatch_is_not_saved(env, tmp_path):
    cfg, m, conn = env
    run_check(m, conn, cfg)
    m.files["L1.pdf"] = (b"%PDF-1.4 trunc", "application/pdf")  # shorter than listed
    res = download_files(m, conn, cfg, select_files(conn, m.base_url, everything=True))
    assert not res.saved and "incomplete" in res.failed[0]["error"]
    assert not [f for f in (tmp_path / "UTM").rglob("*") if f.is_file()]
    assert select_files(conn, m.base_url, new=False, everything=True)[0]["downloaded_path"] is None


# ------------------------------------------------- redirect guard (real HTTP)
class _Handler(http.server.BaseHTTPRequestHandler):
    hits: list[str] = []

    def log_message(self, *a):
        pass

    def _redirect(self, where):
        self.send_response(302)
        self.send_header("Location", where)
        self.end_headers()

    def do_POST(self):
        self.hits.append(self.path)
        self._redirect("https://elsewhere.invalid/login?wstoken=leak")

    def do_GET(self):
        self.hits.append(self.path)
        if self.path.startswith("/m/webservice/pluginfile.php/1/same.pdf"):
            self._redirect("/m/webservice/pluginfile.php/1/final.pdf")
        elif self.path.startswith("/m/webservice/pluginfile.php/1/away.pdf"):
            self._redirect("https://elsewhere.invalid/files/away.pdf")
        else:
            body = b"%PDF-1.4 ok"
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


@pytest.fixture
def live():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _Handler.hits = []
    yield MoodleClient(f"http://127.0.0.1:{srv.server_port}/m", "SECRET-TOKEN")
    srv.shutdown()


def test_rest_call_never_follows_redirect(live):
    with pytest.raises(MoodleError) as ei:
        live.site_info()
    assert "redirected" in str(ei.value) and "elsewhere.invalid" in str(ei.value)
    assert "leak" not in str(ei.value) and "SECRET" not in str(ei.value)
    assert _Handler.hits == ["/m/webservice/rest/server.php"]


def test_file_redirect_only_within_same_site(live):
    resp, _ = live.open_file(live.base_url + "/pluginfile.php/1/same.pdf")
    with resp:
        assert resp.read() == b"%PDF-1.4 ok"
    with pytest.raises(MoodleError) as ei:
        live.open_file(live.base_url + "/pluginfile.php/1/away.pdf")
    assert "elsewhere.invalid" in str(ei.value) and "SECRET" not in str(ei.value)
