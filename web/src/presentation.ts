import type { Bundle, Candidate, FetchProgress, LibraryDrive, PickWarning, Platform, Playlist, Request, RequestState } from './api'
import { candidatePreviewUrl, referenceAudioUrl, rejectedAudioUrl, spectrogramUrl } from './api'
import { revealLabel } from './platform'

export const STEPS = ['Search', 'Choose', 'Download', 'Verify', 'Done'] as const
/* A rung earns its place if the request can stop on it: Search ends in not_found, Choose waits on the owner
   indefinitely, Download ends in error, Verify ends in rejected. Filing ends in nothing -- a name clash with
   a track already there is a duplicate, which is a success -- so it got a rung the owner only ever watched
   flash past. The ladder's job is saying how far a track got when it stopped, and File never stopped one. */
/** Hover text for each rung. Here rather than in Stepper.tsx for the same reason the "step N of 6" counter
 *  went: two places describing one ladder disagreed the moment the map below changed. */
export const STEP_TIPS: Record<string, string> = {
  Search: 'Working out which track this is: the official title, remix name and release from Deezer, matched against the video\'s audio when there is one. If Deezer has nothing, Soulseek is searched with the track\'s own name.',
  Choose: 'More than one copy could be the right one and none of them won outright, so it is waiting on you. Most tracks skip this.',
  Download: "Pulling the file down. Soulseek first for a lossless copy, which can mean waiting in a stranger's queue; Deezer as the fallback. A Soulseek copy is also checked and fingerprinted here, before it moves on.",
  Verify: 'Checking it is the recording you asked for, and looking for signs of a lossy source: a sharp edge in the spectrum, often near 16 kHz, or traces of an earlier MP3 or AAC encode. A clean result is consistent with lossless, not proof of it.',
  Done: 'Tagged with artist, title, remix and artwork, and filed in your library folder. No BPM or key — Rekordbox works those out on import.',
}
/** `paused` is the parked row's rung: a hollow ring where `current` is a filled pulsing dot. Without it a
 *  row waiting out a backoff draws four identical grey rungs -- the same picture as a track that has not
 *  started -- which is how the largest category on screen came to have no name at all. */
export type Dot = 'done' | 'current' | 'pending' | 'paused'
/** One rung of the ladder: the name and the state are rendered together, never as two separate widgets. */
export interface StepView { name: string; state: Dot }
/** Evidence that the file is what it claims to be - the fingerprint match and the spectrogram cutoff. */
/** `ok` null: a plain fact, neither a pass nor a failure. `title`: the reason, on hover. */
export interface CheckView { label: string; value: string; ok: boolean | null; title?: string
  /** Said as a sentence of its own, `label`, with no mark: `warn` on a held pick, `own` on a filed one. */
  say?: 'warn' | 'own' }
export type Tone = 'muted' | 'amber' | 'green' | 'red' | 'text'
export type Bucket = 'progress' | 'needs' | 'done' | 'failed'
export interface RowAction { label: string
  /** A longer word on the button, shown on hover and focus. */
  tip?: string
  kind: 'reveal' | 'retry' | 'tryNow' | 'why' | 'cancel' | 'remove' | 'accept' | 'report' | 'extended' | 'keep' | 'keepHeld'
    | 'keepPick' | 'discardPick' | 'searchAgain'; path?: string }
/** A longer version of a filed track, found on Soulseek after it was filed (issue #187). `offer` until the
 *  owner answers it; `swapped` once Get extended has put it in the track's place. `busy` while that runs. */
/** A lossless copy from Soulseek the quality check refused and the worker held instead of deleting (issue
 *  #97): the row plays it and offers to keep it in place of what was filed. */
export interface HeldView { label: string; tip: string; sample: SampleView; replaces: boolean }
export interface ExtendedOfferView { state: 'offer' | 'swapped'; label: string; tip: string; busy?: boolean }
/** One thing the page's single <audio> can be pointed at. `key` is what the player compares against to
 *  decide which control is lit -- a string, not a candidate id, because since issue #92 three different
 *  kinds of audio can be playing and only one of them belongs to a candidate. */
export interface SampleView { key: string; label: string; url: string }
/** The two sides of "a different recording", for the rejected row that has to let the owner judge it.
 *  `found` is the copy that was refused, played off this machine. `reference` is what it was compared
 *  against -- playable when that was a Deezer preview, and a link to the owner's own video when it was
 *  not, because nothing here keeps a copy of their video's audio. Either half can be missing: a row whose
 *  kept file was cleaned up, a request with no stored reference at all. */
export interface SamplesView { found: SampleView | null; reference: SampleView | null; video: { url: string; at: string } | null
  /** `compare` for a different recording: what was asked for against what was found. `listen` for a copy the
   *  quality check refused (issue #97): there is nothing to compare it with -- the reference is a 30 s
   *  preview, lossy itself -- so the block plays the found copy alone. */
  kind: 'compare' | 'listen'
  /** A held file the owner picked from a search: kept only once listened to, and `note` says what keeping
   *  does. Absent on every other row. */
  pick?: { listened: boolean; note: string } }
export interface CandidateView { id: number; title: string; version: string; score: number | null; length: string; lengthNote: string; chosen: boolean
  /** Null when Deezer has no sample for this record, which is known before the card is drawn -- so the
   *  card shows no play control at all rather than a dead one. Built here rather than in the page,
   *  because this is where every other thing a control needs is decided. */
  sample: SampleView | null }
export interface RejectionView { reason: string; cutoffKhz: number | null; caption: string; spectrogramUrl: string | null }
/** Why a row is sitting in a list called "Failed" and whether it can come back. Present on failed rows
 *  only -- the ones the owner is looking at when they ask that question. */
export interface OutcomeView { retryable: boolean; note: string }
/** A short word on the right rail for a row that is moving but has nothing else to show there yet, so it
 *  does not read as stuck. `connecting`: a Soulseek download with no transfer frame yet. `upnext`: a queued
 *  track the worker has not picked up. */
export interface PillView { kind: 'connecting' | 'upnext'; label: string
  /** The line under the status, where a transfer's bytes go once it has some. */
  detail?: string }
export interface RowView {
  id: number; title: string; version: string | null; status: string; statusTone: Tone
  pill?: PillView | null
  /** Stop, as a quiet link under the status, on a row whose rail button is something else (a waiting row's
   *  Try now). The rail has one button slot, and the wait still needs its way out. */
  stopLink?: RowAction | null
  steps: StepView[] | null; tag: string | null; dimmed: boolean; washed: boolean
  action: RowAction | null; candidates: CandidateView[] | null; rejection: RejectionView | null
  artworkUrl: string | null; rejected: boolean; retryInSeconds: number | null; bucket: Bucket; removable: boolean
  /** Where this row is, or where it stopped. One field, not two: `stageOf` has already folded the
   *  `failed_stage` column in, so nothing downstream has to know the column exists. */
  stage: Stage | null
  /** Whether "Retry all" would take this row. Narrower than having a retry button: a track the owner
   *  stopped has the button and is not swept. The page counts the sweep from this rather than from the
   *  button, so the count beside "Retry all" is the number of rows it will actually move. */
  sweepable: boolean
  /** Whether the row offers "Report this failure" (issue #165). */
  reportable: boolean
  formatLabel: string | null; checks: CheckView[]
  progress: ProgressView | null; fallback: FallbackView | null; outcome: OutcomeView | null
  /** The owner prefers extended mixes and none turned up: what was filed instead (issue #187). */
  extendedNote: string | null
  /** An extended mix on offer for this filed track, or the note that one was swapped in (issue #187). */
  extendedOffer: ExtendedOfferView | null
  held?: HeldView | null
  samples: SamplesView | null
  /** Store searches for a track Flackey gave up on (idea 8): opened in the browser, never fetched here. */
  storeLinks?: StoreLink[] | null
  /** Offers another search for a pick that came to nothing. */
  searchAgain?: boolean
}
export interface StoreLink { label: string; url: string }
/** A live transfer's position. Every downloading row has one of these -- they all run at once. */
export interface ProgressView { pct: number | null; label: string }
/** This track is on the lossy Deezer copy and why, so a miss is visible rather than silent. */
export interface FallbackView { label: string; reason: string }
/** What the batch bar above a group draws. `inFlight` is working *right now*: a row parked on a backoff is
 *  `queued`, so it sits in the `progress` bucket while doing nothing, and counting it as in progress is the
 *  exact claim the segmented bar exists to correct. It gets its own `waiting` count instead.
 *  `filed + inFlight + needsChoice + waiting + forDrive + failed === total`, which is what lets the bar fill the width
 *  without an unexplained gap. `failedStages` splits the failures by where they stopped, for the Failed
 *  tab's own bar. */
export interface GroupSummary { filed: number; total: number; needsChoice: number; rejected: number; inFlight: number
  waiting: number; failed: number; pct: number
  /** Checked and tagged, waiting for the library's drive to be plugged in: not a retry, so not `waiting`. */
  forDrive: number; failedStages: Record<Stage, number> }
export interface GroupView { key: string; name: string; summary: GroupSummary; rows: RowView[] }
export interface PresentOpts {
  libraryRoot: string; telegramAuthorized: boolean; now: Date; whyOpen: boolean
  soulseekConnected?: boolean
  /** Whose word for the file manager the reveal button uses. A Mac when absent. */
  platform?: Platform
  /** One entry per track currently transferring; the row picks out its own by request id. */
  fetchProgress?: FetchProgress[] | null
}

