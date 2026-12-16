import time
from pathlib import Path

from conftest import fake_body, file_entry

from utm_moodle.client import AuthError
from utm_moodle.download import download_files, safe_name, select_files
from utm_moodle.notify import _chunks, format_report
from utm_moodle.scan import run_check


def test_baseline_then_no_changes(env):
    cfg, m, conn = env
    r1 = run_check(m, conn, cfg)
    assert r1.baseline and not r1.has_changes and r1.pending_count == 0
    assert "watcher is on" in format_report(r1)
    r2 = run_check(m, conn, cfg)
    assert not r2.baseline and not r2.has_changes


def test_detects_new_updated_announcement_deadline(env):
    cfg, m, conn = env
    run_check(m, conn, cfg)
    m.sections[0]["modules"][0]["contents"] = [file_entry("L1.pdf", tm=2000, size=20)]
    m.sections.append({"name": "Week 2", "modules": [
        {"id": 12, "name": "Lecture 2", "modname": "resource", "url": "u",
         "contents": [file_entry("L2.pdf")]}]})
    m.discussions.insert(0, {"discussion": 101, "subject": "Class moved <b>", "created": 2000,
                             "userfullname": "Dr A", "message": "Room <i>N28</i>"})
    m.assigns[0]["duedate"] = 6_000_000
    m.assigns.append({"id": 8, "cmid": 22, "name": "Lab 2", "duedate": 7_000_000,
                      "introattachments": [file_entry("lab2.pdf")]})
    m.events = [{"id": 900, "name": "Lab 2 is due", "timesort": int(time.time()) + 3600,
                 "url": "u", "course": {"id": 1}}]
    r = run_check(m, conn, cfg)
    assert [x["name"] for x in r.new_modules] == ["Lecture 2"]
    assert [x["filename"] for x in r.updated_files] == ["L1.pdf"]
    assert [x["filename"] for x in r.new_files] == ["lab2.pdf"]  # new file in a new assignment cmid
    assert [x["subject"] for x in r.announcements] == ["Class moved <b>"]
    assert [x["name"] for x in r.new_assignments] == ["Lab 2"]
    assert r.deadline_changes[0]["old_duedate"] == 5_000_000
    assert len(r.due_soon) == 1
    assert r.pending_count == 3
    text = format_report(r)
    assert "Class moved &lt;b&gt;" in text and "Lecture 2" in text
    # reminders and announcements are not repeated
    r = run_check(m, conn, cfg)
    assert not r.has_changes and r.pending_count == 3


def test_download_layout_skip_and_no_overwrite(env, tmp_path):
    cfg, m, conn = env
    run_check(m, conn, cfg)
    rows = select_files(conn, m.base_url, everything=True)
    res = download_files(m, conn, cfg, rows)
    p = Path(res.saved[0]["path"])
    assert p == (tmp_path / "UTM/SECJ1013/Week 1/L1.pdf").resolve()
    assert p.read_bytes().startswith(b"%PDF") and oct(p.stat().st_mode)[-3:] == "644"
    p.write_bytes(b"my annotated copy")
    # same version again: skipped, user's annotated file untouched
    res = download_files(m, conn, cfg, select_files(conn, m.base_url, everything=True))
    assert res.skipped and p.read_bytes() == b"my annotated copy"
    # lecturer uploads a new version: saved beside it, original kept
    m.sections[0]["modules"][0]["contents"] = [file_entry("L1.pdf", tm=3000)]
    run_check(m, conn, cfg)
    res = download_files(m, conn, cfg, select_files(conn, m.base_url, new=True))
    newp = Path(res.saved[0]["path"])
    assert "(updated " in newp.name and p.read_bytes() == b"my annotated copy"
    assert not list(newp.parent.glob(".part-*"))
    assert not select_files(conn, m.base_url, new=True)


def test_html_error_page_is_auth_error_not_saved(env, tmp_path):
    cfg, m, conn = env
    run_check(m, conn, cfg)
    m.files["L1.pdf"] = (b"<html>login</html>", "text/html; charset=utf-8")
    try:
        download_files(m, conn, cfg, select_files(conn, m.base_url, everything=True))
        raise AssertionError("expected AuthError")
    except AuthError:
        pass
    assert not [f for f in (tmp_path / "UTM").rglob("*") if f.is_file()]


def test_hostile_names_stay_inside_root(env, tmp_path):
    cfg, m, conn = env
    m.sections = [{"name": "../../etc", "modules": [
        {"id": 13, "name": "x", "modname": "folder", "url": "u",
         "contents": [file_entry("../../.bashrc", path="/../../",
                                  size=len(fake_body(".bashrc")))]}]}]
    run_check(m, conn, cfg)
    res = download_files(m, conn, cfg, select_files(conn, m.base_url, everything=True))
    root = (tmp_path / "UTM").resolve()
    assert res.saved and root in Path(res.saved[0]["path"]).parents
    assert safe_name("..") == "_" and safe_name("a/b\x00c") == "a_b_c"


