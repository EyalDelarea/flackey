"""A picked file a check doubted (`worker.held_pick`): the person listens, then keeps or discards it. Only fakes:
no Soulseek, no Deezer, no Telegram."""

import asyncio
import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from flackey.audiofile import tiny_flac_blocks
from flackey.convert import ConvertError, to_format
from flackey.fingerprint import FingerprintResult
from flackey.models import RequestKind, RequestState
from flackey.picked import held_pick, listening_copy
from flackey.store import Store
from flackey.tag import read_tags
from flackey.web import Bundles
from flackey.worker import held_pick as held_mod
from flackey.worker import picked as picked_mod
from tests.appclient import AppClient
from tests.conftest import requires_ffmpeg
from tests.test_web import make as make_web
from tests.test_worker_lossless import lenv, lf, make  # noqa: F401 -- lenv is a fixture
from tests.test_worker_picked import FOUND, MISMATCH, NONE, Env, own

FAKE, WRONG, BOTH, UNCHECKED, UNSURE = "fake", "wrong", "both", "unchecked", "unsure"


@pytest.fixture
def env(lenv, monkeypatch, tmp_path):  # noqa: F811
    e = Env(lenv, monkeypatch, tmp_path)
    monkeypatch.setattr(held_mod, "verify", e.detector)
    return e


async def hold(env, how=WRONG, **kw):
    """A picked file held for `how`; the request and its held file."""
    env.preview = NONE if how == UNCHECKED else FOUND
    if how == UNSURE:
        env.fp.result = replace(env.fp.result, score=0.824)
    elif how != WRONG:
        env.detector.refuse(env.good)
    if how in (WRONG, BOTH):
        env.fp.result = MISMATCH
    r = await env.run(**kw)
    assert r.state == RequestState.REJECTED
    return r, held_pick(env.store, r.id)


async def listen(env, r, held):
    await env.worker.heard_held_pick(r.id, held.rejection.id, 3)


def page(env, r) -> dict:
    return Bundles(env.store).request(r.id)["picked"]


@requires_ffmpeg
@pytest.mark.parametrize("how,warnings,recording", [
    (FAKE, ["quality"], "matched"), (WRONG, ["different_recording"], "mismatch"),
    (BOTH, ["quality", "different_recording"], "mismatch"),
    (UNCHECKED, ["quality", "recording_not_checked"], "not_checked")])
async def test_a_held_file_is_kept_after_listening_and_says_so(env, how, warnings, recording):
    r, held = await hold(env, how, version="Extended Mix")
    assert page(env, r)["held"] == {"rejection_id": held.rejection.id, "warnings": warnings, "listened": False,
                                    "audio": f"/api/rejections/{held.rejection.id}/audio"}
    with pytest.raises(ValueError, match="Listen to the file first"):
        await env.worker.accept_rejection(r.id)
    await listen(env, r, held)
    assert page(env, r)["held"]["listened"] is True
    env.lookup.asked.clear()

    done = await env.worker.accept_rejection(r.id)
    assert done.state == RequestState.DONE
    assert env.library() == ["Hallucinogen/Hallucinogen - LSD (Extended Mix).aiff"]     # the chosen format
    ev, tags = env.evidence(done), read_tags(env.store.get_track(done.track_id).path)
    assert (ev["picked"]["recording"], ev["picked"]["kept_by"]) == (recording, "owner")
    assert ("quality_check" in ev) == (how != WRONG) and ev["source"]["source_fmt"] == "flac"
    assert ev.get("recording_match", {}).get("status") == {"matched": "matched", "mismatch": "failed"}.get(recording)
    # catalogue details only where the recording matched
    assert bool(env.lookup.asked) == bool(env.covers) == bool(tags.get("label")) == (recording == "matched")
    assert not held.path.exists() and page(env, done)["held"] is None
    assert not list(env.settings.tmp_dir.iterdir()) and env.provider.downloaded == ["a"]


@requires_ffmpeg
@pytest.mark.parametrize("how,unclear,said", [
    (FAKE, False, "kept by you, quality in doubt"),
    (WRONG, False, "kept by you, looked like a different recording"),
    (WRONG, True, "kept by you, looked like a different recording, quality in doubt"),
    (BOTH, False, "kept by you, looked like a different recording, quality in doubt"),
    (UNCHECKED, False, "kept by you, recording not checked, quality in doubt"),
    (UNSURE, False, "kept by you, recording not checked")])
