"""The only module that talks to Moodle.

READ-ONLY BY CONSTRUCTION: every web-service call goes through
``MoodleClient._call``, which refuses any function that is not in ``ALLOWED``.
Nothing in this package calls the web-service file-upload endpoint or any write function.
In particular, assignment submission (``mod_assign_save_submission``,
``mod_assign_submit_for_grading``, file upload) is impossible through this code.
Do not add a generic "call any function" helper.
"""

from __future__ import annotations

import html
import json
import posixpath
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, BinaryIO

USER_AGENT = "utm-moodle-watch/0.1 (read-only personal client)"
TIMEOUT = 60

# Every entry is a pure "get" call: it reads data and changes nothing on the server.
ALLOWED: frozenset[str] = frozenset(
    {
        "core_webservice_get_site_info",
        "core_enrol_get_users_courses",
        "core_course_get_contents",
        "mod_forum_get_forums_by_courses",
        "mod_forum_get_forum_discussions",
        "mod_forum_get_forum_discussions_paginated",  # fallback for older Moodle
        "mod_assign_get_assignments",
        # Reads only. Unlike mod_assign_view_submission_status it logs no event;
        # its override lookup changes values in memory only.
        "mod_assign_get_submission_status",
        "core_calendar_get_action_events_by_timesort",
    }
)


# Moodle formats these for HTML, and some sites encode them twice
# ("PENTA&amp;#039;ABIRAN"). Decode them to plain text once, here. File names are
# not in this list: they are used verbatim to match and download files.
_NAME_KEYS = frozenset({"name", "shortname", "fullname", "displayname", "subject",
                        "userfullname"})


def unescape_text(s: str | None) -> str | None:
    """Undo (possibly repeated) HTML entity encoding: '&amp;#039;' -> "'"."""
    for _ in range(3):
        if not s or "&" not in s:
            break
        s, prev = html.unescape(s), s
        if s == prev:
            break
    return s


def _decode_names(obj: Any, token: str) -> Any:
    if isinstance(obj, list):
        for item in obj:
            _decode_names(item, token)
    elif isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(value, str):
                if key in _NAME_KEYS:
                    value = unescape_text(value)
                # Even a link or error echoed by Moodle must not expose our token.
                obj[key] = value.replace(token, "[redacted]") if token else value
            elif isinstance(value, (dict, list)):
                _decode_names(value, token)
    return obj


class MoodleError(Exception):
    """Moodle returned an error, or the response could not be understood."""

    def __init__(self, message: str, errorcode: str | None = None):
        super().__init__(message)
        self.errorcode = errorcode


class AuthError(MoodleError):
    """The token is missing, invalid, or expired. Re-run `utm-moodle setup`."""


class ForbiddenCall(Exception):
    """Something tried to call a Moodle function outside the read-only allowlist."""


def _pluginfile_path(path: str, endpoint: str) -> bool:
    """A dot segment, even encoded, must not escape the file endpoint."""
    decoded = urllib.parse.unquote(path).replace("\\", "/")
    return path.startswith(endpoint + "/") and posixpath.normpath(decoded).startswith(endpoint + "/")


