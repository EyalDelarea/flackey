"""The audio the owner actually asked for, as fingerprints (issue #67). For a YouTube request that is the
video itself: it needs no Deezer id and no Beatport record, and it exists for every such request. The
Deezer 30 s preview is the reference for requests with no audio of their own (text, Spotify). Above
`youtube`, `verify` and `fingerprint` in the import layers because it needs all three; the worker and
the sweep are its callers."""
from __future__ import annotations

import asyncio
import logging
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import httpx

from .deezer import DeezerError, parse_track_json
from .fingerprint import (
    FPS,
    SUBFRAME_TRIMS_S,
    AcousticReference,
    FingerprintError,
    compare,
    fingerprint,
)
from .match import candidate_query, decide, same_credit, same_length, same_title
from .models import Candidate, is_original
from .verify import VerifyError, probe
from .youtube import fetch_audio, video_id

log = logging.getLogger(__name__)

EXCERPT_S = 30.0          # the Deezer preview's shape; `compare` needs the needle shorter than the hay
DEEZER_TRACK = "https://api.deezer.com/track/{id}"
DEEZER_SEARCH = "https://api.deezer.com/search"
LOOKUP_SOURCE = "deezer_api"
LOOKUP_LIMIT = 10
DEEZER_TRIES = 3
# Previews tried per request: the bot's menu is text-ordered, so the record is in the first few.
IDENTIFY_MAX = 5
# The shortest preview a picked file is checked against, about 27 s of audio; a normal one gives 221 frames.
# Measured 2026-12-28 on 34 unrelated Deezer previews, every pair, at the 0.79 the check passes at: up to 0.93
# with 24 to 96 frames, 0.80 with 140, 0.77 with 160 and 0.75 with 200. The closest were two techno tracks.
MIN_PREVIEW_FRAMES = 200
PREVIEWS_MAX = 3          # Deezer often has one recording on several albums
NO_MATCHING_PREVIEW = "No matching preview was found, so the recording wasn't checked."
# A 30 s preview is ~0.5 MB of 128 kbps MP3; ten times that is still nothing, and no more is ever read.
MAX_PREVIEW_BYTES = 5 * 1024 * 1024


def _needles(path: Path, start_s: float, length_s: float | None) -> list[list[int]]:
    return [fingerprint(path, start_s + trim, length_s) for trim in SUBFRAME_TRIMS_S]


async def youtube_reference(url: str, tmp_dir: Path, *, duration_s: float | None = None) -> AcousticReference:
    """Fetch the video's audio, fingerprint all of it and EXCERPT_S from its middle at each sub-frame trim,
    delete the audio. Raises YouTubeError (fetch) or FingerprintError (ffmpeg, fpcalc, unreadable audio)."""
    audio = await fetch_audio(url, tmp_dir)
    try:
        length = float(duration_s) if duration_s else await asyncio.to_thread(_length_s, audio)
        start = max((length - EXCERPT_S) / 2, 0.0)
        full = await asyncio.to_thread(fingerprint, audio)
        needles = await asyncio.to_thread(_needles, audio, start, EXCERPT_S)
    finally:
        audio.unlink(missing_ok=True)
    return AcousticReference("youtube", video_id(url), needles, full, round(start, 3), EXCERPT_S)


def _length_s(audio: Path) -> float:
    try:
        return probe(audio).duration_s
    except VerifyError as e:
        raise FingerprintError(f"cannot read the audio's length: {e}") from e


async def _track_json(deezer_id: int, http: httpx.AsyncClient) -> dict:
    last = "no response"
    for i in range(DEEZER_TRIES):
        try:
            r = await http.get(DEEZER_TRACK.format(id=deezer_id), timeout=20)
        except httpx.HTTPError as e:
            last = type(e).__name__
        else:
            if r.status_code == 200:
                body = r.json()
                if "error" in body:
                    # A refusal (its quota above all) comes back as a 200 with an error body. Read as "no
                    # preview" it would say something about the record that is only true of the moment.
                    raise FingerprintError(f"deezer lookup failed: {body['error']}")
                return body
            last = f"deezer http {r.status_code}"
            if r.status_code < 500:
                break
        if i < DEEZER_TRIES - 1:
            await asyncio.sleep(0)
    raise FingerprintError(last)


async def _preview_url(deezer_id: int, http: httpx.AsyncClient) -> str | None:
    return (await _track_json(deezer_id, http)).get("preview") or None


