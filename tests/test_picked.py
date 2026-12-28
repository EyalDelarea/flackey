"""A file a person picked by hand (`flackey.picked`, `worker.picked`): what is stored, what the endpoint
answers, and what the worker does with that one file. Only fakes: no Soulseek, no Deezer, no Telegram."""
import json
import sqlite3
from dataclasses import replace

import httpx
import pytest
import respx

from flackey import reference as reference_mod
from flackey.fingerprint import AcousticReference, FingerprintError
from flackey.lossless import LosslessFile
from flackey.models import RequestKind, RequestState
from flackey.picked import add_pick, from_json, owned_copy, read_typed, to_json
from flackey.reference import PreviewLookup, preview_reference
from flackey.store import Store
from flackey.worker.records import query_candidate
from tests.appclient import AppClient
from tests.test_name_search import FakeProvider as SearchProvider
from tests.test_name_search import make as make_app
from tests.test_worker_lossless import FakeDetector, _flac, lenv, lf, make  # noqa: F401 -- lenv is a fixture

ARTIST, TITLE = "Hallucinogen", "LSD"
REF = AcousticReference("deezer", "6025986", [[1, 2, 3]], [1, 2, 3], 0.0, 30.0)
FOUND = PreviewLookup(REF, "deezer:6025986")
NONE = PreviewLookup(None, "deezer has no previewable record for 'Hallucinogen LSD'")
DOWN = PreviewLookup(None, "deezer search failed: ConnectError", unavailable=True)


# -- what is stored ---------------------------------------------------------------------------------------

def test_a_picked_file_survives_the_database_whatever_its_name(tmp_path):
    path = "Müsic\\\udc80x\\..\\שיר 'a\";DROP.flac"
    store = Store(tmp_path / "t.sqlite")
    rid, new = add_pick(store, lf("peer \udcff", path=path), read_typed(ARTIST, TITLE, ""))
    again = from_json(Store(tmp_path / "t.sqlite").picked_file(rid))
    assert new and (again.username, again.path, again.size) == ("peer \udcff", path, 320_000)
    req = store.get_request(rid)
    assert (req.kind, req.state) == (RequestKind.TEXT, RequestState.QUEUED)
    assert (req.query_artist, req.query_title, req.query_version, req.query_duration_s) == (ARTIST, TITLE, None, 3)
    assert not hasattr(req, "picked_file")            # worker-only: never in the queue the page reads


@pytest.mark.parametrize("bad", ["", "[]", "{", json.dumps({"path": "a.flac"}),
                                 to_json(lf()).replace('"flac"', '"../../x"'),
                                 to_json(lf()).replace("320000", '"big"')])
def test_a_stored_file_that_does_not_read_back_is_refused(bad):
    with pytest.raises(ValueError):
        from_json(bad)


def test_the_column_is_added_to_an_older_database_and_is_empty_there(tmp_path):
    store = Store(tmp_path / "t.sqlite")
    old = store.add_request("x", RequestKind.TEXT)
    store.conn.execute("ALTER TABLE requests DROP COLUMN picked_file")
    store.conn.commit()
    store = Store(tmp_path / "t.sqlite")
    assert store.picked_file(old) is None
    col = next(c for c in store.conn.execute("PRAGMA table_info(requests)") if c["name"] == "picked_file")
    assert (col["notnull"], col["dflt_value"]) == (0, None)


def test_the_same_file_twice_is_one_request_until_that_one_is_over(tmp_path):
    store = Store(tmp_path / "t.sqlite")
    q = read_typed(ARTIST, TITLE, "")
    rid, new = add_pick(store, lf(), q)
    # a later search reports the sharer's queue and speed anew: still the same file
    assert (rid, False) == add_pick(store, lf(queue_length=9, upload_speed_bps=5, has_free_slot=False), q)
    assert add_pick(store, lf("someone else"), q)[1]
    store.set_state(rid, RequestState.ERROR)
    again, new = add_pick(store, lf(), q)
    assert new and again != rid
    store.set_state(again, RequestState.REJECTED)
    held = store.add_rejection(again, "r", None, None, None, audio_path=tmp_path / "held.flac")
    assert add_pick(store, lf(), q) == (again, False)            # kept aside: that one is waiting for an answer
    store.clear_rejection_audio(held)
    assert add_pick(store, lf(), q)[1]