/** "1 track", "3 tracks": every count the page prints beside a noun goes through here, so none of them
 *  reads "1 tracks". `many` for the nouns that do not just take an s. */
export const plural = (n: number, one: string, many = `${one}s`) => `${n.toLocaleString()} ${n === 1 ? one : many}`
/** The banner while the library's drive is unplugged, or null while it is plugged in (or not known yet).
 *  Says how many checked tracks are waiting, since those are what the owner gets back by plugging it in. */
export function driveBannerText(d: LibraryDrive | null | undefined): string | null {
  if (!d || d.connected) return null
  const head = `Your music drive (${d.name ?? 'external drive'}) isn't connected.`
  if (!d.waiting) return `${head} New tracks will wait and be filed when you plug it in.`
  return `${head} ${plural(d.waiting, 'track')} ${d.waiting === 1 ? 'is' : 'are'} waiting and will be filed when you plug it in.`
}
export const mmss = (s: number | null | undefined) => s == null ? '?:??' : `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
export const gb = (bytes: number) => bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${Math.round(bytes / 1e6)} MB`
// `done` is the last index, not one past it: the old value indexed past STEPS, so the Done rung could never
// read as reached. `filing` rides on Verify rather than on Done -- it has no rung of its own now, and a Done
// rung pulsing amber on a track that is not filed yet claims the very thing the ladder exists to report.
// So on a Soulseek row -- which skips VERIFYING outright, having verified inside the attempt -- Verify is
// amber for the seconds the file is being tagged and moved. The row's own words say "Tagging and filing"
// while it is, and the rung behind it has been reached; the alternative reads as finished when it is not.
const STEP_OF: Partial<Record<RequestState, number>> = { queued: 0, identifying: 0, awaiting_review: 1, fetching: 2, verifying: 3, filing: 3, waiting_for_drive: 3, done: 4, duplicate: 4 }
const COMPLETE: RequestState[] = ['done', 'duplicate']
const SOURCE_LABEL: Record<string, string> = { soulseek: 'Soulseek', deezer: 'Deezer', deezer_bot: 'Deezer' }
const sourceLabel = (s: string | null | undefined) => s ? SOURCE_LABEL[s] ?? s : null
export const stepIndex = (state: RequestState): number | null => STEP_OF[state] ?? null
const BUCKET_OF: Record<RequestState, Bucket> = {
  queued: 'progress', identifying: 'progress', fetching: 'progress', verifying: 'progress', filing: 'progress',
  waiting_for_drive: 'progress',
  awaiting_review: 'needs',
  done: 'done', duplicate: 'done',
  rejected: 'failed', not_found: 'failed', error: 'failed', cancelled: 'failed',
}
export const bucketOf = (state: RequestState): Bucket => BUCKET_OF[state]
/** A file the owner picked from a search that a check doubts. Its state is `rejected`, like a refused copy's,
 *  but nothing is over: it waits for the owner. So these two, and not the state alone, say where a row is. */
const heldPick = (b: Pick<Bundle, 'picked'>) => b.picked?.held ?? null
/** A picked file that was held and has vanished from the disk: the server no longer calls it held. */
const goneFrom = (b: Bundle) => b.request.state === 'rejected' && b.picked != null && !heldPick(b) && !b.picked.discarded && hasKeptCopy(b.rejection)
export const bucketFor = (b: Pick<Bundle, 'request' | 'picked'>): Bucket => heldPick(b) ? 'needs' : bucketOf(b.request.state)
export const stageFor = (b: Pick<Bundle, 'request' | 'picked'>): Stage | null => heldPick(b) ? 'choose' : stageOf(b.request)

/* Where a request is in the pipeline and, once it has stopped, where it stopped. One vocabulary for both
   questions: they are the same axis read at two points in time, and a second set of names would drift from
   the ladder the rows already draw. The names are the STEPS ladder lowercased, plus the two answers that
   are not rungs -- `waiting` (parked on a backoff, doing nothing) and `stopped` (the owner did it). */
export type Stage = 'search' | 'choose' | 'download' | 'verify' | 'waiting' | 'stopped' | 'unknown'
/* A total Record, not a Partial: a thirteenth state must fail the build here rather than fall through to
   `undefined` and reach the chips as a filter that counts nothing. `null` means "finished, no stage" --
   BUCKET_OF and FINALITY_OF are total for the same reason. Three of the four failure states say where they
   stopped by their own name -- `not_found` only ever comes from identify, `rejected` only from verify,
   `cancelled` is always the owner -- so only `error` needs the column below. */
const STAGE_OF: Record<RequestState, Stage | null> = {
  queued: 'search', identifying: 'search',
  awaiting_review: 'choose',
  fetching: 'download',
  verifying: 'verify', filing: 'verify', waiting_for_drive: 'verify',
  done: null, duplicate: null,
  not_found: 'search', rejected: 'verify', cancelled: 'stopped',
  error: 'unknown',          // the failed_stage column overrides this whenever it has an answer
}
const STAGES: readonly Stage[] = ['search', 'choose', 'download', 'verify', 'waiting', 'stopped', 'unknown']
/** Checked rather than cast: `failed_stage` is a free-text column, and a value this vocabulary does not
 *  know would otherwise reach the UI as a filter no chip offers and a bar segment nothing draws. */
const isStage = (s: string | null | undefined): s is Stage => s != null && (STAGES as readonly string[]).includes(s)
/** The one answer to "where is this track". Both tabs and all three widgets ask it here.
 *  A freshly queued request is about to search; a re-queued one is parked, and calling that "searching" is
 *  the claim this whole axis exists to correct -- both the quick RETRY_BACKOFF_S ladder and the 6 h
 *  `_wait_for_soulseek` park land in `waiting`, because neither is doing anything. So does a checked track
 *  waiting for the library's drive to be plugged in. */
export const stageOf = (r: Request): Stage | null =>
  r.state === 'error' ? (isStage(r.failed_stage) ? r.failed_stage : 'unknown')
    : (r.state === 'queued' && r.retry_after) || r.state === 'waiting_for_drive' ? 'waiting'
      : STAGE_OF[r.state]

/** What the list is narrowed to. `Bucket` and `Stage` share no value, so one predicate picks the right
 *  axis with no branching and no second state to keep in step. */
export type Filter = Bucket | Stage | 'all'
/** The one row predicate. Exported because the Failed tab's sentence has to count the same population the
 *  rows and the "Retry all" button do, and two spellings of one predicate is how they came to disagree. */
export const matchesFilter = (b: Pick<Bundle, 'request' | 'picked'>, filter: Filter): boolean =>
  filter === 'all' || bucketFor(b) === filter || stageFor(b) === filter

/* Whether anything can still move a request out of the state it is in. A plain `Record`, not a Set of the
   interesting ones: a thirteenth state then fails the build here instead of quietly classifying itself as
   final and appearing in the Failed list with nothing to say about it.
   - `open`: the pipeline still has it, so the question does not arise.
   - `retryable`: stopped by the pipeline running out of road, and `Worker.retry` takes it back. "Retry all"
     sweeps exactly these -- `SWEEPABLE_STATES` in src/flackey/models.py.
   - `stopped`: the owner stopped it. `Worker.retry` takes it back too, so the row has a Try again button,
     but a sweep leaves it alone: one deliberate press to undo one deliberate stop (issue #92). Together
     with `retryable` this is exactly `RETRYABLE_STATES`, and `test_failed_states_match_the_ui` fails if
     these lists disagree, because a button offering a retry the worker refuses is the confusion this whole
     table exists to end.
   - `final`: nothing in the app moves it again. `done` and `duplicate` are final because they succeeded;
     `rejected` because a file was checked and failed -- another pass would fetch it to fail it again, so only
     "Keep it anyway" once the owner has listened to it. */
export type Finality = 'open' | 'retryable' | 'stopped' | 'final'
const FINALITY_OF: Record<RequestState, Finality> = {
  queued: 'open', identifying: 'open', awaiting_review: 'open', fetching: 'open', verifying: 'open', filing: 'open',
  waiting_for_drive: 'open',
  done: 'final', duplicate: 'final',
  error: 'retryable', not_found: 'retryable',
  rejected: 'final', cancelled: 'stopped',
}
/** The one answer to "can the owner press a button and have this tried again?". Every retry affordance in
 *  the UI asks this rather than carrying its own list of states, which is how the Failed badge and the
 *  "Retry all" button came to count different things. */
export const canRetry = (state: RequestState): boolean =>
  FINALITY_OF[state] === 'retryable' || FINALITY_OF[state] === 'stopped'
/** …and the one answer to "does *Retry all* take it?", which is the narrower question. */
export const sweptByRetryAll = (state: RequestState): boolean => FINALITY_OF[state] === 'retryable'

/* What the Failed list says about each way of failing. `tally` is the fragment the summary line above the
   list counts with ("20 you stopped"); `note` is the sentence on the row itself, and every one of them ends
   by saying whether the track can come back and what to do if it cannot. Retryability is deliberately not
   repeated here -- it is read from FINALITY_OF above -- so the words and the buttons cannot disagree.
   Keyed by every state BUCKET_OF sends to the `failed` bucket; the test walks BUCKET_OF and fails if a new
   failure state lands in the list mute. */
