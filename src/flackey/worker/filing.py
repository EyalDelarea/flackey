"""Verify the lossy copy, file a track into the library, keep a refused copy, and upgrade a filed
track to a lossless one."""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

from ..catalog import DURATION_SLACK_S, is_remaster, with_original_date
from ..deezer import DeezerTrack, track_by_isrc
from ..export import write_playlist
from ..fingerprint import FPS, AcousticReference, FingerprintResult
from ..library import file_track, final_path, missing_drive_soon, refile_path
from ..models import Candidate, CatalogTrack, Request, RequestState, Track, Verdict, edge_text
from ..tag import tags_as_arrived, write_tags
from ..tag_lookup import fill_missing
from ..verify import ToolMissing, VerifyError, summary, verify
from ..version import (
    EXTENDED,
    VersionCheck,
    check_version,
    extended_mix_name,
    split_version,
    wants_extended,
)
from . import usage
from .extended import OFFER
from .policy import MAX_ATTEMPTS
from .records import Acoustic, LosslessHit, _fallback_catalog, _mmss, format_line, query_candidate

log = logging.getLogger(__name__)
# How long a failed Deezer ISRC lookup stands before the next track with that ISRC asks again.
ISRC_RETRY_AFTER_S = 600
# A track waiting for the drive that failed to file for another reason (a full disk) is tried again after this
DRIVE_WAIT_RETRY_S = 600


def _same_length(duration_s: int | None, catalog: CatalogTrack) -> bool:
    """A Deezer record is the same cut as a stored record only at the same length, give or take a few
    seconds of encoding slack. Unknown on either side is not the same."""
    return (duration_s is not None and duration_s > 0 and catalog.duration_s is not None
            and abs(duration_s - catalog.duration_s) <= DURATION_SLACK_S)


def as_filed(catalog: CatalogTrack, hit: LosslessHit | None) -> CatalogTrack:
    """The record as the file in hand is it. A lossless copy can be another cut of the record it was found
    for -- the extended mix of a radio edit -- and is then filed as that: under the name the file gives its
    cut ("Club Mix", "X Extended Remix"), else "Extended Mix", at its own length, without the radio edit's
    ISRC (issue #187; it used to be filed as the radio edit, at the radio edit's length). A copy of the
    record's own cut is filed as the record, length included, as before. Never saved back: the record is
    shared."""
    if hit is None or hit.cut != EXTENDED or split_version(catalog.mix_name).cut:
        return catalog
    probed = round(hit.duration_s) if hit.duration_s else None
    return dataclasses.replace(catalog, mix_name=hit.cut_name or extended_mix_name(catalog.mix_name), isrc=None,
                               duration_ms=probed * 1000 if probed else None)


@dataclasses.dataclass
class Filing:
    """What filing a checked, tagged file still has to write once the file is in the library: everything
    `_file_now` does. Plain data, so a track kept while the library's drive is unplugged is filed after a
    restart exactly as it would have been at once."""
    catalog: dict             # the CatalogTrack the file is tagged with; its name and folder come from it
    ext: str
    track: dict               # `Store.add_track`'s fields, less the path, the size and the request
    evidence: list            # [kind, value] pairs, in the order they are written
    found: str | None         # "artist – title" for the owner's found-notification, or None
    message: str              # the Done line

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> Filing:
        return cls(catalog=d["catalog"], ext=d["ext"], track=d["track"], evidence=d.get("evidence") or [],
                   found=d.get("found"), message=d.get("message") or "")

    def catalog_track(self) -> CatalogTrack:
        names = {f.name for f in dataclasses.fields(CatalogTrack)}
        return CatalogTrack(**{k: v for k, v in self.catalog.items() if k in names})


def _evidence_pairs(fp: FingerprintResult, hit: LosslessHit | None) -> list[tuple[str, dict]]:
    """What the filed file was checked against. `source` names the peer and the attempt behind it, so it
    only exists for a lossless hit; the recording check is recorded for the lossy copy too, because since
    issue #68 that copy is fingerprinted as well and the owner should be able to see it."""
    out: list[tuple[str, dict]] = []
    if hit is not None:
        out.append(("source", {"provider": hit.provider, "source_fmt": hit.source_fmt,
                               "attempt_id": hit.attempt_id}))
    out.append(("recording_match", {"status": fp.status, "score": fp.score, "offset_s": fp.offset_s,
                                    "reference": fp.reference, "reason": fp.reason}))
    if fp.track:
        out.append(("fingerprint", {"frames": fp.track, "fps": FPS}))
    return out


