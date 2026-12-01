// @vitest-environment happy-dom
import { initColumnReorder } from './column-reorder'
import { appendTableRowsInHappyDom, bootAstroPage } from '../../tests/helpers/astro-page'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import * as i18n from './i18n'
import * as colors from './colors'
import * as archive from './archive'
import * as format from './format'
import { api, ApiError, colorFilterParams } from './api'
import { hasPermission } from './auth'
import { escapeHtml } from './extra-fields'
import { initColumnPicker } from './column-picker'
import { initInventoryScroll } from './inventory-scroll'
import { tableAction } from './table-actions'
import * as filters from './table-column-filters'

let user: unknown
const dependencies = () => ({
  ...i18n, ...colors, ...archive, ...format, initColumnReorder, ...filters, api, ApiError, colorFilterParams, hasPermission, escapeHtml, initColumnPicker, initInventoryScroll, tableAction,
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

beforeEach(() => {
  vi.stubGlobal('IntersectionObserver', class { observe() {} unobserve() {} disconnect() {} })
})
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); localStorage.clear(); sessionStorage.clear() })

it('uses the UTC year for This year when the local calendar is still in December', async () => {
  user = admin
  vi.setSystemTime(new Date('2027-01-01T02:00:00Z'))
  vi.spyOn(Date.prototype, 'getFullYear').mockReturnValue(2026)
  const fetch = vi.fn(async (_input: string) => Response.json(response()))
  vi.stubGlobal('fetch', fetch)
  await boot()

  document.querySelector<HTMLButtonElement>('th.col-archived .fm-header-filter-trigger')!.click()
  const presets = [...document.querySelectorAll<HTMLButtonElement>('.fm-header-filter-panel.open [data-filter-preset]')]
  presets.find(button => button.textContent === i18n.t('archive.periodThisYear'))!.click()
  await vi.waitFor(() => expect(new URL(fetch.mock.lastCall![0], 'http://test').searchParams.get('year')).toBe('2027'))
  await vi.waitFor(() => expect(document.querySelector<HTMLButtonElement>('#ar-refresh')!.disabled).toBe(false))
})

it('shows the full stored Price only when currency rounding would change it', async () => {
  localStorage.setItem('lang', 'en')
  user = admin
  const data = response()
  const items = [12.345, 19, 0.004].map((price, index) => ({ ...data.items[0], id: index + 1, purchase_price: price }))
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ ...data, items, total: items.length })))
  await boot()
  const prices = () => [...document.querySelectorAll('#archive-body .col-price')].map(cell => cell.textContent)
  await vi.waitFor(() => expect(prices()).toEqual(['€12.345', '€19.00', '€0.004']))
})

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
  document.querySelector<HTMLButtonElement>('th.col-archived .fm-header-filter-trigger')!.click()
  const datePresets = [...document.querySelectorAll<HTMLButtonElement>('.fm-header-filter-panel.open [data-filter-preset]')]
  expect(datePresets.map(button => button.textContent)).toEqual([
    i18n.t('archive.periodAll'), i18n.t('archive.periodThisYear'), '2025', i18n.t('archive.periodUnknown'),
  ])
  datePresets[2].click()
  await vi.waitFor(() => expect(calls.at(-1)!.searchParams.get('year')).toBe('2025'))
  expect(calls.at(-1)!.searchParams.has('filters')).toBe(false)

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
  expect(calls.at(-1)!.searchParams.has('filters')).toBe(false)

  document.querySelector<HTMLButtonElement>('th.col-archived .fm-header-filter-trigger')!.click()
  const datePanel = document.querySelector('.fm-header-filter-panel.open')!
  const from = datePanel.querySelector<HTMLInputElement>('input[type="date"]')!
  from.value = '2025-02-01'
  from.dispatchEvent(new Event('input', { bubbles: true }))
  datePanel.querySelector<HTMLButtonElement>('.fm-header-filter-action')!.click()
  await vi.waitFor(() => expect(JSON.parse(calls.at(-1)!.searchParams.get('filters')!)).toMatchObject({
    archived_at: { type: 'date', operator: 'between', value: '2025-02-01', valueTo: '2025-12-31' },
  }))
  expect(calls.at(-1)!.searchParams.has('year')).toBe(false)
  expect(calls.at(-1)!.searchParams.get('timezone_name')).toBe(Intl.DateTimeFormat().resolvedOptions().timeZone)

  const clear = document.querySelector<HTMLButtonElement>('#filter-clear')!
  expect(clear.classList.contains('fm-filter-reset')).toBe(true)
  expect(clear.hidden).toBe(false)
  clear.click()
  await vi.waitFor(() => expect(document.querySelector('#archive-body tr[data-spool-id="5"]')).not.toBeNull())
  expect(calls.at(-1)!.searchParams.has('search')).toBe(false)
  expect(calls.at(-1)!.searchParams.has('group_by')).toBe(false)
  expect(search.value).toBe('')
  expect(group.value).toBe('')
  expect(clear.hidden).toBe(true)
})

