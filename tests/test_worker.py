import asyncio
import json
import logging
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from flackey import deezer as deezer_mod
from flackey import worker as worker_mod
from flackey.config import Settings
from flackey.fingerprint import AcousticReference, FingerprintError, FingerprintResult
from flackey.match import decide
from flackey.models import (
    RETRYABLE_STATES,
    Candidate,
    CatalogTrack,
    Query,
    RequestKind,
    RequestState,
    Verdict,
)
from flackey.notify import MemoryNotifier
from flackey.reference import Identification
from flackey.source import SourceError, SourceNotFound, SourceTimeout, SourceUnauthorized
from flackey.store import Store
from flackey.tag import read_tags
from flackey.tag_lookup import FoundTags
from flackey.worker import Worker, catalog_candidate
from flackey.worker import acoustic as acoustic_mod
from flackey.worker import filing as filing_mod
from flackey.worker import pipeline as pipeline_mod
from flackey.youtube import YouTubeError
from tests.conftest import requires_ffmpeg

pytestmark = requires_ffmpeg

CT = CatalogTrack(id=16552105, isrc="UKU932231081", artist="Astral Projection", title="Into the Void",
                  mix_name="Original Mix", label="Sacred Technology", genre="Psy-Trance", release_date="2022-06-03",
                  bpm=142, key="A Major", duration_ms=442816, artwork_url="https://img/x.jpg")
# The fake source produces a 3-second file and `good_cand()` says duration_s=3. Tests that must reach
# filing therefore override CT with duration_ms=3000 (full duration points, so `decide` auto-accepts) and
# use the raw text "astral projection into the void" (so `best_match` finds CT: the text "q" scores 0).
# Tests that only exercise the park/error paths can keep "q" and the 442 s CT.
TEXT = "astral projection into the void"


def _mp3(path: Path, kbps: int = 320, seconds: int = 3) -> Path:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"anoisesrc=color=white:seed=1:sample_rate=44100:duration={seconds}",
                    "-c:a", "libmp3lame", "-b:a", f"{kbps}k", str(path)], check=True)
    return path


class FakeSource:
    name = "deezer_bot"

    def __init__(self, cands=None, error=None, kbps=320, fetch_error=None):
        self.cands, self.error, self.kbps, self.fetch_error = cands or [], error, kbps, fetch_error
        self.fetched = []
        self.searches = 0

    async def search(self, query: Query):
        self.searches += 1
        if self.error:
            raise self.error
        return [Candidate(**c.__dict__) for c in self.cands]

    async def fetch(self, cand: Candidate, dest_dir: Path) -> Path:
        self.fetched.append(cand.source_ref)
        if self.fetch_error:
            raise self.fetch_error
        dest_dir.mkdir(parents=True, exist_ok=True)
        return _mp3(dest_dir / f"{cand.deezer_id}.mp3", self.kbps)


async def no_art(url: str):
    return None


def good_cand() -> Candidate:
    return Candidate(source="deezer_bot", source_ref="dz_track:1754956977:send", artist="Astral Projection",
                     title="Into the Void", duration_s=3, deezer_id=1754956977, isrc="UKU932231081", rank=1)


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    settings = Settings(_env_file=None, telegram_api_id=1, telegram_api_hash="h",
                        library_root=tmp_path / "lib", data_dir=tmp_path / "data")
    store = Store(settings.db_path)
    notifier = MemoryNotifier()

    # Every filed request now fetches an acoustic reference first, and `good_cand()` carries a real Deezer
    # id -- without this the suite would call api.deezer.com for it.
    async def fake_deezer(deezer_id, http, tmp_dir):
        return AcousticReference("deezer", str(deezer_id), [[1, 2, 3]], [1, 2, 3], 0.0, 30.0)

    monkeypatch.setattr(acoustic_mod, "deezer_reference", fake_deezer)

    # Since issue #68 every YT_TRACK request with a source_url fetches its video before choosing a record,
    # so without this the suite would run yt-dlp. A permanent failure on purpose: Task 15 makes transient
    # yt-dlp failures retry, and the fixture must stay off that ladder. Tests about the audio path
    # override it with `_video_ref`.
    async def fake_youtube(url, tmp_dir, *, duration_s=None):
        raise FingerprintError("no video audio in tests")

    monkeypatch.setattr(acoustic_mod, "youtube_reference", fake_youtube)

    # Since issue #68 the lossy copy is fingerprinted before it is filed, and every request in this file
    # files the lossy copy. Without this the suite would run fpcalc against the fake reference above --
    # which answers "skipped" wherever chromaprint is not installed (CI) and "failed" wherever it is,
    # because three made-up frames match no real audio. Answered the way `fingerprint.check` answers:
    # "skipped" carrying the caller's reason when there is no reference at all, "matched" otherwise.
    # Tests about a download that is the wrong recording live in `test_worker_lossless.py`, which has a
    # fake whose result they can set.
    async def fake_check(path, reference, *, minimum, missing=""):
        if reference is None:
            return FingerprintResult("skipped", None, None, missing or "no acoustic reference for this request")
        return FingerprintResult("matched", 0.98, 12.3, f"{reference.label} found at 12.3 s, score 0.98",
                                 [1, 2, 3], [4, 5, 6], reference.label)

    monkeypatch.setattr(acoustic_mod, "fingerprint_check", fake_check)
    return settings, store, notifier


async def _video_ref(url, tmp_dir, *, duration_s=None):
    """A stand-in for the request's own video, for the tests where audio picks the record."""
    return AcousticReference("youtube", "abc", [[1, 2, 3]], [1, 2, 3, 4], 0.0, 30.0)


def make_worker(env, source):
    settings, store, notifier = env
    return Worker(store, source, notifier, settings, artwork_fetch=no_art)


def with_stored_record(store, raw: str, record: CatalogTrack, cand: Candidate, query: Query | None = None) -> int:
    """A request identified before Beatport was removed, as a restart finds it: its Beatport record stored
    and on the row, its candidate chosen. `process` resumes it straight at the fetch."""
    rid = store.add_request(raw, RequestKind.TEXT, query=query)
    store.upsert_catalog_track(record)
    saved = store.add_candidates(rid, [cand])
    store.update_request(rid, catalog_track_id=record.id, chosen_candidate_id=saved[0].id)
    return rid


async def test_happy_path_files_tags_exports(env):
    settings, store, notifier = env
    w = make_worker(env, FakeSource([good_cand()]))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE and r.confidence == 100 and r.chosen_candidate_id is not None
    track = store.get_track(r.track_id)
    assert track.path == settings.library_root / "Astral Projection" / "Astral Projection - Into the Void.mp3"
    assert track.path.exists() and track.isrc == "UKU932231081"
    assert track.verified_at is not None and track.spectrogram_path.exists()
    assert not list(settings.tmp_dir.glob("*.mp3"))
    # No playlist of the owner's to export; only "Flackey - New", which now holds the track
    assert [p.name for p in (settings.library_root / "Playlists").iterdir()] == ["Flackey - New.m3u8"]
    assert "Astral Projection - Into the Void.mp3" in (settings.library_root / "Playlists" / "Flackey - New.m3u8").read_text()
    assert notifier.sent[-1][0].startswith("Done: Astral Projection – Into the Void")
    assert "BPM" not in notifier.sent[-1][0] and "A Major" not in notifier.sent[-1][0]  # Rekordbox analyzes both



async def test_a_track_that_waited_for_soulseek_announces_itself_when_filed(env):
    """Idea 1: a track parked on the long wait is the one the owner was told would come, so its filing is
    handed to `on_found` (a system notification in the app). One filed on its first pass says nothing."""
    _, store, _ = env
    w = make_worker(env, FakeSource([good_cand()]))
    found: list[str] = []
    w.on_found = found.append
    fresh = store.add_request(TEXT, RequestKind.TEXT)
    assert (await w.process(fresh)).state == RequestState.DONE and found == []
    store.delete_request(fresh)
    for path in w.settings.library_root.rglob("*.mp3"):
        path.unlink()
    waited = store.add_request(TEXT, RequestKind.TEXT)
    store.update_request(waited, attempts=5, flag_reason="waiting for Soulseek: nobody sharing it came online")
    assert (await w.process(waited)).state == RequestState.DONE
    assert found == ["Astral Projection – Into the Void"]


def test_desktop_notify_hands_the_text_over_as_arguments_and_never_raises(monkeypatch):
    """The text is a track title from the internet: it goes in as argv, never into the script."""
    from flackey import notify
    calls: list[list[str]] = []
    monkeypatch.setattr(notify.sys, "platform", "darwin")
    monkeypatch.setattr(notify.subprocess, "Popen", lambda cmd, **kw: calls.append(cmd))
    notify.desktop_notify("Flackey", 'A "quoted" & title')
    assert calls[0][0] == "osascript" and calls[0][-2:] == ["Flackey", 'A "quoted" & title']
    assert all('quoted' not in part for part in calls[0][:-2])

    def boom(cmd, **kw):
        raise FileNotFoundError("no osascript")
    monkeypatch.setattr(notify.subprocess, "Popen", boom)
    notify.desktop_notify("Flackey", "x")     # swallowed


def test_desktop_notify_on_windows_runs_powershell_by_its_full_path(monkeypatch):
    """Security review 2026-11-24 (S14): a bare `powershell` is looked up in the current folder first."""
    from flackey import notify
    calls: list[list[str]] = []
    monkeypatch.setattr(notify.sys, "platform", "win32")
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    monkeypatch.setattr(notify.subprocess, "Popen", lambda cmd, **kw: calls.append(cmd))
    notify.desktop_notify("Flackey", "x")
    assert calls[0][0] == "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"


@pytest.mark.parametrize("layout", ["month", "day", "flat"])
async def test_a_new_track_is_filed_by_the_library_layout(env, layout):
    settings, store, _ = env
    settings.library_layout = layout
    w = make_worker(env, FakeSource([good_cand()]))
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    track = store.get_track(r.track_id)
    today = datetime.now().astimezone().date()
    folder = {"month": today.strftime("%Y-%m"), "day": today.isoformat(), "flat": ""}[layout]
    assert track.path == settings.library_root / folder / "Astral Projection - Into the Void.mp3"
    assert track.path.exists()

async def test_process_survives_a_request_removed_while_notifying(env, caplog):
    """A DELETE /api/requests/{id} is legal the instant a request goes terminal, so it can land in the window
    between the terminal-state commit and the awaited notifier.send() that follows it. The trailing re-fetch
    at the end of process() must tolerate the row being gone instead of letting KeyError escape run_forever()."""
    settings, store, _ = env
    caplog.set_level(logging.DEBUG, logger="flackey.worker")
    rid = store.add_request(TEXT, RequestKind.TEXT)

    class VanishingNotifier:
        def __init__(self):
            self.sent = []

        async def send(self, text, buttons=None):
            self.sent.append((text, buttons))
            store.delete_request(rid)  # simulates a Remove click landing mid-notify

    w = Worker(store, FakeSource([good_cand()]), VanishingNotifier(), settings,
              artwork_fetch=no_art)
    r = await w.process(rid)
    assert r is None
    assert f"req#{rid} removed while finishing" in caplog.text
    with pytest.raises(KeyError):
        store.get_request(rid)


async def test_worker_logs_state_transitions(env, caplog):
    _, store, _ = env
    caplog.set_level(logging.DEBUG, logger="flackey.worker")
    w = make_worker(env, FakeSource([good_cand()]))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await w.process(rid)
    assert f"req#{rid} queued -> identifying" in caplog.text


async def test_worker_logs_parking_for_review(env, caplog):
    """A transition that used to go straight through store.update_request (no DEBUG line) now does too."""
    _, store, _ = env
    caplog.set_level(logging.DEBUG, logger="flackey.worker")
    w = make_worker(env, FakeSource([good_cand()]))
    rid = store.add_request("q", RequestKind.TEXT)
    await w.process(rid)
    # match only what's after the arrow: `req` is threaded through _process unmutated, so the "from" half of
    # a later transition in the same call still shows its state as of the top-of-_process fetch (queued here)
    assert "-> awaiting_review" in caplog.text


async def test_duplicate_is_skipped(env):
    _settings, store, notifier = env
    src = FakeSource([good_cand()])
    w = make_worker(env, src)
    await w.process(store.add_request(TEXT, RequestKind.TEXT))
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert r.state == RequestState.DUPLICATE and r.track_id is not None and len(src.fetched) == 1
    assert notifier.sent[-1][0].startswith("Already in library")


async def test_duplicate_is_rechecked_when_review_resumes(env):
    _settings, store, _notifier = env
    src = FakeSource([good_cand()])
    parked = store.add_request("q", RequestKind.TEXT)   # raw text nothing matches: parks below threshold
    await make_worker(env, src).process(parked)       # parks: confidence below threshold
    assert store.get_request(parked).state == RequestState.AWAITING_REVIEW
    w = make_worker(env, src)
    await w.process(store.add_request(TEXT, RequestKind.TEXT))         # meanwhile the same track gets filed
    await w.choose(parked, store.get_candidates(parked)[0].id)
    r = await w.process(parked)                                        # must not fetch it a second time
    assert r.state == RequestState.DUPLICATE and len(src.fetched) == 1


