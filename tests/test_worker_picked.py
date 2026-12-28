"""What the worker does with a file a person picked by hand (`worker.picked`): that file only, checked, then
filed, held or tried again. Only fakes: no Soulseek, no Deezer, no Telegram."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

from flackey.fingerprint import AcousticReference, FingerprintResult
from flackey.models import CatalogTrack, Query, RequestKind, RequestState
from flackey.picked import add_pick, read_typed
from flackey.reference import NO_MATCHING_PREVIEW, PreviewLookup
from flackey.source import LosslessError, LosslessUnavailable
from flackey.store import Store
from flackey.tag import read_tags
from flackey.verify import Disguised, ToolMissing, VerifyError
from flackey.web.failure import diagnose, load
from flackey.worker import MAX_ATTEMPTS
from flackey.worker import lossless_attempt as lossless_attempt_mod
from flackey.worker import picked as picked_mod
from tests.conftest import requires_ffmpeg
from tests.test_worker import FakeSource, FakeTagLookup
from tests.test_worker_lossless import FakeDetector, _flac, lenv, lf, make  # noqa: F401 -- lenv is a fixture

pytestmark = requires_ffmpeg

ARTIST, TITLE = "Hallucinogen", "LSD"
REF = AcousticReference("deezer", "6025986", [[1, 2, 3]], [1, 2, 3], 0.0, 30.0)
FOUND = PreviewLookup(REF, "deezer:6025986")
NONE = PreviewLookup(None, NO_MATCHING_PREVIEW)
DOWN = PreviewLookup(None, "deezer search failed: ConnectError", unavailable=True)


def own(store, tmp_path, artist=ARTIST, title=TITLE, mix="Original Mix", duration=3) -> int:
    path = tmp_path / f"{store.conn.total_changes}.aiff"
    path.write_bytes(b"x")
    return store.add_track(path=path, fmt="aiff", bitrate_kbps=1411, cutoff_hz=22050, file_size=1, artist=artist,
                           title=title, mix_name=mix, duration_s=duration, isrc=None,
                           catalog_track_id=None, request_id=None)


# -- the worker -------------------------------------------------------------------------------------------

class Env:
    """The lossless tests' environment, with the picked path's own seams faked too."""

    def __init__(self, parts, monkeypatch, tmp_path):
        self.settings, self.store, self.notifier, self.provider, self.fp, self.clock = parts
        self.lenv, self.good = parts, self.provider.audio["a"]
        self.provider.files = [lf("other")]
        self.preview, self.asked = FOUND, []
        self.detector = FakeDetector()
        self.lookup = FakeTagLookup()
        monkeypatch.setattr(picked_mod, "verify", self.detector)

        async def preview(cand, http, tmp_dir, *, cpu=None):
            self.asked.append((cand.artist, cand.title, cand.mix_name, cand.duration_s))
            return self.preview

        monkeypatch.setattr(picked_mod, "preview_reference", preview)
        self.source = FakeSource([])
        self.worker = make(parts, source=self.source, tag_lookup=self.lookup)
        self.covers = []

        async def cover(url):
            self.covers.append(url)

        self.worker.artwork_fetch = cover

    def pick(self, file=None, artist=ARTIST, title=TITLE, version="") -> int:
        return add_pick(self.store, file or lf(), read_typed(artist, title, version))[0]

    async def run(self, rid=None, **kw):
        req = await self.worker.process(rid or self.pick(**kw))
        # whatever happened: nothing is left behind, nobody else's file, no search and no Telegram
        assert not self.settings.tmp_dir.exists() or not list(self.settings.tmp_dir.iterdir())
        assert not [p for p in self.settings.slskd_downloads.rglob("*") if p.is_file()]
        assert self.provider.searches == [] and set(self.provider.downloaded) <= {"a"}
        assert self.source.fetched == [] and not self.worker.status.get("fetch_progress")
        return req

    def library(self) -> list[str]:
        root = self.settings.library_root
        return sorted(str(p.relative_to(root)) for p in root.rglob("*.aiff")) if root.exists() else []

    def evidence(self, req) -> dict:
        return {e.kind: e.value for e in self.store.list_evidence(req.track_id)}


@pytest.fixture
def env(lenv, monkeypatch, tmp_path):  # noqa: F811
    return Env(lenv, monkeypatch, tmp_path)


MISMATCH = FingerprintResult("failed", 0.31, None, "best score 0.31", [1], [2])


async def test_a_match_is_filed_with_the_typed_name_and_normal_tags(env):
    r = await env.run(version="Extended Mix")
    t = env.store.get_track(r.track_id)
    assert r.state == RequestState.DONE and env.provider.downloaded == ["a"]
    assert env.asked == [(ARTIST, TITLE, "Extended Mix", 3)]
    assert env.library() == ["Hallucinogen/Hallucinogen - LSD (Extended Mix).aiff"]
    assert (t.artist, t.title, t.mix_name, t.source, t.source_fmt, t.duration_s) == (
        ARTIST, TITLE, "Extended Mix", "soulseek", "flac", 3)
    tags = read_tags(t.path)
    assert (tags["title"], tags["label"]) == ("LSD (Extended Mix)", "Sacred Technology")
    assert tags["comment"].startswith("flackey: verified aiff · ")
    assert len(env.lookup.asked) == 1 and env.covers
    ev = env.evidence(r)
    assert ev["picked"] == {"recording": "matched"} and ev["recording_match"]["status"] == "matched"
    assert ev["source"]["source_fmt"] == "flac" and not {"extended", "extended_offer", "version_check"} & set(ev)
    assert env.store.get_attempt_for_request(r.id).outcome == "filed"
    assert "chosen by you" in env.notifier.sent[-1][0]


async def test_no_preview_files_it_marked_unchecked_with_no_catalogue_details(env):
    env.preview = NONE
    r = await env.run()
    t = env.store.get_track(r.track_id)
    assert r.state == RequestState.DONE and env.library() == ["Hallucinogen/Hallucinogen - LSD.aiff"]
    assert env.lookup.asked == [] and env.covers == []
    tags = read_tags(t.path)
    assert not any(tags.get(k) for k in ("label", "genre", "date", "isrc", "catalognumber"))
    assert tags["comment"].startswith("flackey: unverified aiff, chosen by you, recording not checked · ")
    ev = env.evidence(r)
    assert ev["picked"] == {"recording": "not_checked", "reason": NONE.reason}
    assert "recording_match" not in ev and "fingerprint" not in ev
    assert "recording not checked" in env.notifier.sent[-1][0]
    assert env.store.get_catalog_track(r.catalog_track_id).artwork_url is None


async def test_a_stored_catalogue_row_is_never_overwritten(env):
    theirs = CatalogTrack(id=-6025986, isrc="I", artist="Real", title="Record", mix_name="Original Mix",
                          label="L", genre="G")
    env.store.upsert_catalog_track(theirs)
    r = await env.run()
    assert r.catalog_track_id not in (None, -6025986)
    assert env.store.get_catalog_track(-6025986).title == "Record"


async def test_a_check_that_cannot_run_now_is_retried_before_anything_downloads(env):
    env.preview = DOWN
    rid = env.pick()
    for n in range(1, MAX_ATTEMPTS):
        r = await env.run(rid)
        assert (r.state, r.attempts) == (RequestState.QUEUED, n) and r.retry_after
    r = await env.run(rid)
    assert r.state == RequestState.ERROR and "couldn't be checked" in r.error_message
    assert env.provider.downloaded == [] and env.library() == []


async def test_a_fingerprint_that_could_not_run_is_never_filed_as_unchecked(env):
    env.fp.result = FingerprintResult("skipped", None, None, "fpcalc is not installed")
    r = await env.run()
    assert r.state == RequestState.QUEUED and env.library() == []
    assert env.store.get_attempt_for_request(r.id).outcome == "fingerprint_unavailable"


async def test_a_missing_ffmpeg_costs_no_download(env, monkeypatch):
    monkeypatch.setattr(picked_mod, "tool_path", lambda name: None)
    r = await env.run()
    assert r.state == RequestState.QUEUED and env.provider.downloaded == []


@pytest.mark.parametrize("fake,mismatch,preview,kind,warnings,recording", [
    (False, True, FOUND, "different_recording", ["recording"], "mismatch"),
    (True, False, FOUND, "quality", ["quality"], "matched"),
    (True, False, NONE, "quality", ["quality"], "not_checked"),
    (True, True, FOUND, "quality", ["quality", "recording"], "mismatch"),
])
async def test_a_doubtful_file_is_held_with_every_warning(env, fake, mismatch, preview, kind, warnings, recording):
    env.preview = preview
    if fake:
        env.detector.refuse(env.good)
    if mismatch:
        env.fp.result = MISMATCH
    r = await env.run()
    assert r.state == RequestState.REJECTED and r.track_id is None and env.library() == []
    rj = env.store.get_rejection_for_request(r.id)
    assert rj.kind == kind and (rj.cutoff_hz is not None) == fake
    assert Path(rj.audio_path).read_bytes() == env.good.read_bytes()        # the very bytes, untouched
    assert Path(rj.audio_path).parent == env.settings.rejected_dir
    told = json.loads(rj.analysis)["picked"]
    assert (told["warnings"], told["recording"], told["source_fmt"]) == (warnings, recording, "flac")
    # until listening is enforced (the next change), the old button must not file it
    with pytest.raises(ValueError):
        await env.worker.accept_rejection(r.id)
    assert Path(rj.audio_path).exists() and env.library() == []


@pytest.mark.parametrize("score,filed", [(0.90, True), (0.89, False), (0.824, False)])
async def test_a_score_unrelated_tracks_can_reach_is_not_a_match(env, score, filed):
    """0.824 is what two unrelated techno tracks scored. Such a file is held, and nothing calls it a match."""
    env.fp.result = replace(env.fp.result, status="matched", score=score)
    r = await env.run()
    assert (r.state == RequestState.DONE) == filed == bool(env.library()) == bool(env.lookup.asked)
    seen = env.store.get_attempt_for_request(r.id)
    if filed:
        assert env.evidence(r)["picked"] == {"recording": "matched"}
        return
    rj = env.store.get_rejection_for_request(r.id)
    told = json.loads(rj.analysis)["picked"]
    assert r.state == RequestState.REJECTED and Path(rj.audio_path).read_bytes() == env.good.read_bytes()
    assert (told["warnings"], told["recording"]) == ([], "not_checked") and f"{score:.2f}" in told["reason"]
    assert "couldn't be confirmed" in rj.reason and "different recording" not in rj.reason
    assert seen.fingerprint["status"] == "skipped" and seen.outcome == "fingerprint_failed"
    line = diagnose(load(env.store, r.id))
    assert "couldn't be confirmed" in line and "different recording" not in line


async def test_a_file_that_could_not_be_held_is_an_error_not_a_silent_loss(env, monkeypatch):
    env.fp.result = MISMATCH
    monkeypatch.setattr(env.worker, "_keep_rejected", lambda req, tmp: None)
    r = await env.run()
    assert r.state == RequestState.ERROR and "kept aside" in r.error_message


@pytest.mark.parametrize("version", ["", "Extended Mix"])
async def test_a_track_already_owned_is_not_downloaded(env, tmp_path, version):
    tid = own(env.store, tmp_path, mix=version or "Original Mix")
    r = await env.run(version=version)
    assert (r.state, r.track_id) == (RequestState.DUPLICATE, tid) and env.provider.downloaded == []


async def test_owning_another_version_does_not_stop_the_typed_one(env, tmp_path):
    own(env.store, tmp_path)
    assert (await env.run(version="Extended Mix")).state == RequestState.DONE


async def test_a_file_already_at_that_name_is_never_touched(env):
    there = env.settings.library_root / "Hallucinogen" / "Hallucinogen - LSD.aiff"
    there.parent.mkdir(parents=True)
    there.write_bytes(b"mine")
    r = await env.run()
    assert r.state == RequestState.DUPLICATE and there.read_bytes() == b"mine" and env.provider.downloaded == []


async def test_a_file_that_appears_during_the_download_is_never_touched(env):
    there = env.settings.library_root / "Hallucinogen" / "Hallucinogen - LSD.aiff"
    original = env.provider.download

    async def slow(file, **kw):
        there.parent.mkdir(parents=True)
        there.write_bytes(b"mine")
        return await original(file, **kw)

    env.provider.download = slow
    r = await env.run()
    assert r.state == RequestState.DUPLICATE and there.read_bytes() == b"mine"


async def test_hostile_names_stay_inside_the_library(env):
    r = await env.run(artist="../../../a", title="/etc/x", version="..\\..\\c")
    path = env.store.get_track(r.track_id).path
    assert r.state == RequestState.DONE and path.resolve().is_relative_to(env.settings.library_root.resolve())


@pytest.mark.parametrize("error,wait_s,words", [
    (LosslessError("still queued", "queued"), 900, "queue"),
    (LosslessError("no bytes", "first_byte_timeout"), 30, "sharer"),
    (LosslessError("Completed, Rejected", "transfer_failed"), 30, "offline"),
    (LosslessError("stopped", "transfer_timeout"), 30, "stopped"),
    ])
async def test_a_sharer_that_does_not_send_is_asked_again_and_then_it_says_so(env, error, wait_s, words):
    env.provider.download_error = error
    rid = env.pick()
    r = await env.run(rid)
    assert r.state == RequestState.QUEUED and words in r.flag_reason
    assert f"Retrying in {wait_s} s" in env.notifier.sent[-1][0]
    assert env.store.get_attempt_for_request(rid).outcome == error.outcome
    await env.run(rid)
    r = await env.run(rid)
    assert (r.state, r.failed_stage) == (RequestState.ERROR, "download")
    assert words in r.error_message and "another copy" in r.error_message
    assert env.provider.downloaded == ["a"] * MAX_ATTEMPTS                  # that file only, never another
    env.provider.download_error = None
    await env.worker.retry(rid)
    assert env.store.get_request(rid).state == RequestState.QUEUED


@pytest.mark.parametrize("when", ["before", "at the request", "during"])
async def test_soulseek_being_down_is_not_blamed_on_the_sharer(env, when):
    if when == "before":
        env.provider.health_status = "unreachable"
    elif when == "at the request":
        env.provider.download_error = LosslessUnavailable("slskd http 500", "http_5xx")
    else:
        async def cut_off(file, **kw):
            env.provider.health_status = "disconnected"
            raise LosslessError("Completed, Errored", "transfer_failed")
        env.provider.download = cut_off
    rid = env.pick()
    r = await env.run(rid)
    assert r.state == RequestState.QUEUED and r.flag_reason == "Soulseek isn't connected right now."
    await env.run(rid)
    r = await env.run(rid)
    assert r.state == RequestState.ERROR and "sharer" not in r.error_message and "another copy" not in r.error_message


async def test_a_version_that_is_a_name_with_original_in_it_reaches_the_library_whole(env):
    r = await env.run(version="Original Sin Remix")
    assert r.state == RequestState.DONE and env.library() == ["Hallucinogen/Hallucinogen - LSD (Original Sin Remix).aiff"]
    assert read_tags(env.store.get_track(r.track_id).path)["title"] == "LSD (Original Sin Remix)"


async def test_soulseek_still_signing_in_costs_no_try(env):
    env.provider.health_status = "connecting"
    env.worker._started_at = env.clock()
    rid = env.pick()
    r = await env.run(rid)
    assert (r.state, r.attempts) == (RequestState.QUEUED, 0) and r.retry_after
    env.clock.t += 10_000
    assert (await env.run(rid)).attempts == 1 and env.provider.downloaded == []


async def test_no_soulseek_at_all_is_said_at_once(env):
    env.worker.providers = []
    r = await env.run()
    assert r.state == RequestState.ERROR and "Soulseek" in r.error_message


@pytest.mark.parametrize("error,state,outcome", [
    (VerifyError("cut short"), RequestState.QUEUED, "damaged"),
    (ToolMissing("ffmpeg"), RequestState.QUEUED, "verify_unavailable"),
    (Disguised("an MP3"), RequestState.ERROR, "verify_failed")])
async def test_a_file_that_cannot_be_checked_is_never_filed(env, error, state, outcome):
    env.detector.fail(env.good, error)
    r = await env.run()
    assert r.state == state and env.store.get_attempt_for_request(r.id).outcome == outcome and env.library() == []


async def test_a_file_of_another_length_than_advertised_is_not_filed(env):
    r = await env.run(file=lf(length_s=300))
    assert r.state == RequestState.ERROR and "length" in r.error_message and env.library() == []


async def test_a_full_disk_stops_before_the_download(env, monkeypatch):
    monkeypatch.setattr(picked_mod, "free_bytes", lambda p: 1)
    r = await env.run()
    assert r.state == RequestState.ERROR and "space" in r.error_message and env.provider.downloaded == []


async def test_a_stored_file_that_does_not_read_back_ends_in_a_clear_error(env):
    rid = env.pick()
    env.store.conn.execute("UPDATE requests SET picked_file='{'")
    r = await env.run(rid)
    assert r.state == RequestState.ERROR and "Search again" in r.error_message


async def test_a_restart_goes_on_with_the_same_file(env):
    rid = env.pick()
    env.store.set_state(rid, RequestState.FETCHING)
    store = Store(env.settings.db_path)
    store.reset_inflight()
    worker = make((env.settings, store, *env.lenv[2:]), source=env.source)
    r = await worker.process(rid)
    assert r.state == RequestState.DONE and env.provider.downloaded == ["a"] and env.provider.searches == []


async def test_stopping_the_download_leaves_nothing_behind(env):
    started = asyncio.Event()

    async def forever(file, **kw):
        started.set()
        await asyncio.Event().wait()

    env.provider.download = forever
    rid = env.pick()
    env.worker._start_due()
    await asyncio.wait_for(started.wait(), 5)
    await env.worker.cancel_and_settle(rid)
    assert env.store.get_request(rid).state == RequestState.CANCELLED
    assert not env.settings.tmp_dir.exists() or not list(env.settings.tmp_dir.iterdir())


@pytest.mark.parametrize("preview", [FOUND, NONE])
async def test_a_file_that_waits_for_the_drive_is_filed_the_same_later(env, monkeypatch, preview):
    from flackey.worker import filing as filing_mod
    away = {"drive": "MUSIC"}

    async def missing(path, timeout=5):
        return away["drive"]

    monkeypatch.setattr(filing_mod, "missing_drive_soon", missing)
    env.preview = preview
    r = await env.run()
    assert r.state == RequestState.WAITING_FOR_DRIVE and env.library() == []
    away["drive"] = None
    assert await env.worker.file_waiting() == 1
    r = env.store.get_request(r.id)
    assert r.state == RequestState.DONE
    assert env.evidence(r)["picked"]["recording"] == ("matched" if preview is FOUND else "not_checked")


@pytest.mark.parametrize("extended", ["always", "ask"])
async def test_the_extended_preference_and_offer_do_not_apply(env, extended):
    env.settings.extended_mixes = extended
    r = await env.run()
    assert env.store.get_track(r.track_id).mix_name == "Original Mix"
    assert env.provider.searches == [] and not env.store.tracks_with_evidence("extended_offer", "pending", limit=5)


# -- everything else is left alone ------------------------------------------------------------------------

async def test_other_requests_never_enter_the_picked_path(env, monkeypatch):
    async def never(*a, **kw):
        raise AssertionError("an ordinary request took the picked path")

    monkeypatch.setattr(env.worker, "_process_picked", never)
    monkeypatch.setattr(lossless_attempt_mod, "verify", env.detector)
    env.provider.files = [lf("a", path="V\\Hallucinogen - LSD.flac")]
    env.settings.source_enabled = False
    rid = env.store.add_request("Hallucinogen - LSD", RequestKind.TEXT,
                                query=Query(raw="x", artist=ARTIST, title=TITLE, duration_s=3))
    env.store.set_reference(rid, REF.to_dict())
    r = await env.worker.process(rid)
    assert r.state == RequestState.DONE and env.provider.searches and "picked" not in env.evidence(r)


