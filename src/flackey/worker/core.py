"""The worker itself: its state, its lifecycle, the owner's actions on a request, and the guard around
each pass. The stages a pass runs through are the mixins it is built from."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable

import httpx

from ..attempts import prune_raw
from ..config import Settings
from ..deezer import DeezerTrack
from ..export import write_playlists
from ..library import library_reachable, missing_drive_soon, prune_missing_tracks, sweep_tmp
from ..models import RETRYABLE_STATES, SWEEPABLE_STATES, Request, RequestState
from ..notify import Notifier
from ..source import (
    LosslessError,
    LosslessProvider,
    LosslessUnavailable,
    Source,
    SourceUnauthorized,
)
from ..store import Store
from ..tag import fetch_artwork
from ..tag_lookup import TagLookup
from ..telemetry import errors as usage_errors
from . import usage
from .acoustic import AcousticMixin
from .extended import ExtendedMixin
from .filing import FilingMixin
from .held_pick import HeldPickMixin
from .interpret import InterpretMixin
from .lossless_attempt import LosslessMixin
from .picked import PickedMixin
from .pipeline import PipelineMixin
from .policy import (
    BOT_PAUSED_MARK,
    CANCELLABLE,
    LOGIN_REQUIRED,
    LOSSLESS_HEALTH_EVERY_S,
    LOSSLESS_HEALTH_SETTLING_S,
    MAINTENANCE_EVERY_S,
    SIDECAR_PATIENCE_S,
    STAGE_OF_STATE,
)
from .recovery import RecoveryMixin

log = logging.getLogger(__name__)


class Worker(PipelineMixin, RecoveryMixin, FilingMixin, LosslessMixin, AcousticMixin, InterpretMixin,
             ExtendedMixin, PickedMixin, HeldPickMixin):
    def __init__(self, store: Store, source: Source, notifier: Notifier,
                 settings: Settings,
                 artwork_fetch: Callable[[str], Awaitable[bytes | None]] = fetch_artwork,
                 status: dict | None = None,
                 providers: list[LosslessProvider] | None = None,
                 http: httpx.AsyncClient | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 tag_lookup: TagLookup | None = None):
        self.store, self.source, self.notifier, self.settings = store, source, notifier, settings
        self.artwork_fetch = artwork_fetch
        # Told "artist – title" when a track that had been parked waiting for Soulseek is finally filed
        # (idea 1): the app shows a system notification. None (tests, the CLI) tells no one.
        self.on_found: Callable[[str], None] | None = None
        # Deezer + Discogs, for a track's tags at filing (issue #146). None files a track with the
        # candidate's own tags.
        self.tag_lookup = tag_lookup
        # shared with /api/health (Task 14): {"telegram_authorized": bool}; the worker flips it to False
        # when the Telethon session dies. That pauses the Deezer bot and nothing else: Soulseek carries on.
        self.status = status if status is not None else {"telegram_authorized": True}
        self.providers = list(providers or [])
        self.http = http or httpx.AsyncClient(timeout=20)
        self.clock = clock
        self._last_maintenance: float | None = None
        self._last_health: float | None = None
        # request id -> the task running it. This, not the row's state, is what stops a request being
        # started twice: a task that has been created has not run yet, so the next poll would still see
        # QUEUED and start a second one. Entries are removed by a done-callback rather than by `process`
        # itself, so a request `_retry_or_fail` has put back on the queue cannot be re-claimed before its
        # own task has finished unwinding.
        self._tasks: dict[int, asyncio.Task] = {}
        # Where each in-flight transfer has got to, keyed by request id. It used to be a single slot
        # because there was only ever one download; with the whole queue moving at once every row needs
        # its own bar. Published as a list because `Status.__setitem__` is what fires the SSE event --
        # mutating a nested dict in place would change nothing on screen.
        self._progress: dict[int, dict] = {}
        # Verify, fingerprint and convert are ffmpeg and fpcalc: CPU, not waiting. Fourteen at once do not
        # finish the playlist any sooner, they just take the machine down with them. Network stages stay
        # unbounded -- this bounds only the part where more parallelism buys nothing.
        self._cpu = asyncio.Semaphore(os.cpu_count() or 2)
        # The shadow comparison of a noisy title's readings (`interpret`): request id -> its background task,
        # one comparison at a time so a playlist of noisy titles is a queue rather than a burst, and when
        # it last called Deezer's API.
        self._shadow_tasks: dict[int, asyncio.Task] = {}
        self._shadow = asyncio.Semaphore(1)
        self._deezer_last = 0.0
        # `_deezer_turn` is shared by the shadow comparison and filing's ISRC lookup, which run at once; the
        # lock makes their turns follow one another rather than read the same `_deezer_last` together.
        self._deezer_lock = asyncio.Lock()
        # Deezer's record per ISRC (`_isrc_record`): an answer for the run, with no expiry; a failed lookup as
        # None until the `clock` time beside it, so an outage is asked about again later but not per track.
        self._isrc_records: dict[str, tuple[DeezerTrack | None, float | None]] = {}
        # Requests whose current pass went without the bot because Telegram was signed out. Kept per pass
        # rather than read off `status` when the pass ends: Telegram can come back while a track is on
        # Soulseek, and then "the bot is paused" would be true of the pass and false of the moment.
        self._bot_skipped: set[int] = set()
        # How many Telegram misses in a row each request has had (`_retry_after_telegram`). In memory on
        # purpose: a restart reconnects Telegram from scratch, so misses on the old connection say nothing
        # about the new one.
        self._telegram_misses: dict[int, int] = {}
        # What `_bot_ready` said on the last tick, so the tick it changes to yes can re-queue what the
        # paused bot left behind. False to begin with: a sign-in made while the app was closed counts.
        self._bot_was_ready = False
        # The providers whose transfers from the previous run are not cancelled yet, and those whose
        # library rescan is still owed. The app starts slskd beside the worker rather than ahead of it, so
        # at `startup` the sidecar is usually still booting: both wait for it to answer instead of failing.
        self._leftovers: list[LosslessProvider] = []
        self._unscanned: list[LosslessProvider] = []
        self._leftovers_lock = asyncio.Lock()
        self._leftovers_since: float | None = None      # when startup first asked; None once warned
        # When `on_start` ran: until SIDECAR_PATIENCE_S after it, slskd may still be signing in (`_no_route`)
        self._started_at: float | None = None
        # The extended-mix search for a filed track (`ExtendedMixin`): one at a time, while the queue is
        # empty, and not before `_scan_after` once Soulseek was unreachable.
        self._scan: asyncio.Task | None = None
        self._scan_after = 0.0
        self._extending: set[int] = set()   # tracks with a Get extended or Find lossless under way
        # Told the drive's name the first time the library's drive is found unplugged, once per time it goes
        # (`_watch_drive`): the app shows a system notification. None (tests, the CLI) tells no one.
        self.on_drive_missing: Callable[[str], None] | None = None
        # The drive `_watch_drive` last found missing, or None while it was there
        self._drive_missing: str | None = None
        self._filing_waiting = False         # `file_waiting` under way: one at a time
        # Waiting tracks that failed to file for a reason other than the drive (a full disk, a permission):
        # request id -> clock time of the next try. Forgotten when the drive comes back and on restart.
        self._drive_wait_retry_at: dict[int, float] = {}


    def _bot_ready(self) -> bool:
        """Whether a pass may talk to the Deezer bot right now: switched on, and the Telegram account it
        lives in signed in. Asked at each use, because the flag can flip under a pass in flight."""
        return self.settings.source_enabled and bool(self.status.get("telegram_authorized", True))


    async def _drive_refused(self) -> None:
        """Raise the owner-facing reason when the library's drive is unplugged. For the buttons that put a
        new file in place of a filed one (Find lossless, Get extended): with the drive gone there is no
        filed file to replace, and the download would only be thrown away."""
        drive = await missing_drive_soon(self.settings.library_root)
        if drive is not None:
            raise ValueError(f"Your music drive ({drive}) isn't connected. Plug it in and try again.")

    def _drive_changed(self, drive: str | None | type[Ellipsis] = ...) -> None:
        """Publish whether the library's drive is plugged in and how many tracks wait for it, for the
        page's banner. Only when it changed: every assignment to `status` is an event to every page.
        `drive` is what the caller just found; by default the watcher's last look, so this never waits on
        the drive itself."""
        if drive is ...:
            drive = self._drive_missing
        now = {"connected": drive is None, "name": drive, "waiting": self.store.count_waiting_for_drive()}
        if self.status.get("library_drive") != now:
            self.status["library_drive"] = now

    async def _watch_drive(self) -> None:
        """On the loop's tick: notice the library's drive going and coming back. Going, the owner is told
        once; coming back, whatever waited for it is filed. Searching and downloading carry on either way --
        only filing waits."""
        # Off the loop and time-limited: a network share under /Volumes that stopped answering would
        # otherwise freeze the page along with it
        drive = await missing_drive_soon(self.settings.library_root)
        back = drive is None and self._drive_missing is not None
        if drive is not None and drive != self._drive_missing:
            log.warning("the library's drive %s is not connected; checked tracks will wait for it", drive)
            if self.on_drive_missing is not None:
                try:
                    self.on_drive_missing(drive)
                except Exception as e:  # noqa: BLE001 -- a notification is never worth the loop
                    log.debug("drive notification failed: %s", e)
        self._drive_missing = drive
        if back:
            self._drive_wait_retry_at.clear()     # a drive plugged back in is a fresh chance for every one
        if drive is None and self.store.count_waiting_for_drive():
            await self.file_waiting()
        if back:
            log.info("the library's drive is connected again")
            # Playlist files the drive could not take while it was gone are brought up to date, and the
            # share rescanned: one done while it was gone shared nothing from it
            try:
                write_playlists(self.store, self.settings.library_root)
            except OSError as e:
                log.warning("could not rewrite the playlist files: %s", e)
            self._unscanned = list(self.providers)
        self._drive_changed()

    def _set_state(self, req: Request, state: RequestState, **kw) -> None:
        """Every state change goes through here so a remote log shows the full path of a request. `update_request`
        (not the narrower `store.set_state`) so callers can carry whatever extra fields the transition needs
        (chosen_candidate_id, track_id, attempts, retry_after, ...) alongside the new state."""
        title = (req.query_title or req.raw_text or "")[:80]
        log.debug("req#%d %s -> %s %s", req.id, req.state, state, title)
        if state == RequestState.AWAITING_REVIEW:
            # Recorded here rather than at the two call sites that park a request, so a third one cannot
            # forget to. Nothing clears it: the ladder's Choose rung is the fact that this track once
            # waited on a person, which stays true after they have answered.
            kw.setdefault("reviewed", 1)
        if state == RequestState.ERROR:
            # The row still holds the stage this request is failing out of; once `update_request` runs it
            # does not. Derived here rather than passed by each caller so no terminal path can be mute --
            # including ones that do not exist yet, and including `process`'s last-resort `except`, which
            # has no idea where it came from. Read from the *store*: `req` is a snapshot the transitions
            # above it do not refresh, so on the fetch path it still says `queued` while the row says
            # `fetching`. `setdefault`, so a caller that does know better keeps the last word.
            try:
                was = self.store.get_request(req.id).state
            except KeyError:
                was = req.state   # removed mid-flight; the snapshot is all that is left to ask
            kw.setdefault("failed_stage", STAGE_OF_STATE.get(was, "unknown"))
        self.store.update_request(req.id, state=state, **kw)
        usage.on_state(self, req, state)


    def on_start(self) -> None:
        self._started_at = self.clock()
        n = self.store.reset_inflight()
        if n:
            log.info("re-queued %d in-flight requests", n)
        swept = sweep_tmp(self.settings.tmp_dir, time.time())
        if swept:
            log.info("deleted %d leftover downloads from tmp", swept)
        gone = prune_missing_tracks(self.store, self.settings.library_root)
        if gone:
            log.info("forgot %d library rows whose files were removed", len(gone))
        reqs, entries = self.store.forget_orphans()
        if reqs or entries:
            log.info("dropped %d filed requests and %d playlist entries whose tracks were forgotten", reqs, entries)
        if library_reachable(self.settings.library_root):
            # So the New playlist is there from the first launch of a build that has it, and drops what
            # was pruned above. Never on an unplugged drive: that would create the folder on the boot disk.
            self._export_new()
        n = self.store.mark_open_attempts_interrupted()
        if n:
            log.info("marked %d unfinished lossless attempts interrupted", n)


    async def startup(self) -> None:
        """on_start plus the async parts: cancel transfers the sidecar kept running, then the first maintenance."""
        self.on_start()
        for p in self.providers:
            p.begin_run()
        self._leftovers, self._leftovers_since = list(self.providers), self.clock()
        await self._cancel_leftovers()
        await self._maintenance(force=True)
        await self.refresh_lossless_health(force=True)


    async def _cancel_leftovers(self) -> None:
        """Cancel what each provider still had going from the previous run, once it answers. A sidecar that
        is not up yet is not a failure: the app starts slskd alongside the worker, so on every launch it
        was "could not cancel old downloads: slskd unreachable" and the transfers were never cancelled.
        Retried on each tick and before each lossless pass, under a lock. A provider's `cancel_all` leaves
        this run's own transfers alone, so a sweep that lands late takes only the previous run's. Never
        raises: it runs on the loop's tick, where an exception would stop every request."""
        if not self._leftovers:
            return
        async with self._leftovers_lock:
            for p in list(self._leftovers):
                try:
                    n = await p.cancel_all()
                except LosslessUnavailable as e:
                    since = self._leftovers_since
                    if since is not None and self.clock() - since >= SIDECAR_PATIENCE_S:
                        log.warning("%s: still unreachable %d s after startup (%s); its old downloads are "
                                    "cancelled once it answers", p.name, SIDECAR_PATIENCE_S, e)
                        self._leftovers_since = None
                    else:
                        log.debug("%s: old downloads not cancelled yet, %s", p.name, e)
                    continue
                except LosslessError as e:
                    log.warning("%s: could not cancel old downloads: %s", p.name, e)
                except Exception:   # an answer that is not what slskd sends (a non-JSON 4xx, say)
                    log.exception("%s: could not cancel old downloads", p.name)
                else:
                    if n:
                        log.info("cancelled %d %s downloads left from the previous run", n, p.name)
                if p in self._leftovers:    # a reconnect may have swapped it out while it was sweeping
                    self._leftovers.remove(p)


    def replace_providers(self, providers: list[LosslessProvider]) -> None:
        """Swap in providers rebuilt mid-run (the setup wizard's reconnect). A sweep or rescan still owed
        by an old provider passes to the new one of the same name: left on the old object, it would run
        against a sidecar handle that is gone, and the sweep would not know what the new one enqueued
        (#178). A provider new to this run owes a sweep too. One whose sweep is done owes nothing, and is
        not told to record what it enqueues, since no sweep would ever clear it."""
        old = {p.name: p for p in self.providers}
        owed = {p.name for p in self._leftovers}
        unscanned = {p.name for p in self._unscanned}
        self.providers = list(providers)
        self._leftovers = [p for p in self.providers if p.name in owed or p.name not in old]
        for p in self._leftovers:
            p.begin_run(previous=old.get(p.name))
        self._unscanned = [p for p in self.providers if p.name in unscanned]

    async def refresh_lossless_health(self, force: bool = False) -> None:
        """Keep `status["lossless_provider"]` answering "can we reach Soulseek *now*" rather than "could we
        during the last attempt". The sidebar dot reads this: populated only inside `_attempt`, it stayed
        null until the first lossless download of the session -- blank on exactly the cold start where
        someone is looking at it. Self-throttled, so the idle loop can call it every tick."""
        now = self.clock()
        # Slow while it is healthy, quick while it is not: slskd takes ten-odd seconds to reach the
        # Soulseek server after a restart, and a flat 60 s left the sidebar saying "signing in" for most
        # of a minute after it had already signed in (measured 2026-09-09).
        was_ok = (self.status.get("lossless_provider") or {}).get("status") == "ok"
        every = LOSSLESS_HEALTH_EVERY_S if was_ok else LOSSLESS_HEALTH_SETTLING_S
        if not force and self._last_health is not None and now - self._last_health < every:
            return
        self._last_health = now
        for p in self.providers:
            try:
                self.status["lossless_provider"] = {"name": p.name, **await p.health()}
            except Exception:  # a health probe must never take the worker down (spec: no raise out of lossless)
                log.exception("%s: health probe failed", p.name)
                self.status["lossless_provider"] = {"name": p.name, "status": "unreachable", "username": None}


    async def _maintenance(self, force: bool = False) -> None:
        """Daily: prune raw attempt folders and ask providers to rescan the shared library (spec §7, §17.3).
        A rescan the sidecar was not up for is asked for again on the next tick."""
        now = self.clock()
        if force or self._last_maintenance is None or now - self._last_maintenance >= MAINTENANCE_EVERY_S:
            self._last_maintenance = now
            await asyncio.to_thread(prune_raw, self.settings.lossless_raw_dir, self.settings.lossless_keep_raw_days)
            self._unscanned = list(self.providers)
        if self._unscanned and self._drive_missing is not None:
            # A rescan now would find the library gone and share nothing until the next one. Owed instead:
            # `_watch_drive` asks for it again when the drive is back.
            return
        for p in list(self._unscanned):
            # A sidecar still starting owes the rescan rather than failing it; the next tick asks again
            try:
                await p.rescan_shares()
            except LosslessUnavailable as e:
                log.debug("%s: rescan not done yet, %s", p.name, e)
                continue
            except LosslessError as e:
                log.warning("%s: rescan failed: %s", p.name, e)
            except Exception:   # on the loop's tick: never out of here
                log.exception("%s: rescan failed", p.name)
            if p in self._unscanned:    # as in `_cancel_leftovers`: a reconnect may have swapped it out
                self._unscanned.remove(p)


    def _start_due(self) -> None:
        """Put every queued request that is due on its own task. Claiming happens here, synchronously and
        before the first await: `create_task` only schedules, so a request whose row still says QUEUED when
        the next tick comes round would otherwise be started a second time and filed twice."""
        cap = self.settings.max_concurrent_requests
        room = None if cap is None else cap - len(self._tasks)
        if room is not None and room <= 0:
            return
        for req in self.store.due_queued():
            if req.id in self._tasks:
                continue
            task = asyncio.create_task(self.process(req.id), name=f"req{req.id}")
            self._tasks[req.id] = task
            task.add_done_callback(lambda t, rid=req.id: self._tasks.pop(rid, None))
            if room is not None:
                room -= 1
                if room == 0:
                    return


    async def run_forever(self, poll_s: float = 2.0) -> None:
        """Run every queued track at once, each on its own task.

        The queue used to be a line: one request off the head of it, awaited to the end, then the next. On
        a fourteen-track playlist that meant thirteen tracks watching one download at 100 kB/s. Two tracks
        share nothing that makes an order necessary -- the peer sending one has its own upload slot, and
        the two stages that *are* shared (the single Deezer bot conversation, slskd's single-search
        endpoint) hold their own locks inside the components that own them. So the loop's job is no longer
        to take turns; it is to keep starting whatever is due and to wait for the lot at the end.

        It used to stop whenever the bot was on and Telegram signed out, which took Soulseek down with
        it: Telegram was required in all but name. Now nothing ends the loop but cancellation -- a signed-out
        Telegram pauses the bot (`_bot_ready`), and the tracks go on without it."""
        await self.startup()
        try:
            while True:
                await self._requeue_for_the_bot()
                await self._watch_drive()
                await self._cancel_leftovers()
                await self._maintenance()
                self._start_due()
                self._start_extended_scan()
                await self.refresh_lossless_health()
                await asyncio.sleep(poll_s)
        finally:
            # Ctrl-C cancels this coroutine; the tracks it started are separate tasks and would otherwise
            # outlive it, still writing to the store the app is closing. Each one puts itself back on the
            # queue as it unwinds (see `process`), so the next run picks up where this one stopped.
            await self._stop_all()


    async def _requeue_for_the_bot(self) -> None:
        """On the tick the bot becomes reachable, give back what failed for want of it. A track Soulseek
        did not have, filed nowhere because the bot was paused, is exactly the one the MP3 fallback
        exists for; making the owner find it on the Failed tab and press Try again would be a chore the
        app can do itself. `BOT_PAUSED_MARK` in the row is how those are told apart from every other failure:
        each row gets what Try again gives a failure (`_fresh_pass`), whether it failed or is still waiting
        on its backoff -- a row six hours into the Soulseek wait has spent its retry budget on a source it
        could not use, and the bot's first timeout would otherwise end it.

        Each state is matched on its own field. A failure's `flag_reason` is whatever its last backoff
        said and nothing clears it on the way into `error`, so a disk-full error after a paused-bot backoff
        would still carry the words; only `error_message` says why a failure failed."""
        ready = self._bot_ready()
        came_back, self._bot_was_ready = ready and not self._bot_was_ready, ready
        if not came_back:
            return
        n = 0
        for req in self.store.list_requests(SWEEPABLE_STATES | {RequestState.QUEUED}, limit=100_000):
            why = req.flag_reason if req.state == RequestState.QUEUED else req.error_message
            if BOT_PAUSED_MARK not in (why or ""):          # "signed out" and "isn't set up" alike
                continue
            self._fresh_pass(req)
            n += 1
        if n:
            log.info("Telegram is back: re-queued %d requests the paused Deezer bot left without a file", n)


    async def _stop_all(self) -> None:
        tasks = list(self._tasks.values()) + list(self._shadow_tasks.values())
        if self._scan is not None and not self._scan.done():
            tasks.append(self._scan)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


    async def choose(self, request_id: int, candidate_id: int) -> Request:
        req = self.store.get_request(request_id)
        cand = self.store.get_candidate(candidate_id)
        if cand.request_id != request_id:
            raise ValueError(f"candidate {candidate_id} does not belong to request {request_id}")
        if req.state != RequestState.AWAITING_REVIEW:
            raise ValueError(f"request {request_id} is {req.state.value}, not awaiting review")
        usage.review_answered(self.store, req, "picked", candidate_id)
        self._set_state(req, RequestState.QUEUED, chosen_candidate_id=candidate_id, flag_reason=None,
                        confidence=cand.score, retry_after=None)
        return self.store.get_request(request_id)


    async def cancel(self, request_id: int) -> Request:
        """Stop a request, including one that is downloading right now.

        Nothing between the state check and `task.cancel()` awaits, so this runs to completion before the
        worker task can take another step: the row cannot slip from FETCHING into VERIFYING underneath the
        check, and the CANCELLED written here cannot be overwritten by a state the task was about to set.
        The task then unwinds from wherever it was suspended -- `SoulseekProvider.download` tells the
        sidecar to stop the transfer and deletes the partial file on its way out."""
        req = self.store.get_request(request_id)
        if req.state not in CANCELLABLE:
            raise ValueError(f"request {request_id} is {req.state.value}; a track can be stopped while it "
                             f"is queued, waiting for a choice, downloading or failed -- not while its "
                             f"file is being checked or filed")
        if req.state == RequestState.AWAITING_REVIEW:
            usage.review_answered(self.store, req, "cancelled")
        self._set_state(req, RequestState.CANCELLED)
        self._telegram_misses.pop(request_id, None)
        task = self._tasks.get(request_id)
        if task is not None:
            task.cancel()
        self.forget_comparison(request_id)
        return self.store.get_request(request_id)


    async def cancel_and_settle(self, request_id: int, timeout: float = 10.0) -> Request:
        """`cancel`, then wait for the task to finish unwinding. For a caller about to delete the row: the
        unwind still writes on its way out (it clears `fetch_source`, and the Soulseek attempt deletes its
        partial file), and deleting under it would race those writes. Bounded, because a sidecar that never
        answers must not hold the route open; past the timeout the writes land on a row that is gone, which
        is a no-op UPDATE rather than an orphan."""
        task = self._tasks.get(request_id)
        req = await self.cancel(request_id)
        if task is not None:
            await asyncio.wait({task}, timeout=timeout)
        return req


    async def retry(self, request_id: int) -> Request:
        """"Try now" on a backoff, "Try again" on a failure.

        Only the three states in `RETRYABLE_STATES` come back. ERROR and NOT_FOUND are the pipeline running
        out of road, and another pass really can end differently. CANCELLED is the owner's own decision, and
        it comes back for exactly that reason (issue #92): pressing Try again on a track you stopped is you
        changing your mind, not the app overturning a verdict. It is kept out of "Retry all" instead -- see
        `SWEEPABLE_STATES` -- so an afternoon of deliberate stops cannot be undone by one press.

        REJECTED is the one failure that stays out. A file was checked and failed, so another pass would
        only fetch the same copy to fail it again: the way back is `accept_rejection`, which files the kept
        copy once the owner has listened and decided it is fine after all, or submitting the link again for
        a fresh search.
        """
        req = self.store.get_request(request_id)
        usage.owner_retry(request_id)
        if req.state == RequestState.QUEUED and req.retry_after is not None:
            self.store.update_request(request_id, retry_after=None)
        elif req.state in RETRYABLE_STATES:
            # `lossless_retry`: "Try again" on a failure is the owner asking for another look at the
            # providers, which is exactly what `_no_route`'s advice tells them the button does. A
            # not-found row can also become actionable after its source is enabled or a catalog changes.
            # Without this flag a request whose last pass did not find a candidate could never reach
            # Soulseek again.
            # Granted whatever the last outcome was, including `verify_failed`: the pick loop starts again
            # at the first survivor, so a press can re-download a file already proven wrong. That is the
            # price of the button meaning what it says -- peers come and go, so the same search an hour
            # later is not the same file list, and the alternative is a dead end the owner cannot leave.
            self._fresh_pass(req)
        else:
            raise ValueError(f"request {request_id} is {req.state.value}; nothing to retry")
        return self.store.get_request(request_id)


    async def try_now(self, request_id: int) -> Request:
        """The waiting row's Try now: skip the rest of the backoff and nothing else. Narrower than `retry` on
        purpose. The button is drawn from a page that can be a few seconds old, and by the time it is pressed
        the wait may have ended and the row failed; `retry` would then start a fresh pass with the whole
        budget, which is Try again's job, not this button's. So only a queued row that is still waiting is
        touched; anything else is refused and left as it is."""
        req = self.store.get_request(request_id)
        if req.state != RequestState.QUEUED or req.retry_after is None:
            raise ValueError(f"request {request_id} is {req.state.value} and not waiting; nothing to skip")
        usage.owner_retry(request_id)
        self.store.update_request(request_id, retry_after=None)
        return self.store.get_request(request_id)


    def _fresh_pass(self, req: Request) -> None:
        """Back on the queue, due now, with the whole retry budget and one more look at the providers --
        the hour of Telegram waits included, or a Try again after a Telegram give-up would skip straight to
        the quick ladder and fail again inside three minutes."""
        self._telegram_misses.pop(req.id, None)
        self._set_state(req, RequestState.QUEUED, attempts=0, retry_after=None,
                        error_message=None, flag_reason=None, failed_stage=None, lossless_retry=1,
                        bot_outcome=None, bot_asked_at=None)


    async def process(self, request_id: int) -> Request | None:
        try:
            await self._process(request_id)
        except asyncio.CancelledError:
            self._on_cancelled(request_id)
            raise    # never swallowed: a cancellation that does not propagate is a task that never stops
        except SourceUnauthorized as e:
            # Not the request's fault: keep it queued, attempts untouched, and pause the bot. The next tick
            # starts the request again, and that pass goes on without the bot rather than waiting for it.
            self._set_state(self.store.get_request(request_id), RequestState.QUEUED, flag_reason=LOGIN_REQUIRED)
            if self.status.get("telegram_authorized", True):
                self.status["telegram_authorized"] = False
                log.error("%s: %s", LOGIN_REQUIRED, e)
                await self.notifier.send(f"{LOGIN_REQUIRED}: {e}\nSign in again from the app. Until then "
                                         f"the Deezer bot is paused; Soulseek downloads carry on.")
        except Exception as e:
            log.exception("req#%d failed", request_id)
            usage.error_class(request_id, e)
            usage.failure_reason(request_id, usage.reason_of(e))
            usage_errors.report("request", e)
            self._set_state(self.store.get_request(request_id), RequestState.ERROR, error_message=str(e)[:500])
            await self.notifier.send(f"Error on request {request_id}: {str(e)[:200]}")
        try:
            return self.store.get_request(request_id)
        except KeyError:
            # a terminal state (done/rejected/not_found/error) makes DELETE /api/requests/{id} legal at once;
            # a Remove click can land while we're still awaiting the notifier.send() that follows the commit.
            # The row is already gone and handled - nothing left for us to return.
            log.debug("req#%d removed while finishing", request_id)
            return None


    def _on_cancelled(self, request_id: int) -> None:
        """Two things cancel a task: the owner pressing Stop, and the app closing. `cancel()` has already
        written CANCELLED in the first case, so a row still in an in-flight state here is the second one --
        and it goes back on the queue rather than staying in a state nothing will move it out of."""
        self._progress.pop(request_id, None)
        try:
            req = self.store.get_request(request_id)
        except KeyError:
            return
        if req.state == RequestState.CANCELLED:
            log.info("req#%d stopped", request_id)
            return
        log.info("req#%d interrupted; back on the queue", request_id)
        self._set_state(req, RequestState.QUEUED, flag_reason=None)
