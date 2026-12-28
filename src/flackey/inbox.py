from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from .export import write_playlist
from .identify import UnsupportedLink, classify, interpretations, parse_version, unsupported_link
from .library import find_extended, present
from .models import Query, RequestKind, RequestState
from .spotify import (
    SpotifyError,
    SpotifyPlaylist,
    SpotifyTrack,
    fetch_spotify_playlist,
    fetch_spotify_track,
)
from .store import Store
from .version import split_version, wants_extended
from .youtube import YouTubeEntry, YouTubeError, fetch_youtube

log = logging.getLogger(__name__)
NOT_A_LINK = "Paste a YouTube, YouTube Music, or Spotify link."
# A link of a kind Flackey does not read. One message per kind, so each can be reworded on its own.
UNSUPPORTED = {
    UnsupportedLink.SOUNDCLOUD_TRACK: "SoundCloud links aren't supported. Paste the same track from YouTube or Spotify.",
    UnsupportedLink.SOUNDCLOUD_PLAYLIST:
        "SoundCloud playlists aren't supported. Paste the same playlist from YouTube or Spotify.",
    UnsupportedLink.SOUNDCLOUD:
        "SoundCloud links aren't supported. Paste the same track or playlist from YouTube or Spotify.",
    UnsupportedLink.NO_SCHEME: "Paste the whole link, starting with https://.",
    UnsupportedLink.OTHER:
        "That link isn't supported. Paste a track or playlist link from YouTube, YouTube Music, or Spotify.",
}
# The same for SoundCloud where the app can search Soulseek by name, which is then the shorter way
_SOUNDCLOUD_BY_NAME = "SoundCloud links aren't supported. Type the artist and track name to search Soulseek."
UNSUPPORTED_WITH_SEARCH = {
    **UNSUPPORTED,
    UnsupportedLink.SOUNDCLOUD_TRACK: _SOUNDCLOUD_BY_NAME,
    UnsupportedLink.SOUNDCLOUD: _SOUNDCLOUD_BY_NAME,
    UnsupportedLink.SOUNDCLOUD_PLAYLIST:
        "SoundCloud playlists aren't supported. Search for the tracks one by one by name, "
        "or paste the same playlist from YouTube or Spotify.",
}
YT_FAIL = "Could not read that link. yt-dlp may need an update."
SPOTIFY_FAIL = "Could not read that Spotify link."
# A link that never got as far as YouTube or Spotify says nothing about yt-dlp or the link: the fix is
# the connection, so that is what the paste bar says.
YT_UNREACHABLE = "Could not reach YouTube. Check your internet connection."
SPOTIFY_UNREACHABLE = "Could not reach Spotify. Check your internet connection."
# YouTube answered, and the answer was that the video is not there: no update of yt-dlp brings it back.
YT_UNAVAILABLE = "That video is unavailable (removed or private)."
YT_PLAYLIST_GONE = "That playlist is gone or private."


class BadLink(Exception):
    """The message is plain language, meant to be shown under the paste bar. `unsupported` is the kind of link
    it was, when it is one Flackey does not read."""

    def __init__(self, message: str, unsupported: UnsupportedLink | None = None):
        super().__init__(message)
        self.unsupported = unsupported


@dataclass
class Submission:
    name: str
    request_ids: list[int] = field(default_factory=list)
    playlist_id: int | None = None
    total: int = 0
    already_in_library: int = 0
    already_queued: int = 0

    def summary(self) -> str:
        if self.playlist_id is None:
            return "Already queued" if self.already_queued else "Queued"
        detail = [f"{self.already_in_library} already in library"]
        if self.already_queued:
            detail.append(f"{self.already_queued} already queued")
        return f'Queued {len(self.request_ids)} of {self.total} from "{self.name}" ({", ".join(detail)})'


