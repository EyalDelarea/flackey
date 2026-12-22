"""Report a bug from inside the app (issue #33), or one failed track (issue #165).

Gathers the log, version, system release and displays, and redacts them into a zip. When the reporter presses
Send, the zip goes to the Flackey server (issue #279): the same collector a release build sends usage stats to,
but not part of them -- no install ID, no stats opt-in needed, pressing Send is the consent for that one report.
Nothing is sent any other way or at any other time, and a refused or failed send is never retried: the reporter
is offered their own email instead (the earlier transport, still here), with the zip next to it in Finder (File
Explorer on Windows) to drag in.

The repository is public, so `Redactor` is the security boundary. The preview the page shows and the
zip that gets written are built by the same `build_report`, so what the reporter reviews is the bytes
that leave -- not a description of them.

A failure report is the same flow pointed at one request: `failure` adds the request's own record and a
diagnosis line, and the log is narrowed to that request instead of sent whole."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import platform
import re
import secrets
import sys
import time
import zipfile
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, tzinfo
from pathlib import Path, PurePath, PureWindowsPath
from urllib.parse import quote, quote_plus, urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request

from .. import __version__
from .. import telemetry as usage
from ..config import Settings, platform_name
from ..logsetup import BACKUPS, LOG_FILE
from ..models import BOT_NO_RESULTS_MARK, BOT_REPLY_MARK
from ..slskd_config import read_api_key, read_password, read_username, read_web_credentials
from ..store import Store
from ..tools import missing_helpers
from .failure import (
    BOT_WORDS_OUT,
    RECORD_START,
    RECORD_START_ANYWHERE,
    FailureRecord,
    diagnose,
    narrow_log,
    record_json,
    record_text,
    window,
)
from .failure import cap as cap_words
from .failure import load as load_failure
from .guard import from_the_app
from .library import reveal_path
from .update import open_url

log = logging.getLogger(__name__)

REPORT_TO = "eyaldelarea@gmail.com"
# Gmail's own compose page: most reporters live in Gmail in a browser and never set up Mail, where a
# mailto: link would land on Mail's account setup instead of an email.
GMAIL_COMPOSE = "https://mail.google.com/mail/"
VIA = ("gmail", "mail")
REPORT_DIR = "bug-reports"
REPORT_PREFIX = "flackey-bug-report-"
KEEP_REPORTS = 3
UPDATE_HELPER_LOG = "flackey-update-helper.log"
# The current log, the one before it (a rotation can land a minute before the bug), and the update
# helper's own log, which is where a failed seamless update leaves its only trace.
LOG_NAMES = (LOG_FILE, f"{LOG_FILE}.1", UPDATE_HELPER_LOG)
# Per file, from the end: the newest lines are the ones a report is about, and a rotated log can be 2 MB.
LOG_TAIL_CHARS = 1_000_000
# Browsers stop somewhere past 8 KB, and one that hands mailto: to Gmail wraps the link in another URL,
# doubling it. The cap is on the *encoded* URL: a Hebrew letter or an emoji is 6-12 bytes encoded. The full
# text is in report.txt inside the zip, so a cut loses nothing.
URL_TEXT_CHARS = 1500
URL_MAX = 4000
SUBJECT_CHARS = 80
# The Flackey server takes a report zip of at most 240 KB (the collector's cap, under the 256 KB its front door
# allows). This leaves room for both. A typical report is about 100 KB; past this its oldest log lines go first.
UPLOAD_MAX = 230 * 1024
# A log is never cut below this to make room: past it, the report goes as is and the server's refusal sends the
# reporter to email.
MIN_LOG_CHARS = 2_000
UPLOAD_PATH = "/v1/bug-report"
# Previews the server keeps for Send, newest last; an hour is longer than anyone keeps the dialog open.
SHOWN_MAX = 8
SHOWN_TTL_S = 3600
UPLOAD_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
# Tests hand in an httpx.MockTransport; None is the real network.
UPLOAD_TRANSPORT: httpx.AsyncBaseTransport | None = None
SCREENS = {"download": "Download", "library": "Library", "uploads": "Uploads", "settings": "Settings"}
# Shorter known values are skipped rather than redacted: a four-character Soulseek name like "beat"
# would take every "beat" in every track title with it, and a secret that short is not one worth hiding.
MIN_SECRET_CHARS = 4
# How much of a known secret, cut off at the end of a value, still counts as it. The worker stores an
# exception's text cut to 500 characters, so a secret that straddled the cut sits in the database as its
# first half -- which the whole-value match above never sees. Eight characters is past where a prefix of
# a password or key stops being a coincidence with an ordinary word.
PARTIAL_SECRET_CHARS = 8
# Where a value ends: the end of a line, a closing quote (a JSON string, a repr), a backslash (an escaped
# quote inside JSON), or the ellipsis a cap leaves.
_VALUE_END = r"(?=[\"'\\…]|$)"

# A whole run in front of the `@` only when the match starts where the run does; elsewhere at most 64
# characters, the longest legal mailbox name. Without that limit a match could start at every position of
# a long run with no `@` in it, and the cost grew with the square of the run (code scanning #27).
_EMAIL = re.compile(r"(?:(?<![\w.+-])[\w.+-]+|[\w.+-]{1,64})@[\w-]+(?:\.[\w-]+)+")
# A leading `+` is required: a bare run of digits is a Deezer track id or a timestamp far more often than
# it is a phone number. The second form is what `telegram.mask_phone` prints.
_PHONE = re.compile(r"\+\d[\d ().-]{6,}\d|\+\d{1,3} •+ •*\d{2}")
# Without the `+`, only the shapes a person writes a number in: 2-4 digits (or an area code in brackets),
# then 3, then 4, split the same way each time. A timestamp, a Deezer id, a size or a bare run of digits
# never has that shape; a ten-digit run with no separators is left alone for the same reason.
_LOCAL_PHONE = re.compile(r"(?<![\w.:/-])(?:\(\d{2,4}\) ?\d{3}-\d{4}|\d{2,4}([-. ])\d{3}\1\d{4})(?![\w.:/-])")
# A trailing `.` is allowed when no digit follows it, so an address that ends a sentence is still one.
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\d|\.\d)")
# Three colons at least, so a log timestamp's `12:00:00` is never one; `::` shortening is allowed, and the
# loopback `::1` has too few colons to match. The second form is a short `2001::1`, which needs its `::`.
_IPV6 = re.compile(r"(?<![\w:.])(?:[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){3,7}|[0-9A-Fa-f]{1,4}::[0-9A-Fa-f]{1,4})"
                   r"(?![\w:])")
_KEEP_IPS = {"127.0.0.1", "0.0.0.0"}
# Any name that *ends* in one of these, so `telegram_api_hash=` and `access_token:` count too. The value is
# a whole quoted string when it is quoted, and an auth scheme word takes the credential after it along.
# The match starts at the keyword itself: the name in front of it is left as it is, and matching it too made
# the cost grow with the square of a long run of underscores or hyphens (code scanning #26).
_KEY_VALUE = re.compile(r"(?i)((?:api[_-]?hash|api[_-]?key|password|passwd|token|secret|"
                        r"(?:secret|private|access)[_-]?key|authorization))([\"']?\s*[:=]\s*)(\"[^\"\n]*\"|'[^'\n]*'|"
                        r"(?:(?:bearer|basic|digest|token)\s+)?[^\s\"',;}]+)")
# A password is the one value that may hold spaces unquoted (`password: my pass phrase`), so after one of
# these names the rest of the clause goes, not just its first word. It starts at the keyword, as
# `_KEY_VALUE` does and for the same reason (code scanning #25).
_PASSWORD_REST = re.compile(r"(?i)((?:password|passwd|passphrase))([\"']?\s*[:=]\s*)"
                            r"(?![\"'])([^\n,;}]+)")
# `scheme://user:pass@host`: the whole userinfo goes, before `_EMAIL` would take only `pass@host`. The
# match starts at the `://`, not at the scheme in front, which a long dotted name would make quadratic.
_URL_USERINFO = re.compile(r"(?i)(?<=[a-z0-9+.-])(://)[^/\s@]+@")
# A bare `Bearer <credential>`, with nothing in front of it saying "authorization".
_BEARER = re.compile(r"(?i)(?<![\w-])(bearer)(\s+)([A-Za-z0-9._~+/=-]{8,})")
# Any case: APFS ignores it, so `/users/bob` is the same folder.
_OTHER_HOME = re.compile(r"(?i)/Users/[^/\s]+")
_OTHER_LINUX_HOME = re.compile(r"(?<![\w.])/home/[^/\s\"'<>|]+")
# A drive's name, which may hold spaces: up to the next `/` when one follows soon on the same line, or
# else only its first word -- the rest of the line is the message, not the name.
_VOLUME = re.compile(r"(?i)(?<![\w.])/Volumes/(?:[^/\n\"'<>|;:,()]{1,64}(?=/)|[^/\s\"'<>|;:,()]+)")
# A Windows network share's server, as `\\server\share` or, inside a repr or JSON, `\\\\server\\share`.
_UNC_SERVER = re.compile(r"(?<![\w\\:])(\\{4}|\\{2})[A-Za-z0-9][\w.$-]*(?=\\)")
# A Bonjour host name, which on a Mac is usually its owner's: `Eyals-MacBook-Pro.local`.
_LOCAL_HOST = re.compile(r"(?i)(?<![\w.-])[A-Za-z0-9][\w-]*(?:\.[\w-]+)*\.local(?![\w.-])")
# A work OneDrive is named for the company: `OneDrive - Contoso Ltd`.
_ONEDRIVE_ORG = re.compile(r"(?i)(OneDrive - )[^\\/\n\"'<>|:*?]+")
# Somebody's Windows home, in each spelling a log can hold it: `C:\Users\bob` as Windows prints it,
# `C:/Users/bob` as Python sometimes does, and `C:\\Users\\bob` inside a repr or a JSON string. Any
# drive and any case, because Windows paths are case-insensitive and nothing normalises them first.
_OTHER_WINDOWS_HOME = re.compile(r"(?i)(?<![\w])([a-z]:)(\\{1,2}|/)users\2[^\\/\s\"'<>|:*?]+")
_ANY_SEPARATOR = r"(?:\\{1,2}|/)"
# A Telegram bot token, `<bot id>:<35-odd characters>`, alone or in the `/bot<token>/method` path of a Bot
# API URL -- where nothing in front of it says "token", so `_KEY_VALUE` would never see it.
_BOT_TOKEN = re.compile(r"(?<![A-Za-z0-9])(bot)?\d{5,}:[\w-]{30,}")
# A cookie header carries every cookie on one line, separated by `; `, so the whole rest of it goes.
_COOKIE = re.compile(r"(?i)(?<![\w-])((?:set-)?cookie)(\s*:\s*)([^\n]+)")
# A bare `session=` / `sessionid=` / `sid=` value, as a query string or a cookie carries it. Only the bare
# name: `telegram_session=` names a file, not a secret.
_SESSION = re.compile(r"(?i)(?<![\w-])(session(?:[_-]?id)?|sid)(\s*=\s*)([^\s&;,\"']+)")
# A named session cookie -- `flackey_session_8765=`, `csrf_session=` -- unless its value is a path or a
# `.session` file name: `telegram_session=/data/owner.session` names a file, not a secret.
_NAMED_SESSION = re.compile(r"(?i)(?<![\w-])([\w-]+_session(?:[_-]?id)?(?:_\d+)?)(\s*=\s*)"
                            r"(?![^\s&;,\"']*(?:[/\\]|\.session\b))([^\s&;,\"']+)")

# The Telegram bot's own words, which may greet the owner by name. Rows and logs lose them whole, line breaks
# and all, before they get here (`without_bot_words`, `_log_without_bot_words`); this catches the marks anywhere
# else, to the end of the line, to the closing of our own sentence, or to the quote that ends a JSON line.
_BOT_REPLY = re.compile(re.escape(BOT_REPLY_MARK) + r"[^\n]+")
_BOT_NO_RESULTS = re.compile(re.escape(BOT_NO_RESULTS_MARK) +
                             r"[^\n]+?(?=\)?; no artist and title|; bot reply: |\",?(?:\n|$)|\n|$)")


def _log_without_bot_words(text: str) -> str:
    """A log with each record cut where it starts to quote the bot. To the end of the record, not of the line:
    versions up to 0.8.5 logged the bot's line breaks as they came."""
    out: list[str] = []
    quoting = False
    for line in text.splitlines(keepends=True):
        if RECORD_START.match(line):
            quoting = False
        if quoting:
            continue
        at = min((i for i in (line.find(m) + len(m) for m in (BOT_REPLY_MARK, BOT_NO_RESULTS_MARK) if m in line)),
                 default=None)
        quoting = at is not None
        out.append(line if at is None else line[:at] + BOT_WORDS_OUT + "\n")
    return "".join(out)