# -- the typed name ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("typed,want", [
    ((" Hallucinogen ", "LSD\n", ""), ("Hallucinogen", "LSD", None)),
    (("Hallucinogen", "LSD (Extended Mix)", ""), ("Hallucinogen", "LSD", "Extended Mix")),
    (("Hallucinogen", "LSD (Extended Mix)", "Live"), ("Hallucinogen", "LSD (Extended Mix)", "Live")),
    (("A", "B", "(Dub Mix)"), ("A", "B", "Dub Mix")),
    (("A", "B", "Original Mix"), ("A", "B", "Original Mix")),
    (("A", "B", "Original Extended Mix"), ("A", "B", "Extended Mix")),     # "original" would hide the version
    (("עומר אדם", "תל אביב", "רמיקס"), ("עומר אדם", "תל אביב", "רמיקס")),
    (("A\x00\u202eB", "C\ud800", ""), ("AB", "C", None)),
])
def test_the_typed_name_is_cleaned_and_its_version_kept(typed, want):
    q = read_typed(*typed)
    assert (q.artist, q.title, q.version) == want


@pytest.mark.parametrize("typed,problem", [
    (("", "LSD", ""), "missing_name"), (("Hallucinogen", " - ", ""), "missing_name"),
    (("a" * 201, "b", ""), "too_long"), (("a", "b", "v" * 201), "too_long")])
def test_a_name_that_cannot_be_filed_is_refused(typed, problem):
    with pytest.raises(ValueError, match=problem):
        read_typed(*typed)


# -- the duplicate check ----------------------------------------------------------------------------------

def own(store, tmp_path, artist=ARTIST, title=TITLE, mix="Original Mix", duration=3) -> int:
    path = tmp_path / f"{store.conn.total_changes}.aiff"
    path.write_bytes(b"x")
    return store.add_track(path=path, fmt="aiff", bitrate_kbps=1411, cutoff_hz=22050, file_size=1, artist=artist,
                           title=title, mix_name=mix, duration_s=duration, isrc=None,
                           catalog_track_id=None, request_id=None)


@pytest.mark.parametrize("have,typed,length,same", [
    ({}, (ARTIST, "lsd", ""), 5, True),
    ({}, (ARTIST, "LSD", "Extended Mix"), 3, False),
    ({}, (ARTIST, "LSD", ""), 60, False),
    ({"mix": "Extended Mix"}, (ARTIST, "LSD", "Extended"), 3, True),
    ({"mix": "Ace Remix"}, (ARTIST, "LSD", "Axe Remix"), 3, False),
    ({"artist": "עומר אדם", "title": "שיר"}, ("אייל גולן", "אחר", ""), 3, False),
    ({"artist": "עומר אדם", "title": "שיר"}, ("עומר אדם", "שיר", ""), 3, True),
    ({"artist": "עומר אדם", "title": "שיר"}, ("עומר אדם", "שיר", "רמיקס"), 3, False),
])
def test_only_the_same_track_version_and_length_is_a_duplicate(tmp_path, have, typed, length, same):
    store = Store(tmp_path / "t.sqlite")
    tid = own(store, tmp_path, **have)
    dup = owned_copy(store, read_typed(*typed), length, None)
    assert (dup and dup.id) == (tid if same else None)


# -- the endpoint -----------------------------------------------------------------------------------------

def searched(tmp_path, *files):
    app, store = make_app(tmp_path, SearchProvider(list(files) or [lf()]))
    client = AppClient(app)
    ref = client.post("/api/search", json={"text": "hallucinogen lsd"}).json()["results"][0]["ref"]
    return client, store, {"ref": ref, "artist": ARTIST, "title": TITLE, "version": "Extended Mix"}


def test_picking_a_result_queues_that_very_file_once(tmp_path):
    client, store, body = searched(tmp_path)
    r = client.post("/api/search/pick", json=body)
    rid = r.json()["request_id"]
    assert (r.status_code, r.json()) == (200, {"status": "added", "request_id": rid})
    assert client.post("/api/search/pick", json=body).json() == {"status": "already_added", "request_id": rid}
    assert len(store.list_requests()) == 1 and from_json(store.picked_file(rid)).path == lf().path
    row = client.get(f"/api/requests/{rid}").json()
    assert row["request"]["raw_text"] == "Hallucinogen - LSD (Extended Mix)"
    assert row["picked"] == {"filename": lf().name, "folder": "Void", "extension": "flac", "size": 320_000,
                             "length_s": 3, "sample_rate": 44100, "bit_depth": 16}


def test_an_ordinary_request_has_no_picked_file(tmp_path):
    client, store, _ = searched(tmp_path)
    assert client.get(f"/api/requests/{store.add_request('x', RequestKind.TEXT)}").json()["picked"] is None


def test_a_name_no_page_could_show_does_not_break_the_queue(tmp_path):
    client, _, body = searched(tmp_path, lf(path="x\\bad \ud800 na\u202eme.flac"))
    client.post("/api/search/pick", json=body)
    assert client.get("/api/queue").json()[0]["picked"]["filename"] == "bad ? name.flac"


@pytest.mark.parametrize("change,code,status", [
    ({"ref": "gone"}, 410, "expired"), ({"ref": None}, 410, "expired"),
    ({"artist": " "}, 400, "missing_name"), ({"title": 5}, 400, "missing_name"),
    ({"title": "x" * 300}, 400, "too_long")])
