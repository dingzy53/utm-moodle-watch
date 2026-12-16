"""Shared helpers used by both the CLI and the MCP server."""

from __future__ import annotations

import sqlite3
import time

from .client import AuthError, MoodleClient, MoodleError
from .config import Config, load_config, load_token
from .mute import event_ref, lookup
from .scan import course_label, course_short
from .state import FILE_ORDER, connect, decoded, get_meta


def open_all() -> tuple[Config, MoodleClient, sqlite3.Connection]:
    cfg = load_config()
    return cfg, MoodleClient(cfg.base_url, load_token()), connect()


def list_files(conn: sqlite3.Connection, site: str, *, pending_only: bool = False,
               course: str | None = None, section: str | None = None,
               search: str | None = None, ftype: str | None = None,
               not_downloaded: bool = False) -> list[dict]:
    """Tracked files in Moodle's order. `section` and `search` are case-insensitive
    substrings (search covers file, activity and section names); `ftype` is an
    extension such as "pdf"."""
    sql = (
        "SELECT f.id, f.courseid, c.shortname, c.fullname, m.section, m.section_no, "
        "m.name AS module, m.modname, f.filepath, "
        "f.filename, f.filesize, f.timemodified, f.pending, f.downloaded_path "
        "FROM files f LEFT JOIN courses c ON c.site=f.site AND c.courseid=f.courseid "
        "LEFT JOIN modules m ON m.site=f.site AND m.cmid=f.cmid WHERE f.site=?"
    )
    args: list = [site]
    if pending_only:
        sql += " AND f.pending IS NOT NULL"
    if course:
        sql += " AND (CAST(f.courseid AS TEXT)=? OR c.shortname LIKE ? OR c.fullname LIKE ?)"
        args += [course, f"%{course}%", f"%{course}%"]
    if not_downloaded:
        sql += " AND f.downloaded_path IS NULL"
    sql += " ORDER BY " + FILE_ORDER
    rows = [decoded(r) for r in conn.execute(sql, args)]
    if section:
        rows = [r for r in rows if section.lower() in (r["section"] or "").lower()]
    if search:
        q = search.lower()
        rows = [r for r in rows if any(q in (r[k] or "").lower()
                                       for k in ("filename", "module", "section"))]
    if ftype:
        ext = "." + ftype.lower().lstrip(".")
        rows = [r for r in rows if r["filename"].lower().endswith(ext)]
    return rows


def summarize_files(files: list[dict]) -> list[dict]:
    """One row per course and section, in Moodle's order: counts and total size."""
    out: dict[tuple, dict] = {}
    for f in files:
        key = (f["courseid"], f.get("section_no"), f["section"])
        s = out.setdefault(key, {
            "courseid": f["courseid"], "shortname": f["shortname"], "fullname": f["fullname"],
            "section": f["section"] or "General", "files": 0, "size": 0,
            "new": 0, "updated": 0, "downloaded": 0})
        s["files"] += 1
        s["size"] += f["filesize"] or 0
        s["new"] += f["pending"] == "new"
        s["updated"] += f["pending"] == "updated"
        s["downloaded"] += bool(f["downloaded_path"])
    return list(out.values())


def list_announcements(conn: sqlite3.Connection, site: str, course: str | None = None,
                       limit: int = 10) -> list[dict]:
    sql = (
        "SELECT a.discussionid, a.courseid, c.shortname, a.forum, a.subject, a.author, "
        "a.message, a.created FROM announcements a LEFT JOIN courses c "
        "ON c.site=a.site AND c.courseid=a.courseid WHERE a.site=?"
    )
    args: list = [site]
    if course:
        sql += " AND (CAST(a.courseid AS TEXT)=? OR c.shortname LIKE ? OR c.fullname LIKE ?)"
        args += [course, f"%{course}%", f"%{course}%"]
    sql += " ORDER BY a.created DESC LIMIT ?"
    args.append(limit)
    return [decoded(r) for r in conn.execute(sql, args)]


