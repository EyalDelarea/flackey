import { useEffect, useRef, useState } from 'react'
import { ApiError, api } from '../../api'
import type { Live } from '../../live'
import { asSentence, batchFinishOf, waitingShelfOf, bucketCounts, bucketFor, bulkRemoveOf, clearConfirmText, failedSummary, groupRows, matchesFilter, removeConfirmText, heldKey, searchTextOf } from '../../presentation'
import type { Filter, RowAction } from '../../presentation'
import type { Bundle } from '../../api'
import { usePlatform } from '../../platform'
import Banner from '../Banner'
import HelpTag from '../HelpTag'
import BatchFinished from './BatchFinished'
import WaitingShelf from './WaitingShelf'
import { useWatchedPlaylists } from './watchedPlaylists'
import type { WatchedPlaylists } from './watchedPlaylists'
import EmptyDownloads from './EmptyDownloads'
import FilterBar from './FilterBar'
import { selectionKeys } from './selectionKeys'
import Group from './Group'
import PasteBar from './PasteBar'
import SearchPanel from './SearchPanel'
import { useNameSearch } from './nameSearch'
import type { NameSearch } from './nameSearch'

/** Everything the page's one <audio> knows, spread over the cards that might be the one playing. It lives
 *  here because the element does; `Group` and `RequestRow` only carry it down. */
export interface PlayerState {
  /** The sample the owner pressed, by `SampleView.key`. Set on the press, not on the audio: the control
   *  lights immediately. A key rather than a candidate id since issue #92 -- a rejected row plays two
   *  clips that belong to no candidate, and one player has to be able to tell all of them apart. */
  playing: string | null
  /** Where that clip is, once the element has reported a position at all. Null means pressed and waiting. */
  clock: { key: string; at: number; of: number } | null
  /** Four seconds after a press with still nothing to play. */
  slow: boolean
  /** The sample whose last press could not be loaded. Transient -- the next press clears it. */
  failed: string | null
}

// Deezer's previews are 30 s. Only a fallback: the element reports the real duration on the first
// `timeupdate`, and it is NaN until metadata lands.
const SAMPLE_SECONDS = 30

// Asked of `bucketOf` rather than spelled out here. This file used to keep its own list of the failed
// states, which is how the badge came to count four of them while the button beneath it retried two.
/** Queue a pasted link and answer with the line to show for it. The refresh is a courtesy: its failure says
 *  nothing about the link, which is already queued. */
export const addLink = (live: Pick<Live, 'refresh'>) => async (url: string): Promise<string> => {
  const { summary } = await api.submit(url)
  try { await live.refresh() } catch { /* the stream catches up */ }
  return summary
}

const isFailed = (b: Bundle) => bucketFor(b) === 'failed'
const isFinished = (b: Bundle) => isFailed(b) || bucketFor(b) === 'done'

function useNow(ms: number) {
  const [now, setNow] = useState(() => new Date())
  useEffect(() => { const t = setInterval(() => setNow(new Date()), ms); return () => clearInterval(t) }, [ms])
  return now
}

/** `onReport` opens the bug report for one failed row (issue #165). The dialog lives in `App`, which already
 *  owns the general one; without the callback the rows offer no report at all rather than a dead link. */