def _spellings(secret: str) -> set[str]:
    """`secret` as itself and as it would read inside a URL or a JSON string."""
    return {secret, quote(secret, safe=""), quote(secret), quote_plus(secret),
            json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1]}


class Redactor:
    """Takes out what identifies the reporter or unlocks their accounts, and leaves the track, artist
    and file names in -- those are what make a matching bug debuggable, and the reporter chose to keep
    them (issue #33).

    Known values first, patterns second: an exact secret is caught wherever it lands, including places no
    pattern would think to look, and the patterns catch what nobody told this class about."""

    def __init__(self, secrets: Iterable[str | None], home: PurePath | None = None,
                 users: Iterable[str | None] | None = None):
        """`home` and `users` default to this machine's. Tests hand in fixed ones so the result does
        not depend on who runs them: a `PureWindowsPath` home works on a Mac, a `PurePosixPath` one on
        Windows.

        On Windows the user name is not always the home folder's name -- a Microsoft-account sign-in
        makes the folder from the first five letters of the email, and a renamed account keeps its old
        folder -- so the sign-in name (`USERNAME`) is taken out as well as the folder's."""
        home = home if home is not None else Path.home()
        self.home = str(home)
        # A drive letter is how a Windows home announces itself, and derived from `home` rather than
        # `sys.platform` so a test of the Windows shape runs the same on a Mac.
        self._windows = bool(PureWindowsPath(self.home).drive)
        if users is None:
            users = [home.name, os.environ.get("USERNAME")] if self._windows else [home.name]
        known = {s.strip() for s in secrets if s and len(s.strip()) >= MIN_SECRET_CHARS}
        # Each secret also as a URL or a JSON string would carry it: a password that lands in a query
        # string as `s3cr3tP%40ss%21` is the same password. Longest first, so a password that contains the
        # username is not left half-replaced.
        spellings = {v for s in known for v in _spellings(s)}
        self._known = [re.compile(r"(?<![\w])" + re.escape(s) + r"(?![\w])", 0 if s in known else re.IGNORECASE)
                       for s in sorted(spellings, key=len, reverse=True)]
        # Each spelling's first PARTIAL_SECRET_CHARS, running on to the end of a value. Whether what follows
        # really continues the secret is checked on the match (`_cut_secret`), which keeps the pattern short
        # however long the secret is.
        self._partials = [(re.compile(r"(?<![\w])" + re.escape(s[:PARTIAL_SECRET_CHARS]) + r"\S*?" + _VALUE_END,
                                      re.MULTILINE | (0 if s in known else re.IGNORECASE)), s, s not in known)
                          for s in sorted(spellings, key=len, reverse=True) if len(s) > PARTIAL_SECRET_CHARS]
        names = sorted({u.strip() for u in users if u and len(u.strip()) >= 3}, key=len, reverse=True)
        # Account names are case-insensitive on Windows and the Mac alike, and a log prints whichever case
        # it was handed -- a typed path included.
        self._users = [re.compile(r"(?<![\w])" + re.escape(u) + r"(?![\w])", re.IGNORECASE) for u in names]
        self._home_pattern = self._home_regex(self.home, windows=self._windows)

    @staticmethod
    def _home_regex(home: str, *, windows: bool) -> re.Pattern:
        """This machine's home in any of the separators and cases `_OTHER_WINDOWS_HOME` accepts, and
        only as a whole folder name: `C:\\Users\\eyal` must not take the front off `C:\\Users\\eyalx`.
        A Mac home the same way, in any case (APFS ignores it), starting at its leading `/`."""
        parts = [re.escape(p) for p in re.split(r"[\\/]+", home) if p]
        lead = "" if windows else _ANY_SEPARATOR
        return re.compile(r"(?i)(?<![\w])" + lead + _ANY_SEPARATOR.join(parts) + r"(?![^\\/\s\"'<>|:*?])")

    def __call__(self, text: str) -> str:
        # The home folder before the known values: a Soulseek name that equals the macOS user name would
        # otherwise turn `/Users/eyal/Music` into `/Users/<redacted>/Music` instead of the tidier `~/Music`.
        text = _BOT_NO_RESULTS.sub(BOT_NO_RESULTS_MARK + BOT_WORDS_OUT, text)
        text = _BOT_REPLY.sub(BOT_REPLY_MARK + BOT_WORDS_OUT, text)
        text = self._home_pattern.sub("~", text)
        text = _OTHER_HOME.sub("/Users/<user>", text)
        text = _OTHER_LINUX_HOME.sub("/home/<user>", text)
        text = _VOLUME.sub("/Volumes/<drive>", text)
        text = _UNC_SERVER.sub(lambda m: f"{m.group(1)}<server>", text)
        text = _ONEDRIVE_ORG.sub(r"\1<org>", text)
        text = _OTHER_WINDOWS_HOME.sub(lambda m: f"{m.group(1)}{m.group(2)}Users{m.group(2)}<user>", text)
        for pattern in self._known:
            text = pattern.sub("<redacted>", text)
        for pattern, secret, fold in self._partials:
            text = pattern.sub(lambda m, s=secret, f=fold: _cut_secret(m, s, f), text)
        for pattern in self._users:
            text = pattern.sub("<user>", text)
        text = _BOT_TOKEN.sub(lambda m: f"{m.group(1) or ''}<redacted>", text)
        text = _COOKIE.sub(_redact_value, text)
        text = _SESSION.sub(_redact_value, text)
        text = _NAMED_SESSION.sub(_redact_value, text)
        text = _BEARER.sub(_redact_value, text)
        text = _URL_USERINFO.sub(r"\1<redacted>@", text)
        text = _PASSWORD_REST.sub(_redact_value, text)
        text = _KEY_VALUE.sub(_redact_value, text)
        text = _EMAIL.sub("<email>", text)
        # After `_EMAIL`: run first, it turned `bob@Bobs-Mac.local` into `bob@<host>.local` and left `bob`.
        text = _LOCAL_HOST.sub("<host>.local", text)
        text = _PHONE.sub("<phone>", text)
        text = _LOCAL_PHONE.sub("<phone>", text)
        text = _IPV4.sub(lambda m: m.group(0) if m.group(0) in _KEEP_IPS else "<ip>", text)
        text = _IPV6.sub("<ip>", text)
        return text


