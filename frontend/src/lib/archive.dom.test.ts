// @vitest-environment happy-dom
import { bootAstroPage } from '../../tests/helpers/astro-page'
import { afterEach, expect, it, vi } from 'vitest'
import * as i18n from './i18n'
import * as colors from './colors'
import * as archive from './archive'
import * as format from './format'
import { api } from './api'
import { hasPermission } from './auth'
import { escapeHtml } from './extra-fields'

let user: unknown
const dependencies = () => ({
  ...i18n, ...colors, ...archive, ...format, api, hasPermission, escapeHtml,
  initI18n: async () => {}, initCurrency: async () => 'EUR', isAbortError: () => false,
  getMe: async () => user,
})
const boot = () => bootAstroPage('archive', dependencies())
const admin = { is_superadmin: true, permissions: [] }
const response = (over: Record<string, unknown> = {}) => ({
  items: [{
    id: 5, filament_id: 2, filament_name: '<img src=x onerror=alert(1)>', manufacturer_id: 1, manufacturer_name: 'München',
    material_type: 'PLA', material_subgroup: null, colors: [{ name: 'Red', hex: 'ff0000' }], lot_number: 'L1',
    archived_at: null, purchase_date: null, purchase_price: null, remaining_weight_g: 0, consumed_weight_g: 0, consumed_unknown: true,
  }],
  total: 1, page: 1, page_size: 50,
  summary: { spool_count: 1, consumed_weight_g: 250, total_spent: 20, unpriced_count: 1, no_consumption_count: 1, undated_count: 1 },
  groups: [{ key: '2025', label: '2025', spool_count: 1, consumed_weight_g: 250, total_spent: 20 }],
  top_filaments: [{ filament_id: 2, filament_name: 'Basic', manufacturer_name: 'ACME', material_type: 'PLA', colors: [], spool_count: 1, consumed_weight_g: 250, active_spool_count: 0 }],
  filter_options: { manufacturers: [{ id: 1, name: 'München' }], materials: ['PLA'], years: [2025], has_undated: true },
  ...over,
})

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); localStorage.clear(); sessionStorage.clear() })

it('renders rows safely, debounces search and applies group filters on top of the current ones', async () => {
  i18n.setLang('en')
  user = admin
  const calls: URL[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const url = new URL(input, 'http://test')
    calls.push(url)
    return Response.json(response())
  }))
  await boot()
  const body = document.querySelector('#archive-body')!
  await vi.waitFor(() => expect(body.textContent).toContain('München'))
  expect(body.querySelector('img')).toBeNull()
  expect(body.textContent).toContain('<img')
  expect(body.textContent).toContain(i18n.t('archive.unknown'))
  expect(document.querySelector('#kpi-spent-hint')!.textContent).toContain('1')
  expect(document.querySelector('#ar-top-list')!.textContent).toContain(i18n.t('archive.topNoStock'))
  expect(document.querySelector('#ar-top-list a')!.getAttribute('href')).toBe('/filaments/2')
  expect(Array.from(document.querySelectorAll('#ar-period option')).map(o => (o as HTMLOptionElement).value)).toEqual(['all', 'this_year', 'year:2025', 'custom', 'unknown'])

  const search = document.querySelector<HTMLInputElement>('#filter-search')!
  const before = calls.length
  search.value = 'pla'
  search.dispatchEvent(new Event('input', { bubbles: true }))
  search.value = 'plat'
  search.dispatchEvent(new Event('input', { bubbles: true }))
  await vi.waitFor(() => expect(calls.at(-1)!.searchParams.get('search')).toBe('plat'))
  expect(calls.length).toBe(before + 1)

  const group = document.querySelector<HTMLSelectElement>('#ar-group')!
  group.value = 'year'
  group.dispatchEvent(new Event('change', { bubbles: true }))
  await vi.waitFor(() => expect(calls.at(-1)!.searchParams.get('group_by')).toBe('year'))
  await vi.waitFor(() => expect(document.querySelector('.ar-group-head')).not.toBeNull())
  document.querySelector<HTMLButtonElement>('.ar-group-head')!.click()
  await vi.waitFor(() => expect(calls.at(-1)!.searchParams.get('year')).toBe('2025'))
  expect(calls.at(-1)!.searchParams.get('search')).toBe('plat')
  expect(calls.at(-1)!.searchParams.has('group_by')).toBe(false)
})

it('hides actions without permission and restores through the bulk status endpoint', async () => {
  i18n.setLang('en')
  user = { is_superadmin: false, permissions: ['spool_events:create_status'] }
  const posts: { url: string; body: unknown }[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    if (init?.method === 'POST') { posts.push({ url: input, body: JSON.parse(String(init.body)) }); return Response.json({}) }
    return Response.json(response())
  }))
  Object.assign(window, { __fmConfirm: vi.fn(async () => true), __fmSuccess: vi.fn(async () => true), __fmAlert: vi.fn(async () => true) })
  await boot()
  await vi.waitFor(() => expect(document.querySelector('[data-action="restore"]')).not.toBeNull())
  expect(document.querySelector('[data-action="delete"]')).toBeNull()
  expect(document.querySelector('[data-action="buy-again"]')).toBeNull()
  document.querySelector<HTMLButtonElement>('[data-action="restore"]')!.click()
  await vi.waitFor(() => expect(posts).toHaveLength(1))
  expect(posts[0].url).toBe('/api/v1/spools/bulk/status')
  expect(posts[0].body).toEqual({ spool_ids: [5], status: 'opened' })
})

it('stores only whitelisted fields for buy again', async () => {
  i18n.setLang('en')
  user = admin
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    if (input.startsWith('/api/v1/spools/5')) return Response.json({ id: 5, filament_id: 2, rfid_uid: 'AA', status_id: 3, initial_total_weight_g: 1000, purchase_price: 9 })
    return Response.json(response())
  }))
  const location = { href: '' }
  vi.stubGlobal('location', location)
  await boot()
  await vi.waitFor(() => expect(document.querySelector('[data-action="buy-again"]')).not.toBeNull())
  document.querySelector<HTMLButtonElement>('[data-action="buy-again"]')!.click()
  await vi.waitFor(() => expect(sessionStorage.getItem('filaman_duplicate_spool')).not.toBeNull())
  expect(JSON.parse(sessionStorage.getItem('filaman_duplicate_spool')!)).toEqual({ filament_id: 2, initial_total_weight_g: 1000, purchase_price: 9 })
})
