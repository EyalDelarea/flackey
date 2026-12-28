import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

// jsdom computes no colours, so these read the rules themselves. The audit (WEB-10) measured the vivid
// --red at about 3.6:1 and the house blue at about 4.0:1 on white, both under the 4.5:1 that 12 px text
// needs; the text forms of those colours exist for exactly this.
const css = readFileSync(resolve(__dirname, 'theme.css'), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '')

const rule = (selector: string) => {
  const m = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)].find(([, sel]) => sel.split(',').some(s => s.trim() === selector))
  return m?.[2] ?? ''
}
const lightToken = (name: string) => css.slice(0, css.indexOf('@media')).match(new RegExp(`${name}:\\s*([^;]+);`))?.[1].trim()

it('writes error text in the red made to be read, not the red made for dots', () => {
  expect(rule('.err')).toMatch(/color:\s*var\(--red-text\)/)
})

it('gives link buttons a blue that clears 4.5:1 on white', () => {
  const color = rule('.btn-link').match(/color:\s*var\((--[\w-]+)\)/)?.[1]
  expect(color).toBeDefined()
  expect(color).not.toBe('--accent')
  expect(lightToken(color!)).toBe('#0060DF')
})

it('gives the link buttons on search results a blue that clears 4.5:1 on a dark open row', () => {
  const app = readFileSync(resolve(__dirname, 'app.css'), 'utf8')
  const hex = app.match(/prefers-color-scheme: dark\) \{ \.search-panel \{ --link-text: #([0-9A-F]{6})/)![1]
  const light = (rgb: number[]) => rgb.map(v => v / 255).map(v => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4))
    .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0)
  const row = 0x2a + 0.03 * (255 - 0x2a)         // --alt over --group
  const text = light([0, 2, 4].map(i => parseInt(hex.slice(i, i + 2), 16)))
  expect((text + 0.05) / (light([row, row, row]) + 0.05)).toBeGreaterThanOrEqual(4.5)
})

it('lets the badge of a picked file wrap instead of cutting it off', () => {
  const app = readFileSync(resolve(__dirname, 'app.css'), 'utf8')
  expect(app).toMatch(/\.trow\.badged \.v \{[^}]*white-space: normal/)
  expect(app).not.toMatch(/\.trow \{ height: 44px/)
})
