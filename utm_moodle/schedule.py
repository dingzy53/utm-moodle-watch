"""The systemd user timer, its schedule and the separate optional Telegram service.

`install()` writes utm-moodle-check.{service,timer} into ~/.config/systemd/user/,
pointing at this installation's `utm-moodle`. A schedule other than the default
goes to utm-moodle-check.timer.d/schedule.conf next to them. Local only: nothing
here talks to Moodle.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

TIMER = "utm-moodle-check.timer"
SERVICE = "utm-moodle-check.service"
BOT_SERVICE = "utm-moodle-bot.service"
HEADER = "# Written by `utm-moodle schedule`. Remove with `utm-moodle schedule --reset`.\n"
DEFAULT = ["*-*-* 08,11,14,17,20,23:00"]  # the timer's own schedule

# name -> (description, "DAYS HOURS; DAYS HOURS" spec)
PRESETS: dict[str, tuple[str, str]] = {
    "default": ("every 3 hours, 08:00-23:00, every day", "Mon..Sun 8,11,14,17,20,23"),
    "class-days": ("Mon-Thu 07-17 every 2 h + 21:00; Fri-Sun 09, 14, 21",
                   "Mon..Thu 7-17/2,21; Fri..Sun 9,14,21"),
    "class-days-short": ("Mon-Thu 07, 09, 11, 13, 14, 21; Fri-Sun 09, 14, 21",
                         "Mon..Thu 7,9,11,13,14,21; Fri..Sun 9,14,21"),
    "light": ("09, 14 and 21 every day", "Mon..Sun 9,14,21"),
}

_DAY = r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun)"
_DAYS = re.compile(rf"^{_DAY}(\.\.{_DAY})?(,{_DAY}(\.\.{_DAY})?)*$", re.I)
_HOUR = re.compile(r"^(\d{1,2})(?:-(\d{1,2})(?:/(\d{1,2}))?)?$")


class ScheduleError(ValueError):
    pass


def unit_dir() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser()
    return base / "systemd" / "user"


def dropin_path() -> Path:
    return unit_dir() / f"{TIMER}.d" / "schedule.conf"


def has_systemd() -> bool:
    return sys.platform.startswith("linux") and bool(shutil.which("systemctl"))


def executable() -> Path:
    """This installation's `utm-moodle` script (venv, pipx or uv tool)."""
    here = Path(sys.executable).with_name("utm-moodle")
    if here.exists():
        return here
    found = shutil.which("utm-moodle")
    return Path(found) if found else here


def _q(path: Path | str) -> str:
    s = str(path)
    return f'"{s}"' if any(c.isspace() for c in s) else s


def unit_texts() -> dict[str, str]:
    from .config import config_dir
    env = "".join(f"Environment={k}={_q(os.environ[k])}\n"
                  for k in ("UTM_MOODLE_CONFIG_DIR", "UTM_MOODLE_DATA_DIR") if os.environ.get(k))
    service = (
        "# Written by `utm-moodle schedule --install`.\n"
        "[Unit]\nDescription=Check UTM eLearning for new materials, announcements and deadlines\n"
        "Wants=network-online.target\nAfter=network-online.target\n"
        "# Skip quietly until `utm-moodle setup` has been run\n"
        f"ConditionPathExists={config_dir() / 'token'}\n\n"
        f"[Service]\nType=oneshot\n{env}ExecStart={_q(executable())} check --quiet\nNice=10\n")
    timer = (
        "# Written by `utm-moodle schedule --install`. Change times with `utm-moodle schedule`.\n"
        "[Unit]\nDescription=Check UTM eLearning on a schedule\n\n"
        "[Timer]\n" + "".join(f"OnCalendar={e}\n" for e in DEFAULT) +
        "RandomizedDelaySec=5min\nPersistent=true\n\n[Install]\nWantedBy=timers.target\n")
    return {SERVICE: service, TIMER: timer}


def installed() -> bool:
    return (unit_dir() / TIMER).exists()


def install() -> str | None:
    """Write the units (replacing older copies or links) and start the timer."""
    d = unit_dir()
    d.mkdir(parents=True, exist_ok=True)
    for name, text in unit_texts().items():
        p = d / name
        if p.is_symlink():
            p.unlink()
        p.write_text(text)
    return _systemctl(["daemon-reload"], ["enable", "--now", TIMER])


def uninstall() -> str | None:
    problem = None
    if installed():
        problem = _systemctl(["disable", "--now", TIMER])
    for name in (SERVICE, TIMER):
        (unit_dir() / name).unlink(missing_ok=True)
    _remove_dropin()
    # The timer is gone, so only reload (try-restart would fail on a missing unit).
    return problem or _systemctl(["daemon-reload"])


def bot_unit_text() -> str:
    def arg(value):
        text = str(value).replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"')
        return _q(text.replace("\n", "\\n").replace("\r", "\\r"))

    env = ""
    for key in ("UTM_MOODLE_CONFIG_DIR", "UTM_MOODLE_DATA_DIR"):
        if os.environ.get(key):
            directory = Path(os.environ[key]).expanduser().absolute()
            env += f"Environment={arg(f'{key}={directory}')}\n"
    return (
        "# Written by `utm-moodle bot --install`.\n"
        "[Unit]\nDescription=Listen for UTM Moodle commands on Telegram\n"
        "After=network-online.target\n\n"
        f"[Service]\nType=simple\n{env}ExecStart={arg(executable())} bot --run\n"
        "Restart=on-failure\nRestartSec=15s\nRestartPreventExitStatus=3\n"
        "TimeoutStopSec=10s\nNice=10\nUMask=0077\nNoNewPrivileges=yes\n\n"
        "[Install]\nWantedBy=default.target\n"
    )


