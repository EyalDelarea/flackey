"""The bug-report redactor stays fast on long unbroken runs, and masks exactly what it masked before.

Code scanning (alerts #25, #26, #27) found that `_PASSWORD_REST`, `_KEY_VALUE` and `_EMAIL` -- and, unflagged,
`_URL_USERINFO` -- could start a match at every position inside a long run of name-like characters, so their
cost grew with the square of the run's length. A peer's file name at the length cap, stored in a pick report,
was enough to freeze the app for seconds per name when the report dialog opened."""

import random
import re
import time
from pathlib import PurePosixPath

import pytest

from flackey.web import report
from flackey.web.report import Redactor

HOME = PurePosixPath("/Users/someone")

# The four patterns as they were before the fix, kept here so the new ones can be held to the same output.
OLD_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
OLD_KEY_VALUE = re.compile(r"(?i)(?<![A-Za-z0-9])([\w-]*(?:api[_-]?hash|api[_-]?key|password|passwd|token|secret|"
                           r"(?:secret|private|access)[_-]?key|authorization))([\"']?\s*[:=]\s*)(\"[^\"\n]*\"|"
                           r"'[^'\n]*'|(?:(?:bearer|basic|digest|token)\s+)?[^\s\"',;}]+)")
OLD_PASSWORD_REST = re.compile(r"(?i)(?<![A-Za-z0-9])([\w-]*(?:password|passwd|passphrase))([\"']?\s*[:=]\s*)"
                               r"(?![\"'])([^\n,;}]+)")
OLD_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@")

RUN = 20_000
# Each shape is one unbroken run with no separator a match could stop at. Before the fix the slowest of
# these took tens of seconds on the whole redactor.
SHAPES = {
    "underscores": "_" * RUN,
    "hyphens": "-" * RUN,
    "letters": "a" * RUN,
    "non-latin letters": "ж" * RUN,
    "accented letters": "é" * RUN,
    "dotted": "a." * (RUN // 2),
    "hyphenated": "a-" * (RUN // 2),
    "plus signs": "a+" * (RUN // 2),
    "digits": "1" * RUN,
}


@pytest.mark.parametrize("text", SHAPES.values(), ids=SHAPES.keys())
def test_the_redactor_is_fast_on_a_long_unbroken_run(text):
    r = Redactor(["hunter2secret"], home=HOME, users=["someone"])
    start = time.perf_counter()
    r(text)
    assert time.perf_counter() - start < 1.0


@pytest.mark.parametrize("pattern", ["_EMAIL", "_KEY_VALUE", "_PASSWORD_REST", "_URL_USERINFO"])
@pytest.mark.parametrize("text", SHAPES.values(), ids=SHAPES.keys())
def test_each_fixed_pattern_is_fast_on_a_long_unbroken_run(pattern, text):
    start = time.perf_counter()
    getattr(report, pattern).sub("x", text)
    assert time.perf_counter() - start < 0.5


def test_a_pick_report_full_of_capped_file_names_redacts_quickly():
    """The realistic route: a peer answers a search with names at the 1,024-character cap."""
    r = Redactor([], home=HOME, users=["someone"])
    names = "\n".join(f'"filename": "{"_" * 1000}{i}.flac"' for i in range(200))
    start = time.perf_counter()
    r(names)
    assert time.perf_counter() - start < 2.0


# ---- the output does not change ---------------------------------------------------------------

NORMAL = [
    ("opened /Users/someone/Music/Flackey/track.flac and /Users/bob/Downloads/x.mp3",
     "opened ~/Music/Flackey/track.flac and /Users/<user>/Downloads/x.mp3"),
    ("user someone ran it; drive /Volumes/My Disk/Music/a.flac",
     "user <user> ran it; drive /Volumes/<drive>/Music/a.flac"),
    ("fetch https://dj:hunter2@example.com/path and ftp://anon@files.example.org/",
     "fetch https://<redacted>@example.com/path and ftp://<redacted>@files.example.org/"),
    ("glued 1.http://u:p@host.example/x", "glued 1.http://<redacted>@host.example/x"),
    ("mail eyal.d+flackey@example.co.uk or a+b@x.io+c@y.io", "mail <email> or <email><email>"),
    ('telegram_api_hash=abc123def456 access_token: "tok en" Authorization: Bearer abcdefghijk',
     'telegram_api_hash=<redacted> access_token: "<redacted>" Authorization: <redacted>'),
    ("password: my pass phrase, next", "password: <redacted>, next"),
    ("slskd_password=letmein; api-key='k1' secret_key:zzz",
     "slskd_password=<redacted>; api-key='<redacted>' secret_key:<redacted>"),
    ("my_password = hunter3", "my_password = <redacted>"),
    ("ñandú_token=xyz and Ωpassword=qq", "ñandú_token=<redacted> and Ωpassword=<redacted>"),
]


@pytest.mark.parametrize(("line", "expected"), NORMAL)
def test_redaction_of_normal_text_is_unchanged(line, expected):
    assert Redactor(["hunter2secret"], home=HOME, users=["someone"])(line) == expected


# Small alphabets built from the pieces each pattern looks for, so most strings hold a near-match.
_KEY_ALPHABET = list("ab_-:= \"',;}\n") + ["password", "passwd", "passphrase", "token", "secret", "api_key",
                                          "apihash", "access-key", "authorization", "bearer ", "ж", "1"]
_EMAIL_ALPHABET = list("ab1._+-@ ж")
_URL_ALPHABET = list("ab1.+-:/@ ж") + ["http", "://"]


def _random_texts(pieces: list[str], count: int, seed: int) -> list[str]:
    rng = random.Random(seed)
    return ["".join(rng.choice(pieces) for _ in range(rng.randint(1, 16))) for _ in range(count)]


@pytest.mark.parametrize(("name", "old"), [("_KEY_VALUE", OLD_KEY_VALUE), ("_PASSWORD_REST", OLD_PASSWORD_REST)])
def test_the_key_value_patterns_redact_exactly_as_before(name, old):
    new = getattr(report, name)
    for text in _random_texts(_KEY_ALPHABET, 20_000, seed=1):
        assert new.sub(report._redact_value, text) == old.sub(report._redact_value, text), text


def test_the_email_pattern_redacts_exactly_as_before():
    for text in _random_texts(_EMAIL_ALPHABET, 20_000, seed=2):
        assert report._EMAIL.sub("<email>", text) == OLD_EMAIL.sub("<email>", text), text


def test_the_url_userinfo_pattern_never_redacts_less_than_before():
    """It may take a little more -- a userinfo the old pattern missed -- but never leaves in one it took."""
    for text in _random_texts(_URL_ALPHABET, 20_000, seed=3):
        # Each old match removed a userinfo from its `://` to its `@`; the new one removes the same span.
        taken_before = {(m.end(1) - 3, m.end()) for m in OLD_URL_USERINFO.finditer(text)}
        taken_now = {m.span() for m in report._URL_USERINFO.finditer(text)}
        assert taken_before <= taken_now, text
