// @vitest-environment happy-dom
import { expect, it } from 'vitest'
import { fdbContribCell, loadContribContext } from './filamentdb-contrib'

it('fdbContribCell shows a text pill for a contribution and a muted dash otherwise', () => {
  document.body.innerHTML = `<p>${fdbContribCell({ status: 'pending' })}</p><p>${fdbContribCell(null)}</p>`
  const cells = document.querySelectorAll('p > span')
  expect(cells[0].getAttribute('data-fdb-status')).toBe('pending')
  expect(cells[0].classList.contains('fdb-status-icon')).toBe(false)
  expect(cells[1].getAttribute('data-fdb-submitted')).toBe('false')
})

it('resets the cached contrib context on client navigation (astro:after-swap)', () => {
  const first = loadContribContext()
  expect(loadContribContext()).toBe(first)
  document.dispatchEvent(new Event('astro:after-swap'))
  expect(loadContribContext()).not.toBe(first)
})

import { vi } from 'vitest'
vi.mock('./auth', () => ({ getMe: async () => ({ id: 1 }), hasPermission: () => true }))
import { sendButtonLabel, ensureFdbTooltip, mountContributeControl, resetContribContext } from './filamentdb-contrib'
import { api } from './api'

it('shows a tooltip for fm-btn[data-tooltip], sets aria-describedby, hides on Escape and recreates it after body swap', () => {
  ensureFdbTooltip()
  document.body.innerHTML = '<button class="fm-btn" data-tooltip="Hello">x</button>'
  const btn = document.querySelector('button')!
  btn.dispatchEvent(new MouseEvent('mouseover', { bubbles: true }))
  let tip = document.querySelector<HTMLElement>('.fdb-tooltip')!
  expect(tip.textContent).toBe('Hello')
  expect(tip.hidden).toBe(false)
  expect(btn.getAttribute('aria-describedby')).toBe(tip.id)
  document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
  expect(tip.hidden).toBe(true)
  expect(btn.hasAttribute('aria-describedby')).toBe(false)
  document.body.innerHTML = '<button class="fm-btn" data-tooltip="Again">y</button>'
  document.querySelector('button')!.dispatchEvent(new FocusEvent('focusin', { bubbles: true }))
  tip = document.querySelector<HTMLElement>('.fdb-tooltip')!
  expect(tip.isConnected).toBe(true)
  expect(tip.textContent).toBe('Again')
})

async function mountWith(type: 'filament' | 'manufacturer', sendable: unknown) {
  resetContribContext()
  loadStatus()
  const post = vi.spyOn(api, 'post').mockImplementation(async (path: string) => {
    if (path.endsWith('/sendable')) { if (sendable instanceof Error) throw sendable; return sendable as never }
    return {} as never
  })
  const host = document.createElement('div'); document.body.appendChild(host)
  await mountContributeControl(host, type, 1)
  return { host, post }
}
function loadStatus() {
  vi.spyOn(api, 'get').mockImplementation(async (path: string) => {
    if (path.includes('/status')) return { plugin_active: true, token_saved: true } as never
    return { items: [{ id: 1, entity_type: 'filament', local_id: 1, label: null, status: 'rejected' }] } as never
  })
}

it('hides the send button for filaments when the backend says nothing is sendable', async () => {
  const { host } = await mountWith('filament', { sendable: false })
  expect(host.querySelector('[data-fdb-send]')).toBeNull()
  expect(host.querySelector('.fdb-status')).not.toBeNull()
})
it('keeps the send button on sendable true, missing field or error; manufacturers are not asked', async () => {
  for (const reply of [{ sendable: true }, {}, new Error('boom')]) {
    vi.restoreAllMocks()
    const { host } = await mountWith('filament', reply)
    expect(host.querySelector('[data-fdb-send]')).not.toBeNull()
  }
  vi.restoreAllMocks()
  const { host, post } = await mountWith('manufacturer', { sendable: false })
  expect(host.querySelector('[data-fdb-send]')).not.toBeNull()
  expect(post.mock.calls.some(c => String(c[0]).endsWith('/sendable'))).toBe(false)
})

it('hides the send button for a missing link, and labels linked filaments "update" without a contribution', async () => {
  resetContribContext()
  vi.restoreAllMocks()
  vi.spyOn(api, 'get').mockImplementation(async (path: string) => {
    if (path.includes('/status')) return { plugin_active: true, token_saved: true } as never
    return { items: [] } as never
  })
  vi.spyOn(api, 'post').mockResolvedValue({ sendable: true } as never)
  const a = document.createElement('div'); document.body.appendChild(a)
  await mountContributeControl(a, 'filament', 1, { linkIssue: { local_id: 1, fdb_id: 5, reason: 'missing' } })
  expect(a.querySelector('[data-fdb-send]')).toBeNull()
  const b = document.createElement('div'); document.body.appendChild(b)
  await mountContributeControl(b, 'filament', 1, { linked: true })
  expect(b.querySelector('[data-fdb-send]')?.textContent).toBe(sendButtonLabel('update'))
})

it('tooltip selector covers the protection lock', async () => {
  const { readFileSync } = await import('node:fs')
  expect(readFileSync('src/lib/filamentdb-contrib.ts', 'utf8')).toContain('.fdb-lock[data-tooltip]')
})
