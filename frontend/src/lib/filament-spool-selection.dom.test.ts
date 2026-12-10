// @vitest-environment happy-dom
import { readFileSync } from 'node:fs'
import { transpileModule } from 'typescript'
import { afterEach, expect, it, vi } from 'vitest'
import { escapeHtml, formatNumericRange } from './extra-fields'
import { toColorSwatchBackground } from './colors'
import { formatPrice } from './format'
import { formatRemainingWeight } from './remaining-weight'
import { tableAction } from './table-actions'
import { focusSearchIfGroupHeadingFocused, renderTableGroups } from './table-grouping'

const listSource = readFileSync('src/pages/filaments/index.astro', 'utf8')
const createSource = readFileSync('src/pages/filaments/new.astro', 'utf8')
const compile = (script: string) => transpileModule(script, {}).outputText

afterEach(() => { document.body.innerHTML = ''; sessionStorage.clear(); vi.unstubAllGlobals() })

it.each(['', '?select_for_spool=1', '?select_for_spool=0'])('keeps list navigation and selection controls consistent for %s', search => {
  document.body.innerHTML = listSource.slice(listSource.indexOf('<Layout'), listSource.indexOf('  <script>'))
  const setup = listSource.slice(listSource.indexOf('    const urlParams'), listSource.indexOf('    const normalizeSavedValues'))
  const render = listSource.slice(listSource.indexOf('    function renderColorDots'), listSource.indexOf('    function setupHeaderFilters'))
  const bulk = listSource.slice(listSource.indexOf('    const selectionLimit'), listSource.indexOf('  </script>'))
  const runtime = new Function('window', 'document', 't', 'escapeHtml', 'formatNumericRange', 'toColorSwatchBackground', 'formatPrice', 'formatRemainingWeight', 'tableAction', 'renderTableGroups', 'focusSearchIfGroupHeadingFocused', `
    const selectedFilamentIds = new Set(), filamentContribEntries = new Map(), filamentLinkIssues = new Map(), protectionOf = () => null, fdbLinkCell = () => '', fdbContribCell = () => '', mountConnectBanner = async () => {}, panelSignal = undefined, getCurrency = () => 'EUR', compactPicker = false;
    const readInStock = () => false, writeInStock = () => {}, applyFiltersAndRender = () => {};
    const loadContribContext = async () => ({ canContribute: false }), openBulkSendDialog = async () => {};
    const canEditFilament = true, canDeleteFilament = true, fdbCanContribute = false;
    const selectedPickerFilaments = new Map(), filamentPlugins = undefined;
    const filamentList = new Map([17, 18].map(id => [id, {
      id, manufacturer_id: id - 16, designation: 'PLA', material_type: 'PLA', record_token: String(id),
    }]));
    const filamentExtraFields = [];
    const columnFilters = {}, getFilterValues = () => ({ search: '' }), isEffectiveColumnFilterActive = () => false;
    const filReorder = { applyOrder() {} }, filResize = { refreshColumns() {} };
    ${compile(setup)}
    ${compile(render)}
    ${compile(bulk)}
    return { renderFilaments, renderGroupedFilaments: items => renderGroupedFilaments(items, 'manufacturer'), updateBulkBar, toggleFilamentSelection, selectedFilamentIds };
  `)({ location: { search } }, document, (key: string) => key, escapeHtml, formatNumericRange, toColorSwatchBackground, formatPrice, formatRemainingWeight, tableAction, renderTableGroups, focusSearchIfGroupHeadingFocused)

  const selecting = search === '?select_for_spool=1'
  expect(document.querySelector('h1')?.textContent).toBe(selecting ? 'spools.selectFilament' : 'Filaments')
  expect(document.querySelector<HTMLElement>('#filter-in-stock-control')?.hidden).toBe(selecting)
  expect(document.querySelector('#add-filament')?.getAttribute('href')).toBe(selecting ? '/filaments/new?create_spool=1' : '/filaments/new')
  expect(document.querySelector<HTMLAnchorElement>('#spool-selection-back')?.hidden).toBe(!selecting)
  expect(document.querySelector('#spool-selection-back')?.getAttribute('href')).toBe('/spools')
  expect(document.querySelector<HTMLAnchorElement>('#spool-selection-import')?.hidden).toBe(!selecting)
  expect(document.querySelector('#spool-selection-import')?.getAttribute('href')).toBe('/spools/new?from_tag=1')
  expect(document.querySelector<HTMLElement>('#bulk-action-bar')?.style.display).toBe(selecting ? 'none' : '')
  if (selecting) {
    const header = document.querySelector('thead th')!
    expect(header.getAttribute('aria-label')).toBe('common.select')
    expect(header.textContent).toBe('')
  }
  expect(() => runtime.updateBulkBar()).not.toThrow()
  runtime.toggleFilamentSelection(17, true)
  expect(runtime.selectedFilamentIds.size).toBe(selecting ? 0 : 1)
  runtime.toggleFilamentSelection(17, false)
  if (selecting) {
    for (const button of document.querySelectorAll<HTMLButtonElement>('#bulk-action-bar button')) button.click()
    expect(document.querySelector('#bulk-prompt-modal')?.classList.contains('open')).toBe(false)
  }

  for (const render of [runtime.renderFilaments, runtime.renderGroupedFilaments]) {
    render([{ id: 17, designation: 'PLA "silk"', material_type: 'PLA', colors: [] }])
    const row = document.querySelector('#filaments-table tr:not([data-group])')!
    expect(row.getAttribute('onclick')).toContain(selecting ? '/spools/new?filament_id=17' : '/filaments/17')
    const select = row.querySelector<HTMLAnchorElement>('td:first-child a')
    if (selecting) {
      expect(select?.getAttribute('href')).toBe('/spools/new?filament_id=17')
      expect(select?.getAttribute('aria-label')).toContain('PLA "silk"')
      expect(select?.getAttribute('title')).toBe(select?.getAttribute('aria-label'))
      expect(select?.textContent).toBe('')
      expect(select?.querySelector('svg[aria-hidden="true"] use')?.getAttribute('href')).toBe('/icons.svg?v=2#icon-status')
      expect(select?.getAttribute('onclick')).toBeNull()
      expect(select?.getAttribute('tabindex')).toBeNull()
      expect(row.querySelector('.bulk-checkbox')).toBeNull()
      expect(row.querySelector('[data-column-actions]')).toBeNull()
    } else {
      expect(select).toBeNull()
      expect(row.querySelector('.bulk-checkbox')).not.toBeNull()
      expect(row.querySelector('[data-column-actions] .btn-edit')?.getAttribute('href')).toBe('/filaments/17?edit=1')
    }
    render([])
    expect(document.querySelector('#filaments-table a')?.getAttribute('href')).toBe(selecting ? '/filaments/new?create_spool=1' : '/filaments/new')
  }
  if (!selecting) {
    const filament = { designation: 'PLA', material_type: 'PLA', colors: [] }
    runtime.renderGroupedFilaments([
      { ...filament, id: 17, manufacturer_id: 1, manufacturer: { name: 'One' } },
      { ...filament, id: 18, manufacturer_id: 2, manufacturer: { name: 'Two' } },
    ])
    const groups = document.querySelectorAll<HTMLButtonElement>('tr[data-group] button')
    groups[0].click()
    const selectAll = document.querySelector<HTMLInputElement>('#bulk-select-all')!
    selectAll.click()
    expect([...runtime.selectedFilamentIds]).toEqual([18])
    groups[1].click()
    expect(selectAll.disabled).toBe(true)
    expect([...runtime.selectedFilamentIds]).toEqual([18])
    groups[0].click()
    expect(selectAll.disabled).toBe(false)
    expect(selectAll.checked).toBe(false)
    groups[0].focus()
    runtime.renderGroupedFilaments([])
    expect(document.activeElement).toBe(document.getElementById('filter-search'))
  }
  if (selecting) {
    sessionStorage.setItem('filaman_spool_create_draft', '{"fields":{"spool_quantity":"3"}}')
    sessionStorage.setItem('filaman_duplicate_spool', '{"rfid_uid":"AABBCCDD"}')
    document.getElementById('spool-selection-back')!.dispatchEvent(new Event('click'))
    expect(sessionStorage.getItem('filaman_spool_create_draft')).toBeNull()
    expect(sessionStorage.getItem('filaman_duplicate_spool')).toBe('{"rfid_uid":"AABBCCDD"}')
  }
})