it('preserves one-sided date ranges, rejects reversed ranges, and formats consumed weight with exact grams in the tooltip', async () => {
  i18n.setLang('en')
  user = admin
  const requests: URL[] = []
  const alert = vi.fn(async () => true)
  Object.assign(window, { __fmAlert: alert })
  const fixture = response()
  fixture.items[0].consumed_unknown = false
  fixture.items[0].consumed_weight_g = 1234.5678
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    requests.push(new URL(input, 'http://test'))
    return Response.json(fixture)
  }))
  await boot()
  const trigger = document.querySelector<HTMLButtonElement>('th.col-archived .fm-header-filter-trigger')!
  await vi.waitFor(() => expect(document.querySelector('#archive-body td.col-consumed')?.textContent).toBe('1.23 kg'))
  expect(document.querySelector('#archive-body td.col-consumed')?.getAttribute('title')).toBe('1234.5678 g')
  const applyRange = (start: string, end: string) => {
    trigger.click()
    const panel = document.querySelector('.fm-header-filter-panel.open')!
    const operator = panel.querySelector('select')!
    operator.value = 'between'
    operator.dispatchEvent(new Event('change', { bubbles: true }))
    const dates = panel.querySelectorAll<HTMLInputElement>('input[type="date"]')
    dates.forEach((input, index) => {
      input.value = index ? end : start
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    panel.querySelector<HTMLButtonElement>('.fm-header-filter-action')!.click()
  }
  const dateFilter = () => JSON.parse(requests.at(-1)?.searchParams.get('filters') || '{}').archived_at
  applyRange('2026-02-03', '')
  await vi.waitFor(() => expect(dateFilter()).toMatchObject({ operator: 'between', value: '2026-02-03', valueTo: '' }))
  expect(trigger.classList.contains('active')).toBe(true)
  expect(document.querySelector<HTMLButtonElement>('#filter-clear')!.hidden).toBe(false)

  applyRange('', '2026-02-03')
  await vi.waitFor(() => expect(dateFilter()).toMatchObject({ operator: 'between', value: '', valueTo: '2026-02-03' }))
  const requestCount = requests.length
  applyRange('2026-02-04', '2026-02-03')
  expect(alert).toHaveBeenCalledWith(i18n.t('archive.invalidRange'))
  expect(requests).toHaveLength(requestCount)
  expect(trigger.classList.contains('active')).toBe(true)
  await vi.waitFor(() => expect(document.querySelector<HTMLButtonElement>('#ar-refresh')?.disabled).toBe(false))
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
  await vi.waitFor(() => expect(document.querySelector<HTMLButtonElement>('#ar-refresh')!.disabled).toBe(false))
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

it('filters the full archive, appends batches, refreshes the filtered view and confirms permanent deletion', async () => {
  i18n.setLang('en')
  user = admin
  const calls: URL[] = []
  const deletes: unknown[] = []
  const initial = response()
  let records = Array.from({ length: 51 }, (_, index) => ({
    ...initial.items[0], id: index + 1, filament_name: `Filament ${index + 1}`,
  }))
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    if (init?.method === 'DELETE') {
      expect(input).toBe('/api/v1/spools/bulk?archived_only=true')
      const body = JSON.parse(String(init.body))
      deletes.push(body)
      records = records.filter(record => !body.spool_ids.includes(record.id))
      return Response.json({})
    }
    const url = new URL(input, 'http://test')
    calls.push(url)
    const page = Number(url.searchParams.get('page'))
    const size = Number(url.searchParams.get('page_size'))
    return Response.json(response({
      items: records.slice((page - 1) * size, page * size), total: records.length, page, page_size: size,
    }))
  }))
  const confirm = vi.fn().mockResolvedValueOnce(false).mockResolvedValueOnce(true)
  Object.assign(window, { __fmConfirm: confirm, __fmSuccess: vi.fn(async () => true) })
  await boot()
  const body = document.querySelector<HTMLTableSectionElement>('#archive-body')!
  appendTableRowsInHappyDom(body)
  const more = document.querySelector<HTMLButtonElement>('.fm-inventory-more button')!
  expect(body.querySelectorAll('tr')).toHaveLength(50)
  const refresh = document.querySelector<HTMLButtonElement>('#ar-refresh')!
  const dateSort = document.querySelector<HTMLButtonElement>('th.col-archived .fm-header-sort-trigger')!
  dateSort.click()
  await vi.waitFor(() => expect(refresh.disabled).toBe(false))
  expect(calls.at(-1)?.searchParams.get('sort_order')).toBe('asc')
  document.querySelector<HTMLButtonElement>('th.col-material .fm-header-filter-trigger')!.click()
  const panel = document.querySelector<HTMLElement>('.fm-header-filter-panel.open')!
  panel.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click()
  Array.from(panel.querySelectorAll('button')).find(button => button.textContent === i18n.t('filters.apply'))!.click()
  await vi.waitFor(() => expect(refresh.disabled).toBe(false))
  expect(calls.at(-1)?.searchParams.getAll('material')).toEqual(['PLA'])

  const firstRow = body.firstElementChild
  more.click()
  await vi.waitFor(() => expect(body.querySelectorAll('tr')).toHaveLength(51))
  expect(body.firstElementChild).toBe(firstRow)
  records[50].filament_name = 'Updated filament'
  refresh.click()
  await vi.waitFor(() => expect(body.textContent).toContain('Updated filament'))
  expect(calls.at(-1)?.searchParams.getAll('material')).toEqual(['PLA'])

  const remove = () => body.querySelector<HTMLButtonElement>('[data-id="51"][data-action="delete"]')!.click()
  expect(body.querySelector('[data-action="delete"] use')?.getAttribute('href')).toContain('#icon-trash')
  remove()
  await vi.waitFor(() => expect(confirm).toHaveBeenCalledTimes(1))
  expect(deletes).toEqual([])
  remove()
  await vi.waitFor(() => expect(body.querySelectorAll('tr')).toHaveLength(50))
  expect(deletes).toEqual([{ spool_ids: [51], permanent: true }])
  expect(body.textContent).not.toContain('Updated filament')
})

