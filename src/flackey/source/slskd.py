"""slskd REST adapter (spec §7): a thin HTTP client and the first LosslessProvider. Facts about the API that
the spike established are in the tests' docstring and in the spec; nothing here is guessed."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import sys
import time
import unicodedata
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx

from ..lossless import LosslessFile
from .lossless import (
    LosslessError,
    LosslessUnavailable,
    RawSink,
    SearchRejected,
    SlowRule,
    TooSlow,
    TransferProgress,
)

log = logging.getLogger(__name__)
SEARCH_IDLE_MS = 5000       # slskd's own "no new responses for this long" timeout; milliseconds
RESPONSE_LIMIT = 100
SEARCH_POLL_S = 0.5
# A typed search (`SoulseekProvider.search_typed`): how long it may be refused because another search is
# being created, how long a stopped or completed one may take to hand over its answers, and how many polls
# a cancelled one gets to end before its record is deleted.
TYPED_START_S = 5.0
SETTLE_S = 2.0
STOP_POLLS = 12
# Typed searches that may go ahead of a waiting background one before it gets its turn.
MAX_TYPED_IN_A_ROW = 3
# How a typed search is recognised in slskd's database, where a crash or a hurried quit can leave one: its
# id starts with this fixed tag, which no id slskd or another client makes up will, then this run's own part.
TYPED_TAG = "f1ac6e795ea2"
TYPED_RUN = uuid4().hex[:8]
# slskd's transfer states while nothing has been sent yet and the peer has not refused. "Requested" is the
# moment before the peer answers; the two "Queued" states are its answer -- we are in a line, behind however
# many other people the peer is serving (127, 360 and 1866 deep on the goa FLACs this was written for).
QUEUED_STATES = ("Requested", "Queued")


# What one search takes from its peers. A real path is a few hundred characters and a real answer a few
# hundred files at most; these leave room for ten times that, and keep the pick (which reads every name)
# from being handed whatever a peer chooses to send.
MAX_PATH_CHARS = 1024
MAX_FILES_PER_RESPONSE = 500
MAX_SEARCH_FILES = 5000
# C0 and C1 control characters, NUL among them: no shared file is named with one, and a NUL makes the
# derived download path unusable.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# Whether the disk slskd writes to treats two names that differ only in case (and, on APFS, Unicode normal
# form) as one file: the defaults on macOS and Windows.
CASE_INSENSITIVE_DISK = sys.platform in ("darwin", "win32")


def typed_search_id() -> str:
    return str(UUID(TYPED_TAG + TYPED_RUN + uuid4().hex[:12]))


def is_queued(state: str) -> bool:
    return state.startswith(QUEUED_STATES)


@dataclass
class TransferBudget:
    """The four timeouts of one download, and the optional too-slow rule, as a pure function of the clock
    (see `SlskdProvider.download` for why there are four). Fed every poll with what slskd reported; answers
    with the LosslessError that ends the transfer, or None while it may go on. Cancelling the transfer is
    the caller's job."""
    t0: float
    first_byte_s: float
    total_s: float
    queue_wait_s: float
    stall_s: float
    slow: SlowRule | None = None
    active_at: float | None = None       # left the peer's queue
    first_byte_at: float | None = None
    first_done: int = 0                  # bytes slskd reported at that poll: the rate counts from there
    last_done: int = 0
    moved_at: float | None = None        # the last poll that saw a new byte

    def never_appeared(self, now: float) -> LosslessError | None:
        # Never even acknowledged: no queue to be in, so this is the peer, not their popularity.
        if now - self.t0 > self.first_byte_s:
            return LosslessError("transfer never appeared in slskd", "first_byte_timeout")
        return None

    def observe(self, now: float, done: int, state: str) -> None:
        if self.active_at is None and (done > 0 or not is_queued(state)):
            self.active_at = now
        if done > 0 and self.first_byte_at is None:
            self.first_byte_at, self.first_done = now, done
        if done > self.last_done:
            self.last_done, self.moved_at = done, now

    @property
    def first_byte_ms(self) -> int | None:
        return None if self.first_byte_at is None else int((self.first_byte_at - self.t0) * 1000)

    def expired(self, now: float, state: str, done: int, size: int) -> LosslessError | None:
        if self.active_at is None:
            if now - self.t0 > self.queue_wait_s:
                return LosslessError(f"still {state.lower() or 'queued'} after {self.queue_wait_s:.0f} s", "queued")
            return None
        if self.first_byte_at is None and now - self.active_at > self.first_byte_s:
            return LosslessError(f"no bytes within {self.first_byte_s:.0f} s", "first_byte_timeout")
        if self.moved_at is not None and now - self.moved_at > self.stall_s:
            return LosslessError(f"stopped sending after {done} of {size} bytes", "transfer_timeout")
        if (err := self.too_slow(now, done, size)) is not None:
            return err
        if now - self.active_at > self.total_s:
            return LosslessError(f"not finished within {self.total_s:.0f} s", "transfer_timeout")
        return None

    def too_slow(self, now: float, done: int, size: int) -> TooSlow | None:
        """A transfer that is moving, measured against `SlowRule`. A rate of nothing is left to the stall
        bound: a transfer that stopped is `transfer_timeout`, not slow."""
        rule = self.slow
        if rule is None or self.first_byte_at is None or size <= 0:
            return None
        flowing = now - self.first_byte_at
        # `flowing > 0` as well as the grace: a grace of 0 would otherwise divide by it on the first poll
        if flowing <= 0 or flowing < rule.grace_s or done >= size * rule.spare_from:
            return None
        rate = (done - self.first_done) / flowing
        if rate <= 0 or rate >= rule.max_rate_bps:
            return None
        left_s = (size - done) / rate
        if left_s <= rule.finish_s:
            return None
        pct = round(100 * done / size)
        return TooSlow(f"{rate / 1000:.0f} kB/s at {pct} %: {left_s:.0f} s more to finish, past the "
                       f"{rule.finish_s:.0f} s the next copy is worth", pct=pct, speed_bps=rate, left_s=left_s)


