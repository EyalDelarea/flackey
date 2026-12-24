import React from 'react'
import { createRoot } from 'react-dom/client'
import App from './App'
import './theme.css'
import { api } from './api'
import type { AppSettings, Health, SharingState, TelemetryState, Stats, Track, Bundle, Candidate, Playlist, Request, RequestState } from './api'

/* Every EventSource this harness has handed out. StrictMode mounts twice, so `live` subscribes more than
   once: the 'stages' status frame has to reach all of them, while 'choose' only needs the newest, which is
   the one the mounted page is listening on. */
const sources: FakeEventSource[] = []
const lastEventSource = () => sources[sources.length - 1] ?? null
class FakeEventSource {
  onopen: (() => void) | null = null
  handlers: Record<string, (e: { data: string }) => void> = {}
  addEventListener(name: string, fn: (e: { data: string }) => void) { this.handlers[name] = fn }
  close() { /* no-op */ }
  constructor(_url: string) { sources.push(this) }
}
;(window as any).EventSource = FakeEventSource

const settings: AppSettings = {
  library_root: '/Users/dj/Music/Flackey', data_dir: '/data', version: '0.1.0',
  telegram_configured: true, log_path: '/data/flackey.log',
}
/* The Settings panel only draws its Soulseek rows for a copy that has an account, a format and a port
   table, so the settings scenarios need a fuller payload than the library ones -- with the thin one above
   the panel is half empty and a screenshot of it proves nothing about the layout. */
const settingsPanel: AppSettings = {
  ...settings, library_root: '/Users/dj/Music/DJ Library',
  data_dir: '/Users/dj/Library/Application Support/Flackey',
  log_path: '/Users/dj/Library/Application Support/Flackey/flackey.log',
  soulseek_enabled: true, lossless_filing_format: 'aiff', filing_formats: ['aiff', 'wav', 'flac'],
  ports: {
    app: { port: 8765, host: '127.0.0.1', public: false },
    sidecar: { port: 5030, host: '127.0.0.1', public: false },
    soulseek_listen: { port: 50300, host: '0.0.0.0', public: true },
  },
  ranking: { max_picks: 4, max_queue: null, fingerprint_min: 0.79 },
  extended_mixes: 'ask',
}
const stats: Stats = { tracks: 2, bytes: 84_000_000, playlists: 1, rejections: 0,
  library_root: '/Users/dj/Music/Flackey', playlist_dir: '/Users/dj/Music/Flackey/Playlists', requests_by_state: {} }
const health = (over: Partial<Health> = {}): Health => ({ ok: true, version: '0.1.0',
  telegram_authorized: true, worker_running: true, setup_done: true, source_enabled: true,
  telegram_configured: true,
  lossless: { enabled: true, provider: { name: 'slskd', status: 'ok', username: 'flackey-dj' }, fpcalc: true, attempts_24h: {}, raw_mb: 0 },
  ...over })

const track = (over: Partial<Track>): Track => ({
  id: 1, path: '/lib/Example Artist/Track.flac', fmt: 'flac', bitrate_kbps: 1411, cutoff_hz: 20000, file_size: 40_000_000,
  artist: 'Example Artist', title: 'Track Title', mix_name: 'Extended Mix', duration_s: 360,
  isrc: null, catalog_track_id: null, request_id: null, added_at: '2026-09-10T00:00:00Z', verified_at: '2026-09-10T00:00:01Z',
  spectrogram_path: null, source: 'soulseek', source_fmt: 'flac', bit_depth: 16, sample_rate: 44100,
  catalog: { id: 1, artist: 'Example Artist', title: 'Track Title', mix_name: 'Extended Mix', label: 'Anjunadeep',
    genre: 'Melodic House', isrc: null, sub_genre: null, catalog_number: null, release_name: 'Track Title EP',
    release_date: '2024-05-01', bpm: 122, key: '8A', duration_ms: 360000, artwork_url: null },
  ...over,
})

/* One failure of each kind, which is the only way to see the Failed tab answer its own question: two rows
   the worker will take back, two it will not, and a summary line reconciling the badge with the button. */
const failure = (id: number, state: RequestState, over: Partial<Request> = {}, rest: Partial<Bundle> = {}): Bundle => ({
  request: {
    id, created_at: '2026-09-16T20:00:00Z', updated_at: '2026-09-16T20:05:00Z', kind: 'yt_track', state,
    raw_text: 'https://youtu.be/x', playlist_id: null, playlist_position: null, source_url: null,
    query_artist: 'Astral Projection', query_title: 'Into the Void', query_version: null, query_duration_s: 442,
    chosen_candidate_id: null, catalog_track_id: null, confidence: null, flag_reason: null, error_message: null,
    attempts: 0, retry_after: null, track_id: null, fetch_source: null, failed_stage: null, ...over,
  },
  candidates: [], catalog: null, track: null, rejection: null, ...rest,
})

const failures: Bundle[] = [
  failure(41, 'error', { query_artist: 'Ace Ventura', query_title: 'Presence', attempts: 3,
    error_message: 'the people who had it stopped sending part-way through' }),
  failure(42, 'not_found', { query_artist: 'Vibrasphere', query_title: 'Lime Twig',
    error_message: 'could not identify this track: no Deezer candidates; no artist and title could be read from the request, so there is nothing to search for' }),
  /* The row issue #92 is about: genuine audio the fingerprint called a different recording. Its copy was
     kept, and the reference it was checked against is a Deezer preview, so both halves of the compare
     block are playable -- which is the whole state the screenshot has to show. */
  failure(43, 'rejected', { query_artist: 'Symbolic', query_title: 'Gravity Waves' }, {
    rejection: { id: 8, request_id: 43, reason: 'a different recording: best score 0.77 below 0.79',
      bitrate_kbps: 320, cutoff_hz: null, spectrogram_path: null, created_at: '2026-09-16T20:05:00Z',
      kind: 'different_recording', audio_path: '/data/rejected/req43-1758000000.flac' },
    reference: { kind: 'deezer', ref: '1109731', excerpt_start_s: 95 },
  }),
  failure(44, 'cancelled', { query_artist: 'Human Element', query_title: 'The Answer' }),
  failure(45, 'cancelled', { query_artist: 'Atmos', query_title: 'Klein Aber Doctor',
    flag_reason: 'video audio unavailable, will retry' }),
]

/* ---- issue #60: the download list split by pipeline stage --------------------------------------
   The scale is the point. This issue was opened against a 120-track import where "In progress 49" was one
   undifferentiated lump and 41 of those 49 were parked on a Soulseek backoff, doing nothing. A tidy
   three-row fixture would render the chips and the segmented bar perfectly and prove none of it, so this
   one is that import: 16 filed, 8 working (6 searching, 1 downloading, 1 verifying), 41 waiting and 55
   failed, which is where the design's numbers come from. Both tabs read from this one list -- the Failed
   tab needs its chip pressed, exactly as the `failed` scenario above does. */
