import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { fireEvent, render, screen } from '@testing-library/react'
import UsageStatsCatalog, { SHARED } from './UsageStatsCatalog'

const schema = JSON.parse(readFileSync(resolve(__dirname, '../../../src/flackey/assets/telemetry_schema_v2.json'), 'utf8'))

/* Every event the schema allows: the group that covers it, and how many fields it had when the wording was
   last checked against what the code sends. */
const CHECKED: Record<string, [group: string, fields: number]> = {
  app_started: ['Your computer', 13],
  setup_step: ['Setup and settings', 6],
  setup_finished: ['Setup and settings', 5],
  request_added: ['Downloads', 3],
  request_finished: ['Downloads', 26],
  review_answered: ['Your actions', 6],
  request_action: ['Your actions', 5],
  lossless_attempt_finished: ['Downloads', 18],
  quality_check: ['Quality checks', 22],
  keep_anyway: ['Your actions', 14],
  extended_offer_found: ['Your actions', 4],
  extended_offer_answered: ['Your actions', 3],
  health_daily: ['Running the app', 6],
  update_step: ['Running the app', 6],
  source_status_changed: ['Library and connections', 4],
  source_at_launch: ['Library and connections', 3],
  telegram_delivery: ['Library and connections', 3],
  error_caught: ['Running the app', 6],
}

it('covers every event the schema allows', () => {
  // Failing here? Check the wording in UsageStatsCatalog.tsx and site/privacy.html before updating the numbers.
  const now = Object.fromEntries(Object.entries(schema.events).map(([e, f]) => [e, Object.keys(f as object).length]))
  expect(now).toEqual(Object.fromEntries(Object.entries(CHECKED).map(([e, [, n]]) => [e, n])))
  expect(Object.keys(schema.common)).toHaveLength(9)
  expect(Object.keys(schema.batch)).toHaveLength(3)
  const groups = SHARED.map(([name]) => name as string)
  for (const [group] of Object.values(CHECKED)) expect(groups).toContain(group)
})

it('shows plain groups, not field names, and links to the privacy page', () => {
  const onClose = vi.fn()
  render(<UsageStatsCatalog onClose={onClose} />)
  for (const [name, text] of SHARED) {
    expect(screen.getByText(name)).toBeInTheDocument()
    expect(screen.getByText(text)).toBeInTheDocument()
  }
  expect(screen.getByText('Never shared')).toBeInTheDocument()
  expect(screen.getByRole('dialog').textContent).not.toMatch(/[a-z]_[a-z]/)
  // Honest about the network in front of the stats server, which does keep addresses
  expect(screen.getByText(/never stores your IP address\. The network in front of it keeps IP addresses for up to 7 days/)).toBeInTheDocument()
  const link = screen.getByRole('link', { name: 'privacy page' })
  expect(link).toHaveAttribute('href', 'https://eyaldelarea.github.io/flackey/privacy.html')
  expect(link).toHaveAttribute('target', '_blank')
  fireEvent.click(screen.getByRole('button', { name: 'Done' }))
  expect(onClose).toHaveBeenCalled()
})