async def test_low_confidence_parks_then_choice_resumes(env):
    _settings, store, notifier = env
    other = Candidate(source="deezer_bot", source_ref="dz_track:5:send", artist="Someone", title="Else",
                      duration_s=100, deezer_id=5, rank=1)
    w = make_worker(env, FakeSource([other]))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.AWAITING_REVIEW and "below" in r.flag_reason
    text, buttons = notifier.sent[-1]
    assert text.splitlines()[1].startswith("1. Someone – Else") and buttons[0].label == "1"
    assert "Video: " not in text  # a text request has no reference length
    assert buttons[0].data == f"pick:{rid}:{store.get_candidates(rid)[0].id}" and buttons[-1].data == f"cancel:{rid}"
    await w.choose(rid, store.get_candidates(rid)[0].id)
    assert store.get_request(rid).state == RequestState.QUEUED
    r = await w.process(rid)
    assert r.state == RequestState.DONE
    assert r.confidence == store.get_candidates(rid)[0].score  # the picked candidate's score, not the preselected one


async def test_choose_validates_candidate_and_state(env):
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource([good_cand()]))
    a = store.add_request("q", RequestKind.TEXT)
    b = store.add_request("q", RequestKind.TEXT)
    await w.process(a)
    await w.process(b)
    foreign = store.get_candidates(b)[0].id
    with pytest.raises(ValueError):
        await w.choose(a, foreign)
    store.set_state(a, RequestState.DONE)
    with pytest.raises(ValueError):
        await w.choose(a, store.get_candidates(a)[0].id)


async def test_fetch_failure_backs_off_without_duplicating_candidates(env):
    _settings, store, notifier = env
    src = FakeSource([good_cand()], fetch_error=SourceError("the bot sent something odd"))
    w = make_worker(env, src)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.QUEUED and r.attempts == 1 and r.retry_after is not None
    assert "Retrying in 30 s" in notifier.sent[-1][0]
    assert store.due_queued() == []                          # backoff: not picked up again immediately
    r = await w.process(rid)                                # forced second attempt
    assert r.attempts == 2 and src.searches == 1 and len(store.get_candidates(rid)) == 1


async def _until_error(w, rid, limit=20):
    """Process `rid` pass after pass, as the queue would once each wait is over, until it gives up."""
    for _ in range(limit):
        r = await w.process(rid)
        if r.state == RequestState.ERROR:
            return r
    raise AssertionError(f"req#{rid} never gave up in {limit} passes")


async def test_a_telegram_timeout_waits_about_an_hour_without_spending_attempts(env):
    """Nov 16 and 18: seven Telegram drops in two days, each a red row inside three minutes, each fetched
    fine when retried by hand. A timeout now waits TELEGRAM_RETRY_WAITS_S first, spending no attempt,
    and quietly; only then does the ordinary ladder run and give up."""
    _settings, store, notifier = env
    src = FakeSource([good_cand()], fetch_error=SourceTimeout("source bot did not send the file"))
    w = make_worker(env, src)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    sent = len(notifier.sent)
    for i, wait in enumerate(worker_mod.TELEGRAM_RETRY_WAITS_S):
        before = datetime.now(UTC)
        r = await w.process(rid)
        assert r.state == RequestState.QUEUED and r.attempts == 0
        due = datetime.fromisoformat(r.retry_after)
        assert wait - 5 <= (due - before).total_seconds() <= wait + 5
        assert r.flag_reason.startswith("source error: source bot did not send the file; Telegram trouble")
        left = len(worker_mod.TELEGRAM_RETRY_WAITS_S) - i - 1
        assert (f"{left} more automatic tr" in r.flag_reason) if left else ("last automatic try" in r.flag_reason)
    assert len(notifier.sent) == sent                        # quiet while it is handling it
    assert sum(worker_mod.TELEGRAM_RETRY_WAITS_S) >= 45 * 60   # "a few times over an hour"
    r = await _until_error(w, rid)
    assert r.attempts == worker_mod.MAX_ATTEMPTS and "source bot did not send the file" in r.error_message


async def test_try_again_after_a_telegram_give_up_gets_the_whole_hour_again(env):
    """Pressing Try again is the owner's own retry after the give-up. Left at the spent count, the next
    drop would skip the waits and fail inside three minutes -- the behaviour these waits replace."""
    _settings, store, _notifier = env
    src = FakeSource([good_cand()], fetch_error=SourceTimeout("source bot did not send the file"))
    w = make_worker(env, src)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await _until_error(w, rid)
    assert rid not in w._telegram_misses
    await w.retry(rid)
    before = datetime.now(UTC)
    r = await w.process(rid)
    assert r.state == RequestState.QUEUED and r.attempts == 0
    first = worker_mod.TELEGRAM_RETRY_WAITS_S[0]
    assert first - 5 <= (datetime.fromisoformat(r.retry_after) - before).total_seconds() <= first + 5


async def test_stopping_a_track_forgets_its_telegram_count(env):
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource([good_cand()], fetch_error=SourceTimeout("source bot did not send the file")))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await w.process(rid)
    assert w._telegram_misses[rid] == 1
    await w.cancel(rid)
    assert rid not in w._telegram_misses


async def test_each_long_soulseek_look_gets_the_whole_telegram_hour(env):
    """The long Soulseek wait looks again every few hours for days. A Telegram drop on one of those looks
    is a new drop, so the count spent on an earlier one must not carry over and end the request."""
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource([good_cand()]))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    w._telegram_misses[rid] = len(worker_mod.TELEGRAM_RETRY_WAITS_S)
    await w._wait_for_soulseek(store.get_request(rid), "peers busy", worker_mod.MAX_ATTEMPTS)
    assert store.get_request(rid).state == RequestState.QUEUED and rid not in w._telegram_misses


async def test_a_file_from_the_bot_clears_the_telegram_count(env):
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource([good_cand()]))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    w._telegram_misses[rid] = 2
    r = await w.process(rid)
    assert r.state == RequestState.DONE and rid not in w._telegram_misses


async def test_a_bot_that_answers_searches_but_never_sends_the_file_still_gives_up(env):
    """Nov 18: the bot answered every search and then sent nothing. The search answering must not reset
    the Telegram count, or the request would wait and retry for ever."""
    _settings, store, _notifier = env
    src = FakeSource([good_cand()], fetch_error=SourceTimeout("source bot did not send the file"))
    w = make_worker(env, src)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    w._telegram_misses[rid] = 2
    r = await w.process(rid)                                 # the search on this pass is answered...
    assert src.searches == 1 and r.state == RequestState.QUEUED
    assert w._telegram_misses[rid] == 3                      # ...and the count carries on regardless
    r = await _until_error(w, rid)
    assert r.attempts == worker_mod.MAX_ATTEMPTS


async def test_not_on_beatport_files_when_confident(env):
    """No Beatport record, but the candidate convinces on text: the download's own check decides."""
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource([good_cand()]))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE
    assert store.get_request(rid).catalog_track_id < 0       # tagged from the fallback catalogue


def remix_cand() -> Candidate:
    return Candidate(source="deezer_bot", source_ref="dz_track:7:send", artist="Astral Projection",
                     title="Into the Void (Extended Remix)", duration_s=3, deezer_id=7, isrc="REMIX0001", rank=1)


async def _park_then_choose(w, store, rid):
    r = await w.process(rid)
    assert r.state == RequestState.AWAITING_REVIEW
    await w.choose(rid, store.get_candidates(rid)[0].id)
    return await w.process(rid)


async def test_a_stored_record_of_another_version_is_dropped_for_the_candidates_own_tags(env):
    """A request parked before Beatport was removed carries the original mix's record; the owner then picks
    the remix. Beatport is not asked again: the stored record is dropped and the remix is tagged from
    itself, filled from Deezer and Discogs like any new track."""
    settings, store, _ = env
    lookup = FakeTagLookup(FoundTags(label="Remix Label", sources=["deezer"]))
    w = Worker(store, FakeSource([remix_cand()]), MemoryNotifier(), settings, artwork_fetch=no_art,
               tag_lookup=lookup)
    original = CatalogTrack(**{**CT.__dict__, "duration_ms": 3000})
    rid = with_stored_record(store, TEXT, original, remix_cand())
    r = await w.process(rid)
    assert r.state == RequestState.DONE and r.catalog_track_id < 0       # the stand-in, not Beatport's record
    track = store.get_track(r.track_id)
    assert (track.mix_name, track.isrc) == ("Extended Remix", "REMIX0001")
    assert read_tags(track.path)["label"] == "Remix Label" and len(lookup.asked) == 1
    assert store.get_catalog_track(original.id) is not None               # the stored record itself stays


async def test_a_stored_record_of_the_same_version_still_tags_the_file(env):
    """Existing Beatport rows keep working: a resumed request files with its stored record's tags."""
    settings, store, _ = env
    lookup = FakeTagLookup()
    w = Worker(store, FakeSource([good_cand()]), MemoryNotifier(), settings, artwork_fetch=no_art,
               tag_lookup=lookup)
    rid = with_stored_record(store, TEXT, CatalogTrack(**{**CT.__dict__, "duration_ms": 3000}), good_cand())
    r = await w.process(rid)
    assert r.state == RequestState.DONE and r.catalog_track_id == CT.id and lookup.asked == []
    tags = read_tags(store.get_track(r.track_id).path)
    assert (tags["label"], tags["genre"]) == ("Sacred Technology", "Psy-Trance")
    assert "beatport 16552105" in tags["comment"]
async def test_chosen_remix_without_catalog_record_is_tagged_from_the_candidate(env):
    settings, store, _ = env
    w = make_worker(env, FakeSource([remix_cand()]))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await _park_then_choose(w, store, rid)
    assert r.state == RequestState.DONE and r.catalog_track_id < 0
    track = store.get_track(r.track_id)
    assert (track.mix_name, track.isrc) == ("Extended Remix", "REMIX0001")
    assert track.path.parent == settings.library_root / "Astral Projection"


def _edit_setup(env, catalog_tracks):
    orig_cand = Candidate(source="deezer_bot", source_ref="dz_track:1:send", artist="Astral Projection",
                          title="Into the Void", duration_s=544, deezer_id=1, rank=1)
    edit_cand = Candidate(source="deezer_bot", source_ref="dz_track:2:send", artist="Astral Projection",
                          title="Into the Void (Album Edit)", duration_s=531, deezer_id=2, isrc="EDIT00001", rank=2)
    _, store, _ = env
    w = make_worker(env, FakeSource([orig_cand, edit_cand]))
    rid = store.add_request("Into the Void", RequestKind.YT_TRACK, source_url="https://youtu.be/x",
                            query=Query(raw="Into the Void", artist="Astral Projection", title="Into the Void", duration_s=532))
    return w, rid


async def test_auto_accepted_edit_missing_from_beatport_files_on_the_fingerprint(env):
    """The pinned edit has no Beatport record of its own: it files anyway, checked against the video."""
    _settings, store, _notifier = env
    original = CatalogTrack(**{**CT.__dict__, "duration_ms": 544000})
    w, rid = _edit_setup(env, [original])
    r = await w.process(rid)
    assert r.state == RequestState.DONE
    track = store.get_track(r.track_id)
    assert (track.mix_name, track.isrc) == ("Album Edit", "EDIT00001")
    assert store.get_request(rid).catalog_track_id < 0       # tagged from the fallback catalogue


async def test_review_message_shows_the_video_length(env):
    _, store, notifier = env
    other = Candidate(source="deezer_bot", source_ref="dz_track:5:send", artist="Someone", title="Else",
                      duration_s=100, deezer_id=5, rank=1)
    w = make_worker(env, FakeSource([other]))
    rid = store.add_request("Into the Void", RequestKind.YT_TRACK, source_url="https://youtu.be/x",
                            query=Query(raw="Into the Void", artist="Astral Projection", title="Into the Void", duration_s=443))
    r = await w.process(rid)
    assert r.state == RequestState.AWAITING_REVIEW
    assert notifier.sent[-1][0].splitlines()[0] == "Review needed: Into the Void · Video: 7:23"


async def test_chosen_without_beatport_is_tagged_from_the_candidate(env):
    settings, store, _notifier = env
    w = make_worker(env, FakeSource([good_cand()]))
    rid = store.add_request("q", RequestKind.TEXT)
    await w.process(rid)
    await w.choose(rid, store.get_candidates(rid)[0].id)
    r = await w.process(rid)
    assert r.state == RequestState.DONE
    track = store.get_track(r.track_id)
    assert track.path.parent == settings.library_root / "Astral Projection" and track.isrc == "UKU932231081"


