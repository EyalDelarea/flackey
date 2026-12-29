from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Collection
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar

from .models import (
    HELD_LOSSLESS,
    INFLIGHT_STATES,
    TERMINAL_STATES,
    Candidate,
    CatalogTrack,
    Evidence,
    LosslessAttempt,
    Playlist,
    Query,
    Rejection,
    Request,
    RequestKind,
    RequestState,
    Track,
    found_nothing,
)
from .models import norm as models_norm

log = logging.getLogger(__name__)


def _known(cls: type, d: dict) -> dict:
    """`d` cut down to the fields `cls` declares. A newer build adds columns with `_ensure_column`, and
    going back to an older build on the same profile leaves them in the file: an older dataclass handed a
    column it has never heard of fails to construct, and the whole app with it. Unknown columns are
    dropped; known ones pass through untouched."""
    names = {f.name for f in fields(cls)}
    return {k: v for k, v in d.items() if k in names}

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  raw_text TEXT NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL,
  playlist_id INTEGER, playlist_position INTEGER, source_url TEXT,
  query_artist TEXT, query_title TEXT, query_version TEXT, query_duration_s INTEGER,
  chosen_candidate_id INTEGER, catalog_track_id INTEGER, confidence INTEGER,
  flag_reason TEXT, error_message TEXT, attempts INTEGER NOT NULL DEFAULT 0, retry_after TEXT, track_id INTEGER,
  lossless_retry INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS candidates (
  id INTEGER PRIMARY KEY AUTOINCREMENT, request_id INTEGER NOT NULL, rank INTEGER NOT NULL,
  source TEXT NOT NULL, source_ref TEXT NOT NULL, artist TEXT NOT NULL, title TEXT NOT NULL,
  mix_name TEXT, duration_s INTEGER, deezer_id INTEGER, isrc TEXT, score INTEGER, catalog_track_id INTEGER,
  -- Whether Deezer has a 30 s sample for this record, so the page knows before it renders whether to draw a
  -- play control. Three states: 1 = yes, 0 = no, NULL = never resolved -- every row written before this
  -- column existed, every candidate from a source with no Deezer record, and every one whose enrichment
  -- call failed. Deliberately nullable with no DEFAULT: a default would collapse "unknown" into "no", and
  -- the page treats the two differently.
  has_preview INTEGER
);
CREATE TABLE IF NOT EXISTS catalog_tracks (
  id INTEGER PRIMARY KEY, isrc TEXT, artist TEXT NOT NULL, title TEXT NOT NULL, mix_name TEXT NOT NULL,
  label TEXT NOT NULL, genre TEXT NOT NULL, sub_genre TEXT, catalog_number TEXT, release_name TEXT,
  release_date TEXT, bpm INTEGER, key TEXT, duration_ms INTEGER, artwork_url TEXT, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tracks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT NOT NULL UNIQUE, fmt TEXT NOT NULL,
  bitrate_kbps INTEGER NOT NULL, cutoff_hz INTEGER NOT NULL, file_size INTEGER NOT NULL,
  artist TEXT NOT NULL, title TEXT NOT NULL, mix_name TEXT NOT NULL, duration_s INTEGER,
  isrc TEXT, catalog_track_id INTEGER, request_id INTEGER, added_at TEXT NOT NULL,
  verified_at TEXT, spectrogram_path TEXT,
  artist_norm TEXT NOT NULL, title_norm TEXT NOT NULL, mix_norm TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tracks_isrc ON tracks(isrc);
CREATE TABLE IF NOT EXISTS playlists (
  id INTEGER PRIMARY KEY AUTOINCREMENT, source_url TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS playlist_tracks (
  playlist_id INTEGER NOT NULL, track_id INTEGER NOT NULL, position INTEGER NOT NULL,
  PRIMARY KEY (playlist_id, track_id)
);
CREATE TABLE IF NOT EXISTS rejections (
  id INTEGER PRIMARY KEY AUTOINCREMENT, request_id INTEGER NOT NULL, reason TEXT NOT NULL,
  bitrate_kbps INTEGER, cutoff_hz INTEGER, spectrogram_path TEXT, created_at TEXT NOT NULL,
  -- What the file failed, as a value rather than as prose the page has to parse: 'quality' (the spectral
  -- check said the audio is not what it claims) or 'different_recording' (the audio is genuine, it is the
  -- wrong track). The page draws a different explanation for each, and reading the kind is the only way it
  -- can tell them apart -- `reason` is written for a human and `cutoff_hz` is absent on both a
  -- different-recording rejection and an unsupported-format one.
  kind TEXT NOT NULL DEFAULT 'quality',
  -- Where the refused file was kept, so the owner may overrule the verdict. A 'different_recording' verdict
  -- says the audio is genuine and not the track that was asked for, which is a judgement an ear can
  -- overturn -- an old track remastered or re-mixed can score below the floor and still be the copy the
  -- owner wants (issue #92). A spectral 'quality' verdict (one with a `cutoff_hz`) is evidence of a lossy
  -- source, not proof of one (issue #97). So those files are moved aside instead of deleted: this path is
  -- what the row plays and what "Keep it anyway" files. NULL on a quality rejection for bitrate or format,
  -- which is a measured fact; on one written before spectral rejections were kept; and on one whose file
  -- has since been filed or removed.
  audio_path TEXT
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lossless_attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, request_id INTEGER NOT NULL, provider TEXT NOT NULL,
  created_at TEXT NOT NULL, query TEXT NOT NULL, outcome TEXT, report_json TEXT, timeline_json TEXT,
  fingerprint_json TEXT, spectrogram_path TEXT, first_byte_ms INTEGER, total_ms INTEGER, raw_dir TEXT
);
CREATE INDEX IF NOT EXISTS lossless_attempts_request ON lossless_attempts(request_id);
-- The ON DELETE CASCADE below does nothing: SQLite ignores foreign keys unless the connection sets
-- `PRAGMA foreign_keys = ON`, and `Store.__init__` deliberately does not (turning enforcement on would
-- change the behaviour of every other table at once). The clause is kept because it documents the
-- relationship and because CREATE TABLE IF NOT EXISTS cannot rewrite the databases already carrying it --
-- editing it out here would only make this file disagree with them. Enforcement is manual: `delete_request`
-- and `delete_requests` name this table explicitly, and anything added here must be added there too.
CREATE TABLE IF NOT EXISTS request_references (
  request_id INTEGER PRIMARY KEY REFERENCES requests(id) ON DELETE CASCADE,
  json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS track_evidence (
  id INTEGER PRIMARY KEY AUTOINCREMENT, track_id INTEGER NOT NULL, kind TEXT NOT NULL,
  value_json TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS track_evidence_track ON track_evidence(track_id);
-- Soulseek peers that took a pick and never sent a byte (`Store.peer_never_sent`), kept across requests and
-- restarts so the next pick goes to someone else first. One row per peer; a transfer that lands deletes it.
CREATE TABLE IF NOT EXISTS peer_cooloff (
  username TEXT PRIMARY KEY, strikes INTEGER NOT NULL, failed_at TEXT NOT NULL, until TEXT NOT NULL
);
"""


def _text_or_none(v: object) -> str | None:
    if v is None or isinstance(v, str):
        return v
    raise TypeError(f"expected text, got {type(v).__name__}")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


norm = models_norm  # one normaliser for store, match and catalog (spec §5.1)


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.conn.executescript(SCHEMA)
        # The schema script is CREATE IF NOT EXISTS only; columns added after a table shipped go here.
        self._ensure_column("tracks", "source", "TEXT NOT NULL DEFAULT 'deezer_bot'")
        self._ensure_column("tracks", "source_fmt", "TEXT")
        self._ensure_column("tracks", "bit_depth", "INTEGER")
        self._ensure_column("tracks", "sample_rate", "INTEGER")
        # The date the file was tagged with (issue #181); NULL on older rows, which show the record's year.
        self._ensure_column("tracks", "tag_date", "TEXT")
        self._ensure_column("candidates", "has_preview", "INTEGER")
        self._ensure_column("rejections", "kind", "TEXT NOT NULL DEFAULT 'quality'")
        self._ensure_column("rejections", "audio_path", "TEXT")
        self._ensure_column("rejections", "analysis", "TEXT")
        self._ensure_column("requests", "fetch_source", "TEXT")
        self._ensure_column("requests", "lossless_retry", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("catalog_tracks", "tag_source", "TEXT")
        # The recording's first release where it predates the release itself (`CatalogTrack.original_date`),
        # and the Deezer date it may come from. NULL on every row written before them: unknown, not "none".
        self._ensure_column("catalog_tracks", "original_date", "TEXT")
        self._ensure_column("candidates", "release_date", "TEXT")
        self._ensure_column("candidates", "album", "TEXT")
        self._ensure_column("candidates", "cover_url", "TEXT")
        # Where a request was when it failed. Only `error` needs it: the other three failure states say
        # where they stopped by their own name. Rows written before the column keep NULL -- the stage is
        # genuinely not recorded for them and a guess reads worse than an honest gap.
        self._ensure_column("requests", "failed_stage", "TEXT")
        self._ensure_column("requests", "reviewed", "INTEGER NOT NULL DEFAULT 0")
        # The other readings of a noisy YouTube title, written at submit (the uploader they need is not kept),
        # and what comparing them against Deezer and the video concluded. Shadow data: nothing chooses by
        # it yet, it is here to count how often a title is genuinely ambiguous. Kept off `Request` -- see
        # `_WORKER_COLUMNS`. NULL on every row with a single reading and on every row written before them.
        self._ensure_column("requests", "interpretations", "TEXT")
        self._ensure_column("requests", "interpret_class", "TEXT")
        self._ensure_column("requests", "interpret_reading", "INTEGER")
        # What the last lossless pass concluded across all its spellings, which is not always what its last
        # attempt row says (`lossless_attempt.pass_outcome`). NULL before the column, and while a pass runs:
        # readers then fall back to the latest attempt row, as they always did.
        self._ensure_column("requests", "lossless_verdict", "TEXT")
        # With a `no_pick` verdict, whether every search in the pass came back empty (`set_lossless_verdict`).
        # NULL with any other verdict, and on rows from before the column until first read.
        self._ensure_column("requests", "lossless_no_results", "INTEGER")
        # A checked, tagged track kept in the data folder while the library's drive is unplugged
        # (`RequestState.WAITING_FOR_DRIVE`): where the file is, and what filing it still has to write, as
        # JSON. NULL on every other row, and cleared once the track is filed.
        self._ensure_column("requests", "drive_wait_path", "TEXT")
        self._ensure_column("requests", "drive_wait_filing", "TEXT")
        # How the last ask of the Telegram bot ended without a file, and when (`Request.bot_outcome`)
        self._ensure_column("requests", "bot_outcome", "TEXT")
        self._ensure_column("requests", "bot_asked_at", "TEXT")
        # The Soulseek file a person picked by hand, as JSON (`picked.to_json`): this request fetches that
        # file and no other. NULL on every other row.
        self._ensure_column("requests", "picked_file", "TEXT")
        # The column was added with a DEFAULT of 0, which is a lie about any request that is parked right
        # now: being in awaiting_review *is* the record that it was sent for review. Without this the rung
        # would disappear from under the owner the moment they answered the question they came back to.
        # Safe to repeat on every open -- it only ever states what the row's own state already says.
        self.conn.execute("UPDATE requests SET reviewed=1 WHERE state='awaiting_review' AND reviewed=0")
        self.conn.commit()
        self._renormalize()
        self.listeners: list[Callable[[str, int], None]] = []

    def _emit(self, kind: str, oid: int) -> None:
        for fn in list(self.listeners):
            fn(kind, oid)

    def _ensure_column(self, table: str, column: str, ddl: str) -> None:
        cols = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            self.conn.commit()

    def _renormalize(self) -> None:
        """Recompute the *_norm columns so rows written by an older normaliser still match (cheap: a
        library holds thousands of rows at most)."""
        rows = self.conn.execute("SELECT id, artist, title, mix_name FROM tracks").fetchall()
        self.conn.executemany("UPDATE tracks SET artist_norm=?, title_norm=?, mix_norm=? WHERE id=?",
                              [(norm(r["artist"]), norm(r["title"]), norm(r["mix_name"]), r["id"]) for r in rows])
        self.conn.commit()

    # ---- requests -------------------------------------------------------
    def add_request(self, raw_text: str, kind: RequestKind, *, source_url: str | None = None,
                    playlist_id: int | None = None, playlist_position: int | None = None,
                    query: Query | None = None, interpretations: list[Query] | None = None,
                    picked_file: str | None = None) -> int:
        q = query or Query(raw=raw_text)
        readings = (json.dumps([{"artist": r.artist, "title": r.title, "version": r.version} for r in interpretations])
                    if interpretations else None)
        cur = self.conn.execute(
            "INSERT INTO requests (created_at, updated_at, raw_text, kind, state, playlist_id, "
            "playlist_position, source_url, query_artist, query_title, query_version, query_duration_s, "
            "interpretations, picked_file) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_now(), _now(), raw_text, str(kind), str(RequestState.QUEUED), playlist_id,
             playlist_position, source_url, q.artist, q.title, q.version, q.duration_s, readings, picked_file),
        )
        self.conn.commit()
        rid = int(cur.lastrowid)
        self._emit("request", rid)
        return rid

    # Columns `Request` does not carry. The queue endpoint sends every field of every Request to the page on
    # each refresh, and these are worker-only: read them through their own methods below.
    _WORKER_COLUMNS = ("interpretations", "interpret_class", "interpret_reading", "lossless_verdict",
                       "lossless_no_results", "drive_wait_path", "drive_wait_filing", "picked_file")

    def _row_to_request(self, r: sqlite3.Row) -> Request:
        d = dict(r)
        for col in self._WORKER_COLUMNS:
            d.pop(col, None)
        d["kind"] = RequestKind(d["kind"])
        d["state"] = RequestState(d["state"])
        return Request(**_known(Request, d))

    def get_request(self, request_id: int) -> Request:
        r = self.conn.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
        if r is None:
            raise KeyError(request_id)
        return self._row_to_request(r)

    def list_requests(self, states: set[RequestState] | None = None, limit: int = 200) -> list[Request]:
        if states:
            marks = ",".join("?" * len(states))
            rows = self.conn.execute(
                f"SELECT * FROM requests WHERE state IN ({marks}) ORDER BY id DESC LIMIT ?",
                [str(s) for s in states] + [limit]).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM requests ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self._row_to_request(r) for r in rows]

    def list_recent_requests(self, limit: int = 500) -> list[Request]:
        rows = self.conn.execute("SELECT * FROM requests ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self._row_to_request(r) for r in rows]

    def due_queued(self, limit: int | None = None) -> list[Request]:
        """Every queued request whose backoff (if any) has passed, oldest first. The worker starts all of
        them at once, so this is the whole batch rather than the head of a line; `limit` caps it when the
        owner has set `max_concurrent_requests`."""
        sql = ("SELECT * FROM requests WHERE state=? AND (retry_after IS NULL OR retry_after <= ?) "
               "ORDER BY id ASC")
        args: list = [str(RequestState.QUEUED), _now()]
        if limit is not None:
            sql, args = sql + " LIMIT ?", [*args, limit]
        return [self._row_to_request(r) for r in self.conn.execute(sql, args).fetchall()]

    def open_request_for_url(self, source_url: str) -> Request | None:
        marks = ",".join("?" * len(TERMINAL_STATES))
        r = self.conn.execute(
            f"SELECT * FROM requests WHERE source_url=? AND state NOT IN ({marks}) ORDER BY id LIMIT 1",
            [source_url] + [str(s) for s in TERMINAL_STATES]).fetchone()
        return None if r is None else self._row_to_request(r)

    def picked_file(self, request_id: int) -> str | None:
        """The file this request was made for, as `picked.to_json` wrote it; None on every other request."""
        r = self.conn.execute("SELECT picked_file FROM requests WHERE id=?", (request_id,)).fetchone()
        return None if r is None else r["picked_file"]

    def open_requests_for_pick(self, picked_file: str) -> list[int]:
        """The requests fetching this very file, or holding it for the person to listen to, as the rows have it."""
        marks = ",".join("?" * len(TERMINAL_STATES))
        rows = self.conn.execute(
            f"SELECT id FROM requests WHERE picked_file=? AND (state NOT IN ({marks}) OR (state=? AND EXISTS ("
            "SELECT 1 FROM rejections WHERE request_id=requests.id AND audio_path IS NOT NULL))) ORDER BY id",
            [picked_file] + [str(s) for s in TERMINAL_STATES] + [str(RequestState.REJECTED)]).fetchall()
        return [int(r["id"]) for r in rows]

    def requests_with_held_pick(self) -> list[int]:
        """Refused files a person picked by hand and has not decided about yet, by request."""
        return [int(r["id"]) for r in self.conn.execute(
            "SELECT id FROM requests WHERE picked_file IS NOT NULL AND state=? AND EXISTS (SELECT 1 FROM rejections "
            "WHERE request_id=requests.id AND audio_path IS NOT NULL) ORDER BY id",
            (str(RequestState.REJECTED),)).fetchall()]

    def leftover_held_picks(self) -> list[Rejection]:
        """Rejections of picked files that were kept, and still name the copy that was held."""
        rows = self.conn.execute(
            "SELECT rejections.* FROM rejections JOIN requests ON requests.id=rejections.request_id WHERE "
            "requests.picked_file IS NOT NULL AND requests.state=? AND rejections.audio_path IS NOT NULL",
            (str(RequestState.DONE),)).fetchall()
        return [Rejection(**_known(Rejection, dict(r))) for r in rows]

    def filed_request_for_url(self, source_url: str) -> Request | None:
        r = self.conn.execute(
            "SELECT * FROM requests WHERE source_url=? AND track_id IS NOT NULL ORDER BY id DESC LIMIT 1",
            (source_url,)).fetchone()
        return None if r is None else self._row_to_request(r)

    def latest_playlist_request_for_url(self, playlist_id: int, source_url: str) -> Request | None:
        r = self.conn.execute(
            "SELECT * FROM requests WHERE playlist_id=? AND source_url=? ORDER BY id DESC LIMIT 1",
            (playlist_id, source_url)).fetchone()
        return None if r is None else self._row_to_request(r)

    def update_request(self, request_id: int, **fields) -> None:
        fields["updated_at"] = _now()
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = [str(v) if isinstance(v, (RequestState, RequestKind)) else v for v in fields.values()]
        self.conn.execute(f"UPDATE requests SET {cols} WHERE id=?", vals + [request_id])
        self.conn.commit()
        self._emit("request", request_id)

    def set_state(self, request_id: int, state: RequestState, *, error_message: str | None = None,
                  flag_reason: str | None = None) -> None:
        fields: dict = {"state": state}
        if error_message is not None:
            fields["error_message"] = error_message
        if flag_reason is not None:
            fields["flag_reason"] = flag_reason
        self.update_request(request_id, **fields)

    def wait_for_drive(self, request_id: int, path: Path, filing: dict) -> None:
        """Park a checked track until the library's drive is back: the file at `path`, and `filing`, what
        filing it still has to do (`worker.filing.Filing`)."""
        self.update_request(request_id, state=RequestState.WAITING_FOR_DRIVE, drive_wait_path=str(path),
                            drive_wait_filing=json.dumps(filing))

    def waiting_for_drive(self) -> list[tuple[Request, Path, dict]]:
        """Every request waiting for the drive, oldest first, with its waiting file and what filing it needs."""
        rows = self.conn.execute("SELECT * FROM requests WHERE state=? ORDER BY id ASC",
                                 (str(RequestState.WAITING_FOR_DRIVE),)).fetchall()
        return [(self._row_to_request(r), Path(r["drive_wait_path"] or ""), json.loads(r["drive_wait_filing"] or "{}"))
                for r in rows]

    def count_waiting_for_drive(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM requests WHERE state=?",
                                     (str(RequestState.WAITING_FOR_DRIVE),)).fetchone()[0])

    def clear_drive_wait(self, request_id: int) -> None:
        """Forget the waiting file and its filing record, once the track is filed (or found a duplicate),
        and the reason an earlier try to file it gave (`Worker.file_waiting`)."""
        self.conn.execute("UPDATE requests SET drive_wait_path=NULL, drive_wait_filing=NULL, error_message=NULL "
                          "WHERE id=?", (request_id,))
        self.conn.commit()

    def reset_inflight(self) -> int:
        marks = ",".join("?" * len(INFLIGHT_STATES))
        cur = self.conn.execute(
            f"UPDATE requests SET state=?, updated_at=? WHERE state IN ({marks})",
            [str(RequestState.QUEUED), _now()] + [str(s) for s in INFLIGHT_STATES])
        self.conn.commit()
        self._emit("queue", 0)
        return cur.rowcount

    def delete_request(self, request_id: int) -> None:
        """Forget one request's row, candidates, rejections, lossless attempts and acoustic reference. Never
        touches tracks/playlist_tracks: a filed track and its playlist membership outlive the request that
        produced it.

        Every child table is named here on purpose. `request_references` declares ON DELETE CASCADE, but this
        connection does not set `PRAGMA foreign_keys = ON`, so nothing in SQLite enforces it -- see the note
        above the table in SCHEMA. A child added to the schema and not added here leaks a row per delete,
        which is exactly what `request_references` did until issue #61."""
        if self.conn.execute("SELECT 1 FROM requests WHERE id=?", (request_id,)).fetchone() is None:
            raise KeyError(request_id)
        with self.conn:   # all of it or none: a failure part-way must not be committed by the next write
            self.conn.execute("DELETE FROM candidates WHERE request_id=?", (request_id,))
            self.conn.execute("DELETE FROM rejections WHERE request_id=?", (request_id,))
            self.conn.execute("DELETE FROM lossless_attempts WHERE request_id=?", (request_id,))
            self.conn.execute("DELETE FROM request_references WHERE request_id=?", (request_id,))
            self.conn.execute("DELETE FROM requests WHERE id=?", (request_id,))
        self._emit("queue", 0)

    def delete_requests(self, states: set[RequestState], *, keep: Collection[int] = ()) -> list[int]:
        """Bulk-delete every request whose state is in `states`, except the ids in `keep`, plus their
        candidates, rejections, lossless attempts and acoustic references. Returns the deleted ids. Never touches tracks/playlist_tracks.

        Same hand-rolled cleanup as `delete_request`, and for the same reason: no foreign key in this
        database is enforced. Every child delete has to run before the parent rows go, or its `IN (sub)`
        stops matching anything."""
        if not states:
            return []
        marks = ",".join("?" * len(states))
        params = [str(s) for s in states]
        where = f"state IN ({marks}) AND id NOT IN ({','.join(str(int(i)) for i in keep)})"
        sub = f"SELECT id FROM requests WHERE {where}"
        ids = [r[0] for r in self.conn.execute(sub, params)]
        if ids:
            with self.conn:
                self.conn.execute(f"DELETE FROM candidates WHERE request_id IN ({sub})", params)
                self.conn.execute(f"DELETE FROM rejections WHERE request_id IN ({sub})", params)
                self.conn.execute(f"DELETE FROM lossless_attempts WHERE request_id IN ({sub})", params)
                self.conn.execute(f"DELETE FROM request_references WHERE request_id IN ({sub})", params)
                self.conn.execute(f"DELETE FROM requests WHERE {where}", params)
            self._emit("queue", 0)
        return sorted(ids)

    def get_interpretations(self, request_id: int) -> list[Query]:
        """The request's readings, the query it searches with first, each carrying the video's length; an
        empty list for a request that has only the one. Never raises: the Soulseek ladder and the filing step
        read this, and a damaged value must cost the extra readings, never the request."""
        r = self.conn.execute("SELECT raw_text, query_duration_s, interpretations FROM requests WHERE id=?",
                              (request_id,)).fetchone()
        if r is None or not r["interpretations"]:
            return []
        try:
            readings = [Query(raw=r["raw_text"], artist=_text_or_none(x["artist"]), title=_text_or_none(x["title"]),
                              version=_text_or_none(x["version"]), duration_s=r["query_duration_s"])
                        for x in json.loads(r["interpretations"])]
        except (ValueError, TypeError, KeyError) as e:
            log.warning("req#%d: unreadable interpretations, ignored: %s", request_id, e)
            return []
        return readings if len(readings) >= 2 and all(q.title for q in readings) else []

    def get_interpretation_outcome(self, request_id: int) -> tuple[str | None, int | None]:
        r = self.conn.execute("SELECT interpret_class, interpret_reading FROM requests WHERE id=?",
                              (request_id,)).fetchone()
        return (None, None) if r is None else (r["interpret_class"], r["interpret_reading"])

    def set_interpretation_outcome(self, request_id: int, klass: str, reading: int | None = None) -> None:
        """Not through `update_request`: this changes nothing the page draws, so it neither bumps
        `updated_at` nor wakes the listeners."""
        self.conn.execute("UPDATE requests SET interpret_class=?, interpret_reading=? WHERE id=?",
                          (klass, reading, request_id))
        self.conn.commit()

    def get_lossless_verdict(self, request_id: int) -> str | None:
        r = self.conn.execute("SELECT lossless_verdict FROM requests WHERE id=?", (request_id,)).fetchone()
        return None if r is None else r["lossless_verdict"]

    def lossless_outcome(self, request_id: int) -> tuple[LosslessAttempt | None, str | None]:
        """The latest attempt row, and the outcome to act on and to tell the owner: the last pass's verdict
        across all its spellings (`lossless_attempt.pass_outcome`), or the row's own outcome where no verdict
        was kept -- a pass still running or cut short, and every request from before the verdict existed.
        The worker's retry decisions and the page both read this, so they cannot disagree."""
        attempt = self.get_attempt_for_request(request_id)
        verdict = self.get_lossless_verdict(request_id) if attempt is not None else None
        return attempt, verdict or (attempt.outcome if attempt else None)

    def set_lossless_verdict(self, request_id: int, outcome: str | None) -> None:
        """The pass's verdict, and with a `no_pick` whether every search in it came back empty
        (`models.found_nothing`) -- worked out here, once, while the pass's rows are fresh, rather than from
        every attempt row's JSON each time the queue is drawn."""
        empty = None
        if outcome == "no_pick":
            empty = int(found_nothing(self.attempts_for_request(request_id)))
        self.conn.execute("UPDATE requests SET lossless_verdict=?, lossless_no_results=? WHERE id=?",
                          (outcome, empty, request_id))
        self.conn.commit()

    def peer_never_sent(self, username: str, windows_s: tuple[float, ...],
                        now: datetime | None = None) -> tuple[int, datetime] | None:
        """Book a peer that held a pick and sent nothing. It cools off for `windows_s[strikes - 1]` (the
        last window once the strikes outrun the list), and only a transfer that lands resets the strikes,
        so a peer that keeps doing it cools off for longer each time. A failure while it is still cooling
        adds nothing: ten requests share one queue, and one bad minute at that peer would otherwise climb
        the whole ladder at once. Returns the strikes and the end of the new window, or None when the
        peer was already cooling."""
        now = now or datetime.now(UTC)
        row = self.conn.execute("SELECT strikes, until FROM peer_cooloff WHERE username=?", (username,)).fetchone()
        if row is not None and datetime.fromisoformat(row["until"]) > now:
            return None
        strikes = (row["strikes"] if row is not None else 0) + 1
        until = now + timedelta(seconds=windows_s[min(strikes, len(windows_s)) - 1])
        self.conn.execute(
            "INSERT INTO peer_cooloff (username, strikes, failed_at, until) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(username) DO UPDATE SET strikes=excluded.strikes, failed_at=excluded.failed_at, "
            "until=excluded.until",
            (username, strikes, now.isoformat(timespec="seconds"), until.isoformat(timespec="seconds")))
        self.conn.commit()
        return strikes, until

    def peer_sent(self, username: str) -> None:
        """A transfer from this peer landed: whatever it did before, it sends now."""
        self.conn.execute("DELETE FROM peer_cooloff WHERE username=?", (username,))
        self.conn.commit()

    def cooling_peers(self, now: datetime | None = None) -> dict[str, tuple[int, datetime]]:
        """The peers still inside their cool-off window, each with its strikes and the window's end."""
        now = now or datetime.now(UTC)
        rows = self.conn.execute("SELECT username, strikes, until FROM peer_cooloff").fetchall()
        out = {r["username"]: (r["strikes"], datetime.fromisoformat(r["until"])) for r in rows}
        return {u: v for u, v in out.items() if v[1] > now}

    def lossless_no_results(self, request_id: int, outcome: str | None) -> bool:
        """Whether the `no_pick` that `outcome` names (`lossless_outcome`'s) came from searches that found
        nothing at all. Read from the verdict's column; worked out from the attempt rows only where it was
        never stored -- a pass still running, or a verdict from before the column -- and kept for the latter."""
        if outcome != "no_pick":
            return False
        r = self.conn.execute("SELECT lossless_verdict, lossless_no_results FROM requests WHERE id=?",
                              (request_id,)).fetchone()
        if r is not None and r["lossless_no_results"] is not None:
            return bool(r["lossless_no_results"])
        empty = found_nothing(self.attempts_for_request(request_id))
        if r is not None and r["lossless_verdict"] == "no_pick":
            self.conn.execute("UPDATE requests SET lossless_no_results=? WHERE id=?", (int(empty), request_id))
            self.conn.commit()
        return empty

    # ---- candidates -----------------------------------------------------
    def add_candidates(self, request_id: int, candidates: list[Candidate]) -> list[Candidate]:
        """Replace this request's candidate list with what the search just returned.

        Replace, not append: the list is the current search's answer, not a log of every pass. It used to be
        written at most once per request, because the branch that writes it was terminal; since issue #69 a
        request with no chosen record goes to Soulseek and comes back round the retry ladder, so an append
        left one set of rows per pass on the Choose list and on the request page.

        The one pointer at a candidate id that outlives a pass is `requests.chosen_candidate_id` (no foreign
        key enforces it, and nothing else in the schema references a candidate), so that row is kept
        whatever happens. In practice the caller only reaches here when it is NULL -- `_process` resumes
        from the chosen candidate instead of searching -- but stranding it would turn a retry into a
        KeyError deep in `upgrade()` or the sweep, which is too sharp an edge to leave to the caller.
        `IS NOT` is SQLite's null-safe comparison: with no choice recorded it keeps nothing.

        One transaction: an INSERT that fails rolls the DELETE back with it, rather than leaving it pending
        for the next unrelated commit to make permanent."""
        out = []
        with self.conn:
            self.conn.execute(
                "DELETE FROM candidates WHERE request_id=? "
                "AND id IS NOT (SELECT chosen_candidate_id FROM requests WHERE id=?)", (request_id, request_id))
            for c in candidates:
                cur = self.conn.execute(
                    "INSERT INTO candidates (request_id, rank, source, source_ref, artist, title, mix_name, "
                    "duration_s, deezer_id, isrc, score, catalog_track_id, has_preview, release_date, album, "
                    "cover_url) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (request_id, c.rank, c.source, c.source_ref, c.artist, c.title, c.mix_name,
                     c.duration_s, c.deezer_id, c.isrc, c.score, c.catalog_track_id, c.has_preview,
                     c.release_date, c.album, c.cover_url))
                out.append(Candidate(**{**c.__dict__, "id": int(cur.lastrowid), "request_id": request_id}))
        return out

    def _row_to_candidate(self, r: sqlite3.Row) -> Candidate:
        d = dict(r)
        # SQLite hands back 1/0/NULL; the page branches on all three, and a bare 1 would reach the JSON as
        # `1` rather than `true`. NULL stays None -- "never resolved" is not "no sample".
        d["has_preview"] = None if d["has_preview"] is None else bool(d["has_preview"])
        return Candidate(**_known(Candidate, d))

    def get_candidates(self, request_id: int) -> list[Candidate]:
        rows = self.conn.execute("SELECT * FROM candidates WHERE request_id=? ORDER BY rank", (request_id,))
        return [self._row_to_candidate(r) for r in rows]

    def get_candidate(self, candidate_id: int) -> Candidate:
        r = self.conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
        if r is None:
            raise KeyError(candidate_id)
        return self._row_to_candidate(r)

    # ---- catalog --------------------------------------------------------
    def upsert_catalog_track(self, t: CatalogTrack) -> None:
        self.conn.execute(
            "INSERT INTO catalog_tracks (id, isrc, artist, title, mix_name, label, genre, sub_genre, "
            "catalog_number, release_name, release_date, bpm, key, duration_ms, artwork_url, tag_source, "
            "original_date, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
            "isrc=excluded.isrc, artist=excluded.artist, title=excluded.title, mix_name=excluded.mix_name, "
            "label=excluded.label, genre=excluded.genre, sub_genre=excluded.sub_genre, "
            "catalog_number=excluded.catalog_number, release_name=excluded.release_name, "
            "release_date=excluded.release_date, bpm=excluded.bpm, key=excluded.key, "
            "duration_ms=excluded.duration_ms, artwork_url=excluded.artwork_url, "
            "tag_source=excluded.tag_source, fetched_at=excluded.fetched_at, "
            # The earlier of the two, and never NULL over a date: a later search that saw fewer releases (or
            # a remaster request, which dates nothing) must not erase a first release already found and
            # written into a file. Dates are ISO, so the string minimum is the earliest.
            "original_date=CASE WHEN catalog_tracks.original_date IS NULL THEN excluded.original_date "
            "WHEN excluded.original_date IS NULL THEN catalog_tracks.original_date "
            "ELSE min(catalog_tracks.original_date, excluded.original_date) END",
            (t.id, t.isrc, t.artist, t.title, t.mix_name, t.label, t.genre, t.sub_genre, t.catalog_number,
             t.release_name, t.release_date, t.bpm, t.key, t.duration_ms, t.artwork_url, t.tag_source,
             t.original_date, _now()))
        self.conn.commit()

    def get_catalog_track(self, track_id: int) -> CatalogTrack | None:
        r = self.conn.execute("SELECT * FROM catalog_tracks WHERE id=?", (track_id,)).fetchone()
        if r is None:
            return None
        d = dict(r)
        d.pop("fetched_at")
        return CatalogTrack(**_known(CatalogTrack, d))

    # ---- tracks ---------------------------------------------------------
    def add_track(self, *, path: Path, fmt: str, bitrate_kbps: int, cutoff_hz: int, file_size: int,
                  artist: str, title: str, mix_name: str, duration_s: int | None, isrc: str | None,
                  catalog_track_id: int | None, request_id: int | None,
                  spectrogram_path: Path | None = None, source: str = "deezer_bot",
                  source_fmt: str | None = None, bit_depth: int | None = None,
                  sample_rate: int | None = None, tag_date: str | None = None) -> int:
        now = _now()
        cur = self.conn.execute(
            "INSERT INTO tracks (path, fmt, bitrate_kbps, cutoff_hz, file_size, artist, title, mix_name, "
            "duration_s, isrc, catalog_track_id, request_id, added_at, verified_at, spectrogram_path, "
            "source, source_fmt, bit_depth, sample_rate, tag_date, "
            "artist_norm, title_norm, mix_norm) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(path), fmt, bitrate_kbps, cutoff_hz, file_size, artist, title, mix_name, duration_s, isrc,
             catalog_track_id, request_id, now, now, str(spectrogram_path) if spectrogram_path else None,
             source, source_fmt, bit_depth, sample_rate, tag_date,
             norm(artist), norm(title), norm(mix_name)))
        self.conn.commit()
        tid = int(cur.lastrowid)
        self._emit("track", tid)
        return tid

    def _row_to_track(self, r: sqlite3.Row) -> Track:
        d = dict(r)
        for k in ("artist_norm", "title_norm", "mix_norm"):
            d.pop(k)
        d["path"] = Path(d["path"])
        d["spectrogram_path"] = Path(d["spectrogram_path"]) if d.get("spectrogram_path") else None
        return Track(**_known(Track, d))

    def update_track(self, track_id: int, **fields) -> None:
        """In place, keeping the id. An upgrade re-paths a filed track (the lossy .mp3 becomes a .wav), and
        `playlist_tracks` and `track_evidence` both key on the track id -- replacing the row instead would
        orphan them, and `tracks.path` is UNIQUE so the old row could not even stay behind."""
        if "path" in fields:
            fields["path"] = str(fields["path"])
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE tracks SET {cols} WHERE id=?", list(fields.values()) + [track_id])
        self.conn.commit()
        self._emit("track", track_id)

    def lossy_tracks(self, limit: int = 500) -> list[Track]:
        """Filed tracks still on the lossy copy: `source_fmt` is set only when a lossless provider supplied
        the file, so its absence is exactly "no lossless copy was obtained" -- and it names no provider,
        which keeps this right for the next one. Newest first, since those are the ones whose peers are
        most likely still online."""
        rows = self.conn.execute(
            "SELECT * FROM tracks WHERE source_fmt IS NULL ORDER BY added_at DESC, id DESC LIMIT ?",
            (limit,)).fetchall()
        return [self._row_to_track(r) for r in rows]

    def playlist_ids_for_track(self, track_id: int) -> list[int]:
        return [r[0] for r in self.conn.execute(
            "SELECT playlist_id FROM playlist_tracks WHERE track_id=? ORDER BY playlist_id", (track_id,))]

    def get_track(self, track_id: int) -> Track:
        r = self.conn.execute("SELECT * FROM tracks WHERE id=?", (track_id,)).fetchone()
        if r is None:
            raise KeyError(track_id)
        return self._row_to_track(r)

    def list_tracks(self, search: str | None = None, limit: int = 500, playlist_id: int | None = None) -> list[Track]:
        where, params = [], []
        catalog_join = ""
        if search:
            key = norm(search)
            if key:
                where.append("(t.artist_norm LIKE ? OR t.title_norm LIKE ? OR t.mix_norm LIKE ? "
                             "OR lower(c.label) LIKE ?)")
                params += [f"%{key}%"] * 4
            else:                     # nothing but signs ("?", "é"): as typed, or every track would match
                where.append("(instr(lower(t.artist), lower(?)) OR instr(lower(t.title), lower(?)) "
                             "OR instr(lower(t.mix_name), lower(?)) OR instr(lower(c.label), lower(?)))")
                params += [search.strip()] * 4
            catalog_join = "LEFT JOIN catalog_tracks c ON c.id=t.catalog_track_id"
        if playlist_id is not None:
            join = f"{catalog_join} JOIN playlist_tracks p ON p.track_id=t.id AND p.playlist_id=?"
            params.insert(0, playlist_id)
            order = "p.position, t.id"
        else:
            join, order = catalog_join, "t.id DESC"
        sql = f"SELECT t.* FROM tracks t {join} {'WHERE ' + ' AND '.join(where) if where else ''} ORDER BY {order} LIMIT ?"
        rows = self.conn.execute(sql, params + [limit]).fetchall()
        return [self._row_to_track(r) for r in rows]

    # When a track's current file landed in the library: when it was filed, or when an upgrade or extended
    # swap put a new file in its place (`verified_at` is set at both, and by nothing else).
    _FILED_AT = "max(added_at, COALESCE(verified_at, added_at))"

    def tracks_filed_since(self, since: str | None) -> list[Track]:
        """Tracks whose current file landed after `since` (every track when None), oldest first."""
        where, params = ("", []) if since is None else (f"WHERE {self._FILED_AT} > ?", [since])
        rows = self.conn.execute(f"SELECT * FROM tracks {where} ORDER BY {self._FILED_AT}, id", params).fetchall()
        return [self._row_to_track(r) for r in rows]

    def find_tracks_by_isrc(self, isrc: str) -> list[Track]:
        return [self._row_to_track(r) for r in self.conn.execute("SELECT * FROM tracks WHERE isrc=?", (isrc,))]

    def find_tracks_by_title(self, artist: str, title: str) -> list[Track]:
        """Every version filed of one song, whatever its mix and length."""
        rows = self.conn.execute("SELECT * FROM tracks WHERE artist_norm=? AND title_norm=?",
                                 (norm(artist), norm(title))).fetchall()
        return [self._row_to_track(r) for r in rows]

    def find_track_by_meta(self, artist: str, title: str, mix_name: str, duration_s: int | None,
                           tolerance_s: int = 3) -> Track | None:
        rows = self.conn.execute(
            "SELECT * FROM tracks WHERE artist_norm=? AND title_norm=? AND mix_norm=?",
            (norm(artist), norm(title), norm(mix_name))).fetchall()
        for r in rows:
            if duration_s is None or r["duration_s"] is None or abs(r["duration_s"] - duration_s) <= tolerance_s:
                return self._row_to_track(r)
        return None

    def delete_track(self, track_id: int) -> None:
        self.delete_tracks([track_id])

    def delete_tracks(self, track_ids: list[int]) -> None:
        """Forget tracks whose files are gone: their rows, their playlist memberships, and the requests that
        filed them (or found them as a duplicate). Left behind, such a request still counts as a filed
        track: a playlist pasted again after its files were deleted read "28 tracks" for 14 positions
        (0.8 QA bug 6). One event for the lot, not one per track -- a page answering hundreds of events by
        re-reading its counts each time ended up showing the old ones (bug 7)."""
        if not track_ids:
            return
        with self.conn:
            for i in range(0, len(track_ids), 500):          # SQLite's limit on bound parameters
                chunk = track_ids[i:i + 500]
                marks = ",".join("?" * len(chunk))
                self._delete_requests_where(f"track_id IN ({marks})", chunk)
                self.conn.execute(f"DELETE FROM playlist_tracks WHERE track_id IN ({marks})", chunk)
                self.conn.execute(f"DELETE FROM tracks WHERE id IN ({marks})", chunk)
        self._emit("queue", 0)

    def forget_orphans(self) -> tuple[int, int]:
        """Drop what still points at a track row that is gone: finished requests and playlist entries. A
        database forgotten by an older build kept both (0.8 QA bugs 6 and 7). Returns (requests, entries)."""
        gone = "track_id IS NOT NULL AND track_id NOT IN (SELECT id FROM tracks)"
        with self.conn:
            n_req = self._delete_requests_where(f"{gone} AND state IN (?,?)",
                                                [str(RequestState.DONE), str(RequestState.DUPLICATE)])
            n_pl = self.conn.execute(f"DELETE FROM playlist_tracks WHERE {gone}").rowcount
        if n_req or n_pl:
            self._emit("queue", 0)
        return n_req, n_pl

    def _delete_requests_where(self, where: str, params: list) -> int:
        """Delete the requests matching `where` and their child rows, as `delete_request` does, inside the
        caller's transaction. Returns how many requests went."""
        sub = f"SELECT id FROM requests WHERE {where}"
        for child in ("candidates", "rejections", "lossless_attempts", "request_references"):
            self.conn.execute(f"DELETE FROM {child} WHERE request_id IN ({sub})", params)
        return self.conn.execute(f"DELETE FROM requests WHERE {where}", params).rowcount

    def find_track_by_path(self, path: Path) -> Track | None:
        r = self.conn.execute("SELECT * FROM tracks WHERE path=?", (str(path),)).fetchone()
        return None if r is None else self._row_to_track(r)

    # ---- playlists ------------------------------------------------------
    def upsert_playlist(self, source_url: str, name: str) -> int:
        self.conn.execute(
            "INSERT INTO playlists (source_url, name, created_at, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(source_url) DO UPDATE SET name=excluded.name, updated_at=excluded.updated_at",
            (source_url, name, _now(), _now()))
        self.conn.commit()
        pid = int(self.conn.execute("SELECT id FROM playlists WHERE source_url=?", (source_url,)).fetchone()[0])
        self._emit("queue", 0)
        return pid

    def get_playlist(self, playlist_id: int) -> Playlist:
        r = self.conn.execute("SELECT * FROM playlists WHERE id=?", (playlist_id,)).fetchone()
        if r is None:
            raise KeyError(playlist_id)
        tracks = self.conn.execute(
            "SELECT track_id, position FROM playlist_tracks WHERE playlist_id=? ORDER BY position", (playlist_id,)
        ).fetchall()
        return Playlist(**_known(Playlist, dict(r)), track_ids=[row[0] for row in tracks],
                        track_positions=[row[1] for row in tracks])

    def list_playlists(self) -> list[Playlist]:
        ids = [r[0] for r in self.conn.execute("SELECT id FROM playlists ORDER BY id")]
        return [self.get_playlist(i) for i in ids]

    def add_playlist_track(self, playlist_id: int, track_id: int, position: int) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO playlist_tracks (playlist_id, track_id, position) VALUES (?,?,?)",
            (playlist_id, track_id, position))
        self.conn.execute("UPDATE playlists SET updated_at=? WHERE id=?", (_now(), playlist_id))
        self.conn.commit()
        self._emit("queue", 0)

    # ---- rejections -----------------------------------------------------
    def add_rejection(self, request_id: int, reason: str, bitrate_kbps: int | None, cutoff_hz: int | None,
                      spectrogram_path: Path | None, *, kind: str = "quality",
                      audio_path: Path | None = None, analysis: dict | None = None) -> int:
        """`kind` is what the file failed: 'quality' (the spectral check) or 'different_recording' (it is
        genuine audio of the wrong track) for the copy the request filed from, or `HELD_LOSSLESS` for a
        Soulseek copy the quality check refused on the way, held beside whatever was filed instead. `audio_path` is the refused file, kept for the owner to overrule.
        Both keyword-only so no caller can drift into the positional slot that the spectrogram already
        holds."""
        cur = self.conn.execute(
            "INSERT INTO rejections (request_id, reason, bitrate_kbps, cutoff_hz, spectrogram_path, created_at, "
            "kind, audio_path, analysis) VALUES (?,?,?,?,?,?,?,?,?)",
            (request_id, reason, bitrate_kbps, cutoff_hz,
             None if spectrogram_path is None else str(spectrogram_path), _now(), kind,
             None if audio_path is None else str(audio_path),
             None if analysis is None else json.dumps(analysis)))
        self.conn.commit()
        return int(cur.lastrowid)

    def clear_rejection_audio(self, rejection_id: int) -> None:
        """The kept file is gone -- filed by "Keep it anyway", or deleted. The row stays as the record of
        what happened; only the promise that there is something to play is withdrawn."""
        self.conn.execute("UPDATE rejections SET audio_path=NULL WHERE id=?", (rejection_id,))
        self.conn.commit()

    def set_rejection_analysis(self, rejection: Rejection, analysis: dict) -> None:
        self.conn.execute("UPDATE rejections SET analysis=? WHERE id=?", (json.dumps(analysis), rejection.id))
        self.conn.commit()
        self._emit("queue", rejection.request_id)

    def get_rejection(self, rejection_id: int) -> Rejection:
        r = self.conn.execute("SELECT * FROM rejections WHERE id=?", (rejection_id,)).fetchone()
        if r is None:
            raise KeyError(rejection_id)
        return Rejection(**_known(Rejection, dict(r)))

    def get_rejection_for_request(self, request_id: int) -> Rejection | None:
        """The refusal of the copy this request's own pass fetched (the Deezer one). A Soulseek copy held
        back by the quality check (`HELD_LOSSLESS`) is not it: the request went on to the lossy copy, and
        every reader of this one -- the row, Keep it anyway, Retry -- is about that copy."""
        r = self.conn.execute("SELECT * FROM rejections WHERE request_id=? AND kind != ? ORDER BY id DESC LIMIT 1",
                              (request_id, HELD_LOSSLESS)).fetchone()
        return None if r is None else Rejection(**_known(Rejection, dict(r)))

    def held_lossless(self, request_id: int) -> Rejection | None:
        """The lossless copy a Soulseek attempt fetched and the quality check refused, kept so the owner can
        hear it and keep it anyway (issue #97) -- while it is still on disk to keep."""
        r = self.conn.execute("SELECT * FROM rejections WHERE request_id=? AND kind=? AND audio_path IS NOT NULL "
                              "ORDER BY id DESC LIMIT 1", (request_id, HELD_LOSSLESS)).fetchone()
        return None if r is None else Rejection(**_known(Rejection, dict(r)))

    def rejections_for_request(self, request_id: int) -> list[Rejection]:
        """Every rejection the request has collected, oldest first: a request that was retried can be
        refused more than once, and a failure report wants the whole run of them."""
        rows = self.conn.execute("SELECT * FROM rejections WHERE request_id=? ORDER BY id", (request_id,)).fetchall()
        return [Rejection(**_known(Rejection, dict(r))) for r in rows]

    def list_rejections(self, limit: int = 200) -> list[Rejection]:
        rows = self.conn.execute("SELECT * FROM rejections ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [Rejection(**_known(Rejection, dict(r))) for r in rows]

    # ---- lossless attempts and evidence (spec §11, §17, §18) --------------
    _ATTEMPT_JSON: ClassVar[dict[str, str]] = {
        "report": "report_json", "timeline": "timeline_json", "fingerprint": "fingerprint_json"}

    def add_attempt(self, request_id: int, provider: str, query: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO lossless_attempts (request_id, provider, created_at, query, timeline_json) VALUES (?,?,?,?,'[]')",
            (request_id, provider, _now(), query))
        self.conn.commit()
        return int(cur.lastrowid)

    def update_attempt(self, attempt_id: int, **fields) -> None:
        cols, vals = [], []
        for k, v in fields.items():
            col = self._ATTEMPT_JSON.get(k, k)
            cols.append(f"{col}=?")
            vals.append(json.dumps(v) if k in self._ATTEMPT_JSON else v)
        self.conn.execute(f"UPDATE lossless_attempts SET {', '.join(cols)} WHERE id=?", vals + [attempt_id])
        self.conn.commit()

    def _row_to_attempt(self, r: sqlite3.Row) -> LosslessAttempt:
        d = dict(r)
        return LosslessAttempt(
            id=d["id"], request_id=d["request_id"], provider=d["provider"], created_at=d["created_at"],
            query=d["query"], outcome=d["outcome"],
            report=json.loads(d["report_json"]) if d["report_json"] else None,
            timeline=json.loads(d["timeline_json"]) if d["timeline_json"] else [],
            fingerprint=json.loads(d["fingerprint_json"]) if d["fingerprint_json"] else None,
            spectrogram_path=d["spectrogram_path"], first_byte_ms=d["first_byte_ms"], total_ms=d["total_ms"],
            raw_dir=d["raw_dir"])

    def get_attempt(self, attempt_id: int) -> LosslessAttempt:
        r = self.conn.execute("SELECT * FROM lossless_attempts WHERE id=?", (attempt_id,)).fetchone()
        if r is None:
            raise KeyError(attempt_id)
        return self._row_to_attempt(r)

    def get_attempt_for_request(self, request_id: int) -> LosslessAttempt | None:
        r = self.conn.execute("SELECT * FROM lossless_attempts WHERE request_id=? ORDER BY id DESC LIMIT 1",
                              (request_id,)).fetchone()
        return None if r is None else self._row_to_attempt(r)

    def attempts_for_request(self, request_id: int) -> list[LosslessAttempt]:
        rows = self.conn.execute("SELECT * FROM lossless_attempts WHERE request_id=? ORDER BY id",
                                 (request_id,)).fetchall()
        return [self._row_to_attempt(r) for r in rows]

    def list_attempts(self, limit: int = 50, outcome: str | None = None) -> list[LosslessAttempt]:
        if outcome:
            rows = self.conn.execute("SELECT * FROM lossless_attempts WHERE outcome=? ORDER BY id DESC LIMIT ?",
                                     (outcome, limit)).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM lossless_attempts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self._row_to_attempt(r) for r in rows]

    def attempt_counts(self, since_hours: int = 24) -> dict[str, int]:
        since = (datetime.now(UTC) - timedelta(hours=since_hours)).isoformat(timespec="seconds")
        return {r[0]: r[1] for r in self.conn.execute(
            "SELECT COALESCE(outcome, 'open'), COUNT(*) FROM lossless_attempts WHERE created_at >= ? GROUP BY 1",
            (since,))}

    def mark_open_attempts_interrupted(self) -> int:
        cur = self.conn.execute("UPDATE lossless_attempts SET outcome='interrupted' WHERE outcome IS NULL")
        self.conn.commit()
        return cur.rowcount

    def get_reference(self, request_id: int) -> dict | None:
        """The request's acoustic reference (`fingerprint.AcousticReference.to_dict`). Its own table: a
        full fingerprint is ~50 KB and `list_requests` feeds the UI."""
        r = self.conn.execute("SELECT json FROM request_references WHERE request_id=?", (request_id,)).fetchone()
        return json.loads(r["json"]) if r else None

    def set_reference(self, request_id: int, reference: dict | None) -> None:
        with self.conn:
            if reference is None:
                self.conn.execute("DELETE FROM request_references WHERE request_id=?", (request_id,))
            else:
                self.conn.execute("INSERT INTO request_references(request_id, json) VALUES (?, ?) "
                                  "ON CONFLICT(request_id) DO UPDATE SET json=excluded.json",
                                  (request_id, json.dumps(reference)))

    def add_evidence(self, track_id: int, kind: str, value: dict) -> int:
        cur = self.conn.execute(
            "INSERT INTO track_evidence (track_id, kind, value_json, created_at) VALUES (?,?,?,?)",
            (track_id, kind, json.dumps(value), _now()))
        self.conn.commit()
        return int(cur.lastrowid)

    def set_evidence(self, track_id: int, kind: str, value: dict) -> None:
        """The one row of `kind` this track has, replacing any before it. Announced as a queue change: a
        Done row draws from it (the extended-mix offer, issue #187)."""
        self.conn.execute("DELETE FROM track_evidence WHERE track_id=? AND kind=?", (track_id, kind))
        self.conn.execute(
            "INSERT INTO track_evidence (track_id, kind, value_json, created_at) VALUES (?,?,?,?)",
            (track_id, kind, json.dumps(value), _now()))
        self.conn.commit()
        self._emit("queue", 0)

    def evidence_of(self, track_id: int, kind: str) -> dict | None:
        """The latest row of `kind` this track has, or None."""
        r = self.conn.execute("SELECT value_json FROM track_evidence WHERE track_id=? AND kind=? "
                              "ORDER BY id DESC LIMIT 1", (track_id, kind)).fetchone()
        return json.loads(r[0]) if r else None

    def tracks_with_evidence(self, kind: str, status: str, limit: int = 1) -> list[int]:
        """Tracks whose `kind` row has this status, oldest first."""
        return [r[0] for r in self.conn.execute(
            "SELECT e.track_id FROM track_evidence e JOIN tracks t ON t.id = e.track_id "
            "WHERE e.kind=? AND json_extract(e.value_json, '$.status')=? ORDER BY e.id LIMIT ?",
            (kind, status, limit))]

    def clear_evidence(self, track_id: int) -> None:
        """After an upgrade the fingerprint and spectrogram rows describe a file that is gone; the new
        attempt writes its own."""
        self.conn.execute("DELETE FROM track_evidence WHERE track_id=?", (track_id,))
        self.conn.commit()

    def list_evidence(self, track_id: int) -> list[Evidence]:
        rows = self.conn.execute("SELECT * FROM track_evidence WHERE track_id=? ORDER BY id", (track_id,)).fetchall()
        return [Evidence(id=r["id"], track_id=r["track_id"], kind=r["kind"], value=json.loads(r["value_json"]),
                         created_at=r["created_at"]) for r in rows]

    # ---- stats / settings ----------------------------------------------
    def stats(self) -> dict:
        by_state = {r[0]: r[1] for r in self.conn.execute(
            "SELECT state, COUNT(*) FROM requests GROUP BY state")}
        tracks = self.conn.execute("SELECT COUNT(*), COALESCE(SUM(file_size),0) FROM tracks").fetchone()
        rejections = self.conn.execute("SELECT COUNT(*) FROM rejections").fetchone()[0]
        by_genre = {r[0]: r[1] for r in self.conn.execute(
            "SELECT c.genre, COUNT(*) FROM tracks t JOIN catalog_tracks c ON c.id=t.catalog_track_id "
            "GROUP BY c.genre ORDER BY 2 DESC")}
        by_label = {r[0]: r[1] for r in self.conn.execute(
            "SELECT c.label, COUNT(*) FROM tracks t JOIN catalog_tracks c ON c.id=t.catalog_track_id "
            "GROUP BY c.label ORDER BY 2 DESC")}
        per_week = [(r[0], r[1]) for r in self.conn.execute(
            "SELECT strftime('%Y-W%W', created_at), COUNT(*) FROM requests GROUP BY 1 ORDER BY 1")]
        by_source = {r[0]: r[1] for r in self.conn.execute("SELECT source, COUNT(*) FROM tracks GROUP BY source")}
        # Requests whose title had more than one reading, by what comparing the readings concluded; "pending"
        # is one not compared yet -- still queued, or no pass has had its video. `confirmed_by_other` counts the confirmed ones the video matched through a
        # reading other than the one the pipeline searched with: the titles the parse got wrong.
        interpretations = {r[0] or "pending": r[1] for r in self.conn.execute(
            "SELECT interpret_class, COUNT(*) FROM requests WHERE interpretations IS NOT NULL GROUP BY 1")}
        interpretations["confirmed_by_other"] = self.conn.execute(
            "SELECT COUNT(*) FROM requests WHERE interpret_class='confirmed' AND interpret_reading > 0").fetchone()[0]
        return {"requests_by_state": by_state, "tracks": tracks[0], "bytes": tracks[1],
                "rejections": rejections, "by_genre": by_genre, "by_label": by_label,
                "requests_per_week": per_week, "by_source": by_source, "interpretations": interpretations}

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        r = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return default if r is None else r[0]

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute("INSERT INTO settings (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET "
                          "value=excluded.value", (key, value))
        self.conn.commit()