class SlskdClient:
    def __init__(self, base_url: str, api_key: str, http: httpx.AsyncClient, *,
                 sleep=asyncio.sleep, clock: Callable[[], float] = time.monotonic):
        self.base = base_url.rstrip("/") + "/api/v0"
        self._headers = {"X-API-Key": api_key}
        self.http, self.sleep, self.clock = http, sleep, clock

    async def _call(self, method: str, path: str, *, timeout: float = 30, **kw) -> httpx.Response:
        try:
            r = await self.http.request(method, self.base + path, headers=self._headers, timeout=timeout, **kw)
        except httpx.HTTPError as e:
            raise LosslessUnavailable(f"slskd unreachable: {type(e).__name__}",
                                      "timeout" if isinstance(e, httpx.TimeoutException) else "unavailable") from e
        if r.status_code >= 500:
            raise LosslessUnavailable(f"slskd http {r.status_code}", "http_5xx")
        return r

    async def application(self) -> dict:
        r = await self._call("GET", "/application", timeout=5)
        if r.status_code >= 400:         # a refused key, say: its body is not the application's state
            raise LosslessUnavailable(f"slskd http {r.status_code}", "http_other")
        return r.json()

    async def start_search(self, text: str, *, deadline: float, sid: str | None = None) -> str:
        """`sid` names the search ourselves, so one abandoned before slskd answered can still be removed."""
        body = {"searchText": text, "searchTimeout": SEARCH_IDLE_MS, "responseLimit": RESPONSE_LIMIT}
        if sid is not None:
            body["id"] = sid
        while True:
            r = await self._call("POST", "/searches", json=body)
            if r.status_code == 429 and self.clock() < deadline:
                await self.sleep(1)      # another search is being created; the wait shares the search budget
                continue
            if r.status_code >= 400:
                raise SearchRejected(r.status_code)
            return r.json()["id"]

    async def search_state(self, sid: str) -> dict:
        return (await self._call("GET", f"/searches/{sid}")).json()

    async def search_responses(self, sid: str) -> list[dict]:
        return (await self._call("GET", f"/searches/{sid}/responses")).json()

    async def stop_search(self, sid: str) -> bool:
        """End a running search; its answers so far are kept. False when slskd knows no such search."""
        return (await self._call("PUT", f"/searches/{sid}")).status_code < 400

    async def searches(self) -> list[dict]:
        """Every search slskd keeps, without its answers."""
        r = await self._call("GET", "/searches")
        if r.status_code >= 400:
            raise LosslessError(f"searches refused: http {r.status_code}", "no_pick")
        return r.json()

    async def delete_search(self, sid: str) -> bool:
        """Whether the search is gone afterwards; one slskd does not know counts."""
        try:
            r = await self._call("DELETE", f"/searches/{sid}")
        except LosslessError:
            log.debug("could not delete search %s", sid)
            return False
        return r.status_code < 400 or r.status_code == 404

    async def enqueue(self, username: str, filename: str, size: int) -> None:
        r = await self._call("POST", f"/transfers/downloads/{quote(username, safe='')}",
                             json=[{"filename": filename, "size": size}])
        if r.status_code >= 400:
            raise LosslessError(f"enqueue rejected: http {r.status_code} {r.text[:120]}", "transfer_failed")

    async def downloads(self, username: str | None = None) -> list[dict]:
        """Every download file object slskd knows, flattened (for one user when given)."""
        r = await self._call("GET", "/transfers/downloads" + (f"/{quote(username, safe='')}" if username else ""))
        users = r.json()
        if isinstance(users, dict):
            users = [users]
        return [f for u in users for d in u.get("directories", []) for f in d.get("files", [])]

    async def uploads(self) -> list[dict]:
        """Every upload file object slskd knows, flattened: what peers are pulling from the shared library.
        Same envelope as /transfers/downloads - a list of users, each with directories, each with files."""
        r = await self._call("GET", "/transfers/uploads")
        users = r.json()
        if isinstance(users, dict):
            users = [users]
        return [{**f, "username": f.get("username") or u.get("username")}
                for u in users for d in u.get("directories", []) for f in d.get("files", [])]

    async def cancel_download(self, username: str, transfer_id: str) -> bool:
        """Whether the transfer is gone afterwards. A 404 counts: there is nothing left to stop. Most callers
        are ending a transfer that has failed anyway and ignore the answer; the too-slow switch must not."""
        try:
            r = await self._call("DELETE", f"/transfers/downloads/{quote(username, safe='')}/{transfer_id}",
                                 params={"remove": "true"})
        except LosslessError:
            log.debug("could not cancel transfer %s of %r", transfer_id, username)
            return False
        return r.status_code < 400 or r.status_code == 404

    async def rescan_shares(self) -> None:
        await self._call("PUT", "/shares")