const goaPlaylist: Playlist = { id: 7, source_url: 'https://open.spotify.com/playlist/goatrance', name: 'Goa Trance Classics',
  created_at: '', updated_at: '', track_ids: [], track_positions: [], file: '/lib/Playlists/Goa Trance Classics.m3u8' }

/* Filler for the rows below the fold. The named rows above them are the ones the screenshots are of; these
   only have to make the list as long as the counts claim it is. */
const GOA: [string, string][] = [
  ['Transwave', 'Hypnotic'], ['Cosmosis', 'Cannabis'], ['Electric Universe', 'Solar Energy'],
  ['X-Dream', 'Radio'], ['Koxbox', 'Forever After'], ['Doof', 'Let’s Turn On'],
  ['Green Nuns Of The Revolution', 'Klunk'], ['The Infinity Project', 'Mystical Experience'],
  ['Prana', 'Scarab'], ['MFG', 'Communication'], ['Chi-AD', 'Enlightenment'],
  ['Psysex', 'Dimensional Gate'], ['GMS', 'Juice'], ['Talamasca', 'Psychedelic Trance'],
  ['Yahel', 'Devotion'], ['Absolum', 'Kabalah'], ['Sandman', 'Witchcraft'],
  ['Astrix', 'Coolio'], ['Killerwatts', 'Psychedelic Jungle'], ['Space Tribe', 'Ultrasonic Heartbeat'],
  ['Deedrah', 'Reset'], ['Hux Flux', 'Cryogenics'], ['Logic Bomb', 'Headware'],
  ['Quirk', 'Bug Powder'], ['Slinky Wizard', 'Sheep'], ['Tandu', 'Alien Pump'],
  ['Union Jack', 'Two Full Moons And A Trout'], ['Wizzy Noise', 'Signals'], ['Ticon', 'Alpha Beta'],
  ['Shakta', 'Lepton Head'],
]

let goaAt = 0
const nextGoa = (): [string, string] => GOA[goaAt++ % GOA.length]

/* Every row carries the same `created_at` so the list's sort falls through to the id, which lets the named
   rows be put at the top of each tab simply by building them first. */
let stageId = 1000
const STAGE_AT = '2026-09-22T09:00:00Z'
const stageRow = (artist: string, title: string, state: RequestState, over: Partial<Request> = {}): Bundle => ({
  request: {
    id: stageId--, created_at: STAGE_AT, updated_at: STAGE_AT, kind: 'yt_track', state,
    raw_text: 'https://youtu.be/x', playlist_id: goaPlaylist.id, playlist_position: null, source_url: null,
    query_artist: artist, query_title: title, query_version: null, query_duration_s: 442,
    chosen_candidate_id: null, catalog_track_id: null, confidence: null, flag_reason: null, error_message: null,
    attempts: 0, retry_after: null, track_id: null, fetch_source: null, failed_stage: null, ...over,
  },
  candidates: [], catalog: null, track: null, rejection: null,
})

const inSeconds = (s: number) => new Date(Date.now() + s * 1000).toISOString()
const NO_MATCH = 'no way to fetch this track: nothing on Soulseek matched this track closely enough; Deezer offered nothing to fall back on, will retry'

function stageBundles(): Bundle[] {
  const rows: Bundle[] = []
  // Working: the one row actually moving bytes, the one being checked, and four looking themselves up.
  rows.push(stageRow('Raja Ram, Riktam, Space Cat', 'Snorkel Blaster', 'fetching', { fetch_source: 'soulseek' }))
  rows.push(stageRow('Astral Projection', 'Mahadeva', 'verifying'))
  rows.push(stageRow('Oforia', 'No Refund', 'identifying'))
  rows.push(stageRow('Etnica', 'The Italian EP [1995] Spirit Zone Recordings', 'identifying'))
  // Waiting: the category the issue exists to name. Two on the quick ladder, one on the 6 h Soulseek park.
  rows.push(stageRow('Hallucinogen', 'Jiggle Of The Sphinx', 'queued', { attempts: 2, retry_after: inSeconds(870), flag_reason: NO_MATCH }))
  rows.push(stageRow('California Sunshine', 'Rain', 'queued', { attempts: 2, retry_after: inSeconds(885), flag_reason: NO_MATCH }))
  rows.push(stageRow('Infected Mushroom', 'Bust A Move', 'queued', { attempts: 1, retry_after: inSeconds(20880),
    flag_reason: 'waiting for Soulseek — nobody sharing it came online; 3 of 4 looks left' }))
  // Failed, one of each way of stopping -- the rows the Failed tab's chips and stage tags are read from.
  rows.push(stageRow('Man With No Name', 'Teleport', 'not_found', {
    error_message: 'no copy turned up on Deezer or Soulseek' }))
  rows.push(stageRow('Juno Reactor', 'Guardian Angel', 'error', { attempts: 7, failed_stage: 'download',
    error_message: 'gave up after 7 tries — every peer refused the transfer' }))
  rows.push(stageRow('Shpongle', 'Divine Moments Of Truth', 'error', { attempts: 4, failed_stage: 'download',
    error_message: 'looked 4 times over 24 h — nobody sharing it came online' }))
  rows.push(stageRow('Total Eclipse', 'Aliens', 'rejected'))
  rows.push(stageRow('Pleiadians', 'Maia', 'cancelled'))
  // The rest of the batch, to the counts above: 2 more searching, 38 more waiting, 16 filed, and the
  // remaining 50 failures split the way the design's Failed bar is (Search 12, Download 38, Verify 4).
  const fill = (n: number, make: (artist: string, title: string) => Bundle) => {
    for (let i = 0; i < n; i++) { const [a, t] = nextGoa(); rows.push(make(a, t)) }
  }
  fill(4, (a, t) => stageRow(a, t, 'queued'))
  fill(38, (a, t) => stageRow(a, t, 'queued', { attempts: 2, retry_after: inSeconds(600 + goaAt * 7), flag_reason: NO_MATCH }))
  fill(16, (a, t) => stageRow(a, t, 'done'))
  fill(11, (a, t) => stageRow(a, t, 'not_found', { error_message: 'no copy turned up on Deezer or Soulseek' }))
  fill(36, (a, t) => stageRow(a, t, 'error', { attempts: 5, failed_stage: 'download',
    error_message: 'gave up after 5 tries — every peer refused the transfer' }))
  fill(3, (a, t) => stageRow(a, t, 'rejected'))
  return rows
}

/* The platter on the one downloading row. `live` only ever learns a transfer's position from the SSE
   `status` event, so the harness has to send one -- without it that row draws an empty platter and the
   screenshot shows a batch with nothing visibly moving in it. */