it('drops vanished selections, blocks pending deletes and updates the summary after a list repair', async () => {
  i18n.setLang('en')
  user = admin
  const initial = response()
  let records = Array.from({ length: 52 }, (_, index) => ({ ...initial.items[0], id: index + 1 }))
  const fetch = vi.fn(async (input: string, init?: RequestInit) => {
    if (init?.method === 'DELETE') throw new Error('A stale selection was sent for deletion')
    const params = new URL(input, 'http://test').searchParams
    const page = Number(params.get('page'))
    const size = Number(params.get('page_size'))
    return Response.json(response({
      items: records.slice((page - 1) * size, page * size),
      total: records.length,
      summary: { ...initial.summary, spool_count: records.length },
    }))
  })
  vi.stubGlobal('fetch', fetch)
  let confirm!: (value: boolean) => void
  const alert = vi.fn()
  Object.assign(window, { __fmConfirm: () => new Promise<boolean>(resolve => { confirm = resolve }), __fmAlert: alert })
  await boot()
  const body = document.querySelector<HTMLTableSectionElement>('#archive-body')!
  appendTableRowsInHappyDom(body)
  body.querySelector<HTMLInputElement>('[data-spool-id="1"] input')!.click()
  document.querySelector<HTMLButtonElement>('#ar-bulk-delete')!.click()

  records = records.slice(1)
  document.querySelector<HTMLButtonElement>('.fm-inventory-more button')!.click()
  await vi.waitFor(() => expect(body.querySelector('tr[data-spool-id="52"]')).not.toBeNull())
  expect(body.querySelector('tr[data-spool-id="1"]')).toBeNull()
  expect(document.querySelector('#ar-bulk')!.classList.contains('hidden')).toBe(true)
  expect(document.querySelector('[data-inventory-count]')!.textContent).toBe('Spools: 51')
  expect(document.querySelector('#kpi-count')!.textContent).toBe('51')

  confirm(true)
  await vi.waitFor(() => expect(alert).toHaveBeenCalled())
  expect(fetch.mock.calls.some(([, init]) => init?.method === 'DELETE')).toBe(false)
})

