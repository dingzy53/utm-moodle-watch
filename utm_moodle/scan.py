"""Fetch everything visible to the user, diff it against the state DB, build a report."""

from __future__ import annotations

import hashlib
import html
import json
import re
import sqlite3
import time
import urllib.parse
from dataclasses import dataclass, field
from html.parser import HTMLParser

from .client import AuthError, MoodleClient, MoodleError
from .config import Config
from .mute import event_ref, load_muted, lookup
from .state import exclusive, get_meta, set_meta

PAUSE_BETWEEN_COURSES = 0.4  # be polite to the university server
DISCUSSIONS_PER_CHECK = 20   # newest announcements read per forum per check
KEEP_DAYS = 30               # reminder markers and sent events older than this are pruned
TEXT_KEEP = 4000             # characters of a note/description kept, to show what was edited
TEXT_PAYLOAD = 1500          # characters of it carried in an alert
MAX_LINKS = 8                # links carried per note or announcement
RESEND_DAYS = 7              # on upgrade, re-send links of notes first seen this recently
_BLOCK_TAGS = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}


class _Text(HTMLParser):
    """Plain text of Moodle HTML, plus the links in it (<a href>, embedded <iframe>)."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._atext: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)
        if self._href is not None:
            self._atext.append(data)

    def handle_starttag(self, tag, attrs) -> None:
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")
        a = dict(attrs)
        if tag == "a" and a.get("href"):
            self._href, self._atext = a["href"], []
        elif tag == "iframe" and a.get("src"):
            self.links.append(("embedded", a["src"]))

    def handle_endtag(self, tag) -> None:
        if tag == "a" and self._href is not None:
            self.links.append((" ".join("".join(self._atext).split()), self._href))
            self._href = None


def strip_html(text: str | None, limit: int | None = None) -> str:
    if not text:
        return ""
    p = _Text()
    p.feed(text)
    out = html.unescape("".join(p.parts))
    out = re.sub(r"[ \t\xa0]+", " ", out)
    out = re.sub(r"\n\s*\n+", "\n\n", out).strip()
    if limit and len(out) > limit:
        out = out[: limit - 1].rstrip() + "…"
    return out


def html_links(text: str | None) -> list[dict]:
    """http(s) links in Moodle HTML as [{"text", "url"}], deduplicated. Links to this
    site's web-service file endpoint become the browser one (it needs a login, not a
    token); anything that carries a token is dropped."""
    if not text:
        return []
    p = _Text()
    p.feed(text)
    p.close()
    out: list[dict] = []
    seen: set[str] = set()
    for label, url in p.links:
        url = url.strip()
        if not url.lower().startswith(("http://", "https://")) or "token=" in url.lower():
            continue
        url = url.replace("/webservice/pluginfile.php/", "/pluginfile.php/")
        if url in seen:
            continue
        seen.add(url)
        if label == "embedded" or not label:  # say where it leads
            host = urllib.parse.urlsplit(url).hostname or ""
            label = f"{label or 'link'} ({host.removeprefix('www.')})" if host else url
        out.append({"text": label, "url": url})
        if len(out) >= MAX_LINKS:
            break
    return out


def _digest(*parts) -> str:
    return hashlib.sha1(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def added_lines(old: str | None, new: str | None, limit: int = 800) -> str:
    """Lines of `new` that weren't in `old`: what an edit added, roughly."""
    before = {" ".join(line.split()) for line in (old or "").splitlines()}
    lines = [line for line in (new or "").splitlines()
             if line.strip() and " ".join(line.split()) not in before]
    return _cut("\n".join(lines), limit)


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


