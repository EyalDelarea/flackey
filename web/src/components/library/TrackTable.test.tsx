import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import TrackTable from './TrackTable'
import type { Track } from '../../api'

const t: Track = { id: 1, path: '/lib/Astral Projection/x.mp3', fmt: 'mp3', bitrate_kbps: 320, cutoff_hz: 19800, file_size: 1, artist: 'Astral Projection', title: 'Into the Void',
  mix_name: 'Original Mix', duration_s: 442, isrc: null, catalog_track_id: 7, request_id: null, added_at: '', verified_at: '2026-01-01T00:00:00Z', spectrogram_path: null, source: 'soulseek', source_fmt: 'flac', bit_depth: null, sample_rate: null,
  catalog: { id: 7, artist: 'Astral Projection', title: 'Into the Void', mix_name: 'Original Mix', label: 'TIP Records', genre: 'Psy-Trance', isrc: null, sub_genre: null, catalog_number: null, release_name: null, release_date: '2002-05-01', bpm: null, key: null, duration_ms: null, artwork_url: null } }

it('renders a track row from catalog data', () => {
  const onReveal = vi.fn()
  const { container } = render(<TrackTable tracks={[t]} onReveal={onReveal} />)
  expect(screen.getByText('Astral Projection – Into the Void')).toBeInTheDocument()
  expect(screen.getByText('Original Mix')).toBeInTheDocument()
  expect(screen.getByText('Psy-Trance')).toBeInTheDocument()
  expect(screen.getByText('TIP Records')).toBeInTheDocument()
  expect(screen.getByText('2002')).toBeInTheDocument()
  expect(screen.getByText('320')).toBeInTheDocument()
  expect(container.querySelector('.kbps svg')).not.toBeNull()
  fireEvent.click(screen.getByText('Show in Finder'))
  expect(onReveal).toHaveBeenCalledWith('/lib/Astral Projection/x.mp3')
})

it('shows the year the file is tagged with: the first release, where one is known', () => {
  // Beatport sold a 2005 compilation; the recording came out in 2001, and that is what the tags say.
  const reissue = { ...t, catalog: { ...t.catalog!, release_date: '2005-03-14', original_date: '2001-03-12' } }
  render(<TrackTable tracks={[reissue]} onReveal={() => {}} />)
  expect(screen.getByText('2001')).toBeInTheDocument()
  expect(screen.queryByText('2005')).not.toBeInTheDocument()
})

it('shows the date its own file was tagged with over the shared record (issue #181)', () => {
  // A remaster on a record another request dated by the original album: the file says 2021, so does the row.
  const remaster = { ...t, tag_date: '2021-02-22', catalog: { ...t.catalog!, release_date: '2021-02-22', original_date: '2001-03-07' } }
  render(<TrackTable tracks={[remaster]} onReveal={() => {}} />)
  expect(screen.getByText('2021')).toBeInTheDocument()
  expect(screen.queryByText('2001')).not.toBeInTheDocument()
})

const lossy: Track = { ...t, source: 'deezer_bot', source_fmt: null }

it('names the format each file is filed as', () => {
  // The library mixes formats -- a WAV filed from Soulseek beside an MP3 that came from the bot -- and
  // Kbps alone does not separate them: 1411 is WAV and AIFF alike.
  render(<TrackTable tracks={[t, { ...t, id: 2, fmt: 'aiff', title: 'Second' }]} onReveal={() => {}} />)
  expect(screen.getByText('Format')).toBeInTheDocument()
  expect(screen.getByText('MP3')).toBeInTheDocument()
  expect(screen.getByText('AIFF')).toBeInTheDocument()
})

describe('the badge of a file the person picked by hand', () => {
  const failed = { kind: 'quality_check', value: { status: 'failed', kept_by: 'owner' } }
  const unclear = { kind: 'verification', value: { tier: 'unverified' } }
  const picked = (recording: string, kept = true) => ({ kind: 'picked', value: { recording, ...(kept && { kept_by: 'owner' }) } })
  it.each([
    [[picked('mismatch')], 'Kept by you. Looked like a different recording'],
    [[picked('mismatch'), failed], 'Kept by you. Looked like a different recording, quality in doubt'],
    [[picked('mismatch'), unclear], 'Kept by you. Looked like a different recording, quality in doubt'],
    [[picked('matched'), failed], 'Kept by you. Quality in doubt'],
    [[picked('not_checked')], 'Kept by you. Recording not checked'],
    [[picked('not_checked'), failed], 'Kept by you. Recording not checked, quality in doubt'],
    [[picked('not_checked', false)], 'Chosen by you. Recording not checked'],
    [[picked('not_checked', false), unclear], 'Chosen by you. Recording not checked, quality in doubt'],
    [[picked('matched', false), unclear], 'Unverified'],
    [[failed], 'Kept anyway'],                                    // from a link: as before
    [[picked('matched', false)], null],
  ])('%j says %s', (evidence, text) => {
    const { container } = render(<TrackTable tracks={[{ ...t, evidence }]} onReveal={() => {}} />)
    expect(container.querySelector('.trust-badge')?.textContent ?? null).toBe(text)
    expect(container.querySelector('.kbps svg') === null).toBe(text !== null)       // no green check beside a doubt
  })
})

