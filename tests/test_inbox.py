from pathlib import Path

import pytest

from flackey.config import Settings
from flackey.identify import UnsupportedLink
from flackey.inbox import (
    NOT_A_LINK,
    SPOTIFY_FAIL,
    SPOTIFY_UNREACHABLE,
    UNSUPPORTED,
    YT_FAIL,
    YT_PLAYLIST_GONE,
    YT_UNAVAILABLE,
    YT_UNREACHABLE,
    BadLink,
    Inbox,
)
from flackey.models import RequestKind, RequestState
from flackey.spotify import SpotifyError, SpotifyPlaylist, SpotifyTrack
from flackey.store import Store
from flackey.youtube import YouTubeEntry, YouTubeError


@pytest.fixture
def inbox(tmp_path: Path):
    settings = Settings(_env_file=None, telegram_api_id=1, telegram_api_hash="h",
                        library_root=tmp_path / "lib", data_dir=tmp_path / "data")
    store = Store(settings.db_path)

    async def fake_youtube(url: str):
        if "bad" in url:
            raise YouTubeError("boom")
        if "offline" in url:
            raise YouTubeError("Connection refused", network=True)
        if "removed" in url:
            raise YouTubeError("ERROR: [youtube] removed: Video unavailable", unavailable=True)
        if "list=PLdeleted" in url:
            raise YouTubeError("ERROR: [youtube:tab] PLdeleted: YouTube said: The playlist does not exist.",
                               unavailable=True)
        if "gone" in url:
            return "Deleted video", []
        if "list=" in url:
            return "Goa Set", [
                YouTubeEntry("https://www.youtube.com/watch?v=a", "Astral Projection - Into The Void (Official)", "AP", 442),
                YouTubeEntry("https://www.youtube.com/watch?v=b", "X - Y", "X", 300),
            ]
        return "Astral Projection - Into The Void", [
            YouTubeEntry(url, "Astral Projection - Into The Void", "Astral Projection - Topic", 442)]

    async def fake_spotify(url: str):
        if "bad" in url:
            raise SpotifyError("boom")
        if "offline" in url:
            raise SpotifyError("ConnectError", network=True)
        return SpotifyTrack("11dFghVXANMlKmJXsNCbNl", "Cut To The Feeling", "Carly Rae Jepsen", 208,
                            "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl")

    async def fake_spotify_playlist(url: str):
        if "bad" in url:
            raise SpotifyError("boom")
        if "offline" in url:
            raise SpotifyError("ConnectError", network=True)
        return SpotifyPlaylist("pl1", "Spotify Set", [
            SpotifyTrack("a", "Into The Void", "Astral Projection", 442, "https://open.spotify.com/track/a"),
            SpotifyTrack("b", "Y", "X", 300, "https://open.spotify.com/track/b"),
        ], "https://open.spotify.com/playlist/pl1")

    return Inbox(store, youtube=fake_youtube, spotify_track=fake_spotify,
                 spotify_playlist=fake_spotify_playlist), store


async def test_plain_text_is_a_bad_link(inbox):
    ib, store = inbox
    with pytest.raises(BadLink, match=NOT_A_LINK):
        await ib.submit("Astral Projection - Into the Void")
    assert store.list_requests() == []


@pytest.mark.parametrize("link,kind", [
    ("https://soundcloud.com/artist/track", UnsupportedLink.SOUNDCLOUD_TRACK),
    ("m.soundcloud.com/artist/sets/a-set", UnsupportedLink.SOUNDCLOUD_PLAYLIST),
    ("https://on.soundcloud.com/AbC123", UnsupportedLink.SOUNDCLOUD),
    ("youtube.com/watch?v=abc", UnsupportedLink.NO_SCHEME),
    ("https://open.spotify.com/album/1", UnsupportedLink.OTHER),
    ("artist.bandcamp.com", UnsupportedLink.OTHER),
    ("https://[broken", UnsupportedLink.OTHER),
])
async def test_an_unsupported_link_says_what_to_paste_instead(inbox, link, kind):
    ib, store = inbox
    with pytest.raises(BadLink) as e:
        await ib.submit(link)
    assert str(e.value) == UNSUPPORTED[kind]
    assert store.list_requests() == []


