"""The safety guarantee: this code can only ever *read* from Moodle."""
import ast
import pathlib
import re

import pytest

from utm_moodle.client import ALLOWED, ForbiddenCall, MoodleClient, MoodleError

EXPECTED = {
    "core_webservice_get_site_info",
    "core_enrol_get_users_courses",
    "core_course_get_contents",
    "mod_forum_get_forums_by_courses",
    "mod_forum_get_forum_discussions",
    "mod_forum_get_forum_discussions_paginated",
    "mod_assign_get_assignments",
    "mod_assign_get_submission_status",
    "core_calendar_get_action_events_by_timesort",
}
WRITE_WORDS = re.compile(r"submit|save|update|delete|upload|create|add|set|start|process|"
                         r"view|post|edit|remove|copy|lock|grade|toggle|trigger", re.I)
PKG = pathlib.Path(__file__).resolve().parents[1] / "utm_moodle"


def test_allowlist_is_exactly_expected():
    assert set(ALLOWED) == EXPECTED
    assert isinstance(ALLOWED, frozenset)


def test_allowlist_contains_only_get_functions():
    for fn in ALLOWED:
        assert "_get_" in fn, fn
        assert not WRITE_WORDS.search(fn.split("_get_", 1)[1]), fn


@pytest.mark.parametrize("fn", [
    "mod_assign_save_submission", "mod_assign_submit_for_grading",
    "mod_assign_start_submission", "core_files_upload", "mod_forum_add_discussion_post",
    "mod_quiz_process_attempt", "mod_resource_view_resource",
    "mod_assign_view_submission_status", "gradereport_user_get_grade_items",
    "mod_quiz_start_attempt", "mod_forum_add_discussion", "core_comment_add_comments",
])
def test_forbidden_calls_raise_before_any_request(fn):
    c = MoodleClient("https://x.example/m", "tok")
    c._transport = lambda *a: pytest.fail("a request was sent")
    with pytest.raises(ForbiddenCall):
        c._call(fn)


def test_no_upload_endpoint_or_raw_call_in_package():
    for py in PKG.glob("*.py"):
        src = py.read_text()
        assert "upload.php" not in src, py
        tree = ast.parse(src)
        for node in ast.walk(tree):  # _call may only be invoked with a string literal
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "_call"):
                assert py.name == "client.py", f"{py.name} calls _call directly"
                assert isinstance(node.args[0], ast.Constant), "dynamic wsfunction name"
                assert node.args[0].value in ALLOWED


def test_token_only_sent_to_own_pluginfile():
    c = MoodleClient("https://elearning.example.edu/26271", "tok")
    good = c._safe_file_url("https://elearning.example.edu/26271/pluginfile.php/9/x/a.pdf")
    assert "/26271/webservice/pluginfile.php/9/x/a.pdf" in good and "token=tok" in good
    for bad in ["https://evil.example/26271/webservice/pluginfile.php/1/a.pdf",
                "http://elearning.example.edu/26271/webservice/pluginfile.php/1/a.pdf",
                "https://elearning.example.edu/26271/webservice/rest/server.php",
                "https://elearning.example.edu/other/webservice/pluginfile.php/1/a.pdf"]:
        with pytest.raises(MoodleError):
            c._safe_file_url(bad)


def test_token_hidden_in_repr():
    assert "tok-secret" not in repr(MoodleClient("https://x.example", "tok-secret"))
