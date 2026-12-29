"""Search by track name: what a typed text becomes, how the files are ranked, and what the endpoint answers."""
import asyncio
import logging
import random
import socket
from pathlib import Path

import httpx
import pytest
import respx
import uvicorn

from flackey import telemetry
from flackey.config import Settings
from flackey.inbox import Inbox
from flackey.logsetup import configure_logging
from flackey.lossless import LosslessFile
from flackey.name_search import (
    KEEP_SEARCHES,
    MAX_RESULTS,
    QUIT_CLEANUP_S,
    NameSearch,
    query_text,
    rank_files,
    read_name,
)
from flackey.notify import MemoryNotifier
from flackey.source.lossless import LosslessUnavailable, SearchRejected
from flackey.source.slskd import SlskdClient, SoulseekProvider
from flackey.store import Store
from flackey.web import create_app
from flackey.worker import Worker
from tests.appclient import AppClient
from tests.test_logsetup import _restore_logging  # noqa: F401 -- autouse here too
from tests.test_search_lane import DONE, mock_search, settle
from tests.test_slskd import response
from tests.test_web import DummySource


def f(path: str = "Music\\Twisted\\Hallucinogen - LSD.flac", **kw) -> LosslessFile:
    base = {"provider": "soulseek", "username": "peer", "path": path, "extension": path.rsplit(".", 1)[-1],
            "size": 40_000_000, "length_s": 400, "bitrate_kbps": None, "sample_rate": 44100, "bit_depth": 16,
            "has_free_slot": True, "upload_speed_bps": 1_000_000, "queue_length": 0}
    return LosslessFile(**{**base, **kw})


def names(ranked) -> list[str]:
    return [r.file.name for r in ranked.results]


# -- the text ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("typed,sent", [
    ("  Hallucinogen -  LSD ", "Hallucinogen LSD"),
    ("Artist -Title", "Artist Title"),                 # a leading dash would exclude the word
    ("Artist – Title (Extended Mix)", "Artist Title Extended Mix"),
    ("Jay-Z & AC/DC", "Jay-Z AC/DC"),
    ("עומר אדם - תל אביב", "עומר אדם תל אביב"),
    ("เพลงรัก", "เพลงรัก"),
    ("*wild\ncard\x00", "wild card"),
    ("- !!", ""),
])
def test_the_typed_text_becomes_words_every_peer_can_match(typed, sent):
    assert query_text(typed) == sent


# -- ranking ----------------------------------------------------------------------------------------------

def test_words_matched_come_first_then_length_then_slot_then_format():
    files = [
        f("M\\X\\Hallucinogen - Shamanix.flac", username="wrong song"),
        f("M\\X\\Hallucinogen - LSD 24.flac", bit_depth=24),
        f("M\\X\\Hallucinogen - LSD busy.flac", has_free_slot=False, queue_length=3),
        f("M\\X\\Hallucinogen - LSD busier.flac", has_free_slot=False, queue_length=30),
        f("M\\X\\Hallucinogen - LSD clip.flac", length_s=30, size=3_000_000),
        f("M\\X\\Hallucinogen - LSD unknown.flac", bit_depth=None),
        f("M\\X\\Hallucinogen - LSD.wav", size=70_000_000),
        f("M\\X\\Hallucinogen - LSD.flac"),
    ]
    assert names(rank_files(files, "hallucinogen lsd")) == [
        "Hallucinogen - LSD.flac", "Hallucinogen - LSD 24.flac", "Hallucinogen - LSD unknown.flac",
        "Hallucinogen - LSD.wav", "Hallucinogen - LSD busy.flac", "Hallucinogen - LSD busier.flac",
        "Hallucinogen - LSD clip.flac", "Hallucinogen - Shamanix.flac"]


def test_words_count_in_the_folder_too_and_apostrophes_do_not_matter():
    folder = f("Music\\Hallucinogen\\Twisted\\01 LSD.flac")
    other = f("Music\\Someone\\Album\\01 LSD.flac", size=41_000_000, upload_speed_bps=9_000_000)
    assert names(rank_files([other, folder], "hallucinogen lsd")) == ["01 LSD.flac"] * 2
    assert rank_files([other, folder], "hallucinogen lsd").results[0].file is folder
    a, b = f("x\\A - Dont Stop.flac"), f("x\\A - Stop.flac", upload_speed_bps=9_000_000)
    assert rank_files([b, a], "A don't stop").results[0].file is a


