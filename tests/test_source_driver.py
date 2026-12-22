"""Covers DeezerBotSource.fetch's error mapping: findings that download_media used to sit outside
both the timeout and the UnauthorizedError -> SourceUnauthorized mapping (see final-fix-report)."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.errors import FloodWaitError, MessageIdInvalidError, UnauthorizedError

from flackey.config import Settings
from flackey.deezer import DeezerError, DeezerTrack
from flackey.models import Candidate, Query, RequestKind, RequestState
from flackey.notify import MemoryNotifier
from flackey.source.base import SourceError, SourceNotFound, SourceTimeout, SourceUnauthorized
from flackey.source.deezer_bot import MAX_DOCUMENT_BYTES, DeezerBotSource
from flackey.store import Store
from flackey.worker import LOGIN_REQUIRED, Worker

A_USER = object()      # what Telethon's get_me() answers while the session is alive


class FakeDocument:
    mime_type = "audio/mpeg"


class FakeResponseMessage:
    """What conv.get_response(menu_msg) returns: the bot's reply carrying the audio document."""
    document = FakeDocument()
    file = None


class FakeMenuMessage:
    """The cached menu message fetch() clicks on."""
    async def click(self, *args, **kwargs):
        pass


class FakeConversation:
    def __init__(self, response, error=None):
        self._response, self._error = response, error

    async def send_message(self, text):
        if self._error is not None:
            raise self._error

    async def get_response(self, anchor=None):
        if self._error is not None:
            raise self._error
        return self._response


class FakeConversationCtx:
    def __init__(self, conv):
        self._conv = conv

    async def __aenter__(self):
        return self._conv

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeClient:
    """Only the attributes DeezerBotSource touches: conversation() and download_media(), plus the three
    calls `probe_authorized` makes when a ConnectionError has to be classified. `me` is what Telethon's
    get_me() answers -- a user while the session is alive, None once Telegram has revoked it."""
    def __init__(self, response_message, download, conversation_error=None, me=A_USER,
                 connect_error=None):
        self._response_message = response_message
        self._download = download
        self._conversation_error = conversation_error
        self.me, self.connect_error = me, connect_error
        self.connected = True

    def conversation(self, username, timeout=None):
        return FakeConversationCtx(FakeConversation(self._response_message, self._conversation_error))

    async def download_media(self, msg, file=None):
        return await self._download(msg, file)

    # ---- what the probe calls -------------------------------------------
    def is_connected(self):
        return self.connected

    async def connect(self):
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

    async def get_me(self):
        return self.me


def _candidate() -> Candidate:
    return Candidate(source="deezer_bot", source_ref="dz_track:1:send", artist="A", title="T", deezer_id=1)


async def test_fetch_maps_unauthorized_download_to_source_unauthorized(tmp_path: Path):
    async def download_raises_unauthorized(msg, file):
        raise UnauthorizedError(request=None, message="SESSION_REVOKED")

    client = FakeClient(FakeResponseMessage(), download_raises_unauthorized)
    source = DeezerBotSource(client, "bot", deezer=None)
    cand = _candidate()
    source._menus[cand.source_ref] = FakeMenuMessage()

    with pytest.raises(SourceUnauthorized):
        await source.fetch(cand, tmp_path)


async def test_fetch_download_hang_raises_source_timeout(tmp_path: Path):
    async def download_hangs(msg, file):
        await asyncio.sleep(10)

    client = FakeClient(FakeResponseMessage(), download_hangs)
    source = DeezerBotSource(client, "bot", deezer=None, fetch_timeout=0.05)
    cand = _candidate()
    source._menus[cand.source_ref] = FakeMenuMessage()

    with pytest.raises(SourceTimeout):
        await source.fetch(cand, tmp_path)