def parse_response(resp: dict) -> list[LosslessFile]:
    """The peer's files, in its order, up to MAX_FILES_PER_RESPONSE; a path no shared file has (too long, or
    with a control character) is left out."""
    out = []
    for f in resp.get("files", []):
        if len(out) == MAX_FILES_PER_RESPONSE:
            log.debug("kept the first %d files of %r's answer", MAX_FILES_PER_RESPONSE, resp.get("username"))
            break
        name = f["filename"]
        if len(name) > MAX_PATH_CHARS or _CONTROL.search(name):
            continue
        ext = (f.get("extension") or (name.rsplit(".", 1)[-1] if "." in name else "")).lower()
        out.append(LosslessFile(
            provider="soulseek", username=resp["username"], path=name, extension=ext, size=int(f["size"]),
            length_s=f.get("length"), bitrate_kbps=f.get("bitRate"), sample_rate=f.get("sampleRate"),
            bit_depth=f.get("bitDepth"), has_free_slot=bool(resp.get("hasFreeUploadSlot")),
            upload_speed_bps=int(resp.get("uploadSpeed") or 0), queue_length=int(resp.get("queueLength") or 0)))
    return out


def _files_of(responses: list[dict]) -> list[LosslessFile]:
    """Every peer's files, up to MAX_SEARCH_FILES."""
    files: list[LosslessFile] = []
    for r in responses:
        files += parse_response(r)[:MAX_SEARCH_FILES - len(files)]
        if len(files) == MAX_SEARCH_FILES:
            log.debug("kept the first %d files of the search's answers", MAX_SEARCH_FILES)
            break
    return files


# What slskd 0.26.0 replaces with `_` in each path segment when it runs on Windows
# (`FileSafety.InvalidFileNameCharactersOnWindows`). On macOS and Linux it only forbids `/` and NUL, which a
# Soulseek path segment never carries, so there the peer's name is the name on disk.
_SLSKD_WINDOWS_INVALID = str.maketrans({c: "_" for c in '"<>|:*?' + "".join(map(chr, range(1, 32)))})


def local_path_for(downloads: Path, file: LosslessFile, *, windows: bool | None = None) -> Path:
    """Where slskd writes a completed file: <downloads>/<last remote folder segment>/<file name>. The result must
    resolve inside the downloads folder; the peer chose both strings (spec §7, §16.2).

    On Windows slskd rewrites the characters Windows forbids before it saves, so the derived path has to make
    the same substitution or a track called "What?" is never found where slskd left it. `windows` defaults to
    the machine this runs on, which is also the machine slskd runs on."""
    if windows is None:
        windows = sys.platform == "win32"
    folder = file.folder.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    name = file.name
    if windows:
        folder, name = folder.translate(_SLSKD_WINDOWS_INVALID), name.translate(_SLSKD_WINDOWS_INVALID)
    candidate = downloads / folder / name if folder else downloads / name
    try:
        root, resolved = downloads.resolve(), candidate.resolve()
    except (OSError, ValueError) as e:          # an embedded NUL, a name the filesystem refuses
        raise LosslessError(f"peer path cannot be a file here: {file.path!r}", "transfer_failed") from e
    if resolved == root or not resolved.is_relative_to(root):
        raise LosslessError(f"peer path escapes the downloads folder: {file.path!r}", "transfer_failed")
    return resolved