it('drops only vanished facet choices after refresh and clears the remaining filter', async () => {
  i18n.setLang('en')
  user = admin
  const initial = response()
  const calls: URLSearchParams[] = []
  let materials = ['PLA', 'PETG', 'ABS']
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const params = new URL(input, 'http://test').searchParams
    calls.push(params)
    return Response.json(response({ filter_options: { ...initial.filter_options, materials } }))
  }))
  await boot()
  const refresh = document.querySelector<HTMLButtonElement>('#ar-refresh')!
  document.querySelector<HTMLButtonElement>('th.col-material .fm-header-filter-trigger')!.click()
  const panel = document.querySelector<HTMLElement>('.fm-header-filter-panel.open')!
  for (const material of ['PLA', 'PETG']) panel.querySelector<HTMLInputElement>(`input[data-value="${material}"]`)!.click()
  Array.from(panel.querySelectorAll('button')).find(button => button.textContent === i18n.t('filters.apply'))!.click()
  await vi.waitFor(() => expect(refresh.disabled).toBe(false))
  expect(calls.at(-1)?.getAll('material')).toEqual(['PLA', 'PETG'])

  materials = ['PETG', 'ABS']
  refresh.click()
  await vi.waitFor(() => expect(calls.at(-1)?.getAll('material')).toEqual(['PETG']))
  await vi.waitFor(() => expect(refresh.disabled).toBe(false))
  const clear = document.querySelector<HTMLButtonElement>('#filter-clear')!
  expect(clear.hidden).toBe(false)
  clear.click()
  await vi.waitFor(() => expect(refresh.disabled).toBe(false))
  expect(calls.at(-1)?.has('material')).toBe(false)
  expect(clear.hidden).toBe(true)
})

it('keeps grouped rows and their selections when loading more fails, then retries the page', async () => {
  i18n.setLang('en')
  user = admin
  const initial = response()
  const row = initial.items[0]
  let nextPageAttempts = 0
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const params = new URL(input, 'http://test').searchParams
    if (!params.has('year')) return Response.json(response())
    if (params.get('page') === '2') {
      if (++nextPageAttempts === 1) return new Response('{}', { status: 503 })
      return Response.json(response({ items: [{ ...row, id: 6 }], total: 2 }))
    }
    return Response.json(response({ total: 2 }))
  }))
  await boot()
  const group = document.querySelector<HTMLSelectElement>('#ar-group')!
  group.value = 'year'
  group.dispatchEvent(new Event('change', { bubbles: true }))
  await vi.waitFor(() => expect(document.querySelector('.ar-group-head')).not.toBeNull())
  document.querySelector<HTMLButtonElement>('.ar-group-head')!.click()
  const body = document.querySelector<HTMLElement>('.ar-group-body')!
  await vi.waitFor(() => expect(body.querySelector('[data-more]')).not.toBeNull())
  appendTableRowsInHappyDom(body.querySelector('tbody')!)
  const selected = body.querySelector<HTMLInputElement>('input.ar-select')!
  selected.click()
  const more = body.querySelector<HTMLButtonElement>('[data-more]')!
  more.click()
  await vi.waitFor(() => expect(more.textContent).toBe(i18n.t('common.retry')))
  expect(body.contains(selected) && selected.checked).toBe(true)
  expect(more.disabled).toBe(false)
  more.click()
  await vi.waitFor(() => expect(body.querySelector('tr[data-spool-id="6"]')).not.toBeNull())
  expect(nextPageAttempts).toBe(2)
  expect(body.contains(selected) && selected.checked).toBe(true)
})

it('uses the shared color picker to filter the archive and clears the color filter with the toolbar', async () => {
  i18n.setLang('en')
  user = admin
  const initial = response()
  const calls: URLSearchParams[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const params = new URL(input, 'http://test').searchParams
    calls.push(params)
    return Response.json(response({
      filter_options: { ...initial.filter_options, color_options: { stops: [{ id: 1, name: 'Red', hex: '#ff0000' }], has_empty: false } },
    }))
  }))
  await boot()
  expect(calls[0].get('include_color_options')).toBe('true')
  document.querySelector<HTMLButtonElement>('th.col-color .fm-header-filter-trigger')!.click()
  const panel = document.querySelector<HTMLElement>('.fm-header-filter-panel.open')!
  panel.querySelector<HTMLInputElement>('input[data-value="Red"]')!.click()
  Array.from(panel.querySelectorAll('button')).find(button => button.textContent === i18n.t('filters.apply'))!.click()
  const refresh = document.querySelector<HTMLButtonElement>('#ar-refresh')!
  await vi.waitFor(() => expect(refresh.disabled).toBe(false))
  expect(calls.at(-1)!.get('color_name')).toBe('Red')
  const clear = document.querySelector<HTMLButtonElement>('#filter-clear')!
  expect(clear.hidden).toBe(false)
  clear.click()
  await vi.waitFor(() => expect(refresh.disabled).toBe(false))
  expect(calls.at(-1)!.has('color_name')).toBe(false)
  expect(clear.hidden).toBe(true)
})
