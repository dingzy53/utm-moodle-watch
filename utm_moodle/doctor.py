"""`utm-moodle doctor`: is read-only enforced for Claude, or only by convention?

Checks, in order of strength:
- the client allowlist (this code can only read);
- token and config file permissions;
- Claude Code deny rules that keep the agent away from the token and the CLI;
- whether Claude Code's sandbox is on (the real barrier for Bash);
- optionally (--probe) whether this process can reach the Moodle site at all.
  Run that through Claude's Bash tool: if the site is reachable from there,
  nothing stops the agent from calling Moodle directly;
- whether the running MCP server has the code that is on disk.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .client import ALLOWED
from .config import config_dir, data_dir

OK, WARN, BAD = "ok", "warn", "bad"


@dataclass
class Check:
    status: str
    name: str
    detail: str


def code_version() -> str:
    """Hash of this package's source files."""
    h = hashlib.sha256()
    for py in sorted(Path(__file__).parent.glob("*.py")):
        h.update(py.name.encode() + py.read_bytes())
    return h.hexdigest()[:12]


def runtime_file() -> Path:
    return data_dir() / "mcp-server.json"


def record_mcp_start(version: str) -> None:
    """Called by the MCP server on start, so doctor can compare versions."""
    try:
        data_dir().mkdir(parents=True, exist_ok=True)
        runtime_file().write_text(json.dumps(
            {"pid": os.getpid(), "version": version, "started": int(time.time())}))
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _mode(path: Path) -> int | None:
    return stat.S_IMODE(path.stat().st_mode) if path.exists() else None


def _settings_files() -> list[Path]:
    home = Path.home() / ".claude"
    return [home / "settings.json", home / "settings.local.json"]


def _load_settings() -> list[tuple[Path, dict]]:
    out = []
    for p in _settings_files():
        try:
            out.append((p, json.loads(p.read_text())))
        except (OSError, ValueError):
            continue
    return out


# What the deny rules must cover. Each entry: (description, any-of substrings).
DENY_NEEDS = [
    ("token/config file reads", ("utm-moodle/**", "utm-moodle/token")),
    ("the utm-moodle CLI from Bash", ("utm-moodle *",)),
    ("importing utm_moodle from Bash", ("utm_moodle",)),
]


def check_all(probe_url: str | None = None) -> list[Check]:
    checks: list[Check] = []
    fns = sorted(ALLOWED)
    good = all("_get_" in f for f in fns)
    checks.append(Check(OK if good else BAD, "allowlist",
                        f"{len(fns)} read-only functions: " + ", ".join(fns)))

    for name in ("token", "config.toml"):
        mode = _mode(config_dir() / name)
        if mode is None:
            checks.append(Check(WARN, name, "missing (run `utm-moodle setup`)"))
        else:
            checks.append(Check(OK if mode & 0o077 == 0 else BAD, name,
                                f"mode {mode:04o}" + ("" if mode & 0o077 == 0
                                                      else " — run chmod 600 on it")))

    settings = _load_settings()
    deny = [r for _, s in settings for r in (s.get("permissions") or {}).get("deny", [])]
    for desc, needles in DENY_NEEDS:
        hit = [r for r in deny if any(n in r for n in needles)]
        checks.append(Check(OK if hit else WARN, f"deny rule: {desc}",
                            ", ".join(hit) if hit else "none found in ~/.claude/settings*.json"))

    sandbox = [s.get("sandbox") for _, s in settings if isinstance(s.get("sandbox"), dict)]
    enabled = any(sb.get("enabled") for sb in sandbox)
    checks.append(Check(
        OK if enabled else WARN, "Claude Code sandbox",
        "enabled in settings; confirm with `utm-moodle doctor --probe` run through Claude"
        if enabled else
        "not enabled: Bash can reach the token and the site. Turn it on with /sandbox "
        "(see README, 'Making read-only hold for Claude')"))

    if probe_url:
        checks.append(_probe(probe_url))

    rt = runtime_file()
    disk = code_version()
    try:
        info = json.loads(rt.read_text())
    except (OSError, ValueError):
        info = None
    if not info:
        checks.append(Check(WARN, "MCP server",
                            "no record of a running server. One started by an older version "
                            "doesn't record itself: restart Claude Code to be sure"))
    elif not _pid_alive(int(info.get("pid", 0))):
        checks.append(Check(OK, "MCP server", "not running (starts with Claude Code)"))
    elif info.get("version") != disk:
        checks.append(Check(WARN, "MCP server",
                            f"running old code (pid {info['pid']}): restart Claude Code"))
    else:
        checks.append(Check(OK, "MCP server", f"running current code (pid {info['pid']})"))
    return checks


def _probe(url: str) -> Check:
    """Can a fresh process (same restrictions as this one) reach the site?
    No token is sent: it only fetches the public login page's headers."""
    code = ("import sys, urllib.request\n"
            "req = urllib.request.Request(sys.argv[1], method='HEAD')\n"
            "urllib.request.urlopen(req, timeout=8)\n")
    try:
        r = subprocess.run([sys.executable, "-I", "-c", code, url.rstrip("/") + "/login/"],
                           capture_output=True, timeout=20)
        reachable = r.returncode == 0 or b"HTTPError" in r.stderr
    except subprocess.TimeoutExpired:
        reachable = False
    if reachable:
        return Check(WARN, "network probe",
                     "this process CAN reach the site. Fine in your own terminal; if this "
                     "ran through Claude's Bash, the sandbox is not blocking Moodle")
    return Check(OK, "network probe",
                 "this process cannot reach the site (expected inside the sandbox)")