def test_chunks_respect_telegram_limit():
    text = "\n".join(f"line {i} {'x' * 100}" for i in range(200))
    parts = _chunks(text)
    assert len(parts) > 1 and all(len(p) <= 4000 for p in parts)


def test_telegram_failure_is_retried_next_run(env, monkeypatch):
    import argparse

    from utm_moodle import cli
    cfg, m, conn = env
    cfg.telegram_bot_token, cfg.telegram_chat_id = "bot", "chat"
    monkeypatch.setattr(cli.app, "open_all", lambda: (cfg, m, conn))
    sent, fail = [], {"on": False}

    def fake_send(bot, chat, text):
        if fail["on"]:
            raise RuntimeError("network down")
        sent.append(text)

    monkeypatch.setattr(cli, "send_telegram", fake_send)
    args = argparse.Namespace(no_notify=False, quiet=True, json=False)
    assert cli.cmd_check(args) == 0 and len(sent) == 1          # baseline message
    m.discussions.insert(0, {"discussion": 102, "subject": "Quiz tomorrow", "created": 3000,
                             "userfullname": "Dr B", "message": "bring pens"})
    fail["on"] = True
    assert cli.cmd_check(args) == 4 and len(sent) == 1           # failed, event stays pending
    fail["on"] = False
    assert cli.cmd_check(args) == 0                              # nothing new, pending sent
    assert len(sent) == 2 and "Quiz tomorrow" in sent[1]
    assert cli.cmd_check(args) == 0 and len(sent) == 2           # not sent twice


def test_accessexception_is_not_treated_as_dead_token():
    import json

    import pytest

    from utm_moodle.client import AuthError, MoodleClient, MoodleError
    c = MoodleClient("https://x.example", "t")
    c._transport = lambda *a: json.dumps({"exception": "x", "errorcode": "accessexception",
                                          "message": "no"}).encode()
    with pytest.raises(MoodleError) as ei:
        c.site_info()
    assert not isinstance(ei.value, AuthError)


FAKE_BOT = "1234567890:AAFakeFakeFakeFakeFakeFakeFakeFake_-x"


def test_bot_token_extracted_from_whole_botfather_message():
    from utm_moodle.notify import extract_bot_token
    pasted = ("Done! Congratulations on your new bot. You will find it at t.me/x_bot."
              "\x1bE\x1bEUse this token to access the HTTP API:\x1b" + FAKE_BOT +
              "\x1bEKeep your token secure\x1bE see https://core.telegram.org/bots/api")
    assert extract_bot_token(pasted) == FAKE_BOT
    assert extract_bot_token("  " + FAKE_BOT + "\n") == FAKE_BOT
    assert extract_bot_token("Done! Congratulations on your new bot.") is None
    assert extract_bot_token("") is None


def test_telegram_errors_never_show_the_url_with_token():
    import pytest

    from utm_moodle.notify import _tg
    with pytest.raises(RuntimeError) as ei:  # control chars: rejected before any connection
        _tg("bad\x1btoken " + FAKE_BOT, "getUpdates", {})
    assert FAKE_BOT not in str(ei.value) and "bad" not in str(ei.value)
    assert ei.value.__cause__ is None and ei.value.__suppress_context__


def test_double_encoded_names_are_decoded(env, tmp_path):
    from utm_moodle.client import unescape_text
    cfg, m, conn = env
    m.course_fullname = "STATISTIK PENTA&amp;#039;ABIRAN"
    m.sections[0]["name"] = "Week 1 &amp;amp; 2"
    m.discussions[0]["subject"] = "Q&amp;A session"
    m.sections[0]["modules"][0]["contents"].append(file_entry("a&amp;b.pdf"))
    r = run_check(m, conn, cfg)
    assert r.courses[1] == "SECJ1013 — STATISTIK PENTA'ABIRAN"
    text = format_report(r)
    assert "PENTA&#x27;ABIRAN" in text and "&amp;#039;" not in text  # escaped once, for Telegram
    from utm_moodle import app
    assert app.list_announcements(conn, m.base_url)[0]["subject"] == "Q&A session"
    # file names are kept exactly as Moodle stores them (used to match and fetch files)
    assert {f["filename"] for f in app.list_files(conn, m.base_url)} == {"L1.pdf", "a&amp;b.pdf"}
    res = download_files(m, conn, cfg, select_files(conn, m.base_url, ids=[1]))
    assert "/Week 1 & 2/" in res.saved[0]["path"]
    assert unescape_text("plain") == "plain" and unescape_text(None) is None