const stageProgress = (requestId: number) => ({
  request_id: requestId, bytes: 18_400_000, size: 42_100_000, peer: 'peer-charlie', pct: 43,
  speed_bps: 1_200_000, pick: 1, state: 'InProgress',
})

/* One row per state the Downloads list draws, for the row-layout screenshots: the action rail and the
   progress slot have to line up down the whole list, so every kind of row has to be on it at once. Built
   with the stage rows' helper so ids count down and the list keeps this order. The transfers below are fed
   in through the same SSE `status` frame the `stages` scenario uses. */
const layoutRows = (): Bundle[] => {
  const done = stageRow('Afgin', 'Flames Of Desire', 'done', { track_id: 1 })
  done.track = track({ id: 1, artist: 'Afgin', title: 'Flames Of Desire', fmt: 'aiff', source: 'soulseek' })
  return [
    stageRow('Afgin', 'Internal Gravity', 'identifying'),
    stageRow('Afgin', 'Moon Disco', 'fetching', { fetch_source: 'soulseek' }),
    stageRow('Afgin', 'Birth Of Light', 'fetching', { fetch_source: 'soulseek' }),
    stageRow('Afgin', 'Ancient Path', 'fetching', { fetch_source: 'soulseek' }),
    stageRow('Afgin', 'Sun Of The Sun', 'fetching', { fetch_source: 'soulseek' }),
    stageRow('Afgin', 'Echoes', 'queued'),
    stageRow('Afgin', 'Spirit Valley', 'verifying'),
    stageRow('Afgin', 'Lost In Time', 'queued', { attempts: 2, retry_after: inSeconds(870), flag_reason: NO_MATCH }),
    stageRow('Afgin', 'Inner Peace', 'queued', { attempts: 1, retry_after: inSeconds(21590),
      flag_reason: 'waiting for Soulseek — nobody sharing it came online; 3 of 4 looks left' }),
    done,
    stageRow('Afgin', 'Deep Space', 'error', { attempts: 5, failed_stage: 'download',
      error_message: 'gave up after 5 tries — every peer refused the transfer' }),
  ]
}
/* Moon Disco at nought, Birth Of Light at 40%, Ancient Path queued at the peer; Sun Of The Sun gets no
   frame at all, which is a fetching row the worker has not reported a transfer for yet. */
const layoutProgress = () => {
  const id = (title: string) => layout.find(b => b.request.query_title === title)!.request.id
  const base = { peer: 'https://example.com', pick: 1, speed_bps: 0 }
  return [
    { ...base, request_id: id('Moon Disco'), bytes: 0, size: 58_900_000, pct: 0, state: 'InProgress' },
    { ...base, request_id: id('Birth Of Light'), bytes: 23_600_000, size: 58_900_000, pct: 40, speed_bps: 1_100_000, state: 'InProgress' },
    { ...base, request_id: id('Ancient Path'), bytes: 0, size: 51_200_000, pct: 0, state: 'Queued, Remotely' },
  ]
}

/* The Choose window in the only shape that makes it necessary: candidates that share a title and differ
   only in the version. No amount of text picks between an Original and an Extended Mix, which is exactly
   what the sample buttons are for. Two rows, because the page holds one player for all of them and
   starting a sample in one row stops the one running in the other -- a thing only a screenshot shows. */
const cand = (id: number, artist: string, title: string, mix: string, duration_s: number, score: number,
              hasPreview = true): Candidate => ({
  id, request_id: 0, source: 'deezer', source_ref: String(id), artist, title, mix_name: mix, duration_s,
  deezer_id: id, isrc: null, rank: id, score, catalog_track_id: null, has_preview: hasPreview,
})
const choice = (id: number, over: Partial<Request>, candidates: Candidate[]): Bundle => ({
  request: {
    id, created_at: '2026-09-21T11:00:00Z', updated_at: '2026-09-21T11:02:00Z', kind: 'yt_track',
    state: 'awaiting_review', raw_text: 'https://youtu.be/x', playlist_id: null, playlist_position: null,
    source_url: null, query_version: null, chosen_candidate_id: null, catalog_track_id: null,
    confidence: null, error_message: null, attempts: 0, retry_after: null, track_id: null,
    fetch_source: null, failed_stage: null, reviewed: 1, query_artist: null, query_title: null, query_duration_s: null,
    flag_reason: null, ...over,
  },
  candidates: candidates.map(c => ({ ...c, request_id: id })), catalog: null, track: null, rejection: null,
})

const choices: Bundle[] = [
  choice(71, { created_at: '2026-09-21T11:00:00Z', query_artist: 'Vibrasphere', query_title: 'Landmark',
    query_duration_s: 489, flag_reason: 'three versions matched and none of them won outright' }, [
    cand(1, 'Vibrasphere', 'Landmark', 'Original Mix', 412, 91),
    cand(2, 'Vibrasphere', 'Landmark', 'Extended Mix', 487, 88),
    // No sample available for this one: `has_preview: false` means no control renders at all -- the
    // state the no-sample screenshot exists to prove.
    cand(3, 'Vibrasphere', 'Landmark', 'Ticon Remix', 454, 74, false),
  ]),
  /* Two candidates in the second row, not three: at the window's own 1100x720 both rows then stand in one
     frame, which is the only way a screenshot shows a sample starting here stopping the one above. */
  choice(72, { created_at: '2026-09-21T10:52:00Z', query_artist: 'Ace Ventura', query_title: 'Presence',
    query_duration_s: 401, flag_reason: 'the full version and a radio edit both matched' }, [
    cand(4, 'Ace Ventura', 'Presence', 'Original Mix', 398, 86),
    cand(5, 'Ace Ventura', 'Presence', 'Radio Edit', 228, 69),
  ]),
]

/* The queue a moment after Telegram revoked the session out from under a running app (issue #91). Every
   row is still `queued`, flagged `Telegram login required`, with `attempts` untouched at 0 -- which is the
   whole point: before the fix a revoked key surfaced as a plain ConnectionError and each of these was
   burned into `error` instead, one per pass, under a sidebar that still read "Connected". */
const pausedOnLogin: Bundle[] = [
  failure(32, 'queued', { query_artist: 'Astral Projection', query_title: 'Mahadeva', flag_reason: 'Telegram login required' }),
  failure(33, 'queued', { query_artist: 'Shpongle', query_title: 'Divine Moments of Truth', flag_reason: 'Telegram login required' }),
  failure(34, 'queued', { query_artist: 'Hallucinogen', query_title: 'LSD', flag_reason: 'Telegram login required' }),
]

