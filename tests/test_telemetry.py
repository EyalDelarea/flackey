"""Opt-in usage stats: off means silent, the schema is the collector's, nothing leaves but labels, nothing
goes anywhere but loopback, and opting out deletes."""
from __future__ import annotations

import asyncio
import datetime as dt
import gzip
import hashlib
import json
import logging
import re
import sys

import httpx
import pytest

from flackey import telemetry
from flackey.telemetry import buckets
from flackey.telemetry.client import (
    DELETE_REFUSED,
    DELETE_RETRY,
    DRAIN_GAP_S,
    FILES,
    MARKER,
    MAX_BACKOFF_S,
    MAX_OUTBOX_EVENTS,
    OUTBOX,
    PENDING_DELETE,
    SENT,
    STATE,
    Telemetry,
    build_url,
    local_url,
    retry_after_s,
)
from flackey.telemetry.errors import code_location
from flackey.telemetry.schema import SCHEMA_PATH, schema

# The collector's schemas/v1.json and v2.json (EyalDelarea/flackey-telemetry). A change on either side must
# change both, or the collector refuses what the app sends.
COLLECTOR_V1_SHA256 = "c1190dd263ec55535bf94289bb5f74b4b57aa7c60fc55f3d95047dcbac747393"
COLLECTOR_V2_SHA256 = "1713f89eaba1152a9ed67c27be02ac1aa231878f122a643a39e6bb0a2f19568a"
MAC = {"os": "macos", "os_major": "26", "arch": "arm64"}
FORBIDDEN = ("name", "title", "artist", "path", "url", "query", "user", "peer", "message", "ip", "email")


def make(tmp_path, *, enabled=False, url="http://127.0.0.1:9", transport=None, **kw):
    saved = {}
    t = Telemetry(tmp_path, version="0.6.1", enabled=enabled, install_id=kw.pop("install_id", None), url=url,
                  persist=lambda **u: saved.update(u), transport=transport, channel="checkout",
                  platform_fields=MAC, **kw)
    return t, saved


def knows_v2(transport: httpx.MockTransport) -> httpx.MockTransport:
    """The same collector, up to date: it says it takes schema 2 before `transport` sees any batch. The
    negotiation itself is tested in test_telemetry_v2.py."""
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/schemas":
            return httpx.Response(200, json={"accepted": [1, 2], "min": 1, "max": 2})
        return await transport.handle_async_request(request)
    return httpx.MockTransport(handler)


def run_tick(t: Telemetry, transport: httpx.MockTransport) -> None:
    async def go():
        async with httpx.AsyncClient(transport=knows_v2(transport)) as http:
            await t.tick(http)
    asyncio.run(go())


class Collector:
    """Accepts like the real one: gzip JSON, and owner proof by trust on first use (collector migration 012):
    the first batch registers an ID's secret, a later batch or delete with another secret is 403."""

    def __init__(self, status: int = 202):
        self.status, self.batches, self.deletes = status, [], []
        self.owners: dict[str, str] = {}
        self.delete_secrets: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/delete":
            body = json.loads(request.content)
            assert set(body) == {"install_id", "install_secret"}
            owner = self.owners.get(body["install_id"])
            if owner is not None and owner != body["install_secret"]:
                return httpx.Response(403, json={"error": "not_owner"})
            self.deletes.append(body["install_id"])
            self.delete_secrets.append(body["install_secret"])
            return httpx.Response(202, json={})
        assert request.headers["content-encoding"] == "gzip"
        body = json.loads(gzip.decompress(request.content))
        self.batches.append(body)
        if self.status == 202:
            owner = self.owners.setdefault(body["install_id"], body["install_secret"])
            if owner != body["install_secret"]:
                return httpx.Response(403, json={"error": "not_owner"})
        return httpx.Response(self.status, json={})


def test_schema_is_the_collectors():
    assert SCHEMA_PATH.name == "telemetry_schema_v2.json"
    assert hashlib.sha256(SCHEMA_PATH.read_bytes()).hexdigest() == COLLECTOR_V2_SHA256
    v1 = SCHEMA_PATH.with_name("telemetry_schema_v1.json")          # shipped, so frozen
    assert hashlib.sha256(v1.read_bytes()).hexdigest() == COLLECTOR_V1_SHA256


def test_every_string_field_is_bounded_and_no_field_name_can_hold_content():
    s = schema()
    for event, fields in {"common": s.common, **s.events}.items():
        for key, f in fields.items():
            assert not any(word in key.split("_") for word in FORBIDDEN), (event, key)
            assert f.kind in ("enum", "enum_array", "bool", "int", "uuid4", "date", "regex"), (event, key)
            if f.kind == "enum":
                assert all(len(v) <= 50 and " " not in v.strip() or v in ("club mix",) for v in f.values)


@pytest.mark.parametrize(("fn", "bucket", "samples"), [
    (buckets.dur, "dur", [0, 0.5, 3, 10, 30, 120, 600, 1800, 7200, 30000, 100000, 1e7]),
    (buckets.n, "n", [0, 1, 3, 10, 50, 1000]),
    (buckets.size_mb, "size", [1e6, 20e6, 40e6, 90e6, 500e6]),
    (buckets.length, "length", [60, 200, 360, 500, 900]),
    (buckets.score, "score", [10, 60, 80, 90, 99, 0.97]),
    (buckets.speed_kbps, "speed", [10, 100, 500, 5000]),
    (buckets.edge_khz, "edge", [None, 14000, 15500, 16500, 17500, 18500, 19500, 20000, 21000, 21800, 22050]),
    (buckets.coverage, "coverage", [None, 0.1, 0.3, 0.6, 0.9]),
])
def test_bucket_labels_are_the_schemas(fn, bucket, samples):
    allowed = set(schema().raw["buckets"][bucket])
    assert {fn(x) for x in samples} <= allowed


def test_strength_and_share_labels_are_the_schemas():
    allowed = set(schema().raw["buckets"]["strength"])
    assert {buckets.strength(v, "mp3") for v in (1, 5, 9, 11, 14, 20, 30)} <= allowed
    assert {buckets.strength(v, "opus") for v in (1, 3, 5, 8, 12, 20)} <= allowed
    shares = set(schema().raw["buckets"]["share"])
    assert {buckets.share(0, 10), buckets.share(3, 10), buckets.share(8, 10), buckets.share(95, 100),
            buckets.share(10, 10), buckets.share(0, 0)} <= shares


@pytest.mark.parametrize("url", ["http://127.0.0.1:8790", "http://localhost:8790/", "http://[::1]:8790",
                                 "http://127.0.0.2:1"])
def test_loopback_collectors_are_accepted(url):
    assert local_url(url) is not None


@pytest.mark.parametrize("url", ["https://telemetry.example.com", "http://10.0.0.5:8790",
                                 "http://192.168.1.2", "http://example.com", "http://localhost.evil.com",
                                 "http://user:pw@127.0.0.1:1", "ftp://127.0.0.1", "", None, "127.0.0.1:8790"])
def test_anything_off_this_computer_is_refused(url):
    assert local_url(url) is None


# ---- finding 2: a release build can reach its collector; nothing else can redirect it --------------------------
# Only reserved test names (.example, .invalid): no real host is named anywhere in this repository.
@pytest.mark.parametrize(("raw", "want"), [
    ("https://collector.example", "https://collector.example"),
    ("https://collector.example:8443/base/", "https://collector.example:8443/base"),
])
def test_a_build_s_https_collector_is_accepted(raw, want):
    assert build_url(raw) == want


@pytest.mark.parametrize("raw", ["http://collector.example", "https://user:pw@collector.example",
                                 "https://collector.example/?k=v", "https://collector.example/#x", "https://",
                                 "ftp://collector.example", "collector.example", "", None])
def test_anything_but_plain_https_is_refused_for_a_build(raw):
    assert build_url(raw) is None


def test_the_build_s_collector_and_key_are_used_and_the_key_is_sent(tmp_path):
    seen = []

    def collector(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("x-flackey-key")))
        return httpx.Response(202, json={})

    t, _ = make(tmp_path, url=None, built_url="https://collector.invalid", key="release-key-1")
    assert t.url == "https://collector.invalid" and t.sending is False
    t.opt_in()
    t.emit("app_started", filing_format="aiff")
    run_tick(t, httpx.MockTransport(collector))
    assert seen and all(u == "https://collector.invalid/v1/batch" and k == "release-key-1" for u, k in seen)


