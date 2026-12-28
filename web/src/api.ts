import { apiToken } from './session'

export type RequestState = 'queued'|'identifying'|'awaiting_review'|'fetching'|'verifying'|'filing'|'waiting_for_drive'|'done'|'duplicate'|'rejected'|'cancelled'|'not_found'|'error'
export interface Request { id:number; created_at:string; updated_at:string; raw_text:string; kind:string; state:RequestState;
  playlist_id:number|null; playlist_position:number|null; source_url:string|null; query_artist:string|null; query_title:string|null;
  query_version:string|null; query_duration_s:number|null; chosen_candidate_id:number|null; catalog_track_id:number|null;
  confidence:number|null; flag_reason:string|null; error_message:string|null; attempts:number; retry_after:string|null; track_id:number|null;
  fetch_source:string|null
  /** Where a run that ended in `error` stopped -- 'search' | 'choose' | 'download' | 'verify'. Stamped by
      `_set_state` from the state the row still held on its way into `error`, because the state itself is
      about to be overwritten and the stage is not recoverable after that. Null on rows written before the
      column existed, which read as Unknown rather than being guessed at. Required rather than optional: the serializer walks
      `dataclasses.fields`, so the key is always sent and is null only when unset, and a backend that
      stopped sending it would land every failed row in Unknown with nothing on screen saying so. That has
      to be a build break rather than a quiet one. (`reviewed` below is sent by the very same walk and is
      optional here anyway -- it predates this and is the weaker pattern, not the one to copy.) */
  failed_stage:string|null
  /** 1 once the request has been parked for the owner to choose; never cleared. The only durable record
      that a choice was ever asked for -- `flag_reason` is wiped when they answer. */
  reviewed?:number }
// `has_preview` is resolved when the candidate is enriched, not when a play is pressed: the bot already
// asks Deezer for the track and can keep the one boolean. Optional and nullable on purpose -- every row
// that predates the column, and every enrichment that failed, answers `null`, which means "unknown" and
// is offered a button like any other. Only an explicit `false` hides the control.
export interface Candidate { id:number; request_id:number; source:string; source_ref:string; artist:string; title:string; mix_name:string|null;
  duration_s:number|null; deezer_id:number|null; isrc:string|null; rank:number; score:number|null; catalog_track_id:number|null;
  has_preview?:boolean|null; album?:string|null
  /** The Deezer record's album cover: what an in-progress row shows until the catalog has a cover. */
  cover_url?:string|null }
export interface Catalog { id:number; artist:string; title:string; mix_name:string; label:string; genre:string; isrc:string|null; sub_genre:string|null;
  catalog_number:string|null; release_name:string|null; release_date:string|null; bpm:number|null; key:string|null; duration_ms:number|null; artwork_url:string|null
  /** The recording's first release, where it predates this release: the date the file's tags carry. Absent
      from an older server, and null when nothing earlier is known. */
  original_date?:string|null }
export interface TrackFormat { fmt:string; bit_depth:number|null; sample_rate:number|null; source:string; source_fmt:string|null; label:string }
export interface Track { id:number; path:string; fmt:string; bitrate_kbps:number; cutoff_hz:number; file_size:number; artist:string; title:string; mix_name:string;
  duration_s:number|null; isrc:string|null; catalog_track_id:number|null; request_id:number|null; added_at:string; verified_at:string|null; spectrogram_path:string|null;
  source:string; source_fmt:string|null; bit_depth:number|null; sample_rate:number|null; format?:TrackFormat; catalog:Catalog|null
  /** The date written into this file's tags (issue #181). Null on a row filed before it was kept; absent
      from an older server. Either way the page falls back to the catalogue record's date. */
  tag_date?:string|null
  /** What the file was checked against and how it came out. The page reads two kinds: `quality_check`, written
      only when the owner kept a copy the quality check refused (issue #97), and `version_check`, whose
      `status` is "unconfirmed" when nothing in the file said it is the version asked for (issue #172). */
  evidence?:{ kind:string; value:Record<string, unknown> }[] }