async def test_a_youtube_request_files_the_candidate_whose_preview_is_the_video(env, monkeypatch):
    """Issue #68: text cannot tell these two apart -- both score 100 against the Beatport record, so
    `decide` auto-files the first, 'Between The Lines'. The video's audio says the second one is the
    track. Audio wins, no review, and the confidence is the audio score, not the text score."""
    _settings, store, notifier = env
    # Neither is on Beatport (#70's case), so nothing but the audio can separate them and the file is
    # tagged from the record the audio chose.
    wrong = good_cand()
    wrong.title, wrong.deezer_id, wrong.source_ref, wrong.isrc = "Between The Lines", 1, "dz_track:1:send", None
    right = good_cand()
    right.title, right.deezer_id, right.source_ref, right.isrc = "Nothing but a Title", 2, "dz_track:2:send", None

    async def fake_identify(reference, cands, http, tmp_dir, *, minimum, limit=5):
        assert reference.label == "youtube:abc" and minimum == 0.79
        chosen = next(c for c in cands if c.deezer_id == 2)
        return Identification(chosen, 0.97, [(1, 0.41), (2, 0.97)],
                              "deezer:2 preview matches the video, score 0.97")

    monkeypatch.setattr(acoustic_mod, "youtube_reference", _video_ref)
    monkeypatch.setattr(pipeline_mod, "identify_record", fake_identify)
    w = make_worker(env, FakeSource([wrong, right]))
    # #70's real mistake: the video is titled after the record it is not. Text reads the title and agrees
    # with itself; only the audio knows better.
    rid = store.add_request("Astral Projection - Between The Lines", RequestKind.YT_TRACK,
                            source_url="https://www.youtube.com/watch?v=abc")
    r = await w.process(rid)
    assert r.state == RequestState.DONE and r.confidence == 97
    assert store.get_track(r.track_id).title == "Nothing but a Title"
    assert not [m for m in notifier.sent if m[0].startswith("Review needed")]
    # What text alone would have done, so the override is not vacuous: it auto-files the wrong record at
    # 100%. The stored scores are the ones `decide` wrote on the way through.
    by_title = {c.title: c.score for c in store.get_candidates(rid)}
    assert by_title == {"Between The Lines": 100, "Nothing but a Title": 86}
    text_only = decide(store.get_request(rid).query(), [wrong, right], None)
    assert text_only.auto and text_only.chosen.title == "Between The Lines"


async def test_a_youtube_request_with_no_matching_preview_does_not_file_the_text_winner(env, monkeypatch):
    _settings, store, notifier = env

    async def fake_identify(reference, cands, http, tmp_dir, *, minimum, limit=5):
        return Identification(None, None, [(c.deezer_id, 0.3) for c in cands],
                              "none of 1 Deezer previews is the video's recording")

    monkeypatch.setattr(acoustic_mod, "youtube_reference", _video_ref)
    monkeypatch.setattr(pipeline_mod, "identify_record", fake_identify)
    w = make_worker(env, FakeSource([good_cand()]))
    rid = store.add_request(TEXT, RequestKind.YT_TRACK, source_url="https://www.youtube.com/watch?v=abc")
    r = await w.process(rid)
    # Since issue #69 a request with no record goes to Soulseek on its own words -- but this raw text
    # carries no " - ", so nothing parsed an artist and a title out of it and there is nothing to search
    # with. It parks, still carrying the identification's reason for the owner to read, and the text
    # winner is still not filed, which is what this test is here for.
    assert r.state == RequestState.NOT_FOUND and "none of 1" in r.error_message
    assert "nothing to search for" in r.error_message
    assert r.track_id is None and notifier.sent[-1][0].startswith("Could not identify")


async def test_no_record_and_no_soulseek_errors_instead_of_filing_the_deezer_copy(env, monkeypatch):
    """The other half of issue #69's gate: the words are there to search with, but this worker has no
    lossless provider. Nothing may reach `source.fetch` -- a lossy copy of a record nothing chose is
    exactly the wrong file this epic exists to stop (spec §7)."""
    _settings, store, _notifier = env

    async def fake_identify(reference, cands, http, tmp_dir, *, minimum, limit=5):
        return Identification(None, None, [(c.deezer_id, 0.3) for c in cands],
                              "none of 1 Deezer previews is the video's recording")

    monkeypatch.setattr(acoustic_mod, "youtube_reference", _video_ref)
    monkeypatch.setattr(pipeline_mod, "identify_record", fake_identify)
    source = FakeSource([good_cand()])
    w = make_worker(env, source)
    rid = store.add_request("Astral Projection - Into the Void", RequestKind.YT_TRACK,
                            source_url="https://www.youtube.com/watch?v=abc")
    r = await w.process(rid)
    assert r.state == RequestState.ERROR and r.track_id is None and source.fetched == []
    assert "Soulseek isn't set up" in r.error_message


async def test_audio_beats_a_text_score_that_would_have_auto_filed(env, monkeypatch):
    """The epic's one rule: a text score of 95 does not overrule the audio, and there is no Choose window
    on this path -- the request parks instead of asking."""
    _settings, store, notifier = env

    async def fake_identify(reference, cands, http, tmp_dir, *, minimum, limit=5):
        return Identification(None, None, [(1754956977, 0.31)], "none of 1 Deezer previews is the video's recording")

    monkeypatch.setattr(acoustic_mod, "youtube_reference", _video_ref)
    monkeypatch.setattr(pipeline_mod, "identify_record", fake_identify)
    w = make_worker(env, FakeSource([good_cand()]))
    rid = store.add_request(TEXT, RequestKind.YT_TRACK, source_url="https://www.youtube.com/watch?v=abc")
    r = await w.process(rid)
    assert store.get_candidates(rid)[0].score == 100        # text would have auto-filed it
    assert r.state == RequestState.NOT_FOUND and r.chosen_candidate_id is None
    assert not [m for m in notifier.sent if m[0].startswith("Review needed")]


async def test_without_a_video_reference_text_still_decides(env, monkeypatch):
    _settings, store, _notifier = env
    called = []

    async def fake_identify(*a, **kw):
        called.append(1)

    monkeypatch.setattr(pipeline_mod, "identify_record", fake_identify)   # env's fake_youtube already fails
    w = make_worker(env, FakeSource([good_cand()]))
    rid = store.add_request(TEXT, RequestKind.YT_TRACK, source_url="https://www.youtube.com/watch?v=abc")
    r = await w.process(rid)
    assert r.state == RequestState.DONE and called == [] and store.get_reference(rid)["kind"] == "deezer"


async def test_video_audio_failure_retries_before_the_text_path(env, monkeypatch):
    """The video's audio identifies the record, so a yt-dlp blip earns the quick ladder; after it the pass
    goes on by text (checked by the preview on download), so a removed video cannot block the request."""
    settings, store, notifier = env
    calls = []

    async def flaky_youtube(url, tmp_dir, *, duration_s=None):
        calls.append(url)
        raise YouTubeError("HTTP Error 429: Too Many Requests")

    monkeypatch.setattr(acoustic_mod, "youtube_reference", flaky_youtube)
    w = Worker(store, FakeSource([good_cand()]), notifier, settings, artwork_fetch=no_art)
    rid = store.add_request(TEXT, RequestKind.YT_TRACK, source_url="https://www.youtube.com/watch?v=abc")
    r = await w.process(rid)
    assert r.state == RequestState.QUEUED and r.attempts == 1
    assert r.flag_reason == "video audio unavailable, will retry"
    assert "Retrying in 30 s" in notifier.sent[-1][0] and "429" in notifier.sent[-1][0]
    store.update_request(rid, retry_after=None)
    r = await w.process(rid)
    assert r.state == RequestState.QUEUED and r.attempts == 2
    store.update_request(rid, retry_after=None)
    r = await w.process(rid)
    assert r.state == RequestState.DONE and len(calls) >= 3 and store.get_reference(rid)["kind"] == "deezer"


async def test_unreadable_video_audio_goes_straight_to_the_text_path(env, monkeypatch):
    """The other half of the split: the audio arrived and could not be read, which the next pass would only
    repeat. `env`'s own fake raises exactly this, which is why every other test here chooses by text at once."""
    settings, store, notifier = env
    w = Worker(store, FakeSource([good_cand()]), notifier, settings, artwork_fetch=no_art)
    rid = store.add_request(TEXT, RequestKind.YT_TRACK, source_url="https://www.youtube.com/watch?v=abc")
    r = await w.process(rid)
    assert r.state == RequestState.DONE and r.attempts == 0


async def test_source_not_found(env):
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource(error=SourceNotFound("source bot replied without results: Nothing")))
    r = await w.process(store.add_request("q", RequestKind.TEXT))
    # Since issue #69 "not on Deezer" is not a verdict on its own: the request falls through to the
    # request's own words, and only lands here because "q" parses to neither an artist nor a title. The
    # bot's own sentence is still on the row, which is what a not-found is diagnosed from.
    assert r.state == RequestState.NOT_FOUND
    assert r.error_message == ("could not identify this track: the Deezer bot found nothing (source bot "
                               "replied without results: Nothing); no artist and "
                               "title could be read from the request, so there is nothing to search for")
    # Three of the four failure states say where they stopped by their own name (issue #60), so only
    # `error` carries a stage: a not-found only ever comes out of identify.
    assert r.failed_stage is None


async def test_source_timeout_retries_then_errors(env):
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource(error=SourceTimeout("slow")))
    rid = store.add_request("q", RequestKind.TEXT)
    for _ in range(len(worker_mod.TELEGRAM_RETRY_WAITS_S) + worker_mod.MAX_ATTEMPTS - 1):
        assert (await w.process(rid)).state == RequestState.QUEUED
    r = await w.process(rid)
    assert r.state == RequestState.ERROR and r.attempts == 3


async def test_a_source_error_that_is_not_a_timeout_keeps_the_quick_ladder(env):
    """Only a timeout is Telegram's trouble. A bot that answered with something unusable answered."""
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource(error=SourceError("the bot sent a menu we cannot read")))
    rid = store.add_request("q", RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.QUEUED and r.attempts == 1 and rid not in w._telegram_misses


async def test_beatport_blocked_downloads_without_it(env):
    """Cloudflare started answering every Beatport lookup with a 403 challenge (2026-10-14), and all 19
    requests in the queue failed on it. Beatport only adds tags; the file comes from the source and the
    fingerprint proves it, so a blocked Beatport must not cost the download."""
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource([good_cand()]))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE and r.attempts == 0


class FakeTagLookup:
    """Deezer + Discogs (issue #146) without the network: answers `found` and remembers what it was asked."""

    def __init__(self, found=None):
        self.found = found if found is not None else FoundTags(
            label="Sacred Technology", release_date="2022-06-03", catalog_number="STCD012", genre="Psy-Trance",
            sub_genre="Goa Trance", artwork_url="https://e-cdns-images.dzcdn.net/cover/1400.jpg",
            sources=["deezer", "discogs"])
        self.asked: list[tuple[CatalogTrack, int | None]] = []

    async def lookup(self, catalog, deezer_id=None):
        self.asked.append((catalog, deezer_id))
        return self.found


async def test_beatport_blocked_tags_from_deezer_and_discogs(env):
    """With Beatport refusing lookups the file used to land as `Unknown / Unknown`; now the stand-in record
    is filled from Deezer and Discogs, keyed by the Deezer record that was downloaded."""
    settings, store, notifier = env
    lookup = FakeTagLookup()
    art = []

    async def fetch_art(url):
        art.append(url)

    w = Worker(store, FakeSource([good_cand()]), notifier, settings,
               artwork_fetch=fetch_art, tag_lookup=lookup)
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert r.state == RequestState.DONE
    assert len(lookup.asked) == 1 and lookup.asked[0][1] == 1754956977
    assert (lookup.asked[0][0].artist, lookup.asked[0][0].title) == ("Astral Projection", "Into the Void")
    ct = store.get_catalog_track(r.catalog_track_id)
    assert ct.id < 0 and ct.tag_source == "deezer+discogs"
    assert (ct.label, ct.genre, ct.sub_genre, ct.catalog_number) == (
        "Sacred Technology", "Psy-Trance", "Goa Trance", "STCD012")
    tags = read_tags(store.get_track(r.track_id).path)
    assert (tags["label"], tags["genre"], tags["catalognumber"], tags["date"]) == (
        "Sacred Technology", "Psy-Trance", "STCD012", "2022-06-03")
    assert "tags Deezer + Discogs" in tags["comment"] and "beatport" not in tags["comment"]
    assert art == ["https://e-cdns-images.dzcdn.net/cover/1400.jpg"]
    assert "Psy-Trance / Sacred Technology" in notifier.sent[-1][0]


