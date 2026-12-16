"""JSON shapes shared by the MCP tools and the CLI's --json output, so both
describe the same thing the same way: ISO-8601 dates with the timezone,
due_in_days, and Moodle-written text in moodle_text fields."""

from __future__ import annotations

from pathlib import Path

from .download import DownloadResult, matched_courses
from .scan import Report, course_label
from .timefmt import days_from_now, iso


def days(ts: int | None) -> int | None:
    """Calendar days from today: negative means in the past."""
    return days_from_now(ts) if ts else None


def deadline(e: dict) -> dict:
    return {**e, "due": iso(e["due"]), "due_in_days": days(e["due"])}


def assignment(a: dict) -> dict:
    return {**a, "due": iso(a["due"]), "due_in_days": days(a["due"]), "cutoff": iso(a["cutoff"])}


def file_row(f: dict) -> dict:
    return {"id": f["id"], "course": f["shortname"], "section": f["section"],
            "module": f["module"], "filename": f["filename"], "size": f["filesize"],
            "pending": f["pending"], "downloaded_to": f["downloaded_path"]}


def summary_row(s: dict, nicknames: dict[str, str] | None = None) -> dict:
    return {"course": course_label({**s, "id": s["courseid"]}, nicknames),
            "section": s["section"], "files": s["files"], "bytes": s["size"],
            "new": s["new"], "updated": s["updated"], "downloaded": s["downloaded"]}


def page(rows: list[dict], limit: int, offset: int = 0) -> dict:
    part = rows[offset: offset + limit]
    out = {"total": len(rows), "returned": len(part), "items": part,
           "truncated": offset + len(part) < len(rows)}
    if out["truncated"]:
        out["hint"] = (f"{len(rows) - offset - len(part)} more: call again with "
                       f"offset={offset + len(part)}, or narrow it with find_files.")
    return out


def report(rep: Report) -> dict:
    """The findings of one or more checks."""
    course = rep.courses.get

    def tag(items: list[dict], keys: tuple[str, ...]) -> list[dict]:
        return [{k: i.get(k) for k in keys} | {"course": course(i.get("courseid"))}
                for i in items]

    return {
        "first_run_baseline": rep.baseline,
        "new_activities": tag([m for m in rep.new_modules if m["modname"] != "assign"],
                              ("name", "modname", "section", "url", "description", "links")),
        "new_files": tag(rep.new_files, ("id", "module", "filename", "size")),
        "updated_files": tag(rep.updated_files, ("id", "module", "filename", "size")),
        "announcements": [
            {"course": course(a["courseid"]), "subject": a["subject"], "author": a["author"],
             "created": iso(a["created"]), "moodle_text": a["message"],
             "links": a.get("links") or []}
            for a in rep.announcements],
        "text_changes": [
            {"course": course(t["courseid"]), "change": t["change"], "kind": t["kind"],
             "name": t.get("name"), "section": t.get("section"), "url": t.get("url"),
             "moodle_text": t.get("text"), "added": t.get("added"),
             "links": t.get("links") or []} for t in rep.text_changes],
        "new_assignments": [
            {"course": course(a["courseid"]), "name": a["name"], "due": iso(a["duedate"]),
             "due_in_days": days(a["duedate"])} for a in rep.new_assignments],
        "deadline_changes": [
            {"course": course(d["courseid"]), "name": d["name"], "duedate": iso(d["duedate"]),
             "old_duedate": iso(d["old_duedate"]), "due_in_days": days(d["duedate"])}
            for d in rep.deadline_changes],
        "due_soon": [
            {"course": course(d["courseid"]), "name": d["name"], "due": iso(d["timesort"]),
             "due_in_days": days(d["timesort"]), "url": d["url"]} for d in rep.due_soon],
        "notices": rep.notices,
    }


def download(res: DownloadResult, rows: list[dict], root: Path, verbose: bool = False) -> dict:
    out = {"summary": res.summary(), "courses": matched_courses(rows),
           "folders": res.folders(root), "saved": len(res.saved),
           "already_had": len(res.skipped), "skipped_too_big": res.too_big,
           "failed": res.failed}
    if verbose:
        out["saved_paths"] = [s["path"] for s in res.saved]
    return out