def test_the_environment_may_only_point_at_this_computer_even_in_a_keyed_build(tmp_path):
    t, _ = make(tmp_path, url="http://127.0.0.1:8790", built_url="https://collector.invalid", key="k")
    assert t.url == "http://127.0.0.1:8790", "the local demo overrides the build's address"
    t, _ = make(tmp_path, url="https://elsewhere.invalid", built_url="https://collector.invalid", key="k")
    assert t.url is None, "a refused override sends nothing rather than quietly falling back"


def test_a_stop_is_never_shown_as_sent(tmp_path):
    """Final review 2026-11-16: with a key the collector does not accept, it answers 202 {"stop": true} and
    stores nothing. The app used to record that batch as sent."""
    def stop(_request):
        return httpx.Response(202, json={"stop": True})

    t, _ = make(tmp_path)
    t.opt_in()
    t.emit("app_started", filing_format="aiff")
    run_tick(t, httpx.MockTransport(stop))
    assert t.snapshot()["sent"] == []
    assert t.describe()["last_send"]["status"] == "failed"
    assert "stop" in t.describe()["last_send"]["error"]
    assert t._stopped and t._dropped > 0


def test_build_json_carries_the_collector_only_when_the_build_wrote_one(tmp_path):
    from flackey.config import build_telemetry

    assert build_telemetry(tmp_path / "absent.json") == (None, None)
    p = tmp_path / "build.json"
    p.write_text(json.dumps({"telegram_api_id": 1, "telegram_api_hash": "h"}))
    assert build_telemetry(p) == (None, None)
    p.write_text(json.dumps({"telemetry_url": "https://collector.example", "telemetry_key": "r1-key"}))
    assert build_telemetry(p) == ("https://collector.example", "r1-key")
    p.write_text("not json")
    assert build_telemetry(p) == (None, None)


def test_from_settings_reads_the_build_and_lets_the_environment_override(tmp_path, monkeypatch):
    from types import SimpleNamespace

    b = tmp_path / "build.json"
    b.write_text(json.dumps({"telemetry_url": "https://collector.example", "telemetry_key": "r1-key"}))
    monkeypatch.setattr("flackey.config.BUILD_DEFAULTS_PATH", b)
    s = SimpleNamespace(data_dir=tmp_path, telemetry_enabled=False, telemetry_install_id=None,
                        telemetry_opted_in=None, telemetry_asked=False)
    t = telemetry.from_settings(s, "0.6.1", environ={})
    assert (t.url, t.key) == ("https://collector.example", "r1-key")
    t = telemetry.from_settings(s, "0.6.1", environ={"FLACKEY_TELEMETRY_URL": "http://127.0.0.1:8790",
                                                     "FLACKEY_TELEMETRY_KEY": "demo-key"})
    assert (t.url, t.key) == ("http://127.0.0.1:8790", "demo-key")


def test_no_real_collector_host_is_named_in_the_app():
    """Finding 2's rule: the address and key come from CI secrets at build time, never from the repository."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    hosts = set()
    for path in [*(root / "src" / "flackey" / "telemetry").rglob("*.py"), root / "src" / "flackey" / "config.py"]:
        hosts |= set(re.findall(r"https://([A-Za-z0-9.-]+)", path.read_text(encoding="utf-8")))
    assert {h for h in hosts if not h.endswith((".example", ".invalid"))} == set()


def test_off_is_silent_and_writes_nothing(tmp_path):
    t, saved = make(tmp_path)
    t.emit("app_started", filing_format="aiff")
    t.health_tick(10, soulseek=True)
    t.source_status("soulseek", "ok")
    assert t.start_session() == {}
    t.end_session()
    collector = Collector()
    run_tick(t, httpx.MockTransport(collector))
    assert list(tmp_path.iterdir()) == []
    assert collector.batches == [] and collector.deletes == [] and saved == {}
    assert t.notes(1) == {} and t._notes == {}


def test_module_level_calls_are_no_ops_without_a_client():
    telemetry.uninstall()
    telemetry.emit("app_started")
    assert telemetry.notes(1) == {} and not telemetry.enabled()


def test_env_off_overrides_consent(tmp_path):
    t, _ = make(tmp_path, enabled=True, install_id="5b0e2c1a-0000-4000-8000-000000000000", mode="off")
    assert not t.enabled
    with pytest.raises(ValueError):
        t.opt_in()


def test_opt_in_makes_a_random_id_and_sends_valid_batches(tmp_path):
    collector = Collector()
    t, saved = make(tmp_path)
    t.opt_in()
    assert saved["telemetry_enabled"] is True
    assert saved["telemetry_install_id"] == t.install_id and len(t.install_id) == 36
    t.emit("request_finished", kind="yt_track", state="done", total_time=buckets.dur(400), passes=1)
    run_tick(t, httpx.MockTransport(collector))
    (batch,) = collector.batches
    assert batch["schema"] == 2 and batch["install_id"] == t.install_id and batch["dropped"] == 0
    (ev,) = batch["events"]
    assert ev["event"] == "request_finished" and ev["total_time"] == "5-15m" and ev["channel"] == "checkout"
    assert schema().check_common(ev) is None
    assert (tmp_path / OUTBOX).read_text() == ""
    assert json.loads((tmp_path / SENT).read_text().splitlines()[0]) == ev
    assert t.last_send["status"] == "ok" and t.last_send["events"] == 1   # what Settings > Privacy reads


def test_content_never_survives_the_schema(tmp_path):
    t, _ = make(tmp_path)
    t.opt_in()
    t.emit("request_finished", kind="yt_track", state="done", title="Daft Punk - One More Time",
           failed_stage="/Users/me/Music/DJ Library/x.aiff", error_class="Bad error: path /Users/me",
           peer="someone", url="https://youtu.be/abc")
    ev = t.snapshot()["pending"][0]
    blob = json.dumps(ev)
    for leaked in ("Daft", "/Users", "someone", "youtu", "Bad error"):
        assert leaked not in blob
    assert ev["kind"] == "yt_track"


def test_a_refused_batch_is_dropped_and_a_down_collector_keeps_it(tmp_path):
    t, _ = make(tmp_path)
    t.opt_in()
    t.emit("app_started", filing_format="aiff")
    down = Collector(status=503)
    run_tick(t, httpx.MockTransport(down))
    assert len(down.batches) == 1 and (tmp_path / OUTBOX).read_text().strip()
    assert t._next_send > t.clock()            # backed off, kept
    assert t.last_send["status"] == "failed" and "retry" in t.last_send["error"]
    t._next_send = 0
    run_tick(t, httpx.MockTransport(lambda r: httpx.Response(400, json={"error": "invalid", "field": "event"})))
    assert (tmp_path / OUTBOX).read_text() == "" and t._dropped == 1
    assert "refused" in t.last_send["error"]


@pytest.mark.parametrize("answer", [httpx.Response(400, json={"error": "invalid", "field": "event"}),
                                    httpx.Response(403, json={"error": "not_owner"}),
                                    httpx.Response(410, json={"error": "schema_retired", "min": 2})])
def test_the_collectors_own_refusal_drops_the_batch(tmp_path, answer):
    t, _ = make(tmp_path)
    t.opt_in()
    t.emit("app_started", filing_format="aiff")
    run_tick(t, httpx.MockTransport(lambda r: answer))
    assert (tmp_path / OUTBOX).read_text() == "" and t._dropped == 1
    assert t.last_send["error"] == f"HTTP {answer.status_code}, refused and dropped"


@pytest.mark.parametrize("answer", [httpx.Response(400), httpx.Response(400, text=""),
                                    httpx.Response(403, html="<html><body>Access denied</body></html>"),
                                    httpx.Response(404, text="Not Found"), httpx.Response(451),
                                    httpx.Response(413), httpx.Response(415),
                                    httpx.Response(400, json={"error": "bad_request"}),
                                    httpx.Response(403, json={"error": "invalid"}),
                                    httpx.Response(400, json=["invalid"])])
def test_a_4xx_that_is_not_the_collectors_refusal_keeps_the_batch(tmp_path, answer):
    """A proxy, WAF, geo-block or captive portal in front of the collector answers without the collector's
    own body (today: a bare 400 for a gzip body). The collector never saw the batch, so it stays and retries."""
    t, _ = make(tmp_path)
    t.opt_in()
    t.emit("app_started", filing_format="aiff")
    run_tick(t, httpx.MockTransport(lambda r: answer))
    assert (tmp_path / OUTBOX).read_text().strip() and t._dropped == 0
    assert t._next_send > t.clock() and t._backoff > 0          # the usual backoff, not a drain
    code = answer.status_code
    assert t.last_send["error"] == f"Couldn't reach the stats server (HTTP {code}), will retry"


@pytest.mark.parametrize("code", [429, 500, 502, 503])
def test_429_and_5xx_keep_the_batch(tmp_path, code):
    t, _ = make(tmp_path)
    t.opt_in()
    t.emit("app_started", filing_format="aiff")
    run_tick(t, httpx.MockTransport(lambda r: httpx.Response(code, headers={"Retry-After": "120"})))
    assert (tmp_path / OUTBOX).read_text().strip() and t._dropped == 0
    assert t._next_send >= t.clock() + 120
    assert t.last_send["error"] == f"HTTP {code}, will retry"


def test_a_batch_stuck_behind_a_proxy_is_bounded_by_the_outbox_cap(tmp_path):
    """A non-collector 4xx that never clears: the outbox still holds at most MAX_OUTBOX_EVENTS, oldest
    dropped (and counted), so the retries can't grow it without bound."""
    t, _ = make(tmp_path)
    t.opt_in()
    for _ in range(MAX_OUTBOX_EVENTS + 50):
        t.emit("app_started", filing_format="aiff")
        if len(t._queue) >= 200:
            t._flush()
    t._flush()
    run_tick(t, httpx.MockTransport(lambda r: httpx.Response(400)))
    assert len(t._outbox_lines()) == MAX_OUTBOX_EVENTS and t._dropped == 50