def test_dots_separate_words_except_in_an_acronym():
    dotted, wrong = f("x\\02.Hallucinogen-LSD.flac"), f("x\\Hallucinogen.flac", upload_speed_bps=9_000_000)
    assert rank_files([wrong, dotted], "hallucinogen lsd").results[0].file is dotted
    acronym = f("x\\Hallucinogen - L.S.D.flac")
    assert rank_files([wrong, acronym], "hallucinogen l.s.d.").results[0].file is acronym


def test_a_messy_or_non_latin_name_is_ranked_never_dropped():
    files = [f("x\\track01.flac"), f("x\\שיר.flac", size=41_000_000), f("x\\!!!.flac", size=42_000_000)]
    assert len(rank_files(files, "עומר אדם").results) == 3


def test_only_lossless_files_that_pass_the_hard_rules_and_the_rest_are_counted():
    ranked = rank_files([
        f(), f("a\\b.mp3"), f("a\\c.m4a"), f("a\\d.ape"), f("a\\cover.jpg"), f("a\\x.cue"),
        f("a\\huge.flac", size=2_000_000_000), f("a\\hires.flac", sample_rate=96_000),
        f("a\\nolength.flac", length_s=None)], "hallucinogen lsd")
    assert names(ranked) == ["Hallucinogen - LSD.flac"]
    assert ranked.hidden_formats == 3        # pictures and cue sheets are not music somebody is missing
    assert ranked.hidden_unsuitable == 3


def test_hidden_files_are_counted_like_shown_ones_each_file_once():
    ranked = rank_files([f("a\\B.mp3", username=f"u{i}") for i in range(40)]
                        + [f("a\\b.mp3", size=5), f("a\\hires.flac", sample_rate=96_000, username="x"),
                           f("b\\hires.flac", sample_rate=96_000, username="y")], "b")
    assert (ranked.hidden_formats, ranked.hidden_unsuitable) == (2, 1)


def test_exact_copies_become_one_row_from_the_best_sharer():
    ranked = rank_files([
        f(username="busy", has_free_slot=False, queue_length=9), f(username="free"),
        f("Other\\Folder\\hallucinogen - lsd.FLAC", username="third", extension="flac", has_free_slot=False),
        f(username="free", path="Backup\\Hallucinogen - LSD.flac"),
        f(username="other rip", size=40_000_001)], "hallucinogen lsd")
    assert [(r.file.username, r.sharers) for r in ranked.results] == [("free", 3), ("other rip", 1)]


def test_a_long_answer_is_cut_and_its_true_size_told():
    ranked = rank_files([f(size=40_000_000 + i) for i in range(MAX_RESULTS + 5)], "lsd")
    assert len(ranked.results) == MAX_RESULTS and ranked.total == MAX_RESULTS + 5


# -- the guess that fills in artist, title and version ----------------------------------------------------

@pytest.mark.parametrize("path,typed,want", [
    ("M\\Twisted\\02. Hallucinogen - LSD (Extended Mix).flac", "", ("Hallucinogen", "LSD", "Extended Mix")),
    ("M\\T\\Hallucinogen - Twisted - 02 - LSD.flac", "", ("Hallucinogen", "LSD", None)),
    ("M\\T\\Hallucinogen_-_02_LSD.flac", "", ("Hallucinogen", "LSD", None)),
    ("M\\T\\09-hallucinogen--lsd_live-6920ae5a.flac", "", ("hallucinogen", "lsd live", None)),
    ("M\\Hallucinogen\\Twisted\\CD1\\02 LSD.flac", "hallucinogen lsd", ("Hallucinogen", "LSD", None)),
    ("M\\Hallucinogen - Twisted (1995)\\1-02 LSD.flac", "", ("Hallucinogen", "LSD", None)),
    ("M\\VA - Goa Trance\\02 LSD.flac", "", (None, "LSD", None)),
    ("M\\Misc\\LSD.flac", "lsd", (None, "LSD", None)),
    ("M\\x\\50 Cent - In Da Club.flac", "50 cent in da club", ("50 Cent", "In Da Club", None)),
    ("M\\x\\2 Unlimited - No Limit.flac", "no limit", ("2 Unlimited", "No Limit", None)),
    ("M\\x\\עומר אדם - תל אביב.flac", "", ("עומר אדם", "תל אביב", None)),
    ("M\\x\\01.flac", "", (None, "01", None)),
])
def test_the_file_name_fills_in_artist_title_and_version(path, typed, want):
    g = read_name(f(path), typed)
    assert (g.artist, g.title, g.version) == want


