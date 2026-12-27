import { useEffect } from 'react'
import Icon from './Icon'
import { PRIVACY_URL } from './UsageStatsAsk'

/* What the app fills in, by group; the website's privacy page has the same groups in full. Fields the schema
   allows but nothing sends are left out. UsageStatsCatalog.test.tsx fails when the schema changes, so this list
   and the privacy page get checked again. */
export const SHARED = [
  ['Your computer', 'Your Flackey version and how it was installed, your operating system and type of processor, '
    + 'and whether the audio tools Flackey needs are there.'],
  ['Setup and settings', 'Which setup steps you finished or skipped, and your choices for file format, folders, '
    + 'extended mixes and updates.'],
  ['Downloads', 'Whether you added a track or a playlist, where Flackey looked, how it went and why it failed. '
    + 'Also the file’s format, size and download speed.'],
  ['Quality checks', 'Whether the file passed, its sample rate, and any signs of a lossy copy or damage.'],
  ['Your actions', 'What you did with a download, like picking a version, retrying it or taking an extended mix.'],
  ['Library and connections', 'Roughly how many tracks you have, whether Soulseek and Telegram are connected, '
    + 'and whether Soulseek’s port is open.'],
  ['Running the app', 'How long Flackey ran, whether it crashed or updated, and where in its code an error '
    + 'happened.'],
  ['On every report', 'The date, a random ID for your copy of Flackey, and another for each time it runs.'],
] as const
export const NEVER_SHARED = 'Song, artist or label names, search text, links, file names, folder names, account '
  + 'details, error messages or logs.'

/** "What's shared?": the kinds of information usage stats carry, in plain words, with the full list one click
 *  away on the privacy page. */
export default function UsageStatsCatalog({ onClose }: { onClose: () => void }) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  return (
    <div className="modal-backdrop" onClick={e => { if (e.target === e.currentTarget) onClose() }}>
      <div className="modal" role="dialog" aria-modal="true" aria-labelledby="usage-catalog-title">
        <div className="modal-head">
          <h2 id="usage-catalog-title">What usage stats contain</h2>
          <button className="modal-close" onClick={onClose} aria-label="Close"><Icon name="x" size={14} /></button>
        </div>
        <div className="modal-body">
          <p className="muted">Usage stats show what works, what fails and how long it takes. Times and sizes are sent
            as ranges like “1-5s”, and small counts as exact numbers.</p>
          <dl className="usage-catalog">
            {[...SHARED, ['Never shared', NEVER_SHARED]].map(([name, text]) => <div key={name} className="usage-catalog-row">
              <dt>{name}</dt><dd>{text}</dd></div>)}
          </dl>
          <p className="muted">Flackey’s stats server never stores your IP address. The network in front of it keeps
            IP addresses for up to 7 days to block attacks, and a short list of the busiest ones for up to 400 days.
            The <a className="btn-link" href={PRIVACY_URL} target="_blank"
              rel="noreferrer">privacy page</a> has the full list.</p>
          <div className="modal-actions"><button className="btn-primary" onClick={onClose}>Done</button></div>
        </div>
      </div>
    </div>)
}
