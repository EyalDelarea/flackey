import { act, render, screen, fireEvent, waitFor, within } from '@testing-library/react'
import App from './App'
import { api } from './api'
import type { AppSettings, Health, Stats } from './api'

vi.mock('qrcode', () => ({ default: { toDataURL: vi.fn(async () => 'data:image/png;base64,AAA') } }))

class FakeEventSource {
  static last: FakeEventSource | null = null
  onopen: (() => void) | null = null
  handlers: Record<string, (e: { data: string }) => void> = {}
  addEventListener(name: string, fn: (e: { data: string }) => void) { this.handlers[name] = fn }
  emit(name: string, data: unknown) { this.handlers[name]?.({ data: JSON.stringify(data) }) }
  close() { /* no-op */ }
  constructor(_url: string) { FakeEventSource.last = this }
}

const settings: AppSettings = { library_root: '/lib', data_dir: '/data', version: '0.1.0',
  telegram_configured: true, log_path: '/data/flackey.log' }
const stats: Stats = { tracks: 0, bytes: 0, playlists: 0, rejections: 0, library_root: '/lib',
  playlist_dir: '/lib/Playlists', requests_by_state: {} }
const health = (over: Partial<Health> = {}): Health => ({ ok: true, version: '0.1.0',
  telegram_authorized: false, worker_running: false, setup_done: true, source_enabled: true,
  telegram_configured: true, lossless: { enabled: false, provider: null, fpcalc: true, attempts_24h: {}, raw_mb: 0 },
  ...over })

beforeEach(() => {
  vi.stubGlobal('EventSource', FakeEventSource)
  vi.spyOn(api, 'queue').mockResolvedValue([])
  vi.spyOn(api, 'settings').mockResolvedValue(settings)
  vi.spyOn(api, 'playlists').mockResolvedValue([])
  vi.spyOn(api, 'stats').mockResolvedValue(stats)
  vi.spyOn(api, 'qrStart').mockResolvedValue({ id: 'q1', url: 'tg://x', expires_at: '2999-01-01T00:00:00+00:00' })
  vi.spyOn(api, 'qrState').mockResolvedValue({ state: 'waiting' })
  vi.spyOn(api, 'telemetry').mockResolvedValue({ available: false, enabled: false })
  vi.spyOn(api, 'update').mockResolvedValue({ ok: true, current: '0.1.0', newer: false, available: false,
    latest: '0.1.0', url: null, release_url: null, size: null, size_label: null, published_at: null,
    published_date: null, prerelease: false })
})

/** Signed out, so the sidebar offers Reconnect: the shortest way into setup step 2 from the main screen.
    A copy that never had keys calls the same button "Set up". */
async function reconnect(over: Partial<Health> = {}) {
  vi.spyOn(api, 'health').mockResolvedValue(health(over))
  render(<App />)
  const label = over.telegram_configured === false ? 'Set up' : 'Reconnect'
  fireEvent.click(await screen.findByRole('button', { name: label }))
  await screen.findByText('Telegram')
}

describe('the sidebar after a Reconnect sign-in', () => {
  it('turns the overall indicator green as soon as sign-in lands', async () => {
    vi.spyOn(api, 'health').mockResolvedValue(health({ source_enabled: false, telegram_authorized: false }))
    render(<App />)
    expect(await screen.findByText('Not connected')).toBeInTheDocument()

    const es = FakeEventSource.last!
    es.emit('status', { telegram_authorized: true, source_enabled: true, worker_running: false, setup_done: true })
    await waitFor(() => expect(screen.getByText('Connected')).toBeInTheDocument())
    expect(screen.queryByText('Not connected')).not.toBeInTheDocument()
  })

  it('refetches health on the way out of the wizard, so an old event shape cannot strand it', async () => {
    vi.spyOn(api, 'telegramStatus').mockResolvedValue({ authorized: false, configured: true, phone_masked: null })
    await reconnect()
    const health_ = vi.mocked(api.health)
    const before = health_.mock.calls.length

    health_.mockResolvedValue(health({ telegram_authorized: true, source_enabled: true }))
    FakeEventSource.last!.emit('status', { telegram_authorized: true })
    await waitFor(() => expect(health_.mock.calls.length).toBe(before + 1))
    await waitFor(() => expect(screen.getByText('Connected')).toBeInTheDocument())
  })
})