def _is_mp3(head: bytes) -> bool:
    """An ID3v2 tag, or an MPEG audio frame sync (eleven set bits) where the audio starts directly."""
    return head.startswith(b"ID3") or (len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0)


async def _download_preview(url: str, http: httpx.AsyncClient) -> bytes:
    """The preview's bytes, streamed and abandoned at MAX_PREVIEW_BYTES. The URL is lifted from Deezer's
    JSON and the body goes to ffmpeg and fpcalc, so it must be https (before and after any redirect) and
    look like an MP3 before anything is written."""
    if urlparse(url).scheme != "https":
        raise FingerprintError("preview url is not https")
    try:
        async with http.stream("GET", url, timeout=30, follow_redirects=True) as r:
            if r.url.scheme != "https":
                raise FingerprintError("preview redirected away from https")
            if r.status_code != 200:
                raise FingerprintError(f"preview download http {r.status_code}")
            body = await _read_capped(r)
    except httpx.HTTPError as e:
        raise FingerprintError(f"preview download {type(e).__name__}") from e
    if not body:
        raise FingerprintError("preview download http 200")   # the message an empty body always had
    if not _is_mp3(body[:3]):
        raise FingerprintError("preview is not an MP3")
    return body


async def _read_capped(r: httpx.Response) -> bytes:
    """The body, refused the moment it passes MAX_PREVIEW_BYTES; the rest is never pulled off the socket."""
    too_big = FingerprintError(f"preview is larger than {MAX_PREVIEW_BYTES} bytes")
    declared = r.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_PREVIEW_BYTES:
        raise too_big
    body = bytearray()
    async for block in r.aiter_bytes():
        body += block
        if len(body) > MAX_PREVIEW_BYTES:
            raise too_big
    return bytes(body)


async def deezer_needles(deezer_id: int, http: httpx.AsyncClient, tmp_dir: Path, *,
                         cpu: AbstractAsyncContextManager | None = None) -> list[list[int]]:
    """The Deezer preview at each sub-frame trim. Unique file name per call: two requests for one
    recording can be here at once. Raises FingerprintError when Deezer has no preview or the download
    fails. `cpu`, when given (a semaphore, or anything held the same way), is held around fpcalc only, not
    around the downloads."""
    return await _preview_needles(await _preview_url(deezer_id, http), deezer_id, http, tmp_dir, cpu)


async def _preview_needles(url: str | None, deezer_id: int, http: httpx.AsyncClient, tmp_dir: Path,
                           cpu: AbstractAsyncContextManager | None, min_frames: int = 0) -> list[list[int]]:
    """`deezer_needles`, once the preview's address is known."""
    if not url:
        raise NoPreview("deezer has no preview for this track")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    preview = tmp_dir / f"preview-{deezer_id}-{uuid4().hex[:8]}.mp3"
    try:
        preview.write_bytes(await _download_preview(url, http))
        # No length bound: the preview is already 30 s, and asking ffmpeg to cut it would re-encode the
        # trim-0 needle that today's check reads straight off the file.
        async with cpu or nullcontext():
            needles = await _to_thread_settled(_needles, preview, 0.0, None)
            if min(len(n) for n in needles) < min_frames:
                # The download was whole, or httpx would have refused it. So either this is all Deezer has, which
                # no other try would change, or it is longer than what could be read of it, which one may.
                if await _to_thread_settled(_length_s, preview) * FPS >= min_frames + FPS * 3:
                    raise FingerprintError("the preview could not be read to its end")
                raise NoPreview("the preview is too short to tell tracks apart")
            return needles
    finally:
        preview.unlink(missing_ok=True)


async def _to_thread_settled(fn, *args):
    """`asyncio.to_thread`, except that a cancelled caller still waits for the thread to finish. A thread
    cannot be stopped: without this a cancel released the CPU slot while fpcalc kept running, and deleted
    the preview from under it (which Windows refuses outright)."""
    task = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait([task])
        raise


async def deezer_reference(deezer_id: int, http: httpx.AsyncClient, tmp_dir: Path) -> AcousticReference:
    """The Deezer preview as the reference, for a request that has no audio of its own."""
    needles = await deezer_needles(deezer_id, http, tmp_dir)
    return AcousticReference("deezer", str(deezer_id), needles, needles[0], 0.0, EXCERPT_S)


