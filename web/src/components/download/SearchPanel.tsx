import { useEffect, useRef, useState } from 'react'
import type { FormEvent, KeyboardEvent as ReactKeyboardEvent, ReactNode, Ref } from 'react'
import { ApiError, api } from '../../api'
import type { SearchAnswer, SearchResult } from '../../api'
import { mmss, plural } from '../../presentation'
import Icon from '../Icon'
import type { NameSearch } from './nameSearch'

/** The button that was pressed is gone, and the focus with it: the box is where the person goes on. */
const refocus = () => {
  if (document.activeElement === document.body) document.getElementById('download-link')?.focus()
}
const FIRST = 8            // rows before "Show more"

/** What a typed name opened, in place of the list below the box. Every name on it comes from strangers on
 *  Soulseek: shown as text only, each in its own <bdi> so a right-to-left one cannot reorder its neighbours. */
export default function SearchPanel({ names, onSettings, onTaken }: {
  names: NameSearch; onSettings?: () => void; onTaken: (alreadyThere: boolean, late?: boolean) => void
}) {
  const { close, search } = names
  const { query, phase } = names.open!
  useEffect(() => { refocus(); return refocus }, [phase])
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.defaultPrevented || e.isComposing || document.querySelector('[aria-modal="true"]')) return
      close()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  })
  const again = <button className="btn-primary" onClick={() => search(query)}>Try again</button>
  return (
    <div className="scroll search-panel">
      {phase.kind === 'searching' && <Message busy title="Searching Soulseek…" text="This can take a few seconds.">
        <button className="btn-secondary" onClick={close}>Cancel</button></Message>}
      {phase.kind === 'none' && <Message title={<>Nothing found for “<bdi>{query}</bdi>”</>}
        text={phase.hidden > 0
          ? `Only ${plural(phase.hidden, 'file')} in MP3 or other formats turned up, and Flackey looks for lossless ones. Different people are online at different times, so it can help to try later.`
          : 'Check the spelling, or try fewer words. Different people are online at different times, so it can also help to try later.'}>
        <button className="btn-secondary" onClick={close}>Close</button></Message>}
      {phase.kind === 'off' && <Message title="Searching by name needs Soulseek"
        text="Connect your Soulseek account in Settings, then search again. Links work without it.">
        <button className="btn-link" onClick={close}>Close</button>
        {onSettings && <button className="btn-primary" onClick={onSettings}>Open Settings</button>}</Message>}
      {phase.kind === 'problem' && <Message title="The search didn't finish" text={phase.text}>
        <button className="btn-link" onClick={close}>Close</button>{again}</Message>}
      {phase.kind === 'results' && <Results key={phase.answer.results[0]?.ref} query={query} answer={phase.answer}
        onClose={close} onAgain={() => search(query)} onTaken={onTaken} />}
    </div>
  )
}

function Message({ title, text, busy, children }: { title: ReactNode; text: string; busy?: boolean; children: ReactNode }) {
  return (
    <div className="empty empty-downloads">
      <span className={`empty-icon${busy ? ' searching' : ''}`}><Icon name="search" size={36} stroke={1.4} /></span>
      <div role="status" className="empty-say"><h2>{title}</h2><p>{text}</p></div>
      <div className="empty-act">{children}</div>
    </div>
  )
}

function Results({ query, answer, onClose, onAgain, onTaken }: {
  query: string; answer: SearchAnswer; onClose: () => void; onAgain: () => void; onTaken: (alreadyThere: boolean, late?: boolean) => void
}) {
  const [all, setAll] = useState(false)
  const [open, setOpen] = useState<string | null>(null)
  const list = useRef<HTMLUListElement>(null)
  const rows = all ? answer.results : answer.results.slice(0, FIRST)
  const focusGet = (i: number) => window.setTimeout(() => list.current?.querySelectorAll<HTMLButtonElement>('.pick-get')[i]?.focus())
  const onArrows = (e: ReactKeyboardEvent) => {
    const step = e.key === 'ArrowDown' ? 1 : e.key === 'ArrowUp' ? -1 : 0
    if (!step || !(e.target as Element).matches('.pick-get')) return
    e.preventDefault()
    const buttons = [...list.current!.querySelectorAll<HTMLButtonElement>('.pick-get')]
    buttons[buttons.indexOf(e.target as HTMLButtonElement) + step]?.focus()
  }
  const hidden = answer.hidden_formats
  const cut = answer.total - answer.results.length
  return (
    <section className="group-section" aria-label="Search results">
      <div className="group-head"><h2>Results for “<bdi>{query}</bdi>”</h2>
        <span className="visually-hidden" role="status">{plural(answer.results.length, 'result')}</span>
        <button className="btn-link pick-close" onClick={onClose}>Close</button></div>
      <ul className="group picks" ref={list} onKeyDown={onArrows}>
        {rows.map((r, i) => <Result key={r.ref} r={r} open={open === r.ref} onOpen={() => setOpen(r.ref)}
          onCancel={() => { setOpen(null); focusGet(i) }} onAgain={onAgain} onTaken={onTaken} />)}
        {rows.length < answer.results.length && <li><button className="btn-link up-more"
          onClick={() => { setAll(true); focusGet(FIRST) }}>Show {answer.results.length - rows.length} more</button></li>}
      </ul>
      {hidden > 0 && <p className="pick-hidden">{plural(hidden, 'file')} in MP3 or other formats hidden</p>}
      {all && cut > 0 && <p className="pick-hidden">{plural(cut, 'more file')} found. Add a word to narrow the list.</p>}
    </section>
  )
}

