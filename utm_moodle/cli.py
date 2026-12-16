"""utm-moodle: read-only watcher for the UTM eLearning (Moodle) site."""

from __future__ import annotations

import argparse
import getpass
import html
import json
import re
import shutil
import sys
import time
import urllib.error

from . import app, doctor, events, shapes
from . import mute as mute_mod
from . import schedule as sched
from .client import AuthError, MoodleClient, MoodleError, request_token
from .config import (
    Config,
    NotConfigured,
    load_config,
    normalize_site_url,
    save_config,
    save_token,
)
from .download import (
    dismiss_files,
    download_files,
    matched_courses,
    plan_tidy,
    select_files,
    tidy,
)
from .mute import load_muted
from .notify import (
    bot_username,
    extract_bot_token,
    find_chat_id,
    fmt_size,
    format_digest,
    format_report,
    send_telegram,
)
from .scan import course_label, run_check
from .state import connect, get_meta, set_meta
from .timefmt import fmt_time


def plain(html_text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", html_text))


def emit_json(obj) -> None:
    """--json output: the same shapes as the MCP tools (see shapes.py)."""
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


# ---------------------------------------------------------------- setup
def _drop_pending_input() -> None:
    """Discard typed-ahead input, e.g. the remaining lines of a multi-line paste."""
    try:
        import termios
        termios.tcflush(sys.stdin, termios.TCIFLUSH)
    except (ImportError, OSError, ValueError, AttributeError):
        pass


def cmd_setup(args) -> int:
    try:
        cfg = load_config()
    except NotConfigured:
        cfg = Config()
    print("This stores a Moodle *token* (not your password) in ~/.config/utm-moodle/.\n"
          "Run this in your own terminal, not through Claude.\n")
    if not args.telegram_only:
        print("Site URL: open eLearning in your browser, choose this semester, and copy the\n"
              "address (any page of it is fine), e.g. https://elearning.utm.my/26271/my/")
        base = normalize_site_url(input(f"Site URL [{cfg.base_url}]: ")) or cfg.base_url
        print(f"  using {base}")
        user = input("Username (matric no.): ").strip()
        pw = getpass.getpass("Password (used once, not stored): ")
        try:
            token = request_token(base, user, pw)
        except AuthError as exc:
            print(f"Login failed: {exc}")
            return 1
        finally:
            del pw
        info = MoodleClient(base, token).site_info()
        print(f"✓ Logged in as {info.get('fullname')} on “{info.get('sitename')}”")
        save_token(token)
        cfg.base_url = base
        root = input(f"Download folder [{cfg.download_root}]: ").strip()
        cfg.download_root = root or cfg.download_root
        save_config(cfg)
    if not args.moodle_only:
        if input("Set up Telegram notifications now? [Y/n] ").strip().lower() not in {"", "y", "yes"}:
            save_config(cfg)
            return 0
        print("\n1. In Telegram, open @BotFather, send /newbot, and follow the prompts.\n"
              "2. Copy the bot token it gives you (looks like 123456:ABC-...).")
        bot = None
        while not bot:
            raw = getpass.getpass("Bot token (hidden; pasting BotFather's whole message is OK): ")
            bot = extract_bot_token(raw)
            del raw
            if not bot:
                print("   No bot token found in that (expected digits:letters...). Try again.")
        _drop_pending_input()  # the rest of a multi-line paste must not answer later prompts
        try:
            print(f"✓ Token works: bot @{bot_username(bot)}")
            input("3. Open that bot in Telegram, press Start / send it any message,\n"
                  "   then press Enter here… ")
            chat = None
            for _ in range(3):
                chat = find_chat_id(bot)
                if chat:
                    break
                input("   No message found yet. Send the bot a message, then press Enter… ")
            if not chat:
                print("Could not find your chat id. Re-run `utm-moodle setup --telegram-only`.")
                return 1
            send_telegram(bot, chat, "✅ UTM eLearning watcher connected. Alerts will arrive here.")
        except RuntimeError as exc:
            print(f"Telegram problem: {exc}\nRe-run `utm-moodle setup --telegram-only`.")
            return 1
        print("✓ Test message sent.")
        cfg.telegram_bot_token, cfg.telegram_chat_id = bot, chat
        save_config(cfg)
    print("\nDone. Next:\n"
          "  utm-moodle check                # first run: records what exists, sends one message\n"
          "  utm-moodle schedule --install   # check automatically (every 3 h, 08:00-23:00)")
    return 0


# ---------------------------------------------------------------- check
def _notify(cfg: Config, conn, site: str, text: str) -> bool:
    """Send one message. On failure the caller leaves its state pending, so the
    next run retries (report events stay unnotified, alert flags stay unset)."""
    try:
        send_telegram(cfg.telegram_bot_token, cfg.telegram_chat_id, text)
        return True
    except RuntimeError as exc:
        print(f"Telegram send failed, will retry next run: {exc}", file=sys.stderr)
        return False


def _flush_outbox(cfg: Config, conn, site: str) -> bool:
    """Send a text outbox left by versions before the events table, once."""
    pending = get_meta(conn, site, "outbox")
    if not pending:
        return True
    try:
        send_telegram(cfg.telegram_bot_token, cfg.telegram_chat_id,
                      "<i>(delayed from an earlier check)</i>\n" + pending)
    except RuntimeError as exc:
        print(f"Telegram still failing: {exc}", file=sys.stderr)
        return False
    with conn:
        conn.execute("DELETE FROM meta WHERE site=? AND key='outbox'", (site,))
    return True


NETWORK_ALERT_AFTER = 3  # consecutive failed runs before Telegram hears about it
_ALERTS = {
    "auth": "⚠️ UTM eLearning watcher: the Moodle token no longer works. Run "
            "<code>utm-moodle setup --moodle-only</code> (also needed when the semester "
            "site URL changes).",
    "moodle": "⚠️ UTM eLearning watcher: checks are failing: {err}\nIf the semester "
              "changed, run <code>utm-moodle setup --moodle-only</code>.",
    "network": "⚠️ UTM eLearning watcher: the last {n} checks could not reach the site "
               "({err}). Checks continue; you'll hear when it recovers.",
}


def _alert_once(cfg: Config, conn, site: str, kind: str, notify: bool, **fmt) -> None:
    """One Telegram alert per failure kind until checks work again."""
    if not notify or get_meta(conn, site, f"alerted:{kind}") is not None:
        return
    text = _ALERTS[kind].format(**{k: html.escape(str(v)) for k, v in fmt.items()})
    if _notify(cfg, conn, site, text):
        with conn:
            set_meta(conn, site, f"alerted:{kind}", str(int(time.time())))


def _recovered(cfg: Config, conn, site: str, notify: bool) -> None:
    with conn:
        alerted = [r["key"] for r in conn.execute(
            "SELECT key FROM meta WHERE site=? AND (key LIKE 'alerted:%' OR key='auth_alerted')",
            (site,))]
        conn.execute("DELETE FROM meta WHERE site=? AND (key LIKE 'alerted:%' "
                     "OR key IN ('auth_alerted', 'net_failures'))", (site,))
    if alerted and notify:
        _notify(cfg, conn, site, "✅ UTM eLearning watcher: checks are working again.")


def _maybe_digest(cfg: Config, client, conn, site: str, now: float | None = None) -> bool:
    """Once a day, at the first check from digest_hour on: today's and tomorrow's
    deadlines and overdue items, muted ones left out."""
    lt = time.localtime(now or time.time())
    today = time.strftime("%Y-%m-%d", lt)
    if lt.tm_hour < cfg.digest_hour or get_meta(conn, site, "digest_date") == today:
        return True
    items = [e for e in app.upcoming(client, 2, cfg.overdue_days, cfg.course_names,
                                     muted=load_muted(conn, site)) if not e["muted"]]
    text = format_digest(items)
    if text and not _notify(cfg, conn, site, text):
        return False
    with conn:
        set_meta(conn, site, "digest_date", today)
    return True


def cmd_check(args) -> int:
    cfg, client, conn = app.open_all()
    site = client.base_url
    notify = cfg.telegram_enabled and not args.no_notify
    sent_ok = _flush_outbox(cfg, conn, site) if notify else True
    try:
        rep = run_check(client, conn, cfg)
    except AuthError as exc:
        print(f"Authentication problem: {exc}", file=sys.stderr)
        if get_meta(conn, site, "auth_alerted") is None:  # set by older versions
            _alert_once(cfg, conn, site, "auth", notify)
        if args.json:
            emit_json({"ok": False, "error": "auth", "message": str(exc)})
        return 2
    except MoodleError as exc:  # e.g. a redirect: usually a new semester URL
        print(f"Moodle error: {exc}", file=sys.stderr)
        _alert_once(cfg, conn, site, "moodle", notify, err=exc)
        if args.json:
            emit_json({"ok": False, "error": "moodle", "message": str(exc)})
        return 1
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        n = int(get_meta(conn, site, "net_failures") or 0) + 1
        with conn:
            set_meta(conn, site, "net_failures", str(n))
        print(f"Network problem ({n} in a row), will retry next run: {exc}", file=sys.stderr)
        if n >= NETWORK_ALERT_AFTER:
            _alert_once(cfg, conn, site, "network", notify, n=n,
                        err=getattr(exc, "reason", None) or exc)
        if args.json:
            emit_json({"ok": False, "error": "network", "message": str(exc), "in_a_row": n})
        return 1
    _recovered(cfg, conn, site, notify)
    for err in rep.errors:
        print(f"warning: {err}", file=sys.stderr)
    # Send everything not yet notified, including findings from scans started
    # elsewhere (Claude's whats_new) and from runs whose Telegram send failed.
    rows = events.pending(conn, site)
    out = events.report_from(conn, site, cfg, rows)
    if cfg.digest_hour is not None:
        out.due_soon = []  # the morning digest covers deadlines instead
    if out.baseline or out.has_changes:
        text = format_report(out)
        if not args.json:
            print(plain(text))
        if notify:
            ok = _notify(cfg, conn, site, text)
            sent_ok = ok and sent_ok
        else:  # printed is delivered, unless --no-notify defers it to Telegram
            ok = not args.no_notify
        if ok:
            events.mark_notified(conn, [r["id"] for r in rows])
    else:
        events.mark_notified(conn, [r["id"] for r in rows])  # e.g. expired reminders
        if not args.quiet and not args.json:
            print(f"No changes across {len(rep.courses)} courses. "
                  f"{rep.pending_count} file(s) pending.")
    if notify and cfg.digest_hour is not None:
        sent_ok = _maybe_digest(cfg, client, conn, site) and sent_ok
    if args.json:
        emit_json({"ok": True, "courses": len(rep.courses), "pending_files": rep.pending_count,
                   "telegram_backlog": not sent_ok, "warnings": rep.errors,
                   **shapes.report(out)})
    return 0 if sent_ok else 4


# --------------------------------------------------------------- status
def cmd_status(args) -> int:
    cfg, client, conn = app.open_all()
    info = client.site_info()
    files = app.list_files(conn, cfg.base_url)
    courses = client.courses(info["userid"])
    lc = app.last_check(conn, cfg.base_url)
    if args.json:
        out = {"site": cfg.base_url, "sitename": info.get("sitename"),
               "moodle": info.get("release"), "last_check": shapes.iso(lc),
               "telegram": cfg.telegram_enabled, "download_root": str(cfg.download_path),
               "files": {"tracked": len(files), "pending": sum(1 for f in files if f["pending"]),
                         "downloaded": sum(1 for f in files if f["downloaded_path"])},
               "courses": [{"id": c["id"], "code": c.get("shortname"),
                            "label": course_label(c, cfg.course_names)} for c in courses]}
        if not args.brief:
            out["user"] = {"name": info.get("fullname"), "id": info.get("userid")}
        emit_json(out)
        return 0
    print(f"Site:      {info.get('sitename')}  ({cfg.base_url})")
    if not args.brief:
        print(f"User:      {info.get('fullname')}  (id {info.get('userid')})")
    print(f"Moodle:    {info.get('release')}")
    print(f"Last check: {fmt_time(lc, rel=True) if lc else 'never'}")
    print(f"Telegram:  {'on' if cfg.telegram_enabled else 'off'}")
    print(f"Downloads: {cfg.download_path}")
    print(f"Files:     {len(files)} tracked, "
          f"{sum(1 for f in files if f['pending'])} pending, "
          f"{sum(1 for f in files if f['downloaded_path'])} downloaded")
    for c in courses:
        print(f"  [{c['id']}] {course_label(c, cfg.course_names)}")
    return 0


def _print_files(files: list[dict], nicknames: dict[str, str]) -> None:
    """Every file, grouped by course and section. Names are never cut off: the
    part that tells two files apart is often at the end."""
    cur = None
    for f in files:
        if (f["courseid"], f["section"]) != cur:
            if cur is None or f["courseid"] != cur[0]:
                print(f"\n{course_label({**f, 'id': f['courseid']}, nicknames)}")
            cur = (f["courseid"], f["section"])
            print(f"  {f['section'] or 'General'}")
        flag = {"new": "NEW", "updated": "UPD"}.get(f["pending"] or "", "   ")
        got = "✓" if f["downloaded_path"] else " "
        sub = (f["filepath"] or "/").strip("/")
        where = " / ".join(x for x in (f["module"], sub) if x)
        print(f"    {f['id']:>5} {flag} {got} {where} / {f['filename']}  "
              f"({fmt_size(f['filesize'] or 0)})")


def _print_summary(files: list[dict], nicknames: dict[str, str]) -> None:
    cur = None
    for s in app.summarize_files(files):
        if s["courseid"] != cur:
            cur = s["courseid"]
            print(f"\n{course_label({**s, 'id': cur}, nicknames)}")
        flags = ", ".join(f"{s[k]} {label}" for k, label in
                          (("new", "NEW"), ("updated", "UPD"), ("downloaded", "downloaded"))
                          if s[k])
        n = f"{s['files']} file" + ("s" if s["files"] != 1 else " ")
        print(f"  {n:>9} {fmt_size(s['size']):>9}  {s['section']}"
              + (f"  [{flags}]" if flags else ""))
    total = sum(f["filesize"] or 0 for f in files)
    print(f"\n{len(files)} files, {fmt_size(total)}. `--detail` lists each file with its id.")


def cmd_files(args) -> int:
    cfg = load_config()
    conn = connect()
    files = app.list_files(conn, cfg.base_url, pending_only=args.pending, course=args.course,
                           section=args.section, search=args.search, ftype=args.type,
                           not_downloaded=args.not_downloaded)
    if args.json:
        emit_json([shapes.file_row(f) for f in files] if args.detail else
                  [shapes.summary_row(x, cfg.course_names) for x in app.summarize_files(files)])
        return 0
    if not files:
        filtered = any((args.pending, args.course, args.section, args.search, args.type,
                        args.not_downloaded))
        print("Nothing to list." + ("" if filtered else " Run `utm-moodle check` first."))
        return 0
    if args.detail:
        print("   id  flag ✓=downloaded")
        _print_files(files, cfg.course_names)
    else:
        _print_summary(files, cfg.course_names)
    return 0


def _progress_printer():
    """One self-overwriting progress line on stderr, only on a terminal."""
    if not sys.stderr.isatty():
        return None
    width = shutil.get_terminal_size((80, 20)).columns

    def show(i, n, done, total, row):
        head = f"[{i}/{n}] {fmt_size(done)}/{fmt_size(total)}  "
        name = f"{row['section'] or ''}/{row['filename']}"
        room = max(width - len(head) - 1, 10)
        if len(name) > room:  # keep the end: it is the distinctive part
            name = "…" + name[-(room - 1):]
        print(f"\r\033[K{head}{name}", end="", file=sys.stderr, flush=True)
    return show


def cmd_download(args) -> int:
    cfg, client, conn = app.open_all()
    rows = select_files(conn, cfg.base_url, new=args.new, course=args.course,
                        ids=args.ids, everything=args.all)
    if not rows:
        print("No matching files. Use --new, --all, --course CODE or --ids N ...")
        return 0
    total = sum(r["filesize"] or 0 for r in rows)
    courses = matched_courses(rows)
    if args.json and args.dry_run:
        emit_json({"files": [shapes.file_row(r) for r in rows], "bytes": total,
                   "courses": courses, "download_root": str(cfg.download_path)})
        return 0
    if not args.json:
        print(f"{len(rows)} file(s), {fmt_size(total)} → {cfg.download_path}"
              f"  ({', '.join(courses)})")
    if args.dry_run:
        for r in rows:
            print(f"  {r['id']:>5} {r['shortname']} / {r['section']} / {r['filename']}")
        return 0
    if args.course and len(courses) > 1 and not args.yes:
        if not sys.stdin.isatty():
            print(f"--course {args.course!r} matches {len(courses)} courses; "
                  "add --yes or narrow it.", file=sys.stderr)
            return 1
        if input(f"--course {args.course!r} matches {len(courses)} courses. "
                 "Download all? [y/N] ").strip().lower() not in {"y", "yes"}:
            return 1
    progress = None if args.json else _progress_printer()
    try:
        res = download_files(client, conn, cfg, rows, max_mb=args.max_mb, progress=progress)
    except AuthError as exc:
        print(f"Authentication problem: {exc}", file=sys.stderr)
        return 2
    finally:
        if progress:
            print("\r\033[K", end="", file=sys.stderr, flush=True)
    if args.json:
        emit_json(shapes.download(res, rows, cfg.download_path, args.verbose))
        return 1 if res.failed else 0
    if args.verbose:
        for s in res.saved:
            print(f"  ✓ {s['path']}")
    for t in res.too_big:
        print(f"  ! skipped (>{args.max_mb or cfg.max_file_mb} MB): [{t['id']}] {t['filename']} "
              f"({fmt_size(t['size'] or 0)}). Use --ids {t['id']} --max-mb N")
    for f in res.failed:
        print(f"  ✗ [{f['id']}] {f['filename']}: {f['error']}", file=sys.stderr)
    where = ", ".join(res.folders(cfg.download_path)) or str(cfg.download_path)
    print(f"{res.summary()} · {where}")
    return 1 if res.failed else 0


def cmd_dismiss(args) -> int:
    cfg, _client, conn = app.open_all()
    rows = [r for r in select_files(conn, cfg.base_url, new=True, course=args.course,
                                    ids=args.ids) if r["pending"]]
    if not rows:
        print("No waiting files match.")
        return 0
    for r in rows:
        print(f"  {r['id']:>5} {r['shortname']} / {r['section']} / {r['filename']}")
    if args.dry_run:
        print(f"{len(rows)} file(s) would be dismissed.")
        return 0
    n = dismiss_files(conn, rows)
    print(f"Dismissed {n} file(s): no longer waiting for download (local only; Moodle "
          "unchanged). They are marked again if Moodle updates them.")
    return 0


def _print_schedule(exprs: list[str]) -> None:
    print(f"Schedule: {sched.describe(exprs)}")
    for e in exprs:
        print(f"  {e}")
    runs = sched.next_runs(exprs)
    if runs:
        print("Next checks: " + ", ".join(r.strftime("%a %d %b %H:%M") for r in runs))


def _timer_install(remove: bool = False) -> int:
    if not sched.has_systemd():
        print("Automatic checks use a systemd user timer, which this system doesn't have.\n"
              "Add this line with `crontab -e` instead (or use Task Scheduler on Windows):\n"
              f"  {sched.cron_line()}")
        return 1
    if remove:
        problem = sched.uninstall()
        print("Automatic checks turned off and the timer removed.")
    else:
        problem = sched.install()
        print(f"Automatic checks on: timer installed in {sched.unit_dir()}")
        _print_schedule(sched.current()[1])
        print("The timer runs while you are logged in. To have it run when you are not:\n"
              "  loginctl enable-linger")
    if problem:
        print(f"! {problem}", file=sys.stderr)
        return 1
    return 0


def cmd_schedule(args) -> int:
    """Show or change when the timer checks (a personal systemd drop-in)."""
    if args.install or args.uninstall:
        return _timer_install(args.uninstall)
    if args.list:
        for name, (desc, spec) in sched.PRESETS.items():
            print(f"  {name:<17} {desc}\n  {'':<17} {spec}")
        return 0
    problem = None
    try:
        if args.reset:
            problem = sched.reset()
            print("Back to the default schedule.")
        elif args.preset or args.custom:
            if args.preset and args.preset not in sched.PRESETS:
                print(f"Unknown preset {args.preset!r}. See: utm-moodle schedule --list",
                      file=sys.stderr)
                return 1
            exprs = sched.parse(args.custom or sched.PRESETS[args.preset][1])
            if args.dry_run:
                print("Would set (nothing changed):")
                _print_schedule(exprs)
                return 0
            problem = sched.apply(exprs)
            print(f"Saved to {sched.dropin_path()}")
    except sched.ScheduleError as exc:
        print(exc, file=sys.stderr)
        return 1
    _print_schedule(sched.current()[1])
    for other in sched.other_dropins():
        print(f"! {other} also sets the timer and may override this; remove it if unsure.",
              file=sys.stderr)
    if problem:
        print(f"! {problem}", file=sys.stderr)
        return 1
    return 0


def cmd_tidy(args) -> int:
    cfg = load_config()
    conn = connect()
    moves = plan_tidy(conn, cfg)
    if not moves:
        print("Nothing to tidy: every downloaded file is already in its folder.")
        return 0
    root = cfg.download_path.resolve()
    for mv in moves[: None if args.verbose or args.dry_run else 10]:
        print(f"  {mv.src.relative_to(root)}\n    → {mv.dest.relative_to(root)}")
    if len(moves) > 10 and not (args.verbose or args.dry_run):
        print(f"  … and {len(moves) - 10} more (-v lists all)")
    if args.dry_run:
        print(f"{len(moves)} file(s) would move. Run without --dry-run to move them.")
        return 0
    done, problems = tidy(conn, cfg, moves)
    for p in problems:
        print(f"  ! {p}", file=sys.stderr)
    print(f"moved {len(done)} of {len(moves)} file(s); nothing was overwritten.")
    return 1 if problems else 0


def cmd_doctor(args) -> int:
    try:
        url = load_config().base_url if args.probe else None
    except NotConfigured:
        url = None
    checks = doctor.check_all(url)
    if args.json:
        emit_json([c.__dict__ for c in checks])
    else:
        icon = {"ok": "✓", "warn": "!", "bad": "✗"}
        for c in checks:
            print(f"  {icon[c.status]} {c.name}: {c.detail}")
    return 1 if any(c.status == "bad" for c in checks) else 0


def _late_flag(days_late: int | None, closed: bool) -> str:
    if days_late is None:
        return ""
    late = "due today, late" if days_late == 0 else f"{days_late} day{'s' * (days_late != 1)} late"
    return f"  {late}" + (", closed" if closed else "")


def _muted_flag(item: dict) -> str:
    return f"  (muted: {item['muted']})" if item.get("muted") else ""


def cmd_deadlines(args) -> int:
    cfg, client, conn = app.open_all()
    overdue_days = cfg.overdue_days if args.overdue_days is None else args.overdue_days
    events = app.upcoming(client, args.days, overdue_days, cfg.course_names,
                          muted=load_muted(conn, cfg.base_url))
    hidden = [e for e in events if e["muted"]] if not args.all else []
    events = [e for e in events if e not in hidden]
    if args.json:
        emit_json([shapes.deadline(e) for e in events])
        return 0
    if not events:
        print(f"Nothing needing action in the next {args.days} days.")
    for e in events:
        flag = _late_flag(e["days_late"], e["can_still_submit"] is False)
        print(f"  {fmt_time(e['due'], rel=True)}  {e['course'] or '':<12} {e['name']}"
              f"{flag}{_muted_flag(e)}")
    if hidden:
        print(f"  ({len(hidden)} muted item(s) hidden; --all shows them)")
    return 0


def cmd_assignments(args) -> int:
    cfg, client, conn = app.open_all()
    days_back = None if args.all else (
        cfg.overdue_days if args.days_back is None else args.days_back)
    rows = app.assignment_status(client, args.course, days_back, cfg.course_names,
                                 muted=load_muted(conn, cfg.base_url),
                                 include_muted=args.all, group_hint=cfg.group_hint)
    if args.pending:
        rows = [a for a in rows if a["submitted"] is False]
    if args.json:
        emit_json([shapes.assignment(a) for a in rows])
        return 0
    if not rows:
        print("No assignments found." if not args.pending else "Nothing pending.")
    for a in rows:
        mark = {True: "✓", False: "✗", None: "?"}[a["submitted"]]
        print(f"  {mark} {fmt_time(a['due'] or 0, rel=True)}  {a['course'] or '':<12} {a['name']}"
              f"  [{a['status']}]{_late_flag(a['days_late'], a['closed'])}{_muted_flag(a)}")
        if a.get("hint"):
            print(f"      hint: {a['hint']}")
    return 0


def cmd_mute(args) -> int:
    cfg, client, conn = app.open_all()
    try:
        item = mute_mod.find(client, conn, cfg.base_url, args.item)
    except mute_mod.MuteError as exc:
        print(exc, file=sys.stderr)
        return 1
    mute_mod.mute(conn, cfg.base_url, item, args.reason)
    print(f"Muted {mute_mod.ref(item)}: {item['name']}"
          + (f"  ({args.reason})" if args.reason else "")
          + "\nHidden from deadlines, assignments and reminders (local only; Moodle unchanged).")
    return 0


def cmd_unmute(args) -> int:
    cfg = load_config()
    conn = connect()
    try:
        item = mute_mod.unmute(conn, cfg.base_url, args.item)
    except mute_mod.MuteError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"Unmuted {mute_mod.ref(item)}: {item['name']}")
    return 0


