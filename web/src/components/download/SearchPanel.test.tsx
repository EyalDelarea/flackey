import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { ApiError, api } from '../../api'
import type { SearchAnswer, SearchResult } from '../../api'
import PasteBar from './PasteBar'
import SearchPanel from './SearchPanel'
import { surelyLink, useNameSearch } from './nameSearch'

const LABEL = 'Paste a link or type a track name'
const result = (n: number, over: Partial<SearchResult> = {}): SearchResult => ({
  ref: `r${n}`, filename: `Marble Owl - Slow Harbour ${n}.flac`, folder: 'Slow Harbour EP', length_s: 348, extension: 'flac',
  bit_depth: 16, sample_rate: 44100, size: 4e7, free_slot: true, queue_length: 0, sharers: 1, in_library: false,
  guess: { artist: 'Marble Owl', title: 'Slow Harbour', version: null }, ...over })
const answer = (results: SearchResult[], over: Partial<SearchAnswer> = {}): SearchAnswer =>
  ({ status: results.length ? 'ok' : 'no_results', results, total: results.length, hidden_formats: 0, hidden_unsuitable: 0, ...over })

function Page({ add, onTaken = () => undefined, onSettings }: { add?: (u: string) => Promise<string>; onTaken?: (t: boolean) => void; onSettings?: () => void }) {
  const names = useNameSearch(add ?? (async () => 'Queued 1 of 1'))
  return <><PasteBar names={names} />
    {names.open ? <SearchPanel names={names} onSettings={onSettings} onTaken={(t, late) => { names.taken(t, late); onTaken(t) }} /> : <p>the list</p>}</>
}
const box = () => screen.getByLabelText(LABEL) as HTMLInputElement
const type = (text: string) => fireEvent.change(box(), { target: { value: text } })
const enter = () => fireEvent.submit(screen.getByRole('form', { name: 'add or search' }))
const show = async (a: SearchAnswer, props = {}) => {
  vi.spyOn(api, 'search').mockResolvedValue(a)
  const page = render(<Page {...props} />)
  type('marble owl slow harbour'); enter()
  await waitFor(() => expect(screen.queryByText('Searching Soulseek…')).not.toBeInTheDocument())
  return page
}
const later = <T,>() => { let resolve!: (v: T) => void; const promise = new Promise<T>(r => { resolve = r }); return { promise, resolve } }

beforeEach(() => { vi.spyOn(api, 'cancelSearch').mockResolvedValue({ cancelled: true }) })
afterEach(() => vi.restoreAllMocks())

it('searches nothing until Enter, and then sends the typed text', async () => {
  const search = vi.spyOn(api, 'search').mockResolvedValue(answer([result(1)]))
  render(<Page />)
  type('marble owl')
  expect(screen.getByRole('button', { name: 'Search' })).toBeInTheDocument()
  expect(search).not.toHaveBeenCalled()
  enter()
  expect(screen.getByText('Searching Soulseek…')).toBeInTheDocument()
  expect(await screen.findByText('Marble Owl - Slow Harbour 1')).toBeInTheDocument()
  expect(search.mock.calls.map(c => c[0])).toEqual(['marble owl'])
  expect(box().value).toBe('marble owl')
})

it('adds a link without searching, and one the server recognises as well', async () => {
  const add = vi.fn(async () => 'Queued 1 of 1')
  const search = vi.spyOn(api, 'search').mockResolvedValue({ status: 'link' })
  render(<Page add={add} />)
  type('https://youtu.be/x'); fireEvent.click(screen.getByRole('button', { name: 'Add' }))
  expect(await screen.findByText('Queued 1 of 1')).toBeInTheDocument()
  expect(search).not.toHaveBeenCalled()
  type('youtube.com/watch?v=abc'); enter()
  await waitFor(() => expect(add).toHaveBeenLastCalledWith('youtube.com/watch?v=abc'))
  await waitFor(() => expect(box().value).toBe(''))
  expect(screen.getByText('the list')).toBeInTheDocument()
})

it('takes only what is certainly a link for one by itself', () => {
  for (const t of ['https://youtu.be/x', 'look: http://a.b/c', 'spotify:track:abc']) expect(surelyLink(t), t).toBe(true)
  for (const t of ['AC/DC', 'N.Y.C/Live', 'Mr. Brightside', 'Track: Two', 'will.i.am']) expect(surelyLink(t), t).toBe(false)
})

