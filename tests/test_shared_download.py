"""Only verified Moodle bytes may be shared. Never re-open a local path for chat."""

import io
import json
from pathlib import Path

import pytest
from conftest import BASE, fake_body, file_entry

from utm_moodle.client import AuthError, MoodleError
from utm_moodle.download import download_files, select_files
from utm_moodle.scan import run_check
from utm_moodle.telegram import TelegramError


def test_new_and_existing_copy_never_send_local_edits(env):
    cfg, client, db = env
    run_check(client, db, cfg)
    sent = []

    def share(file):
        # The save and pending marker must be committed before Telegram is called.
        assert not db.in_transaction
        assert db.execute("SELECT downloaded_path FROM files").fetchone()[0]
        sent.append(file.read())

    rows = select_files(db, BASE, everything=True)
    saved = download_files(client, db, cfg, rows, on_file=share).saved
    dest = Path(saved[0]["path"])
    dest.write_bytes(b"my own private notes")
    assert download_files(client, db, cfg, rows, on_file=share).skipped
    assert sent == [fake_body("L1.pdf")] * 2
    assert dest.read_bytes() == b"my own private notes"
    assert list(dest.parent.iterdir()) == [dest]


def test_failed_send_does_not_undo_download(env):
    cfg, client, db = env
    run_check(client, db, cfg)
    client.sections[0]["modules"][0]["contents"].append(file_entry("L2.pdf"))
    run_check(client, db, cfg)

    def fail(file):
        raise TelegramError(502)

    with pytest.raises(TelegramError):
        download_files(client, db, cfg, select_files(db, BASE, new=True), on_file=fail)
    assert not select_files(db, BASE, new=True)
    dest = cfg.download_path / "SECJ1013/Week 1/L2.pdf"
    assert dest.read_bytes() == fake_body(dest.name)
    assert not list(cfg.download_path.rglob(".part-*"))


def test_a_size_change_alone_invalidates_old_selection_and_saves_beside_original(env):
    cfg, client, db = env
    run_check(client, db, cfg)
    rows = select_files(db, BASE, everything=True)
    original = Path(download_files(client, db, cfg, rows).saved[0]["path"])
    client.files["L1.pdf"] = (b"new", "application/pdf")
    client.sections[0]["modules"][0]["contents"] = [file_entry("L1.pdf", size=3)]
    run_check(client, db, cfg)
    assert download_files(client, db, cfg, rows).failed
    updated = select_files(db, BASE, new=True)
    assert updated[0]["timemodified"] == rows[0]["timemodified"]
    new = Path(download_files(client, db, cfg, updated).saved[0]["path"])
    assert "(updated " in new.name and new.read_bytes() == b"new"
    assert original.read_bytes() == fake_body("L1.pdf")


@pytest.mark.parametrize("existing", [True, False])
def test_symlinks_out_of_download_root_are_refused(env, tmp_path, existing):
    cfg, client, db = env
    run_check(client, db, cfg)
    rows = select_files(db, BASE, everything=True)
    secret = tmp_path / "other" / "private"
    secret.parent.mkdir()
    secret.write_bytes(b"private")
    if existing:
        saved = Path(download_files(client, db, cfg, rows).saved[0]["path"])
        saved.unlink()
        saved.symlink_to(secret)
    else:
        cfg.download_path.mkdir()
        (cfg.download_path / "SECJ1013").symlink_to(secret.parent, target_is_directory=True)
    result = download_files(client, db, cfg, rows, on_file=lambda _: pytest.fail("shared a symlink"))
    assert result.failed and not result.saved
    assert list(secret.parent.iterdir()) == [secret] and secret.read_bytes() == b"private"


def test_never_send_a_short_over_limit_or_login_response(env):
    cfg, client, db = env
    cfg.max_file_mb = 1
    run_check(client, db, cfg)
    rows = select_files(db, BASE, everything=True)

    def attempt():
        return download_files(client, db, cfg, rows, on_file=lambda _: pytest.fail("unverified data"))

    client.files["L1.pdf"] = (b"short", "application/pdf")
    assert attempt().failed
    client.files["L1.pdf"] = (b"x" * (1024 * 1024 + 1), "application/pdf")
    assert attempt().too_big
    client.files["L1.pdf"] = (b'{"exception":"bad","errorcode":"invalidtoken"}', "application/json")
    with pytest.raises(AuthError):
        attempt()
    assert not [p for p in cfg.download_path.rglob("*") if p.is_file()]


def test_token_cannot_escape_through_moodle_text_or_errors(env, monkeypatch):
    cfg, client, db = env
    client.course_fullname = "Course SECRET-TOKEN"
    client.sections[0]["modules"][0]["url"] = f"{BASE}/x?token=SECRET-TOKEN"
    report = run_check(client, db, cfg)
    assert "SECRET-TOKEN" not in repr(report) + "".join(db.iterdump())
    monkeypatch.setattr(client, "_transport", lambda *_: json.dumps({
        "exception": "auth", "errorcode": "invalidtoken", "message": "SECRET-TOKEN",
    }).encode())
    with pytest.raises(AuthError) as error:
        client.site_info()
    assert "SECRET-TOKEN" not in str(error.value)


def test_invalid_token_json_is_not_a_course_file(env):
    cfg, client, db = env
    client.sections[0]["modules"][0]["contents"] = [file_entry("data.json", size=0)]
    client.files["data.json"] = (b'{ "message":"bad token", "errorcode": "invalidtoken"}',
                                 "application/json")
    run_check(client, db, cfg)
    with pytest.raises(AuthError):
        download_files(client, db, cfg, select_files(db, BASE, everything=True),
                       on_file=lambda _: pytest.fail("sent the error response"))
    assert not list(cfg.download_path.rglob("*.json"))


def test_rest_http_401_is_an_auth_failure_without_server_text(env, monkeypatch):
    from urllib.error import HTTPError

    from utm_moodle.client import MoodleClient

    _, client, _ = env

    def refused(*args, **kwargs):
        raise HTTPError(BASE, 401, "SECRET-TOKEN", {}, io.BytesIO())

    monkeypatch.setattr(client._rest_opener, "open", refused)
    with pytest.raises(AuthError) as error:
        MoodleClient._transport(client, BASE, b"")
    assert "SECRET-TOKEN" not in str(error.value)


@pytest.mark.parametrize("suffix", ["../other.php", "%2e%2e/other.php", "..%2fother.php"])
def test_file_paths_cannot_escape_endpoint(env, suffix):
    _, client, _ = env
    with pytest.raises(MoodleError):
        client._safe_file_url(f"{BASE}/pluginfile.php/{suffix}")


def test_real_opener_rejects_redirect_to_a_different_endpoint(env):
    from email.message import Message

    _, client, _ = env
    handler = next(h for h in client._file_opener.handlers if hasattr(h, "redirect_request"))
    with pytest.raises(MoodleError) as error:
        handler.redirect_request(None, io.BytesIO(), 302, "", Message(),
                                 f"{BASE}/mod/quiz/view.php?token=SECRET-TOKEN")
    assert "SECRET-TOKEN" not in str(error.value)