# ---- the year: the recording's first release, not the reissue Beatport sells ------------------------------
# Daft Punk – One More Time was tagged 2005: the Beatport record that won was a later release of it. Beatport's
# search also listed the album cut -- same ISRC, same length, credited and mixed differently, so it scored
# lower -- dated 2001. Lengths are 3 s because that is what the fake source files.
DP_ISRC = "GBDUW0000059"
DP_REISSUE = CatalogTrack(id=5001, isrc=DP_ISRC, artist="Daft Punk", title="One More Time", mix_name="Original Mix",
                          label="Parlophone", genre="Dance / Pop", release_name="Musique Vol. 1 1993 - 2005",
                          release_date="2005-03-14", duration_ms=3000)
DP_ALBUM = CatalogTrack(id=5002, isrc=DP_ISRC, artist="Daft Punk, Romanthony", title="One More Time",
                        mix_name="Album Version", label="Virgin", genre="Dance / Pop", release_name="Discovery",
                        release_date="2001-03-12", duration_ms=3000)
DP_REMIX = CatalogTrack(id=5003, isrc="GBDUW0000060", artist="Daft Punk", title="One More Time",
                        mix_name="Romanthony's Unplugged", label="Virgin", genre="Dance / Pop",
                        release_name="One More Time", release_date="2000-11-13", duration_ms=3000)


def dp_cand(**kw) -> Candidate:
    return Candidate(**{"source": "deezer_bot", "source_ref": "dz_track:3135556:send", "artist": "Daft Punk",
                        "title": "One More Time", "duration_s": 3, "deezer_id": 3135556, "isrc": DP_ISRC,
                        "rank": 1, **kw})


async def test_the_year_falls_back_to_the_release_when_nothing_earlier_is_known(env):
    _, store, _ = env
    w = make_worker(env, FakeSource([dp_cand()]))
    r = await w.process(with_stored_record(store, "daft punk one more time", DP_REISSUE, dp_cand()))
    assert store.get_catalog_track(r.catalog_track_id).original_date is None
    assert read_tags(store.get_track(r.track_id).path)["date"] == "2005-03-14"
async def test_the_downloaded_deezer_records_date_counts_when_its_isrc_is_the_records(env):
    """With the bot on, the Deezer record that was downloaded was already looked up; its date is the
    original album's even where the stored Beatport record is the reissue."""
    _, store, _ = env
    cand = dp_cand(release_date="2001-03-07")
    w = make_worker(env, FakeSource([cand]))
    r = await w.process(with_stored_record(store, "daft punk one more time", DP_REISSUE, cand))
    assert store.get_catalog_track(r.catalog_track_id).original_date == "2001-03-07"
    assert read_tags(store.get_track(r.track_id).path)["date"] == "2001-03-07"
async def test_a_deezer_date_for_another_recording_does_not_count(env):
    _, store, _ = env
    cand = dp_cand(release_date="1999-01-01", isrc="FRZ039800212")
    w = make_worker(env, FakeSource([cand]))
    r = await w.process(with_stored_record(store, "daft punk one more time", DP_REISSUE, cand))
    assert read_tags(store.get_track(r.track_id).path)["date"] == "2005-03-14"
async def test_a_remaster_keeps_its_own_year(env):
    """Asked for "Remastered 2021", the remaster is what was wanted and its year is what tells it apart."""
    _, store, _ = env
    remaster = CatalogTrack(**{**DP_REISSUE.__dict__, "id": 5004, "mix_name": "Remastered 2021",
                               "release_date": "2021-02-22"})
    cand = dp_cand(mix_name="Remastered 2021", release_date="2001-03-07")
    w = make_worker(env, FakeSource([cand]))
    rid = with_stored_record(store, "Daft Punk - One More Time (Remastered 2021)", remaster, cand,
                             Query(raw="", artist="Daft Punk", title="One More Time", version="Remastered 2021"))
    r = await w.process(rid)
    assert r.state == RequestState.DONE and r.catalog_track_id == remaster.id
    assert store.get_catalog_track(r.catalog_track_id).original_date is None
    assert read_tags(store.get_track(r.track_id).path)["date"] == "2021-02-22"
DEEZER_DISCOVERY = {"id": 3135556, "isrc": DP_ISRC, "title": "One More Time", "title_short": "One More Time",
                    "duration": 3, "release_date": "2001-03-07", "artist": {"name": "Daft Punk"},
                    "album": {"id": 302127, "title": "Discovery"}}


def _deezer_isrc(monkeypatch, answer):
    """A worker http client whose only server is Deezer's ISRC endpoint, answering `answer` (a JSON body, or
    an int for a bare status), with the real lookup put back in place of conftest's stand-in."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        assert request.url.host == "api.deezer.com" and request.url.path.startswith("/track/isrc:")
        return httpx.Response(answer) if isinstance(answer, int) else httpx.Response(200, json=answer)

    monkeypatch.setattr(filing_mod, "track_by_isrc", deezer_mod.track_by_isrc)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), asked


def _worker_with_http(env, http, cands, **kw):
    settings, store, notifier = env
    return Worker(store, FakeSource(cands), notifier, settings, artwork_fetch=no_art, http=http,
                  **kw)


async def test_deezer_dates_a_beatport_reissue_by_the_original_album(env, monkeypatch):
    _, store, _ = env
    http, asked = _deezer_isrc(monkeypatch, DEEZER_DISCOVERY)
    w = _worker_with_http(env, http, [dp_cand()])
    r = await w.process(with_stored_record(store, "daft punk one more time", DP_REISSUE, dp_cand()))
    assert r.state == RequestState.DONE and asked == [f"/track/isrc:{DP_ISRC}"]
    ct = store.get_catalog_track(r.catalog_track_id)
    assert (ct.release_date, ct.original_date) == ("2005-03-14", "2001-03-07")
    assert read_tags(store.get_track(r.track_id).path)["date"] == "2001-03-07"
    assert w._deezer_last > 0                    # it took its turn with the worker's other Deezer calls
async def test_the_isrc_lookup_is_asked_once_per_isrc_in_a_run(env, monkeypatch):
    _, store, _ = env
    http, asked = _deezer_isrc(monkeypatch, DEEZER_DISCOVERY)
    w = _worker_with_http(env, http, [dp_cand()])
    req = store.get_request(store.add_request("daft punk one more time", RequestKind.TEXT))
    # A playlist with the recording twice -- or in two spellings of its ISRC -- asks Deezer once.
    assert (await w._isrc_record(req, DP_ISRC)).release_date == "2001-03-07"
    assert (await w._isrc_record(req, DP_ISRC.lower())).release_date == "2001-03-07"
    assert len(asked) == 1


@pytest.mark.parametrize("answer", [
    503, {"error": {"type": "DataException", "message": "no data", "code": 800}},
], ids=["outage", "no-data"])
async def test_a_failed_isrc_lookup_is_remembered_briefly(env, monkeypatch, answer):
    """A playlist filed during an outage asks once, not once per track -- and asks again once it may be over."""
    _, store, _ = env
    now = [1000.0]
    http, asked = _deezer_isrc(monkeypatch, answer)
    w = _worker_with_http(env, http, [dp_cand()], clock=lambda: now[0])
    req = store.get_request(store.add_request("daft punk one more time", RequestKind.TEXT))
    assert await w._isrc_record(req, DP_ISRC) is None
    now[0] += filing_mod.ISRC_RETRY_AFTER_S - 1
    assert await w._isrc_record(req, DP_ISRC) is None
    assert len(asked) == 1
    now[0] += 2
    assert await w._isrc_record(req, DP_ISRC) is None
    assert len(asked) == 2


@pytest.mark.parametrize("answer", [
    {"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}},   # Deezer's 200 refusal
    500,
    {**DEEZER_DISCOVERY, "isrc": "FRZ039800212"},                                       # another recording
    {**DEEZER_DISCOVERY, "release_date": "2006-03-31"},                                 # nothing earlier
    {**DEEZER_DISCOVERY, "duration": 245},          # a DJ-mix cut filed under the original's ISRC
], ids=["quota-body", "http-500", "other-isrc", "later", "other-length"])
async def test_a_failed_or_unhelpful_isrc_lookup_keeps_the_releases_year(env, monkeypatch, answer):
    _, store, _ = env
    http, asked = _deezer_isrc(monkeypatch, answer)
    w = _worker_with_http(env, http, [dp_cand()])
    r = await w.process(with_stored_record(store, "daft punk one more time", DP_REISSUE, dp_cand()))
    assert r.state == RequestState.DONE and len(asked) == 1
    assert store.get_catalog_track(r.catalog_track_id).original_date is None
    assert read_tags(store.get_track(r.track_id).path)["date"] == "2005-03-14"


def test_a_deezer_record_is_the_same_cut_only_at_the_same_length():
    long = CatalogTrack(**{**DP_REISSUE.__dict__, "duration_ms": 320_000})
    assert filing_mod._same_length(322, long) and filing_mod._same_length(317, long)
    assert not filing_mod._same_length(245, long) and not filing_mod._same_length(324, long)
    assert not filing_mod._same_length(None, long) and not filing_mod._same_length(0, long)
    assert not filing_mod._same_length(320, CatalogTrack(**{**long.__dict__, "duration_ms": None}))


async def test_a_remaster_request_keeps_its_year_and_asks_deezer_nothing(env, monkeypatch):
    _, store, _ = env
    http, asked = _deezer_isrc(monkeypatch, DEEZER_DISCOVERY)
    remaster = CatalogTrack(**{**DP_REISSUE.__dict__, "id": 5004, "mix_name": "Remastered 2021",
                               "release_date": "2021-02-22", "release_name": "One More Time"})
    w = _worker_with_http(env, http, [dp_cand(mix_name="Remastered 2021")])
    rid = with_stored_record(store, "Daft Punk - One More Time (Remastered 2021)", remaster,
                             dp_cand(mix_name="Remastered 2021"),
                             Query(raw="", artist="Daft Punk", title="One More Time", version="Remastered 2021"))
    r = await w.process(rid)
    assert r.state == RequestState.DONE and asked == []
    assert read_tags(store.get_track(r.track_id).path)["date"] == "2021-02-22"
    # A record that does not call itself one is still the remaster the request asked for.
    plain = CatalogTrack(**{**DP_REISSUE.__dict__, "release_date": "2021-02-22"})
    assert await w._dated(store.get_request(rid), dp_cand(), plain) is plain and asked == []
    # A shared record another request already dated by the original album: read back on a retry or a
    # restart, the remaster still gets its own year, and the stored date stays for the plain requests.
    store.upsert_catalog_track(CatalogTrack(**{**plain.__dict__, "original_date": "2001-03-07"}))
    stored = store.get_catalog_track(plain.id)
    assert stored.original_date == "2001-03-07"
    resumed = await w._dated(store.get_request(rid), dp_cand(), stored)
    assert resumed.original_date is None and asked == []
    assert store.get_catalog_track(plain.id).original_date == "2001-03-07"


async def test_nothing_found_files_the_stand_in_as_before(env):
    settings, store, notifier = env
    lookup = FakeTagLookup(FoundTags(notes=["discogs: no release found"]))
    w = Worker(store, FakeSource([good_cand()]), notifier, settings,
               artwork_fetch=no_art, tag_lookup=lookup)
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert r.state == RequestState.DONE and len(lookup.asked) == 1
    ct = store.get_catalog_track(r.catalog_track_id)
    assert (ct.label, ct.genre, ct.tag_source) == ("Unknown", "Unknown", None)


async def test_a_broken_tag_lookup_still_files_the_track(env):
    settings, store, notifier = env

    class Broken:
        async def lookup(self, catalog, deezer_id=None):
            raise AttributeError("'list' object has no attribute 'get'")

    w = Worker(store, FakeSource([good_cand()]), notifier, settings,
               artwork_fetch=no_art, tag_lookup=Broken())
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert r.state == RequestState.DONE
    assert store.get_catalog_track(r.catalog_track_id).label == "Unknown"


async def test_a_request_is_identified_without_any_catalogue_lookup(env):
    """Beatport was removed (every lookup a Cloudflare 403 since 2026-10-14): a request is identified from
    the source alone, never says Beatport to the owner, and is tagged from the candidate's own record."""
    settings, store, notifier = env
    lookup = FakeTagLookup(FoundTags(label="Sacred Technology", genre="Psy-Trance", sources=["deezer", "discogs"]))
    w = Worker(store, FakeSource([good_cand()]), notifier, settings, artwork_fetch=no_art, tag_lookup=lookup)
    assert not hasattr(w, "catalog")
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert r.state == RequestState.DONE and r.catalog_track_id < 0
    assert not any("Beatport" in m for m, *_ in notifier.sent)
    ct = store.get_catalog_track(r.catalog_track_id)
    assert (ct.label, ct.genre, ct.tag_source) == ("Sacred Technology", "Psy-Trance", "deezer+discogs")