def test_no_collector_means_the_outbox_only(tmp_path):
    t, _ = make(tmp_path, url=None)
    t.opt_in()
    t.emit("app_started", filing_format="aiff")
    collector = Collector()
    run_tick(t, httpx.MockTransport(collector))
    assert collector.batches == [] and (tmp_path / OUTBOX).read_text().strip()


def test_opt_out_deletes_everything_here_and_asks_the_collector_to_delete(tmp_path):
    collector = Collector()
    t, saved = make(tmp_path)
    t.opt_in()
    old = t.install_id
    t.emit("app_started", filing_format="aiff")
    run_tick(t, httpx.MockTransport(collector))
    t.opt_out()
    assert saved["telemetry_enabled"] is False and saved["telemetry_install_id"] is None
    assert (tmp_path / PENDING_DELETE).read_text().split()[0] == old
    for name in (OUTBOX, SENT, STATE):
        assert not (tmp_path / name).exists()
    run_tick(t, httpx.MockTransport(collector))
    assert collector.deletes == [old]
    assert not (tmp_path / PENDING_DELETE).exists() and t.last_delete_confirmed
    assert sorted(p.name for p in tmp_path.iterdir()) == []
    assert set(FILES) >= {OUTBOX, SENT, PENDING_DELETE, STATE}


def test_new_id_deletes_the_old_ones_data(tmp_path):
    collector = Collector()
    t, _ = make(tmp_path)
    t.opt_in()
    old = t.install_id
    t.reset_id()
    assert t.install_id != old
    run_tick(t, httpx.MockTransport(collector))
    assert collector.deletes == [old]


def test_a_crashed_session_and_yesterdays_health(tmp_path):
    day = [dt.date(2026, 11, 15)]
    t, _ = make(tmp_path, today=lambda: day[0])
    t.opt_in()                       # session 1, never ended: a crash
    t.health_tick(3600, soulseek=True, telegram=False)
    t._save_state()
    day[0] = dt.date(2026, 11, 16)
    t2, _ = make(tmp_path, enabled=True, install_id=t.install_id, today=lambda: day[0])
    info = t2.start_session()
    assert info["previous_exit"] == "crash"
    (health,) = [e for e in t2.snapshot()["pending"] if e["event"] == "health_daily"]
    assert health["event_date"] == "2026-11-15" and health["uptime"] == "1-6h"
    assert health["soulseek_up"] == "100%" and health["telegram_up"] == "0" and "beatport_up" not in health
    assert health["crashed_sessions"] == 0 and health["sessions"] == 1
    t2.end_session()
    t3, _ = make(tmp_path, enabled=True, install_id=t.install_id, today=lambda: day[0])
    assert t3.start_session()["previous_exit"] == "clean"


def test_a_recovery_inside_the_hour_is_sent_so_a_source_never_reads_down_while_up(tmp_path):
    """Audit 2026-11-16: Soulseek went ok -> not_logged_in, signed back in a minute later, and the recovery
    was never sent, so the dashboard showed it down while it filed three tracks."""
    now = [1000.0]
    t, _ = make(tmp_path, clock=lambda: now[0])
    t.opt_in()
    t.source_status("soulseek", "ok")
    t.source_status("soulseek", "not_logged_in")
    now[0] += 60
    t.source_status("soulseek", "ok")
    changes = [e for e in t.snapshot()["pending"] if e["event"] == "source_status_changed"]
    assert [(e["from"], e["to"]) for e in changes] == [("ok", "not_logged_in"), ("not_logged_in", "ok")]


def test_a_source_going_down_says_why_in_a_code_and_a_recovery_does_not(tmp_path):
    now = [1000.0]
    t, _ = make(tmp_path, clock=lambda: now[0])
    t.opt_in()
    t.source_status("soulseek", "ok", reason="unknown")
    t.source_status("soulseek", "unreachable", reason="network")
    now[0] += 60
    t.source_status("soulseek", "ok", reason="network")
    changes = [e for e in t.snapshot()["pending"] if e["event"] == "source_status_changed"]
    assert [(e["to"], e.get("reason")) for e in changes] == [("unreachable", "network"), ("ok", None)]


def test_beatport_is_no_longer_a_source_the_stats_can_name():
    """Beatport was removed (#215): no source status, health share or tag source names it any more."""
    s = json.loads(SCHEMA_PATH.read_text())
    assert "beatport" not in s["events"]["source_status_changed"]["source"]["enum"]
    assert "beatport_up" not in s["events"]["health_daily"]
    assert "beatport" not in s["events"]["request_finished"]["tag_source"]["enum"]
    assert not {"catalog", "catalog_reason"} & set(s["events"]["request_finished"])


def test_source_changes_are_held_to_an_hour_and_the_held_state_is_sent_when_it_is_up(tmp_path):
    now = [1000.0]
    t, _ = make(tmp_path, clock=lambda: now[0])
    t.opt_in()
    t.source_status("telegram", "ok")
    for _ in range(5):                       # flapping: the drop, one recovery, then held back
        t.source_status("telegram", "signed_out")
        now[0] += 60
        t.source_status("telegram", "ok")
        now[0] += 60
    t.source_status("telegram", "signed_out")   # where it ends inside the hour

    def sent():
        return [(e["from"], e["to"]) for e in t.snapshot()["pending"] if e["event"] == "source_status_changed"]

    assert sent() == [("ok", "signed_out"), ("signed_out", "ok")]
    now[0] += 3600
    t.source_status("telegram", "signed_out")   # the next watcher tick after the hour
    t.source_status("telegram", "signed_out")
    assert sent() == [("ok", "signed_out"), ("signed_out", "ok"), ("ok", "signed_out")]


def test_crash_location_is_code_coordinates_only():
    def boom():
        raise KeyError("/Users/me/Music/secret track.aiff")
    try:
        boom()
    except KeyError as e:
        loc = code_location(e.__traceback__)
    assert loc["module"].startswith("tests") or loc["module"] == "test_telemetry"
    assert "secret" not in json.dumps(loc)


def test_a_full_outbox_drops_the_oldest(tmp_path, monkeypatch):
    monkeypatch.setattr("flackey.telemetry.client.MAX_OUTBOX_EVENTS", 3)
    t, _ = make(tmp_path, url=None)
    t.opt_in()
    for i in range(5):
        t.emit("request_action", action="retry", count=buckets.n(i))
    t._flush()
    assert len((tmp_path / OUTBOX).read_text().splitlines()) == 3 and t._dropped >= 2


