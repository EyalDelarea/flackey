import { useEffect, useState } from 'react'
import Artwork from './Artwork'
import CandidateCard from './CandidateCard'
import Checks from './Checks'
import Compare from './Compare'
import SpectrogramWell from './SpectrogramWell'
import Stepper from './Stepper'
import Platter from './Platter'
import PlayButton from './PlayButton'
import Icon from '../Icon'
import HelpTag from '../HelpTag'
import type { RowAction, RowView } from '../../presentation'
import type { PlayerState } from './DownloadPage'

/** The wait, on the right rail as a pill. It says what the row is doing -- waiting -- and not only when
 *  that ends, because "Retry in 14m" under a status line read as a footnote to a row that looked idle for
 *  no reason. The three scales and the coarse tick above an hour are unchanged (#74). */
function RetryCountdown({ seconds }: { seconds: number }) {
  const [remaining, setRemaining] = useState(seconds)
  useEffect(() => { setRemaining(seconds) }, [seconds])
  // Above an hour the label only changes once a minute, so tick once a minute: the 6 h wait for Soulseek
  // (issue #74) was otherwise 21,600 re-renders of the same five words. Inside the hour it goes back to a
  // real per-second countdown, which is where a countdown is worth watching.
  const coarse = remaining > 3600
  const done = remaining <= 0
  useEffect(() => {
    if (done) return
    const step = coarse ? 60 : 1
    const timer = window.setInterval(() => setRemaining(value => Math.max(0, value - step)), step * 1000)
    return () => window.clearInterval(timer)
  }, [coarse, done])
  // Three scales, because the waits now span three orders of magnitude: 30 s on the quick ladder, 15 min
  // after a Soulseek queue, and 6 h while the request waits for the people online to change. A bare
  // `360m 0s` would read as a stuck row.
  const label = remaining <= 0 ? 'Retrying now' : remaining >= 3600
    ? `Waiting · ${Math.floor(remaining / 3600)}h ${Math.floor((remaining % 3600) / 60)}m`
    : remaining >= 60
      ? `Waiting · ${Math.floor(remaining / 60)}m ${remaining % 60}s`
      : `Waiting · ${remaining}s`
  return <span className="waiting-pill" aria-live="off"><span className="waiting-ring" aria-hidden="true" />{label}</span>
}

interface Props { view: RowView; whyOpen?: boolean; onAction: (kind: RowAction['kind'], rowId: number, path?: string) => void
  onChoose: (rowId: number, candidateId: number) => void
  /** Everything the page's single audio element knows. It lives on the page because the element does; the
   *  row only spreads it over its cards, and reads one thing off it for its own title line. */
  player: PlayerState; onPlay: (key: string, url: string) => void
  onHeard?: (rowId: number, seconds: number) => void; newWarning?: boolean }