describe('reconnect and a live Soulseek connection', () => {
  it('never claims Soulseek was skipped, since reconnect only re-runs the Telegram step', async () => {
    vi.spyOn(api, 'telegramStatus').mockResolvedValue({ authorized: false, configured: true, phone_masked: null })
    vi.spyOn(api, 'skipTelegram').mockResolvedValue({ source_enabled: false })
    await reconnect({ lossless: { enabled: true, provider: { name: 'slskd', status: 'ok', username: 'dj' }, fpcalc: true, attempts_24h: {}, raw_mb: 0 } })

    fireEvent.click(screen.getByText('Skip for now'))   // skips Telegram, legitimately -- the Soulseek step never opens
    await screen.findByText("You're set")   // not "Almost set" -- Soulseek is actually connected
    expect(screen.queryByText('Connect a source')).not.toBeInTheDocument()
    const soulseekStep = [...document.querySelectorAll('.step')].find(el => el.textContent?.includes('Soulseek'))
    expect(soulseekStep).not.toHaveClass('skipped')
  })
})

describe('the music drive banner', () => {
  it('stays up while the drive is unplugged, with no dismiss, and goes when it is back', async () => {
    vi.spyOn(api, 'health').mockResolvedValue(health({ telegram_authorized: true,
      library_drive: { connected: false, name: 'WD', waiting: 2 } }))
    render(<App />)
    const text = "Your music drive (WD) isn't connected. 2 tracks are waiting and will be filed when you plug it in."
    const banner = (await screen.findByText(text)).closest('.banner') as HTMLElement
    expect(banner).toHaveClass('amber')
    expect(within(banner).queryByRole('button')).not.toBeInTheDocument()

    act(() => FakeEventSource.last!.emit('status', { library_drive: { connected: false, name: 'WD', waiting: 3 } }))
    expect(await screen.findByText(/3 tracks are waiting/)).toBeInTheDocument()
    act(() => FakeEventSource.last!.emit('status', { library_drive: { connected: true, name: null, waiting: 0 } }))
    await waitFor(() => expect(screen.queryByText(/music drive/)).not.toBeInTheDocument())
  })
})