async def test_verification_failure_rejects_and_deletes(env):
    settings, store, notifier = env
    w = make_worker(env, FakeSource([good_cand()], kbps=128))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.REJECTED
    rj = store.list_rejections()[0]
    assert "bitrate" in rj.reason and Path(rj.spectrogram_path).exists()
    assert Path(rj.spectrogram_path).name == f"req{rid}-1754956977.png"
    assert not list(settings.tmp_dir.glob("*.mp3"))
    assert notifier.sent[-1][0].startswith("Rejected")


async def _rejected_as_a_different_recording(env, monkeypatch):
    """Drive a request to the one rejection the owner is allowed to overrule: the file is genuine audio
    (the spectral check passes) and the recording check says it is not the track that was asked for."""
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource([good_cand()]))

    async def wrong_recording(path, reference, *, minimum, missing=""):
        return FingerprintResult("failed", 0.77, None, f"best score 0.77 below {minimum:.2f}",
                                 None, [4, 5, 6], reference.label if reference else None)

    monkeypatch.setattr(acoustic_mod, "fingerprint_check", wrong_recording)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    assert (await w.process(rid)).state == RequestState.REJECTED
    return rid, w


async def test_a_different_recording_is_kept_so_the_owner_can_hear_it(env, monkeypatch):
    """Issue #92: below the fingerprint floor is a number, and on older music the number is sometimes
    wrong. The file is moved aside instead of deleted so the row can play it -- out of `tmp_dir`, which
    the pass empties behind itself, and into `rejected_dir`, which it does not touch."""
    settings, store, notifier = env
    rid, _w = await _rejected_as_a_different_recording(env, monkeypatch)

    rj = store.get_rejection_for_request(rid)
    assert rj.kind == "different_recording" and rj.reason.startswith("a different recording")
    kept = Path(rj.audio_path)
    assert kept.exists() and kept.parent == settings.rejected_dir
    assert not list(settings.tmp_dir.glob("**/*.mp3"))      # the pass still left tmp_dir empty
    assert "keep it anyway" in notifier.sent[-1][0]


EDGE_REASON = "cutoff at 16000 Hz, below 18000: consistent with a lower-bitrate source"


def _spectral_refusal(path: Path, spectrogram_dir: Path, name: str | None = None, rule: str = "tiers") -> Verdict:
    """The spectral check refusing a 320 kbps MP3 for an edge at 16 kHz. Stood in for rather than produced:
    these tests are about what the worker does with the verdict, and test_verify.py owns the detector."""
    png = spectrogram_dir / f"{name or path.stem}.png"
    png.parent.mkdir(parents=True, exist_ok=True)
    png.write_bytes(b"\x89PNG")
    return Verdict(False, "mp3", 320, 16_000, EDGE_REASON, png)


async def _rejected_on_quality(env, monkeypatch):
    """Drive a request to a spectral quality rejection, the kind a copy is kept for."""
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource([good_cand()]))
    monkeypatch.setattr(filing_mod, "verify", _spectral_refusal)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    assert (await w.process(rid)).state == RequestState.REJECTED
    return rid, w


async def test_a_spectral_rejection_is_kept_so_the_owner_can_overrule_it(env, monkeypatch):
    """Issue #97: this one used to be deleted, on the theory that "an MP3 wearing a FLAC extension is a fact
    about the file". An edge is evidence, not proof -- a resampler or a mastering filter can draw the same
    one -- and the bytes are already downloaded, so they are kept beside the different recordings (#92)."""
    settings, store, notifier = env
    rid, _w = await _rejected_on_quality(env, monkeypatch)

    rj = store.get_rejection_for_request(rid)
    assert rj.kind == "quality" and rj.cutoff_hz == 16_000 and rj.spectrogram_path
    kept = Path(rj.audio_path)
    assert kept.exists() and kept.parent == settings.rejected_dir
    assert not list(settings.tmp_dir.glob("**/*.mp3"))
    assert "keep it anyway" in notifier.sent[-1][0]


async def test_a_bitrate_rejection_keeps_nothing(env):
    """Under the bitrate floor is a measured fact, not spectral evidence: nothing to listen for, nothing to
    overrule, so the copy is deleted as it always was and the row offers no player."""
    settings, store, notifier = env
    w = make_worker(env, FakeSource([good_cand()], kbps=128))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    assert (await w.process(rid)).state == RequestState.REJECTED
    rj = store.get_rejection_for_request(rid)
    assert "bitrate" in rj.reason and rj.audio_path is None
    assert not settings.rejected_dir.exists() or not list(settings.rejected_dir.iterdir())
    assert "keep it anyway" not in notifier.sent[-1][0]
    with pytest.raises(ValueError, match="no copy of this track was kept"):
        await w.accept_rejection(rid)


async def test_a_quality_rejection_in_a_format_that_cannot_be_filed_keeps_nothing(env, monkeypatch):
    """"Keep it anyway" on a file Flackey cannot tag or file would be a button that fails, so there is none."""
    settings, store, _notifier = env
    w = make_worker(env, FakeSource([good_cand()]))
    monkeypatch.setattr(filing_mod, "verify", lambda path, *_a, **_k: Verdict(False, "m4a", 256, 0,
                                                                             "unsupported format m4a", None))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    assert (await w.process(rid)).state == RequestState.REJECTED
    assert store.get_rejection_for_request(rid).audio_path is None
    assert not settings.rejected_dir.exists() or not list(settings.rejected_dir.iterdir())


async def test_keep_it_anyway_refuses_a_kept_copy_with_no_cutoff(env, monkeypatch):
    """Only a spectral refusal is ever kept. A row that says otherwise -- written by hand, or by a build
    that kept bitrate refusals -- is still a measured fact the button must not overturn."""
    _settings, store, _notifier = env
    rid, w = await _rejected_on_quality(env, monkeypatch)
    rj = store.get_rejection_for_request(rid)
    store.conn.execute("UPDATE rejections SET cutoff_hz=NULL WHERE id=?", (rj.id,))
    with pytest.raises(ValueError, match="bitrate or format"):
        await w.accept_rejection(rid)
    assert Path(rj.audio_path).exists()


async def test_keep_it_anyway_files_a_copy_that_failed_the_quality_check(env, monkeypatch):
    """The same button as #92, the same bytes. Filed carrying its failure: a `quality_check` row on the
    track, an "unverified" comment tag, and a Done line that says it was kept anyway."""
    settings, store, notifier = env
    rid, w = await _rejected_on_quality(env, monkeypatch)
    kept = Path(store.get_rejection_for_request(rid).audio_path)

    r = await w.accept_rejection(rid)

    assert r.state == RequestState.DONE
    track = store.get_track(r.track_id)
    assert track.path.exists() and track.bitrate_kbps == 320 and track.cutoff_hz == 16_000
    ev = {e.kind: e.value for e in store.list_evidence(r.track_id)}
    assert ev["quality_check"] == {"status": "failed", "kept_by": "owner", "reason": EDGE_REASON,
                                   "bitrate_kbps": 320, "cutoff_hz": 16_000}
    assert ev["recording_match"]["status"] == "matched"          # the check it never reached still ran
    assert read_tags(track.path)["comment"].startswith("flackey: unverified 320 kbps · cutoff 16.0 kHz")
    assert "kept anyway" in notifier.sent[-1][0] and "content to 16.0 kHz" in notifier.sent[-1][0]
    assert store.get_rejection_for_request(rid).audio_path is None and not kept.exists()
    assert not list(settings.tmp_dir.glob("*"))


async def test_keep_it_anyway_on_quality_still_refuses_a_different_recording(env, monkeypatch):
    """Overruling one check is not overruling both. A copy refused on quality never reached the fingerprint,
    so the owner listened for quality, not for which take it is; filing a different recording on that press
    would be the app deciding something they were never asked."""
    settings, store, _notifier = env
    rid, w = await _rejected_on_quality(env, monkeypatch)
    kept = Path(store.get_rejection_for_request(rid).audio_path)

    async def wrong_recording(path, reference, *, minimum, missing=""):
        return FingerprintResult("failed", 0.4, None, "best score 0.40 below 0.79", None, [4, 5, 6],
                                 reference.label if reference else None)

    monkeypatch.setattr(acoustic_mod, "fingerprint_check", wrong_recording)
    with pytest.raises(ValueError, match="also a different recording"):
        await w.accept_rejection(rid)
    assert store.get_request(rid).state == RequestState.REJECTED
    assert kept.exists() and store.get_rejection_for_request(rid).audio_path == str(kept)
    assert not list(settings.tmp_dir.glob("*"))


@pytest.mark.parametrize("unchecked", ["fpcalc missing", "no reference"])
async def test_keep_it_anyway_on_quality_needs_the_recording_check_to_pass(env, monkeypatch, unchecked):
    """Not failing is not passing. A copy refused on quality was never fingerprinted, so with no reference or
    no fpcalc nothing at all would vouch for it -- the pipeline never files that, and neither does the button.
    The copy stays, so the same press works once the check can run."""
    settings, store, _notifier = env
    rid, w = await _rejected_on_quality(env, monkeypatch)
    kept = Path(store.get_rejection_for_request(rid).audio_path)
    if unchecked == "no reference":
        store.conn.execute("DELETE FROM request_references WHERE request_id=?", (rid,))
    else:
        async def no_fpcalc(path, reference, *, minimum, missing=""):
            return FingerprintResult("skipped", None, None, "fpcalc not installed")

        monkeypatch.setattr(acoustic_mod, "fingerprint_check", no_fpcalc)
    with pytest.raises(ValueError, match="could not be checked acoustically.*once it can be checked"):
        await w.accept_rejection(rid)
    assert store.get_request(rid).state == RequestState.REJECTED
    assert kept.exists() and store.get_rejection_for_request(rid).audio_path == str(kept)
    assert not list(settings.tmp_dir.glob("*"))


async def test_keep_it_anyway_files_the_copy_the_owner_listened_to(env, monkeypatch):
    """The whole point of keeping the bytes: what gets filed is the copy that was played, not whatever a
    fresh search would turn up an hour later. And it is filed carrying the failed match, so the library's
    own record says it was kept on the owner's say-so rather than claiming it passed."""
    settings, store, notifier = env
    rid, w = await _rejected_as_a_different_recording(env, monkeypatch)
    kept = Path(store.get_rejection_for_request(rid).audio_path)

    r = await w.accept_rejection(rid)

    assert r.state == RequestState.DONE
    track = store.get_track(r.track_id)
    assert track.path == settings.library_root / "Astral Projection" / "Astral Projection - Into the Void.mp3"
    assert track.path.exists()
    match = next(e for e in store.list_evidence(r.track_id) if e.kind == "recording_match")
    assert match.value["status"] == "failed" and match.value["score"] == 0.77
    # The kept copy has moved into the library, so nothing points at it any more and nothing is left behind.
    assert store.get_rejection_for_request(rid).audio_path is None
    assert not kept.exists()
    assert not list(settings.tmp_dir.glob("*"))
    assert notifier.sent[-1][0].startswith("Done: Astral Projection – Into the Void")


async def test_keep_it_anyway_refuses_every_other_row(env, monkeypatch):
    """One button, one meaning. It files a specific set of bytes; a row that has none -- because nothing was
    kept, because the copy was cleaned up, because it never got that far -- must not pretend to have them."""
    settings, store, _notifier = env
    rid, w = await _rejected_as_a_different_recording(env, monkeypatch)

    other = store.add_request("q", RequestKind.TEXT)
    store.set_state(other, RequestState.ERROR, error_message="x")
    with pytest.raises(ValueError, match="only a rejected track"):
        await w.accept_rejection(other)

    # A rejection with nothing kept: one written before quality rejections were kept, or in a format that
    # could not be filed.
    quality = store.add_request("q2", RequestKind.TEXT)
    store.add_rejection(quality, "bitrate too low", 128, 15000, None)
    store.set_state(quality, RequestState.REJECTED)
    with pytest.raises(ValueError, match="no copy of this track was kept"):
        await w.accept_rejection(quality)

    # The row still says there is a copy, and there is not: the promise is withdrawn rather than repeated.
    rj = store.get_rejection_for_request(rid)
    Path(rj.audio_path).unlink()
    with pytest.raises(ValueError, match="no longer on disk"):
        await w.accept_rejection(rid)
    assert store.get_rejection_for_request(rid).audio_path is None
    assert settings.rejected_dir.exists()


async def test_playlist_membership(env):
    settings, store, _notifier = env
    w = make_worker(env, FakeSource([good_cand()]))
    pid = store.upsert_playlist("https://youtube.com/playlist?list=1", "Goa Set")
    rid = store.add_request(TEXT, RequestKind.YT_TRACK, playlist_id=pid, playlist_position=3)
    r = await w.process(rid)
    assert r.state == RequestState.DONE and store.get_playlist(pid).track_ids == [r.track_id]
    # files live under the artist whatever playlist asked for them; the M3U8 points at them from Playlists/
    assert store.get_track(r.track_id).path == settings.library_root / "Astral Projection" / "Astral Projection - Into the Void.mp3"
    m3u = settings.library_root / "Playlists" / "Goa Set.m3u8"
    assert m3u.exists() and str(store.get_track(r.track_id).path) in m3u.read_text(encoding="utf-8")
    # and the New playlist, which collects every filed track until the owner says they imported it
    new = settings.library_root / "Playlists" / "Flackey - New.m3u8"
    assert str(store.get_track(r.track_id).path) in new.read_text(encoding="utf-8")


