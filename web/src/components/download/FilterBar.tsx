import HelpTag from '../HelpTag'
import { selectionKeys } from './selectionKeys'
import { plural, type Filter } from '../../presentation'

type View = 'active' | 'history' | 'failed'
interface Chip {
  key: Filter; label: string; tone?: 'amber' | 'red' | 'purple'; views: View[]
  /** Behind a 1px rule. Waiting is not a rung of the pipeline, it is "not working right now", and reading
   *  it in line with the stages it sits between claims a progression that is not happening. */
  divided?: boolean
  /** Left out at zero. On a fresh database `Unknown` and `Choose` are always zero, and a permanent
   *  `Unknown 0` is noise in a bar whose whole job is saying where things went. */
  hideAtZero?: boolean
  /** What the chip counts, on the app's own help tag (the Mac window shows no `title`). Per chip, not per
   *  key: `search` is a track doing something on one tab and where it stopped on the other. */
  tip?: string
}
/* One table, both tabs, one vocabulary -- the same `Stage` keys read at two points in time. Only the words
   differ: on the active tab a stage is what a track is doing ("Searching"), on the Failed tab it is where
   it stopped ("Search"). Active order is pipeline order, so the chips read as the ladder the rows draw. */
const CHIPS: Chip[] = [
  { key: 'all', label: 'All', views: ['active', 'history', 'failed'] },
  { key: 'search', label: 'Searching', views: ['active'],
    tip: 'Working out which track this is.' },
  { key: 'choose', label: 'Needs you', tone: 'amber', views: ['active'],
    tip: 'Waiting for you to pick a version, or to listen to a file and decide.' },
  { key: 'download', label: 'Downloading', views: ['active'],
    tip: 'Getting a copy, from Soulseek first, then Deezer.' },
  { key: 'verify', label: 'Verifying', views: ['active'],
    tip: 'Checking the file, then filing it in your library.' },
  { key: 'waiting', label: 'Waiting', tone: 'amber', views: ['active'], divided: true,
    tip: 'Not working right now: waiting to try again.' },
  { key: 'search', label: 'Search', tone: 'amber', views: ['failed'],
    tip: 'Nothing to download turned up, or it stopped while searching.' },
  { key: 'choose', label: 'Choose', tone: 'amber', views: ['failed'], hideAtZero: true,
    tip: 'Stopped with an error while waiting for your pick.' },
  { key: 'download', label: 'Download', tone: 'red', views: ['failed'],
    tip: 'Stopped with an error while getting a copy.' },
  { key: 'verify', label: 'Verify', tone: 'purple', views: ['failed'],
    tip: 'Failed the quality check, or stopped while checking or filing.' },
  { key: 'stopped', label: 'Stopped', views: ['failed'],
    tip: 'You stopped these. Retry all leaves them alone.' },
  { key: 'unknown', label: 'Unknown', views: ['failed'], hideAtZero: true,
    tip: "Stopped with an error at a step Flackey didn't record." },
  { key: 'done', label: 'Done', views: ['history'] },
  { key: 'failed', label: 'Failed', tone: 'red', views: ['history'] },
]

interface Props {
  filter: Filter
  counts: Record<Filter, number>
  onFilter: (f: Filter) => void
  onClearFailed: () => void
  view: View
  /** Render the chips as a row inside an existing `.filterbar`, rather than as a bar of their own. The
   *  Failed tab holds its chips and its "Retry all" sentence in one block; two filter bars stacked on one
   *  tab is what this row of chips exists to avoid. */
  bare?: boolean
  /** "Remove these": how many of the rows on screen it would take, and the press that opens the confirm.
   *  Disabled while the confirm is open, so the strip below is the only way forward from there. */
  removeCount: number
  onRemoveThese: () => void
  confirming?: boolean
}

export default function FilterBar({ filter, counts, onFilter, onClearFailed, view, bare, removeCount, onRemoveThese, confirming }: Props) {
  const chips = CHIPS.filter(c => c.views.includes(view) && !(c.hideAtZero && counts[c.key] === 0 && filter !== c.key))
  return (
    <div className={bare ? 'filterbar-row' : 'filterbar'}>
      <span className="filter-scope">{view === 'active' ? 'Downloads' : view === 'failed' ? 'Failed' : 'History'} · {plural(counts.all, 'track')}</span>
      <div className="stage-filters" role="radiogroup" aria-label={`Filter ${view === 'active' ? 'downloads' : view}${view === 'history' ? ' by outcome' : ' by stage'}`} onKeyDown={selectionKeys}>
      {chips.map(c => {
        const count = counts[c.key]
        const toned = c.tone && count > 0 ? ` ${c.tone}` : ''
        const chip = <button className="chip" role="radio" aria-checked={filter === c.key} tabIndex={filter === c.key ? 0 : -1} onClick={() => onFilter(c.key)}>
          {c.label} <span className={`count${toned}`}>{count}</span>
        </button>
        return (
          <span className="stage-option" key={c.label}>
            {c.divided && <span className="chip-divider" aria-hidden="true" />}
            {c.tip ? <HelpTag text={c.tip}>{chip}</HelpTag> : chip}
          </span>
        )
      })}
      </div>
      <button className="btn-secondary bulk-remove" disabled={removeCount === 0 || confirming} onClick={onRemoveThese}>
        {removeCount === 1 ? 'Remove 1 track' : `Remove these ${removeCount}`}
      </button>
      {view !== 'active' && <button className="btn-secondary" disabled={counts.failed === 0 || confirming} onClick={onClearFailed}>Clear failed</button>}
    </div>
  )
}