describe('the Telegram banner', () => {
  it('says only the Deezer bot is paused, and that Soulseek keeps going, while Telegram is signed out', async () => {
    vi.spyOn(api, 'health').mockResolvedValue(health({ telegram_authorized: false, source_enabled: true }))
    render(<App />)
    const banner = (await screen.findByText(/Deezer \(through Telegram\) paused/)).closest('.banner') as HTMLElement
    expect(banner).toHaveClass('amber')
    expect(banner).toHaveTextContent('Telegram is signed out')
    expect(banner).toHaveTextContent('Soulseek keeps downloading')
    expect(banner).not.toHaveTextContent('keep digging')   // the old line said downloads waited on Telegram
    expect(screen.getAllByText(/Deezer \(through Telegram\) paused/)).toHaveLength(1)
    fireEvent.click(within(banner).getByRole('button', { name: 'Reconnect' }))
    expect(await screen.findByText('Scan with the Telegram app on your phone')).toBeInTheDocument()
  })

  it('says Telegram could not be reached, not that it signed out, when it never answered', async () => {
    vi.spyOn(api, 'health').mockResolvedValue(health({ telegram_authorized: false, telegram_unreachable: true, source_enabled: true }))
    render(<App />)
    const banner = (await screen.findByText(/Deezer \(through Telegram\) paused/)).closest('.banner') as HTMLElement
    expect(banner).toHaveTextContent("can't reach Telegram")
    expect(banner).not.toHaveTextContent('signed out')
    expect(banner).toHaveTextContent('Soulseek keeps downloading')
    expect(within(banner).getByRole('button', { name: 'Reconnect' })).toBeInTheDocument()
  })

  it('stays away when the bot is switched off, since nothing then needs Telegram', async () => {
    vi.spyOn(api, 'health').mockResolvedValue(health({ telegram_authorized: false, source_enabled: false }))
    render(<App />)
    await screen.findByText('Not connected')
    expect(screen.queryByText(/Deezer \(through Telegram\) paused/)).not.toBeInTheDocument()
  })

  it('says nothing about Telegram when it was never set up and the bot is off, and Settings says "Not set up"', async () => {
    vi.spyOn(api, 'health').mockResolvedValue(health({ telegram_authorized: false, telegram_configured: false,
      source_enabled: false, lossless: { enabled: true, provider: { name: 'slskd', status: 'ok', username: 'dj' }, fpcalc: true, attempts_24h: {}, raw_mb: 0 } }))
    vi.spyOn(api, 'telegramStatus').mockResolvedValue({ authorized: false, configured: false, phone_masked: null })
    render(<App />)
    // Soulseek alone is a working source, so the sidebar is green rather than pointing at Settings.
    await screen.findByText('Connected')
    expect(screen.queryByText('Not connected')).not.toBeInTheDocument()
    expect(screen.queryByText(/Deezer \(through Telegram\) paused/)).not.toBeInTheDocument()
    // Where the sidebar's dot leads: the account that was never made reads as such, with no sign-out in it.
    fireEvent.click(screen.getByRole('button', { name: /Settings/ }))
    const row = (await screen.findByText('Not set up')).closest('.srow') as HTMLElement
    expect(within(row).getByRole('button', { name: 'Set up' })).toBeInTheDocument()
    expect(screen.queryByText(/signed out/i)).not.toBeInTheDocument()
    expect(within(row).queryByRole('button', { name: 'Reconnect' })).not.toBeInTheDocument()   // Soulseek's has one
    fireEvent.click(within(row).getByRole('button', { name: 'Set up' }))
    expect(await screen.findByText(/needs Telegram API keys/)).toBeInTheDocument()
  })

  it('names the missing setup, not a sign-out, when the bot is on but Telegram was never set up', async () => {
    vi.spyOn(api, 'health').mockResolvedValue(health({ telegram_authorized: false, telegram_configured: false, source_enabled: true }))
    vi.spyOn(api, 'telegramStatus').mockResolvedValue({ authorized: false, configured: false, phone_masked: null })
    render(<App />)
    const banner = (await screen.findByText(/Deezer \(through Telegram\) paused/)).closest('.banner') as HTMLElement
    expect(banner).toHaveTextContent("Telegram isn't set up")
    expect(banner).toHaveTextContent('set it up to get')
    expect(banner).not.toHaveTextContent('signed out')
    expect(within(banner).queryByRole('button', { name: 'Reconnect' })).not.toBeInTheDocument()
    fireEvent.click(within(banner).getByRole('button', { name: 'Set up' }))
    expect(await screen.findByText(/needs Telegram API keys/)).toBeInTheDocument()
  })

  it('stays away while Telegram is signed in', async () => {
    vi.spyOn(api, 'health').mockResolvedValue(health({ telegram_authorized: true, source_enabled: true }))
    render(<App />)
    await screen.findByText('Connected')
    expect(screen.queryByText(/Deezer \(through Telegram\) paused/)).not.toBeInTheDocument()
  })
})