async def test_the_files_own_comment_never_says_verified(env, how, unclear, said):
    if unclear:
        env.detector.unverify(env.good)
    r, held = await hold(env, how)
    assert ("quality" in held.warnings) == ("quality in doubt" in said)      # every warning that applies
    assert ("different_recording" in held.warnings) == ("different" in said)
    assert ("recording_not_checked" in held.warnings) == ("not checked" in said)
    await listen(env, r, held)
    done = await env.worker.accept_rejection(r.id)
    comment = read_tags(env.store.get_track(done.track_id).path)["comment"]
    assert comment.startswith(f"flackey: unverified aiff, {said} · "), comment
    assert not env.lookup.asked or how == FAKE


@requires_ffmpeg
@pytest.mark.parametrize("score,recording", [(0.80, "mismatch"), (0.89, "mismatch"), (0.90, "matched")])
async def test_keeping_a_different_recording_makes_it_a_match_only_at_the_full_mark(env, score, recording):
    matched = replace(env.fp.result, score=score)
    r, held = await hold(env, WRONG)
    await listen(env, r, held)
    env.fp.result = matched
    done = await env.worker.accept_rejection(r.id)
    ev, tags = env.evidence(done), read_tags(env.store.get_track(done.track_id).path)
    assert ev["picked"] == {"recording": recording, "kept_by": "owner"}
    assert ev["recording_match"]["status"] == ("matched" if recording == "matched" else "failed")
    assert bool(env.lookup.asked) == bool(env.covers) == bool(tags["label"]) == (recording == "matched")
    assert ("looked like a different recording" in tags["comment"]) == (recording == "mismatch")


@requires_ffmpeg
async def test_a_match_that_is_no_longer_sure_is_a_new_warning(env):
    r, held = await hold(env, FAKE)
    await listen(env, r, held)
    env.fp.result = replace(env.fp.result, score=0.80)
    with pytest.raises(ValueError, match="new warning"):
        await env.worker.accept_rejection(r.id)
    now = page(env, r)["held"]
    assert (now["warnings"], now["listened"]) == (["quality", "recording_not_checked"], False)
    await listen(env, r, held)
    done = await env.worker.accept_rejection(r.id)
    assert env.evidence(done)["picked"]["recording"] == "not_checked" and env.lookup.asked == []


@requires_ffmpeg
async def test_an_unchecked_file_of_unclear_quality_says_both(env):
    env.preview = NONE
    env.detector.unverify(env.good)
    r = await env.run()
    comment = read_tags(env.store.get_track(r.track_id).path)["comment"]
    assert comment.startswith("flackey: unverified aiff, chosen by you, recording not checked, quality in doubt · ")


@requires_ffmpeg
async def test_a_vanished_held_file_does_not_block_a_new_pick(env):
    r, held = await hold(env)
    assert env.pick() == r.id
    held.path.unlink()
    fresh = env.pick()
    assert fresh != r.id and env.store.get_request(fresh).state == RequestState.QUEUED
    assert env.pick() == fresh


@requires_ffmpeg
async def test_only_three_seconds_of_that_very_file_count(env):
    r, held = await hold(env)
    for rejection_id, seconds in [(held.rejection.id, 2.9), (held.rejection.id, True), (held.rejection.id, "3"),
                                  (held.rejection.id, None), (held.rejection.id, float("nan")),
                                  (held.rejection.id + 1, 30), (None, 30)]:
        with pytest.raises(ValueError):
            await env.worker.heard_held_pick(r.id, rejection_id, seconds)
    assert held_pick(env.store, r.id).listened is False