@dataclass
class Report:
    site: str
    baseline: bool = False
    courses: dict[int, str] = field(default_factory=dict)  # courseid -> display name
    new_modules: list[dict] = field(default_factory=list)
    new_files: list[dict] = field(default_factory=list)
    updated_files: list[dict] = field(default_factory=list)
    announcements: list[dict] = field(default_factory=list)
    new_assignments: list[dict] = field(default_factory=list)
    deadline_changes: list[dict] = field(default_factory=list)
    due_soon: list[dict] = field(default_factory=list)
    # Text: an edited note/description/Page, a section's intro text, an edited
    # announcement, or (once, on upgrade) links of a recent note sent without them.
    text_changes: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)  # e.g. "new semester?"
    pending_count: int = 0
    tracked_files: int = 0

    @property
    def has_changes(self) -> bool:
        return any(
            (self.new_modules, self.new_files, self.updated_files, self.announcements,
             self.new_assignments, self.deadline_changes, self.due_soon, self.text_changes,
             self.notices)
        )


def english_name(fullname: str | None, shortname: str | None = None) -> str:
    """UTM full names look like "SECJ2013-01 STRUKTUR DATA (DATA
    STRUCTURES)": the code again, the Malay name, then the English one in brackets.
    Return just the English name, or the name minus the code if there are no brackets."""
    full = (fullname or "").strip()
    short = (shortname or "").strip()
    if short and full.upper().startswith(short.upper()):
        full = full[len(short):].lstrip(" -–—:|").strip()
    if full.endswith(")"):
        depth = 0
        for i in range(len(full) - 1, -1, -1):  # find the bracket matching the last ")"
            depth += {")": 1, "(": -1}.get(full[i], 0)
            if depth == 0:
                inner = full[i + 1:-1].strip()
                if inner and i > 0:  # a name that is only "(...)" keeps its brackets
                    return inner
                break
    return full or short


def course_label(c: dict, nicknames: dict[str, str] | None = None) -> str:
    """'SECJ2013-01 — DATA STRUCTURES', or a nickname from [course_names]."""
    nick = _nickname(c, nicknames)
    if nick:
        return nick
    short = (c.get("shortname") or "").strip()
    name = english_name(c.get("fullname"), short)
    return f"{short} — {name}" if short and name and short != name else (name or short)


def course_short(c: dict, nicknames: dict[str, str] | None = None) -> str:
    """For narrow columns: the nickname if set, otherwise the course code."""
    return _nickname(c, nicknames) or c.get("shortname") or english_name(c.get("fullname"))


def _nickname(c: dict, nicknames: dict[str, str] | None) -> str | None:
    if not nicknames:
        return None
    cid = c.get("id", c.get("courseid"))
    return nicknames.get(str(cid)) or nicknames.get(c.get("shortname") or "")


