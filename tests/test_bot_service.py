"""A stand-in systemctl, fake config and temporary XDG tree only."""

import subprocess

import pytest

from utm_moodle import cli, listener, schedule, telegram
from utm_moodle.config import save_config, save_token
from utm_moodle.state import exclusive


@pytest.fixture
def service(env, tmp_path, monkeypatch):
    cfg, _, _ = env
    cfg.telegram_bot_token = "777:fake-secret"
    cfg.telegram_chat_id = "123"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("UTM_MOODLE_CONFIG_DIR", str(tmp_path / "settings and tokens"))
    monkeypatch.setenv("UTM_MOODLE_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(schedule, "executable", lambda: tmp_path / "my env/utm-moodle")
    monkeypatch.setattr(schedule, "has_systemd", lambda: True)
    calls = []

    def fake_ctl(cmd, **kwargs):
        assert cmd[:2] == ["systemctl", "--user"]
        calls.append(cmd[2:])
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(schedule.subprocess, "run", fake_ctl)
    monkeypatch.setattr(telegram, "_tg", lambda *a, **k: pytest.fail("unexpected Telegram request"))
    return cfg, calls


def test_opt_in_and_remove_only_bot_unit(service, tmp_path, monkeypatch, capsys):
    cfg, calls = service
    save_config(cfg)
    save_token("moodle-secret")
    units = schedule.unit_dir()
    timer = units / schedule.TIMER
    dropin = schedule.dropin_path()
    dropin.parent.mkdir(parents=True)
    timer.write_text("original timer")
    dropin.write_text("original schedule")
    assert cli.main(["bot"]) == 1 and not calls
    path = units / schedule.BOT_SERVICE
    old = tmp_path / "old"
    old.write_text("old linked unit")
    path.symlink_to(old)
    assert cli.main(["bot", "--install"]) == 0
    assert not path.is_symlink() and old.read_text() == "old linked unit"
    unit = path.read_text()
    assert f'ExecStart="{tmp_path}/my env/utm-moodle" bot --run' in unit
    assert f'Environment="UTM_MOODLE_CONFIG_DIR={tmp_path}/settings and tokens"' in unit
    assert f"Environment=UTM_MOODLE_DATA_DIR={tmp_path}/state" in unit
    assert "Restart=on-failure" in unit and "WantedBy=default.target" in unit
    assert "secret" not in unit and schedule.TIMER not in unit
    assert calls == [["daemon-reload"], ["enable", "--now", schedule.BOT_SERVICE]]
    assert cli.main(["bot"]) == cli.main(["bot", "--status"]) == 0
    assert "running" in capsys.readouterr().out
    cleared = []
    monkeypatch.setattr(telegram.Bot, "menu", lambda bot, items: cleared.append((bot.chat_id, items)))
    assert cli.main(["bot", "--uninstall"]) == 0
    assert calls[-2:] == [["disable", "--now", schedule.BOT_SERVICE], ["daemon-reload"]]
    assert not path.exists() and cleared == [("123", {})]
    assert cli.main(["bot", "--uninstall"]) == 0 and len(cleared) == 1
    assert timer.read_text() == "original timer" and dropin.read_text() == "original schedule"
    assert all(schedule.TIMER not in c and schedule.SERVICE not in c for c in calls)


def test_install_requires_both_credentials_and_a_numeric_chat(service, monkeypatch, capsys):
    cfg, calls = service
    assert cli.main(["bot", "--install"]) == 3
    save_config(cfg)
    assert cli.main(["bot", "--install"]) == 3
    save_token("moodle-secret")
    cfg.telegram_chat_id = "@someone"
    save_config(cfg)
    assert cli.main(["bot", "--install"]) == 3
    assert "secret" not in capsys.readouterr().err
    monkeypatch.setattr(schedule, "has_systemd", lambda: False)
    assert cli.main(["bot", "--install"]) == 1
    assert not calls and not schedule.bot_installed()


def test_manager_errors_do_not_claim_success_or_unlink_a_running_unit(service, monkeypatch, capsys):
    cfg, _ = service
    save_config(cfg)
    save_token("moodle-secret")
    monkeypatch.setattr(schedule, "_systemctl", lambda *args: "manager unavailable")
    assert cli.main(["bot", "--install"]) == 1
    assert cli.main(["bot", "--uninstall"]) == 1 and schedule.bot_installed()
    assert cli.main(["bot"]) == 1
    logs = capsys.readouterr()
    assert "manager unavailable" in logs.err and "inactive" in logs.out and "removed" not in logs.out


def test_uninstall_still_works_offline(service, monkeypatch, capsys):
    cfg, _ = service
    save_config(cfg)
    save_token("moodle-secret")
    assert cli.main(["bot", "--install"]) == 0

    def offline(*args):
        raise telegram.TelegramError()

    monkeypatch.setattr(telegram.Bot, "menu", offline)
    assert cli.main(["bot", "--uninstall"]) == 0
    assert not schedule.bot_installed() and "menu" in capsys.readouterr().err


def test_foreground_is_single_instance_without_systemctl(service, monkeypatch, capsys):
    cfg, calls = service
    save_config(cfg)
    monkeypatch.setattr(listener, "_serve", lambda cfg: pytest.fail("second poller started"))
    with exclusive("telegram"):
        assert cli.main(["bot", "--run"]) == 1
    assert "already running" in capsys.readouterr().err and not calls


def test_service_stops_without_a_traceback_or_leaking_a_secret(service, monkeypatch, capsys):
    cfg, _ = service
    save_config(cfg)

    def error(*_):
        raise RuntimeError("777:fake-secret")

    def interrupt(*_):
        raise KeyboardInterrupt

    monkeypatch.setattr(listener, "_serve", error)
    assert cli.main(["bot", "--run"]) == 1
    monkeypatch.setattr(listener, "_serve", interrupt)
    assert cli.main(["bot", "--run"]) == 0
    assert "secret" not in capsys.readouterr().err
