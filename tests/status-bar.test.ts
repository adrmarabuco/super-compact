import { expect, test } from 'claude-code/testing'

import { ITEMS, line } from '../hooks/status-bar'
import type { Status } from '../hooks/status-bar'

const base: Status = {
  unsaved: { chars: 36000, tokens: 9000, messages: 8 },
  auto_save: true,
  next_save: 0.6,
  building: null,
  pending: null,
  resumed: false,
  nodes: 3,
  writer: { model: 'claude-haiku-5-5', fallback: null },
  compact_warn: 85,
}
const FAILED = { ok: false, error: 'builder failed: timeout', at: 1 }

test('compact soon shows at and above the threshold, not below or when off', async () => {
  expect(line(base, ITEMS, 0, 87)).toMatch(/^▲ compact soon \(87%\) · claude-haiku-5-5/)
  expect(line(base, ITEMS, 0, 85)).toMatch(/^▲ compact soon \(85%\)/)
  expect(line(base, ITEMS, 0, 84)).not.toMatch(/compact soon/)
  expect(line(base, ITEMS, 0, null)).not.toMatch(/compact soon/)
  expect(line(base, ITEMS, 0)).not.toMatch(/compact soon/)
  expect(line({ ...base, compact_warn: 0 }, ITEMS, 0, 99)).not.toMatch(/compact soon/)
  expect(line({ ...base, compact_warn: null }, ITEMS, 0, 99)).not.toMatch(/compact soon/)
})

test('compact soon stays out while writing, ready for /clear and right after a resume', async () => {
  const building = { step: 1, steps: 2, eta_secs: 30 }
  expect(line({ ...base, building }, ITEMS, 0, 95)).not.toMatch(/compact soon/)
  expect(line({ ...base, pending: { degraded: false } }, ITEMS, 0, 95)).not.toMatch(/compact soon/)
  const resumed = { ...base, resumed: true, unsaved: { chars: 0, tokens: 0, messages: 0 } }
  expect(line(resumed, ITEMS, 0, 95)).not.toMatch(/compact soon/)
})

test('last save failed shows until a save succeeds, and never while writing', async () => {
  expect(line({ ...base, last_save: FAILED }, ITEMS, 0)).toMatch(/⚠ last save failed \(builder failed: timeout\)$/)
  expect(line({ ...base, last_save: { ok: true, at: 2 } }, ITEMS, 0)).not.toMatch(/last save failed/)
  expect(line({ ...base, last_save: null }, ITEMS, 0)).not.toMatch(/last save failed/)
  const building = { step: 1, steps: 2, eta_secs: 30 }
  expect(line({ ...base, building, last_save: FAILED }, ITEMS, 0)).not.toMatch(/last save failed/)
  const both = line({ ...base, last_save: FAILED, writer: { model: 'm', fallback: 'x' } }, ITEMS, 0, 90)
  expect(both).toMatch(/^▲ compact soon \(90%\)/)
  expect(both.indexOf('last save failed')).toBeLessThan(both.indexOf('x unavailable'))
})