async def test_a_fetch_that_has_to_re_search_does_not_block_on_its_own_lock(tmp_path: Path):
    """There is one DM with the bot, so search and fetch hold a lock. `asyncio.Lock` is not reentrant, and
    fetch's menu-lost path runs a search: reaching it through the public method would have the fetch wait
    forever for a lock it is holding itself."""
    cand = _candidate()

    async def download(msg, file):
        Path(file).write_bytes(b"audio")

    source = DeezerBotSource(FakeClient(FakeResponseMessage(), download), "bot", deezer=None, fetch_timeout=1)
    searched = []

    async def fake_search(query):
        searched.append(query.raw)
        source._menus[cand.source_ref] = FakeMenuMessage()   # what a real search leaves behind
        return []

    source._search_held = fake_search
    got = await asyncio.wait_for(source.fetch(cand, tmp_path), timeout=1)

    assert searched == ["A T"]
    assert got.read_bytes() == b"audio"
    assert not source._bot.locked(), "the lock has to be given back, or the next track never runs"


async def test_the_bot_conversation_is_held_by_one_track_at_a_time(tmp_path: Path):
    """Telethon refuses a second exclusive conversation on the same chat, and the bot's replies carry no
    request id -- so this one stage really does have to take turns. The file transfer that follows does
    not: it is an ordinary download that says nothing to the bot, and holding the lock across it would put
    every track's bytes behind every other track's."""
    # Neither download may finish until both have started. If the lock covered the file transfer, the
    # second track could never reach its own download and this would time out.
    both_downloading = asyncio.Barrier(2)

    async def download(msg, file):
        Path(file).write_bytes(b"audio")
        await asyncio.wait_for(both_downloading.wait(), timeout=1)

    source = DeezerBotSource(FakeClient(FakeResponseMessage(), download), "bot", deezer=None, fetch_timeout=1)
    asking, peak = 0, 0
    original = source._ask_for_file

    async def watched(cand):
        nonlocal asking, peak
        asking, peak = asking + 1, max(peak, asking + 1)
        try:
            await asyncio.sleep(0)      # a chance for the other track to interleave, if it can
            return await original(cand)
        finally:
            asking -= 1

    source._ask_for_file = watched

    async def one(n: int):
        cand = Candidate(source="deezer_bot", source_ref=f"dz_track:{n}:send", artist="A", title="T", deezer_id=n)
        source._menus[cand.source_ref] = FakeMenuMessage()
        await source.fetch(cand, tmp_path)

    await asyncio.wait_for(asyncio.gather(one(1), one(2)), timeout=2)
    assert peak == 1, "two tracks were talking to the bot at once"
    assert not source._bot.locked()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["1.mp3", "2.mp3"]


# ---- what the bot's document is allowed to be -----------------------------
# The document's size, MIME type and file name are all the peer's to choose. A single track is tens of
# megabytes; a file name is the sender's text and must never become part of a path on this disk.


class _Doc:
    def __init__(self, mime_type: str | None = None, size: int | None = None):
        self.mime_type, self.size = mime_type, size


class _File:
    def __init__(self, name: str | None):
        self.name = name


class _Reply:
    def __init__(self, mime_type=None, size=None, name=None):
        self.document = _Doc(mime_type, size)
        self.file = _File(name)


async def _fetch_reply(tmp_path: Path, reply) -> tuple[Path | None, list]:
    downloads: list = []

    async def download(msg, file):
        downloads.append(file)
        Path(file).write_bytes(b"audio")

    source = DeezerBotSource(FakeClient(reply, download), "bot", deezer=None, fetch_timeout=1)
    cand = _candidate()
    source._menus[cand.source_ref] = FakeMenuMessage()
    return await source.fetch(cand, tmp_path / "req1"), downloads


