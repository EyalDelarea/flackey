import { useEffect, useRef, useState } from 'react'
import Icon from '../Icon'
import PlayButton from './PlayButton'
import type { SampleView, SamplesView } from '../../presentation'
import type { PlayerState } from './DownloadPage'

interface Props { s: SamplesView; player: PlayerState; onPlay: (key: string, url: string) => void; onAccept: () => void
  /** For a held pick: it was played for `HEARD_S`, and Discard. */
  onHeard?: (seconds: number) => void; onDiscard?: () => void
  /** Keep was pressed and refused because the file, checked again, got a new warning. */
  newWarning?: boolean }

// Long enough to have heard it. The server asks for the same before it keeps the file.
const HEARD_S = 3
// The clock moves about four times a second, less often in a window behind others
const MAX_STEP_S = 1.5

/** "It says a different recording — is it?" answered by ear (issue #92).
 *
 *  Two rows, always in the same order: what was asked for above what was found. The comparison only means
 *  anything in that direction, and a block that reordered itself depending on which half existed would
 *  make the owner re-read it every time. Each half is optional and says so when it is missing, rather than
 *  disappearing and leaving a lopsided block with nothing to explain the gap.
 *
 *  The page's one <audio> serves both, so starting one stops the other -- which is the whole point:
 *  these are meant to be heard back to back, not together.
 *
 *  A copy the quality check refused (issue #97) gets the same block with one row: there is nothing to hold
 *  it against -- the reference is a 30 s preview, lossy itself -- so the question is only "does this sound
 *  right to you", and the spectrogram behind See why is the other half of the answer.
 *
 *  A file the owner picked from a search (`s.pick`) can be kept only once it was listened to, and discarded
 *  at any time: nobody but the owner has said it is the right one. */
export default function Compare({ s, player, onPlay, onAccept, onHeard, onDiscard, newWarning }: Props) {
  const listen = s.kind === 'listen'
  const pick = s.pick
  const at = pick && s.found && player.clock?.key === s.found.key ? player.clock.at : 0
  const [heardHere, setHeardHere] = useState(false)
  // Playing time, added up from the small steps the clock takes: a stall adds nothing, a jump is not listening
  const heard = useRef({ at: 0, total: 0 })
  useEffect(() => {
    const step = at - heard.current.at
    heard.current.at = at
    if (step > 0 && step < MAX_STEP_S) heard.current.total += step
    if (heard.current.total >= HEARD_S && !heardHere) { setHeardHere(true); onHeard?.(heard.current.total) }
  }, [at, heardHere])
  const locked = pick != null && !pick.listened && !heardHere
  return (
    <div className="compare">
      <div className="compare-head">{listen ? 'Listen, then decide' : 'Listen to both, then decide'}</div>
      {!listen && <Side label="What you asked for" sample={s.reference} player={player} onPlay={onPlay}
        fallback={s.video
          ? <a className="btn-link" href={s.video.url} target="_blank" rel="noreferrer">Open your video at {s.video.at}</a>
          : <span className="muted">No copy of this to play</span>} />}
      <Side label={pick ? 'The file you picked' : 'What Flackey found'} sample={s.found} player={player} onPlay={onPlay}
        fallback={<span className="muted">The copy is no longer here</span>} />
      {/* Only where there is still a file to file. Everything else on this row is a way of looking at what
          happened; this is the one button that changes it, so it is the one thing drawn as a commitment. */}
      {s.found && (
        <div className="compare-act">
          <button className="btn-primary" onClick={onAccept} disabled={locked} aria-describedby={pick ? 'keep-why' : undefined}>
            <Icon name="check" size={12} stroke={2.2} />Keep it anyway
          </button>
          {pick && <button className="btn-secondary" onClick={onDiscard}>Discard file</button>}
          <span className="muted" id={pick ? 'keep-why' : undefined} aria-live={pick ? 'polite' : undefined}>{
            pick ? !locked ? pick.note : newWarning ? 'There is a new warning. Listen again, then decide.'
              : 'Listen to the file first, then you can keep it.'
            : listen ? 'Files this copy, tagged and named like any other track, and marked unverified.'
            : 'Files this copy, tagged and named like any other track.'}</span>
        </div>)}
    </div>
  )
}

function Side({ label, sample, player, onPlay, fallback }:
  { label: string; sample: SampleView | null; player: PlayerState; onPlay: (key: string, url: string) => void; fallback: React.ReactNode }) {
  const playing = sample != null && player.playing === sample.key
  const clock = sample != null && player.clock?.key === sample.key ? player.clock : null
  const waiting = playing && clock == null
  return (
    <div className={`compare-side${playing ? ' lit' : ''}`}>
      <span className="compare-label">{label}</span>
      {sample ? <PlayButton sample={sample} player={player} onPlay={onPlay} /> : fallback}
      {sample && (
        <span className={`sample-rail${waiting && player.slow ? ' stalled' : waiting ? ' waiting' : ''}`} aria-hidden>
          <span className="sample-rail-fill" style={waiting ? undefined : { transform: `scaleX(${clock ? Math.min(1, clock.at / clock.of) : 0})` }} />
        </span>)}
      {sample && player.failed === sample.key && <span className="muted">Couldn't load — try again</span>}
    </div>
  )
}