@requires_ffmpeg
async def test_discarding_deletes_that_file_only(env, tmp_path):
    own(env.store, tmp_path, title="Another")
    r, held = await hold(env)
    beside = env.settings.rejected_dir / "req999-1.flac"
    beside.write_bytes(b"theirs")
    with pytest.raises(ValueError):
        await env.worker.discard_held_pick(r.id, held.rejection.id + 1)
    assert held.path.exists()
    after = await env.worker.discard_held_pick(r.id, held.rejection.id)
    assert after.state == RequestState.REJECTED and not held.path.exists() and beside.exists()
    assert page(env, r)["held"] is None and page(env, r)["discarded"] is True
    assert len(env.store.list_tracks()) == 1
    for again in (env.worker.discard_held_pick(r.id, held.rejection.id), env.worker.accept_rejection(r.id)):
        with pytest.raises(ValueError, match="isn't here any more"):
            await again
    assert env.pick() != r.id                      # the same file can be picked again


@requires_ffmpeg
async def test_a_file_that_cannot_be_deleted_stays_to_decide_on(env, monkeypatch):
    r, held = await hold(env)

    def busy(self, missing_ok=False):
        raise PermissionError("in use")

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", busy)
        with pytest.raises(ValueError, match="Stop playing"):
            await env.worker.discard_held_pick(r.id, held.rejection.id)
    assert page(env, r)["held"] and held.path.exists()


@requires_ffmpeg
async def test_a_kept_file_whose_held_copy_is_in_use_is_cleaned_up_later(env, monkeypatch):
    r, held = await hold(env)
    await listen(env, r, held)
    with monkeypatch.context() as m:
        m.setattr(env.worker, "_delete_held", lambda path: False)
        assert (await env.worker.accept_rejection(r.id)).state == RequestState.DONE
    assert held.path.exists()
    env.worker._drop_decided()
    assert not held.path.exists() and len(env.library()) == 1


@requires_ffmpeg
async def test_a_row_can_never_make_discard_delete_a_file_elsewhere(env, tmp_path):
    r, held = await hold(env)
    precious = tmp_path / "precious.flac"
    precious.write_bytes(b"mine")
    env.store.conn.execute("UPDATE rejections SET audio_path=?",
                           (str(env.settings.rejected_dir / ".." / ".." / "precious.flac"),))
    with pytest.raises(ValueError):
        await env.worker.discard_held_pick(r.id, held.rejection.id)
    assert precious.read_bytes() == b"mine"


@requires_ffmpeg
async def test_keeping_never_touches_a_file_already_in_the_library(env, tmp_path):
    r, held = await hold(env)
    await listen(env, r, held)
    there = env.settings.library_root / "Hallucinogen" / "Hallucinogen - LSD.aiff"
    there.parent.mkdir(parents=True)
    there.write_bytes(b"mine")
    with pytest.raises(ValueError, match="already has this track"):
        await env.worker.accept_rejection(r.id)
    assert there.read_bytes() == b"mine" and held.path.exists() and page(env, r)["held"]["listened"]


@requires_ffmpeg
async def test_a_file_that_takes_the_place_while_keeping_is_never_touched(env, monkeypatch):
    r, held = await hold(env)
    await listen(env, r, held)
    there = env.settings.library_root / "Hallucinogen" / "Hallucinogen - LSD.aiff"
    real = picked_mod.write_tags

    def slow(*a, **kw):
        there.parent.mkdir(parents=True)
        there.write_bytes(b"mine")
        return real(*a, **kw)

    monkeypatch.setattr(picked_mod, "write_tags", slow)
    with pytest.raises(ValueError, match="already has this track"):
        await env.worker.accept_rejection(r.id)
    assert there.read_bytes() == b"mine" and held.path.exists()
    assert env.store.get_request(r.id).track_id is None and page(env, r)["held"]


@requires_ffmpeg
@pytest.mark.parametrize("error,words", [(ConvertError("x"), "Try again"), (OSError("full"), "free space")])
async def test_a_keep_that_fails_leaves_the_file_and_the_choice(env, monkeypatch, error, words):
    r, held = await hold(env)
    await listen(env, r, held)

    async def fail(checked):
        raise error

    with monkeypatch.context() as m:
        m.setattr(env.worker, "_convert_picked", fail)
        with pytest.raises(ValueError, match=words):
            await env.worker.accept_rejection(r.id)
    assert held.path.read_bytes() == env.good.read_bytes() and env.library() == []
    assert not list(env.settings.tmp_dir.iterdir()) and page(env, r)["held"]["listened"]
    assert (await env.worker.accept_rejection(r.id)).state == RequestState.DONE