def cmd_muted(args) -> int:
    cfg = load_config()
    rows = mute_mod.list_muted(connect(), cfg.base_url)
    if not rows:
        print("Nothing muted.")
    for r in rows:
        print(f"  {mute_mod.ref(r):<14} {r['name']}  ({r['reason'] or 'no reason'})")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="utm-moodle", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("setup", help="log in once and store a token; configure Telegram")
    s.add_argument("--telegram-only", action="store_true")
    s.add_argument("--moodle-only", action="store_true")
    s.set_defaults(func=cmd_setup)

    s = sub.add_parser("check", help="look for new material/announcements/deadlines")
    s.add_argument("--json", action="store_true", help="machine-readable output")
    s.add_argument("--no-notify", action="store_true", help="don't send Telegram")
    s.add_argument("--quiet", action="store_true")
    s.set_defaults(func=cmd_check)

    s = sub.add_parser("status", help="show account, courses and counts")
    s.add_argument("--json", action="store_true", help="machine-readable output")
    s.add_argument("--brief", action="store_true", help="leave out your name and user id")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("files", help="summarize tracked files; --detail lists them with ids")
    s.add_argument("--json", action="store_true", help="machine-readable output")
    s.add_argument("--detail", action="store_true", help="every file, with its id")
    s.add_argument("--pending", action="store_true", help="only new/updated, not downloaded")
    s.add_argument("--not-downloaded", action="store_true", help="only files never downloaded")
    s.add_argument("--course", help="course id, or part of its code/name")
    s.add_argument("--section", help="part of the section name")
    s.add_argument("--search", help="part of the file, activity or section name")
    s.add_argument("--type", help="file extension, e.g. pdf")
    s.set_defaults(func=cmd_files)

    s = sub.add_parser("download", help="download course files into the download folder")
    s.add_argument("--json", action="store_true", help="machine-readable output")
    g = s.add_argument_group("which files")
    g.add_argument("--new", action="store_true", help="files reported new/updated")
    g.add_argument("--all", action="store_true", help="every tracked file")
    g.add_argument("--course", help="course id, or part of its code/name")
    g.add_argument("--ids", type=int, nargs="+", help="file ids from `utm-moodle files`")
    s.add_argument("--max-mb", type=int, help="per-file size cap (default from config)")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("-v", "--verbose", action="store_true", help="list every saved file")
    s.add_argument("--yes", action="store_true", help="don't ask when --course matches several")
    s.set_defaults(func=cmd_download)

    s = sub.add_parser("dismiss", help="stop counting waiting files you won't download")
    s.add_argument("--course", help="only this course (id, or part of its code/name)")
    s.add_argument("--ids", type=int, nargs="+", help="only these file ids")
    s.add_argument("--dry-run", action="store_true", help="list them, change nothing")
    s.set_defaults(func=cmd_dismiss)

    s = sub.add_parser("schedule", help="show or change when the timer checks (local only)",
                       description="With no arguments, show the schedule and the next "
                       "checks. Custom format: 'Mon..Thu 7-17/2,21; Fri..Sun 9,14,21' "
                       "(days, then hours; 7-17/2 means every 2 hours from 7 to 17).")
    s.add_argument("preset", nargs="?", help="a preset name (see --list)")
    s.add_argument("--custom", metavar="SPEC", help="your own days and hours")
    s.add_argument("--list", action="store_true", help="list the presets")
    s.add_argument("--reset", action="store_true", help="back to the default schedule")
    s.add_argument("--install", action="store_true",
                   help="turn on automatic checks (installs the systemd user timer)")
    s.add_argument("--uninstall", action="store_true", help="turn automatic checks off")
    s.add_argument("--dry-run", action="store_true", help="show it, change nothing")
    s.set_defaults(func=cmd_schedule)

    s = sub.add_parser("doctor", help="check that read-only also holds for Claude")
    s.add_argument("--probe", action="store_true",
                   help="also test whether this process can reach the site (no token sent)")
    s.add_argument("--json", action="store_true", help="machine-readable output")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("tidy", help="move downloads into folders named by the current rules")
    s.add_argument("--dry-run", action="store_true", help="only show what would move")
    s.add_argument("-v", "--verbose", action="store_true")
    s.set_defaults(func=cmd_tidy)

    s = sub.add_parser("deadlines", help="upcoming items that still need action")
    s.add_argument("--json", action="store_true", help="machine-readable output")
    s.add_argument("--days", type=int, default=14)
    s.add_argument("--overdue-days", type=int,
                   help="also show unsubmitted items overdue by up to N days "
                        "(default: overdue_days in config, 30)")
    s.add_argument("--all", action="store_true", help="also show muted items")
    s.set_defaults(func=cmd_deadlines)

    s = sub.add_parser("assignments", help="which assignments you have / haven't submitted")
    s.add_argument("--json", action="store_true", help="machine-readable output")
    s.add_argument("--course", help="course id, or part of its code/name")
    s.add_argument("--days-back", type=int,
                   help="include assignments that were due up to N days ago "
                        "(default: overdue_days in config, 30)")
    s.add_argument("--pending", action="store_true", help="only ones not submitted")
    s.add_argument("--all", action="store_true", help="no look-back limit; include muted")
    s.set_defaults(func=cmd_assignments)

    s = sub.add_parser("mute", help="hide an item handled elsewhere (local only)")
    s.add_argument("item", help="assign:ID, a bare assignment id, or part of the name")
    s.add_argument("--reason", help='e.g. "groupmate submits"')
    s.set_defaults(func=cmd_mute)
    s = sub.add_parser("unmute", help="show a muted item again")
    s.add_argument("item", help="its id (see `utm-moodle muted`) or part of the name")
    s.set_defaults(func=cmd_unmute)
    sub.add_parser("muted", help="list muted items").set_defaults(func=cmd_muted)

    args = p.parse_args(argv)
    try:
        return args.func(args)
    except NotConfigured as exc:
        print(exc, file=sys.stderr)
        return 3
    except MoodleError as exc:
        print(f"Moodle error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