class Inbox:
    def __init__(self, store: Store,
                 youtube: Callable[[str], Awaitable[tuple[str, list[YouTubeEntry]]]] = fetch_youtube,
                 spotify_track: Callable[[str], Awaitable[SpotifyTrack]] = fetch_spotify_track,
                 spotify_playlist: Callable[[str], Awaitable[SpotifyPlaylist]] = fetch_spotify_playlist,
                 prefer_extended: Callable[[], bool] = lambda: False,
                 library_root: Callable[[], Path | None] = lambda: None):
        self.store = store
        # Read at each paste too, since the owner can move the library. None: no exports, as in the CLI
        self.library_root = library_root
        # The setting, read at each paste: owning the radio edit is not owning the track while it is on
        self.prefer_extended = prefer_extended
        self.youtube = youtube
        self.spotify_track = spotify_track
        self.spotify_playlist = spotify_playlist

    def _queue_track(self, name: str, kind: RequestKind, url: str, query: Query,
                     readings: list[Query] | None = None) -> Submission:
        # The same link pasted again while the first is still open would be a second row racing the first
        # for the same file -- five copies of one track, four of them parked for six hours, is what a user
        # sent in. Playlists already skip these; a single paste now does too. A stopped or failed request
        # is terminal and does not count, so pasting after a Stop is still how you ask again.
        if self.store.open_request_for_url(url):
            return Submission(name=name, total=1, already_queued=1)
        rid = self.store.add_request(name, kind, source_url=url, query=query, interpretations=readings)
        return Submission(name=name, request_ids=[rid], total=1)

    def _seeks_extended(self, q: Query) -> bool:
        return self.prefer_extended() and wants_extended(q.version)

    def _owned(self, q: Query):
        """The track already filed for `q`, if any: by its version and length, or -- preferring extended
        mixes -- an extended copy at any length, since the request's length is the radio edit's (issue #187)."""
        if not (q.artist and q.title):
            return None
        if self._seeks_extended(q):
            return find_extended(self.store, q.artist, q.title, q.version or "Original Mix",
                                 library_root=self.library_root())
        # Owned means the file is still there: a library deleted on purpose is downloaded again (present
        # still counts a track as owned while the whole library folder is missing, as on an unplugged drive)
        return present(self.store, self.store.find_track_by_meta(q.artist, q.title, q.version or "Original Mix",
                                                                  q.duration_s), self.library_root())

    def _export(self, sub: Submission) -> None:
        """Write the playlist's M3U8 when tracks already in the library joined it at paste time (ENG-2).
        Nothing else would: the worker only exports after filing, so a playlist made only of owned tracks
        never got a file. Best effort -- the paste itself has worked whatever the export does."""
        root = self.library_root()
        if root is None or sub.playlist_id is None or not sub.already_in_library:
            return
        try:
            write_playlist(self.store, sub.playlist_id, root)
        except OSError as e:
            log.warning("could not write the playlist file for %s: %s", sub.name, e)

    def _add_existing_playlist_track(self, playlist_id: int, source_url: str, position: int,
                                     q: Query | None = None) -> bool:
        previous = self.store.filed_request_for_url(source_url)
        if previous is None or previous.track_id is None:
            return False
        try:
            t = self.store.get_track(previous.track_id)
        except KeyError:
            return False              # forgot since: its file was removed, so the link is downloaded again
        if present(self.store, t, self.library_root()) is None:
            return False
        if q is not None and self._seeks_extended(q) and not split_version(t.mix_name).cut:
            return False              # the link's normal version: the worker looks for its extended mix
        self.store.add_playlist_track(playlist_id, t.id, position)
        return True

    def _retry_failed_playlist_request(self, playlist_id: int, source_url: str, position: int) -> int | None:
        """Reuse this playlist position's failed request instead of growing duplicate history on re-import."""
        previous = self.store.latest_playlist_request_for_url(playlist_id, source_url)
        if previous is None or previous.state not in {RequestState.ERROR, RequestState.NOT_FOUND}:
            return None
        self.store.update_request(previous.id, state=RequestState.QUEUED, playlist_position=position,
                                  attempts=0, retry_after=None, error_message=None, flag_reason=None,
                                  failed_stage=None, lossless_retry=1, bot_outcome=None, bot_asked_at=None)
        return previous.id

    @staticmethod
    def _youtube_readings(e: YouTubeEntry) -> tuple[Query, list[Query] | None]:
        """The query to search with, and every reading of the title when it has more than one. Read here,
        once: the uploader the readings need is not stored with the request."""
        readings = interpretations(e.title, e.uploader, e.duration_s)
        return readings[0], (readings if len(readings) >= 2 else None)

    @staticmethod
    def _spotify_query(track: SpotifyTrack) -> Query:
        title, version = parse_version(track.title)
        return Query(raw=f"{track.artist} - {track.title}", artist=track.artist, title=title,
                     version=version, duration_s=track.duration_s)

    @staticmethod
    def _spotify_name(track: SpotifyTrack) -> str:
        return f"{track.artist} - {track.title}" if track.artist else track.title

    async def submit(self, text: str) -> Submission:
        kind, url = classify(text)
        if kind == RequestKind.TEXT or url is None:
            link = unsupported_link(text)
            raise BadLink(NOT_A_LINK if link is None else UNSUPPORTED[link], link)
        if kind == RequestKind.SPOTIFY_TRACK:
            try:
                track = await self.spotify_track(url)
            except SpotifyError as e:
                log.warning("Spotify failed for %s: %s", url, e)
                raise BadLink(SPOTIFY_UNREACHABLE if e.network else SPOTIFY_FAIL) from e
            return self._queue_track(self._spotify_name(track), RequestKind.SPOTIFY_TRACK, track.source_url,
                                     self._spotify_query(track))
        if kind == RequestKind.SPOTIFY_PLAYLIST:
            try:
                playlist = await self.spotify_playlist(url)
            except SpotifyError as e:
                log.warning("Spotify failed for %s: %s", url, e)
                raise BadLink(SPOTIFY_UNREACHABLE if e.network else SPOTIFY_FAIL) from e
            if not playlist.tracks:
                raise BadLink(SPOTIFY_FAIL)
            pid = self.store.upsert_playlist(playlist.source_url, playlist.title)
            sub = Submission(name=playlist.title, playlist_id=pid, total=len(playlist.tracks))
            for pos, track in enumerate(playlist.tracks, start=1):
                q = self._spotify_query(track)
                if self._add_existing_playlist_track(pid, track.source_url, pos, q):
                    sub.already_in_library += 1
                    continue
                existing = self._owned(q)
                if existing:
                    self.store.add_playlist_track(pid, existing.id, pos)
                    sub.already_in_library += 1
                    continue
                retried = self._retry_failed_playlist_request(pid, track.source_url, pos)
                if retried is not None:
                    sub.request_ids.append(retried)
                    continue
                if self.store.open_request_for_url(track.source_url):
                    sub.already_queued += 1
                    continue
                sub.request_ids.append(self.store.add_request(
                    self._spotify_name(track), RequestKind.SPOTIFY_TRACK, source_url=track.source_url, playlist_id=pid,
                    playlist_position=pos, query=q))
            self._export(sub)
            return sub
        try:
            name, entries = await self.youtube(url)
        except YouTubeError as e:
            log.warning("yt-dlp failed for %s: %s", url, e)
            gone = YT_PLAYLIST_GONE if kind == RequestKind.YT_PLAYLIST else YT_UNAVAILABLE
            raise BadLink(YT_UNREACHABLE if e.network else gone if e.unavailable else YT_FAIL) from e
        if not entries:  # deleted, private, or region-blocked video; empty playlist
            raise BadLink(YT_FAIL)
        if kind == RequestKind.YT_TRACK:
            e = entries[0]
            q, readings = self._youtube_readings(e)
            return self._queue_track(e.title, RequestKind.YT_TRACK, url, q, readings)
        pid = self.store.upsert_playlist(url, name)
        sub = Submission(name=name, playlist_id=pid, total=len(entries))
        for pos, e in enumerate(entries, start=1):
            q, readings = self._youtube_readings(e)
            if self._add_existing_playlist_track(pid, e.url, pos, q):
                sub.already_in_library += 1
                continue
            existing = self._owned(q)
            if existing:
                self.store.add_playlist_track(pid, existing.id, pos)
                sub.already_in_library += 1
                continue
            retried = self._retry_failed_playlist_request(pid, e.url, pos)
            if retried is not None:
                sub.request_ids.append(retried)
                continue
            if self.store.open_request_for_url(e.url):  # the same playlist sent twice while still in flight
                sub.already_queued += 1
                continue
            sub.request_ids.append(self.store.add_request(
                e.title, RequestKind.YT_TRACK, source_url=e.url, playlist_id=pid, playlist_position=pos, query=q,
                interpretations=readings))
        self._export(sub)
        return sub