class _RedirectGuard(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to `origin` (scheme, host), and never when origin is None.

    urllib follows redirects anywhere by default. A redirect from server.php means
    base_url is wrong (and urllib would silently resend the POST as a GET), and
    a file URL should never send us to another site."""

    def __init__(self, origin: tuple[str, str] | None, endpoint: str):
        self.origin = origin
        self.endpoint = endpoint

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urllib.parse.urlsplit(newurl)  # urllib has already made it absolute
        if ((parts.scheme, parts.netloc) == self.origin
                and _pluginfile_path(parts.path, self.endpoint)):
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        fp.close()
        # User info, path and query could all contain credentials.
        raise MoodleError(
            f"Moodle redirected the request (HTTP {code}) to "
            f"{parts.hostname}; refusing to follow it. "
            "If the site URL changed (new semester), run `utm-moodle setup --moodle-only`."
        )


def _opener(origin: tuple[str, str] | None, endpoint: str = "") -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_RedirectGuard(origin, endpoint))


def _flatten(params: dict[str, Any], prefix: str = "") -> list[tuple[str, str]]:
    """Encode nested params the way Moodle's REST server expects: a[0][b]=c."""
    out: list[tuple[str, str]] = []
    for key, value in params.items():
        name = f"{prefix}[{key}]" if prefix else str(key)
        if isinstance(value, dict):
            out.extend(_flatten(value, name))
        elif isinstance(value, (list, tuple)):
            out.extend(_flatten({str(i): v for i, v in enumerate(value)}, name))
        elif isinstance(value, bool):
            out.append((name, "1" if value else "0"))
        elif value is not None:
            out.append((name, str(value)))
    return out


def request_token(base_url: str, username: str, password: str) -> str:
    """Exchange username/password for a mobile-app token. Used only by `setup`.

    Uses POST so the password never appears in a URL. The password is not stored.
    """
    url = base_url.rstrip("/") + "/login/token.php"
    body = urllib.parse.urlencode(
        {"username": username, "password": password, "service": "moodle_mobile_app"}
    ).encode()
    req = urllib.request.Request(url, data=body, headers={"User-Agent": USER_AGENT})
    with _opener(None).open(req, timeout=TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    if "token" not in data:
        raise AuthError(data.get("error", "Login failed"), data.get("errorcode"))
    return data["token"]


class MoodleClient:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self._token = token
        parsed = urllib.parse.urlsplit(self.base_url)
        self._origin = (parsed.scheme, parsed.netloc)
        self._base_path = parsed.path.rstrip("/")
        self._rest_opener = _opener(None)           # server.php: no redirects at all
        self._file_endpoint = self._base_path + "/webservice/pluginfile.php"
        self._file_opener = _opener(self._origin, self._file_endpoint)

    def __repr__(self) -> str:  # never leak the token in logs or tracebacks
        return f"MoodleClient({self.base_url!r}, token=<hidden>)"

    # ------------------------------------------------------------------ core
    def _transport(self, url: str, body: bytes) -> bytes:
        req = urllib.request.Request(url, data=body, headers={"User-Agent": USER_AGENT})
        try:
            with self._rest_opener.open(req, timeout=TIMEOUT) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 401:
                raise AuthError("Moodle rejected the token (HTTP 401)", "invalidtoken") from None
            raise OSError(f"Moodle request failed (HTTP {exc.code})") from None

    def _call(self, wsfunction: str, **params: Any) -> Any:
        if wsfunction not in ALLOWED:
            raise ForbiddenCall(
                f"{wsfunction!r} is not in the read-only allowlist; refusing to call it."
            )
        url = self.base_url + "/webservice/rest/server.php"
        fields = [
            ("wstoken", self._token),
            ("wsfunction", wsfunction),
            ("moodlewsrestformat", "json"),
            *_flatten(params),
        ]
        raw = self._transport(url, urllib.parse.urlencode(fields).encode())
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise MoodleError(f"{wsfunction}: response was not JSON") from exc
        if isinstance(data, dict) and "exception" in data:
            code = data.get("errorcode")
            msg = f"{wsfunction}: {data.get('message', 'error')} ({code})"
            if self._token:
                msg = msg.replace(self._token, "[redacted]")
            if code == "invalidtoken":  # accessexception = "not allowed here", not a dead token
                raise AuthError(msg, code)
            raise MoodleError(msg, code)
        return _decode_names(data, self._token)

    # ------------------------------------------------------- read-only API
    def site_info(self) -> dict:
        return self._call("core_webservice_get_site_info")

    def courses(self, userid: int) -> list[dict]:
        return self._call("core_enrol_get_users_courses", userid=userid)

    def course_contents(self, courseid: int) -> list[dict]:
        return self._call("core_course_get_contents", courseid=courseid)

    def forums(self, courseids: list[int]) -> list[dict]:
        return self._call("mod_forum_get_forums_by_courses", courseids=courseids)

    def forum_discussions(self, forumid: int, perpage: int = 20) -> list[dict]:
        try:
            data = self._call(
                "mod_forum_get_forum_discussions",
                forumid=forumid, sortorder=-1, page=0, perpage=perpage,
            )
        except MoodleError as exc:
            if isinstance(exc, AuthError) and exc.errorcode == "invalidtoken":
                raise
            data = self._call(
                "mod_forum_get_forum_discussions_paginated",
                forumid=forumid, sortby="timemodified", sortdirection="DESC",
                page=0, perpage=perpage,
            )
        return data.get("discussions", [])

    def assignments(self, courseids: list[int]) -> list[dict]:
        data = self._call("mod_assign_get_assignments", courseids=courseids)
        return data.get("courses", [])

    def submission_status(self, assignid: int) -> dict:
        """The user's own submission status for one assignment (read only)."""
        return self._call("mod_assign_get_submission_status", assignid=assignid)

    def action_events(self, time_from: int, time_to: int, limit: int = 50,
                      after_event_id: int | None = None) -> list[dict]:
        """Calendar items that still need action, oldest first (Moodle caps limit at 50)."""
        data = self._call(
            "core_calendar_get_action_events_by_timesort",
            timesortfrom=time_from, timesortto=time_to, limitnum=limit,
            aftereventid=after_event_id,
        )
        return data.get("events", [])

    # ------------------------------------------------------------- files
    def _safe_file_url(self, fileurl: str) -> str:
        """Only ever send the token to this Moodle site's pluginfile endpoint."""
        parts = urllib.parse.urlsplit(fileurl)
        if (parts.scheme, parts.netloc) != self._origin:
            raise MoodleError("refusing to send token to a foreign host")
        ws = self._file_endpoint
        plain = self._base_path + "/pluginfile.php"
        path = parts.path
        if path.startswith(plain + "/"):
            path = ws + path[len(plain):]
        if not _pluginfile_path(path, ws):
            raise MoodleError("not a Moodle file URL")
        query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query) if k != "token"]
        query.append(("token", self._token))
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, path, urllib.parse.urlencode(query), "")
        )

    def open_file(self, fileurl: str) -> tuple[BinaryIO, str]:
        """Open a course file for streaming. Returns (response, content_type)."""
        try:
            url = self._safe_file_url(fileurl)
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            resp = self._file_opener.open(req, timeout=TIMEOUT)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code in (401, 403):
                raise AuthError(f"file download refused (HTTP {exc.code})") from None
            raise MoodleError(f"file download failed (HTTP {exc.code})") from None
        except MoodleError:
            raise
        except Exception:
            # InvalidURL and network errors can include the full token-bearing URL.
            raise MoodleError("could not open the Moodle file") from None
        return resp, resp.headers.get("Content-Type", "")
