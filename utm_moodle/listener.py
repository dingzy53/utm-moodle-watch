"""Optional long-polling service. One Telegram reader, one serial Moodle worker."""

from __future__ import annotations

import re
import signal
import sqlite3
import sys
import threading
from contextlib import closing

from . import commands, inbox
from .client import MoodleClient
from .config import Config, NotConfigured, load_config, load_token
from .state import connect, exclusive
from .telegram import POLL_SECONDS, Bot, TelegramError


def configured() -> Config:
    try:
        cfg = load_config()
    except (OSError, ValueError, TypeError, AttributeError):
        raise NotConfigured("Cannot read the configuration. Check config.toml.") from None
    if not (isinstance(cfg.telegram_bot_token, str)
            and re.fullmatch(r"-?[1-9][0-9]{0,15}", cfg.telegram_chat_id)
            and re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", cfg.telegram_bot_token)):
        raise NotConfigured("Configure the bot and chat with utm-moodle setup --telegram-only.")
    return cfg


def _current(cfg: Config) -> Config:
    current = configured()
    if (current.telegram_bot_token != cfg.telegram_bot_token
            or current.telegram_chat_id != cfg.telegram_chat_id or current.base_url != cfg.base_url):
        raise NotConfigured("Settings changed. Restart the Telegram service.")
    return current


def _receive(bot: Bot, cfg: Config, db: sqlite3.Connection, username: str,
             stop: threading.Event) -> bool:
    """Drain even a short first batch: a poll may have completed during sleep."""
    pos = inbox.offset(db, cfg)
    timeout = 0 if inbox.staged(db) else POLL_SECONDS
    while not stop.is_set():
        batch = bot.updates(pos, timeout)
        if not batch:
            break
        pos = inbox.stage(db, cfg, username, batch, pos)
        timeout = 0
    requests = inbox.staged(db)
    if not requests or stop.is_set():
        return False
    _current(cfg)  # setup could have changed the authorized chat during a long poll
    for request in requests:
        try:
            commands.acknowledge(bot, request)
        except TelegramError as exc:
            if not request.query_id or exc.code != 400:
                raise
            # A legitimate button pressed while asleep may be too old to answer.
            if request.name != "invalid":
                bot.message("File request received…")
    inbox.release(db)
    return True


def _poll(bot: Bot, cfg: Config, ready: threading.Event, stop: threading.Event) -> None:
    username = None
    delay = 2
    with closing(inbox.connect()) as db:
        while not stop.is_set():
            try:
                if username is None:
                    name = bot.username()
                    bot.menu(commands.COMMANDS)
                    username = name
                if _receive(bot, cfg, db, username, stop):
                    ready.set()
                delay = 2
                continue
            except TelegramError as exc:
                _current(cfg)  # detect a replaced bot token while backing off
                print(exc, file=sys.stderr)
                wait = max(delay, exc.retry_after)
            except sqlite3.Error:
                print("Cannot save Telegram requests. Check the local state directory.", file=sys.stderr)
                wait = delay
            stop.wait(wait)
            delay = min(delay * 2, 300)


def _work(bot: Bot, cfg: Config, request: commands.Request) -> None:
    try:
        current = _current(cfg)
        client = MoodleClient(current.base_url, load_token())
        with closing(connect()) as db:
            commands.handle(bot, current, client, db, request)
        return
    except TelegramError as exc:
        print(exc, file=sys.stderr)
        text = "Telegram could not confirm delivery. Check the laptop before trying again."
    except NotConfigured:
        raise
    except Exception:
        # Never send or log raw Moodle data, URLs or exception text.
        text = "Could not finish that request. Check the laptop’s connection and try again."
    try:
        bot.message(text)
    except TelegramError as exc:
        print(exc, file=sys.stderr)


def _serve(cfg: Config) -> None:
    bot = Bot(cfg.telegram_bot_token, cfg.telegram_chat_id, interval=1)
    stop, ready = threading.Event(), threading.Event()

    def reader():
        try:
            _poll(bot, cfg, ready, stop)
        except Exception:
            print("Telegram polling stopped unexpectedly.", file=sys.stderr)
        finally:
            stop.set()
            ready.set()

    with closing(inbox.connect()) as db:
        inbox.prepare(db, cfg)
        # Keep the main thread interruptible during a scan or transfer. Only the
        # reader can remain blocked on a long poll when the process exits.
        thread = threading.Thread(target=reader, name="telegram", daemon=True)
        thread.start()
        try:
            while not stop.is_set():
                ready.wait()
                ready.clear()
                while not stop.is_set() and (request := inbox.claim(db)):
                    _work(bot, cfg, request)
        finally:
            stop.set()
            thread.join(timeout=1)
    raise RuntimeError("poller exited")


def run() -> int:
    def terminate(*_):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        with exclusive("telegram", wait=False):
            _serve(configured())
    except KeyboardInterrupt:
        return 0
    except BlockingIOError:
        print("The Telegram listener is already running.", file=sys.stderr)
    except NotConfigured:
        raise
    except Exception:
        print("Telegram service failed. Check the configuration and local state.", file=sys.stderr)
    finally:
        signal.signal(signal.SIGTERM, previous)
    return 1