export interface Fingerprint { status:string; score:number|null; offset_s:number|null; reason:string|null }
export interface Attempt { id:number; request_id:number; provider:string; created_at:string; query:string; outcome:string|null;
  fingerprint:Fingerprint|null; spectrogram_path:string|null; first_byte_ms:number|null; total_ms:number|null
  /** A `no_pick` whose searches came back empty, rather than with nothing close enough. Absent from an older
      server, which reads as the old wording. */
  no_results?:boolean }
/** `kind` says which check the file failed -- 'quality' (the spectral check) or 'different_recording'
    (genuine audio, wrong track). Optional so a fixture or a row written before the column existed still
    type-checks; absent reads as 'quality', which is all there was then. */
export interface Rejection { id:number; request_id:number; reason:string; bitrate_kbps:number|null; cutoff_hz:number|null; spectrogram_path:string|null; created_at:string; kind?:string
  /** Set only on a different-recording rejection whose file was kept, and cleared the moment that file is
      filed or deleted. The page reads it as "is there something to play", never as a path. */
  audio_path?:string|null }
/** Which audio the request was fingerprinted against, so a row saying "a different recording" can say
    different from what. `deezer` is playable through `referenceAudioUrl`; `youtube` is the owner's own
    video, which only they have, so the page links to it at `excerpt_start_s`. */
export interface Reference { kind:'youtube'|'deezer'; ref:string; excerpt_start_s:number|null }
export interface Bundle { request:Request; candidates:Candidate[]; catalog:Catalog|null; track:Track|null; rejection:Rejection|null; attempt?:Attempt|null
  reference?:Reference|null
  /** A Soulseek copy the quality check refused, held beside whatever was filed instead (issue #97) */
  held?:Rejection|null
  /** The Soulseek file the owner picked from a search by name. Null or absent on every other request. */
  picked?:PickedFile|null }
/** `held` while a check doubts the file and the owner has not decided: it is out of the library, there to be
    heard at `audio`. `listened`: heard for long enough that it may be kept. */
export interface PickedFile { filename:string; folder:string; extension:string; size:number; length_s:number|null
  sample_rate:number|null; bit_depth:number|null
  held?:{ rejection_id:number; warnings:PickWarning[]; listened:boolean; audio:string }|null
  discarded?:boolean }
export type PickWarning = 'quality'|'different_recording'|'recording_not_checked'
/** One file from a search by name. `ref` names it to `pickResult`; `guess` is read from the file's name. */
export interface SearchResult { ref:string; filename:string; folder:string; length_s:number|null; extension:string
  bit_depth:number|null; sample_rate:number|null; size:number; free_slot:boolean; queue_length:number; sharers:number
  in_library:boolean; guess:{ artist:string|null; title:string; version:string|null } }
export interface SearchAnswer { status:'ok'|'no_results'|'cancelled'; results:SearchResult[]; total:number
  /** MP3 and other files that are not listed */
  hidden_formats:number; hidden_unsuitable:number }
export interface Playlist { id:number; source_url:string; name:string; created_at:string; updated_at:string; track_ids:number[]; track_positions?:number[]; file:string }
/** The "Flackey - New" playlist: what was filed since the owner last said they imported into Rekordbox.
    `through` is the newest of those tracks, sent back with "I've imported these". */
export interface NewSinceImport { count:number; file:string; through:string|null }
/** One line of a library track's receipt: `ok` true a pass, false a failure, null a plain fact or not checked. */
export interface ReceiptCheck { label:string; value:string; ok:boolean|null; note:string|null }
export interface Recheck { checked_at:string; status:'checked'|'missing'|'error'; tier?:string; reason?:string }
/** Why the library trusts a filed file: where it came from and every check it went through. */
export interface Receipt { track_id:number; asked_for:string|null; filed_at:string; replaced_at:string|null; format:string
  lossless_source:boolean; kept_anyway:boolean; unverified:boolean; checks:ReceiptCheck[]; has_spectrogram:boolean; recheck:Recheck|null }
export interface RecheckRun { state:'idle'|'running'|'done'|'stopped'|'error'; done:number; total:number; flagged:number }
export interface Stats { tracks:number; bytes:number; playlists:number; rejections:number; library_root:string; playlist_dir:string; requests_by_state:Record<string,number> }
export interface ProviderHealth { name:string; status:string; username:string|null }
export interface LosslessHealth { enabled:boolean; provider:ProviderHealth|null; fpcalc:boolean;
  attempts_24h:Record<string,number>; raw_mb:number }
