// @vitest-environment happy-dom
import { initColumnReorder } from './column-reorder'
import { appendTableRowsInHappyDom, bootAstroPage } from '../../tests/helpers/astro-page'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import * as filters from './table-column-filters'
import * as i18n from './i18n'
import * as colors from './colors'
import { escapeHtml } from './extra-fields'
import { initInventoryScroll, inventoryApiPages } from './inventory-scroll'
import { initColumnPicker } from './column-picker'
import * as eventStyle from './spool-event-style'

const dependencies = { initColumnReorder, ...filters, ...i18n, ...colors, ...eventStyle, escapeHtml, initColumnPicker, initInventoryScroll, inventoryApiPages, initI18n: async () => {}, getAbortSignal: () => undefined, isAbortError: () => false }
const boot = () => bootAstroPage('spool-log', dependencies)
beforeEach(() => {
  vi.stubGlobal('IntersectionObserver', class { observe() {} unobserve() {} disconnect() {} })
})
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); localStorage.clear() })

it('sends search, numeric column filters and sorting to the API and renders event text safely', async () => {
  i18n.setLang('en')
  const calls: URL[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const url = new URL(input, 'http://test')
    calls.push(url)
    return Response.json({ total: 1, page: 1, page_size: 50, items: [{
      id: 1, spool_id: 8, event_type: '<img src=x onerror=alert(1)>',
      event_at: '2026-01-01T12:00:00Z', measured_weight_g: 60.1, delta_weight_g: null,
      note: '<img src=x onerror=alert(2)>', filament_name: 'Silk <strong> PLA', manufacturer_name: 'München', material_type: 'PLA', location_name: 'Regal <A>', colors: [],
    }] })
  }))
  await boot()
  await vi.waitFor(() => expect(document.querySelector<HTMLTableSectionElement>('#events-table')!.textContent).toContain('München'))
  expect(document.querySelector('#events-table img')).toBeNull()
  expect(document.querySelector<HTMLTableSectionElement>('#events-table')!.textContent).toContain('<img')
  expect(document.querySelector<HTMLTableSectionElement>('#events-table')!.textContent).toContain('60.1 g')
  expect(document.querySelector('#events-table .col-filament a')?.textContent).toBe('Silk <strong> PLA')
  expect(document.querySelector('#events-table .col-filament a')?.getAttribute('href')).toBe('/spools/8')
  expect(calls[0].searchParams.get('include_filament_name')).toBe('true')
  expect(document.querySelector('#events-table td.col-location')?.textContent).toBe('Regal <A>')
  document.querySelector<HTMLButtonElement>('#btn-columns')!.click()
  expect(document.querySelector('#columns-dropdown input[data-col="location"]')).not.toBeNull()
  document.querySelector<HTMLButtonElement>('#btn-columns')!.click()
  const search = document.querySelector<HTMLInputElement>('#filter-search')!
  expect(search).not.toBeNull()
  search.value = '100% & München'
  search.dispatchEvent(new Event('input', { bubbles: true }))
  await vi.waitFor(() => expect(calls.findLast(url => url.searchParams.get('page_size') === '50')!.searchParams.get('search')).toBe('100% & München'))
  document.querySelector<HTMLButtonElement>('th.col-weight .fm-header-filter-trigger')!.click()
  const panel = document.querySelector<HTMLElement>('.fm-header-filter-panel.open')!
  const value = panel.querySelector<HTMLInputElement>('input[type="number"]')!
  value.value = '60.1'
  value.dispatchEvent(new Event('input', { bubbles: true }))
  const apply = Array.from(panel.querySelectorAll('button')).find(button => button.textContent === i18n.t('filters.apply'))!
  apply.click()
  await vi.waitFor(() => expect(JSON.parse(calls.findLast(url => url.searchParams.get('page_size') === '50')!.searchParams.get('filters')!)).toMatchObject({ weight: { type: 'number', value: '60.1' } }))
  document.querySelector<HTMLButtonElement>('th.col-mfr-color .fm-header-filter-trigger')!.click()
  document.querySelector<HTMLButtonElement>('.fm-header-filter-panel.open [data-color-preset="red"]')!.click()
  await vi.waitFor(() => expect(JSON.parse(calls.findLast(url => url.searchParams.get('page_size') === '50')!.searchParams.get('color_filter')!)).toMatchObject({
    type: 'color', mode: 'color', hueFrom: 320, hueTo: 15,
  }))
  document.querySelector<HTMLButtonElement>('th.col-weight .fm-header-sort-trigger')!.click()
  await vi.waitFor(() => expect(calls.findLast(url => url.searchParams.get('page_size') === '50')!.searchParams.get('sort_by')).toBe('weight'))
  expect(calls.findLast(url => url.searchParams.get('page_size') === '50')!.searchParams.get('sort_order')).toBe('asc')
  document.querySelector<HTMLButtonElement>('#filter-clear')!.click()
  await vi.waitFor(() => expect(calls.findLast(url => url.searchParams.get('page_size') === '50')!.searchParams.has('filters')).toBe(false))
  expect(calls.findLast(url => url.searchParams.get('page_size') === '50')!.searchParams.has('color_filter')).toBe(false)
  expect(search.value).toBe('')
})