/* The same three tracks as issue #91 reported them: a revoked key reached the worker as a bare
   ConnectionError, so each pass burned one more request into `error` while `telegram_authorized` was
   never touched and the footer stayed green. Kept beside the scenario above as the picture of what the
   fix must not produce again -- the two render from the same harness, so the only thing that differs
   between them is the state the backend put the queue in. */
const burnedOnRevoke: Bundle[] = [
  failure(32, 'error', { query_artist: 'Astral Projection', query_title: 'Mahadeva', attempts: 3,
    error_message: 'Cannot send requests while disconnected' }),
  failure(33, 'error', { query_artist: 'Shpongle', query_title: 'Divine Moments of Truth', attempts: 3,
    error_message: 'Cannot send requests while disconnected' }),
  failure(34, 'error', { query_artist: 'Hallucinogen', query_title: 'LSD', attempts: 3,
    error_message: 'Cannot send requests while disconnected' }),
]

/* Issue #187, extended mixes offered after the fact: the normal version is filed as today, then a quiet
   search finds a clearly longer extended mix and the Done row offers it. One row on offer, one with nothing
   longer on Soulseek (no strip at all), one already swapped in. `extended-playlist` is a playlist's worth,
   where the header can take them all at once. Get extended waits a moment and then swaps the row in place,
   so the "Getting…" state and the swapped note can both be screenshotted. */
const radioRecord = (id: number, artist: string, title: string, mix_name = 'Radio Edit', duration_ms = 206000) => ({
  id, artist, title, mix_name, label: 'Ultra', genre: 'Dance', isrc: null, sub_genre: null, catalog_number: null,
  release_name: title, release_date: '2012-03-01', bpm: 128, key: '8A', duration_ms, artwork_url: null })
type Offer = { status: string; length_s?: number; mix_name?: string; was?: string }
const offerDone = (id: number, artist: string, title: string, mix_name: string, duration_s: number,
  offer: Offer | null, playlist_id: number | null = null): Bundle => {
  const t = track({ id, artist, title, mix_name, duration_s, cutoff_hz: 22050, request_id: id,
    path: `/Users/dj/Music/DJ Library/${artist}/${artist} - ${title} (${mix_name}).aiff`, fmt: 'aiff',
    catalog: radioRecord(id, artist, title),
    format: { fmt: 'aiff', bit_depth: 16, sample_rate: 44100, source: 'soulseek', source_fmt: 'flac',
      label: 'AIFF 16-bit/44.1 kHz, from FLAC via Soulseek' },
    evidence: offer ? [{ kind: 'extended_offer', value: offer }] : [] })
  return failure(id, 'done', { query_artist: artist, query_title: title, track_id: id, catalog_track_id: id, playlist_id },
    { catalog: radioRecord(id, artist, title), track: t,
      attempt: { id, request_id: id, provider: 'soulseek', created_at: '', query: 'q', outcome: 'filed',
        fingerprint: { status: 'matched', score: 0.94, offset_s: 61, reason: null },
        spectrogram_path: null, first_byte_ms: 2000, total_ms: 30000 } } as Partial<Bundle>)
}
const available = (length_s: number, mix_name = 'Extended Mix'): Offer => ({ status: 'available', length_s, mix_name })
const extendedRows: Bundle[] = [
  offerDone(61, 'Calvin Harris', 'Feel So Close', 'Radio Edit', 206, available(400)),
  offerDone(62, 'Avicii', 'Levels', 'Original Mix', 203, { status: 'none' }),
  offerDone(63, 'Tiësto', 'Adagio for Strings', 'Extended Mix', 498,
    { status: 'swapped', length_s: 498, mix_name: 'Extended Mix', was: 'Radio Edit' }),
]
const summerPlaylist: Playlist = { id: 8, source_url: 'https://open.spotify.com/playlist/summer', name: 'Summer Anthems 2012',
  created_at: '', updated_at: '', track_ids: [71, 72, 73, 74], file: '/Users/dj/Music/DJ Library/Playlists/Summer Anthems 2012.m3u8' }
const extendedPlaylistRows: Bundle[] = [
  offerDone(71, 'Calvin Harris', 'Feel So Close', 'Radio Edit', 206, available(400), 8),
  offerDone(72, 'Swedish House Mafia', "Don't You Worry Child", 'Radio Edit', 212, available(402), 8),
  offerDone(73, 'Avicii', 'Levels', 'Original Mix', 203, { status: 'none' }, 8),
  offerDone(74, 'Alesso', 'Years', 'Radio Edit', 195, available(380, 'Club Mix'), 8),
]
/* Issue #97, three tiers: a copy the check could not vouch for is filed and says "unverified", with the
   reason on hover and its spectrum as a plain fact; a clear one beside it for comparison. */
const tiered = (b: Bundle, cutoff_hz: number, verification: Record<string, unknown> | null): Bundle => {
  b.track = { ...b.track!, cutoff_hz, evidence: verification ? [{ kind: 'verification', value: verification }] : [] }
  return b
}
const unverifiedRows: Bundle[] = [
  tiered(offerDone(81, 'Example Artist', 'Faint Trace', 'Original Mix', 372, null), 20_400, { tier: 'unverified',
    reason: 'lossless, but nothing above 20400 Hz, which a genuine master and a lossy source can both show' }),
  tiered(offerDone(82, 'Example Artist', 'Clean Master', 'Original Mix', 401, null), 22_050, { tier: 'clear' }),
  // Soulseek's copy was refused and held; the Deezer MP3 was filed instead, and the row offers the swap
  ((b: Bundle): Bundle => ({ ...b, attempt: { ...b.attempt!, outcome: 'verify_failed', fingerprint: null },
    track: { ...b.track!, fmt: 'mp3', bitrate_kbps: 320, source: 'deezer_bot', source_fmt: null, bit_depth: null,
      format: { fmt: 'mp3', bit_depth: null, sample_rate: 44100, source: 'deezer_bot', source_fmt: null,
        label: 'MP3 320 kbps via Deezer' } },
    held: { id: 84, request_id: 83, reason: 'lossless container but cutoff at 16000 Hz: consistent with a lossy source',
      bitrate_kbps: 1411, cutoff_hz: 16000, spectrogram_path: null, created_at: '', kind: 'held_lossless',
      audio_path: '/rejected/req83.flac' } }))(
    tiered(offerDone(83, 'Example Artist', 'Held Back', 'Original Mix', 388, null), 20_000, { tier: 'clear' })),
]
/* The swap, as the worker does it: same track row, new name and length, the offer turned into the note. */
function swapIn(rows: Bundle[], trackId: number) {
  const b = rows.find(r => r.track?.id === trackId)
  if (!b?.track) return
  const ev = b.track.evidence?.find(e => e.kind === 'extended_offer')
  const offer = (ev?.value ?? {}) as Offer
  const mix = offer.mix_name ?? 'Extended Mix'
  b.track = { ...b.track, mix_name: mix, duration_s: offer.length_s ?? b.track.duration_s,
    path: b.track.path.replace(/\([^)]*\)\.aiff$/, `(${mix}).aiff`),
    evidence: [{ kind: 'extended_offer', value: { status: 'swapped', length_s: offer.length_s, mix_name: mix, was: b.track.mix_name } }] }
}

