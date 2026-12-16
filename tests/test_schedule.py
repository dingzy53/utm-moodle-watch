import pytest

from utm_moodle import cli
from utm_moodle import schedule as sched


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    calls = []
    monkeypatch.setattr(sched, "_reload", lambda: calls.append("reload"))
    return tmp_path, calls


def test_parse_days_and_hour_ranges():
    assert sched.parse("Mon..Thu 7-17/2,21; fri..sun 9, 14") == [
        "Mon..Thu *-*-* 07,09,11,13,15,17,21:00", "Fri..Sun *-*-* 09,14:00"]
    for bad in ("Mon..Thu 25", "Funday 9", "Mon..Thu", "", "Mon 9-7"):
        with pytest.raises(sched.ScheduleError):
            sched.parse(bad)


def test_every_preset_parses():
    for _desc, spec in sched.PRESETS.values():
        assert sched.parse(spec)


def test_apply_writes_a_dropin_and_reset_removes_it(home, capsys):
    tmp, calls = home
    assert sched.current() == ("default", sched.DEFAULT)
    assert cli.main(["schedule", "class-days"]) == 0
    text = (tmp / "systemd/user/utm-moodle-check.timer.d/schedule.conf").read_text()
    assert "OnCalendar=\n" in text  # clears the repo's times first
    assert "OnCalendar=Mon..Thu *-*-* 07,09,11,13,15,17,21:00" in text
    assert sched.describe(sched.current()[1]) == "class-days"
    assert cli.main(["schedule", "--reset"]) == 0
    assert sched.current()[0] == "default" and calls == ["reload", "reload"]


def test_dry_run_and_bad_input_change_nothing(home, capsys):
    tmp, calls = home
    assert cli.main(["schedule", "--custom", "Mon 9", "--dry-run"]) == 0
    assert cli.main(["schedule", "--custom", "Mon 99"]) == 1
    assert cli.main(["schedule", "nope"]) == 1
    assert not (tmp / "systemd").exists() and calls == []


def test_warns_about_other_dropins(home, capsys):
    tmp, _ = home
    d = tmp / "systemd/user/utm-moodle-check.timer.d"
    d.mkdir(parents=True)
    (d / "override.conf").write_text("[Timer]\n")
    cli.main(["schedule"])
    assert "override.conf also sets the timer" in capsys.readouterr().err


def test_site_url_from_any_page():
    from utm_moodle.config import normalize_site_url as n
    assert n("https://elearning.utm.my/26271/my/courses.php") == "https://elearning.utm.my/26271"
    assert n("elearning.utm.my/26271/") == "https://elearning.utm.my/26271"
    assert n("https://elearning.utm.my/26271/course/view.php?id=5") == "https://elearning.utm.my/26271"
    assert n("https://moodle.example.edu/") == "https://moodle.example.edu"
    assert n("  ") == ""


def test_install_writes_units_for_this_installation(home, monkeypatch, tmp_path):
    root, calls = home
    monkeypatch.setattr(sched, "_systemctl", lambda *c: calls.append(c))
    monkeypatch.setattr(sched, "executable", lambda: tmp_path / "my env" / "utm-moodle")
    d = root / "systemd/user"
    d.mkdir(parents=True)
    (d / sched.TIMER).symlink_to(tmp_path / "old-repo-timer")  # an older linked unit
    assert sched.install() is None
    service = (d / sched.SERVICE).read_text()
    assert f'ExecStart="{tmp_path}/my env/utm-moodle" check --quiet' in service
    assert not (d / sched.TIMER).is_symlink()
    assert "OnCalendar=*-*-* 08,11,14,17,20,23:00" in (d / sched.TIMER).read_text()
    assert calls[-1] == (["daemon-reload"], ["enable", "--now", sched.TIMER])
    sched.apply(sched.parse("Mon 9"))
    assert sched.uninstall() is None
    assert not any(d.rglob("*.timer")) and not sched.dropin_path().exists()
    assert calls[-1] == (["daemon-reload"],)  # no try-restart of the removed timer