def _lock_key(dest: Path) -> str:
    """The name `_path_lock` keeps `dest` under: on a disk that ignores case and normal form, the same for
    every spelling it takes as this one file (as `same_destination` judges a finished one)."""
    if not CASE_INSENSITIVE_DISK:
        return str(dest)
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", str(dest)).casefold())


def _claim(dest: Path) -> Path:
    """Move a finished download off the derived path, under a name no other download can derive.

    Called with the path's lock still held. Without it the caller would own a file at a path the *next*
    download of the same track is entitled to clear away as stale, and the only thing keeping that safe
    would be the absence of an `await` between here and the move into `tmp_dir` -- an invariant nothing
    states and one added await breaks. A failure to rename is not fatal: the file is there and the caller
    is about to move it anyway; only the path's privacy is lost, which is what this had before.
    """
    claimed = dest.with_name(f"{uuid4().hex[:8]}-{dest.name}")
    try:
        dest.replace(claimed)
    except OSError as e:                       # peer-chosen names: ENAMETOOLONG and friends are input, not bugs
        log.warning("could not claim %r off the derived path: %s", dest.name, e)
        return dest
    return claimed


def _remove_stale_file(dest: Path) -> None:
    """Clear whatever sits at the derived path before enqueueing, so slskd cannot dedup a fresh download onto a
    different (.NET-ticks-suffixed) name because the derived name was already taken. The caller holds that path's
    lock (`SoulseekProvider._path_lock`) for the whole download and takes its finished file off the derived path
    before dropping it (`_claim`), so the file this deletes is never another download's. `dest` is built from peer-chosen strings - treat every failure mode as expected
    input, not a bug."""
    try:
        dest.unlink()
        log.info("removed stale file at derived path: %r", dest.name)
    except FileNotFoundError:
        pass  # nothing there to clean - the common case
    except IsADirectoryError as e:
        raise LosslessError(f"derived path is a directory, not a file: {dest.name!r}", "transfer_failed") from e
    except (OSError, ValueError) as e:
        # OSError covers permissions/ENAMETOOLONG/etc.; ValueError covers a malformed peer-chosen name (e.g. an
        # embedded NUL) reaching the syscall layer - either way, no exception but LosslessError leaves here
        raise LosslessError(f"could not remove stale file at {dest.name!r}: {e}", "transfer_failed") from e


@dataclass
class _PathWaiters:
    """A derived path's lock plus how many downloads hold or want it. See `SoulseekProvider._path_lock`."""
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    n: int = 0


def _settled(state: dict) -> bool:
    """Completed, with its answers saved: slskd writes the state a moment before them, and `endedAt` with
    them (SearchService.StartAsync in slskd 0.26.0)."""
    return "Completed" in state.get("state", "") and bool(state.get("endedAt"))


class SearchLane:
    """One search at a time, in the order asked, except that a search a person typed goes ahead of waiting
    background ones -- up to MAX_TYPED_IN_A_ROW of them while a background one waits, then it has its turn.
    The search that is running is never interrupted for another."""

    def __init__(self) -> None:
        self._busy = False
        self._typed: deque[asyncio.Future] = deque()
        self._background: deque[asyncio.Future] = deque()
        self._typed_in_a_row = 0

    @asynccontextmanager
    async def turn(self, *, typed: bool = False) -> AsyncIterator[None]:
        await self._acquire(self._typed if typed else self._background)
        try:
            yield
        finally:
            self._release()

    async def _acquire(self, queue: deque[asyncio.Future]) -> None:
        if not self._busy:
            self._busy = True
            return
        turn = asyncio.get_running_loop().create_future()
        queue.append(turn)
        try:
            await turn
        except asyncio.CancelledError:
            if turn.done() and not turn.cancelled():
                self._release()             # handed the lane in the same moment it was cancelled: pass it on
            elif turn in queue:
                queue.remove(turn)
            raise

    def _release(self) -> None:
        for queue in (self._typed, self._background):
            while queue and queue[0].done():        # cancelled, and its task has not run yet to say so
                queue.popleft()
        if self._typed and not (self._background and self._typed_in_a_row >= MAX_TYPED_IN_A_ROW):
            self._typed_in_a_row = self._typed_in_a_row + 1 if self._background else 0
            self._typed.popleft().set_result(None)
        elif self._background:
            self._typed_in_a_row = 0
            self._background.popleft().set_result(None)
        else:
            self._typed_in_a_row = 0
            self._busy = False