/** Whether other Soulseek users can open a connection back to this Mac. `reachable` is the only answer
    that matters; the addresses exist so the panel can tell the owner what to forward and where, and are
    null whenever the router, the network or the check itself would not say. */
export interface SharingState { port:number|null; enabled:boolean; checking:boolean; mapping:'natpmp'|'upnp'|null
  reachable:boolean|null; public_ip:string|null; lan_ip:string|null; gateway:string|null; checked_at:string|null; error:string|null
  /** Closed on two checks a minute or more apart, so not a one-off false alarm. Only this turns the sidebar
      amber. Optional so a fixture written before it existed still type-checks. */
  closed_confirmed?:boolean }
export type Platform = 'mac' | 'windows' | 'linux'
export interface Health { ok:boolean; version:string; telegram_authorized:boolean; worker_running:boolean;
  setup_done:boolean; lossless?:LosslessHealth
  /** Whether this copy has Telegram API keys at all, and whether the owner left the source switched on.
      Optional so a fixture written before they existed still type-checks. */
  telegram_configured?:boolean; source_enabled?:boolean
  /** Paused because Telegram did not answer, not because the account is signed out: the same pause,
      but signing in is not what fixes it. Absent in fixtures written before it existed. */
  telegram_unreachable?:boolean
  /** Pushed on every `status` event, so a panel reading it re-renders without polling. Null before the
      sharing loop has published anything, absent in fixtures written before it existed. */
  sharing?:SharingState|null
  /** Which OS the server runs on. Optional so a fixture written before it existed still type-checks; the
      page treats an absent one as a Mac, which is what every copy before Windows was. */
  platform?:Platform
  /** Whether the library's drive is plugged in (`name` is the drive while it is not), and how many checked
      tracks wait for it. Null before the worker's first look, absent from an older server. */
  library_drive?:LibraryDrive|null }
export interface LibraryDrive { connected:boolean; name:string|null; waiting:number }
export interface FetchProgress { request_id:number; bytes:number; size:number; peer:string; pct:number
  speed_bps:number; pick:number; state:string
  /** Set only after the transfer, while the file is being checked, fingerprinted or converted. */
  phase?:string }
export interface PortInfo { port:number; host:string; public:boolean }
export interface Ranking { max_picks:number; max_queue:number|null; fingerprint_min:number }
export interface AppSettings { library_root:string; data_dir:string; version:string; telegram_configured:boolean;
  log_path:string; soulseek_enabled?:boolean; slskd_url?:string; slskd_downloads_dir?:string;
  lossless_filing_format?:string; filing_formats?:string[];
  /** AIFF on the Mac, FLAC on Windows (its window cannot play AIFF). Absent from an older server: AIFF. */
  default_filing_format?:string; auto_update_check?:boolean;
  /** Extended mixes (issue #187): 'off', 'ask' (offered on the Done row once found) or 'always'
   *  (downloaded instead). Absent from an older server: off. */
  extended_mixes?:ExtendedMixes;
  /** How new tracks are foldered: 'artist', 'month', 'day' or 'flat'. Absent from an older server: by artist. */
  library_layout?:string; library_layouts?:string[];
  ports?:{ app:PortInfo; sidecar:PortInfo; soulseek_listen:PortInfo }; ranking?:Ranking }
export type ExtendedMixes = 'off' | 'ask' | 'always'
export interface Submission { summary:string; request_ids:number[]; playlist_id:number|null; name:string; total:number; already_in_library:number; already_queued:number }
export interface Tools { ffmpeg:boolean; ffprobe:boolean; yt_dlp:boolean }
export interface Upload { id:string|null; peer:string; file:string; folder:string; size:number; bytes:number; pct:number;
  state:string; speed_bps:number; started_at:string|null; ended_at:string|null }
export interface UploadSummary { total:number; active:number; completed:number; peers:number; bytes:number }
export interface UploadFeed { enabled:boolean; provider:string|null; uploads:Upload[]; summary:UploadSummary; error:string|null }
export interface TelegramStatus { authorized:boolean; configured:boolean; phone_masked:string|null }
/** A code to scan -- or, when the account turns out to be signed in already, word that there is nothing
    to scan. A status check that could not reach Telegram says "not signed in", so the QR is asked for. */