def last_check(conn: sqlite3.Connection, site: str) -> int | None:
    v = get_meta(conn, site, "last_check")
    return int(v) if v else None


PAUSE_BETWEEN_CALLS = 0.2  # be polite to the university server
MAX_EVENT_PAGES = 5        # 5 x 50 calendar items is far more than a semester holds


def _late(due: int | None, now: int) -> int | None:
    """Whole days past the due date, or None if not overdue."""
    return (now - due) // 86400 if due and due < now else None


def upcoming(client: MoodleClient, days: int, overdue_days: int = 30,
             nicknames: dict[str, str] | None = None,
             muted: dict | None = None) -> list[dict]:
    """Items that still need action, due from `overdue_days` ago to `days` ahead.

    Moodle drops an assignment from this list once it is submitted, so anything
    with a due date in the past is overdue and unsubmitted. `can_still_submit`
    is False once the cut-off date has passed. `muted` is the reason if the user
    muted the item (see mute.py); callers decide whether to hide it."""
    now = int(time.time())
    events: list[dict] = []
    after = None
    for _ in range(MAX_EVENT_PAGES):
        page = client.action_events(now - max(overdue_days, 0) * 86400, now + days * 86400,
                                    limit=50, after_event_id=after)
        events += page
        if len(page) < 50:
            break
        after = page[-1]["id"]
    out = []
    for ev in events:
        course = ev.get("course") or {}
        due = ev.get("timesort")
        action = ev.get("action") or {}
        kind, key, cmid = event_ref(ev)
        m = lookup(muted or {}, kind, key, cmid)
        out.append({
            "ref": f"{kind}:{key}" if kind and key else None,
            "name": ev.get("name"), "due": due,
            "type": ev.get("modulename"),
            "course": course_short(course, nicknames) if course else None,
            "course_name": course_label(course, nicknames) if course else None,
            "url": ev.get("url"),
            "overdue": bool(due and due < now),
            "days_late": _late(due, now),
            "can_still_submit": action.get("actionable"),
            "muted": (m["reason"] or "muted") if m else None,
        })
    return out


# What a student needs to know, and nothing else: grades and feedback are not read.
_STATES = {
    "submitted": "submitted",
    "draft": "draft saved, NOT submitted",
    "reopened": "reopened, needs a new submission",
    "new": "not submitted",
}


def submission_state(status: dict) -> tuple[bool | None, str]:
    """(submitted?, short label) from a mod_assign_get_submission_status response.

    submitted is None when there is nothing to submit online (e.g. an in-class
    presentation), so such items are never flagged overdue."""
    last = status.get("lastattempt") or {}
    # Group assignments report the submission under "teamsubmission".
    sub = last.get("teamsubmission") or last.get("submission") or {}
    state = sub.get("status") or "new"
    if state == "new" and last.get("submissionsenabled") is False:
        return None, "no online submission"
    return state == "submitted", _STATES.get(state, state)


def _course_matches(c: dict, query: str) -> bool:
    q = query.lower()
    return (str(c["id"]) == query or q in (c.get("shortname") or "").lower()
            or q in (c.get("fullname") or "").lower())


