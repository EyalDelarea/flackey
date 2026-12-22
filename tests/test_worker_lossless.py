"""The worker's lossless step with a fake provider. Every test asserts the attempt row's outcome, that the
timeline ends with the outcome event, that tmp_dir is empty afterwards, and which source the file came from."""
import asyncio
import contextlib
import hashlib
import logging
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from flackey import convert as convert_mod
from flackey import lossless as lossless_mod
from flackey import worker as worker_mod
from flackey.config import Settings
from flackey.convert import ConvertError
from flackey.fingerprint import AcousticReference, FingerprintError, FingerprintResult
from flackey.lossless import LosslessFile
from flackey.models import (
    NO_EDGE_HZ,
    BotOutcome,
    Candidate,
    CatalogTrack,
    Query,
    RequestKind,
    RequestState,
    Verdict,
    edge_text,
)
from flackey.notify import MemoryNotifier
from flackey.reference import Identification
from flackey.source import (
    LosslessError,
    LosslessUnavailable,
    SlowRule,
    SourceNotFound,
    SourceTimeout,
    TooSlow,
    TransferProgress,
)
from flackey.source.slskd import TransferBudget
from flackey.store import Store
from flackey.tag import read_tags
from flackey.verify import Disguised, ToolMissing, VerifyError, probe
from flackey.verify import verify as real_verify
from flackey.worker import MAX_ATTEMPTS, Worker, format_line
from flackey.worker import acoustic as acoustic_mod
from flackey.worker import extended as extended_mod
from flackey.worker import filing as filing_mod
from flackey.worker import lossless_attempt as lossless_attempt_mod
from flackey.worker import pipeline as pipeline_mod
from flackey.worker.policy import SIDECAR_PATIENCE_S
from flackey.youtube import YouTubeError
from tests.conftest import requires_ffmpeg
from tests.test_worker import CT, TEXT, FakeSource, FakeTagLookup, good_cand, no_art

pytestmark = requires_ffmpeg
CT3 = CatalogTrack(**{**CT.__dict__, "duration_ms": 3000})
# The request's own words with an artist and a title in them: with no catalogue match to search on, they
# are what Soulseek is asked for when the bot has nothing (issue #69).
TEXT_AT = "Astral Projection - Into the Void"


def _flac(path: Path, seconds: int = 3, seed: int = 2) -> Path:
    # -sample_fmt s16: anoisesrc is float and ffmpeg's flac encoder otherwise picks 24-bit for it; this is
    # meant to be the 16-bit CD-quality file `lf()` describes. `seed` is what makes two of them different
    # bytes, which is all `FakeDetector` tells files apart by.
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"anoisesrc=color=white:seed={seed}:sample_rate=44100:duration={seconds}", "-ac", "2",
                    "-c:a", "flac", "-sample_fmt", "s16", str(path)], check=True)
    return path


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class FakeDetector:
    """The spectral verdict, decided by the test instead of by `verify.verify` (issue #97).

    These tests are about the pick loop, the budget and the fallback. They used to reach a failed check by
    handing the real detector a FLAC made from a 64 kbps MP3, which tied every one of them to the detector's
    rule: change how a cutoff is measured and four tests about *which peer is asked next* went red. Here a
    file fails because the test said so, and the audio that pins the detector itself lives in
    test_verify.py. Everything around the verdict still runs for real -- ffprobe reads the format, bit depth
    and sample rate the conversion needs -- so only the judgement is borrowed.

    A file is known by its bytes, not its name: the worker copies a download to `req<N>-lossless.flac`
    before checking it, so the name a test gave it never reaches this."""

    def __init__(self):
        self.refused: set[str] = set()
        self.unverified: set[str] = set()
        self.raises: dict[str, Exception] = {}
        self.rules: list[str] = []               # the rule each check was asked to apply

    def refuse(self, path: Path) -> Path:
        """Have every check of these bytes, wherever they are copied to, come back as a lossy source."""
        self.refused.add(_digest(path))
        return path

    def unverify(self, path: Path) -> Path:
        """Have every check of these bytes come back unverified: filed, but not vouched for (issue #97)."""
        self.unverified.add(_digest(path))
        return path

    def fail(self, path: Path, error: Exception) -> Path:
        """Have every check of these bytes raise `error` instead of answering: a decode that broke off, a
        missing ffmpeg."""
        self.raises[_digest(path)] = error
        return path

    def __call__(self, path: Path, spectrogram_dir: Path, name: str | None = None, rule: str = "tiers") -> Verdict:
        self.rules.append(rule)
        if (error := self.raises.get(_digest(path))) is not None:
            raise error
        pr = probe(path)
        png = spectrogram_dir / f"{name or path.stem}.png"
        png.parent.mkdir(parents=True, exist_ok=True)
        png.write_bytes(b"\x89PNG")              # a row only ever holds the path; nothing here draws it
        if _digest(path) in self.refused:
            return Verdict(False, pr.fmt, pr.bitrate_kbps, 11_000,
                           "lossless container but cutoff at 11000 Hz: consistent with a lossy source", png,
                           bit_depth=pr.bit_depth, sample_rate=pr.sample_rate, tier="reject")
        if _digest(path) in self.unverified:
            return Verdict(True, pr.fmt, pr.bitrate_kbps, 20_500,
                           "lossless, but nothing above 20500 Hz, which a genuine master and a lossy source can "
                           "both show", png, bit_depth=pr.bit_depth, sample_rate=pr.sample_rate,
                           tier="unverified", analysis=_UNVERIFIED_ANALYSIS)
        cutoff = 20_000 if pr.fmt == "mp3" else NO_EDGE_HZ
        head = f"{pr.bitrate_kbps} kbps" if pr.fmt == "mp3" else "lossless"
        return Verdict(True, pr.fmt, pr.bitrate_kbps, cutoff, f"{head}, {edge_text(cutoff)}", png,
                       bit_depth=pr.bit_depth, sample_rate=pr.sample_rate)


# The shape `verify.summary` reads, as an unverified 24-bit master would give it
_UNVERIFIED_ANALYSIS = {
    "version": "2.0", "tier": "unverified", "probe": {"fmt": "flac"},
    "reason": "lossless, but nothing above 20500 Hz, which a genuine master and a lossy source can both show",
    "spectral": {"judged": 2, "edge_hz": 20_500, "edge_drop_db": 30.0, "frames_above_edge": 0.0},
    "quant": {"aac": {"codec": "aac", "z": 4.0}, "mp3": {"codec": "mp3", "z": 4.0}},
    "integrity": {"checked": ["sample_count", "md5"], "failed": None},
    "container": {"max_blocksize": 4096}, "legacy": {"passed": True, "cutoff_hz": 20_500},
}


@pytest.fixture(autouse=True)
def detector(monkeypatch) -> FakeDetector:
    """Both places the worker asks for a verdict: inside the Soulseek attempt, and on the lossy fallback."""
    fake = FakeDetector()
    monkeypatch.setattr(lossless_attempt_mod, "verify", fake)
    monkeypatch.setattr(filing_mod, "verify", fake)
    return fake


def lf(username: str = "a", **kw) -> LosslessFile:
    base = {"provider": "soulseek", "username": username,
            "path": "Void\\02. Astral Projection - Into the Void.flac", "extension": "flac", "size": 320_000,
            "length_s": 3, "bitrate_kbps": None, "sample_rate": 44100, "bit_depth": 16, "has_free_slot": True,
            "upload_speed_bps": 2_000_000, "queue_length": 0}
    base.update(kw)
    return LosslessFile(**base)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeProvider:
    name = "soulseek"

    def __init__(self, downloads: Path, files=None, *, audio: dict[str, Path] | None = None, health="ok",
                 search_error=None, download_error=None, files_for: Callable[[str], list] | None = None):
        self.downloads, self.files, self.audio = downloads, files or [], audio or {}
        self.health_status, self.search_error, self.download_error = health, search_error, download_error
        # What a peer offers depends on what was typed: the spelling sequence (issue #69) needs a provider
        # that answers one thing to the record's words and another to the request's own.
        self.files_for = files_for
        self.searches, self.downloaded, self.cancelled, self.rescans = [], [], 0, 0
        # What each download was told about giving up slow transfers, by peer: None on a last pick.
        self.slow_rules: list[tuple[str, SlowRule | None]] = []
        # Peers whose transfer is played out poll by poll against the real `TransferBudget`: (bytes per
        # second, fraction already there at the first poll). Everyone else sends at once.
        self.rates: dict[str, tuple[float, float]] = {}

    async def health(self):
        return {"status": self.health_status, "username": "flackey-dj"}

    def begin_run(self, previous=None):
        self.runs = getattr(self, "runs", [])
        self.runs.append(previous)

    async def search(self, text, *, wait_s, on_raw=None):
        self.searches.append(text)
        if self.search_error:
            raise self.search_error
        files = self.files_for(text) if self.files_for else self.files
        if on_raw:
            on_raw("search", {"state": "Completed, TimedOut", "fileCount": len(files)})
            on_raw("responses", [{"username": f.username, "files": [{"filename": f.path, "size": f.size}]} for f in files])
        return list(files)

    async def download(self, file, *, first_byte_s, total_s, poll_s, queue_wait_s=None, stall_s=None,
                       slow=None, on_progress=None, on_raw=None):
        self.downloaded.append(file.username)
        self.slow_rules.append((file.username, slow))
        if on_progress:
            on_progress(TransferProgress("Queued, Remotely", 0, file.size, 0.0, None))
        if self.download_error:
            raise self.download_error
        if file.username in self.rates:
            speed, start = self.rates[file.username]
            budget = TransferBudget(0.0, first_byte_s=first_byte_s, total_s=total_s,
                                    queue_wait_s=queue_wait_s or first_byte_s, stall_s=stall_s or first_byte_s,
                                    slow=slow)
            t, done = 0.0, int(file.size * start)
            while done < file.size:
                t, done = t + 2, min(file.size, done + int(speed * 2))
                budget.observe(t, done, "InProgress")
                if (err := budget.expired(t, "InProgress", done, file.size)) is not None:
                    raise err
        dest = self.downloads / "Void" / file.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.audio[file.username], dest)
        if on_progress:
            on_progress(TransferProgress("InProgress", 10, file.size, 1e6, 800))
            on_progress(TransferProgress("Completed, Succeeded", file.size, file.size, 1e6, 800))
        if on_raw:
            on_raw("transfer-0", {"state": "Completed, Succeeded"})
        return dest

    async def cancel_all(self):
        self.cancelled += 1
        return 0

    async def rescan_shares(self):
        self.rescans += 1


@pytest.fixture
def lenv(tmp_path: Path, monkeypatch):
    settings = Settings(_env_file=None, telegram_api_id=1, telegram_api_hash="h", library_root=tmp_path / "lib",
                        data_dir=tmp_path / "data", slskd_api_key="k", lossless_poll_s=0.01, lossless_search_wait_s=5,
                        lossless_first_byte_s=10, lossless_transfer_s=20, lossless_queue_wait_s=15,
                        lossless_filing_format="aiff")  # the tests read AIFF out; Windows' default is FLAC
    store = Store(settings.db_path)
    downloads = settings.slskd_downloads
    downloads.mkdir(parents=True)
    good = _flac(tmp_path / "good.flac")
    provider = FakeProvider(downloads, [lf("a")], audio={"a": good, "b": good})
    matched = FingerprintResult("matched", 0.98, 12.3, "preview found at 12.3 s, score 0.98", [1, 2, 3], [4, 5, 6])

    async def fake_check(path, reference, *, minimum, missing=""):
        # The no-reference branch is answered the way the real `check` answers it -- "skipped", carrying
        # the caller's reason -- so a test that removes the reference sees what production would see.
        if reference is None:
            return FingerprintResult("skipped", None, None, missing or "no acoustic reference for this request")
        return replace(fake_check.result, reference=reference.label)

    fake_check.result = matched
    monkeypatch.setattr(acoustic_mod, "fingerprint_check", fake_check)

    # These requests have no source_url, so the reference is the candidate's Deezer preview; `good_cand()`
    # carries a real Deezer id and nothing here may reach api.deezer.com.
    async def fake_deezer(deezer_id, http, tmp_dir):
        return AcousticReference("deezer", str(deezer_id), [[1, 2, 3]], [1, 2, 3], 0.0, 30.0)

    monkeypatch.setattr(acoustic_mod, "deezer_reference", fake_deezer)

    # Since issue #68 a request with a video picks its record by audio, which fetches Deezer previews --
    # the same "nothing here may reach api.deezer.com" rule applies. These requests have no source_url, so
    # only the test that supplies a video reference reaches this; it says the top candidate is the record.
    async def fake_youtube(url, tmp_dir, *, duration_s=None):
        raise FingerprintError("no video audio in tests")

    async def fake_identify(reference, cands, http, tmp_dir, *, minimum, limit=5):
        top = next((c for c in cands if c.deezer_id), None)
        if top is None:
            return Identification(None, None, [], "no Deezer record to check the video against")
        return Identification(top, 0.98, [(top.deezer_id, 0.98)],
                              f"deezer:{top.deezer_id} preview matches the video, score 0.98")

    monkeypatch.setattr(acoustic_mod, "youtube_reference", fake_youtube)
    monkeypatch.setattr(pipeline_mod, "identify_record", fake_identify)
    return settings, store, MemoryNotifier(), provider, fake_check, Clock()


def make(lenv, provider=None, source=None, settings=None, **kw):
    default_settings, store, notifier, default_provider, _, clock = lenv
    providers = kw.pop("providers", [provider or default_provider])
    return Worker(store, source or FakeSource([good_cand()]), notifier,
                  settings or default_settings,
                  artwork_fetch=no_art, providers=providers, http=httpx.AsyncClient(), clock=clock, **kw)


def attempt_of(store: Store, rid: int):
    a = store.get_attempt_for_request(rid)
    assert a is not None and a.timeline[-1]["event"] == "outcome" and a.timeline[-1]["detail"]["outcome"] == a.outcome
    return a


async def test_hit_files_aiff_with_evidence_done_line_and_raw_record(lenv):
    settings, store, notifier, _, _, _ = lenv
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE and r.fetch_source is None
    t = store.get_track(r.track_id)
    assert t.path.suffix == ".aiff" and t.path.exists() and (t.source, t.source_fmt, t.bit_depth, t.sample_rate) == (
        "soulseek", "flac", 16, 44100)
    assert t.fmt == "aiff"
    assert w.source.fetched == []                               # Deezer never asked
    a = attempt_of(store, rid)
    assert a.outcome == "filed" and a.first_byte_ms == 800 and a.total_ms is not None
    assert a.report["chosen"]["username"] == "a" and a.fingerprint["status"] == "matched"
    assert [e["event"] for e in a.timeline][:7] == ["search_started", "search_completed", "pick", "enqueue",
                                                     "transfer_state", "transfer_state", "first_byte"]
    assert {"verify", "fingerprint", "convert"} <= {e["event"] for e in a.timeline}
    assert sorted(p.name for p in Path(a.raw_dir).iterdir()) == ["01-search.json", "02-responses.json", "03-transfer-0.json",
                                                                  "04-fingerprint.json"]
    assert not list(settings.tmp_dir.iterdir())
    assert not list(settings.slskd_downloads.rglob("*.flac"))   # moved out of the sidecar's folder
    kinds = {e.kind: e.value for e in store.list_evidence(t.id)}
    assert kinds["source"] == {"provider": "soulseek", "source_fmt": "flac", "attempt_id": a.id}
    assert kinds["recording_match"]["score"] == 0.98 and kinds["recording_match"]["reference"] == "deezer:1754956977"
    assert kinds["fingerprint"]["frames"] == [4, 5, 6]
    done = notifier.sent[-1][0]
    assert "AIFF 16-bit/44.1 kHz, from FLAC via Soulseek" in done
    # The detector found no edge (22050), which is the absence of a measurement: said in words, never as
    # "content to 22.1 kHz" (issue #97).
    assert "no edge found" in done and "22.1" not in done
    assert store.stats()["by_source"] == {"soulseek": 1}
    assert w.status["lossless_provider"] == {"name": "soulseek", "status": "ok", "username": "flackey-dj"}


async def test_no_pick_falls_back_to_deezer(lenv):
    settings, store, notifier, provider, _, _ = lenv
    provider.files = [lf("a", extension="mp3")]
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE and w.source.fetched == ["dz_track:1754956977:send"]
    assert attempt_of(store, rid).outcome == "no_pick" and provider.downloaded == []
    t = store.get_track(r.track_id)
    assert (t.source, t.source_fmt, t.path.suffix) == ("deezer_bot", None, ".mp3")
    assert "MP3 320 kbps via Deezer" in notifier.sent[-1][0]
    assert not list(settings.tmp_dir.iterdir()) and len(store.get_candidates(rid)) == 1


async def test_provider_down_is_unavailable_and_costs_no_search(lenv):
    _, store, _, provider, _, _ = lenv
    provider.health_status = "unreachable"
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE and provider.searches == [] and attempt_of(store, rid).outcome == "unavailable"
    assert w.status["lossless_provider"]["status"] == "unreachable"


@pytest.mark.parametrize("outcome", ["first_byte_timeout", "transfer_timeout", "transfer_failed"])
async def test_download_failures_fall_back_with_their_outcome(lenv, outcome):
    settings, store, _, provider, _, _ = lenv
    provider.files = [lf("a")]
    provider.download_error = LosslessError("boom", outcome)
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE and store.get_track(r.track_id).source == "deezer_bot"
    a = attempt_of(store, rid)
    assert a.outcome == outcome and provider.downloaded == ["a"]
    assert not list(settings.tmp_dir.iterdir())


@pytest.mark.parametrize("outcome", ["first_byte_timeout", "transfer_failed"])
async def test_a_peer_that_will_not_send_moves_on_to_the_next_one(lenv, outcome):
    """A refused or never-started transfer is a fact about that peer, not about the file, so the
    survivors behind it still deserve a turn (SECOND_PICK_AFTER)."""
    settings, store, _, provider, _, _ = lenv
    provider.files = [lf("a"), lf("b")]
    provider.download_error = LosslessError("boom", outcome)
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await w.process(rid)
    a = attempt_of(store, rid)
    assert a.outcome == outcome and provider.downloaded == ["a", "b"]
    assert not list(settings.tmp_dir.iterdir())


async def test_a_rejected_transfer_still_files_from_the_next_peer(lenv):
    """The case measured on 2026-09-09: request 1 ("Hallucinogen - LSD") chose a free-slot FLAC and the
    peer answered `Completed, Rejected` two seconds later. Before SECOND_PICK_AFTER covered
    `transfer_failed` the attempt ended right there and the track kept the 320 kbps Deezer file, with
    five good survivors never tried."""
    settings, store, _, provider, _, _ = lenv
    provider.files = [lf("rejects"), lf("sends")]
    provider.audio["sends"] = provider.audio["a"]
    original = provider.download

    async def reject_the_first(file, **kw):
        if file.username == "rejects":
            provider.downloaded.append(file.username)
            raise LosslessError("transfer ended Completed, Rejected", "transfer_failed")
        return await original(file, **kw)

    provider.download = reject_the_first
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    a = attempt_of(store, rid)
    assert a.outcome == "filed" and provider.downloaded == ["rejects", "sends"]
    assert store.get_track(r.track_id).source == "soulseek"
    assert not list(settings.tmp_dir.iterdir())


async def test_a_genuine_flac_passes_the_real_check_and_is_filed(lenv, monkeypatch):
    """One run of the Soulseek attempt through the real detector, so the path from a download to a filed
    track is not only ever exercised against a stand-in. White noise has content to the top; how the
    detector judges harder material is test_verify.py's question, not this one's."""
    settings, store, _, _, _, _ = lenv
    monkeypatch.setattr(lossless_attempt_mod, "verify", real_verify)
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    a = attempt_of(store, rid)
    assert a.outcome == "filed" and store.get_track(r.track_id).source == "soulseek"
    verdict = next(e["detail"] for e in a.timeline if e["event"] == "verify")
    assert verdict["passed"] is True and Path(a.spectrogram_path).stat().st_size > 1_000
    assert not list(settings.tmp_dir.iterdir())


async def test_verify_failure_tries_the_second_pick(lenv, detector, tmp_path: Path):
    settings, store, _, provider, _, _ = lenv
    provider.files = [lf("a"), lf("b", queue_length=1)]
    provider.audio["a"] = detector.refuse(_flac(tmp_path / "lossy.flac", seed=3))
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    a = attempt_of(store, rid)
    assert a.outcome == "filed" and provider.downloaded == ["a", "b"]
    assert [e["detail"]["pick"] for e in a.timeline if e["event"] == "enqueue"] == [1, 2]
    assert store.get_track(r.track_id).source == "soulseek" and a.spectrogram_path
    assert not list(settings.tmp_dir.iterdir())


async def test_a_file_much_longer_than_the_peer_said_is_refused_and_the_next_pick_tried(lenv, tmp_path: Path):
    """What arrived is checked against what was advertised: the size and length caps were applied to the
    peer's word, so a file that is not what the peer said it was is never converted."""
    settings, store, _, provider, _, _ = lenv
    provider.files = [lf("a"), lf("b", queue_length=1)]
    provider.audio["a"] = _flac(tmp_path / "long.flac", seconds=40)
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    a = attempt_of(store, rid)
    assert a.outcome == "filed" and provider.downloaded == ["a", "b"]
    mismatch = [e["detail"] for e in a.timeline if e["event"] == "duration_mismatch"]
    assert len(mismatch) == 1 and mismatch[0]["advertised_s"] == 3 and mismatch[0]["probed_s"] >= 39
    assert store.get_track(r.track_id).source == "soulseek"
    assert not list(settings.tmp_dir.iterdir())


async def test_a_transfer_is_not_enqueued_without_room_for_it(lenv, monkeypatch):
    settings, store, _, provider, _, _ = lenv
    seen: list[Path] = []

    def no_room(path: Path) -> int:
        seen.append(path)
        return 1_000
    monkeypatch.setattr(lossless_attempt_mod, "free_bytes", no_room)
    provider.files = [lf("a"), lf("b", queue_length=1)]
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert provider.downloaded == []
    a = attempt_of(store, rid)
    # A full disk is not this peer's fault, so the next pick is not tried against it.
    assert [e["detail"]["pick"] for e in a.timeline if e["event"] == "disk_full"] == [1]
    assert r.state == RequestState.DONE and store.get_track(r.track_id).source == "deezer_bot"
    assert settings.slskd_downloads in seen


async def test_verify_failure_on_every_pick_falls_back_without_a_rejection_row(lenv, detector, tmp_path: Path):
    settings, store, _, provider, _, _ = lenv
    fake = detector.refuse(_flac(tmp_path / "lossy.flac", seed=3))
    provider.files = [lf("a"), lf("b"), lf("c")]
    provider.audio = {"a": fake, "b": fake, "c": fake}
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE and store.get_track(r.track_id).source == "deezer_bot"
    a = attempt_of(store, rid)
    assert a.outcome == "verify_failed" and provider.downloaded == ["a", "b", "c"]  # every survivor, under the cap
    assert store.get_rejection_for_request(rid) is None
    assert not list(settings.tmp_dir.iterdir())


async def test_a_copy_that_cannot_be_read_through_is_damaged_not_fake(lenv, detector, tmp_path: Path):
    """A decode that breaks off is a transfer problem. It used to end as `verify_failed`, which the owner
    reads as "the copies offered were not really lossless" -- calling a broken download a fraud (issue #97).
    It is still a fact about this one file, so the next pick is tried."""
    settings, store, _, provider, _, _ = lenv
    provider.files = [lf("a"), lf("b", queue_length=1)]
    provider.audio["a"] = detector.fail(_flac(tmp_path / "broken.flac", seed=3),
                                        VerifyError("Invalid data found when processing input"))
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    a = attempt_of(store, rid)
    assert a.outcome == "filed" and provider.downloaded == ["a", "b"]
    damaged = [e["detail"] for e in a.timeline if e["event"] == "damaged"]
    assert len(damaged) == 1 and "Invalid data" in damaged[0]["error"]
    assert not any(e["event"] == "verify_failed" for e in a.timeline)
    assert store.get_track(r.track_id).source == "soulseek"
    assert not list(settings.tmp_dir.iterdir())


async def test_a_disguised_copy_is_a_failed_check_not_damage(lenv, detector, tmp_path: Path):
    """An AAC called .flac is a verdict on that copy, not a transfer that broke: `verify_failed`, so it is
    not fetched again on the long wait the way a damaged copy is."""
    settings, store, _, provider, _, _ = lenv
    provider.files = [lf("a"), lf("b", queue_length=1)]
    provider.audio["a"] = detector.fail(_flac(tmp_path / "aac.flac", seed=3),
                                        Disguised("req1-lossless.flac is not a flac file"))
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await w.process(rid)
    a = attempt_of(store, rid)
    assert a.outcome == "filed" and provider.downloaded == ["a", "b"]
    assert [e["event"] for e in a.timeline if e["event"] in ("damaged", "verify_failed")] == ["verify_failed"]
    assert not list(settings.tmp_dir.iterdir())