def test_no_name_a_peer_can_send_breaks_the_reading():
    rng = random.Random(1)
    for _ in range(5000):
        name = "".join(rng.choice(" -–_.()[]\\/0129aZ'é&ש") for _ in range(rng.randrange(1, 24)))
        file = f(name + ".flac")
        assert isinstance(read_name(file, "a 9").title, str)
        rank_files([file], name)


# -- the service ------------------------------------------------------------------------------------------

class FakeProvider:
    name = "soulseek"

    def __init__(self, files=(), health="ok", error=None):
        self.files, self.status, self.error = list(files), health, error
        self.searched: list[str] = []
        self.hold: asyncio.Event | None = None
        self.cancelled = 0
        self.finished: list[float] = []
        self.old: list = []

    async def finish_searches(self, timeout_s):
        self.finished.append(timeout_s)

    async def remove_old_typed_searches(self):
        got = self.old.pop(0)
        if isinstance(got, Exception):
            raise got
        return got

    async def health(self):
        return {"status": self.status, "username": "u"}

    async def search_typed(self, text, *, wait_s):
        self.searched.append(text)
        if self.hold is not None:
            try:
                await self.hold.wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        if self.error:
            raise self.error
        return list(self.files)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "t.db")


def own(store: Store, artist: str, title: str, mix: str = "Original Mix", duration_s: int | None = 400):
    return store.add_track(path=Path(f"/lib/{artist}{title}{mix}.aiff"), fmt="aiff", bitrate_kbps=1411,
                           cutoff_hz=22050, file_size=1, artist=artist, title=title, mix_name=mix,
                           duration_s=duration_s, isrc=None, catalog_track_id=None, request_id=None)


async def test_files_already_in_the_library_are_marked(store):
    own(store, "Hallucinogen", "LSD")
    own(store, "2", "2")               # what a name in another alphabet can shrink to before matching
    p = FakeProvider([
        f(), f("x\\Hallucinogen - LSD (Live).flac"), f("x\\Hallucinogen - LSD.wav", length_s=700, size=130_000_000),
        f("x\\Hallucinogen - Shamanix.flac"), f("x\\עומר 2 - אביב 2.flac")])
    out = await NameSearch(store, lambda: [p]).search("hallucinogen lsd")
    assert [r["filename"] for r in out.results if r["in_library"]] == ["Hallucinogen - LSD.flac"]


async def test_a_reference_opens_exactly_that_file_and_old_ones_run_out(store):
    p = FakeProvider([f(username="a"), f("x\\Other LSD.flac", username="b")])
    s = NameSearch(store, lambda: [p])
    out = await s.search("lsd hallucinogen")
    assert [s.file_for(r["ref"]) for r in out.results] == p.files
    assert "peer" not in out.results[0]["ref"] and s.file_for("nonsense") is None
    for _ in range(KEEP_SEARCHES):
        await s.search("lsd again")
    assert s.file_for(out.results[0]["ref"]) is None