def _cut_secret(m: re.Match, secret: str, fold: bool) -> str:
    """A match of a secret's head is only a cut-off secret when all of it is the secret's beginning."""
    found = m.group(0)
    head = secret[:len(found)]
    same = found.lower() == head.lower() if fold else found == head
    return "<redacted>" if same and len(found) < len(secret) else found


def _redact_value(m: re.Match) -> str:
    value = m.group(3)
    quote = value[0] if value[:1] in "\"'" else ""
    return f"{m.group(1)}{m.group(2)}{quote}<redacted>{quote}"


def known_secrets(settings: Settings, api_token: str | None = None) -> list[str | None]:
    """Every credential flackey itself holds, this launch's API token among them, and the usage-stats
    install ID (which identifies the install to the collector). `read_*` never raise, so a missing slskd.yml is just fewer
    values here rather than a report that cannot be built.

    The password of slskd's web login, never its username: that is the constant flackey writes
    (`slskd_config.FLACKEY_WEB_USERNAME`), unlocks nothing on its own, and as a known value took every
    "flackey" out of the report -- each logger name read `<redacted>.worker.core`."""
    web = read_web_credentials(settings.data_dir)
    return [str(settings.telegram_api_id) if settings.telegram_api_id else None,
            settings.telegram_api_hash, settings.slskd_api_key, read_api_key(settings.data_dir),
            read_username(settings.data_dir), read_password(settings.data_dir), web[1] if web else None,
            settings.telemetry_install_secret, settings.telemetry_install_id, api_token]