async def test_every_copy_damaged_says_so_when_the_lossy_copy_is_filed(lenv, detector, tmp_path: Path):
    settings, store, notifier, provider, _, _ = lenv
    broken = detector.fail(_flac(tmp_path / "broken.flac", seed=3), VerifyError("truncated"))
    provider.files = [lf("a"), lf("b")]
    provider.audio = {"a": broken, "b": broken}
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE and store.get_track(r.track_id).source == "deezer_bot"
    assert attempt_of(store, rid).outcome == "damaged" and provider.downloaded == ["a", "b"]
    done = notifier.sent[-1][0]
    assert "damaged or incomplete" in done and "lossless check" not in done
    assert not list(settings.tmp_dir.iterdir())


async def test_every_copy_damaged_with_nothing_to_fall_back_on_waits_for_the_next_transfer(lenv, detector,
                                                                                            tmp_path: Path):
    """The same answer as `transfer_failed`: the copies broke on the way, and tomorrow's transfer is a fresh
    roll, so the request parks on the long wait for Soulseek rather than failing for good."""
    settings, store, _, provider, _, _ = lenv
    broken = detector.fail(_flac(tmp_path / "broken.flac", seed=3), VerifyError("truncated"))
    provider.files = [lf("a"), lf("b")]
    provider.audio = {"a": broken, "b": broken}
    w = make(lenv, settings=settings.model_copy(update={"source_enabled": False}))
    rid = store.add_request(TEXT_AT, RequestKind.TEXT)
    r = await w.process(rid)
    assert attempt_of(store, rid).outcome == "damaged"
    assert r.state == RequestState.QUEUED and r.retry_after is not None and r.lossless_retry == 1
    assert r.flag_reason.startswith("waiting for Soulseek: the copies that arrived were damaged or incomplete")
    assert not list(settings.tmp_dir.iterdir())


async def test_a_missing_ffmpeg_with_nothing_to_fall_back_on_fails_once_instead_of_waiting(lenv, detector,
                                                                                            tmp_path: Path):
    """No amount of waiting installs ffmpeg: the row stops at once, says what is missing, and points at Try
    again for when it is there -- not the long wait a transfer problem gets."""
    settings, store, _, provider, _, _ = lenv
    provider.audio["a"] = detector.fail(_flac(tmp_path / "x.flac", seed=3), ToolMissing("ffmpeg is not installed"))
    w = make(lenv, settings=settings.model_copy(update={"source_enabled": False}))
    rid = store.add_request(TEXT_AT, RequestKind.TEXT)
    r = await w.process(rid)
    assert attempt_of(store, rid).outcome == "verify_unavailable"
    assert r.state == RequestState.ERROR and r.retry_after is None
    assert "ffmpeg is missing" in r.error_message
    assert r.error_message.endswith(". Try again once it can be checked")


async def test_a_missing_ffmpeg_ends_the_attempt_instead_of_failing_every_peer(lenv, detector, tmp_path: Path):
    """Not one more bad download: the computer cannot check anything, so the next pick would fail the same
    way after a transfer of its own."""
    settings, store, _, provider, _, _ = lenv
    provider.files = [lf("a"), lf("b")]
    provider.audio = {"a": detector.fail(_flac(tmp_path / "x.flac", seed=3), ToolMissing("ffmpeg is not installed")),
                      "b": provider.audio["b"]}
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await w.process(rid)
    a = attempt_of(store, rid)
    assert a.outcome == "verify_unavailable" and provider.downloaded == ["a"]
    assert [e["detail"]["error"] for e in a.timeline if e["event"] == "verify_unavailable"] == [
        "ffmpeg is not installed"]
    assert not list(settings.tmp_dir.iterdir())


async def test_second_pick_needs_budget(lenv, detector, tmp_path: Path):
    _, store, _, provider, _, clock = lenv
    provider.files = [lf("a"), lf("b")]
    provider.audio["a"] = detector.refuse(_flac(tmp_path / "lossy.flac", seed=3))
    original = provider.download

    async def slow(file, **kw):
        clock.t += 38                       # a second pick needs room for another queue wait (15 s): gone
        return await original(file, **kw)

    provider.download = slow
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await w.process(rid)
    a = attempt_of(store, rid)
    assert a.outcome == "verify_failed" and provider.downloaded == ["a"]
    assert any(e["event"] == "budget_exhausted" for e in a.timeline)


def _per_file(fake_check, **by_suffix: FingerprintResult):
    """Answer the fingerprint differently for the peer's file and for Deezer's, keyed on the extension.
    Since issue #68 both are checked, and one being the wrong recording says nothing about the other."""

    async def check(path, reference, *, minimum, missing=""):
        if reference is None:
            return FingerprintResult("skipped", None, None, missing or "no acoustic reference for this request")
        return replace(by_suffix[path.suffix.lstrip(".")], reference=reference.label)

    return check


async def test_fingerprint_failure_falls_back_and_keeps_the_fingerprints(lenv, monkeypatch):
    settings, store, _, _, fake_check, _ = lenv
    # The peer's FLAC is a different recording; Deezer's copy of the chosen record is not. Both are
    # checked since issue #68, so the fake has to tell them apart.
    monkeypatch.setattr(acoustic_mod, "fingerprint_check", _per_file(
        fake_check,
        flac=FingerprintResult("failed", 0.61, 40.0, "best score 0.61 below 0.79", [9], [8]),
        mp3=FingerprintResult("matched", 0.98, 12.3, "preview found at 12.3 s, score 0.98", [1], [2])))
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    a = attempt_of(store, rid)
    assert a.outcome == "fingerprint_failed" and a.fingerprint["score"] == 0.61
    assert (Path(a.raw_dir) / "04-fingerprint.json").read_text() == '{"preview": [9], "track": [8]}'
    assert store.get_track(r.track_id).source == "deezer_bot" and not list(settings.tmp_dir.iterdir())


async def test_a_recording_the_fingerprint_refused_is_not_fetched_again_from_another_peer(lenv, tmp_path: Path):
    """Request #384 (2026-10-20) downloaded "02 LSD (Live Mix).flac", 549 s, from four peers in turn: about
    450 MB, and the same 0.655 every time. Once the fingerprint has refused a file, the same name at the
    same length from someone else is the same recording; a different file is still worth a try."""
    _, store, _, provider, fake_check, _ = lenv
    good = _flac(tmp_path / "other.flac")
    live = "The Singles Remastered\\02 LSD (Live Mix).flac"
    provider.files = [lf("a", path=live), lf("b", path=live.replace("02 ", "02. "), has_free_slot=False),
                      lf("c", path="x\\01. LSD (Dub).flac", length_s=9, size=1_000_000)]
    provider.audio = {"a": good, "b": good, "c": good}
    fake_check.result = FingerprintResult("failed", 0.655, 123.1, "best score 0.65 below 0.79", [9], [8])
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await w.process(rid)
    # "c" first: the request asks the original, and a path that says remaster ranks last (issue #172)
    assert provider.downloaded[:2] == ["c", "a"] and "b" not in provider.downloaded
    a = attempt_of(store, rid)
    skips = [e["detail"] for e in a.timeline if e["event"] == "skip_same_recording"]
    assert [d["peer"] for d in skips] == ["b"]


async def test_fingerprint_unavailable_ends_the_attempt_rather_than_trying_the_next_peer(lenv):
    """Issue #68: a file nothing acoustic vouched for is never filed from Soulseek. The reference is missing
    for every pick alike, so the attempt ends rather than trying the next peer -- and the lossy copy it
    falls back to cannot be vouched for either, so the request ends with the reason on it."""
    _, store, notifier, provider, fake_check, _ = lenv
    provider.files = [lf("a"), lf("b")]
    fake_check.result = FingerprintResult("skipped", None, None, "video: yt-dlp timed out")
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.YT_TRACK)
    r = await w.process(rid)
    a = attempt_of(store, rid)
    assert a.outcome == "fingerprint_unavailable" and provider.downloaded == ["a"]
    assert r.flag_reason is None and not hasattr(worker_mod, "NO_FINGERPRINT_FLAG")
    assert r.state == RequestState.ERROR and r.track_id is None
    assert "could not be checked acoustically" in notifier.sent[-1][0]


# ---- the lossy fallback is fingerprinted too (issue #68) ------------------------------------------------
# Until now a 320 kbps Deezer download was filed on the spectral `verify()` alone. It is the last path that
# could file a track nothing acoustic vouched for, so it is checked against the same reference as a peer's
# file, against the same `lossless_fingerprint_min`.


async def test_the_lossy_fallback_is_rejected_when_it_is_a_different_recording(lenv):
    _, store, notifier, provider, fake_check, _ = lenv
    provider.files = []                                  # no lossless copy: Deezer's MP3 lands
    fake_check.result = FingerprintResult("failed", 0.61, 3.0, "best score 0.61 below 0.79")
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.YT_TRACK)
    r = await w.process(rid)
    assert r.state == RequestState.REJECTED
    rj = store.get_rejection_for_request(rid)
    assert "different recording" in rj.reason
    assert "best score 0.61" in rj.reason
    # The row has to say *what* was wrong, not just in prose. This file passed the spectral check -- it is
    # genuine 320 kbps audio of the wrong track -- so it carries no cutoff to be misread as an upscale
    # (the page turns any cutoff into "consistent with a copy blown up from a smaller file"), and its
    # kind is the fingerprint, not the quality. The spectrogram stays: deleting the row is what deletes it.
    assert rj.kind == "different_recording"
    assert rj.cutoff_hz is None and rj.bitrate_kbps == 320
    assert rj.spectrogram_path is not None
    assert r.track_id is None and "Rejected" in notifier.sent[-1][0]
    assert not any(w.settings.tmp_dir.rglob("*"))


async def test_the_lossy_fallback_errors_when_it_cannot_be_checked(lenv):
    _, store, _, provider, fake_check, _ = lenv
    provider.files = []
    fake_check.result = FingerprintResult("skipped", None, None, "video: yt-dlp timed out")
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.YT_TRACK)
    r = await w.process(rid)
    assert r.state == RequestState.ERROR and "yt-dlp timed out" in r.error_message
    assert store.get_request(rid).track_id is None
    assert not any(w.settings.tmp_dir.rglob("*"))


async def test_the_lossy_fallback_files_with_recording_evidence_when_it_matches(lenv):
    _, store, _, provider, _, _ = lenv
    provider.files = []
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.YT_TRACK)
    r = await w.process(rid)
    assert r.state == RequestState.DONE
    ev = {e.kind: e.value for e in store.list_evidence(r.track_id)}
    # `source` names the peer and the attempt a file came from; there is none for a Deezer download. What
    # the owner can see either way is what the file was checked against.
    assert "recording_match" in ev and "source" not in ev
    assert ev["recording_match"]["reference"] == "deezer:1754956977" and ev["recording_match"]["score"] == 0.98


async def test_convert_failure_falls_back(lenv, monkeypatch):
    settings, store, _, _, _, _ = lenv

    def boom(src, fmt, bit_depth):
        raise ConvertError("ffmpeg exploded")

    monkeypatch.setattr(lossless_attempt_mod, "to_format", boom)
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert attempt_of(store, rid).outcome == "convert_failed" and store.get_track(r.track_id).source == "deezer_bot"
    assert not list(settings.tmp_dir.iterdir())


async def test_a_conversion_cut_short_is_a_failure_not_a_shorter_track(lenv, monkeypatch):
    """ffmpeg's `-t` ceiling ends the output early and still exits 0; a converted file shorter than the
    download it came from is refused rather than filed."""
    settings, store, _, _, _, _ = lenv
    monkeypatch.setattr(convert_mod, "MAX_OUTPUT_S", 1)
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    a = attempt_of(store, rid)
    assert a.outcome == "convert_failed" and store.get_track(r.track_id).source == "deezer_bot"
    failed = [e["detail"]["error"] for e in a.timeline if e["event"] == "convert_failed"]
    assert len(failed) == 1 and "shorter" in failed[0]
    assert not list(settings.tmp_dir.iterdir())


def test_the_output_ceiling_sits_above_every_length_the_worker_accepts():
    """A track at the length cap that probes at the far edge of the slack still converts whole."""
    longest = lossless_mod.MAX_LENGTH_S * (1 + lossless_attempt_mod.DURATION_SLACK_FRACTION)
    assert convert_mod.MAX_OUTPUT_S > longest + lossless_attempt_mod.DURATION_SLACK_S


async def test_flac_filing_format_keeps_the_file(lenv):
    settings, store, notifier, _, _, _ = lenv
    settings.lossless_filing_format = "flac"
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    t = store.get_track(r.track_id)
    assert t.path.suffix == ".flac" and (t.fmt, t.source_fmt) == ("flac", "flac")
    assert "FLAC 16-bit/44.1 kHz via Soulseek" in notifier.sent[-1][0]
    assert not list(settings.tmp_dir.iterdir())


async def test_miss_then_deezer_failure_runs_no_second_attempt(lenv):
    _, store, _, provider, _, _ = lenv
    provider.files = [lf("a", extension="mp3")]
    source = FakeSource([good_cand()], fetch_error=SourceTimeout("slow"))
    w = make(lenv, source=source)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    # A bot timeout is Telegram's trouble and costs the request no attempt (TELEGRAM_RETRY_WAITS_S).
    assert r.state == RequestState.QUEUED and r.attempts == 0 and r.fetch_source is None
    store.update_request(rid, retry_after=None)
    r = await w.process(rid)
    # The second pass searches Soulseek again -- an empty search is about who was online, not about the
    # track -- but it must not duplicate the candidate rows the first pass already saved.
    assert r.attempts == 0 and len(provider.searches) == 2
    assert len(store.get_candidates(rid)) == 1


async def test_unexpected_error_inside_the_attempt_is_recorded(lenv):
    _, store, _, provider, _, _ = lenv
    provider.search_error = RuntimeError("bug")
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    a = attempt_of(store, rid)
    assert r.state == RequestState.DONE and a.outcome == "transfer_failed"
    assert any(e["event"] == "error" and "bug" in e["detail"]["message"] for e in a.timeline)


async def test_recorder_or_request_update_failure_before_the_attempt_still_falls_back(lenv):
    """A raise between constructing the AttemptRecorder and starting the attempt (e.g. a locked sqlite
    write) must not escape into process() as ERROR, and must not leave the attempt row's outcome NULL --
    both were possible while `AttemptRecorder(...)` and the fetch_source update sat outside the
    per-provider try."""
    _, store, notifier, provider, _, _ = lenv
    real_update_request = store.update_request
    raised = []

    def flaky_update_request(request_id, **fields):
        if not raised and fields.get("fetch_source") == "soulseek":
            raised.append(True)
            raise RuntimeError("database is locked")
        return real_update_request(request_id, **fields)

    store.update_request = flaky_update_request
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert raised == [True]                        # the injected failure actually fired
    assert r.state == RequestState.DONE             # not ERROR: it fell back instead of escaping
    assert provider.searches == []                  # failed before the attempt ever searched
    t = store.get_track(r.track_id)
    assert t.source == "deezer_bot"                 # filed the Deezer fallback, not a lossless hit
    a = attempt_of(store, rid)
    assert a.outcome == "transfer_failed"           # closed, not left NULL
    assert any(e["event"] == "error" and "database is locked" in e["detail"]["message"] for e in a.timeline)
    assert "MP3 320 kbps via Deezer" in notifier.sent[-1][0]


async def test_recovery_write_failure_inside_the_except_handler_still_falls_back(lenv):
    """Finding 2 (scoped re-review): rec.event/rec.finish inside _try_lossless's except handler
    write to the store too. If that recovery write also fails, the failure must not escape either --
    the attempt row may be left with a NULL outcome (sqlite is refusing writes; nothing more the
    process can do), but the request must still fall back to Deezer instead of RequestState.ERROR."""
    _, store, notifier, provider, _, _ = lenv

    def always_raise(*args, **kwargs):
        raise RuntimeError("database is locked")

    store.update_attempt = always_raise                # every store.update_attempt call fails from here on
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert provider.searches == []                      # failed before search: rec.event("search_started") raised
    assert r.state == RequestState.DONE                 # not ERROR: the recovery write's own failure was swallowed
    t = store.get_track(r.track_id)
    assert t.source == "deezer_bot"                     # fell back to Deezer instead of erroring out
    assert "MP3 320 kbps via Deezer" in notifier.sent[-1][0]


async def test_a_failed_error_event_still_closes_the_crashed_attempt(lenv):
    """A transient store fault: the recorder's raw_dir write fails (it swallows that), the write that
    crashes the attempt fails, so does the "error" event the handler writes next, and then the store
    recovers. The event is a detail; the outcome is the record `_lossless_allowed`, `_no_route` and the
    miss line read back, so it must still be written rather than left NULL until the next restart marks
    it interrupted."""
    _, store, _, provider, _, _ = lenv
    real = store.update_attempt
    failures = {"left": 3}

    def flaky(*args, **kwargs):
        if failures["left"]:
            failures["left"] -= 1
            raise RuntimeError("database is locked")
        return real(*args, **kwargs)

    store.update_attempt = flaky
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert failures["left"] == 0                         # all three injected failures fired
    assert provider.searches == []                       # crashed on search_started, before searching
    assert r.state == RequestState.DONE                  # fell back to Deezer
    assert attempt_of(store, rid).outcome == "transfer_failed"   # closed, not left NULL


async def test_finish_write_failure_after_a_hit_does_not_orphan_the_converted_file(lenv):
    """Found by the final whole-branch review: rec.finish("filed") in _attempt writes to the store. If
    that write fails, the exception unwinds to _try_lossless's except handler, which only has `rec` in
    scope -- it never sees the LosslessHit, so the converted file in tmp_dir must be unlinked at the
    point in _attempt that still holds it, before the failure is re-raised (spec §13: every outcome
    leaves tmp_dir empty)."""
    settings, store, _, _, _, _ = lenv
    real_update_attempt = store.update_attempt
    raised = []

    def flaky_update_attempt(attempt_id, **fields):
        if not raised and fields.get("outcome") == "filed":
            raised.append(True)
            raise RuntimeError("database is locked")
        return real_update_attempt(attempt_id, **fields)

    store.update_attempt = flaky_update_attempt
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert raised == [True]                              # the injected failure actually fired
    assert r.state == RequestState.DONE                  # fell back to Deezer instead of erroring out
    t = store.get_track(r.track_id)
    assert t.source == "deezer_bot"                       # filed the Deezer fallback, not the lossless hit
    assert list(settings.tmp_dir.iterdir()) == []          # the converted file must not be orphaned


async def test_startup_marks_open_attempts_interrupted_cancels_and_rescans(lenv):
    _, store, _, provider, _, _ = lenv
    rid = store.add_request(TEXT, RequestKind.TEXT)
    open_id = store.add_attempt(rid, "soulseek", "q")
    w = make(lenv)
    await w.startup()
    assert store.get_attempt(open_id).outcome == "interrupted" and provider.cancelled == 1 and provider.rescans == 1
    r = await w.process(rid)                                   # interrupted does not block re-entry
    assert store.get_attempt_for_request(rid).outcome == "filed" and r.state == RequestState.DONE


class BootingSidecar(FakeProvider):
    """slskd as the app finds it at launch: started beside the worker, and not answering until `up`."""

    def __init__(self, *a, log: list[str], **kw):
        super().__init__(*a, **kw)
        self.up, self.log = False, log

    def _answer(self, what: str) -> None:
        if not self.up:
            raise LosslessUnavailable("slskd unreachable: ConnectError")
        self.log.append(what)

    async def cancel_all(self):
        self._answer("cancel")
        return await super().cancel_all()

    async def rescan_shares(self):
        self._answer("rescan")
        await super().rescan_shares()

    async def search(self, text, *, wait_s, on_raw=None):
        self.log.append("search")
        return await super().search(text, wait_s=wait_s, on_raw=on_raw)


async def test_a_sidecar_still_starting_is_waited_for_not_warned_about(tmp_path: Path, caplog):
    """The app starts slskd alongside the worker, so on every launch `startup` met it booting and logged
    "could not cancel old downloads" and "rescan failed", and neither ever happened. Both now wait for it."""
    settings = Settings(_env_file=None, library_root=tmp_path / "lib", data_dir=tmp_path / "data")
    sidecar = BootingSidecar(tmp_path / "dl", log=[])
    w = Worker(Store(settings.db_path), FakeSource(), MemoryNotifier(), settings,
               providers=[sidecar], http=httpx.AsyncClient())
    caplog.set_level(logging.DEBUG, logger="flackey.worker.core")
    await w.startup()
    await w._cancel_leftovers()
    await w._maintenance()                     # a tick: not due again, and the sidecar is still down
    assert sidecar.log == [] and not [r for r in caplog.records if r.levelno >= logging.WARNING]
    sidecar.up = True
    await w._cancel_leftovers()
    await w._maintenance()
    assert sidecar.log == ["cancel", "rescan"]
    await w._cancel_leftovers()
    await w._maintenance()
    assert sidecar.log == ["cancel", "rescan"]                    # once each, not on every tick


async def test_a_refusal_that_is_not_the_sidecar_being_down_is_still_reported(tmp_path: Path, caplog):
    settings = Settings(_env_file=None, library_root=tmp_path / "lib", data_dir=tmp_path / "data")

    class Refusing(FakeProvider):
        async def cancel_all(self):
            raise LosslessError("http 401")

    sidecar = Refusing(tmp_path / "dl")
    w = Worker(Store(settings.db_path), FakeSource(), MemoryNotifier(), settings,
               providers=[sidecar], http=httpx.AsyncClient())
    await w.startup()
    assert "soulseek: could not cancel old downloads: http 401" in caplog.text and not w._leftovers


async def test_a_sidecar_that_never_answers_is_reported_once(tmp_path: Path, caplog):
    settings = Settings(_env_file=None, library_root=tmp_path / "lib", data_dir=tmp_path / "data")
    sidecar = BootingSidecar(tmp_path / "dl", log=[])
    now = [0.0]
    w = Worker(Store(settings.db_path), FakeSource(), MemoryNotifier(), settings,
               providers=[sidecar], http=httpx.AsyncClient(), clock=lambda: now[0])
    await w.startup()
    for t in (60.0, 179.0, 181.0, 240.0, 600.0):
        now[0] = t
        await w._cancel_leftovers()
    warned = [r for r in caplog.records if r.levelno == logging.WARNING and "still unreachable" in r.message]
    assert len(warned) == 1 and w._leftovers == [sidecar]          # said once, and still owed
    sidecar.up = True
    await w._cancel_leftovers()
    assert sidecar.log == ["cancel"] and not w._leftovers


async def test_an_unexpected_answer_from_the_sidecar_never_stops_the_loop(tmp_path: Path, caplog):
    """A non-JSON 4xx raises a JSONDecodeError out of the client. On the loop's tick that used to end
    `run_forever` and every request with it."""
    settings = Settings(_env_file=None, library_root=tmp_path / "lib", data_dir=tmp_path / "data")

    class Garbled(FakeProvider):
        async def cancel_all(self):
            raise ValueError("Expecting value: line 1 column 1 (char 0)")

        async def rescan_shares(self):
            raise ValueError("Expecting value: line 1 column 1 (char 0)")

    w = Worker(Store(settings.db_path), FakeSource(), MemoryNotifier(), settings,
               providers=[Garbled(tmp_path / "dl")], http=httpx.AsyncClient())
    await w.startup()
    assert not w._leftovers and not w._unscanned
    assert "could not cancel old downloads" in caplog.text and "rescan failed" in caplog.text


async def test_each_worker_start_begins_a_run_on_every_provider(tmp_path: Path):
    """`supervise_worker` restarts the loop on the same providers: each start is a new run, so what the
    crashed one enqueued is swept like any other leftover rather than kept as "ours" (#178)."""
    settings = Settings(_env_file=None, library_root=tmp_path / "lib", data_dir=tmp_path / "data")
    sidecar = FakeProvider(tmp_path / "dl")
    w = Worker(Store(settings.db_path), FakeSource(), MemoryNotifier(), settings,
               providers=[sidecar], http=httpx.AsyncClient())
    await w.startup()
    await w.startup()
    assert sidecar.runs == [None, None] and sidecar.cancelled == 2


