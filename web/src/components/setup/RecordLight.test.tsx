import { act, fireEvent, render } from '@testing-library/react'
import RecordLight from './RecordLight'

const show = (state: 'visible' | 'hidden') => {
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue(state)
  act(() => { document.dispatchEvent(new Event('visibilitychange')) })
}
const reducedMotion = (on: boolean) => vi.stubGlobal('matchMedia', (q: string) => ({ matches: on && q.includes('reduce') }))
const mount = (arriving = true) => {
  const { container } = render(<RecordLight arriving={arriving} />)
  return { light: () => container.querySelector('.record-light')!, video: () => container.querySelector('video'), picture: () => container.querySelector('img') }
}

beforeEach(() => { vi.useFakeTimers(); reducedMotion(false); vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible') })
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

it('plays the arrival once, silently, and then takes the clip off the page', () => {
  const r = mount()
  expect(r.video()).toHaveAttribute('src', '/lit-record.mp4')
  expect(r.video()!.muted).toBe(true)
  expect(r.video()!.loop).toBe(false)
  fireEvent.playing(r.video()!)
  act(() => { vi.advanceTimersByTime(3000) })
  expect(r.video()).toBeInTheDocument()            // a clip that is playing is never cut short
  fireEvent.ended(r.video()!)
  act(() => { vi.advanceTimersByTime(400) })
  expect(r.video()).toBeNull()
  expect(r.light()).toHaveClass('rest')
  expect(r.picture()).toHaveAttribute('src', '/lit-record.webp')
  expect(vi.getTimerCount()).toBe(0)
})

it('is only a picture without an arrival, and with reduced motion', () => {
  expect(mount(false).video()).toBeNull()
  reducedMotion(true)
  const r = mount()
  expect(r.video()).toBeNull()
  expect(r.light()).toHaveClass('rest')
})

it('waits for the window to be on screen before it plays', () => {
  show('hidden')
  const r = mount()
  act(() => { vi.advanceTimersByTime(60_000) })
  expect(r.video()).toBeNull()
  show('visible')
  expect(r.video()).toBeInTheDocument()
})

it('stops for good when the window is put away half-way', () => {
  const r = mount()
  fireEvent.playing(r.video()!)
  show('hidden')
  expect(r.video()).toBeNull()
  show('visible')
  expect(r.video()).toBeNull()
  expect(r.light()).toHaveClass('rest')
})

it('falls back to the picture when the clip cannot load or never starts', () => {
  const broken = mount()
  fireEvent.error(broken.video()!)
  expect(broken.light()).toHaveClass('rest')
  const stuck = mount()
  act(() => { vi.advanceTimersByTime(1300) })
  expect(stuck.video()).toBeNull()
  expect(stuck.light()).toHaveClass('rest')
})

it('leaves plain black, not a broken image, when the picture cannot load', () => {
  const r = mount(false)
  fireEvent.error(r.picture()!)
  expect(r.picture()).toBeNull()
  expect(r.light()).toBeInTheDocument()
})