@requires_ffmpeg
async def test_a_check_that_cannot_run_files_nothing(env):
    r, held = await hold(env)
    await listen(env, r, held)
    env.fp.result = FingerprintResult("skipped", None, None, "fpcalc is not installed")
    with pytest.raises(ValueError, match="couldn't be checked right now"):
        await env.worker.accept_rejection(r.id)
    assert held.path.exists() and env.library() == []


@requires_ffmpeg
async def test_a_new_warning_is_shown_before_the_file_can_be_kept(env):
    r, held = await hold(env, FAKE)
    await listen(env, r, held)
    env.fp.result = MISMATCH
    with pytest.raises(ValueError, match="new warning"):
        await env.worker.accept_rejection(r.id)
    now = page(env, r)["held"]
    assert (now["warnings"], now["listened"]) == (["quality", "different_recording"], False)
    await listen(env, r, held)
    assert (await env.worker.accept_rejection(r.id)).state == RequestState.DONE


@requires_ffmpeg
async def test_a_second_press_and_a_discard_during_the_first_do_nothing(env, monkeypatch):
    r, held = await hold(env)
    await listen(env, r, held)
    going, go = asyncio.Event(), asyncio.Event()
    real = env.worker._convert_picked

    async def slow(checked):
        going.set()
        await go.wait()
        return await real(checked)

    monkeypatch.setattr(env.worker, "_convert_picked", slow)
    first = asyncio.create_task(env.worker.accept_rejection(r.id))
    await going.wait()
    for other in (env.worker.accept_rejection(r.id), env.worker.discard_held_pick(r.id, held.rejection.id)):
        with pytest.raises(ValueError, match="already being added"):
            await other
    go.set()
    assert (await first).state == RequestState.DONE and len(env.library()) == 1


@requires_ffmpeg
async def test_a_held_file_survives_a_restart_even_in_the_middle_of_keeping(env):
    r, held = await hold(env)
    await listen(env, r, held)
    env.store.set_state(r.id, RequestState.FILING)
    store = Store(env.settings.db_path)
    store.reset_inflight()
    worker = make((env.settings, store, *env.lenv[2:]), source=env.source)
    again = await worker.process(r.id)
    assert again.state == RequestState.REJECTED and env.provider.downloaded == ["a"]
    assert held_pick(store, r.id).listened and held.path.exists()
    assert (await worker.accept_rejection(r.id)).state == RequestState.DONE


@requires_ffmpeg
async def test_a_kept_file_waits_for_the_drive_like_any_other(env, monkeypatch):
    from flackey.worker import filing as filing_mod
    r, held = await hold(env)
    await listen(env, r, held)
    away = {"drive": "MUSIC"}

    async def missing(path, timeout=5):
        return away["drive"]

    monkeypatch.setattr(filing_mod, "missing_drive_soon", missing)
    assert (await env.worker.accept_rejection(r.id)).state == RequestState.WAITING_FOR_DRIVE
    away["drive"] = None
    assert await env.worker.file_waiting() == 1
    assert env.evidence(env.store.get_request(r.id))["picked"] == {"recording": "mismatch", "kept_by": "owner"}


@requires_ffmpeg
async def test_an_aiff_is_held_as_flac_so_every_window_can_play_it(env, tmp_path):
    src = tmp_path / "a.flac"
    shutil.copy(env.good, src)
    env.provider.audio["a"] = to_format(src, "aiff", 16)
    r, held = await hold(env, file=lf(extension="aiff", path="V\\a.aiff"))
    assert held.path.suffix == ".flac"
    await listen(env, r, held)
    done = await env.worker.accept_rejection(r.id)
    assert env.store.get_track(done.track_id).source_fmt == "aiff" and len(env.library()) == 1


# -- a file the app's window can't play -------------------------------------------------------------------
#
# `ffmpeg -i a.mp3 b.flac`, the usual fake lossless file, writes blocks of 47 samples with ffmpeg 9.1, and the Mac
# window (WebKit) won't decode them. Other versions may write ordinary blocks, so these tests ask for 47.