async def test_cancel(env):
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource([good_cand()]))
    rid = store.add_request("q", RequestKind.TEXT)
    await w.process(rid)
    r = await w.cancel(rid)
    assert r.state == RequestState.CANCELLED


async def test_cancel_refuses_finished_requests(env):
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource())
    rid = store.add_request("q", RequestKind.TEXT)
    store.set_state(rid, RequestState.DONE)
    with pytest.raises(ValueError):
        await w.cancel(rid)
    assert store.get_request(rid).state == RequestState.DONE


async def test_unauthorized_session_pauses_the_bot_and_the_request_goes_on_without_it(env):
    settings, store, notifier = env
    status = {"telegram_authorized": True}
    source = FakeSource(error=SourceUnauthorized("session revoked"))
    w = Worker(store, source, notifier, settings, artwork_fetch=no_art, status=status)
    rid = store.add_request("q", RequestKind.TEXT)
    r = await w.process(rid)
    # Not the request's fault, so nothing is spent on it: queued, attempts untouched, due at once.
    assert r.state == RequestState.QUEUED and r.attempts == 0 and r.retry_after is None
    assert "login" in r.flag_reason.lower()
    assert status["telegram_authorized"] is False and "Soulseek downloads carry on" in notifier.sent[-1][0]

    # The next pass does not wait for a sign-in and does not knock on the bot again.
    r = await w.process(rid)
    assert source.searches == 1 and source.fetched == []
    # "q" names no artist and title, so with no bot to ask there is nothing to search for -- and the row
    # says the bot was paused, not switched off, so a sign-in can bring it back.
    assert r.state == RequestState.NOT_FOUND and worker_mod.BOT_PAUSED in r.error_message
    assert "switched off" not in r.error_message


async def test_on_start_forgets_tracks_whose_files_are_gone(env):
    settings, store, _notifier = env
    settings.library_root.mkdir(parents=True, exist_ok=True)
    (settings.library_root / "kept.mp3").write_bytes(b"x")   # an empty library folder is an unplugged drive
    store.add_track(path=settings.library_root / "gone.mp3", fmt="mp3", bitrate_kbps=320, cutoff_hz=19800,
                    file_size=1, artist="A", title="T", mix_name="Original Mix", duration_s=1, isrc=None,
                    catalog_track_id=None, request_id=None)
    make_worker(env, FakeSource()).on_start()
    assert store.list_tracks() == []


async def test_on_start_resets_inflight(env):
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource())
    rid = store.add_request("q", RequestKind.TEXT)
    store.set_state(rid, RequestState.FETCHING)
    w.on_start()
    assert store.get_request(rid).state == RequestState.QUEUED


async def test_retry_clears_backoff_and_requeues_errors(env):
    settings, store, notifier = env
    w = Worker(store, FakeSource(), notifier, settings, artwork_fetch=no_art)
    rid = store.add_request("q", RequestKind.TEXT)
    store.update_request(rid, retry_after="2999-01-01T00:00:00+00:00", attempts=1, flag_reason="Beatport unreachable, will retry")
    assert store.due_queued() == []
    r = await w.retry(rid)
    assert r.retry_after is None and r.state == RequestState.QUEUED and r.attempts == 1
    assert [q.id for q in store.due_queued()] == [rid]
    store.set_state(rid, RequestState.ERROR, error_message="boom")
    store.update_request(rid, attempts=3)
    r = await w.retry(rid)
    assert r.state == RequestState.QUEUED and r.attempts == 0 and r.error_message is None
    store.set_state(rid, RequestState.DONE)
    with pytest.raises(ValueError):
        await w.retry(rid)
    store.set_state(rid, RequestState.NOT_FOUND, error_message="Deezer was switched off")
    r = await w.retry(rid)
    assert r.state == RequestState.QUEUED and r.error_message is None and r.lossless_retry == 1


async def test_retry_restarts_a_track_the_owner_stopped(env):
    """Issue #92: a stopped track is the owner's decision, so the owner may undo it. The state that used
    to be a dead end now comes straight back to the queue, keeping the version they had already chosen --
    changing your mind about stopping is not a reason to be asked to pick again."""
    settings, store, notifier = env
    w = Worker(store, FakeSource(), notifier, settings, artwork_fetch=no_art)
    rid = store.add_request("q", RequestKind.TEXT)
    cid = store.add_candidates(rid, [good_cand()])[0].id
    store.update_request(rid, chosen_candidate_id=cid, attempts=2,
                         flag_reason="Beatport unreachable, will retry")
    await w.cancel(rid)
    assert store.get_request(rid).state == RequestState.CANCELLED

    r = await w.retry(rid)

    assert r.state == RequestState.QUEUED
    assert r.chosen_candidate_id == cid
    # The row said "will retry" when it was stopped and the Failed tab refused to print that promise;
    # coming back is what makes the promise true again, so the stale flag goes rather than being shown.
    assert r.flag_reason is None and r.attempts == 0
    assert [q.id for q in store.due_queued()] == [rid]


async def test_retry_still_refuses_a_rejected_track(env):
    """The one failure with no attempt left to repeat: the file was checked, failed and deleted. Widening
    retry to CANCELLED must not widen it to this -- `accept_rejection` is the way back here."""
    settings, store, notifier = env
    w = Worker(store, FakeSource(), notifier, settings, artwork_fetch=no_art)
    rid = store.add_request("q", RequestKind.TEXT)
    store.set_state(rid, RequestState.REJECTED)
    with pytest.raises(ValueError, match="nothing to retry"):
        await w.retry(rid)


async def test_retry_takes_back_exactly_the_retryable_states(env):
    """Three surfaces draw a retry button from this one decision -- the row's Try again, the Failed tab's
    Retry all, and the playlist import list -- and the Failed tab now puts it into words on every row. Walk
    every state rather than trust the handful the tests above happen to exercise, so widening the scope is
    something a person has to come here and choose."""
    settings, store, notifier = env
    w = Worker(store, FakeSource(), notifier, settings, artwork_fetch=no_art)
    rid = store.add_request("q", RequestKind.TEXT)
    for state in RequestState:
        # retry_after cleared each time: a queued row with a backoff is the *other* thing retry accepts
        # ("Try now"), and it would mask the answer for QUEUED itself.
        store.update_request(rid, state=state, retry_after=None)
        if state in RETRYABLE_STATES:
            assert (await w.retry(rid)).state == RequestState.QUEUED, state
        else:
            with pytest.raises(ValueError, match="nothing to retry"):
                await w.retry(rid)


# ---- where a failure stopped (issue #60) -------------------------------------------------------------
# `error` is a catch-all across five call sites spanning three stages, and by the time a row is in it the
# state it failed out of has been overwritten. `_set_state` stamps `failed_stage` from the row as it stands
# at the moment of the transition, so the Failed tab can say Search / Download / Verify instead of one
# undifferentiated lump. It reads the *store*, never the `req` snapshot the caller is holding: in every
# test below that snapshot still says `queued`, an answer that would file the commonest failures under
# Search. Each of these therefore fails outright if the derivation is moved to `req.state`.


async def test_a_failure_while_identifying_is_stamped_search(env):
    """The quick ladder spent while the row is still `identifying`: nothing was downloaded and nothing was
    checked, the track was never pinned down to begin with."""
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource(error=SourceTimeout("slow")))
    rid = store.add_request("q", RequestKind.TEXT)
    r = await _until_error(w, rid)
    assert r.state == RequestState.ERROR and r.failed_stage == "search"


async def test_a_failure_while_fetching_is_stamped_download(env):
    """The stale-snapshot case in full: `_fetch_verify_file` moves the row to `fetching` and goes on using
    the same `req` object, which still reads `queued`. The peers refusing to send a file is the single
    biggest real population on the Failed tab, and it is exactly the one a `req.state` reading would
    mislabel."""
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource([good_cand()], fetch_error=SourceTimeout("slow")))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await _until_error(w, rid)
    assert r.state == RequestState.ERROR and r.failed_stage == "download"


async def test_a_failure_while_verifying_is_stamped_verify(env, monkeypatch):
    """A file did arrive; nothing could vouch for it being this recording. That is a different question
    from whether anything could be found, and the row now says which one it was."""
    _settings, store, _notifier = env

    async def unverifiable(path, reference, *, minimum, missing=""):
        return FingerprintResult("skipped", None, None, "video: yt-dlp timed out")

    monkeypatch.setattr(acoustic_mod, "fingerprint_check", unverifiable)
    w = make_worker(env, FakeSource([good_cand()]))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.ERROR and "could not be checked acoustically" in r.error_message
    assert r.failed_stage == "verify"


async def test_the_last_resort_except_stamps_the_stage_the_row_was_in(env, monkeypatch):
    """`process`'s `except Exception` is the one terminal that knows nothing about where it came from --
    under a design where each call site passed its own stage it is the one that could only ever say
    "unknown". The row knows, so it gets a real answer: this one falls over while `filing`, the stage no
    other test here reaches."""
    _settings, store, _notifier = env

    def boom(*args, **kw):
        raise RuntimeError("the tagger fell over")

    monkeypatch.setattr(filing_mod, "write_tags", boom)
    w = make_worker(env, FakeSource([good_cand()]))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.ERROR and r.error_message == "the tagger fell over"
    assert r.failed_stage == "verify"      # filing is the back half of verify on the ladder, not "unknown"


async def test_retry_clears_the_stage_the_last_run_stopped_at(env):
    """Cosmetic rather than load-bearing -- the browser only reads the column on a row that is in `error`,
    and this row is queued again -- but a row that keeps it is carrying a fact about a run that has been
    thrown away."""
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource())
    rid = store.add_request("q", RequestKind.TEXT)
    store.set_state(rid, RequestState.ERROR, error_message="peers refused")
    store.update_request(rid, attempts=3, failed_stage="download")
    assert (await w.retry(rid)).failed_stage is None


def test_the_catalog_stand_in_carries_the_stored_records_data_and_no_deezer_id():
    # A search spelling built from a stored record (`_search_references`). Everything
    # `lossless.reference_for` needs comes off the record; `deezer_id` stays None.
    ct = CatalogTrack(**{**CT.__dict__, "duration_ms": 412_000})
    cand = catalog_candidate(ct)

    assert (cand.artist, cand.title, cand.mix_name) == (ct.artist, ct.title, ct.mix_name)
    assert cand.duration_s == 412 and cand.isrc == ct.isrc
    assert cand.deezer_id is None
    assert cand.source == "catalog" and cand.source_ref == f"catalog:{ct.id}"
# ---- every track at once, and stopping one that is running -----------------------------------------

class SlowSource(FakeSource):
    """A source whose fetch parks until it is released, so a test can look at the queue mid-flight."""

    def __init__(self, cands=None):
        super().__init__(cands or [good_cand()])
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.in_flight = 0
        self.peak = 0

    async def fetch(self, cand: Candidate, dest_dir: Path) -> Path:
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        self.started.set()
        try:
            await self.release.wait()
            return await super().fetch(cand, dest_dir)
        finally:
            self.in_flight -= 1


async def _settle(n: int = 3) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


async def test_the_whole_queue_runs_at_once_rather_than_taking_turns(env):
    """The point of the change: fourteen tracks in a playlist are fourteen downloads, not a line. Nothing
    about two requests makes an order necessary -- the peers sending them have their own upload slots."""
    _, store, _ = env
    src = SlowSource()
    w = make_worker(env, src)
    ids = [store.add_request(TEXT, RequestKind.TEXT) for _ in range(5)]

    w._start_due()
    await src.started.wait()
    await _settle()
    assert src.in_flight == 5, "every queued track should be fetching, not one with four behind it"
    assert sorted(w._tasks) == ids

    src.release.set()
    await asyncio.gather(*w._tasks.values())
    # Five pastes of the same track: they all download at once, and exactly one of them lands in the
    # library. Running in parallel must not turn the duplicate check into five copies of one file.
    states = [store.get_request(i).state for i in ids]
    assert states.count(RequestState.DONE) == 1
    assert states.count(RequestState.DUPLICATE) == 4
    assert len(store.list_tracks()) == 1