it.each(['', '?create_spool=1', '?create_spool=0'])('returns a newly created filament to the right flow for %s', async search => {
  document.body.innerHTML = '<a class="detail-back-link" href="/filaments"></a><a id="filament-form-cancel" href="/filaments"></a><form id="filament-form"></form>'
  let options: { onSubmit: (payload: { scalar: object, colors: unknown[] }) => Promise<void> } | undefined
  const fakeWindow = { location: { search, href: '' } }
  const fetch = vi.fn(async () => ({ ok: true, json: async () => ({ id: 31 }) }))
  const script = createSource.slice(createSource.indexOf('  <script>') + '  <script>'.length, createSource.indexOf('  </script>')).replace(/^\s*import .*$/gm, '')
  const run = new Function('window', 'document', 'sessionStorage', 'fetch', 'initI18n', 't', 'getAbortSignal', 'isAbortError', 'CACHE_KEYS', 'invalidateCachePrefix', 'createFilamentFormController', `return (async () => { ${compile(script)} })()`)
  await run(fakeWindow, document, { getItem: () => null }, fetch, async () => {}, (key: string) => key, () => undefined, () => false, { FILAMENTS: 'filaments' }, vi.fn(), (value: typeof options) => {
    options = value
    return { loadReferenceData: async () => {} }
  })
  const returnHref = search === '?create_spool=1' ? '/filaments?select_for_spool=1' : '/filaments'
  for (const link of document.querySelectorAll('a')) expect(link.getAttribute('href')).toBe(returnHref)
  await options!.onSubmit({ scalar: { designation: 'PLA' }, colors: [] })
  expect(fakeWindow.location.href).toBe(search === '?create_spool=1' ? '/spools/new?filament_id=31' : '/filaments/31')
  expect(fetch.mock.calls).toHaveLength(1)
})
