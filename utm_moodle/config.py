"""Config and secret storage.

Layout (override the directories with UTM_MOODLE_CONFIG_DIR / UTM_MOODLE_DATA_DIR):
  ~/.config/utm-moodle/config.toml     base_url, download_root, telegram ids  (0600)
  ~/.config/utm-moodle/token           Moodle web-service token only           (0600)
  ~/.local/share/utm-moodle/state.db   what has been seen / downloaded
The Moodle password is never written anywhere.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_BASE_URL = "https://elearning.utm.my/26271"


def config_dir() -> Path:
    return Path(os.environ.get("UTM_MOODLE_CONFIG_DIR", "~/.config/utm-moodle")).expanduser()


def data_dir() -> Path:
    return Path(os.environ.get("UTM_MOODLE_DATA_DIR", "~/.local/share/utm-moodle")).expanduser()


_MOODLE_PAGES = ("my", "course", "login", "mod", "user", "calendar", "message",
                 "index.php", "admin", "grade", "pluginfile.php", "webservice")


def normalize_site_url(text: str) -> str:
    """Any page URL pasted from the site -> its Moodle root, e.g.
    'elearning.utm.my/26271/my/courses.php' -> 'https://elearning.utm.my/26271'."""
    import urllib.parse
    text = text.strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    u = urllib.parse.urlsplit(text)
    parts = [p for p in u.path.split("/") if p]
    for i, p in enumerate(parts):
        if p in _MOODLE_PAGES:
            parts = parts[:i]
            break
    path = "/" + "/".join(parts) if parts else ""
    return f"{u.scheme}://{u.netloc}{path}"


@dataclass
class Config:
    base_url: str = DEFAULT_BASE_URL
    download_root: str = "~/UTM"
    max_file_mb: int = 200
    due_soon_hours: int = 48
    overdue_days: int = 30      # how far back `deadlines` and `assignments` look
    group_hint: bool = False    # hint when a "group" assignment is submitted individually
    number_sections: bool = False  # download folders like "03 Week 3"
    digest_hour: int | None = None  # e.g. 8: one morning digest instead of 48 h reminders
    telegram_bot_token: str = field(default="", repr=False)
    telegram_chat_id: str = ""
    course_folders: dict[str, str] = field(default_factory=dict)  # courseid -> folder name
    course_names: dict[str, str] = field(default_factory=dict)    # courseid or code -> nickname

    @property
    def download_path(self) -> Path:
        return Path(self.download_root).expanduser()

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)


class NotConfigured(Exception):
    pass


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.chmod(path, 0o600)


def _toml_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def load_config() -> Config:
    path = config_dir() / "config.toml"
    if not path.exists():
        raise NotConfigured(f"{path} not found. Run `utm-moodle setup` first.")
    raw = tomllib.loads(path.read_text())
    tg = raw.get("telegram", {})
    return Config(
        base_url=raw.get("base_url", DEFAULT_BASE_URL).rstrip("/"),
        download_root=raw.get("download_root", "~/UTM"),
        max_file_mb=int(raw.get("max_file_mb", 200)),
        due_soon_hours=int(raw.get("due_soon_hours", 48)),
        overdue_days=int(raw.get("overdue_days", 30)),
        group_hint=bool(raw.get("group_hint", False)),
        number_sections=bool(raw.get("number_sections", False)),
        digest_hour=int(raw["digest_hour"]) if raw.get("digest_hour") is not None else None,
        telegram_bot_token=tg.get("bot_token", ""),
        telegram_chat_id=str(tg.get("chat_id", "")),
        course_folders={str(k): str(v) for k, v in raw.get("course_folders", {}).items()},
        course_names={str(k): str(v) for k, v in raw.get("course_names", {}).items()},
    )


def save_config(cfg: Config) -> Path:
    lines = [
        "# utm-moodle-watch config. Contains the Telegram bot token: keep it private.",
        f"base_url = {_toml_str(cfg.base_url)}   # changes every semester",
        f"download_root = {_toml_str(cfg.download_root)}",
        f"max_file_mb = {cfg.max_file_mb}",
        f"due_soon_hours = {cfg.due_soon_hours}",
        f"overdue_days = {cfg.overdue_days}   # look-back for deadlines/assignments",
        f"group_hint = {'true' if cfg.group_hint else 'false'}",
        f"number_sections = {'true' if cfg.number_sections else 'false'}",
        *([f"digest_hour = {cfg.digest_hour}   # morning digest instead of reminders"]
          if cfg.digest_hour is not None else
          ["# digest_hour = 8   # one morning digest instead of due-soon reminders"]),
        "",
        "[telegram]",
        f"bot_token = {_toml_str(cfg.telegram_bot_token)}",
        f"chat_id = {_toml_str(cfg.telegram_chat_id)}",
        "",
        "# Optional nicer folder names: courseid = \"folder\"",
        "[course_folders]",
        *(f"{_toml_str(k)} = {_toml_str(v)}" for k, v in cfg.course_folders.items()),
        "",
        "# Optional short names for messages and listings: courseid or code = \"nickname\"",
        "[course_names]",
        *(f"{_toml_str(k)} = {_toml_str(v)}" for k, v in cfg.course_names.items()),
        "",
    ]
    path = config_dir() / "config.toml"
    _write_private(path, "\n".join(lines))
    return path


def load_token() -> str:
    path = config_dir() / "token"
    if not path.exists():
        raise NotConfigured("No Moodle token. Run `utm-moodle setup` first.")
    return path.read_text().strip()


def save_token(token: str) -> Path:
    path = config_dir() / "token"
    _write_private(path, token + "\n")
    return path