describe('the update banner', () => {
  const availableUpdate = async () => {
    vi.spyOn(api, 'health').mockResolvedValue(health({ telegram_authorized: true }))
    vi.spyOn(api, 'update').mockResolvedValue({ ok: true, current: '0.1.2', newer: true, available: true,
      latest: '0.1.3', url: 'https://example.test/Flackey.pkg', release_url: 'https://example.test/releases/v0.1.3',
      size: 12345678, size_label: '12.3 MB', published_at: '2026-09-17T10:38:25Z', published_date: '2026-09-17',
      prerelease: false })
  }

  it('points at the row that can actually do something about it', async () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null)
    await availableUpdate()
    render(<App />)
    fireEvent.click(await screen.findByText('Update'))
    // Settings, where the progress is shown -- not a window the webview would silently drop.
    await screen.findByText('Check for updates automatically')
    expect(open).not.toHaveBeenCalled()
  })

  it('can be waved away, and leaves the sidebar dot behind when it is', async () => {
    await availableUpdate()
    render(<App />)
    await screen.findByText('Flackey 0.1.3 is available.')
    expect(document.querySelector('.nav-badge')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }))
    await waitFor(() => expect(screen.queryByText('Flackey 0.1.3 is available.')).not.toBeInTheDocument())
    expect(document.querySelector('.nav-badge')).toBeInTheDocument()
  })

  it('stays away for a dismissed version while the app is open, and returns for a newer one or the next launch', async () => {
    vi.useFakeTimers()
    try {
      const day = () => act(async () => { await vi.advanceTimersByTimeAsync(24 * 3600_000) })
      await availableUpdate()
      const save = vi.spyOn(api, 'saveSettings')
      const first = render(<App />)
      await vi.waitFor(() => expect(screen.getByText('Flackey 0.1.3 is available.')).toBeInTheDocument())
      fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }))
      await day()
      expect(api.update).toHaveBeenCalledTimes(2)          // the daily check found the same version again
      expect(screen.queryByText(/is available/)).not.toBeInTheDocument()
      const found = await api.update('auto')
      vi.mocked(api.update).mockResolvedValue({ ...found, latest: '0.1.4' })
      await day()
      expect(screen.getByText('Flackey 0.1.4 is available.')).toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }))
      expect(save).not.toHaveBeenCalled()
      first.unmount()
      render(<App />)
      await vi.waitFor(() => expect(screen.getByText('Flackey 0.1.4 is available.')).toBeInTheDocument())
    } finally {
      vi.useRealTimers()
    }
  })

  it('follows the download once one is running', async () => {
    await availableUpdate()
    render(<App />)
    await screen.findByText('Flackey 0.1.3 is available.')
    FakeEventSource.last?.emit('status', { update_download: { state: 'downloading', percent: 37,
      received: 4_500_000, total: 12_345_678, version: '0.1.3', path: null, error: null } })
    await screen.findByText('Downloading Flackey 0.1.3… 37%')
  })

  it('stays silent when automatic checks are off', async () => {
    vi.spyOn(api, 'health').mockResolvedValue(health({ telegram_authorized: true }))
    vi.spyOn(api, 'settings').mockResolvedValue({ ...settings, auto_update_check: false })
    // Resolved rather than left to call through: an unmocked spy would reach the real fetch, and a
    // `not.toHaveBeenCalled()` would never notice it had.
    const check = vi.spyOn(api, 'update').mockResolvedValue({ ok: true, current: '0.1.2', newer: true,
      available: true, latest: '0.1.3', url: 'https://example.test/Flackey.pkg', release_url: null,
      size: null, size_label: null, published_at: null, published_date: null, prerelease: false })
    render(<App />)
    await screen.findByText('Nothing downloading yet')
    expect(check).not.toHaveBeenCalled()
    expect(document.querySelector('.nav-badge')).not.toBeInTheDocument()
  })

  it('stays quiet when a newer version exists but has no installer yet', async () => {
    vi.spyOn(api, 'health').mockResolvedValue(health({ telegram_authorized: true }))
    vi.spyOn(api, 'update').mockResolvedValue({ ok: true, current: '0.1.2', newer: true, available: false,
      latest: '0.1.3', url: null, release_url: 'https://example.test/releases/v0.1.3', size: null,
      size_label: null, published_at: '2026-09-17T10:38:25Z', published_date: '2026-09-17', prerelease: false })
    render(<App />)
    await screen.findByText('Download')   // the sidebar/tab label, proof the main screen rendered
    expect(screen.queryByText(/is available/)).not.toBeInTheDocument()
  })

  it('never checks when the owner turned auto-update checks off', async () => {
    const updateSpy = vi.spyOn(api, 'update')
    vi.spyOn(api, 'health').mockResolvedValue(health({ telegram_authorized: true }))
    vi.spyOn(api, 'settings').mockResolvedValue({ ...settings, auto_update_check: false })
    render(<App />)
    await screen.findByText('Download')
    expect(updateSpy).not.toHaveBeenCalled()
  })
})

