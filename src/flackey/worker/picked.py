"""Fetch, check and file the one Soulseek file a person picked by hand (`flackey.picked`).

Kept apart from the automatic path. That path may search again, try another copy, prefer an extended mix or
fall back to Telegram; here the person has chosen, so it is this file from this sharer or a clear reason."""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import shutil
from dataclasses import dataclass, replace
from pathlib import Path

from ..attempts import AttemptRecorder
from ..audiofile import tiny_flac_blocks
from ..convert import ConvertError, ordinary_flac, to_format
from ..fingerprint import AcousticReference, FingerprintResult
from ..library import clear_request_tmp, final_path
from ..lossless import LosslessFile
from ..models import Candidate, Query, Request, RequestState, Verdict
from ..picked import from_json, held_pick, listening_copy, owned_copy
from ..reference import preview_reference
from ..source import LosslessProvider
from ..tag import write_tags
from ..tools import tool_path
from ..verify import Disguised, ToolMissing, VerifyError, probe, summary, verify
from . import usage
from .filing import Filing, _evidence_pairs
from .lossless_attempt import CONVERT_SLACK_S, DISK_MARGIN_BYTES, duration_agrees, free_bytes
from .policy import MAX_ATTEMPTS, SLOW_BACKOFF_S
from .records import _fallback_catalog, _mmss, format_line, query_candidate

log = logging.getLogger(__name__)

ATTEMPT_QUERY = "a file picked by hand"       # where a searched attempt has its search text
AGAIN = "Try again, or search again and pick another copy."
ANOTHER = "Search again and pick another copy."
# Why this pass brought no checked file, by attempt outcome. Every one of these may go differently next time.
MISSED = {
    "queued": "The sharer is busy and their queue hasn't reached this file yet.",
    "first_byte_timeout": "The sharer hasn't started sending this file.",
    "transfer_timeout": "The sharer stopped sending part-way through.",
    "transfer_failed": "The sharer didn't send this file. They may be offline.",
    "unavailable": "Soulseek isn't connected right now.",
    "damaged": "The file arrived damaged or incomplete.",
    "convert_failed": "The file couldn't be converted.",
    "verify_unavailable": "The file couldn't be checked, because ffmpeg is missing.",
    "fingerprint_unavailable": "The recording couldn't be checked right now, so nothing was filed.",
}
SHARER = frozenset({"queued", "first_byte_timeout", "transfer_timeout", "transfer_failed"})

# The score a picked file's recording must reach. Nothing but the typed name chose the preview, so the 0.79 of
# link downloads is too low: unrelated techno tracks reach it. Measured 2026-12-29 on 119 dance previews, 14,034
# unrelated pairs: 15 at 0.79 or more, the highest 0.845. The same recording scored 0.976 or more as FLAC, MP3 or
# AAC, at any offset and volume, and 0.87 to 0.99 after heavy equalising or limiting: the lowest of those are held.
MATCH_MIN = 0.90


@dataclass
class Checked:
    """A landed file and what the checks said about it. `fingerprint` is None when no matching preview
    was found, with `no_preview` saying so. `unsure`: there is one, and it neither matched nor clearly failed."""
    path: Path
    duration_s: float
    verdict: Verdict
    fingerprint: FingerprintResult | None
    no_preview: str
    unsure: bool = False

    @property
    def doubtful(self) -> bool:
        return not self.verdict.passed or self.unsure or self.mismatch

    @property
    def mismatch(self) -> bool:
        return self.fingerprint is not None and self.fingerprint.status == "failed"

    @property
    def quality_doubt(self) -> bool:
        """It failed the quality check, or the check could not tell. The second alone holds no file back."""
        return not self.verdict.passed or self.verdict.level == "unverified"

    def doubts(self, kept: bool) -> str:
        """What the filed file's own comment says is not certain; "" for a file that matched and was never held."""
        if not kept and self.fingerprint is not None:
            return ""
        said = ["kept by you" if kept else "chosen by you"]
        if self.fingerprint is None:
            said.append("recording not checked")
        elif self.mismatch:
            said.append("looked like a different recording")
        return ", ".join(said + (["quality in doubt"] if self.quality_doubt else []))


