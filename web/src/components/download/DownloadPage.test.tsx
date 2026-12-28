import { act, render, screen, within, fireEvent, waitFor } from '@testing-library/react'
import DownloadPage from './DownloadPage'
import { useWatchedPlaylists } from './watchedPlaylists'
import { ApiError, api } from '../../api'
import type { Bundle, Candidate, Health, Request } from '../../api'
import type { Live } from '../../live'

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>()
  return { ...actual, api: { ...actual.api, submit: vi.fn(), retry: vi.fn(), tryNow: vi.fn(), removeRequest: vi.fn(), removeRequests: vi.fn(), clearFailed: vi.fn(), exportMissing: vi.fn(), retryFailed: vi.fn(), accept: vi.fn() } }
})

function makeLive(bundles: Bundle[], overrides: Partial<Live> = {}): Live {
  const health: Health = { ok: true, version: '0', telegram_authorized: true, worker_running: true, setup_done: true }
  return {
    health, bundles: new Map(bundles.map(b => [b.request.id, b])), playlists: [], stats: null, settings: null,
    fetchProgress: [], libraryVersion: 0, loadError: null, loading: false, connected: true, lastSeen: null,
    upgradeActivity: null, setUpgradeActivity: () => undefined, update: null, updateDownload: null,
    refresh: async () => undefined, refreshLibrary: async () => undefined, retry: async () => undefined,
    setHealth: () => undefined, setSettings: () => undefined, dropBundle: () => undefined,
    ...overrides,
  }
}

const baseRequest: Request = {
  id: 7, created_at: '', updated_at: '', raw_text: 'x', kind: 'track', state: 'error',
  playlist_id: null, playlist_position: null, source_url: null, query_artist: 'Artist', query_title: 'Title',
  query_version: null, query_duration_s: null, chosen_candidate_id: null, catalog_track_id: null, fetch_source: null,
  confidence: null, flag_reason: null, error_message: 'network blip', attempts: 1, retry_after: null, track_id: null,
  failed_stage: null,
}
const bundle: Bundle = { request: baseRequest, candidates: [], catalog: null, track: null, rejection: null }
const mk = (id: number, state: Request['state']): Bundle => ({
  request: { ...baseRequest, id, state, query_title: `Track ${id}`, error_message: state === 'error' ? 'network blip' : null },
  candidates: [], catalog: null, track: null, rejection: null,
})

it('shows a red banner with a dismiss action when a row action fails', async () => {
  vi.mocked(api.retry).mockRejectedValueOnce(new ApiError(409, 'That track is already being fetched.'))
  render(<DownloadPage live={makeLive([bundle])} />)
  fireEvent.click(screen.getByRole('tab', { name: 'History' }))
  fireEvent.click(screen.getByText('Try again'))
  await waitFor(() => expect(screen.getByText('That track is already being fetched.')).toBeInTheDocument())
  fireEvent.click(screen.getByText('Dismiss'))
  expect(screen.queryByText('That track is already being fetched.')).not.toBeInTheDocument()
})

it('hands a failed row to the report dialog by its request, and offers no report with nowhere to send it', () => {
  const onReport = vi.fn()
  const { unmount } = render(<DownloadPage live={makeLive([bundle, mk(8, 'cancelled')])} onReport={onReport} />)
  fireEvent.click(screen.getByRole('tab', { name: /^Failed/ }))
  // One link: the stopped track has nothing in it for the developer.
  const links = screen.getAllByRole('button', { name: 'Report this failure' })
  expect(links).toHaveLength(1)
  fireEvent.click(links[0])
  expect(onReport).toHaveBeenCalledWith(7)
  unmount()
  render(<DownloadPage live={makeLive([bundle])} />)
  fireEvent.click(screen.getByRole('tab', { name: /^Failed/ }))
  expect(screen.queryByRole('button', { name: 'Report this failure' })).not.toBeInTheDocument()
})

it('refreshes queue and playlists after a paste submission returns', async () => {
  vi.mocked(api.submit).mockResolvedValueOnce({
    summary: 'Queued 3 of 3 from "Spotify Set" (0 already in library)',
    request_ids: [1, 2, 3],
    playlist_id: 9,
    name: 'Spotify Set',
    total: 3,
    already_in_library: 0,
    already_queued: 0,
  })
  const refresh = vi.fn(async () => undefined)
  render(<DownloadPage live={makeLive([], { refresh })} />)
  fireEvent.change(screen.getByLabelText('Paste a link or type a track name'), {
    target: { value: 'https://open.spotify.com/playlist/pl1' },
  })
  fireEvent.click(screen.getByRole('button', { name: 'Add' }))
  await waitFor(() => expect(api.submit).toHaveBeenCalledWith('https://open.spotify.com/playlist/pl1'))
  await waitFor(() => expect(refresh).toHaveBeenCalled())
  expect(await screen.findByText('Queued 3 of 3 from "Spotify Set" (0 already in library)')).toBeInTheDocument()
})

