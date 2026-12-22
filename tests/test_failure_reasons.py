"""What was blocked or failed, as fixed codes only (owner, 2026-11-16: "if something is blocked, I want to
know what and why"). Codes come from exception types, HTTP statuses and outcome codes; never from a message,
a title, a URL or anything a peer or a site wrote."""
import errno
import json

import httpx
import pytest

from flackey.source.base import SourceError, SourceNotFound, SourceTimeout, SourceUnauthorized
from flackey.telemetry.schema import SCHEMA_PATH
from flackey.worker import usage

SCHEMA = json.loads(SCHEMA_PATH.read_text())


def test_every_code_the_app_can_send_is_in_the_schema_enum():
    port = {"port_not_mapped", "port_blocked", "port_check_failed"}      # what only a source can be (app.py)
    for event, field, extra in (("request_finished", "failure_reason", set()), ("source_status_changed", "reason", port)):
        assert set(usage.REASONS) | extra == set(SCHEMA["events"][event][field]["enum"]), (event, field)
    assert set(usage.OUTCOME_REASON.values()) <= set(usage.REASONS)
    assert usage.outcome_reason("no_pick", no_results=True) == "no_results"
    assert usage.outcome_reason("no_pick") == "no_pick"
    assert usage.outcome_reason("something new") == "unknown"


@pytest.mark.parametrize(("exc", "code"), [
    (SourceUnauthorized("bot wants a login for /Users/me"), "not_logged_in"),
    (SourceNotFound("Nothing for Astral Projection"), "no_results"),
    (SourceTimeout("x"), "timeout"),
    (SourceError("x"), "source_error"),
    (httpx.ConnectTimeout("x"), "timeout"),
    (httpx.ConnectError("x"), "network"),
    (OSError(errno.ENOSPC, "No space left on /Volumes/DJ"), "disk_full"),
    (PermissionError(errno.EACCES, "/Users/me/Music"), "filesystem"),
    (KeyError("/Users/me/Music/secret.aiff"), "internal_error"),
    (RuntimeError("anything at all"), "internal_error"),
])
def test_an_exception_becomes_a_code_by_its_type_never_its_message(exc, code):
    assert usage.reason_of(exc) == code
    assert usage.reason_of(exc) in usage.REASONS


def test_a_status_error_is_coded_by_its_status():
    req = httpx.Request("GET", "https://example.invalid/secret-track")
    for status, code in ((403, "http_403"), (429, "http_429"), (502, "http_5xx"), (404, "http_other")):
        exc = httpx.HTTPStatusError("boom", request=req, response=httpx.Response(status, request=req))
        assert usage.reason_of(exc) == code