const scenario = new URLSearchParams(window.location.search).get('scenario') ?? 'default'

function scenarioSetup() {
  vi_spy(api, 'settings', async () => settings)
  vi_spy(api, 'playlists', async () => scenario === 'library-with-playlist' ? [playlist]
    : scenario === 'many-playlists' ? manyPlaylists : scenario === 'stages' || scenario === 'batch-finished' ? [goaPlaylist]
    : scenario === 'extended-playlist' ? [summerPlaylist] : [])
  vi_spy(api, 'stats', async () => stats)
  vi_spy(api, 'queue', async () => scenario === 'failed' ? failures
    : scenario === 'stages' ? staged
    : scenario === 'row-layout' ? layout
    : scenario === 'choose' ? choices
    : scenario === 'telegram-revoked' ? pausedOnLogin
    : scenario === 'telegram-revoked-before' ? burnedOnRevoke
    : scenario === 'extended' ? extendedRows
    : scenario === 'unverified' ? unverifiedRows
    : scenario === 'batch-finished' ? finishRows
    : scenario === 'extended-playlist' ? extendedPlaylistRows : [] as Bundle[])
  const rows = scenario === 'extended-playlist' ? extendedPlaylistRows : extendedRows
  vi_spy(api, 'getExtended', async (trackId: number) => {
    await new Promise(r => setTimeout(r, Number(new URLSearchParams(window.location.search).get('delay') ?? 1500)))
    swapIn(rows, trackId)
    return { ok: true, message: 'Swapped in the Extended Mix.', swapped: true }
  })
  vi_spy(api, 'keepThis', async (trackId: number) => {
    const b = rows.find(r => r.track?.id === trackId)
    if (b?.track) b.track = { ...b.track, evidence: [{ kind: 'extended_offer', value: { status: 'kept' } }] }
    return { ok: true }
  })
  vi_spy(api, 'uploads', async () => scenario === 'uploads' ? uploadFeed
    : ({ enabled: false, provider: null, uploads: [], summary: { total: 0, active: 0, completed: 0, peers: 0, bytes: 0 }, error: null }))
  usageStats()
  // The "Flackey - New" playlist: three tracks waiting, until "I've imported these" empties it
  let fresh = { count: 3, file: '/lib/Playlists/Flackey - New.m3u8', through: '2026-11-20T10:00:00+00:00' as string | null }
  vi_spy(api, 'newSinceImport', async () => fresh)
  vi_spy(api, 'markImported', async () => (fresh = { ...fresh, count: 0, through: null }))
  // Why the library trusts a file: a Soulseek lossless file, and the Deezer copy (id 2) checked again
  const receiptOf = (id: number) => ({ track_id: id, asked_for: 'Example Artist - Track One', filed_at: '2026-11-02T10:00:00+00:00',
    replaced_at: null, format: id === 2 ? 'MP3 320 kbps via Deezer' : 'FLAC 16-bit/44.1 kHz via Soulseek',
    lossless_source: id !== 2, kept_anyway: false, unverified: false, has_spectrogram: false,
    checks: [{ label: 'Same recording', value: '98.2% match', ok: true, note: 'Deezer preview' },
      { label: 'Quality check', value: 'passed', ok: true, note: 'lossless, content to 21.6 kHz' },
      { label: 'Version', value: 'unconfirmed', ok: null, note: null },
      { label: 'Spectrum', value: 'content to 21.6 kHz', ok: null, note: null }],
    recheck: { checked_at: '2026-11-21T09:00:00+00:00', status: 'checked' as const, tier: 'clear', reason: 'lossless, content to 21.6 kHz' } })
  vi_spy(api, 'receipt', async (id: number) => receiptOf(id))
  vi_spy(api, 'recheckTrack', async (id: number) => receiptOf(id))
  vi_spy(api, 'recheckStatus', async () => ({ state: 'running' as const, done: 41, total: 312, flagged: 2 }))

  switch (scenario) {
    /* `uploads`: two people pulling from the library -- one with a file sending, one with a long finished
       run -- so the page shows both the live bar and the "+ N more" fold. Open the Uploads tab. */
    case 'uploads':
      vi_spy(api, 'health', async () => health())
      vi_spy(api, 'library', async () => [])
      break
    case 'library-narrow':
    case 'library-normal':
      vi_spy(api, 'health', async () => health())
      vi_spy(api, 'library', async () => [
        track({ id: 1, path: '/lib/Example Artist/Track One.flac', artist: 'Example Artist', title: 'Track One' }),
        track({ id: 2, path: '/lib/Example Artist/Track Two.mp3', artist: 'Example Artist', title: 'Track Two', fmt: 'mp3', bitrate_kbps: 320, source_fmt: null, catalog: null }),
        track({ id: 3, path: '/lib/Other Artist/Track Three.flac', artist: 'Other Artist', title: 'Track Three',
          evidence: [{ kind: 'quality_check', value: { status: 'failed', kept_by: 'owner' } }] }),
      ])
      break
    case 'extended-playlist':
      vi_spy(api, 'health', async () => health())
      vi_spy(api, 'library', async () => [])
      break
    case 'extended':
      vi_spy(api, 'health', async () => health())
      vi_spy(api, 'library', async () => [
        track({ id: 61, artist: 'Calvin Harris', title: 'Feel So Close', mix_name: 'Extended Mix', duration_s: 330,
          path: '/lib/Calvin Harris/Calvin Harris - Feel So Close (Extended Mix).aiff', fmt: 'aiff',
          catalog: { ...radioRecord(61, 'Calvin Harris', 'Feel So Close'), mix_name: 'Extended Mix', duration_ms: 330000 } }),
        track({ id: 63, artist: 'Calvin Harris', title: 'Feel So Close', mix_name: 'Radio Edit', duration_s: 206,
          path: '/lib/Calvin Harris/Calvin Harris - Feel So Close (Radio Edit).aiff', fmt: 'aiff',
          catalog: { ...radioRecord(63, 'Calvin Harris', 'Feel So Close'), mix_name: 'Radio Edit' } }),
        track({ id: 62, artist: 'Avicii', title: 'Levels', mix_name: 'Original Mix', duration_s: 203,
          path: '/lib/Avicii/Avicii - Levels.aiff', fmt: 'aiff',
          catalog: radioRecord(62, 'Avicii', 'Levels') }),
      ])
      break
    case 'library-empty':
    case 'unverified':
      vi_spy(api, 'health', async () => health())
      vi_spy(api, 'library', async () => [])
      break
    case 'library-filtered-empty':
      vi_spy(api, 'health', async () => health())
      vi_spy(api, 'library', async (q?: string) => (q ? [] : [track({})]))
      break
    /* Two settings scenarios, because the interesting thing about the panel is what it says when a
       connection is missing: `settings` is the everything-works reading, `settings-telegram-signed-out`
       is the same panel with the account the Deezer bot depends on signed out from under it. */
    /* `settings-port-closed` is the everything-works reading with the sharing port found closed on two
       checks in a row (a VPN, typically): the sidebar turns amber and Connections offers the fix. */
    case 'settings':
    case 'settings-port-closed':
    case 'settings-updates-off':
    case 'settings-telegram-signed-out': {
      const signedOut = scenario === 'settings-telegram-signed-out'
      const portClosed = scenario === 'settings-port-closed'
      // `settings-updates-off`: the owner has switched automatic update checks off (WEB-15).
      const panel = scenario === 'settings-updates-off' ? { ...settingsPanel, auto_update_check: false } : settingsPanel
      vi_spy(api, 'settings', async () => panel)
      // Echoes what was saved, so the folder layout and format choices can be clicked through for a picture.
      vi_spy(api, 'saveSettings', async (library_root: string, extra = {}) => ({ ...panel, library_root, ...extra }))
      vi_spy(api, 'health', async () => health({ telegram_authorized: !signedOut,
        lossless: { enabled: true, provider: { name: 'slskd', status: 'ok', username: 'demo-dj' },
          fpcalc: true, attempts_24h: {}, raw_mb: 0 },
        sharing: { port: 50300, enabled: true, checking: false, mapping: portClosed ? null : 'natpmp',
          reachable: !portClosed, public_ip: portClosed ? '203.0.113.7' : null, lan_ip: '10.0.0.5',
          gateway: '10.0.0.1', checked_at: null, error: null, closed_confirmed: portClosed } as SharingState }))
      vi_spy(api, 'library', async () => [])
      vi_spy(api, 'telegramStatus', async () => ({ authorized: !signedOut, configured: true,
        phone_masked: signedOut ? null : '+44 •••• ••21' }))
      vi_spy(api, 'pickFolderAvailable', async () => ({ available: true }))
      vi_spy(api, 'update', async () => ({ ok: true, current: '0.1.4', newer: false, available: false,
        latest: '0.1.4', url: null, release_url: null, size: null, size_label: null,
        published_at: null, published_date: null, prerelease: false }))
      break
    }
    /* Telegram revoked mid-run, on a copy with no Soulseek to fall back on -- which is the only
       arrangement where the loss actually stops the digging, and so the one worth a picture. The sidebar
       footer reads from both sources at once, so leaving Soulseek connected here would keep it green and
       hide exactly the thing this scenario exists to show. */
    case 'telegram-revoked':
      vi_spy(api, 'health', async () => health({ telegram_authorized: false, worker_running: false,
        lossless: { enabled: false, provider: null, fpcalc: true, attempts_24h: {}, raw_mb: 0 } }))
      vi_spy(api, 'library', async () => [])
      break
    /* The bug, not a state the app can still reach: `telegram_authorized` stays true because nothing
       ever flipped it, which is what left the footer green while the queue emptied into the Failed tab. */
    case 'telegram-revoked-before':
      vi_spy(api, 'health', async () => health({ telegram_authorized: true, worker_running: true,
        lossless: { enabled: false, provider: null, fpcalc: true, attempts_24h: {}, raw_mb: 0 } }))
      vi_spy(api, 'library', async () => [])
      break
    /* `setup-signed-in`: Telegram already signed in, so its step is one Continue and the Ready step is
       reachable by clicks alone -- the screen the first-run walkthrough lives on. */
    case 'setup':
    case 'setup-signed-in':
      vi_spy(api, 'health', async () => health({ setup_done: false, telegram_authorized: false }))
      vi_spy(api, 'pickFolderAvailable', async () => ({ available: false }))
      vi_spy(api, 'saveSettings', async (library_root: string) => ({ ...settings, library_root }))
      vi_spy(api, 'telegramStatus', async () => scenario === 'setup-signed-in'
        ? { authorized: true, configured: true, phone_masked: '+44 •••• ••21' }
        : { authorized: false, configured: true, phone_masked: null })
      vi_spy(api, 'skipTelegram', async () => ({ source_enabled: false }))
      vi_spy(api, 'soulseekSetup', async () => ({ configured: false, username: null }))
      vi_spy(api, 'slskdSetup', async () => ({ installed: true, running: false, version: '0.26.0' }))
      vi_spy(api, 'tools', async () => ({ ffmpeg: true, ffprobe: true, yt_dlp: true }))
      break
    /* Both issue #60 tabs come from one queue, so there is one scenario for them: the Downloads tab is
       what it lands on, and the Failed tab is one chip press away -- the same division of labour the
       `failed` scenario below already uses. */
    case 'stages':
    case 'batch-finished':
      vi_spy(api, 'health', async () => health())
      vi_spy(api, 'library', async () => [])
      break
    /* The update check is mocked too: it is the one call the other list scenarios still send down the dev
       proxy, and these pictures should not depend on (or reach) whatever copy is running on 8765. */
    case 'row-layout':
      vi_spy(api, 'health', async () => health())
      vi_spy(api, 'library', async () => [])
      vi_spy(api, 'update', async () => ({ ok: true, current: '0.7.0', newer: false, available: false,
        latest: '0.7.0', url: null, release_url: null, size: null, size_label: null,
        published_at: null, published_date: null, prerelease: false }))
      // Already answered, so the usage-stats card does not push the list below the fold.
      vi_spy(api, 'telemetry', async () => ({ available: true, enabled: false, mode: 'on', collector: 'http://127.0.0.1:8790',
        sending: false, id_prefix: null, opted_in: null, asked: true, pending_delete: false, last_delete_confirmed: null,
        last_send: null, interval_s: 3600 }))
      break
    case 'choose':
      vi_spy(api, 'health', async () => health())
      vi_spy(api, 'library', async () => [])
      // There is no server here to push the 'queue' SSE event a real choose triggers, so this stands in
      // for it: mutate the bundle in place, then fire the event by hand so the page re-fetches `queue()`
      // and re-renders with the chosen ring -- needed only to screenshot the chosen state on a card that
      // is not also playing.
      vi_spy(api, 'choose', async (rid: number, cid: number) => {
        const b = choices.find(b => b.request.id === rid)
        if (!b) throw new Error(`no bundle for request ${rid}`)
        b.request.chosen_candidate_id = cid
        lastEventSource()?.handlers['queue']?.({ data: '' })
        return b.request
      })
      fakeAudio()
      break
    case 'failed':
      // The Failed tab is not the landing view, so a screenshot of it needs the chip pressed once the
      // queue has arrived. Left to the operator (or the screenshot script) rather than faked here: a
      // harness that forced the view would stop proving the chip reaches it.
      vi_spy(api, 'health', async () => health())
      vi_spy(api, 'library', async () => [])
      // The refused copy and the reference it was compared against are played through the same element
      // the candidate samples use, so this tab needs the same stand-in clip (issue #92).
      fakeAudio()
      break
    /* The usage-stats question: on the Welcome step for a new owner, and as the one-time card an owner
       who finished setup before Welcome asked sees on the main screen. */
    case 'usage-welcome':
      vi_spy(api, 'health', async () => health({ setup_done: false, telegram_authorized: false }))
      break
    case 'usage-prompt':
      vi_spy(api, 'health', async () => health())
      vi_spy(api, 'library', async () => [])
      vi_spy(api, 'update', async () => ({ ok: true, current: '0.6.0', newer: false, available: false,
        latest: '0.6.0', url: null, release_url: null, size: null, size_label: null,
        published_at: null, published_date: null, prerelease: false }))
      break
    default:
      vi_spy(api, 'health', async () => health())
      vi_spy(api, 'library', async () => [])
  }
}