it('keeps the latest search results when an older request finishes last', async () => {
  const replies: Array<(response: Response) => void> = []
  vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(resolve => { replies.push(resolve) })))
  await boot()
  const search = document.querySelector<HTMLInputElement>('#filter-search')!
  search.value = 'latest'
  search.dispatchEvent(new Event('input', { bubbles: true }))
  await vi.waitFor(() => expect(replies).toHaveLength(2))
  const result = (note: string) => Response.json({ total: 1, page: 1, items: [{
    id: 1, spool_id: 8, event_type: 'measurement', event_at: '2026-01-01T12:00:00Z',
    measured_weight_g: 60, delta_weight_g: null, colors: [], note,
  }] })
  replies[1](result('Latest result'))
  await vi.waitFor(() => expect(replies).toHaveLength(3))
  replies[2](result('Count response'))
  await vi.waitFor(() => expect(document.querySelector<HTMLTableSectionElement>('#events-table')!.textContent).toContain('Latest result'))
  replies[0](result('Stale result'))
  // Drain the released mock response before checking that it was ignored.
  await new Promise<void>(resolve => setTimeout(resolve, 0))
  expect(document.querySelector<HTMLTableSectionElement>('#events-table')!.textContent).toContain('Latest result')
  expect(document.querySelector<HTMLTableSectionElement>('#events-table')!.textContent).not.toContain('Stale result')
})

it('labels events of permanently deleted spools', async () => {
  i18n.setLang('de')
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ total: 1, page: 1, page_size: 50, items: [{
    id: 2, spool_id: null, event_type: 'spool_deleted', event_at: '2026-01-01T12:00:00Z',
    measured_weight_g: null, delta_weight_g: null, note: null, filament_name: 'Recycled PLA', manufacturer_name: 'GST 3D', material_type: 'PLA', colors: [],
  }] })))
  await boot()
  await vi.waitFor(() => expect(document.querySelector<HTMLTableSectionElement>('#events-table')!.textContent).toContain('Gel\u00f6scht'))
  expect(document.querySelector<HTMLTableSectionElement>('#events-table')!.textContent).not.toContain('spool_deleted')
  expect(document.querySelector('#events-table .col-filament')?.textContent).toContain('Recycled PLA')
  expect(document.querySelector('#events-table .col-filament a')).toBeNull()
})