async def test_a_document_larger_than_any_track_is_refused_before_it_is_downloaded(tmp_path: Path):
    from flackey.source.base import SourceError
    from flackey.source.deezer_bot import MAX_DOCUMENT_BYTES

    downloads: list = []

    async def download(msg, file):
        downloads.append(file)

    reply = _Reply("audio/flac", size=MAX_DOCUMENT_BYTES + 1)
    source = DeezerBotSource(FakeClient(reply, download), "bot", deezer=None, fetch_timeout=1)
    cand = _candidate()
    source._menus[cand.source_ref] = FakeMenuMessage()
    with pytest.raises(SourceError, match="too large"):
        await source.fetch(cand, tmp_path)
    assert downloads == [], "the size is declared up front; nothing is pulled to find out"


async def test_a_document_of_a_track_s_size_is_downloaded(tmp_path: Path):
    got, downloads = await _fetch_reply(tmp_path, _Reply("audio/flac", size=40 * 1024 * 1024))
    assert got == tmp_path / "req1" / "1.flac" and len(downloads) == 1


async def test_the_extension_comes_from_the_mime_type_first(tmp_path: Path):
    got, _ = await _fetch_reply(tmp_path, _Reply("audio/mpeg", name="track.flac"))
    assert got.name == "1.mp3"


async def test_a_file_name_extension_is_used_only_when_it_is_a_known_audio_type(tmp_path: Path):
    got, _ = await _fetch_reply(tmp_path, _Reply("application/octet-stream", name="Track.FLAC"))
    assert got.name == "1.flac"
    got, _ = await _fetch_reply(tmp_path, _Reply("application/octet-stream", name="track.exe"))
    assert got.name == "1.bin"


async def test_a_file_name_cannot_steer_the_download_out_of_its_folder(tmp_path: Path):
    """The old fallback took everything after the last dot, so `x./../../evil` named a file two folders
    up. The extension is now picked from a fixed set, never copied from the sender's text."""
    got, downloads = await _fetch_reply(tmp_path, _Reply(None, name="x./../../evil"))
    assert got == tmp_path / "req1" / "1.bin"
    assert [Path(f).parent for f in downloads] == [tmp_path / "req1"]
    assert not (tmp_path / "evil").exists()


# ---- enrichment -----------------------------------------------------------
# `_enrich` already fetches the Deezer record for every candidate's metadata, so whether Deezer has a
# 30 s sample costs nothing extra to remember -- and the page needs it before it renders, to decide
# whether to draw a play control at all.


class FakeDeezer:
    """Only the one method `_enrich` calls. `answer` is either a DeezerTrack or an exception to raise."""
    def __init__(self, answer):
        self._answer = answer

    async def track(self, track_id: int):
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer


def _deezer_track(preview: str | None) -> DeezerTrack:
    return DeezerTrack(id=1, isrc="X", title="T", artist="A", album=None, duration_s=224,
                       release_date=None, title_version=None, preview_url=preview)


async def test_enrich_records_that_deezer_has_a_sample():
    source = DeezerBotSource(FakeClient(None, None), "bot",
                             deezer=FakeDeezer(_deezer_track("https://cdn/x.mp3")))
    assert (await source._enrich(_candidate())).has_preview is True


async def test_enrich_records_that_deezer_has_no_sample():
    source = DeezerBotSource(FakeClient(None, None), "bot", deezer=FakeDeezer(_deezer_track(None)))
    assert (await source._enrich(_candidate())).has_preview is False


async def test_enrich_keeps_the_records_release_date():
    """Fetched anyway; it dates the recording when Beatport only sells a later release of it."""
    track = DeezerTrack(id=1, isrc="X", title="T", artist="A", album=None, duration_s=224,
                        release_date="2001-03-07", title_version=None, preview_url=None)
    source = DeezerBotSource(FakeClient(None, None), "bot", deezer=FakeDeezer(track))
    assert (await source._enrich(_candidate())).release_date == "2001-03-07"


async def test_enrich_keeps_the_records_cover():
    """Fetched anyway; the Downloads row shows it while the request is still in progress."""
    track = DeezerTrack(id=1, isrc="X", title="T", artist="A", album=None, duration_s=224,
                        release_date=None, title_version=None, cover_url="https://cdn/cover.jpg")
    source = DeezerBotSource(FakeClient(None, None), "bot", deezer=FakeDeezer(track))
    assert (await source._enrich(_candidate())).cover_url == "https://cdn/cover.jpg"