/* Usage stats as the server keeps them, in memory: off and never asked, `asked` flipping on any answer and
   the switch turning on with a placeholder ID. Mocked for every scenario so no picture ever reaches a real
   copy's /api/telemetry (the dev proxy points at whatever runs on 8765). */
function usageStats() {
  let t: TelemetryState = { available: true, enabled: false, mode: 'on', collector: 'http://127.0.0.1:8790', sending: false,
    id_prefix: null, opted_in: null, asked: false, pending_delete: false, last_delete_confirmed: null,
    last_send: null, interval_s: 3600 }
  vi_spy(api, 'telemetry', async () => t)
  vi_spy(api, 'telemetryAsked', async () => (t = { ...t, asked: true }))
  vi_spy(api, 'setTelemetry', async (enabled: boolean) => (t = { ...t, enabled, asked: true,
    id_prefix: null, opted_in: enabled ? '2026-11-16' : null, last_send: null }))
  vi_spy(api, 'telemetryUi', async () => ({ ok: true }))
  vi_spy(api, 'telemetryLog', async () => ({ pending: [], sent: [] }))
  // Field names only, copied from src/flackey/assets/telemetry_schema_v2.json: the sheet lists nothing else.
  vi_spy(api, 'telemetryCatalog', async () => ({ schema: 2, buckets: {},
    common: { event: {}, session_id: {}, seq: {}, event_date: {}, app_version: {}, os: {}, os_major: {}, arch: {}, channel: {} },
    events: {
    app_started: { telegram: {}, soulseek: {}, filing_format: {}, library_layout: {}, extended_mixes: {}, auto_update_check: {}, has_ffmpeg: {}, has_fpcalc: {}, library_tracks: {}, port_reachable: {}, days_since_opt_in: {}, previous_exit: {}, updated_from: {} },
    setup_step: { step: {}, action: {}, method: {}, error_code: {}, time_on_step: {}, rerun: {} },
    setup_finished: { total_time: {}, telegram_connected: {}, soulseek_connected: {}, folder_default: {}, filing_format: {} },
    request_added: { kind: {}, via: {}, playlist_tracks: {} },
    request_finished: { kind: {}, state: {}, failed_stage: {}, route: {}, identified_by: {}, reviewed: {}, passes: {}, lossless_outcome: {}, lossless_no_results: {}, spellings_tried: {}, bot: {}, interpret: {}, verify_tier: {}, filed_format: {}, source_format: {}, bit_depth: {}, tag_source: {}, extended_cut: {}, checks_run: {}, checks_refused: {}, refused_then_passed: {}, retries_by_owner: {}, wait_to_start: {}, total_time: {}, error_class: {}, failure_reason: {}, catalog_reason: {} },
    review_answered: { answer: {}, picked_rank: {}, candidates: {}, top_score: {}, reason_code: {}, wait: {} },
    request_action: { action: {}, from_state: {}, failed_stage: {}, count: {}, result: {} },
    lossless_attempt_finished: { provider: {}, purpose: {}, outcome: {}, spelling_index: {}, results_seen: {}, survivors: {}, picks_tried: {}, slow_switches: {}, slow_fallback: {}, search_time: {}, queue_wait: {}, first_byte: {}, transfer_time: {}, download_time: {}, speed: {}, file_size: {}, disk_full: {}, fingerprint_score: {} },
    quality_check: { route: {}, claimed_format: {}, sample_rate: {}, bit_depth: {}, tier: {}, reason_code: {}, edge_finding: {}, edge: {}, quant_finding: {}, quant_codec: {}, detectors_fired: {}, strength: {}, coverage: {}, integrity_failed: {}, encoder_family: {}, odd_blocksize: {}, duration_mismatch: {}, rule: {}, shadow_tier: {}, detector_version: {}, candidate_index: {}, run_time: {} },
    keep_anyway: { which: {}, rejection_kind: {}, tier: {}, route: {}, claimed_format: {}, reason_code: {}, detectors_fired: {}, strength: {}, coverage: {}, edge: {}, detector_version: {}, listened: {}, decision_delay: {}, result: {} },
    extended_offer_found: { status: {}, word: {}, gain: {}, filed_length: {} },
    extended_offer_answered: { answer: {}, result: {}, offer_age: {} },
    health_daily: { uptime: {}, soulseek_up: {}, telegram_up: {}, sessions: {}, crashed_sessions: {}, requests_finished: {} },
    update_step: { stage: {}, result: {}, to_version: {}, trigger: {}, error_code: {}, time: {} },
    source_status_changed: { source: {}, from: {}, to: {}, reason: {} },
    source_at_launch: { source: {}, state: {}, reason: {} },
    telegram_delivery: { stage: {}, result: {}, wait: {} },
    error_caught: { where: {}, exc_class: {}, module: {}, function: {}, line: {}, fatal: {} } } }))
}