def run_check(client: MoodleClient, conn: sqlite3.Connection, cfg: Config,
              now: int | None = None) -> Report:
    now = int(now or time.time())
    site = client.base_url
    rep = Report(site=site)
    with exclusive("moodle"), conn:  # a crash halfway leaves the previous state intact
        rep.baseline = get_meta(conn, site, "baselined") is None
        info = client.site_info()
        available = {f.get("name") for f in info.get("functions", [])}

        def has(fn: str) -> bool:
            return not available or fn in available

        courses = client.courses(info["userid"])
        courses = [c for c in courses if c.get("visible", 1)]
        ids = [c["id"] for c in courses]
        _semester_check(conn, rep, site, info.get("sitename") or "", ids)
        for c in courses:
            rep.courses[c["id"]] = course_label(c, cfg.course_names)
            conn.execute(
                "INSERT INTO courses(site, courseid, shortname, fullname, last_seen) "
                "VALUES (?,?,?,?,?) ON CONFLICT(site, courseid) DO UPDATE SET "
                "shortname=excluded.shortname, fullname=excluded.fullname, "
                "last_seen=excluded.last_seen",
                (site, c["id"], c.get("shortname"), c.get("fullname"), now),
            )

        new_cmids: set[int] = set()
        for i, c in enumerate(courses):
            if i:
                time.sleep(PAUSE_BETWEEN_COURSES)
            try:
                sections = client.course_contents(c["id"])
            except AuthError:
                raise
            except MoodleError as exc:
                rep.errors.append(f"{rep.courses[c['id']]}: {exc}")
                continue
            quiet_sections = rep.baseline or conn.execute(
                "SELECT 1 FROM section_texts WHERE site=? AND courseid=? LIMIT 1",
                (site, c["id"])).fetchone() is None  # first look at this course
            for sec_i, sec in enumerate(sections):
                sec_no = sec.get("section", sec_i)
                _section_text(conn, rep, site, c["id"], sec, sec_no, now, quiet_sections)
                for pos, mod in enumerate(sec.get("modules", [])):
                    if mod.get("uservisible") is False:
                        continue
                    _module(conn, rep, site, c["id"], sec.get("name") or "General",
                            mod, now, new_cmids, sec_no, pos)

        if ids and has("mod_assign_get_assignments"):
            try:
                for ac in client.assignments(ids):
                    for a in ac.get("assignments", []):
                        _assignment(conn, rep, site, ac["id"], a, now, new_cmids)
            except AuthError:
                raise
            except MoodleError as exc:
                rep.errors.append(f"assignments: {exc}")

        if ids and has("mod_forum_get_forums_by_courses"):
            try:
                for forum in client.forums(ids):
                    if forum.get("type") != "news":
                        continue
                    batch = client.forum_discussions(forum["id"], perpage=DISCUSSIONS_PER_CHECK)
                    before = len(rep.announcements)
                    for d in batch:
                        _announcement(conn, rep, site, forum, d, now)
                    if (not rep.baseline and len(batch) == DISCUSSIONS_PER_CHECK
                            and len(rep.announcements) - before == DISCUSSIONS_PER_CHECK):
                        rep.errors.append(
                            f"announcements: all {DISCUSSIONS_PER_CHECK} most recent posts in "
                            f"{forum.get('name')!r} are new; older new ones may be missed")
            except AuthError:
                raise
            except MoodleError as exc:
                rep.errors.append(f"announcements: {exc}")

        if has("core_calendar_get_action_events_by_timesort"):
            try:
                horizon = now + cfg.due_soon_hours * 3600
                muted = load_muted(conn, site)
                for ev in client.action_events(now, horizon):
                    if not lookup(muted, *event_ref(ev)):  # muted: no reminder
                        _due_soon(conn, rep, site, ev)
            except AuthError:
                raise
            except MoodleError as exc:
                rep.errors.append(f"calendar: {exc}")

        _record_events(conn, rep, site, now)
        _prune(conn, site, now)
        if rep.baseline:
            set_meta(conn, site, "baselined", str(now))
        set_meta(conn, site, "last_check", str(now))
        rep.pending_count = conn.execute(
            "SELECT COUNT(*) FROM files WHERE site=? AND pending IS NOT NULL", (site,)
        ).fetchone()[0]
        rep.tracked_files = conn.execute(
            "SELECT COUNT(*) FROM files WHERE site=?", (site,)
        ).fetchone()[0]
    return rep


# Report lists that become outbox events, by kind.
EVENT_KINDS = ("new_modules", "new_files", "updated_files", "announcements",
               "new_assignments", "deadline_changes", "due_soon", "text_changes", "notices")


def _record_events(conn, rep: Report, site: str, now: int) -> None:
    rows = [(kind, item) for kind in EVENT_KINDS for item in getattr(rep, kind)]
    if rep.baseline:
        rows.append(("baseline", {}))
    conn.executemany(
        "INSERT INTO events(site, kind, payload, created) VALUES (?,?,?,?)",
        [(site, kind, json.dumps(item), now) for kind, item in rows],
    )


def _prune(conn, site: str, now: int) -> None:
    """Stop `reminded:<event>` markers and sent outbox events piling up forever."""
    old = now - KEEP_DAYS * 86400
    conn.execute("DELETE FROM meta WHERE site=? AND key LIKE 'reminded:%' "
                 "AND CAST(value AS INTEGER) < ?", (site, old))
    conn.execute("DELETE FROM events WHERE site=? AND notified_at IS NOT NULL "
                 "AND notified_at < ?", (site, old))