def test_every_kind_of_unsupported_link_has_its_own_message():
    assert set(UNSUPPORTED) == set(UnsupportedLink)
    assert len(set(UNSUPPORTED.values())) == len(UnsupportedLink)


async def test_track_link_queues_one_request(inbox):
    ib, store = inbox
    s = await ib.submit("https://youtu.be/abc")
    assert s.summary() == "Queued" and s.total == 1 and len(s.request_ids) == 1 and s.playlist_id is None
    r = store.get_request(s.request_ids[0])
    assert r.kind == RequestKind.YT_TRACK and r.state == RequestState.QUEUED
    assert r.query_artist == "Astral Projection" and r.query_title == "Into The Void" and r.query_duration_s == 442
    assert r.source_url == "https://www.youtube.com/watch?v=abc"


async def test_the_same_track_link_twice_queues_it_once(inbox):
    """A user's list held five rows of one track, four of them parked for six hours. A second paste of a
    link that is still open answers "Already queued" and adds nothing."""
    ib, store = inbox
    first = await ib.submit("https://youtu.be/abc")
    again = await ib.submit("https://www.youtube.com/watch?v=abc")
    assert again.summary() == "Already queued" and again.request_ids == [] and again.already_queued == 1
    assert [r.id for r in store.list_requests()] == first.request_ids
    spotify = await ib.submit("https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl")
    assert (await ib.submit("https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl")).summary() == "Already queued"
    assert len(store.list_requests()) == 2 and spotify.request_ids


async def test_a_stopped_track_can_be_pasted_again(inbox):
    ib, store = inbox
    first = await ib.submit("https://youtu.be/abc")
    store.set_state(first.request_ids[0], RequestState.CANCELLED)
    again = await ib.submit("https://youtu.be/abc")
    assert again.summary() == "Queued" and again.request_ids != first.request_ids


async def test_spotify_track_link_queues_one_request(inbox):
    ib, store = inbox
    s = await ib.submit("https://open.spotify.com/intl-de/track/11dFghVXANMlKmJXsNCbNl?si=abc")
    assert s.summary() == "Queued" and s.total == 1 and len(s.request_ids) == 1 and s.playlist_id is None
    r = store.get_request(s.request_ids[0])
    assert r.kind == RequestKind.SPOTIFY_TRACK and r.state == RequestState.QUEUED
    assert r.raw_text == "Carly Rae Jepsen - Cut To The Feeling"
    assert r.query_artist == "Carly Rae Jepsen" and r.query_title == "Cut To The Feeling"
    assert r.query_duration_s == 208
    assert r.source_url == "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl"


async def test_playlist_link_queues_each_entry_and_skips_library_hits(inbox):
    ib, store = inbox
    store.add_track(path=Path("/x.mp3"), fmt="mp3", bitrate_kbps=320, cutoff_hz=20000, file_size=1,
                    artist="X", title="Y", mix_name="Original Mix", duration_s=300, isrc=None,
                    catalog_track_id=None, request_id=None)
    s = await ib.submit("https://www.youtube.com/playlist?list=PL1")
    assert s.name == "Goa Set" and s.total == 2 and s.already_in_library == 1 and len(s.request_ids) == 1
    assert s.summary() == 'Queued 1 of 2 from "Goa Set" (1 already in library)'
    assert store.get_playlist(s.playlist_id).track_ids == [1]
    again = await ib.submit("https://www.youtube.com/playlist?list=PL1")
    assert again.already_queued == 1 and again.request_ids == []
    assert again.summary() == 'Queued 0 of 2 from "Goa Set" (1 already in library, 1 already queued)'


async def test_playlist_link_reuses_previously_filed_source_url(inbox):
    ib, store = inbox
    rid = store.add_request("Astral Projection - Into The Void", RequestKind.YT_TRACK,
                            source_url="https://www.youtube.com/watch?v=a")
    tid = store.add_track(path=Path("/ap.mp3"), fmt="mp3", bitrate_kbps=320, cutoff_hz=20000, file_size=1,
                          artist="Astral Projection", title="Into The Void", mix_name="Original Mix",
                          duration_s=442, isrc=None, catalog_track_id=None, request_id=rid)
    store.update_request(rid, track_id=tid, state=RequestState.DONE)

    s = await ib.submit("https://www.youtube.com/playlist?list=PL1")

    assert s.already_in_library == 1
    assert store.get_playlist(s.playlist_id).track_ids == [tid]


