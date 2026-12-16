"""Course labels, dates and other display helpers."""
import pytest

from utm_moodle.scan import course_label, course_short, english_name


@pytest.mark.parametrize("full, short, expected", [
    ("SECJ2013-01 STRUKTUR DATA (DATA STRUCTURES)", "SECJ2013-01",
     "DATA STRUCTURES"),
    ("SECJ3483-01 PENGKOMPUTERAN WEB (RESEARCH (AND) RETRIEVAL)", "SECJ3483-01",
     "RESEARCH (AND) RETRIEVAL"),
    ("SECJ2013-01 - Data Structures", "SECJ2013-01", "Data Structures"),
    ("Programming", "SECJ1013", "Programming"),          # code not repeated: unchanged
    ("(ONLY BRACKETS)", "X", "(ONLY BRACKETS)"),
    ("SECJ1013", "SECJ1013", "SECJ1013"),
    (None, "SECJ1013", "SECJ1013"),
])
def test_english_name(full, short, expected):
    assert english_name(full, short) == expected


def test_course_label_and_nicknames():
    c = {"id": 1234, "shortname": "SECD2523-01",
         "fullname": "SECD2523-01 PANGKALAN DATA (DATABASE)"}
    assert course_label(c) == "SECD2523-01 — DATABASE"
    assert course_label(c, {"1234": "DB"}) == "DB"
    assert course_label(c, {"SECD2523-01": "DB"}) == "DB"
    assert course_short(c) == "SECD2523-01" and course_short(c, {"1234": "DB"}) == "DB"
    assert course_label({"courseid": 1234, **c}, {"1234": "DB"}) == "DB"


def test_fmt_time_year_and_relative(monkeypatch):
    import time as _t

    from utm_moodle.timefmt import days_from_now, fmt_time, iso, relative
    monkeypatch.setenv("TZ", "Asia/Kuala_Lumpur")
    _t.tzset()
    try:
        now = 1797004800            # Sat 12 Dec 2026 00:00 +08:00
        due = 1799056800            # Mon 04 Jan 2027 18:00 +08:00
        assert fmt_time(due, now) == "Mon 04 Jan 2027 18:00"
        assert fmt_time(now + 3600, now) == "Sat 12 Dec 01:00"
        assert fmt_time(now + 2 * 86400, now, rel=True) == "Mon 14 Dec 00:00 (in 2 days)"
        assert fmt_time(now - 3 * 86400, now, rel=True).endswith("(3 days ago)")
        assert fmt_time(now + 60 * 86400, now, rel=True).count("(") == 0  # too far for a hint
        assert relative(now + 86400, now) == "tomorrow" and relative(now, now) == "today"
        assert days_from_now(due, now) == 23
        assert iso(due) == "2027-01-04T18:00:00+08:00" and iso(None) is None
        assert fmt_time(0) == "no due date"
    finally:
        monkeypatch.delenv("TZ")
        _t.tzset()


def test_files_summary_detail_and_filters(env, monkeypatch, capsys):
    from conftest import file_entry

    from utm_moodle import app, cli
    from utm_moodle.scan import run_check
    cfg, m, conn = env
    m.sections = [
        {"section": 1, "name": "Learning Materials", "modules": [
            {"id": 40, "name": "Slides", "modname": "folder",
             "contents": [file_entry("chapter 1 introduction to multivariate.pdf"),
                          file_entry("chapter 2.pptx")]}]},
        {"section": 2, "name": "Learning Materials-", "modules": [
            {"id": 41, "name": "Extra", "modname": "resource", "contents": [file_entry("x.pdf")]}]},
    ]
    m.assigns = []
    run_check(m, conn, cfg)
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "connect", lambda: conn)
    cli.main(["files"])
    out = capsys.readouterr().out
    assert "2 files" in out and "Learning Materials\n" in out and "Learning Materials-" in out
    assert "3 files," in out
    cli.main(["files", "--detail"])
    assert "chapter 1 introduction to multivariate.pdf" in capsys.readouterr().out
    assert len(app.list_files(conn, m.base_url, ftype="pdf")) == 2
    assert len(app.list_files(conn, m.base_url, search="EXTRA")) == 1
    assert len(app.list_files(conn, m.base_url, section="materials-")) == 1
    assert len(app.list_files(conn, m.base_url, not_downloaded=True)) == 3