async def test_a_reconnect_hands_an_owed_sweep_and_rescan_to_the_new_provider(tmp_path: Path):
    """The wizard rebuilds the providers while the old one's sweep is still owed (#178): the new one
    takes the sweep and the rescan over, and is told which provider it replaces."""
    settings = Settings(_env_file=None, library_root=tmp_path / "lib", data_dir=tmp_path / "data")
    old = BootingSidecar(tmp_path / "dl", log=[])
    w = Worker(Store(settings.db_path), FakeSource(), MemoryNotifier(), settings,
               providers=[old], http=httpx.AsyncClient())
    await w.startup()
    assert w._leftovers == [old] and w._unscanned == [old]
    new = BootingSidecar(tmp_path / "dl", log=[])
    w.replace_providers([new])
    assert w.providers == [new] and w._leftovers == [new] and w._unscanned == [new]
    assert new.runs == [old]
    new.up = True
    await w._cancel_leftovers()
    await w._maintenance()
    assert new.log == ["cancel", "rescan"] and old.log == []


async def test_a_reconnect_after_the_sweep_owes_nothing(tmp_path: Path):
    settings = Settings(_env_file=None, library_root=tmp_path / "lib", data_dir=tmp_path / "data")
    old = FakeProvider(tmp_path / "dl")
    w = Worker(Store(settings.db_path), FakeSource(), MemoryNotifier(), settings,
               providers=[old], http=httpx.AsyncClient())
    await w.startup()
    assert not w._leftovers and not w._unscanned
    new = FakeProvider(tmp_path / "dl")
    w.replace_providers([new])
    assert not w._leftovers and not w._unscanned and not getattr(new, "runs", [])


async def test_a_provider_new_to_the_run_is_swept(tmp_path: Path):
    """Soulseek switched on in the wizard after a start without it: its sidecar's old transfers are leftovers."""
    settings = Settings(_env_file=None, library_root=tmp_path / "lib", data_dir=tmp_path / "data")
    w = Worker(Store(settings.db_path), FakeSource(), MemoryNotifier(), settings,
               providers=[], http=httpx.AsyncClient())
    await w.startup()
    new = FakeProvider(tmp_path / "dl")
    w.replace_providers([new])
    assert w._leftovers == [new] and new.runs == [None]
    await w._cancel_leftovers()
    assert new.cancelled == 1 and not w._leftovers


async def test_a_swap_during_a_sweep_does_not_break_the_tick(tmp_path: Path):
    settings = Settings(_env_file=None, library_root=tmp_path / "lib", data_dir=tmp_path / "data")
    new = FakeProvider(tmp_path / "dl")

    class Swapping(FakeProvider):
        async def cancel_all(self):
            w.replace_providers([new])          # the wizard reconnects while this sweep is awaiting slskd
            return 0

    w = Worker(Store(settings.db_path), FakeSource(), MemoryNotifier(), settings,
               providers=[Swapping(tmp_path / "dl")], http=httpx.AsyncClient())
    await w.startup()
    assert w._leftovers == [new]               # still owed, by the provider now in use
    await w._cancel_leftovers()
    assert new.cancelled == 1 and not w._leftovers


@requires_ffmpeg
async def test_a_pass_sweeps_the_previous_runs_downloads_before_its_first_search(lenv):
    settings, store, _, _, _, _ = lenv
    sidecar = BootingSidecar(settings.slskd_downloads, [lf("a")], audio=lenv[3].audio, log=[])
    w = make(lenv, provider=sidecar)
    await w.startup()
    sidecar.up = True                           # up between two ticks, before the loop's own sweep
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert r.state == RequestState.DONE and sidecar.log[:2] == ["cancel", "search"]


async def test_maintenance_runs_once_a_day(lenv, tmp_path: Path):
    settings, _, _, provider, _, clock = lenv
    old = settings.lossless_raw_dir / "1"
    old.mkdir(parents=True)
    import os
    import time
    os.utime(old, (time.time() - 40 * 86400,) * 2)
    w = make(lenv)
    await w._maintenance(force=True)
    assert not old.exists() and provider.rescans == 1
    await w._maintenance()
    assert provider.rescans == 1
    clock.t += 86_401
    await w._maintenance()
    assert provider.rescans == 2


async def test_lossless_is_off_without_a_key_or_providers(lenv, tmp_path: Path):
    settings, store, _, provider, _, _ = lenv
    w = make(lenv, providers=[])
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE and store.list_attempts() == []
    store.get_track(r.track_id).path.unlink()            # else the second request below collides with this file
    store.delete_track(r.track_id)                       # and this row, on re-entry (spec dedup by ISRC/meta)
    settings.slskd_api_key = None
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    assert (await w.process(rid)).state == RequestState.DONE and store.list_attempts() == [] and provider.searches == []


def test_format_line():
    from flackey.models import Verdict
    assert format_line(Verdict(True, "mp3", 320, 19500, "r"), "deezer_bot", None) == "MP3 320 kbps via Deezer"
    v = Verdict(True, "aiff", 1411, 22050, "r", bit_depth=16, sample_rate=44100)
    assert format_line(v, "soulseek", "flac") == "AIFF 16-bit/44.1 kHz, from FLAC via Soulseek"
    assert format_line(v, "soulseek", "aiff") == "AIFF 16-bit/44.1 kHz via Soulseek"
    assert format_line(Verdict(True, "wav", 2304, 22050, "r", bit_depth=24, sample_rate=48000), "soulseek", "flac") == (
        "WAV 24-bit/48 kHz, from FLAC via Soulseek")


async def test_a_running_transfer_publishes_its_position_and_clears_it_afterwards(lenv):
    """The row's progress bar reads its own entry in status["fetch_progress"], which is a list because
    every track downloads at once now. A bar left published after the transfer ends is worse than no bar:
    it sits full on a row that has moved on."""
    _, store, _, provider, _, _ = lenv
    seen = []
    w = make(lenv)
    original = provider.download

    async def watched(file, *, on_progress=None, **kw):
        def spy(p):
            on_progress(p)
            seen.extend(dict(x) for x in w.status["fetch_progress"])
        return await original(file, on_progress=spy, **kw)

    provider.download = watched
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await w.process(rid)
    assert [p["pct"] for p in seen] == [0, 0, 100]           # queued, 10 of 320000 bytes, then all of it
    assert [p["bytes"] for p in seen] == [0, 10, 320_000]    # bytes, not just the rounded percentage
    assert {p["request_id"] for p in seen} == {rid}
    assert seen[-1]["peer"] == "a" and seen[-1]["size"] == 320_000
    assert w.status["fetch_progress"] == []                  # cleared once the attempt is over


async def test_the_position_is_cleared_when_the_transfer_fails_too(lenv):
    _, store, _, provider, _, _ = lenv
    provider.download_error = LosslessError("boom", "transfer_timeout")
    w = make(lenv)
    await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert w.status["fetch_progress"] == []


async def test_a_lossy_fallback_says_in_the_notification_why_the_lossless_copy_was_missed(lenv):
    """The owner asked to be prompted, not only shown: a track that lands on the Deezer copy has to say
    so in the message they actually read, with the reason in their words and what to do about it."""
    _, store, notifier, provider, _, _ = lenv
    provider.files = [lf("a", extension="mp3")]      # nothing lossless on offer -> no_pick
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE
    done = notifier.sent[-1][0]
    assert "No lossless copy this time — nothing on Soulseek matched this track closely enough." in done
    # no_pick is not a retryable outcome, so the line must point at the manual action, not promise a retry
    assert "Press Find lossless in your library" in done and "try again on its own" not in done


async def test_an_unreachable_provider_promises_the_automatic_retry_instead_of_asking_for_a_click(lenv):
    _, store, notifier, provider, _, _ = lenv
    provider.health_status = "unreachable"
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await w.process(rid)
    done = notifier.sent[-1][0]
    assert "Soulseek was not reachable at the time. It will try again on its own." in done


async def test_a_filed_lossless_track_says_nothing_about_a_miss(lenv):
    _, store, notifier, _, _, _ = lenv
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE and attempt_of(store, rid).outcome == "filed"
    assert "No lossless copy" not in notifier.sent[-1][0]


async def test_with_the_provider_off_a_deezer_file_is_not_blamed_on_soulseek(lenv):
    """No attempt ran, so there is nothing to report - the message must not imply Soulseek let them down
    when it was never asked."""
    _, store, notifier, _, _, _ = lenv
    # lossless_enabled is derived from the api key, so configure the worker with no provider instead
    w = make(lenv, providers=[])
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE and store.get_attempt_for_request(rid) is None
    assert "No lossless copy" not in notifier.sent[-1][0]


def test_miss_reasons_match_the_ui():
    """The row badge in web/src/presentation.ts renders the same sentences. Two copies in two languages
    drift silently, so pin them here rather than plumb a static string table through the API."""
    from flackey.models import ATTEMPT_OUTCOMES, MISS_REASON
    ts = (Path(__file__).resolve().parents[1] / "web" / "src" / "presentation.ts").read_text()
    assert set(MISS_REASON) == set(ATTEMPT_OUTCOMES) - {"filed"}, "every non-filed outcome needs a reason"
    for outcome, reason in MISS_REASON.items():
        assert f"{outcome}: '{reason}'" in ts, f"presentation.ts disagrees about {outcome}"


def test_the_no_edge_value_matches_the_ui():
    """The page says "no edge found" instead of printing this number; a different number there would print
    the sentinel as a frequency again (issue #97)."""
    from flackey.models import NO_EDGE_HZ
    from flackey.verify import SR
    ts = (Path(__file__).resolve().parents[1] / "web" / "src" / "presentation.ts").read_text()
    assert NO_EDGE_HZ == SR // 2 and f"const NO_EDGE_HZ = {NO_EDGE_HZ}\n" in ts


async def test_every_progress_tick_is_pushed_to_the_browser_not_just_stored(lenv):
    """The bar is driven by SSE, not by polling, so setting the dict is only half the path. `Status` is a
    dict subclass that publishes on __setitem__ -- if the worker is ever handed a plain dict (or a Status
    with no bus) the tests above still pass while the bar sits frozen at 0% for the whole download."""
    from flackey.events import EventBus, Status
    _, store, _, _, _, _ = lenv
    bus = EventBus()
    w = make(lenv, status=Status(bus, telegram_authorized=True))
    q = bus.subscribe()
    await w.process(store.add_request(TEXT, RequestKind.TEXT))
    frames = []
    while not q.empty():
        name, data = q.get_nowait()
        if name == "status" and "fetch_progress" in data:
            frames.append(data["fetch_progress"])
    # The phases between the last byte and the file being accepted publish at 100% as well; this test is
    # about the transfer's own ticks reaching the page, so it reads only the frames the transfer produced.
    moving = [f[0] for f in frames if f and not f[0].get("phase")]
    assert [f["pct"] for f in moving] == [0, 0, 100]
    assert frames[-1] == [], "the clear has to reach the page too, or the bar stays full on a done row"


async def test_the_row_says_what_it_is_doing_between_the_last_byte_and_the_file_being_accepted(lenv):
    """verify, fingerprint and convert all run with the request still FETCHING -- FETCHING is the state the
    owner may still stop, so the worker cannot move it to VERIFYING for them. Without a phase on the
    published position the platter sits at 100% and the label says nothing for the seconds those take."""
    from flackey.events import EventBus, Status
    _, store, _, _, _, _ = lenv
    bus = EventBus()
    w = make(lenv, status=Status(bus, telegram_authorized=True))
    q = bus.subscribe()
    await w.process(store.add_request(TEXT, RequestKind.TEXT))
    phases = []
    while not q.empty():
        name, data = q.get_nowait()
        if name == "status" and data.get("fetch_progress"):
            phase = data["fetch_progress"][0].get("phase")
            if phase and phase not in phases:
                phases.append(phase)
    assert phases == ["verifying", "fingerprinting", "converting"]


# ---- upgrading a track that was filed on the lossy copy (the L.S.D. case) --------------------------
async def _file_on_deezer(lenv, provider, download_error=None):
    """Drive a request to DONE with the lossless attempt missing, so it lands on the Deezer mp3."""
    _, store, _, _, _, _ = lenv
    if download_error is None:
        provider.files = [lf("a", extension="mp3")]      # nothing lossless on offer -> no_pick
    else:
        provider.files, provider.download_error = [lf("a")], download_error
    w = make(lenv, provider=provider, tag_lookup=FakeTagLookup())   # Deezer + Discogs supply the year
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE
    t = store.get_track(r.track_id)
    assert t.source_fmt is None and t.path.suffix == ".mp3"
    return w, t


async def test_upgrade_swaps_the_file_and_keeps_the_row_id(lenv):
    settings, store, notifier, provider, _, _ = lenv
    w, before = await _file_on_deezer(lenv, provider)
    provider.files = [lf("a")]                            # the flac is on offer now

    msg = await w.upgrade(before.id)

    after = store.get_track(before.id)                    # same id: evidence and playlists follow it
    assert after.source_fmt == "flac" and after.source == "soulseek" and after.path.suffix == ".aiff"
    assert after.path.exists() and not before.path.exists(), "the lossy file is deleted, but only last"
    assert after.file_size == after.path.stat().st_size
    assert after.tag_date is not None and after.tag_date == read_tags(after.path)["date"]   # issue #181
    assert "Upgraded to AIFF" in msg and "Upgraded:" in notifier.sent[-1][0]
    assert not list(settings.tmp_dir.iterdir())


async def test_upgrade_keeps_the_file_in_the_folder_it_was_filed_in(lenv):
    """Filed under one layout, upgraded after the owner switched to another: the new copy replaces the old
    one in its folder rather than moving to where the new layout would put it."""
    settings, store, _, provider, _, _ = lenv
    w, before = await _file_on_deezer(lenv, provider)
    settings.library_layout = "day"
    provider.files = [lf("a")]

    await w.upgrade(before.id)

    after = store.get_track(before.id)
    assert after.path.parent == before.path.parent == settings.library_root / "Astral Projection"
    assert after.path.suffix == ".aiff" and after.path.exists()


async def test_upgrade_rewrites_the_playlist_that_points_at_the_old_path(lenv):
    settings, store, _, provider, _, _ = lenv
    pid = store.upsert_playlist("https://example.test/p", "Set")
    provider.files = [lf("a", extension="mp3")]
    w = make(lenv, provider=provider)
    rid = store.add_request(TEXT, RequestKind.TEXT, playlist_id=pid, playlist_position=0)
    r = await w.process(rid)
    before = store.get_track(r.track_id)
    m3u8 = settings.library_root / "Playlists" / "Set.m3u8"
    new = settings.library_root / "Playlists" / "Flackey - New.m3u8"
    assert before.path.name in m3u8.read_text()

    provider.files = [lf("a")]
    await w.upgrade(before.id)

    after = store.get_track(before.id)
    text = m3u8.read_text()
    assert after.path.name in text and before.path.name not in text
    # The new file is new to Rekordbox as well, so the New playlist points at it and not at the old one
    new_text = new.read_text(encoding="utf-8")
    assert after.path.name in new_text and before.path.name not in new_text
    assert store.playlist_ids_for_track(after.id) == [pid]


async def test_a_miss_on_upgrade_leaves_the_lossy_file_exactly_where_it_was(lenv):
    """The safety property: nothing is removed or re-pathed unless a replacement is already on disk."""
    _, store, _, provider, _, _ = lenv
    w, before = await _file_on_deezer(lenv, provider)
    provider.files = [lf("a", extension="mp3")]           # still nothing lossless
    size = before.path.stat().st_size

    msg = await w.upgrade(before.id)

    after = store.get_track(before.id)
    assert after.path == before.path and after.path.stat().st_size == size and after.source_fmt is None
    assert "No lossless copy this time" in msg
    # Said from Find lossless's own result, so it does not send the owner off to find that very button.
    assert msg.endswith("Press it again later to search once more.") and "in your library" not in msg


async def test_upgrade_replaces_the_fingerprint_evidence_rather_than_stacking_it(lenv):
    _, store, _, provider, _, _ = lenv
    w, before = await _file_on_deezer(lenv, provider)
    stale = store.add_evidence(before.id, "fingerprint", {"score": 0.1, "note": "describes the mp3"})
    provider.files = [lf("a")]

    await w.upgrade(before.id)

    ids = [e.id for e in store.list_evidence(before.id)]
    assert ids, "the new attempt records its own evidence"
    assert stale not in ids, "evidence for a file that no longer exists must not survive the swap"


async def test_upgrade_keeps_the_lossy_file_when_filing_the_new_one_fails(lenv, monkeypatch):
    """The ordering *is* the safety argument: the old file is unlinked last, so a failure anywhere before
    that leaves the library with a playable file and a row that still points at it. Asserting the happy-path
    end state cannot see this - both orders end up looking the same."""
    _, store, _, provider, _, _ = lenv
    w, before = await _file_on_deezer(lenv, provider)
    provider.files = [lf("a")]

    def boom(src, dest):
        raise OSError("no space left on device")

    monkeypatch.setattr(filing_mod, "file_track", boom)
    with pytest.raises(OSError, match="no space left"):
        await w.upgrade(before.id)

    after = store.get_track(before.id)
    assert before.path.exists(), "the only copy of this track was deleted before its replacement landed"
    assert after.path == before.path and after.source_fmt is None


async def test_upgrade_refuses_a_track_that_is_already_lossless(lenv):
    _, store, _, _, _, _ = lenv
    w = make(lenv)
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert store.get_track(r.track_id).source_fmt == "flac"
    with pytest.raises(ValueError, match="already the lossless copy"):
        await w.upgrade(r.track_id)


async def test_upgrade_refuses_when_the_provider_is_off(lenv):
    _, _, _, provider, _, _ = lenv
    w, before = await _file_on_deezer(lenv, provider)
    w.providers = []
    with pytest.raises(ValueError, match="Soulseek isn't set up"):
        await w.upgrade(before.id)


async def test_upgrade_refuses_when_the_request_it_came_from_was_removed(lenv):
    _, store, _, provider, _, _ = lenv
    w, before = await _file_on_deezer(lenv, provider)
    store.delete_request(before.request_id)
    with pytest.raises(ValueError, match="has been removed"):
        await w.upgrade(before.id)


async def test_upgrade_runs_even_though_a_normal_retry_would_be_refused(lenv):
    """The whole point. `_lossless_allowed` blocks a second attempt after transfer_failed -- the L.S.D.
    outcome this exists for -- so going through the ordinary path would silently do nothing."""
    _, store, _, provider, _, _ = lenv
    w, before = await _file_on_deezer(lenv, provider, download_error=LosslessError("no", "transfer_failed"))
    req = store.get_request(before.request_id)
    assert w._lossless_allowed(req) is False
    provider.files, provider.download_error = [lf("a")], None     # the peer sends this time
    await w.upgrade(before.id)
    assert store.get_track(before.id).source_fmt == "flac"


# ---- the source is unavailable: fetching on the Beatport match alone ------------------------------------
# The Telegram bot went silent for hours on the owner's machine while Beatport was matching every track and
# peers were holding the files. These cover the path that keeps the request alive: no Deezer candidate, a
# catalog stand-in built from Beatport, and the fingerprint step skipped rather than failed.


def _capture_reference(fake_check):
    """Record which acoustic reference the fingerprint step is handed, and answer the way
    `fingerprint.check` really does when there is none -- "skipped", which is not a rejection."""
    seen: list[str | None] = []

    async def check(path, reference, *, minimum, missing=""):
        seen.append(reference.label if reference else None)
        if reference is None:
            return FingerprintResult("skipped", None, None, missing or "no acoustic reference for this request")
        return replace(fake_check.result, reference=reference.label)

    return seen, check


async def test_source_switched_off_searches_the_providers_on_the_beatport_match_alone(lenv, monkeypatch):
    settings, store, _, _, fake_check, _ = lenv
    seen, check = _capture_reference(fake_check)
    monkeypatch.setattr(acoustic_mod, "fingerprint_check", check)
    source = FakeSource([good_cand()])
    w = make(lenv, source=source, settings=settings.model_copy(update={"source_enabled": False}))

    rid = store.add_request(TEXT_AT, RequestKind.TEXT)
    r = await w.process(rid)

    assert (source.searches, source.fetched) == (0, [])   # the bot is never spoken to, not even to time out
    assert seen == [None]                                 # no video and no Deezer id: identity unproven
    # Since issue #68 that is where it stops. The Beatport rules picked a file and the spectral check
    # passed it, but nothing acoustic vouched for the recording, so it is not filed -- and with the bot
    # switched off there is no lossy copy to fall back on either.
    assert attempt_of(store, rid).outcome == "fingerprint_unavailable"
    assert r.state == RequestState.ERROR and r.track_id is None
    assert ("could not be checked acoustically; the Deezer bot is switched off, so there is no lossy copy to fall "
            "back on") in r.error_message


async def test_with_the_bot_off_the_public_deezer_record_is_the_reference(lenv, monkeypatch):
    """Without Telegram a Spotify link or typed text has no bot record, but Deezer's public catalogue still
    has the track: its preview is the reference, and the file is checked and filed as with the bot on."""
    settings, store, _, provider, fake_check, _ = lenv
    seen, check = _capture_reference(fake_check)
    monkeypatch.setattr(acoustic_mod, "fingerprint_check", check)
    looked_up = []

    async def lookup(cand, http):
        looked_up.append((cand.source, cand.isrc))
        return 1754956977, "deezer:1754956977 by search"

    monkeypatch.setattr(acoustic_mod, "find_deezer_record", lookup)
    w = make(lenv, settings=settings.model_copy(update={"source_enabled": False}))

    rid = store.add_request(TEXT_AT, RequestKind.TEXT)
    r = await w.process(rid)

    assert looked_up == [(worker_mod.QUERY_SOURCE, None)]   # the request's own words: no catalogue record
    assert seen == ["deezer:1754956977"]
    assert attempt_of(store, rid).outcome == "filed"
    assert r.state == RequestState.DONE and r.track_id is not None and provider.downloaded == ["a"]


async def test_a_file_that_could_not_be_fingerprinted_is_not_filed(lenv, monkeypatch):
    settings, store, _, _, fake_check, _ = lenv
    _, check = _capture_reference(fake_check)
    monkeypatch.setattr(acoustic_mod, "fingerprint_check", check)
    w = make(lenv, settings=settings.model_copy(update={"source_enabled": False}))

    rid = store.add_request(TEXT_AT, RequestKind.TEXT)
    r = await w.process(rid)

    # The spectral check ran and the Beatport rules picked the file, but nothing proved the audio is this
    # recording. Since issue #68 that is not enough to file it: the attempt ends rather than flagging a
    # track that reached DONE without ever being fingerprinted.
    assert attempt_of(store, rid).outcome == "fingerprint_unavailable"
    assert r.track_id is None
    assert r.flag_reason is None


async def test_a_silent_source_retries_soon_rather_than_searching_soulseek(lenv):
    """With no catalogue match to go on, a bot that times out is asked again shortly: it may be back in a
    minute with a lossy copy the request-words path does not have. (A Beatport match used to send this pass
    to Soulseek instead.)"""
    _, store, _, provider, _, _ = lenv
    source = FakeSource(error=SourceTimeout("source bot did not answer the search"))
    w = make(lenv, source=source)

    r = await w.process(store.add_request(TEXT_AT, RequestKind.TEXT))

    assert provider.downloaded == [] and provider.searches == []
    assert r.state == RequestState.QUEUED and r.retry_after is not None and r.attempts == 0
    assert "source error" in r.flag_reason


async def test_the_stand_in_candidate_is_never_handed_to_the_source_to_fetch(lenv):
    settings, store, _, _, _, _ = lenv
    # The providers find nothing, so the old code would fall through to `source.fetch`. There is no Deezer
    # candidate to fetch -- the stand-in's source_ref is the request's own words.
    source = FakeSource(error=SourceNotFound("no results"))
    w = make(lenv, provider=FakeProvider(settings.slskd_downloads, []), source=source)

    r = await w.process(store.add_request(TEXT_AT, RequestKind.TEXT))

    assert source.fetched == []
    # The row waits rather than burning the 30 s ladder on a question nothing could have answered yet:
    # who is online changes over a quarter of an hour, so that is how long it waits before asking again.
    assert r.state == RequestState.QUEUED and r.attempts == 1 and r.retry_after is not None
    assert "Soulseek found no copies of this track" in r.flag_reason and "Deezer offered nothing" in r.flag_reason


async def test_without_a_beatport_match_a_silent_source_still_fails_the_request(lenv):
    _, store, _, _, _, _ = lenv
    # Nothing identified the track, so there is no reference to search Soulseek with and no stand-in to
    # build. This is the one case that must keep failing rather than guessing.
    source = FakeSource(error=SourceTimeout("source bot did not answer the search"))
    w = make(lenv, source=source)

    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))

    # unchanged from before the fallback existed: the source's own error, retried with backoff
    assert r.state == RequestState.QUEUED
    assert r.flag_reason.startswith("source error: source bot did not answer the search; Telegram trouble")


