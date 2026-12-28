import { useState } from 'react'
import RequestRow from './RequestRow'
import { plural, type GroupView, type RowAction, type Stage } from '../../presentation'
import type { PlayerState } from './DownloadPage'

/** One segment of the batch bar: a count, the class that tones it and the words beside its dot. The two
 *  tabs draw the same widget over different questions -- "where is this batch" and "where did it stop" --
 *  so they share everything but this list. */
interface Segment { key: string; n: number; label: string }
const shown = (segments: Segment[]) => segments.filter(s => s.n > 0)

/* The Failed tab's bar, split by the stage a run stopped on. Worded rather than named: "Search 12" is the
   chip's job, and a legend beneath a bar has room to say what stopping there meant. Pipeline order, with
   the two answers that are not rungs at the end. */
const FAILED_LEGEND: Record<Stage, string> = {
  // Not "found nothing": a search that never got an answer (Telegram dropped, the bot did not reply)
  // stops here too, and the rows say which it was (0.8 QA bug 2).
  search: 'stopped while searching',
  choose: 'stopped while waiting on you',
  download: 'could not finish the download',
  verify: 'failed the quality check',
  stopped: 'you stopped',
  waiting: 'still waiting',
  unknown: 'stopped for a reason this copy did not record',
}
const FAILED_ORDER: Stage[] = ['search', 'choose', 'download', 'verify', 'stopped', 'waiting', 'unknown']