def display_summary() -> str:
    """How many displays, and whether one is external -- the window flicker (#31) turned on exactly
    that. Quartz rather than `NSScreen`: this runs on a server thread, and the CoreGraphics display
    list is safe to read from one. Anything short of an answer is "unknown", never a guess."""
    if sys.platform == "win32":
        return _windows_displays()
    if sys.platform != "darwin":
        return "unknown"
    try:
        from Quartz import (
            CGDisplayIsBuiltin,
            CGDisplayPixelsHigh,
            CGDisplayPixelsWide,
            CGGetActiveDisplayList,
        )
    except ImportError:
        return "unknown"
    try:
        err, ids, count = CGGetActiveDisplayList(16, None, None)
        if err or not count:
            return "unknown"
        parts = [f"{'built-in' if CGDisplayIsBuiltin(d) else 'external'} {CGDisplayPixelsWide(d)}×"
                 f"{CGDisplayPixelsHigh(d)}" for d in list(ids)[:count]]
    except Exception:
        log.debug("could not read the display list", exc_info=True)
        return "unknown"
    return f"{count} ({', '.join(parts)})"


_SM_CXSCREEN, _SM_CYSCREEN, _SM_CMONITORS = 0, 1, 80
_IMAGE_FILE_MACHINE_ARM64 = 0xAA64


def windows_display_text(count: int, width: int, height: int, dpi: int) -> str:
    """Scaling is the part that matters: the window's size and place are computed in it (see
    `desktop.window_origin`), and it is what differs between two machines at the same resolution."""
    return f"{count} (primary {width}×{height}, {round(dpi * 100 / 96)}% scale)"