it('keeps a refused link in the box, selected, with the reason under it', async () => {
  const why = "SoundCloud links aren't supported. Type the artist and track name to search Soulseek."
  render(<Page add={async () => { throw new ApiError(400, why) }} />)
  const url = 'https://soundcloud.com/marble-owl/slow-harbour'
  type(url); enter()
  expect(await screen.findByText(why)).toHaveClass('under')
  await waitFor(() => expect(box()).toHaveFocus())
  expect([box().selectionStart, box().selectionEnd]).toEqual([0, url.length])
  type('marble')
  expect(screen.queryByText(why)).not.toBeInTheDocument()
})

it('cancels on Escape and drops the answer that arrives later', async () => {
  const slow = later<SearchAnswer>()
  const search = vi.spyOn(api, 'search').mockReturnValue(slow.promise)
  render(<Page />)
  type('marble owl'); enter()
  fireEvent.keyDown(window, { key: 'Escape' })
  expect(screen.getByText('the list')).toBeInTheDocument()
  expect(search.mock.calls[0][2].aborted).toBe(true)
  expect(api.cancelSearch).toHaveBeenCalledWith(search.mock.calls[0][1])
  await act(async () => slow.resolve(answer([result(1)])))
  expect(screen.getByText('the list')).toBeInTheDocument()
  expect(box().value).toBe('marble owl')
})

it('shows the newest search only, whichever answers first', async () => {
  const slow = later<SearchAnswer>()
  vi.spyOn(api, 'search').mockReturnValueOnce(slow.promise).mockResolvedValueOnce(answer([result(2)]))
  render(<Page />)
  type('first'); enter()
  type('second'); enter()
  expect(await screen.findByText('Marble Owl - Slow Harbour 2')).toBeInTheDocument()
  await act(async () => slow.resolve(answer([result(1)])))
  expect(screen.queryByText('Marble Owl - Slow Harbour 1')).not.toBeInTheDocument()
})

it.each([
  [409, 'Searching by name needs Soulseek', 'Open Settings'],
  [503, "Soulseek isn't connected right now.", 'Try again'],
  [429, 'Soulseek is busy with another search.', 'Try again'],
])('says what is wrong on %i and what to do', async (status, text, button) => {
  vi.spyOn(api, 'search').mockRejectedValue(new ApiError(status, text))
  const onSettings = vi.fn()
  render(<Page onSettings={onSettings} />)
  type('marble owl'); enter()
  expect(await screen.findByText(text)).toBeInTheDocument()
  expect(screen.getByRole('button', { name: button })).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Close' }))
  expect(screen.getByText('the list')).toBeInTheDocument()
})

it('puts a too short text by the box and opens nothing', async () => {
  vi.spyOn(api, 'search').mockRejectedValue(new ApiError(400, 'Type the artist and track name.'))
  render(<Page />)
  type('a'); enter()
  expect(await screen.findByText('Type the artist and track name.')).toBeInTheDocument()
  expect(screen.getByText('the list')).toBeInTheDocument()
})

it('says when nothing was found, and when only other formats were', async () => {
  await show(answer([]))
  expect(screen.getByRole('heading', { name: /Nothing found for “marble owl slow harbour”/ })).toBeInTheDocument()
  vi.spyOn(api, 'search').mockResolvedValue(answer([], { hidden_formats: 1 }))
  type('other'); enter()
  expect(await screen.findByText(/Only 1 file in MP3 or other formats turned up/)).toBeInTheDocument()
})