describe('a button the pointer clicked', () => {
  // The buttons sit in a cell held at opacity 0 and revealed by :hover, :focus-within or selection, so a
  // button that keeps focus holds its row revealed after the pointer has moved on -- which is what left
  // four rows showing "Show in Finder" at once.
  it('is let go of, so the row stops being revealed', () => {
    render(<TrackTable tracks={[t]} onReveal={() => {}} />)
    const btn = screen.getByText('Show in Finder')
    btn.focus()
    fireEvent.click(btn, { detail: 1 })
    expect(document.activeElement).toBe(document.body)
  })

  it('keeps its focus when the click came from the keyboard', () => {
    // Enter on a focused button reports detail 0. Blurring that would drop a keyboard caller out of the
    // table entirely, and :focus-within is the only thing showing them the buttons in the first place.
    render(<TrackTable tracks={[t]} onReveal={() => {}} />)
    const btn = screen.getByText('Show in Finder')
    btn.focus()
    fireEvent.click(btn, { detail: 0 })
    expect(document.activeElement).toBe(btn)
  })
})

it('falls back to the track tags when there is no catalog record', () => {
  render(<TrackTable tracks={[{ ...t, catalog: null }]} onReveal={() => {}} />)
  expect(screen.getAllByLabelText('Unknown').map(e => e.textContent)).toEqual(['—', '—'])
})

it('shows a bare kbps number with no checkmark when the track is not verified', () => {
  const { container } = render(<TrackTable tracks={[{ ...t, verified_at: null }]} onReveal={() => {}} />)
  expect(screen.getByText('320')).toBeInTheDocument()
  expect(container.querySelector('.kbps svg')).toBeNull()
})

it('selects a row on click and reveals it on double-click', () => {
  const onReveal = vi.fn()
  render(<TrackTable tracks={[t, { ...t, id: 2, title: 'Second' }]} onReveal={onReveal} />)
  const row = screen.getByText('Astral Projection – Into the Void').closest('.trow')!
  fireEvent.click(row)
  expect(row).toHaveClass('selected')
  fireEvent.click(screen.getByText('Astral Projection – Second').closest('.trow')!)
  expect(row).not.toHaveClass('selected')
  fireEvent.doubleClick(row)
  expect(onReveal).toHaveBeenCalledWith('/lib/Astral Projection/x.mp3')
})

describe('a track still on the lossy copy', () => {
  it('is marked and offers to search again, where a lossless track offers neither', () => {
    const { container, rerender } = render(<TrackTable tracks={[lossy]} onReveal={() => {}} onUpgrade={async () => {}} />)
    expect(container.querySelector('.kbps.lossy')).not.toBeNull()
    expect(container.querySelector('.kbps svg')).toBeNull()      // no green check: it is not the wanted copy
    expect(screen.getByText('Find lossless')).toBeInTheDocument()

    rerender(<TrackTable tracks={[t]} onReveal={() => {}} onUpgrade={async () => {}} />)
    expect(container.querySelector('.kbps.lossy')).toBeNull()
    expect(container.querySelector('.kbps svg')).not.toBeNull()
    expect(screen.queryByText('Find lossless')).not.toBeInTheDocument()
  })

  it('calls onUpgrade with the track and does not select or reveal the row', () => {
    const onUpgrade = vi.fn().mockResolvedValue(undefined)
    const onReveal = vi.fn()
    render(<TrackTable tracks={[lossy]} onReveal={onReveal} onUpgrade={onUpgrade} />)
    fireEvent.click(screen.getByText('Find lossless'))
    expect(onUpgrade).toHaveBeenCalledWith(lossy)
    expect(onReveal).not.toHaveBeenCalled()
  })

  it('shows the search running and blocks a second click until it finishes', async () => {
    let release!: () => void
    const onUpgrade = vi.fn().mockReturnValue(new Promise<void>(r => { release = r }))
    render(<TrackTable tracks={[lossy, { ...lossy, id: 2, title: 'Second' }]} onReveal={() => {}} onUpgrade={onUpgrade} />)
    fireEvent.click(screen.getAllByText('Find lossless')[0])
    expect(await screen.findByText('Searching…')).toBeInTheDocument()
    expect(screen.getAllByText('Searching…')[0].closest('.trow')).toHaveClass('selected')
    // one search at a time: the worker serializes lossless downloads, so a second is queued behind it anyway
    fireEvent.click(screen.getByText('Find lossless'))
    expect(onUpgrade).toHaveBeenCalledTimes(1)
    release()
    await waitFor(() => expect(screen.queryByText('Searching…')).not.toBeInTheDocument())
  })

  it('offers no button at all when the page passes no handler', () => {
    render(<TrackTable tracks={[lossy]} onReveal={() => {}} />)
    expect(screen.queryByText('Find lossless')).not.toBeInTheDocument()
  })
})

it('hangs the release the track came off on its cover, where the row has no column for it', () => {
  const withRelease = { ...t, catalog: { ...t.catalog!, release_name: 'Trust in Trance 3', catalog_number: 'TIP-CD-08' } }
  render(<TrackTable tracks={[withRelease]} onReveal={() => {}} />)
  expect(document.querySelector('.artwork')).toHaveAttribute('title', 'Trust in Trance 3 · TIP-CD-08')
})

it('leaves the cover untitled when the catalogue knows no release', () => {
  render(<TrackTable tracks={[t]} onReveal={() => {}} />)
  expect(document.querySelector('.artwork')).not.toHaveAttribute('title')
})

it('explains a lossy bitrate on the app\'s own help tag, which the Mac window can show', () => {
  // WKWebView draws no `title` tooltip, so the note has to be one the app draws itself
  render(<TrackTable tracks={[{ ...t, source: 'deezer_bot', source_fmt: null }]} onReveal={() => {}} />)
  fireEvent.mouseEnter(screen.getByText('320').closest('.help-tag-target')!)
  expect(screen.getByRole('tooltip')).toHaveTextContent('Filed from Deezer — no lossless copy was found')
})