const FAILED_COPY: Partial<Record<RequestState, { tally: string; note: string }>> = {
  error: {
    tally: 'gave up',
    // Follows the count of tries `outcomeOf` puts in front of it: one error stops a track after a single
    // pass as often as the retry ladder runs out, and "several times" over one try is a claim the row can check.
    note: 'Try again looks for a copy again, Soulseek included.',
  },
  not_found: {
    tally: 'found no copy anywhere',
    note: 'Nothing to download turned up last time. Try again searches again from scratch — Deezer listings and the people sharing on Soulseek both change.',
  },
  rejected: {
    tally: 'failed the quality check',
    note: 'The copy on offer was checked, failed and deleted, so Flackey will not fetch it again. Paste the link again to start a fresh search.',
  },
  cancelled: {
    tally: 'you stopped',
    // One short line: the row says "Stopped by you" right above it, and the rest of the story -- why Retry
    // all leaves it alone -- is on the Try again button's help tag, where the owner looks when deciding.
    note: 'Try again puts it back in the queue.',
  },
}

/** The explanation a stopped row used to print in full, five lines deep, on every one of them. */
const STOPPED_TIP = 'You stopped this one, so nothing went wrong with it. Try again puts it back in the queue '
  + 'and looks for a copy again. Retry all leaves stopped tracks alone, so this is the only button that starts it.'

/** The long wait for Soulseek (issue #74), as the owner should read it, or null when this is not one.
 *  The worker already words that flag -- what is being waited for, and how many looks are left -- so every
 *  place that prints a queued row's reason shows it as it stands rather than labelling it a previous
 *  attempt: it is not one, because the search really does run again. Exported because the playlist import
 *  list prints the same field, and that is exactly how the two came to disagree before. */
export const soulseekWait = (flag: string | null | undefined): string | null =>
  flag && /^waiting for Soulseek/i.test(flag) ? flag.replace(/^waiting/i, 'Waiting') : null

const versionOf = (c: Candidate) => c.mix_name || 'Original Mix'

/** A spectral cutoff in kHz to one decimal, the one rounding every place that prints one uses. Cutoffs come
 *  in 50 Hz steps, so half of them land on a .x5, where `toFixed` (15.45 is 15.4499… in binary) and
 *  `Math.round` disagree: the status line said 15.4 while the caption under it said 15.5. */
export const cutoffKhz = (hz: number) => Math.round(hz / 100) / 10

/* The worker's reasons are written once, for the log and the failure report, and stored as they are:
   "cutoff at 15500 Hz, below 18000: ...". Where one is the main sentence on screen it is reworded here, at
   display time, and never in the store. Shapes from src/flackey/verify.py and fingerprint.py; one these do
   not know -- a reworded reason, an older row -- still reads as a sentence, just a plainer one. */
const khz = (hz: string) => `${cutoffKhz(Number(hz))} kHz`
// Not anchored: a reason can arrive inside another sentence ("the kept copy no longer passes the quality
// check: cutoff at …"). Worded in lower case for that reason; `asSentence` capitalises the start.
const REWORDED: [RegExp, (...m: string[]) => string][] = [
  [/cutoff at (\d+) Hz, below (\d+): consistent with a lower-bitrate source/i,
    (_, hz, min) => `nothing above ${khz(hz)}, below the ${khz(min)} Flackey asks of an MP3`],
  [/lossless container but cutoff at (\d+) Hz: consistent with a lossy source/i,
    (_, hz) => `nothing above ${khz(hz)} in a lossless file, which points to a lossy source`],
  [/lossless container but cutoff at (\d+) Hz and traces of an earlier (\w+) encode: consistent with a lossy source/i,
    (_, hz, codec) => `nothing above ${khz(hz)} and traces of an earlier ${codec} encode in a lossless file, which points to a lossy source`],
  [/lossless container but the audio carries the quantisation pattern of an earlier (\w+) encode: consistent with a lossy source/i,
    (_, codec) => `the audio carries the pattern an earlier ${codec} encode leaves behind, in a lossless file, which points to a lossy source`],
  [/lossless, but nothing above (\d+) Hz, which a genuine master and a lossy source can both show/i,
    (_, hz) => `lossless, but nothing above ${khz(hz)}, which a genuine master and a lossy source can both show`],
  [/bitrate (\d+) kbps below (\d+)/i, (_, kbps, min) => `only ${kbps} kbps, below the ${min} kbps Flackey keeps`],
  [/best score (\d+(?:\.\d+)?) below \d+(?:\.\d+)?/gi, (_, score) => `${Math.round(Number(score) * 100)}% match`],
]
/* Capitalised only when it opens on one of the plain words the worker's sentences start with. A reason can
   just as well open on an artist ("deadmau5 - Strobe is already the lossless copy"), and that name is
   spelled the way its owner spells it. */
const OPENS_ON_A_WORD = /^(?:a|an|another|being|bitrate|candidate|cannot|could|cutoff|enabled|every|ids|it|lossless|no|none|not|nothing|only|request|that|the|there|these|this|those|unknown|unsupported)\b/
/** A worker reason or server error, as the sentence the owner reads: reworded where the shape is known,
 *  and starting with a capital where it opens on an ordinary word. */
export function asSentence(text: string): string {
  const t = REWORDED.reduce((s, [re, fn]) => s.replace(re, fn as (...m: string[]) => string), text.trim())
  return OPENS_ON_A_WORD.test(t) ? t.charAt(0).toUpperCase() + t.slice(1) : t
}

/* Why the lossless upgrade did not happen, in the owner's words rather than the attempt table's. Every
   value of ATTEMPT_OUTCOMES has an entry: a miss with no explanation is the thing this exists to stop. */
const MISS_REASON: Record<string, string> = {
  no_pick: 'nothing on Soulseek matched this track closely enough',
  transfer_failed: 'the people who had it would not send it',
  first_byte_timeout: 'the people who had it never started sending',
  queued: 'the people who had it are busy and their queue has not reached us yet',
  transfer_timeout: 'the people who had it stopped sending part-way through',
  too_slow: 'the people who had it were sending too slowly',
  verify_failed: 'the copies offered did not pass the lossless check',
  damaged: 'the copies that arrived were damaged or incomplete',
  verify_unavailable: 'ffmpeg is missing, so the audio could not be checked',
  fingerprint_failed: 'the copies offered were a different recording',
  fingerprint_unavailable: 'the recording could not be checked acoustically',
  convert_failed: 'the file could not be converted',
  unavailable: 'Soulseek was not reachable at the time',
  interrupted: 'it was interrupted',
}
/* `no_pick` from a search that came back empty: nothing was there to match (models.NO_RESULTS_REASON). */
const NO_RESULTS_REASON = 'Soulseek found no copies of this track'

function fallbackOf(b: Bundle): FallbackView | null {
  const t = b.track
  // source_fmt is set only when a lossless provider supplied the file, so its absence is exactly
  // "this is the Deezer copy" -- and it names no provider, which keeps this true for the next one.
  if (!t || t.source_fmt) return null
  const head = t.fmt === 'mp3' && t.bitrate_kbps ? `MP3 ${t.bitrate_kbps} kbps` : t.fmt.toUpperCase()
  const outcome = b.attempt?.outcome
  const reason = outcome === 'no_pick' && b.attempt?.no_results ? NO_RESULTS_REASON
    : outcome ? MISS_REASON[outcome] ?? `the lossless attempt ended in ${outcome}`
    : 'no lossless search ran for this one'
  return { label: `${head} — lossless unavailable`, reason: `Kept the matched MP3 copy because ${reason}.` }
}

const kbps = (bps: number) => bps >= 1e6 ? `${(bps / 1e6).toFixed(1)} MB/s` : `${Math.round(bps / 1e3)} kB/s`
const mb = (bytes: number) => `${(bytes / 1e6).toFixed(1)} MB`

/* What the worker is doing in the seconds between the last byte landing and the row leaving FETCHING.
   Verify, fingerprint and convert all run inside the Soulseek attempt -- the state never reaches VERIFYING,
   because FETCHING is the one the owner may still stop -- so without these the platter sits at 100% and the
   label says nothing while they run. The worker publishes the key; the words live here with the rest of them. */
const PHASE_TEXT: Record<string, string> = {
  verifying: 'Checking the audio for signs of a lossy source',
  fingerprinting: 'Checking it is the same recording',
  converting: 'Converting it for your library',
}

/** A Soulseek username as the row prints it. Some people name themselves after a website
 *  ("https://www.example.com/"), which on the row reads as a link and eats the narrow text column, so the
 *  scheme, a leading www. and a trailing slash go. Any other username is shown exactly as it is spelled. */
export const peerName = (peer: string): string => {
  const bare = peer.trim().replace(/^https?:\/\/(?:www\.)?/i, '')
  return bare === peer.trim() ? peer : bare.replace(/\/+$/, '') || peer
}

// Letters written right to left: Hebrew, Arabic and their neighbours, and their presentation forms
const RTL = /[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufefe]/
/** A stranger's name inside a sentence of ours: without control and invisible direction characters (the two joiners are spelling, in Persian and Hindi), and closed
 *  off when it runs right to left, so it cannot reorder the numbers after it. */
export const isolated = (name: string): string => {
  const clean = name.replace(/(?![\u200c\u200d])[\p{Cc}\p{Cf}]/gu, '')
  return RTL.test(clean) ? `\u2068${clean}\u2069` : clean
}