async def test_reimport_retries_a_failed_playlist_request_instead_of_duplicating_it(inbox):
    ib, store = inbox
    first = await ib.submit("https://www.youtube.com/playlist?list=PL1")
    failed_id = first.request_ids[0]
    store.set_state(failed_id, RequestState.NOT_FOUND, error_message="Deezer bot was off")

    again = await ib.submit("https://www.youtube.com/playlist?list=PL1")

    assert failed_id in again.request_ids
    assert store.get_request(failed_id).state is RequestState.QUEUED
    assert len([r for r in store.list_recent_requests() if r.playlist_id == first.playlist_id]) == 2
    assert again.already_queued == 1


async def test_reimport_clears_the_stage_the_failed_run_stopped_at(inbox):
    """The re-imported row starts again from the top, so the stage its last run stopped at (issue #60) is
    no longer a fact about it -- cleared beside the attempts, the backoff and the error message."""
    ib, store = inbox
    first = await ib.submit("https://www.youtube.com/playlist?list=PL1")
    failed_id = first.request_ids[0]
    store.set_state(failed_id, RequestState.ERROR, error_message="the peers all refused")
    store.update_request(failed_id, failed_stage="download")

    await ib.submit("https://www.youtube.com/playlist?list=PL1")

    assert store.get_request(failed_id).failed_stage is None


async def test_spotify_playlist_link_queues_each_entry_and_skips_library_hits(inbox):
    ib, store = inbox
    store.add_track(path=Path("/x.mp3"), fmt="mp3", bitrate_kbps=320, cutoff_hz=20000, file_size=1,
                    artist="X", title="Y", mix_name="Original Mix", duration_s=300, isrc=None,
                    catalog_track_id=None, request_id=None)
    s = await ib.submit("https://open.spotify.com/playlist/pl1")
    assert s.name == "Spotify Set" and s.total == 2 and s.already_in_library == 1 and len(s.request_ids) == 1
    assert s.summary() == 'Queued 1 of 2 from "Spotify Set" (1 already in library)'
    assert store.get_playlist(s.playlist_id).track_ids == [1]
    r = store.get_request(s.request_ids[0])
    assert r.kind == RequestKind.SPOTIFY_TRACK
    assert r.raw_text == "Astral Projection - Into The Void"
    assert r.source_url == "https://open.spotify.com/track/a"

    again = await ib.submit("https://open.spotify.com/playlist/pl1")
    assert again.already_queued == 1 and again.request_ids == []
    assert again.summary() == 'Queued 0 of 2 from "Spotify Set" (1 already in library, 1 already queued)'


async def test_spotify_playlist_link_reuses_previously_filed_source_url(inbox):
    ib, store = inbox
    rid = store.add_request("Shpongle - StarShpongled Banner", RequestKind.SPOTIFY_TRACK,
                            source_url="https://open.spotify.com/track/a")
    tid = store.add_track(path=Path("/shpongle.aiff"), fmt="aiff", bitrate_kbps=1411, cutoff_hz=22050, file_size=1,
                          artist="Shpongle", title="Star Shpongled Banner", mix_name="Remastered",
                          duration_s=442, isrc=None, catalog_track_id=None, request_id=rid)
    store.update_request(rid, track_id=tid, state=RequestState.DONE)

    s = await ib.submit("https://open.spotify.com/playlist/pl1")

    assert s.already_in_library == 1
    assert store.get_playlist(s.playlist_id).track_ids == [tid]


async def test_spotify_reimport_retries_a_failed_request_without_adding_a_duplicate(inbox):
    ib, store = inbox
    first = await ib.submit("https://open.spotify.com/playlist/pl1")
    failed_id = first.request_ids[0]
    store.set_state(failed_id, RequestState.NOT_FOUND, error_message="no match")

    again = await ib.submit("https://open.spotify.com/playlist/pl1")

    assert failed_id in again.request_ids
    assert store.get_request(failed_id).state is RequestState.QUEUED
    assert len([r for r in store.list_recent_requests() if r.playlist_id == first.playlist_id]) == 2
    assert again.already_queued == 1


