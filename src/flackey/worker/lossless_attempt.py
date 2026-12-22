"""One request's lossless path: each spelling, each provider, each ranked pick, recorded
as an attempt row."""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..attempts import AttemptRecorder
from ..config import Settings
from ..convert import ConvertError, to_format
from ..fingerprint import AcousticReference
from ..lossless import (
    IDENTITY_RANKERS,
    LosslessFile,
    Reference,
    downloaded_cut,
    downloaded_mix,
    extended_reference,
    pick,
    policy_from_settings,
    reference_for,
    same_recording,
    search_text,
    transfer_ceiling_s,
)
from ..models import HELD_LOSSLESS, Candidate, CatalogTrack, Request, RequestState, norm
from ..source import LosslessError, LosslessProvider, SlowRule, TooSlow, TransferProgress
from ..tag import tags_as_arrived
from ..verify import Disguised, ToolMissing, VerifyError, probe, summary, verify
from ..version import EXTENDED, check_version, split_version, wants_extended
from . import usage
from .policy import (
    COOLOFF_WINDOWS_S,
    MAX_SLOW_SWITCHES,
    NEVER_SENT_OUTCOMES,
    PEER_STUCK_OUTCOMES,
    SECOND_PICK_AFTER,
    SECOND_SEARCH_AFTER,
    SLOW_FALLBACK_AFTER,
    SLOW_RATE_FRACTION,
    SWITCH_ALLOWANCE_S,
    SWITCH_GAIN,
)
from .records import (
    CATALOG_SOURCE,
    QUERY_SOURCE,
    Acoustic,
    LosslessHit,
    catalog_candidate,
    query_candidate,
)

log = logging.getLogger(__name__)
# Kept free on top of what a pick needs, so filing it never fills the disk the library and database are on.
DISK_MARGIN_BYTES = 256 * 1024 * 1024
# How far the length a file probes at may sit from the length its peer advertised. Encoders round, and a
# peer's client reports whole seconds; a gap past this is a different file than the one the caps passed.
DURATION_SLACK_S = 10
DURATION_SLACK_FRACTION = 0.05


def free_bytes(path: Path) -> int:
    """Free space on the volume `path` is on, or will be on once it is created."""
    for p in (path, *path.parents):
        if p.exists():
            return shutil.disk_usage(p).free
    return 0


# How much shorter than the download a lossless conversion may come out: container rounding only.
CONVERT_SLACK_S = 1.0


def duration_agrees(advertised_s: float | None, probed_s: float) -> bool:
    if advertised_s is None:
        return False
    return abs(probed_s - advertised_s) <= max(DURATION_SLACK_S, advertised_s * DURATION_SLACK_FRACTION)


def pass_outcome(outcomes: list[str | None]) -> str | None:
    """What a pass through the spelling ladder found, from each spelling's outcome in order. The last one,
    except that "nothing matched" never hides an earlier "the copies offered were a different recording":
    a later spelling finding nothing says nothing about the copies an earlier one did find. Read as
    `no_pick`, that pass used to come back in 15 minutes to download the same wrong files again, and told
    the owner nothing had matched; as `fingerprint_failed` it waits for the people online to change."""
    last = outcomes[-1] if outcomes else None
    return "fingerprint_failed" if last == "no_pick" and "fingerprint_failed" in outcomes else last


def slow_rule_for(nxt: LosslessFile, settings: Settings) -> SlowRule:
    """When the transfer before `nxt` is slow enough to give up for it: below the absolute rate cap and half
    what `nxt` advertises, with more time to go than the finish floor and twice `nxt`'s projected time.
    Only for an `nxt` that advertises a speed (the caller checks)."""
    projected_s = nxt.size / nxt.upload_speed_bps + SWITCH_ALLOWANCE_S
    return SlowRule(grace_s=settings.lossless_slow_grace_s, spare_from=settings.lossless_slow_spare_from,
                    finish_s=max(settings.lossless_slow_finish_s, SWITCH_GAIN * projected_s),
                    max_rate_bps=min(settings.lossless_slow_rate_bps, SLOW_RATE_FRACTION * nxt.upload_speed_bps))


def switch_back_rule_for(dropped: LosslessFile, rate_bps: float, settings: Settings) -> SlowRule:
    """For the pick a slow copy was given up for: end it, for that copy, once it measures slower than the
    copy did and its remaining bytes would take longer than fetching that copy again from the first byte
    (with the same allowance for a queue and first byte as a switch counts)."""
    return SlowRule(grace_s=settings.lossless_slow_grace_s, spare_from=settings.lossless_slow_spare_from,
                    finish_s=dropped.size / rate_bps + SWITCH_ALLOWANCE_S, max_rate_bps=rate_bps)


def never_sent(outcome: str, last_state: str | None, had_bytes: bool) -> bool:
    """Whether a failed transfer says its peer took the pick and sent nothing (`NEVER_SENT_OUTCOMES`). A
    transfer_failed counts only when slskd itself ended the transfer short of success with no byte in --
    timed out, rejected, errored -- and not when it was cancelled: that is this end's doing."""
    if had_bytes or outcome not in NEVER_SENT_OUTCOMES:
        return False
    if outcome != "transfer_failed":
        return True
    state = last_state or ""
    return state.startswith("Completed") and "Succeeded" not in state and "Cancelled" not in state


