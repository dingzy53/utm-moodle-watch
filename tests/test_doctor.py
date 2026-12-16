"""doctor: reports whether read-only is enforced for Claude, without network."""
import json
import os
import subprocess

from utm_moodle import doctor


def _by_name(checks):
    return {c.name: c for c in checks}


def test_doctor_reports_gaps_then_all_good(env, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cfgdir = tmp_path / "cfg"
    cfgdir.mkdir()
    (cfgdir / "token").write_text("t")
    os.chmod(cfgdir / "token", 0o644)
    c = _by_name(doctor.check_all())
    assert c["allowlist"].status == "ok" and "9 read-only" in c["allowlist"].detail
    assert c["token"].status == "bad" and c["config.toml"].status == "warn"
    assert c["Claude Code sandbox"].status == "warn"
    assert c["deny rule: the utm-moodle CLI from Bash"].status == "warn"

    os.chmod(cfgdir / "token", 0o600)
    settings = tmp_path / "home/.claude/settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({
        "permissions": {"deny": ["Read(~/.config/utm-moodle/**)", "Bash(*utm-moodle *)",
                                 "Bash(*import utm_moodle*)"]},
        "sandbox": {"enabled": True}}))
    doctor.record_mcp_start("old-version")          # this pid is alive, code differs
    c = _by_name(doctor.check_all())
    assert c["token"].status == "ok" and c["Claude Code sandbox"].status == "ok"
    assert all(c[f"deny rule: {d}"].status == "ok" for d, _ in doctor.DENY_NEEDS)
    assert "restart Claude Code" in c["MCP server"].detail
    doctor.record_mcp_start(doctor.code_version())
    assert _by_name(doctor.check_all())["MCP server"].detail.startswith("running current")


def test_probe_never_sends_the_token(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        raise subprocess.TimeoutExpired(cmd, 20)
    monkeypatch.setattr(doctor.subprocess, "run", fake_run)
    check = doctor._probe("https://elearning.example.edu/26271")
    assert check.status == "ok"
    assert seen["cmd"][-1] == "https://elearning.example.edu/26271/login/"
    assert not any("token" in part for part in seen["cmd"][-1:])
