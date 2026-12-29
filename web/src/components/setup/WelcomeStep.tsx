import { useEffect, useState } from 'react'
import { api } from '../../api'
import { optIn } from '../../telemetry'
import UsageStatsAsk from '../UsageStatsAsk'
import type { UsageStatsChoice } from '../UsageStatsAsk'
import RecordLight from './RecordLight'

/** `arriving` is false when the owner comes Back to this page: the light comes up once, on arrival. */
export default function WelcomeStep({ onStart, arriving = true }: { onStart: () => void; arriving?: boolean }) {
  // Hidden until the server says usage stats can run here, and on any error: no card beats a broken one.
  const [available, setAvailable] = useState(false)
  // Nothing chosen, always: opting in has to be the owner's own click, and "Not now" is just as easy.
  const [choice, setChoice] = useState<UsageStatsChoice | null>(null)
  useEffect(() => {
    let live = true
    api.telemetry().then(t => { if (live) setAvailable(!!t?.available && !t.enabled) }).catch(() => undefined)
    return () => { live = false }
  }, [])
  // The choice is applied here, not on the segment's click, so changing your mind before Get started never
  // switches stats on and off again. The opt-in goes out first and every setup event after it waits on it,
  // so the funnel starts at this click. The wizard itself never waits on it, and a failure leaves stats off.
  // "Not now" leaves stats off and records the answer, so the one-time prompt never follows this owner out of
  // setup. No choice at all is not an answer: stats stay off and nothing is recorded, so that prompt asks
  // once after setup, and dismissing it there is the "no".
  const start = () => {
    if (available) {
      if (choice === 'share') optIn()
      else if (choice === 'not-now') api.telemetryAsked().catch(() => undefined)
    }
    onStart()
  }
  return (<div className="setup welcome">
    <RecordLight arriving={arriving} />
    <div className="welcome-body">
      {/* Only this part scrolls. Get started stays outside it, so the smallest window still shows it. */}
      <div className="welcome-scroll">
        <div className="pitch">
          <h1>Flackey</h1>
          <p className="lead">Paste a YouTube or Spotify link, or type a track name. Get the best copy that exists — lossless where Soulseek has it — tagged and filed in your library folder, ready to drag into Rekordbox.</p>
        </div>
        {available && <UsageStatsAsk value={choice} onChoose={setChoice} />}
      </div>
      <div className="cta">
        <button className="btn-primary lg" onClick={start}>Get started</button>
        <div className="note">Two minutes: pick a folder, then connect Telegram, Soulseek or both.</div>
      </div>
    </div>
  </div>)
}