async def test_unreadable_links_are_bad_links(inbox):
    ib, store = inbox
    with pytest.raises(BadLink, match=YT_FAIL):
        await ib.submit("https://www.youtube.com/watch?v=bad")
    with pytest.raises(BadLink, match=YT_FAIL):
        await ib.submit("https://www.youtube.com/watch?v=gone")
    with pytest.raises(BadLink, match=SPOTIFY_FAIL):
        await ib.submit("https://open.spotify.com/track/bad")
    with pytest.raises(BadLink, match=SPOTIFY_FAIL):
        await ib.submit("https://open.spotify.com/playlist/bad")
    assert store.list_requests() == []


async def test_a_link_read_while_offline_blames_the_connection_not_yt_dlp(inbox):
    ib, store = inbox
    with pytest.raises(BadLink) as yt:
        await ib.submit("https://www.youtube.com/watch?v=offline")
    assert str(yt.value) == YT_UNREACHABLE and "yt-dlp" not in str(yt.value)
    for link in ("https://open.spotify.com/track/offline", "https://open.spotify.com/playlist/offline"):
        with pytest.raises(BadLink) as sp:
            await ib.submit(link)
        assert str(sp.value) == SPOTIFY_UNREACHABLE
    assert store.list_requests() == []


async def test_a_video_youtube_says_is_gone_is_called_unavailable_not_a_yt_dlp_problem(inbox):
    ib, store = inbox
    with pytest.raises(BadLink) as e:
        await ib.submit("https://www.youtube.com/watch?v=removed")
    assert str(e.value) == YT_UNAVAILABLE and "yt-dlp" not in str(e.value)
    assert store.list_requests() == []


async def test_a_playlist_youtube_says_is_gone_is_called_gone_or_private_not_a_yt_dlp_problem(inbox):
    ib, store = inbox
    with pytest.raises(BadLink) as e:
        await ib.submit("https://www.youtube.com/playlist?list=PLdeleted")
    assert str(e.value) == YT_PLAYLIST_GONE and "yt-dlp" not in str(e.value)
    assert store.list_requests() == []


async def test_a_noisy_youtube_title_keeps_its_other_readings(tmp_path: Path):
    """The readings need the uploader, which the request does not keep, so they are written at submit --
    for a single video and for each playlist entry, and only when there is more than one."""
    store = Store(tmp_path / "t.sqlite")

    async def fake_youtube(url: str):
        if "list=" in url:
            return "Set", [YouTubeEntry("https://www.youtube.com/watch?v=a", "Label - Artist - Title", "Label", 300),
                           YouTubeEntry("https://www.youtube.com/watch?v=b", "Artist - Other", "Artist", 200)]
        return "Bicep Glue", [YouTubeEntry(url, "Bicep Glue", "Ninja Tune", 269)]

    ib = Inbox(store, youtube=fake_youtube)
    [rid] = (await ib.submit("https://youtu.be/abc")).request_ids
    r = store.get_request(rid)
    assert (r.query_artist, r.query_title) == ("Ninja Tune", "Bicep Glue")        # the search is unchanged
    assert [(q.artist, q.title, q.duration_s) for q in store.get_interpretations(rid)] == [
        ("Ninja Tune", "Bicep Glue", 269), (None, "Bicep Glue", 269)]
    noisy, clean = (await ib.submit("https://www.youtube.com/playlist?list=PL9")).request_ids
    assert [(q.artist, q.title) for q in store.get_interpretations(noisy)] == [
        ("Label", "Artist - Title"), ("Artist", "Title")]
    assert store.get_interpretations(clean) == []
    assert store.conn.execute("SELECT interpretations FROM requests WHERE id=?", (clean,)).fetchone()[0] is None