def test_a_build_without_the_schema_file_just_has_no_stats(tmp_path, monkeypatch):
    def missing():
        raise FileNotFoundError("telemetry_schema_v2.json")
    monkeypatch.setattr("flackey.telemetry.client.schema", missing)
    t, _ = make(tmp_path, enabled=True, install_id="5b0e2c1a-0000-4000-8000-000000000000")
    assert not t.available and not t.enabled
    t.emit("app_started")
    assert list(tmp_path.iterdir()) == []


def test_usage_stats_are_off_and_unasked_by_default(tmp_path):
    """A fresh install: stats off, never asked -- so an existing owner gets the one-time prompt, and nothing
    is ever on until the owner turns it on."""
    from flackey.config import load_settings

    env = tmp_path / ".env"
    env.write_text(f"DATA_DIR={tmp_path / 'data'}\n")
    s = load_settings(env)
    assert s.telemetry_enabled is False and s.telemetry_asked is False
    t = telemetry.from_settings(s, "0.6.1", environ={"FLACKEY_TELEMETRY_URL": "http://127.0.0.1:9"})
    d = t.describe()
    assert d["enabled"] is False and d["asked"] is False and d["id_prefix"] is None


def test_answering_the_question_is_remembered_and_never_turns_stats_on(tmp_path):
    """Not now (or a dismissed prompt) persists `telemetry_asked` and leaves stats off; opting out later
    keeps it, so the one-time prompt does not come back after a Settings round trip."""
    from functools import partial

    from flackey.config import load_settings, save_settings

    env = tmp_path / ".env"
    env.write_text(f"DATA_DIR={tmp_path / 'data'}\n")
    s = load_settings(env)
    # The envelope is pinned to macOS: on Linux (CI) the schema has no os_major, so stats are unavailable.
    t = Telemetry(s.data_dir, version="0.6.1", url="http://127.0.0.1:9", channel="checkout",
                  platform_fields={"os": "macos", "os_major": "26", "arch": "arm64"},
                  persist=partial(save_settings, s))
    t.mark_asked()
    assert t.asked and not t.enabled
    again = load_settings(env)
    assert again.telemetry_asked is True and again.telemetry_enabled is False
    t.opt_in()
    t.opt_out()
    assert load_settings(env).telemetry_asked is True
    assert telemetry.from_settings(load_settings(env), "0.6.1", environ={}).describe()["asked"] is True


class Clock:
    def __init__(self, now: float = 1_800_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_a_refused_delete_backs_off_keeps_trying_across_restarts_and_says_so(tmp_path):
    """Security review M5: a 403 (a geo-block) on /v1/delete used to be retried every 5 s forever. Now it
    doubles from a minute to the cap, survives a restart without starting over, and Privacy can say so."""
    clock = Clock()
    calls: list[str] = []
    status = [403]

    def collector(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(status[0], json={})

    t, _ = make(tmp_path, clock=clock, interval_s=60)      # an explicit interval turns jitter off
    t.opt_in()
    old = t.install_id
    t.opt_out()
    run_tick(t, httpx.MockTransport(collector))
    assert calls == ["/v1/delete"]
    retry = json.loads((tmp_path / DELETE_RETRY).read_text())
    assert retry["attempts"] == 1 and retry["error"] == "HTTP 403" and retry["next"] == clock.now + 60
    d = t.describe()
    assert d["pending_delete"] and d["delete_retry"]["attempts"] == 1 and d["delete_retry"]["error"] == "HTTP 403"

    for _ in range(11):                                    # ticks inside the wait send nothing
        clock.now += 5
        run_tick(t, httpx.MockTransport(collector))
    assert calls == ["/v1/delete"]

    waits = []
    for _ in range(12):                                    # each failure doubles the wait, up to the cap
        clock.now = json.loads((tmp_path / DELETE_RETRY).read_text())["next"]
        run_tick(t, httpx.MockTransport(collector))
        waits.append(json.loads((tmp_path / DELETE_RETRY).read_text())["next"] - clock.now)
    assert waits[:4] == [120, 240, 480, 960] and max(waits) == MAX_BACKOFF_S and waits[-1] == MAX_BACKOFF_S
    assert len(calls) == 13

    # A restart: the owed delete and its wait are both still there, so nothing goes early...
    t2, _ = make(tmp_path, clock=clock, interval_s=60)
    run_tick(t2, httpx.MockTransport(collector))
    assert len(calls) == 13 and t2.describe()["pending_delete"]
    # ...and once the collector takes it, everything is gone.
    status[0] = 202
    clock.now += MAX_BACKOFF_S
    run_tick(t2, httpx.MockTransport(collector))
    assert len(calls) == 14 and t2.last_delete_confirmed
    assert not (tmp_path / PENDING_DELETE).exists() and not (tmp_path / DELETE_RETRY).exists()
    assert t2.describe()["delete_retry"] is None and old


def test_a_delete_waits_for_retry_after_and_backoff_is_jittered(tmp_path):
    clock = Clock()
    t, _ = make(tmp_path, clock=clock)                     # default interval: jitter on
    t.opt_in()
    t.opt_out()
    run_tick(t, httpx.MockTransport(lambda r: httpx.Response(429, headers={"Retry-After": "3600"})))
    assert json.loads((tmp_path / DELETE_RETRY).read_text())["next"] == clock.now + 3600
    (tmp_path / DELETE_RETRY).unlink()
    run_tick(t, httpx.MockTransport(lambda r: httpx.Response(503)))
    wait = json.loads((tmp_path / DELETE_RETRY).read_text())["next"] - clock.now
    assert 48 <= wait <= 72                                # a minute, give or take 20%


def test_retry_after_reads_seconds_and_http_dates():
    now = 1_800_000_000.0
    r = lambda v: httpx.Response(429, headers={"Retry-After": v})
    assert retry_after_s(r("120"), now) == 120
    assert retry_after_s(r("99999999"), now) == MAX_BACKOFF_S
    date = dt.datetime.fromtimestamp(now + 600, dt.UTC).strftime("%a, %d %b %Y %H:%M:%S GMT")
    assert retry_after_s(r(date), now) == 600
    assert retry_after_s(r("soon"), now) is None and retry_after_s(httpx.Response(429), now) is None


def test_a_backlog_drains_one_batch_at_a_time_a_few_a_minute(tmp_path):
    """Security review L6: a backlog used to leave as up to 10 batches in one burst."""
    clock = Clock()
    collector = Collector()
    t, _ = make(tmp_path, clock=clock, interval_s=900)
    t.opt_in()
    for _ in range(450):
        t.emit("app_started", filing_format="aiff")
    run_tick(t, httpx.MockTransport(collector))
    assert len(collector.batches) == 1 and t._next_send == clock.now + DRAIN_GAP_S
    sent_at = [clock.now]
    for _ in range(12):                                    # a minute of 5 s ticks
        clock.now += 5
        before = len(collector.batches)
        run_tick(t, httpx.MockTransport(collector))
        if len(collector.batches) > before:
            sent_at.append(clock.now)
    assert len(collector.batches) == 3 and sent_at[1] - sent_at[0] >= DRAIN_GAP_S
    assert sum(len(b["events"]) for b in collector.batches) >= 450
    assert t._next_send == sent_at[-1] + 900               # drained: back to the normal interval


def test_a_down_collector_backs_off_and_honours_retry_after(tmp_path):
    clock = Clock()
    t, _ = make(tmp_path, clock=clock, interval_s=60)
    t.opt_in()
    t.emit("app_started", filing_format="aiff")
    run_tick(t, httpx.MockTransport(lambda r: httpx.Response(503, headers={"Retry-After": "7200"})))
    assert t._next_send == clock.now + 7200 and (tmp_path / OUTBOX).read_text().strip()
    clock.now = t._next_send

    def down(request):
        return httpx.Response(503)
    run_tick(t, httpx.MockTransport(down))
    assert t._next_send == clock.now + 120                 # doubled, kept
    for _ in range(20):
        clock.now = t._next_send
        run_tick(t, httpx.MockTransport(down))
    assert t._next_send - clock.now == MAX_BACKOFF_S and (tmp_path / OUTBOX).read_text().strip()


def _unreachable(error: type[httpx.TransportError]):
    def handler(request):
        raise error("down", request=request)
    return httpx.MockTransport(handler)


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout,
                                   httpx.NetworkError, httpx.RemoteProtocolError])
