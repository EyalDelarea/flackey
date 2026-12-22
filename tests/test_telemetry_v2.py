"""Usage stats, schema 2: macOS 27, a collector that is behind, and the codes v1 never sent."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from telethon.errors import FloodWaitError, MessageIdInvalidError, UnauthorizedError

from flackey import app, telemetry
from flackey.attempts import AttemptRecorder, download_s
from flackey.config import Settings
from flackey.deezer import DeezerError
from flackey.models import Candidate, Query, Rejection, Verdict
from flackey.source import deezer_bot
from flackey.source.base import SourceError
from flackey.source.deezer_bot import DeezerBotSource
from flackey.source.slskd import SlskdClient, SoulseekProvider
from flackey.store import Store
from flackey.telemetry.client import (
    MAX_OUTBOX_EVENTS,
    OUTBOX,
    SCHEMAS_TTL_S,
    Telemetry,
    envelope_platform,
)
from flackey.telemetry.schema import schema
from flackey.web.telegram import router as telegram_router
from flackey.worker import usage

MAC27 = {"os": "macos", "os_major": "27", "arch": "arm64"}


class Server:
    """A collector that takes the schemas in `accepted`; `answer` overrides GET /v1/schemas."""

    def __init__(self, *accepted: int, answer: httpx.Response | Exception | None = None):
        self.accepted, self.answer, self.asked, self.batches = list(accepted), answer, 0, []
        self.batch_answer: httpx.Response | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        import gzip
        if request.url.path == "/v1/schemas":
            self.asked += 1
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer or httpx.Response(200, json={"accepted": self.accepted})
        self.batches.append(json.loads(gzip.decompress(request.content)))
        if self.batch_answer is not None:
            return self.batch_answer
        if self.batches[-1]["schema"] not in self.accepted:
            return httpx.Response(400, json={"error": "invalid", "field": "schema"})
        return httpx.Response(202, json={})


def client(tmp_path: Path, now: list[float] | None = None, **kw) -> Telemetry:
    now = now or [1_000_000.0]
    kw = {"url": "http://127.0.0.1:9", "platform_fields": MAC27, "channel": "checkout", "version": "0.8.6",
          "interval_s": 900, "clock": lambda: now[0], **kw}
    return Telemetry(tmp_path / "usage", **kw)


def tick(t: Telemetry, server: Server) -> None:
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as http:
            await t.tick(http)
    asyncio.run(go())


def pending(t: Telemetry, event: str) -> list[dict]:
    return [e for e in t.snapshot()["pending"] if e["event"] == event]


@pytest.fixture
def stats(tmp_path):
    """Usage stats on, with a clock the test moves."""
    now = [1_000_000.0]
    t = client(tmp_path, now)
    t.opt_in()
    telemetry.install(t)
    yield t, now
    telemetry.uninstall()


# -- macOS 27 ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("version", ["26.4", "27.2.1", "28.0", "31.1"])
def test_a_mac_from_27_on_can_be_asked_and_nothing_is_switched_on(tmp_path, monkeypatch, version):
    monkeypatch.setattr("flackey.telemetry.client.sys.platform", "darwin")
    monkeypatch.setattr("flackey.telemetry.client.platform.mac_ver", lambda: (version, ("", "", ""), "arm64"))
    fields = envelope_platform()
    assert fields["os_major"] == version.split(".")[0]
    d = client(tmp_path, platform_fields=fields).describe()
    assert d["available"] and not d["enabled"] and not d["asked"]


def test_an_earlier_no_stays_a_no_on_macos_27(tmp_path):
    d = client(tmp_path, asked=True).describe()
    assert d["available"] and d["asked"] and not d["enabled"]


@pytest.mark.parametrize("major", ["", "9", "27.2", "100", "27\n", "x7"])
def test_only_a_two_digit_major_version_passes(major):
    assert not schema().common["os_major"].ok(major)


# -- a collector that does not know the schema ------------------------------------------------------------------

def test_a_v2_batch_goes_out_once_the_collector_says_it_takes_v2(tmp_path):
    now = [1_000_000.0]
    t, server = client(tmp_path, now), Server(1, 2)
    t.opt_in()
    tick(t, server)
    assert server.asked == 0                     # nothing to send, nothing asked
    t.emit("app_started")
    t._next_send = 0
    tick(t, server)
    assert server.asked == 1 and server.batches[0]["schema"] == 2
    assert server.batches[0]["events"][0]["os_major"] == "27"
    for wait, asked in ((SCHEMAS_TTL_S - 1, 1), (2, 2)):          # trusted for five minutes
        now[0] += wait
        t.emit("app_started")
        t._next_send = 0
        tick(t, server)
        assert server.asked == asked


@pytest.mark.parametrize("server", [
    Server(1), Server(3, 4), Server(answer=httpx.Response(404, text="Not Found")), Server(answer=httpx.Response(503)),
    Server(answer=httpx.Response(200, html="<html>sign in</html>")), Server(answer=httpx.Response(200, json=[2])),
    Server(answer=httpx.Response(200, json={"accepted": "2"})), Server(answer=httpx.ConnectError("down")),
], ids=["v1-only", "too-new", "404", "503", "portal", "list", "string", "no-network"])
def test_a_collector_that_does_not_take_v2_gets_nothing_and_nothing_is_lost(tmp_path, server):
    now = [1_000_000.0]
    t = client(tmp_path, now)
    t.opt_in()
    t.emit("app_started")
    server.asked = 0
    for _ in range(12 * 60):                     # an hour of 5-second ticks
        tick(t, server)
        now[0] += 5
    assert server.batches == [] and 1 <= server.asked <= 4       # asked on the backoff, not in a loop
    assert len(t._outbox_lines()) == 1 and t._dropped == 0
    assert t.last_send["status"] == "failed"
    now[0] += 7 * 3600                           # the collector is updated: the same event arrives
    ready = Server(1, 2)
    tick(t, ready)
    assert [len(b["events"]) for b in ready.batches] == [1] and ready.batches[0]["dropped"] == 0
    assert t._outbox_lines() == []


DEEP = "[" * 200_000


@pytest.mark.parametrize("answer", [
    httpx.Response(200, text=DEEP), httpx.Response(503, headers={"Retry-After": "²".encode()}),
    httpx.Response(503, headers={"Retry-After": "Mon, 01 Jan 0001 00:00:00 +2300"}),
    httpx.Response(503, headers={"Retry-After": "9" * 400}), RuntimeError("anything at all"),
], ids=["deep", "superscript", "year-1", "huge", "raises"])
@pytest.mark.parametrize("to", ["schemas", "batch"])
def test_no_answer_makes_the_sender_ask_every_tick(tmp_path, to, answer):
    now = [1_000_000.0]
    t, server, asked = client(tmp_path, now), Server(1, 2), []
    t.opt_in()
    t.emit("app_started")

    def hostile(request):
        if request.url.path != f"/v1/{to}":
            return server(request)
        asked.append(now[0])
        if isinstance(answer, Exception):
            raise answer
        return answer
    for _ in range(12 * 60):
        tick(t, hostile)
        now[0] += 5
    assert 1 <= len(asked) <= 4
    if to == "schemas" or answer.__class__ is RuntimeError or answer.status_code != 200:
        assert len(t._outbox_lines()) == 1 and t._dropped == 0


def test_a_batch_refused_for_its_schema_is_kept_not_counted_and_asked_about_again(tmp_path):
    """An old pod during a rollout: /v1/schemas said 2, the pod that got the batch did not know it."""
    now = [1_000_000.0]
    t, server = client(tmp_path, now), Server(1, 2)
    t.opt_in()
    t.emit("app_started")
    server.batch_answer = httpx.Response(400, json={"error": "invalid", "field": "schema"})
    tick(t, server)
    assert len(server.batches) == 1 and len(t._outbox_lines()) == 1 and t._dropped == 0
    assert t._next_send >= now[0] + 900
    server.batch_answer = None
    now[0] = t._next_send
    tick(t, server)
    assert server.asked == 2 and len(server.batches) == 2 and t._outbox_lines() == []


def test_an_opt_out_while_the_collector_is_asked_sends_nothing(tmp_path):
    t, server = client(tmp_path), Server(1, 2)
    t.opt_in()
    t.emit("app_started")

    def ask_then_out(request):
        if request.url.path == "/v1/schemas":
            t.opt_out()
        return server(request)
    tick(t, ask_then_out)
    assert server.batches == []


def test_an_event_an_older_version_left_behind_goes_out_in_a_v2_batch(tmp_path):
    t, server = client(tmp_path), Server(1, 2)
    t.opt_in()
    old = {"event": "app_started", "session_id": t.session_id, "seq": 0, "event_date": "2026-11-30",
           "app_version": "0.8.5", "os": "macos", "os_major": "26", "arch": "arm64", "channel": "packaged"}
    (t.data_dir / OUTBOX).write_text(json.dumps(old) + "\n")
    tick(t, server)
    assert server.batches[0]["events"] == [old]


def test_events_lost_while_waiting_are_counted_across_a_restart_and_reported_once(tmp_path):
    t = client(tmp_path)
    t.opt_in()
    for _ in range(MAX_OUTBOX_EVENTS + 30):
        t.emit("app_started")
        if len(t._queue) >= 400:
            t._flush()
    t._flush()
    assert t._dropped == 30
    t.end_session()
    again = client(tmp_path, enabled=True, install_id=t.install_id, install_secret=t.install_secret)
    again.start_session()
    server = Server(1, 2)
    tick(again, server)
    assert server.batches[0]["dropped"] == 20 and again._dropped == 0        # the bucket's lower edge
    third = client(tmp_path, enabled=True, install_id=t.install_id, install_secret=t.install_secret)
    third.start_session()
    assert third._dropped == 0


# -- why a file was refused --------------------------------------------------------------------------------------

def _summary(edge="none", quant="clean", tier="reject", fmt="flac", rate=44_100, hz=16_000, **kw) -> dict:
    return {"version": "2.0", "tier": tier, "reason": "Secret Artist - Secret Title", "fmt": fmt, "sample_rate": rate,
            "edge": {"finding": edge, "edge_hz": hz}, "quant": {"finding": quant, "codec": "mp3", "z": 9.0},
            "integrity": {"checked": [], "failed": None}, "container": {}, **kw}


@pytest.mark.parametrize(("s", "code"), [
    (_summary("unambiguous"), "edge_unambiguous"),
    (_summary("unambiguous", tier="unverified", hz=19_500), "edge_ambiguous"),   # demoted by `decide`
    (_summary("unambiguous", "partial", "unverified", hz=19_500), "quant_partial"),
    (_summary("unambiguous", hz=19_500), "edge_ambiguous"),                      # "legacy": the old rule's reject
    (_summary("unambiguous", hz=18_999), "edge_unambiguous"),
    (_summary("unambiguous", "weak", hz=19_500), "edge_unambiguous"),            # traces agree: not demoted
    (_summary("ambiguous", "weak"), "edge_and_quant_weak"),
    (_summary("ambiguous", tier="unverified"), "edge_ambiguous"),
    (_summary(quant="strong"), "quant_strong"), (_summary(quant="weak", tier="unverified"), "quant_weak"),
    (_summary("insufficient", tier="unverified"), "insufficient"),
    (_summary("unambiguous", rate=22_050), "sample_rate_low"),
    (_summary("unambiguous", fmt="mp3"), "mp3_edge_low"),
    (_summary("ambiguous", tier="unverified", fmt="mp3"), "mp3_edge_short"),
    (_summary(), "unclassified"), (_summary(fmt="mp3"), "unclassified"),
    (_summary("unambiguous", tier="clear"), "clear"),
    ({"tier": "reject", "error": "ValueError: /Users/me/Secret Title.flac"}, "detector_crashed"),
])
def test_every_refusal_has_a_code(stats, s, code):
    t, _ = stats
    v = Verdict(s["tier"] != "reject", s.get("fmt", "flac"), 900, 0, s.get("reason", ""), tier=s["tier"], analysis=s)
    usage.quality_check(1, v, s, route="soulseek", rule="tiers", run_s=1)
    (ev,) = pending(t, "quality_check")
    assert ev["reason_code"] == code and "Secret" not in json.dumps(ev)


@pytest.mark.parametrize(("fmt", "analysis", "code"), [
    ("mp3", None, "mp3_bitrate_low"), ("ogg", None, "unsupported_format"), ("Secret Title", None, "unsupported_format"),
    ("flac", {"version": "2.0", "error": "boom", "legacy": {}}, "detector_crashed"),      # the old rule, no tier
])
def test_a_refusal_without_a_summary_still_has_a_code(stats, fmt, analysis, code):
    t, _ = stats
    usage.quality_check(1, Verdict(False, fmt, 128, 0, "x", analysis=analysis), None, route="telegram", rule="tiers",
                        run_s=1)
    (ev,) = pending(t, "quality_check")
    assert ev["reason_code"] == code and "Secret" not in json.dumps(ev)


def test_a_refusal_stored_before_the_summary_named_its_format_is_read_off_the_kept_file():
    s = _summary("unambiguous")
    del s["fmt"], s["sample_rate"]
    r = Rejection(1, 1, "x", 320, 15_000, None, "", audio_path="/x/Secret.mp3", analysis=json.dumps(s))
    assert usage.refusal_fields(r)["reason_code"] == "mp3_edge_low"


# -- the transfer alone -------------------------------------------------------------------------------------------

def _ev(t_ms, event, **detail):
    return {"t_ms": t_ms, "event": event, "detail": detail}


def test_download_time_is_first_byte_to_completed_of_the_last_pick():
    first = [_ev(0, "enqueue", pick=1), _ev(90_000, "first_byte", pick=1), _ev(100_000, "completed", pick=1)]
    assert download_s(first) == 10
    second = [*first, _ev(110_000, "enqueue", pick=2), _ev(120_000, "first_byte", pick=2)]
    assert download_s(second) is None                      # the last pick never finished
    assert download_s([*second, _ev(121_000, "completed", pick=2)]) == 1
    race = [_ev(0, "enqueue", pick=1), _ev(5, "enqueue", pick=2), _ev(1000, "first_byte", pick=2),
            _ev(2000, "first_byte", pick=1), _ev(9000, "race_lost", pick=2), _ev(9000, "completed", pick=1)]
    assert download_s(race) == 7
    assert download_s([]) is None and download_s(first[:2]) is None


def test_an_attempt_sends_the_transfer_beside_the_whole_attempt(stats, tmp_path):
    t, _ = stats
    ms = [0.0]
    store = Store(tmp_path / "s.db")
    from flackey.models import RequestKind
    rec = AttemptRecorder(store, tmp_path / "raw", store.add_request("q", RequestKind.TEXT), "soulseek", "Secret",
                          clock=lambda: ms[0])
    rec.event("enqueue", pick=1, peer="secretpeer", file="Secret.flac", size=30_000_000)
    ms[0] = 400
    rec.event("first_byte", pick=1)
    ms[0] = 410
    rec.event("completed", pick=1)
    ms[0] = 500
    rec.finish("filed")
    (ev,) = pending(t, "lossless_attempt_finished")
    assert (ev["download_time"], ev["transfer_time"]) == ("5-15s", "5-15m") and "ecret" not in json.dumps(ev)


# -- why a source is down, and its state at launch ----------------------------------------------------------------

def _settings(**kw):
    return SimpleNamespace(**{"source_enabled": True, "telegram_configured": True, "soulseek_enabled": True,
                              "telegram_skipped": False, **kw})


def _health(handler) -> dict:
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await SoulseekProvider(SlskdClient("http://x", "k", http), Path("/tmp")).health()
    return asyncio.run(go())


def _raise(e):
    def handler(_r):
        raise e
    return handler


@pytest.mark.parametrize(("handler", "state", "reason"), [
    (_raise(httpx.ReadTimeout("t")), "unreachable", "timeout"),
    (_raise(httpx.ConnectError("c")), "unreachable", "unavailable"),
    (lambda r: httpx.Response(502), "unreachable", "http_5xx"), (lambda r: httpx.Response(401), "unreachable", "http_other"),
    (lambda r: httpx.Response(200, json={"server": {"isLoggedIn": False}}), "not_logged_in", "not_logged_in"),
    (lambda r: httpx.Response(200, json={"server": {"isLoggedIn": True}}), "ok", None),
])
def test_why_soulseek_is_down(handler, state, reason):
    assert app.soulseek_health(_settings(), {"lossless_provider": _health(handler)}) == (state, reason)


def test_why_telegram_is_down_and_a_source_not_in_use_says_nothing():
    down = {"telegram_authorized": False}
    assert app.telegram_health(_settings(), down) == ("signed_out", "not_logged_in")
    gone = {**down, "telegram_unreachable": True}
    assert app.telegram_health(_settings(), {**gone, "telegram_unreachable_reason": "timeout"}) == ("unreachable", "timeout")
    assert app.telegram_health(_settings(), gone) == ("unreachable", "unknown")
    assert app.telegram_health(_settings(source_enabled=False), gone) == (None, None)
    assert app.telegram_health(_settings(telegram_configured=False), gone) == (None, None)
    assert app.soulseek_health(_settings(soulseek_enabled=False), {}) == (None, None)
    assert app.soulseek_health(_settings(), {}) == ("unreachable", "unknown")


async def test_connect_telegram_says_why_in_a_code(monkeypatch):
    class Client:
        def __init__(self, act):
            self.connect = act

        async def disconnect(self):
            pass

    async def hang():
        await asyncio.sleep(60)

    async def refuse():
        raise OSError("secret-host.example")

    monkeypatch.setattr(app.telegram, "CONNECT_TIMEOUT_S", 0.01)
    codes = []
    for act in (hang, refuse):
        assert await app.connect_telegram(Client(act), codes.append) is None
    assert codes == ["timeout", "network"]


def _launch(stats, settings, status, at=None):
    status.setdefault("setup_done", True)
    at = at or app.SourcesAtLaunch(lambda: stats[1][0], status)
    at.started(settings, status)
    return at


def _said(t):
    return [(e["source"], e["state"], e.get("reason")) for e in pending(t, "source_at_launch")]


def test_a_source_down_at_launch_is_said_and_a_healthy_one_is_not(stats):
    _launch(stats, _settings(), {"telegram_authorized": False, "lossless_provider": {"status": "ok"}})
    assert _said(stats[0]) == [("telegram", "signed_out", "not_logged_in")]


@pytest.mark.parametrize(("sharing", "want"), [
    ({"reachable": True, "public_ip": "203.0.113.9"}, ("open", None)),
    ({"reachable": False, "closed_confirmed": True, "mapping": None}, ("closed", "port_not_mapped")),
    ({"reachable": False, "closed_confirmed": True, "mapping": "upnp"}, ("closed", "port_blocked")),
])
def test_the_port_at_launch_is_said_once_when_it_settles(stats, sharing, want):
    settings, ok = _settings(), {"lossless_provider": {"status": "ok"}, "setup_done": True}
    at = app.SourcesAtLaunch(lambda: stats[1][0], ok)
    at.port(settings, {**ok, "sharing": sharing})
    assert _said(stats[0]) == []                           # not before app_started
    _launch(stats, settings, ok, at)
    at.port(settings, {**ok, "sharing": {"reachable": False, "closed_confirmed": False}})
    assert _said(stats[0]) == []                           # one closed reading can be a false alarm
    for _ in range(3):
        at.port(settings, {**ok, "sharing": sharing})
    assert _said(stats[0]) == [("port", *want)] and "203.0.113.9" not in json.dumps(stats[0].snapshot())


@pytest.mark.parametrize(("error", "reason"), [("Could not reach 203.0.113.9", "port_check_failed"), (None, "unknown")])
def test_a_port_that_never_settles_is_unknown_ten_minutes_after_soulseek_is_on(stats, error, reason):
    t, now = stats
    off, on, status = _settings(soulseek_enabled=False), _settings(), {"lossless_provider": {"status": "ok"},
                                                                       "sharing": {"error": error}}
    at = _launch(stats, off, status)
    now[0] += 3600                                         # opted in on Welcome, Soulseek set up an hour later
    at.port(off, status)
    at.port(on, status)
    now[0] += 599
    at.port(on, status)
    assert _said(t) == []
    now[0] += 1
    at.port(on, status)
    at.port(on, status)
    assert _said(t) == [("port", "unknown", reason)] and "203" not in json.dumps(_said(t))


def test_a_second_opt_in_in_one_run_does_not_say_it_all_again(stats):
    settings = _settings()
    status = {"telegram_authorized": False, "lossless_provider": {"status": "ok"}, "sharing": {"reachable": True}}
    at = _launch(stats, settings, status)
    at.port(settings, status)
    said = _said(stats[0])
    assert [s for s, *_ in said] == ["telegram", "port"]
    _launch(stats, settings, status, at)
    at.port(settings, status)
    assert _said(stats[0]) == said


def test_a_new_user_who_opts_in_on_welcome_is_no_telegram_failure(stats):
    t, now = stats
    off = _settings(soulseek_enabled=False)
    status = {"setup_done": False, "telegram_authorized": False}
    at = _launch(stats, off, status)                       # the click on Welcome, before the Telegram step
    at.port(off, status)
    status.update(setup_done=True, telegram_authorized=True, lossless_provider={"status": "unreachable"},
                  sharing={"reachable": False, "closed_confirmed": True})
    at.port(_settings(), status)
    _launch(stats, _settings(), status, at)                # opting in again in the same run
    now[0] += 3600
    at.port(_settings(), status)
    assert _said(t) == []
    _launch(stats, _settings(), status).port(_settings(), status)           # the next launch
    assert _said(t) == [("soulseek", "unreachable", "unknown"), ("port", "closed", "port_not_mapped")]


@pytest.mark.parametrize("source_on", [False, True])       # True: switched on in Settings, never signed in
def test_a_user_who_only_set_up_soulseek_is_no_telegram_failure(stats, source_on):
    _launch(stats, _settings(source_enabled=source_on, telegram_skipped=True),
            {"telegram_authorized": False, "lossless_provider": {"status": "not_logged_in"}})
    assert _said(stats[0]) == [("soulseek", "not_logged_in", "not_logged_in")]


def test_a_user_who_only_set_up_telegram_is_no_soulseek_or_port_failure(stats):
    settings, status = _settings(soulseek_enabled=False), {"telegram_authorized": True, "sharing": {}}
    at = _launch(stats, settings, status)
    stats[1][0] += 3600
    at.port(settings, status)
    assert _said(stats[0]) == []


def test_an_existing_user_whose_login_expired_is_still_reported(stats):
    _launch(stats, _settings(), {"telegram_authorized": False, "lossless_provider": {"status": "ok"}})
    assert _said(stats[0]) == [("telegram", "signed_out", "not_logged_in")]


@pytest.mark.parametrize(("status", "skipped"), [
    ({"telegram_authorized": False}, True), ({"telegram_authorized": True}, False),
    ({"telegram_authorized": False, "telegram_unreachable": True}, False)])
def test_skipping_telegram_is_remembered_until_a_sign_in(tmp_path, status, skipped):
    settings = Settings(_env_file=None, data_dir=tmp_path, library_root=tmp_path / "lib")
    api = FastAPI()
    api.include_router(telegram_router(None, status, settings))
    assert TestClient(api).post("/api/telegram/skip").status_code == 200
    assert settings.telegram_skipped is skipped
    app.make_on_authorized(settings, status)()
    assert settings.source_enabled and not settings.telegram_skipped


async def until(done) -> None:
    async with asyncio.timeout(20):
        while not done():
            await asyncio.sleep(0.005)


async def test_the_watcher_reports_the_launch_and_every_drop_with_its_reason(stats, monkeypatch):
    t, _ = stats
    monkeypatch.setattr(app, "emit_app_started", lambda *_a: None)
    status = {"setup_done": True, "telegram_authorized": True, "lossless_provider": {"status": "ok"},
              "sharing": {"reachable": True}}
    task = asyncio.create_task(app.watch_usage(t, None, status, _settings(), None, {"previous_exit": "clean"}, 0.001))
    await until(lambda: _said(t) and len(t._sources) == 3)
    status.update(telegram_authorized=False, lossless_provider={"status": "unreachable", "reason": "http_5xx",
                                                                "error": "secret"},
                  sharing={"reachable": False, "mapping": "upnp"})
    await until(lambda: len(pending(t, "source_status_changed")) == 3)
    task.cancel()
    assert _said(t) == [("port", "open", None)]
    assert [(e["source"], e["to"], e["reason"]) for e in pending(t, "source_status_changed")] == [
        ("telegram", "signed_out", "not_logged_in"), ("soulseek", "unreachable", "http_5xx"),
        ("port", "closed", "port_blocked")]


# -- nothing but the schema's own labels ---------------------------------------------------------------------------

CONTENT = ["Daft Punk - One More Time", "one more time.flac", "https://example.com/x", "203.0.113.9", "peer_name",
           "@somebot", "You reached your daily limit", "/Users/me/Music", "3f2a9c", 183, 12.5, True, ["search"]]


@pytest.mark.parametrize(("event", "field"), [
    *(("source_at_launch", f) for f in ("source", "state", "reason")),
    *(("telegram_delivery", f) for f in ("stage", "result", "wait")),
    ("source_status_changed", "reason"), ("quality_check", "reason_code"), ("keep_anyway", "reason_code"),
    ("lossless_attempt_finished", "download_time")])
def test_no_content_gets_through_a_new_field(stats, event, field):
    t, _ = stats
    assert schema().events[event][field].kind == "enum"
    for value in CONTENT:
        t.emit(event, **{field: value})
    assert len(pending(t, event)) == len(CONTENT) and all(field not in e for e in pending(t, event))


# -- what the Telegram bot delivered ---------------------------------------------------------------------------------

WORDS = "Daily limit reached: Secret Artist - Secret Title https://secret.example @secretbot"


class Says:
    document = buttons = None

    def __init__(self, text=""):
        self.text = text


class File(Says):
    file = None

    def __init__(self, size=5):
        super().__init__()
        self.document = SimpleNamespace(mime_type="audio/mpeg", size=size)


class Offers(Says):
    """A result menu with the candidate's button, or an empty one."""

    def __init__(self, *data, act=None):
        super().__init__("Secret menu")
        self.act = act
        self.buttons = [[SimpleNamespace(text="1. Secret Artist - Secret Title", data=d.encode())] for d in data]

    async def click(self, *_a, **_kw):
        if isinstance(self.act, Exception):
            raise self.act
        return None if self.act is None else SimpleNamespace(message=self.act)


