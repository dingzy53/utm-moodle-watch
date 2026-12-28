"""Download course files into  <root>/<course>/<section>/[<module>/]<file>.

Rules:
- the token only ever goes to this site's pluginfile endpoint (see client._safe_file_url)
- every path component is sanitized and the final path must stay inside the root
- the size must match what Moodle lists, or nothing is saved
- an existing file is never overwritten; a changed upstream file is saved as
  "name (updated YYYY-MM-DD).ext"
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import BinaryIO

from .client import AuthError, MoodleClient, MoodleError
from .config import Config
from .state import FILE_ORDER, decoded, exclusive

# Characters each OS can't have in a file name. "legacy" is the Windows-safe set
# every version before 0.2 used on all systems (folders like "01a _ Learning ...").
_BAD = {
    "win32": re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]'),
    "darwin": re.compile(r"[\x00-\x1f\x7f/:]"),
    "linux": re.compile(r"[\x00-\x1f\x7f/]"),
}
_BAD["legacy"] = _BAD["win32"]


class _TooLarge(MoodleError):
    """The actual stream exceeded the configured cap, regardless of metadata."""


def _native() -> str:
    return sys.platform if sys.platform in ("win32", "darwin") else "linux"


def safe_name(part: str | None, fallback: str = "_", style: str | None = None) -> str:
    """A path component that is valid on this OS (or on `style`: win32, darwin,
    linux, legacy). " | " reads better as " - " everywhere except legacy."""
    style = style or _native()
    s = (part or "").strip()
    if style != "legacy":
        s = re.sub(r"\s*\|\s*", " - ", s)
    s = _BAD[style].sub("_", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    if s in {"", ".", ".."}:
        s = fallback
    if len(s.encode()) > 150:  # keep the extension when truncating
        stem, ext = os.path.splitext(s)
        ext = ext if len(ext) <= 10 else ""
        while len((stem + ext).encode()) > 150:
            stem = stem[:-1]
        s = stem.rstrip(" .") + ext
    return s


@dataclass
class DownloadResult:
    saved: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    too_big: list[dict] = field(default_factory=list)
    failed: list[dict] = field(default_factory=list)

    def summary(self) -> str:
        return (f"saved {len(self.saved)} · skipped {len(self.skipped)} · "
                f"too big {len(self.too_big)} · failed {len(self.failed)}")

    def folders(self, root: Path) -> list[str]:
        """The course folders that received files, e.g. ['~/UTM/SECD2523-01']."""
        out = []
        for s in self.saved:
            try:
                top = Path(s["path"]).relative_to(root.resolve()).parts[0]
            except (ValueError, IndexError):
                continue
            out.append(str(root / top))
        return list(dict.fromkeys(out))


def select_files(conn: sqlite3.Connection, site: str, *, new: bool = False,
                 course: str | None = None, ids: list[int] | None = None,
                 everything: bool = False) -> list[dict]:
    sql = (
        "SELECT f.*, c.shortname, c.fullname, m.section, m.section_no, m.name AS module, "
        "m.modname "
        "FROM files f LEFT JOIN courses c ON c.site=f.site AND c.courseid=f.courseid "
        "LEFT JOIN modules m ON m.site=f.site AND m.cmid=f.cmid WHERE f.site=?"
    )
    args: list = [site]
    if ids:
        sql += f" AND f.id IN ({','.join('?' * len(ids))})"
        args += ids
    if new:
        sql += " AND f.pending IS NOT NULL"
    if course:
        sql += (" AND (CAST(f.courseid AS TEXT)=? OR c.shortname LIKE ? OR c.fullname LIKE ?)")
        args += [course, f"%{course}%", f"%{course}%"]
    if not (ids or new or course or everything):
        return []
    return [decoded(r) for r in conn.execute(sql + " ORDER BY " + FILE_ORDER, args)]


def dismiss_files(conn: sqlite3.Connection, rows: list[dict]) -> int:
    """Mark waiting (new/updated) files as handled without downloading them.
    Local only: Moodle is not contacted. A later change to a file marks it again."""
    ids = [r["id"] for r in rows if r.get("pending")]
    with conn:
        conn.executemany("UPDATE files SET pending=NULL WHERE id=?", [(i,) for i in ids])
    return len(ids)


def _dir_for(cfg: Config, row: dict, style: str, numbered: bool) -> Path:
    course = cfg.course_folders.get(str(row["courseid"])) or row["shortname"] or str(row["courseid"])
    section = row["section"] or "General"
    if numbered and row.get("section_no") is not None:
        section = f"{row['section_no']:02d} {section}"
    parts = [safe_name(course, style=style), safe_name(section, style=style)]
    # folders and assignments get their own sub-folder; a single resource sits in the section
    if row["modname"] in {"folder", "assign"} or row["modname"] is None:
        parts.append(safe_name(row["module"] or f"item-{row['cmid']}", style=style))
    parts += [safe_name(p, style=style) for p in (row["filepath"] or "/").split("/") if p.strip()]
    return cfg.download_path.joinpath(*parts)


def target_dir(cfg: Config, row: dict) -> Path:
    """Where a file goes. Until `utm-moodle tidy` has moved a folder created under
    the old (legacy) naming rules, keep using it, so a course is never split."""
    new = _dir_for(cfg, row, _native(), cfg.number_sections)
    old = _dir_for(cfg, row, "legacy", cfg.number_sections)
    return old if old != new and old.exists() and not new.exists() else new


@dataclass
class Move:
    id: int
    src: Path
    dest: Path


def plan_tidy(conn: sqlite3.Connection, cfg: Config) -> list[Move]:
    """Downloaded files sitting in a folder this tool made under older naming rules
    (or the other number_sections setting) that now has a different name. Files
    the user moved elsewhere are left alone."""
    moves = []
    for row in select_files(conn, cfg.base_url, everything=True):
        prev = row["downloaded_path"]
        if not prev or not Path(prev).exists():
            continue
        src = Path(prev).resolve()
        new = _dir_for(cfg, row, _native(), cfg.number_sections).resolve()
        olds = {_dir_for(cfg, row, style, numbered).resolve()
                for style in ("legacy", _native()) for numbered in (False, True)}
        if src.parent != new and src.parent in olds:
            moves.append(Move(row["id"], src, new / src.name))
    return moves


def tidy(conn: sqlite3.Connection, cfg: Config, moves: list[Move]) -> tuple[list[Move], list[str]]:
    """Carry out plan_tidy's moves. Never overwrites: a move whose destination
    exists is skipped and reported. Each move and its DB update commit together,
    then emptied old folders are removed."""
    root = cfg.download_path
    done, problems = [], []
    for mv in moves:
        try:
            dest = _confined(root, mv.dest)
            _confined(root, mv.src)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.link(mv.src, dest)  # fails if dest exists: never clobbers
        except FileExistsError:
            problems.append(f"{mv.dest} already exists; left {mv.src} where it is")
            continue
        except (OSError, MoodleError) as exc:
            problems.append(f"{mv.src}: {exc}")
            continue
        with conn:
            conn.execute("UPDATE files SET downloaded_path=? WHERE id=?", (str(dest), mv.id))
        mv.src.unlink()
        done.append(mv)
    root_r = root.resolve()
    for d in sorted({p for mv in done for p in mv.src.parents if root_r in p.parents},
                    key=lambda p: len(p.parts), reverse=True):
        try:
            d.rmdir()  # only succeeds when empty
        except OSError:
            pass
    return done, problems


def _confined(root: Path, path: Path) -> Path:
    root_r, path_r = root.resolve(), path.resolve()
    if path_r != root_r and root_r not in path_r.parents:
        raise MoodleError(f"refusing to write outside download root: {path}")
    return path_r


def _free_name(path: Path, updated: bool) -> Path:
    if not path.exists():
        return path
    stem, ext = os.path.splitext(path.name)
    tag = f" (updated {time.strftime('%Y-%m-%d')})" if updated else " (2)"
    cand = path.with_name(f"{stem}{tag}{ext}")
    n = 2
    while cand.exists():
        cand = path.with_name(f"{stem}{tag[:-1]} {n}){ext}")
        n += 1
    return cand


def matched_courses(rows: list[dict]) -> list[str]:
    """Distinct course codes among the selected files, in order."""
    return list(dict.fromkeys(r["shortname"] or str(r["courseid"]) for r in rows))


def download_files(client: MoodleClient, conn: sqlite3.Connection, cfg: Config,
                   rows: list[dict], max_mb: int | None = None,
                   progress: Callable[[int, int, int, int, dict], None] | None = None,
                   *, on_file: Callable[[BinaryIO], None] | None = None,
                   ) -> DownloadResult:
    """Download one file at a time, with a polite pause (never in parallel).
    `progress(i, n, bytes_done, bytes_total, row)` is called before each file.
    `on_file` receives verified Moodle bytes, never an existing local file."""
    res = DownloadResult()
    limit = (max_mb if max_mb is not None else cfg.max_file_mb) * 1024 * 1024
    root = cfg.download_path
    root.mkdir(parents=True, exist_ok=True)
    total, done = sum(r["filesize"] or 0 for r in rows), 0
    for i, row in enumerate(rows, 1):
        if progress:
            progress(i, len(rows), done, total, row)
        done += row["filesize"] or 0
        info = {"id": row["id"], "course": row["shortname"], "filename": row["filename"],
                "size": row["filesize"]}
        if limit and (row["filesize"] or 0) > limit:
            res.too_big.append(info)
            continue
        try:
            with exclusive("moodle"):
                _download_one(client, conn, cfg, row, limit, info, res, on_file)
        except AuthError:
            raise
        except _TooLarge:
            res.too_big.append(info)
        except (MoodleError, OSError, HTTPException) as exc:
            error = str(exc) if isinstance(exc, MoodleError) else "file transfer or local save failed"
            res.failed.append({**info, "error": error})
    return res


def _download_one(client, conn, cfg, row, limit, info, res, on_file):
    # A queued button must not consume a newer version discovered by a scan.
    current = conn.execute("SELECT * FROM files WHERE id=? AND site=?",
                           (row["id"], cfg.base_url)).fetchone()
    if not current or any(current[k] != row[k] for k in ("timemodified", "filesize", "courseid")):
        raise MoodleError("the file changed since it was listed")
    row = {**row, **current}
    root = cfg.download_path
    prev = current["downloaded_path"]
    existing = (prev and row["downloaded_timemodified"] == row["timemodified"]
                and not row["pending"] and Path(prev).is_file())
    if existing:
        if on_file:
            # The local copy could contain private annotations or be a symlink.
            # Use a fresh copy for the chat without touching the user's file.
            _confined(root, Path(prev))
            with _fetch(client, row, root, None, limit) as file:
                on_file(file)
            time.sleep(0.2)
        res.skipped.append({**info, "path": prev})
        return
    dest_dir = _confined(root, target_dir(cfg, row))
    dest = _confined(root, dest_dir / safe_name(row["filename"], "file"))
    dest = _free_name(dest, updated=bool(prev) or row["pending"] == "updated")
    with _fetch(client, row, root, dest, limit) as file:
        with conn:
            conn.execute(
                "UPDATE files SET pending=NULL, downloaded_path=?, downloaded_timemodified=? "
                "WHERE id=?", (str(dest), row["timemodified"], row["id"]),
            )
        res.saved.append({**info, "path": str(dest)})
        if on_file:
            on_file(file)
    time.sleep(0.2)


@contextmanager
def _fetch(client: MoodleClient, row: dict, root: Path, dest: Path | None,
           limit: int) -> Iterator[BinaryIO]:
    """Stage in the destination directory. Link atomically, then share the open
    descriptor. An existing path is never opened for reading or writing."""
    directory = dest.parent if dest else root
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".part-")
    try:
        with os.fdopen(fd, "w+b") as file:
            _stream(client, row, file, limit)
            file.seek(0)
            if dest:
                os.chmod(tmp, 0o644)  # same mode as a normal course file
                try:
                    os.link(tmp, dest)
                except FileExistsError:
                    raise MoodleError(f"{dest} already exists") from None
            if os.name == "posix":
                os.unlink(tmp)  # don't leave a .part file during a long Telegram send
                tmp = None
            yield file
    finally:
        if tmp is not None:
            Path(tmp).unlink(missing_ok=True)


def _stream(client: MoodleClient, row: dict, file: BinaryIO, limit: int) -> None:
    resp, ctype = client.open_file(row["fileurl"])
    filename = row["filename"].lower()
    total = 0
    with resp:
        chunk = resp.read(64 * 1024)
        if ((chunk.lstrip().startswith(b"{") and re.search(rb'"errorcode"\s*:\s*"invalidtoken"', chunk))
                or ("text/html" in ctype.lower() and not filename.endswith((".html", ".htm")))
                or (chunk.lstrip().startswith((b'{"error"', b'{"exception"', b'{"errorcode"'))
                    and not filename.endswith(".json"))):
            raise AuthError("Moodle returned an error page instead of the file "
                            "(token expired?). Re-run `utm-moodle setup`.")
        while chunk:
            total += len(chunk)
            if limit and total > limit:
                raise _TooLarge("file is larger than the size cap")
            file.write(chunk)
            chunk = resp.read(1024 * 1024)
    expected = row["filesize"]
    if expected and total != expected:
        raise MoodleError(f"download incomplete: got {total} of {expected} bytes")
