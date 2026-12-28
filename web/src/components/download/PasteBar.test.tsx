import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import PasteBarView from './PasteBar'
import { useNameSearch } from './nameSearch'
import { ApiError } from '../../api'

const LABEL = 'Paste a link or type a track name'

/** The box as the page has it, its text and note held by the hook. */
function PasteBar({ onSubmit }: { onSubmit: (url: string) => Promise<string> }) {
  return <PasteBarView names={useNameSearch(onSubmit)} />
}

it('submits, clears, and shows the summary', async () => {
  const onSubmit = vi.fn(async () => 'Queued 3 of 5 from "Goa Set" (2 already in library)')
  render(<PasteBar onSubmit={onSubmit} />)
  const input = screen.getByLabelText(LABEL) as HTMLInputElement
  fireEvent.change(input, { target: { value: 'https://youtu.be/x' } })
  fireEvent.click(screen.getByText('Add'))
  await waitFor(() => expect(screen.getByText(/Queued 3 of 5/)).toBeInTheDocument())
  expect(onSubmit).toHaveBeenCalledWith('https://youtu.be/x'); expect(input.value).toBe('')
})

it('shows the plain-language error under the field', async () => {
  const onSubmit = vi.fn(async () => { throw new ApiError(400, 'Paste a YouTube, YouTube Music, or Spotify link.') })
  render(<PasteBar onSubmit={onSubmit} />)
  fireEvent.change(screen.getByLabelText(LABEL), { target: { value: 'https://example.com/x' } })
  fireEvent.submit(screen.getByRole('form'))
  await waitFor(() => expect(screen.getByText(/Paste a YouTube, YouTube Music, or Spotify link/)).toBeInTheDocument())
})

it('does not submit and shows a plain error when the field is empty', async () => {
  const onSubmit = vi.fn(async () => 'unused')
  render(<PasteBar onSubmit={onSubmit} />)
  fireEvent.submit(screen.getByRole('form'))
  await waitFor(() => expect(screen.getByText('Paste a link or type a track name first.')).toBeInTheDocument())
  expect(onSubmit).not.toHaveBeenCalled()
})

it('leaves the toolbar free of drag layers, and still submits normally', async () => {
  const onSubmit = vi.fn(async () => 'Queued 1 of 1')
  const { container } = render(<PasteBar onSubmit={onSubmit} />)
  expect(container.querySelector('.toolbar-drag')).toBeNull()
  expect(container.querySelector('.pywebview-drag-region')).toBeNull()

  fireEvent.change(screen.getByLabelText(LABEL), { target: { value: 'https://youtu.be/x' } })
  fireEvent.click(screen.getByText('Add'))
  await waitFor(() => expect(onSubmit).toHaveBeenCalledWith('https://youtu.be/x'))
})

it('takes ⌘V from anywhere on the page into the link field, but leaves other fields their own paste', () => {
  render(<><input aria-label="other" /><PasteBar onSubmit={vi.fn()} /></>)
  const field = screen.getByLabelText(LABEL)
  fireEvent.keyDown(window, { key: 'v', ctrlKey: true })   // the Mac default wants ⌘, not Ctrl
  expect(field).not.toHaveFocus()
  fireEvent.keyDown(window, { key: 'v', metaKey: true })
  expect(field).toHaveFocus()
  const other = screen.getByLabelText('other')
  other.focus()
  fireEvent.keyDown(other, { key: 'v', metaKey: true })
  expect(other).toHaveFocus()
})

it('does not pull focus out of an open dialog', () => {
  render(<><div role="dialog" aria-modal="true"><button>Send</button></div><PasteBar onSubmit={vi.fn()} /></>)
  const send = screen.getByRole('button', { name: 'Send' })
  send.focus()
  fireEvent.keyDown(window, { key: 'v', metaKey: true })
  expect(send).toHaveFocus()
})