describe('filter bar, remove and clear failed', () => {
  const mixed = [mk(1, 'queued'), mk(2, 'awaiting_review'), mk(3, 'done'), mk(4, 'error')]

  it('clicking Failed leaves only failed rows and hides the rest', async () => {
    render(<DownloadPage live={makeLive(mixed)} />)
    expect(screen.getByText('Artist – Track 1')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: 'History' }))
    fireEvent.click(screen.getByRole('tab', { name: /^Failed/ }))
    await waitFor(() => expect(screen.queryByText('Artist – Track 1')).not.toBeInTheDocument())
    expect(screen.getByText('Artist – Track 4')).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: /^Failed/ })).toHaveAttribute('aria-selected', 'true')
  })

  it('refreshes Downloads after retrying a failed request', async () => {
    vi.mocked(api.retry).mockResolvedValueOnce({ ...baseRequest, state: 'queued' } as any)
    const refresh = vi.fn(async () => undefined)
    render(<DownloadPage live={makeLive([mk(4, 'error')], { refresh })} />)
    fireEvent.click(screen.getByRole('tab', { name: 'History' }))
    fireEvent.click(screen.getByText('Try again'))
    await waitFor(() => expect(refresh).toHaveBeenCalled())
  })

  it('Remove on a failed row calls api.removeRequest, then drops it from live.bundles once the call succeeds', async () => {
    vi.mocked(api.removeRequest).mockResolvedValueOnce({ ok: true })
    const dropBundle = vi.fn()
    render(<DownloadPage live={makeLive([mk(4, 'error')], { dropBundle })} />)
    fireEvent.click(screen.getByRole('tab', { name: 'History' }))
    fireEvent.click(screen.getByText('Remove'))
    expect(api.removeRequest).toHaveBeenCalledWith(4)
    await waitFor(() => expect(dropBundle).toHaveBeenCalledWith(4))
  })

  it('Remove leaves the row in place when the delete call fails', async () => {
    vi.mocked(api.removeRequest).mockRejectedValueOnce(new ApiError(409, 'That track is still being worked on. Skip it first.'))
    const dropBundle = vi.fn()
    render(<DownloadPage live={makeLive([mk(4, 'error')], { dropBundle })} />)
    fireEvent.click(screen.getByRole('tab', { name: 'History' }))
    fireEvent.click(screen.getByText('Remove'))
    await waitFor(() => expect(screen.getByText('That track is still being worked on. Skip it first.')).toBeInTheDocument())
    expect(dropBundle).not.toHaveBeenCalled()
  })

  it('Remove on a live row stops and removes it through the batch route', async () => {
    vi.mocked(api.removeRequests).mockResolvedValueOnce({ removed: [1], skipped: [] })
    const dropBundle = vi.fn()
    render(<DownloadPage live={makeLive([mk(1, 'queued')], { dropBundle })} />)
    fireEvent.click(screen.getByText('Remove'))
    expect(api.removeRequests).toHaveBeenCalledWith([1])
    expect(api.removeRequest).not.toHaveBeenCalled()
    await waitFor(() => expect(dropBundle).toHaveBeenCalledWith(1))
  })

  it('Remove these asks first, in the page, then removes exactly the rows it counted', async () => {
    vi.mocked(api.removeRequests).mockResolvedValueOnce({ removed: [1, 2], skipped: [] })
    const dropBundle = vi.fn()
    render(<DownloadPage live={makeLive([mk(1, 'queued'), mk(2, 'fetching'), mk(3, 'verifying')], { dropBundle })} />)
    fireEvent.click(screen.getByRole('button', { name: 'Remove these 2' }))
    expect(api.removeRequests).not.toHaveBeenCalled()
    const confirm = screen.getByRole('group', { name: 'Confirm removal' })
    expect(confirm).toHaveTextContent('Remove these 2 tracks from the list? They will be stopped first. Files already in your library stay where they are.')
    expect(screen.getByRole('button', { name: 'Remove these 2' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: 'Remove 2' }))
    expect(api.removeRequests).toHaveBeenCalledWith([2, 1])
    await waitFor(() => expect(dropBundle).toHaveBeenCalledWith(1))
    expect(dropBundle).toHaveBeenCalledWith(2)
    await waitFor(() => expect(screen.queryByRole('group', { name: 'Confirm removal' })).not.toBeInTheDocument())
  })

  it('Cancel, or changing the filter, closes the confirm without removing anything', () => {
    render(<DownloadPage live={makeLive([mk(1, 'queued')])} />)
    fireEvent.click(screen.getByRole('button', { name: 'Remove 1 track' }))
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('group', { name: 'Confirm removal' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Remove 1 track' }))
    fireEvent.click(screen.getByRole('tab', { name: 'History' }))
    expect(screen.queryByRole('group', { name: 'Confirm removal' })).not.toBeInTheDocument()
    expect(api.removeRequests).not.toHaveBeenCalled()
  })

  it('counts one row as one track, not "1 tracks"', () => {
    render(<DownloadPage live={makeLive([mk(1, 'queued')])} />)
    expect(screen.getByText('Downloads · 1 track')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove 1 track' })).toBeInTheDocument()
    expect(screen.getByText('1 track · 0% filed')).toBeInTheDocument()
    expect(screen.queryByText(/\b1 tracks\b|Remove these 1\b/)).not.toBeInTheDocument()
  })

  it('says so when some of the rows could not be removed', async () => {
    vi.mocked(api.removeRequests).mockResolvedValueOnce({ removed: [], skipped: [1] })
    render(<DownloadPage live={makeLive([mk(1, 'queued')])} />)
    fireEvent.click(screen.getByRole('button', { name: 'Remove 1 track' }))
    fireEvent.click(screen.getByRole('button', { name: 'Remove 1' }))
    expect(await screen.findByText('One track was not removed — a file was being checked or filed. Try again in a moment.')).toBeInTheDocument()
  })

  it('Clear failed asks first, saying how many it takes, and only then calls api.clearFailed', async () => {
    vi.mocked(api.clearFailed).mockResolvedValueOnce({ removed: [4] })
    render(<DownloadPage live={makeLive(mixed)} />)
    fireEvent.click(screen.getByRole('tab', { name: 'History' }))
    const clearBtn = screen.getByRole('button', { name: 'Clear failed' })
    expect(clearBtn).not.toBeDisabled()
    fireEvent.click(clearBtn)
    expect(api.clearFailed).not.toHaveBeenCalled()
    const confirm = screen.getByRole('group', { name: 'Confirm clearing failed' })
    expect(confirm).toHaveTextContent('Clear the failed track from the list? Files already in your library stay where they are.')
    expect(clearBtn).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: 'Clear 1' }))
    await waitFor(() => expect(api.clearFailed).toHaveBeenCalled())
    await waitFor(() => expect(screen.queryByRole('group', { name: 'Confirm clearing failed' })).not.toBeInTheDocument())
  })

  it('Clear failed can be cancelled without clearing anything', () => {
    render(<DownloadPage live={makeLive(mixed)} />)
    fireEvent.click(screen.getByRole('tab', { name: 'History' }))
    fireEvent.click(screen.getByRole('button', { name: 'Clear failed' }))
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('group', { name: 'Confirm clearing failed' })).not.toBeInTheDocument()
    expect(api.clearFailed).not.toHaveBeenCalled()
  })

  it('Clear failed is disabled when there are no failed rows', () => {
    render(<DownloadPage live={makeLive([mk(1, 'done')])} />)
    fireEvent.click(screen.getByRole('tab', { name: 'History' }))
    expect(screen.getByRole('button', { name: 'Clear failed' })).toBeDisabled()
  })

  it('badges History when a request finishes while the owner is watching Downloads, and clears on open', () => {
    const { rerender } = render(<DownloadPage live={makeLive([mk(1, 'fetching')])} />)
    expect(screen.getByRole('tab', { name: 'History' }).querySelector('.count')).not.toBeInTheDocument()

    rerender(<DownloadPage live={makeLive([mk(1, 'done')])} />)
    expect(screen.getByRole('tab', { name: 'History' }).querySelector('.count')).toHaveTextContent('1')

    fireEvent.click(screen.getByRole('tab', { name: 'History' }))
    expect(screen.getByRole('tab', { name: 'History' }).querySelector('.count')).not.toBeInTheDocument()
  })

  it('does not badge History for completions that were already there on the first load', () => {
    render(<DownloadPage live={makeLive([mk(1, 'done'), mk(2, 'not_found')])} />)
    expect(screen.getByRole('tab', { name: 'History' }).querySelector('.count')).not.toBeInTheDocument()
  })

  it('shows "Nothing here." when a filter hides every row', () => {
    render(<DownloadPage live={makeLive([mk(1, 'queued')])} />)
    fireEvent.click(screen.getByRole('tab', { name: 'History' }))
    expect(screen.getByText('No completed downloads yet.')).toBeInTheDocument()
  })

  it('shows the paste prompt only when there are no requests at all', () => {
    render(<DownloadPage live={makeLive([])} />)
    expect(screen.getByText('Nothing downloading yet')).toBeInTheDocument()
  })

  it('hides the filter bar entirely when there are no requests at all', () => {
    render(<DownloadPage live={makeLive([])} />)
    expect(screen.queryByRole('radio', { name: /^All/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Clear failed' })).not.toBeInTheDocument()
  })
})

describe('Retry all on the Failed tab', () => {
  const openFailed = () => fireEvent.click(screen.getByRole('tab', { name: /^Failed/ }))

  it('counts only the failed rows that can actually be re-queued', () => {
    render(<DownloadPage live={makeLive([mk(1, 'error'), mk(2, 'not_found'), mk(3, 'rejected'), mk(4, 'cancelled')])} />)
    openFailed()
    expect(screen.getByRole('button', { name: 'Retry all 2' })).toBeInTheDocument()
  })

  it('re-queues every retryable row in the view in one call, then refreshes', async () => {
    vi.mocked(api.retryFailed).mockResolvedValueOnce({ retried: [1, 2], skipped: [] })
    const refresh = vi.fn(async () => undefined)
    render(<DownloadPage live={makeLive([mk(1, 'error'), mk(2, 'not_found'), mk(3, 'rejected')], { refresh })} />)
    openFailed()
    fireEvent.click(screen.getByRole('button', { name: 'Retry all 2' }))
    // Newest first, because the Failed tab lands on the All chip now rather than pinning a bucket into a
    // bar of stage chips -- so it sorts the way every other tab on All does. The set is what matters.
    await waitFor(() => expect(api.retryFailed).toHaveBeenCalled())
    expect([...vi.mocked(api.retryFailed).mock.calls[0][0]].sort()).toEqual([1, 2])
    await waitFor(() => expect(refresh).toHaveBeenCalled())
  })

  it('sits there disabled when the failures on screen are all unretryable', () => {
    render(<DownloadPage live={makeLive([mk(1, 'rejected'), mk(2, 'cancelled')])} />)
    openFailed()
    expect(screen.getByRole('button', { name: 'Retry all 0' })).toBeDisabled()
  })

  it('is not offered when there is nothing failed at all', () => {
    render(<DownloadPage live={makeLive([mk(1, 'done')])} />)
    openFailed()
    expect(screen.queryByRole('button', { name: /^Retry all/ })).not.toBeInTheDocument()
  })

  it('is not offered on the other tabs', () => {
    render(<DownloadPage live={makeLive([mk(1, 'error')])} />)
    expect(screen.queryByRole('button', { name: /^Retry all/ })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: 'History' }))
    expect(screen.queryByRole('button', { name: /^Retry all/ })).not.toBeInTheDocument()
  })

  it('disables itself while the batch is in flight', async () => {
    let finish = (_: { retried: number[]; skipped: number[] }) => undefined as void
    vi.mocked(api.retryFailed).mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    render(<DownloadPage live={makeLive([mk(1, 'error')])} />)
    openFailed()
    fireEvent.click(screen.getByRole('button', { name: 'Retry all 1' }))
    expect(await screen.findByRole('button', { name: 'Retrying…' })).toBeDisabled()
    finish({ retried: [1], skipped: [] })
    await waitFor(() => expect(screen.getByRole('button', { name: 'Retry all 1' })).not.toBeDisabled())
  })

  it('shows the error when the batch call fails', async () => {
    vi.mocked(api.retryFailed).mockRejectedValueOnce(new ApiError(503, 'Soulseek is not connected.'))
    render(<DownloadPage live={makeLive([mk(1, 'error')])} />)
    openFailed()
    fireEvent.click(screen.getByRole('button', { name: 'Retry all 1' }))
    expect(await screen.findByText('Soulseek is not connected.')).toBeInTheDocument()
    await waitFor(() => expect(screen.getByRole('button', { name: 'Retry all 1' })).not.toBeDisabled())
  })

  it('explains the gap between the Failed badge and its own count, rather than leaving two numbers', () => {
    render(<DownloadPage live={makeLive([mk(1, 'error'), mk(2, 'rejected'), mk(3, 'cancelled')])} />)
    expect(screen.getByRole('tab', { name: /^Failed/ })).toHaveTextContent('Failed 3')
    openFailed()
    // One rejected row is final; the stopped one has its own Try again and is not swept, so the button
    // counts one and the sentence has to account for the other two separately (issue #92).
    expect(screen.getByRole('button', { name: 'Retry all 1' })).toBeInTheDocument()
    expect(screen.getByText('1 failed the quality check · 1 stopped by you (Retry all skips it)'))
      .toBeInTheDocument()
  })

  it('does not offer to sweep the tracks the owner stopped', () => {
    render(<DownloadPage live={makeLive([mk(1, 'cancelled'), mk(2, 'cancelled')])} />)
    openFailed()
    // Every row has a Try again; the sweep has nothing to take, and the line under it says why rather
    // than leaving a disabled button beside two live ones.
    expect(screen.getAllByRole('button', { name: 'Try again' })).toHaveLength(2)
    expect(screen.getByRole('button', { name: 'Retry all 0' })).toBeDisabled()
    expect(screen.getByText('2 stopped by you (Retry all skips them)')).toBeInTheDocument()
  })

  it('leaves the sentence out when the two counts already agree', () => {
    render(<DownloadPage live={makeLive([mk(1, 'error'), mk(2, 'not_found')])} />)
    openFailed()
    expect(screen.getByRole('button', { name: 'Retry all 2' })).toBeInTheDocument()
    expect(document.querySelector('.failed-summary')).toBeNull()
  })

  it('tells every failed row why it is here and whether it can come back', () => {
    render(<DownloadPage live={makeLive([mk(1, 'error'), mk(2, 'not_found'), mk(3, 'rejected'), mk(4, 'cancelled')])} />)
    openFailed()
    // The bar: no row sits in a list called "Failed" saying nothing about what happens to it next.
    expect(screen.getAllByText(/Try again looks for a copy again|searches again from scratch/)).toHaveLength(2)
    expect(screen.getAllByText(/paste the link again/i)).toHaveLength(1)
    expect(screen.getAllByText('Try again puts it back in the queue.')).toHaveLength(1)
  })

  it('says so when the call succeeds but nothing was re-queued', async () => {
    vi.mocked(api.retryFailed).mockResolvedValueOnce({ retried: [], skipped: [1] })
    render(<DownloadPage live={makeLive([mk(1, 'error')])} />)
    openFailed()
    fireEvent.click(screen.getByRole('button', { name: 'Retry all 1' }))
    expect(await screen.findByText('Nothing could be retried — this list may be out of date.')).toBeInTheDocument()
  })
})

