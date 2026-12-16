import json

from utm_moodle.events import mark_notified, pending, report_from
from utm_moodle.notify import format_report
from utm_moodle.scan import added_lines, html_links, run_check
from utm_moodle.shapes import report as report_shape
from utm_moodle.state import connect

DRIVE = "https://drive.google.com/file/d/abc/view"
LABEL = (f'<h4>CLUSTER ANALYSIS | PART 2</h4><p>Agglomerative clustering</p>'
         f'<p><a href="{DRIVE}">📄 Slides (PDF)</a></p>')


def _label(html, cmid=31):
    return {"id": cmid, "name": "Cluster", "modname": "label", "url": None,
            "description": html, "contents": []}


def test_html_links_keeps_web_links_and_drops_token_ones():
    html = (f'<a href="{DRIVE}">Slides</a><a href="{DRIVE}">dup</a>'
            '<a href="mailto:x@y">mail</a><a href="https://s/x?token=SECRET">t</a>'
            '<a href="https://s/26271/webservice/pluginfile.php/1/a.pdf">a</a>'
            '<iframe src="https://www.youtube.com/embed/x"></iframe>')
    links = html_links(html)
    assert [x["url"] for x in links] == [DRIVE, "https://s/26271/pluginfile.php/1/a.pdf",
                                         "https://www.youtube.com/embed/x"]
    assert links[0]["text"] == "Slides" and links[2]["text"] == "embedded (youtube.com)"


def test_new_note_alert_carries_links_and_more_text(env):
    cfg, m, conn = env
    run_check(m, conn, cfg)
    m.sections[0]["modules"].append(_label(LABEL + "<p>" + "x" * 400 + "</p>"))
    r = run_check(m, conn, cfg)
    text = format_report(r)
    assert f'<a href="{DRIVE}">📄 Slides (PDF)</a>' in text
    assert "x" * 400 in text  # no longer cut at 200 characters
    assert report_shape(r)["new_activities"][0]["links"][0]["url"] == DRIVE


def test_edited_note_section_intro_and_announcement_are_reported_once(env):
    cfg, m, conn = env
    m.sections[0]["modules"].append(_label(LABEL))
    m.sections[0]["summary"] = "<p>Read chapter 1</p>"
    run_check(m, conn, cfg)
    assert not run_check(m, conn, cfg).has_changes

    p3 = '<p><a href="https://drive.google.com/p3">Part 3 notes</a></p>'
    m.sections[0]["modules"][1]["description"] = LABEL + p3
    m.sections[0]["summary"] = "<p>Read chapter 1</p><p>Quiz moved to Friday</p>"
    m.sections.append({"name": "Week 2", "summary": "<p>Bring a laptop</p>", "modules": []})
    m.discussions[0]["message"] = "<p>Hello class</p><p>Lab is cancelled</p>"
    r = run_check(m, conn, cfg)
    got = {(t["kind"], t["change"]): t for t in r.text_changes}
    assert set(got) == {("note", "edited"), ("section", "edited"), ("section", "new"),
                        ("announcement", "edited")}
    assert got[("note", "edited")]["added"] == "Part 3 notes"
    assert got[("section", "edited")]["added"] == "Quiz moved to Friday"
    assert got[("section", "new")]["text"] == "Bring a laptop"
    assert got[("announcement", "edited")]["added"] == "Lab is cancelled"
    assert not r.announcements  # an edit is not a new announcement
    text = format_report(r)
    assert "✏️ Note edited" in text and "Quiz moved to Friday" in text
    assert 'href="https://drive.google.com/p3"' in text
    assert not run_check(m, conn, cfg).has_changes


def test_page_edit_is_noticed_from_its_html_timestamp(env):
    cfg, m, conn = env
    page = {"id": 41, "name": "Course info", "modname": "page", "url": "https://p",
            "contents": [{"type": "file", "filename": "index.html", "filepath": "/",
                          "timemodified": 100, "filesize": 10}]}
    m.sections[0]["modules"].append(page)
    run_check(m, conn, cfg)
    page["contents"][0]["timemodified"] = 200
    r = run_check(m, conn, cfg)
    assert [(t["kind"], t["name"]) for t in r.text_changes] == [("page", "Course info")]
    assert "content changed" in format_report(r)


def test_url_module_shows_the_external_address(env):
    cfg, m, conn = env
    run_check(m, conn, cfg)
    m.sections[0]["modules"].append({"id": 51, "name": "Part 3 notes", "modname": "url",
                                     "url": "https://moodle/mod/url/view.php?id=51",
                                     "contents": [{"type": "url", "fileurl": DRIVE}]})
    text = format_report(run_check(m, conn, cfg))
    assert f'href="{DRIVE}"' in text


def test_upgrade_is_silent_but_resends_links_of_recent_notes(env, tmp_path):
    cfg, m, conn = env
    m.sections[0]["modules"].append(_label(LABEL))
    m.sections[0]["modules"].append(_label("<p>Old note</p>", cmid=32))
    m.sections[0]["summary"] = "<p>Intro</p>"
    run_check(m, conn, cfg)
    # what an older version left behind: no hashes, no section texts, cut descriptions
    conn.execute("UPDATE modules SET content_hash=NULL, description=substr(description,1,10)")
    conn.execute("UPDATE announcements SET content_hash=NULL")
    conn.execute("DELETE FROM section_texts")
    conn.execute("DELETE FROM events")
    conn.commit()
    r = run_check(m, conn, cfg)
    assert [(t["change"], t["cmid"]) for t in r.text_changes] == [("links", 31)]
    assert "🔗 Links for the note <b>CLUSTER ANALYSIS | PART 2</b>" in format_report(r)
    assert not run_check(m, conn, cfg).has_changes


def test_text_changes_go_through_the_outbox(env):
    cfg, m, conn = env
    run_check(m, conn, cfg)
    mark_notified(conn, [r["id"] for r in pending(conn, m.base_url)])  # the baseline
    m.sections[0]["summary"] = "<p>New intro</p>"
    run_check(m, conn, cfg)  # silent: first look at section texts of this course
    m.sections[0]["summary"] = "<p>New intro</p><p>Test on Monday</p>"
    run_check(m, conn, cfg)
    rows = pending(conn, m.base_url)
    assert any(r["kind"] == "text_changes" for r in rows)
    rep = report_from(conn, m.base_url, cfg, rows)
    assert rep.has_changes and "Test on Monday" in format_report(rep)
    assert json.dumps(report_shape(rep))  # MCP shape serialises


def test_added_lines_ignores_whitespace_changes():
    assert added_lines("a  b\nc", "a b\nc\nd") == "d"


def test_migration_adds_text_tracking_to_an_old_db(tmp_path):
    conn = connect(tmp_path / "s.db")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(modules)")}
    assert "content_hash" in cols
    assert conn.execute("SELECT name FROM sqlite_master WHERE name='section_texts'").fetchone()