async def test_enrich_leaves_the_sample_unknown_when_the_lookup_fails():
    """A lookup that never answered knows nothing. Recording False here would hide the play control on a
    candidate that does have a sample, and the owner would have no way to find out."""
    for err in (DeezerError("deezer http 500"), ValueError("not json")):
        source = DeezerBotSource(FakeClient(None, None), "bot", deezer=FakeDeezer(err))
        assert (await source._enrich(_candidate())).has_preview is None

# ---- a revoked session vs. a network blip (issue #91) --------------------
# Telethon's update loop disconnects the client itself when Telegram revokes the key, so every later
# call raises a plain builtin ConnectionError("Cannot send requests while disconnected") -- the same
# class a wifi drop raises. These cover both readings of it, at all three places this source talks to
# Telegram: the search conversation, the click that asks for the file, and the download.
DISCONNECTED = ConnectionError("Cannot send requests while disconnected")


def _revoked_client(**kw) -> FakeClient:
    """A client whose socket is down and whose session Telegram has thrown out: get_me() answers None."""
    client = FakeClient(FakeResponseMessage(), kw.pop("download", None), me=None, **kw)
    client.connected = False
    return client


async def test_search_on_a_revoked_session_pauses_the_worker():
    source = DeezerBotSource(_revoked_client(conversation_error=DISCONNECTED), "bot", deezer=None)
    with pytest.raises(SourceUnauthorized):
        await source.search(Query(raw="a t"))


async def test_search_on_a_network_blip_stays_retryable():
    """The regression guard. A ConnectionError is what a wifi drop raises too, and mapping those to
    SourceUnauthorized would pause the worker and raise a "sign in again" banner over a session that
    is perfectly fine -- a worse bug than the one being fixed."""
    # The probe reaches Telegram and the session is alive: the call failed for some other reason.
    alive = FakeClient(FakeResponseMessage(), None, conversation_error=DISCONNECTED, me=A_USER)
    alive.connected = False
    with pytest.raises(SourceTimeout):
        await DeezerBotSource(alive, "bot", deezer=None).search(Query(raw="a t"))

    # The probe cannot reach Telegram either, so nothing says the session is gone.
    unreachable = FakeClient(FakeResponseMessage(), None, conversation_error=DISCONNECTED,
                             connect_error=ConnectionError("no route"))
    unreachable.connected = False
    with pytest.raises(SourceTimeout):
        await DeezerBotSource(unreachable, "bot", deezer=None).search(Query(raw="a t"))


async def test_the_click_that_asks_for_the_file_classifies_a_disconnect(tmp_path: Path):
    """_ask_for_file runs inside fetch's try, so its ConnectionError lands in the same clauses."""
    cand = _candidate()
    revoked = _revoked_client(conversation_error=DISCONNECTED)
    source = DeezerBotSource(revoked, "bot", deezer=None)
    source._menus[cand.source_ref] = FakeMenuMessage()
    with pytest.raises(SourceUnauthorized):
        await source.fetch(cand, tmp_path)

    alive = FakeClient(FakeResponseMessage(), None, conversation_error=DISCONNECTED, me=A_USER)
    alive.connected = False
    source = DeezerBotSource(alive, "bot", deezer=None)
    source._menus[cand.source_ref] = FakeMenuMessage()
    with pytest.raises(SourceTimeout):
        await source.fetch(cand, tmp_path)


