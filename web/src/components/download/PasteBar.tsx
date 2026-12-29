import { useEffect, useRef } from 'react'
import { usePlatform } from '../../platform'
import Toolbar from '../Toolbar'
import { readsAsLink, surelyLink } from './nameSearch'
import type { NameSearch } from './nameSearch'

/** Typing into a field, so a paste there is that field's own -- or inside an open dialog, which the link
 *  field sits behind and must not pull focus out of. */
const editing = (el: Element | null) =>
  el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement || (el instanceof HTMLElement && el.isContentEditable)
  || el?.closest('[aria-modal="true"]') != null

/** One box for both: a link is added, and anything else is a name to search Soulseek for. */
export default function PasteBar({ names }: { names: NameSearch }) {
  const { text, note, adding, open } = names
  const field = useRef<HTMLInputElement>(null)
  const platform = usePlatform()
  // ⌘V (Ctrl+V off the Mac) anywhere on the page pastes into the link field, as the empty page promises:
  // moving focus on the keydown makes the paste that follows it land in the field.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const mod = platform === 'mac' ? e.metaKey : e.ctrlKey
      if (!mod || e.altKey || e.shiftKey || e.key.toLowerCase() !== 'v' || editing(document.activeElement)) return
      field.current?.focus()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [platform])
  const typed = text.trim()
  // A refused link stays in the box, selected: typing the name replaces it. Not when the answer came after
  // the person moved on, to other text or to another field.
  const refused = note?.about != null && note.about === typed
  useEffect(() => {
    if (!refused || (document.activeElement !== field.current && editing(document.activeElement))) return
    field.current?.focus(); field.current?.select()
  }, [refused])
  const running = open?.phase.kind === 'searching' && open.query === typed
  return (
    <Toolbar>
      <form className="pastebar" onSubmit={e => { e.preventDefault(); names.submit() }} aria-label="add or search" role="form">
        <label className="paste-label" htmlFor="download-link">Paste a link or type a track name</label>
        <div className="paste-controls">
          <input id="download-link" ref={field} className="input" placeholder="YouTube or Spotify link, or artist and title"
            dir="auto" autoComplete="off" autoCorrect="off" spellCheck={false} value={text} onChange={e => names.setText(e.target.value)}
            // A link pasted over the last search replaces it; into text still being written it goes at the caret
            onPaste={e => { if (typed && typed === names.searched && surelyLink(e.clipboardData.getData('text'))) e.currentTarget.select() }} />
          <button className="btn-primary" type="submit" disabled={adding || running}>
            {adding ? 'Adding…' : typed && !readsAsLink(typed) ? 'Search' : 'Add'}</button>
        </div>
      </form>
      {note && <div className={`note${note.tone === 'long' ? ' under' : note.tone === 'error' ? ' error' : ''}`} role="status"
        aria-live={note.tone === 'info' ? 'polite' : 'assertive'}>{note.text}</div>}
    </Toolbar>
  )
}