describe('the setup hint on the Telegram step', () => {
  it('is absent while the step is still asking for API keys', async () => {
    vi.spyOn(api, 'telegramStatus').mockResolvedValue({ authorized: false, configured: false, phone_masked: null })
    await reconnect({ telegram_configured: false })
    await screen.findByText(/needs Telegram API keys/)
    expect(screen.queryByText('Waiting for Telegram…')).not.toBeInTheDocument()
  })

  it('opens from the Settings row, and re-reads health on the way back out', async () => {
    vi.spyOn(api, 'telegramStatus').mockResolvedValue({ authorized: false, configured: false, phone_masked: null })
    vi.spyOn(api, 'health').mockResolvedValue(health({ telegram_configured: false, source_enabled: false }))
    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: /Settings/ }))
    fireEvent.click(await screen.findByRole('button', { name: 'Set up' }))
    await screen.findByText(/needs Telegram API keys/)
    // Keys saved in the step and then backed out of: only a fresh health read says Telegram is set up now.
    const before = vi.mocked(api.health).mock.calls.length
    fireEvent.click(screen.getByRole('button', { name: 'Back' }))
    await waitFor(() => expect(vi.mocked(api.health).mock.calls.length).toBe(before + 1))
  })

  it('is there once the copy has keys and the step is the sign-in', async () => {
    vi.spyOn(api, 'telegramStatus').mockResolvedValue({ authorized: false, configured: true, phone_masked: null })
    await reconnect({ telegram_configured: true })
    expect(await screen.findByText('Waiting for Telegram…')).toBeInTheDocument()
  })
})

describe('the record in first-run setup', () => {
  const steps = () => [...document.querySelectorAll('.step')].map(e => e.className.replace('step ', ''))

  it('lights once on arrival, stays beside the steps, and is already lit on the way Back', async () => {
    vi.spyOn(api, 'health').mockResolvedValue(health({ setup_done: false }))
    vi.spyOn(api, 'pickFolderAvailable').mockResolvedValue({ available: false })
    vi.spyOn(api, 'saveSettings').mockResolvedValue(settings)
    render(<App />)
    const start = await screen.findByText('Get started')
    expect(document.querySelector('.record-light video')).toBeInTheDocument()
    fireEvent.click(start)
    expect(await screen.findByRole('heading', { name: 'Where should your music live?' })).toBeInTheDocument()
    expect(document.querySelector('.setup')).toHaveClass('lit', 'at-1')
    expect(steps()).toEqual(['cur', 'next', 'next', 'next', 'next'])
    fireEvent.click(await screen.findByRole('button', { name: 'Continue' }))
    expect(await screen.findByRole('heading', { name: 'Choose a file format' })).toBeInTheDocument()
    expect(document.querySelector('.setup')).toHaveClass('lit', 'at-2')
    expect(steps()).toEqual(['done', 'cur', 'next', 'next', 'next'])
    fireEvent.click(screen.getByRole('button', { name: 'Back' }))
    fireEvent.click(screen.getByRole('button', { name: 'Back' }))
    expect(await screen.findByText('Get started')).toBeInTheDocument()
    expect(document.querySelector('.record-light img')).toBeInTheDocument()
    expect(document.querySelector('video')).toBeNull()
  })

  it('is not there when Reconnect opens a step, nor once setup is done', async () => {
    vi.spyOn(api, 'telegramStatus').mockResolvedValue({ authorized: false, configured: true, phone_masked: null })
    vi.spyOn(api, 'health').mockResolvedValue(health())
    render(<App />)
    const button = await screen.findByRole('button', { name: 'Reconnect' })
    expect(document.querySelector('.record-light')).toBeNull()
    fireEvent.click(button)
    expect(await screen.findByText('Welcome to Flackey')).toBeInTheDocument()
    expect(document.querySelector('.record-light, .setup-sheet, .setup-dim')).toBeNull()
  })
})