/* Issue #60: the list split by pipeline stage. "In progress 49" was one undifferentiated lump of which 41
   rows were parked on a Soulseek backoff doing nothing, so the chips, the batch bar and the Failed tab all
   read from one stage axis now. */
describe('stage chips and the batch bar', () => {
  const openFailed = () => fireEvent.click(screen.getByRole('tab', { name: /^Failed/ }))
  const playlists = [{ id: 7, source_url: 'u', name: 'Goa Trance Classics', created_at: '', updated_at: '',
    track_ids: [], file: '/lib/Playlists/Goa.m3u8' }]
  const inPlaylist = (id: number, state: Request['state'], over: Partial<Request> = {}): Bundle => ({
    request: { ...baseRequest, id, state, playlist_id: 7, query_title: `Track ${id}`,
      error_message: state === 'error' ? 'network blip' : null, ...over },
    candidates: [], catalog: null, track: null, rejection: null,
  })
  const parked = (id: number) => inPlaylist(id, 'queued', { retry_after: '2099-01-01T00:00:00+00:00', attempts: 2 })

  it('splits the one In progress chip into the stages it was hiding, Waiting last', () => {
    render(<DownloadPage live={makeLive([
      inPlaylist(1, 'identifying'), inPlaylist(2, 'awaiting_review'), inPlaylist(3, 'fetching'),
      inPlaylist(4, 'verifying'), parked(5), parked(6),
    ], { playlists })} />)
    const chips = [...document.querySelector('.filterbar')!.querySelectorAll('.chip')].map(b => b.textContent)
    expect(chips).toEqual(['All 6', 'Searching 1', 'Needs you 1', 'Downloading 1', 'Verifying 1', 'Waiting 2'])
    // Waiting is not a rung of the pipeline, so it reads behind a rule rather than in line with them.
    expect(document.querySelector('.filterbar')!.querySelector('.chip-divider')!.nextElementSibling!.textContent)
      .toBe('Waiting 2')
  })

  it('narrows the list on the stage axis, so the parked rows can be looked at on their own', () => {
    render(<DownloadPage live={makeLive([inPlaylist(1, 'identifying'), parked(5), parked(6)], { playlists })} />)
    fireEvent.click(screen.getByRole('radio', { name: 'Waiting 2' }))
    expect(screen.getByRole('radio', { name: 'Waiting 2' })).toHaveAttribute('aria-checked', 'true')
    expect(screen.queryByText('Artist – Track 1')).not.toBeInTheDocument()
    expect(screen.getByText('Artist – Track 5')).toBeInTheDocument()
  })

  it('lands the Failed tab on a chip that reads as pressed', () => {
    // `setFilter('failed')` pinned a Bucket into a bar of Stage chips: nothing read as pressed while the
    // rows happened to be right, because every row on that tab is in the failed bucket anyway.
    render(<DownloadPage live={makeLive([inPlaylist(1, 'error', { failed_stage: 'download' })], { playlists })} />)
    openFailed()
    expect(screen.getByRole('radio', { name: 'All 1' })).toHaveAttribute('aria-checked', 'true')
  })

  it('splits the Failed tab by where the track stopped, hiding Unknown until something lands there', () => {
    render(<DownloadPage live={makeLive([
      inPlaylist(1, 'not_found'), inPlaylist(2, 'error', { failed_stage: 'download' }),
      inPlaylist(3, 'rejected'), inPlaylist(4, 'cancelled'),
    ], { playlists })} />)
    openFailed()
    expect(screen.getByRole('radio', { name: 'Search 1' })).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: 'Download 1' })).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: 'Verify 1' })).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: 'Stopped 1' })).toBeInTheDocument()
    expect(screen.queryByRole('radio', { name: /^Unknown/ })).not.toBeInTheDocument()
  })

  it('offers Unknown once a run stopped somewhere it could not name', () => {
    render(<DownloadPage live={makeLive([inPlaylist(1, 'error', { failed_stage: null })], { playlists })} />)
    openFailed()
    expect(screen.getByRole('radio', { name: 'Unknown 1' })).toBeInTheDocument()
  })

  it('keeps the sentence and Retry all counting the same rows once a chip narrows the tab', () => {
    // `failedSummary` read the whole tab while `Retry all` read the filtered rows. They agreed only
    // because the filter never moved off `failed` here -- and the comment above them said they could not
    // disagree. Pick Verify and the two must still be about the same five rows.
    render(<DownloadPage live={makeLive([
      inPlaylist(1, 'error', { failed_stage: 'download' }), inPlaylist(2, 'error', { failed_stage: 'download' }),
      inPlaylist(3, 'error', { failed_stage: 'download' }), inPlaylist(4, 'rejected'), inPlaylist(5, 'rejected'),
    ], { playlists })} />)
    openFailed()
    expect(document.querySelector('.failed-summary')).toHaveTextContent('2 failed the quality check')
    expect(screen.getByRole('button', { name: 'Retry all 3' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('radio', { name: 'Verify 2' }))
    expect(screen.getByRole('button', { name: 'Retry all 0' })).toBeDisabled()
    expect(document.querySelector('.failed-summary')).toHaveTextContent('2 failed the quality check')
  })

  // Help tags, not `title`: the Mac window (WKWebView) shows no `title` tooltip.
  const tipOf = (el: HTMLElement) => {
    fireEvent.mouseEnter(el.closest('.help-tag-target')!)
    return screen.getByRole('tooltip').textContent
  }

  it('says what a stage chip counts, in the words of the tab it is on', () => {
    render(<DownloadPage live={makeLive([parked(5), inPlaylist(1, 'error', { failed_stage: null })], { playlists })} />)
    expect(tipOf(screen.getByRole('radio', { name: 'Waiting 1' }))).toBe('Not working right now: waiting to try again.')
    fireEvent.mouseLeave(screen.getByRole('radio', { name: 'Waiting 1' }).closest('.help-tag-target')!)
    openFailed()
    expect(tipOf(screen.getByRole('radio', { name: 'Unknown 1' }))).toBe("Stopped with an error at a step Flackey didn't record.")
    expect(screen.getByRole('radio', { name: 'All 1' }).closest('.help-tag-target')).toBeNull()
  })

  it('tells Export missing list and Retry all apart: every failed track, or the ones shown', () => {
    render(<DownloadPage live={makeLive([inPlaylist(1, 'error', { failed_stage: 'download' })], { playlists })} />)
    openFailed()
    expect(tipOf(screen.getByRole('button', { name: 'Export missing list' })))
      .toBe('Saves every failed track as a text list in Downloads.')
    fireEvent.mouseLeave(screen.getByRole('button', { name: 'Export missing list' }).closest('.help-tag-target')!)
    expect(tipOf(screen.getByRole('button', { name: 'Retry all 1' })))
      .toBe('Tries the tracks shown again. Skips stopped ones and failed quality checks.')
  })

  it('still explains Retry all when it is disabled at zero, which is when the question comes up', () => {
    render(<DownloadPage live={makeLive([inPlaylist(1, 'rejected')], { playlists })} />)
    openFailed()
    const retry = screen.getByRole('button', { name: 'Retry all 0' })
    expect(retry).toBeDisabled()
    expect(tipOf(retry)).toMatch(/^Tries the tracks shown again/)
  })

  it('draws one filter bar on the Failed tab, not two stacked on each other', () => {
    render(<DownloadPage live={makeLive([inPlaylist(1, 'rejected')], { playlists })} />)
    openFailed()
    expect(document.querySelectorAll('.filterbar')).toHaveLength(1)
    expect(document.querySelector('.filterbar')!.className).toContain('wide')
  })

  it('counts the whole batch in the bar, not the slice the tab is showing', () => {
    // The Downloads tab drops every finished row, so a bar built from what it shows reads "0 filed" on a
    // playlist that is in fact half filed. The bar is about the batch; the chips are about the tab.
    render(<DownloadPage live={makeLive([
      inPlaylist(1, 'done'), inPlaylist(2, 'done'), inPlaylist(3, 'rejected'),
      inPlaylist(4, 'fetching'), parked(5),
    ], { playlists })} />)
    expect(screen.getByText('5 tracks · 40% filed')).toBeInTheDocument()
    // The rows shown sit at the end of the legend; the full sentence is kept for screen readers.
    expect(document.querySelector('.group-shown')).toHaveTextContent('2 shown')
    expect(screen.getByText('Showing 2 downloads matching this filter')).toHaveClass('visually-hidden')
    const legend = document.querySelector('.group-legend')!.textContent
    expect(legend).toBe('2 filed1 searching / downloading / verifying1 waiting to retry1 failed')
    // Trap 3: the header used to say "1 in progress" an inch above a bar drawn to correct exactly that.
    expect(screen.queryByText(/in progress/)).not.toBeInTheDocument()
  })

  it('splits the Failed tab bar by where the tracks stopped', () => {
    render(<DownloadPage live={makeLive([
      inPlaylist(1, 'done'), inPlaylist(2, 'not_found'),
      inPlaylist(3, 'error', { failed_stage: 'download' }), inPlaylist(4, 'rejected'), inPlaylist(5, 'cancelled'),
    ], { playlists })} />)
    openFailed()
    expect(screen.getByText('4 of 5 tracks stopped')).toBeInTheDocument()
    expect(document.querySelector('.group-legend')!.textContent)
      .toBe('1 stopped while searching1 could not finish the download1 failed the quality check1 you stopped')
  })
})

/* The bar, the legend dot and the row tag are toned by a modifier class named after the segment. The names
   are ordinary words, and one of them -- `search` -- was already taken by the Library toolbar's search box,
   which is `width: 260px`. A bare `.group-seg.search` inherited that width, `min-width` beat `flex-grow`,
   and the Failed bar drew 12-of-55 as a fifth of its width instead of a fifth: every test passed and the
   only bar on screen that mattered was wrong. Hence the `tone-` prefix, and hence this test -- it is the
   cheap half of a class of bug that unit tests otherwise cannot see at all. */