def test_migration_decodes_old_rows_and_is_idempotent(tmp_path):
    import sqlite3

    from utm_moodle.state import MIGRATIONS, SCHEMA, connect
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    old.execute("INSERT INTO courses VALUES ('s', 1, 'C1', 'PENTA&amp;#039;ABIRAN', 0)")
    old.execute("INSERT INTO modules(site, cmid, courseid, section, name) "
                "VALUES ('s', 2, 1, 'A &amp;amp; B', 'x')")
    old.commit()
    old.close()
    conn = connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
    assert conn.execute("SELECT fullname FROM courses").fetchone()[0] == "PENTA'ABIRAN"
    assert conn.execute("SELECT section FROM modules").fetchone()[0] == "A & B"
    conn.close()
    connect(path).close()  # running again changes nothing and doesn't fail


def test_read_time_decoding_for_rows_written_by_old_code(env):
    cfg, m, conn = env
    run_check(m, conn, cfg)
    conn.execute("UPDATE modules SET section='Week 1 &amp;amp; 2'")
    from utm_moodle import app
    assert app.list_files(conn, m.base_url)[0]["section"] == "Week 1 & 2"
    row = select_files(conn, m.base_url, everything=True)[0]
    assert row["section"] == "Week 1 & 2"


def test_legacy_text_outbox_is_flushed_once(env, monkeypatch):
    import argparse

    from utm_moodle import cli
    from utm_moodle.state import set_meta
    cfg, m, conn = env
    cfg.telegram_bot_token, cfg.telegram_chat_id = "bot", "chat"
    monkeypatch.setattr(cli.app, "open_all", lambda: (cfg, m, conn))
    sent = []
    monkeypatch.setattr(cli, "send_telegram", lambda b, c, t: sent.append(t))
    with conn:
        set_meta(conn, m.base_url, "outbox", "old message")
    args = argparse.Namespace(no_notify=False, quiet=True, json=False)
    cli.cmd_check(args)
    cli.cmd_check(args)
    assert sum("old message" in t for t in sent) == 1


def test_moodle_section_order_is_kept(env, tmp_path):
    cfg, m, conn = env
    m.sections = [
        {"section": 0, "name": "General", "modules": [
            {"id": 30, "name": "Zeta intro", "modname": "resource", "contents": [file_entry("z.pdf")]},
            {"id": 31, "name": "Alpha notes", "modname": "resource", "contents": [file_entry("a.pdf")]}]},
        {"section": 1, "name": "Week 1", "modules": [
            {"id": 32, "name": "L1", "modname": "resource", "contents": [file_entry("w1.pdf")]}]},
        {"section": 2, "name": "Assessments", "modules": [
            {"id": 33, "name": "Quiz info", "modname": "resource", "contents": [file_entry("q.pdf")]}]},
    ]
    m.assigns = []
    run_check(m, conn, cfg)
    from utm_moodle import app
    names = [f["filename"] for f in app.list_files(conn, m.base_url)]
    assert names == ["z.pdf", "a.pdf", "w1.pdf", "q.pdf"]
    cfg.number_sections = True
    res = download_files(m, conn, cfg, select_files(conn, m.base_url, everything=True))
    assert "/SECJ1013/02 Assessments/q.pdf" in res.saved[-1]["path"]