class NoPreview(FingerprintError):
    """Deezer answered, and has no preview for the track: a fact about the record, not a failed lookup."""


class DeezerSearchError(Exception):
    """Deezer's public search did not answer, or answered with something that is not a result list."""


async def search_deezer(text: str, http: httpx.AsyncClient, *, limit: int = LOOKUP_LIMIT) -> list[Candidate]:
    """Deezer's public text search as candidates, in Deezer's own order, keeping only the records with a
    preview -- the only ones that can be checked against audio. One request, no retries: every caller has
    another way on without it. Raises DeezerSearchError."""
    try:
        r = await http.get(DEEZER_SEARCH, params={"q": text, "limit": limit}, timeout=20)
        if r.status_code != 200:              # not `raise_for_status`: its message has the address, with the name in it
            raise DeezerError(f"deezer http {r.status_code}")
        body = r.json()
        if "error" in body:
            # Deezer answers a refused search -- its quota above all -- with a 200 and an error body. Read
            # as "no results" it would count as a reading that found nothing.
            raise DeezerError(str(body["error"]))
        found = [parse_track_json(item) for item in body.get("data") or []]
    except (httpx.HTTPError, DeezerError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise DeezerSearchError(str(e) or type(e).__name__) from e
    return [Candidate(source=LOOKUP_SOURCE, source_ref=f"deezer:{t.id}", artist=t.artist, title=t.title,
                      mix_name=t.title_version, duration_s=t.duration_s or None, deezer_id=t.id, isrc=t.isrc, rank=i,
                      release_date=t.release_date, album=t.album)
            for i, t in enumerate(found) if t.preview_url]


async def find_deezer_record(cand: Candidate, http: httpx.AsyncClient) -> tuple[int | None, str]:
    """A Deezer id for the recording `cand` describes, from Deezer's public API, which needs no account.
    This is what gives a request with no audio of its own (a Spotify link, typed text) a reference when the
    Telegram bot -- until now the only way to a Deezer id -- is switched off or found nothing.

    The ISRC first: it names one recording, so Deezer's record for it is the right preview by definition.
    Otherwise a text search, and a result counts only when `decide` would have taken it from the bot:
    the requested version, and a length within the scoring's tolerance. A wrong record cannot file a wrong
    file on its own -- the fingerprint still has to find its preview inside the download -- but a remix's
    preview would vouch for a remix, so the version rule is the one that matters here. Never raises: the
    reason comes back instead, for the attempt row."""
    if cand.isrc:
        try:
            r = await http.get(DEEZER_TRACK.format(id=f"isrc:{cand.isrc}"), timeout=20)
            if r.status_code == 200:
                return parse_track_json(r.json()).id, f"deezer:isrc:{cand.isrc}"
        except (httpx.HTTPError, DeezerError, ValueError, KeyError) as e:
            log.info("deezer lookup: isrc %s: %s", cand.isrc, e or type(e).__name__)
    want = candidate_query(cand)
    try:
        cands = await search_deezer(want.search_text(), http)
    except DeezerSearchError as e:
        return None, f"deezer search failed: {e}"
    if not cands:
        return None, f"deezer has no previewable record for '{want.search_text()}'"
    decision = decide(want, cands, None)
    if not decision.auto or decision.chosen is None:
        return None, f"no deezer record is this recording: {decision.reason}"
    return decision.chosen.deezer_id, f"deezer:{decision.chosen.deezer_id} by search, {decision.reason}"


@dataclass(frozen=True)
class PreviewLookup:
    """A preview to check a recording against, or why there is none. `unavailable` is the difference between
    "Deezer has none" and "nobody could say now": only the first may be taken as an answer."""
    reference: AcousticReference | None
    reason: str
    unavailable: bool = False


async def preview_reference(cand: Candidate, http: httpx.AsyncClient, tmp_dir: Path, *,
                            cpu: AbstractAsyncContextManager | None = None) -> PreviewLookup:
    """The Deezer preview of the track `cand` describes, for a file nothing else vouches for: the record has to
    agree in artist, title, version and length, each on its own (`match.same_title`), and its preview has to be
    long enough to tell tracks apart. Never raises for a lookup that failed."""
    asked = f"{cand.artist} {cand.title}" + (f" {cand.mix_name}" if cand.mix_name and not is_original(cand.mix_name)
                                             else "")
    try:
        found = await search_deezer(asked, http)
    except DeezerSearchError as e:
        return PreviewLookup(None, f"deezer search failed: {e}", unavailable=True)
    records = [c for c in found if same_title(cand.title, cand.mix_name, c.title, c.mix_name)
               and same_length(cand.duration_s, c.duration_s)]
    records.sort(key=lambda c: abs((c.duration_s or 0) - (cand.duration_s or 0)))      # Deezer's order breaks ties
    failed = None
    for c in records[:PREVIEWS_MAX]:
        try:
            # The full record: the search leaves out the other artists, and can leave out the version
            track = await _track_json(c.deezer_id, http)
            others = [str(a.get("name") or "") for a in track.get("contributors") or [] if isinstance(a, dict)]
            if not (same_credit(cand.artist, c.artist, others, loose=bool(cand.duration_s and c.duration_s))
                    and same_title(cand.title, cand.mix_name, str(track.get("title") or c.title), c.mix_name)):
                continue
            needles = await _preview_needles(track.get("preview"), c.deezer_id, http, tmp_dir, cpu, MIN_PREVIEW_FRAMES)
        except NoPreview as e:
            log.info("deezer:%s is no use as a reference: %s", c.deezer_id, e)
        except (FingerprintError, OSError, ValueError) as e:
            failed = f"deezer:{c.deezer_id}: {e or type(e).__name__}"
        else:
            return PreviewLookup(AcousticReference("deezer", str(c.deezer_id), needles, needles[0], 0.0, EXCERPT_S),
                                 f"deezer:{c.deezer_id}")
    if failed:
        return PreviewLookup(None, failed, unavailable=True)
    return PreviewLookup(None, NO_MATCHING_PREVIEW)


@dataclass(frozen=True)
class Identification:
    """Which Deezer record the request's own audio says it is (issue #68)."""
    chosen: Candidate | None
    score: float | None
    tried: list[tuple[int, float | None]]   # (deezer_id, best score; None when the preview could not be fetched)
    reason: str


async def identify_record(reference: AcousticReference, cands: list[Candidate], http: httpx.AsyncClient,
                          tmp_dir: Path, *, minimum: float, limit: int = IDENTIFY_MAX,
                          cpu: AbstractAsyncContextManager | None = None) -> Identification:
    """Which Deezer candidate is the recording the owner pointed at (issue #68): the first whose 30 s preview
    is found inside the reference's full fingerprint at or above `minimum`. The preview is the needle and
    the reference's full fingerprint is the hay -- the other way round `compare` would return 0.0 for
    everything, because a 30 s needle cannot hold a whole track. Candidates are tried in the order given
    (text score, best first). A text score never overrules this: a candidate whose preview does not match is
    not the track, however its title reads. Never raises; a preview that cannot be fetched counts as tried
    with no score."""
    tried: list[tuple[int, float | None]] = []
    for cand in [c for c in cands if c.deezer_id][:limit]:
        try:
            needles = await deezer_needles(cand.deezer_id, http, tmp_dir, cpu=cpu)
            score = round(max(compare(n, reference.full)[0] for n in needles), 3)
        except FingerprintError as e:
            log.info("identify: deezer:%d preview unavailable: %s", cand.deezer_id, e)
            tried.append((cand.deezer_id, None))
            continue
        except Exception:
            # Identification must never sink a request: an unforeseen failure here is one preview missing,
            # not a verdict about the recording.
            log.exception("identify: deezer:%d could not be compared", cand.deezer_id)
            tried.append((cand.deezer_id, None))
            continue
        tried.append((cand.deezer_id, score))
        if score >= minimum:
            return Identification(cand, score, tried,
                                  f"deezer:{cand.deezer_id} preview matches the video, score {score:.2f}")
    # Three different silences, and the owner acts on each differently: nothing to ask (no Deezer record at
    # all -- true of 33 tracks in the library), nobody answered (every preview failed to download), or the
    # audio answered no. Only the last is a verdict about the recording.
    if not tried:
        return Identification(None, None, tried, "no Deezer record to check the video against")
    if all(s is None for _, s in tried):
        return Identification(None, None, tried,
                              f"none of the {len(tried)} Deezer previews could be fetched")
    return Identification(None, None, tried, f"none of {len(tried)} Deezer previews is the video's recording")