it('keeps every toned class behind the tone- prefix, where no bare class can collide with it', () => {
  const { container } = render(<DownloadPage live={makeLive([mk(1, 'error'), mk(2, 'not_found'), mk(3, 'rejected'), mk(4, 'cancelled')])} />)
  fireEvent.click(screen.getByRole('tab', { name: /^Failed/ }))
  const toned = [...container.querySelectorAll('.group-seg, .legend-dot, .stage-tag')]
  expect(toned.length).toBeGreaterThan(0)
  for (const el of toned) {
    const modifiers = [...el.classList].filter(c => c !== 'group-seg' && c !== 'legend-dot' && c !== 'stage-tag')
    expect(modifiers.length).toBe(1)
    expect(modifiers[0]).toMatch(/^tone-/)
  }
})

// ---- Samples (issue #53) ----------------------------------------------------------------------
// The page holds one <audio> for every row on screen, because two requests can sit in `awaiting_review`
// at once and a sample starting in one has to stop the one already running in the other.
// Candidates in one row share a title and differ by version -- that is what a Choose window is for, and
// it is what the buttons have to be able to say apart.
const cand = (id: number, mix: string, hasPreview?: boolean | null, deezerId: number | null = id): Candidate => ({ id, request_id: 1, source: 'deezer', source_ref: `${id}`,
  artist: 'Ace Ventura', title: 'The Tribe', mix_name: mix, duration_s: 420, deezer_id: deezerId, isrc: null, rank: 1, score: 90, catalog_track_id: null,
  has_preview: hasPreview })
const choiceRow = (id: number, mixes: string[]): Bundle => ({
  request: { ...baseRequest, id, state: 'awaiting_review', query_title: `Track ${id}`, error_message: null },
  candidates: mixes.map((m, i) => cand(id * 10 + i, m)), catalog: null, track: null, rejection: null })
const sample = (verb: string, mix: string) => `${verb} a sample of Ace Ventura – The Tribe (${mix})`
const withStubbedPlayer = (body: (play: ReturnType<typeof vi.fn>, pause: ReturnType<typeof vi.fn>) => void) => {
  // jsdom implements none of the three, and the real `play()` returns a promise the page attaches a catch
  // to. `load()` is how the page lets go of the bytes once a clip is over.
  const play = vi.spyOn(HTMLMediaElement.prototype, 'play').mockImplementation(() => Promise.resolve())
  const pause = vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => undefined)
  const load = vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => undefined)
  try { body(play as never, pause as never) } finally { play.mockRestore(); pause.mockRestore(); load.mockRestore() }
}
// The element reports nothing on its own in jsdom, so a position is put on it and the event it would have
// fired is dispatched -- never a sleep, for a state that is entirely time-driven.
const tick = (el: HTMLAudioElement, at: number, of = 30) => {
  Object.defineProperty(el, 'currentTime', { configurable: true, get: () => at, set: () => undefined })
  Object.defineProperty(el, 'duration', { configurable: true, get: () => of })
  fireEvent.timeUpdate(el)
}
// Named by the version, because the candidates of a Choose row share a title and differ only there.
const lit = (container: HTMLElement) => [...container.querySelectorAll('.candidate.lit')]
  .map(c => c.querySelector('.head .version')!.textContent)
const railWidth = (card: Element) => (card.querySelector('.sample-rail-fill') as HTMLElement).style.transform

it('plays a sample through the page\'s one player, and starting another stops the first', () => {
  withStubbedPlayer((play, pause) => {
    const { container } = render(<DownloadPage live={makeLive([choiceRow(1, ['Original Mix']), choiceRow(2, ['Extended Mix'])])} />)
    const players = container.querySelectorAll('audio')
    expect(players).toHaveLength(1)
    const el = players[0] as HTMLAudioElement
    expect(el.getAttribute('src')).toBeNull()   // nothing is resolved until a play is pressed
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Original Mix') }))
    expect(el.src).toContain('/api/candidates/10/preview')
    expect(play).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('button', { name: sample('Stop', 'Original Mix') })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Extended Mix') }))
    expect(pause).toHaveBeenCalled()
    expect(el.src).toContain('/api/candidates/20/preview')
    expect(screen.getByRole('button', { name: sample('Play', 'Original Mix') })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: sample('Stop', 'Extended Mix') })).toBeInTheDocument()
  })
})

it('stops on a second press, and goes back to play when the clip runs out on its own', () => {
  withStubbedPlayer((_play, pause) => {
    const { container } = render(<DownloadPage live={makeLive([choiceRow(1, ['Original Mix'])])} />)
    const el = container.querySelector('audio') as HTMLAudioElement
    // jsdom's `currentTime` is 0 whether or not anything assigns it -- nothing here ever plays -- so the
    // rewind has to be watched at the setter, not read back off the element.
    const seeks: number[] = []
    Object.defineProperty(el, 'currentTime', { configurable: true, get: () => 0, set: (v: number) => { seeks.push(v) } })
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Original Mix') }))
    fireEvent.click(screen.getByRole('button', { name: sample('Stop', 'Original Mix') }))
    expect(pause).toHaveBeenCalled()
    expect(seeks).toEqual([0])   // a stop rewinds: the next press starts the sample over
    expect(screen.getByRole('button', { name: sample('Play', 'Original Mix') })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Original Mix') }))
    fireEvent.ended(el)   // 30 seconds later, with nobody pressing anything
    expect(screen.getByRole('button', { name: sample('Play', 'Original Mix') })).toBeInTheDocument()
  })
})

it('offers no sample control at all where there is certainly no sample to play', () => {
  // Availability is settled before the card is drawn -- `has_preview` rides along on the candidate the
  // queue returns -- so a card with no sample shows "Use this" alone, not a button that can only fail.
  // Two ways to be certain: Deezer answered no, or the candidate never had a Deezer identity to ask
  // about. A `null` beside a real `deezer_id` is the genuine unknown -- a row older than the column --
  // and it keeps its button and works as it always has.
  withStubbedPlayer(() => {
    const row: Bundle = { request: { ...baseRequest, id: 1, state: 'awaiting_review', error_message: null },
      candidates: [cand(10, 'Original Mix', false), cand(11, 'Extended Mix', true), cand(12, 'Radio Edit', null),
        cand(13, 'Live', null, null)],
      catalog: null, track: null, rejection: null }
    const { container } = render(<DownloadPage live={makeLive([row])} />)
    const buttons = [...container.querySelectorAll('.candidate')].map(c => c.querySelectorAll('button').length)
    expect(screen.queryByRole('button', { name: /sample of .* \(Original Mix\)/ })).toBeNull()
    // No `deezer_id`, so it never went through enrichment and the route would 404 without calling Deezer.
    expect(screen.queryByRole('button', { name: /sample of .* \(Live\)/ })).toBeNull()
    expect(buttons).toEqual([1, 2, 2, 1])
    expect(screen.getByRole('button', { name: sample('Play', 'Extended Mix') })).toBeEnabled()
    expect(screen.getByRole('button', { name: sample('Play', 'Radio Edit') })).toBeEnabled()
  })
})

it('blames the press, not the candidate, when a load fails -- and keeps the button live', () => {
  // Whether the candidate has a sample was answered before this card existed. A load that fails here is a
  // signed URL that expired or Deezer unreachable at press time: a transient message, never a latch.
  withStubbedPlayer(() => {
    const { container } = render(<DownloadPage live={makeLive([choiceRow(1, ['Original Mix', 'Extended Mix'])])} />)
    const el = container.querySelector('audio') as HTMLAudioElement
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Original Mix') }))
    fireEvent.error(el)
    expect(screen.getByText("Couldn't load — try again")).toBeInTheDocument()
    expect(lit(container)).toEqual([])
    expect(screen.getByRole('button', { name: sample('Play', 'Original Mix') })).toBeEnabled()
    // And it is gone the moment it is tried again, rather than sitting there as a verdict.
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Original Mix') }))
    expect(screen.queryByText("Couldn't load — try again")).toBeNull()
  })
})

it('lights exactly one card, and moves the light with the press', () => {
  withStubbedPlayer(() => {
    const { container } = render(<DownloadPage live={makeLive([choiceRow(1, ['Original Mix', 'Extended Mix'])])} />)
    expect(lit(container)).toEqual([])
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Original Mix') }))
    expect(lit(container)).toEqual(['(Original Mix)'])
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Extended Mix') }))
    expect(lit(container)).toEqual(['(Extended Mix)'])
  })
})

it('sweeps an indeterminate sliver until there is a real position, then fills the rail and counts up', () => {
  withStubbedPlayer(() => {
    const { container } = render(<DownloadPage live={makeLive([choiceRow(1, ['Original Mix'])])} />)
    const el = container.querySelector('audio') as HTMLAudioElement
    const card = container.querySelector('.candidate')!
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Original Mix') }))
    // Lit on the press, not on the audio: the card is already the playing card, it just has no position.
    expect(card.querySelector('.sample-rail')).toHaveClass('waiting')
    expect(railWidth(card)).toBe('')
    expect(screen.getByText('0:00')).toBeInTheDocument()
    tick(el, 7.5)
    expect(card.querySelector('.sample-rail')).not.toHaveClass('waiting')
    expect(railWidth(card)).toBe('scaleX(0.25)')
    expect(screen.getByText('0:07')).toBeInTheDocument()
  })
})

it('falls back to the length of a Deezer preview while the element still says NaN', () => {
  // `duration` is NaN until metadata lands, and scaleX(NaN) draws nothing and throws nothing.
  withStubbedPlayer(() => {
    const { container } = render(<DownloadPage live={makeLive([choiceRow(1, ['Original Mix'])])} />)
    const el = container.querySelector('audio') as HTMLAudioElement
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Original Mix') }))
    tick(el, 15, NaN)
    expect(railWidth(container.querySelector('.candidate')!)).toBe('scaleX(0.5)')
  })
})

it('stops the sliver and says so when a sample is four seconds late', () => {
  vi.useFakeTimers()
  try {
    withStubbedPlayer(() => {
      const { container } = render(<DownloadPage live={makeLive([choiceRow(1, ['Original Mix'])])} />)
      fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Original Mix') }))
      act(() => { vi.advanceTimersByTime(3900) })
      expect(screen.queryByText('Still loading the sample…')).toBeNull()
      act(() => { vi.advanceTimersByTime(200) })
      expect(screen.getByText('Still loading the sample…')).toBeInTheDocument()
      expect(container.querySelector('.sample-rail')).toHaveClass('stalled')
    })
  } finally { vi.useRealTimers() }
})

it('keeps the rail full while the ended card fades, and puts the control back to play', () => {
  // The clock is kept past `ended` on purpose: a rail that emptied as it faded would read as the clip
  // being wound back rather than as one that finished.
  withStubbedPlayer(() => {
    const { container } = render(<DownloadPage live={makeLive([choiceRow(1, ['Original Mix'])])} />)
    const el = container.querySelector('audio') as HTMLAudioElement
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Original Mix') }))
    tick(el, 30)
    fireEvent.ended(el)
    expect(lit(container)).toEqual([])
    expect(railWidth(container.querySelector('.candidate')!)).toBe('scaleX(1)')
    expect(screen.getByRole('button', { name: sample('Play', 'Original Mix') })).toBeInTheDocument()
  })
})

it('stops the clip when a candidate is chosen, rather than orphaning it with the row', () => {
  // Choosing unmounts the row, its candidates and its Stop button; the clip used to play on with nothing
  // on screen able to end it.
  const choose = vi.spyOn(api, 'choose').mockResolvedValue(baseRequest)
  try {
    withStubbedPlayer((_play, pause) => {
      const { container } = render(<DownloadPage live={makeLive([choiceRow(1, ['Original Mix'])])} />)
      fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Original Mix') }))
      pause.mockClear()
      fireEvent.click(screen.getByText('Use this'))
      expect(pause).toHaveBeenCalled()
      expect(lit(container)).toEqual([])
      expect(choose).toHaveBeenCalledWith(1, 10)
    })
  } finally { choose.mockRestore() }
})

it('stops whatever is playing on Esc, from anywhere on the page', () => {
  withStubbedPlayer((_play, pause) => {
    const { container } = render(<DownloadPage live={makeLive([choiceRow(1, ['Original Mix'])])} />)
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Original Mix') }))
    pause.mockClear()
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(pause).toHaveBeenCalled()
    expect(lit(container)).toEqual([])
    expect(screen.getByRole('button', { name: sample('Play', 'Original Mix') })).toBeInTheDocument()
  })
})

it('lets go of the audio the moment a clip is over', () => {
  // Nothing on screen needs the bytes once the owner has stopped listening, and the next press signs a
  // fresh URL anyway -- so the element is not left holding a buffer it will never play again.
  withStubbedPlayer(() => {
    const load = vi.spyOn(HTMLMediaElement.prototype, 'load')
    const { container } = render(<DownloadPage live={makeLive([choiceRow(1, ['Original Mix'])])} />)
    const el = container.querySelector('audio') as HTMLAudioElement
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Original Mix') }))
    expect(el.getAttribute('src')).toContain('/api/candidates/10/preview')
    load.mockClear()
    fireEvent.click(screen.getByRole('button', { name: sample('Stop', 'Original Mix') }))
    expect(el.getAttribute('src')).toBeNull()
    expect(load).toHaveBeenCalled()
    // The same on a clip that runs out on its own, and there is no error to blame on a released element.
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Original Mix') }))
    fireEvent.ended(el)
    expect(el.getAttribute('src')).toBeNull()
    fireEvent.error(el)
    expect(screen.queryByText("Couldn't load — try again")).toBeNull()
  })
})

it('stops the sample and lets go of it when the page goes away', () => {
  // `App` swaps this page out for Library or Settings; a detached <audio> would otherwise keep playing
  // with no Stop button left anywhere in the app, and keep its buffer for as long as the app is open.
  withStubbedPlayer((_play, pause) => {
    const load = vi.spyOn(HTMLMediaElement.prototype, 'load')
    const { container, unmount } = render(<DownloadPage live={makeLive([choiceRow(1, ['Original Mix'])])} />)
    const el = container.querySelector('audio') as HTMLAudioElement
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Original Mix') }))
    pause.mockClear(); load.mockClear()
    unmount()
    expect(pause).toHaveBeenCalled()
    expect(load).toHaveBeenCalled()
    expect(el.getAttribute('src')).toBeNull()
  })
})

it('tells same-titled candidates apart by the version in the button name', () => {
  // The ordinary Choose window: one track, several versions of it. Both cards are in the same state, so
  // the version is the only thing separating their buttons -- for a screen reader and for getByRole,
  // which throws on two matches.
  withStubbedPlayer(() => {
    render(<DownloadPage live={makeLive([choiceRow(1, ['Original Mix', 'Extended Mix'])])} />)
    expect(screen.getByRole('button', { name: sample('Play', 'Original Mix') })).toBeEnabled()
    expect(screen.getByRole('button', { name: sample('Play', 'Extended Mix') })).toBeEnabled()
  })
})

it('keeps the second sample playing when the first press aborts its own play promise', async () => {
  // Pausing the element and repointing its src -- both of which a switch does -- reject a play() that has
  // not settled yet, with an AbortError that arrives after the new candidate is already the playing one.
  // The route resolves against Deezer before anything starts, so there is real time for a second press.
  let abort: (e: unknown) => void = () => undefined
  const play = vi.spyOn(HTMLMediaElement.prototype, 'play')
    .mockImplementationOnce(() => new Promise<void>((_resolve, reject) => { abort = reject }))
    .mockImplementation(() => Promise.resolve())
  const pause = vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => undefined)
  try {
    render(<DownloadPage live={makeLive([choiceRow(1, ['Original Mix', 'Extended Mix'])])} />)
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Original Mix') }))
    fireEvent.click(screen.getByRole('button', { name: sample('Play', 'Extended Mix') }))
    await act(async () => { abort(new DOMException('interrupted by a new load request', 'AbortError')) })
    // The late rejection belongs to the candidate that was interrupted, not to the one now playing.
    expect(screen.getByRole('button', { name: sample('Stop', 'Extended Mix') })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: sample('Play', 'Original Mix') })).toBeEnabled()
  } finally { play.mockRestore(); pause.mockRestore() }
})