def _semester_check(conn, rep: Report, site: str, sitename: str, ids: list[int]) -> None:
    """A renamed site or a completely different course list usually means the
    semester rolled over and base_url should change."""
    old_name = get_meta(conn, site, "sitename")
    old_ids = set(filter(None, (get_meta(conn, site, "course_ids") or "").split(",")))
    new_ids = {str(i) for i in ids}
    if not rep.baseline and ((old_name and old_name != sitename)
                             or (old_ids and new_ids and not old_ids & new_ids)):
        rep.notices.append(
            "New semester? The site name or your course list changed completely. If the "
            "semester URL changed, run <code>utm-moodle setup --moodle-only</code>.")
    set_meta(conn, site, "sitename", sitename)
    set_meta(conn, site, "course_ids", ",".join(sorted(new_ids)))


def _module(conn, rep: Report, site: str, courseid: int, section: str, mod: dict,
            now: int, new_cmids: set[int], section_no: int | None = None,
            position: int | None = None) -> None:
    cmid, modname = mod["id"], mod.get("modname")
    old = conn.execute(
        "SELECT description, content_hash, first_seen FROM modules WHERE site=? AND cmid=?",
        (site, cmid)).fetchone()
    desc = strip_html(mod.get("description"), TEXT_KEEP)
    contents = mod.get("contents") or []
    links = html_links(mod.get("description"))
    if modname == "url":  # the external address itself (often a Google Drive link)
        links = [{"text": "open link", "url": c["fileurl"]} for c in contents
                 if c.get("type") == "url" and str(c.get("fileurl", "")).startswith("http")
                 ][:1] + links
    files = [f for f in contents if f.get("type") == "file"]
    page_html = []
    if modname in {"page", "book"}:  # their "files" are the page HTML itself
        page_html = [f for f in files if f.get("filename", "").lower().endswith((".html", ".htm"))]
        files = [f for f in files if f not in page_html]
    page_tm = max((int(f.get("timemodified") or 0) for f in page_html), default=0)
    digest = _digest(" ".join(desc.split()), [x["url"] for x in links], page_tm)
    conn.execute(
        "INSERT INTO modules(site, cmid, courseid, section, name, modname, url, description, "
        "first_seen, section_no, position, content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(site, cmid) DO UPDATE SET "
        "courseid=excluded.courseid, section=excluded.section, name=excluded.name, "
        "modname=excluded.modname, url=excluded.url, description=excluded.description, "
        "section_no=excluded.section_no, position=excluded.position, "
        "content_hash=excluded.content_hash",
        (site, cmid, courseid, section, mod.get("name"), modname,
         mod.get("url"), desc, now, section_no, position, digest),
    )
    base = {"courseid": courseid, "cmid": cmid, "name": mod.get("name"), "modname": modname,
            "section": section, "url": mod.get("url")}
    if old is None and not rep.baseline:
        new_cmids.add(cmid)
        rep.new_modules.append({**base, "description": _cut(desc, TEXT_PAYLOAD),
                                "links": links, "nfiles": len(files)})
    elif old is not None and not rep.baseline and old["content_hash"] is None:
        # First check since text tracking was added: just record the text. A recent
        # note was alerted without its links, though, so send those once.
        if (modname == "label" and links
                and (old["first_seen"] or 0) >= now - RESEND_DAYS * 86400):
            rep.text_changes.append({**base, "change": "links", "kind": "note",
                                     "text": _cut(desc, 300), "links": links})
    elif old is not None and not rep.baseline and old["content_hash"] != digest:
        added = added_lines(old["description"], desc)
        if desc or page_tm:  # a note emptied out isn't worth an alert
            rep.text_changes.append({
                **base, "change": "edited", "kind": _text_kind(modname),
                "text": _cut(desc, TEXT_PAYLOAD), "added": added, "links": links})
    for f in files:
        _file(conn, rep, site, courseid, cmid, mod.get("name"), f, now, new_cmids)


def _text_kind(modname: str | None) -> str:
    return {"label": "note", "page": "page", "book": "book"}.get(modname or "", "description")