describe('the usage-stats setup funnel', () => {
  it('posts welcome completed, then folder shown and completed with a time bucket', async () => {
    vi.spyOn(api, 'health').mockResolvedValue(health({ setup_done: false }))
    vi.spyOn(api, 'telemetry').mockResolvedValue({ available: false, enabled: false })
    vi.spyOn(api, 'pickFolderAvailable').mockResolvedValue({ available: false })
    vi.spyOn(api, 'saveSettings').mockResolvedValue(settings)
    const ui = vi.spyOn(api, 'telemetryUi').mockResolvedValue({ ok: true })
    render(<App />)
    fireEvent.click(await screen.findByText('Get started'))
    fireEvent.click(await screen.findByRole('button', { name: 'Continue' }))
    await waitFor(() => expect(ui).toHaveBeenCalledWith('setup_step', { step: 'folder', action: 'completed', time_on_step: '<1s' }))
    await waitFor(() => expect(ui).toHaveBeenCalledTimes(5))
    const calls = ui.mock.calls.map(([, f]) => `${f.step}:${f.action}`)
    expect(calls).toEqual(['welcome:shown', 'welcome:completed', 'folder:shown', 'folder:completed', 'format:shown'])
    for (const [, f] of ui.mock.calls) expect(Object.keys(f).every(k => ['step', 'action', 'time_on_step'].includes(k))).toBe(true)
  })

  it('still posts welcome completed when Get started is clicked before the step effect has run', async () => {
    vi.spyOn(api, 'health').mockResolvedValue(health({ setup_done: false }))
    vi.spyOn(api, 'telemetry').mockResolvedValue({ available: false, enabled: false })
    vi.spyOn(api, 'pickFolderAvailable').mockResolvedValue({ available: false })
    const ui = vi.spyOn(api, 'telemetryUi').mockResolvedValue({ ok: true })
    // Click from a MutationObserver: it fires in the microtask right after React commits the welcome
    // screen, before React's passive effects (the funnel's step tracking) get their turn.
    let clicked = false
    const mo = new MutationObserver(() => {
      const b = !clicked && screen.queryByText('Get started')
      if (b) { clicked = true; fireEvent.click(b) }
    })
    mo.observe(document.body, { childList: true, subtree: true })
    render(<App />)
    await screen.findByRole('button', { name: 'Continue' })
    mo.disconnect()
    await waitFor(() => expect(ui.mock.calls.map(([, f]) => `${f.step}:${f.action}`))
      .toEqual(['welcome:shown', 'welcome:completed', 'folder:shown']))
  })
})