it('keeps all three tabs available and supports wrapping arrow and Home/End navigation', () => {
  render(<DownloadPage live={makeLive([mk(1, 'queued'), mk(2, 'error')])} />)
  const downloads = screen.getByRole('tab', { name: 'Downloads' })
  downloads.focus()
  fireEvent.keyDown(downloads, { key: 'ArrowRight' })
  const history = screen.getByRole('tab', { name: 'History' })
  expect(history).toHaveFocus()
  expect(history).toHaveAttribute('aria-selected', 'true')
  expect(screen.getAllByRole('tab')).toHaveLength(3)
  fireEvent.keyDown(history, { key: 'End' })
  const failed = screen.getByRole('tab', { name: /^Failed/ })
  expect(failed).toHaveFocus()
  expect(screen.getByRole('tabpanel')).toHaveAttribute('aria-labelledby', failed.id)
  fireEvent.keyDown(failed, { key: 'ArrowRight' })
  expect(downloads).toHaveFocus()
  expect(downloads).toHaveAttribute('aria-selected', 'true')
  fireEvent.keyDown(downloads, { key: 'End' })
  fireEvent.keyDown(failed, { key: 'Home' })
  expect(downloads).toHaveFocus()
})

it('selects and focuses one stage filter with arrow keys and resets it on a tab change', () => {
  render(<DownloadPage live={makeLive([mk(1, 'queued'), mk(2, 'fetching')])} />)
  const all = screen.getByRole('radio', { name: 'All 2' })
  all.focus()
  fireEvent.keyDown(all, { key: 'ArrowRight' })
  expect(screen.getByRole('radio', { name: 'Searching 1' })).toHaveFocus()
  expect(screen.getAllByRole('radio', { checked: true })).toHaveLength(1)
  expect(screen.queryByText('Artist – Track 2')).not.toBeInTheDocument()
  fireEvent.keyDown(screen.getByRole('radio', { checked: true }), { key: 'End' })
  expect(screen.getByRole('radio', { name: 'Waiting 0' })).toHaveFocus()
  fireEvent.keyDown(screen.getByRole('radio', { checked: true }), { key: 'ArrowRight' })
  expect(all).toHaveFocus()
  fireEvent.click(screen.getByRole('tab', { name: 'History' }))
  fireEvent.click(screen.getByRole('tab', { name: 'Downloads' }))
  expect(screen.getByRole('radio', { name: 'All 2' })).toHaveAttribute('aria-checked', 'true')
})


it('retains a selected optional filter when live counts reach zero', () => {
  const { rerender } = render(<DownloadPage live={makeLive([mk(1, 'error'), mk(2, 'not_found')])} />)
  fireEvent.click(screen.getByRole('tab', { name: /^Failed/ }))
  fireEvent.click(screen.getByRole('radio', { name: 'Unknown 1' }))
  rerender(<DownloadPage live={makeLive([mk(2, 'not_found')])} />)
  const unknown = screen.getByRole('radio', { name: 'Unknown 0' })
  expect(unknown).toHaveAttribute('aria-checked', 'true')
  expect(unknown).toHaveAttribute('tabindex', '0')
  expect(screen.getByText('No tracks match this filter.')).toBeInTheDocument()
  fireEvent.keyDown(unknown, { key: 'Home' })
  expect(screen.getByRole('radio', { name: 'All 1' })).toHaveFocus()
  expect(screen.queryByRole('radio', { name: 'Unknown 0' })).not.toBeInTheDocument()
})

it('files the copy the owner listened to, and reloads the row that just changed state', async () => {
  // Keep it anyway is the one control on this page that turns a failure into a filed track (issue #92), so
  // the row it leaves behind must be the new one -- a stale rejected row under a press that worked reads
  // as a button that did nothing.
  const refresh = vi.fn(async () => undefined)
  vi.mocked(api.accept).mockResolvedValueOnce({ ...baseRequest, state: 'done' })
  const rejected: Bundle = {
    request: { ...baseRequest, state: 'rejected' }, candidates: [], catalog: null, track: null,
    rejection: { id: 4, request_id: 7, reason: 'a different recording: best score 0.77 below 0.79',
      bitrate_kbps: 320, cutoff_hz: null, spectrogram_path: null, created_at: '',
      kind: 'different_recording', audio_path: '/data/rejected/req7-1.mp3' },
    reference: { kind: 'deezer', ref: '1109731', excerpt_start_s: 95 },
  }
  render(<DownloadPage live={makeLive([rejected], { refresh })} />)
  fireEvent.click(screen.getByRole('tab', { name: 'History' }))
  fireEvent.click(screen.getByText('Keep it anyway'))
  await waitFor(() => expect(api.accept).toHaveBeenCalledWith(7))
  await waitFor(() => expect(refresh).toHaveBeenCalled())
})