async def test_a_track_neither_side_can_identify_fails_once_instead_of_backing_off(lenv):
    _, store, _, _, _, _ = lenv
    # A DJ set, or text with no artist and title in it, with the bot switched off: nothing identified it,
    # and nothing about that changes on the next pass. It must land terminally rather than burn the
    # backoff schedule re-asking two sources that already answered.
    source = FakeSource([good_cand()])
    w = make(lenv, source=source, settings=lenv[0].model_copy(update={"source_enabled": False}))

    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))

    assert r.state == RequestState.NOT_FOUND
    assert r.retry_after is None                      # terminal: no backoff was scheduled
    assert "switched off" in r.error_message and "Beatport" not in r.error_message
    # Since issue #69 the message also says why there was no second chance: nothing parsed out of the raw
    # text, so there were no words to ask Soulseek with either.
    assert "nothing to search for" in r.error_message
    assert source.searches == 0


async def test_try_again_searches_soulseek_once_more_after_a_definitive_miss(lenv, monkeypatch):
    _, store, _, _, fake_check, _ = lenv
    _, check = _capture_reference(fake_check)
    monkeypatch.setattr(acoustic_mod, "fingerprint_check", check)
    source = FakeSource(error=SourceNotFound("no results"))
    empty = FakeProvider(lenv[0].slskd_downloads, [])
    w = make(lenv, provider=empty, source=source)
    rid = store.add_request(TEXT_AT, RequestKind.TEXT)

    for _ in range(3):                       # exhaust the backoff: no peer has it, no source to fall back to
        await w.process(rid)
    parked = store.get_request(rid)
    # Since Task 15 the quick ladder hands over to the 6 h wait for Soulseek rather than parking outright.
    # The button is still what an owner who does not want to wait six hours presses, which is what this
    # covers: it must search the provider again the moment it is pressed.
    assert parked.state == RequestState.QUEUED and parked.retry_after is not None
    assert attempt_of(store, rid).outcome == "no_pick"

    # The owner presses "Try again", which is what `_lossless_miss_line` told them to do. A peer has it now.
    stocked = FakeProvider(lenv[0].slskd_downloads, [lf("a")], audio={"a": _flac(lenv[0].data_dir / "again.flac")})
    w.providers = [stocked]
    await w.retry(rid)
    await w.process(rid)

    assert stocked.searches, "Try again must search the provider again, not skip straight past it"
    # It downloads the copy too. It cannot file it -- this request has no Deezer id and no video, so since
    # issue #68 there is nothing to check the audio against -- but the search is what this covers.
    assert stocked.downloaded == ["a"]
    assert attempt_of(store, rid).outcome == "fingerprint_unavailable"


# ---- a peer's queue is a wait, not a refusal -------------------------------------------------------------
# Three tracks of the owner's test playlist died on this. Every peer holding the FLAC was queue-deep
# (127, 360, 1866 people), slskd parked each transfer in "Queued, Remotely", and the 60 s first-byte cap
# killed all four picks. The attempt closed as a terminal outcome, so the two remaining request attempts
# searched nothing and the row settled on "Soulseek has already looked and found nothing" -- untrue: it
# had found five perfect copies of exactly the right recording.


def _queued(msg="still in the peer's queue after 300 s"):
    return LosslessError(msg, "queued")


async def test_a_peers_queue_leaves_the_request_free_to_try_again(lenv):
    settings, store, _, _, _, _ = lenv
    provider = FakeProvider(settings.slskd_downloads, [lf("a")], download_error=_queued())
    w = make(lenv, provider=provider, source=FakeSource(error=SourceNotFound("no results")))

    rid = store.add_request(TEXT_AT, RequestKind.TEXT)
    r = await w.process(rid)

    assert attempt_of(store, rid).outcome == "queued"
    assert r.state == RequestState.QUEUED and r.retry_after is not None
    assert w._lossless_allowed(store.get_request(rid)) is True     # the next pass searches again


async def test_the_wait_is_reported_as_a_wait_not_as_nothing_found(lenv):
    settings, store, notifier, _, _, _ = lenv
    provider = FakeProvider(settings.slskd_downloads, [lf("a")], download_error=_queued())
    w = make(lenv, provider=provider, source=FakeSource(error=SourceNotFound("no results")))

    rid = store.add_request(TEXT_AT, RequestKind.TEXT)
    r = await w.process(rid)

    assert "found nothing" not in r.flag_reason
    assert "queue" in r.flag_reason and "found nothing" not in notifier.sent[-1][0]


async def test_an_empty_search_with_no_source_waits_on_the_long_backoff_and_then_gives_up(lenv):
    """It used to end on the first pass, on the theory that nothing about an empty search could change.
    It can -- but only on Soulseek's timescale, so the wait is a quarter of an hour rather than the 30 s
    ladder. Since Task 15 the ladder hands over to the 6 h wait instead of parking at MAX_ATTEMPTS, and
    LONG_RETRY_TIMES is what ends it rather than asking forever."""
    settings, store, _, _, _, _ = lenv
    empty = FakeProvider(settings.slskd_downloads, [])
    w = make(lenv, provider=empty, settings=settings.model_copy(update={"source_enabled": False}))

    rid = store.add_request(TEXT_AT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.QUEUED and r.attempts == 1 and r.retry_after is not None
    assert "switched off" in r.flag_reason and "Soulseek found no copies of this track" in r.flag_reason

    for _ in range(MAX_ATTEMPTS - 1):
        store.update_request(rid, retry_after=None)
        r = await w.process(rid)
    assert r.state == RequestState.QUEUED and r.attempts == MAX_ATTEMPTS
    assert r.flag_reason.startswith("waiting for Soulseek")
    assert len(empty.searches) == MAX_ATTEMPTS      # every pass asked a question that could have changed

    for _ in range(worker_mod.LONG_RETRY_TIMES):    # and the long wait is bounded too
        store.update_request(rid, retry_after=None)
        r = await w.process(rid)
    assert r.state == RequestState.ERROR and r.retry_after is None
    assert "looked 12 times over 72 h" in r.error_message
    assert len(empty.searches) == MAX_ATTEMPTS + worker_mod.LONG_RETRY_TIMES


async def test_a_first_byte_timeout_says_the_peers_never_started_sending(lenv):
    settings, store, _, _, _, _ = lenv
    provider = FakeProvider(settings.slskd_downloads, [lf("a")],
                            download_error=LosslessError("no bytes within 60 s", "first_byte_timeout"))
    w = make(lenv, provider=provider, settings=settings.model_copy(update={"source_enabled": False}))

    rid = store.add_request(TEXT_AT, RequestKind.TEXT)
    r = await w.process(rid)

    assert attempt_of(store, rid).outcome == "first_byte_timeout"
    # A peer that never starts sending is a fact about that peer, not about the track, so since Task 15 the
    # request waits for the people online to change instead of parking. The words are what this covers.
    assert r.state == RequestState.QUEUED and r.error_message is None
    assert "never started sending" in r.flag_reason and "found nothing" not in r.flag_reason


async def test_a_transfer_that_stopped_moves_to_the_next_survivor_instead_of_ending_the_request(lenv, detector,
                                                                                               tmp_path: Path):
    """This reverses what `test_transfer_timeout_stops_at_that_peer` used to assert. Its reasoning was that
    a slow transfer "says something about the link rather than the peer, so the next one is no more likely",
    and the measurement on 2026-09-10 says otherwise: "Dog Days Bliss" was cut off at 90 % of a 67 MB FLAC
    from a peer sending 102 kB/s while six survivors sat untried -- four of them on a free slot with nobody
    queued -- and 316 s of the attempt's budget was still unspent. Upload rate is a fact about the peer."""
    _, store, _, provider, _, _ = lenv
    provider.files = [lf("a"), lf("b")]
    provider.audio["b"] = detector.refuse(_flac(tmp_path / "lossy.flac", seed=3))
    original = provider.download

    async def stalls(file, **kw):
        if file.username == "a":
            provider.downloaded.append(file.username)
            raise LosslessError("stopped sending after 60000000 of 67000000 bytes", "transfer_timeout")
        return await original(file, **kw)

    provider.download = stalls
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await w.process(rid)
    assert provider.downloaded == ["a", "b"]
    assert attempt_of(store, rid).outcome == "verify_failed"     # "b" was asked, and answered on its own terms


async def test_an_empty_search_is_asked_again_later_because_soulseek_is_not_a_fixed_library(lenv):
    """Measured on 2026-09-10: the same query for "Space Dwarfs" returned no survivor at 11:40 and two
    (one on a free slot) at 14:51. Soulseek's population turns over hourly, so one empty search is a fact
    about who happened to be online, not about the track. The backoff is long because that is the timescale
    on which the answer can change; MAX_ATTEMPTS still bounds it."""
    settings, store, _, _, _, _ = lenv
    empty = FakeProvider(settings.slskd_downloads, [])
    w = make(lenv, provider=empty, source=FakeSource(error=SourceNotFound("no results")))

    rid = store.add_request(TEXT_AT, RequestKind.TEXT)
    r = await w.process(rid)

    assert attempt_of(store, rid).outcome == "no_pick"
    assert r.state == RequestState.QUEUED and r.retry_after is not None
    assert w._lossless_allowed(store.get_request(rid)) is True     # and the next pass really does search

    stocked = FakeProvider(settings.slskd_downloads, [lf("a")], audio={"a": _flac(settings.data_dir / "later.flac")})
    w.providers = [stocked]
    r = await w.process(rid)
    # The later pass really does search again and really does take the copy. It cannot file it: this
    # request has no Deezer id and no video, so since issue #68 there is no reference to check it against.
    assert stocked.searches and stocked.downloaded == ["a"]
    assert attempt_of(store, rid).outcome == "fingerprint_unavailable"


async def test_a_lossy_filing_after_an_empty_search_does_not_promise_a_retry_that_never_comes(lenv):
    """The other half of the same change. A request that fell back to the Deezer copy is DONE, and nothing
    reprocesses a DONE request -- so the line under it must point at the button, not claim the worker will
    come back. "Searching again is allowed" and "this request will come back on its own" are two different
    questions, and they stopped having the same answer when no_pick became retryable."""
    settings, store, notifier, _, _, _ = lenv
    w = make(lenv, provider=FakeProvider(settings.slskd_downloads, []))

    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))

    assert r.state == RequestState.DONE and store.get_track(r.track_id).source == "deezer_bot"
    assert "Find lossless" in notifier.sent[-1][0] and "try again on its own" not in notifier.sent[-1][0]


async def test_the_video_is_the_reference_and_is_kept_beside_the_request(lenv, monkeypatch):
    """Issue #67. A YouTube request carries the audio the owner actually pointed at, so nothing needs a
    Deezer id to prove identity: the video's own fingerprints are fetched once and stored beside the
    request, and the attempt's evidence names them."""
    _, store, _, _, _, _ = lenv
    calls = []

    async def fake_youtube(url, tmp_dir, *, duration_s=None):
        calls.append(url)
        return AcousticReference("youtube", "abc", [[9, 9, 9]], [9, 9, 9, 9], 10.0, 30.0)

    monkeypatch.setattr(acoustic_mod, "youtube_reference", fake_youtube)
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.YT_TRACK, source_url="https://www.youtube.com/watch?v=abc")
    r = await w.process(rid)
    assert r.state == RequestState.DONE and calls == ["https://www.youtube.com/watch?v=abc"]
    assert store.get_reference(rid)["ref"] == "abc"
    ev = {e.kind: e.value for e in store.list_evidence(r.track_id)}
    assert ev["recording_match"]["reference"] == "youtube:abc"


async def test_a_reference_that_cannot_be_fetched_skips_the_check_instead_of_crashing(lenv, monkeypatch):
    """`fingerprint.check` used to fetch the preview itself and swallowed every way that could go wrong --
    fpcalc handing back unparseable JSON (ValueError), a dead disk (OSError) -- into a "skipped" result.
    The fetch has moved up into the worker, so the tolerance has to move with it: `upgrade()` turns a
    ValueError into a 409 at the API, and `process()` would fail a request that used to file."""
    _, store, _, _, _, _ = lenv

    async def boom(deezer_id, http, tmp_dir):
        raise ValueError("fpcalc printed nonsense")

    monkeypatch.setattr(acoustic_mod, "deezer_reference", boom)
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)

    # Still no crash: the ValueError is caught where the reference is fetched, and the request carries on
    # to the lossless attempt. Since issue #68 that attempt ends rather than filing a file no reference
    # could be fetched for, and since issue #68 the lossy copy cannot be vouched for either -- so the
    # request ends with the reason on it rather than filing on the spectral check alone.
    assert attempt_of(store, rid).outcome == "fingerprint_unavailable"
    assert store.get_reference(rid) is None                   # nothing half-written to reuse
    assert r.state == RequestState.ERROR and r.track_id is None
    assert "fpcalc printed nonsense" in r.error_message
    # The reason moved with the outcome, so it is on the attempt the owner can open too.
    fp = attempt_of(store, rid).fingerprint
    assert fp["status"] == "skipped" and "fpcalc printed nonsense" in fp["reason"]


async def test_no_record_anywhere_still_searches_soulseek_on_the_request(lenv, monkeypatch):
    """Issue #69: 'no Beatport record' means unverified, not unavailable. The parsed words and the video's
    length go to Soulseek and the fingerprint decides; tags come from the request."""
    _, store, _, provider, _, _ = lenv

    async def fake_youtube(url, tmp_dir, *, duration_s=None):
        return AcousticReference("youtube", "abc", [[1, 2, 3]], [1, 2, 3, 4], 0.0, 30.0)

    # The request's own audio is the whole safety argument on this path: without a record there is no
    # Deezer preview to fall back on, so a request whose video cannot be fetched has nothing to check the
    # download against and ends `fingerprint_unavailable` (the test below its sibling covers that).
    monkeypatch.setattr(acoustic_mod, "youtube_reference", fake_youtube)
    w = make(lenv, source=FakeSource(error=SourceNotFound("no results")))
    rid = store.add_request("Astral Projection - Into the Void", RequestKind.YT_TRACK,
                            source_url="https://www.youtube.com/watch?v=abc",
                            query=Query(raw="", artist="Astral Projection", title="Into the Void", duration_s=3))
    r = await w.process(rid)
    assert r.state == RequestState.DONE and provider.searches == ["Astral Projection Into the Void"]
    t = store.get_track(r.track_id)
    assert (t.artist, t.title, t.mix_name) == ("Astral Projection", "Into the Void", "Original Mix") and t.catalog_track_id < 0
    assert attempt_of(store, rid).report["reference"]["from_query"] is True


async def test_no_record_anywhere_and_no_lossless_copy_has_no_lossy_fallback(lenv):
    _, store, _, provider, _, _ = lenv
    provider.files = []
    w = make(lenv, source=FakeSource(error=SourceNotFound("no results")))
    rid = store.add_request("A - B", RequestKind.YT_TRACK, query=Query(raw="", artist="A", title="B", duration_s=3))
    # `no_pick` is a retryable outcome (the people online turn over), so the quick ladder runs first; the
    # request parks once it is spent. What matters on every pass is that Deezer is never asked for a lossy
    # copy of a track no record was chosen for.
    for _ in range(MAX_ATTEMPTS):
        r = await w.process(rid)
    # Since Task 15 the spent ladder hands over to the 6 h wait rather than parking; either way Deezer was
    # never asked, which is what this covers.
    assert r.state == RequestState.QUEUED and "Soulseek found no copies of this track" in r.flag_reason
    assert r.flag_reason.startswith("waiting for Soulseek")
    assert attempt_of(store, rid).outcome == "no_pick"
    assert w.source.fetched == []


async def test_a_bare_artist_request_ends_not_found_with_a_reason(lenv):
    _, store, _, provider, _, _ = lenv
    w = make(lenv, source=FakeSource(error=SourceNotFound("no results")))
    rid = store.add_request("Oforia", RequestKind.YT_TRACK, query=Query(raw="Oforia", artist="Oforia"))
    r = await w.process(rid)
    assert r.state == RequestState.NOT_FOUND and "no artist and title" in r.error_message and provider.searches == []


async def test_no_matching_preview_sends_the_request_words_to_soulseek(lenv, monkeypatch):
    """Task 10 ended this in NOT_FOUND; with the gate open the words go to Soulseek and the video decides."""
    _, store, _, provider, _, _ = lenv

    async def fake_youtube(url, tmp_dir, *, duration_s=None):
        return AcousticReference("youtube", "abc", [[1, 2, 3]], [1, 2, 3, 4], 0.0, 30.0)

    async def fake_identify(reference, cands, http, tmp_dir, *, minimum, limit=5):
        return Identification(None, None, [(c.deezer_id, 0.3) for c in cands],
                              "none of 1 Deezer previews is the video's recording")

    monkeypatch.setattr(acoustic_mod, "youtube_reference", fake_youtube)
    monkeypatch.setattr(pipeline_mod, "identify_record", fake_identify)
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.YT_TRACK, source_url="https://www.youtube.com/watch?v=abc",
                            query=Query(raw="", artist="Astral Projection", title="Into the Void", duration_s=3))
    r = await w.process(rid)
    assert r.state == RequestState.DONE and provider.searches == ["Astral Projection Into the Void"]
    assert store.get_track(r.track_id).catalog_track_id < 0


async def test_a_retry_on_the_no_record_path_replaces_its_candidate_list(lenv, monkeypatch):
    """The candidate list is the current search's answer, not a log. Before issue #69 the branch that
    writes it was terminal, so it ran once; now the request comes back round the ladder and an append
    would leave one set of rows per pass on the Choose list."""
    _, store, _, _, _, _ = lenv

    async def fake_youtube(url, tmp_dir, *, duration_s=None):
        return AcousticReference("youtube", "abc", [[1, 2, 3]], [1, 2, 3, 4], 0.0, 30.0)

    async def fake_identify(reference, cands, http, tmp_dir, *, minimum, limit=5):
        return Identification(None, None, [], "none of 1 Deezer previews is the video's recording")

    monkeypatch.setattr(acoustic_mod, "youtube_reference", fake_youtube)
    monkeypatch.setattr(pipeline_mod, "identify_record", fake_identify)
    w = make(lenv, provider=FakeProvider(lenv[0].slskd_downloads, []))
    rid = store.add_request(TEXT, RequestKind.YT_TRACK, source_url="https://www.youtube.com/watch?v=abc",
                            query=Query(raw="", artist="Astral Projection", title="Into the Void", duration_s=3))
    for _ in range(MAX_ATTEMPTS):                    # no_pick is retryable, so the whole ladder runs
        r = await w.process(rid)
    assert r.state == RequestState.QUEUED and w.source.searches == MAX_ATTEMPTS
    assert len(store.get_candidates(rid)) == 1       # one search's worth, not one per pass


# ---- one request, several spellings (issue #69) -----------------------------------------------------------


async def test_no_second_search_when_the_words_are_the_same(lenv):
    _, store, _, provider, _, _ = lenv
    provider.files = []
    w = make(lenv, source=FakeSource(error=SourceNotFound("no")))
    rid = store.add_request("Astral Projection - Into the Void", RequestKind.YT_TRACK,
                            query=Query(raw="", artist="Astral Projection", title="Into the Void", duration_s=3))
    await w.process(rid)
    assert provider.searches == ["Astral Projection Into the Void"]


async def test_a_chosen_record_keeps_its_tags_whichever_spelling_found_the_file(lenv, tmp_path: Path):
    """With a record the tags are the record's, even when the request's own words found the file."""
    settings, store, _, _, _, _ = lenv
    right = _flac(tmp_path / "right.flac")
    provider = FakeProvider(settings.slskd_downloads, audio={"r": right},
                            files_for=lambda text: [] if text.startswith("Astral") else [lf("r", path="x\\AP - Into the Void.flac")])
    w = make(lenv, provider=provider)
    rid = store.add_request("AP - Into the Void", RequestKind.YT_TRACK,
                            query=Query(raw="", artist="AP", title="Into the Void", duration_s=3))
    r = await w.process(rid)
    assert r.state == RequestState.DONE and provider.searches == ["Astral Projection Into the Void", "AP Into the Void"]
    assert store.get_track(r.track_id).artist == "Astral Projection"          # good_cand()'s record, not the request's words


# ---- the long wait for Soulseek (issue #74) ---------------------------------------------------------------


async def test_a_transient_soulseek_miss_waits_and_looks_again(lenv):
    """After the quick ladder, a miss that can change as people come online waits LONG_RETRY_EVERY_S in
    `queued` and really searches again, LONG_RETRY_TIMES times, before it parks."""
    _, store, notifier, provider, _, _ = lenv
    provider.files = []                                                   # no_pick on every pass
    w = make(lenv, source=FakeSource(error=SourceNotFound("no")))
    rid = store.add_request("A - B", RequestKind.YT_TRACK,
                            query=Query(raw="", artist="A", title="B", duration_s=3))
    store.update_request(rid, attempts=worker_mod.MAX_ATTEMPTS - 1)       # the quick ladder is spent
    r = await w.process(rid)
    assert r.state == RequestState.QUEUED and r.lossless_retry == 1 and r.attempts == worker_mod.MAX_ATTEMPTS
    assert r.flag_reason.startswith("waiting for Soulseek: Soulseek found no copies of this track")
    wait = datetime.fromisoformat(r.retry_after) - datetime.now(UTC)
    assert timedelta(hours=5, minutes=59) < wait <= timedelta(hours=6)
    assert notifier.sent[-1][0].startswith("Waiting for Soulseek")
    store.update_request(rid, retry_after=None)                           # 6 h later
    r = await w.process(rid)
    assert len(provider.searches) == 2 and r.state == RequestState.QUEUED
    assert r.attempts == worker_mod.MAX_ATTEMPTS + 1 and r.lossless_retry == 1
    # Said once, when the ladder handed over: the row carries the countdown and the reason meanwhile.
    assert sum(m[0].startswith("Waiting for Soulseek") for m in notifier.sent) == 1


async def test_a_search_with_results_but_no_match_still_says_nothing_matched(lenv):
    """The other half of `no_pick`: copies came back, and none was close enough. "Found no copies" would be
    untrue here -- the owner can go and look at them in the attempt's report."""
    _, store, _, provider, _, _ = lenv
    provider.files = [lf("a", extension="mp3"), lf("b", extension="mp3")]   # on offer, but nothing lossless
    w = make(lenv, source=FakeSource(error=SourceNotFound("no")))
    rid = store.add_request("A - B", RequestKind.YT_TRACK,
                            query=Query(raw="", artist="A", title="B", duration_s=3))
    r = await w.process(rid)
    assert attempt_of(store, rid).outcome == "no_pick" and attempt_of(store, rid).report["seen"] == 2
    assert "nothing on Soulseek matched this track closely enough" in r.flag_reason
    assert "found no copies" not in r.flag_reason


async def test_an_empty_later_spelling_does_not_hide_the_copies_an_earlier_one_found(lenv):
    """Beatport's spelling finds copies that do not match; the request's own words then find nothing. The
    pass did see copies, so it is "nothing matched", not "found no copies"."""
    settings, store, notifier, _, _, _ = lenv
    provider = FakeProvider(settings.slskd_downloads,
                            files_for=lambda text: [lf("a", extension="mp3")] if text.startswith("Astral") else [])
    w = make(lenv, provider=provider)
    rid = store.add_request("AP - Into the Void", RequestKind.YT_TRACK,
                            query=Query(raw="", artist="AP", title="Into the Void", duration_s=3))
    r = await w.process(rid)
    assert provider.searches == ["Astral Projection Into the Void", "AP Into the Void"]
    assert [a.report["seen"] for a in store.attempts_for_request(rid)] == [1, 0]
    assert r.state == RequestState.DONE                                   # on Deezer's copy
    assert "No lossless copy this time — nothing on Soulseek matched this track closely enough." in notifier.sent[-1][0]


async def test_a_lossy_fallback_after_an_empty_search_says_no_copies_were_found(lenv):
    _, store, notifier, provider, _, _ = lenv
    provider.files = []
    w = make(lenv)
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert r.state == RequestState.DONE
    assert "No lossless copy this time — Soulseek found no copies of this track." in notifier.sent[-1][0]


async def test_the_long_wait_gives_up_after_its_budget(lenv):
    _, store, notifier, provider, _, _ = lenv
    provider.files = []
    w = make(lenv, source=FakeSource(error=SourceNotFound("no")))
    rid = store.add_request("A - B", RequestKind.YT_TRACK,
                            query=Query(raw="", artist="A", title="B", duration_s=3))
    store.update_request(rid, attempts=worker_mod.MAX_ATTEMPTS + worker_mod.LONG_RETRY_TIMES - 1,
                         lossless_retry=1)
    r = await w.process(rid)
    assert r.state == RequestState.ERROR and "looked 12 times over 72 h" in r.error_message
    assert "Press Try again" in r.error_message and "in the app" not in r.error_message and notifier.sent[-1][0].startswith("Gave up")