it('rounds event weights to two decimals', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ total: 1, page: 1, page_size: 50, items: [{
    id: 3, spool_id: 8, event_type: 'print_consumption', event_at: '2026-01-01T12:00:00Z',
    measured_weight_g: null, delta_weight_g: -364.7524454132843, note: null, colors: [],
  }] })))
  await boot()
  await vi.waitFor(() => expect(document.querySelector('#events-table .col-weight')?.textContent).toContain('g'))
  const text = document.querySelector('#events-table .col-weight')!.textContent!.trim()
  expect(text).toBe(`${(-364.75).toLocaleString()} g`)
})

it('shows the remaining weight before and after for corrections without a weight of their own', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ total: 1, page: 1, page_size: 50, items: [{
    id: 4, spool_id: 8, event_type: 'manual_adjust', event_at: '2026-01-01T12:00:00Z',
    measured_weight_g: null, delta_weight_g: null, note: null, colors: [],
    meta: { adjustment_type: 'edit', changes: { remaining_weight_g: [890, 880] } },
  }] })))
  await boot()
  await vi.waitFor(() => expect(document.querySelector('#events-table .col-weight')?.textContent?.trim()).toBe('890 → 880 g'))
  const base = { measured_weight_g: null, delta_weight_g: null }
  const changes = (value: unknown) => ({ ...base, meta: { changes: { remaining_weight_g: value } } })
  expect(eventStyle.remainingWeightChange(changes([null, 500]))).toBe('– → 500 g')
  expect(eventStyle.remainingWeightChange(changes('<img>'))).toBe('')
  expect(eventStyle.remainingWeightChange(base)).toBe('')
  expect(eventStyle.remainingWeightChange({ ...changes([890, 880]), delta_weight_g: -10 })).toBe('')
})

it('shows short translated labels for backend event types and the raw text for unknown ones', () => {
  i18n.setLang('de')
  const label = (type: string) => eventStyle.eventTypeLabel(type, i18n.t)
  expect(['print_consumption', 'measurement', 'manual_adjust', 'move_location', 'spool_full', 'empty', 'spool_deleted', 'archived'].map(label))
    .toEqual(['Druck', 'Wiegung', 'Korrektur', 'Umlagerung', 'Spule voll', 'Leer', 'Gelöscht', 'Archiviert'])
  expect(label('custom_status')).toBe('custom_status')
  expect(eventStyle.getEventTypeStyle('print_consumption')).toBe(eventStyle.getEventTypeStyle('consumption'))
})

it('appends a second batch in place and resets it for a new search', async () => {
  i18n.setLang('en')
  const entries = Array.from({ length: 51 }, (_, index) => ({
    id: index + 1, spool_id: index + 1, event_type: 'measurement', event_at: '2026-01-01T12:00:00Z',
    measured_weight_g: 60, delta_weight_g: null, colors: [], note: `Batch item ${index + 1}`,
  }))
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const query = new URL(input, 'http://test').searchParams
    const page = Number(query.get('page') ?? 1)
    const size = Number(query.get('page_size'))
    const items = query.has('search') ? entries.slice(-1) : entries
    return Response.json({ total: items.length, items: items.slice((page - 1) * size, page * size) })
  }))
  await boot()
  const body = document.querySelector<HTMLTableSectionElement>('#events-table')!
  appendTableRowsInHappyDom(body)
  const more = document.querySelector<HTMLButtonElement>('.fm-inventory-more button')!
  await vi.waitFor(() => expect(body.querySelectorAll('tr')).toHaveLength(50))
  const firstRow = body.firstElementChild
  more.click()
  await vi.waitFor(() => expect(body.querySelectorAll('tr')).toHaveLength(51))
  expect(body.firstElementChild).toBe(firstRow)
  const search = document.querySelector<HTMLInputElement>('#filter-search')!
  search.value = 'Batch item 51'
  search.dispatchEvent(new Event('input', { bubbles: true }))
  await vi.waitFor(() => expect(body.querySelectorAll('tr')).toHaveLength(1))
  expect(body.textContent).toContain('Batch item 51')
  expect(more.parentElement!.hidden).toBe(true)
})
