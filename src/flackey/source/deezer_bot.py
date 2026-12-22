from __future__ import annotations

import asyncio
import functools
import re
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from telethon import TelegramClient, events
from telethon.errors import FloodError, RPCError, UnauthorizedError
from telethon.tl.custom import Message

from .. import telemetry
from ..deezer import DeezerApi, DeezerError
from ..models import BOT_NO_RESULTS_MARK, BotOutcome, Candidate, Query
from ..telegram import probe_authorized
from ..telemetry import buckets
from .base import SourceError, SourceNotFound, SourceTimeout, SourceUnauthorized

_TRACK_RE = re.compile(r"^dz_track:(\d+):send$")
_LABEL_RE = re.compile(r"^\d+\.\s*(.*)$")
MAX_CANDIDATES = 7
MENU_CACHE = 200          # menu messages kept for fetch(); oldest evicted first
NO_RESULT_GRACE_S = 5.0   # a text reply with no keyboard, then silence this long, means "nothing found"
EXT_BY_MIME = {"audio/mpeg": "mp3", "audio/flac": "flac", "audio/x-flac": "flac", "audio/wav": "wav"}
# The only extensions a file name may lend the download when the MIME type names none. The name is the
# sender's text: taking whatever followed its last dot let `x./../../evil` name a path outside the
# request's folder. Every one of these is in web/library.py's AUDIO_TYPES.
EXT_FROM_NAME = {"mp3", "flac", "wav", "aiff", "aif", "m4a"}
# A ten-minute 24-bit/96 kHz FLAC is ~200 MB; nothing the bot sends for one track comes near this. The
# size is declared before any byte moves, so a bigger document is refused rather than downloaded.
MAX_DOCUMENT_BYTES = 1024 * 1024 * 1024

MAX_REPLY_CHARS = 500     # of the bot's words kept for the log
# Phrases, not single words: the bot's text can carry a track's title, and "No Limit" is a song. Nobody has
# captured these replies yet, so the code is a label for diagnosis and never decides a retry.
_RATE_LIMITED = re.compile(r"\b(?:daily|hourly|weekly|monthly|download|request|rate|free)s?\s+(?:limit|quota)|"
                           r"\b(?:limit|quota)\b[^.!\n]{0,20}\b(?:reached|exceeded|used up)\b|"
                           r"\b(?:reached|exceeded|over)\s+(?:your|the)\b[^.!\n]{0,20}\b(?:limit|quota)\b|"
                           r"\btoo many (?:requests|downloads|messages)\b|\bflood (?:wait|control)\b|"
                           r"\btry again (?:later|tomorrow|in \d)|\b(?:please )?wait \d+ ?(?:s|m|h)", re.IGNORECASE)
_NOT_FOUND = re.compile(r"\b(?:track|song|file|nothing|result|results|music)\s+(?:was |were )?(?:not )?found\b|"
                        r"\bno (?:results|matches|tracks)\b|\b(?:could ?n[o']t|cannot|can't|could not) find\b|"
                        r"\b(?:not|no longer) available\b|\bunavailable\b", re.IGNORECASE)


@dataclass
class ButtonInfo:
    text: str
    data: str
    row: int = 0
    col: int = 0


@dataclass
class ResultMenu:
    candidates: list[Candidate] = field(default_factory=list)
    deezer_enabled: bool = False
    deezer_toggle: ButtonInfo | None = None


def parse_result_menu(buttons: list[list[ButtonInfo]]) -> ResultMenu:
    menu = ResultMenu()
    rank = 0
    for ri, row in enumerate(buttons):
        for ci, b in enumerate(row):
            m = _TRACK_RE.match(b.data or "")
            if m:
                rank += 1
                label = _LABEL_RE.sub(r"\1", b.text).strip()
                artist, sep, title = label.partition(" - ")
                if not sep:
                    artist, title = "", label
                menu.candidates.append(Candidate(source="deezer_bot", source_ref=b.data, artist=artist.strip(),
                                                 title=title.strip(), deezer_id=int(m.group(1)), rank=rank))
            elif b.text.startswith("Deezer"):
                menu.deezer_toggle = ButtonInfo(b.text, b.data, ri, ci)
                menu.deezer_enabled = "✅" in b.text
    return menu


def document_ext(msg: Message) -> str:
    """The extension to save the bot's document under: from its MIME type, else from its file name when
    that names a known audio type, else `bin` (which verify then refuses, as it always has)."""
    ext = EXT_BY_MIME.get(msg.document.mime_type or "")
    if ext is None and msg.file and msg.file.name and "." in msg.file.name:
        named = msg.file.name.rsplit(".", 1)[1].lower()
        ext = named if named in EXT_FROM_NAME else None
    return ext or "bin"