def assignment_status(client: MoodleClient, course: str | None = None,
                      days_back: int | None = 30,
                      nicknames: dict[str, str] | None = None,
                      muted: dict | None = None, include_muted: bool = True,
                      group_hint: bool = False) -> list[dict]:
    """Assignments due from `days_back` days ago onward (None: all), or with no due
    date, each with whether the user has submitted it. One Moodle request per
    assignment; muted ones are skipped entirely unless include_muted."""
    now = int(time.time())
    info = client.site_info()
    courses = [c for c in client.courses(info["userid"]) if c.get("visible", 1)]
    if course:
        courses = [c for c in courses if _course_matches(c, course)]
    if not courses:
        return []
    names = {c["id"]: course_short(c, nicknames) for c in courses}
    labels = {c["id"]: course_label(c, nicknames) for c in courses}
    out = []
    for ac in client.assignments(list(names)):
        for a in ac.get("assignments", []):
            due = int(a.get("duedate") or 0)
            if due and days_back is not None and due < now - days_back * 86400:
                continue
            m = lookup(muted or {}, "assign", a["id"], a.get("cmid"))
            if m and not include_muted:
                continue
            if out:
                time.sleep(PAUSE_BETWEEN_CALLS)
            try:
                submitted, state = submission_state(client.submission_status(a["id"]))
            except AuthError:
                raise
            except MoodleError as exc:
                submitted, state = None, f"unknown ({exc})"
            cutoff = int(a.get("cutoffdate") or 0) or None
            overdue = bool(due and due < now and submitted is False)
            team = bool(a.get("teamsubmission"))
            hint = None
            if group_hint and not team and "group" in (a.get("name") or "").lower():
                hint = ("individual submission in Moodle; if a groupmate submitted, "
                        f"mute it: utm-moodle mute assign:{a['id']}")
            out.append({
                "ref": f"assign:{a['id']}",
                "course": names.get(ac["id"]), "course_name": labels.get(ac["id"]),
                "name": a.get("name"), "due": due or None,
                "cutoff": cutoff,
                "submitted": submitted, "status": state,
                "submission_mode": "group" if team else "individual",
                "overdue": overdue,
                "days_late": _late(due, now) if overdue else None,
                "closed": bool(cutoff and cutoff < now),
                "muted": (m["reason"] or "muted") if m else None,
                "hint": hint,
                "url": f"{client.base_url}/mod/assign/view.php?id={a['cmid']}" if a.get("cmid") else None,
            })
    out.sort(key=lambda x: (x["due"] is None, x["due"] or 0))
    return out


def _plugin_enabled(a: dict, plugin: str) -> bool:
    return any(c.get("plugin") == plugin and c.get("subtype") == "assignsubmission"
               and c.get("name") == "enabled" and str(c.get("value")) == "1"
               for c in a.get("configs") or [])


def assignment_detail(client: MoodleClient, assignid: int,
                      nicknames: dict[str, str] | None = None) -> dict | None:
    """Why an assignment shows as (not) submitted: submission mode, the user's
    group, status, cut-off. Uses the same two read-only calls as assignment_status
    and returns no grades or feedback."""
    now = int(time.time())
    info = client.site_info()
    courses = {c["id"]: c for c in client.courses(info["userid"]) if c.get("visible", 1)}
    for ac in client.assignments(list(courses)):
        for a in ac.get("assignments", []):
            if a["id"] != assignid:
                continue
            status = client.submission_status(assignid)
            last = status.get("lastattempt") or {}
            submitted, state = submission_state(status)
            team = bool(a.get("teamsubmission"))
            due, cutoff = int(a.get("duedate") or 0) or None, int(a.get("cutoffdate") or 0) or None
            if team:
                why = ("Group submission: one upload counts for the whole group"
                       + (", but every member must press submit."
                          if a.get("requireallteammemberssubmit") else "."))
            else:
                why = ("Individual submission: each student submits their own. A groupmate's "
                       "upload does not count for you, even if the name says \"group\".")
            return {
                "ref": f"assign:{assignid}", "name": a.get("name"),
                "course": course_label(courses.get(ac["id"], {"id": ac["id"]}), nicknames),
                "due": due, "cutoff": cutoff, "closed": bool(cutoff and cutoff < now),
                "submitted": submitted, "status": state,
                "submission_mode": "group" if team else "individual",
                "explanation": why,
                "in_a_group": bool(last.get("submissiongroup")) if team else None,
                "group_members_still_to_submit": len(
                    last.get("submissiongroupmemberswhoneedtosubmit") or []) if team else None,
                "online_submission": last.get("submissionsenabled", True),
                "accepts_files": _plugin_enabled(a, "file"),
                "accepts_online_text": _plugin_enabled(a, "onlinetext"),
                "url": f"{client.base_url}/mod/assign/view.php?id={a['cmid']}"
                if a.get("cmid") else None,
            }
    return None
