import { useEffect, useRef, useState } from 'react'
import { ApiError, api } from '../../api'
import type { SearchAnswer } from '../../api'

/** What a typed name has opened in place of the list. `off`: Soulseek isn't set up. */
export type SearchPhase =
  | { kind: 'searching' }
  | { kind: 'results'; answer: SearchAnswer }
  | { kind: 'none'; hidden: number }
  | { kind: 'off' }
  | { kind: 'problem'; text: string }
/** `about`: the text in the box that was refused. */
export interface Note { text: string; tone: 'info' | 'error' | 'long'; about?: string }
export interface NameSearch {
  text: string; setText: (t: string) => void
  note: Note | null
  /** A link is being added. */
  adding: boolean
  open: { query: string; phase: SearchPhase } | null
  /** Enter or the button: a link is added, anything else is searched for. */
  submit: () => void
  search: (query: string) => void
  close: () => void
  /** The last text searched for: done with, unlike anything else that stands in the box. */
  searched: string
  /** A result was taken: the list is back, and the box loses the text that found it. `late`: its form was
   *  gone by then, so whatever is open now belongs to something else. */
  taken: (alreadyThere: boolean, late?: boolean) => void
}

const SCHEME = /[a-z][a-z0-9+.-]{1,30}:\/\/[^\s/]|spotify:(?:track|album|playlist|artist|user|episode|show):\w/i
const HOST = /^(?:www\.|(?:[\w-]+\.)*(?:youtube\.com|youtu\.be|spotify\.com|spotify\.link|soundcloud\.com|snd\.sc)(?:\/|$))/i
/** Certainly a link, so it goes straight to the queue. Anything less certain goes to the search, which looks
 *  for a link first with the queue's own rules and says so instead of searching: those rules live only there. */
export const surelyLink = (t: string) => SCHEME.test(t)
/** For the button's word only. */
export const readsAsLink = (t: string) => surelyLink(t) || HOST.test(t.trim())

// Not `crypto.randomUUID`: the window on an early macOS 12 does not have it
const newId = () => `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`
const UNREACHABLE = "Couldn't reach Flackey. Try again."
// Longer than this, a message gets its own line under the box
const LONG = 60
const problem = (err: unknown, about: string): Note => {
  const text = err instanceof ApiError ? err.message : 'Something went wrong. Try again.'
  return { text, tone: text.length > LONG ? 'long' : 'error', about }
}

/** The box on Download and what it opened. App holds this, so a look at another tab loses neither the text,
 *  nor a search still running, nor its results. `add` queues a link and answers with the line to show. */
export function useNameSearch(add: (url: string) => Promise<string>): NameSearch {
  const [text, setTextState] = useState('')
  const [note, setNote] = useState<Note | null>(null)
  const [adding, setAdding] = useState(false)
  const [open, setOpen] = useState<NameSearch['open']>(null)
  const [searched, setSearched] = useState('')
  // The one search whose answer counts. An answer to any other is late, and dropped.
  const current = useRef<{ id: string; abort: AbortController } | null>(null)
  const timer = useRef(0)
  const shown = useRef<Note | null>(null)
  useEffect(() => () => window.clearTimeout(timer.current), [])

  const say = (n: Note | null) => {
    window.clearTimeout(timer.current)
    shown.current = n
    setNote(n)
    if (n?.tone === 'info') timer.current = window.setTimeout(() => say(null), 6000)
  }
  const drop = () => {
    const was = current.current
    if (!was) return
    current.current = null
    was.abort.abort()
    api.cancelSearch(was.id).catch(() => undefined)      // the closed connection cancels it too
  }
  const close = () => { drop(); setOpen(null) }

  /** Good news that may come late: it never replaces a message about something newer. */
  const tell = (text: string) => { if (shown.current == null || shown.current.tone === 'info') say({ text, tone: 'info' }) }

  // `over`: what was open when the link was sent
  const addLink = async (url: string, over = open) => {
    if (adding) return
    setAdding(true); say(null)
    try {
      const summary = await add(url)
      setTextState(t => (t.trim() === url ? '' : t))
      // The list with the new row comes back only from a message: results, or a search begun since, stay
      setOpen(now => (now === over && now?.phase.kind !== 'results' && now?.phase.kind !== 'searching' ? null : now))
      tell(summary)
    } catch (err) { say(problem(err, url)) } finally { setAdding(false) }
  }

  const search = async (query: string) => {
    if (open?.phase.kind === 'searching' && open.query === query) return
    drop()
    const mine = { id: newId(), abort: new AbortController() }
    current.current = mine
    say(null); setSearched(query)
    const before = open?.phase.kind === 'searching' ? null : open
    setOpen({ query, phase: { kind: 'searching' } })
    const show = (phase: SearchPhase) => setOpen({ query, phase })
    try {
      const answer = await api.search(query, mine.id, mine.abort.signal)
      if (current.current !== mine) return
      current.current = null
      if (answer.status === 'link') { setOpen(before); void addLink(query, before) }
      else if (answer.status === 'cancelled') show({ kind: 'problem', text: 'This search was stopped by another one.' })
      else if (answer.status === 'no_results') show({ kind: 'none', hidden: answer.hidden_formats })
      else show({ kind: 'results', answer })
    } catch (err) {
      if (current.current !== mine) return
      current.current = null
      const status = err instanceof ApiError ? err.status : 0
      if (status === 409) show({ kind: 'off' })
      else if (status === 400) { setOpen(null); say(problem(err, query)) }       // too short or too long: about the text
      else show({ kind: 'problem', text: err instanceof ApiError ? err.message : UNREACHABLE })
    }
  }

  return {
    text, note, adding, open, close, searched,
    setText: t => { setTextState(t); say(null) },
    search: q => {
      setTextState(t => (!t.trim() || t.trim() === searched ? q : t))        // a link typed meanwhile stays
      void search(q)
    },
    submit: () => {
      const typed = text.trim()
      if (!typed) say({ text: 'Paste a link or type a track name first.', tone: 'error' })
      else if (adding) return
      else if (surelyLink(typed)) void addLink(typed)
      else void search(typed)
    },
    taken: (alreadyThere, late) => {
      if (!late) {
        close()
        setTextState(t => (t.trim() === open?.query ? '' : t))
      }
      tell(alreadyThere ? 'That file is already in your downloads.' : 'Added to your downloads.')
    },
  }
}