class Bot:
    """The bot's messages in order, then silence. An exception among them is raised."""

    def __init__(self, *messages, download=None, me="me"):
        self.messages, self.download, self.me, self.sent = list(messages), download, me, []

    def conversation(self, _name, timeout=None):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    async def send_message(self, text):
        self.sent.append(text)

    async def get_response(self, _anchor=None):
        if not self.messages:
            raise TimeoutError
        m = self.messages.pop(0)
        if isinstance(m, Exception):
            raise m
        return m

    async def download_media(self, _msg, file):
        if self.download is not None:
            raise self.download
        Path(file).write_bytes(b"audio")

    def is_connected(self):
        return True

    async def connect(self):
        pass

    async def get_me(self):
        return self.me


class NoDeezer:
    async def track(self, _id):
        raise DeezerError("off")


REF = "dz_track:1:send"
CAND = Candidate(source="deezer_bot", source_ref=REF, artist="Secret Artist", title="Secret Title", deezer_id=1)


def _source(bot, act=None, menu=True):
    s = DeezerBotSource(bot, "secretbot", deezer=NoDeezer(), fetch_timeout=0.05, search_timeout=0.05)
    if menu:
        s._menus[REF] = Offers(REF, act=act)
    return s


def _delivery(t):
    assert "ecret" not in json.dumps(t.snapshot()["pending"])
    return [(e["stage"], e["result"]) for e in pending(t, "telegram_delivery")]