describe('the one-time usage-stats question for an owner who set up before Welcome asked', () => {
  const off = { available: true, enabled: false, mode: 'on' as const, collector: null, sending: false, id_prefix: null,
    opted_in: null, pending_delete: false, last_delete_confirmed: null, last_send: null, interval_s: 60 }
  /** The server's side: `asked` flips once any answer lands, exactly as /api/telemetry/asked and the PUT do. */
  function server(start: Partial<typeof off> & { asked?: boolean } = {}) {
    let t = { ...off, asked: false, ...start }
    vi.spyOn(api, 'telemetry').mockImplementation(async () => t)
    const asked = vi.spyOn(api, 'telemetryAsked').mockImplementation(async () => (t = { ...t, asked: true }))
    const put = vi.spyOn(api, 'setTelemetry').mockImplementation(async on => (t = { ...t, enabled: on, asked: true }))
    return { asked, put }
  }

  it('asks with the same wording, a Share button and a separate Not now, without blocking the app', async () => {
    server()
    vi.spyOn(api, 'health').mockResolvedValue(health())
    render(<App />)
    expect(await screen.findByText('Hey! Eyal here 👋')).toBeInTheDocument()
    expect(screen.getByText(/no song names, links or files, just short facts like “a Soulseek search found nothing”/)).toBeInTheDocument()
    expect(screen.getByText(/If you’re OK with it, please opt in\./)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Privacy page' })).toHaveAttribute('href', 'https://eyaldelarea.github.io/flackey/privacy.html')
    expect(screen.getByText('You can change this any time in Settings › Privacy.')).toBeInTheDocument()
    expect(screen.getByText('My stats server never stores your IP address.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Share usage stats' })).toHaveClass('btn-primary')
    expect(screen.getByRole('button', { name: 'Not now' })).toHaveClass('btn-secondary')
    expect(screen.queryByRole('radio')).not.toBeInTheDocument()       // a click answers at once: nothing to hold
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()      // a card, not a sheet
    expect(screen.getByText('Not connected')).toBeInTheDocument()     // the app is right there behind it
  })

  it('Not now keeps stats off, and the question never comes back', async () => {
    const { asked, put } = server()
    vi.spyOn(api, 'health').mockResolvedValue(health())
    const { unmount } = render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: 'Not now' }))
    expect(screen.queryByText('Hey! Eyal here 👋')).not.toBeInTheDocument()
    expect(asked).toHaveBeenCalledTimes(1)
    expect(put).not.toHaveBeenCalled()
    unmount()
    render(<App />)                                   // the next launch
    await screen.findByText('Not connected')
    await waitFor(() => expect(api.telemetry).toHaveBeenCalledTimes(2))
    expect(screen.queryByText('Hey! Eyal here 👋')).not.toBeInTheDocument()
  })

  it('dismissing it counts as Not now', async () => {
    const { asked, put } = server()
    vi.spyOn(api, 'health').mockResolvedValue(health())
    render(<App />)
    await screen.findByText('Hey! Eyal here 👋')
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }))
    expect(screen.queryByText('Hey! Eyal here 👋')).not.toBeInTheDocument()
    expect(asked).toHaveBeenCalledTimes(1)
    expect(put).not.toHaveBeenCalled()
  })

  it('Share turns on the same setting as Settings > Privacy', async () => {
    const { asked, put } = server()
    vi.spyOn(api, 'health').mockResolvedValue(health())
    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: 'Share usage stats' }))
    expect(screen.queryByText('Hey! Eyal here 👋')).not.toBeInTheDocument()
    await waitFor(() => expect(put).toHaveBeenCalledWith(true))
    expect(asked).not.toHaveBeenCalled()
  })

  it('is not shown when stats are already on, or not available here', async () => {
    server({ enabled: true })
    vi.spyOn(api, 'health').mockResolvedValue(health())
    const { unmount } = render(<App />)
    await waitFor(() => expect(api.telemetry).toHaveBeenCalled())
    await screen.findByText('Not connected')
    expect(screen.queryByText('Hey! Eyal here 👋')).not.toBeInTheDocument()
    unmount()
    server({ available: false })
    render(<App />)
    await waitFor(() => expect(api.telemetry).toHaveBeenCalled())
    expect(screen.queryByText('Hey! Eyal here 👋')).not.toBeInTheDocument()
  })

  /** A new owner on Welcome: `answer` is what they pick on the card first (nothing, for a skip), then Get
   *  started, then setup finishes (the status event the server sends once /api/setup/done lands). */
  async function welcomeThenFinishSetup(answer: 'Share usage stats' | 'Not now' | null) {
    vi.spyOn(api, 'health').mockResolvedValue(health({ setup_done: false }))
    const view = render(<App />)
    await screen.findByRole('radio', { name: 'Not now' })
    if (answer) fireEvent.click(screen.getByRole('radio', { name: answer }))
    fireEvent.click(screen.getByText('Get started'))
    FakeEventSource.last!.emit('status', { telegram_authorized: false, source_enabled: true, worker_running: false, setup_done: true })
    await screen.findByText('Not connected')
    return view
  }

  it('a new owner who skipped it on Welcome is asked once after setup, and dismissing it is final', async () => {
    const { asked, put } = server()
    const { unmount } = await welcomeThenFinishSetup(null)
    expect(asked).not.toHaveBeenCalled()                         // a skip is not an answer
    expect(put).not.toHaveBeenCalled()                           // and turns nothing on
    expect(await screen.findByText('Hey! Eyal here 👋')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Share usage stats' })).toHaveClass('btn-primary')
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }))
    expect(screen.queryByText('Hey! Eyal here 👋')).not.toBeInTheDocument()
    expect(asked).toHaveBeenCalledTimes(1)
    expect(put).not.toHaveBeenCalled()
    unmount()
    vi.mocked(api.health).mockResolvedValue(health())
    render(<App />)                                              // the next launch
    await screen.findByText('Not connected')
    await waitFor(() => expect(vi.mocked(api.telemetry).mock.calls.length).toBeGreaterThanOrEqual(3))
    expect(screen.queryByText('Hey! Eyal here 👋')).not.toBeInTheDocument()
  })

  it('a new owner who skipped it and then picks Not now on the card is never asked again', async () => {
    const { asked, put } = server()
    await welcomeThenFinishSetup(null)
    fireEvent.click(await screen.findByRole('button', { name: 'Not now' }))
    expect(screen.queryByText('Hey! Eyal here 👋')).not.toBeInTheDocument()
    expect(asked).toHaveBeenCalledTimes(1)
    expect(put).not.toHaveBeenCalled()
  })

  it('never follows a new owner out of setup who answered Not now on Welcome', async () => {
    const { asked, put } = server()
    await welcomeThenFinishSetup('Not now')
    expect(asked).toHaveBeenCalledTimes(1)
    expect(put).not.toHaveBeenCalled()
    await waitFor(() => expect(vi.mocked(api.telemetry).mock.calls.length).toBeGreaterThanOrEqual(2))
    expect(screen.queryByText('Hey! Eyal here 👋')).not.toBeInTheDocument()
  })

  it('never follows a new owner out of setup who chose Share on Welcome, and stats are on', async () => {
    const { asked, put } = server()
    await welcomeThenFinishSetup('Share usage stats')
    expect(put).toHaveBeenCalledWith(true)
    expect(asked).not.toHaveBeenCalled()
    await waitFor(() => expect(vi.mocked(api.telemetry).mock.calls.length).toBeGreaterThanOrEqual(2))
    expect(screen.queryByText('Hey! Eyal here 👋')).not.toBeInTheDocument()
  })
})