def bot_installed() -> bool:
    return (unit_dir() / BOT_SERVICE).is_file()


def bot_status() -> tuple[bool, bool]:
    """Enabled at login, currently running."""
    enabled = _systemctl(["is-enabled", "--quiet", BOT_SERVICE]) is None
    active = _systemctl(["is-active", "--quiet", BOT_SERVICE]) is None
    return enabled, active


def install_bot() -> str | None:
    path = unit_dir() / BOT_SERVICE
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        path.unlink()
    path.write_text(bot_unit_text())
    return _systemctl(["daemon-reload"], ["enable", "--now", BOT_SERVICE])


def uninstall_bot() -> str | None:
    problem = _systemctl(["disable", "--now", BOT_SERVICE])
    if problem:
        return problem
    (unit_dir() / BOT_SERVICE).unlink(missing_ok=True)
    return _systemctl(["daemon-reload"])


def cron_line() -> str:
    """For systems without systemd: a crontab line for the default schedule."""
    return f"0 8,11,14,17,20,23 * * * {_q(executable())} check --quiet"


def _hours(text: str) -> list[int]:
    out: set[int] = set()
    for part in filter(None, (p.strip() for p in text.split(","))):
        m = _HOUR.match(part)
        if not m:
            raise ScheduleError(f"bad hour {part!r}: use 7, 7-17 or 7-17/2")
        lo = int(m.group(1))
        hi = int(m.group(2)) if m.group(2) is not None else lo
        step = int(m.group(3) or 1)
        if not (0 <= lo <= hi <= 23) or step < 1:
            raise ScheduleError(f"bad hour range {part!r}: hours are 0-23")
        out.update(range(lo, hi + 1, step))
    if not out:
        raise ScheduleError("no hours given")
    return sorted(out)


def parse(spec: str) -> list[str]:
    """'Mon..Thu 7-17/2,21; Fri..Sun 9,14' -> systemd OnCalendar expressions."""
    exprs = []
    for chunk in filter(None, (c.strip() for c in spec.split(";"))):
        days, _, hours = chunk.partition(" ")
        if not _DAYS.match(days):
            raise ScheduleError(f"bad days {days!r}: use e.g. Mon..Thu or Sat,Sun")
        days = re.sub(_DAY, lambda m: m.group(0).capitalize(), days, flags=re.I)
        hrs = ",".join(f"{h:02d}" for h in _hours(hours.replace(" ", "")))
        exprs.append(f"{days} *-*-* {hrs}:00")
    if not exprs:
        raise ScheduleError("empty schedule")
    return exprs


def current() -> tuple[str, list[str]]:
    """('custom', exprs) if schedule.conf is in place, else ('default', DEFAULT)."""
    p = dropin_path()
    if p.exists():
        exprs = [line.split("=", 1)[1].strip() for line in p.read_text().splitlines()
                 if line.startswith("OnCalendar=") and line.split("=", 1)[1].strip()]
        if exprs:
            return "custom", exprs
    return "default", list(DEFAULT)


def describe(exprs: list[str]) -> str:
    for name, (_desc, spec) in PRESETS.items():
        if parse(spec) == exprs or (name == "default" and exprs == DEFAULT):
            return name
    return "custom"


def next_runs(exprs: list[str], n: int = 5) -> list[datetime]:
    """The next n run times, from `systemd-analyze calendar` (empty if unavailable)."""
    if not shutil.which("systemd-analyze"):
        return []
    times: set[datetime] = set()
    for e in exprs:
        r = subprocess.run(["systemd-analyze", "calendar", f"--iterations={n}", e],
                           capture_output=True, text=True, timeout=10)
        for line in r.stdout.splitlines():
            m = re.search(r"(?:Next elapse|Iteration #\d+): \w+ (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)",
                          line)
            if m:
                times.add(datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
    return sorted(times)[:n]


def _validate(exprs: list[str]) -> None:
    if not shutil.which("systemd-analyze"):
        return
    for e in exprs:
        r = subprocess.run(["systemd-analyze", "calendar", e],
                           capture_output=True, text=True, timeout=10)
        if r.returncode:
            raise ScheduleError(f"systemd rejects {e!r}: {r.stderr.strip()}")


def _systemctl(*commands: list[str]) -> str | None:
    """Run `systemctl --user ...` commands in turn. Returns a problem, or None."""
    if not shutil.which("systemctl"):
        return "systemctl not found: automatic checks need systemd (or use cron)"
    for args in commands:
        cmd = ["systemctl", "--user", *args]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode:
            return f"{' '.join(cmd)} failed: {r.stderr.strip()}"
    return None


def _reload() -> str | None:
    """Make systemd pick up a schedule change."""
    return _systemctl(["daemon-reload"], ["try-restart", TIMER])


def apply(exprs: list[str]) -> str | None:
    _validate(exprs)
    p = dropin_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = [HEADER, "[Timer]\n", "OnCalendar=\n", *(f"OnCalendar={e}\n" for e in exprs)]
    p.write_text("".join(lines))
    return _reload()


def _remove_dropin() -> None:
    p = dropin_path()
    if p.exists():
        p.unlink()
        try:
            p.parent.rmdir()  # only if empty
        except OSError:
            pass


def reset() -> str | None:
    _remove_dropin()
    return _reload()


def other_dropins() -> list[Path]:
    """Other override files for the timer, which also change when it runs."""
    d = dropin_path().parent
    return sorted(x for x in d.glob("*.conf") if x.name != "schedule.conf") if d.exists() else []