class _Ask:
    """One `search` or `fetch`, for usage stats: when we last spoke to the bot (not when we began to wait for
    our turn), and how far it got."""

    def __init__(self) -> None:
        self.at: float | None = None
        self.answered = self.sent_file = False

    def sent(self) -> None:
        self.at = time.monotonic()

    def report(self, stage: str, result: str) -> None:
        telemetry.emit("telegram_delivery", stage=stage, result=result,
                       wait=None if self.at is None else buckets.dur(time.monotonic() - self.at))

    def why(self, e: Exception) -> str:
        """The schema's code for how it ended, never the bot's words. What the bot's words seem to say stays in
        the local log: the stats only say that it answered in words."""
        code = e.code if isinstance(e, SourceError) else BotOutcome.OTHER
        if isinstance(e, SourceError) and e.reply and code in _READ_FROM_WORDS:
            return BotOutcome.TEXT_ONLY
        if code is BotOutcome.DOWNLOAD_FAILED and not self.sent_file:       # a timeout before any file came
            code = BotOutcome.NO_REPLY
        if code is BotOutcome.OTHER and self.sent_file:
            return BotOutcome.DOWNLOAD_FAILED
        if code is BotOutcome.NO_REPLY and self.answered:
            return BotOutcome.OTHER             # it sent a menu, then went quiet
        return code


_READ_FROM_WORDS = (BotOutcome.RATE_LIMITED, BotOutcome.NOT_FOUND, BotOutcome.OTHER)
_ask: ContextVar[_Ask] = ContextVar("telegram_ask")      # per task: fetches overlap once the bot has answered


def _reports(stage: str):
    """Send one `telegram_delivery` when the call ends. A cancelled call says nothing, a search that found
    tracks says nothing, and a search `fetch` runs for itself is part of that fetch."""
    def wrap(call):
        @functools.wraps(call)
        async def run(*args, **kwargs):
            ask = _Ask()
            token = _ask.set(ask)
            try:
                out = await call(*args, **kwargs)
            except Exception as e:
                ask.report(stage, ask.why(e))
                raise
            finally:
                _ask.reset(token)
            if stage == "file":
                ask.report(stage, "delivered")
            return out
        return run
    return wrap


def classify_replies(replies: list[str]) -> BotOutcome:
    """What the bot's messages amount to, when none of them was the file."""
    if not replies:
        return BotOutcome.NO_REPLY
    text = "\n".join(replies)
    if not text.strip():
        return BotOutcome.OTHER             # a picture or a sticker: an answer, but not in words
    if _RATE_LIMITED.search(text):
        return BotOutcome.RATE_LIMITED
    return BotOutcome.NOT_FOUND if _NOT_FOUND.search(text) else BotOutcome.TEXT_ONLY


def _reply_text(replies: list[str]) -> str:
    """The last of the bot's words (the newest say why it stopped), on one line."""
    return " | ".join(" ".join(r.split()) for r in replies if r.strip())[-MAX_REPLY_CHARS:]


def _refused(e: RPCError, waited_for: str) -> SourceError:
    """Telegram answered the call with an error. Being told to slow down is worth waiting out; anything
    else (a menu that is gone, a bot that is blocked) is not about time."""
    if isinstance(e, FloodError):
        return SourceTimeout(waited_for, code=BotOutcome.RATE_LIMITED)
    return SourceError(f"Telegram refused the request ({e.__class__.__name__})")


def _buttons(msg: Message) -> list[list[ButtonInfo]]:
    rows = []
    for ri, row in enumerate(msg.buttons or []):
        rows.append([ButtonInfo(b.text or "", (b.data or b"").decode(errors="replace"), ri, ci)
                     for ci, b in enumerate(row)])
    return rows