def tiny_blocks(env, tmp_path, bits=16) -> Path:
    made = tmp_path / "tiny.flac"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(env.good), "-sample_fmt", "s16" if bits == 16 else "s32",
                    "-c:a", "flac", "-frame_size", "47", str(made)], check=True)
    assert tiny_flac_blocks(made)
    env.provider.audio["a"] = env.good = made
    return made


def samples(path: Path) -> bytes:
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "s32le", "-"], capture_output=True,
                          check=True).stdout


@requires_ffmpeg
@pytest.mark.parametrize("bits", [16, 24])
async def test_a_file_the_window_cannot_play_gets_a_copy_to_listen_to(env, tmp_path, monkeypatch, bits):
    original = tiny_blocks(env, tmp_path, bits).read_bytes()
    r, held = await hold(env, FAKE)
    copy = listening_copy(held.path)
    assert held.path.read_bytes() == original and copy.parent == held.path.parent
    assert not tiny_flac_blocks(copy) and samples(copy) == samples(held.path)
    await listen(env, r, held)
    checked = []
    real = env.worker._compare_picked

    def compare(path, reference):
        checked.append(path.read_bytes())
        return real(path, reference)

    monkeypatch.setattr(env.worker, "_compare_picked", compare)
    done = await env.worker.accept_rejection(r.id)
    assert done.state == RequestState.DONE and checked == [original]           # never the copy
    assert not list(env.settings.rejected_dir.iterdir())


@requires_ffmpeg
async def test_an_ordinary_file_gets_no_copy(env):
    _, held = await hold(env, FAKE)
    assert list(env.settings.rejected_dir.iterdir()) == [held.path]


@requires_ffmpeg
async def test_the_copy_goes_when_the_file_is_discarded(env, tmp_path):
    tiny_blocks(env, tmp_path)
    r, held = await hold(env)
    beside = env.settings.rejected_dir / "req999-1.listen.flac"
    beside.write_bytes(b"another file's")
    await env.worker.discard_held_pick(r.id, held.rejection.id)
    assert list(env.settings.rejected_dir.iterdir()) == [beside]


@requires_ffmpeg
async def test_a_copy_still_playing_when_the_file_is_kept_is_cleaned_up_later(env, tmp_path, monkeypatch):
    tiny_blocks(env, tmp_path)
    r, held = await hold(env)
    await listen(env, r, held)
    copy, real = listening_copy(held.path), Path.unlink

    def busy(self, missing_ok=False):
        if self == copy:
            raise PermissionError("in use")
        real(self, missing_ok=missing_ok)

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", busy)
        assert (await env.worker.accept_rejection(r.id)).state == RequestState.DONE
    assert copy.exists()
    env.worker._drop_decided()
    assert not list(env.settings.rejected_dir.iterdir()) and len(env.library()) == 1


@requires_ffmpeg
@pytest.mark.parametrize("how", ["ffmpeg", "short", "place"])
async def test_a_copy_that_cannot_be_made_is_said_plainly(env, tmp_path, monkeypatch, how):
    tiny_blocks(env, tmp_path)
    env.fp.result = MISMATCH
    if how == "ffmpeg":
        def fail(src):
            raise ConvertError("disk full")
        monkeypatch.setattr(picked_mod, "ordinary_flac", fail)
    elif how == "short":
        real = picked_mod.probe
        monkeypatch.setattr(picked_mod, "probe", lambda p: replace(real(p), duration_s=1) if ".listen" in p.name
                            else real(p))
    else:
        real_move = shutil.move

        def move(src, dst):
            if ".listen" in str(dst):
                raise OSError("disk full")
            return real_move(src, dst)
        monkeypatch.setattr(shutil, "move", move)
    r = await env.run()
    assert r.state == RequestState.ERROR and "couldn't make a copy the app can play" in r.error_message
    assert not list(env.settings.rejected_dir.glob("*")) and env.library() == []


# -- the routes -------------------------------------------------------------------------------------------