@pytest.mark.parametrize("outcomes,expected", [
    (["no_pick"], "no_pick"),
    (["fingerprint_failed"], "fingerprint_failed"),
    (["fingerprint_failed", "no_pick"], "fingerprint_failed"),
    (["no_pick", "fingerprint_failed"], "fingerprint_failed"),
    (["fingerprint_failed", "queued"], "queued"),       # busy peers are a reason to come back soon
    (["no_pick", "no_pick", "unavailable"], "unavailable"),
    ([], None),
])
def test_a_pass_outcome_keeps_a_wrong_recording_over_a_later_nothing(outcomes, expected):
    assert lossless_attempt_mod.pass_outcome(outcomes) == expected


async def test_a_pass_cut_short_is_read_from_its_own_rows_not_the_pass_before(lenv):
    """The verdict is cleared as a pass starts. If the app closes mid-search, startup marks the open row
    `interrupted`, and that -- not the previous pass's verdict -- is what the next pass acts on."""
    _, store, _, _, _, _ = lenv
    w = make(lenv)
    rid = store.add_request("A - B", RequestKind.YT_TRACK, query=Query(raw="", artist="A", title="B"))
    store.add_attempt(rid, "soulseek", "A B")
    store.set_lossless_verdict(rid, "fingerprint_failed")
    assert w._lossless_outcome(rid)[1] == "fingerprint_failed"
    store.set_lossless_verdict(rid, None)                       # what a new pass does first
    store.mark_open_attempts_interrupted()
    assert w._lossless_outcome(rid)[1] == "interrupted"
    assert w._lossless_allowed(store.get_request(rid))


async def test_a_wrong_recording_everywhere_skips_the_quick_ladder(lenv, monkeypatch):
    """`fingerprint_failed` is a verdict the next minute would repeat: no 30 s retry, straight to the wait."""
    _, store, _, _, fake_check, _ = lenv
    fake_check.result = FingerprintResult("failed", 0.5, 1.0, "best score 0.50 below 0.79")

    async def fake_youtube(url, tmp_dir, *, duration_s=None):
        return AcousticReference("youtube", "abc", [[1, 2, 3]], [1, 2, 3, 4], 0.0, 30.0)

    monkeypatch.setattr(acoustic_mod, "youtube_reference", fake_youtube)   # else there is nothing to check
    w = make(lenv, source=FakeSource(error=SourceNotFound("no")))
    rid = store.add_request("A - B", RequestKind.YT_TRACK, source_url="https://www.youtube.com/watch?v=abc",
                            query=Query(raw="", artist="A", title="B", duration_s=3))
    r = await w.process(rid)
    assert attempt_of(store, rid).outcome == "fingerprint_failed"
    assert r.state == RequestState.QUEUED and r.attempts == worker_mod.MAX_ATTEMPTS
    assert r.flag_reason.startswith("waiting for Soulseek: the copies offered were a different recording")


async def test_a_permanent_miss_still_parks_at_once(lenv):
    """No reference to check against: waiting changes nothing, and the advice must not send the owner back
    round the same dead end."""
    _, store, _, _, _, _ = lenv        # no source_url and no Deezer id: nothing to fingerprint against
    w = make(lenv, source=FakeSource(error=SourceNotFound("no")))
    rid = store.add_request("A - B", RequestKind.YT_TRACK,
                            query=Query(raw="", artist="A", title="B", duration_s=3))
    r = await w.process(rid)
    assert r.state == RequestState.ERROR and attempt_of(store, rid).outcome == "fingerprint_unavailable"
    assert r.error_message.endswith(". Try again once it can be checked")


async def test_a_video_blip_on_the_no_record_route_retries_instead_of_parking(lenv, monkeypatch):
    """Measured before the fix: a single 429 from yt-dlp on the catalogue-less route ended the request in
    `error` on its first pass -- attempts 1, no retry_after, outcome `fingerprint_unavailable`, advising
    "Try again once it can be checked" for something that would have been fine a minute later. That
    route is how a track Beatport has never heard of gets filed at all since issue #69, and on it the
    video's audio is the only reference there is: a stand-in candidate has no Deezer preview behind it."""
    _, store, notifier, provider, _, _ = lenv
    calls = []

    async def flaky_youtube(url, tmp_dir, *, duration_s=None):
        calls.append(url)
        raise YouTubeError("HTTP Error 429: Too Many Requests")

    monkeypatch.setattr(acoustic_mod, "youtube_reference", flaky_youtube)
    w = make(lenv, source=FakeSource(error=SourceNotFound("no")))
    rid = store.add_request("Astral Projection - Into the Void", RequestKind.YT_TRACK,
                            source_url="https://www.youtube.com/watch?v=abc",
                            query=Query(raw="", artist="Astral Projection", title="Into the Void", duration_s=3))
    r = await w.process(rid)
    assert r.state == RequestState.QUEUED and r.attempts == 1 and r.retry_after is not None
    assert r.flag_reason == "video audio unavailable, will retry"
    assert "Retrying in 30 s" in notifier.sent[-1][0] and "429" in notifier.sent[-1][0]
    # And it costs nothing on the network: the search and the download used to run first, only to be thrown
    # away for want of anything to check them against.
    assert provider.searches == [] and store.get_attempt_for_request(rid) is None

    store.update_request(rid, retry_after=None)
    r = await w.process(rid)
    assert r.state == RequestState.QUEUED and r.attempts == 2

    store.update_request(rid, retry_after=None)
    r = await w.process(rid)
    # The ladder is spent, so the pass goes on without the video and ends where it used to end at once. A
    # video that is really gone still cannot block the request for ever.
    assert r.state == RequestState.ERROR and attempt_of(store, rid).outcome == "fingerprint_unavailable"
    assert provider.searches and len(calls) == 3


# A transfer that keeps moving, but too slowly to be worth it while another copy is untried (2026-10-22: a
# 106 MB FLAC at 125 kB/s took 14 minutes). The fake plays each transfer out against the real TransferBudget;
# at 1 kB/s the 320 kB `lf()` file has 288 s to go when its 30 s grace runs out, past the 240 s limit, and
# below the 200 kB/s cap and half of the 2 MB/s the next `lf()` advertises.
SLOW, FAST = (1_000, 0.0), (100_000, 0.0)
OTHER_SONG = "Void\\03. Astral Projection - Mahadeva.flac"


async def _slow_case(lenv, files, rates, *, fails=None, on_too_slow=None, **update):
    """`fails` maps a peer to the error its transfer ends in; `on_too_slow` runs when one is given up."""
    settings, store, _, provider, _, _ = lenv
    provider.files, provider.rates = files, rates
    for f in files:
        provider.audio.setdefault(f.username, provider.audio["a"])
    plain = provider.download

    async def download(file, **kw):
        if file.username in (fails or {}):
            provider.downloaded.append(file.username)
            provider.slow_rules.append((file.username, kw.get("slow")))
            raise fails[file.username]
        try:
            return await plain(file, **kw)
        except TooSlow:
            if on_too_slow:
                on_too_slow()
            raise

    provider.download = download
    # Room in the ceiling for a 1 kB/s transfer to finish, so only the slow rule can end one early.
    w = make(lenv, settings=settings.model_copy(update={"lossless_transfer_s": 6000, **update}))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    a = attempt_of(store, rid)
    assert r.state == RequestState.DONE and store.get_track(r.track_id).source == "soulseek"
    assert not list(settings.tmp_dir.iterdir()) and not list(settings.slskd_downloads.rglob("*.flac"))
    filed_from = [e["detail"]["peer"] for e in a.timeline if e["event"] == "enqueue"][-1]
    return a, provider, filed_from


def _events(a, name: str) -> list[dict]:
    return [e["detail"] for e in a.timeline if e["event"] == name]


async def test_a_slow_transfer_is_given_up_for_the_next_copy(lenv):
    a, provider, filed_from = await _slow_case(lenv, [lf("slow"), lf("fast", queue_length=1)],
                                               {"slow": SLOW, "fast": FAST})
    assert a.outcome == "filed" and filed_from == "fast"
    assert provider.downloaded == ["slow", "fast"]
    [slow] = _events(a, "too_slow")
    assert (slow["pick"], slow["peer"], slow["pct"], slow["speed_kbps"]) == (1, "slow", 10, 1)
    assert slow["left_s"] == 288 and "240 s" in slow["error"]
    assert "transfer_failed" not in {e["event"] for e in a.timeline}     # the peer sent; it was not refused
    # The second pick could only have been sent back to the first, which measured 1 kB/s.
    assert [(peer, rule and rule.max_rate_bps) for peer, rule in provider.slow_rules] == [
        ("slow", 200_000), ("fast", 1000)]


@pytest.mark.parametrize("files, update", [
    ([lf("slow")], {}),
    ([lf("slow"), lf("slow", queue_length=1)], {}),                    # its other copy comes down the same line
    ([lf("slow"), lf("fast", queue_length=1)], {"lossless_max_picks": 1}),
    ([lf("slow"), lf("fast", queue_length=1, upload_speed_bps=1_500)], {}),   # not twice as fast, by its word
    ([lf("slow"), lf("fast", queue_length=1, upload_speed_bps=0)], {}),       # no word: unknown is no reason
    ([lf("slow"), lf("fast", has_free_slot=False)], {}),                      # it would queue us
    ([lf("slow"), lf("fast", path=OTHER_SONG)], {}),                   # a copy the rankers trust less
], ids=["only-copy", "same-peer", "no-picks-left", "next-not-faster", "next-speed-unknown", "next-no-slot",
        "next-other-song"])
async def test_a_slow_transfer_with_nowhere_better_to_go_runs_to_the_end(lenv, files, update):
    a, provider, filed_from = await _slow_case(lenv, files, {"slow": SLOW, "fast": FAST}, **update)
    assert a.outcome == "filed" and filed_from == "slow" and provider.downloaded == ["slow"]
    assert not _events(a, "too_slow") and not _events(a, "slow_fallback")


async def test_a_slow_transfer_that_is_nearly_done_is_finished(lenv):
    """Three quarters in, the next peer's queue and first byte cost more than the rest of this one."""
    a, provider, filed_from = await _slow_case(lenv, [lf("slow"), lf("fast", queue_length=1)],
                                               {"slow": (100, 0.8), "fast": FAST})
    assert a.outcome == "filed" and filed_from == "slow" and provider.downloaded == ["slow"]
    assert provider.slow_rules[0][1] is not None                        # it could have; it was too far in


async def test_a_fast_transfer_is_never_judged_slow(lenv):
    a, provider, filed_from = await _slow_case(lenv, [lf("fast"), lf("slow", queue_length=1)],
                                               {"slow": SLOW, "fast": FAST})
    assert a.outcome == "filed" and filed_from == "fast" and provider.downloaded == ["fast"]


async def test_an_attempt_gives_up_one_slow_copy_and_keeps_the_second(lenv):
    """Two slow peers in a row say as much about this end of the line as about them."""
    files = [lf(f"slow{i}", queue_length=i) for i in range(2)] + [lf("fast", queue_length=2)]
    a, provider, filed_from = await _slow_case(lenv, files, {"slow0": SLOW, "slow1": SLOW, "fast": FAST})
    assert a.outcome == "filed" and filed_from == "slow1" and provider.downloaded == ["slow0", "slow1"]
    assert [e["peer"] for e in _events(a, "too_slow")] == ["slow0"]


@pytest.mark.parametrize("error", [LosslessError("no bytes within 60 s", "first_byte_timeout"), _queued()],
                         ids=["never-sends", "queued"])
async def test_a_switch_that_leads_nowhere_goes_back_to_the_slow_copy(lenv, error):
    """The review's repro: on main the slow peer's lossless copy is filed. Given up for a peer that then
    never sends, it was lost for good -- the request went to the lossy copy, or waited six hours."""
    a, provider, filed_from = await _slow_case(lenv, [lf("slow"), lf("dud", queue_length=1)], {"slow": SLOW},
                                               fails={"dud": error})
    assert a.outcome == "filed" and filed_from == "slow"
    assert provider.downloaded == ["slow", "dud", "slow"]
    assert _events(a, "slow_fallback") == [{"pick": 3, "peer": "slow", "file": lf().name}]
    assert provider.slow_rules[-1] == ("slow", None)                   # to the end this time


async def test_the_fallback_is_outside_the_pick_limit(lenv):
    a, provider, filed_from = await _slow_case(lenv, [lf("slow"), lf("dud", queue_length=1)], {"slow": SLOW},
                                               fails={"dud": _queued()}, lossless_max_picks=2)
    assert a.outcome == "filed" and filed_from == "slow" and provider.downloaded == ["slow", "dud", "slow"]


async def test_no_fallback_after_a_verdict_no_copy_can_change(lenv, detector, tmp_path: Path):
    """ffmpeg missing fails every copy alike, the slow one too: fetching it again would only fail again."""
    settings, store, _, provider, _, _ = lenv
    provider.audio["dud"] = detector.fail(_flac(tmp_path / "dud.flac", seed=5), ToolMissing("ffmpeg is not installed"))
    provider.files, provider.rates = [lf("slow"), lf("dud", queue_length=1)], {"slow": SLOW, "dud": FAST}
    provider.audio["slow"] = provider.audio["a"]
    w = make(lenv, settings=settings.model_copy(update={"lossless_transfer_s": 6000}))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await w.process(rid)
    a = attempt_of(store, rid)
    assert a.outcome == "verify_unavailable" and provider.downloaded == ["slow", "dud"]
    assert not _events(a, "slow_fallback")


async def test_the_pick_a_slow_copy_was_given_up_for_gets_its_turn_past_the_budget(lenv):
    """The switch promised the next pick a turn. Stopping at the budget gate right after it -- because the
    slow transfer ran late into the attempt -- would have left the slow copy for nothing."""
    clock = lenv[5]

    def late():
        clock.t += 10_000                    # far past any pick's budget (5 + 10 + 6000 s)

    a, provider, filed_from = await _slow_case(lenv, [lf("slow"), lf("fast", queue_length=1)],
                                               {"slow": SLOW, "fast": FAST}, on_too_slow=late)
    assert a.outcome == "filed" and filed_from == "fast" and provider.downloaded == ["slow", "fast"]
    assert not _events(a, "budget_exhausted")


async def test_a_slow_copy_is_still_the_fallback_when_the_budget_ends_the_attempt(lenv):
    """Past the promised pick the budget gate is back; the slow copy is what the attempt ends on."""
    clock = lenv[5]
    a, provider, filed_from = await _slow_case(
        lenv, [lf("slow"), lf("dud", queue_length=1), lf("late", queue_length=2)], {"slow": SLOW},
        fails={"dud": _queued()}, on_too_slow=lambda: setattr(clock, "t", clock.t + 10_000))
    assert a.outcome == "filed" and filed_from == "slow" and provider.downloaded == ["slow", "dud", "slow"]
    assert _events(a, "budget_exhausted") == [{"pick": 3}]


async def test_a_switch_to_a_peer_that_crawls_goes_back_to_the_copy_it_replaced(lenv):
    """The next peer's advertised speed is its word, and can be stale. At 300 B/s against the dropped copy's
    1 kB/s it would hold the attempt to its own ceiling -- the dropped copy, fetched again, is sooner."""
    a, provider, filed_from = await _slow_case(lenv, [lf("slow"), lf("crawl", queue_length=1)],
                                               {"slow": SLOW, "crawl": (300, 0.0)})
    assert a.outcome == "filed" and filed_from == "slow" and provider.downloaded == ["slow", "crawl", "slow"]
    assert [e["peer"] for e in _events(a, "too_slow")] == ["slow", "crawl"]
    assert _events(a, "slow_fallback") == [{"pick": 3, "peer": "slow", "file": lf().name}]
    back = provider.slow_rules[1][1]
    assert back.max_rate_bps == 1000 and back.finish_s == 320_000 / 1000 + 60   # fetching it again, in full


async def test_a_switched_to_peer_a_little_slower_but_sooner_done_is_kept(lenv):
    """900 B/s is below the dropped copy's 1 kB/s, but its 324 s to go beat fetching that copy again (380 s)."""
    a, provider, filed_from = await _slow_case(lenv, [lf("slow"), lf("crawl", queue_length=1)],
                                               {"slow": SLOW, "crawl": (900, 0.0)})
    assert a.outcome == "filed" and filed_from == "crawl" and provider.downloaded == ["slow", "crawl"]


async def test_a_conversion_that_fails_on_the_next_copy_goes_back_to_the_slow_one(lenv, monkeypatch, tmp_path):
    """The converter failing on one file says nothing about another file."""
    dud = _flac(tmp_path / "dud.flac", seed=5)
    convert = lossless_attempt_mod.to_format

    def to_format(src, fmt, bit_depth=None):
        if _digest(src) == _digest(dud):
            raise ConvertError("ffmpeg exited 1")
        return convert(src, fmt, bit_depth)

    monkeypatch.setattr(lossless_attempt_mod, "to_format", to_format)
    lenv[3].audio["dud"] = dud
    a, provider, filed_from = await _slow_case(lenv, [lf("slow"), lf("dud", queue_length=1)],
                                               {"slow": SLOW, "dud": FAST})
    assert a.outcome == "filed" and filed_from == "slow" and provider.downloaded == ["slow", "dud", "slow"]
    assert "convert_failed" in {e["event"] for e in a.timeline}


async def _no_fallback_case(lenv, fails=None):
    settings, store, _, provider, _, _ = lenv
    provider.files, provider.rates = [lf("slow"), lf("dud", queue_length=1)], {"slow": SLOW, "dud": FAST}
    provider.audio.setdefault("slow", provider.audio["a"])
    provider.audio.setdefault("dud", provider.audio["a"])
    if fails:
        plain = provider.download

        async def download(file, **kw):
            if file.username in fails:
                provider.downloaded.append(file.username)
                raise fails[file.username]
            return await plain(file, **kw)

        provider.download = download
    w = make(lenv, settings=settings.model_copy(update={"lossless_transfer_s": 6000}))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await w.process(rid)
    assert not list(settings.tmp_dir.iterdir()) and not list(settings.slskd_downloads.rglob("*.flac"))
    return store.attempts_for_request(rid), provider


async def test_no_fallback_to_a_slow_copy_of_a_recording_the_fingerprint_refused(lenv, monkeypatch, tmp_path):
    """The copy the slow one was given up for is the same file by name and length, and it was the wrong
    recording: the slow copy would be refused the same way (`same_recording`)."""
    dud = _flac(tmp_path / "dud.flac", seed=5)
    lenv[3].audio["dud"] = dud
    check = acoustic_mod.fingerprint_check

    async def wrong_for_dud(path, reference, *, minimum, missing=""):
        got = await check(path, reference, minimum=minimum, missing=missing)
        return replace(got, status="failed", score=0.3) if _digest(path) == _digest(dud) else got

    monkeypatch.setattr(acoustic_mod, "fingerprint_check", wrong_for_dud)
    attempts, provider = await _no_fallback_case(lenv)
    first = attempts[0]
    assert first.outcome == "fingerprint_failed" and provider.downloaded[:2] == ["slow", "dud"]
    assert not any(e["event"] == "slow_fallback" for a in attempts for e in a.timeline)


async def test_no_fallback_to_a_slow_copy_on_a_full_disk(lenv, monkeypatch):
    calls = []

    def free_bytes(path):                    # room for the two picks (two folders each), then none
        calls.append(path)
        return 10**12 if len(calls) <= 4 else 0

    monkeypatch.setattr(lossless_attempt_mod, "free_bytes", free_bytes)
    attempts, provider = await _no_fallback_case(lenv, fails={"dud": _queued()})
    [a] = attempts
    assert a.outcome == "transfer_failed" and provider.downloaded == ["slow", "dud"]
    assert [e["detail"]["pick"] for e in a.timeline if e["event"] == "disk_full"] == [3]
    assert not _events(a, "slow_fallback")


async def test_a_peer_that_left_us_queued_is_not_asked_again_in_the_same_attempt(lenv, tmp_path: Path):
    """2026-10-14: one peer shared a whole album and held every pick in its queue for 300 s. The next pick was
    the same peer's next file, so a request spent all its picks waiting on one queue while another peer had
    the song with a free slot. Its queue is a fact about the peer, not about the file."""
    settings, store, _, _, _, _ = lenv

    class OneBusyPeer(FakeProvider):
        async def download(self, file, **kw):
            if file.username == "busy":
                self.downloaded.append(file.username)
                raise _queued()
            return await super().download(file, **kw)

    provider = OneBusyPeer(settings.slskd_downloads, [lf("busy"), lf("busy", queue_length=1), lf("b", queue_length=2)],
                           audio={"b": _flac(tmp_path / "b.flac")})
    w = make(lenv, provider=provider)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await w.process(rid)
    assert provider.downloaded == ["busy", "b"]


# Telegram is optional: with the bot switched on and the account signed out, the bot is paused and
# Soulseek carries on. The worker used to stop outright, Soulseek downloads included.

def _public_deezer_record(monkeypatch):
    """Without the bot a request still has Deezer's public catalogue for its reference (see
    `test_with_the_bot_off_the_public_deezer_record_is_the_reference`); without one it would never file."""
    async def lookup(cand, http):
        return 1754956977, "deezer:1754956977 by search"

    monkeypatch.setattr(acoustic_mod, "find_deezer_record", lookup)


async def test_the_worker_files_from_soulseek_while_telegram_is_signed_out(lenv, monkeypatch):
    settings, store, _, provider, _, _ = lenv
    _public_deezer_record(monkeypatch)
    source = FakeSource([good_cand()])
    assert settings.source_enabled                       # the default: the bot is on
    w = make(lenv, source=source, status={"telegram_authorized": False})
    rid = store.add_request(TEXT_AT, RequestKind.TEXT)

    task = asyncio.create_task(w.run_forever(poll_s=0.01))
    deadline = asyncio.get_running_loop().time() + 10
    while store.get_request(rid).state != RequestState.DONE and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.02)
    assert not task.done()                               # still running, not stopped for want of Telegram
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    r = store.get_request(rid)
    assert r.state == RequestState.DONE and provider.downloaded == ["a"]
    assert store.get_track(r.track_id).source == "soulseek"
    assert (source.searches, source.fetched) == (0, [])  # the paused bot is never spoken to