it('shows eight rows, then the rest, and moves between them with the arrows', async () => {
  await show(answer(Array.from({ length: 11 }, (_, i) => result(i)), { hidden_formats: 12 }))
  const gets = () => screen.getAllByRole('button', { name: /^Get this/ })
  expect(gets()).toHaveLength(8)
  expect(screen.getByText('12 files in MP3 or other formats hidden')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Show 3 more' }))
  expect(gets()).toHaveLength(11)
  gets()[0].focus()
  fireEvent.keyDown(gets()[0], { key: 'ArrowDown' })
  expect(gets()[1]).toHaveFocus()
  fireEvent.keyDown(gets()[1], { key: 'ArrowUp' })
  expect(gets()[0]).toHaveFocus()
})

it("shows a stranger's names as text, each kept to itself", async () => {
  const { container } = await show(answer([result(1, { filename: '<img src=x>ינשוף.flac', folder: 'סטים <b>', free_slot: false, queue_length: 4, in_library: true })]))
  expect(container.querySelector('img, b')).toBeNull()
  expect(screen.getByText('<img src=x>ינשוף').tagName).toBe('BDI')
  expect(screen.getByText('סטים <b>').tagName).toBe('BDI')
  expect(screen.getByText('4 in queue')).toBeInTheDocument()
  expect(screen.getByText('Already in your library')).toBeInTheDocument()
})

const openForm = () => { fireEvent.click(screen.getByRole('button', { name: /^Get this/ })); return within(screen.getByRole('form', { name: 'Name this track' })) }

it('downloads under the corrected name, once, however often it is pressed', async () => {
  const pick = vi.spyOn(api, 'pickResult').mockResolvedValue({ status: 'added', request_id: 7 })
  const onTaken = vi.fn()
  await show(answer([result(1)]), { onTaken })
  const form = openForm()
  expect(form.getByLabelText('Artist')).toHaveFocus()
  fireEvent.change(form.getByLabelText('Version'), { target: { value: ' Dub ' } })
  fireEvent.click(form.getByRole('button', { name: 'Download' }))
  fireEvent.submit(screen.getByRole('form', { name: 'Name this track' }))
  await waitFor(() => expect(onTaken).toHaveBeenCalledWith(false))
  expect(pick.mock.calls).toEqual([[{ ref: 'r1', artist: 'Marble Owl', title: 'Slow Harbour', version: 'Dub' }]])
  expect(box().value).toBe('')
  expect(screen.getByText('the list')).toBeInTheDocument()
})

it('asks for a missing artist without sending anything', async () => {
  const pick = vi.spyOn(api, 'pickResult')
  await show(answer([result(1, { guess: { artist: null, title: 'Slow Harbour', version: null } })]))
  const form = openForm()
  fireEvent.click(form.getByRole('button', { name: 'Download' }))
  expect(form.getByRole('alert')).toHaveTextContent('Type the artist and the title.')
  expect(pick).not.toHaveBeenCalled()
})

it('offers to search again when the results are too old', async () => {
  vi.spyOn(api, 'pickResult').mockRejectedValue(new ApiError(410, 'These results are too old to use. Search again.'))
  await show(answer([result(1)]))
  const form = openForm()
  fireEvent.click(form.getByRole('button', { name: 'Download' }))
  fireEvent.click(await form.findByRole('button', { name: 'Search again' }))
  await waitFor(() => expect(api.search).toHaveBeenCalledTimes(2))
})

it('closes only the form on Escape, and the results on the next one', async () => {
  await show(answer([result(1)]))
  const form = openForm()
  fireEvent.keyDown(form.getByLabelText('Artist'), { key: 'Escape' })
  expect(screen.queryByRole('form', { name: 'Name this track' })).not.toBeInTheDocument()
  expect(screen.getByRole('region', { name: 'Search results' })).toBeInTheDocument()
  fireEvent.keyDown(window, { key: 'Escape' })
  expect(screen.getByText('the list')).toBeInTheDocument()
})

describe('an answer that arrives late touches only what belongs to it', () => {
  it('leaves a link typed while the file was being added', async () => {
    const slow = later<{ status: 'added'; request_id: number }>()
    vi.spyOn(api, 'pickResult').mockReturnValue(slow.promise)
    await show(answer([result(1)]))
    fireEvent.click(openForm().getByRole('button', { name: 'Download' }))
    type('https://youtu.be/x')
    await act(async () => slow.resolve({ status: 'added', request_id: 7 }))
    expect(screen.getByText('the list')).toBeInTheDocument()
    expect(box().value).toBe('https://youtu.be/x')
  })

  it('a link that was added closes no results and wipes no name', async () => {
    const slow = later<string>()
    await show(answer([result(1)]), { add: () => slow.promise })
    type('https://youtu.be/x'); enter()
    const form = openForm()
    fireEvent.change(form.getByLabelText('Title'), { target: { value: 'My title' } })
    await act(async () => slow.resolve('Queued 1 of 1'))
    expect(screen.getByText('Queued 1 of 1')).toBeInTheDocument()
    expect(form.getByLabelText('Title')).toHaveValue('My title')
    expect(box().value).toBe('')
  })

  it('a link that was added leaves a search that is running', async () => {
    const link = later<string>(), search = later<SearchAnswer>()
    vi.spyOn(api, 'search').mockReturnValue(search.promise)
    let again!: (q: string) => void
    function WithSearch() {
      const names = useNameSearch(() => link.promise)
      again = names.search
      return <><PasteBar names={names} />{names.open && <SearchPanel names={names} onTaken={names.taken} />}</>
    }
    render(<WithSearch />)
    type('https://youtu.be/x'); enter()
    act(() => again('marble owl'))                     // "Search again" on a row
    expect(box().value).toBe('https://youtu.be/x')
    await act(async () => link.resolve('Queued 1 of 1'))
    await act(async () => search.resolve(answer([result(1)])))
    expect(screen.getByText('Marble Owl - Slow Harbour 1')).toBeInTheDocument()
  })

  it('a link that was added still replaces a message with nothing to lose', async () => {
    await show(answer([]))
    type('https://youtu.be/x'); enter()
    expect(await screen.findByText('the list')).toBeInTheDocument()
  })

  it('a file that was added leaves a newer search and its text', async () => {
    const pick = later<{ status: 'added'; request_id: number }>(), second = later<SearchAnswer>()
    vi.spyOn(api, 'pickResult').mockReturnValue(pick.promise)
    await show(answer([result(1)]))
    fireEvent.click(openForm().getByRole('button', { name: 'Download' }))
    vi.spyOn(api, 'search').mockReturnValue(second.promise)
    type('second'); enter()
    await act(async () => pick.resolve({ status: 'added', request_id: 7 }))
    expect(box().value).toBe('second')
    expect(screen.getByText('Added to your downloads.')).toBeInTheDocument()
    expect(api.cancelSearch).not.toHaveBeenCalled()
    await act(async () => second.resolve(answer([result(2)])))
    expect(screen.getByText('Marble Owl - Slow Harbour 2')).toBeInTheDocument()
  })

  it('a file that was added leaves the name being typed for another one', async () => {
    const pick = later<{ status: 'added'; request_id: number }>()
    vi.spyOn(api, 'pickResult').mockReturnValue(pick.promise)
    await show(answer([result(1), result(2)]))
    fireEvent.click(screen.getAllByRole('button', { name: /^Get this/ })[0])
    fireEvent.click(screen.getByRole('button', { name: 'Download' }))
    fireEvent.click(screen.getAllByRole('button', { name: /^Get this/ })[1])
    fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'My title' } })
    await act(async () => pick.resolve({ status: 'added', request_id: 7 }))
    expect(screen.getByLabelText('Title')).toHaveValue('My title')
  })

  it('a refused link takes neither the focus nor the newer text', async () => {
    let refuse!: (e: Error) => void
    render(<Page add={() => new Promise((_, no) => { refuse = no })} />)
    type('https://soundcloud.com/a/b'); enter()
    box().focus(); type('marble owl'); box().setSelectionRange(10, 10)
    await act(async () => refuse(new ApiError(400, 'No.')))
    expect(screen.getByText('No.')).toBeInTheDocument()
    expect(box().selectionStart).toBe(10)
  })
})

