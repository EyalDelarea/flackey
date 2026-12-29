"""What the person decides about a picked file a check doubted (`PickedMixin._hold_picked`): listen to it, then
keep it, or discard it. It stays out of the library, and nothing else touches it, until then."""
from __future__ import annotations

import asyncio
import logging
import shutil
from dataclasses import replace
from pathlib import Path

from ..convert import ConvertError
from ..fingerprint import AcousticReference
from ..library import clear_request_tmp
from ..models import Request, RequestState
from ..picked import HeldPick, held_pick, listening_copy
from ..verify import ToolMissing, VerifyError, probe, verify
from .picked import Checked
from .records import query_candidate

log = logging.getLogger(__name__)
HEARD_S = 3
GONE = "This file isn't here any more. Search again to pick a copy."
NOT_ADDED = ("The file couldn't be added to your library. Check that there is enough free space, then try "
             "again.")
NOT_NOW = "The file couldn't be checked right now, so it wasn't added to your library. Try again."


class HeldPickMixin:
    """Part of `Worker`, which supplies the state these methods read."""

    def _held(self, request_id: int, rejection_id: object = None) -> tuple[Request, HeldPick]:
        """The request and its held file. With `rejection_id`, only when that is the file the page was showing."""
        req = self.store.get_request(request_id)
        if req.state == RequestState.FILING:
            raise ValueError("This file is already being added to your library.")
        held = held_pick(self.store, request_id) if req.state == RequestState.REJECTED else None
        if held is None or (rejection_id is not None and rejection_id != held.rejection.id):
            raise ValueError(GONE)
        return req, held

    def _note(self, held: HeldPick, **what) -> None:
        held.about.update(what)
        self.store.set_rejection_analysis(held.rejection, held.analysis)

    async def heard_held_pick(self, request_id: int, rejection_id: object, seconds: object) -> Request:
        """The page played this very file for `seconds`. Stored with the file, so it survives a restart."""
        req, held = self._held(request_id, rejection_id or 0)
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not seconds >= HEARD_S:
            raise ValueError(f"Listen to at least {HEARD_S} seconds of the file first.")
        if not held.listened:
            self._note(held, listened=True)
        return req

    async def discard_held_pick(self, request_id: int, rejection_id: object) -> Request:
        """Delete the held file, and only that. The row stays as the record of what happened."""
        _, held = self._held(request_id, rejection_id or 0)
        if not self._delete_held(held.path):
            raise ValueError("The file couldn't be deleted. Stop playing it, then try again.")
        self._note(held, discarded=True)
        self.store.clear_rejection_audio(held.rejection.id)
        log.info("req#%d: the held file was discarded", request_id)
        return self.store.get_request(request_id)

    async def keep_held_pick(self, request_id: int) -> Request:
        """Put the held file in the library. It is measured again and the track carries what the checks say, so
        it never reads as one that passed."""
        req, held = self._held(request_id)
        if not held.listened:
            raise ValueError("Listen to the file first, then you can keep it.")
        # Before anything is awaited: a second press, Remove and Discard are all refused from here on
        self._set_state(req, RequestState.FILING)
        try:
            await self._keep(req, held)
            if self.store.get_request(request_id).state == RequestState.DUPLICATE:
                raise ValueError(self._owned_already())      # a file took its place while it was being tagged
        except BaseException as e:
            # Whatever went wrong, or the app closing: the person still has the file and the choice
            if self.store.get_request(request_id).state in (RequestState.FILING, RequestState.DUPLICATE):
                self.store.update_request(request_id, state=RequestState.REJECTED, track_id=None)
            if isinstance(e, ValueError) or not isinstance(e, Exception):
                raise
            log.exception("req#%d: could not keep the held file", request_id)
            unchecked = isinstance(e, (ToolMissing, VerifyError, ConvertError))
            raise ValueError(NOT_NOW if unchecked else NOT_ADDED) from e
        finally:
            clear_request_tmp(self.settings.tmp_dir, request_id)
        if self._delete_held(held.path):          # else `_drop_decided` tries again later
            self.store.clear_rejection_audio(held.rejection.id)
        return self.store.get_request(request_id)

    async def _keep(self, req: Request, held: HeldPick) -> None:
        s, about = self.settings, held.about
        source = {"provider": about.get("provider") or "soulseek", "attempt_id": about.get("attempt_id"),
                  "source_fmt": about.get("source_fmt") or held.path.suffix.lstrip(".")}
        s.tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp = s.tmp_dir / f"req{req.id}-lossless{held.path.suffix}"
        async with self._cpu:
            await asyncio.to_thread(shutil.copy2, held.path, tmp)      # the held file itself is never changed
            probed = await asyncio.to_thread(probe, tmp)
            verdict = await asyncio.to_thread(verify, tmp, s.spectrogram_dir, f"req{req.id}-kept", s.verification_rule)
        fp, unsure, stored = None, False, self.store.get_reference(req.id)
        if stored and about.get("recording") != "not_checked":
            fp, unsure = await self._compare_picked(tmp, AcousticReference.from_dict(stored))
            if unsure and about.get("recording") == "mismatch":
                fp, unsure = replace(fp, status="failed"), False      # still what the person was warned about
            if not unsure and fp.status not in ("matched", "failed"):
                raise ValueError(NOT_NOW)
        checked = Checked(tmp, probed.duration_s, verdict, None if unsure else fp,
                          fp.reason if unsure else about.get("reason") or "", unsure)
        news = {w for w, on in (("quality", checked.quality_doubt), ("recording", checked.mismatch or unsure)) if on}
        if not news <= set(about.get("warnings", [])):
            # The rules changed since it was held. The person listened knowing less than this
            self._note(held, warnings=sorted(news | set(about.get("warnings", []))), listened=False,
                       recording="mismatch" if checked.mismatch else "not_checked" if unsure else about.get("recording"),
                       reason=fp.reason if checked.mismatch or unsure else about.get("reason"))
            raise ValueError("There is a new warning about this file. Listen to it again, then decide.")
        cand = query_candidate(req.query(), req.id)
        if self._picked_in_library(req.query(), cand, checked.duration_s) is not None:
            raise ValueError(self._owned_already())
        checked.path, checked.verdict = await self._convert_picked(checked)
        await self._file_picked(req, cand, checked, source, kept=True)

    @staticmethod
    def _owned_already() -> str:
        return "Your library already has this track, so this file wasn't added. You can discard it."

    def _delete_held(self, path: Path) -> bool:
        """Only ever a file in the folder for held files, whatever the row says, and its copy to listen to."""
        if not path.resolve().is_relative_to(self.settings.rejected_dir.resolve()):
            return False
        try:
            listening_copy(path).unlink(missing_ok=True)      # first: it is the one the page may be playing
            path.unlink(missing_ok=True)
        except OSError as e:           # Windows refuses while the page still plays it
            log.warning("could not delete the held file %s: %s", path.name, e)
            return False
        return True

    def _drop_decided(self) -> None:
        """Held files whose track is in the library already, that could not be deleted at the time."""
        for rejection in self.store.leftover_held_picks():
            if self._delete_held(Path(rejection.audio_path)):
                self.store.clear_rejection_audio(rejection.id)