function progressOf(b: Bundle, all: FetchProgress[] | null | undefined): ProgressView | null {
  const p = all?.find(x => x.request_id === b.request.id)
  if (!p) return null
  // No bytes are moving in these, so the platter sweeps instead of filling -- the same signal as a queue wait.
  if (p.phase && PHASE_TEXT[p.phase]) return { pct: null, label: PHASE_TEXT[p.phase] }
  const peer = isolated(peerName(p.peer))
  // Queued at the peer means no bytes are moving yet; a 0% bar there would read as a stall rather than
  // as a wait, so it says so in words and shows an indeterminate bar instead. "On their side" because the
  // queue is the other person's, not anything Flackey is holding up.
  if (p.state.startsWith('Queued')) return { pct: null, label: `Queued on ${peer}'s side · waiting for them to start` }
  // Before the peer's queue or a single byte: slskd's "Requested" and "Initializing" (and a poll that has no
  // state yet). "0.0 MB of 93.0 MB" there reads as a frozen download, so it says what is happening instead.
  if (p.bytes === 0 && !p.state.startsWith('InProgress') && !p.state.startsWith('Completed'))
    return { pct: null, label: `Asking ${peer} to send it` }
  if (!p.size) return { pct: null, label: `Downloading from ${peer}` }
  return { pct: Math.min(100, p.pct),
    label: `${mb(p.bytes)} of ${mb(p.size)} from ${peer}${p.speed_bps > 0 ? ` · ${kbps(p.speed_bps)}` : ''}` }
}
const IN_FLIGHT: RequestState[] = ['identifying', 'fetching', 'verifying', 'filing']
/** "Stop", not "Cancel": the button beside a running download, where Cancel reads as "leave this dialog". */
const STOP: RowAction = { label: 'Stop', kind: 'cancel' }
/** The same stop, as the link under a waiting row: that row is not downloading, it is looking again later. */
const STOP_LOOKING: RowAction = { label: 'Stop looking', kind: 'cancel' }
/** Skips the rest of a backoff wait (`/try-now`): only the wait is cleared -- the attempts already spent and
 *  the looks left stay as they were -- and a row that is no longer waiting is left alone. */
const TRY_NOW: RowAction = { label: 'Try now', kind: 'tryNow', tip: 'Skip the wait and look for it again now' }
/** The live states the worker will stop (`CANCELLABLE` less the terminal `error`), and so the live rows
 *  that carry Remove: `POST /api/requests/remove` stops them and forgets them in one press. Verify and
 *  filing are absent for the reason Stop is. `test_stoppable_states_match_the_worker` pins this list. */
const STOPPABLE: RequestState[] = ['queued', 'identifying', 'fetching', 'awaiting_review']
/** The failures worth a report to the developer: the ones the pipeline reached by itself. A track the owner
 *  stopped is not one -- nothing went wrong with it. `test_reportable_states_match_the_ui` pins this list to
 *  `REPORTABLE_STATES`, which the server's own wording of the diagnosis is written for. */
const REPORTABLE: RequestState[] = ['rejected', 'not_found', 'error']
// No "step N of 6" here any more: the stepper itself says which rung we are on, and two places saying it
// disagreed the moment the map changed. Each line describes what is happening, nothing else.
const PROGRESS_TEXT: Partial<Record<RequestState, string>> = {
  identifying: 'Looking it up on Deezer', fetching: 'Downloading the file',
  verifying: 'Checking the audio is genuine and that it is the right recording', filing: 'Tagging and filing',
}

/** Choose is the one rung most tracks never touch: it exists for the minority that stop and wait on a
 *  person. Drawing it green on the rest claims a step that never happened, which is the same false
 *  completion the all-green duplicate row used to tell. `reviewed` is the durable answer -- it is written
 *  the first time the request is parked and never cleared, so the rung neither appears out of nowhere nor
 *  vanishes from under the owner the moment they pick. The `awaiting_review` clause covers the instant
 *  before the flag reaches the browser, and old rows written before the column existed. */
const skipsChoice = (r: Request) => !r.reviewed && r.state !== 'awaiting_review'

function stepsFor(r: Request): StepView[] | null {
  const state = r.state
  const i = stepIndex(state)
  if (i == null) return null
  // Built against the full ladder, then thinned: the indices in STEP_OF are positions in STEPS, and a rung
  // dropped first would shift every one after it.
  // A parked row resumes at Search: the worker re-queues it and starts the run again, whatever stage it
  // backed off from, so the ring goes on the rung it will actually pick up at.
  const parked = stageOf(r) === 'waiting'
  const dot = (n: number): Dot =>
    COMPLETE.includes(state) ? 'done'
      : state === 'queued' ? (parked && n === 0 ? 'paused' : 'pending')
        // Checked and tagged: only the move into the library is left, and it waits for the drive
        : state === 'waiting_for_drive' ? (n <= i ? 'done' : 'paused')
        : n < i ? 'done' : n === i ? 'current' : 'pending'
  const rungs = STEPS.map((name, n) => ({ name, state: dot(n) }))
  return skipsChoice(r) ? rungs.filter(s => s.name !== 'Choose') : rungs
}

/** The evidence about the file: the Chromaprint match against Deezer, and where the spectrogram stops.
 *  Both already ride along in the bundle - the UI simply never showed them. */
/* The spectral check's "no edge found": Nyquist of its 44.1 kHz analysis, the same `NO_EDGE_HZ` as
   src/flackey/models.py (`test_the_no_edge_value_matches_the_ui` keeps the two equal). */
const NO_EDGE_HZ = 22050
// Each has to be true for a clear refusal and for a check that could not tell, which arrive as the same warning
const PICK_WARNING: Record<PickWarning, string> = {
  quality: 'This may be an MP3 saved as lossless',
  different_recording: 'This looks like a different recording',
  recording_not_checked: "Flackey couldn't confirm that this is the right recording",
}
/** What a filed track says about a file the owner picked by hand: that they chose it, and what the recording
 *  check could not confirm. Nothing when the recording matched; that is said as for any track. */
function ownWords(b: Bundle): string | null {
  const recording = b.track?.evidence?.find(e => e.kind === 'picked')?.value.recording
  return recording === 'not_checked' ? 'Chosen by you. Recording not checked'
    : recording === 'mismatch' ? 'Chosen by you. Looks like a different recording' : null
}
function checksFor(b: Bundle): CheckView[] {
  if (b.picked?.discarded || goneFrom(b)) return []
  const held = heldPick(b)
  if (held) return held.warnings.map(w => ({ label: PICK_WARNING[w], value: '', ok: null, say: 'warn' }))
  const out: CheckView[] = []
  // `attempt.fingerprint` scores the file the *Soulseek attempt* pulled down, which is not always the file
  // this row ended up being about: the lossy Deezer fallback is fingerprinted separately and that score is
  // never stored, so a track filed from Deezer after a peer's copy scored 0.61 would have shown "61.0%
  // match" beside a file that in fact matched at 0.98. Show it only where it describes this row's file --
  // while the attempt is the only file there is, or when the filed track came from that same provider. Every
  // rejection row is the Deezer copy (both `add_rejection` calls sit on the lossy path), so none qualifies.
  const attempt = b.attempt ?? null
  const aboutThisFile = attempt != null && (b.track != null
    ? b.track.source === attempt.provider
    : b.rejection == null)
  const fp = aboutThisFile ? attempt!.fingerprint : null
  const own = ownWords(b)
  if (fp && fp.score != null && !own) out.push({ label: 'Same recording', value: `${(fp.score * 100).toFixed(1)}% match`, ok: fp.status !== 'failed' })
  const hz = b.track?.cutoff_hz ?? b.rejection?.cutoff_hz ?? null
  // What the spectral check saw, not what it proved (issue #97). It used to read "Verified to 22.1 kHz", but
  // 22050 is the check's answer when it found no edge at all -- silence gives the same number -- so that one
  // value is said in words. Any other number is where the content stops: evidence on a filed track, and on a
  // refused one the reason it was refused.
  // A track the owner kept after the quality check refused it (issue #97) says so, and its spectrum line
  // reads as the failure it was rather than as a pass.
  const overruled = b.track?.evidence?.some(e => e.kind === 'quality_check' && e.value.status === 'failed') ?? false
  if (overruled) out.push(b.track?.evidence?.some(e => e.kind === 'picked')
    ? { label: 'Looks like an MP3 saved as lossless', value: '', ok: null, say: 'own' }
    : { label: 'Quality check', value: 'kept anyway', ok: false })
  // Filed, but the check could not vouch for it either way (issue #97): one sign of a lossy source that a
  // genuine master can show too, or too little sound to judge. Said, so it never passes for a clear one.
  const verification = overruled ? undefined
    : b.track?.evidence?.find(e => e.kind === 'verification' && e.value.tier === 'unverified')
  const unverified = verification != null
  if (verification) {
    const why = typeof verification.value.reason === 'string' ? verification.value.reason : null
    out.push({ label: 'Quality check', value: 'unverified', ok: false,
      title: why ? asSentence(why) : 'One sign of a lossy source that a genuine master can show too, or too little sound to judge' })
  }
  // The fingerprint proves the recording, not which release of it (issue #172): when nothing in the file's
  // name or tags said it is the version asked for -- a remaster above all -- the track says so.
  const unconfirmed = b.track?.evidence?.some(e => e.kind === 'version_check' && e.value.status === 'unconfirmed') ?? false
  if (unconfirmed) out.push({ label: 'Version', value: 'unconfirmed', ok: false })
  // Asked for because the owner prefers extended mixes (issue #187); a miss is said in its own line instead
  if (extendedOf(b)?.found) out.push({ label: 'Extended mix', value: 'found', ok: true })
  const filed = b.track != null && !overruled
  if (own) out.unshift({ label: own, value: '', ok: null, say: 'own' })
  // Beside "unverified" neither spectrum line is a pass: the check did not vouch for the file, so its
  // numbers are shown as plain facts, not in green
  if (hz) out.push(hz >= NO_EDGE_HZ ? { label: 'Spectrum', value: 'no edge found', ok: unverified ? null : true }
    : { label: filed ? 'Content to' : 'Audio only to', value: `${cutoffKhz(hz).toFixed(1)} kHz`,
        ok: unverified ? null : filed })
  return out
}