async def test_a_download_that_loses_the_connection_is_classified(tmp_path: Path):
    async def download_disconnected(msg, file):
        raise DISCONNECTED

    cand = _candidate()
    revoked = _revoked_client(download=download_disconnected)
    source = DeezerBotSource(revoked, "bot", deezer=None)
    source._menus[cand.source_ref] = FakeMenuMessage()
    with pytest.raises(SourceUnauthorized):
        await source.fetch(cand, tmp_path)

    alive = FakeClient(FakeResponseMessage(), download_disconnected, me=A_USER)
    alive.connected = False
    source = DeezerBotSource(alive, "bot", deezer=None)
    source._menus[cand.source_ref] = FakeMenuMessage()
    with pytest.raises(SourceTimeout):
        await source.fetch(cand, tmp_path)


async def test_a_disk_failure_during_a_download_is_not_a_sign_in_problem(tmp_path: Path):
    """OSError is ConnectionError's parent and a full disk raises it; only the connection failures go
    through the probe, so this must surface as itself rather than as a revoked session."""
    async def download_out_of_space(msg, file):
        raise OSError(28, "No space left on device")

    cand = _candidate()
    source = DeezerBotSource(_revoked_client(download=download_out_of_space), "bot", deezer=None)
    source._menus[cand.source_ref] = FakeMenuMessage()
    with pytest.raises(OSError, match="No space"):
        await source.fetch(cand, tmp_path)


# ---- what the worker makes of it (issue #91) -----------------------------
def _worker(tmp_path: Path, source: DeezerBotSource, status: dict) -> Worker:
    settings = Settings(_env_file=None, telegram_api_id=1, telegram_api_hash="h",
                        library_root=tmp_path / "lib", data_dir=tmp_path / "data")
    return Worker(Store(settings.db_path), source, MemoryNotifier(), settings, status=status)


async def test_a_revoked_session_keeps_the_request_queued_instead_of_burning_it(tmp_path: Path):
    """The bug as it was reported: nineteen requests went to `error` and the sidebar stayed green,
    because the disconnect reached the worker as a generic exception."""
    status = {"telegram_authorized": True}
    source = DeezerBotSource(_revoked_client(conversation_error=DISCONNECTED), "bot", deezer=None)
    w = _worker(tmp_path, source, status)
    rid = w.store.add_request("astral projection into the void", RequestKind.TEXT)

    r = await w.process(rid)

    assert r.state == RequestState.QUEUED
    assert r.flag_reason == LOGIN_REQUIRED
    assert r.attempts == 0, "a revoked session is not the request's fault; it must not spend the ladder"
    assert status["telegram_authorized"] is False, "the flag the banner and the sidebar read"


async def test_a_network_blip_leaves_the_session_alone_and_retries(tmp_path: Path):
    """The same failure with a live session behind it: the request waits and retries on its own
    (TELEGRAM_RETRY_WAITS_S) and the app keeps saying it is connected. Asserting the exception type
    alone would miss this -- a transient error the worker does not recognise still burns the row into
    `error`."""
    status = {"telegram_authorized": True}
    alive = FakeClient(FakeResponseMessage(), None, conversation_error=DISCONNECTED, me=A_USER)
    alive.connected = False
    w = _worker(tmp_path, DeezerBotSource(alive, "bot", deezer=None), status)
    rid = w.store.add_request("astral projection into the void", RequestKind.TEXT)

    r = await w.process(rid)

    assert r.state == RequestState.QUEUED and r.retry_after is not None
    # A blip is Telegram's trouble, not the request's: it waits without spending an attempt.
    assert r.attempts == 0 and "Telegram trouble" in r.flag_reason
    assert status["telegram_authorized"] is True


# ---- what the bot said instead of sending the file ----------------------------------------------------------


class _Says:
    document = None
    buttons = None

    def __init__(self, text):
        self.text = text


class _ScriptedClient(FakeClient):
    """The bot's messages in order, then silence."""
    def __init__(self, *messages, download=None):
        super().__init__(None, download)
        self._messages = list(messages)

    def conversation(self, username, timeout=None):
        client = self

        class Conv(FakeConversation):
            async def get_response(self, anchor=None):
                if client._messages:
                    return client._messages.pop(0)
                raise TimeoutError

        return FakeConversationCtx(Conv(None))