async def test_a_request_already_running_is_never_started_a_second_time(env):
    """`create_task` only schedules: on the next tick the row still says QUEUED. Claiming has to come from
    the task table, or a track would be downloaded and filed twice."""
    _, store, _ = env
    src = SlowSource()
    w = make_worker(env, src)
    rid = store.add_request(TEXT, RequestKind.TEXT)

    w._start_due()
    w._start_due()                      # same tick, before the task has run at all
    assert len(w._tasks) == 1
    await src.started.wait()
    w._start_due()                      # and again once it is in flight
    assert len(w._tasks) == 1
    src.release.set()
    await asyncio.gather(*w._tasks.values())
    assert src.fetched == ["dz_track:1754956977:send"]
    assert store.get_request(rid).state == RequestState.DONE


async def test_try_now_on_a_waiting_row_starts_it_once_and_keeps_its_place_on_the_ladder(env):
    """The waiting row's Try now: the press only clears the wait, so the next tick starts it -- once, however
    many ticks land before it runs -- with the attempts and the long-wait flag it already had. A press that
    arrives after the row has started is refused and changes nothing."""
    _, store, _ = env
    src = SlowSource()
    w = make_worker(env, src)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    store.update_request(rid, retry_after="2999-01-01T00:00:00+00:00", attempts=2, lossless_retry=1,
                         flag_reason="waiting for Soulseek: nobody sharing it came online; 3 more looks, one every 6 h")
    w._start_due()
    assert w._tasks == {}               # still waiting

    r = await w.try_now(rid)
    assert r.state == RequestState.QUEUED and r.retry_after is None
    assert r.attempts == 2 and r.lossless_retry == 1

    w._start_due()
    w._start_due()                      # the timer's own tick in the same moment
    assert list(w._tasks) == [rid]
    await src.started.wait()
    with pytest.raises(ValueError, match="nothing to skip"):
        await w.try_now(rid)            # a second press, now that it is running
    assert store.get_request(rid).state != RequestState.QUEUED
    w._start_due()
    assert list(w._tasks) == [rid]
    src.release.set()
    await asyncio.gather(*w._tasks.values())
    assert src.fetched == ["dz_track:1754956977:send"]
    assert store.get_request(rid).state == RequestState.DONE


async def test_the_owner_can_cap_how_many_run_at_once(env):
    settings, store, _ = env
    settings.max_concurrent_requests = 2
    src = SlowSource()
    w = make_worker(env, src)
    for _ in range(5):
        store.add_request(TEXT, RequestKind.TEXT)

    w._start_due()
    await src.started.wait()
    await _settle()
    assert src.in_flight == 2
    w._start_due()
    assert len(w._tasks) == 2, "no room until one of the two finishes"
    src.release.set()
    await asyncio.gather(*w._tasks.values())


async def test_stopping_a_track_mid_download_cancels_it_and_leaves_it_stopped(env):
    """What the owner asked for: a way out of a transfer that is already running. The row goes to
    CANCELLED and stays there -- the task must not overwrite it on its way out."""
    _, store, _ = env
    src = SlowSource()
    w = make_worker(env, src)
    rid = store.add_request(TEXT, RequestKind.TEXT)

    w._start_due()
    await src.started.wait()
    assert store.get_request(rid).state == RequestState.FETCHING

    r = await w.cancel(rid)
    assert r.state == RequestState.CANCELLED
    await asyncio.gather(*w._tasks.values(), return_exceptions=True)
    assert store.get_request(rid).state == RequestState.CANCELLED
    assert src.in_flight == 0


async def test_stopping_one_track_leaves_the_others_downloading(env):
    _, store, _ = env
    src = SlowSource()
    w = make_worker(env, src)
    ids = [store.add_request(TEXT, RequestKind.TEXT) for _ in range(3)]

    w._start_due()
    await src.started.wait()
    await _settle()
    await w.cancel(ids[1])
    await _settle()
    assert src.in_flight == 2

    src.release.set()
    await asyncio.gather(*w._tasks.values(), return_exceptions=True)
    states = [store.get_request(i).state for i in ids]
    assert states[1] == RequestState.CANCELLED
    # The other two ran to a conclusion of their own; which of them filed first does not matter, only
    # that stopping the middle one did not touch either.
    assert {states[0], states[2]} == {RequestState.DONE, RequestState.DUPLICATE}


async def test_a_track_interrupted_by_shutdown_goes_back_on_the_queue(env):
    """Ctrl-C cancels the tasks too. That is not the owner stopping a track, so the row must not be left
    in a state nothing will move it out of."""
    _, store, _ = env
    src = SlowSource()
    w = make_worker(env, src)
    rid = store.add_request(TEXT, RequestKind.TEXT)

    w._start_due()
    await src.started.wait()
    await w._stop_all()
    assert store.get_request(rid).state == RequestState.QUEUED
    assert w._tasks == {}


async def test_a_file_being_verified_or_filed_cannot_be_stopped(env):
    """Those stages move the file into the library. There is no safe moment to cut them in half, and they
    are over in seconds -- so the honest answer is that it has already stopped."""
    _, store, _ = env
    w = make_worker(env, FakeSource())
    rid = store.add_request("q", RequestKind.TEXT)
    for state in (RequestState.VERIFYING, RequestState.FILING):
        store.set_state(rid, state)
        with pytest.raises(ValueError, match="checked or filed"):
            await w.cancel(rid)
        assert store.get_request(rid).state == state


async def test_a_request_remembers_that_it_was_sent_for_review(env):
    """The progress ladder shows a Choose rung only on tracks that actually stopped for one, and nothing else
    on the row records that. `chosen_candidate_id` is set by the auto-pick too, and `choose()` clears
    `flag_reason`, so once the owner has picked there is no trace left of the pause -- the ladder would
    either forget the rung the moment they click it, or claim one on every track that never needed it."""
    _, store, _ = env
    other = Candidate(source="deezer_bot", source_ref="dz_track:5:send", artist="Someone", title="Else",
                      duration_s=100, deezer_id=5, rank=1)
    w = make_worker(env, FakeSource([other]))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    assert (await w.process(rid)).state == RequestState.AWAITING_REVIEW
    assert store.get_request(rid).reviewed
    await w.choose(rid, store.get_candidates(rid)[0].id)
    assert store.get_request(rid).reviewed          # survives the pick, which clears flag_reason
    assert (await w.process(rid)).state == RequestState.DONE
    assert store.get_request(rid).reviewed          # and survives all the way to filed

    auto = store.add_request(TEXT, RequestKind.TEXT)
    w2 = make_worker(env, FakeSource([good_cand()]))
    assert (await w2.process(auto)).state in (RequestState.DONE, RequestState.DUPLICATE)
    assert not store.get_request(auto).reviewed     # never paused, so it never earns the rung


@pytest.mark.parametrize("source_enabled", [True, False])
async def test_run_forever_keeps_going_with_telegram_signed_out(env, source_enabled):
    """Telegram signed out used to stop the loop whenever the bot was a source, and every Soulseek
    request with it. Now it pauses the bot and nothing else: only cancellation ends the loop."""
    w = make_worker(env, FakeSource())
    w.settings.source_enabled = source_enabled
    w.status["telegram_authorized"] = False
    ticks = []

    async def count(force: bool = False) -> None:
        if not force:        # startup()'s own call is not a loop tick
            ticks.append(1)

    w._maintenance = count
    task = asyncio.create_task(w.run_forever(poll_s=0.01))
    deadline = asyncio.get_running_loop().time() + 2
    while len(ticks) < 5 and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    assert not task.done() and len(ticks) >= 5
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# ---- which version: from metadata, not the fingerprint (issue #172) -------------------------------------

def _lsd(deezer_id: int, album: str, rank: int) -> Candidate:
    return Candidate(source="deezer_bot", source_ref=f"dz_track:{deezer_id}:send", artist="Hallucinogen", title="LSD",
                     duration_s=3, deezer_id=deezer_id, isrc="USA2P0300457", rank=rank, album=album)


async def test_a_remaster_video_is_identified_among_the_remaster_previews_only(env, monkeypatch):
    """Both "LSD" previews match the 2024 video at 0.96, and Deezer lists the remaster with no version text:
    the original, first by text, used to be tried first and filed. Only its album tells the two apart."""
    _settings, store, _notifier = env
    tried: list[list[int]] = []

    async def fake_identify(reference, cands, http, tmp_dir, *, minimum, limit=5):
        tried.append([c.deezer_id for c in cands])
        return Identification(cands[0], 0.96, [(cands[0].deezer_id, 0.96)], "matches")  # any preview would

    monkeypatch.setattr(acoustic_mod, "youtube_reference", _video_ref)
    monkeypatch.setattr(pipeline_mod, "identify_record", fake_identify)
    w = make_worker(env, FakeSource([_lsd(1, "Twisted", 0), _lsd(2, "The Albums Remastered", 1)]))
    rid = store.add_request("Hallucinogen - LSD (Remastered 2024)", RequestKind.YT_TRACK,
                            source_url="https://www.youtube.com/watch?v=abc")
    r = await w.process(rid)
    assert tried == [[2]]
    assert r.state == RequestState.DONE and store.get_candidate(r.chosen_candidate_id).deezer_id == 2
    check = {e.kind: e.value for e in store.list_evidence(r.track_id)}["version_check"]
    assert check["status"] == "confirmed"          # Deezer's own album says remaster


async def test_a_remaster_video_with_no_remaster_on_deezer_searches_on_its_own_words(env, monkeypatch):
    _settings, store, _notifier = env
    tried = []

    async def fake_identify(reference, cands, http, tmp_dir, *, minimum, limit=5):
        tried.append(cands)
        return Identification(cands[0], 0.96, [], "matches")

    monkeypatch.setattr(acoustic_mod, "youtube_reference", _video_ref)
    monkeypatch.setattr(pipeline_mod, "identify_record", fake_identify)
    w = make_worker(env, FakeSource([_lsd(1, "Twisted", 0)]))
    rid = store.add_request("Hallucinogen - LSD (Remastered 2024)", RequestKind.YT_TRACK,
                            source_url="https://www.youtube.com/watch?v=abc")
    r = await w.process(rid)
    assert tried == [] and r.track_id is None and r.chosen_candidate_id is None


async def test_an_original_request_filed_from_a_remastered_album_is_flagged_not_passed(env):
    """Classic catalogue sits on "Remastered" albums, so a request that names no version still takes such a
    record when it is the one there is -- but the file says which it is, never silently (issue #172)."""
    _settings, store, notifier = env
    w = make_worker(env, FakeSource([_lsd(2, "The Albums Remastered", 0)]))
    r = await w.process(store.add_request("Hallucinogen - LSD", RequestKind.TEXT))
    assert r.state == RequestState.DONE
    assert {e.kind: e.value for e in store.list_evidence(r.track_id)}["version_check"]["status"] == "unconfirmed"
    assert "version unconfirmed" in notifier.sent[-1][0]


async def test_an_original_request_prefers_the_original_album_over_its_remaster(env):
    _settings, store, _notifier = env
    w = make_worker(env, FakeSource([_lsd(2, "The Albums Remastered", 0), _lsd(1, "Twisted", 1)]))
    r = await w.process(store.add_request("Hallucinogen - LSD", RequestKind.TEXT))
    assert r.state == RequestState.DONE and store.get_candidate(r.chosen_candidate_id).deezer_id == 1
    assert "version_check" not in {e.kind for e in store.list_evidence(r.track_id)}


async def test_a_remaster_on_a_shared_record_keeps_its_own_year_on_the_track_row(env, monkeypatch):
    """Issue #181: the record is shared, and another request dated it by the original album. The file keeps
    the remaster's year (#180); the Library row must show that year, not the shared record's."""
    _, store, _ = env
    http, _asked = _deezer_isrc(monkeypatch, DEEZER_DISCOVERY)
    # "Original Mix" on a remastered release: the record does not call itself the remaster (#172)
    plain = CatalogTrack(**{**DP_REISSUE.__dict__, "release_date": "2021-02-22",
                            "release_name": "Discovery (Remastered 2021)"})
    w = _worker_with_http(env, http, [dp_cand(mix_name="Remastered 2021")])
    rid = with_stored_record(store, "Daft Punk - One More Time (Remastered 2021)",
                             CatalogTrack(**{**plain.__dict__, "original_date": "2001-03-07"}),
                             dp_cand(mix_name="Remastered 2021"),
                             Query(raw="", artist="Daft Punk", title="One More Time", version="Remastered 2021"))
    r = await w.process(rid)
    assert r.state == RequestState.DONE
    t = store.get_track(r.track_id)
    assert read_tags(t.path)["date"] == "2021-02-22" == t.tag_date
    assert store.get_catalog_track(t.catalog_track_id).original_date == "2001-03-07"   # still the record's


async def test_a_filed_track_row_carries_the_date_written_to_its_file(env):
    _, store, _ = env
    cand = dp_cand(release_date="1999-01-01", isrc="FRZ039800212")
    w = make_worker(env, FakeSource([cand]))
    r = await w.process(with_stored_record(store, "daft punk one more time", DP_REISSUE, cand))
    t = store.get_track(r.track_id)
    assert t.tag_date == read_tags(t.path)["date"]