it('turns a refused Keep it anyway into a sentence rather than printing the worker reason as it is', async () => {
  vi.mocked(api.accept).mockRejectedValueOnce(new ApiError(400,
    'this copy is also a different recording (best score 0.64 below 0.80), so it was not filed'))
  const rejected: Bundle = {
    request: { ...baseRequest, state: 'rejected' }, candidates: [], catalog: null, track: null,
    rejection: { id: 4, request_id: 7, reason: 'cutoff at 15500 Hz, below 18000: consistent with a lower-bitrate source',
      bitrate_kbps: 320, cutoff_hz: 15500, spectrogram_path: null, created_at: '', kind: 'quality',
      audio_path: '/data/rejected/req7-1.mp3' },
  }
  render(<DownloadPage live={makeLive([rejected])} />)
  fireEvent.click(screen.getByRole('tab', { name: 'History' }))
  expect(screen.getByText(/^Nothing above 15\.5 kHz, below the 18 kHz Flackey asks of an MP3\./)).toBeInTheDocument()
  fireEvent.click(screen.getByText('Keep it anyway'))
  expect(await screen.findByText('This copy is also a different recording (64% match), so it was not filed')).toBeInTheDocument()
})

it('keeps stopped tracks individually retryable but out of the sweep when filtering by stage', async () => {
  vi.mocked(api.retryFailed).mockResolvedValueOnce({ retried: [2], skipped: [] })
  render(<DownloadPage live={makeLive([mk(1, 'cancelled'), mk(2, 'not_found')])} />)
  fireEvent.click(screen.getByRole('tab', { name: /^Failed/ }))
  fireEvent.click(screen.getByRole('radio', { name: 'Stopped 1' }))
  expect(screen.getByRole('button', { name: 'Try again' })).toBeEnabled()
  expect(screen.getByRole('button', { name: 'Retry all 0' })).toBeDisabled()
  expect(screen.getByText('1 stopped by you (Retry all skips it)')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('radio', { name: 'Search 1' }))
  expect(screen.queryByText(/stopped by you/)).not.toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Retry all 1' }))
  await waitFor(() => expect(api.retryFailed).toHaveBeenCalledWith([2]))
})

it('gets every extended mix a playlist was offered, one at a time, from the playlist header', async () => {
  const playlists = [{ id: 7, source_url: 'u', name: 'Goa Trance Classics', created_at: '', updated_at: '',
    track_ids: [], file: '/lib/Playlists/Goa.m3u8' }]
  const track = (id: number, status: string) => ({ id: 100 + id, path: `/l/${id}.aiff`, fmt: 'aiff', bitrate_kbps: 1411,
    cutoff_hz: 22050, file_size: 1, artist: 'A', title: `Track ${id}`, mix_name: 'Radio Edit', duration_s: 200, isrc: null,
    catalog_track_id: null, request_id: id, added_at: '', verified_at: null, spectrogram_path: null, source: 'soulseek',
    source_fmt: 'flac', bit_depth: 16, sample_rate: 44100, catalog: null,
    evidence: [{ kind: 'extended_offer', value: { status, length_s: 400, mix_name: 'Extended Mix' } }] })
  const done = (id: number, status: string): Bundle => ({
    request: { ...baseRequest, id, state: 'done', playlist_id: 7, query_title: `Track ${id}`, error_message: null,
      track_id: 100 + id },
    candidates: [], catalog: null, track: track(id, status) as never, rejection: null,
  })
  const calls: number[] = []
  let release: () => void = () => {}
  vi.spyOn(api, 'getExtended').mockImplementation(async (trackId: number) => {
    calls.push(trackId)
    await new Promise<void>(r => { release = r })
    return { ok: true, message: 'Swapped in the Extended Mix (6:40).', swapped: true }
  })
  const refresh = vi.fn(async () => undefined)
  render(<DownloadPage live={makeLive([done(1, 'available'), done(2, 'available'), done(3, 'kept')], { playlists, refresh })} />)
  fireEvent.click(screen.getByRole('tab', { name: 'History' }))
  fireEvent.click(screen.getByRole('button', { name: 'Get all extended (2)' }))
  await waitFor(() => expect(calls).toHaveLength(1))          // the second waits for the first
  expect(screen.getByRole('button', { name: 'Getting extended…' })).toBeDisabled()
  await act(async () => release())
  await waitFor(() => expect([...calls].sort()).toEqual([101, 102]))
  await act(async () => release())
  await waitFor(() => expect(refresh).toHaveBeenCalled())
})

it('offers no Get all extended for a single track or a lone offer', () => {
  render(<DownloadPage live={makeLive([mk(1, 'done')])} />)
  fireEvent.click(screen.getByRole('tab', { name: 'History' }))
  expect(screen.queryByRole('button', { name: /Get all extended/ })).toBeNull()
})