class DeezerBotSource:
    name = "deezer_bot"

    def __init__(self, client: TelegramClient, bot_username: str, deezer: DeezerApi,
                 search_timeout: float = 30, fetch_timeout: float = 90,
                 get_client: Callable[[], TelegramClient] | None = None):
        self._client = client
        self.get_client = get_client
        self.bot_username = bot_username
        self.deezer = deezer
        self.search_timeout = search_timeout
        self.fetch_timeout = fetch_timeout
        self._menus: dict[str, Message] = {}
        # The one part of the pipeline that genuinely cannot run for two tracks at once. There is a single
        # DM with the bot; Telethon refuses a second exclusive `conversation()` on the same chat, and even
        # if it did not, the bot's replies carry no request id, so two searches in flight would read each
        # other's menus. Everything after this -- Soulseek, verify, convert, file -- is per-track and runs
        # concurrently; this is the queue's only serial stretch.
        self._bot = asyncio.Lock()

    @property
    def client(self) -> TelegramClient:
        # Sign-out rebuilds the shared Telethon client (telegram.TelegramLogin.log_out); this source must
        # see the new one on the next call rather than keep a reference to the one that was just killed.
        return self.get_client() if self.get_client is not None else self._client

    async def _lost_connection(self, e: ConnectionError) -> SourceError:
        """What a `ConnectionError` from a call to Telegram really means.

        Telethon's update loop catches the revoke itself -- `AuthKeyUnregisteredError` on its next
        difference -- and disconnects the client before anything here ever sees the error, so from this
        side a revoked session is a plain builtin `ConnectionError("Cannot send requests while
        disconnected")`. So is a wifi drop, a socket reset and a Telegram that cannot be reached, which
        is why this cannot simply be mapped to SourceUnauthorized: that would pause the bot and put
        a "sign in again" banner over the app every time the network hiccupped (issue #91). Only
        Telegram can tell the two apart, so ask it, and treat "cannot tell" the way a blip is treated.

        Returns the exception to raise rather than raising it, so the call sites keep the original
        `ConnectionError` as the cause."""
        if await probe_authorized(self.client) is False:
            return SourceUnauthorized(f"Telegram session rejected ({e})")
        return SourceTimeout(f"lost the connection to Telegram ({e})", code=BotOutcome.CONNECTION_LOST)

    async def _enrich(self, c: Candidate) -> Candidate:
        try:
            t = await self.deezer.track(c.deezer_id)
        except (DeezerError, ValueError):  # ValueError: a non-JSON 200 (e.g. JSONDecodeError); enrichment is optional
            return c  # has_preview stays None: a lookup that failed knows nothing, which is not "no sample"
        c.isrc, c.duration_s = t.isrc, t.duration_s
        # Free: this response was already fetched for the metadata above, and the page needs the answer at
        # render time to decide whether to offer a play control at all. The URL itself is not kept -- it is
        # signed and expires -- only whether one exists; `/api/candidates/{cid}/preview` resolves it afresh.
        c.has_preview = bool(t.preview_url)
        # Free for the same reason: what dates the recording when Beatport only sells a later release of it.
        c.release_date = t.release_date
        c.album = t.album                 # what says "remaster" when the title does not (issue #172)
        c.cover_url = t.cover_url         # the row's cover while the request is still in progress
        if t.artist:
            c.artist = t.artist
        if t.title:
            c.title = t.title
        c.mix_name = t.title_version
        return c

    @_reports("search")
    async def search(self, query: Query) -> list[Candidate]:
        async with self._bot:
            return await self._search_held(query)

    async def _search_held(self, query: Query) -> list[Candidate]:
        """The body of `search`, for callers that are already holding `_bot`. `asyncio.Lock` is not
        reentrant, so `fetch`'s menu-lost path has to reach the search this way or block on itself."""
        try:
            async with self.client.conversation(self.bot_username, timeout=self.search_timeout) as conv:
                ask = _ask.get()
                ask.sent()
                await conv.send_message(query.search_text())
                msg: Message = await conv.get_response()
                ask.answered = True
                while not msg.buttons:
                    # The bot's "nothing found" reply has not been captured yet (protocol doc §3). A keyboard-less
                    # text followed by silence is treated as not-found instead of waiting for the full timeout.
                    try:
                        msg = await asyncio.wait_for(conv.get_response(), timeout=NO_RESULT_GRACE_S)
                    except TimeoutError:
                        # On one line and without double quotes, so `Redactor` can tell where it ends
                        said = " ".join((msg.text or "").replace('"', "'").replace("\\", "/").split())
                        raise SourceNotFound(f"{BOT_NO_RESULTS_MARK}{said[:80]}", reply=said[:MAX_REPLY_CHARS],
                                             code=classify_replies([said])) from None
                menu = parse_result_menu(_buttons(msg))
                if not menu.deezer_enabled and menu.deezer_toggle is not None:
                    # Register the edit listener *before* clicking (the edit can arrive first), then click by
                    # position, never by data: "Tracks ✅" one row up carries the same "page:1".
                    edited = conv.wait_event(events.MessageEdited(chats=await conv.get_input_chat()))
                    await msg.click(menu.deezer_toggle.row, menu.deezer_toggle.col)
                    msg = (await edited).message
                    menu = parse_result_menu(_buttons(msg))
        except UnauthorizedError as e:
            # The race the revoke path leaves behind: the call itself can still be the one Telegram
            # refuses, before the update loop has torn the socket down.
            raise SourceUnauthorized(f"Telegram session rejected ({e.__class__.__name__})") from e
        except ConnectionError as e:
            raise await self._lost_connection(e) from e
        except TimeoutError as e:
            raise SourceTimeout("source bot did not answer the search", code=BotOutcome.NO_REPLY) from e
        except RPCError as e:
            raise _refused(e, "source bot did not answer the search") from e
        if not menu.candidates:
            raise SourceNotFound("no Deezer results", code=BotOutcome.NOT_FOUND)
        cands = menu.candidates[:MAX_CANDIDATES]
        for c in cands:
            self._menus[c.source_ref] = msg
        while len(self._menus) > MENU_CACHE:
            self._menus.pop(next(iter(self._menus)))
        return [await self._enrich(c) for c in cands]

    async def _ask_for_file(self, cand: Candidate) -> Message:
        """Click the candidate's button and wait for the bot to answer with the audio document. The caller
        holds `_bot`: this is the half of `fetch` that talks to the shared conversation."""
        menu_msg = self._menus.get(cand.source_ref)
        if menu_msg is None:
            # menu lost (restart): re-run the search to get a fresh menu. `_search_held`, not `search` --
            # we are already inside the lock and `asyncio.Lock` would deadlock rather than recurse.
            await self._search_held(Query(raw=f"{cand.artist} {cand.title}"))
            menu_msg = self._menus.get(cand.source_ref)
            if menu_msg is None:
                raise SourceNotFound("candidate no longer offered by the source bot", code=BotOutcome.NOT_FOUND)
        async with self.client.conversation(self.bot_username, timeout=self.fetch_timeout) as conv:
            replies: list[str] = []
            ask = _ask.get()
            ask.sent()
            ask.answered = False                           # a new question, whatever the search before it got
            answer = await menu_msg.click(data=cand.source_ref.encode())  # track buttons have unique data
            popup = getattr(answer, "message", None)       # a bot can answer a button with a popup alone
            if isinstance(popup, str) and popup.strip():
                replies.append(popup)
            while True:
                # This conversation sent nothing itself, so anchor on the menu message: a bare
                # get_response() raises "No message was sent previously". Repeated calls with the same
                # anchor advance through the bot's replies (progress text, then the audio document).
                # Text is never the end of it, whatever it says: progress messages come before the file.
                try:
                    msg: Message = await conv.get_response(menu_msg)
                except TimeoutError as e:
                    raise SourceTimeout("source bot did not send the file", code=classify_replies(replies),
                                        reply=_reply_text(replies)) from e
                if msg.document is not None:
                    ask.sent_file = True
                    return msg
                replies.append(getattr(msg, "text", None) or "")

    @_reports("file")
    async def fetch(self, cand: Candidate, dest_dir: Path) -> Path:
        dest_dir.mkdir(parents=True, exist_ok=True)
        try:
            async with self._bot:
                msg = await self._ask_for_file(cand)
            # The download is outside the lock as well as outside the conversation: the document is ours
            # already and pulling its bytes says nothing to the bot. Holding `_bot` across it would put
            # every track's file behind every other track's for no reason at all.
            size = getattr(msg.document, "size", None)
            if size is not None and size > MAX_DOCUMENT_BYTES:
                raise SourceError(f"the bot's file is too large for one track ({size} bytes)", code=BotOutcome.TOO_LARGE)
            dest = dest_dir / f"{cand.deezer_id}.{document_ext(msg)}"
            # Outside the conversation (the file transfer is not a conversation message), so it needs
            # its own timeout and must stay under the same except clauses: a session expiring mid-download
            # must pause the bot (SourceUnauthorized), not surface as a generic error.
            await asyncio.wait_for(self.client.download_media(msg, file=str(dest)), timeout=self.fetch_timeout)
        except UnauthorizedError as e:
            raise SourceUnauthorized(f"Telegram session rejected ({e.__class__.__name__})") from e
        except ConnectionError as e:
            # Covers the click inside `_ask_for_file` as well as the download: both run in this try.
            # `ConnectionError` and not `OSError`, even though one is the other's subclass -- the
            # download writes to disk, and a full disk is an OSError that has nothing to do with the
            # session.
            raise await self._lost_connection(e) from e
        except TimeoutError as e:
            # The bot did send it (its silence is caught in `_ask_for_file`); the download stalled
            raise SourceTimeout("source bot did not send the file", code=BotOutcome.DOWNLOAD_FAILED) from e
        except RPCError as e:
            self._menus.pop(cand.source_ref, None)      # the button may be what it refused: next time, a new menu
            raise _refused(e, "source bot did not send the file") from e
        return dest