const waitText = (r: SearchResult) => r.free_slot ? 'Free now' : r.queue_length > 0 ? `${r.queue_length} in queue` : 'Busy'

function Result({ r, open, onOpen, onCancel, onAgain, onTaken }: {
  r: SearchResult; open: boolean; onOpen: () => void; onCancel: () => void; onAgain: () => void
  onTaken: (alreadyThere: boolean, late?: boolean) => void
}) {
  const row = useRef<HTMLLIElement>(null)
  useEffect(() => { if (open) row.current?.scrollIntoView?.({ block: 'nearest' }) }, [open])
  const name = r.filename.replace(/\.[a-z0-9]{2,4}$/i, '')
  return (
    <li ref={row} className={`row pick${open ? ' open' : ''}`}>
      <div className="pick-main">
        <div className="pick-text">
          <div className="pick-name"><bdi>{name}</bdi></div>
          <div className="pick-sub">{r.folder && <bdi className="pick-folder">{r.folder}</bdi>}
            {r.in_library && <span className="check"><Icon name="check" size={11} stroke={2.4} />Already in your library</span>}</div>
        </div>
        <div className="pick-facts"><span className="len">{r.length_s == null ? '–' : mmss(Math.round(r.length_s))}</span>
          <span className="fmt">{r.extension.toUpperCase()}</span>
          <span className="wait">{r.free_slot && <i className="status-dot" aria-hidden="true" />}{waitText(r)}</span></div>
        <button className="btn-secondary pick-get" aria-expanded={open} aria-label={`Get this: ${name}`}
          onClick={open ? onCancel : onOpen}>Get this</button>
      </div>
      {open && <NameForm r={r} onCancel={onCancel} onAgain={onAgain} onTaken={onTaken} />}
    </li>
  )
}

/** The name the file will carry, read from its file name and there to be corrected before it is fetched. */
function NameForm({ r, onCancel, onAgain, onTaken }: {
  r: SearchResult; onCancel: () => void; onAgain: () => void; onTaken: (alreadyThere: boolean, late?: boolean) => void
}) {
  const [artist, setArtist] = useState(r.guess.artist ?? '')
  const [title, setTitle] = useState(r.guess.title)
  const [version, setVersion] = useState(r.guess.version ?? '')
  const [error, setError] = useState<{ text: string; expired?: boolean } | null>(null)
  const [busy, setBusy] = useState(false)
  const sent = useRef(false)       // a second press before the first answer adds nothing twice
  const here = useRef(true)
  useEffect(() => { here.current = true; return () => { here.current = false } }, [])
  const first = useRef<HTMLInputElement>(null)
  useEffect(() => { first.current?.focus({ preventScroll: true }) }, [])
  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (sent.current) return
    if (!artist.trim() || !title.trim()) { setError({ text: 'Type the artist and the title.' }); return }
    sent.current = true; setBusy(true); setError(null)
    try {
      const answer = await api.pickResult({ ref: r.ref, artist: artist.trim(), title: title.trim(), version: version.trim() })
      onTaken(answer.status === 'already_added', !here.current)
    } catch (err) {
      sent.current = false; setBusy(false)
      setError(err instanceof ApiError ? { text: err.message, expired: err.status === 410 }
        : { text: "Couldn't reach Flackey. Try again." })
    }
  }
  const field = (label: string, value: string, set: (s: string) => void, ref?: Ref<HTMLInputElement>) =>
    <label className="pick-field"><span>{label}</span>
      <input ref={ref} className="input" dir="auto" autoComplete="off" spellCheck={false} value={value}
        onChange={e => { set(e.target.value); setError(null) }} /></label>
  return (
    <form className="pick-form" aria-label="Name this track" noValidate onSubmit={submit} onKeyDown={e => {
      if (e.key === 'Escape' && !e.nativeEvent.isComposing) { e.preventDefault(); onCancel() }
    }}>
      <div className="pick-fields">{field('Artist', artist, setArtist, first)}{field('Title', title, setTitle)}
        {field('Version', version, setVersion)}</div>
      <div className="pick-act">
        {error ? <span className="pick-note error" role="alert">{error.text}</span>
          : <span className="pick-note">Flackey may not be able to check that this is the right recording.</span>}
        <button type="button" className="btn-link" onClick={onCancel}>Cancel</button>
        {error?.expired ? <button type="button" className="btn-primary" onClick={onAgain}>Search again</button>
          : <button className="btn-primary" type="submit" disabled={busy}>{busy ? 'Adding…' : 'Download'}</button>}
      </div>
    </form>
  )
}