describe('an action that worked, followed by a refresh that did not (WEB-2)', () => {
  const failingRefresh = () => vi.fn(async () => { throw new Error('stats timed out') })

  it('does not report a retry that went through as failed', async () => {
    vi.mocked(api.retry).mockResolvedValueOnce({ ...baseRequest, state: 'queued' } as any)
    const refresh = failingRefresh()
    render(<DownloadPage live={makeLive([mk(4, 'error')], { refresh })} />)
    fireEvent.click(screen.getByRole('tab', { name: 'History' }))
    fireEvent.click(screen.getByText('Try again'))
    await waitFor(() => expect(refresh).toHaveBeenCalled())
    await act(async () => undefined)
    expect(screen.queryByText("That didn't work. Try again.")).not.toBeInTheDocument()
  })

  it('does not report Retry all as failed', async () => {
    vi.mocked(api.retryFailed).mockResolvedValueOnce({ retried: [1], skipped: [] })
    const refresh = failingRefresh()
    render(<DownloadPage live={makeLive([mk(1, 'error')], { refresh })} />)
    fireEvent.click(screen.getByRole('tab', { name: /^Failed/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Retry all 1' }))
    await waitFor(() => expect(refresh).toHaveBeenCalled())
    await act(async () => undefined)
    expect(screen.queryByText("That didn't work. Try again.")).not.toBeInTheDocument()
  })

  it('shows a pasted link as added even when the refresh after it fails', async () => {
    vi.mocked(api.submit).mockResolvedValueOnce({ summary: 'Queued 1 of 1', request_ids: [1], playlist_id: null,
      name: null, total: 1, already_in_library: 0, already_queued: 0 } as any)
    render(<DownloadPage live={makeLive([], { refresh: failingRefresh() })} />)
    fireEvent.change(screen.getByLabelText('Paste a link or type a track name'), { target: { value: 'https://youtu.be/x' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add' }))
    expect(await screen.findByText('Queued 1 of 1')).toBeInTheDocument()
    expect(screen.queryByText('Something went wrong. Try again.')).not.toBeInTheDocument()
  })

  it('lets Get extended finish quietly when the refresh after it fails', async () => {
    const track = { id: 101, path: '/l/1.aiff', fmt: 'aiff', bitrate_kbps: 1411, cutoff_hz: 22050, file_size: 1, artist: 'A',
      title: 'Track 1', mix_name: 'Radio Edit', duration_s: 200, isrc: null, catalog_track_id: null, request_id: 1, added_at: '',
      verified_at: null, spectrogram_path: null, source: 'soulseek', source_fmt: 'flac', bit_depth: 16, sample_rate: 44100,
      catalog: null, evidence: [{ kind: 'extended_offer', value: { status: 'available', length_s: 400, mix_name: 'Extended Mix' } }] }
    const done: Bundle = { request: { ...baseRequest, id: 1, state: 'done', error_message: null, track_id: 101 },
      candidates: [], catalog: null, track: track as never, rejection: null }
    vi.spyOn(api, 'getExtended').mockResolvedValueOnce({ ok: true, message: 'Swapped.', swapped: true })
    const refresh = failingRefresh()
    render(<DownloadPage live={makeLive([done], { refresh })} />)
    fireEvent.click(screen.getByRole('tab', { name: 'History' }))
    fireEvent.click(screen.getByRole('button', { name: 'Get extended' }))
    await waitFor(() => expect(refresh).toHaveBeenCalled())
    await act(async () => undefined)
    expect(screen.queryByText("That didn't work. Try again.")).not.toBeInTheDocument()
  })
})

it('sends a row action once when it is pressed twice before the first answer (WEB-5)', async () => {
  let release: () => void = () => {}
  const pending = () => new Promise<any>(r => { release = () => r({ ...baseRequest, state: 'queued' }) })
  vi.mocked(api.retry).mockImplementationOnce(pending).mockImplementationOnce(pending)
  render(<DownloadPage live={makeLive([mk(4, 'error')])} />)
  fireEvent.click(screen.getByRole('tab', { name: 'History' }))
  fireEvent.click(screen.getByText('Try again'))
  fireEvent.click(screen.getByText('Try again'))
  expect(api.retry).toHaveBeenCalledTimes(1)
  await act(async () => release())
  // Once the first has answered, a later press is a new request rather than a repeat.
  fireEvent.click(screen.getByText('Try again'))
  expect(api.retry).toHaveBeenCalledTimes(2)
  await act(async () => release())
})

describe('a playlist that has finished (idea 9)', () => {
  const playlists = [{ id: 7, source_url: 'u', name: 'Goa Set', created_at: '', updated_at: '',
    track_ids: [], file: '/lib/Playlists/Goa.m3u8' }]
  const row = (id: number, state: Request['state']): Bundle => ({
    request: { ...baseRequest, id, state, playlist_id: 7, playlist_position: id, query_artist: 'Afgin', query_title: `Track ${id}`,
      error_message: state === 'error' ? 'network blip' : null },
    candidates: [], catalog: null, track: null, rejection: null,
  })

  it('sums the batch up once it stops moving, and retries the missing ones from the card', async () => {
    vi.mocked(api.retryFailed).mockResolvedValueOnce({ retried: [3], skipped: [] })
    const { rerender } = render(<DownloadPage live={makeLive([row(1, 'done'), row(2, 'fetching'), row(3, 'queued')], { playlists })} />)
    expect(screen.queryByRole('region', { name: 'Goa Set finished' })).not.toBeInTheDocument()
    rerender(<DownloadPage live={makeLive([row(1, 'done'), row(2, 'done'), row(3, 'not_found'), row(4, 'cancelled')], { playlists })} />)
    const card = screen.getByRole('region', { name: 'Goa Set finished' })
    expect(card).toHaveTextContent('2 of 4 tracks filed')
    expect(card).toHaveTextContent('2 missing')
    expect(card).toHaveTextContent('Afgin – Track 3')
    expect(card).toHaveTextContent('Afgin – Track 4')
    // The stopped one is listed as missing but not started behind the owner's back, as with Retry all.
    fireEvent.click(screen.getByRole('button', { name: 'Retry the missing one' }))
    await waitFor(() => expect(api.retryFailed).toHaveBeenCalledWith([3]))
  })

  it('goes away when dismissed', () => {
    const { rerender } = render(<DownloadPage live={makeLive([row(1, 'fetching')], { playlists })} />)
    rerender(<DownloadPage live={makeLive([row(1, 'done')], { playlists })} />)
    expect(screen.getByRole('region', { name: 'Goa Set finished' })).toHaveTextContent('nothing missing')
    expect(screen.queryByRole('button', { name: /Retry the/ })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }))
    expect(screen.queryByRole('region', { name: 'Goa Set finished' })).not.toBeInTheDocument()
  })

  it('is still there after the owner looks at another tab and comes back', () => {
    // App keeps the watch, because the page itself unmounts on every tab switch (BUG 10).
    function Host({ live, shown }: { live: Live; shown: boolean }) {
      const watching = useWatchedPlaylists([...live.bundles.values()])
      return shown ? <DownloadPage live={live} watching={watching} /> : null
    }
    const { rerender } = render(<Host live={makeLive([row(1, 'fetching')], { playlists })} shown />)
    rerender(<Host live={makeLive([row(1, 'done')], { playlists })} shown />)
    expect(screen.getByRole('region', { name: 'Goa Set finished' })).toBeInTheDocument()
    rerender(<Host live={makeLive([row(1, 'done')], { playlists })} shown={false} />)
    rerender(<Host live={makeLive([row(1, 'done')], { playlists })} shown />)
    expect(screen.getByRole('region', { name: 'Goa Set finished' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }))
    rerender(<Host live={makeLive([row(1, 'done')], { playlists })} shown={false} />)
    rerender(<Host live={makeLive([row(1, 'done')], { playlists })} shown />)
    expect(screen.queryByRole('region', { name: 'Goa Set finished' })).not.toBeInTheDocument()
  })

  it('says nothing about a playlist that was already finished when the app opened', () => {
    render(<DownloadPage live={makeLive([row(1, 'done'), row(2, 'error')], { playlists })} />)
    expect(screen.queryByRole('region', { name: 'Goa Set finished' })).not.toBeInTheDocument()
  })
})

it('exports the missing list from the Failed tab, and says so if that fails', async () => {
  vi.mocked(api.exportMissing).mockResolvedValueOnce({ path: '/Users/me/Downloads/x.txt', count: 1 })
  render(<DownloadPage live={makeLive([mk(1, 'not_found')])} />)
  fireEvent.click(screen.getByRole('tab', { name: /^Failed/ }))
  fireEvent.click(screen.getByRole('button', { name: 'Export missing list' }))
  await waitFor(() => expect(api.exportMissing).toHaveBeenCalledTimes(1))
  vi.mocked(api.exportMissing).mockRejectedValueOnce(new ApiError(500, 'Could not write the list'))
  fireEvent.click(screen.getByRole('button', { name: 'Export missing list' }))
  expect(await screen.findByText('Could not write the list')).toBeInTheDocument()
})

it('puts the tracks still being looked for on a folded Waiting shelf (idea 1)', () => {
  const parked: Bundle = { request: { ...baseRequest, id: 9, state: 'queued', query_artist: 'Afgin', query_title: 'Echoes',
    retry_after: new Date(Date.now() + 3 * 3600_000).toISOString(),
    flag_reason: 'waiting for Soulseek: nobody sharing it came online; 3 more looks, one every 6 h' },
    candidates: [], catalog: null, track: null, rejection: null }
  render(<DownloadPage live={makeLive([parked, mk(2, 'fetching')])} />)
  const shelf = screen.getByRole('region', { name: 'Waiting for a copy' })
  expect(shelf).toHaveTextContent('Waiting for a copy · 1')
  expect(shelf).not.toHaveTextContent('Nobody sharing it came online')
  fireEvent.click(screen.getByRole('button', { name: 'Show' }))
  expect(shelf).toHaveTextContent('Nobody sharing it came online')
  expect(shelf).toHaveTextContent('next look in 3 h')
})

it("keeps the shelf header from naming a reason the rows contradict (0.8 QA bug 5)", () => {
  const parked: Bundle = { request: { ...baseRequest, id: 9, state: 'queued', query_artist: 'Afgin', query_title: 'Echoes',
    retry_after: new Date(Date.now() + 3 * 3600_000).toISOString(),
    flag_reason: 'waiting for Soulseek: the people who had it are busy and their queue has not reached us yet; 3 more looks, one every 6 h' },
    candidates: [], catalog: null, track: null, rejection: null }
  render(<DownloadPage live={makeLive([parked])} />)
  const shelf = screen.getByRole('region', { name: 'Waiting for a copy' })
  expect(shelf).toHaveTextContent('No copy of this one yet')
  expect(shelf).not.toHaveTextContent(/online/)
})

describe('Try now on a waiting row', () => {
  const waitingRow = (over: Partial<Request> = {}): Bundle => ({
    request: { ...baseRequest, id: 9, state: 'queued', error_message: null, attempts: 2, query_title: 'Waiting Track',
      retry_after: '2099-01-01T00:00:00+00:00',
      flag_reason: 'waiting for Soulseek: nobody sharing it came online; 3 more looks, one every 6 h', ...over },
    candidates: [], catalog: null, track: null, rejection: null,
  })

  it('calls the try-now route and refreshes, and the redrawn row has lost its wait', async () => {
    vi.mocked(api.tryNow).mockResolvedValueOnce({ ...baseRequest, id: 9, state: 'queued', retry_after: null } as any)
    const refresh = vi.fn(async () => undefined)
    const { rerender } = render(<DownloadPage live={makeLive([waitingRow()], { refresh })} />)
    expect(screen.getByText('Waiting for a copy · 1')).toBeInTheDocument()
    expect(screen.getByText(/^Waiting · /)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Try now' }))
    expect(api.tryNow).toHaveBeenCalledWith(9)
    expect(api.retry).not.toHaveBeenCalled()
    await waitFor(() => expect(refresh).toHaveBeenCalled())
    // What the refresh brings back: the same row, due now.
    rerender(<DownloadPage live={makeLive([waitingRow({ retry_after: null })], { refresh })} />)
    expect(screen.queryByText(/^Waiting · /)).not.toBeInTheDocument()
    expect(screen.getByText('Up next')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Try now' })).not.toBeInTheDocument()
    expect(screen.queryByText('Waiting for a copy · 1')).not.toBeInTheDocument()
  })

  it('stays quiet when the wait had already ended on its own, and refreshes instead', async () => {
    vi.mocked(api.tryNow).mockRejectedValueOnce(new ApiError(400, 'request 9 is identifying and not waiting; nothing to skip'))
    const refresh = vi.fn(async () => undefined)
    render(<DownloadPage live={makeLive([waitingRow()], { refresh })} />)
    fireEvent.click(screen.getByRole('button', { name: 'Try now' }))
    await waitFor(() => expect(refresh).toHaveBeenCalled())
    expect(screen.queryByText(/nothing to skip/)).not.toBeInTheDocument()
  })

  it('still reports a real failure', async () => {
    vi.mocked(api.tryNow).mockRejectedValueOnce(new ApiError(500, 'Something broke.'))
    render(<DownloadPage live={makeLive([waitingRow()])} />)
    fireEvent.click(screen.getByRole('button', { name: 'Try now' }))
    await waitFor(() => expect(screen.getByText('Something broke.')).toBeInTheDocument())
  })
})

it('hides the zero-count chips and "Remove these 0" when nothing is running, and shows the welcome card instead', () => {
  render(<DownloadPage live={makeLive([mk(1, 'done'), mk(2, 'not_found')])} />)
  expect(screen.queryByRole('radio', { name: /^Searching/ })).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: /Remove these/ })).not.toBeInTheDocument()
  expect(screen.getByText('Nothing downloading yet')).toBeInTheDocument()
  // History has rows, so its bar is still there
  fireEvent.click(screen.getByRole('tab', { name: 'History' }))
  expect(screen.getByRole('radio', { name: /^All/ })).toBeInTheDocument()
})

describe('the folded "up next" line', () => {
  it('folds the rows that have not started into one line, with Show and Stop all, and lets a row back out when it starts', async () => {
    const cancel = vi.spyOn(api, 'cancel').mockResolvedValue({} as Request)
    const { rerender } = render(<DownloadPage live={makeLive([mk(1, 'queued'), mk(2, 'queued'), mk(3, 'queued'), mk(4, 'fetching')])} />)
    expect(screen.getByText(/Track 4$/)).toBeInTheDocument()
    expect(screen.queryByText(/Track 1$/)).not.toBeInTheDocument()
    expect(screen.getByText('3 more up next')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Show' }))
    expect(screen.getByText(/Track 1$/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Hide' }))
    expect(screen.queryByText(/Track 1$/)).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Stop all' }))
    await waitFor(() => expect(cancel).toHaveBeenCalledTimes(3))
    expect(cancel.mock.calls.map(c => c[0]).sort()).toEqual([1, 2, 3])

    // Track 1 starts: it is a row again, and the line counts the two still waiting.
    rerender(<DownloadPage live={makeLive([mk(1, 'fetching'), mk(2, 'queued'), mk(3, 'queued'), mk(4, 'fetching')])} />)
    expect(screen.getByText(/Track 1$/)).toBeInTheDocument()
    expect(screen.getByText('2 more up next')).toBeInTheDocument()
    cancel.mockRestore()
  })

  it('leaves a lone unstarted track as a row, and never folds History', () => {
    render(<DownloadPage live={makeLive([mk(1, 'queued'), mk(2, 'fetching')])} />)
    expect(screen.getByText(/Track 1$/)).toBeInTheDocument()
    expect(screen.queryByText(/more up next/)).not.toBeInTheDocument()
  })
})

it('closes the fold when it goes, so the next one comes back folded', () => {
  const { rerender } = render(<DownloadPage live={makeLive([mk(1, 'queued'), mk(2, 'queued'), mk(4, 'fetching')])} />)
  fireEvent.click(screen.getByRole('button', { name: 'Show' }))
  expect(screen.getByText(/Track 1$/)).toBeInTheDocument()
  rerender(<DownloadPage live={makeLive([mk(1, 'fetching'), mk(2, 'queued'), mk(4, 'fetching')])} />)
  expect(screen.queryByText(/more up next/)).not.toBeInTheDocument()
  rerender(<DownloadPage live={makeLive([mk(1, 'fetching'), mk(2, 'queued'), mk(3, 'queued'), mk(4, 'fetching')])} />)
  expect(screen.getByText('2 more up next')).toBeInTheDocument()
  expect(screen.queryByText(/Track 2$/)).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Show' })).toBeInTheDocument()
})

const heldRow = (listened = false): Bundle => ({ ...mk(31, 'rejected'), picked: { filename: 'a.flac', folder: 'f', extension: 'flac',
  size: 1, length_s: 348, sample_rate: 44100, bit_depth: 16,
  held: { rejection_id: 5, warnings: ['quality'], listened, audio: '/api/rejections/5/audio' } } })

it('unlocks Keep it anyway after three seconds of a picked file, and tells the server before keeping it', async () => {
  const heard = vi.spyOn(api, 'heardHeld').mockResolvedValue(undefined as never)
  const accept = vi.mocked(api.accept).mockReset().mockResolvedValue(undefined as never)
  let el!: HTMLAudioElement
  withStubbedPlayer(() => {
    const { container } = render(<DownloadPage live={makeLive([heldRow()])} />)
    el = container.querySelector('audio')!
    const keep = () => screen.getByRole('button', { name: /Keep it anyway/ })
    expect(keep()).toBeDisabled()
    expect(screen.getByText('Listen to the file first, then you can keep it.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Discard file' })).toBeEnabled()
    fireEvent.click(container.querySelector('.compare .play, .compare button')!)
    expect(el.src).toContain('/api/rejections/5/audio')
    for (const at of [0.5, 1, 1.5, 2, 2.5]) tick(el, at, 348)
    tick(el, 200, 348)
    expect(keep()).toBeDisabled()          // a jump is not listening
    tick(el, 200.25, 348)
    tick(el, 200.25, 348)
    expect(keep()).toBeDisabled()          // nor is a stall
    tick(el, 200.75, 348)
    expect(keep()).toBeEnabled()
    expect(heard).toHaveBeenCalledWith(31, 5, 3.25)
    fireEvent.click(keep())
  })
  await waitFor(() => expect(accept).toHaveBeenCalledWith(31))
  expect(heard.mock.invocationCallOrder.at(-1)).toBeLessThan(accept.mock.invocationCallOrder[0])
  heard.mockRestore()
})

it('keeps a file already listened to at once, and discards one never played', async () => {
  const heard = vi.spyOn(api, 'heardHeld').mockResolvedValue(undefined as never)
  const discard = vi.spyOn(api, 'discardHeld').mockResolvedValue(undefined as never)
  const { unmount } = render(<DownloadPage live={makeLive([heldRow(true)])} />)
  expect(screen.getByRole('button', { name: /Keep it anyway/ })).toBeEnabled()
  unmount()
  render(<DownloadPage live={makeLive([heldRow()])} />)
  fireEvent.click(screen.getByRole('button', { name: 'Discard file' }))
  await waitFor(() => expect(discard).toHaveBeenCalledWith(31, 5))
  expect(heard).not.toHaveBeenCalled()
  heard.mockRestore(); discard.mockRestore()
})

it('asks for another listen when keeping finds a new warning', async () => {
  const accept = vi.mocked(api.accept).mockReset()
    .mockRejectedValue(new ApiError(400, 'There is a new warning about this file. Listen to it again, then decide.'))
  const { rerender } = render(<DownloadPage live={makeLive([heldRow(true)])} />)
  fireEvent.click(screen.getByRole('button', { name: /Keep it anyway/ }))
  await waitFor(() => expect(accept).toHaveBeenCalledWith(31))
  expect(await screen.findByText(/There is a new warning about this file/)).toBeInTheDocument()
  const again = heldRow()
  again.picked!.held!.warnings = ['quality', 'different_recording']
  rerender(<DownloadPage live={makeLive([again])} />)
  expect(screen.getByRole('button', { name: /Keep it anyway/ })).toBeDisabled()
  expect(screen.getByText('There is a new warning. Listen again, then decide.')).toBeInTheDocument()
})

it('leaves a file that is waiting for an answer out of every removal', async () => {
  const remove = vi.mocked(api.removeRequests).mockReset().mockResolvedValue({ removed: [1], skipped: [] })
  const { rerender } = render(<DownloadPage live={makeLive([mk(1, 'queued'), mk(31, 'fetching')])} />)
  fireEvent.click(screen.getByRole('button', { name: /Remove these/ }))
  rerender(<DownloadPage live={makeLive([mk(1, 'queued'), heldRow()])} />)
  fireEvent.click(within(screen.getByRole('group', { name: 'Confirm removal' })).getByRole('button', { name: /^Remove/ }))
  await waitFor(() => expect(remove).toHaveBeenCalledWith([1]))
})

it('puts a search in place of the list, and searches again for a pick that failed', async () => {
  const search = vi.spyOn(api, 'search').mockResolvedValue({ status: 'no_results', results: [], total: 0, hidden_formats: 0, hidden_unsuitable: 0 })
  const failed: Bundle = { ...mk(32, 'error'), picked: { ...heldRow().picked!, held: null } }
  render(<DownloadPage live={makeLive([failed])} />)
  fireEvent.click(screen.getByRole('tab', { name: /^Failed/ }))
  fireEvent.click(screen.getByRole('button', { name: 'Search again' }))
  expect(await screen.findByRole('heading', { name: /Nothing found for/ })).toBeInTheDocument()
  expect(search.mock.calls[0][0]).toBe('Artist Track 32')
  expect(screen.queryByRole('tab', { name: 'History' })).not.toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Close' }))
  expect(screen.getByRole('tab', { name: 'History' })).toBeInTheDocument()
  search.mockRestore()
})

it('shows where a held file stands when discarding it fails, so its row can be removed', async () => {
  const discard = vi.spyOn(api, 'discardHeld').mockRejectedValue(new ApiError(400, "This file isn't here any more. Search again to pick a copy."))
  const refresh = vi.fn(async () => undefined)
  const live = { ...makeLive([heldRow()]), refresh } as ReturnType<typeof makeLive>
  const { rerender } = render(<DownloadPage live={live} />)
  fireEvent.click(screen.getByRole('button', { name: 'Discard file' }))
  expect(await screen.findByText(/This file isn't here any more/)).toBeInTheDocument()
  expect(refresh).toHaveBeenCalled()
  rerender(<DownloadPage live={makeLive([{ ...heldRow(), picked: { ...heldRow().picked!, held: null } }])} />)
  fireEvent.click(screen.getByRole('tab', { name: /^Failed/ }))
  expect(screen.getByRole('button', { name: 'Remove' })).toBeInTheDocument()
  discard.mockRestore()
})

describe('the focus after deciding on a held file', () => {
  const other = { ...heldRow(), request: { ...heldRow().request, id: 30, query_title: 'Track 30' }, picked: { ...heldRow().picked!, held: { ...heldRow().picked!.held!, rejection_id: 4 } } }
  const press = (n = 0) => { const b = screen.getAllByRole('button', { name: 'Discard file' })[n]; b.focus(); fireEvent.click(b) }
  const plays = () => screen.getAllByRole('button', { name: /^Play/ })
  beforeEach(() => { vi.spyOn(api, 'discardHeld').mockResolvedValue(undefined as never) })
  it('goes to the next file that waits, then to the tab', async () => {
    const { rerender } = render(<DownloadPage live={makeLive([heldRow(), other])} />)
    press()
    await waitFor(() => expect(api.discardHeld).toHaveBeenCalled())
    rerender(<DownloadPage live={makeLive([other])} />)
    expect(plays()[0]).toHaveFocus()
    press()
    await act(async () => undefined)
    rerender(<DownloadPage live={makeLive([])} />)
    expect(screen.getByRole('tab', { name: 'Downloads' })).toHaveFocus()
  })
  it('goes to Play when a new warning asks for another listen', async () => {
    vi.mocked(api.accept).mockReset().mockRejectedValue(new ApiError(400, 'There is a new warning about this file. Listen to it again, then decide.'))
    const { rerender } = render(<DownloadPage live={makeLive([heldRow(true)])} />)
    const keep = screen.getByRole('button', { name: /Keep it anyway/ }); keep.focus(); fireEvent.click(keep)
    await screen.findByText(/There is a new warning about/)
    const again = heldRow(); again.picked!.held!.warnings = ['quality', 'different_recording']
    rerender(<DownloadPage live={makeLive([again])} />)
    expect(plays().at(-1)).toHaveFocus()
  })
  it('stays where the person moved it', async () => {
    const { rerender } = render(<DownloadPage live={makeLive([heldRow(), other])} />)
    press()
    await act(async () => undefined)
    const field = screen.getByLabelText('Paste a link or type a track name'); field.focus()
    rerender(<DownloadPage live={makeLive([other])} />)
    expect(field).toHaveFocus()
  })
})