def _windows_displays() -> str:
    try:
        import ctypes

        user32 = ctypes.windll.user32
        count = user32.GetSystemMetrics(_SM_CMONITORS)
        width, height = user32.GetSystemMetrics(_SM_CXSCREEN), user32.GetSystemMetrics(_SM_CYSCREEN)
        dpi = user32.GetDpiForSystem() or 96
    except Exception:
        log.debug("could not read the displays", exc_info=True)
        return "unknown"
    return windows_display_text(count, width, height, dpi) if count else "unknown"


def _windows_native_machine() -> int | None:
    """The CPU's own architecture, which `platform.machine()` does not give: an x64 Flackey emulated on an
    Arm PC is told AMD64. That emulation is why everything there is slow (a first launch took minutes in
    the Arm test VM), so a report that hid it would send the reader looking for a bug that isn't one."""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        process, native = wintypes.USHORT(), wintypes.USHORT()
        if not kernel32.IsWow64Process2(kernel32.GetCurrentProcess(), ctypes.byref(process), ctypes.byref(native)):
            return None
    except Exception:                    # IsWow64Process2 is Windows 10 1709 and later
        log.debug("could not read the native architecture", exc_info=True)
        return None
    return native.value


def os_summary() -> str:
    if sys.platform == "win32":
        # `platform.platform()` on Windows is `Windows-10-10.0.22631-SP0`: right, but not how anyone
        # says it. The build number stays because it is what tells Windows 10 from 11 on a Python
        # that reports both as release "10".
        release, version, _, _ = platform.win32_ver()
        machine = platform.machine()
        if _windows_native_machine() == _IMAGE_FILE_MACHINE_ARM64 and machine.upper() != "ARM64":
            machine += ", emulated on Arm"
        return f"Windows {release} (build {version}, {machine})"
    mac = platform.mac_ver()[0]
    return f"macOS {mac} ({platform.machine()})" if mac else platform.platform()


def file_browser() -> str:
    """What the reporter calls the window the zip is shown in. Only the Mac and Windows have one name for it."""
    return {"mac": "Finder", "windows": "File Explorer"}.get(platform_name(), "your file manager")


def _drag_hint() -> str:
    where = file_browser()
    window = f"the {where} window Flackey opened" if where != "your file manager" \
        else "the window Flackey opened in your file manager"
    return f"If it's not attached yet, drag it in from {window}."


def _build_label() -> str:
    """"(Mac app)" for the packaged app, "(Windows app)" for the Windows one, "(from source)" otherwise."""
    if not getattr(sys, "frozen", False):
        return " (from source)"
    return " (Windows app)" if sys.platform == "win32" else " (Mac app)"


@dataclass
class ClientContext:
    """What only the page knows. Every field is checked on the way in: it ends up in an email and a zip, so
    a value that is not the shape it should be is dropped rather than passed along."""
    screen: str | None = None
    window: str | None = None
    display: str | None = None

    @classmethod
    def parse(cls, body: dict) -> ClientContext:
        def size(v) -> str | None:
            try:
                w, h = int(v[0]), int(v[1])
            except (TypeError, ValueError, IndexError, KeyError):
                return None
            return f"{w}×{h}" if 0 < w < 100_000 and 0 < h < 100_000 else None

        screen = SCREENS.get(str(body.get("screen") or ""))
        window = size(body.get("window"))
        display = size(body.get("display"))
        ratio = body.get("pixel_ratio")
        if display and isinstance(ratio, (int, float)) and 0 < ratio < 10:
            display = f"{display} @{ratio:g}x"
        return cls(screen=screen, window=window, display=display)


@dataclass
class Report:
    summary: list[tuple[str, str]]
    files: dict[str, str] = field(default_factory=dict)  # name in the zip -> redacted text
    diagnosis: str | None = None                          # a failure report's one line; None for a bug report

    @property
    def log_lines(self) -> int:
        # By name rather than "everything but report.txt": a failure report carries its rows as JSON too.
        return sum(text.count("\n") for name, text in self.files.items() if ".log" in name)


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _cut(text: str, chars: int | None = None) -> str:
    chars = LOG_TAIL_CHARS if chars is None else chars
    if len(text) <= chars:
        return text
    cut = text[-chars:]
    # Start on a whole record, and say that the start is not the start: the rest of a record cut in two says
    # nothing on its own. A log without dated records starts on a whole line.
    whole = RECORD_START_ANYWHERE.search(cut, cut.find("\n") + 1)
    return "[… earlier lines left out …]\n" + cut[whole.start() if whole else cut.find("\n") + 1:]


def _tail(path: Path) -> str | None:
    text = _read(path)
    return None if text is None else _cut(_log_without_bot_words(text))


def request_log(settings: Settings, failure: FailureRecord, tz: tzinfo | None = None) -> str:
    """Every rotated log, oldest first, narrowed to the one request. All of them rather than the newest two
    the bug report sends: a track that waited days for Soulseek has its first lines in a file long rotated,
    and the narrowing is what keeps reading all of them cheap to send."""
    start, end = window(failure.request)
    names = [f"{LOG_FILE}.{n}" for n in range(BACKUPS, 0, -1)] + [LOG_FILE]
    r = failure.request
    text = "".join(narrow_log(_log_without_bot_words(t), r.id, start, end, tz, own_links=(r.source_url, r.raw_text))
                   for t in (_read(settings.data_dir / n) for n in names) if t)
    return _cut(text) if text else "No log lines about this track are left: the log has moved on since.\n"


