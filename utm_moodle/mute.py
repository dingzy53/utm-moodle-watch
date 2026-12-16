"""Local mute list: items handled elsewhere, e.g. a group assignment a groupmate submits.

This is state on this computer only. Muting changes nothing on Moodle.

An item is identified as (kind, key) = (Moodle module name, instance id), e.g.
("assign", 7) for assignment id 7. Calendar events carry the same pair in their
`modulename` and `instance` fields, so a mute set from `assignments` also hides the
item in `deadlines` and in the due-soon reminder. The course-module id (cmid) is
stored too, as a fallback for events whose instance is missing (it is in their URL).
"""

from __future__ import annotations

import re
import sqlite3
import time

_CMID_IN_URL = re.compile(r"/mod/(\w+)/view\.php\?id=(\d+)")


class MuteError(Exception):
    """No match, or more than one: the message lists the candidates."""


def event_ref(ev: dict) -> tuple[str | None, int | None, int | None]:
    """(kind, key, cmid) for a calendar action event."""
    kind, key, cmid = ev.get("modulename"), ev.get("instance"), None
    m = _CMID_IN_URL.search(ev.get("url") or "")
    if m:
        kind = kind or m.group(1)
        cmid = int(m.group(2))
    return kind, (int(key) if key else None), cmid


def load_muted(conn: sqlite3.Connection, site: str) -> dict:
    """{(kind, key): row, ("cmid", cmid): row} for quick lookups."""
    out: dict = {}
    for r in conn.execute("SELECT * FROM muted WHERE site=?", (site,)):
        row = dict(r)
        out[(row["kind"], row["key"])] = row
        if row["cmid"]:
            out[("cmid", row["cmid"])] = row
    return out


def lookup(muted: dict, kind: str | None, key: int | None, cmid: int | None = None) -> dict | None:
    return muted.get((kind, key)) or (muted.get(("cmid", cmid)) if cmid else None)


def candidates(conn: sqlite3.Connection, site: str, events: list[dict] | None = None) -> list[dict]:
    """Everything that can be muted: assignments known locally, plus other calendar
    items (quizzes, etc.) if `events` (raw action events) are given."""
    out = [
        {"kind": "assign", "key": r["assignid"], "cmid": r["cmid"], "name": r["name"],
         "course": r["shortname"]}
        for r in conn.execute(
            "SELECT a.assignid, a.cmid, a.name, c.shortname FROM assignments a "
            "LEFT JOIN courses c ON c.site=a.site AND c.courseid=a.courseid "
            "WHERE a.site=? ORDER BY a.duedate", (site,))
    ]
    seen = {(c["kind"], c["key"]) for c in out}
    for ev in events or []:
        kind, key, cmid = event_ref(ev)
        if kind and key and (kind, key) not in seen:
            seen.add((kind, key))
            out.append({"kind": kind, "key": key, "cmid": cmid, "name": ev.get("name"),
                        "course": (ev.get("course") or {}).get("shortname")})
    return out


def ref(c: dict) -> str:
    return f"{c['kind']}:{c['key']}"


def resolve(cands: list[dict], query: str) -> dict:
    """Match by 'kind:id', a bare assignment id, or a unique name substring."""
    q = query.strip()
    m = re.fullmatch(r"(?:(\w+):)?(\d+)", q)
    if m:
        kind, key = m.group(1) or "assign", int(m.group(2))
        hits = [c for c in cands if c["kind"] == kind and c["key"] == key]
    else:
        hits = [c for c in cands if q.lower() in (c["name"] or "").lower()]
        exact = [c for c in hits if (c["name"] or "").lower() == q.lower()]
        hits = exact if len(exact) == 1 else hits
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise MuteError(f"Nothing matches {query!r}.")
    lines = "\n".join(f"  {ref(c):<14} {c['course'] or '':<12} {c['name']}" for c in hits)
    raise MuteError(f"{query!r} matches {len(hits)} items; use the id:\n{lines}")


def find(client, conn: sqlite3.Connection, site: str, query: str) -> dict:
    """Resolve against local assignments first; only if nothing matches, also ask
    Moodle's calendar (read-only) for other item types such as quizzes."""
    try:
        return resolve(candidates(conn, site), query)
    except MuteError as exc:
        if not str(exc).startswith("Nothing matches"):
            raise
    now = int(time.time())
    events = client.action_events(now - 60 * 86400, now + 180 * 86400)
    return resolve(candidates(conn, site, events), query)


def mute(conn: sqlite3.Connection, site: str, item: dict, reason: str | None) -> None:
    with conn:
        conn.execute(
            "INSERT INTO muted(site, kind, key, cmid, name, reason, created) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(site, kind, key) DO UPDATE SET "
            "reason=excluded.reason, name=excluded.name, cmid=excluded.cmid",
            (site, item["kind"], item["key"], item.get("cmid"), item.get("name"), reason,
             int(time.time())),
        )


def unmute(conn: sqlite3.Connection, site: str, query: str) -> dict:
    rows = [dict(r) for r in conn.execute("SELECT * FROM muted WHERE site=?", (site,))]
    item = resolve(rows, query)
    with conn:
        conn.execute("DELETE FROM muted WHERE site=? AND kind=? AND key=?",
                     (site, item["kind"], item["key"]))
    return item


def list_muted(conn: sqlite3.Connection, site: str) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT kind, key, cmid, name, reason, created FROM muted WHERE site=? "
        "ORDER BY created", (site,))]