describe('losing Flackey itself (WEB-9)', () => {
  afterEach(() => { vi.useRealTimers() })

  /** Connected and showing `tab`, then the event stream errors and stays down past the 5 s grace. */
  async function dropStream(tab: string) {
    vi.spyOn(api, 'health').mockResolvedValue(health({ source_enabled: false,
      lossless: { enabled: true, provider: { name: 'soulseek', status: 'ok', username: 'dj' }, fpcalc: true, attempts_24h: {}, raw_mb: 0 } }))
    render(<App />)
    expect(await screen.findByText('Connected')).toBeInTheDocument()
    const es = FakeEventSource.last as FakeEventSource & { onerror?: () => void }
    act(() => { es.onopen?.() })                 // the first update: from here on a drop is a drop
    fireEvent.click(screen.getByRole('button', { name: tab }))
    vi.useFakeTimers()
    act(() => { es.onerror?.() })
    act(() => { vi.advanceTimersByTime(5100) })
    return es
  }

  it.each(['Library', 'Uploads', 'Settings', 'Download'])('says it is reconnecting on %s, not only on Download', async tab => {
    await dropStream(tab)
    expect(screen.getByText(/Reconnecting to Flackey… Last update/)).toBeInTheDocument()
  })

  it('stops the sidebar claiming Connected from a reading that is now stale', async () => {
    await dropStream('Library')
    expect(screen.getByText('Reconnecting…')).toBeInTheDocument()
    expect(screen.queryByText('Connected')).not.toBeInTheDocument()
  })

  it('clears both once the stream is back', async () => {
    const es = await dropStream('Settings')
    act(() => { es.onopen?.() })
    expect(screen.queryByText(/Reconnecting to Flackey/)).not.toBeInTheDocument()
    expect(screen.getByText('Connected')).toBeInTheDocument()
  })
})