def _track_name(failure: FailureRecord) -> str:
    r, c = failure.request, failure.catalog
    if c is not None:
        return f"{c.artist} – {c.title} ({c.mix_name})"
    return f"{r.query_artist} – {r.query_title}" if r.query_artist and r.query_title else r.raw_text


def _connection_lines(settings: Settings, status) -> list[tuple[str, str]]:
    if not settings.telegram_configured:
        telegram = "not set up"
    elif not status.get("source_enabled", settings.source_enabled):
        telegram = "switched off"
    else:
        telegram = ("connected" if status.get("telegram_authorized", True)
                    else "not reachable" if status.get("telegram_unreachable") else "signed out")
    if not settings.soulseek_enabled:
        soulseek = "not set up"
    else:
        provider = status.get("lossless_provider") or {}
        soulseek = "connected" if provider.get("status") == "ok" else (provider.get("status") or "not connected")
    return [("Deezer bot (Telegram)", telegram), ("Soulseek", soulseek)]


def report_text(summary: list[tuple[str, str]], now: datetime, diagnosis: str | None,
                failure: FailureRecord | None, description: str, steps: str, redact: Redactor) -> str:
    """report.txt: the summary, the reporter's own words, and a failure's record."""
    if failure is None:
        lines = [f"Flackey bug report, {now:%Y-%m-%d %H:%M UTC}", ""]
    else:
        # The diagnosis first, so the file read on its own still answers what this is about.
        lines = [f"Flackey failure report, {now:%Y-%m-%d %H:%M UTC}", f"Diagnosis: {diagnosis}", ""]
    lines += [f"{k}: {v}" for k, v in summary]
    if description.strip():
        lines += ["", "What went wrong:", redact(description.strip())]
    if steps.strip():
        lines += ["", "What they were doing:", redact(steps.strip())]
    if failure is not None:
        lines += ["", redact(record_text(failure)).rstrip("\n")]
    return "\n".join(lines) + "\n"


@dataclass
class Shown:
    """The report as the dialog showed it when it opened, before any words were typed: what Send sends."""
    report: Report          # fitted for upload, report.txt without the reporter's words
    now: datetime
    failure: FailureRecord | None
    at: float               # time.monotonic() when it was shown

    def with_words(self, description: str, steps: str, redact: Redactor) -> Report:
        """The shown report plus the typed words in report.txt. Every other file is byte for byte what was
        shown: a log line written since is not in it."""
        files = dict(self.report.files)
        files["report.txt"] = report_text(self.report.summary, self.now, self.report.diagnosis, self.failure,
                                          description, steps, redact)
        return replace(self.report, files=files)


def build_report(settings: Settings, status, client: ClientContext, description: str = "",
                 steps: str = "", redact: Redactor | None = None,
                 now: datetime | None = None, failure: FailureRecord | None = None,
                 log_tz: tzinfo | None = None) -> Report:
    redact = redact or Redactor(known_secrets(settings))
    now = now or datetime.now(UTC)
    summary = [("Flackey", __version__ + _build_label()),
               ("System", os_summary()),
               ("Displays", display_summary())]
    if client.display:
        summary.append(("Screen size", client.display))
    if client.window:
        summary.append(("Window size", client.window))
    summary.append(("Was on", client.screen or "unknown"))
    summary += _connection_lines(settings, status)
    missing = missing_helpers()
    if missing:
        summary.append(("Missing helpers", ", ".join(missing)))
    if failure is not None:
        summary.append(("Failed track", _track_name(failure)))
    summary = [(k, redact(v)) for k, v in summary]
    diagnosis = diagnose(failure, redact) if failure is not None else None

    files: dict[str, str] = {"report.txt": report_text(summary, now, diagnosis, failure, description, steps, redact)}
    if failure is not None:
        rid = failure.request.id
        files[f"request-{rid}.json"] = redact(record_json(failure))
        files[f"request-{rid}.log"] = redact(request_log(settings, failure, log_tz))
        return Report(summary=summary, files=files, diagnosis=diagnosis)
    for name in LOG_NAMES:
        text = _tail(settings.data_dir / name)
        if text:
            files[name] = redact(text)
    return Report(summary=summary, files=files)


@dataclass
class Email:
    subject: str
    body: str
    url: str


def _compose_url(via: str, subject: str, body: str) -> str:
    # `quote`, not urlencode's default `quote_plus`: a mail app shows a `+` in a mailto: body as a `+`.
    if via == "mail":
        return f"mailto:{REPORT_TO}?" + urlencode({"subject": subject, "body": body}, quote_via=quote)
    return GMAIL_COMPOSE + "?" + urlencode({"view": "cm", "fs": "1", "to": REPORT_TO, "su": subject, "body": body},
                                           quote_via=quote)