def _asked(client, popup=None, click_error=None):
    class Menu:
        async def click(self, *args, **kwargs):
            if click_error is not None:
                raise click_error
            return None if popup is None else SimpleNamespace(message=popup)

    source = DeezerBotSource(client, "bot", deezer=None, fetch_timeout=0.05)
    source._menus[_candidate().source_ref] = Menu()
    return source


@pytest.mark.parametrize("texts,popup,code", [
    ([], None, "no_reply"),
    (["Join our channel first"], None, "text_only"),
    (["Downloading: 2 Unlimited - No Limit"], None, "text_only"),        # a title is not a verdict
    (["Loading...", "Daily limit reached, come back tomorrow"], None, "rate_limited"),
    (["Too many requests"], None, "rate_limited"),
    ([], "You have exceeded your download limit", "rate_limited"),       # a popup on the button, no message
    (["Sorry, this track is no longer available"], None, "not_found"),
    ([""], None, "other"),                                               # a picture, say
])
async def test_a_fetch_without_a_file_says_how_the_bot_answered(tmp_path: Path, texts, popup, code):
    with pytest.raises(SourceTimeout) as e:
        await _asked(_ScriptedClient(*map(_Says, texts)), popup).fetch(_candidate(), tmp_path)
    assert e.value.code == code
    assert str(e.value) == "source bot did not send the file"            # the bot's words stay off the row
    for said in [*texts, popup or ""]:
        assert said in e.value.reply


async def test_text_before_the_file_is_progress_not_an_answer(tmp_path: Path):
    async def download(msg, file):
        Path(file).write_bytes(b"audio")

    client = _ScriptedClient(_Says("Daily limit reached soon"), FakeResponseMessage(), download=download)
    assert (await _asked(client).fetch(_candidate(), tmp_path)).read_bytes() == b"audio"


async def test_the_other_ways_a_fetch_ends_have_codes_of_their_own(tmp_path: Path):
    async def hangs(msg, file):
        await asyncio.sleep(10)

    async def code_of(source):
        with pytest.raises(SourceError) as e:
            await source.fetch(_candidate(), tmp_path)
        return type(e.value), e.value.code

    big = FakeResponseMessage()
    big.document = SimpleNamespace(mime_type="audio/flac", size=MAX_DOCUMENT_BYTES + 1)
    assert await code_of(_asked(_ScriptedClient(FakeResponseMessage(), download=hangs))) == (SourceTimeout, "download_failed")
    assert await code_of(_asked(_ScriptedClient(big))) == (SourceError, "too_large")
    assert await code_of(_asked(_ScriptedClient(), click_error=DISCONNECTED)) == (SourceTimeout, "connection_lost")
    assert await code_of(_asked(_ScriptedClient(), click_error=FloodWaitError(None, 300))) == (SourceTimeout, "rate_limited")
    assert await code_of(_asked(_revoked_client(conversation_error=DISCONNECTED),
                                click_error=DISCONNECTED)) == (SourceUnauthorized, "signed_out")
    stale = _asked(_ScriptedClient(), click_error=MessageIdInvalidError(None))
    assert await code_of(stale) == (SourceError, "other")
    assert not stale._menus                                              # the next ask gets a fresh menu


async def test_a_search_answered_in_words_has_a_code_too():
    source = DeezerBotSource(_ScriptedClient(_Says('Hi "Bob"\nDaily limit reached')), "bot", deezer=None)
    with pytest.raises(SourceNotFound) as e:
        await source.search(Query(raw="a t"))
    assert e.value.code == "rate_limited"
    assert str(e.value) == "source bot replied without results: Hi 'Bob' Daily limit reached"
    with pytest.raises(SourceTimeout) as e:
        await DeezerBotSource(_ScriptedClient(), "bot", deezer=None).search(Query(raw="a t"))
    assert e.value.code == "no_reply"