const playlist: Playlist = { id: 1, source_url: 'https://open.spotify.com/playlist/x', name: 'Goa Set',
  created_at: '', updated_at: '', track_ids: [1], track_positions: [1], file: '/lib/Playlists/Goa Set.m3u8' }

/* An invented sidebar after a run of album links: enough rows to overflow a laptop window. */
const albumNames = ['Paper Moons', 'Harbour Lights', 'Night Swim', 'Glasshouse', 'Low Tide', 'Copper Sky',
  'Borrowed Light', 'A Long Night in the City', 'Slow Orbit', 'Second Summer', 'Salt and Static', 'Music for Empty Rooms',
  'The Quiet Hour', 'North of Here', 'Night Signals - Lantern', 'Walking With the Tide', 'Example Album']
const manyPlaylists: Playlist[] = [
  ...['Friday warm-up', 'Peak time', 'Sunrise set', 'Closing hour'].map((name, i) => ({ ...playlist, id: 100 + i, name,
    source_url: `https://open.spotify.com/playlist/${i}`, file: `/lib/Playlists/${name}.m3u8` })),
  ...albumNames.map((name, i) => ({ ...playlist, id: 200 + i, name: `Album - ${name}`, source_url: `https://open.spotify.com/album/${i}`,
    created_at: `2026-09-${String(i + 1).padStart(2, '0')}T12:00:00`, file: `/lib/Playlists/Album - ${name}.m3u8` })),
]