class SoulseekProvider:
    name = "soulseek"

    def __init__(self, client: SlskdClient, downloads: Path, *, sleep=asyncio.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.client, self.downloads, self.sleep, self.clock = client, downloads, sleep, clock
        # slskd creates one search at a time and answers 429 to a concurrent POST (spike findings). The
        # client retries on 429, but with the whole queue searching at once that turns into every request
        # spending its search budget on retries instead of on the search. One at a time, each with its
        # full budget, is both kinder to the sidecar and faster in the end.
        self._lane = SearchLane()
        # Typed searches being removed from slskd after their turn; held so the tasks are not collected.
        self._discards: set[asyncio.Task] = set()
        # One lock per derived download path. Two peers can offer the same folder and file name, and slskd
        # writes both to the same place; whoever gets there first owns the path from the pre-clean until
        # the file has been moved out. Without this, one download's pre-clean would delete another's
        # in-flight file. Entries are dropped when nothing is waiting, so this cannot grow unboundedly.
        # Keyed by `_lock_key`, so names one disk takes for the same file share a lock.
        self._paths: dict[str, _PathWaiters] = {}
        # (peer, remote path) of every download this run enqueued: `cancel_all` is for the previous run's
        # transfers, and must never take one of this run's -- however late it gets to run. Kept only while
        # that sweep is owed (`begin_run` until the first `cancel_all` that succeeds): afterwards nothing
        # reads it, and a set that is never cleared grows for the life of the process (#178).
        self._enqueued: set[tuple[str, str]] = set()
        self._recording = False

    async def health(self) -> dict:
        try:
            app = await self.client.application()
        except LosslessUnavailable as e:
            # `error` says which way it failed ("slskd unreachable: ReadTimeout"), for the attempt's log line
            return {"status": "unreachable", "username": None, "error": str(e), "reason": e.reason}
        server = app.get("server") or {}
        return {"status": "ok" if server.get("isLoggedIn") else "not_logged_in",
                "username": (app.get("user") or {}).get("username")}

    @asynccontextmanager
    async def _path_lock(self, dest: Path) -> AsyncIterator[None]:
        """Own `dest` for the length of a download. The count is bumped before the first await, so an entry
        is only dropped once nobody holds or wants it -- pruning on `Lock.locked()` alone would discard a
        lock a waiter had already been handed."""
        key = _lock_key(dest)
        entry = self._paths.get(key)
        if entry is None:
            entry = self._paths[key] = _PathWaiters()
        entry.n += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.n -= 1
            if entry.n == 0:
                self._paths.pop(key, None)

    async def search(self, text: str, *, wait_s: float, on_raw: RawSink | None = None) -> list[LosslessFile]:
        async with self._lane.turn():
            return await self._search_held(text, wait_s=wait_s, on_raw=on_raw)

    async def _search_held(self, text: str, *, wait_s: float, on_raw: RawSink | None = None) -> list[LosslessFile]:
        # The budget starts when this search does, not when its caller queued up behind another one: a
        # request that waited its turn still gets the full `wait_s` to find peers.
        deadline = self.clock() + wait_s
        sid = await self.client.start_search(text, deadline=deadline)
        try:
            state = await self.client.search_state(sid)
            while "Completed" not in state.get("state", "") and self.clock() < deadline:
                await self.sleep(SEARCH_POLL_S)
                state = await self.client.search_state(sid)
            if on_raw:
                on_raw("search", state)
            responses = await self.client.search_responses(sid)   # empty file lists until Completed (spike)
            if on_raw:
                on_raw("responses", responses)
        finally:
            await self.client.delete_search(sid)
        return _files_of(responses)

    async def search_typed(self, text: str, *, wait_s: float) -> list[LosslessFile]:
        """A search a person is waiting for: next in the lane, and safe to cancel at any point. Cancelled, it
        gives up the lane at once and is stopped and deleted in slskd behind the caller's back. At `wait_s`
        it is stopped rather than abandoned, because slskd hands over the answers only of an ended search."""
        async with self._lane.turn(typed=True):
            sid, created, ended = typed_search_id(), True, False      # created, unless slskd says otherwise
            try:
                await self.client.start_search(text, deadline=self.clock() + TYPED_START_S, sid=sid)
                if not await self._settle(sid, wait_s):
                    await self.client.stop_search(sid)
                    await self._settle(sid, SETTLE_S)
                responses = await self.client.search_responses(sid)
                ended = True
            except SearchRejected as e:
                created = e.status != 429
                raise
            finally:
                if created:
                    self._start_discard(sid, stop=not ended)
        return _files_of(responses)

    def _start_discard(self, sid: str, *, stop: bool) -> None:
        task = asyncio.create_task(self._discard(sid, stop=stop))
        self._discards.add(task)
        task.add_done_callback(self._discards.discard)

    async def finish_searches(self, timeout_s: float) -> None:
        """For quitting: let the typed searches still being removed go, for at most `timeout_s`. One that
        takes longer is left to the next start (`remove_old_typed_searches`)."""
        if not self._discards:
            return
        _, late = await asyncio.wait(set(self._discards), timeout=timeout_s)
        for task in late:
            task.cancel()
        await asyncio.gather(*late, return_exceptions=True)

    async def remove_old_typed_searches(self) -> int:
        """Remove the typed searches an earlier run left in slskd, never this run's nor anybody else's."""
        ids = [str(s.get("id") or "") for s in await self.client.searches()]
        old = [i for i in ids if (h := i.replace("-", "").lower()).startswith(TYPED_TAG)
               and not h.startswith(TYPED_TAG + TYPED_RUN)]
        for sid in old:
            self._start_discard(sid, stop=True)
        return len(old)

    async def _settle(self, sid: str, wait_s: float) -> bool:
        """Whether the search ended, answers and all, within `wait_s`."""
        deadline, completed = self.clock() + wait_s, False
        while True:
            state = await self.client.search_state(sid)
            if _settled(state):
                return True
            if not completed and "Completed" in state.get("state", ""):
                completed, deadline = True, min(deadline, self.clock() + SETTLE_S)
            if self.clock() >= deadline:
                return completed
            await self.sleep(SEARCH_POLL_S)

    async def _discard(self, sid: str, *, stop: bool) -> None:
        """Remove a typed search from slskd. One that may still run is stopped and seen to end first: slskd
        writes to its record as it ends. One cancelled while it was being created may not exist yet, so
        "no such search" is asked again too. Whatever stopping it says, the delete is tried, twice."""
        failed = 0
        for i in range(STOP_POLLS if stop else 0):
            try:
                if await self.client.stop_search(sid) and _settled(await self.client.search_state(sid)):
                    break
            except Exception as e:      # noqa: BLE001 -- nobody waits for this; the type alone, never any text
                log.debug("could not stop search %s: %s", sid, type(e).__name__)
                failed += 1
                if failed == 2:
                    break
            await self.sleep(min(SEARCH_POLL_S, 0.1 * (i + 1)))      # usually ended by the second look
        for _ in range(2):
            try:
                if await self.client.delete_search(sid):
                    return
            except Exception as e:      # noqa: BLE001 -- as above
                log.debug("could not remove search %s: %s", sid, type(e).__name__)
            await self.sleep(SEARCH_POLL_S)

    async def _find(self, file: LosslessFile) -> dict | None:
        for t in await self.client.downloads(file.username):
            if t.get("filename") == file.path:
                return t
        return None

    async def download(self, file: LosslessFile, *, first_byte_s: float, total_s: float, poll_s: float,
                       queue_wait_s: float | None = None, stall_s: float | None = None,
                       slow: SlowRule | None = None, on_progress: Callable[[TransferProgress], None] | None = None,
                       on_raw: RawSink | None = None) -> Path:
        """Four separate budgets, because a transfer can stop for four unrelated reasons.

        `queue_wait_s` bounds the time spent in the peer's queue: a popular peer with no free slot parks us
        behind everyone else, which says nothing about whether they will send and cannot be told apart from
        a healthy transfer that has simply not started. It ends the attempt as "queued" -- a wait, retryable
        by the caller -- not as a refusal. The other three measure the transfer itself and only start once it
        leaves the queue; counting queue time against them is what made every busy peer look like a peer that
        would not send.

        `first_byte_s` is how long a transfer that has left the queue may send nothing at all, `stall_s` how
        long it may go without a *new* byte once it has started, and `total_s` the absolute ceiling. Length
        is not evidence: a 67 MB FLAC arriving honestly at 100 kB/s takes eleven minutes, so only the bytes
        stopping says the transfer is dead. Give `total_s` room for the file (see `transfer_ceiling_s`); it
        is there for a peer that trickles forever, which no stall bound can catch.

        `slow` is not a fifth timeout but a comparison: an honest 125 kB/s peer is not dead, and with no other
        copy to try it still runs to the ceiling. Given one (only while the caller has a next pick), a
        transfer whose remaining bytes would take too long ends as "too_slow" (`TransferBudget.too_slow`).
        """
        dest = local_path_for(self.downloads, file)     # containment before anything is enqueued
        async with self._path_lock(dest):
            return await self._download_held(file, dest, first_byte_s=first_byte_s, total_s=total_s,
                                             poll_s=poll_s, queue_wait_s=queue_wait_s, stall_s=stall_s,
                                             slow=slow, on_progress=on_progress, on_raw=on_raw)

    async def _download_held(self, file: LosslessFile, dest: Path, *, first_byte_s: float, total_s: float,
                             poll_s: float, queue_wait_s: float | None = None, stall_s: float | None = None,
                             slow: SlowRule | None = None, on_progress: Callable[[TransferProgress], None] | None = None,
                             on_raw: RawSink | None = None) -> Path:
        _remove_stale_file(dest)                        # so a leftover file can't be mistaken for the fresh one
        if self._recording:                              # before the request: slskd may hold it before it answers
            self._enqueued.add((file.username, file.path))
        await self.client.enqueue(file.username, file.path, file.size)
        budget = TransferBudget(self.clock(), first_byte_s=first_byte_s, total_s=total_s,
                                queue_wait_s=first_byte_s if queue_wait_s is None else queue_wait_s,
                                stall_s=first_byte_s if stall_s is None else stall_s, slow=slow)
        last_state, n = None, 0
        # Only for the cancel path: the id slskd gave this transfer, once we have seen it. Stopping a
        # download the owner cancelled means telling the sidecar too -- otherwise the bytes keep arriving
        # from the peer long after the row has gone, and the next run's `cancel_all` is what finally
        # notices. There is nothing to cancel before the transfer exists, which is what None means.
        transfer_id: str | None = None
        # A slow transfer whose cancel slskd answered with an error, and which is kept for it. If slskd did
        # stop it after all -- the next poll finds it Cancelled, or gone -- that was the switch, and it ends
        # as the TooSlow it was, so the caller still has the copy to come back to.
        kept_slow: TooSlow | None = None

        def cancelled_after_all(tr: dict | None) -> bool:
            return kept_slow is not None and (tr is None or "Cancelled" in str(tr.get("state") or ""))

        try:
            while True:
                await self.sleep(poll_s)
                tr = await self._find(file)
                now = self.clock()
                if cancelled_after_all(tr):
                    with contextlib.suppress(OSError, ValueError):
                        dest.unlink(missing_ok=True)
                    raise kept_slow
                if tr is None:
                    if (err := budget.never_appeared(now)) is not None:
                        raise err
                    continue
                transfer_id = tr.get("id")
                done, state = int(tr.get("bytesTransferred") or 0), str(tr.get("state") or "")
                budget.observe(now, done, state)
                if state != last_state:
                    if on_raw:
                        on_raw(f"transfer-{n}", tr)
                    n, last_state = n + 1, state
                if on_progress:
                    on_progress(TransferProgress(state, done, file.size, float(tr.get("averageSpeed") or 0),
                                                 budget.first_byte_ms))
                if done > file.size:
                    await self.client.cancel_download(file.username, tr["id"])
                    raise LosslessError(f"peer sent {done} bytes for a {file.size} byte file", "transfer_failed")
                if state.startswith("Completed"):
                    if "Succeeded" in state and dest.exists():
                        try:
                            actual = dest.stat().st_size
                        except OSError as e:
                            raise LosslessError(f"could not stat completed file at {dest.name!r}: {e}",
                                                "transfer_failed") from e
                        # Compare against slskd's own byte count for the transfer it just wrote, not the size the
                        # peer advertised in the search response: those two describe different things and need not
                        # agree, and only the former measures the file now on disk.
                        expected = done or file.size
                        if actual != expected:
                            raise LosslessError(
                                f"completed file at derived path is {actual} bytes, expected {expected}",
                                "transfer_failed")
                        return _claim(dest)
                    raise LosslessError(f"transfer ended {state}" if "Succeeded" not in state
                                        else "completed but no file at the derived path", "transfer_failed")
                if (err := budget.expired(now, state, done, file.size)) is not None:
                    if isinstance(err, TooSlow):
                        # This transfer is healthy, only slow. Abandoned in name while slskd still runs it,
                        # it would compete for the line with the very pick it was dropped for, and as one of
                        # this run's own transfers `cancel_all` would never sweep it. So the switch happens
                        # only once slskd confirms the cancel; otherwise this one is kept, to the end.
                        if not await self._cancel_twice(file.username, tr["id"]):
                            log.warning("could not cancel the slow transfer of %r from %r; keeping it",
                                        file.name, file.username)
                            budget.slow, kept_slow = None, err
                            continue
                        # Whether slskd also deletes the partial it keeps in its own incomplete folder on a
                        # cancel is not something the spike established, so say where it would be.
                        log.info("gave up a slow transfer of %r from %r (%s); any partial is slskd's, in its "
                                 "incomplete folder", file.name, file.username, err)
                    else:
                        await self.client.cancel_download(file.username, tr["id"])
                    # slskd keeps the partial bytes in its own incomplete folder and `remove` drops the
                    # transfer; this is for a file that landed between the poll and the cancel, which would
                    # otherwise sit at the derived path until the next download of the track cleared it.
                    # The path's lock is still held, so it can be no other download's.
                    with contextlib.suppress(OSError, ValueError):
                        dest.unlink(missing_ok=True)
                    raise err
        except asyncio.CancelledError:
            # The owner stopped this download. Tell slskd so the peer stops sending, and take the partial
            # file with it: nothing else will ever look at it, and leaving it at the derived path would be
            # the stale file the *next* download of the same track has to clean up. Then re-raise -- a
            # cancellation that is swallowed is a task that never actually stops.
            # Enqueued but not seen on a poll yet (a race's loser is often cancelled this early): look it up
            # once, or it would sit in the peer's queue as one of this run's, which no sweep ever takes.
            if transfer_id is None:
                with contextlib.suppress(LosslessError):
                    tr = await self._find(file)
                    transfer_id = tr.get("id") if tr is not None else None
            if transfer_id is not None:
                await self.client.cancel_download(file.username, transfer_id)
            dest.unlink(missing_ok=True)
            raise

    async def _cancel_twice(self, username: str, transfer_id: str) -> bool:
        """One retry: a cancel lost to a single slow answer from the sidecar should not cost the switch."""
        return (await self.client.cancel_download(username, transfer_id)
                or await self.client.cancel_download(username, transfer_id))

    async def uploads(self) -> list[dict]:
        """What peers are pulling from the shared library, newest first (spec-neutral shape the UI renders as
        text). Every string here was chosen by a peer or names a shared file: it is displayed, never acted on."""
        out = []
        for t in await self.client.uploads():
            name = str(t.get("filename") or "")
            parts = name.replace("\\", "/").rstrip("/").rsplit("/", 1)
            size, done = int(t.get("size") or 0), int(t.get("bytesTransferred") or 0)
            out.append({
                "id": t.get("id"), "peer": str(t.get("username") or "?"),
                "file": parts[-1], "folder": parts[0] if len(parts) > 1 else "",
                "size": size, "bytes": done, "pct": round(100 * done / size) if size else 0,
                "state": str(t.get("state") or ""), "speed_bps": float(t.get("averageSpeed") or 0),
                "started_at": t.get("startedAt"), "ended_at": t.get("endedAt"),
            })
        out.sort(key=lambda u: (u["started_at"] or "", u["file"]), reverse=True)
        return out

    def begin_run(self, previous: SoulseekProvider | None = None) -> None:
        """A worker run starts, and owes this sidecar a sweep: from here until `cancel_all` succeeds, every
        download is recorded as this run's own. Called at each worker start, so after an in-process restart
        the crashed run's transfers are leftovers like any other run's rather than still "ours". `previous`
        is the provider this one replaces mid-run (a reconnect): its record is shared rather than copied,
        so what its passes still under way enqueue is protected too."""
        self._enqueued = previous._enqueued if previous is not None else set()
        self._recording = True

    async def cancel_all(self) -> int:
        """Cancel every unfinished transfer slskd kept from before this run. One this run enqueued is left
        alone: the worker sweeps whenever the sidecar first answers, which can be after this run's first
        download went in. Once it has succeeded the sweep is done, and so is the record. So is it once slskd
        refuses it for any reason but being down: the worker gives that sweep up rather than ask again
        (`_cancel_leftovers`), and a record nothing will clear would grow for the life of the process."""
        n = 0
        try:
            for t in await self.client.downloads():
                if (t.get("username"), t.get("filename")) in self._enqueued:
                    continue
                if not str(t.get("state", "")).startswith("Completed"):
                    await self.client.cancel_download(t["username"], t["id"])
                    n += 1
        except LosslessUnavailable:
            raise                       # still owed: asked again once the sidecar answers
        except Exception:
            self._end_sweep()
            raise
        self._end_sweep()
        return n

    def _end_sweep(self) -> None:
        # A fresh set rather than `clear()`: after a reconnect the set may be shared with the provider that
        # replaced this one, whose own sweep is still owed and still needs it.
        self._enqueued = set()
        self._recording = False

    async def rescan_shares(self) -> None:
        await self.client.rescan_shares()