it('"Try again" keeps what was typed in the box meanwhile', async () => {
  vi.spyOn(api, 'search').mockRejectedValue(new ApiError(503, 'Not connected.'))
  render(<Page />)
  type('marble owl'); enter()
  await screen.findByText('Not connected.')
  type('https://youtu.be/x')
  fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
  expect(await screen.findByText('Not connected.')).toBeInTheDocument()
  expect(box().value).toBe('https://youtu.be/x')
})

describe('the focus after a button that goes away', () => {
  const press = (name: string) => { const b = screen.getByRole('button', { name }); b.focus(); fireEvent.click(b) }
  it('is in the box after Cancel, Close and Try again', async () => {
    vi.spyOn(api, 'search').mockReturnValue(new Promise(() => undefined))
    render(<Page />)
    type('marble owl'); enter()
    press('Cancel')
    expect(box()).toHaveFocus()
    vi.spyOn(api, 'search').mockRejectedValue(new ApiError(503, 'Not connected.'))
    box().blur(); enter()
    await screen.findByText('Not connected.')
    press('Try again')
    await waitFor(() => expect(box()).toHaveFocus())
    press('Close')
    expect(box()).toHaveFocus()
  })
  it('is in the box after closing the results', async () => {
    await show(answer([result(1)]))
    press('Close')
    expect(box()).toHaveFocus()
  })
})

it('a link pasted over the last search replaces it, and other text is left alone', async () => {
  await show(answer([result(1)]))
  const paste = (text: string) => fireEvent.paste(box(), { clipboardData: { getData: () => text } })
  const selected = () => [box().selectionStart, box().selectionEnd]
  box().setSelectionRange(6, 6)
  paste('extended'); expect(selected()).toEqual([6, 6])
  paste('https://youtu.be/x'); expect(selected()).toEqual([0, 'marble owl slow harbour'.length])
  type('marble owl two'); box().setSelectionRange(6, 6)
  paste('https://youtu.be/x'); expect(selected()).toEqual([6, 6])       // not searched for: still being written
})