/** The API's format line as a History row prints it: one quiet line under the title, so it is shortened.
 *  `AIFF 16-bit/44.1 kHz, from FLAC via Soulseek` reads `AIFF 16/44.1 · from FLAC via Soulseek`, and
 *  `MP3 320 kbps via Deezer` reads `MP3 320 kbps · via Deezer`. A shape this does not know (`format_line` in
 *  src/flackey/worker/records.py writes them) is left as it is, never cut short. */
export const compactFormat = (label: string): string => {
  const t = label.replace(/\b(\d+)-bit\/(\d+(?:\.\d+)?) kHz\b/, '$1/$2')
  return t.includes(', from ') ? t.replace(', from ', ' · from ') : t.replace(/ via (?!.* via )/, ' · via ')
}

/** `AIFF 16/44.1 · from FLAC via Soulseek` - the API already builds the long form; older payloads get a fallback. */
function formatLabelOf(b: Bundle): string | null {
  const t = b.track
  if (!t) return null
  if (t.format?.label) return compactFormat(t.format.label)
  const head = t.fmt === 'mp3' ? `MP3 ${t.bitrate_kbps} kbps` : t.fmt.toUpperCase()
  return `${head} · via ${sourceLabel(t.source) ?? 'Deezer'}`
}

function lengthNote(c: Candidate, videoS: number | null): string {
  if (c.duration_s == null || videoS == null) return ''
  const d = c.duration_s - videoS
  if (Math.abs(d) <= 3) return 'same length as the video'
  return `${mmss(Math.abs(d))} ${d < 0 ? 'shorter' : 'longer'} than the video`
}

/* The held lossless copy, on a row that has finished one way or another (issue #97). A row still working on
   the request may yet file a copy that passes, which drops the hold. */
function heldOf(b: Bundle): HeldView | null {
  const h = b.held
  if (!h?.audio_path || !['done', 'rejected', 'error'].includes(b.request.state)) return null
  if (b.track?.source_fmt) return null                // filed from a lossless copy already
  const replaces = b.track != null
  return {
    label: 'Soulseek had a lossless copy the quality check refused',
    tip: `${asSentence(h.reason)}. That is evidence, not proof. Listen, and if it sounds right, `
      + (replaces ? 'Keep lossless files it in place of the MP3, marked as unverified.'
        : 'Keep lossless files it, marked as unverified.'),
    sample: { key: `held-${h.id}`, label: 'the held lossless copy', url: rejectedAudioUrl(h.id) },
    replaces,
  }
}

/* The worker's word on an extended mix it went looking for (issue #187), or null when it did not look. */
function extendedOf(b: Bundle): { found: boolean; mix_name: string | null } | null {
  const e = b.track?.evidence?.find(x => x.kind === 'extended')
  return e ? { found: !!e.value.found, mix_name: typeof e.value.mix_name === 'string' ? e.value.mix_name : null } : null
}

function extendedNoteOf(b: Bundle): string | null {
  const e = extendedOf(b)
  if (!e || e.found) return null
  return `No extended mix found, so this is the ${e.mix_name || 'Original Mix'}.`
}

/* "Extended Mix" reads as a name on the title line and as words in a sentence: "Extended mix available". */
const asWords = (name: string) => /^(extended|club) mix$/i.test(name) ? name[0].toUpperCase() + name.slice(1).toLowerCase() : name

/* What the Done row offers once a longer version of the track turned up, said for someone who never turned
   the feature on (it is on by default). Nothing while it is still being looked for, or after a no. */
function extendedOfferOf(b: Bundle): ExtendedOfferView | null {
  const e = b.track?.evidence?.find(x => x.kind === 'extended_offer')
  if (!e || b.request.state !== 'done') return null
  const name = typeof e.value.mix_name === 'string' && e.value.mix_name ? e.value.mix_name : 'Extended Mix'
  const length = typeof e.value.length_s === 'number' ? ` (${mmss(e.value.length_s)})` : ''
  const kind = /club/i.test(name) ? 'club mix' : 'extended mix'
  if (e.value.status === 'available') return {
    state: 'offer', label: `${asWords(name)} available${length}`,
    tip: `We found a longer ${kind} of this track — easier to mix in and out. Get it instead of this version?`,
  }
  if (e.value.status === 'swapped') {
    const was = typeof e.value.was === 'string' && e.value.was ? e.value.was : 'version you had'
    return { state: 'swapped', label: `Swapped in for the ${was}.`, tip: '' }
  }
  return null
}

/** Where else a track Flackey could not get might be bought (idea 8): a Bandcamp and a Traxsource search
 *  for its artist and title. Only for a row that has a name -- a search for a bare link finds nothing. */
function storeLinksOf(b: Bundle): StoreLink[] | null {
  const artist = b.catalog?.artist ?? b.request.query_artist
  const title = b.catalog?.title ?? b.request.query_title
  if (!artist || !title) return null
  const q = encodeURIComponent(`${artist} ${title}`)
  return [
    { label: 'Bandcamp', url: `https://bandcamp.com/search?q=${q}&item_type=t` },
    { label: 'Traxsource', url: `https://www.traxsource.com/search?term=${q}` },
  ]
}

function titleOf(b: Bundle): { title: string; version: string | null } {
  const r = b.request
  // The filed track's own mix name first: an extended file found for a radio-edit record is filed as the
  // extended mix, and the record still says radio edit (issue #187)
  if (b.catalog) return { title: `${b.catalog.artist} – ${b.catalog.title}`, version: b.track?.mix_name || b.catalog.mix_name }
  if (r.query_artist && r.query_title) return { title: `${r.query_artist} – ${r.query_title}`, version: r.query_version }
  return { title: r.raw_text, version: null }
}

/* The words below a failed row. Keyed off the state, except for the one row where the state does not say
   enough: a rejection whose refused copy was kept is not the dead end `FAILED_COPY.rejected` describes --
   the file is still here and there is a button that files it. Printing "checked, failed and deleted" over
   a player would be the row contradicting itself (issue #92). A spectral quality rejection is kept the same
   way since issue #97, and its note says what the check is worth: evidence, not proof. */
const KEPT_COPY_NOTE = 'The audio is genuine — it just did not match the recording you asked for closely '
  + 'enough. Listen to both below: if this is the take you wanted after all, Keep it anyway files this '
  + 'very copy. Nothing is deleted until you remove the row.'
const KEPT_QUALITY_NOTE = 'The spectrum looks like a lossy source — that is evidence, not proof. See why shows '
  + 'it. If it sounds right to you, Keep it anyway files this very copy, marked as unverified. Nothing is '
  + 'deleted until you remove the row.'

/** Whether a rejection has a kept copy to play and file. A quality refusal keeps one only when it was
 *  spectral, which is when it carries a cutoff; one refused on bitrate or format is a measured fact and is
 *  deleted (issue #97). Every place that offers the copy asks this, so a row that claims otherwise is not
 *  drawn a player, an "evidence, not proof" note or a button the worker would refuse. */
const hasKeptCopy = (rj: Bundle['rejection']): boolean =>
  !!rj?.audio_path && (rj.kind === 'different_recording' || !!rj.cutoff_hz)

/** How many passes an errored row had, as the row says it. `attempts` is 0 on a run that crashed outright,
 *  which was still one try. A message that already counts its own looks -- the long wait for Soulseek ends
 *  "looked 12 times over 72 h" while `attempts` holds 15, the quick ladder's three included -- keeps its
 *  number, and the note does not set a second one beside it. */
const triedText = (n: number, message: string | null) =>
  /\b\d+ times\b/.test(message ?? '') ? 'Flackey stopped trying.'
    : n >= 2 ? `Flackey tried this ${n} times and stopped.` : 'Flackey tried this once and stopped.'
/* The note under every errored row already says what Try again does, so the message above it drops the
   worker's own "Press Try again to search once more" rather than say it twice. "Try again once it can be
   checked" stays: that one says when, which the note does not. */
const TRY_AGAIN_TAIL = /\.?\s*Press Try again to search (?:Soulseek )?once more\.?$/
/* The same for a picked file, whose row has both a Try again and a Search again. */
const PICK_AGAIN_TAIL = /\s*(?:Try again, or s|S)earch again and pick another copy\.$/

function outcomeOf(b: Bundle): OutcomeView | null {
  const state = b.request.state
  if (heldPick(b)) return null
  // One file, chosen by hand: there is no link to paste again, and trying again asks for that same file
  if (b.picked && state === 'rejected') return { retryable: false, note: 'Search again to pick another copy.' }
  if (b.picked && state === 'error')
    return { retryable: true, note: `${triedText(b.request.attempts, b.request.error_message)} Try again asks for the same file.` }
  if (state === 'rejected' && hasKeptCopy(b.rejection)) {
    return { retryable: false, note: b.rejection!.kind === 'different_recording' ? KEPT_COPY_NOTE : KEPT_QUALITY_NOTE }
  }
  const copy = FAILED_COPY[state]
  if (!copy) return null
  return { retryable: canRetry(state), note: state === 'error' ? `${triedText(b.request.attempts, b.request.error_message)} ${copy.note}` : copy.note }
}