def _section_text(conn, rep: Report, site: str, courseid: int, sec: dict, sec_no: int,
                  now: int, quiet: bool) -> None:
    """The paragraph a lecturer writes at the top of a section (its summary)."""
    key = sec.get("id", -1 - int(sec_no or 0))
    raw = sec.get("summary") or ""
    text = strip_html(raw, TEXT_KEEP)
    links = html_links(raw)
    digest = _digest(" ".join(text.split()), [x["url"] for x in links])
    old = conn.execute("SELECT text, content_hash FROM section_texts WHERE site=? AND "
                       "courseid=? AND sectionid=?", (site, courseid, key)).fetchone()
    name = sec.get("name") or "General"
    conn.execute(
        "INSERT INTO section_texts(site, courseid, sectionid, name, text, content_hash, "
        "first_seen) VALUES (?,?,?,?,?,?,?) ON CONFLICT(site, courseid, sectionid) DO UPDATE "
        "SET name=excluded.name, text=excluded.text, content_hash=excluded.content_hash",
        (site, courseid, key, name, text, digest, now))
    if quiet or not text or (old is not None and old["content_hash"] == digest):
        return
    rep.text_changes.append({
        "courseid": courseid, "cmid": None, "name": name, "modname": None, "section": name,
        "url": f"{site}/course/view.php?id={courseid}#section-{sec_no}",
        "change": "edited" if old is not None and old["text"] else "new", "kind": "section",
        "text": _cut(text, TEXT_PAYLOAD),
        "added": added_lines(old["text"], text) if old is not None else "", "links": links})


def _file(conn, rep: Report, site: str, courseid: int, cmid: int, module: str | None,
          f: dict, now: int, new_cmids: set[int]) -> None:
    url = _module_url(conn, site, cmid)
    filepath, filename = f.get("filepath") or "/", f.get("filename") or "file"
    tm, size = int(f.get("timemodified") or 0), int(f.get("filesize") or 0)
    row = conn.execute(
        "SELECT id, timemodified, filesize, pending FROM files "
        "WHERE site=? AND cmid=? AND filepath=? AND filename=?",
        (site, cmid, filepath, filename),
    ).fetchone()
    if row is None:
        pending = None if rep.baseline else "new"
        cur = conn.execute(
            "INSERT INTO files(site, courseid, cmid, filepath, filename, fileurl, filesize, "
            "timemodified, mimetype, first_seen, last_changed, pending) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (site, courseid, cmid, filepath, filename, f.get("fileurl"), size, tm,
             f.get("mimetype"), now, now, pending),
        )
        if pending and cmid not in new_cmids:
            rep.new_files.append({"id": cur.lastrowid, "courseid": courseid, "url": url,
                                  "module": module, "filename": filename, "size": size})
        return
    changed = tm != row["timemodified"] or size != row["filesize"]
    conn.execute(
        "UPDATE files SET fileurl=?, filesize=?, timemodified=?, mimetype=?, courseid=?, "
        "last_changed=CASE WHEN ? THEN ? ELSE last_changed END, "
        "pending=CASE WHEN ? THEN COALESCE(pending, 'updated') ELSE pending END WHERE id=?",
        (f.get("fileurl"), size, tm, f.get("mimetype"), courseid,
         changed, now, changed and not rep.baseline, row["id"]),
    )
    if changed and not rep.baseline:
        rep.updated_files.append({"id": row["id"], "courseid": courseid, "url": url,
                                  "module": module, "filename": filename, "size": size})


def _module_url(conn, site: str, cmid: int) -> str | None:
    """The activity page a file belongs to (files' own URLs need the token)."""
    row = conn.execute("SELECT url FROM modules WHERE site=? AND cmid=?", (site, cmid)).fetchone()
    if row and row["url"]:
        return row["url"]
    return f"{site}/mod/assign/view.php?id={cmid}" if cmid else None