class FilingMixin:
    """Part of `Worker`, which supplies the state these methods read."""

    def _prefers_extended(self, req: Request, mix_name: str | None) -> bool:
        """The owner prefers extended mixes, and this request can be answered with one: it names no version
        that rules one out (an extended mix already, a remaster), and nor does the record (issue #187)."""
        return (self.settings.prefer_extended and wants_extended(req.query_version)
                and wants_extended(mix_name))

    async def accept_rejection(self, request_id: int) -> Request:
        """"Keep it anyway" on a refused track: the recording check's (issue #92) or the quality check's
        (issue #97).

        Both are verdicts an ear can overturn. `fingerprint_check` answers "is this the same recording as
        the reference" with a number, and a number needs a floor; below it the pipeline must refuse, because
        the alternative is filing whatever a search happened to return. But on older music the floor is
        genuinely wrong sometimes -- a remaster, a re-press, a different mix of the same take -- and the
        only instrument that can tell is the owner's ear. The quality check is the same kind of answer: a
        sharp edge in the spectrum is consistent with a lossy source, and a resampler or a mastering filter
        can draw one too. So the refused file is kept (see `_keep_rejected`), the row plays it, and this
        files those same bytes: not a fresh search that might land on a different copy, but the copy they
        listened to.

        The check that refused it is re-run rather than skipped. It will fail again -- these are the same
        bytes -- and that is the point: the track is filed carrying the failure (a `recording_match` row
        saying `failed` and at what score, or a `quality_check` row with the reason and an "unverified" comment
        tag), so the library's own record says this one was kept on the owner's say-so rather than claiming it
        passed. The *other* check still has to pass: overruling one verdict is not overruling both, and a
        copy refused on quality was never fingerprinted at all.

        The rejection row itself stays. It is what happened, it is the handle `unlink_spectrogram` deletes
        the PNG by, and with the request now DONE no page draws it. Only `audio_path` is cleared, because
        the file it pointed at has moved into the library."""
        req = self.store.get_request(request_id)
        if self.store.picked_file(request_id) is not None:
            # A picked file has its own rules: it must have been listened to, it may have no recording check to
            # pass, and this would look its tags up as if it had.
            return await self.keep_held_pick(request_id)
        if req.state != RequestState.REJECTED:
            raise ValueError(f"request {request_id} is {req.state.value}; only a rejected track can be kept anyway")
        rejection = self.store.get_rejection_for_request(request_id)
        if rejection is None or not rejection.audio_path:
            raise ValueError("no copy of this track was kept, so there is nothing to keep; paste the link "
                             "again to search afresh")
        kept = Path(rejection.audio_path)
        if not kept.exists():
            self.store.clear_rejection_audio(rejection.id)
            raise ValueError("the copy of this track is no longer on disk")
        overruling_quality = rejection.kind != "different_recording"
        if overruling_quality and not rejection.cutoff_hz:
            # Only a spectral refusal is ever kept; one without a cutoff was refused on a measured fact
            # (bitrate, format), which no ear overturns.
            raise ValueError("this copy was refused on its bitrate or format, which cannot be kept anyway")
        cand = (self.store.get_candidate(req.chosen_candidate_id) if req.chosen_candidate_id
                else query_candidate(req.query(), req.id))
        catalog = self.store.get_catalog_track(req.catalog_track_id) if req.catalog_track_id else None
        # Into tmp_dir first: `write_tags` and `file_track` both work on the file in place, and the kept
        # copy must not be the thing that is tagged and moved -- a duplicate or a failure part-way would
        # otherwise leave the row pointing at a file that has been edited or is gone.
        self.settings.tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.settings.tmp_dir / f"req{req.id}-accepted{kept.suffix}"
        shutil.copy2(kept, tmp)
        try:
            async with self._cpu:
                verdict = await asyncio.to_thread(verify, tmp, self.settings.spectrogram_dir,
                                                  f"req{req.id}-accepted", self.settings.verification_rule)
            if not verdict.passed and not overruling_quality:
                # It passed the spectral check the first time round, so this is a file that has changed
                # under us. Filing it would put a copy in the library that no check ever vouched for.
                raise ValueError(f"the kept copy no longer passes the quality check: {verdict.reason}")
            stored = self.store.get_reference(req.id)
            fp = None
            if stored is not None:
                fp = await self._fingerprint(tmp, AcousticReference.from_dict(stored))
            if overruling_quality and fp is not None and fp.status == "failed":
                # Never checked before -- the quality check stopped it first -- and it fails now. The owner
                # listened for quality, not for which take this is, so this is news to them, not a verdict
                # they have already overruled.
                raise ValueError(f"this copy is also a different recording ({fp.reason}), so it was not filed")
            if overruling_quality and (fp is None or fp.status != "matched"):
                # Nothing vouched for it either: no stored reference, or fpcalc missing. Filing it would put a
                # track in the library that no check of any kind passed, which the pipeline itself never does
                # (spec §6). The copy stays, so the same button works once the check can run.
                why = fp.reason if fp is not None else "no acoustic reference for this request"
                raise ValueError(f"the recording could not be checked acoustically ({why}), so it was not "
                                 "filed. Press Keep it anyway again once it can be checked")
            await self._file_track(req, cand, catalog, tmp, verdict, fp, None, self.source.name, None)
        finally:
            tmp.unlink(missing_ok=True)   # gone already when file_track moved it; garbage otherwise
        self.store.clear_rejection_audio(rejection.id)
        kept.unlink(missing_ok=True)
        return self.store.get_request(request_id)


    async def _verify_and_file(self, req: Request, cand: Candidate, catalog: CatalogTrack | None, tmp: Path,
                               hit: LosslessHit | None = None, acoustic: Acoustic | None = None) -> None:
        if hit is None:
            self._set_state(req, RequestState.VERIFYING)
            # ffprobe plus two ffmpeg passes take seconds on a 7-minute file: keep the event loop
            # (inbox bot, API) free
            damaged = None
            async with self._cpu:
                timer = usage.Timer()
                try:
                    verdict = await asyncio.to_thread(verify, tmp, self.settings.spectrogram_dir,
                                                      f"req{req.id}-{tmp.stem}", self.settings.verification_rule)
                except ToolMissing:
                    raise
                except VerifyError as e:
                    damaged = e
            if damaged is not None:
                # A transfer cut short, or a file that is not audio at all (ENG-8): another download may well
                # arrive whole, so this goes up the retry ladder like a bot timeout does, instead of ending in
                # `error` with ffmpeg's own words for the owner to read.
                log.warning("req#%d: the file the bot sent could not be read: %s", req.id, damaged)
                usage.failure_reason(req.id, "damaged")
                await self._retry_or_fail(req, "the file the bot sent was damaged")
                return
            usage.quality_check(req.id, verdict, summary(verdict.analysis), route="telegram",
                                rule=self.settings.verification_rule, run_s=timer.s())
            if not verdict.passed:
                # A spectral refusal is kept, not deleted, like the different recording below (issue #97). It
                # used to be thrown away on the theory that "an MP3 wearing a FLAC extension is a fact about
                # the file"; a sharp edge is evidence of a lossy source, not proof -- a resampler or a
                # mastering lowpass draws one too -- and the bytes are already here, so the owner gets to hear
                # them and overrule. Only that one: a bitrate under the floor or a format Flackey cannot file
                # is a measured fact with nothing to listen for, and those verdicts never reach the spectrum,
                # which is how they are told apart -- they carry no cutoff.
                kept = self._keep_rejected(req, tmp) if verdict.cutoff_hz else None
                self.store.add_rejection(req.id, verdict.reason, verdict.bitrate_kbps, verdict.cutoff_hz,
                                         verdict.spectrogram_path, audio_path=kept,
                                         analysis=summary(verdict.analysis))
                usage.failure_reason(req.id, "quality_reject")
                self._set_state(req, RequestState.REJECTED)
                log.info("req#%d rejected: %s", req.id, verdict.reason)
                tail = "\nYou can listen to it in the app and keep it anyway." if kept else ""
                await self.notifier.send(f"Rejected: {cand.artist} – {cand.title}\n{verdict.reason}{tail}")
                return
            # The lossy copy is checked against the same reference, at the same threshold, as a peer's
            # file (spec §7). It used to be filed on the spectral check alone -- which says the audio is
            # really 320 kbps, and nothing at all about it being the recording that was asked for. This is
            # the last path that could file a track no fingerprint vouched for.
            fp = await self._fingerprint(tmp, acoustic.reference if acoustic else None,
                                         missing=acoustic.missing if acoustic else "")
            log.info("req#%d lossy copy fingerprint: %s %s", req.id, fp.status, fp.reason)
            if fp.status == "failed":
                reason = f"a different recording: {fp.reason}"
                # Kept, not deleted -- the one verdict an ear can overturn (issue #92). The check says this
                # audio is genuine and is not the recording that was asked for, and on older music that can
                # be true and still be the copy the owner wants: a remaster, a re-press, a different mix of
                # the same take all score below the floor. So the file is moved out of `tmp` before the
                # `finally` that deletes it, the row plays it, and "Keep it anyway" files these very bytes.
                kept = self._keep_rejected(req, tmp)
                # No cutoff on this one. This branch is only reached with `verdict.passed` already true, so
                # `verdict.cutoff_hz` here is a *healthy* number -- and the page turns any cutoff it is given
                # into "consistent with a copy blown up from a smaller file", which would tell the owner a
                # genuine 320 kbps file is a fake and quote a frequency that is fine as the proof. What this
                # file failed is the fingerprint, so the row says so in `kind` and carries no spectral
                # evidence it did not fail on. The spectrogram stays: it is a true picture of the audio, and
                # the rejection row is the only handle `unlink_spectrogram` has for deleting the PNG later.
                self.store.add_rejection(req.id, reason, verdict.bitrate_kbps, None,
                                         verdict.spectrogram_path, kind="different_recording",
                                         audio_path=kept)
                usage.failure_reason(req.id, "fingerprint_mismatch")
                self._set_state(req, RequestState.REJECTED)
                tail = "\nYou can listen to it in the app and keep it anyway." if kept else ""
                await self.notifier.send(f"Rejected: {cand.artist} – {cand.title}\n{reason}{tail}")
                return
            if fp.status == "skipped":
                # Nothing to check against, so nothing to file on, and nothing a retry would change on its
                # own: the owner is told what is missing and the row waits for them (spec §6).
                reason = (f"the recording could not be checked acoustically ({fp.reason}). "
                          "Try again once it can be checked")
                usage.failure_reason(req.id, "fingerprint_unavailable")
                self._set_state(req, RequestState.ERROR, attempts=req.attempts + 1, error_message=reason)
                await self.notifier.send(f"Could not verify: {req.raw_text}\n{reason}")
                return
        else:
            verdict = hit.verdict                     # verified and fingerprinted inside the attempt
            fp = hit.fingerprint
        source = hit.provider if hit else self.source.name
        source_fmt = hit.source_fmt if hit else None
        await self._file_track(req, cand, catalog, tmp, verdict, fp, hit, source, source_fmt)


    def _keep_rejected(self, req: Request, tmp: Path) -> Path | None:
        """Move the refused file out of `tmp_dir` before the pass that produced it cleans up, and answer
        with where it went. Best effort: a copy that cannot be kept costs the owner the listen, not the
        rejection, so a full disk leaves a row that explains itself and offers no player."""
        try:
            self.settings.rejected_dir.mkdir(parents=True, exist_ok=True)
            kept = self.settings.rejected_dir / f"req{req.id}-{int(time.time())}{tmp.suffix}"
            shutil.move(str(tmp), str(kept))
        except OSError as e:
            log.warning("req#%d: could not keep the refused copy: %s", req.id, e)
            return None
        log.info("req#%d kept the refused copy at %s", req.id, kept.name)
        return kept


    async def _tags_for(self, req: Request, cand: Candidate, catalog: CatalogTrack | None) -> CatalogTrack:
        """The record whose tags go into the file. A Beatport record stored before Beatport was removed is used
        as it is. Otherwise the stand-in built from the candidate is filled in from Deezer and Discogs
        (issue #146), and saved so the row and the library read the same tags.

        A stand-in is any record with a negative id: `_fallback_catalog`'s, built now or on an earlier pass.
        `fill_missing` only fills empty fields, so a stored record's tags are never touched and a row filled
        once is not looked up again."""
        if catalog is not None and catalog.id > 0:
            return await self._dated(req, cand, catalog)
        if catalog is None:
            catalog = _fallback_catalog(cand)
        if self.tag_lookup is not None and catalog.tag_source is None:
            try:
                found = await self.tag_lookup.lookup(catalog, cand.deezer_id)
            except Exception:
                # Tags are an extra: a lookup that breaks on an answer nobody foresaw must not cost a file
                # that has already passed every check.
                log.exception("req#%d: tag lookup failed; filing with the stand-in's tags", req.id)
            else:
                catalog = fill_missing(catalog, found)
                if found.failed and not catalog.tag_source:
                    # Not "had none": the lookup never got an answer, and the file goes out without the tags
                    log.warning("req#%d: tag lookup failed (%s); filing with the stand-in's tags", req.id,
                                "; ".join(found.notes))
                else:
                    log.info("req#%d: tags %s", req.id, f"filled from {catalog.tag_source}"
                             if catalog.tag_source else "Deezer and Discogs had none")
                    for note in found.notes:
                        log.debug("req#%d tag lookup: %s", req.id, note)
        self.store.upsert_catalog_track(catalog)
        self.store.update_request(req.id, catalog_track_id=catalog.id)
        return catalog


    async def _dated(self, req: Request, cand: Candidate, catalog: CatalogTrack) -> CatalogTrack:
        """A stored Beatport record dated by the recording's first release where Deezer knows an earlier one.
        Beatport often sold only a later compilation ("One More Time" on a 2005 one), and Deezer, asked by the
        record's ISRC, usually answers with the original album. Asked here, at filing, rather than before the
        download: it only ever moves a year. The Deezer record the bot downloaded counts as well, when its ISRC
        is the record's. A remaster -- the record's or the request's -- keeps its own year, so it asks nothing."""
        if is_remaster(catalog.title, catalog.mix_name, catalog.release_name, req.query_version):
            # The record is shared: another request may have stored the original's year on it. A remaster's
            # file wants its own, so that stored date is set aside here, never saved back.
            return dataclasses.replace(catalog, original_date=None) if catalog.original_date else catalog
        if not catalog.isrc:
            return catalog
        also: list[str | None] = []
        if cand.isrc and cand.isrc.upper() == catalog.isrc.upper() and _same_length(cand.duration_s, catalog):
            also.append(cand.release_date)
        record = await self._isrc_record(req, catalog.isrc)
        if record is not None and _same_length(record.duration_s, catalog):
            also.append(record.release_date)
        elif record is not None:
            # Deezer files DJ-mix and compilation cuts under the original's ISRC; a cut of another length is
            # another release of something else's making, and its date says nothing about this recording.
            log.info("req#%d: deezer's record for %s is %ss, the record %ss; not dating by it", req.id,
                     catalog.isrc, record.duration_s, catalog.duration_s)
        dated = with_original_date(catalog, also=also, asked=req.query_version)
        if dated is not catalog:
            log.info("req#%d: dated by the recording's first release, %s (the release is %s)", req.id,
                     dated.original_date, catalog.release_date)
            self.store.upsert_catalog_track(dated)
        return dated


    async def _lossy_version(self, req: Request, cand: Candidate, tmp: Path) -> VersionCheck | None:
        """The version check for a file that came as the candidate's own record (the Deezer copy, or one the
        owner kept): Deezer's album and title are evidence, and so are the file's tags (issue #172). What was
        asked is the request's version, or the record's own title saying remaster -- never its album, so an
        original request filed from a record on a remastered album is flagged, not passed silently."""
        asked = split_version(req.query_version, cand.title, cand.mix_name)
        tags = await asyncio.to_thread(tags_as_arrived, tmp)
        return check_version(asked, tags=tags, metadata=(cand.album, cand.title, cand.mix_name),
                             release_year=cand.release_date)


    async def _isrc_record(self, req: Request, isrc: str) -> DeezerTrack | None:
        """Deezer's record for `isrc`, once per ISRC per run, paced with every other Deezer call the worker
        makes. Fails open: any error is the release's own date, as before the lookup existed. A failure --
        an outage, a spent quota, an ISRC Deezer has no data for -- is remembered for ISRC_RETRY_AFTER_S, so
        a playlist filed during an outage does not ask again for every track, and asked again after it."""
        key = isrc.upper()
        if key in self._isrc_records:
            record, until = self._isrc_records[key]
            if until is None or self.clock() < until:
                return record
        await self._deezer_turn()
        try:
            record = await track_by_isrc(self.http, key)
        except Exception as e:  # noqa: BLE001 - DeezerError above all; tags are an extra, the file is already good
            log.info("req#%d: deezer isrc lookup for %s failed (%s); keeping the release's year", req.id, key,
                     e or type(e).__name__)
            self._isrc_records[key] = (None, self.clock() + ISRC_RETRY_AFTER_S)
            return None
        self._isrc_records[key] = (record, None)
        return record


    async def _file_track(self, req: Request, cand: Candidate, catalog: CatalogTrack | None, tmp: Path,
                          verdict: Verdict, fp: FingerprintResult | None, hit: LosslessHit | None,
                          source: str, source_fmt: str | None) -> None:
        """Tag the file, move it into the library and write the row -- everything after a file has been
        judged fit to keep.

        Its own method because there are now two ways to reach it. The pipeline gets here by passing every
        check; `accept_rejection` gets here because the owner listened to a file the fingerprint refused and
        said keep it anyway (issue #92). One tail, so a track filed by hand is tagged, named, counted,
        added to its playlist and announced exactly like every other track -- the alternative was a second
        copy of this drifting away from the first.

        With the library's drive unplugged the tagged file is kept in the data folder instead, and filed by
        `file_waiting` once the drive is back."""
        self._set_state(req, RequestState.FILING)
        # Read before `write_tags` replaces the file's own tags; a lossless hit read them before converting
        version = hit.version_check if hit is not None else await self._lossy_version(req, cand, tmp)
        catalog = await self._tags_for(req, cand, catalog)
        sought = self._prefers_extended(req, catalog.mix_name)
        filed = as_filed(catalog, hit)
        renamed = filed.mix_name != catalog.mix_name
        catalog = filed
        extended = split_version(catalog.mix_name).cut == EXTENDED
        artwork = await self.artwork_fetch(catalog.artwork_url) if catalog.artwork_url else None
        await asyncio.to_thread(write_tags, tmp, catalog, verdict, artwork, source=source)
        filing = self._filing_for(req, cand, catalog, verdict, fp, hit, version, source, source_fmt,
                                  sought=sought, extended=extended, renamed=renamed, ext=tmp.suffix.lstrip("."))
        await self._file_or_wait(req, filing, tmp)

    async def _file_or_wait(self, req: Request, filing: Filing, tmp: Path) -> None:
        """File the tagged file now, or keep it until the library's drive is plugged in."""
        drive = await missing_drive_soon(self.settings.library_root)
        if drive is not None:
            self._wait_for_drive(req, tmp, filing, drive)
            return
        try:
            await self._file_now(req, filing, tmp)
        except OSError:
            # Unplugged between the check above and the move, or part-way through copying onto it: the
            # file is still in hand (`file_track` deletes the source only once the copy is whole), so it
            # waits too. Anything else is a real failure and goes on up as it always did.
            drive = await missing_drive_soon(self.settings.library_root)
            if drive is None or not tmp.is_file():
                raise
            self._wait_for_drive(req, tmp, filing, drive)

    def _filing_for(self, req: Request, cand: Candidate, catalog: CatalogTrack, verdict: Verdict,
                    fp: FingerprintResult | None, hit: LosslessHit | None, version: VersionCheck | None,
                    source: str, source_fmt: str | None, *, sought: bool, extended: bool, renamed: bool,
                    ext: str) -> Filing:
        """Everything `_file_now` has to write once the tagged file is in hand, worked out now: a track that
        waits for the drive is then filed later exactly as it would have been at once, restart or not."""
        track = {
            "fmt": verdict.fmt, "bitrate_kbps": verdict.bitrate_kbps, "cutoff_hz": verdict.cutoff_hz,
            "artist": catalog.artist, "title": catalog.title, "mix_name": catalog.mix_name,
            "duration_s": catalog.duration_s or cand.duration_s,
            "isrc": catalog.isrc if renamed else catalog.isrc or cand.isrc,
            "catalog_track_id": catalog.id,
            "spectrogram_path": str(verdict.spectrogram_path) if verdict.spectrogram_path else None,
            "source": source, "source_fmt": source_fmt, "bit_depth": verdict.bit_depth,
            "sample_rate": verdict.sample_rate, "tag_date": catalog.tag_date}
        # Only a request that ran out the quick ladder reaches the long wait for Soulseek, so this is the
        # track the owner was told "it will come" about (idea 1)
        found = f"{catalog.artist} – {catalog.title}" if req.attempts >= MAX_ATTEMPTS else None
        evidence: list[tuple[str, dict]] = []
        # None only when the check could not be run at all at accept time -- no stored reference, no fpcalc.
        # A track with no recording_match row says "not checked", which is true; a fabricated passing one
        # would not be.
        if fp is not None:
            evidence += _evidence_pairs(fp, hit)
        if version is not None:
            evidence.append(("version_check", version.to_dict()))
        if sought:
            # What the row says under the track: the extended mix it got, or that there was none
            evidence.append(("extended", {"sought": True, "found": extended, "mix_name": catalog.mix_name}))
        elif not extended and self._offers_extended(req, catalog.mix_name):
            # Looked for once the queue is empty (`ExtendedMixin`); only tracks filed from now on
            evidence.append((OFFER, {"status": "pending"}))
        checked = summary(verdict.analysis)
        if checked is not None:
            # What each evidence family said about the filed copy (issue #97): the page reads the tier, and
            # an unverified track says so rather than passing for a clear one.
            evidence.append(("verification", checked))
        if not verdict.passed:
            # Only `accept_rejection` files a failed verdict: the owner overruled the quality check (issue
            # #97). Recorded beside the fingerprint so the library says so, and the page can too.
            evidence.append(("quality_check", {
                "status": "failed", "kept_by": "owner", "reason": verdict.reason,
                "bitrate_kbps": verdict.bitrate_kbps, "cutoff_hz": verdict.cutoff_hz}))
        conf = self.store.get_request(req.id).confidence
        parts = [f"Done: {catalog.artist} – {catalog.title} ({catalog.mix_name})", _mmss(catalog.duration_s or cand.duration_s),
                 format_line(verdict, source, source_fmt), edge_text(verdict.cutoff_hz),
                 f"{catalog.genre} / {catalog.label}"]
        if not verdict.passed:
            parts.insert(3, "kept anyway: failed the quality check")
        elif verdict.level == "unverified":
            # Filed, but not vouched for (issue #97): said here as on the page, with the reason
            parts.insert(3, f"unverified: {verdict.reason}")
        if version is not None and version.status == "unconfirmed":
            parts.insert(1, "version unconfirmed")
        if conf is not None:
            parts.append(f"{conf}%")
        msg = " · ".join(parts)
        if sought and not extended:
            msg += f"\nNo extended mix found, so this is the {catalog.mix_name or 'Original Mix'}."
        miss = self._lossless_miss_line(req)
        if miss:
            msg += f"\n{miss}"
        return Filing(catalog=dataclasses.asdict(catalog), ext=ext, track=track,
                      evidence=[[k, v] for k, v in evidence], found=found, message=msg)

    async def _file_now(self, req: Request, filing: Filing, tmp: Path) -> None:
        """Move the tagged file into the library and write everything that goes with it: the track row, its
        evidence, its playlist, the New playlist, and the Done line. Raises DriveMissing, having written
        nothing, when the library's drive is not plugged in. Once the file is in the library the track is
        filed: a playlist file the drive cannot take any more is written when the drive is back."""
        catalog = filing.catalog_track()
        dest = final_path(self.settings.library_root, catalog, filing.ext, layout=self.settings.library_layout)
        if dest.exists():
            existing = self.store.find_track_by_path(dest)  # None if the file was put there by hand
            await self._mark_duplicate(req, existing.id if existing else None, dest)
            return
        # On the loop, as it always was: nothing may interleave between the `exists` above and the move, or
        # two requests for one track could both get past it
        size = tmp.stat().st_size   # from the copy in hand: after the move, nothing below may need the drive
        file_track(tmp, dest)
        log.info("req#%d filed %s -> %s", req.id, f"{catalog.artist} – {catalog.title}",
                 dest.relative_to(self.settings.library_root))
        track_id = self.store.add_track(path=dest, file_size=size, request_id=req.id, **filing.track)
        if filing.found and self.on_found is not None:
            # After the track row exists, and guarded: a notification is never worth a filing.
            try:
                self.on_found(filing.found)
            except Exception as e:  # noqa: BLE001 -- whatever the callback raises, the track is filed
                log.debug("req#%d found-notification failed: %s", req.id, e)
        for kind, value in filing.evidence:
            self.store.add_evidence(track_id, kind, value)
        if req.playlist_id is not None:
            self.store.add_playlist_track(req.playlist_id, track_id, req.playlist_position or 0)
        # Both best effort (`_export_playlist`, `_export_new` swallow OSError, DriveMissing included): the
        # drive pulled out after the file landed leaves the track filed, and `_watch_drive` rewrites every
        # playlist file when the drive is back.
        if req.playlist_id is not None:
            self._export_playlist(req.playlist_id)
        self._export_new()
        self._set_state(req, RequestState.DONE, track_id=track_id)
        await self.notifier.send(filing.message)

    def _wait_for_drive(self, req: Request, tmp: Path, filing: Filing, drive: str) -> None:
        """Keep the checked, tagged file in the data folder and mark the request as waiting for the
        library's drive. Never filed anywhere else in the meantime: Rekordbox knows the library by its
        paths, and a track filed onto the boot disk would be one it later loses. `file_waiting` files it
        when the drive is back."""
        self.settings.drive_wait_dir.mkdir(parents=True, exist_ok=True)
        kept = self.settings.drive_wait_dir / f"req{req.id}.{filing.ext}"
        shutil.move(str(tmp), str(kept))
        self.store.wait_for_drive(req.id, kept, filing.to_dict())
        log.info("req#%d checked and tagged; waiting for the library's drive to be plugged in", req.id)
        self._drive_changed(drive)

    async def file_waiting(self) -> int:
        """File every track that waited for the drive, now that it is back. Returns how many were filed.
        One at a time and in the order they arrived; a drive unplugged again part-way leaves the rest
        waiting rather than failing them."""
        if self._filing_waiting:
            return 0
        self._filing_waiting = True
        n = 0
        try:
            for req, path, raw in self.store.waiting_for_drive():
                retry_at = self._drive_wait_retry_at.get(req.id)
                if retry_at is not None and self.clock() < retry_at:
                    continue          # failed for another reason a moment ago (below): not every tick
                if await missing_drive_soon(self.settings.library_root) is not None:
                    break
                if not path.is_file():
                    # Deleted from the data folder by hand: nothing to file, and nothing a retry cannot fetch
                    log.warning("req#%d: the file waiting for the drive is gone (%s)", req.id, path)
                    self.store.clear_drive_wait(req.id)
                    self._set_state(req, RequestState.ERROR, error_message="The downloaded file that was "
                                    "waiting for your music drive is gone. Try again to download it again.")
                    continue
                try:
                    await self._file_now(req, Filing.from_dict(raw), path)
                except Exception as e:
                    if isinstance(e, OSError) and await missing_drive_soon(self.settings.library_root) is not None:
                        break         # unplugged again, mid-copy or before it: everything left keeps waiting
                    # Something else -- the drive full, a folder it may not write to. The track keeps
                    # waiting, with the reason on its row, and is tried again in a while, at the next
                    # plug-in, or at the next start: the waiting file is the one checked copy, and failing
                    # the request would strand it. The rest are not held up by it.
                    log.exception("req#%d: could not file the track that waited for the drive (kept at %s)",
                                  req.id, path)
                    self.store.update_request(req.id, error_message=f"Could not file it yet: {e}"[:500])
                    self._drive_wait_retry_at[req.id] = self.clock() + DRIVE_WAIT_RETRY_S
                    continue
                path.unlink(missing_ok=True)      # gone already when it was filed; a duplicate's copy otherwise
                self.store.clear_drive_wait(req.id)
                self._drive_wait_retry_at.pop(req.id, None)
                n += 1
                await asyncio.sleep(0)            # each one is a copy onto the drive: let the page breathe
        finally:
            self._filing_waiting = False
        if n:
            log.info("filed %d tracks that were waiting for the library's drive", n)
        self._drive_changed()
        return n


    async def upgrade(self, track_id: int) -> str:
        """Search Soulseek again for a track already filed from Deezer, and if a lossless copy turns up,
        put it in place of the lossy one. Returns a sentence for the owner either way.

        Its own entry point on purpose. `retry()` only accepts a queued-with-backoff or failed request, and
        this request is DONE; `_lossless_allowed` refuses a second attempt after anything but
        unavailable/interrupted, which is exactly the L.S.D. case (transfer_failed) this exists for. Going
        through `process()` would also re-run identify and match, and re-fetch from Deezer on a miss --
        pointless work whose only effect would be to replace a good file with an identical one.

        Never automatic. Re-pathing a filed track breaks whatever Rekordbox (or any other player) has
        pointing at the old name, so the owner asks for it per track and knows what they asked for.
        """
        t = self.store.get_track(track_id)
        if t.source_fmt:
            raise ValueError(f"{t.artist} - {t.title} is already the lossless copy")
        # The same guard Get extended has, and the same set (ENG-9): a double click or a second window would
        # otherwise run two searches into one tmp file name and swap the track's file twice. Taken before
        # the first await: the drive check below yields, and a second press arriving in that gap must
        # already find the first one's claim.
        if track_id in self._extending:
            raise ValueError("a copy of this track is already being fetched")
        self._extending.add(track_id)
        try:
            await self._drive_refused()
            # After the drive check, as before: an unplugged drive is the more useful thing to be told
            if not self.providers or not self.settings.lossless_enabled:
                raise ValueError("Soulseek isn't set up, so there is nothing to upgrade from")
            return await self._upgrade(t)
        finally:
            self._extending.discard(track_id)

    async def _upgrade(self, t: Track) -> str:
        req, cand, catalog = self._filed_request(t)

        acoustic = await self._acoustic_reference(req, cand)
        # The same version as the filed one, never its extended mix: the row keeps its name and length
        hit = await self._try_lossless(req, cand, catalog, acoustic, prefer_extended=False)
        if hit is None:
            miss = self._lossless_miss_line(req, from_find_lossless=True)
            return miss or "No lossless copy turned up this time."
        try:
            if hit.cut == EXTENDED and not split_version(t.mix_name).cut:
                return "The lossless copy that turned up is the extended mix, not this version, so nothing was replaced."
            return await self._replace_with(t, req, cand, catalog, hit)
        finally:
            hit.path.unlink(missing_ok=True)   # spec §13: every outcome leaves tmp_dir empty

    def _filed_request(self, t: Track) -> tuple[Request, Candidate, CatalogTrack | None]:
        """The request, chosen candidate and record a filed track came from: what a search for another copy
        of it starts from. A request filed on its own words has no chosen candidate -- Soulseek found it with
        no record from the bot -- and starts from a stand-in built from those words."""
        if t.request_id is None:
            raise ValueError("this track has no request to search from")
        try:
            req = self.store.get_request(t.request_id)
        except KeyError:
            raise ValueError("the request this track came from has been removed") from None
        cand = (self.store.get_candidate(req.chosen_candidate_id) if req.chosen_candidate_id
                else query_candidate(req.query(), req.id))
        catalog = self.store.get_catalog_track(req.catalog_track_id) if req.catalog_track_id else None
        return req, cand, catalog


    async def _replace_with(self, t: Track, req: Request, cand: Candidate, catalog: CatalogTrack | None,
                            hit: LosslessHit) -> str:
        """File the new copy, repoint the row, rewrite the playlists, and only then delete the old file.

        That order is the whole safety argument: every step before the unlink is recoverable, and the
        library is never without a playable file for this track. The row keeps its id, so playlist
        membership and the fingerprint evidence follow it across the swap for free -- the .m3u8 files on
        disk are the only things holding the old path, and they are rewritten from the row.
        """
        await self._drive_refused()   # before anything is written: the file to replace is on that drive
        catalog = await self._tags_for(req, cand, catalog)
        # Get extended brings the record's extended mix: filed under its own name and length (issue #187)
        filed = as_filed(catalog, hit)
        swapped = filed is not catalog
        catalog = filed
        offer = self.store.evidence_of(t.id, OFFER)
        artwork = await self.artwork_fetch(catalog.artwork_url) if catalog.artwork_url else None
        await asyncio.to_thread(write_tags, hit.path, catalog, hit.verdict, artwork, source=hit.provider)
        # The replacement goes where the track already is: under a date layout, recomputing the path
        # would move a track filed months ago into today's folder.
        dest = refile_path(t.path.parent, catalog, hit.path.suffix.lstrip("."))
        if dest != t.path and self.store.find_track_by_path(dest) is not None:
            raise ValueError(f"another track is already filed at {dest.name}")

        old, old_spectrogram = t.path, t.spectrogram_path
        if dest == old:
            # Same name and format as the filed copy -- a FLAC the bot sent, upgraded with the filing format
            # set to FLAC (ENG-5). `file_track` rightly refuses an occupied name, so the new copy goes in
            # beside the old one first (same folder, so the swap is one rename on one drive) and then over it.
            staged = file_track(hit.path, dest.with_name(f".{dest.name}.upgrade"))
            os.replace(staged, dest)
        else:
            file_track(hit.path, dest)
        self.store.update_track(
            t.id, path=dest, fmt=hit.verdict.fmt, bitrate_kbps=hit.verdict.bitrate_kbps,
            cutoff_hz=hit.verdict.cutoff_hz, file_size=dest.stat().st_size,
            verified_at=datetime.now(UTC).isoformat(timespec="seconds"),
            spectrogram_path=str(hit.verdict.spectrogram_path) if hit.verdict.spectrogram_path else None,
            source=hit.provider, source_fmt=hit.source_fmt, bit_depth=hit.verdict.bit_depth,
            sample_rate=hit.verdict.sample_rate, tag_date=catalog.tag_date,
            **({"mix_name": catalog.mix_name, "duration_s": catalog.duration_s or t.duration_s, "isrc": None}
               if swapped else {}))
        self.store.clear_evidence(t.id)          # the old evidence describes a file that no longer exists
        self._record_evidence(t.id, hit.fingerprint, hit)
        if hit.version_check is not None:
            self.store.add_evidence(t.id, "version_check", hit.version_check.to_dict())
        if swapped:
            self.store.set_evidence(t.id, OFFER, {"status": "swapped", "mix_name": catalog.mix_name,
                                                  "length_s": catalog.duration_s, "was": t.mix_name})
        elif offer is not None:      # Find lossless swaps the file, not the offer that stands on the track
            self.store.set_evidence(t.id, OFFER, offer)
        for pid in self.store.playlist_ids_for_track(t.id):
            write_playlist(self.store, pid, self.settings.library_root)
        # A new file at a new path is new to Rekordbox too: it has to be imported like a fresh track
        self._export_new()
        if old != dest:
            # Last, and only now: everything above can be redone from the row, this cannot be undone.
            old.unlink(missing_ok=True)
        if old_spectrogram and old_spectrogram != hit.verdict.spectrogram_path:
            old_spectrogram.unlink(missing_ok=True)
        line = format_line(hit.verdict, hit.provider, hit.source_fmt)
        log.info("upgraded track#%d %s -> %s", t.id, old.name, dest.name)
        if swapped:
            length = _mmss(catalog.duration_s)
            await self.notifier.send(f"Swapped in: {catalog.artist} - {catalog.title} ({catalog.mix_name})"
                                     f"{' · ' + length if length else ''} - {line}")
            return f"Swapped in the {catalog.mix_name}" + (f" ({length})." if length else ".")
        await self.notifier.send(f"Upgraded: {catalog.artist} - {catalog.title} - {line}")
        return f"Upgraded to {line}."


    def _record_evidence(self, track_id: int, fp: FingerprintResult, hit: LosslessHit | None) -> None:
        """What the filed file was checked against; see `_evidence_pairs`."""
        for kind, value in _evidence_pairs(fp, hit):
            self.store.add_evidence(track_id, kind, value)