async def test_a_soulseek_miss_says_the_bot_is_paused_not_switched_off(lenv):
    settings, store, notifier, _, _, _ = lenv
    empty = FakeProvider(settings.slskd_downloads, [])
    source = FakeSource([good_cand()])
    w = make(lenv, provider=empty, source=source, status={"telegram_authorized": False})

    rid = store.add_request(TEXT_AT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.QUEUED and r.attempts == 1
    assert worker_mod.BOT_PAUSED in r.flag_reason and "Soulseek found no copies of this track" in r.flag_reason
    assert "switched off" not in r.flag_reason
    assert (source.searches, source.fetched) == (0, [])  # no search, and no MP3 fallback either

    for _ in range(MAX_ATTEMPTS - 1):
        store.update_request(rid, retry_after=None)
        r = await w.process(rid)
    # The six-hour wait shows its reason for hours at a time; the paused bot has to be in it too.
    assert r.flag_reason.startswith("waiting for Soulseek") and worker_mod.BOT_PAUSED in r.flag_reason
    assert "paused because Telegram is signed out" in notifier.sent[-1][0]


async def test_a_copy_with_no_telegram_keys_says_telegram_isnt_set_up_and_is_still_given_back(lenv):
    """No keys, no account: the row says what the banner and Settings say ("isn't set up"), not "signed out".
    The re-queue matches both spellings, so setting Telegram up later still gives the row back."""
    settings, store, _, _, _, _ = lenv
    settings.telegram_api_id, settings.telegram_api_hash = None, None
    status = {"telegram_authorized": False}
    w = make(lenv, provider=FakeProvider(settings.slskd_downloads, []), source=FakeSource([good_cand()]),
             status=status)
    rid = store.add_request(TEXT_AT, RequestKind.TEXT)
    r = await w.process(rid)
    assert worker_mod.BOT_PAUSED_NOT_SET_UP in r.flag_reason and "signed out" not in r.flag_reason
    store.update_request(rid, state=RequestState.ERROR, error_message=r.flag_reason)

    await w._requeue_for_the_bot()
    status["telegram_authorized"] = True
    await w._requeue_for_the_bot()
    assert store.get_request(rid).state == RequestState.QUEUED


async def test_a_record_the_bot_offered_earlier_is_not_fetched_while_telegram_is_signed_out(lenv):
    """A record picked in review -- or kept when a fetch was cut short -- is a bot record, and the MP3
    fallback for it goes through the bot. With Telegram gone that fetch is skipped rather than attempted."""
    settings, store, _, _, _, _ = lenv
    empty = FakeProvider(settings.slskd_downloads, [])
    source = FakeSource([good_cand()])
    w = make(lenv, provider=empty, source=source, status={"telegram_authorized": False})
    rid = store.add_request(TEXT, RequestKind.TEXT)
    chosen = store.add_candidates(rid, [good_cand()])[0]
    store.update_request(rid, chosen_candidate_id=chosen.id)

    r = await w.process(rid)
    assert empty.searches                                # Soulseek was asked as usual
    assert source.fetched == []
    assert r.state == RequestState.QUEUED and worker_mod.BOT_PAUSED in r.flag_reason


async def test_telegram_coming_back_requeues_what_the_paused_bot_left_behind(lenv):
    _, store, _, _, _, _ = lenv
    status = {"telegram_authorized": False}
    w = make(lenv, status=status)
    paused = f"no way to fetch this track: the recording could not be checked acoustically, {worker_mod.BOT_PAUSED}"
    failed = store.add_request(TEXT, RequestKind.TEXT)
    store.update_request(failed, state=RequestState.ERROR, error_message=paused, attempts=3)
    not_found = store.add_request("q", RequestKind.TEXT)
    store.update_request(not_found, state=RequestState.NOT_FOUND, error_message=f"could not identify this track: "
                         f"{worker_mod.BOT_PAUSED} and no Beatport match; no artist and title could be read")
    waiting = store.add_request(TEXT, RequestKind.TEXT)
    later = (datetime.now(UTC) + timedelta(hours=6)).isoformat(timespec="seconds")
    # Six hours into the Soulseek wait: the quick ladder is long spent.
    store.update_request(waiting, retry_after=later, attempts=MAX_ATTEMPTS + 2, lossless_retry=1,
                         flag_reason=f"waiting for Soulseek: x; {worker_mod.BOT_PAUSED}; 10 more looks")
    unrelated = store.add_request(TEXT, RequestKind.TEXT)
    store.update_request(unrelated, state=RequestState.ERROR, error_message="boom")
    # A failure whose last backoff was the paused bot's, and which then failed for another reason: the
    # stale flag is not why it failed, so it is not given back.
    stale = store.add_request(TEXT, RequestKind.TEXT)
    store.update_request(stale, state=RequestState.ERROR, error_message="disk full",
                         flag_reason=f"no way to fetch this track: x, {worker_mod.BOT_PAUSED}")
    stopped = store.add_request(TEXT, RequestKind.TEXT)
    store.update_request(stopped, state=RequestState.CANCELLED, error_message=paused)

    await w._requeue_for_the_bot()                       # still signed out: nothing to give back
    assert store.get_request(failed).state == RequestState.ERROR

    status["telegram_authorized"] = True
    await w._requeue_for_the_bot()
    r = store.get_request(failed)
    # Through `retry`, the same as Try again: a fresh budget and another look at Soulseek.
    assert r.state == RequestState.QUEUED and r.attempts == 0 and r.lossless_retry and r.error_message is None
    assert store.get_request(not_found).state == RequestState.QUEUED
    w8 = store.get_request(waiting)
    # Due now, and with the budget back: otherwise the bot's first timeout would end it in `error`.
    assert (w8.retry_after, w8.attempts, w8.flag_reason) == (None, 0, None)
    assert store.get_request(unrelated).state == RequestState.ERROR      # failed for another reason
    assert store.get_request(stale).state == RequestState.ERROR
    assert store.get_request(stopped).state == RequestState.CANCELLED    # stopped on purpose stays stopped

    store.update_request(unrelated, error_message=paused)
    await w._requeue_for_the_bot()                       # only on the tick it comes back, not every tick
    assert store.get_request(unrelated).state == RequestState.ERROR


async def test_telegram_coming_back_mid_pass_sends_the_request_round_again(lenv):
    """The re-queue above runs on the tick Telegram returns. A pass already on Soulseek by then would
    otherwise fail with "the bot is paused" after the bot was back, and stay failed."""
    settings, store, _, _, _, _ = lenv
    status = {"telegram_authorized": False}

    def sign_in_meanwhile(text):
        status["telegram_authorized"] = True
        return []

    empty = FakeProvider(settings.slskd_downloads, files_for=sign_in_meanwhile)
    source = FakeSource([good_cand()])
    w = make(lenv, provider=empty, source=source, status=status)
    rid = store.add_request(TEXT_AT, RequestKind.TEXT)

    r = await w.process(rid)
    assert source.searches == 0                          # paused when the pass began
    assert r.state == RequestState.QUEUED and r.retry_after is None and r.attempts == 0
    assert "Telegram is back" in r.flag_reason

    await w.process(rid)
    assert source.searches == 1                          # and asked on the next one


async def test_a_sign_in_made_while_the_app_was_closed_requeues_on_the_first_tick(lenv, monkeypatch):
    """`flackey login`, or a session that simply works again after a restart: there is no tick on which
    Telegram "comes back" while the worker watches, so the first one has to count."""
    _, store, _, _, _, _ = lenv
    _public_deezer_record(monkeypatch)
    source = FakeSource([good_cand()])
    w = make(lenv, source=source, status={"telegram_authorized": True})
    rid = store.add_request(TEXT, RequestKind.TEXT)
    store.update_request(rid, state=RequestState.ERROR, attempts=3, error_message=f"no way to fetch this "
                         f"track: nothing on Soulseek matched this track closely enough, {worker_mod.BOT_PAUSED}")

    task = asyncio.create_task(w.run_forever(poll_s=0.01))
    deadline = asyncio.get_running_loop().time() + 10
    while store.get_request(rid).state != RequestState.DONE and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.get_request(rid).state == RequestState.DONE
    assert source.searches == 1                          # and this time the bot was asked


async def test_a_record_picked_in_review_is_not_fetched_through_a_bot_switched_off_since(lenv):
    """The other half of the gate: Telegram is signed in, but the owner has switched the bot off. The
    pass used to fetch the picked record through the bot anyway."""
    settings, store, _, _, _, _ = lenv
    empty = FakeProvider(settings.slskd_downloads, [])
    source = FakeSource([good_cand()])
    w = make(lenv, provider=empty, source=source, status={"telegram_authorized": True},
             settings=settings.model_copy(update={"source_enabled": False}))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    chosen = store.add_candidates(rid, [good_cand()])[0]
    store.update_request(rid, chosen_candidate_id=chosen.id)

    r = await w.process(rid)
    assert empty.searches and source.fetched == []
    assert r.state == RequestState.QUEUED and "the Deezer bot is switched off" in r.flag_reason
    assert worker_mod.BOT_PAUSED not in r.flag_reason


# ---- the file's own version evidence (issue #172) -------------------------------------------------------
# The fingerprint proves the recording, not the release, so a remaster request reads the peer's path and the
# file's tags after the match: confirmed when either says remaster (or the date is the remaster's year or
# later), filed with a visible "version unconfirmed" otherwise -- never rejected, never claimed.

def _remaster_cand() -> Candidate:
    return Candidate(source="deezer_bot", source_ref="dz_track:2:send", artist="Hallucinogen", title="LSD",
                     duration_s=3, deezer_id=2, rank=1, album="The Albums Remastered")


def _tagged(path: Path, tags: dict[str, str]) -> Path:
    from mutagen.flac import FLAC
    f = FLAC(path)
    for k, v in tags.items():
        f[k.upper()] = v
    f.save()
    return path


@pytest.mark.parametrize("tags, status", [({}, "unconfirmed"), ({"album": "The Albums Remastered"}, "confirmed"),
                                          ({"date": "2024-01-01"}, "confirmed")])
async def test_a_plain_named_remaster_is_filed_with_what_its_tags_say(lenv, tmp_path: Path, tags, status):
    _, store, notifier, provider, _, _ = lenv
    audio = _tagged(_flac(tmp_path / "lsd.flac"), tags)
    provider.files = [lf("a", path="Twisted\\01. Hallucinogen - LSD.flac")]
    provider.audio = {"a": audio}
    w = make(lenv, source=FakeSource([_remaster_cand()]))
    rid = store.add_request("Hallucinogen - LSD (Remastered 2024)", RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE and provider.downloaded == ["a"]
    assert provider.searches[0] == "Hallucinogen LSD Remastered"
    kinds = {e.kind: e.value for e in store.list_evidence(r.track_id)}
    assert kinds["version_check"]["status"] == status
    assert ("version unconfirmed" in notifier.sent[-1][0]) == (status == "unconfirmed")
    a = attempt_of(store, rid)
    assert [e["detail"]["status"] for e in a.timeline if e["event"] == "version"] == [status]


async def test_an_original_filed_from_a_file_named_remaster_is_flagged(lenv):
    _, store, notifier, provider, _, _ = lenv
    provider.files = [lf("a", path="x\\02. Astral Projection - Into the Void (2011 Remaster).flac")]
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE
    assert {e.kind: e.value for e in store.list_evidence(r.track_id)}["version_check"]["status"] == "unconfirmed"
    assert "version unconfirmed" in notifier.sent[-1][0]


async def test_a_remastered_folder_alone_does_not_question_an_original(lenv):
    """A peer's folder is about a whole album, often a compilation: only the file's own name or tags count."""
    _, store, notifier, provider, _, _ = lenv
    provider.files = [lf("a", path="The Albums Remastered (2023)\\02. Astral Projection - Into the Void.flac")]
    w = make(lenv)
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert r.state == RequestState.DONE
    assert "version_check" not in {e.kind for e in store.list_evidence(r.track_id)}
    assert "version unconfirmed" not in notifier.sent[-1][0]


async def test_an_original_with_nothing_saying_remaster_carries_no_version_check(lenv):
    _, store, _, _, _, _ = lenv
    w = make(lenv)
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert "version_check" not in {e.kind for e in store.list_evidence(r.track_id)}


# ---- issue #187: preferring extended mixes ----------------------------------------------------------
EXT_PATH = "Void\\02. Astral Projection - Into the Void (Extended Mix).flac"


def _extended_env(lenv, monkeypatch, tmp_path: Path, *, prefer: bool, extended_on_offer: bool = True,
                  normal_on_offer: bool = True, extended_in_normal_search: bool = False,
                  extended_path: str = EXT_PATH, extended_word: str = "extended"):
    """A peer with the 3 s radio edit, another with a 20 s extended mix, and a fingerprint that records
    whether it was asked to match by halves. The extended file answers only a search with "extended" in
    it, the way a peer's file name does, unless `extended_in_normal_search`."""
    settings, store, notifier, provider, fake_check, _ = lenv
    # off-the-switch is the default, which asks: its download is exactly today's
    settings.extended_mixes = "always" if prefer else "ask"
    provider.audio["x"] = _flac(tmp_path / "extended.flac", seconds=20, seed=7)
    extended = lf("x", path=extended_path, length_s=20, size=3_200_000)

    def files_for(text):
        out = []
        if extended_on_offer and (extended_word in text or extended_in_normal_search):
            out.append(extended)
        if normal_on_offer and "extended" not in text and "club" not in text:
            out.append(lf("a"))
        return out

    provider.files_for = files_for
    halves = []

    async def check(path, reference, *, minimum, missing="", **kw):
        halves.append(kw.get("halves", False))
        return replace(fake_check.result, reference=reference.label)

    monkeypatch.setattr(acoustic_mod, "fingerprint_check", check)
    return settings, store, notifier, provider, halves


async def test_preferring_extended_files_the_extended_mix_under_its_own_name_and_length(lenv, monkeypatch,
                                                                                        tmp_path: Path):
    settings, store, notifier, provider, halves = _extended_env(lenv, monkeypatch, tmp_path, prefer=True)
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE
    assert provider.searches == ["Astral Projection Into the Void extended"] and provider.downloaded == ["x"]
    t = store.get_track(r.track_id)
    assert (t.mix_name, t.duration_s, t.isrc) == ("Extended Mix", 20, None)
    assert "Extended Mix" in t.path.name
    kinds = {e.kind: e.value for e in store.list_evidence(t.id)}
    assert kinds["extended"] == {"sought": True, "found": True, "mix_name": "Extended Mix"}
    assert halves == [True]
    assert "No extended mix found" not in notifier.sent[-1][0]
    assert not list(settings.tmp_dir.iterdir())


async def test_with_no_extended_mix_the_normal_version_is_filed_and_the_done_line_says_so(lenv, monkeypatch,
                                                                                          tmp_path: Path):
    _settings, store, notifier, provider, _halves = _extended_env(lenv, monkeypatch, tmp_path, prefer=True,
                                                                extended_on_offer=False)
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE
    # the extended search first, then the ladder exactly as it runs with the setting off
    assert provider.searches == ["Astral Projection Into the Void extended",
                                 "Astral Projection Into the Void club mix", "Astral Projection Into the Void"]
    t = store.get_track(r.track_id)
    assert (t.mix_name, t.duration_s, t.isrc, t.source) == ("Original Mix", 3, "UKU932231081", "soulseek")
    kinds = {e.kind: e.value for e in store.list_evidence(t.id)}
    assert kinds["extended"] == {"sought": True, "found": False, "mix_name": "Original Mix"}
    assert "\nNo extended mix found, so this is the Original Mix." in notifier.sent[-1][0]
    # the extended spelling's miss set no verdict and stopped nothing
    assert store.get_attempt_for_request(rid).outcome == "filed"


async def test_off_nothing_is_searched_for_extended_and_the_halves_are_never_asked(lenv, monkeypatch,
                                                                                    tmp_path: Path):
    _settings, store, notifier, provider, halves = _extended_env(lenv, monkeypatch, tmp_path, prefer=False)
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert provider.searches == ["Astral Projection Into the Void"] and provider.downloaded == ["a"]
    t = store.get_track(r.track_id)
    assert (t.mix_name, t.duration_s, t.isrc) == ("Original Mix", 3, "UKU932231081")
    assert "extended" not in {e.kind for e in store.list_evidence(t.id)}
    assert halves == [False] and "No extended mix found" not in notifier.sent[-1][0]


async def test_off_an_extended_file_is_still_filed_as_the_extended_mix_not_the_radio_edit(lenv, monkeypatch,
                                                                                          tmp_path: Path):
    """The mis-tag bug: the only lossless copy is the extended mix, and it was filed with the radio
    edit's name, ISRC and length. It is filed as what it is, setting or not."""
    _settings, store, _notifier, provider, halves = _extended_env(lenv, monkeypatch, tmp_path, prefer=False,
                                                                normal_on_offer=False,
                                                                extended_in_normal_search=True)
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.DONE and provider.downloaded == ["x"]
    t = store.get_track(r.track_id)
    assert (t.mix_name, t.duration_s, t.isrc) == ("Extended Mix", 20, None)
    assert "extended" not in {e.kind for e in store.list_evidence(t.id)}
    assert halves == [False]


async def test_a_club_mix_that_never_says_extended_is_found_by_the_club_mix_search(lenv, monkeypatch,
                                                                                     tmp_path: Path):
    _settings, store, _notifier, provider, _halves = _extended_env(
        lenv, monkeypatch, tmp_path, prefer=True, extended_word="club mix",
        extended_path="Void\\02. Astral Projection - Into the Void (Club Mix).flac")
    w = make(lenv)
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert r.state == RequestState.DONE and provider.downloaded == ["x"]
    assert provider.searches == ["Astral Projection Into the Void extended", "Astral Projection Into the Void club mix"]
    t = store.get_track(r.track_id)
    assert (t.mix_name, t.duration_s, t.isrc) == ("Club Mix", 20, None)


async def test_off_there_is_no_club_mix_search(lenv, monkeypatch, tmp_path: Path):
    _settings, store, _notifier, provider, _halves = _extended_env(lenv, monkeypatch, tmp_path, prefer=False)
    w = make(lenv)
    await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert provider.searches == ["Astral Projection Into the Void"]


async def test_a_mashup_with_the_track_in_it_is_not_its_extended_mix(lenv, monkeypatch, tmp_path: Path):
    """Real pair, 2026-10-23: "No Broke Boys x Better Off Alone (Mashup) (Extended Mix)" passed the
    fingerprint at 0.92 for Better Off Alone, because the mashup has it in it."""
    _settings, store, _notifier, provider, _halves = _extended_env(
        lenv, monkeypatch, tmp_path, prefer=True,
        extended_path="x\\Astral Projection - Other Song x Into the Void (Tim Mashup) (Extended Mix).wav")
    w = make(lenv)
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert r.state == RequestState.DONE and provider.downloaded == ["a"]
    assert store.get_track(r.track_id).mix_name == "Original Mix"


# ---- the offer: "Extended mix available" on the Done row ---------------------------------------------
def _offer(store: Store, track_id: int) -> dict | None:
    return store.evidence_of(track_id, "extended_offer")


async def _filed_with_offer(lenv, monkeypatch, tmp_path: Path, **kw):
    """The default, asking: the normal version filed exactly as today, its track waiting for an offer. The
    test copies are seconds long, so "clearly longer" is a few seconds here rather than half a minute."""
    settings, store, notifier, provider, halves = _extended_env(lenv, monkeypatch, tmp_path, prefer=False, **kw)
    monkeypatch.setattr(extended_mod, "LONGER_BY_S", 5)
    w = make(lenv)
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    return w, r, settings, store, notifier, provider, halves


async def _scan(w) -> None:
    w._start_extended_scan()
    if w._scan is not None:
        await w._scan


async def test_asking_downloads_the_normal_version_as_today_and_waits_to_offer(lenv, monkeypatch, tmp_path: Path):
    _w, r, settings, store, notifier, provider, halves = await _filed_with_offer(lenv, monkeypatch, tmp_path)
    assert settings.extended_mixes == "ask" and Settings(_env_file=None).extended_mixes == "ask"
    assert r.state == RequestState.DONE and provider.searches == ["Astral Projection Into the Void"]
    t = store.get_track(r.track_id)
    assert (t.mix_name, t.duration_s, t.isrc) == ("Original Mix", 3, "UKU932231081") and halves == [False]
    assert _offer(store, t.id) == {"status": "pending"}
    assert "extended" not in notifier.sent[-1][0].lower()


async def test_the_offer_is_searched_only_with_the_queue_empty_and_stops_at_the_first_find(lenv, monkeypatch,
                                                                                           tmp_path: Path):
    w, r, _settings, store, _notifier, provider, _ = await _filed_with_offer(lenv, monkeypatch, tmp_path)
    provider.searches.clear()
    provider.downloaded.clear()
    busy = asyncio.get_running_loop().create_future()
    w._tasks[999] = busy                      # another track is still in the queue
    w._start_extended_scan()
    assert w._scan is None and provider.searches == []
    del w._tasks[999]
    await _scan(w)
    assert provider.searches == ["Astral Projection Into the Void extended"] and provider.downloaded == []
    assert _offer(store, r.track_id) == {"status": "available", "length_s": 20, "mix_name": "Extended Mix"}


async def test_a_track_filed_on_its_own_words_is_searched_for_its_extended_mix_too(lenv, monkeypatch,
                                                                                  tmp_path: Path):
    """No record from the bot, so the request has no chosen candidate. The offer search used to stop there
    and write "none" without asking Soulseek (found 2026-12-22)."""
    settings, store, _notifier, provider, _ = _extended_env(lenv, monkeypatch, tmp_path, prefer=False)
    monkeypatch.setattr(extended_mod, "LONGER_BY_S", 5)

    async def found(cand, http):
        return 111, "found"

    monkeypatch.setattr(acoustic_mod, "find_deezer_record", found)
    w = make(lenv, settings=settings.model_copy(update={"source_enabled": False}))
    rid = store.add_request(TEXT_AT, RequestKind.TEXT)
    store.update_request(rid, query_artist="Astral Projection", query_title="Into the Void", query_duration_s=3)
    r = await w.process(rid)
    assert r.state == RequestState.DONE and r.chosen_candidate_id is None
    assert _offer(store, r.track_id) == {"status": "pending"}
    provider.searches.clear()
    await _scan(w)
    assert provider.searches == ["Astral Projection Into the Void extended"]
    assert _offer(store, r.track_id)["status"] == "available"
    assert (await w.get_extended(r.track_id)).startswith("Swapped in the Extended Mix")
    t = store.get_track(r.track_id)
    assert (t.mix_name, t.duration_s) == ("Extended Mix", 20)
    assert not list(settings.tmp_dir.iterdir())


async def test_a_copy_not_clearly_longer_is_no_offer(lenv, monkeypatch, tmp_path: Path):
    """The real-pair run's Paul van Dyk "club mix" was shorter than the radio edit it was found for."""
    w, r, _settings, store, _notifier, provider, _ = await _filed_with_offer(lenv, monkeypatch, tmp_path)
    monkeypatch.setattr(extended_mod, "LONGER_BY_S", 30)
    provider.searches.clear()
    await _scan(w)
    assert provider.searches == ["Astral Projection Into the Void extended", "Astral Projection Into the Void club mix"]
    assert _offer(store, r.track_id) == {"status": "none"}
    w._start_extended_scan()
    assert w._scan.done()                       # nothing left to look for


async def test_an_unreachable_soulseek_leaves_the_offer_pending_and_backs_off(lenv, monkeypatch, tmp_path: Path):
    w, r, _settings, store, _notifier, provider, _ = await _filed_with_offer(lenv, monkeypatch, tmp_path)
    provider.health_status = "down"
    await _scan(w)
    assert _offer(store, r.track_id) == {"status": "pending"} and w._scan_after > w.clock()
    first = w._scan
    w._start_extended_scan()
    assert w._scan is first                     # not asked again until the back-off is over


async def test_get_extended_swaps_the_file_in_place_with_no_duplicate(lenv, monkeypatch, tmp_path: Path):
    w, r, settings, store, notifier, provider, halves = await _filed_with_offer(lenv, monkeypatch, tmp_path)
    await _scan(w)
    old = store.get_track(r.track_id)
    message = await w.get_extended(old.id)
    t = store.get_track(old.id)
    assert message == "Swapped in the Extended Mix (0:20)."
    assert (t.id, t.mix_name, t.duration_s, t.isrc) == (old.id, "Extended Mix", 20, None)
    assert "Extended Mix" in t.path.name and t.path.exists() and not old.path.exists()
    assert [x.id for x in store.find_tracks_by_title("Astral Projection", "Into the Void")] == [old.id]
    assert _offer(store, t.id) == {"status": "swapped", "mix_name": "Extended Mix", "length_s": 20,
                                   "was": "Original Mix"}
    assert provider.downloaded == ["a", "x"] and halves[-1] is True
    assert notifier.sent[-1][0].startswith("Swapped in: Astral Projection - Into the Void (Extended Mix)")
    assert not list(settings.tmp_dir.glob("*"))


async def test_a_failed_get_extended_leaves_the_track_and_its_row_as_they_were(lenv, monkeypatch, tmp_path: Path):
    w, r, _settings, store, _notifier, provider, _ = await _filed_with_offer(lenv, monkeypatch, tmp_path)
    await _scan(w)
    before = store.get_track(r.track_id)
    provider.files_for = lambda text: []        # the peer has gone
    message = await w.get_extended(before.id)
    assert message.startswith("The extended mix could not be downloaded")
    assert store.get_track(before.id) == before and _offer(store, before.id)["status"] == "available"
    assert store.lossless_outcome(r.id)[1] == "filed"


async def test_get_extended_runs_once_per_track_at_a_time(lenv, monkeypatch, tmp_path: Path):
    """Two windows, or a direct API call, pressing Get extended on the same track start one swap, not two."""
    w, r, _settings, store, _notifier, _provider, _ = await _filed_with_offer(lenv, monkeypatch, tmp_path)
    await _scan(w)
    gate = asyncio.Event()
    real = w._try_lossless

    async def slow(*a, **kw):
        await gate.wait()
        return await real(*a, **kw)

    monkeypatch.setattr(w, "_try_lossless", slow)
    first = asyncio.create_task(w.get_extended(r.track_id))
    await asyncio.sleep(0)
    with pytest.raises(ValueError, match="already being fetched"):
        await w.get_extended(r.track_id)
    gate.set()
    assert (await first).startswith("Swapped in the Extended Mix")
    assert w._extending == set()
    assert [x.id for x in store.find_tracks_by_title("Astral Projection", "Into the Void")] == [r.track_id]


async def test_soulseek_going_away_mid_get_extended_is_a_try_again_later(lenv, monkeypatch, tmp_path: Path):
    w, r, _settings, store, _notifier, _provider, _ = await _filed_with_offer(lenv, monkeypatch, tmp_path)
    await _scan(w)
    before = store.get_track(r.track_id)

    async def down(*a, **kw):
        raise LosslessUnavailable("slskd unreachable: ConnectError")

    monkeypatch.setattr(w, "_try_lossless", down)
    assert (await w.get_extended(before.id)).endswith("Try again later.")
    assert store.get_track(before.id) == before and _offer(store, before.id)["status"] == "available"
    assert store.lossless_outcome(r.id)[1] == "filed" and w._extending == set()


async def test_get_extended_tries_the_next_extended_copy_when_one_fails_the_fingerprint(lenv, monkeypatch,
                                                                                       tmp_path: Path):
    w, r, _settings, store, _notifier, provider, _ = await _filed_with_offer(lenv, monkeypatch, tmp_path)
    provider.audio["y"] = _flac(tmp_path / "extended2.flac", seconds=26, seed=9)
    other = lf("y", path=EXT_PATH, length_s=26, size=4_200_000)  # another cut, not a copy of the same file
    first = provider.files_for
    provider.files_for = lambda text: first(text) + ([other] if "extended" in text else [])
    await _scan(w)
    calls = []

    async def check(path, reference, *, minimum, missing="", **kw):
        calls.append(path)
        status = "failed" if len(calls) == 1 else "matched"
        return FingerprintResult(status, 0.5 if status == "failed" else 0.95, 1.0, status, reference=reference.label)

    monkeypatch.setattr(acoustic_mod, "fingerprint_check", check)
    message = await w.get_extended(r.track_id)
    assert message.startswith("Swapped in the Extended Mix") and len(calls) == 2
    assert sorted(provider.downloaded[-2:]) == ["x", "y"]
    assert _offer(store, r.track_id)["status"] == "swapped"


async def test_an_extended_copy_that_is_another_recording_withdraws_the_offer(lenv, monkeypatch, tmp_path: Path):
    w, r, settings, store, _notifier, _provider, _ = await _filed_with_offer(lenv, monkeypatch, tmp_path)
    await _scan(w)
    before = store.get_track(r.track_id)

    async def check(path, reference, *, minimum, missing="", **kw):
        return FingerprintResult("failed", 0.4, 1.0, "best score 0.40 below 0.79", reference=reference.label)

    monkeypatch.setattr(acoustic_mod, "fingerprint_check", check)
    message = await w.get_extended(before.id)
    assert message == "The extended copy on Soulseek didn't match this track, so your version stays."
    assert "could not be downloaded" not in message
    assert store.get_track(before.id) == before
    assert _offer(store, before.id)["status"] == "unmatched"
    assert store.lossless_outcome(r.id)[1] == "filed" and not list(settings.tmp_dir.glob("*"))
    with pytest.raises(ValueError):
        await w.get_extended(before.id)          # nothing on offer any more


async def test_keep_this_takes_the_offer_away(lenv, monkeypatch, tmp_path: Path):
    w, r, _settings, store, _notifier, _provider, _ = await _filed_with_offer(lenv, monkeypatch, tmp_path)
    with pytest.raises(ValueError):
        w.keep_this(r.track_id)                 # nothing on offer yet
    await _scan(w)
    w.keep_this(r.track_id)
    assert _offer(store, r.track_id)["status"] == "kept"
    with pytest.raises(ValueError):
        await w.get_extended(r.track_id)


@pytest.mark.parametrize("mode", ["off", "always"])
async def test_off_or_always_nothing_is_offered(lenv, monkeypatch, tmp_path: Path, mode: str):
    settings, store, _notifier, _provider, _ = _extended_env(lenv, monkeypatch, tmp_path, prefer=False)
    settings.extended_mixes = mode
    w = make(lenv)
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert r.state == RequestState.DONE and _offer(store, r.track_id) is None


def _own(store: Store, settings, mix_name: str, duration_s: int, isrc: str | None) -> int:
    path = settings.library_root / "Astral Projection" / f"Into the Void ({mix_name}).aiff"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return store.add_track(path=path, fmt="aiff", bitrate_kbps=1411, cutoff_hz=22050, file_size=1,
                           artist="Astral Projection", title="Into the Void", mix_name=mix_name,
                           duration_s=duration_s, isrc=isrc, catalog_track_id=None, request_id=None)


async def test_owning_the_radio_edit_looks_for_the_extended_mix_alone(lenv, monkeypatch, tmp_path: Path):
    settings, store, _notifier, provider, _halves = _extended_env(lenv, monkeypatch, tmp_path, prefer=True)
    owned = _own(store, settings, "Original Mix", 3, "UKU932231081")
    w = make(lenv)
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert r.state == RequestState.DONE and r.track_id != owned
    assert provider.searches == ["Astral Projection Into the Void extended"]
    assert store.get_track(r.track_id).mix_name == "Extended Mix"
    assert store.get_track(owned).mix_name == "Original Mix"      # both versions are kept


async def test_owning_the_radio_edit_with_no_extended_mix_is_a_duplicate(lenv, monkeypatch, tmp_path: Path):
    settings, store, _notifier, provider, _halves = _extended_env(lenv, monkeypatch, tmp_path, prefer=True,
                                                                extended_on_offer=False)
    owned = _own(store, settings, "Original Mix", 3, "UKU932231081")
    w = make(lenv)
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert r.state == RequestState.DUPLICATE and r.track_id == owned and r.fetch_source is None
    assert provider.searches == ["Astral Projection Into the Void extended",
                                 "Astral Projection Into the Void club mix"] and provider.downloaded == []
    assert w.source.fetched == [] and not list(settings.tmp_dir.glob("*"))


async def test_owning_the_extended_mix_is_a_duplicate_with_no_search(lenv, monkeypatch, tmp_path: Path):
    settings, store, _notifier, provider, _halves = _extended_env(lenv, monkeypatch, tmp_path, prefer=True)
    owned = _own(store, settings, "Extended Mix", 400, None)
    w = make(lenv)
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert r.state == RequestState.DUPLICATE and r.track_id == owned and provider.searches == []


async def test_off_owning_the_extended_mix_does_not_hide_the_radio_edit(lenv, monkeypatch, tmp_path: Path):
    settings, store, _notifier, _provider, _halves = _extended_env(lenv, monkeypatch, tmp_path, prefer=False)
    owned = _own(store, settings, "Extended Mix", 400, None)
    w = make(lenv)
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert r.state == RequestState.DONE and r.track_id != owned
    assert store.get_track(r.track_id).mix_name == "Original Mix"


async def test_upgrade_never_swaps_a_radio_edit_for_its_extended_mix(lenv, monkeypatch, tmp_path: Path):
    settings, store, _notifier, provider, _halves = _extended_env(lenv, monkeypatch, tmp_path, prefer=True)
    provider.files_for = None
    w, before = await _file_on_deezer(lenv, provider)
    provider.files_for = lambda text: [lf("x", path=EXT_PATH, length_s=20, size=3_200_000)]
    provider.searches.clear()
    msg = await w.upgrade(before.id)
    assert msg == ("The lossless copy that turned up is the extended mix, not this version, so nothing was "
                   "replaced.")
    after = store.get_track(before.id)
    assert after.path == before.path and after.path.exists() and after.mix_name == before.mix_name
    assert all("extended" not in s for s in provider.searches)    # the setting does not reach an upgrade
    assert not list(settings.tmp_dir.iterdir())


async def test_an_extended_mix_the_worker_filed_does_not_hide_the_radio_edit_once_the_setting_is_off(
        lenv, monkeypatch, tmp_path: Path):
    """The worker files the extended mix against the radio edit's record (its catalog id), not a row put in
    by hand: switched off again, the same request still gets the radio edit, as a second track."""
    settings, store, _notifier, provider, _halves = _extended_env(lenv, monkeypatch, tmp_path, prefer=True)
    w = make(lenv)
    first = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert first.state == RequestState.DONE and store.get_track(first.track_id).mix_name == "Extended Mix"
    settings.extended_mixes = "ask"
    second = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert second.state == RequestState.DONE and second.track_id != first.track_id
    assert store.get_track(second.track_id).mix_name == "Original Mix"
    assert sorted(t.mix_name for t in store.find_tracks_by_title("Astral Projection", "Into the Void")) == [
        "Extended Mix", "Original Mix"]
    # and on again, the extended mix already filed is the duplicate: nothing is searched
    settings.extended_mixes = "always"
    provider.searches.clear()
    third = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert third.state == RequestState.DUPLICATE and third.track_id == first.track_id and provider.searches == []


async def test_a_normal_copy_longer_than_its_record_is_still_owned_when_asked_for_again(lenv, monkeypatch,
                                                                                       tmp_path: Path):
    """Only an extended cut is filed at its own length. A copy of the record's own cut keeps the record's
    length, as before issue #187, so the library's length match still finds it the next time it is asked
    for -- a request with no ISRC and no record to go by included."""
    _settings, store, _notifier, provider, _ = _extended_env(lenv, monkeypatch, tmp_path, prefer=False)
    provider.audio["a"] = _flac(tmp_path / "longer.flac", seconds=9, seed=3)
    provider.files_for = lambda text: [lf("a", length_s=9, size=1_600_000)]
    w = make(lenv)
    first = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    t = store.get_track(first.track_id)
    assert (t.mix_name, t.duration_s) == ("Original Mix", 3)
    assert store.find_track_by_meta("Astral Projection", "Into the Void", "Original Mix", 3).id == t.id
    again = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert again.state == RequestState.DUPLICATE and again.track_id == t.id


async def test_off_a_club_mix_is_filed_under_its_own_name(lenv, monkeypatch, tmp_path: Path):
    _settings, store, _notifier, provider, _ = _extended_env(lenv, monkeypatch, tmp_path, prefer=False)
    provider.files_for = lambda text: [lf("x", path="Void\\02. Astral Projection - Into the Void (Club Mix).flac",
                                          length_s=20, size=3_200_000)]
    w = make(lenv)
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    t = store.get_track(r.track_id)
    assert (t.mix_name, t.duration_s, t.isrc) == ("Club Mix", 20, None)


# --- the three tiers (issue #97) ---------------------------------------------------------------------------

async def test_an_unverified_copy_is_filed_and_says_so(lenv, detector, tmp_path: Path):
    """One sign of a lossy source that a genuine master can show too is no reason to refuse the copy: it is
    filed, and the track, its tag and the timeline all say the check could not vouch for it."""
    _settings, store, notifier, provider, _, _ = lenv
    provider.audio["a"] = detector.unverify(_flac(tmp_path / "edge.flac", seed=4))
    w = make(lenv)
    r = await w.process(store.add_request(TEXT, RequestKind.TEXT))
    a = attempt_of(store, r.id)
    assert a.outcome == "filed" and provider.downloaded == ["a"]
    verdict = next(e["detail"] for e in a.timeline if e["event"] == "verify")
    assert verdict["tier"] == "unverified" and verdict["evidence"]["edge"]["finding"] == "ambiguous"
    ev = store.evidence_of(r.track_id, "verification")
    assert ev["tier"] == "unverified" and ev["edge"]["edge_hz"] == 20_500
    assert ev["reason"].startswith("lossless, but nothing above 20500 Hz")    # the page's hover reads it
    assert read_tags(store.get_track(r.track_id).path)["comment"].startswith("flackey: unverified")
    done = next(m for m, *_ in reversed(notifier.sent) if m.startswith("Done:"))
    assert "unverified: lossless, but nothing above 20500 Hz" in done
    assert detector.rules == ["tiers"]


async def test_a_clear_copy_is_tagged_verified(lenv, detector):
    _settings, store, _, _, _, _ = lenv
    r = await make(lenv).process(store.add_request(TEXT, RequestKind.TEXT))
    assert read_tags(store.get_track(r.track_id).path)["comment"].startswith("flackey: verified")
    verdict = next(e["detail"] for e in attempt_of(store, r.id).timeline if e["event"] == "verify")
    assert verdict["tier"] == "clear"


async def test_measurement_only_mode_reaches_the_check(lenv, detector):
    """`verification_rule=legacy` is passed to every check the worker asks for, unchanged."""
    settings, store, _, _, _, _ = lenv
    w = make(lenv, settings=settings.model_copy(update={"verification_rule": "legacy"}))
    await w.process(store.add_request(TEXT, RequestKind.TEXT))
    assert detector.rules and set(detector.rules) == {"legacy"}


# --- a refused lossless copy is held, not deleted (issue #97) ---------------------------------------------

async def test_a_refused_lossless_copy_is_held_beside_the_deezer_one_and_can_replace_it(lenv, detector, tmp_path: Path):
    """The main path keeps a spectral refusal for the owner to overrule; the lossless attempt used to delete
    its copy and file the MP3. Now the first refused copy is held, the MP3 is filed, and Keep it anyway
    swaps the held copy in -- fingerprinted first, and carrying the failed check."""
    settings, store, notifier, provider, _, _ = lenv
    fake = detector.refuse(_flac(tmp_path / "lossy.flac", seed=3))
    provider.files = [lf("a"), lf("b")]
    provider.audio = {"a": fake, "b": fake}
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    mp3 = store.get_track(r.track_id)
    assert r.state == RequestState.DONE and mp3.source == "deezer_bot"
    held = store.held_lossless(rid)
    assert held is not None and held.kind == "held_lossless" and held.cutoff_hz == 11_000
    assert Path(held.audio_path).parent == settings.rejected_dir and Path(held.audio_path).exists()
    assert len(list(settings.rejected_dir.iterdir())) == 1           # one per request; the second is deleted
    assert store.get_rejection_for_request(rid) is None              # the row's rejection is the Deezer copy's
    assert not list(settings.tmp_dir.iterdir())
    assert any(e["event"] == "held" for e in attempt_of(store, rid).timeline)
    done = next(m for m, *_ in reversed(notifier.sent) if m.startswith("Done:"))
    assert "refused is kept" in done

    r = await w.keep_held_lossless(rid)
    t = store.get_track(r.track_id)
    assert t.id == mp3.id and t.source == "soulseek" and t.source_fmt == "flac" and t.fmt == "aiff"
    assert not mp3.path.exists() and t.path.exists()
    assert store.evidence_of(t.id, "quality_check")["status"] == "failed"
    assert store.held_lossless(rid) is None and not list(settings.rejected_dir.iterdir())
    assert not list(settings.tmp_dir.iterdir())
    with pytest.raises(ValueError, match="nothing to keep"):
        await w.keep_held_lossless(rid)


async def test_a_held_copy_is_dropped_when_a_later_pick_passes(lenv, detector, tmp_path: Path):
    settings, store, _, provider, _, _ = lenv
    provider.files = [lf("a"), lf("b", queue_length=1)]
    provider.audio["a"] = detector.refuse(_flac(tmp_path / "lossy.flac", seed=3))
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert store.get_track(r.track_id).source == "soulseek"
    assert store.held_lossless(rid) is None
    assert not settings.rejected_dir.exists() or not list(settings.rejected_dir.iterdir())


async def test_a_held_copy_that_is_another_recording_is_not_filed(lenv, detector, tmp_path: Path):
    """The quality check stopped it before the fingerprint ever ran: Keep it anyway overrules the one, not
    the other."""
    settings, store, _, provider, fake_check, _ = lenv
    fake = detector.refuse(_flac(tmp_path / "lossy.flac", seed=3))
    provider.files = [lf("a")]
    provider.audio = {"a": fake}
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    mp3 = store.get_track(r.track_id)
    fake_check.result = FingerprintResult("failed", 0.2, None, "best score 0.20 below 0.79")
    with pytest.raises(ValueError, match="same recording"):
        await w.keep_held_lossless(rid)
    assert store.get_track(mp3.id).path == mp3.path and mp3.path.exists()
    assert store.held_lossless(rid) is not None and not list(settings.tmp_dir.iterdir())


async def test_a_held_copy_is_filed_when_nothing_else_was(lenv, detector, monkeypatch, tmp_path: Path):
    """The Deezer copy was refused too (a different recording): the held copy is the one that matches, and
    Keep it anyway files it and lets go of the refused MP3."""
    settings, store, _, provider, fake_check, _ = lenv
    monkeypatch.setattr(acoustic_mod, "fingerprint_check", _per_file(
        fake_check,
        flac=FingerprintResult("matched", 0.98, 12.3, "preview found at 12.3 s, score 0.98", [1], [2]),
        mp3=FingerprintResult("failed", 0.61, 40.0, "best score 0.61 below 0.79", [9], [8])))
    provider.audio = {"a": detector.refuse(_flac(tmp_path / "lossy.flac", seed=3))}
    w = make(lenv)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    assert r.state == RequestState.REJECTED and store.held_lossless(rid) is not None
    assert store.get_rejection_for_request(rid).kind == "different_recording"
    r = await w.keep_held_lossless(rid)
    t = store.get_track(r.track_id)
    assert r.state == RequestState.DONE and t.source == "soulseek" and t.fmt == "aiff"
    assert store.evidence_of(t.id, "quality_check")["status"] == "failed"
    assert not list(settings.rejected_dir.iterdir()) and not list(settings.tmp_dir.iterdir())


# ---- the spelling ladder without a catalogue record: the request's own words, then the title's readings ----
# The same Asteroids case the Beatport-spelling tests used, with Beatport gone: the noisy title reads first as
# "Outputmessage - Asteroids" (the request's own words, a different act's track) and second as "Universal
# Sound - Asteroids", the asked one. The bot has nothing, so Soulseek is searched on each in turn.
ASTEROIDS_WORDS = Query(raw="", artist="Outputmessage", title="Asteroids", duration_s=3)
ASTEROIDS_READING = Query(raw="", artist="Universal Sound", title="Asteroids", duration_s=3)


def _asteroids_request(store: Store) -> int:
    return store.add_request("Outputmessage - Asteroids - Universal Sound", RequestKind.YT_TRACK,
                             source_url="https://www.youtube.com/watch?v=abc", query=ASTEROIDS_WORDS,
                             interpretations=[ASTEROIDS_WORDS, ASTEROIDS_READING])


def _asteroids_provider(settings, tmp_path: Path, wrong_on: str | None, right_on: str | None) -> FakeProvider:
    """A peer offering a different recording to the `wrong_on` spelling and the right one to `right_on`."""
    audio = {"w": _flac(tmp_path / "wrong.flac"), "r": _flac(tmp_path / "right.flac")}

    def files_for(text: str):
        if wrong_on and text.startswith(wrong_on):
            return [lf("w", path="x\\Outputmessage - Asteroids.flac")]
        if right_on and text.startswith(right_on):
            return [lf("r", path="x\\Universal Sound - Asteroids.flac")]
        return []

    return FakeProvider(settings.slskd_downloads, audio=audio, files_for=files_for)


async def _video(url, tmp_dir, *, duration_s=None):
    return AcousticReference("youtube", "abc", [[1, 2, 3]], [1, 2, 3, 4], 0.0, 30.0)


async def test_a_wrong_first_spelling_is_overruled_by_the_titles_other_reading(lenv, tmp_path: Path, monkeypatch):
    """The request's own words find another act's file and the fingerprint refuses it; the second reading
    finds the right one. It files, named after the words that found it rather than the wrong ones."""
    settings, store, _, _, _, _ = lenv
    provider = _asteroids_provider(settings, tmp_path, wrong_on="Outputmessage", right_on="Universal Sound")
    results = iter([FingerprintResult("failed", 0.6, 1.0, "best score 0.60 below 0.79"),
                    FingerprintResult("matched", 0.97, 1.0, "ok", reference="youtube:abc")])

    async def fake_check_seq(path, reference, *, minimum, missing=""):
        return next(results)

    monkeypatch.setattr(acoustic_mod, "fingerprint_check", fake_check_seq)
    monkeypatch.setattr(acoustic_mod, "youtube_reference", _video)
    w = make(lenv, provider=provider, source=FakeSource(error=SourceNotFound("no")))
    r = await w.process(_asteroids_request(store))
    assert r.state == RequestState.DONE
    assert provider.searches == ["Outputmessage Asteroids", "Universal Sound Asteroids"]
    t = store.get_track(r.track_id)
    assert (t.artist, t.title) == ("Universal Sound", "Asteroids")


async def test_two_spellings_ending_in_a_wrong_recording_wait_instead_of_parking(lenv, tmp_path: Path,
                                                                                monkeypatch):
    """Task 14's measured regression, on the rungs left after Beatport: the request's own words find nothing
    (`no_pick`) and the title's other reading finds a copy the fingerprint rejects (`fingerprint_failed`).
    `_lossless_allowed` reads only the *latest* attempt and `fingerprint_failed` is not in
    `SEARCH_AGAIN_AFTER`, so the second spelling must not make the request worse than no second spelling:
    it waits in the long wait rather than parking terminally in `error`."""
    settings, store, _, _, fake_check, _ = lenv
    provider = _asteroids_provider(settings, tmp_path, wrong_on="Universal Sound", right_on=None)
    fake_check.result = FingerprintResult("failed", 0.5, 1.0, "best score 0.50 below 0.79")
    monkeypatch.setattr(acoustic_mod, "youtube_reference", _video)
    w = make(lenv, provider=provider, source=FakeSource(error=SourceNotFound("no")))
    rid = _asteroids_request(store)

    r = await w.process(rid)

    assert provider.searches == ["Outputmessage Asteroids", "Universal Sound Asteroids"]
    assert sorted(a.outcome for a in store.list_attempts(limit=10)) == ["fingerprint_failed", "no_pick"]
    assert r.state == RequestState.QUEUED and r.error_message is None    # not terminal


async def test_a_wrong_recording_on_the_first_spelling_is_not_hidden_by_the_next(lenv, tmp_path: Path,
                                                                                 monkeypatch):
    """The other order: the request's own words find a copy the fingerprint refuses, the second reading
    finds nothing. The last row says `no_pick`, but the pass found a different recording, so it waits rather
    than coming back in 15 minutes for the same wrong copy."""
    settings, store, _, _, fake_check, _ = lenv
    provider = _asteroids_provider(settings, tmp_path, wrong_on="Outputmessage", right_on=None)
    fake_check.result = FingerprintResult("failed", 0.5, 1.0, "best score 0.50 below 0.79")
    monkeypatch.setattr(acoustic_mod, "youtube_reference", _video)
    w = make(lenv, provider=provider, source=FakeSource(error=SourceNotFound("no")))
    rid = _asteroids_request(store)

    r = await w.process(rid)

    assert provider.searches == ["Outputmessage Asteroids", "Universal Sound Asteroids"]
    assert store.get_attempt_for_request(rid).outcome == "no_pick"
    assert r.state == RequestState.QUEUED and r.lossless_retry == 1


# ---- 0.8 QA bug 4: slskd still signing in at launch is not one of the request's tries -----------------

async def test_soulseek_still_signing_in_at_launch_spends_no_attempt(lenv):
    _, store, _, provider, _, clock = lenv
    provider.health_status = "not_logged_in"
    w = make(lenv, provider=provider, source=FakeSource(error=SourceNotFound("no results")))
    w._started_at = clock()
    clock.t += 2
    r = await w.process(store.add_request(TEXT_AT, RequestKind.TEXT))
    assert r.state == RequestState.QUEUED and r.attempts == 0 and r.retry_after is not None
    assert r.flag_reason == "Soulseek is still signing in; trying again shortly"


async def test_soulseek_still_not_signed_in_after_the_startup_patience_counts_as_a_try(lenv):
    _, store, _, provider, _, clock = lenv
    provider.health_status = "not_logged_in"
    w = make(lenv, provider=provider, source=FakeSource(error=SourceNotFound("no results")))
    w._started_at = clock()
    clock.t += SIDECAR_PATIENCE_S
    r = await w.process(store.add_request(TEXT_AT, RequestKind.TEXT))
    assert r.state == RequestState.QUEUED and r.attempts == 1
    assert "Soulseek was not reachable at the time" in r.flag_reason


# Racing a second copy beside a pick that has sent nothing (ideas.md #4). Each peer here is scripted: "stuck"
# sits in the peer's queue until cancelled, "quick" lands after a short wait, "queued" gives up as queued after
# its wait, and "trickle" sends a byte at once and lands late. The race starts after `lossless_race_after_s`,
# set small so these run in real time.
RACE_AFTER_S = 0.05


class RaceProvider(FakeProvider):
    def __init__(self, downloads, files, audio, script: dict[str, tuple[str, float]]):
        super().__init__(downloads, files, audio=audio)
        self.script = script                  # peer -> (behaviour, seconds until it lands or fails)
        self.cancelled_peers: list[str] = []
        self.started = asyncio.Event()
        self.cancelling = asyncio.Event()

    async def download(self, file, *, on_progress=None, **kw):
        self.downloaded.append(file.username)
        if len(self.downloaded) >= 2:
            self.started.set()
        how, after = self.script[file.username]
        try:
            if how == "trickle":
                on_progress(TransferProgress("InProgress", 1, file.size, 10.0, 50))
            else:
                on_progress(TransferProgress("Queued, Remotely", 0, file.size, 0.0, None))
            if how in ("stuck", "slow_cancel"):
                await asyncio.sleep(3600)
            await asyncio.sleep(after)
            if how == "queued":
                raise _queued()
        except asyncio.CancelledError:
            self.cancelled_peers.append(file.username)
            if how == "slow_cancel":                 # dropping it in slskd takes a while
                self.cancelling.set()
                await asyncio.sleep(3600)
            raise
        dest = self.downloads / file.username / file.name     # one folder per peer: no shared derived path
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.audio[file.username], dest)
        on_progress(TransferProgress("InProgress", 10, file.size, 1e6, 700))
        on_progress(TransferProgress("Completed, Succeeded", file.size, file.size, 1e6, 700))
        return dest


def _race_files(*peers: str, **per_peer) -> list[LosslessFile]:
    return [lf(p, path=f"{p}\\02. Astral Projection - Into the Void.flac", queue_length=i, **per_peer.get(p, {}))
            for i, p in enumerate(peers)]


async def _race_case(lenv, files, script, **update):
    settings, store, _, _, _, _ = lenv
    good = lenv[3].audio["a"]
    provider = RaceProvider(settings.slskd_downloads, files, {f.username: good for f in files}, script)
    w = make(lenv, provider=provider,
             settings=settings.model_copy(update={"lossless_race_after_s": RACE_AFTER_S, **update}))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await w.process(rid)
    a = attempt_of(store, rid)
    assert not list(settings.tmp_dir.iterdir()) and not list(settings.slskd_downloads.rglob("*.flac"))
    return r, a, provider


async def test_a_pick_that_sends_nothing_gets_the_next_copy_raced_beside_it(lenv):
    r, a, provider = await _race_case(lenv, _race_files("stuck", "quick"),
                                      {"stuck": ("stuck", 0), "quick": ("quick", 0.05)})
    assert r.state == RequestState.DONE and a.outcome == "filed"
    assert provider.downloaded == ["stuck", "quick"] and provider.cancelled_peers == ["stuck"]
    [race] = _events(a, "race")
    assert (race["pick"], race["peer"], race["stalled_pick"]) == (2, "quick", 1)
    [lost] = _events(a, "race_lost")
    assert (lost["pick"], lost["peer"], lost["had_bytes"]) == (1, "stuck", False)
    # Counted once: one completion, and the attempt's first byte is the kept copy's.
    assert len(_events(a, "completed")) == 1 and a.first_byte_ms == 700


async def test_the_first_pick_is_kept_when_it_lands_first_after_all(lenv):
    _, a, provider = await _race_case(lenv, _race_files("slowq", "stuck"),
                                      {"slowq": ("quick", 0.15), "stuck": ("stuck", 0)})
    assert a.outcome == "filed" and provider.downloaded == ["slowq", "stuck"]
    assert provider.cancelled_peers == ["stuck"]
    [lost] = _events(a, "race_lost")
    assert (lost["pick"], lost["peer"]) == (2, "stuck")


async def test_no_race_while_bytes_are_arriving(lenv):
    """Slow is not stalled: a transfer that has sent anything is left to the too-slow rule."""
    _, a, provider = await _race_case(lenv, _race_files("trickle", "quick"),
                                      {"trickle": ("trickle", 0.15), "quick": ("quick", 0)})
    assert a.outcome == "filed" and provider.downloaded == ["trickle"]
    assert not _events(a, "race") and provider.cancelled_peers == []


@pytest.mark.parametrize("files, why", [
    (_race_files("stuck", "busy", busy={"has_free_slot": False}), "no free slot"),
    (_race_files("stuck", "longer", longer={"length_s": 400}), "a different length"),
    ([lf("stuck", path="Void\\a.flac"), lf("other", path="x\\void\\A.flac", queue_length=1)], "same derived path"),
])
async def test_no_race_without_a_copy_worth_starting(lenv, files, why):
    settings, store, _, _, _, _ = lenv
    script = {f.username: ("queued", 0.15) if f.username == "stuck" else ("quick", 0) for f in files}
    good = lenv[3].audio["a"]
    provider = RaceProvider(settings.slskd_downloads, files, {f.username: good for f in files}, script)
    w = make(lenv, provider=provider, settings=settings.model_copy(update={"lossless_race_after_s": RACE_AFTER_S}))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await w.process(rid)
    a = store.attempts_for_request(rid)[0]
    assert not _events(a, "race"), why
    assert provider.downloaded[0] == "stuck" and provider.cancelled_peers == []


async def test_no_race_when_it_is_switched_off(lenv):
    _, a, provider = await _race_case(lenv, _race_files("slowq", "quick"),
                                      {"slowq": ("quick", 0.15), "quick": ("quick", 0)}, lossless_race_after_s=0)
    assert provider.downloaded == ["slowq"] and not _events(a, "race")


async def test_a_raced_copy_that_fails_leaves_the_first_pick_running(lenv):
    _, a, provider = await _race_case(lenv, _race_files("slowq", "dud"),
                                      {"slowq": ("quick", 0.2), "dud": ("queued", 0)})
    assert a.outcome == "filed" and provider.downloaded == ["slowq", "dud"]
    assert provider.cancelled_peers == [] and not _events(a, "race_lost")
    assert len(_events(a, "completed")) == 1


async def test_only_one_race_per_attempt(lenv):
    """Never more than two transfers for one request: after a race, the next pick runs on its own."""
    _, a, provider = await _race_case(lenv, _race_files("q1", "q2", "q3", "quick"),
                                      {"q1": ("queued", 0.1), "q2": ("queued", 0.1), "q3": ("queued", 0.1),
                                       "quick": ("quick", 0)})
    assert len(_events(a, "race")) == 1
    assert provider.downloaded == ["q1", "q2", "q3", "quick"]
    assert a.outcome == "filed"


async def test_stopping_the_request_mid_race_cancels_both_transfers(lenv):
    settings, store, _, _, _, _ = lenv
    good = lenv[3].audio["a"]
    files = _race_files("stuck", "stuck2")
    provider = RaceProvider(settings.slskd_downloads, files, {f.username: good for f in files},
                            {"stuck": ("stuck", 0), "stuck2": ("stuck", 0)})
    w = make(lenv, provider=provider, settings=settings.model_copy(update={"lossless_race_after_s": RACE_AFTER_S}))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    task = asyncio.create_task(w.process(rid))
    await asyncio.wait_for(provider.started.wait(), timeout=5)
    await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert sorted(provider.cancelled_peers) == ["stuck", "stuck2"]


async def test_stopping_the_request_while_the_loser_is_being_dropped_leaves_no_copy_behind(lenv):
    """The raced copy has landed and the stalled one is being dropped in slskd when the owner stops the
    request: the landed copy goes too, since nothing after this would ever find it."""
    settings, store, _, _, _, _ = lenv
    good = lenv[3].audio["a"]
    files = _race_files("stuck", "quick")
    provider = RaceProvider(settings.slskd_downloads, files, {f.username: good for f in files},
                            {"stuck": ("slow_cancel", 0), "quick": ("quick", 0)})
    w = make(lenv, provider=provider, settings=settings.model_copy(update={"lossless_race_after_s": RACE_AFTER_S}))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    task = asyncio.create_task(w.process(rid))
    await asyncio.wait_for(provider.cancelling.wait(), timeout=5)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert not [p for p in settings.slskd_downloads.rglob("*") if p.is_file()]


class TimesOutProvider(FakeProvider):
    """`silent` peers do what one advertising account did 46 times (2026-11-22): take the pick, sit in
    Requested, and have slskd end the transfer "Completed, TimedOut" with not one byte sent."""

    def __init__(self, *a, silent: set[str], **kw):
        super().__init__(*a, **kw)
        self.silent = silent

    async def download(self, file, *, on_progress=None, **kw):
        if file.username not in self.silent:
            return await super().download(file, on_progress=on_progress, **kw)
        self.downloaded.append(file.username)
        on_progress(TransferProgress("Requested", 0, file.size, 0.0, None))
        on_progress(TransferProgress("Completed, TimedOut", 0, file.size, 0.0, None))
        raise LosslessError("transfer ended Completed, TimedOut", "transfer_failed")


async def test_a_peer_that_sent_nothing_is_picked_after_the_others_on_the_next_request(lenv):
    settings, store, _, _, _, _ = lenv
    good = lenv[3].audio["a"]
    files = [lf("ad", queue_length=0), lf("other", queue_length=4)]
    provider = TimesOutProvider(settings.slskd_downloads, files, audio={"ad": good, "other": good}, silent={"ad"})
    w = make(lenv, provider=provider)
    first = store.add_request(TEXT, RequestKind.TEXT)
    done = await w.process(first)
    assert done.state == RequestState.DONE
    assert provider.downloaded == ["ad", "other"]
    [booked] = _events(attempt_of(store, first), "peer_cooloff")
    assert (booked["peer"], booked["no_sends"]) == ("ad", 1)
    assert set(store.cooling_peers()) == {"ad"}

    provider.downloaded.clear()
    store.get_track(done.track_id).path.unlink()               # the same song again, as a new request
    store.delete_track(done.track_id)
    second = store.add_request(TEXT, RequestKind.TEXT)
    assert (await w.process(second)).state == RequestState.DONE
    assert provider.downloaded == ["other"]                    # the free slot and empty queue no longer win
    a = attempt_of(store, second)
    assert "held back ad (sent nothing lately)" in _events(a, "pick")[0]["summary"]
    assert set(_events(a, "cooling_peers")[0]["peers"]) == {"ad"}


async def test_a_cooling_peer_that_sends_is_forgiven(lenv):
    _, store, _, _, _, _ = lenv
    store.peer_never_sent("a", (3600.0,))
    w = make(lenv)                                            # "a" is the only copy, and it sends
    rid = store.add_request(TEXT, RequestKind.TEXT)
    assert (await w.process(rid)).state == RequestState.DONE
    assert "though it sent nothing lately" in _events(attempt_of(store, rid), "pick")[0]["summary"]
    assert store.cooling_peers() == {}


async def test_a_race_lost_without_a_byte_books_the_peer(lenv):
    _, store, _, _, _, _ = lenv
    _, a, _ = await _race_case(lenv, _race_files("stuck", "quick"),
                               {"stuck": ("stuck", 0), "quick": ("quick", 0.05)})
    assert a.outcome == "filed" and set(store.cooling_peers()) == {"stuck"}


async def test_a_racer_cancelled_because_the_first_pick_landed_is_not_booked(lenv):
    _, store, _, _, _, _ = lenv
    _, a, _ = await _race_case(lenv, _race_files("slowq", "stuck"),
                               {"slowq": ("quick", 0.15), "stuck": ("stuck", 0)})
    assert _events(a, "race_lost")[0]["peer"] == "stuck"
    assert store.cooling_peers() == {}                         # asked moments before: no chance to send


@pytest.mark.parametrize(("outcome", "state", "had_bytes", "booked"), [
    ("queued", "Queued, Remotely", False, True),
    ("first_byte_timeout", None, False, True),
    ("transfer_failed", "Completed, TimedOut", False, True),
    ("transfer_failed", "Completed, Rejected", False, True),
    ("transfer_failed", "Completed, Cancelled", False, False),   # this end's doing
    ("transfer_failed", "InProgress", False, False),              # a move or size check, not the peer
    ("transfer_failed", "Completed, Errored", True, False),       # it did send
    ("transfer_timeout", "InProgress", True, False),
    ("too_slow", "InProgress", True, False),
])
def test_which_failures_say_the_peer_never_sent(outcome, state, had_bytes, booked):
    assert lossless_attempt_mod.never_sent(outcome, state, had_bytes) is booked


async def test_the_pick_runs_off_the_event_loop(lenv, monkeypatch):
    """`pick` reads every peer's file name, and the names are the peer's to choose: the API and the inbox
    must not wait on it. It touches nothing but its arguments, so a worker thread is safe."""
    import threading
    _, store, _, _, _, _ = lenv
    on_loop = []
    real = lossless_attempt_mod.pick

    def spy(*a, **kw):
        on_loop.append(threading.current_thread() is threading.main_thread())
        return real(*a, **kw)

    monkeypatch.setattr(lossless_attempt_mod, "pick", spy)
    w = make(lenv)
    assert (await w.process(store.add_request(TEXT, RequestKind.TEXT))).state == RequestState.DONE
    assert on_loop and not any(on_loop)


async def test_a_peers_name_cannot_forge_a_worker_log_line(lenv, caplog):
    settings, store, _, _, _, _ = lenv
    good = lenv[3].audio["a"]
    evil = "ad\nINFO flackey.worker forged"
    files = [lf(evil, queue_length=0), lf("other", queue_length=4)]
    provider = TimesOutProvider(settings.slskd_downloads, files, audio={evil: good, "other": good}, silent={evil})
    w = make(lenv, provider=provider)
    with caplog.at_level(logging.INFO):
        assert (await w.process(store.add_request(TEXT, RequestKind.TEXT))).state == RequestState.DONE
    named = [r.getMessage() for r in caplog.records if "forged" in r.getMessage()]
    assert named and not any("\n" in m for m in named)


# ---- the bot answers the search and then sends no file ------------------------------------------------------


def _silent_bot(**kw):
    return FakeSource([good_cand()], fetch_error=SourceTimeout("source bot did not send the file", **kw))


def _hours_pass(store, rid, hours=6):
    """Moves the row's own clock back, as if `hours` had gone by since it was written."""
    r = store.get_request(rid)
    asked = r.bot_asked_at and (datetime.fromisoformat(r.bot_asked_at) - timedelta(hours=hours)).isoformat()
    store.update_request(rid, retry_after=None, bot_asked_at=asked)


async def _until_the_long_wait(w, store, rid):
    for _ in range(12):
        r = await w.process(rid)
        assert r.state == RequestState.QUEUED, r.error_message
        if r.flag_reason.startswith("waiting for Soulseek"):
            return r
        store.update_request(rid, retry_after=None)
    raise AssertionError("never reached the long wait")


@pytest.mark.parametrize("miss,why", [
    ("no_pick", "nothing on Soulseek matched this track closely enough"),
    ("transfer_failed", "the people who had it would not send it"),
])
async def test_a_silent_bot_does_not_cost_the_track_its_long_soulseek_wait(lenv, miss, why):
    """Weekly report 2026-12-22, finding 3: 7 of 7 tracks Soulseek missed were given up within hours because the
    bot then never sent the file. A bot that says "not found" leaves the 3 days in place; so must this."""
    _, store, notifier, provider, _, _ = lenv
    provider.files = [lf("a", extension="mp3")] if miss == "no_pick" else [lf("a")]
    provider.download_error = None if miss == "no_pick" else LosslessError("refused", "transfer_failed")
    source = _silent_bot()
    w = make(lenv, source=source)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await _until_the_long_wait(w, store, rid)
    assert store.lossless_outcome(rid)[1] == miss
    assert r.attempts == MAX_ATTEMPTS and r.lossless_retry == 1 and why in r.flag_reason
    assert "12 more looks, one every 6 h" in r.flag_reason
    assert len(source.fetched) == 5                       # the hour of Telegram waits, and no quick ladder on top
    assert sum(m[0].startswith("Waiting for Soulseek") for m in notifier.sent) == 1


async def test_the_bot_is_asked_once_a_day_during_the_long_wait_and_soulseek_on_every_look(lenv):
    _, store, _, provider, _, _ = lenv
    provider.files = [lf("a", extension="mp3")]
    source = _silent_bot()
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await _until_the_long_wait(make(lenv, source=source), store, rid)
    asked, searched, looks = len(source.fetched), len(provider.searches), []
    for look in range(1, worker_mod.LONG_RETRY_TIMES + 1):
        _hours_pass(store, rid)
        before = len(source.fetched)
        r = await make(lenv, source=source).process(rid)     # a new worker each time: a restart changes nothing
        if len(source.fetched) > before:
            looks.append(look)
        assert (r.state == RequestState.ERROR) == (look == worker_mod.LONG_RETRY_TIMES)
    assert looks == [4, 8, 12] and len(source.fetched) == asked + 3
    assert len(provider.searches) >= searched + worker_mod.LONG_RETRY_TIMES
    assert "looked 12 times over 72 h" in r.error_message


async def test_try_again_asks_the_bot_at_once(lenv):
    _, store, _, provider, _, _ = lenv
    provider.files = []
    source = _silent_bot()
    w = make(lenv, source=source)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await _until_the_long_wait(w, store, rid)
    store.update_request(rid, state=RequestState.ERROR)
    await w.retry(rid)
    asked = len(source.fetched)
    r = await w.process(rid)
    assert len(source.fetched) == asked + 1 and r.attempts == 0


async def test_a_failed_lossless_check_late_in_the_wait_neither_ends_it_nor_wakes_the_bot(lenv):
    _, store, _, provider, _, _ = lenv
    provider.files = []
    source = _silent_bot()
    w = make(lenv, source=source)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await _until_the_long_wait(w, store, rid)
    asked = len(source.fetched)
    provider.files, provider.download_error = [lf("a")], LosslessError("not lossless", "verify_failed")
    for look in range(1, 4):
        _hours_pass(store, rid)
        r = await w.process(rid)
        assert store.lossless_outcome(rid)[1] == "verify_failed"
        assert r.state == RequestState.QUEUED and r.attempts == MAX_ATTEMPTS + look
        assert "did not pass the lossless check" in r.flag_reason and len(source.fetched) == asked
    _hours_pass(store, rid)
    source.fetch_error = None                       # the 4th look is a day after the last ask
    r = await w.process(rid)
    assert len(source.fetched) == asked + 1 and r.state == RequestState.DONE
    assert r.bot_outcome is None and r.bot_asked_at is None


async def test_a_failed_lossless_check_on_a_new_track_still_starts_no_long_wait(lenv):
    _, store, _, provider, _, _ = lenv
    provider.files, provider.download_error = [lf("a")], LosslessError("not lossless", "verify_failed")
    w = make(lenv, source=FakeSource(error=SourceNotFound("nope")))
    r = await w.process(store.add_request(TEXT_AT, RequestKind.TEXT))
    assert r.state == RequestState.ERROR


async def test_the_bot_saying_it_does_not_have_the_file_starts_the_days_rest_too(lenv):
    _, store, _, provider, _, _ = lenv
    provider.files = []
    source = FakeSource([good_cand()], fetch_error=SourceNotFound("candidate no longer offered by the source bot",
                                                                  code=BotOutcome.NOT_FOUND))
    w = make(lenv, source=source)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await _until_the_long_wait(w, store, rid)
    assert r.bot_outcome == "not_found" and r.bot_asked_at
    asked, looks = len(source.fetched), []
    for look in range(1, 6):
        _hours_pass(store, rid)
        before = len(source.fetched)
        assert (await w.process(rid)).state == RequestState.QUEUED
        looks += [look] * (len(source.fetched) - before)
    assert looks == [4] and len(source.fetched) == asked + 1


@pytest.mark.parametrize("code,asks", [(BotOutcome.NO_REPLY, 5), (BotOutcome.CONNECTION_LOST, 7)])
async def test_a_new_track_whose_search_the_bot_never_answers_goes_to_soulseek_and_its_long_wait(lenv, code, asks):
    _, store, _, provider, _, _ = lenv
    provider.files = []
    source = FakeSource(error=SourceTimeout("source bot did not answer the search", code=code))
    w = make(lenv, source=source)
    rid = store.add_request(TEXT_AT, RequestKind.TEXT)
    for n in range(1, 5):                           # the hour of Telegram waits comes first, as before
        r = await w.process(rid)
        assert "Telegram trouble" in r.flag_reason and not provider.searches and source.searches == n
        store.update_request(rid, retry_after=None)
    r = await _until_the_long_wait(w, store, rid)
    assert provider.searches and r.attempts == MAX_ATTEMPTS and source.searches == asks


async def test_without_an_artist_and_title_or_soulseek_a_silent_search_still_gives_up(lenv):
    _, store, _, provider, _, _ = lenv
    silent = SourceTimeout("source bot did not answer the search", code=BotOutcome.NO_REPLY)
    for text, providers in (("just some words", [provider]), (TEXT_AT, [])):
        w = make(lenv, source=FakeSource(error=silent), providers=providers)
        rid = store.add_request(text, RequestKind.TEXT)
        for _ in range(4 + MAX_ATTEMPTS):
            r = await w.process(rid)
        assert r.state == RequestState.ERROR and "did not answer the search" in r.error_message
    assert not provider.searches


async def test_a_lost_connection_is_not_an_ask_and_keeps_its_quick_retries(lenv):
    _, store, _, provider, _, _ = lenv
    provider.files = []
    source = _silent_bot(code=BotOutcome.CONNECTION_LOST)
    w = make(lenv, source=source)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    r = await _until_the_long_wait(w, store, rid)
    assert r.bot_asked_at is None and r.bot_outcome == "connection_lost"
    _hours_pass(store, rid)
    asked = len(source.fetched)
    r = await w.process(rid)
    assert len(source.fetched) == asked + 1 and "Telegram trouble" in r.flag_reason


async def test_a_bot_that_does_not_answer_the_search_does_not_end_the_long_wait(lenv):
    """A request on its own words, already waiting for Soulseek: the look is spent on Soulseek either way."""
    _, store, _, provider, _, _ = lenv
    provider.files = []
    source = FakeSource(error=SourceTimeout("source bot did not answer the search", code=BotOutcome.NO_REPLY))
    w = make(lenv, source=source)
    rid = store.add_request(TEXT_AT, RequestKind.TEXT)
    aid = store.add_attempt(rid, "soulseek", TEXT_AT)
    store.update_attempt(aid, outcome="no_pick")
    store.update_request(rid, attempts=MAX_ATTEMPTS, lossless_retry=1)
    for look in range(1, 6):
        r = await w.process(rid)
        assert r.state == RequestState.QUEUED and r.attempts == MAX_ATTEMPTS + look
        assert len(provider.searches) >= look and r.flag_reason.startswith("waiting for Soulseek")
        _hours_pass(store, rid)
    assert source.searches == 2                                # looks 1 and 5


async def test_without_soulseek_a_silent_bot_still_gives_up(lenv):
    _, store, _, _, _, _ = lenv
    w = make(lenv, source=_silent_bot(), providers=[])
    rid = store.add_request(TEXT, RequestKind.TEXT)
    for _ in range(4 + MAX_ATTEMPTS):
        r = await w.process(rid)
    assert r.state == RequestState.ERROR and "source bot did not send the file" in r.error_message


async def test_a_track_stopped_during_the_long_wait_or_while_the_bot_is_asked_stays_stopped(lenv):
    _, store, _, provider, _, _ = lenv
    provider.files = []
    source = _silent_bot()
    w = make(lenv, source=source)
    rid = store.add_request(TEXT, RequestKind.TEXT)
    await _until_the_long_wait(w, store, rid)
    await w.cancel(rid)
    _hours_pass(store, rid, 48)
    w._start_due()
    assert not w._tasks and store.get_request(rid).state == RequestState.CANCELLED

    asking = asyncio.Event()

    async def fetch(cand, dest):
        asking.set()
        await asyncio.sleep(60)

    source.fetch = fetch
    rid = store.add_request(TEXT, RequestKind.TEXT)
    w._start_due()
    task = w._tasks[rid]
    await asyncio.wait_for(asking.wait(), 10)
    await w.cancel(rid)
    await asyncio.wait({task}, timeout=10)
    assert store.get_request(rid).state == RequestState.CANCELLED


async def test_a_track_filed_meanwhile_is_not_downloaded_again_by_the_long_wait(lenv):
    _, store, _, provider, _, _ = lenv
    provider.files = []
    source = _silent_bot()
    w = make(lenv, source=source)
    waiting = store.add_request(TEXT, RequestKind.TEXT)
    await _until_the_long_wait(w, store, waiting)
    source.fetch_error = None
    assert (await w.process(store.add_request(TEXT, RequestKind.TEXT))).state == RequestState.DONE
    asked, searched = len(source.fetched), len(provider.searches)
    _hours_pass(store, waiting, 24)
    assert (await w.process(waiting)).state == RequestState.DUPLICATE
    assert (len(source.fetched), len(provider.searches)) == (asked, searched)


async def test_the_bots_words_go_to_the_log_and_only_the_code_to_the_row(lenv, caplog):
    _, store, notifier, provider, _, _ = lenv
    provider.files = []
    w = make(lenv, source=_silent_bot(code=BotOutcome.RATE_LIMITED, reply="Hi Eyal,\nlimit reached"))
    rid = store.add_request(TEXT, RequestKind.TEXT)
    with caplog.at_level("INFO"):
        r = await w.process(rid)
    assert r.bot_outcome == "rate_limited" and r.bot_asked_at
    line = next(m for m in caplog.messages if "bot reply" in m)
    assert line.startswith(f"req#{rid}: ") and line.endswith("(rate_limited): source bot did not send the file; "
                                                             "bot reply: Hi Eyal, limit reached")
    assert "Eyal" not in str(vars(r)) and "Eyal" not in str(notifier.sent)