export default function RequestRow({ view: v, whyOpen, onAction, onChoose, player, onPlay, onHeard, newWarning }: Props) {
  // `parked` washes a run of waiting rows into a band the eye can skip, at about half `washed` so it does
  // not compete with the rows that are actually asking for something.
  const cls = ['row', v.dimmed && 'dimmed', v.washed && 'washed', v.rejected && 'rejected',
    v.stage === 'waiting' && 'parked', v.samples?.pick && 'hold'].filter(Boolean).join(' ')
  // Which of this row's own candidates is playing, named by the version -- the candidates of a Choose row
  // share a title and differ only there. It goes inline on the title line and never on a line of its own:
  // a third line appearing on a press would push the whole candidate grid down every time.
  const nowPlaying = v.candidates?.find(c => c.sample?.key === player.playing)?.version ?? null
  // The ladder belongs under the title, spanning the row - not squeezed into the right rail beside the buttons.
  const showSteps = v.steps && !v.rejected && v.formatLabel == null
  // A file the quality check did not vouch for (unverified, or kept anyway) names its format without the
  // green tick: the tick would read as the pass the check row beside it says it is not (issue #97)
  const vouched = !v.checks.some(c => c.label === 'Quality check')
  // A lossy fallback keeps its amber tag on the rail instead: that one is a problem, not a fact
  const formatLine = v.fallback ? null : v.formatLabel
  return (
    <div className={cls} data-row={v.id}>
      <div className="row-main">
        <Artwork url={v.artworkUrl} rejected={v.rejected} />
        <div className="row-text">
          {/* Where it stopped, on the row rather than only in the chips above: the All list mixes every kind
              of failure, and a failed row has no ladder left to read it off. A sibling of the title rather
              than part of it, so the title is still the only thing the flex line ellipsizes. */}
          <div className="title">{v.bucket === 'failed' && v.stage && <span className={`stage-tag tone-${v.stage}`}>{v.stage}</span>}
            <span className="what"><bdi>{v.title}</bdi>{v.version && <span className="version"> (<bdi>{v.version}</bdi>)</span>}</span>
            {nowPlaying && <span className="now-playing">♪ {nowPlaying}</span>}</div>
          {v.status && <div className={`status ${v.statusTone}`}>{v.status}</div>}
          {/* The percentage moved to the platter on the right; what stays here is the part it cannot
              show -- how much of how big, from whom, how fast. */}
          {v.progress && <div className="xfer-label">{v.progress.label}</div>}
          {!v.progress && v.pill?.detail && <div className="xfer-label">{v.pill.detail}</div>}
          {v.fallback && <div className="fallback" title={v.fallback.reason}>{v.fallback.reason}</div>}
          {v.extendedNote && <div className="extended-note">{v.extendedNote}</div>}
          {v.extendedOffer?.state === 'swapped' && <div className="extended-note">{v.extendedOffer.label}</div>}
          {/* The status line above says what happened; this one says whether it is over. Every failed row
              carries it, on the Failed tab and in History alike -- "why is this here and can it come back"
              is the same question wherever the row is read. */}
          {v.outcome && <div className={`outcome${v.outcome.retryable ? '' : ' final'}`}>{v.outcome.note}</div>}
          {/* Stop, when the rail's one button is a waiting row's Try now: still on the row, just quieter. A
              real link, blue and the size of "Report this failure", so it reads as something to press. */}
          {v.stopLink && <div className="row-links">
            <button className="btn-link" aria-label={`${v.stopLink.label} ${v.title}`}
              onClick={() => onAction(v.stopLink!.kind, v.id, undefined)}>{v.stopLink.label}</button>
          </div>}
          {/* Under the note rather than on the rail beside Try again: it is not a way out of the failure, and
              the rail of a failed row already holds the one that is. */}
          {/* Where else to get it, beside the report: both are about a track Flackey could not get. Plain
              links, opened in the browser -- nothing is searched or fetched by the app (idea 8). */}
          {(v.storeLinks || v.reportable || v.searchAgain) && <div className="row-links">
            {v.searchAgain && <button className="btn-link" onClick={() => onAction('searchAgain', v.id, undefined)}>Search again</button>}
            {v.storeLinks && <span className="store-links">Look for it on{' '}
              {v.storeLinks.map((l, i) => <span key={l.label}>{i > 0 && ' · '}
                <a className="btn-link" href={l.url} target="_blank" rel="noreferrer">{l.label}</a></span>)}</span>}
            {v.reportable && <button className="btn-link muted report-failure" onClick={() => onAction('report', v.id, undefined)}>
              Report this failure</button>}
          </div>}
          {/* The filed format, on the checks' line in grey rather than in green on the rail: down a History
              list of identical rows the green block was the loudest thing on the page. Only the tick is green,
              and only where the quality check vouched for the file and no check above already carries one. */}
          <Checks checks={v.checks} after={formatLine && <span className="format-line">
            {v.checks.length > 0 ? <span className="sep" aria-hidden="true">·</span>
              : vouched && <Icon name="check" size={11} stroke={2.4} />}{formatLine}</span>} />
        </div>
        {showSteps && <div className="row-steps"><Stepper steps={v.steps!} /></div>}
        {/* The right rail is two fixed cells, drawn on every row whether or not they have anything in them,
            because each row is its own grid: a cell that came and went, or sized itself to its content,
            moved the buttons from one row to the next. The status cell holds the platter or the one standing
            fact a row has instead (a wait, a tag, the filed format); the actions cell has a slot for the
            row's button and one for Remove, so Remove sits at the same x on every row that has it. */}
        <div className="row-status">
          {v.retryInSeconds != null && <RetryCountdown seconds={v.retryInSeconds} />}
          {v.progress && <Platter pct={v.progress.pct} label={v.progress.label} />}
          {v.pill && <span className={`row-pill ${v.pill.kind}`}>{v.pill.kind === 'connecting' && <span className="row-pill-dot" aria-hidden="true" />}{v.pill.label}</span>}
          {v.fallback ? <span className="tag amber">{v.fallback.label}</span>
            : v.tag ? <span className="tag">{v.tag}</span> : null}
        </div>
        <div className="row-actions">
          {/* A cancel sits under the choices when there are choices to skip past, and on the right of the
              row when there are not -- which is where a track that is downloading right now needs it. */}
          <span className="row-action">
            {v.action && (v.action.kind !== 'cancel' || !v.candidates) && (() => {
              const button = <button className="btn-secondary" aria-description={v.action.tip}
                onClick={() => onAction(v.action!.kind, v.id, v.action!.path)}>{v.action.label}</button>
              return v.action.tip ? <HelpTag text={v.action.tip}>{button}</HelpTag> : button
            })()}
          </span>
          <span className="row-remove">
            {v.removable && <button className="btn-link muted" onClick={() => onAction('remove', v.id, undefined)}>Remove</button>}
          </span>
        </div>
      </div>
      {/* Above the spectrogram, not below it: the picture explains the verdict, and this is what to do
          about it. It is always open on a row that has something to play -- "See why" hides a diagram,
          and hiding the way out of a dead end behind a second press is what the row did wrong to begin
          with (issue #92). */}
      {/* Its own strip under the row, not a line in the text column: the column is a third of the row, and
          the two answers need the room to sit where the row's other buttons do (issue #187). */}
      {v.extendedOffer?.state === 'offer' && (
        <div className="extended-offer" role="group" aria-label={v.extendedOffer.label}>
          <HelpTag text={v.extendedOffer.tip}>
            <span className="extended-offer-label" tabIndex={0}>
              <Icon name="extend" size={13} />{v.extendedOffer.label}</span>
          </HelpTag>
          <div className="extended-offer-actions">
            <button className="btn-link muted" disabled={v.extendedOffer.busy}
                    onClick={() => onAction('keep', v.id, undefined)}>Keep this</button>
            <HelpTag text={v.extendedOffer.tip}>
              <button className="btn-secondary" disabled={v.extendedOffer.busy} aria-description={v.extendedOffer.tip}
                      onClick={() => onAction('extended', v.id, undefined)}>
                {v.extendedOffer.busy ? 'Getting…' : 'Get extended'}</button>
            </HelpTag>
          </div>
        </div>)}
      {/* The lossless copy the quality check held back (issue #97): the same strip as an extended mix on
          offer, since it asks the same question -- this one, or the copy that was filed? */}
      {v.held && (
        <div className="extended-offer held-copy" role="group" aria-label={v.held.label}>
          <HelpTag text={v.held.tip}>
            <span className="extended-offer-label" tabIndex={0}>{v.held.label}</span>
          </HelpTag>
          <div className="extended-offer-actions">
            <PlayButton sample={v.held.sample} player={player} onPlay={onPlay} />
            <button className="btn-secondary" aria-description={v.held.tip}
                    onClick={() => onAction('keepHeld', v.id, undefined)}>Keep lossless</button>
          </div>
        </div>)}
      {v.samples && <Compare key={v.samples.found?.key} s={v.samples} player={player} onPlay={onPlay} newWarning={newWarning} onHeard={s => onHeard?.(v.id, s)}
        onAccept={() => onAction(v.samples!.pick ? 'keepPick' : 'accept', v.id, undefined)} onDiscard={() => onAction('discardPick', v.id, undefined)} />}
      {v.candidates && (<>
        <div className="candidates">{v.candidates.map(c => <CandidateCard key={c.id} c={c} onChoose={() => onChoose(v.id, c.id)}
          player={player} onPlay={onPlay} />)}</div>
        {v.action?.kind === 'cancel' && <div className="skip"><button className="btn-link" onClick={() => onAction('cancel', v.id, undefined)}>{v.action.label}</button></div>}
      </>)}
      {v.rejection && whyOpen && <SpectrogramWell r={v.rejection} />}
    </div>
  )
}