export type QrStart = { state?: undefined; id:string; url:string; expires_at:string }
  | { state:'done'; phone_masked:string|null }
export interface SoulseekSetup { configured: boolean; username: string | null }
export interface SoulseekPassword { username: string | null; password: string }
export interface SoulseekConnect { state: 'idle' | 'connecting' | 'connected' | 'failed'
  username: string | null; error: string | null
  // Set only when Soulseek itself turned the name down: the one failure a different name can fix.
  taken?: boolean }
export interface SlskdSetup { installed: boolean; running: boolean; version: string }
export interface SlskdProgress { state: 'idle' | 'downloading' | 'extracting' | 'done' | 'error'; done: number; total: number; error: string | null }
export interface UpdateStatus { ok:boolean; current:string; newer:boolean; available:boolean; latest:string|null;
  /** False on a packaged copy whose release key is missing: it opens no installer at all. */
  verifiable?:boolean;
  /** Where this copy runs from, when that is not Applications and Applications has Flackey: no update offered. */
  elsewhere?:string|null;
  url:string|null; release_url:string|null; size:number|null; size_label:string|null; published_at:string|null;
  published_date:string|null; prerelease:boolean; error?:string
  /** Update replaces the app in place rather than opening the installer. False is the old flow. */
  seamless?:boolean; archive_url?:string|null; archive_size?:number|null; signature_url?:string|null }
/** Lives on the server, so leaving Settings mid-download and coming back finds it where it is. */
export interface UpdateDownload {
  state:'idle'|'downloading'|'verifying'|'staged'|'installing'|'ready'|'error'
  percent:number; received:number; total:number|null; version:string|null; path:string|null
  error:string|null
  seamless:boolean
  /** Transfers in flight, for the restart prompt: restarting loses them. */
  busy:number }

/** Usage stats (opt-in telemetry). A server with no client answers only `{available:false, enabled:false}`,
    so everything past those two is optional. */
export interface TelemetryState { available: boolean; enabled: boolean; mode?: 'on' | 'local' | 'off'
  collector?: string | null; sending?: boolean; id_prefix?: string | null; opted_in?: string | null
  /** The owner has answered the question once (Welcome, the one-time prompt or the Settings switch). */
  asked?: boolean
  pending_delete?: boolean; last_delete_confirmed?: string | null
  /** A delete the collector has not taken yet: how many tries, the last failure, and when it goes again. */
  delete_retry?: { attempts: number; error: string | null; next_at: string | null } | null
  /** A delete the server refused for good (wrong secret, unreadable request): no longer retried. */
  delete_refused?: { at: string | null; reason: string | null } | null
  last_send?: { status: string; events?: number; at: string; error?: string } | null; interval_s?: number }
/** Every event exactly as it was (or will be) sent. */
export interface TelemetryLog { pending: Record<string, unknown>[]; sent: Record<string, unknown>[] }
export type TelemetryUiEvent = 'setup_step' | 'setup_finished'

export class ApiError extends Error {
  constructor(public status: number, message: string) { super(message) }
}

/* Sent on every call. Another site's page can make the browser POST to loopback, and CORS hides only the
   reply -- but it cannot invent a header without turning the request into a preflighted one, and that
   preflight is refused. The server demands it on every state-changing request and on the routes that
   read a secret; its value carries nothing, that it is there at all is the whole signal. */
const APP_HEADERS = { 'content-type': 'application/json', 'x-flackey-app': '1' }

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  // The launch token (see session.ts) is what actually opens the API; read on every call, so a page that
  // adopted it after this module loaded still sends it.
  const headers = { ...APP_HEADERS, 'x-flackey-token': apiToken() ?? '', ...(init?.headers as Record<string, string> | undefined) }
  const res = await fetch(path, { ...init, headers })
  const body = res.status === 204 ? null : await res.json().catch(() => null)
  if (!res.ok) throw new ApiError(res.status, (body && body.detail) || res.statusText)
  return body as T
}
const post = <T,>(path: string, body?: unknown) => call<T>(path, { method: 'POST', body: body === undefined ? undefined : JSON.stringify(body) })
const del = <T,>(path: string) => call<T>(path, { method: 'DELETE' })