def test_download_cli_summary_progress_and_course_confirmation(env, monkeypatch, capsys):
    from utm_moodle import cli
    cfg, m, conn = env
    run_check(m, conn, cfg)
    monkeypatch.setattr(cli.app, "open_all", lambda: (cfg, m, conn))
    with conn:  # a second course whose code also matches "SECJ"
        conn.execute("INSERT INTO courses VALUES (?, 2, 'SECJ2013', 'Data Structures', 0)",
                     (m.base_url,))
        conn.execute("INSERT INTO files(site, courseid, cmid, filepath, filename, fileurl, "
                     "filesize, timemodified) VALUES (?, 2, 99, '/', 'ds.pdf', ?, ?, 1)",
                     (m.base_url, file_entry("ds.pdf")["fileurl"], len(fake_body("ds.pdf"))))
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert cli.main(["download", "--course", "SECJ"]) == 1
    assert "matches 2 courses" in capsys.readouterr().err
    calls = []
    monkeypatch.setattr("utm_moodle.cli._progress_printer", lambda: lambda *a: calls.append(a))
    assert cli.main(["download", "--course", "SECJ", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "(SECJ1013, SECJ2013)" in out
    assert "saved 2 · skipped 0 · too big 0 · failed 0" in out and "✓" not in out
    assert [c[:2] for c in calls] == [(1, 2), (2, 2)]
    assert cli.main(["download", "--all", "-v"]) == 0
    assert "saved 0 · skipped 2" in capsys.readouterr().out


def test_native_names_legacy_fallback_and_tidy(env, monkeypatch, tmp_path, capsys):
    from utm_moodle import cli
    from utm_moodle import download as dl
    cfg, m, conn = env
    assert safe_name("01a | Learning: x", style="linux") == "01a - Learning: x"
    assert safe_name("01a | Learning: x", style="legacy") == "01a _ Learning_ x"
    assert safe_name("a:b", style="darwin") == "a_b" and safe_name("a/b", style="linux") == "a_b"
    m.sections[0]["name"] = "01a | Learning Materials"
    run_check(m, conn, cfg)
    monkeypatch.setattr(dl, "_native", lambda: "legacy")      # downloaded by an old version
    download_files(m, conn, cfg, select_files(conn, m.base_url, everything=True))
    old = tmp_path / "UTM/SECJ1013/01a _ Learning Materials/L1.pdf"
    assert old.exists()
    monkeypatch.setattr(dl, "_native", lambda: "linux")
    # before tidy, new files still go to the existing legacy folder: no split course
    row = select_files(conn, m.base_url, everything=True)[0]
    assert dl.target_dir(cfg, row).name == "01a _ Learning Materials"
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "connect", lambda: conn)
    assert cli.main(["tidy", "--dry-run"]) == 0 and old.exists()
    assert "1 file(s) would move" in capsys.readouterr().out
    # a file already at the destination is never overwritten
    new = tmp_path / "UTM/SECJ1013/01a - Learning Materials/L1.pdf"
    new.parent.mkdir(parents=True)
    new.write_bytes(b"user's own file")
    assert cli.main(["tidy"]) == 1 and old.exists() and new.read_bytes() == b"user's own file"
    new.unlink()
    assert cli.main(["tidy"]) == 0
    assert new.exists() and not old.exists() and not old.parent.exists()
    assert select_files(conn, m.base_url, everything=True)[0]["downloaded_path"] == str(new.resolve())
    assert dl.target_dir(cfg, row).name == "01a - Learning Materials"
    assert cli.main(["tidy"]) == 0 and "Nothing to tidy" in capsys.readouterr().out


def test_prunes_old_reminders_and_sent_events(env):
    from utm_moodle.state import get_meta, set_meta
    cfg, m, conn = env
    run_check(m, conn, cfg)
    now = 10_000_000_000
    with conn:
        set_meta(conn, m.base_url, "reminded:1", str(now - 40 * 86400))
        set_meta(conn, m.base_url, "reminded:2", str(now - 86400))
        conn.execute("INSERT INTO events(site, kind, payload, created, notified_at) VALUES "
                     "(?, 'notices', '\"x\"', 0, ?)", (m.base_url, now - 40 * 86400))
        conn.execute("INSERT INTO events(site, kind, payload, created) VALUES "
                     "(?, 'notices', '\"y\"', 0)", (m.base_url,))  # unsent: kept
    run_check(m, conn, cfg, now=now)
    assert get_meta(conn, m.base_url, "reminded:1") is None
    assert get_meta(conn, m.base_url, "reminded:2") is not None
    assert [r["payload"] for r in conn.execute(
        "SELECT payload FROM events WHERE kind='notices'")] == ['"y"']


def test_warns_when_every_fetched_announcement_is_new(env):
    cfg, m, conn = env
    run_check(m, conn, cfg)
    m.discussions = [{"discussion": 200 + i, "subject": f"s{i}", "created": 1000 + i,
                      "userfullname": "Dr", "message": "m"} for i in range(20)]
    rep = run_check(m, conn, cfg)
    assert any("may be missed" in e for e in rep.errors)


def test_dismiss_clears_waiting_files_until_they_change(env, monkeypatch, capsys):
    from conftest import file_entry

    from utm_moodle import cli
    cfg, m, conn = env
    run_check(m, conn, cfg)
    m.sections[0]["modules"][0]["contents"].append(file_entry("L1b.pdf"))
    assert run_check(m, conn, cfg).pending_count == 1
    monkeypatch.setattr("utm_moodle.app.open_all", lambda: (cfg, m, conn))
    assert cli.main(["dismiss", "--dry-run"]) == 0
    assert "would be dismissed" in capsys.readouterr().out
    assert cli.main(["dismiss"]) == 0
    assert "Dismissed 1 file(s)" in capsys.readouterr().out
    assert run_check(m, conn, cfg).pending_count == 0
    m.sections[0]["modules"][0]["contents"][1] = file_entry("L1b.pdf", tm=5000, size=3)
    assert run_check(m, conn, cfg).pending_count == 1  # an update marks it again