def test_a_network_error_retries_at_the_normal_interval_and_says_so_once(tmp_path, caplog, error):
    """The Mac slept or the VPN dropped: that is not the collector struggling, so it never escalates the wait
    (it used to double to hours, silently)."""
    clock = Clock()
    t, _ = make(tmp_path, clock=clock, interval_s=900)
    t.opt_in()
    t.emit("app_started", filing_format="aiff")
    for _ in range(6):
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="flackey.telemetry.client"):
            run_tick(t, _unreachable(error))
        assert t._next_send == clock.now + 900 and t._backoff == 0
        lines = [r.getMessage() for r in caplog.records if "send failed" in r.getMessage()]
        assert lines == [f"usage stats: send failed ({error.__name__}), retrying in 15 min"]
        assert caplog.records[-1].levelno == logging.INFO
        clock.now = t._next_send
    assert (tmp_path / OUTBOX).read_text().strip() and t.last_send["error"] == error.__name__


def test_a_network_error_keeps_the_jittered_normal_interval_by_default(tmp_path):
    clock = Clock()
    t, _ = make(tmp_path, clock=clock)                     # default 15 min, jittered by 5 min
    t.opt_in()
    t.emit("app_started", filing_format="aiff")
    for _ in range(10):
        run_tick(t, _unreachable(httpx.ConnectError))
        assert 10 * 60 <= t._next_send - clock.now <= 20 * 60
        clock.now = t._next_send


@pytest.mark.parametrize("code", [429, 500, 503])
def test_5xx_and_429_still_double_between_network_errors(tmp_path, code):
    clock = Clock()
    t, _ = make(tmp_path, clock=clock, interval_s=60)
    t.opt_in()
    t.emit("app_started", filing_format="aiff")
    waits = []
    for answer in ("server", "server", "network", "server"):
        transport = (_unreachable(httpx.ConnectError) if answer == "network"
                     else httpx.MockTransport(lambda r: httpx.Response(code)))
        run_tick(t, transport)
        waits.append(t._next_send - clock.now)
        clock.now = t._next_send
    # a network error neither escalates nor forgets the server's backoff
    assert waits == [60, 120, 60, 240]


def test_a_success_after_network_errors_resets(tmp_path):
    clock = Clock()
    collector = Collector()
    t, _ = make(tmp_path, clock=clock, interval_s=60)
    t.opt_in()
    t.emit("app_started", filing_format="aiff")
    run_tick(t, httpx.MockTransport(lambda r: httpx.Response(503)))
    clock.now = t._next_send
    run_tick(t, httpx.MockTransport(lambda r: httpx.Response(503)))
    assert t._backoff == 120
    for _ in range(3):
        clock.now = t._next_send
        run_tick(t, _unreachable(httpx.ConnectError))
    clock.now = t._next_send
    run_tick(t, httpx.MockTransport(collector))
    assert len(collector.batches) == 1 and t._backoff == 0 and t._next_send == clock.now + 60
    assert t.last_send["status"] == "ok" and (tmp_path / OUTBOX).read_text() == ""


def test_the_network_error_log_names_no_key_url_or_payload(tmp_path, caplog):
    secret_url = "http://127.0.0.1:9/collect?token=QUERYSECRET"
    t, _ = make(tmp_path, url=secret_url, key="KEYSECRET")
    t.opt_in()
    t.emit("app_started", filing_format="aiff")

    def handler(request):
        raise httpx.ConnectError(f"cannot reach {request.url} with {request.headers.get('X-Flackey-Key')}",
                                 request=request)
    with caplog.at_level(logging.DEBUG, logger="flackey.telemetry"):
        run_tick(t, httpx.MockTransport(handler))
    text = caplog.text
    assert "send failed (ConnectError)" in text
    for leaked in ("KEYSECRET", "QUERYSECRET", "127.0.0.1", "/v1/batch", "collect", t.install_id,
                   t.install_secret, "app_started"):
        assert leaked not in text


# --- the install secret (owner proof, collector migration 012) ---------------------------------------------

SECRET_SHAPE = re.compile(r"^[A-Za-z0-9_-]{43}$")


def test_opt_in_makes_a_secret_saves_it_and_sends_it_with_every_batch(tmp_path):
    collector = Collector()
    t, saved = make(tmp_path)
    t.opt_in()
    assert SECRET_SHAPE.fullmatch(t.install_secret)
    assert saved["telemetry_install_secret"] == t.install_secret
    t.emit("app_started", filing_format="aiff")
    run_tick(t, httpx.MockTransport(collector))
    assert collector.batches[0]["install_secret"] == t.install_secret
    assert collector.owners == {t.install_id: t.install_secret}
    other, _ = make(tmp_path / "b")
    other.opt_in()
    assert other.install_secret != t.install_secret


def test_opt_out_wipes_the_secret_and_the_delete_carries_it(tmp_path):
    collector = Collector()
    t, saved = make(tmp_path)
    t.opt_in()
    old, old_secret = t.install_id, t.install_secret
    t.emit("app_started", filing_format="aiff")
    run_tick(t, httpx.MockTransport(collector))
    t.opt_out()
    assert t.install_secret is None and saved["telemetry_install_secret"] is None
    run_tick(t, httpx.MockTransport(collector))
    assert collector.deletes == [old] and collector.delete_secrets == [old_secret]


def test_new_id_makes_a_new_secret_and_the_pending_delete_keeps_the_old_pair(tmp_path):
    """The delete owed after New ID must prove ownership of the OLD ID, so it goes out with the old secret,
    even after a refused try and a restart; the new ID's batches carry the new secret."""
    clock = Clock()
    collector = Collector()
    t, saved = make(tmp_path, clock=clock, interval_s=60)
    t.opt_in()
    old, old_secret = t.install_id, t.install_secret
    t.emit("app_started", filing_format="aiff")
    run_tick(t, httpx.MockTransport(collector))               # the old pair is registered
    t.reset_id()
    assert t.install_secret != old_secret and SECRET_SHAPE.fullmatch(t.install_secret)
    assert saved["telemetry_install_id"] == t.install_id and saved["telemetry_install_secret"] == t.install_secret
    run_tick(t, httpx.MockTransport(lambda r: httpx.Response(503)))   # the delete fails once
    assert (tmp_path / PENDING_DELETE).read_text() == f"{old} {old_secret}\n"
    t2, _ = make(tmp_path, clock=clock, interval_s=60, enabled=True, install_id=t.install_id,
                 install_secret=t.install_secret)            # a restart
    clock.now += MAX_BACKOFF_S
    t2.emit("app_started", filing_format="aiff")
    run_tick(t2, httpx.MockTransport(collector))
    assert collector.deletes == [old] and collector.delete_secrets == [old_secret]
    assert collector.batches[-1]["install_id"] == t.install_id
    assert collector.batches[-1]["install_secret"] == t.install_secret


def test_a_delete_with_the_wrong_secret_is_dropped_and_shown(tmp_path, caplog):
    """Review finding 2: the collector's 403 not_owner can never turn into a 2xx, so it is not retried
    forever: the entry goes, Settings > Privacy says the delete was refused, and the log names neither."""
    caplog.set_level(logging.DEBUG)
    collector = Collector()
    t, _ = make(tmp_path, interval_s=60)
    t.opt_in()
    iid, secret = t.install_id, t.install_secret
    collector.owners[iid] = "x" * 43                          # someone else registered this ID first
    t.opt_out()
    run_tick(t, httpx.MockTransport(collector))
    d = t.describe()
    assert collector.deletes == [] and not d["pending_delete"] and d["delete_retry"] is None
    assert d["delete_refused"]["reason"] == "not_owner" and d["delete_refused"]["at"]
    assert not (tmp_path / PENDING_DELETE).exists()
    assert "refused a delete for good" in caplog.text
    assert iid not in caplog.text and secret not in caplog.text
    assert iid not in (tmp_path / DELETE_REFUSED).read_text() and secret not in (tmp_path / DELETE_REFUSED).read_text()


@pytest.mark.parametrize("answer", [httpx.Response(400, json={"error": "invalid", "field": "install_secret"}),
                                    httpx.Response(403, json={"error": "not_owner"})])