/** What only the page knows about where the bug happened. The server checks every field before it goes
    into the email or the zip, so this is a hint, not a claim. */
export interface BugContext { screen: string; window: [number, number]; display: [number, number]; pixel_ratio: number
  /** Set for "Report this failure": the report is then about this one request (issue #165). */
  request_id?: number }
/** Exactly what a report would carry: `files` are the redacted texts the zip will hold, so the drill-down
    shows the bytes that leave rather than a description of them. */
export interface BugPreview {
  /** Names this preview on the server: Send sends exactly it, plus the words typed (review of #279). */
  preview_id?: string
  summary: [string, string][]; files: { name: string; text: string }[]; log_lines: number
  /** The one-line diagnosis of a failure report; null for a general bug report. */
  diagnosis?: string | null
  /** Whether this copy can send the report to the Flackey server itself (issue #279); email otherwise. */
  server?: boolean }
export interface BugSent { file: string; to: string; subject: string; body: string }
/** The server's answer to Send (issue #279). `sent` only when it said it kept the report; otherwise `error`
    says why in plain words and the page offers email. The zip is saved either way. */
export interface BugUploaded { sent: boolean; file: string; reference?: string | null; error?: string | null }

export const api = {
  // Sets the cookie `<audio>`, `<img>` and the event stream ride on, since none of them can send the token.
  session: () => post<{ ok: boolean }>('/api/session'),
  health: () => call<Health>('/api/health'),
  queue: () => call<Bundle[]>('/api/queue'),
  submit: (url: string) => post<Submission>('/api/requests', { url }),
  choose: (rid: number, cid: number) => post<Request>(`/api/requests/${rid}/choose/${cid}`),
  cancel: (rid: number) => post<Request>(`/api/requests/${rid}/cancel`),
  retry: (rid: number) => post<Request>(`/api/requests/${rid}/retry`),
  /** Skip a waiting row's backoff; refused (400) once the row is no longer waiting. */
  tryNow: (rid: number) => post<Request>(`/api/requests/${rid}/try-now`),
  /** Search Soulseek by name. "link": the text holds a link, so nothing was searched; send it to `submit`. */
  search: (text: string, id: string, signal: AbortSignal) =>
    call<SearchAnswer | { status: 'link' }>('/api/search', { method: 'POST', body: JSON.stringify({ text, id }), signal }),
  cancelSearch: (id: string) => post<{ cancelled: boolean }>('/api/search/cancel', { id }),
  pickResult: (pick: { ref: string; artist: string; title: string; version: string }) =>
    post<{ status: 'added' | 'already_added'; request_id: number }>('/api/search/pick', pick),
  /** The held file of a pick was played for this long; `accept` keeps it once it was heard. */
  heardHeld: (rid: number, rejection_id: number, seconds: number) =>
    post<unknown>(`/api/requests/${rid}/held/listened`, { rejection_id, seconds }),
  discardHeld: (rid: number, rejection_id: number) => post<unknown>(`/api/requests/${rid}/held/discard`, { rejection_id }),
  accept: (rid: number) => post<Request>(`/api/requests/${rid}/accept`),
  /** Keep it anyway, for the lossless copy the quality check held back (issue #97) */
  keepHeld: (rid: number) => post<Request>(`/api/requests/${rid}/keep-held`),
  retryFailed: (ids: number[]) => post<{ retried: number[]; skipped: number[] }>('/api/requests/retry-failed', { ids }),
  removeRequest: (id: number) => del<{ ok: boolean }>('/api/requests/' + id),
  removeRequests: (ids: number[]) => post<{ removed: number[]; skipped: number[] }>('/api/requests/remove', { ids }),
  clearFailed: () => post<{ removed: number[] }>('/api/requests/clear-failed'),
  /** Every failed track as a text file in Downloads, shown in the file manager (idea 8). */
  exportMissing: () => post<{ path: string; count: number }>('/api/requests/export-missing'),
  library: (q?: string, playlistId?: number | null) => {
    const p = new URLSearchParams()
    if (q) p.set('q', q)
    if (playlistId != null) p.set('playlist_id', String(playlistId))
    const qs = p.toString()
    return call<Track[]>(`/api/library${qs ? '?' + qs : ''}`)
  },
  /** `missing`: files gone but kept, because too many went at once to forget them without asking;
      `forgetMissing` forgets them. `reachable` is false while the library folder is missing (a drive unplugged). */
  refreshLibrary: (forgetMissing = false) => post<{ removed: number; missing: number; reachable: boolean; drive?: string | null }>(
    '/api/library/refresh', forgetMissing ? { forget_missing: true } : undefined),
  receipt: (trackId: number) => call<Receipt>(`/api/library/${trackId}/receipt`),
  recheckTrack: (trackId: number) => post<Receipt>(`/api/library/${trackId}/recheck`),
  recheckStatus: () => call<RecheckRun>('/api/library/recheck'),
  recheckLibrary: () => post<RecheckRun>('/api/library/recheck'),
  stopRecheck: () => post<RecheckRun>('/api/library/recheck/stop'),
  newSinceImport: () => call<NewSinceImport>('/api/library/new'),
  markImported: (through: string) => post<NewSinceImport>('/api/library/new/imported', { through }),
  /** Get extended: download the extended mix on offer and swap it in for the filed track (issue #187). */
  getExtended: (trackId: number) =>
    post<{ ok: boolean; message: string; swapped: boolean }>(`/api/lossless/extended/${trackId}`),
  /** Keep this: the filed version stays and the offer goes away. */
  keepThis: (trackId: number) => post<{ ok: boolean }>(`/api/lossless/extended/${trackId}/keep`),
  upgradeTrack: (trackId: number) =>
    post<{ ok: boolean; message: string; upgraded: boolean }>(`/api/lossless/upgrade/${trackId}`),
  playlists: () => call<Playlist[]>('/api/playlists'),
  stats: () => call<Stats>('/api/stats'),
  settings: () => call<AppSettings>('/api/settings'),
  /** `trigger` says who asked, for the `update_step` usage stat: the app's own check (at launch, then daily) or Settings. */
  update: (trigger: 'auto' | 'manual') => call<UpdateStatus>(`/api/update?trigger=${trigger}`),
  // No URL is passed: the server looks the release up again for itself, so a page left open on a stale
  // check cannot name what gets downloaded and opened.
  installUpdate: () => post<UpdateDownload>('/api/update/install'),
  updateProgress: () => call<UpdateDownload>('/api/update/progress'),
  openRelease: () => post<{ ok: boolean; url: string }>('/api/update/release'),
  restartForUpdate: () => post<UpdateDownload>('/api/update/restart'),
  bugPreview: (ctx: BugContext) => post<BugPreview>('/api/bug-report/preview', ctx),
  sendBugReport: (body: BugContext & { description: string; steps: string; via: 'gmail' | 'mail'; preview_id?: string }) => post<BugSent>('/api/bug-report', body),
  uploadBugReport: (body: BugContext & { description: string; steps: string; preview_id: string }) => post<BugUploaded>('/api/bug-report/upload', body),
  revealBugReport: () => post<{ ok: boolean }>('/api/bug-report/reveal'),
  saveSettings: (library_root: string, extra: Partial<{ lossless_filing_format: string; library_layout: string; auto_update_check: boolean;
    extended_mixes: ExtendedMixes }> = {}) =>
    call<AppSettings>('/api/settings', { method: 'PUT', body: JSON.stringify({ library_root, ...extra }) }),
  reveal: (path: string) => post<{ ok: boolean }>('/api/reveal', { path }),
  pickFolder: (initial: string | null) => post<{ path: string | null }>('/api/pick-folder', { initial }),
  pickFolderAvailable: () => call<{ available: boolean }>('/api/pick-folder/available'),
  tools: () => call<Tools>('/api/tools'),
  setupDone: () => post<{ setup_done: boolean }>('/api/setup/done'),
  setupReset: () => post<{ setup_done: boolean }>('/api/setup/reset'),
  telegramStatus: () => call<TelegramStatus>('/api/telegram/status'),
  telegramKeys: (api_id: string, api_hash: string) => post<{ configured: boolean }>('/api/telegram/keys', { api_id, api_hash }),
  telegramSource: (enabled: boolean) => post<{ source_enabled: boolean }>('/api/telegram/source', { enabled }),
  skipTelegram: () => post<{ source_enabled: boolean }>('/api/telegram/skip'),
  qrStart: () => post<QrStart>('/api/telegram/qr'),
  qrState: (id: string) => call<{ state: 'waiting' | 'password_needed' | 'done' | 'expired' | 'unknown' }>(`/api/telegram/qr/${id}`),
  password: (password: string) => post<{ state: string }>('/api/telegram/password', { password }),
  sendCode: (phone: string) => post<{ ok: boolean }>('/api/telegram/phone', { phone }),
  signIn: (phone: string, code: string) => post<{ state: 'done' | 'password_needed' }>('/api/telegram/code', { phone, code }),
  logout: () => post<{ ok: boolean }>('/api/telegram/logout'),
  uploads: () => call<UploadFeed>('/api/lossless/uploads'),
  soulseekSetup: () => call<SoulseekSetup>('/api/setup/soulseek'),
  saveSoulseek: (username: string, password: string) =>
    post<{ ok: boolean; restart_required: boolean; connecting: boolean }>('/api/setup/soulseek', { username, password }),
  // Its own path, not a field on soulseekSetup: that one is polled, and a secret must not ride along
  // on a poll. It exists at all because Soulseek has no password reset -- see the route's docstring.
  soulseekPassword: () => call<SoulseekPassword>('/api/setup/soulseek/password'),
  slskdCredentials: () => call<{ username: string; password: string }>('/api/setup/slskd/credentials'),
  soulseekConnectStatus: () => call<SoulseekConnect>('/api/setup/soulseek/status'),
  connectSoulseek: () => post<SoulseekConnect>('/api/setup/soulseek/connect'),
  slskdSetup: () => call<SlskdSetup>('/api/setup/slskd'),
  installSlskd: () => post<{ state: SlskdProgress['state'] }>('/api/setup/slskd'),
  slskdProgress: () => call<SlskdProgress>('/api/setup/slskd/progress'),
  sharing: () => call<SharingState>('/api/sharing'),
  // Answers with `checking: true` and does the work behind it: the result arrives on the status event,
  // not in this response. 409 when there is no Soulseek account to share anything from.
  checkSharing: () => post<SharingState>('/api/sharing/check'),
  // Same shape as checkSharing, but asks the router to open the port again first, even if it said yes before.
  fixSharing: () => post<SharingState>('/api/sharing/fix'),
  telemetry: () => call<TelemetryState>('/api/telemetry'),
  // Turning it off deletes what was sent: the server queues the delete to the collector.
  setTelemetry: (enabled: boolean) => call<TelemetryState>('/api/telemetry', { method: 'PUT', body: JSON.stringify({ enabled }) }),
  telemetryNewId: () => post<TelemetryState>('/api/telemetry/new-id'),
  /** "Not now", a dismissed prompt, or Welcome left without a choice: stats stay off, the question is not asked again. */
  telemetryAsked: () => post<TelemetryState>('/api/telemetry/asked'),
  telemetryLog: () => call<TelemetryLog>('/api/telemetry/log'),
  // Dropped by the server unless the owner opted in, so the page may always post.
  telemetryUi: (event: TelemetryUiEvent, fields: Record<string, string | boolean>) =>
    post<{ ok: boolean }>('/api/telemetry/ui', { event, fields }),
}
export const spectrogramUrl = (rejectionId: number) => `/api/rejections/${rejectionId}/spectrogram.png`
export const trackSpectrogramUrl = (trackId: number) => `/api/library/${trackId}/spectrogram.png`
// Not a fetch: the `<audio>` element asks for this itself and follows the 302 to Deezer's CDN. The route
// resolves the signed sample URL upstream on every request, so this is built at the moment play is
// pressed -- never set on an element that is only sitting there.
export const candidatePreviewUrl = (candidateId: number) => `/api/candidates/${candidateId}/preview`
// The refused copy, served off this machine rather than resolved upstream -- so unlike the two above it is
// a stable URL, and replaying it while comparing does not go back to the network.
export const rejectedAudioUrl = (rejectionId: number) => `/api/rejections/${rejectionId}/audio`
// The Deezer half of the reference, resolved at play time for the same signature reason as a candidate's.
export const referenceAudioUrl = (requestId: number) => `/api/requests/${requestId}/reference/audio`