@pytest.mark.parametrize("providers,text,status", [
    ([], "a track", "not_set_up"),
    ([FakeProvider(health="not_logged_in")], "a track", "not_connected"),
    ([FakeProvider(health="unreachable")], "a track", "not_connected"),
    ([FakeProvider(error=LosslessUnavailable("x", "timeout"))], "a track", "not_connected"),
    ([FakeProvider(error=LosslessUnavailable("x", "http_5xx"))], "a track", "failed"),
    ([FakeProvider(error=SearchRejected(409))], "a track", "not_connected"),
    ([FakeProvider(error=SearchRejected(429))], "a track", "rate_limited"),
    ([FakeProvider(error=SearchRejected(400))], "a track", "failed"),
    ([FakeProvider(error=KeyError("a track"))], "a track", "failed"),
    ([FakeProvider()], "a track", "no_results"),
    ([FakeProvider([f("a\\b.mp3")])], "a track", "no_results"),
    ([FakeProvider([f()])], "", "too_short"),
    ([FakeProvider([f()])], " - a ", "too_short"),
    ([FakeProvider([f()])], "a" * 1000, "too_long"),
    ([FakeProvider([f()])], "U2", "ok"),
])
async def test_every_ending_has_its_own_answer(store, providers, text, status):
    out = await NameSearch(store, lambda: providers).search(text)
    assert out.status == status
    if status == "no_results" and providers[0].files:
        assert out.hidden_formats == 1


async def test_control_characters_never_reach_the_screen_and_the_reference_keeps_the_file(store):
    nasty = f("x\\Al\u202ebum\u2067\\Hallu\u200bcinogen\u202e - L\x9bS\u2028D\ufeff \u05d0\u200d.flac")
    s = NameSearch(store, lambda: [FakeProvider([nasty])])
    row = (await s.search("hallucinogen lsd")).results[0]
    assert (row["filename"], row["folder"]) == ("Hallucinogen - LSD \u05d0\u200d.flac", "Album")
    assert row["guess"]["artist"] == "Hallucinogen" and row["guess"]["title"] == "LSD \u05d0\u200d"
    assert s.file_for(row["ref"]) is nasty


async def test_closing_cancels_the_running_search_and_waits_for_the_cleanup(store):
    p = FakeProvider([f()])
    p.hold = asyncio.Event()
    s = NameSearch(store, lambda: [p])
    task = asyncio.create_task(s.search("a track"))
    await settle()
    await s.close()
    assert (await task).status == "cancelled" and p.finished == [QUIT_CLEANUP_S]


async def test_old_searches_are_removed_once_slskd_answers(store):
    p = FakeProvider()
    p.old = [LosslessUnavailable("x"), LosslessUnavailable("x"), 2]
    providers = []

    async def sleep(_):
        providers[:] = [p]

    await NameSearch(store, lambda: providers).remove_leftovers(sleep=sleep)
    assert p.old == []
    p.old = [ValueError("not json")]
    await NameSearch(store, lambda: providers).remove_leftovers(sleep=sleep)     # given up, never raised


async def test_a_new_search_replaces_the_one_before(store):
    p = FakeProvider([f()])
    s = NameSearch(store, lambda: [p])
    p.hold = asyncio.Event()
    first = asyncio.create_task(s.search("first one"))
    await settle()
    second = asyncio.create_task(s.search("second one"))
    await settle()
    assert (await first).status == "cancelled" and p.cancelled == 1
    p.hold.set()
    assert (await second).status == "ok"


async def test_cancel_stops_only_the_search_it_names(store):
    p = FakeProvider([f()])
    p.hold = asyncio.Event()
    s = NameSearch(store, lambda: [p])
    assert s.cancel() is False
    task = asyncio.create_task(s.search("a track", search_id="two"))
    await settle()
    assert s.cancel("one") is False and p.cancelled == 0
    assert s.cancel("two") is True
    assert (await task).status == "cancelled" and p.cancelled == 1
    assert s.cancel("two") is False


async def test_a_search_nobody_waits_for_any_more_is_stopped(store):
    p = FakeProvider([f()])
    p.hold = asyncio.Event()
    gone = False

    async def is_gone():
        return gone

    s = NameSearch(store, lambda: [p], poll_s=0.01)
    task = asyncio.create_task(s.search("a track", gone=is_gone))
    await asyncio.sleep(0.05)
    assert not task.done()
    gone = True
    assert (await task).status == "cancelled" and p.cancelled == 1
    task = asyncio.create_task(s.search("a track"))      # the request itself cancelled (the app closing)
    await settle()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await settle()
    assert p.cancelled == 2


