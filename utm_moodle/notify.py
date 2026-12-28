"""Telegram setup, alerts and the text format of a check report."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import replace
from html import escape, unescape

from .scan import Report
from .telegram import Bot, _tg
from .timefmt import fmt_time

TG_LIMIT = 4000  # Telegram's hard limit is 4096 characters
_BOT_TOKEN = re.compile(r"(?<![\w-])(\d{5,}:[A-Za-z0-9_-]{30,})(?![\w-])")


def extract_bot_token(text: str | None) -> str | None:
    """Find a bot token in whatever was pasted, e.g. BotFather's whole message
    (which some terminals deliver with escape codes instead of newlines)."""
    m = _BOT_TOKEN.search(text or "")
    return m.group(1) if m else None


def fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def _link(text: str, url: str | None) -> str:
    return f'<a href="{escape(url, quote=True)}">{escape(text)}</a>' if url else escape(text)


NOTE_CHARS = 800  # text of a note or announcement shown in an alert


def _excerpt(text: str | None, limit: int = NOTE_CHARS) -> str:
    text = (text or "").strip()
    return escape(text if len(text) <= limit else text[: limit - 1].rstrip() + "…")


def _links(links: list[dict] | None) -> list[str]:
    return [f"🔗 {_link(x['text'][:80], x['url'])}" for x in links or []]


_TEXT_WHAT = {"note": "Note", "page": "Page", "book": "Book", "description": "Description",
              "section": "Section intro", "announcement": "Announcement"}


def _text_change(t: dict) -> str:
    what = _TEXT_WHAT.get(t.get("kind"), "Text")
    where = escape(t.get("section") or "")
    if t["change"] == "links":
        first = (t.get("text") or "").split("\n", 1)[0]
        head = f"🔗 Links for the note <b>{escape(first[:120])}</b> <i>({where})</i>"
        return "\n".join([head, *_links(t.get("links"))])
    if t["change"] == "new":
        head = f"📌 {what} <i>({_link(t.get('section') or '?', t.get('url'))})</i>"
        body = _excerpt(t.get("text"))
    else:
        title = t.get("name") if t.get("kind") != "section" else None
        name = f" {_link(title, t.get('url'))}" if title and t.get("kind") != "note" else ""
        head = f"✏️ {what} edited{name} <i>({where})</i>"
        if t.get("kind") in {"page", "book"} and not t.get("added"):
            body = "<i>content changed; open it on eLearning</i>"
        elif t.get("added"):
            body = "<i>added:</i> " + _excerpt(t["added"])
        else:
            body = "<i>now reads:</i> " + _excerpt(t.get("text"), 300)
    return "\n".join([head, body, *_links(t.get("links"))])


def format_report(rep: Report, *, interactive: bool = False) -> str:
    """HTML (Telegram subset) text for a report."""
    if rep.baseline:
        lines = ["<b>👀 UTM eLearning watcher is on</b>",
                 f"Watching {len(rep.courses)} courses, {rep.tracked_files} files already there:"]
        lines += [f"• {escape(name)}" for name in rep.courses.values()]
        lines.append("You will get a message here when something new appears.")
        if rep.due_soon:
            lines += ["", "<b>⏰ Due soon</b>"]
            lines += [f"• {_link(d['name'], d['url'])} — {fmt_time(d['timesort'], rel=True)}"
                      for d in rep.due_soon]
        # A delayed baseline can share the outbox with later discoveries.
        later = replace(rep, baseline=False, due_soon=[])
        if later.has_changes:
            lines += ["", format_report(later, interactive=interactive)]
        return "\n".join(lines)

    by_course: dict[int | None, list[str]] = defaultdict(list)
    for m in rep.new_modules:
        if m["modname"] == "assign":
            continue  # reported below with its due date
        if m["modname"] == "label":
            if m["description"] or m.get("links"):
                by_course[m["courseid"]].append("\n".join([
                    f"📌 Note ({escape(m['section'])}): {_excerpt(m['description'])}",
                    *_links(m.get("links"))]))
            continue
        extra = f", {m['nfiles']} file(s)" if m["nfiles"] > 1 else ""
        lines = [f"🆕 {_link(m['name'], m['url'])} <i>({escape(m['modname'])}, "
                 f"{escape(m['section'])}{extra})</i>"]
        if m.get("description"):
            lines.append(_excerpt(m["description"], 300))
        by_course[m["courseid"]].append("\n".join(lines + _links(m.get("links"))))
    for f in rep.new_files:
        by_course[f["courseid"]].append(
            f"🆕 {escape(f['filename'])} <i>in {_link(f['module'] or '?', f.get('url'))}</i>")
    for f in rep.updated_files:
        by_course[f["courseid"]].append(
            f"✏️ Updated: {escape(f['filename'])} <i>in "
            f"{_link(f['module'] or '?', f.get('url'))}</i>")
    for a in rep.announcements:
        by_course[a["courseid"]].append("\n".join([
            f"📢 <b>{escape(a['subject'] or '')}</b> — {escape(a['author'] or '')}",
            _excerpt(a["message"]), *_links(a.get("links"))]))
    for t in rep.text_changes:
        by_course[t["courseid"]].append(_text_change(t))
    for a in rep.new_assignments:
        by_course[a["courseid"]].append(
            f"📝 New assignment: <b>{escape(a['name'])}</b> — due {fmt_time(a['duedate'], rel=True)}")
    for a in rep.deadline_changes:
        by_course[a["courseid"]].append(
            f"📅 Deadline changed: {escape(a['name'])}: {fmt_time(a['old_duedate'])} → "
            f"<b>{fmt_time(a['duedate'], rel=True)}</b>")
    for d in rep.due_soon:
        note = f"\n   <i>{escape(d['note'])}</i>" if d.get("note") else ""
        by_course[d["courseid"]].append(
            f"⏰ {_link(d['name'], d['url'])} — <b>{fmt_time(d['timesort'], rel=True)}</b>{note}")

    total = sum(len(v) for v in by_course.values())
    lines = [f"<b>📚 UTM eLearning: {total} update(s)</b>"]
    lines += [f"⚠️ {n}" for n in rep.notices]  # already HTML
    for cid, items in by_course.items():
        lines += ["", f"<b>{escape(rep.courses.get(cid, 'Other'))}</b>", *items]
    if rep.pending_count:
        hint = "/files" if interactive else "<code>utm-moodle download --new</code> or ask Claude"
        lines += ["", f"<i>{rep.pending_count} file(s) waiting. Download with {hint}.</i>"]
    return "\n".join(lines)


def format_digest(items: list[dict], now: int | None = None) -> str | None:
    """Morning digest from app.upcoming() rows: overdue, today, tomorrow."""
    from .timefmt import days_from_now
    groups: dict[str, list[str]] = {"⚠️ Overdue": [], "📌 Today": [], "🗓 Tomorrow": []}
    for e in items:
        d = days_from_now(e["due"], now) if e["due"] else None
        key = ("⚠️ Overdue" if e["overdue"] else "📌 Today" if d == 0
               else "🗓 Tomorrow" if d == 1 else None)
        if key:
            late = f", {e['days_late']} day(s) late" if e["overdue"] else ""
            groups[key].append(f"• {_link(e['name'], e['url'])} — {escape(e['course'] or '')}, "
                               f"{fmt_time(e['due'], now)}{late}")
    if not any(groups.values()):
        return None
    lines = ["<b>☀️ UTM eLearning: today and tomorrow</b>"]
    for title, rows in groups.items():
        if rows:
            lines += ["", f"<b>{title}</b>", *rows]
    return "\n".join(lines)


def _chunks(text: str, limit: int = TG_LIMIT) -> list[str]:
    """Pack whole lines. Never split inside a Telegram HTML tag or entity."""
    if len(text) <= limit:
        return [text] if text else []
    out, cur, block = [], "", ""
    depth = 0
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        block += line
        # Only our own paired tags appear literally. Moodle text is escaped.
        depth += line.count("<") - 2 * line.count("</")
        if depth and i + 1 < len(lines):
            continue
        if cur and len(cur) + len(block) > limit:
            if cur.strip():
                out.append(cur.rstrip("\n"))
            cur = ""
        if depth or len(block) > limit:
            # An unusually long formatted line: keep the text, splitting it
            # before escaping so even a run of '&' produces valid HTML.
            for char in unescape(re.sub(r"<[^>]*>", "", block)):
                escaped = escape(char, quote=False)
                if len(cur) + len(escaped) > limit:
                    if cur.strip():
                        out.append(cur.rstrip("\n"))
                    cur = ""
                cur += escaped
        else:
            cur += block
        block = ""
    if cur.strip():
        out.append(cur.rstrip("\n"))
    return out


def send_telegram(bot_token: str, chat_id: str, html_text: str) -> None:
    bot = Bot(bot_token, chat_id)
    for part in _chunks(html_text):
        bot.message(part)


def bot_username(bot_token: str) -> str:
    """Check the token with Telegram (getMe) and return the bot's @username."""
    return Bot(bot_token, "").username()


def find_chat_id(bot_token: str) -> str | None:
    """Return the chat id of the most recent private message sent to the bot."""
    data = _tg(bot_token, "getUpdates", {"timeout": 0})
    for upd in reversed(data.get("result", [])):
        chat = (upd.get("message") or {}).get("chat") or {}
        if chat.get("type") == "private":
            return str(chat["id"])
    return None