async def test_a_quality_rejection_keeps_the_numbers_it_was_refused_on(env, monkeypatch):
    """Issue #97: the rejection row carries each evidence family's finding, so a later look at why a copy
    was refused does not have to re-run the check on a file that may be gone."""
    _settings, store, _notifier = env
    analysis = {"version": "2.0", "tier": "reject", "probe": {"fmt": "mp3"},
                "spectral": {"judged": 2, "edge_hz": 16_000, "edge_drop_db": 40.0, "frames_above_edge": 0.0},
                "quant": None, "integrity": {"checked": ["length_header"], "failed": None}, "container": {},
                "legacy": {"passed": False, "cutoff_hz": 16_000}}

    def refusal(path, spectrogram_dir, name=None, rule="tiers"):
        return replace(_spectral_refusal(path, spectrogram_dir, name), tier="reject", analysis=analysis)

    w = make_worker(env, FakeSource([good_cand()]))
    monkeypatch.setattr(filing_mod, "verify", refusal)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    assert (await w.process(rid)).state == RequestState.REJECTED
    kept = json.loads(store.get_rejection_for_request(rid).analysis)
    assert kept["tier"] == "reject" and kept["edge"] == {"finding": "unambiguous", "edge_hz": 16_000,
                                                         "drop_db": 40.0, "frames_above_edge": 0.0}


async def test_usage_stats_describe_a_filed_track_in_labels_only(env, tmp_path):
    """Opted in: a review, a verify and a filed track become events of enums and buckets, and nothing
    about the track itself (its artist, title or path) reaches any of them."""
    from flackey import telemetry
    from flackey.telemetry import Telemetry

    t = Telemetry(tmp_path / "usage", version="0.6.1", url=None, channel="checkout",
                  platform_fields={"os": "macos", "os_major": "26", "arch": "arm64"})
    t.opt_in()
    telemetry.install(t)
    try:
        _settings, store, _notifier = env
        other = Candidate(source="deezer_bot", source_ref="dz_track:5:send", artist="Someone", title="Else",
                          duration_s=100, deezer_id=5, rank=1)
        w = make_worker(env, FakeSource([other]))
        rid = store.add_request(TEXT, RequestKind.TEXT)
        await w.process(rid)
        await w.choose(rid, store.get_candidates(rid)[0].id)
        r = await w.process(rid)
        assert r.state == RequestState.DONE
    finally:
        telemetry.uninstall()
    events = t.snapshot()["pending"]
    by = {e["event"]: e for e in events}
    assert by["review_answered"]["answer"] == "picked" and by["review_answered"]["picked_rank"] == "1"
    assert by["quality_check"]["route"] == "telegram" and by["quality_check"]["claimed_format"] == "mp3"
    done = by["request_finished"]
    assert done["state"] == "done" and done["kind"] == "text" and done["route"] == "deezer_mp3"
    assert done["reviewed"] is True and done["filed_format"] == "mp3" and done["checks_run"] == 1
    assert done["tag_source"] == "none"       # a stand-in no catalogue filled in
    blob = json.dumps(events)
    for leaked in ("Astral", "Into the Void", "Someone", str(_settings.library_root)):
        assert leaked not in blob


async def _tag_source_of(env, tmp_path, stored: bool) -> str:
    from flackey import telemetry

    settings, store, _notifier = env
    t = _stats(tmp_path)
    try:
        w = Worker(store, FakeSource([good_cand()]), MemoryNotifier(), settings, artwork_fetch=no_art,
                   tag_lookup=FakeTagLookup())
        rid = (with_stored_record(store, TEXT, CatalogTrack(**{**CT.__dict__, "duration_ms": 3000}), good_cand())
               if stored else store.add_request(TEXT, RequestKind.TEXT))
        assert (await w.process(rid)).state == RequestState.DONE
    finally:
        telemetry.uninstall()
    (done,) = [e for e in t.snapshot()["pending"] if e["event"] == "request_finished"]
    assert "catalog" not in done and "catalog_reason" not in done
    return done["tag_source"]


async def test_usage_stats_call_a_record_stored_before_beatport_was_removed_stored(env, tmp_path):
    """Beatport was removed (#215): a request filed from a record stored before then reads `stored`, never
    "beatport"."""
    assert await _tag_source_of(env, tmp_path, stored=True) == "stored"


async def test_usage_stats_name_deezer_and_discogs_when_they_filled_the_tags(env, tmp_path):
    assert await _tag_source_of(env, tmp_path, stored=False) == "deezer+discogs"


async def test_usage_stats_describe_failures_by_state_and_stage_only(env, tmp_path, monkeypatch):
    """The failure recipes in the local demo: a not-found, a quality rejection and a cancel each end in a
    `request_finished` with the state, and the rejection also sends its `quality_check` verdict. No error
    text, artist, title or path rides along."""
    from flackey import telemetry
    from flackey.telemetry import Telemetry

    t = Telemetry(tmp_path / "usage", version="0.6.1", url=None, channel="checkout",
                  platform_fields={"os": "macos", "os_major": "26", "arch": "arm64"})
    t.opt_in()
    telemetry.install(t)
    try:
        _settings, store, _notifier = env
        w = make_worker(env, FakeSource(error=SourceNotFound("bot said: Nothing for Astral")))
        assert (await w.process(store.add_request("q", RequestKind.TEXT))).state == RequestState.NOT_FOUND

        def refusal(path, spectrogram_dir, name=None, rule="tiers"):
            return replace(_spectral_refusal(path, spectrogram_dir, name), tier="reject")

        w = make_worker(env, FakeSource([good_cand()]))
        monkeypatch.setattr(filing_mod, "verify", refusal)
        assert (await w.process(store.add_request(TEXT, RequestKind.TEXT))).state == RequestState.REJECTED

        assert (await w.cancel(store.add_request(TEXT, RequestKind.TEXT))).state == RequestState.CANCELLED
    finally:
        telemetry.uninstall()
    events = t.snapshot()["pending"]
    finished = [e["state"] for e in events if e["event"] == "request_finished"]
    assert finished == ["not_found", "rejected", "cancelled"]
    reasons = [e.get("failure_reason") for e in events if e["event"] == "request_finished"]
    assert reasons == ["unidentified", "quality_reject", None]   # a cancel is not a failure
    (qc,) = [e for e in events if e["event"] == "quality_check"]
    assert qc["tier"] == "reject"
    blob = json.dumps(events)
    for leaked in ("Astral", "Into the Void", "Nothing for", str(_settings.library_root)):
        assert leaked not in blob


def test_quality_check_sends_the_detector_version_verify_really_uses(tmp_path):
    """Audit 2026-11-16: verify's version is the string "2.0" and the event only sent ints, so
    `detector_version` was never sent, on `quality_check` or on `keep_anyway`."""
    from flackey import telemetry, verify
    from flackey.telemetry import Telemetry
    from flackey.worker import usage

    t = Telemetry(tmp_path / "usage", version="0.6.1", url=None, channel="checkout",
                  platform_fields={"os": "macos", "os_major": "26", "arch": "arm64"})
    t.opt_in()
    telemetry.install(t)
    try:
        summary = {"version": verify.DETECTOR_VERSION, "tier": "clear", "reason": "clean"}
        usage.quality_check(1, Verdict(True, "flac", 0, 0, "", None), summary, route="soulseek", rule="tiers",
                            run_s=2.0)
        refusal = SimpleNamespace(analysis=json.dumps(summary), audio_path=None)
        assert usage.refusal_fields(refusal)["detector_version"] == verify.DETECTOR_VERSION
    finally:
        telemetry.uninstall()
    (qc,) = [e for e in t.snapshot()["pending"] if e["event"] == "quality_check"]
    assert qc["detector_version"] == verify.DETECTOR_VERSION == "2.0"


def _stats(tmp_path):
    from flackey import telemetry
    from flackey.telemetry import Telemetry

    t = Telemetry(tmp_path / "usage", version="0.6.1", url=None, channel="checkout",
                  platform_fields={"os": "macos", "os_major": "26", "arch": "arm64"})
    t.opt_in()
    telemetry.install(t)
    return t


async def test_a_request_that_retries_sends_request_finished_once_with_its_final_state(env, tmp_path):
    """Owner, 2026-11-18: a request waiting on a peer's queue goes back to `queued` and may still file. Only
    the end of the road is a finish: two passes that fail and retry send nothing, the third that files
    sends exactly one `request_finished`, saying done."""
    from flackey import telemetry

    t = _stats(tmp_path)
    try:
        _settings, store, _notifier = env
        src = FakeSource([good_cand()], fetch_error=SourceTimeout("source bot did not send the file"))
        w = make_worker(env, src)
        rid = store.add_request(TEXT, RequestKind.TEXT)
        aid = store.add_attempt(rid, "soulseek", TEXT)
        store.update_attempt(aid, outcome="queued")
        for _ in range(2):
            assert (await w.process(rid)).state == RequestState.QUEUED
        assert not [e for e in t.snapshot()["pending"] if e["event"] == "request_finished"]
        src.fetch_error = None
        assert (await w.process(rid)).state == RequestState.DONE
    finally:
        telemetry.uninstall()
    finished = [e for e in t.snapshot()["pending"] if e["event"] == "request_finished"]
    assert [e["state"] for e in finished] == ["done"]


async def test_a_give_up_on_the_bot_fetch_says_the_bot_timed_out_not_the_peer_queue(env, tmp_path):
    """Owner's test session, 2026-11-18 (req#446, #447): Soulseek's peers kept the file queued, the Deezer
    bot fallback then timed out on its fetch three passes running, and the request gave up. The finish said
    `peer_queue_timeout`, read off the Soulseek attempt, because the fetch's own failure was never noted."""
    from flackey import telemetry

    t = _stats(tmp_path)
    try:
        _settings, store, _notifier = env
        w = make_worker(env, FakeSource([good_cand()], fetch_error=SourceTimeout("source bot did not send the file")))
        rid = store.add_request(TEXT, RequestKind.TEXT)
        aid = store.add_attempt(rid, "soulseek", TEXT)
        store.update_attempt(aid, outcome="queued")
        store.update_request(rid, attempts=2)
        w._telegram_misses[rid] = len(worker_mod.TELEGRAM_RETRY_WAITS_S)   # the hour of Telegram waits is spent
        assert (await w.process(rid)).state == RequestState.ERROR
    finally:
        telemetry.uninstall()
    (done,) = [e for e in t.snapshot()["pending"] if e["event"] == "request_finished"]
    assert done["state"] == "error" and done["failed_stage"] == "download"
    assert done["failure_reason"] == "timeout"


async def test_extended_offer_found_is_sent_only_when_an_extended_mix_was_found(env, tmp_path, monkeypatch):
    """Owner, 2026-11-18: one short session sent `extended_offer_found` 15 times, nearly all `status: none`.
    It is sent for a find only: not for a search that found nothing, nor for one that crashed."""
    from flackey import telemetry

    settings, store, _notifier = env
    w = make_worker(env, FakeSource([good_cand()]))
    tid = store.add_track(path=settings.library_root / "a.aiff", fmt="aiff", bitrate_kbps=1411, cutoff_hz=22050,
                          file_size=1, artist="A", title="B", mix_name="Original Mix", duration_s=300, isrc=None,
                          catalog_track_id=None, request_id=None)
    answers = iter([{"status": "none"}, RuntimeError("boom"),
                    {"status": "available", "length_s": 390, "mix_name": "Extended Mix"}])

    async def find(track_id):
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a

    monkeypatch.setattr(w, "_find_extended", find)
    t = _stats(tmp_path)
    try:
        for _ in range(3):
            await w._scan_extended(tid)
    finally:
        telemetry.uninstall()
    offers = [e for e in t.snapshot()["pending"] if e["event"] == "extended_offer_found"]
    assert len(offers) == 1
    assert offers[0]["status"] == "available" and offers[0]["word"] == "extended" and offers[0]["gain"] == "1-2m"


async def test_a_tag_lookup_that_failed_is_logged_as_a_failure_not_as_nothing_found(env, caplog):
    """0.8 QA bug 8: ten tracks went out tagged Unknown while the log said Deezer and Discogs "had none"."""
    settings, store, _ = env
    lookup = FakeTagLookup(FoundTags(notes=["discogs: ConnectTimeout"], failed=["Discogs"]))
    w = Worker(store, FakeSource([good_cand()]), MemoryNotifier(), settings, artwork_fetch=no_art,
               tag_lookup=lookup)
    with caplog.at_level(logging.INFO, logger="flackey.worker.filing"):
        r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert r.state == RequestState.DONE
    lines = [rec for rec in caplog.records if "tag" in rec.getMessage()]
    assert any(rec.levelno == logging.WARNING and "tag lookup failed (discogs: ConnectTimeout)" in rec.getMessage()
               for rec in lines)
    assert not any("had none" in rec.getMessage() for rec in lines)