async def test_a_file_with_a_broken_character_in_its_path_is_left_out(store):
    """It can only be asked for by its exact path, and half a character cannot be sent."""
    whole = f("x\\Hallucinogen - LSD.flac")
    s = NameSearch(store, lambda: [FakeProvider([f("x\ud800\\Hallucinogen - LSD 2.flac"), whole])])
    out = await s.search("hallucinogen lsd")
    assert [s.file_for(r["ref"]) for r in out.results] == [whole]
    assert (out.status, out.total, out.hidden_unsuitable) == ("ok", 1, 1)


# -- the endpoint -----------------------------------------------------------------------------------------

def make(tmp_path: Path, *providers):
    settings = Settings(_env_file=None, library_root=tmp_path / "lib", data_dir=tmp_path / "data")
    store = Store(settings.db_path)
    worker = Worker(store, DummySource(), MemoryNotifier(), settings, providers=list(providers))
    return create_app(store, worker, Inbox(store), settings), store


def test_the_endpoint_answers_a_ranked_list(tmp_path):
    app, _ = make(tmp_path, FakeProvider([f("M\\Twisted\\02. Hallucinogen - LSD (Live).flac"), f("a\\b.mp3")]))
    r = AppClient(app).post("/api/search", json={"text": "Hallucinogen - LSD"})
    body = r.json()
    ref = body["results"][0].pop("ref")
    assert r.status_code == 200 and body == {
        "status": "ok", "total": 1, "hidden_formats": 1, "hidden_unsuitable": 0, "results": [{
            "filename": "02. Hallucinogen - LSD (Live).flac", "folder": "Twisted", "length_s": 400,
            "extension": "flac", "bit_depth": 16, "sample_rate": 44100, "size": 40_000_000, "free_slot": True,
            "queue_length": 0, "sharers": 1, "in_library": False,
            "guess": {"artist": "Hallucinogen", "title": "LSD", "version": "Live"}}]}
    assert app.state.name_search.file_for(ref).username == "peer"


@pytest.mark.parametrize("provider,body,code,status", [
    (None, {"text": "a track"}, 409, "not_set_up"),
    (FakeProvider(health="not_logged_in"), {"text": "a track"}, 503, "not_connected"),
    (FakeProvider(error=SearchRejected(429)), {"text": "a track"}, 429, "rate_limited"),
    (FakeProvider(error=SearchRejected(400)), {"text": "a track"}, 502, "failed"),
    (FakeProvider(), {"text": "x"}, 400, "too_short"),
    (FakeProvider(), {}, 400, "too_short"),
    (FakeProvider(), {"text": 12345}, 400, "too_short"),
    (FakeProvider(), {"text": "a track"}, 200, "no_results"),
])
def test_the_endpoint_tells_each_problem_apart(tmp_path, provider, body, code, status):
    app, _ = make(tmp_path, *([provider] if provider else []))
    r = AppClient(app).post("/api/search", json=body)
    assert (r.status_code, r.json()["status"]) == (code, status)
    assert code == 200 or r.json()["detail"]          # what the page's `ApiError` shows


@pytest.mark.parametrize("text", [
    "https://youtu.be/dQw4w9WgXcQ", "youtube.com/watch?v=dQw4w9WgXcQ", "https://soundcloud.com/marble-owl/slow-harbour",
    "https://example.com/x", "listen:soundcloud.com/x/y", "a|soundcloud.com/x/y", "spoti.fi/x",
])
@pytest.mark.parametrize("connected", [True, False])
def test_a_link_is_never_searched_for(tmp_path, text, connected):
    p = FakeProvider([f()])
    app, _ = make(tmp_path, *([p] if connected else []))
    r = AppClient(app).post("/api/search", json={"text": text})
    assert (r.status_code, r.json()) == (200, {"status": "link"})
    assert not p.searched