@pytest.mark.parametrize(("bot", "act", "result"), [
    (Bot(Says(WORDS), File()), None, "delivered"),
    (Bot(), None, "no_reply"),
    (Bot(Says(WORDS)), None, "text_only"),                       # a limit in words is words
    (Bot(Says("Secret Title not found")), None, "text_only"), (Bot(Says("Secret Title")), None, "text_only"),
    (Bot(), WORDS, "text_only"),                                 # a pop-up on the button
    (Bot(Says("")), None, "other"),                              # a picture
    (Bot(), FloodWaitError(None, 300), "rate_limited"),
    (Bot(), MessageIdInvalidError(None), "other"),
    (Bot(), RuntimeError(WORDS), "other"),
    (Bot(ConnectionError("Secret")), None, "connection_lost"),
    (Bot(ConnectionError("Secret"), me=None), None, "signed_out"),
    (Bot(UnauthorizedError(None, "SESSION_REVOKED")), None, "signed_out"),
    (Bot(File(), download=TimeoutError()), None, "download_failed"),
    (Bot(File(), download=OSError("/Users/me/Secret.mp3")), None, "download_failed"),
    (Bot(File(size=2 << 30)), None, "too_large"),
    (Bot(), TimeoutError("Secret"), "no_reply"),                 # the click itself timed out: no file was sent
])
async def test_every_fetch_that_ends_is_one_event(stats, tmp_path, bot, act, result):
    t, _ = stats
    fetch = _source(bot, act).fetch(CAND, tmp_path / "dl")
    if result == "delivered":
        await fetch
    else:
        with pytest.raises(Exception):      # noqa: B017 - which one is the driver's tests' business
            await fetch
    assert _delivery(t) == [("file", result)]
    assert pending(t, "telegram_delivery")[0]["wait"] == "<1s"


