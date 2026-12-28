"""SQLite state: what has been seen, what is pending download, what was downloaded."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .client import unescape_text
from .config import data_dir

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    site TEXT NOT NULL, key TEXT NOT NULL, value TEXT,
    PRIMARY KEY (site, key)
);
CREATE TABLE IF NOT EXISTS courses (
    site TEXT NOT NULL, courseid INTEGER NOT NULL,
    shortname TEXT, fullname TEXT, last_seen INTEGER,
    PRIMARY KEY (site, courseid)
);
CREATE TABLE IF NOT EXISTS modules (
    site TEXT NOT NULL, cmid INTEGER NOT NULL, courseid INTEGER NOT NULL,
    section TEXT, name TEXT, modname TEXT, url TEXT, description TEXT,
    first_seen INTEGER,
    PRIMARY KEY (site, cmid)
);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site TEXT NOT NULL, courseid INTEGER NOT NULL, cmid INTEGER NOT NULL,
    filepath TEXT NOT NULL, filename TEXT NOT NULL,
    fileurl TEXT, filesize INTEGER, timemodified INTEGER, mimetype TEXT,
    first_seen INTEGER, last_changed INTEGER,
    pending TEXT,                 -- NULL, 'new' or 'updated' (waiting for download)
    downloaded_path TEXT, downloaded_timemodified INTEGER,
    UNIQUE (site, cmid, filepath, filename)
);
CREATE TABLE IF NOT EXISTS announcements (
    site TEXT NOT NULL, discussionid INTEGER NOT NULL, courseid INTEGER NOT NULL,
    forum TEXT, subject TEXT, author TEXT, message TEXT,
    created INTEGER, modified INTEGER, first_seen INTEGER,
    PRIMARY KEY (site, discussionid)
);
CREATE TABLE IF NOT EXISTS assignments (
    site TEXT NOT NULL, assignid INTEGER NOT NULL, courseid INTEGER NOT NULL,
    cmid INTEGER, name TEXT, duedate INTEGER, cutoffdate INTEGER,
    first_seen INTEGER, reminded_for INTEGER,
    PRIMARY KEY (site, assignid)
);
"""


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _add_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    """ALTER TABLE ADD COLUMN, skipped if it exists (so every step is idempotent).
    New columns are nullable or have defaults, so older code can still insert rows."""
    if column not in _columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _m1_decode_names(conn: sqlite3.Connection) -> None:
    """Rows saved before names were decoded on arrival may hold HTML entities."""
    cols = {"courses": ("shortname", "fullname"), "modules": ("section", "name"),
            "assignments": ("name",), "announcements": ("forum", "subject", "author")}
    for table, names in cols.items():
        for row in conn.execute(f"SELECT rowid, {', '.join(names)} FROM {table}").fetchall():
            new = [unescape_text(row[n]) for n in names]
            if new != [row[n] for n in names]:
                conn.execute(f"UPDATE {table} SET {', '.join(f'{n}=?' for n in names)} "
                             "WHERE rowid=?", (*new, row["rowid"]))


def _m2_muted(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS muted ("
        " site TEXT NOT NULL, kind TEXT NOT NULL, key INTEGER NOT NULL, cmid INTEGER,"
        " name TEXT, reason TEXT, created INTEGER,"
        " PRIMARY KEY (site, kind, key))"
    )
    _add_column(conn, "assignments", "teamsubmission", "INTEGER")


def _m3_events(conn: sqlite3.Connection) -> None:
    """Outbox of reportable findings. The scan inserts them; `check` sends the ones
    not yet notified and stamps them, so a scan from Claude doesn't consume alerts."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS events ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, site TEXT NOT NULL, kind TEXT NOT NULL,"
        " payload TEXT NOT NULL, created INTEGER NOT NULL, notified_at INTEGER)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS events_pending ON events(site, notified_at)")


def _m4_section_order(conn: sqlite3.Connection) -> None:
    """Moodle's section number and the module's place in it; filled by the next check."""
    _add_column(conn, "modules", "section_no", "INTEGER")
    _add_column(conn, "modules", "position", "INTEGER")


def _m5_text_tracking(conn: sqlite3.Connection) -> None:
    """Hashes to notice edited notes, descriptions, Pages and announcements, and the
    text at the top of each section. NULL hashes are filled silently by the next check."""
    _add_column(conn, "modules", "content_hash", "TEXT")
    _add_column(conn, "announcements", "content_hash", "TEXT")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS section_texts ("
        " site TEXT NOT NULL, courseid INTEGER NOT NULL, sectionid INTEGER NOT NULL,"
        " name TEXT, text TEXT, content_hash TEXT, first_seen INTEGER,"
        " PRIMARY KEY (site, courseid, sectionid))"
    )


# Ordered schema/data migrations. PRAGMA user_version records how many have run.
# Append new steps; never reorder or edit a released one.
MIGRATIONS = [
    _m1_decode_names,
    _m2_muted,
    _m3_events,
    _m4_section_order,
    _m5_text_tracking,
]


def migrate(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    for i, step in enumerate(MIGRATIONS[version:], start=version + 1):
        with conn:
            step(conn)
            conn.execute(f"PRAGMA user_version = {i}")


def connect(path: Path | None = None) -> sqlite3.Connection:
    if path is None:
        d = data_dir()
        d.mkdir(parents=True, exist_ok=True)
        path = d / "state.db"
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn


@contextmanager
def exclusive(name: str, *, wait: bool = True):
    """Serialize work across processes without a long SQLite write transaction.

    Yield whether we had to wait. The OS releases the lock even after a crash.
    Telegram commands are a Linux feature. Leave other platforms' CLI alone.
    """
    if os.name != "posix":
        yield False
        return
    import fcntl

    directory = data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"{name}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if not wait:
                raise
            fcntl.flock(lock, fcntl.LOCK_EX)
            waited = True
        else:
            waited = False
        yield waited


# Files in the order the lecturer arranged them (needs the modules join as "m").
FILE_ORDER = ("f.courseid, m.section_no IS NULL, m.section_no, m.position, m.section, "
              "m.name, f.filepath, f.filename")


def decoded(row: sqlite3.Row | dict, keys=("shortname", "fullname", "section", "module",
                                          "name", "subject", "author", "forum")) -> dict:
    """A row as a dict with its name fields HTML-decoded. Belt and braces for rows
    written by an older process (e.g. a long-running MCP server) before decoding."""
    d = dict(row)
    for k in keys:
        if isinstance(d.get(k), str):
            d[k] = unescape_text(d[k])
    return d


def get_meta(conn: sqlite3.Connection, site: str, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE site=? AND key=?", (site, key)).fetchone()
    return row["value"] if row else None


def set_meta(conn: sqlite3.Connection, site: str, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(site, key, value) VALUES (?,?,?) "
        "ON CONFLICT(site, key) DO UPDATE SET value=excluded.value",
        (site, key, value),
    )