/* `rejected` is one state and two refusals, and the summary must not merge them: telling the owner a track
   "failed the quality check" while the row under it says the audio is genuine and offers to file it is the
   same contradiction the row itself stopped making. So the tally is read off the rejection, not off the
   state, and the two readings sit next to each other in the fixed order below. */
const DIFFERENT_RECORDING_TALLY = 'needs a different copy'
const tallyOf = (b: Bundle): string | null =>
  b.request.state === 'rejected' && b.rejection?.kind === 'different_recording'
    ? DIFFERENT_RECORDING_TALLY
    : FAILED_COPY[b.request.state]?.tally ?? null
const TALLY_ORDER: string[] = (Object.keys(FAILED_COPY) as RequestState[])
  .flatMap(s => s === 'rejected' ? [FAILED_COPY[s]!.tally, DIFFERENT_RECORDING_TALLY] : [FAILED_COPY[s]!.tally])

/** The one sentence beside "Retry all N" that reconciles it with the "Failed N" badge above it. The two
 *  numbers differ for two reasons, and the line names whichever are on screen, in a few words each: a
 *  failure can be final, so no button will move it ("1 needs a different copy"), or it can be a track the
 *  owner stopped, which has its own Try again but is left out of the sweep ("2 stopped by you (Retry all
 *  skips them)"). The rows say the rest. Null only when the numbers already match.
 *  Counted from the same FINALITY_OF the buttons are drawn from, so it cannot claim a breakdown the list
 *  below it does not show. */
export function failedSummary(bundles: Bundle[]): string | null {
  const failed = bundles.filter(b => bucketFor(b) === 'failed')
  const finals = failed.filter(b => !canRetry(b.request.state))
  const stopped = failed.filter(b => canRetry(b.request.state) && !sweptByRetryAll(b.request.state))
  if (finals.length === 0 && stopped.length === 0) return null
  // Fixed order, not first-seen order: the line must read the same on every refresh.
  const parts = TALLY_ORDER
    .map(tally => ({ n: finals.filter(b => tallyOf(b) === tally).length, tally }))
    .filter(p => p.n > 0)
    .map(p => `${p.n} ${p.tally}`)
  if (stopped.length > 0) parts.push(`${stopped.length} stopped by you (Retry all skips ${stopped.length === 1 ? 'it' : 'them'})`)
  return parts.join(' · ')
}

/* Two ways to land with no sample, and neither is a failure the page should draw a dead button for. An
   explicit `false` is Deezer answering that there is none. A missing `deezer_id` is a candidate that never
   went through Deezer enrichment at all, so there is no identity to resolve and the route 404s without so
   much as a call. What is left is a genuine unknown -- a row older than the column -- which keeps its
   button and behaves as it always has, because the route may well succeed. */
const sampleFor = (c: Candidate): SampleView | null =>
  c.has_preview === false || c.deezer_id == null ? null
    : { key: `cand:${c.id}`, label: `${c.artist} – ${c.title} (${versionOf(c)})`, url: candidatePreviewUrl(c.id) }

/** One held file with the warnings it carries. Keeping it checks it again, and a new warning asks for a new
 *  listen, so what was heard before counts only for the same warnings. */
export const heldKey = (held: { rejection_id: number; warnings: string[] }) => `found:${held.rejection_id}:${held.warnings.join('+')}`

const referenceSample = (b: Bundle): SampleView | null => b.reference?.kind === 'deezer'
  ? { key: `ref:${b.request.id}`, label: 'the recording you asked for', url: referenceAudioUrl(b.request.id) } : null

function pickSamples(b: Bundle, held: NonNullable<NonNullable<Bundle['picked']>['held']>): SamplesView {
  const other = held.warnings.includes('different_recording')
  return {
    kind: other ? 'compare' : 'listen', video: null, reference: other ? referenceSample(b) : null,
    found: { key: heldKey(held), label: 'the file you picked', url: held.audio },
    pick: { listened: held.listened, note: held.warnings.length > 1 ? 'Adds it to your library, marked with both warnings.'
      : other ? 'Adds it to your library under the name you gave it.' : 'Adds it to your library, marked with this warning.' },
  }
}

/** The listen-and-decide block on a rejected row (issue #92). For the recording check, both sides: every
 *  half is independently optional, so a row with one side still offers that side rather than vanishing --
 *  half an answer beats none when the question is "was that really the wrong take". For the quality check
 *  (issue #97), the kept copy alone, and only while there is one: with nothing kept there is nothing to
 *  hear or to file. */
function samplesFor(b: Bundle): SamplesView | null {
  const held = heldPick(b)
  if (held) return pickSamples(b, held)
  const rj = b.rejection
  if (b.request.state !== 'rejected' || !rj || goneFrom(b)) return null
  const found = hasKeptCopy(rj)
    ? { key: `found:${rj.id}`, label: 'the copy Flackey found', url: rejectedAudioUrl(rj.id) } : null
  if (rj.kind !== 'different_recording') return found ? { found, reference: null, video: null, kind: 'listen' } : null
  const ref = b.reference ?? null
  const reference = referenceSample(b)
  // The video is the owner's own link and the only copy of that audio, so it opens where they already
  // play it rather than pretending this app has it. Sent to the second the excerpt was cut from, which is
  // the passage the fingerprint actually compared.
  const at = Math.floor(ref?.excerpt_start_s ?? 0)
  const video = ref?.kind === 'youtube'
    ? { url: `https://www.youtube.com/watch?v=${ref.ref}${at > 0 ? `&t=${at}` : ''}`, at: mmss(at) } : null
  return found || reference || video ? { found, reference, video, kind: 'compare' } : null
}

/** The catalog's cover, the one the file is filed with; until there is one, the chosen record's Deezer
 *  cover -- Beatport no longer answers before filing, so most rows would otherwise sit blank until done.
 *  Only the chosen record's: the top-ranked one may be another recording, with another cover. */
const artworkOf = (b: Bundle): string | null =>
  b.catalog?.artwork_url
  ?? b.candidates.find(c => c.id === b.request.chosen_candidate_id)?.cover_url
  ?? null

/** The name to search for again when a picked file came to nothing. */
export const searchTextOf = (b: Bundle): string =>
  [b.request.query_artist, b.request.query_title, b.request.query_version].filter(Boolean).join(' ') || b.request.raw_text