def compose_email(report: Report, description: str, steps: str, zip_name: str, redact: Redactor,
                  via: str = "gmail") -> Email:
    """The email to the developer, written out, and the link that opens it: Gmail's compose page or a
    mailto: for whatever mail app the system uses. Only the summary and the reporter's own words go in; the
    log goes in the zip, which the reporter attaches by dragging. Each piece is redacted on its own rather
    than the finished body, whose email redaction would take the To address with it."""
    def cap(text: str, n: int) -> str:
        return cap_words(text.strip(), n)

    first = next((ln for ln in description.strip().splitlines() if ln.strip()), "Something went wrong")
    details = "\n".join(f"{k}: {v}" for k, v in report.summary)
    # A failure report leads with its diagnosis, subject and body alike, so the inbox triages it unopened.
    # The reporter's words are optional there: the diagnosis already says what went wrong.
    diagnosis = report.diagnosis
    attached = "this track's record and its log" if diagnosis else "the app log"
    # Shrink the reporter's text until the encoded URL fits; the whole of it is in report.txt regardless.
    limit = URL_TEXT_CHARS
    while True:
        if diagnosis:
            subject = "Flackey failure: " + cap(diagnosis, SUBJECT_CHARS)
            parts = [f"Diagnosis: {cap(diagnosis, limit)}"]
            if description.strip():
                parts += ["", cap(redact(description), limit)]
        else:
            subject = "Flackey bug: " + cap(redact(first), min(SUBJECT_CHARS, max(limit, 20)))
            parts = [cap(redact(description), limit)]
        if steps.strip():
            parts += ["", "What I was doing just before:", cap(redact(steps), limit)]
        parts += ["", "-- Details from Flackey --", details, "",
                  f"Attached: {zip_name} ({attached}, with personal details removed).",
                  _drag_hint()]
        body = "\n".join(parts)
        url = _compose_url(via, subject, body)
        if len(url) <= URL_MAX or limit <= 50:
            return Email(subject=subject, body=body, url=url)
        limit //= 2


def zip_bytes(report: Report) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for name, text in report.files.items():
            zf.writestr(name, text)
    return buf.getvalue()