def held_row(store, settings, *, picked=True, name="held.flac"):
    settings.rejected_dir.mkdir(parents=True, exist_ok=True)
    path = settings.rejected_dir / name
    path.write_bytes(b"fLaC")
    from flackey.picked import to_json
    rid = store.add_request("a - b", RequestKind.TEXT, picked_file=to_json(lf()) if picked else None)
    store.set_state(rid, RequestState.REJECTED)
    rj = store.add_rejection(rid, "r", 900, None, None, kind="different_recording", audio_path=path,
                             analysis={"picked": {"warnings": ["recording"], "recording": "mismatch"}} if picked else None)
    return rid, rj, path


def test_the_page_plays_marks_and_discards_a_held_file(tmp_path):
    app, store, settings = make_web(tmp_path)
    c = AppClient(app)
    rid, rj, path = held_row(store, settings)
    held = c.get(f"/api/requests/{rid}").json()["picked"]["held"]
    assert held["warnings"] == ["different_recording"] and c.get(held["audio"]).content == b"fLaC"
    r = c.post(f"/api/requests/{rid}/accept")
    assert (r.status_code, r.json()["detail"]) == (400, "Listen to the file first, then you can keep it.")
    assert c.post(f"/api/requests/{rid}/held/listened", json={"rejection_id": rj, "seconds": 1}).status_code == 400
    assert c.post(f"/api/requests/{rid}/held/listened", json={"rejection_id": rj, "seconds": 3}).status_code == 200
    assert c.get(f"/api/requests/{rid}").json()["picked"]["held"]["listened"] is True
    assert c.post(f"/api/requests/{rid}/held/discard", json={}).status_code == 400 and path.exists()
    assert c.post(f"/api/requests/{rid}/held/discard", json={"rejection_id": rj}).status_code == 200
    assert not path.exists() and c.post("/api/requests/999/held/discard", json={}).status_code == 404


def test_the_page_plays_the_copy_and_removing_the_row_deletes_both(tmp_path):
    app, store, settings = make_web(tmp_path)
    c = AppClient(app)
    rid, rj, path = held_row(store, settings)
    copy = listening_copy(path)
    copy.write_bytes(b"fLaC to listen to")
    r = c.get(f"/api/rejections/{rj}/audio")
    assert (r.content, r.headers["content-type"]) == (b"fLaC to listen to", "audio/flac")
    path.unlink()
    assert c.get(f"/api/rejections/{rj}/audio").status_code == 404           # it is only ever that file's copy
    path.write_bytes(b"fLaC")
    assert c.delete(f"/api/requests/{rid}").status_code == 200 and not path.exists() and not copy.exists()


def test_clearing_the_failed_list_leaves_undecided_files_alone(tmp_path):
    app, store, settings = make_web(tmp_path)
    c = AppClient(app)
    rid, _, path = held_row(store, settings)
    link, _, other = held_row(store, settings, picked=False, name="link.flac")      # as before: it goes
    gone, _, lost = held_row(store, settings, name="lost.flac")
    lost.unlink()                                                                    # nothing left to decide on
    assert c.post("/api/requests/clear-failed").json() == {"removed": [link, gone]}
    assert path.exists() and not other.exists() and store.get_rejection_for_request(rid)
    assert c.post("/api/requests/export-missing").status_code == 409
    assert c.delete(f"/api/requests/{rid}").status_code == 200 and not path.exists()     # the person's own choice


def test_an_undecided_file_is_listed_however_old_it_is(tmp_path, monkeypatch):
    from flackey.web import requests as routes
    app, store, settings = make_web(tmp_path)
    monkeypatch.setattr(routes, "RECENT", 1)
    rid, _, _ = held_row(store, settings)
    for _ in range(2):
        store.set_state(store.add_request("q", RequestKind.TEXT), RequestState.DONE)
    assert rid in [b["request"]["id"] for b in AppClient(app).get("/api/queue").json()]


def test_a_held_file_of_a_link_download_has_no_part_in_this(tmp_path):
    app, store, settings = make_web(tmp_path)
    c = AppClient(app)
    rid, rj, path = held_row(store, settings, picked=False)
    for what in ("listened", "discard"):
        assert c.post(f"/api/requests/{rid}/held/{what}", json={"rejection_id": rj, "seconds": 9}).status_code == 400
    assert path.exists() and c.get(f"/api/requests/{rid}").json()["picked"] is None
    assert json.loads(store.get_rejection(rj).analysis or "null") is None
