import { useEffect, useState } from 'react'

const wantsStill = () => window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false
const offScreen = () => document.visibilityState === 'hidden'

/* dark: the window is not on screen yet, so the light waits for someone to see it.
   clip: the light comes up, once. settle: the picture fades in over the clip's last frame.
   rest: the picture alone. Every way out of the clip ends here, and nothing moves again. */
type Phase = 'dark' | 'clip' | 'settle' | 'rest'

const START_WITHIN_MS = 1200   // a clip that has not started by then is not coming; show the picture
const SETTLE_MS = 320          // the `settle` animation in app.css, plus a frame

/** The website's record behind first-run setup, as a still picture. With `arriving`, a short clip of the
 *  light coming up leads into it once and is then taken off the page, so nothing is left decoding. Reduced
 *  motion, a window put away half-way, or a clip that cannot play all go straight to the picture. A picture
 *  that cannot load leaves the plain black the words are already readable on. */
export default function RecordLight({ arriving = false }: { arriving?: boolean }) {
  const [phase, setPhase] = useState<Phase>(() => !arriving || wantsStill() ? 'rest' : offScreen() ? 'dark' : 'clip')
  const [started, setStarted] = useState(false)
  const [picture, setPicture] = useState(true)
  useEffect(() => {
    if (phase === 'rest') return
    const look = () => { if (phase === 'dark') { if (!offScreen()) setPhase('clip') } else if (offScreen()) setPhase('rest') }
    document.addEventListener('visibilitychange', look)
    return () => document.removeEventListener('visibilitychange', look)
  }, [phase])
  useEffect(() => {
    const wait = phase === 'settle' ? SETTLE_MS : phase === 'clip' && !started ? START_WITHIN_MS : null
    if (wait === null) return
    const t = setTimeout(() => setPhase('rest'), wait)
    return () => clearTimeout(t)
  }, [phase, started])
  return (<div className={`record-light ${phase}`} aria-hidden="true">
    {(phase === 'clip' || phase === 'settle') && <video src="/lit-record.mp4" muted playsInline autoPlay preload="auto"
      disablePictureInPicture onPlaying={() => setStarted(true)} onEnded={() => setPhase('settle')} onError={() => setPhase('rest')} />}
    {picture && <img src="/lit-record.webp" alt="" onError={() => setPicture(false)} />}
  </div>)
}