def test_a_permanent_refusal_drops_only_that_delete(tmp_path, answer):
    t, _ = make(tmp_path)
    good = ("5b0e2c1a-0000-4000-8000-000000000001", "g" * 43)
    bad = ("5b0e2c1a-0000-4000-8000-000000000002", "b" * 43)
    t._write_pending([bad, good])
    run_tick(t, httpx.MockTransport(lambda r: answer if bad[0] in r.content.decode() else httpx.Response(503)))
    assert t._pending_deletes() == [good], "the refused one goes; the one that failed for now stays"
    assert t.describe()["delete_refused"]["reason"] == answer.json()["error"]


@pytest.mark.parametrize("answer", [httpx.Response(403), httpx.Response(400, text="Bad Request"),
                                    httpx.Response(403, json={"error": "forbidden"})])
def test_a_403_or_400_that_is_not_the_collectors_own_is_still_retried(tmp_path, answer):
    """A geo-block or a proxy in between answers without the collector's body: never a reason to give up."""
    t, _ = make(tmp_path)
    t.opt_in()
    t.opt_out()
    run_tick(t, httpx.MockTransport(lambda r: answer))
    d = t.describe()
    assert d["pending_delete"] and d["delete_refused"] is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_the_pending_delete_file_is_private(tmp_path):
    t, _ = make(tmp_path)
    t.opt_in()
    t.opt_out()
    assert (tmp_path / PENDING_DELETE).stat().st_mode & 0o777 == 0o600


def test_a_pending_line_without_a_secret_is_dropped(tmp_path):
    (tmp_path / PENDING_DELETE).write_text("5b0e2c1a-0000-4000-8000-000000000000\n", encoding="utf-8")
    t, _ = make(tmp_path)
    assert t._pending_deletes() == [] and not t.describe()["pending_delete"]


def test_an_install_opted_in_before_the_secret_gets_one(tmp_path):
    t, saved = make(tmp_path, enabled=True, install_id="5b0e2c1a-0000-4000-8000-000000000000")
    assert SECRET_SHAPE.fullmatch(t.install_secret) and saved == {"telemetry_install_secret": t.install_secret}


def test_from_settings_reads_the_secret(tmp_path):
    from types import SimpleNamespace

    s = SimpleNamespace(data_dir=tmp_path, telemetry_enabled=True,
                        telemetry_install_id="5b0e2c1a-0000-4000-8000-000000000000",
                        telemetry_install_secret="s" * 43, telemetry_opted_in=None, telemetry_asked=True)
    assert telemetry.from_settings(s, "0.6.1", environ={}).install_secret == "s" * 43


def test_the_secret_is_never_shown_or_logged(tmp_path, caplog):
    """Not in Settings > Privacy (describe), not in What's sent (snapshot), not in any log line, through
    a send, a refusal, a failing delete and a confirmed one."""
    caplog.set_level(logging.DEBUG)
    collector = Collector()
    t, _ = make(tmp_path, interval_s=60)
    t.opt_in()
    secrets_seen = [t.install_secret]
    t.emit("app_started", filing_format="aiff")
    run_tick(t, httpx.MockTransport(collector))
    t.emit("app_started", filing_format="aiff")
    t._next_send = 0
    run_tick(t, httpx.MockTransport(lambda r: httpx.Response(403, json={"error": "not_owner"})))
    shown = json.dumps(t.describe()) + json.dumps(t.snapshot())
    t.reset_id()
    secrets_seen.append(t.install_secret)
    run_tick(t, httpx.MockTransport(lambda r: httpx.Response(403)))
    t.opt_out()
    (tmp_path / DELETE_RETRY).unlink(missing_ok=True)
    run_tick(t, httpx.MockTransport(collector))
    shown += json.dumps(t.describe())
    for secret in secrets_seen:
        assert secret not in shown
        assert secret not in caplog.text