async def test_a_spotify_or_topic_track_has_no_other_readings(inbox):
    ib, store = inbox
    yt = (await ib.submit("https://youtu.be/abc")).request_ids[0]           # "- Topic": the channel is the artist
    sp = (await ib.submit("https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl")).request_ids[0]
    assert store.get_interpretations(yt) == [] and store.get_interpretations(sp) == []


# ---- issue #187: preferring extended mixes ----------------------------------------------------------
def _ap(store: Store, tmp_path: Path, mix_name: str, duration_s: int, request_id: int | None = None) -> int:
    path = tmp_path / f"ap {mix_name}.aiff"
    path.write_bytes(b"x")
    return store.add_track(path=path, fmt="aiff", bitrate_kbps=1411, cutoff_hz=22050, file_size=1,
                           artist="Astral Projection", title="Into The Void", mix_name=mix_name,
                           duration_s=duration_s, isrc=None, catalog_track_id=None, request_id=request_id)


async def test_preferring_extended_the_radio_edit_in_the_library_does_not_skip_a_playlist_entry(inbox,
                                                                                                tmp_path: Path):
    ib, store = inbox
    ib.prefer_extended = lambda: True
    _ap(store, tmp_path, "Original Mix", 442)
    s = await ib.submit("https://open.spotify.com/playlist/pl1")
    # queued: the worker looks for the extended mix, and stops at the radio edit if there is none
    assert s.already_in_library == 0 and len(s.request_ids) == 2


async def test_preferring_extended_an_extended_copy_at_any_length_is_the_library_hit(inbox, tmp_path: Path):
    ib, store = inbox
    ib.prefer_extended = lambda: True
    tid = _ap(store, tmp_path, "Extended Mix", 611)
    s = await ib.submit("https://open.spotify.com/playlist/pl1")
    assert s.already_in_library == 1 and store.get_playlist(s.playlist_id).track_ids == [tid]


async def test_off_the_radio_edit_in_the_library_is_the_hit_and_an_extended_copy_is_not(inbox, tmp_path: Path):
    ib, store = inbox
    _ap(store, tmp_path, "Extended Mix", 611)
    s = await ib.submit("https://open.spotify.com/playlist/pl1")
    assert s.already_in_library == 0
    tid = _ap(store, tmp_path, "Original Mix", 442)
    s = await ib.submit("https://open.spotify.com/playlist/pl1")
    assert s.already_in_library == 1 and store.get_playlist(s.playlist_id).track_ids == [tid]


async def test_preferring_extended_a_link_filed_as_the_radio_edit_is_looked_up_again(inbox, tmp_path: Path):
    ib, store = inbox
    rid = store.add_request("Astral Projection - Into The Void", RequestKind.SPOTIFY_TRACK,
                            source_url="https://open.spotify.com/track/a")
    tid = _ap(store, tmp_path, "Original Mix", 442, rid)
    store.update_request(rid, track_id=tid, state=RequestState.DONE)
    s = await ib.submit("https://open.spotify.com/playlist/pl1")
    assert s.already_in_library == 1                              # off: as today
    ib.prefer_extended = lambda: True
    s = await ib.submit("https://open.spotify.com/playlist/pl1")
    assert s.already_in_library == 0


# ---- a library deleted on purpose is downloaded again (0.8 QA, bug 1) -------------------------------

def _reachable_root(tmp_path: Path) -> Path:
    """A library folder that is there, with something left in it: not an unplugged drive."""
    root = tmp_path / "lib"
    (root / "Kept").mkdir(parents=True)
    return root


def _filed(store: Store, url: str, path: Path) -> int:
    rid = store.add_request("Astral Projection - Into The Void", RequestKind.YT_TRACK, source_url=url)
    tid = store.add_track(path=path, fmt="flac", bitrate_kbps=900, cutoff_hz=22000, file_size=1,
                          artist="Astral Projection", title="Into The Void", mix_name="Original Mix",
                          duration_s=442, isrc=None, catalog_track_id=None, request_id=rid)
    store.update_request(rid, track_id=tid, state=RequestState.DONE)
    return tid