@pytest.mark.parametrize(("bot", "result"), [
    (Bot(), "no_reply"), (Bot(Says(WORDS)), "text_only"), (Bot(Offers("page:2")), "not_found"),
    (Bot(FloodWaitError(None, 9)), "rate_limited"),
])
async def test_a_search_with_nothing_to_choose_from_is_one_event(stats, bot, result):
    with pytest.raises(SourceError):
        await _source(bot).search(Query(raw="Secret Title"))
    assert _delivery(stats[0]) == [("search", result)]


async def test_a_search_that_finds_tracks_says_nothing_and_a_re_search_is_part_of_the_fetch(stats, tmp_path):
    t, _ = stats
    assert await _source(Bot(Offers(REF)), menu=False).search(Query(raw="Secret Title"))
    assert _delivery(t) == []
    for messages, want in (([], "no_reply"), ([Offers("dz_track:2:send")], "not_found"), ([Offers(REF)], "no_reply"),
                           ([Offers(REF), File()], "delivered")):
        source = _source(Bot(*messages), menu=False)
        if want == "delivered":
            await source.fetch(CAND, tmp_path)
        else:
            with pytest.raises(SourceError):
                await source.fetch(CAND, tmp_path)
        assert _delivery(t)[-1] == ("file", want)
    assert len(_delivery(t)) == 4


async def test_a_cancelled_ask_says_nothing_and_waiting_for_a_turn_is_not_the_bots_wait(stats, monkeypatch, tmp_path):
    t, _ = stats
    clock = [0.0]
    monkeypatch.setattr(deezer_bot, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    source = _source(Bot(File()))
    await source._bot.acquire()
    cancelled = asyncio.create_task(source.fetch(CAND, tmp_path))
    waiting = asyncio.create_task(source.fetch(CAND, tmp_path))
    await asyncio.sleep(0.01)
    cancelled.cancel()
    clock[0] = 500.0                         # another track had the bot all this time
    source._bot.release()
    await waiting
    assert [e["wait"] for e in pending(t, "telegram_delivery")] == ["<1s"] and _delivery(t) == [("file", "delivered")]