def _assignment(conn, rep: Report, site: str, courseid: int, a: dict, now: int,
                new_cmids: set[int]) -> None:
    row = conn.execute(
        "SELECT duedate FROM assignments WHERE site=? AND assignid=?", (site, a["id"])
    ).fetchone()
    due = int(a.get("duedate") or 0)
    conn.execute(
        "INSERT INTO assignments(site, assignid, courseid, cmid, name, duedate, cutoffdate, "
        "first_seen, teamsubmission) VALUES (?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(site, assignid) DO UPDATE SET name=excluded.name, "
        "duedate=excluded.duedate, cutoffdate=excluded.cutoffdate, "
        "teamsubmission=excluded.teamsubmission",
        (site, a["id"], courseid, a.get("cmid"), a.get("name"), due,
         int(a.get("cutoffdate") or 0), now, int(bool(a.get("teamsubmission")))),
    )
    info = {"courseid": courseid, "cmid": a.get("cmid"), "assignid": a["id"],
            "name": a.get("name"), "duedate": due}
    if rep.baseline:
        pass
    elif row is None:
        rep.new_assignments.append(info)
    elif due and row["duedate"] != due:
        rep.deadline_changes.append({**info, "old_duedate": row["duedate"]})
    # Brief/spec PDFs attached to the assignment description.
    for f in a.get("introattachments") or []:
        _file(conn, rep, site, courseid, a.get("cmid") or 0, a.get("name"),
              {**f, "type": "file"}, now, new_cmids)


def _announcement(conn, rep: Report, site: str, forum: dict, d: dict, now: int) -> None:
    did = d.get("discussion") or d.get("id")
    message = strip_html(d.get("message"), TEXT_KEEP)
    links = html_links(d.get("message"))
    subject = d.get("subject") or d.get("name")
    digest = _digest(subject, " ".join(message.split()), [x["url"] for x in links])
    old = conn.execute(
        "SELECT message, content_hash FROM announcements WHERE site=? AND discussionid=?",
        (site, did)).fetchone()
    item = {
        "courseid": forum["course"], "forum": forum.get("name"),
        "subject": subject, "author": d.get("userfullname"),
        "message": message, "links": links,
        "created": int(d.get("created") or d.get("timemodified") or 0),
        "discussionid": did,
    }
    if old is not None:
        conn.execute("UPDATE announcements SET subject=?, message=?, content_hash=? "
                     "WHERE site=? AND discussionid=?", (subject, message, digest, site, did))
        if old["content_hash"] is not None and old["content_hash"] != digest:  # edited
            rep.text_changes.append({
                "courseid": forum["course"], "cmid": None, "name": subject, "modname": None,
                "section": forum.get("name"), "url": d.get("url") or (
                    f"{site}/mod/forum/discuss.php?d={did}"),
                "change": "edited", "kind": "announcement",
                "text": _cut(message, TEXT_PAYLOAD),
                "added": added_lines(old["message"], message), "links": links})
        return
    conn.execute(
        "INSERT INTO announcements(site, discussionid, courseid, forum, subject, author, "
        "message, created, modified, first_seen, content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (site, did, item["courseid"], item["forum"], item["subject"], item["author"],
         item["message"], item["created"], int(d.get("timemodified") or 0), now, digest),
    )
    if not rep.baseline:
        rep.announcements.append(item)


def _due_soon(conn, rep: Report, site: str, ev: dict) -> None:
    key, ts = f"reminded:{ev['id']}", int(ev.get("timesort") or 0)
    if get_meta(conn, site, key) == str(ts):
        return
    set_meta(conn, site, key, str(ts))
    course = ev.get("course") or {}
    rep.due_soon.append({
        "courseid": course.get("id"), "name": ev.get("name"), "timesort": ts,
        "url": ev.get("url"), "modulename": ev.get("modulename"),
        "note": group_note(conn, site, ev),
    })


def group_note(conn, site: str, ev: dict) -> str | None:
    """For a "group" assignment Moodle takes individually: say so, since a
    groupmate's submission won't clear it."""
    kind, key, cmid = event_ref(ev)
    if kind != "assign":
        return None
    row = conn.execute("SELECT name, teamsubmission FROM assignments WHERE site=? AND "
                       "(assignid=? OR cmid=?)", (site, key or -1, cmid or -1)).fetchone()
    if row and row["teamsubmission"] == 0 and "group" in (row["name"] or "").lower():
        return "individual submission in Moodle; mute it if a groupmate submits"
    return None