export function presentRow(b: Bundle, opts: PresentOpts): RowView {
  const r = b.request
  const { title, version } = titleOf(b)
  const bucket = bucketFor(b)
  const v: RowView = {
    id: r.id, title, version, status: '', statusTone: 'muted', steps: stepsFor(r),
    tag: null, dimmed: false, washed: false, action: null, candidates: null, rejection: null,
    artworkUrl: artworkOf(b), rejected: false, retryInSeconds: null,
    bucket, stage: stageFor(b), removable: bucket === 'done' || bucket === 'failed' || STOPPABLE.includes(r.state), sweepable: sweptByRetryAll(r.state),
    reportable: REPORTABLE.includes(r.state) && !heldPick(b) && !b.picked?.discarded,
    formatLabel: formatLabelOf(b), checks: checksFor(b),
    progress: progressOf(b, opts.fetchProgress), fallback: fallbackOf(b), extendedNote: extendedNoteOf(b), extendedOffer: extendedOfferOf(b),
    held: heldOf(b),
    outcome: outcomeOf(b), samples: samplesFor(b),
  }
  const step = stepIndex(r.state)
  const hasAnySource = opts.telegramAuthorized || opts.soulseekConnected
  const sourceUnavailable = r.state === 'fetching' && r.fetch_source === 'soulseek'
    ? !opts.soulseekConnected
    : !hasAnySource
  if (sourceUnavailable && (IN_FLIGHT.includes(r.state) || r.state === 'queued')) {
    v.status = r.state === 'queued' ? 'Paused — connect a source to start'
                                    : r.fetch_source === 'soulseek'
                                      ? 'Paused — Soulseek is not connected'
                                      : 'Paused — connect a source to continue'
    // The rung, not a count of them: "step 3 of 6" outlived the six-rung ladder, and the ladder beside
    // this tag already shows how far along it is. What the tag adds is the name of the rung it stopped on.
    // `stepIndex` counts positions in the full STEPS vocabulary, not in this row's drawn ladder, which may
    // have had Choose thinned out of it. That is right for naming a rung and wrong for counting one: drop a
    // second conditional rung one day and this still names correctly, but do not turn it back into "of N".
    v.tag = r.state === 'queued' ? 'queued' : `paused at ${STEPS[step ?? 0]}`
    v.dimmed = true
    if (r.state === 'identifying' || r.state === 'fetching' || r.state === 'queued') v.action = STOP
    return v
  }
  switch (r.state) {
    case 'queued':
      if (r.retry_after) {
        // A wait of up to six hours is the last place to leave without a way out: the worker has always
        // been able to stop a parked row, the row just never offered it. It is also the last place to be
        // made to sit, so the rail's button skips the wait and Stop moves to a link under the status.
        v.action = TRY_NOW
        v.stopLink = STOP_LOOKING
        const secs = Math.max(0, Math.round((new Date(r.retry_after).getTime() - opts.now.getTime()) / 1000))
        v.retryInSeconds = secs
        const waiting = soulseekWait(r.flag_reason)
        if (waiting) {
          v.status = waiting
          v.statusTone = 'amber'
          break
        }
        const reason = (r.flag_reason || 'could not complete')
          .replace(/, will retry$/, '')
          .replace(/^no way to fetch this track:\s*/i, '')
          .replace(/nothing on Soulseek matched this track closely enough[,;] Deezer offered nothing to fall back on/i,
            'No Soulseek match; nothing on Deezer to fall back on')
          .replace(/Soulseek found no copies of this track[,;] Deezer offered nothing to fall back on/i,
            'No copies on Soulseek; nothing on Deezer to fall back on')
        v.status = `Previous attempt: ${reason}`
        v.statusTone = 'amber'
      } else {
        // There is no line any more: every queued track is picked up on the worker's next pass, so this
        // is a second or two, not a position. The old text counted the tracks ahead because the wait was
        // real and permanent; it is neither, now, and a queue length nobody waits in would be theatre.
        // Not dimmed any more: a faded row beside a faded "queued" read as stuck. "Next in line" promises no
        // position -- there is none to give -- only that it is the next thing to start.
        v.status = 'Next in line'
        v.pill = { kind: 'upnext', label: 'Up next' }
        v.action = STOP
      }
      break
    case 'identifying': case 'fetching': case 'verifying': case 'filing': {
      const from = r.state === 'fetching' ? sourceLabel(r.fetch_source) : null
      v.status = PROGRESS_TEXT[r.state]! + (from ? ` from ${from}` : '')
      // Grey, not amber: amber is kept for the rows that need something -- waiting, parked, a choice to
      // make. With every healthy row amber too, the two waiting ones in a list of nine disappeared.
      v.statusTone = 'muted'
      // Verify and file move the finished file into the library; there is no safe moment to stop those,
      // and they are over in seconds. Everything before them can be stopped, which is the point: a
      // download crawling at 100 kB/s from one peer is exactly what an owner wants to be rid of.
      if (r.state === 'identifying' || r.state === 'fetching') v.action = STOP
      // A Soulseek download whose first transfer frame has not arrived yet: a peer is being asked and has
      // not answered. Without this the rail was empty and the row looked frozen. Deezer sends no frames at
      // all, so it gets no pill -- "connecting to a peer" would be untrue there.
      if (r.state === 'fetching' && r.fetch_source === 'soulseek' && !v.progress) {
        v.pill = { kind: 'connecting', label: 'Connecting', detail: 'Connecting to a peer…' }
      }
      break
    }
    case 'waiting_for_drive':
      // No Stop: the file is downloaded and checked, and it is filed the moment the drive is back
      v.status = 'Downloaded and checked · waiting for your music drive to be plugged in'
      v.statusTone = 'amber'
      break
    case 'awaiting_review': {
      v.status = `Needs your choice — ${r.flag_reason || 'more than one version matches'}. Pick the version you want.`
      v.statusTone = 'amber'; v.washed = true
      const sorted = [...b.candidates].sort((a, c) => (c.score ?? 0) - (a.score ?? 0) || a.rank - c.rank).slice(0, 5)
      v.candidates = sorted.map(c => ({
        id: c.id, title: `${c.artist} – ${c.title}`, version: versionOf(c), score: c.score, length: mmss(c.duration_s),
        lengthNote: lengthNote(c, r.query_duration_s), chosen: c.id === r.chosen_candidate_id,
        sample: sampleFor(c),
      }))
      v.action = { label: 'Skip this track', kind: 'cancel' }
      break
    }
    case 'done':
      if (b.track) {
        // No status line: it used to carry the library-relative path, which is `Artist/Artist - Title`
        // -- the same sentence as the title directly above it, ellipsized before it ever reached the
        // filename. The reveal button is right there for anyone who wants the location.
        v.action = { label: revealLabel(opts.platform ?? 'mac'), kind: 'reveal', path: b.track.path }
        if (!v.version) v.version = b.track.mix_name
      } else { v.status = 'Filed earlier — the file is no longer in your library folder'; v.statusTone = 'muted' }
      break
    case 'duplicate':
      v.status = 'Already in your library — skipped, nothing downloaded twice'
      if (b.track) v.action = { label: revealLabel(opts.platform ?? 'mac'), kind: 'reveal', path: b.track.path }
      break
    case 'rejected': {
      if (heldPick(b)) {
        // Downloaded, and stopped on the check: nothing is lost and nothing is filed
        v.status = 'Kept aside, not in your library yet'
        v.steps = stepsFor({ ...r, state: 'verifying' })!.map(s => s.state === 'current' ? { ...s, state: 'paused' } : s)
        break
      }
      if (b.picked?.discarded) { v.status = 'You discarded this file'; break }
      if (goneFrom(b)) { v.status = "This file isn't here any more"; break }
      const reason = b.rejection?.reason || r.error_message || 'Failed the quality check'
      // A refused copy is moved aside rather than deleted, so the owner can hear it and overrule (issues
      // #92, #97). The row must not announce a deletion while a play button for that very file sits under
      // it -- nor promise a copy that was never kept (a format Flackey cannot file, an older row).
      const kept = hasKeptCopy(b.rejection)
      v.status = `${asSentence(reason).replace(/\.$/, '')}. ${kept ? 'Kept aside for you to hear, not added to your library.' : 'Deleted, not added to your library.'}`
      v.statusTone = 'red'; v.rejected = true
      // One decimal, as the status line above it and the Checks row put it: 15.5 kHz is not 16.
      const khz = b.rejection?.cutoff_hz ? cutoffKhz(b.rejection.cutoff_hz) : null
      // Two different refusals, two different explanations. The upscale line is about the spectral check
      // and quotes its cutoff; saying it over a file that failed the *fingerprint* would call a genuine
      // 320 kbps file a fake. `kind` is what the worker wrote, not something guessed from the prose --
      // a rejection reason is written for a human and must stay free to change wording.
      v.rejection = {
        reason, cutoffKhz: khz,
        caption: b.rejection?.kind === 'different_recording'
          ? kept ? 'The audio itself is genuine — it is just not the recording that was asked for. The copy is still here, so you can hear it and decide.'
            : 'The audio itself is genuine — it is just not the recording that was asked for, so it was not kept.'
          : (khz != null && b.rejection!.cutoff_hz! >= NO_EDGE_HZ
            ? 'The spectrum reaches the top, but the audio carries the pattern an earlier lossy encode leaves behind. That is strong evidence of a lossy source, not proof.'
            : khz != null ? `Nothing above ${khz} kHz. That is consistent with a copy blown up from a smaller file — a real 320 kbps MP3 usually reaches about 20 kHz.`
            : 'The file did not pass the quality check.') + (kept ? ' The copy is still here, so you can hear it and decide.' : ''),
        spectrogramUrl: b.rejection?.spectrogram_path ? spectrogramUrl(b.rejection.id) : null,
      }
      v.action = { label: opts.whyOpen ? 'Hide why' : 'See why', kind: 'why' }
      break
    }
    // `cancel` leaves `flag_reason` as it found it, so a row that had backed off before it was stopped is
    // still carrying "…, will retry". Nothing here reads it: printing a retry promise on a row this very
    // list calls final is worse than printing nothing, and the outcome note below says what happened.
    case 'cancelled': v.status = 'Stopped by you'; v.dimmed = true; break
    case 'not_found':
      v.status = `No downloadable match found${r.error_message ? ' — ' + r.error_message : ''}`
      break
    case 'error':
      v.status = `Failed — ${r.error_message?.replace(TRY_AGAIN_TAIL, '').replace(PICK_AGAIN_TAIL, '') || 'unknown error'}`; v.statusTone = 'red'
      break
  }
  // One place decides which rows get a retry button, and it is the same `canRetry` the Failed tab counts
  // with and the worker is pinned to. It used to be spelled out in the two cases above, which is how a
  // third list of "failed" states could be written elsewhere and disagree with it.
  v.storeLinks = REPORTABLE.includes(r.state) && !heldPick(b) ? storeLinksOf(b) : null
  v.searchAgain = b.picked != null && bucket === 'failed'
  if (canRetry(r.state)) v.action = { label: 'Try again', kind: 'retry',
    ...(r.state === 'cancelled' ? { tip: STOPPED_TIP } : {}) }
  return v
}

const noStages = (): Record<Stage, number> =>
  ({ search: 0, choose: 0, download: 0, verify: 0, waiting: 0, stopped: 0, unknown: 0 })

function summaryOf(list: Bundle[]): GroupSummary {
  const total = list.length
  const filed = list.filter(b => COMPLETE.includes(b.request.state)).length
  const failedStages = noStages()
  for (const b of list) {
    if (bucketFor(b) !== 'failed') continue
    const s = stageFor(b)
    if (s) failedStages[s]++
  }
  return {
    filed, total,
    needsChoice: list.filter(b => bucketFor(b) === 'needs').length,
    rejected: list.filter(b => b.request.state === 'rejected' && bucketFor(b) === 'failed').length,
    // Working right now, which is not the same as "in the progress bucket": the parked rows are queued.
    inFlight: list.filter(b => bucketOf(b.request.state) === 'progress' && stageOf(b.request) !== 'waiting').length,
    waiting: list.filter(b => stageOf(b.request) === 'waiting' && b.request.state !== 'waiting_for_drive').length,
    forDrive: list.filter(b => b.request.state === 'waiting_for_drive').length,
    failed: list.filter(b => bucketFor(b) === 'failed').length,
    pct: total ? Math.round((filed / total) * 100) : 0,
    failedStages,
  }
}