class NotBrought(Exception):
    """This pass has no checked file: the attempt's outcome, and with `why` an ending that trying the same file
    again would not change."""

    def __init__(self, outcome: str, why: str | None = None):
        super().__init__(outcome)
        self.outcome, self.why = outcome, why


class PickedMixin:
    """Part of `Worker`, which supplies the state these methods read."""

    async def _process_picked(self, req: Request, raw: str) -> None:
        try:
            try:
                file = from_json(raw)
            except ValueError:
                await self._end_picked(req, f"This file can't be read back from the queue. {ANOTHER}",
                                       "internal_error")
                return
            if held_pick(self.store, req.id) is not None:
                # The app closed while this file was being held or filed. It is here already: back to the person
                self.store.update_request(req.id, state=RequestState.REJECTED)
                return
            await self._fetch_picked(req, file)
        finally:
            # Whatever ended the pass, a Stop included: nothing it downloaded stays in tmp_dir
            self._publish_progress(req.id, None)
            clear_request_tmp(self.settings.tmp_dir, req.id)
            self.store.update_request(req.id, fetch_source=None)

    async def _fetch_picked(self, req: Request, file: LosslessFile) -> None:
        typed = req.query()
        cand = query_candidate(typed, req.id)
        if await self._picked_is_owned(req, typed, cand, file.length_s):
            return
        provider = next((p for p in self.providers if p.name == file.provider), None)
        if provider is None or not self.settings.lossless_enabled:
            await self._end_picked(req, "Soulseek isn't set up. Set it up in Settings, then try again.", "unavailable")
            return
        self._set_state(req, RequestState.FETCHING)
        self.store.update_request(req.id, lossless_retry=0, fetch_source=provider.name)
        self.store.set_lossless_verdict(req.id, None)
        health = await provider.health()
        self.status["lossless_provider"] = {"name": provider.name, **health}
        if health.get("status") != "ok":
            if self._sidecar_starting():
                # As in `_no_route`: Soulseek signing in after a launch is not one of this request's tries
                self._wait_for_sign_in(req)
                return
            await self._missed(req, "unavailable")
            return
        # What can stop the check is found before the sharer is asked to send anything
        if not (tool_path("ffmpeg") and tool_path("ffprobe")):
            await self._missed(req, "verify_unavailable")
            return
        reference, no_preview = await self._picked_reference(req, cand)
        if reference is None and no_preview is None:
            await self._missed(req, "fingerprint_unavailable")
            return
        need = 3 * file.size + DISK_MARGIN_BYTES      # the download, the copy in tmp_dir and the converted one
        if any(free_bytes(d) < need for d in (self.settings.slskd_downloads, self.settings.tmp_dir)):
            await self._end_picked(req, "There isn't enough free space on this computer to download this file. "
                                   "Make some room, then try again.", "disk_full")
            return
        await self._cancel_leftovers()      # the previous run's transfers go before this one starts
        rec = AttemptRecorder(self.store, self.settings.lossless_raw_dir, req.id, provider.name, ATTEMPT_QUERY,
                              clock=self.clock)
        try:
            checked = await self._bring_picked(req, file, provider, rec, reference, no_preview or "")
        except NotBrought as e:
            self._close_attempt(rec, e.outcome)
            if e.why:
                await self._end_picked(req, e.why, "quality_reject")
            else:
                # A transfer also ends when Soulseek itself goes away, and that is not the sharer's doing
                down = e.outcome in SHARER and (await provider.health()).get("status") != "ok"
                await self._missed(req, "unavailable" if down else e.outcome)
            return
        except Exception:
            self._close_attempt(rec, "transfer_failed")      # `process` words the error for the row
            raise
        if checked.doubtful:
            self._close_attempt(rec, "fingerprint_failed" if checked.verdict.passed else "verify_failed")
            await self._hold_picked(req, file, checked, rec)
            return
        self._close_attempt(rec, "filed")
        # Again, with the length the file really has: another copy may have been filed in the meantime
        if not await self._picked_is_owned(req, typed, cand, checked.duration_s):
            await self._file_picked(req, cand, checked, {
                "provider": rec.provider, "source_fmt": file.extension, "attempt_id": rec.id})

    def _close_attempt(self, rec: AttemptRecorder, outcome: str) -> None:
        """Before the request's own state changes, which is what the page and the usage stats read it with."""
        rec.finish(outcome)
        self.store.set_lossless_verdict(rec.request_id, outcome)

    async def _bring_picked(self, req: Request, file: LosslessFile, provider: LosslessProvider, rec: AttemptRecorder,
                            reference: AcousticReference | None, no_preview: str) -> Checked:
        """The file downloaded and checked, and converted unless a check doubts it: a doubtful one is held as
        it came. Raises NotBrought."""
        landed, outcome = await self._fetch(provider, rec, req, file, 1)
        if landed is None:
            raise NotBrought(outcome)
        checked = await self._check_picked(req, file, landed, rec, reference, no_preview)
        if checked.doubtful:
            return checked
        self._publish_phase(req.id, "converting")
        try:
            out, verdict = await self._convert_picked(checked)
        except (ConvertError, VerifyError) as e:
            rec.event("convert_failed", error=str(e))
            raise NotBrought("convert_failed") from e
        rec.event("convert", fmt=verdict.fmt)
        return replace(checked, path=out, verdict=verdict)

    # -- before the download ------------------------------------------------------------------------------

    async def _picked_is_owned(self, req: Request, typed: Query, cand: Candidate, length_s: float | None) -> bool:
        """Settle the request as a duplicate when the library has this track."""
        there = self._picked_in_library(typed, cand, length_s)
        if there is not None:
            await self._mark_duplicate(req, *there)
        return there is not None

    def _picked_in_library(self, typed: Query, cand: Candidate, length_s: float | None) -> tuple[int | None, Path] | None:
        """The library's copy of this track, or whatever file is at the very place this one would go."""
        s = self.settings
        dup = owned_copy(self.store, typed, length_s, s.library_root)
        if dup is not None:
            return dup.id, dup.path
        dest = final_path(s.library_root, _fallback_catalog(cand), s.lossless_filing_format, layout=s.library_layout)
        if not dest.exists():
            return None
        there = self.store.find_track_by_path(dest)       # None if the file was put there by hand
        return there.id if there else None, dest

    async def _picked_reference(self, req: Request, cand: Candidate) -> tuple[AcousticReference | None, str | None]:
        """What to check the recording against: the reference; or None and that there is no preview to
        check it with; or None and None when that could not be found out now. Kept once found, so a retry asks
        Deezer nothing."""
        stored = self.store.get_reference(req.id)
        if stored:
            return AcousticReference.from_dict(stored), None
        await self._deezer_turn()
        found = await preview_reference(cand, self.http, self.settings.tmp_dir, cpu=self._cpu)
        log.info("req#%d picked file, reference: %s", req.id, found.reason)
        if found.reference is not None:
            self.store.set_reference(req.id, found.reference.to_dict())
            return found.reference, None
        return None, None if found.unavailable else found.reason

    # -- the file -----------------------------------------------------------------------------------------

    async def _check_picked(self, req: Request, file: LosslessFile, landed: Path, rec: AttemptRecorder,
                            reference: AcousticReference | None, no_preview: str) -> Checked:
        """The landed file, moved off slskd's folder and measured: the quality check, then the recording. Both
        always run, so a doubtful file is held with everything there is to say about it. Raises
        NotBrought when there is nothing to judge."""
        s = self.settings
        rec.event("completed", pick=1, ms=rec.elapsed_ms(), bytes=landed.stat().st_size)
        s.tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp = s.tmp_dir / f"req{req.id}-lossless.{file.extension}"       # never the sharer's file name
        try:
            shutil.move(str(landed), str(tmp))
        except OSError as e:
            rec.event("move_failed", error=str(e))
            landed.unlink(missing_ok=True)
            raise NotBrought("transfer_failed", "The file arrived but couldn't be saved on this computer. Check that "
                             "there is enough free space, then try again.") from e
        self._publish_phase(req.id, "verifying")
        try:
            async with self._cpu:
                probed = await asyncio.to_thread(probe, tmp)
                if not duration_agrees(file.length_s, probed.duration_s):
                    rec.event("duration_mismatch", advertised_s=file.length_s, probed_s=round(probed.duration_s, 1))
                    raise NotBrought("verify_failed", "This isn't the file the list showed: its length is "
                                     f"different. {ANOTHER}")
                timer = usage.Timer()
                verdict = await asyncio.to_thread(verify, tmp, s.spectrogram_dir, f"req{req.id}-lossless-{rec.id}",
                                                  s.verification_rule)
                usage.quality_check(req.id, verdict, summary(verdict.analysis), route="soulseek",
                                    rule=s.verification_rule, run_s=timer.s())
        except ToolMissing as e:
            rec.event("verify_unavailable", error=str(e))
            raise NotBrought("verify_unavailable") from e
        except Disguised as e:
            rec.event("verify_failed", error=str(e))
            raise NotBrought("verify_failed", f"This file isn't really {file.extension.upper()}: its name says one "
                             f"format and its contents another. {ANOTHER}") from e
        except VerifyError as e:
            rec.event("damaged", error=str(e))
            raise NotBrought("damaged") from e
        if verdict.spectrogram_path:
            self.store.update_attempt(rec.id, spectrogram_path=str(verdict.spectrogram_path))
        rec.event("verify", passed=verdict.passed, cutoff_hz=verdict.cutoff_hz, reason=verdict.reason,
                  tier=verdict.level, evidence=summary(verdict.analysis))
        fp = None
        if reference is None:
            rec.event("fingerprint", status="not_checked", reason=no_preview)
        else:
            self._publish_phase(req.id, "fingerprinting")
            fp, unsure = await self._compare_picked(tmp, reference)
            rec.raw("fingerprint", {"preview": fp.preview, "track": fp.track})
            self.store.update_attempt(rec.id, fingerprint=fp.to_dict())
            rec.event("fingerprint", status=fp.status, score=fp.score, offset_s=fp.offset_s, reason=fp.reason)
            if unsure:
                return Checked(tmp, probed.duration_s, verdict, None, fp.reason, unsure=True)
            if fp.status not in ("matched", "failed"):
                # There is a preview and it could not be compared: not an answer, and never "no preview"
                raise NotBrought("fingerprint_unavailable")
        return Checked(tmp, probed.duration_s, verdict, fp, no_preview)

    async def _compare_picked(self, path: Path, reference: AcousticReference) -> tuple[FingerprintResult, bool]:
        """The recording check at the mark for picked files, the only way this path may ask for it. True: the score
        is one unrelated tracks can reach too, so the result, "skipped", answers nothing."""
        fp = await self._fingerprint(path, reference)
        if fp.status != "matched" or (fp.score or 0) >= MATCH_MIN:
            return fp, False
        return replace(fp, status="skipped", reason="the comparison with the preview was not clear enough "
                       f"(score {fp.score or 0:.2f}, a match is {MATCH_MIN:.2f})"), True

    async def _convert_picked(self, checked: Checked) -> tuple[Path, Verdict]:
        """The file in the format the library is kept in. Always a rebuilt copy, so the sharer's own tags and
        pictures never reach the library. Raises ConvertError or VerifyError."""
        verdict = checked.verdict
        async with self._cpu:
            out = await asyncio.to_thread(to_format, checked.path, self.settings.lossless_filing_format,
                                          verdict.bit_depth)
            made = await asyncio.to_thread(probe, out)
        if made.duration_s < checked.duration_s - CONVERT_SLACK_S:
            raise ConvertError(f"the converted file is {made.duration_s:.1f} s, shorter than the "
                               f"{checked.duration_s:.1f} s download")
        return out, replace(verdict, fmt=made.fmt, bitrate_kbps=made.bitrate_kbps, bit_depth=made.bit_depth,
                            sample_rate=made.sample_rate)

    # -- filing -------------------------------------------------------------------------------------------

    async def _file_picked(self, req: Request, cand: Candidate, checked: Checked, source: dict,
                           *, kept: bool = False) -> None:
        """Tag the file with the typed name and put it in the library. Only a recording that matched gets the
        album, label, year, genre and cover: without that check they could be another track's. `source` is the
        track's `source` evidence. `kept`: a check doubted the file and the person kept it, which the track
        then says."""
        self._set_state(req, RequestState.FILING)
        fp, verdict = checked.fingerprint, checked.verdict
        matched, provider = fp is not None and fp.status == "matched", source["provider"]
        seconds = round(checked.duration_s)
        cand = replace(cand, duration_s=seconds)
        catalog, artwork = _fallback_catalog(cand), None
        if matched:
            stored = self.store.get_reference(req.id) or {}
            ref = str(stored.get("ref") or "")
            catalog = await self._tags_for(req, replace(cand, deezer_id=int(ref) if ref.isdecimal() else None),
                                           catalog)
            artwork = await self.artwork_fetch(catalog.artwork_url) if catalog.artwork_url else None
        else:
            self.store.upsert_catalog_track(catalog)
            self.store.update_request(req.id, catalog_track_id=catalog.id)
        await asyncio.to_thread(write_tags, checked.path, catalog, verdict, artwork, source=provider,
                                doubt=checked.doubts(kept))
        track = {
            "fmt": verdict.fmt, "bitrate_kbps": verdict.bitrate_kbps, "cutoff_hz": verdict.cutoff_hz,
            "artist": catalog.artist, "title": catalog.title, "mix_name": catalog.mix_name, "duration_s": seconds,
            "isrc": catalog.isrc, "catalog_track_id": catalog.id,
            "spectrogram_path": str(verdict.spectrogram_path) if verdict.spectrogram_path else None,
            "source": provider, "source_fmt": source["source_fmt"], "bit_depth": verdict.bit_depth,
            "sample_rate": verdict.sample_rate, "tag_date": catalog.tag_date}
        evidence: list[tuple[str, dict]] = [("source", source)]
        by = {"kept_by": "owner"} if kept else {}
        if fp is not None:
            evidence += _evidence_pairs(fp, None)
            evidence.append(("picked", {"recording": "matched" if matched else "mismatch", **by}))
        else:
            evidence.append(("picked", {"recording": "not_checked", "reason": checked.no_preview, **by}))
        measured = summary(verdict.analysis)
        if measured is not None:
            evidence.append(("verification", measured))
        if not verdict.passed:
            evidence.append(("quality_check", {
                "status": "failed", "kept_by": "owner", "reason": verdict.reason,
                "bitrate_kbps": verdict.bitrate_kbps, "cutoff_hz": verdict.cutoff_hz}))
        parts = [f"Done: {catalog.artist} – {catalog.title} ({catalog.mix_name})",
                 "chosen by you" if matched else "chosen by you, a different recording" if fp is not None
                 else "chosen by you, recording not checked", _mmss(seconds),
                 format_line(verdict, provider, source["source_fmt"])]
        if not verdict.passed:
            parts.append("kept anyway: failed the quality check")
        elif verdict.level == "unverified":
            parts.append(f"unverified: {verdict.reason}")
        await self._file_or_wait(req, Filing(
            catalog=dataclasses.asdict(catalog), ext=checked.path.suffix.lstrip("."), track=track,
            evidence=[[k, v] for k, v in evidence], found=None, message=" · ".join(parts)), checked.path)

    async def _hold_picked(self, req: Request, file: LosslessFile, checked: Checked, rec: AttemptRecorder) -> None:
        """Keep a doubtful file out of the library, with every warning there is, for the person to decide on."""
        verdict, fp = checked.verdict, checked.fingerprint
        mismatch = checked.mismatch
        fake = not verdict.passed
        reasons = ([verdict.reason] if fake else []) + ([f"a different recording: {fp.reason}"] if mismatch else [])
        if checked.unsure:
            reasons.append(f"the recording couldn't be confirmed: {checked.no_preview}")
        # A refusal without a cutoff is a measured fact about the format, which listening cannot settle
        worth_hearing = not fake or bool(verdict.cutoff_hz)
        self._drop_decided()
        kept = None
        if worth_hearing:
            playable = await self._playable(checked)
            try:
                copy = await self._to_listen_to(playable, checked.duration_s)
                kept = self._keep_rejected(req, playable)
                if kept and copy:
                    shutil.move(str(copy), str(listening_copy(kept)))
            except (ConvertError, VerifyError, OSError) as e:
                log.warning("req#%d: no copy to listen to: %s", req.id, e)
                if kept:
                    self._delete_held(kept)
                await self._end_picked(req, "This file needs your ear, but Flackey couldn't make a copy the app can "
                                       f"play: {'; '.join(reasons)}. Check that there is enough free space. {AGAIN}",
                                       "filesystem")
                return
        if worth_hearing and kept is None:
            await self._end_picked(req, "This file needs your ear, but it couldn't be kept aside: "
                                   f"{'; '.join(reasons)}. {AGAIN}", "filesystem")
            return
        recording = "mismatch" if mismatch else "matched" if fp is not None else "not_checked"
        about = {"warnings": (["quality"] if checked.quality_doubt else []) + (["recording"] if mismatch else []),
                 "recording": recording, "reason": fp.reason if fp is not None else checked.no_preview,
                 "source_fmt": file.extension, "provider": rec.provider, "attempt_id": rec.id}
        self.store.add_rejection(
            req.id, "; ".join(reasons), verdict.bitrate_kbps, verdict.cutoff_hz if fake else None,
            verdict.spectrogram_path, kind="quality" if fake else "different_recording", audio_path=kept,
            analysis={**(summary(verdict.analysis) or {}), "picked": about})
        usage.failure_reason(req.id, "quality_reject" if fake else "fingerprint_mismatch")
        self._set_state(req, RequestState.REJECTED)
        await self.notifier.send(f"Kept aside, not in your library: {req.raw_text}\n{'; '.join(reasons)}" if kept
                                 else f"Rejected: {req.raw_text}\n{'; '.join(reasons)}")

    async def _playable(self, checked: Checked) -> Path:
        """The file as the app can play it. The window on Windows can't play AIFF, and a file nobody can hear
        could never be kept, so that one is held as FLAC: the same sound."""
        if checked.path.suffix.lower() not in (".aiff", ".aif"):
            return checked.path
        try:
            async with self._cpu:
                out = await asyncio.to_thread(to_format, checked.path, "flac", checked.verdict.bit_depth)
                made = await asyncio.to_thread(probe, out)
        except (ConvertError, VerifyError) as e:
            log.warning("could not make a playable copy of %s: %s", checked.path.name, e)
            return checked.path
        return out if made.duration_s >= checked.duration_s - CONVERT_SLACK_S else checked.path

    async def _to_listen_to(self, path: Path, duration_s: float) -> Path | None:
        """A copy the app's window can play, when it can't play `path` itself. `path` stays as it came: it is what
        is kept, checked again and filed."""
        async with self._cpu:
            if not await asyncio.to_thread(tiny_flac_blocks, path):
                return None
            copy = await asyncio.to_thread(ordinary_flac, path)
            made = await asyncio.to_thread(probe, copy)
        if made.duration_s < duration_s - CONVERT_SLACK_S:
            raise ConvertError(f"the copy is {made.duration_s:.0f} s of {duration_s:.0f} s")
        return copy

    # -- endings ------------------------------------------------------------------------------------------

    async def _missed(self, req: Request, outcome: str) -> None:
        """The usual few tries, for this file only, then an error. A sharer whose queue is long gets more time
        between them."""
        usage.failure_reason(req.id, usage.outcome_reason(outcome))
        why = MISSED.get(outcome, MISSED["transfer_failed"])
        last = req.attempts + 1 >= MAX_ATTEMPTS
        then = "Try again once it's connected." if outcome == "unavailable" else AGAIN
        await self._retry_or_fail(req, f"{why} {then}" if last else why,
                                  wait_s=SLOW_BACKOFF_S if outcome == "queued" else None)

    async def _end_picked(self, req: Request, why: str, code: str) -> None:
        """An ending that another try would not change."""
        usage.failure_reason(req.id, code)
        self._set_state(req, RequestState.ERROR, attempts=req.attempts + 1, error_message=why)
        await self.notifier.send(f"Could not get: {req.raw_text}\n{why}")