interface Props {
  g: GroupView
  /** Which question the batch bar answers. The rows are the tab's business; the bar is the batch's. */
  view: 'active' | 'history' | 'failed'
  whyOpen: Set<number>
  onAction: (kind: RowAction['kind'], rowId: number, path?: string) => void
  onChoose: (rowId: number, cid: number) => void
  /** Stop every row that has not started yet: the folded "N more up next" line's Stop all. */
  onStopAll?: (ids: number[]) => void
  /** Get extended for every row of the batch with one on offer, one after another (issue #187). */
  onGetAllExtended?: (ids: number[]) => void
  /** Passed straight through to the rows: the page owns the one audio element, the group only
   *  hands it down. */
  player: PlayerState; onPlay: (key: string, url: string) => void
  /** A held file was played for long enough to judge it. */
  onHeard?: (rowId: number, seconds: number) => void
  /** Held files whose Keep was refused; one that is locked again has a new warning. */
  keepRefused?: ReadonlySet<number>
}
export default function Group({ g, view, whyOpen, onAction, onChoose, onStopAll, onGetAllExtended, player, onPlay, onHeard, keepRefused }: Props) {
  const s = g.summary
  const [showUpNext, setShowUpNext] = useState(false)
  /* A 21-track album used to open as 21 identical "Next in line" rows, and the first screen showed none of
     the tracks actually doing something. The ones that have not started fold into one line at the bottom;
     each comes back in its place the moment it starts, because it then stops being "up next". One alone
     stays a row: a line saying "1 more up next" takes the same room and says less. */
  const upNext = view === 'active' ? g.rows.filter(r => r.pill?.kind === 'upnext') : []
  const fold = upNext.length > 1
  // Once the fold goes (one or none left to start) it is closed, so a later fold comes back folded.
  if (!fold && showUpNext) setShowUpNext(false)
  const rows = fold ? g.rows.filter(r => r.pill?.kind !== 'upnext') : g.rows
  const row = (r: GroupView['rows'][number]) => <RequestRow key={r.id} view={r} whyOpen={whyOpen.has(r.id)} onAction={onAction}
    onChoose={onChoose} player={player} onPlay={onPlay} onHeard={onHeard} newWarning={keepRefused?.has(r.id)} />
  // Offered, and not already being fetched: a press while some are running takes only the rest.
  const offered = g.rows.filter(r => r.extendedOffer?.state === 'offer')
  const waiting = offered.filter(r => !r.extendedOffer!.busy)
  const failedView = view === 'failed'
  /* Every row in the batch lands in exactly one segment, so the bar fills its width and nothing goes
     missing into an unexplained gap: filed, working, waiting on the owner, parked on a backoff, failed.
     `inFlight` is working right now and no longer counts the parked rows -- the header used to say
     "41 in progress" an inch above the bar drawn to correct precisely that. */
  const segments = failedView
    ? shown(FAILED_ORDER.map(st => ({ key: st, n: s.failedStages[st], label: FAILED_LEGEND[st] })))
    : shown([
      { key: 'filed', n: s.filed, label: 'filed' },
      { key: 'working', n: s.inFlight, label: 'searching / downloading / verifying' },
      { key: 'needs', n: s.needsChoice, label: s.needsChoice === 1 ? 'needs you' : 'need you' },
      { key: 'waiting', n: s.waiting, label: 'waiting to retry' },
      // Not a retry: downloaded and checked, and waiting on the owner to plug the drive in -- amber, as `needs`
      { key: 'drive', n: s.forDrive, label: 'waiting for your music drive' },
      { key: 'failed', n: s.failed, label: 'failed' },
    ])
  // Proportional, never rounded: five rounded percentages do not add up to 100 and the error shows as a
  // sliver of track at the end of a bar that is in fact complete.
  const bar = segments.map(x => <span key={x.key} className={`group-seg tone-${x.key}`} style={{ flexGrow: x.n }} />)
  return (
    <section className="group-section">
      <div className="group-head"><h2>{g.name}</h2>
        {/* The counts live under the bar now, beside the colour that carries them. What belongs up here is
            the size of the batch -- and, on the Failed tab, how much of it stopped. */}
        {g.key.startsWith('pl-') && offered.length > 1 && onGetAllExtended && (
          <button className="btn-secondary group-extended" disabled={waiting.length === 0}
                  onClick={() => onGetAllExtended(waiting.map(r => r.id))}>
            {waiting.length === 0 ? 'Getting extended…' : `Get all extended (${waiting.length})`}</button>)}
        {/* The batch's size and how much of it is filed, in the words the owner would say it (UI proposal 4).
            "Whole batch" went: the bar under it already says the counts are about the whole playlist. */}
        <span className="summary">{failedView ? `${s.failed} of ${plural(s.total, 'track')} stopped` : `${plural(s.total, 'track')} · ${s.pct}% filed`}</span></div>
      {failedView
        ? <div className="group-bar" role="img" aria-label={`${g.name}: ${segments.map(x => `${x.n} ${x.label}`).join(', ')}`}>{bar}</div>
        : <div className="group-bar" role="progressbar" aria-valuenow={s.pct} aria-valuemin={0} aria-valuemax={100}
               aria-label={`${g.name}: ${s.filed} of ${s.total} filed`}>{bar}</div>}
      {/* The legend and, at its far end, how many rows the tab shows under it. The full sentence stays for
          screen readers: "49 shown" on its own does not say that the bar counts more than the list does. */}
      <div className="group-legend-row">
        <ul className="group-legend">
          {segments.map(x => (
            <li key={x.key} className="legend-item"><span className={`legend-dot tone-${x.key}`} aria-hidden="true" />{x.n} {x.label}</li>
          ))}
        </ul>
        <span className="group-shown" aria-hidden="true">{g.rows.length.toLocaleString()} shown</span>
      </div>
      <p className="group-scope visually-hidden">Showing {view === 'active' ? plural(g.rows.length, 'download') : plural(g.rows.length, view === 'failed' ? 'failed track' : 'history track')} matching this filter</p>
      <div className="group">
        {rows.map(row)}
        {fold && <div className="row upnext-fold">
          <span className="upnext-count" aria-hidden="true">{upNext.length}</span>
          <span className="upnext-text"><b>{upNext.length} more up next</b> · they start as slots free up</span>
          <button className="btn-link" aria-expanded={showUpNext} onClick={() => setShowUpNext(o => !o)}>{showUpNext ? 'Hide' : 'Show'}</button>
          {onStopAll && <button className="btn-link" onClick={() => onStopAll(upNext.map(r => r.id))}>Stop all</button>}
        </div>}
        {fold && showUpNext && upNext.map(row)}
      </div>
    </section>
  )
}
