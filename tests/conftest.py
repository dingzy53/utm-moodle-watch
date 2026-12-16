import io
import json
import urllib.parse

import pytest

from utm_moodle.client import MoodleClient
from utm_moodle.config import Config
from utm_moodle.state import connect

BASE = "https://elearning.example.edu/26271"


def fake_body(name):
    return b"%PDF-1.4 fake " + name.encode()


def file_entry(name, tm=1000, size=None, path="/"):
    size = len(fake_body(name)) if size is None else size
    return {"type": "file", "filename": name, "filepath": path, "filesize": size,
            "timemodified": tm, "mimetype": "application/pdf",
            "fileurl": f"{BASE}/webservice/pluginfile.php/1/mod_resource/content/0/{name}?forcedownload=1"}


class FakeMoodle(MoodleClient):
    """Real MoodleClient (so the allowlist runs) with the HTTP layer replaced."""

    def __init__(self):
        super().__init__(BASE, "SECRET-TOKEN")
        self.calls = []
        self.sections = [{"name": "Week 1", "modules": [
            {"id": 11, "name": "Lecture 1", "modname": "resource",
             "url": f"{BASE}/mod/resource/view.php?id=11", "contents": [file_entry("L1.pdf")]},
        ]}]
        self.assigns = [{"id": 7, "cmid": 21, "name": "Lab 1", "duedate": 5_000_000,
                         "introattachments": []}]
        self.discussions = [{"discussion": 100, "subject": "Welcome", "userfullname": "Dr A",
                             "message": "<p>Hello class</p>", "created": 900}]
        self.events = []
        self.files = {}
        self.statuses = {}  # assignid -> mod_assign_get_submission_status response
        self.course_fullname = "Programming"

    def _transport(self, url, body):
        q = dict(urllib.parse.parse_qsl(body.decode()))
        fn = q["wsfunction"]
        self.calls.append(fn)
        self.last_params = q
        data = {
            "core_webservice_get_site_info": {"userid": 5, "fullname": "Student",
                                              "sitename": "Test", "functions": []},
            "core_enrol_get_users_courses": [{"id": 1, "shortname": "SECJ1013",
                                              "fullname": self.course_fullname, "visible": 1}],
            "core_course_get_contents": self.sections,
            "mod_assign_get_assignments": {"courses": [{"id": 1, "assignments": self.assigns}]},
            "mod_forum_get_forums_by_courses": [{"id": 50, "course": 1, "type": "news",
                                                 "name": "Announcements"}],
            "mod_forum_get_forum_discussions": {"discussions": self.discussions},
            "core_calendar_get_action_events_by_timesort": {"events": self.events},
            "mod_assign_get_submission_status": self.statuses.get(q.get("assignid"), {}),
        }[fn]
        return json.dumps(data).encode()

    def open_file(self, fileurl):
        self._safe_file_url(fileurl)  # still enforce the host/path rule
        name = urllib.parse.unquote(urllib.parse.urlsplit(fileurl).path.rsplit("/", 1)[1])
        body, ctype = self.files.get(name, (fake_body(name), "application/pdf"))
        return io.BytesIO(body), ctype


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("UTM_MOODLE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("UTM_MOODLE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("utm_moodle.scan.PAUSE_BETWEEN_COURSES", 0)
    monkeypatch.setattr("utm_moodle.download.time.sleep", lambda s: None)
    monkeypatch.setattr("utm_moodle.app.PAUSE_BETWEEN_CALLS", 0)
    cfg = Config(base_url=BASE, download_root=str(tmp_path / "UTM"))
    return cfg, FakeMoodle(), connect(tmp_path / "state.db")