const sent = (peer: string, file: string, mb: number, state = 'Completed, Succeeded') => ({ id: `${peer}-${file}`, peer, file,
  folder: 'DJ Library', size: mb * 1e6, bytes: mb * 1e6, pct: 100, state, speed_bps: 0, started_at: null, ended_at: null })
const finishedUploads = ['Example Artist - Glasshouse.aiff', 'Second Artist - Summer.aiff', 'Night Signals - Tidal.aiff',
  'Night Signals - Lantern.aiff', 'Night Signals - Undertow.aiff', 'Night Signals - Breakwater.aiff', 'Night Signals - Drift.aiff',
  'Night Signals - Moonrise.aiff', 'Night Signals - Low Water.aiff']
const uploadFeed = { enabled: true, provider: 'soulseek', error: null,
  uploads: [
    { id: 'p1', peer: 'peer-alpha', file: 'Example Artist - A Long Night in the City.aiff', folder: 'Example Artist', size: 51.2e6, bytes: 25.6e6,
      pct: 50, state: 'InProgress', speed_bps: 3.4e6, started_at: null, ended_at: null },
    sent('peer-alpha', 'Example Artist - Second Light.aiff', 88),
    ...finishedUploads.map((f, i) => sent('peer-bravo', f, 72 + i * 7)),
    sent('peer-bravo', 'Night Signals - Slack Tide.aiff', 91, 'Completed, Errored'),
  ],
  summary: { total: 12, active: 1, completed: 11, peers: 2, bytes: 1.02e9 } }

function vi_spy<T extends object, K extends keyof T>(obj: T, key: K, impl: T[K]) {
  ;(obj as any)[key] = impl
}

const staged = scenario === 'stages' ? stageBundles() : []
/* A playlist that settles while the page watches (idea 9): it starts with one track downloading, then a
   'queue' event lands with every track finished -- 12 filed, 2 missing -- and the finish card appears. */
const finishRows: Bundle[] = scenario === 'batch-finished' ? (() => {
  const rows = Array.from({ length: 14 }, () => { const [a, t] = nextGoa(); return stageRow(a, t, 'done') })
  rows[3] = stageRow('Man With No Name', 'Teleport', 'fetching', { fetch_source: 'soulseek' })
  rows[9] = stageRow('Juno Reactor', 'Guardian Angel', 'queued')
  return rows
})() : []
const layout = scenario === 'row-layout' ? layoutRows() : []

/* Nothing is serving audio here, so every press would take a 404 and the element would fire `error` -- a
   screenshot of the playing card showing none of the playing card. So the whole clip is faked: `src` goes
   nowhere, `play` resolves, and a clock runs for 30 s, dispatching the `timeupdate`s the page drives its
   rail and its numeral from and the `ended` it fades on. That makes every state reachable by pressing the
   button -- the sliver for the first quarter second, then the fill, then the fade. The harness is proving
   the arrangement and the states, not the network behind them. Called by whichever scenarios have
   something to play; the prototype is patched once either way. */
function fakeAudio() {
  Object.defineProperty(HTMLMediaElement.prototype, 'src', { set() { /* no-op */ }, get: () => '' })
  let at = 0
  let clock = 0
  Object.defineProperty(HTMLMediaElement.prototype, 'currentTime', { get: () => at, set(v: number) { at = v } })
  Object.defineProperty(HTMLMediaElement.prototype, 'duration', { get: () => 30 })
  HTMLMediaElement.prototype.pause = function () { window.clearInterval(clock) }
  HTMLMediaElement.prototype.load = function () { window.clearInterval(clock); at = 0 }
  HTMLMediaElement.prototype.play = async function () {
    window.clearInterval(clock)
    at = 0
    clock = window.setInterval(() => {
      at = Math.min(30, at + 0.25)
      if (at >= 30) window.clearInterval(clock)
      this.dispatchEvent(new Event(at >= 30 ? 'ended' : 'timeupdate'))
    }, 250)
  }
}

scenarioSetup()

/* One `status` frame, after the first render has subscribed. `live` learns a transfer's position from the
   SSE stream and from nothing else, so without this the one downloading row draws an empty platter. */
if (scenario === 'stages') {
  const fetching = staged.find(b => b.request.state === 'fetching')!
  setTimeout(() => sources.forEach(es =>
    es.handlers['status']?.({ data: JSON.stringify({ fetch_progress: [stageProgress(fetching.request.id)] }) })), 200)
}
if (scenario === 'batch-finished') {
  setTimeout(() => {
    const at = (title: string) => finishRows.find(b => b.request.query_title === title)!.request
    Object.assign(at('Teleport'), { state: 'not_found', error_message: 'no copy turned up on Deezer or Soulseek',
      updated_at: '2026-09-22T09:14:00Z' })
    Object.assign(at('Guardian Angel'), { state: 'error', failed_stage: 'download', attempts: 5,
      error_message: 'gave up after 5 tries — every peer refused the transfer', updated_at: '2026-09-22T09:12:00Z' })
    sources.forEach(es => es.handlers['queue']?.({ data: '' }))
  }, 500)
}
if (scenario === 'row-layout') {
  setTimeout(() => sources.forEach(es =>
    es.handlers['status']?.({ data: JSON.stringify({ fetch_progress: layoutProgress() }) })), 200)
}

/* Done rows live in History: open it, so a plain headless screenshot of `unverified` shows them */
if (scenario === 'unverified') {
  setTimeout(() => [...document.querySelectorAll<HTMLElement>('[role="tab"]')]
    .find(t => t.textContent?.trim() === 'History')?.click(), 600)
}

createRoot(document.getElementById('root')!).render(<React.StrictMode><App /></React.StrictMode>)
/* `?drop=1`: the stream from Flackey drops for good after the first load, for a picture of the reconnecting state.
   The page waits 5 s past an error before it calls the stream lost, so shoot after about 7 s. */
if (new URLSearchParams(window.location.search).get('drop')) {
  setTimeout(() => (lastEventSource() as unknown as { onerror?: () => void } | null)?.onerror?.(), 1000)
}
