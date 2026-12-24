import { render, screen, fireEvent } from '@testing-library/react'
import { vi } from 'vitest'
import SetupShell from './SetupShell'

it('marks steps done, current and next', () => {
  const { container } = render(<SetupShell step={2}>body</SetupShell>)
  const steps = container.querySelectorAll('.step')
  expect(steps).toHaveLength(5)
  expect(steps[0]).toHaveClass('done')
  expect(steps[1]).toHaveClass('cur')
  expect(steps[2]).not.toHaveClass('done')
  expect(steps[2]).not.toHaveClass('cur')
  expect(screen.getByText('Format')).toBeInTheDocument()
  expect(screen.getByText('Soulseek')).toBeInTheDocument()
  expect(screen.getByText('Welcome to Flackey')).toBeInTheDocument()
  expect(screen.getByText('body')).toBeInTheDocument()
})

it('marks the Soulseek step current at step 4', () => {
  const { container } = render(<SetupShell step={4}>body</SetupShell>)
  const steps = container.querySelectorAll('.step')
  expect(steps[2]).toHaveClass('done')
  expect(steps[3]).toHaveClass('cur')
  expect(steps[4]).not.toHaveClass('done')
})

it('marks a skipped source step neutrally instead of with the done checkmark', () => {
  const { container } = render(<SetupShell step={5} skipped={{ 3: true, 4: true }}>body</SetupShell>)
  const steps = container.querySelectorAll('.step')
  expect(steps[2]).toHaveClass('skipped')
  expect(steps[2]).not.toHaveClass('done')
  expect(steps[3]).toHaveClass('skipped')
  expect(steps[3]).not.toHaveClass('done')
  expect(screen.getAllByText('Skipped')).toHaveLength(2)
})

it('shows Back and the hint in the bottom bar when given', () => {
  const onBack = vi.fn()
  render(<SetupShell step={2} onBack={onBack} hint="Waiting for Telegram…">body</SetupShell>)
  fireEvent.click(screen.getByText('Back'))
  expect(onBack).toHaveBeenCalled()
  expect(screen.getByText('Waiting for Telegram…')).toBeInTheDocument()
})

it('keeps the record beside the steps in first-run setup, brighter with each step, and never moving', () => {
  const { container, rerender } = render(<SetupShell lit step={1} onBack={() => {}}>body</SetupShell>)
  expect(container.querySelector('.setup')).toHaveClass('lit', 'at-1')
  expect(container.querySelector('.record-light img')).toBeInTheDocument()
  expect(container.querySelector('video')).toBeNull()
  // Everything the owner reads or presses is on the sheet, in the order it always had.
  const sheet = container.querySelector('.setup-sheet')!
  expect([...sheet.children].map(e => e.className)).toEqual(['setup-title', 'setup-body'])
  expect(sheet).toContainElement(screen.getByText('Back'))
  rerender(<SetupShell lit step={2}>body</SetupShell>)
  expect(container.querySelector('.setup')).toHaveClass('at-2')
})

it('is the plain window without it, as Reconnect opens it', () => {
  const { container } = render(<SetupShell step={3}>body</SetupShell>)
  expect(container.querySelector('.setup')!.className).toBe('setup')
  expect([...container.querySelector('.setup')!.children].map(e => e.className)).toEqual(['setup-title', 'setup-body'])
  expect(container.querySelector('.record-light')).toBeNull()
})