export default function DownloadPage({ live, onReport, watching, names: kept, onSettings }: {
  live: Live; onReport?: (requestId: number) => void; watching?: WatchedPlaylists
  /** The box and its search, kept by App when it passes one in, so they outlive a visit to another tab. */
  names?: NameSearch; onSettings?: () => void
}) {
  const ownNames = useNameSearch(addLink(live))
  const names = kept ?? ownNames
  const now = useNow(1000)
  const platform = usePlatform()
  const [whyOpen, setWhyOpen] = useState<Set<number>>(new Set())
  // Rows whose Get extended is running (issue #187)
  const [extending, setExtending] = useState<Set<number>>(new Set())
  const [actionError, setActionError] = useState<string | null>(null)
  // One axis or the other, never both: `Bucket` and `Stage` share no value, so a single predicate picks
  // whichever the pressed chip named. Stage is a filter here and nothing more -- the list still groups by
  // playlist, because each group owns a bar and a summary that nesting would break.
  const [filter, setFilter] = useState<Filter>('all')
  const [retryingAll, setRetryingAll] = useState(false)
  const [exporting, setExporting] = useState(false)
  // The ids "Remove these" will take, snapshotted at the first press: the list keeps changing under a live
  // queue, and the confirm must remove exactly the rows it counted. Null when no confirm is open.
  const [confirmRemove, setConfirmRemove] = useState<{ ids: number[]; live: number } | null>(null)
  const [removing, setRemoving] = useState(false)
  // "Clear failed" forgets every failed row, on every tab and filter, in one press (WEB-12): the count it
  // will take, snapshotted when the confirm opens. Null when no confirm is open.
  const [confirmClear, setConfirmClear] = useState<number | null>(null)
  const [clearing, setClearing] = useState(false)
  const [view, setView] = useState<'active' | 'history' | 'failed'>('active')
  // One element for the whole page, and the key it is playing: two rows can sit in `awaiting_review` at
  // once, and starting a sample in one has to stop the one already running in the other.
  const audio = useRef<HTMLAudioElement>(null)
  // What the press says, not what the audio says: the card lights the moment it is pressed, and the clock
  // arrives whenever the element gets round to it.
  const [playing, setPlaying] = useState<string | null>(null)
  // Where the clip is, once the element has said so at all. It carries the key because it outlives
  // `playing` by the length of the ended fade -- a rail belongs to the control it was filling.
  const [clock, setClock] = useState<PlayerState['clock']>(null)
  // A press whose load came to nothing. Availability is settled before the card is drawn, so this is the
  // transient half: a signed URL that expired, Deezer unreachable at press time. The next press clears it
  // and the button never goes away.
  const [failed, setFailed] = useState<string | null>(null)
  // Which sample the element's `src` points at. The error event carries no key, and the handler's own
  // `playing` can already have moved on to the next press by the time a failed load reports back -- so
  // the key the blame belongs to rides in a ref, written at the same moment as the `src`.
  const source = useRef<string | null>(null)
  // What History has already shown: a fresh id that lands in a terminal state while the owner is looking
  // elsewhere stays counted until they open History, so a finished batch is never silently absorbed.
  const [seenHistoryIds, setSeenHistoryIds] = useState<Set<number>>(new Set())
  const soulseekConnected = live.health?.lossless?.enabled && live.health.lossless.provider?.status === 'ok'
  const opts = { libraryRoot: live.settings?.library_root ?? '', telegramAuthorized: live.health?.telegram_authorized ?? true, soulseekConnected, now, whyOpen: false, fetchProgress: live.fetchProgress, platform }
  const bundles = [...live.bundles.values()]
  const scoped = bundles.filter(b => view === 'active' ? !isFinished(b)
    : view === 'failed' ? isFailed(b)
    : isFinished(b))
  const historyIds = bundles.filter(isFinished).map(b => b.request.id)
  // The first snapshot this launch is history the owner already knows about, not a batch that "just"
  // finished -- otherwise a returning owner with a long history sees it all counted as new on open.
  const seededHistory = useRef(false)
  useEffect(() => {
    if (seededHistory.current || bundles.length === 0) return
    seededHistory.current = true
    setSeenHistoryIds(new Set(historyIds))
  }, [bundles.length])
  // Kept by App when it passes one in, so the finish card outlives a visit to another tab.
  const own = useWatchedPlaylists(bundles)
  const { watched, dismiss: dismissBatch } = watching ?? own
  const finished = live.playlists.filter(p => watched.has(p.id))
    .map(p => batchFinishOf(bundles, p, watched.get(p.id))).filter(f => f != null)
  const [retryingBatch, setRetryingBatch] = useState<number | null>(null)
  const shelf = waitingShelfOf(bundles, now)
  const newInHistory = view === 'history' ? 0 : historyIds.filter(id => !seenHistoryIds.has(id)).length
  const openHistory = () => { setView('history'); setFilter('all'); setSeenHistoryIds(new Set(historyIds)) }
  const counts = bucketCounts(scoped)
  // Two populations, deliberately. The chips count what the tab is showing (`scoped`); the batch bar above
  // each group counts the whole playlist (`bundles`), because a Downloads tab that has already dropped every
  // finished row would otherwise draw a bar reading "0 filed" on a batch that is half filed.
  const groups = groupRows(scoped, live.playlists, opts, filter, bundles).map(g => ({ ...g, rows: g.rows.map(r => ({
    ...(whyOpen.has(r.id) && r.action?.kind === 'why' ? { ...r, action: { ...r.action, label: 'Hide why' } } : r),
    reportable: r.reportable && onReport != null,
    extendedOffer: r.extendedOffer && extending.has(r.id) ? { ...r.extendedOffer, busy: true } : r.extendedOffer })) }))
  // Taken from the rows actually on screen, not from every failed request: whatever the view is filtered
  // down to is what "Retry all" retries. `sweepable`, not "has a retry button" -- a track the owner stopped
  // carries the button and is still left out, so counting the buttons would promise a sweep of seventeen
  // and move none of them (issue #92). The sentence beside the button says so.
  const retryableIds = groups.flatMap(g => g.rows).filter(r => r.sweepable).map(r => r.id)
  // The rows on screen, narrowed by the same exported predicate `groupRows` filters with -- not a second
  // spelling of it, which is how the sentence came to describe all 55 failures beside a button offering to
  // retry the 12 the chip had left. One predicate, so the two cannot drift apart again.
  const visible = scoped.filter(b => matchesFilter(b, filter))
  const summary = failedSummary(visible)
  const removable = bulkRemoveOf(groups)
  // A confirm counted against one tab or filter is not a question about the next one.
  useEffect(() => { setConfirmRemove(null); setConfirmClear(null) }, [view, filter])
  const failedCount = bundles.filter(isFailed).length
  // One confirm at a time: two stacked strips would each claim to be the next step.
  const askRemove = () => { setConfirmClear(null); setConfirmRemove(removable) }
  const askClear = () => { setConfirmRemove(null); setConfirmClear(failedCount) }
  const clearFailed = () => {
    setClearing(true)
    api.clearFailed()
      .then(async ({ removed }) => {
        removed.forEach(id => live.dropBundle(id))
        setActionError(null)
        setConfirmClear(null)
        await refreshAfter()
      })
      .catch(err => setActionError(failMessage(err)))
      .finally(() => setClearing(false))
  }
  // A refused action's reason comes straight from the worker ("this copy is also a different recording…"), so
  // it is made into a sentence before it heads a banner.
  const failMessage = (err: unknown) => err instanceof ApiError ? asSentence(err.message) : "That didn't work. Try again."
  const run = (p: Promise<unknown>) => p.then(() => setActionError(null)).catch(err => setActionError(failMessage(err)))
  // The refresh after an action is a courtesy -- the stream would bring the same rows anyway. Its failure
  // says nothing about the action, which already went through, so it must not head a "didn't work" banner
  // and send the owner to press it a second time (WEB-2).
  const refreshAfter = async () => { try { await live.refresh() } catch { /* the stream catches up */ } }
  // A row action pressed again before its first answer would post twice -- a second Choose or Accept lands
  // on a row that has already moved and comes back as a 409 for something that worked (WEB-5).
  const inFlight = useRef(new Set<string>())
  const once = (key: string, start: () => Promise<unknown>) => {
    if (inFlight.current.has(key)) return
    inFlight.current.add(key)
    run(start().finally(() => inFlight.current.delete(key)))
  }
  /* Get extended is a search, a download and a fingerprint: long enough that the row has to say it is on it.
     One at a time, so a playlist's worth of them stands in Soulseek's line as one track would. */
  const getExtended = async (ids: number[]) => {
    setExtending(s => new Set([...s, ...ids]))
    for (const id of ids) {
      const trackId = live.bundles.get(id)?.track?.id
      try {
        if (trackId != null) {
          const r = await api.getExtended(trackId)
          setActionError(r.swapped ? null : r.message)
        }
      } catch (err) { setActionError(failMessage(err)) }
      finally { setExtending(s => { const n = new Set(s); n.delete(id); return n }) }
    }
    await refreshAfter()
  }
  const retryAll = () => {
    setRetryingAll(true)
    api.retryFailed(retryableIds)
      .then(async ({ retried }) => {
        // A 200 that re-queued nothing is still a press that did nothing: say so rather than leave the
        // owner watching an unchanged list.
        setActionError(retried.length === 0 ? 'Nothing could be retried — this list may be out of date.' : null)
        await refreshAfter()
      })
      .catch(err => setActionError(failMessage(err)))
      .finally(() => setRetryingAll(false))
  }
  // The finish card's second pass: the batch starts moving again, so the card steps aside by itself and
  // comes back with fresh numbers once it settles.
  const retryMissing = (playlistId: number, ids: number[]) => {
    setRetryingBatch(playlistId)
    api.retryFailed(ids)
      .then(async ({ retried }) => {
        setActionError(retried.length === 0 ? 'Nothing could be retried — this list may be out of date.' : null)
        await refreshAfter()
      })
      .catch(err => setActionError(failMessage(err)))
      .finally(() => setRetryingBatch(null))
  }
  // The whole Failed list as a text file in Downloads, shown in the file manager, for a shopping session.
  const exportMissing = () => {
    setExporting(true)
    api.exportMissing()
      .then(() => setActionError(null))
      .catch(err => setActionError(failMessage(err)))
      .finally(() => setExporting(false))
  }
  const removeThese = (counted: number[]) => {
    // A download that turned into a file waiting for an answer while the confirm was open keeps its file
    const ids = counted.filter(id => !live.bundles.get(id)?.picked?.held)
    setRemoving(true)
    api.removeRequests(ids)
      .then(async ({ removed, skipped }) => {
        removed.forEach(id => live.dropBundle(id))
        // Skipped is a row that moved into verify or filing since the page counted it, or is already gone.
        setActionError(skipped.length === 0 ? null
          : `${skipped.length === 1 ? 'One track was' : `${skipped.length} tracks were`} not removed — a file was being checked or filed. Try again in a moment.`)
        setConfirmRemove(null)
        await refreshAfter()
      })
      .catch(err => setActionError(failMessage(err)))
      .finally(() => setRemoving(false))
  }
  // Nothing on screen needs the clip once it has stopped, so the element does not keep it. Clearing the
  // attribute and re-running the load drops the decoded buffer; the next press re-resolves the sample
  // anyway, because the route signs a fresh URL every time. `source` goes with it, so the abort this
  // provokes has nobody to blame.
  const release = (el: HTMLAudioElement) => { source.current = null
    if (!el.hasAttribute('src')) return   // nothing was ever pressed, so there is nothing to let go of
    el.pause(); el.removeAttribute('src'); el.load() }
  // Detaching the element does not stop it -- a removed <audio> keeps playing its audio -- and `App`
  // swaps this whole page out for Library or Settings. Without this, switching tabs mid-sample leaves a
  // clip running with nothing on screen to stop it, and its buffer held for as long as the app is open.
  useEffect(() => { const el = audio.current; return () => { if (el) release(el) } }, [])
  // Pressing Stop, choosing a candidate and Esc all end the same way.
  const stop = () => { const el = audio.current; if (!el) return; el.currentTime = 0; release(el); setPlaying(null); setClock(null) }
  // Pressed, and still nothing to play. Keyed on `playing` as well, so a second press while the first is
  // still resolving starts the four seconds over rather than inheriting them.
  const waiting = playing != null && clock?.key !== playing
  const [slow, setSlow] = useState(false)
  useEffect(() => {
    if (!waiting) { setSlow(false); return }
    const timer = window.setTimeout(() => setSlow(true), 4000)
    return () => window.clearTimeout(timer)
  }, [playing, waiting])
  // Esc stops whatever is playing, from anywhere on the page -- the one candidate running is never more
  // than a keystroke away, however far the card has scrolled.
  useEffect(() => {
    if (playing == null) return
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') stop() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [playing])
  const onPlay = (key: string, url: string) => {
    const el = audio.current
    if (!el) return
    el.pause()
    setClock(null)
    setFailed(null)
    // A second press on the one that is playing is a stop, and a stop rewinds: the next press should
    // start the sample over rather than resume its last two seconds.
    if (playing === key) { el.currentTime = 0; release(el); setPlaying(null); return }
    // Assigning `src` re-runs the element's load, even with the same string -- which is what makes a
    // replay resolve a fresh signature instead of chasing the expired one.
    source.current = key
    el.src = url
    setPlaying(key)
    // Pausing the element -- or repointing its `src` -- rejects a `play()` that has not settled yet, with
    // an AbortError. Switching candidates does both, so this lands for the candidate left behind, one
    // microtask after the next one has been made the playing key. Clearing `playing` unconditionally there
    // would wipe out the new one: its sample would go on playing with its button back on Play, and no
    // Stop anywhere -- the very state the unmount cleanup exists to prevent.
    el.play()?.catch(() => setPlaying(p => (p === key ? null : p)))
  }
  // The list goes while a search is open, and the button that would stop a clip goes with it.
  const searching = names.open != null
  useEffect(() => { if (searching) stop() }, [searching])
  const onTaken = (alreadyThere: boolean, late?: boolean) => {
    names.taken(alreadyThere, late)
    if (!late) {
      setView('active'); setFilter('all')
      document.getElementById('download-link')?.focus()
    }
    void refreshAfter()
  }
  // How long each held file has been played. The server is told at once, so the answer outlives this page,
  // and again with Keep, which it refuses until it knows.
  const heard = useRef(new Map<string, number>())
  const [keepRefused, setKeepRefused] = useState<ReadonlySet<number>>(new Set())
  const onHeard = (id: number, seconds: number) => {
    const held = live.bundles.get(id)?.picked?.held
    if (!held || held.listened || heard.current.has(heldKey(held))) return
    heard.current.set(heldKey(held), seconds)
    api.heardHeld(id, held.rejection_id, seconds).catch(() => undefined)
  }
  const keepPick = async (id: number) => {
    const held = live.bundles.get(id)?.picked?.held
    if (!held) return
    const seconds = heard.current.get(heldKey(held))
    if (!held.listened && seconds != null) await api.heardHeld(id, held.rejection_id, seconds)
    try { await api.accept(id) }
    catch (err) { setKeepRefused(s => new Set(s).add(id)); throw err }
    // Refused with a new warning, the row has to show it
    finally { await refreshAfter() }
  }
  const discardPick = async (id: number) => {
    const held = live.bundles.get(id)?.picked?.held
    if (!held) return
    // Refused because the file is gone, the row has to become one that can be removed
    try { await api.discardHeld(id, held.rejection_id) } finally { await refreshAfter() }
  }
  // Keep and Discard take their own button away, and the focus with it. It goes on to the file that asks
  // next: the same one after a new warning, else the next one down, else the tab.
  const decided = useRef<{ next: number[]; from: Element } | null>(null)
  const decide = (id: number, act: (id: number) => Promise<void>) => {
    stop()
    const from = document.activeElement
    const ids = groups.flatMap(g => g.rows).filter(r => r.samples?.pick).map(r => r.id)
    const at = ids.indexOf(id)
    decided.current = from?.closest('.row.hold') ? { from, next: [id, ...ids.slice(at + 1), ...ids.slice(0, at)] } : null
    once(`accept:${id}`, () => act(id))
  }
  useEffect(() => {
    const was = decided.current
    if (!was) return
    const at = document.activeElement
    if (at === was.from) return                          // no answer yet, or refused and nothing changed
    decided.current = null
    if (at !== document.body || was.from.isConnected) return      // the person moved it
    const row = was.next.map(id => document.querySelector(`.row.hold[data-row="${id}"]`)).find(r => r != null)
    const plays = row?.querySelectorAll<HTMLButtonElement>('.compare .play')
    const to = plays?.[plays.length - 1] ?? document.getElementById(`download-tab-${view}`)
    to?.focus()
  })
  const onAction = (kind: RowAction['kind'], id: number, path?: string) => {
    if (kind === 'why') setWhyOpen(s => { const n = new Set(s); n.has(id) ? n.delete(id) : n.add(id); return n })
    else if (kind === 'reveal' && path) run(api.reveal(path))
    else if (kind === 'retry') once(`retry:${id}`, () => api.retry(id).then(refreshAfter))
    // A wait that ended on its own a moment before the press: the row has moved on, the server refuses with
    // a 400 and touches nothing, and the refresh shows where the row is now -- an error banner would be wrong.
    else if (kind === 'tryNow') once(`retry:${id}`, () => api.tryNow(id)
      .catch(err => { if (!(err instanceof ApiError && err.status === 400)) throw err })
      .then(refreshAfter))
    // Filing moves the very file the block above was playing, so the clip has to stop with it -- the row
    // is about to be redrawn as a finished track with no player on it at all.
    else if (kind === 'accept') { stop(); once(`accept:${id}`, () => api.accept(id).then(refreshAfter)) }
    else if (kind === 'keepHeld') { stop(); once(`keepHeld:${id}`, () => api.keepHeld(id).then(refreshAfter)) }
    else if (kind === 'keepPick') decide(id, keepPick)
    else if (kind === 'discardPick') decide(id, discardPick)
    else if (kind === 'searchAgain') { const b = live.bundles.get(id); if (b) names.search(searchTextOf(b)) }
    else if (kind === 'cancel') once(`cancel:${id}`, () => api.cancel(id))
    else if (kind === 'report') onReport?.(id)
    else if (kind === 'extended') void getExtended([id])
    else if (kind === 'keep') {
      const trackId = live.bundles.get(id)?.track?.id
      if (trackId != null) once(`keep:${id}`, () => api.keepThis(trackId).then(refreshAfter))
    }
    // A finished row goes through DELETE as it always has. A live one -- parked, queued, downloading --
    // has to be stopped first, which only the batch route does, so it goes there as a batch of one.
    else if (kind === 'remove') {
      const b = live.bundles.get(id)
      if (!b || isFinished(b)) once(`remove:${id}`, () => api.removeRequest(id).then(() => live.dropBundle(id)))
      else removeThese([id])
    }
  }
  return (
    <>
      <PasteBar names={names} />
      {names.open && <SearchPanel names={names} onSettings={onSettings} onTaken={onTaken} />}
      {!names.open && <>
      <div className="download-views" role="tablist" aria-label="Download view" onKeyDown={selectionKeys}>
        {(['active', 'history', 'failed'] as const).map(v => (
          <button key={v} className="download-tab" role="tab" id={`download-tab-${v}`} aria-controls="download-panel"
            aria-selected={view === v} tabIndex={view === v ? 0 : -1}
            onClick={() => { if (v === 'history') openHistory(); else { setView(v); setFilter('all') } }}>
            {v === 'active' ? 'Downloads' : v === 'history' ? 'History' : 'Failed'}
            {v === 'history' && newInHistory > 0 && <span className="count amber" aria-hidden="true">{newInHistory}</span>}
            {v === 'failed' && <span className="count red"> {bundles.filter(isFailed).length}</span>}
          </button>
        ))}
      </div>
      <div className="download-panel" role="tabpanel" id="download-panel" aria-labelledby={`download-tab-${view}`} tabIndex={0}>
      {live.upgradeActivity && <Banner tone="amber" text={live.upgradeActivity} />}
      {/* Only over rows: a bar of zeros and a disabled "Remove these 0" said nothing an empty list did not */}
      {scoped.length > 0 && view !== 'failed' && <FilterBar filter={filter} counts={counts} onFilter={setFilter} onClearFailed={askClear} view={view}
        removeCount={removable.ids.length} onRemoveThese={askRemove} confirming={confirmRemove != null || confirmClear != null} />}
      {/* Shown for the whole tab, not only when something is retryable: a tab badged "Failed 45" whose
          rows are all rejected needs a disabled "Retry all 0" to answer why, where an absent button
          just looks like the feature is missing.
          The sentence beside it is the rest of that answer. The badge counts every failure and the button
          counts the ones the worker will take back, so the two numbers disagree by design -- and until this
          line was here, nothing on screen said so. It is built from the rows in view, like the ids are, so
          a filtered-down tab explains the tab the owner is actually looking at. `.filterbar` is 38px of
          single-line chrome elsewhere; the wide modifier lets this one grow to hold a sentence. */}
      {view === 'failed' && scoped.length > 0 && (
        <div className="filterbar wide stacked">
          <FilterBar filter={filter} counts={counts} onFilter={setFilter} onClearFailed={askClear} view="failed" bare
            removeCount={removable.ids.length} onRemoveThese={askRemove} confirming={confirmRemove != null || confirmClear != null} />
          <div className="filterbar-row">
          {summary && <p className="failed-summary">{summary}</p>}
          {/* Help tags, not `title`: the Mac window shows no `title` tooltip. Export takes every failed track
              whatever the chip says; Retry all takes only the sweepable rows on screen. */}
          <HelpTag text="Saves every failed track as a text list in Downloads.">
            <button className="btn-secondary export-missing" disabled={exporting} onClick={exportMissing}>
              {exporting ? 'Exporting…' : 'Export missing list'}</button>
          </HelpTag>
          <HelpTag text="Tries the tracks shown again. Skips stopped ones and failed quality checks.">
            <button className="btn-secondary" disabled={retryingAll || retryableIds.length === 0} onClick={retryAll}>
              {retryingAll ? 'Retrying…' : `Retry all ${retryableIds.length}`}
            </button>
          </HelpTag>
          </div>
        </div>
      )}
      {confirmRemove && (
        <div className="banner amber confirm" role="group" aria-label="Confirm removal"><span className="dot" />
          <span className="text">{removeConfirmText(confirmRemove)}</span>
          <button className="btn-primary" disabled={removing} onClick={() => removeThese(confirmRemove.ids)}>
            {removing ? 'Removing…' : `Remove ${confirmRemove.ids.length}`}</button>
          <button className="btn-link" disabled={removing} onClick={() => setConfirmRemove(null)}>Cancel</button>
        </div>
      )}
      {confirmClear != null && (
        <div className="banner amber confirm" role="group" aria-label="Confirm clearing failed"><span className="dot" />
          <span className="text">{clearConfirmText(confirmClear)}</span>
          <button className="btn-primary" disabled={clearing} onClick={clearFailed}>
            {clearing ? 'Clearing…' : `Clear ${confirmClear}`}</button>
          <button className="btn-link" disabled={clearing} onClick={() => setConfirmClear(null)}>Cancel</button>
        </div>
      )}
      <div className="scroll">
        {actionError && <Banner tone="red" text={actionError} onDismiss={() => setActionError(null)} />}
        {view === 'active' && shelf.length > 0 && <WaitingShelf items={shelf} />}
        {view === 'active' && finished.map(f => <BatchFinished key={f.playlistId} f={f} busy={retryingBatch === f.playlistId}
          onRetry={ids => retryMissing(f.playlistId, ids)} onDismiss={() => dismissBatch(f.playlistId)} />)}
        {/* The welcome card whenever nothing is running, not only before the first link ever */}
        {groups.length === 0 && (bundles.length === 0 || (view === 'active' && scoped.length === 0)) && <EmptyDownloads canSearch={!!live.health?.lossless?.enabled} />}
        {groups.length === 0 && scoped.length > 0 && <div className="empty">No tracks match this filter.</div>}
        {groups.length === 0 && bundles.length > 0 && scoped.length === 0 && view !== 'active' && <div className="empty">{view === 'failed' ? 'No failed downloads.' : 'No completed downloads yet.'}</div>}
        {/* Choosing unmounts the whole row, candidates and Stop button with it, so the clip has to be
            stopped at press time or it plays on with nothing on screen able to end it. */}
        {groups.map(g => <Group key={g.key} g={g} view={view} whyOpen={whyOpen} onAction={onAction}
          onStopAll={ids => ids.forEach(id => onAction('cancel', id))} onChoose={(rid, cid) => { stop(); once(`choose:${rid}`, () => api.choose(rid, cid)) }}
          onGetAllExtended={ids => void getExtended(ids)}
          player={{ playing, clock, slow, failed }} onPlay={onPlay} onHeard={onHeard} keepRefused={keepRefused} />)}
      </div>
      </div>
      </>}
      {/* The page's one player. `preload="none"` and no `src` until a play is pressed, because the route
          resolves the sample against Deezer on every request -- and none again the moment it stops.
          A load that fails here is a press that did not work, never a verdict on the candidate: whether it
          has a sample at all was settled before the card was drawn. So the error says so on that card and
          leaves its button live. The clock is kept on `ended` and dropped on the next press, so the rail
          finishes full and fades out full rather than draining as it goes. */}
      <audio ref={audio} preload="none"
        onTimeUpdate={e => { const key = source.current; if (key == null) return
          const el = e.currentTarget
          setClock({ key, at: el.currentTime, of: Number.isFinite(el.duration) && el.duration > 0 ? el.duration : SAMPLE_SECONDS }) }}
        onEnded={() => { const el = audio.current; if (el) release(el); setPlaying(null) }}
        onError={() => { const key = source.current; if (key == null) return
          setFailed(key); setPlaying(p => (p === key ? null : p)); setClock(c => (c?.key === key ? null : c)) }} />
    </>
  )
}