def same_destination(a: LosslessFile, b: LosslessFile) -> bool:
    """Whether slskd would write both files to one path: the last folder segment and the file name, which is
    all `slskd.local_path_for` keeps. Compared without case, as the Mac's and Windows' disks do, so a near
    miss counts as the same place -- the safe side, since that only skips a race."""
    def where(f: LosslessFile) -> tuple[str, str]:
        return f.folder.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].casefold(), f.name.casefold()
    return where(a) == where(b)


@dataclass
class Race:
    """How `LosslessMixin._race` ended. `landed` is the kept copy (file, path, pick); `failed` the picks that
    ended without landing, each with its outcome and any TooSlow measured; `lost` the pick cancelled when
    the other landed, and whether it had sent anything by then."""
    started: bool = False
    landed: tuple[LosslessFile, Path, int] | None = None
    failed: list[tuple[LosslessFile, str, list[TooSlow]]] = field(default_factory=list)
    lost: LosslessFile | None = None
    lost_moved: bool = False


class LosslessMixin:
    """Part of `Worker`, which supplies the state these methods read."""

    def _reference(self, req: Request, cand: Candidate, catalog: CatalogTrack | None) -> Reference:
        """`from_query` says the words in this reference are the request's own. That is a fact about where
        `reference_for` read them, not about which candidate was passed: a query candidate with a stored
        record still searches and tags from the record, because the catalog wins inside `reference_for`."""
        ref = reference_for(catalog, cand, req.query_duration_s, req.query_version)
        return replace(ref, from_query=True) if cand.source == QUERY_SOURCE and catalog is None else ref


    def _search_references(self, req: Request, cand: Candidate, catalog: CatalogTrack | None) -> list[Reference]:
        """What to type into the network, in order: a stored record's spelling (a Beatport record kept from
        before Beatport was removed, or the record a library track was filed under), then the chosen
        record's, then the request's own words, then the other readings of a noisy title -- each only when its
        tokens differ from what came before. A wrong record redirects the first search to a different track
        (`Power Of Celtic` was searched as `The Power Of The Dark Side`); the fingerprint rejecting that
        search is what lets the next spelling run.

        Every reference keeps `_reference`'s meaning of `from_query` -- these words are the request's own --
        so whichever one comes back attached to the hit says where the tags belong."""
        refs: list[Reference] = []
        if catalog is not None:
            refs.append(self._reference(req, catalog_candidate(catalog), catalog))
        if cand.source not in (CATALOG_SOURCE, QUERY_SOURCE):
            refs.append(self._reference(req, cand, catalog))
        query = req.query()
        if query.artist and query.title:
            refs.append(self._reference(req, query_candidate(query, req.id), None))
        # Then the title's other readings (`identify.interpretations`), last: they are guesses at a noisy
        # title, so each costs a search only after every spelling above has missed.
        refs.extend(self._reference(req, c, None) for c in self._reading_spellings(req))
        seen: list[set[str]] = []
        out: list[Reference] = []
        for ref in refs:
            tokens = set(norm(search_text(ref)).split())
            if tokens in seen:
                continue
            seen.append(tokens)
            out.append(ref)
        # A bare-artist request on the catalog-less path leaves `refs` empty; the candidate that got this
        # far is still worth one search, which is exactly what ran before the sequence existed.
        return out or [self._reference(req, cand, catalog)]


    async def _try_lossless(self, req: Request, cand: Candidate, catalog: CatalogTrack | None,
                            acoustic: Acoustic, *, prefer_extended: bool | None = None,
                            extended_only: bool = False) -> LosslessHit | None:
        """Ask each provider in turn for a verified, fingerprinted, converted lossless file, one spelling at
        a time. Never raises; every miss is an attempt row with an outcome (spec §5, §11).

        With the owner preferring extended mixes (`prefer_extended`, the setting unless a caller says), the
        first spelling is searched twice more before the ladder, for its extended mix alone ("extended",
        then "club mix"), and every
        spelling after it ranks an extended cut first (issue #187). That search's miss is no answer about
        the track, so the ladder then runs exactly as it would have. `extended_only` stops after it: the
        normal version is in the library already."""
        try:
            refs = self._search_references(req, cand, catalog)
            policy = policy_from_settings(self.settings)
        except Exception:  # nothing was written yet; the safe fallback is Deezer, no attempt row to close
            log.exception("req#%d could not build a lossless reference/policy", req.id)
            return None
        prefer = self.settings.prefer_extended if prefer_extended is None else prefer_extended
        if prefer and wants_extended(req.query_version) and wants_extended(refs[0].mix_name):
            # "club mix" second: uploads of a club mix often never say extended
            refs = ([extended_reference(refs[0]), extended_reference(refs[0], "club mix")]
                    + [replace(r, prefer_extended=True) for r in refs])
        if extended_only:
            refs = [r for r in refs if r.cut == EXTENDED]
        # Cleared first, so a pass that is cut short (the app closing mid-search) leaves the readers on its
        # own attempt rows rather than on the verdict of the pass before it.
        self.store.set_lossless_verdict(req.id, None)
        await self._cancel_leftovers()      # the previous run's transfers go before this pass's first one
        outcomes: list[str | None] = []
        for ref in refs:
            query = search_text(ref)
            outcome: str | None = None
            for provider in self.providers:
                rec = None
                try:
                    rec = AttemptRecorder(self.store, self.settings.lossless_raw_dir, req.id, provider.name,
                                          query, clock=self.clock)
                    self.store.update_request(req.id, fetch_source=provider.name)
                    hit = await self._attempt(provider, rec, req, ref, policy, acoustic)
                except Exception as e:  # the worker must survive any bug in the lossless path
                    log.exception("req#%d lossless attempt %s crashed", req.id, rec.id if rec else "?")
                    if rec is not None:
                        # Two writes, two tries: the event is a detail, the outcome is what the next pass
                        # reads back, so a failed event must not skip closing the row.
                        try:
                            rec.event("error", type=type(e).__name__, message=str(e)[:300])
                        except Exception:
                            log.exception("req#%d could not record the lossless attempt's error", req.id)
                        try:
                            rec.finish("transfer_failed")
                        except Exception:  # the recovery write can fail too; the row may stay NULL, we still fall back
                            log.exception("req#%d could not record the failed lossless attempt", req.id)
                    hit = None
                finally:
                    # However this attempt ended, the bar it was driving is over. Leaving the last position
                    # published would strand a full-looking bar on a row that has moved on. Only this
                    # request's bar: the other tracks are still downloading.
                    self._publish_progress(req.id, None)
                if hit is not None:
                    self.store.set_lossless_verdict(req.id, "filed")
                    self._drop_held(req.id)          # a copy that passed beats one that was held back
                    return hit
                if rec is not None:
                    outcome = self.store.get_attempt(rec.id).outcome
            if ref.cut == EXTENDED:
                continue        # the extended mix's miss says nothing about the track: on to the ladder
            # Only an answer about *this spelling* earns the next one. `outcome` is the last provider's.
            outcomes.append(outcome)
            if outcome not in SECOND_SEARCH_AFTER:
                break
        # What `_no_route`, `_lossless_allowed` and `_lossless_miss_line` read back for this pass
        self.store.set_lossless_verdict(req.id, pass_outcome(outcomes))
        return None


    async def _attempt(self, provider: LosslessProvider, rec: AttemptRecorder, req: Request, ref: Reference,
                       policy, acoustic: Acoustic) -> LosslessHit | None:
        s = self.settings
        health = await provider.health()
        self.status["lossless_provider"] = {"name": provider.name, **health}
        if health.get("status") != "ok":
            rec.event("unavailable", status=health.get("status"),
                      **({"error": health["error"]} if health.get("error") else {}))
            rec.finish("unavailable")
            return None
        rec.event("search_started", query=rec.query)
        try:
            files = await provider.search(rec.query, wait_s=s.lossless_search_wait_s, on_raw=rec.raw)
        except LosslessError as e:
            rec.event("search_failed", error=str(e))
            rec.finish(e.outcome)
            return None
        rec.event("search_completed", files=len(files), peers=len({f.username for f in files}))
        cooling = self._with_cooling(policy, rec, {f.username for f in files})
        # The pick reads every name a peer sent, and those are the peer's to choose: off the event loop,
        # so the page and the inbox keep answering. It touches nothing but its arguments.
        report = await asyncio.to_thread(pick, files, ref, cooling)
        self.store.update_attempt(rec.id, report=report.to_dict())
        rec.event("pick", summary=report.summary)
        if report.chosen is None:
            rec.finish("no_pick")
            return None
        outcome = "no_pick"
        # Peers that held a pick in their queue until it timed out. Their other files would wait in the same
        # queue, so the next pick goes to someone else: one peer sharing a whole album once took every pick
        # of a request while another peer had the song with a free slot (2026-10-14).
        stuck_peers: set[str] = set()
        refused = []                                  # files the fingerprint said are another recording
        # Copies given up as too slow. Each was arriving, so it is what the attempt comes back to when the
        # pick it was given up for leads nowhere: losing a working lossless copy to a switch that failed is
        # worse than the wait the switch tried to save.
        slow_copies: list[tuple[LosslessFile, float]] = []      # with the rate each was measured at
        promised = None                               # the pick a too-slow switch was made for
        stopped = False                               # ended on a verdict that no other copy can change
        n = 0
        raced = False                                 # one race per attempt: never more than two in flight
        tried: set[int] = set()                       # survivors already fetched by a race, by id()

        def budget_s(f) -> float:
            # What one pick may cost, for this file: the queue wait is left out because the pick about to
            # start still has its own, and charging it twice is what would close this gate the moment the
            # ceiling grew with the file.
            return s.lossless_search_wait_s + s.lossless_first_byte_s + transfer_ceiling_s(f.size, s)

        def disk_short(f, pick: int) -> bool:
            # The download lands in slskd's folder, is moved to tmp_dir and converted next to itself there:
            # room for all three on each, so either folder may share the other's disk.
            need = 3 * f.size + DISK_MARGIN_BYTES
            short = [str(d) for d in (s.slskd_downloads, s.tmp_dir) if free_bytes(d) < need]
            if short:
                rec.event("disk_full", pick=pick, need_bytes=need, folders=short)
            return bool(short)

        def identity(f) -> tuple:
            return tuple(fn(f, ref) for _, fn in IDENTITY_RANKERS)

        def slow_rule(i: int, file):
            """The too-slow rule for the `i`th survivor, and the pick it would be given up for -- or neither.
            That pick is the one the loop would really try next (the same skips, with this peer among the
            stuck), and it must be worth the trade on its own word: the same song, version and length by
            the rankers (never a copy they trust less), a free slot, and an advertised speed to project
            from. See `Settings.lossless_slow_grace_s` for the numbers."""
            if len(slow_copies) >= MAX_SLOW_SWITCHES or n >= s.lossless_max_picks:
                return None, None
            nxt = next((f for f in report.survivors[i + 1:]
                        if f.username != file.username and f.username not in stuck_peers
                        and not any(same_recording(f, r, ref.artist) for r in refused)), None)
            if (nxt is None or not nxt.has_free_slot or nxt.upload_speed_bps <= 0
                    or identity(nxt) != identity(file)):
                return None, None
            return slow_rule_for(nxt, s), nxt

        def race_pick(i: int, file):
            """The copy to start beside the `i`th survivor if that one stalls, or None. As careful as the
            too-slow switch about what it is worth starting: the same song, version and length by the
            rankers, on a free slot, from a peer not already holding us in its queue -- and one that slskd
            would not write to the same place, since two transfers of one derived path wait on each other."""
            if raced or s.lossless_race_after_s <= 0 or n >= s.lossless_max_picks or file is promised or slow_copies:
                return None
            return next((f for f in report.survivors[i + 1:]
                         if f.username != file.username and f.username not in stuck_peers
                         and id(f) not in tried and f.has_free_slot and identity(f) == identity(file)
                         and not same_destination(f, file)
                         and not any(same_recording(f, r, ref.artist) for r in refused)), None)

        def settle(file, outcome: str, measured: list[TooSlow], nxt) -> bool:
            """Book one pick that did not file; True when the attempt stops here."""
            nonlocal stopped, promised
            if outcome not in SECOND_PICK_AFTER:
                stopped = outcome not in SLOW_FALLBACK_AFTER
                return True
            if outcome in PEER_STUCK_OUTCOMES:
                stuck_peers.add(file.username)
            if outcome == "too_slow" and file is promised:
                return True                           # straight back to the copy it replaced, below
            if outcome == "too_slow":
                slow_copies.append((file, measured[0].speed_bps))
                promised = nxt
            if outcome == "fingerprint_failed":
                refused.append(file)
            return False

        for i, file in enumerate(report.survivors):
            if id(file) in tried:
                continue
            if file.username in stuck_peers:
                continue
            if any(same_recording(file, r, ref.artist) for r in refused):
                rec.event("skip_same_recording", peer=file.username, file=file.name)
                continue
            if n == s.lossless_max_picks:
                break
            n += 1
            # The pick a slow transfer was given up for is let through: the switch promised it a turn, and
            # leaving the slow copy only to stop here would have been the worst of both.
            if n > 1 and file is not promised and rec.elapsed_ms() / 1000 > budget_s(file):
                rec.event("budget_exhausted", pick=n)
                break
            # A full disk is no fact about this peer, so no later pick is tried either.
            if disk_short(file, n):
                outcome, stopped = "transfer_failed", True
                break
            if file is promised:
                # The pick a copy was given up for has only its peer's word to go on, and that word can be
                # stale. Crawling below the copy it replaced, it would hold the attempt to its own ceiling
                # (5300 s for 106 MB) with no further switch allowed -- so it goes back to that copy instead.
                slow, nxt = switch_back_rule_for(*slow_copies[0], s), None
            else:
                slow, nxt = slow_rule(i, file)
            measured: list[TooSlow] = []
            racer = race_pick(i, file)
            if racer is None:
                hit, outcome = await self._download_and_check(provider, rec, req, ref, file, n, acoustic, slow,
                                                              measured)
                if hit is not None:
                    return self._filed(rec, hit)
                if settle(file, outcome, measured, nxt):
                    break
                continue

            def may_race(racer=racer, n=n) -> bool:
                # Asked once the first pick has stalled, so the budget and the disk are as they are then.
                return rec.elapsed_ms() / 1000 <= budget_s(racer) and not disk_short(racer, n + 1)

            race = await self._race(provider, rec, req, file, n, slow, measured, racer, may_race)
            if race.started:
                n, raced = n + 1, True
                tried.add(id(racer))
            # A copy the race started is already fetched, so a too-slow first pick has no switch left to promise.
            stop = False
            for f, f_outcome, f_measured in race.failed:
                outcome = f_outcome
                stop = settle(f, f_outcome, f_measured, None if race.started else nxt) or stop
            if race.landed is None:
                if stop:
                    break
                continue
            won, landed, won_n = race.landed
            if race.lost is not None and not race.lost_moved:
                stuck_peers.add(race.lost.username)   # its queue held us while the other copy came in whole
                # Booked across requests only when the loser is the stalled first pick, which sat the whole
                # race delay and more: a racer cancelled seconds after it was asked had no time to send.
                if race.lost is file and race.lost.username != won.username:
                    self._never_sent(rec, req, race.lost.username)
            hit, outcome = await self._check_landed(rec, req, ref, won, landed, acoustic, won_n)
            if hit is not None:
                return self._filed(rec, hit)
            if settle(won, outcome, [], None) or stop:
                break
        # Out of picks, budget or survivors with a slow copy given up on the way: fetch it again, to the end
        # this time, whatever the pick limit says -- it is the one copy known to arrive.
        back = next((f for f, _ in slow_copies if not any(same_recording(f, r, ref.artist) for r in refused)),
                    None)
        if back is not None and not stopped:
            if disk_short(back, n + 1):
                outcome = "transfer_failed"
            else:
                rec.event("slow_fallback", pick=n + 1, peer=back.username, file=back.name)
                hit, outcome = await self._download_and_check(provider, rec, req, ref, back, n + 1, acoustic)
                if hit is not None:
                    return self._filed(rec, hit)
        rec.finish(outcome)
        return None

    def _with_cooling(self, policy, rec: AttemptRecorder, peers: set[str]):
        """`policy` with the peers in this search that are cooling off after sending nothing, read fresh
        for every search: another request may have booked one a moment ago. The timeline says how long
        each has left; the pick summary says what that did to the order."""
        try:
            cooling = {u: v for u, v in self.store.cooling_peers().items() if u in peers}
        except Exception:     # a memory of bad peers is an optimisation; the pick goes on without it
            log.exception("could not read the peers cooling off")
            return policy
        if cooling:
            rec.event("cooling_peers", peers={u: {"no_sends": n, "until": t.isoformat(timespec="seconds")}
                                              for u, (n, t) in sorted(cooling.items())})
        return replace(policy, cooling_users=frozenset(cooling))

    def _never_sent(self, rec: AttemptRecorder, req: Request, peer: str) -> None:
        """Book a peer that took a pick and sent no byte, so the next requests try other copies first."""
        try:
            booked = self.store.peer_never_sent(peer, COOLOFF_WINDOWS_S)
        except Exception:
            log.exception("req#%d could not book %r as sending nothing", req.id, peer)
            return
        if booked is not None:
            n, until = booked
            rec.event("peer_cooloff", peer=peer, no_sends=n, until=until.isoformat(timespec="seconds"))
            log.info("req#%d %r sent nothing (%d in a row): other copies go first until %s", req.id, peer, n,
                     until.isoformat(timespec="seconds"))

    def _sent(self, req: Request, peer: str) -> None:
        try:
            self.store.peer_sent(peer)
        except Exception:
            log.exception("req#%d could not clear %r's cool-off", req.id, peer)

    @staticmethod
    def _filed(rec: AttemptRecorder, hit: LosslessHit) -> LosslessHit:
        try:
            rec.finish("filed")
        except Exception:
            hit.path.unlink(missing_ok=True)  # spec §13: every outcome leaves tmp_dir empty
            raise
        return hit


    async def _download_and_check(self, provider: LosslessProvider, rec: AttemptRecorder, req: Request, ref: Reference,
                                  file, n: int, acoustic: Acoustic,
                                  slow: SlowRule | None = None,
                                  measured: list[TooSlow] | None = None) -> tuple[LosslessHit | None, str]:
        """`measured` collects the TooSlow a transfer was given up with, for the rate it was measured at."""
        landed, outcome = await self._fetch(provider, rec, req, file, n, slow, measured)
        if landed is None:
            return None, outcome
        return await self._check_landed(rec, req, ref, file, landed, acoustic, n)

    async def _race(self, provider: LosslessProvider, rec: AttemptRecorder, req: Request, file, n: int,
                    slow: SlowRule | None, measured: list[TooSlow], racer, may_race) -> Race:
        """Fetch `file`; if it has sent nothing after `lossless_race_after_s`, fetch `racer` beside it and keep
        whichever lands first. The other is cancelled -- which tells slskd to drop the transfer, so the peer
        stops sending and its queue slot goes back -- and a copy that landed in the same moment is deleted.
        Only the landing is raced: checking and filing happen after, on the one copy kept.

        The row's progress bar follows one transfer at a time (the first to send a byte, the first pick
        until then), and the attempt's first-byte time is that transfer's, so nothing is counted twice."""
        s = self.settings
        lead = {"file": file}
        moved: set[int] = set()
        racer_measured: list[TooSlow] = []
        out = Race()
        tasks = {asyncio.create_task(self._fetch(provider, rec, req, file, n, slow, measured, lead=lead,
                                                 moved=moved)): (file, n, measured)}
        try:
            done, _ = await asyncio.wait(set(tasks), timeout=s.lossless_race_after_s)
            if not done and id(file) not in moved and may_race():
                rec.event("race", pick=n + 1, peer=racer.username, file=racer.name, stalled_pick=n,
                          after_s=s.lossless_race_after_s)
                tasks[asyncio.create_task(self._fetch(provider, rec, req, racer, n + 1, None, racer_measured,
                                                      lead=lead, moved=moved))] = (racer, n + 1, racer_measured)
                out.started = True
            pending = set(tasks)
            while pending and out.landed is None:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    f, f_n, f_measured = tasks[t]
                    landed, outcome = t.result()
                    if landed is None:
                        out.failed.append((f, outcome, f_measured))
                    elif out.landed is None:
                        out.landed = (f, landed, f_n)
                    else:                             # both landed on the same poll: one copy is enough
                        landed.unlink(missing_ok=True)
                        rec.event("race_lost", pick=f_n, peer=f.username, landed=True)
            for t in pending:
                t.cancel()
            for t, result in zip(pending, await asyncio.gather(*pending, return_exceptions=True)):
                f, f_n, _ = tasks[t]
                if isinstance(result, tuple) and result[0] is not None:
                    result[0].unlink(missing_ok=True)  # finished in the moment it was being cancelled
                out.lost, out.lost_moved = f, id(f) in moved
                rec.event("race_lost", pick=f_n, peer=f.username, had_bytes=out.lost_moved)
                log.info("req#%d race: kept pick %d, cancelled pick %d from %r", req.id, out.landed[2], f_n,
                         f.username)
        except BaseException:
            # The owner stopped the request, or something broke: neither transfer may outlive this call.
            # A copy already landed is no one's now: it sits under a claimed name no later sweep would find.
            for t in tasks:
                t.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            if out.landed is not None:
                out.landed[1].unlink(missing_ok=True)
            for result in results:
                if isinstance(result, tuple) and result[0] is not None:
                    result[0].unlink(missing_ok=True)
            raise
        return out

    async def _fetch(self, provider: LosslessProvider, rec: AttemptRecorder, req: Request, file, n: int,
                     slow: SlowRule | None = None, measured: list[TooSlow] | None = None, *,
                     lead: dict | None = None, moved: set[int] | None = None) -> tuple[Path | None, str]:
        """One pick's transfer: the landed file, or None and the outcome it ended with. `lead` and `moved`
        are shared by the two transfers of a race (see `_race`); alone, the transfer always leads."""
        s = self.settings
        rec.event("enqueue", pick=n, peer=file.username, file=file.name, size=file.size)
        seen = {"state": None, "first_byte": False}

        def leads(p: TransferProgress) -> bool:
            if lead is None:
                return True
            if p.bytes > 0 and moved is not None and id(file) not in moved:
                moved.add(id(file))
                if id(lead["file"]) not in moved:
                    lead["file"] = file               # the first to send a byte takes the bar
            return lead["file"] is file

        def progress(p: TransferProgress) -> None:
            # Live, for the row's progress bar. The timeline below records *changes* (that is what a
            # timeline is for); this is the current position, republished on every poll, and cleared in
            # `_try_lossless`'s finally so a bar never outlives the transfer it belongs to.
            shown = leads(p)
            if shown:
                self._publish_progress(req.id, {
                    "request_id": req.id, "bytes": p.bytes, "size": p.size, "peer": file.username,
                    "pct": round(100 * p.bytes / p.size) if p.size else 0,
                    "speed_bps": p.speed_bps, "pick": n, "state": p.state})
            if p.state != seen["state"]:
                seen["state"] = p.state
                rec.event("transfer_state", pick=n, state=p.state, pct=round(100 * p.bytes / max(p.size, 1)),
                          speed_kbps=round(p.speed_bps / 1000))
            if p.first_byte_ms is not None and not seen["first_byte"]:
                seen["first_byte"] = True
                rec.event("first_byte", pick=n, ms=p.first_byte_ms)
                if shown:
                    self.store.update_attempt(rec.id, first_byte_ms=p.first_byte_ms)

        try:
            landed = await provider.download(file, first_byte_s=s.lossless_first_byte_s,
                                             total_s=transfer_ceiling_s(file.size, s), poll_s=s.lossless_poll_s,
                                             queue_wait_s=s.lossless_queue_wait_s, stall_s=s.lossless_stall_s,
                                             slow=slow, on_progress=progress, on_raw=rec.raw)
        except TooSlow as e:
            # Its own event, not `transfer_failed`: the peer did send, and a failure report or replay reading
            # this timeline should see a switch, with how slow it was, rather than a refusal.
            rec.event("too_slow", pick=n, peer=file.username, pct=e.pct, speed_kbps=round(e.speed_bps / 1000),
                      left_s=round(e.left_s), error=str(e))
            if measured is not None:
                measured.append(e)
            return None, e.outcome
        except LosslessError as e:
            rec.event("transfer_failed", pick=n, error=str(e))
            if never_sent(e.outcome, seen["state"], seen["first_byte"]):
                self._never_sent(rec, req, file.username)
            return None, e.outcome
        self._sent(req, file.username)
        return landed, ""

    async def _check_landed(self, rec: AttemptRecorder, req: Request, ref: Reference, file, landed: Path,
                            acoustic: Acoustic, n: int) -> tuple[LosslessHit | None, str]:
        """A landed transfer, moved off slskd's folder and checked through to a converted file."""
        s = self.settings
        rec.event("completed", pick=n, ms=rec.elapsed_ms(), bytes=landed.stat().st_size)
        s.tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp = s.tmp_dir / f"req{req.id}-lossless.{file.extension}"    # never the peer's file name (spec §16.2)
        try:
            shutil.move(str(landed), str(tmp))
        except OSError as e:
            rec.event("move_failed", error=str(e))
            landed.unlink(missing_ok=True)
            return None, "transfer_failed"
        hit, outcome = await self._check_and_convert(rec, req, ref, file, tmp, acoustic)
        if hit is None:
            tmp.unlink(missing_ok=True)
        return hit, outcome


    async def _check_and_convert(self, rec: AttemptRecorder, req: Request, ref: Reference, file,
                                 tmp: Path, acoustic: Acoustic) -> tuple[LosslessHit | None, str]:
        s = self.settings
        self._publish_phase(req.id, "verifying")
        try:
            async with self._cpu:
                probed = await asyncio.to_thread(probe, tmp)
                if not duration_agrees(file.length_s, probed.duration_s):
                    # The caps in lossless.py judged the peer's word; this is the file that came.
                    rec.event("duration_mismatch", advertised_s=file.length_s, probed_s=round(probed.duration_s, 1))
                    return None, "verify_failed"
                timer = usage.Timer()
                verdict = await asyncio.to_thread(verify, tmp, s.spectrogram_dir, f"req{req.id}-lossless-{rec.id}",
                                                  s.verification_rule)
                usage.quality_check(req.id, verdict, summary(verdict.analysis), route="soulseek",
                                    rule=s.verification_rule, run_s=timer.s())
        except ToolMissing as e:
            # This computer cannot check anything, so neither can the next pick: end the attempt here rather
            # than download every survivor to fail it the same way.
            rec.event("verify_unavailable", error=str(e))
            return None, "verify_unavailable"
        except Disguised as e:
            rec.event("verify_failed", error=str(e))
            return None, "verify_failed"
        except VerifyError as e:
            # The file could not be read through -- a transfer cut short, a copy broken at the peer. That is a
            # fact about these bytes, not about where the audio came from, and it used to land in
            # `verify_failed` and reach the owner as "not really lossless" (issue #97).
            rec.event("damaged", error=str(e))
            return None, "damaged"
        if verdict.spectrogram_path:
            self.store.update_attempt(rec.id, spectrogram_path=str(verdict.spectrogram_path))
        # The tier and the numbers behind it ride on the timeline, so a replay or a failure report can see
        # what each family said about a copy, including one measurement-only mode let through (issue #97).
        rec.event("verify", passed=verdict.passed, cutoff_hz=verdict.cutoff_hz, reason=verdict.reason,
                  tier=verdict.level, evidence=summary(verdict.analysis))
        if not verdict.passed:
            if verdict.cutoff_hz and ref.cut != EXTENDED:
                # The main path keeps a spectral refusal for the owner to hear and overrule; so does this one
                # (issue #97), or a genuine master with a mastering lowpass is deleted and the Deezer MP3
                # filed in its place with no way back. Not from an extended-mix search: keeping that would
                # swap the version asked for for another one behind the owner's back.
                self._hold(rec, req, file, tmp, verdict)
            return None, "verify_failed"
        self._publish_phase(req.id, "fingerprinting")
        fp = await self._fingerprint(tmp, acoustic.reference, missing=acoustic.missing, halves=ref.prefer_extended)
        rec.raw("fingerprint", {"preview": fp.preview, "track": fp.track})
        self.store.update_attempt(rec.id, fingerprint=fp.to_dict())
        rec.event("fingerprint", status=fp.status, score=fp.score, offset_s=fp.offset_s, reason=fp.reason)
        if fp.status == "failed":
            return None, "fingerprint_failed"
        if fp.status == "skipped":
            # Nothing acoustic vouched for the file. Not a fact about this peer, so not SECOND_PICK_AFTER:
            # the reference is missing for every survivor alike (issue #68).
            return None, "fingerprint_unavailable"
        # The fingerprint proved the recording, not the release (issue #172): the peer's path and the file's
        # own tags are read for the version now, before the conversion and the tagging replace them
        tags = await asyncio.to_thread(tags_as_arrived, tmp)
        version = check_version(split_version(ref.mix_name, req.query_version), path=file.path, tags=tags)
        if version is not None:
            rec.event("version", status=version.status, reason=version.reason)
        cut = downloaded_cut(file, ref, tags)
        cut_name = downloaded_mix(file, ref, tags) if cut else None
        if cut:
            rec.event("cut", cut=cut)
        self._publish_phase(req.id, "converting")
        t0 = self.clock()
        out: Path | None = None
        try:
            async with self._cpu:
                out = await asyncio.to_thread(to_format, tmp, s.lossless_filing_format, verdict.bit_depth)
                # to_format never returns `src` unchanged, so `tmp` is always the second file here and must
                # always be cleaned up -- at most one temp file from here on (spec §9)
                tmp.unlink(missing_ok=True)
                pr = await asyncio.to_thread(probe, out)
            if pr.duration_s < probed.duration_s - CONVERT_SLACK_S:
                # ffmpeg exits 0 when its `-t` ceiling ends the output early: a cut-off track, not a copy.
                raise ConvertError(f"the converted file is {pr.duration_s:.1f} s, shorter than the "
                                   f"{probed.duration_s:.1f} s download")
            verdict = replace(verdict, fmt=pr.fmt, bitrate_kbps=pr.bitrate_kbps, bit_depth=pr.bit_depth,
                              sample_rate=pr.sample_rate)
        except (ConvertError, VerifyError) as e:
            rec.event("convert_failed", error=str(e))
            # to_format cleans up its own output on an ffmpeg failure; the only leak possible here is a
            # successful conversion whose probe() then raised -- unlink `out` itself, not a guessed name
            # (the flac branch's output stem does not match `tmp.with_suffix(...)`)
            if out is not None:
                out.unlink(missing_ok=True)
            return None, "convert_failed"
        rec.event("convert", fmt=verdict.fmt, ms=int((self.clock() - t0) * 1000))
        return LosslessHit(out, verdict, fp, rec.provider, file.extension, rec.id, ref, version, cut,
                           cut_name, pr.duration_s), "filed"


    def _hold(self, rec: AttemptRecorder, req: Request, file, tmp: Path, verdict) -> None:
        """Move a refused lossless copy into `rejected_dir` and record it, one per request: the first is
        kept, and a later refusal is deleted as before. tmp_dir is left empty either way."""
        if self.store.held_lossless(req.id) is not None:
            return
        kept = self._keep_rejected(req, tmp)
        if kept is None:
            return
        # Not fingerprinted (the quality check stopped it first): `keep_held_lossless` does that. The
        # spectrogram stays with the attempt row, which already owns it.
        self.store.add_rejection(req.id, verdict.reason, verdict.bitrate_kbps, verdict.cutoff_hz, None,
                                 kind=HELD_LOSSLESS, audio_path=kept,
                                 analysis={**(summary(verdict.analysis) or {}), "attempt_id": rec.id,
                                           "provider": rec.provider, "source_fmt": file.extension})
        rec.event("held", reason=verdict.reason)

    def _drop_held(self, request_id: int) -> None:
        held = self.store.held_lossless(request_id)
        if held is not None:
            Path(held.audio_path).unlink(missing_ok=True)
            self.store.clear_rejection_audio(held.id)

    async def keep_held_lossless(self, request_id: int) -> Request:
        """"Keep it anyway" on a Soulseek copy the quality check held back (issue #97): it replaces the lossy
        copy filed instead, or is filed where nothing was.

        What `_check_and_convert` never got to is done here, as `accept_rejection` does for the main path:
        the copy is fingerprinted against the request's reference and refused unless it matches -- the owner
        overrules the quality verdict, not the recording check -- then converted to the filing format. The
        track carries the failed quality check, so the library says it was kept on the owner's word."""
        held = self.store.held_lossless(request_id)
        if held is None:
            raise ValueError("no lossless copy of this track was held back, so there is nothing to keep")
        kept = Path(held.audio_path)
        if not kept.exists():
            self.store.clear_rejection_audio(held.id)
            raise ValueError("the held lossless copy is no longer on disk")
        req = self.store.get_request(request_id)
        track = self.store.get_track(req.track_id) if req.track_id and req.state == RequestState.DONE else None
        if track is None and req.state not in (RequestState.ERROR, RequestState.REJECTED):
            raise ValueError(f"request {request_id} is {req.state.value}; wait for it to finish first")
        if track is not None and track.source_fmt:
            raise ValueError("this track is already filed from a lossless copy")
        cand = (self.store.get_candidate(req.chosen_candidate_id) if req.chosen_candidate_id
                else query_candidate(req.query(), req.id))
        catalog = self.store.get_catalog_track(req.catalog_track_id) if req.catalog_track_id else None
        meta = json.loads(held.analysis or "{}")
        s = self.settings
        s.tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp = s.tmp_dir / f"req{req.id}-held{kept.suffix}"
        shutil.copy2(kept, tmp)
        out: Path | None = None
        try:
            async with self._cpu:
                probed = await asyncio.to_thread(probe, tmp)
                verdict = await asyncio.to_thread(verify, tmp, s.spectrogram_dir, f"req{req.id}-held",
                                                  s.verification_rule)
            stored = self.store.get_reference(req.id)
            fp = await self._fingerprint(tmp, AcousticReference.from_dict(stored)) if stored else None
            if fp is None or fp.status != "matched":
                why = fp.reason if fp is not None else "no acoustic reference for this request"
                raise ValueError(f"the held copy could not be confirmed as the same recording ({why}), so it "
                                 "was not filed")
            async with self._cpu:
                out = await asyncio.to_thread(to_format, tmp, s.lossless_filing_format, verdict.bit_depth)
                pr = await asyncio.to_thread(probe, out)
            if pr.duration_s < probed.duration_s - CONVERT_SLACK_S:
                raise ValueError("the converted copy came out shorter than the held one, so it was not filed")
            verdict = replace(verdict, fmt=pr.fmt, bitrate_kbps=pr.bitrate_kbps, bit_depth=pr.bit_depth,
                              sample_rate=pr.sample_rate)
            ref = self._search_references(req, cand, catalog)[0]
            provider = meta.get("provider") or "slskd"
            source_fmt = meta.get("source_fmt") or kept.suffix.lstrip(".")
            attempt = self.store.get_attempt_for_request(req.id)
            hit = LosslessHit(out, verdict, fp, provider, source_fmt,
                              meta.get("attempt_id") or (attempt.id if attempt else 0), ref,
                              None, "", None, pr.duration_s)
            if track is not None:
                await self._replace_with(track, req, cand, catalog, hit)
                # The swap clears the old file's evidence and records the new one's recording match; the
                # quality verdict it was kept against is added back, so the row does not read as a pass
                ev = summary(verdict.analysis)
                if ev is not None:
                    self.store.add_evidence(track.id, "verification", ev)
                self.store.add_evidence(track.id, "quality_check", {
                    "status": "failed", "kept_by": "owner", "reason": verdict.reason,
                    "bitrate_kbps": verdict.bitrate_kbps, "cutoff_hz": verdict.cutoff_hz})
            else:
                await self._file_track(req, cand, catalog, out, verdict, fp, hit, provider, source_fmt)
                # The lossy copy the request was refused on is moot now that a copy is filed
                other = self.store.get_rejection_for_request(req.id)
                if other is not None and other.audio_path:
                    Path(other.audio_path).unlink(missing_ok=True)
                    self.store.clear_rejection_audio(other.id)
        finally:
            tmp.unlink(missing_ok=True)
            if out is not None:
                out.unlink(missing_ok=True)       # gone already when it was filed; garbage otherwise
        self.store.clear_rejection_audio(held.id)
        kept.unlink(missing_ok=True)
        return self.store.get_request(request_id)

    def _publish_phase(self, request_id: int, phase: str) -> None:
        """The bytes have landed but the file is not accepted yet. verify, fingerprint and convert all run
        with the row still FETCHING -- that is the state `cancel` still accepts, so none of them may have a
        state of its own -- and without this the row's platter sits full and silent for the seconds they
        take. Stamped onto the last published position so the peer and size stay put; `_try_lossless`
        clears the whole entry afterwards exactly as before."""
        last = self._progress.get(request_id)
        if last is not None:
            self._publish_progress(request_id, {**last, "phase": phase})


    def _publish_progress(self, request_id: int, position: dict | None) -> None:
        """One row's transfer moved (or ended). Republishes the whole list, because assigning to
        `status` is what raises the SSE event -- editing the list in place would reach nobody."""
        if position is None and self._progress.pop(request_id, None) is None:
            return                                   # nothing was published for this row; say nothing
        if position is not None:
            self._progress[request_id] = position
        self.status["fetch_progress"] = list(self._progress.values())