def test_the_privacy_api_never_returns_the_secret(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from flackey.web import telemetry as telemetry_web

    t, _ = make(tmp_path)
    telemetry.install(t)
    try:
        app = FastAPI()
        app.include_router(telemetry_web.router())
        c = TestClient(app)
        on = c.put("/api/telemetry", json={"enabled": True}).text
        secret = t.install_secret
        bodies = on + c.get("/api/telemetry").text + c.get("/api/telemetry/log").text
        bodies += c.get("/api/telemetry/catalog").text + c.post("/api/telemetry/new-id").text
        assert secret not in bodies and t.install_secret not in bodies
    finally:
        telemetry.uninstall()


# -- review 212 (final): in-flight opt-out, failure-proof sessions, corrupt outbox, 410, stale marker, no URL --


@pytest.mark.parametrize("action", ["opt_out", "reset_id"])
def test_opt_out_or_new_id_during_a_send_writes_nothing_back(tmp_path, action):
    """The owner flips stats off (or presses New ID) while a batch is on the wire. When the answer comes back,
    the old outbox and sent log must not be written again, and no old-ID event may leave under the new ID."""
    t, _ = make(tmp_path)
    t.opt_in()
    old = t.install_id
    for _ in range(250):                          # more than one batch, so there is a "rest" to write back
        t.emit("app_started", filing_format="aiff")
    t._flush()
    seen: list[dict] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/batch":
            body = json.loads(gzip.decompress(request.content))
            seen.append(body)
            if len(seen) == 1:
                getattr(t, action)()              # lands while this POST is in flight
        return httpx.Response(202, json={})

    run_tick(t, httpx.MockTransport(answer))
    assert not (tmp_path / OUTBOX).exists() and not (tmp_path / SENT).exists()
    if action == "reset_id":
        t._next_send = 0
        run_tick(t, httpx.MockTransport(answer))
        assert seen[0]["install_id"] == old
        assert len(seen) == 1                    # nothing of the old ID was left to go under the new one


def test_an_event_racing_opt_out_is_not_kept(tmp_path, monkeypatch):
    """emit passes its enabled check on a worker thread, then opt_out clears the queue, then emit appends:
    the event must not survive into the next opt-in's ID."""
    from flackey.telemetry import client

    t, _ = make(tmp_path)
    t.opt_in()
    real = client.schema()

    class Racing:
        def clean(self, event, fields):
            t.opt_out()                           # lands between the check and the append
            return real.clean(event, fields)

    monkeypatch.setattr(client, "schema", lambda: Racing())
    t.emit("app_started", filing_format="aiff")
    monkeypatch.setattr(client, "schema", lambda: real)
    assert not t._queue
    t.opt_in()
    assert not [e for e in t._queue if e.get("filing_format") == "aiff"]


def test_end_session_never_raises_and_still_clears_the_marker(tmp_path, monkeypatch):
    t, _ = make(tmp_path)
    t.opt_in()
    t.emit("app_started", filing_format="aiff")

    def boom(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(t, "_flush", boom)
    monkeypatch.setattr(t, "_save_state", boom)
    t.end_session()                               # disk full at quit: must not break shutdown
    assert not (tmp_path / "telemetry-session").exists()


def test_start_session_never_raises(tmp_path, monkeypatch):
    t, _ = make(tmp_path)
    t.opt_in()

    def boom(*_a, **_k):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(t, "_save_state", boom)
    assert t.start_session() == {}


def test_save_state_survives_a_concurrent_bump(tmp_path):
    """json.dumps over the live dict while a worker thread bumps it raised 'dictionary changed size'."""
    import threading

    t, _ = make(tmp_path)
    t.opt_in()
    stop = threading.Event()

    def bump():
        i = 0
        while not stop.is_set():
            with t._io:
                t._state[f"k{i % 50}"] = i
                t._state.pop(f"k{(i + 25) % 50}", None)
            i += 1

    th = threading.Thread(target=bump)
    th.start()
    try:
        for _ in range(300):
            t._save_state()
    finally:
        stop.set()
        th.join()


def test_health_daily_is_sent_once_when_two_threads_roll_the_day(tmp_path):
    import threading

    day = [dt.date(2026, 11, 15)]
    t, _ = make(tmp_path, today=lambda: day[0])
    t.opt_in()
    t.health_tick(60, soulseek=True)
    day[0] = dt.date(2026, 11, 16)
    go = threading.Barrier(8)

    def roll():
        go.wait()
        t._bump_state("requests_finished")

    threads = [threading.Thread(target=roll) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(_health(t)) == 1


def _health(t):
    return [e for e in t.snapshot()["pending"] if e["event"] == "health_daily"]


def test_a_day_the_app_stayed_open_still_sends_its_health(tmp_path):
    """An app left open for days checks in for each of them, not only for the days it was launched."""
    day = [dt.date(2026, 11, 15)]
    t, _ = make(tmp_path, today=lambda: day[0])
    t.opt_in()
    t.health_tick(60, soulseek=True)
    day[0] = dt.date(2026, 11, 16)
    t.health_tick(3600, soulseek=True)       # rolls the 15th
    t.health_tick(3600, soulseek=False)
    day[0] = dt.date(2026, 11, 17)
    t.health_tick(60, soulseek=True)         # rolls the 16th: no launch that day, the app just stayed open
    sent = {e["event_date"]: e for e in _health(t)}
    assert sorted(sent) == ["2026-11-15", "2026-11-16"]
    assert sent["2026-11-16"]["sessions"] == 0 and sent["2026-11-16"]["uptime"] == "1-6h"
    assert sent["2026-11-16"]["soulseek_up"] == "50-90%"


def test_a_day_with_no_launch_and_no_uptime_sends_nothing(tmp_path):
    day = [dt.date(2026, 11, 15)]
    t, _ = make(tmp_path, today=lambda: day[0])
    t.opt_in()
    day[0] = dt.date(2026, 11, 16)
    t.health_tick(0)                         # rolls the 15th; the 16th starts with nothing in it
    day[0] = dt.date(2026, 11, 17)
    t.health_tick(0)
    assert [e["event_date"] for e in _health(t)] == ["2026-11-15"]


def test_a_launch_after_a_rollover_while_open_does_not_send_the_day_again(tmp_path):
    """The rollover saves the new day at once, so a crash before the minute's save cannot resend it."""
    day = [dt.date(2026, 11, 15)]
    t, _ = make(tmp_path, today=lambda: day[0])
    t.opt_in()
    t.health_tick(3600, soulseek=True)
    day[0] = dt.date(2026, 11, 16)
    t.health_tick(3600, soulseek=True)       # rolls the 15th, then the app dies before the minute's save
    assert len(_health(t)) == 1
    t2, _ = make(tmp_path, enabled=True, install_id=t.install_id, today=lambda: day[0])
    assert t2.start_session()["previous_exit"] == "crash"
    assert [e["event_date"] for e in _health(t2)] == ["2026-11-15"]   # the one already in the outbox


def test_a_day_open_with_stats_off_sends_nothing(tmp_path):
    day = [dt.date(2026, 11, 15)]
    t, _ = make(tmp_path, today=lambda: day[0])
    t.health_tick(3600, soulseek=True)
    day[0] = dt.date(2026, 11, 16)
    t.health_tick(3600, soulseek=True)
    assert _health(t) == []
    assert not (t.data_dir / "telemetry-state.json").exists()
    t.emit("request_finished", kind="yt_track", state="done")    # the other way a day rolls
    day[0] = dt.date(2026, 11, 17)
    t.emit("request_finished", kind="yt_track", state="done")
    assert not (t.data_dir / "telemetry-state.json").exists() and not (t.data_dir / "telemetry-outbox.jsonl").exists()


def test_a_corrupt_outbox_line_is_skipped_and_counted(tmp_path):
    collector = Collector()
    t, _ = make(tmp_path)
    t.opt_in()
    t.emit("app_started", filing_format="aiff")
    t._flush()
    with (tmp_path / OUTBOX).open("a", encoding="utf-8") as f:
        f.write('{"event":"app_sta\n["not", "an", "event"]\n')
    t.emit("app_started", filing_format="flac")
    assert len(t.snapshot()["pending"]) >= 2          # "What's sent" still opens
    run_tick(t, httpx.MockTransport(collector))
    (batch,) = collector.batches
    assert [e.get("filing_format") for e in batch["events"] if e["event"] == "app_started"][-2:] == ["aiff", "flac"]
    assert batch["dropped"] >= 1                      # the bad lines were counted (bucketed)
    assert (tmp_path / OUTBOX).read_text() == ""


def test_a_corrupt_sent_line_does_not_break_whats_sent(tmp_path):
    t, _ = make(tmp_path)
    t.opt_in()
    (tmp_path / SENT).write_text('{"event":"a"}\n{broken\n', encoding="utf-8")
    assert t.snapshot()["sent"] == [{"event": "a"}]


def test_schema_retired_stops_the_run_and_keeps_the_rest(tmp_path):
    calls = []

    def answer(r):
        calls.append(r)
        return httpx.Response(410, json={"error": "schema_retired", "min": 2})

    t, _ = make(tmp_path)
    t.opt_in()
    for _ in range(250):
        t.emit("app_started", filing_format="aiff")
    t._flush()
    run_tick(t, httpx.MockTransport(answer))
    assert t._stopped and len(calls) == 1
    t._next_send = 0
    run_tick(t, httpx.MockTransport(answer))
    assert len(calls) == 1                            # no draining batch by batch


@pytest.mark.parametrize(("raw", "sent"), [(0, 0), (1, 1), (3, 2), (7, 5), (50, 20), (999_999, 100)])
def test_dropped_is_sent_as_a_coarse_number(tmp_path, raw, sent):
    collector = Collector()
    t, _ = make(tmp_path)
    t.opt_in()
    t.emit("app_started", filing_format="aiff")
    t._dropped = raw
    run_tick(t, httpx.MockTransport(collector))
    assert collector.batches[0]["dropped"] == sent


def test_delete_retry_time_is_clamped_against_a_clock_jump(tmp_path):
    collector = Collector()
    now = [1_000_000.0]
    t, _ = make(tmp_path, clock=lambda: now[0])
    t.opt_in()
    t.opt_out()
    # written while the clock was a year ahead, then the clock was corrected
    (tmp_path / DELETE_RETRY).write_text(json.dumps({"attempts": 3, "next": now[0] + 365 * 86400}))
    run_tick(t, httpx.MockTransport(collector))
    assert collector.deletes == []                    # not yet: the usual wait still applies
    now[0] += MAX_BACKOFF_S + 1
    run_tick(t, httpx.MockTransport(collector))
    assert len(collector.deletes) == 1                # at most the longest backoff, not a year


def test_opt_out_removes_a_pending_update_marker(tmp_path):
    from flackey.telemetry.client import UPDATE_PENDING

    t, _ = make(tmp_path)
    t.opt_in()
    t.update_handed_over("0.7.0", "seamless")
    assert (tmp_path / UPDATE_PENDING).exists()
    t.opt_out()
    assert not (tmp_path / UPDATE_PENDING).exists()


def test_opting_in_later_does_not_report_a_stale_update(tmp_path):
    from flackey.telemetry.client import UPDATE_PENDING

    t, _ = make(tmp_path)
    (tmp_path / UPDATE_PENDING).write_text(json.dumps({"to": "0.5.0", "how": "seamless", "at": 1.0}))
    t.opt_in()
    assert not [e for e in t._queue if e["event"] == "update_step"]


@pytest.mark.parametrize("channel", ["packaged", "docker"])
def test_a_build_without_a_collector_never_asks(tmp_path, channel):
    t = Telemetry(tmp_path, version="0.6.1", url=None, built_url=None, channel=channel, platform_fields=MAC)
    assert t.describe()["available"] is False
    with pytest.raises(ValueError):
        t.opt_in()
    on = Telemetry(tmp_path, version="0.6.1", built_url="https://stats.example.test", channel=channel,
                   platform_fields=MAC)
    assert on.describe()["available"] is True
    local = Telemetry(tmp_path, version="0.6.1", url=None, mode="local", channel=channel, platform_fields=MAC)
    assert local.describe()["available"] is True


def test_the_privacy_api_says_unavailable_on_a_build_without_a_collector(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from flackey.web import telemetry as telemetry_web

    t = Telemetry(tmp_path, version="0.6.1", url=None, channel="packaged", platform_fields=MAC)
    telemetry.install(t)
    try:
        app = FastAPI()
        app.include_router(telemetry_web.router())
        c = TestClient(app)
        assert c.get("/api/telemetry").json()["available"] is False
        assert c.put("/api/telemetry", json={"enabled": True}).status_code == 409
    finally:
        telemetry.uninstall()


@pytest.mark.parametrize("switch", ["new_id", "opt_out_then_in"])
def test_the_old_ids_drop_count_never_rides_on_the_new_ids_first_batch(tmp_path, monkeypatch, switch):
    monkeypatch.setattr("flackey.telemetry.client.MAX_OUTBOX_EVENTS", 1)
    collector = Collector()
    t, _ = make(tmp_path)
    t.opt_in()
    for _ in range(4):
        t.emit("request_action", action="retry", count=buckets.n(1))
    t._flush()
    assert t._dropped >= 2                            # the old ID lost events
    if switch == "new_id":
        t.reset_id()
    else:
        t.opt_out()
        t.opt_in()
    new = t.install_id
    t.emit("app_started", filing_format="aiff")
    run_tick(t, httpx.MockTransport(collector))
    first = next(b for b in collector.batches if b["install_id"] == new)
    assert first["dropped"] == 0


def test_a_delete_queued_while_another_holds_the_files_waits_for_them(tmp_path):
    import threading

    t, _ = make(tmp_path)
    th = threading.Thread(target=t._queue_delete, args=("id-b", "secret-b"))
    with t._io:
        th.start()
        th.join(timeout=0.3)
        assert th.is_alive()                          # it waits rather than write under someone else
        assert not (tmp_path / PENDING_DELETE).exists()
    th.join(timeout=5)
    assert t._pending_deletes() == [("id-b", "secret-b")]


def test_a_delete_queued_while_the_owed_ones_are_being_settled_is_never_lost(tmp_path):
    """Opt-out or New ID landing between _send_deletes re-reading the owed list and writing it back."""
    import threading

    collector = Collector()
    t, _ = make(tmp_path)
    t._queue_delete("id-a", "secret-a")
    real = t._pending_deletes
    calls = []
    late = threading.Thread(target=t._queue_delete, args=("id-b", "secret-b"))

    def pending():
        result = real()
        if threading.current_thread() is threading.main_thread():
            calls.append(1)
            if len(calls) == 3:                       # the tail's re-read, inside the window
                late.start()
                late.join(timeout=0.3)
        return result

    t._pending_deletes = pending
    run_tick(t, httpx.MockTransport(collector))
    late.join(timeout=5)
    t._pending_deletes = real
    assert collector.deletes == ["id-a"]
    assert t._pending_deletes() == [("id-b", "secret-b")]


def test_events_lost_to_a_failed_outbox_write_are_counted_as_dropped_and_logged_once(tmp_path, monkeypatch, caplog):
    t, _ = make(tmp_path, url=None)
    t.opt_in()
    t._flush()
    before = t._dropped
    real = Telemetry._write_lines

    def full(path, lines):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Telemetry, "_write_lines", staticmethod(full))
    with caplog.at_level(logging.DEBUG, logger="flackey.telemetry.client"):
        t.emit("app_started", filing_format="aiff")
        t.emit("app_started", filing_format="flac")
        t._flush()                                    # disk full: two events gone
        t.emit("app_started", filing_format="wav")
        t._flush()                                    # still full: one more
    assert t._dropped == before + 3
    assert not t._queue
    assert sum("could not write the outbox" in r.getMessage() for r in caplog.records) == 1
    monkeypatch.setattr(Telemetry, "_write_lines", staticmethod(real))
    t.emit("app_started", filing_format="aiff")
    t._flush()                                        # the disk has room again
    assert [e.get("filing_format") for e in t.snapshot()["pending"]][-1] == "aiff"
    assert t._dropped == before + 3                   # a working write does not reset what was lost


def test_an_event_flushed_while_a_batch_is_on_the_wire_is_not_overwritten(tmp_path):
    """The sender reads the outbox, posts without holding the lock, then writes back what is left. A flush
    in between (the quit's `end_session`, on the main thread) must not be undone by that write."""
    t, _ = make(tmp_path)
    t.opt_in()
    t.emit("app_started", filing_format="aiff")
    t._flush()
    collector = Collector()

    def answer(request):
        t.emit("app_started", filing_format="flac")   # lands during the POST
        t._dropped += 2                               # and so does a drop, which must reach the next batch
        t._flush()
        return collector(request)

    run_tick(t, httpx.MockTransport(answer))
    (batch,) = collector.batches
    assert [e.get("filing_format") for e in batch["events"] if e["event"] == "app_started"] == ["aiff"]
    pending = [e.get("filing_format") for e in t.snapshot()["pending"] if e["event"] == "app_started"]
    assert pending == ["flac"]
    assert t._dropped == 2


def test_a_refused_batch_does_not_take_events_flushed_during_the_send_with_it(tmp_path):
    t, _ = make(tmp_path)
    t.opt_in()
    t.emit("app_started", filing_format="aiff")
    t._flush()

    def answer(request):
        t.emit("app_started", filing_format="flac")
        t._flush()
        return httpx.Response(400, json={"error": "invalid", "field": "x"})

    run_tick(t, httpx.MockTransport(answer))
    pending = [e.get("filing_format") for e in t.snapshot()["pending"] if e["event"] == "app_started"]
    assert pending == ["flac"]



# ---- Security review 2026-11-24 -------------------------------------------------------------------------

@pytest.mark.parametrize("kind, value", [
    ("uuid4", "5b0e2c1a-0000-4000-8000-000000000000\n"),
    ("date", "2026-11-24\n"),
])
def test_the_schema_matches_the_whole_value(kind, value):
    """Security review 2026-11-24 (S4, the app's half): an ID or a date is the whole string, nothing after it."""
    from flackey.telemetry.schema import Field
    field = Field({"type": kind}, {}, set())
    assert field.ok(value) is False
    assert field.ok(value.rstrip("\n")) is True


def test_a_new_id_starts_a_new_session_too(tmp_path):
    """S19: the session ID and sequence linked the old ID's rows to the new one's until the old were erased."""
    t, _ = make(tmp_path)
    t.opt_in()
    t.emit("app_started")
    before = t.session_id
    t.reset_id()
    assert t.session_id != before
    assert (tmp_path / MARKER).read_text(encoding="utf-8") == t.session_id
    t.emit("app_started")
    t._flush()
    first = t.snapshot()["pending"][0]
    assert first["session_id"] == t.session_id and first["seq"] == 0


def test_opting_in_again_starts_a_new_session(tmp_path):
    t, _ = make(tmp_path)
    t.opt_in()
    t.emit("app_started")
    first = t.session_id
    t.opt_out()
    t.opt_in()
    assert t.session_id != first
    assert (tmp_path / MARKER).read_text(encoding="utf-8") == t.session_id
    t.emit("app_started")
    t._flush()
    assert [(e["session_id"], e["seq"]) for e in t.snapshot()["pending"] if e["event"] == "app_started"] == [
        (t.session_id, 0)]


def test_an_owed_delete_is_sent_even_after_stats_are_switched_off_here(tmp_path):
    """L11: opted in, then FLACKEY_TELEMETRY=off. Turning stats off must still delete what was sent."""
    collector = Collector()
    on, _ = make(tmp_path)
    on.opt_in()
    held = on.install_id
    t, _ = make(tmp_path, enabled=True, install_id=held, install_secret=on.install_secret, mode="off")
    assert not t.available
    t.opt_out()
    run_tick(t, httpx.MockTransport(collector))
    assert collector.deletes == [held]


def test_the_local_demo_still_sends_no_delete(tmp_path):
    collector = Collector()
    t, _ = make(tmp_path, mode="local")
    t.opt_in()
    t.opt_out()
    run_tick(t, httpx.MockTransport(collector))
    assert collector.deletes == [] and collector.batches == []


def test_switched_off_here_the_held_id_is_still_described_so_the_page_can_offer_turning_it_off(tmp_path):
    """The app builds the client through `from_settings`; under FLACKEY_TELEMETRY=off it must still say which
    ID is held, or Settings > Privacy has nothing to turn off."""
    from flackey.config import Settings

    held = "5b0e2c1a-0000-4000-8000-000000000000"
    s = Settings(_env_file=None, data_dir=tmp_path, library_root=tmp_path / "lib", telemetry_enabled=True,
                 telemetry_install_id=held, telemetry_install_secret="s" * 43, telemetry_opted_in="2026-11-01",
                 telemetry_asked=True)
    t = telemetry.from_settings(s, "0.6.1", environ={"FLACKEY_TELEMETRY": "off",
                                                      "FLACKEY_TELEMETRY_URL": "http://127.0.0.1:8790"})
    d = t.describe()
    assert (d["available"], d["enabled"], d["id_prefix"]) == (False, False, held[:8])
    collector = Collector()
    t.opt_out()
    run_tick(t, httpx.MockTransport(collector))
    assert collector.deletes == [held] and t.describe()["id_prefix"] is None