const byPlaylistId = (bundles: Bundle[]): Map<number | null, Bundle[]> => {
  const m = new Map<number | null, Bundle[]>()
  for (const b of bundles) {
    const k = b.request.playlist_id
    if (!m.has(k)) m.set(k, [])
    m.get(k)!.push(b)
  }
  return m
}

/** `bundles` are the rows the tab is showing; `all` is every request in the batch, which defaults to the
 *  same list. They differ because the batch bar is about the batch, not about the tab: the Downloads tab
 *  has already dropped every finished row, so a summary built from it reads "0 filed" on a playlist that
 *  is in fact half filed. The rows stay scoped and filtered; only `summary` reads `all`. */
export function groupRows(bundles: Bundle[], playlists: Playlist[], opts: PresentOpts, filter: Filter = 'all', all: Bundle[] = bundles): GroupView[] {
  const byPlaylist = byPlaylistId(bundles)
  const whole = byPlaylistId(all)
  const names = new Map(playlists.map(p => [p.id, p.name]))
  const groups: GroupView[] = []
  const keys = [...byPlaylist.keys()].filter((k): k is number => k != null)
    .sort((a, c) => Math.max(...byPlaylist.get(c)!.map(b => b.request.id)) - Math.max(...byPlaylist.get(a)!.map(b => b.request.id)))
  const build = (key: string, name: string, list: Bundle[], playlistKey: number | null): GroupView => {
    const sorted = [...list].sort((a, c) =>
      filter === 'all'
        ? c.request.created_at.localeCompare(a.request.created_at) || c.request.id - a.request.id
        : a.request.id - c.request.id
    )
    const rows = sorted.filter(b => matchesFilter(b, filter)).map(b => presentRow(b, opts))
    return {
      key, name, rows,
      summary: summaryOf(whole.get(playlistKey) ?? sorted),
    }
  }
  for (const k of keys) groups.push(build(`pl-${k}`, names.get(k) ?? 'Playlist', byPlaylist.get(k)!, k))
  if (byPlaylist.has(null)) groups.push(build('single', 'Single tracks', byPlaylist.get(null)!, null))
  return groups.filter(g => g.rows.length > 0)
}

/** Both axes in one walk over the bundles, because the chips draw them side by side and a second pass over
 *  a 120-row batch to count the same rows again is work for nothing. */
export function bucketCounts(bundles: Bundle[]): Record<Filter, number> {
  const counts: Record<Filter, number> = { all: bundles.length, progress: 0, needs: 0, done: 0, failed: 0, ...noStages() }
  for (const b of bundles) {
    counts[bucketFor(b)]++
    // `stageOf` is null on a finished request, and a null key would quietly accumulate junk beside the
    // real ones and reach the chips as a count of nothing.
    const s = stageFor(b)
    if (s) counts[s]++
  }
  return counts
}

/** What "Remove these" acts on: the removable rows on screen, so it honours the filter the way "Retry all"
 *  does. `live` counts the ones the press will also stop, which the confirm has to say out loud -- removing
 *  a finished row forgets history, removing a live one ends a download. */
export function bulkRemoveOf(groups: GroupView[]): { ids: number[]; live: number } {
  const rows = groups.flatMap(g => g.rows).filter(r => r.removable)
  return { ids: rows.map(r => r.id), live: rows.filter(r => r.bucket !== 'done' && r.bucket !== 'failed').length }
}

/** The in-app confirm before a bulk removal. The last sentence is there because "remove" beside a track
 *  name reads as "delete the file", and it never does: only request rows go. */
export function removeConfirmText({ ids, live }: { ids: number[]; live: number }): string {
  const n = ids.length
  const head = n === 1 ? 'Remove this track from the list?' : `Remove these ${n} tracks from the list?`
  const stops = live === 0 ? ''
    : live === n ? (n === 1 ? ' It will be stopped first.' : ' They will be stopped first.')
    : ` ${live} still in progress will be stopped first.`
  return `${head}${stops} Files already in your library stay where they are.`
}

/** The in-app confirm before "Clear failed", which takes every failed row at once, whatever the tab is
 *  filtered to (WEB-12). Like removal, it never touches a file in the library. */
export function clearConfirmText(n: number): string {
  const head = n === 1 ? 'Clear the failed track from the list?' : `Clear all ${n} failed tracks from the list?`
  return `${head} Files already in your library stay where they are.`
}

/** A playlist that has stopped moving: nothing searching, downloading, waiting to retry or waiting on the
 *  owner (idea 9). The one moment a batch can be summed up -- "38 of 40, here are the 2 missing". */
export interface BatchFinishView {
  playlistId: number; name: string; filed: number; total: number
  /** The failed rows, by title, in playlist order. */
  missing: { id: number; title: string }[]
  /** The missing ones "Retry the missing ones" takes: the same `sweptByRetryAll` rule as Retry all, so a
   *  track the owner stopped is not started behind their back. */
  retryIds: number[]
  /** From the first row added (or from `since`, if later) to the last row finishing, rounded to the
   *  minute. Null when unknown. */
  minutes: number | null
}

/** The finish summary for one playlist, or null while any of it is still moving. `since` is when the page
 *  first saw the batch moving (ms): a batch pasted weeks ago and retried today is timed from today, not
 *  from its first paste -- "filed in 1088 h" was the 0.8 QA finding. */
export function batchFinishOf(all: Bundle[], playlist: Playlist, since?: number): BatchFinishView | null {
  const rows = all.filter(b => b.request.playlist_id === playlist.id)
  if (rows.length === 0) return null
  if (rows.some(b => bucketOf(b.request.state) === 'progress' || bucketOf(b.request.state) === 'needs')) return null
  const failed = rows.filter(b => bucketOf(b.request.state) === 'failed')
    .sort((a, c) => (a.request.playlist_position ?? a.request.id) - (c.request.playlist_position ?? c.request.id))
  const times = (k: 'created_at' | 'updated_at') => rows.map(b => Date.parse(b.request[k])).filter(Number.isFinite)
  const started = times('created_at'), ended = times('updated_at')
  const start = started.length ? Math.max(Math.min(...started), since ?? -Infinity) : null
  const minutes = start != null && ended.length
    ? Math.max(0, Math.round((Math.max(...ended) - start) / 60000)) : null
  return {
    playlistId: playlist.id, name: playlist.name, total: rows.length,
    filed: rows.filter(b => COMPLETE.includes(b.request.state)).length,
    missing: failed.map(b => ({ id: b.request.id, title: titleOf(b).title })),
    retryIds: failed.filter(b => sweptByRetryAll(b.request.state)).map(b => b.request.id),
    minutes,
  }
}

/** Seconds as the shelf and the finish card say them: rough on purpose, because the looks are hours apart
 *  and a playlist retried over weeks is read in days. Two days and up is days: "1088 h" read as a bug. */
const roughly = (secs: number): string => secs < 60 ? 'under a minute'
  : secs < 3600 ? `${Math.round(secs / 60)} min` : secs < 172800 ? `${Math.round(secs / 3600)} h` : `${Math.round(secs / 86400)} days`

/** The card's one line: "38 of 40 filed in 14 min · 2 missing". Minutes up to two hours, then the shelf's
 *  own hours and days. */
export function batchFinishText(f: BatchFinishView): string {
  const took = f.minutes == null ? '' : f.minutes < 1 ? ' in under a minute'
    : f.minutes < 120 ? ` in ${f.minutes} min` : ` in ${roughly(f.minutes * 60)}`
  const missing = f.missing.length === 0 ? ' · nothing missing' : ` · ${f.missing.length} missing`
  return `${f.filed} of ${plural(f.total, 'track')} filed${took}${missing}`
}

/** One track on the "Waiting for a copy" shelf (idea 1): parked on the long wait for Soulseek, when it was
 *  last looked for, when it will be next, and why it is waiting. */
export interface WaitingItem { id: number; title: string; why: string; lastLook: string; nextLook: string }

/** The tracks Flackey has not found yet and is still looking for: the rows on the long wait for Soulseek
 *  (`soulseekWait`), oldest look first. The quick ladder's minutes-long backoff is not here -- those rows
 *  are between two tries of one pass, not waiting for someone to come online. */
export function waitingShelfOf(all: Bundle[], now: Date): WaitingItem[] {
  return all.filter(b => b.request.state === 'queued' && b.request.retry_after && soulseekWait(b.request.flag_reason))
    .sort((a, c) => a.request.updated_at.localeCompare(c.request.updated_at) || a.request.id - c.request.id)
    .map(b => {
      const r = b.request
      const since = Math.max(0, (now.getTime() - new Date(r.updated_at).getTime()) / 1000)
      const until = Math.max(0, (new Date(r.retry_after!).getTime() - now.getTime()) / 1000)
      // "waiting for Soulseek: nobody sharing it came online; 3 more looks, one every 6 h" -> the middle.
      const why = (r.flag_reason ?? '').replace(/^waiting for Soulseek\s*[:—–-]?\s*/i, '').split(';')[0].trim()
      return {
        id: r.id, title: titleOf(b).title,
        why: why ? why[0].toUpperCase() + why.slice(1) : 'Nobody sharing it is online yet',
        lastLook: r.updated_at ? `looked ${roughly(since)} ago` : 'looked before',
        nextLook: until <= 0 ? 'looking again now' : `next look in ${roughly(until)}`,
      }
    })
}