def test_a_pick_that_cannot_start_says_why(tmp_path, change, code, status):
    client, store, body = searched(tmp_path)
    r = client.post("/api/search/pick", json={**body, **change})
    assert (r.status_code, r.json()["status"]) == (code, status) and r.json()["detail"]
    assert store.list_requests() == []


def test_a_pick_without_soulseek_says_so_and_the_route_is_guarded(tmp_path):
    app, _ = make_app(tmp_path)
    r = AppClient(app).post("/api/search/pick", json={"ref": "x", "artist": "a", "title": "b"})
    assert (r.status_code, r.json()["status"]) == (409, "not_set_up")
    assert AppClient(app).post("/api/search/pick", json={}, headers={"x-flackey-token": "no"}).status_code == 401


# -- the three answers of the recording check -------------------------------------------------------------

HIT = {"id": 6025986, "title": "LSD", "title_version": "", "duration": 406, "artist": {"name": ARTIST},
       "album": {"title": "Twisted"}, "preview": "https://cdn.test/p.mp3"}


async def look(tmp_path, *, version="", length=406):
    q = replace(read_typed(ARTIST, TITLE, version), duration_s=length)
    async with httpx.AsyncClient() as http:
        return await preview_reference(query_candidate(q, 1), http, tmp_path)


def deezer(search=None, track=None, preview=None):
    respx.get("https://api.deezer.com/search").mock(
        return_value=search or httpx.Response(200, json={"data": [HIT]}))
    respx.get("https://api.deezer.com/track/6025986").mock(return_value=track or httpx.Response(200, json=HIT))
    respx.get("https://cdn.test/p.mp3").mock(return_value=preview or httpx.Response(200, content=b"ID3" + b"\0" * 64))


@respx.mock
async def test_a_preview_of_the_same_track_version_and_length_is_the_reference(tmp_path, monkeypatch):
    monkeypatch.setattr(reference_mod, "fingerprint", lambda *a: [1, 2, 3])
    deezer()
    found = await look(tmp_path)
    assert found.reference.label == "deezer:6025986" and not found.unavailable


@respx.mock
@pytest.mark.parametrize("how,ask", [
    ({"search": httpx.Response(200, json={"data": []})}, {}),
    ({"track": httpx.Response(200, json={**HIT, "preview": ""})}, {}),
    ({}, {"version": "Extended Mix"}), ({}, {"length": 200})])
async def test_no_preview_for_this_track_is_an_answer(tmp_path, monkeypatch, how, ask):
    monkeypatch.setattr(reference_mod, "fingerprint", lambda *a: [1, 2, 3])
    deezer(**how)
    found = await look(tmp_path, **ask)
    assert found.reference is None and not found.unavailable and found.reason


@respx.mock
@pytest.mark.parametrize("how", [
    {"search": httpx.Response(503)}, {"search": httpx.Response(200, json={"error": {"message": "Quota"}})},
    {"track": httpx.Response(200, json={"error": {"message": "Quota"}})}, {"preview": httpx.Response(403)},
    {"preview": httpx.Response(200, content=b"<html>")}])
async def test_an_answer_that_did_not_come_is_not_the_same_as_no_preview(tmp_path, monkeypatch, how):
    monkeypatch.setattr(reference_mod, "fingerprint", lambda *a: [1, 2, 3])
    deezer(**how)
    found = await look(tmp_path)
    assert found.reference is None and found.unavailable


@respx.mock
async def test_a_missing_fpcalc_is_not_the_same_as_no_preview(tmp_path, monkeypatch):
    def no_tool(*a):
        raise FingerprintError("fpcalc is not installed")
    monkeypatch.setattr(reference_mod, "fingerprint", no_tool)
    deezer()
    assert (await look(tmp_path)).unavailable


# -- compatibility ----------------------------------------------------------------------------------------

def test_an_older_app_still_reads_the_row(tmp_path):
    """v0.8.8 drops columns it does not know (`store._known`), and its INSERT does not name this one."""
    store = Store(tmp_path / "t.sqlite")
    rid, _ = add_pick(store, lf(), read_typed(ARTIST, TITLE, ""))
    con = sqlite3.connect(tmp_path / "t.sqlite")
    con.execute("INSERT INTO requests (created_at, updated_at, raw_text, kind, state) VALUES ('a','a','x','text','queued')")
    kind, state = con.execute("SELECT kind, state FROM requests WHERE id=?", (rid,)).fetchone()
    assert (kind, state) == ("text", "queued")


def test_a_picked_file_is_the_file_the_provider_is_asked_for():
    f = lf("a", has_free_slot=False, queue_length=4)
    back = from_json(to_json(f))
    assert isinstance(back, LosslessFile) and (back.provider, back.name, back.folder) == ("soulseek", f.name, "Void")