@pytest.mark.parametrize("url,with_search", [
    ("https://soundcloud.com/marble-owl/slow-harbour",
     "SoundCloud links aren't supported. Type the artist and track name to search Soulseek."),
    ("https://soundcloud.com/marble-owl/sets/slow-harbour-ep",
     ("SoundCloud playlists aren't supported. Search for the tracks one by one by name, or paste the same playlist "
      "from YouTube or Spotify.")),
])
def test_a_soundcloud_link_points_to_the_search_only_where_there_is_one(tmp_path, url, with_search):
    app, _ = make(tmp_path, FakeProvider())
    r = AppClient(app).post("/api/requests", json={"url": url})
    assert (r.status_code, r.json()["detail"]) == (400, with_search)
    app, _ = make(tmp_path / "off")
    r = AppClient(app).post("/api/requests", json={"url": url})
    assert r.status_code == 400 and "earch" not in r.json()["detail"]


def test_the_endpoint_is_behind_the_guard(tmp_path):
    app, _ = make(tmp_path, FakeProvider([f()]))
    c = AppClient(app)
    for path in ("/api/search", "/api/search/cancel"):
        assert c.post(path, json={"text": "a track"}, headers={"x-flackey-token": "no"}).status_code == 401
        assert c.post(path, json={"text": "a track"}, headers={"x-flackey-app": ""}).status_code == 403
        assert c.get(path, params={"text": "a track"}).status_code in (404, 405)
    assert c.post("/api/search/cancel").json() == {"cancelled": False}


async def test_a_page_that_goes_away_stops_its_search(tmp_path):
    """Over a real socket: only the server can say what a closed connection looks like to the handler."""
    p = FakeProvider([f()])
    p.hold = asyncio.Event()
    app, _ = make(tmp_path, p)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", log_config=None, lifespan="off"))
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{sock.getsockname()[1]}", headers={
                    "x-flackey-app": "1", "x-flackey-token": app.state.api_token}) as c:
                with pytest.raises(httpx.ReadTimeout):
                    await c.post("/api/search", json={"text": "a track"}, timeout=httpx.Timeout(5, read=0.5))
                async with asyncio.timeout(5):
                    while not p.cancelled:
                        await asyncio.sleep(0.05)
        finally:
            server.should_exit = True
            await serving
    assert p.searched == ["a track"]


@respx.mock
async def test_the_text_reaches_soulseek_and_nothing_that_is_kept(tmp_path, monkeypatch):
    """The whole way, with slskd faked at its HTTP: the log file (httpx's lines included), the attempts and
    the usage stats never hold what was typed."""
    emitted = []
    monkeypatch.setattr(telemetry, "emit", lambda *a, **kw: emitted.append((a, kw)))
    log_path = configure_logging(tmp_path / "logs")
    respx.get("http://slskd.test/api/v0/application").mock(return_value=httpx.Response(
        200, json={"server": {"isLoggedIn": True}, "user": {"username": "u"}}))
    routes = mock_search([DONE], [response(3)])
    async with httpx.AsyncClient() as http:
        p = SoulseekProvider(SlskdClient("http://slskd.test", "k", http), tmp_path)
        app, store = make(tmp_path, p)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1", headers={
                "x-flackey-app": "1", "x-flackey-token": app.state.api_token}) as c:
            assert (await c.post("/api/search", json={"text": "Zanzibar Quux"})).json()["status"] == "ok"
            routes["post"].mock(return_value=httpx.Response(400, text="bad: Zanzibar Quux"))
            assert (await c.post("/api/search", json={"text": "Zanzibar Quux"})).json()["status"] == "failed"
            routes["post"].mock(side_effect=RuntimeError("Zanzibar Quux"))
            assert (await c.post("/api/search", json={"text": "Zanzibar Quux"})).json()["status"] == "failed"
        while p._discards:
            await asyncio.gather(*p._discards)
    for h in logging.getLogger().handlers:
        h.flush()
    text = log_path.read_text(encoding="utf-8")
    assert "HTTP Request: POST http://slskd.test/api/v0/searches" in text      # httpx's lines are in there
    assert "zanzibar" not in text.lower() and "quux" not in text.lower()
    assert b"Zanzibar" in routes["post"].calls[0].request.content
    assert store.list_attempts() == [] and store.list_requests() == [] and emitted == []