def fit_for_upload(report: Report, limit: int | None = None) -> Report:
    """`report` with its logs cut from the front, the biggest first, until its zip fits the server's cap. Only
    ever less than the full report, never more, and the preview is built through here too, so what the reporter
    reviews is what goes. A log is not cut below MIN_LOG_CHARS: a report that still does not fit goes as is."""
    limit = UPLOAD_MAX if limit is None else limit
    files = dict(report.files)
    while len(zip_bytes(replace(report, files=files))) > limit:
        logs = [n for n in files if ".log" in n and len(files[n]) > MIN_LOG_CHARS]
        if not logs:
            break
        name = max(logs, key=lambda n: len(files[n]))
        files[name] = _cut(files[name], max(MIN_LOG_CHARS, len(files[name]) // 2))
    return report if files == report.files else replace(report, files=files)


def collector_target() -> tuple[str, str | None] | None:
    """(the Flackey server's address, the release key) when this copy may send a report there, else None.

    The same address and key the usage-stats client was given -- a release build's own HTTPS collector, or a
    collector on this computer for development (`telemetry.client.local_url`) -- but not its opt-in: a report
    is sent only because the reporter pressed Send. None when stats are switched off for this computer
    (`FLACKEY_TELEMETRY=off`), in the local demo (which never sends), and in a build with no collector."""
    t = usage.current()
    if t is None or t.mode != "on" or t.url is None:
        return None
    return t.url, t.key


@dataclass
class Upload:
    sent: bool
    reference: str | None = None   # the first 8 characters of the server's id for the report
    error: str | None = None       # why it did not go, in words for the reporter


async def upload(data: bytes, url: str, key: str | None) -> Upload:
    """Send one report zip, once. Only an answer that says it was stored counts as sent: a refusal, an error
    page from something in between, or no answer at all is reported back, never retried."""
    headers = {"Content-Type": "application/zip"}
    if key:
        headers["X-Flackey-Key"] = key
    try:
        async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT, transport=UPLOAD_TRANSPORT) as http:
            r = await http.post(url + UPLOAD_PATH, content=data, headers=headers)
    except httpx.HTTPError as e:
        # The class only, never the address or the key.
        log.warning("bug report not sent to the Flackey server: %s", type(e).__name__)
        return Upload(False, error="Couldn't reach the Flackey server")
    if not 200 <= r.status_code < 300:
        log.warning("bug report not sent to the Flackey server: HTTP %d", r.status_code)
        return Upload(False, error=f"The Flackey server didn't take it (HTTP {r.status_code})")
    try:
        answer = r.json()
    except ValueError:
        answer = None
    rid = answer.get("id") if isinstance(answer, dict) and answer.get("stored") is True else None
    if not isinstance(rid, str) or not re.fullmatch(r"[0-9a-fA-F-]{8,36}", rid):
        log.warning("bug report not sent: the Flackey server answered HTTP %d without storing it", r.status_code)
        return Upload(False, error="The Flackey server did not keep it")
    reference = rid[:8].lower()
    log.info("bug report sent to the Flackey server: %s", reference)
    return Upload(True, reference=reference)


def write_zip(report: Report, folder: Path, now: datetime | None = None) -> Path:
    now = now or datetime.now(UTC)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{REPORT_PREFIX}{now:%Y%m%d-%H%M%S}.zip"
    path.write_bytes(zip_bytes(report))
    # Old reports are the log as it was then, sitting in the data folder for nobody: keep the newest few,
    # so "Show the file again" still works for the last one and the folder does not grow forever.
    for old in sorted(folder.glob(f"{REPORT_PREFIX}*.zip"))[:-KEEP_REPORTS]:
        try:
            old.unlink()
        except OSError:
            log.debug("could not remove an old bug report %s", old, exc_info=True)
    return path


def latest_zip(folder: Path) -> Path | None:
    found = sorted(folder.glob(f"{REPORT_PREFIX}*.zip"))
    return found[-1] if found else None


def router(settings: Settings, status, opener: Callable[[Path], None] = reveal_path,
           store: Store | None = None, api_token: str | None = None) -> APIRouter:
    r = APIRouter(prefix="/api/bug-report")
    folder = settings.data_dir / REPORT_DIR

    def failure_for(body: dict) -> FailureRecord | None:
        """The request a failure report is about, read here on the event loop rather than in `build`'s
        thread, so the store is only ever asked from the thread every other route asks it from."""
        rid = body.get("request_id")
        if rid is None:
            return None
        # Bounded as well as typed: SQLite's integers are 64-bit, and a larger one is an OverflowError, not a miss.
        if store is None or isinstance(rid, bool) or not isinstance(rid, int) or not 0 < rid < 2**63:
            raise HTTPException(400, "That is not a track Flackey knows.")
        try:
            return load_failure(store, rid)
        except KeyError:
            raise HTTPException(404, "That track is no longer in the list.")

    shown: OrderedDict[str, Shown] = OrderedDict()

    def show(body: dict, failure: FailureRecord | None) -> tuple[str, Shown]:
        now = datetime.now(UTC)
        report = build_report(settings, status, ClientContext.parse(body), "", "",
                              Redactor(known_secrets(settings, api_token)), now=now, failure=failure)
        snap = Shown(fit_for_upload(report), now, failure, time.monotonic())
        pid = secrets.token_urlsafe(16)
        shown[pid] = snap
        while len(shown) > SHOWN_MAX:
            shown.popitem(last=False)
        return pid, snap

    def shown_for(body: dict) -> Shown | None:
        snap = shown.get(str(body.get("preview_id") or ""))
        if snap is None or time.monotonic() - snap.at > SHOWN_TTL_S:
            return None
        return snap

    def build(body: dict, failure: FailureRecord | None) -> tuple[Report, Redactor, str, str]:
        description = str(body.get("description") or "")
        steps = str(body.get("steps") or "")
        redact = Redactor(known_secrets(settings, api_token))
        report = build_report(settings, status, ClientContext.parse(body), description, steps, redact,
                              failure=failure)
        # The preview, the upload and the email's zip are all this one fitted report.
        return fit_for_upload(report), redact, description, steps

    @r.post("/preview")
    async def preview(body: dict) -> dict:
        """What would be sent, kept under `preview_id` so Send sends exactly this (plus the typed words). A POST
        because the page's context is a body."""
        pid, snap = await asyncio.to_thread(show, body, failure_for(body))
        report = snap.report
        return {"preview_id": pid, "summary": [[k, v] for k, v in report.summary],
                "files": [{"name": n, "text": t} for n, t in report.files.items()],
                "log_lines": report.log_lines, "diagnosis": report.diagnosis,
                "server": collector_target() is not None}

    @r.post("/upload")
    async def send_to_server(body: dict, request: Request) -> dict:
        """The reporter pressed Send: the report goes to the Flackey server, once. The zip is saved first, so
        whatever happens to the send the reporter still has it, and the page offers their email when it did not
        go. Never opens a window: on success there is nothing left to do."""
        from_the_app(request)
        snap = shown_for(body)
        if snap is None:
            raise HTTPException(409, "Close this window and open Report a problem again to review the report.")
        description, steps = str(body.get("description") or ""), str(body.get("steps") or "")
        if snap.failure is None and not description.strip():
            raise HTTPException(400, "Say a few words about what went wrong first.")
        report = snap.with_words(description, steps, Redactor(known_secrets(settings, api_token)))
        try:
            path = await asyncio.to_thread(write_zip, report, folder)
            data = await asyncio.to_thread(path.read_bytes)
        except OSError as e:
            log.warning("could not write the bug report: %s", e)
            raise HTTPException(500, "Could not save the report file. Try again.")
        target = collector_target()
        if target is None:
            return {"sent": False, "file": path.name, "error": "This copy of Flackey can't send reports itself"}
        result = await upload(data, *target)
        return {"sent": result.sent, "file": path.name, "reference": result.reference, "error": result.error}

    @r.post("")
    async def send(body: dict, request: Request) -> dict:
        from_the_app(request)
        failure = failure_for(body)
        if failure is None and not str(body.get("description") or "").strip():
            raise HTTPException(400, "Say a few words about what went wrong first.")
        snap = shown_for(body)
        def about(f: FailureRecord | None) -> int | None:
            return None if f is None else f.request.id
        if snap is not None and about(snap.failure) != about(failure):
            snap = None  # shown for another report: build this one fresh
        if snap is not None:
            # The email's zip is the shown report too, when the page has one.
            description, steps = str(body.get("description") or ""), str(body.get("steps") or "")
            redact = Redactor(known_secrets(settings, api_token))
            report = snap.with_words(description, steps, redact)
        else:
            report, redact, description, steps = await asyncio.to_thread(build, body, failure)
        try:
            path = await asyncio.to_thread(write_zip, report, folder)
        except OSError as e:
            log.warning("could not write the bug report: %s", e)
            raise HTTPException(500, "Could not save the report file. Try again.")
        via = body.get("via") if body.get("via") in VIA else "gmail"
        email = compose_email(report, description, steps, path.name, redact, via)
        log.info("bug report written: %s", path.name)
        # Both best effort: the response carries the address, the message and the file name, so a machine
        # where either cannot open (the browser build, a Linux box) can still send it by hand.
        try:
            opener(path)
        except Exception:
            log.warning("could not show the bug report in %s", file_browser(), exc_info=True)
        try:
            open_url(email.url)
        except Exception:
            log.warning("could not open an email for the bug report", exc_info=True)
        return {"ok": True, "file": path.name, "to": REPORT_TO,
                "subject": email.subject, "body": email.body}

    @r.post("/reveal")
    async def reveal(request: Request) -> dict:
        from_the_app(request)
        path = latest_zip(folder)
        if path is None:
            raise HTTPException(404, "The report file is no longer there. Send the report again.")
        opener(path)
        return {"ok": True}

    return r