async def test_a_filed_link_whose_file_was_deleted_is_queued_again(inbox, tmp_path):
    ib, store = inbox
    root = _reachable_root(tmp_path)
    ib.library_root = lambda: root
    _filed(store, "https://www.youtube.com/watch?v=a", root / "Astral Projection" / "gone.flac")
    s = await ib.submit("https://www.youtube.com/playlist?list=PL1")
    assert s.already_in_library == 0 and len(s.request_ids) == 2
    assert store.list_tracks() == [] and store.get_playlist(s.playlist_id).track_ids == []


async def test_a_track_matched_by_name_whose_file_was_deleted_is_queued_again(inbox, tmp_path):
    ib, store = inbox
    root = _reachable_root(tmp_path)
    ib.library_root = lambda: root
    store.add_track(path=root / "X" / "X - Y.mp3", fmt="mp3", bitrate_kbps=320, cutoff_hz=20000, file_size=1,
                    artist="X", title="Y", mix_name="Original Mix", duration_s=300, isrc=None,
                    catalog_track_id=None, request_id=None)
    s = await ib.submit("https://www.youtube.com/playlist?list=PL1")
    assert s.already_in_library == 0 and len(s.request_ids) == 2


async def test_a_forgotten_track_behind_a_filed_request_is_queued_again(inbox, tmp_path):
    """Forgetting a track leaves the request that filed it pointing at no row: that is not a library hit,
    and no playlist entry may point at the missing row."""
    ib, store = inbox
    root = _reachable_root(tmp_path)
    ib.library_root = lambda: root
    tid = _filed(store, "https://www.youtube.com/watch?v=a", root / "gone.flac")
    store.delete_track(tid)
    s = await ib.submit("https://www.youtube.com/playlist?list=PL1")
    assert s.already_in_library == 0 and len(s.request_ids) == 2
    assert store.get_playlist(s.playlist_id).track_ids == []


async def test_a_missing_library_folder_still_counts_its_tracks_as_owned(inbox, tmp_path):
    """An unplugged drive: nothing is downloaded again into a folder that is not there."""
    ib, store = inbox
    root = tmp_path / "Volumes" / "DJ"
    ib.library_root = lambda: root
    tid = _filed(store, "https://www.youtube.com/watch?v=a", root / "gone.flac")
    s = await ib.submit("https://www.youtube.com/playlist?list=PL1")
    assert s.already_in_library == 1 and store.get_playlist(s.playlist_id).track_ids == [tid]


async def test_without_a_library_folder_to_check_a_track_still_counts_as_owned(inbox, tmp_path):
    """The CLI pastes with no library folder: a missing file then proves nothing."""
    ib, store = inbox
    tid = _filed(store, "https://www.youtube.com/watch?v=a", tmp_path / "lib" / "gone.flac")
    s = await ib.submit("https://www.youtube.com/playlist?list=PL1")
    assert s.already_in_library == 1 and store.get_playlist(s.playlist_id).track_ids == [tid]


async def test_an_older_filed_request_does_not_stand_in_for_a_forgotten_track(inbox, tmp_path):
    """Two filed requests for one link, both pointing at forgotten rows: neither is a library hit."""
    ib, store = inbox
    root = _reachable_root(tmp_path)
    ib.library_root = lambda: root
    url = "https://www.youtube.com/watch?v=a"
    store.delete_track(_filed(store, url, root / "old.flac"))
    store.delete_track(_filed(store, url, root / "new.flac"))
    s = await ib.submit("https://www.youtube.com/playlist?list=PL1")
    assert s.already_in_library == 0 and store.get_playlist(s.playlist_id).track_ids == []


async def test_a_deleted_extended_copy_is_not_owned_while_preferring_extended(inbox, tmp_path):
    ib, store = inbox
    root = _reachable_root(tmp_path)
    ib.library_root = lambda: root
    ib.prefer_extended = lambda: True
    store.add_track(path=root / "X" / "X - Y (Extended Mix).mp3", fmt="mp3", bitrate_kbps=320, cutoff_hz=20000,
                    file_size=1, artist="X", title="Y", mix_name="Extended Mix", duration_s=420, isrc=None,
                    catalog_track_id=None, request_id=None)
    s = await ib.submit("https://www.youtube.com/playlist?list=PL1")
    assert s.already_in_library == 0 and store.list_tracks() == []
