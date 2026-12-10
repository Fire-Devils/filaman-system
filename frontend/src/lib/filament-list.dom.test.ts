// @vitest-environment happy-dom
import { readFileSync } from 'node:fs'
import { transpileModule } from 'typescript'
import { afterEach, expect, it, vi } from 'vitest'
import { astroPageFunction } from '../../tests/helpers/astro-script'
import { escapeHtml, formatNumericRange, getExtraFieldColumnValue, renderExtraFieldColumn } from './extra-fields'
import { toColorSwatchBackground } from './colors'
import { formatPrice } from './format'
import { formatRemainingWeight } from './remaining-weight'
import { columnClassName } from './column-key'
import { fdbContribCell, fdbLinkCell, isFdbLinked, protectionOf, rowSendMode, sendButtonLabel } from './filamentdb-contrib'
import { tableAction } from './table-actions'
import { renderTableGroups } from './table-grouping'

const source = readFileSync('src/pages/filaments/index.astro', 'utf8')
const script = source.slice(source.indexOf('    function renderColorDots'), source.indexOf('    function setupHeaderFilters'))
const render = new Function('escapeHtml', 'formatNumericRange', 'toColorSwatchBackground', 'formatPrice', 'formatRemainingWeight', 'getExtraFieldColumnValue', 'renderExtraFieldColumn', 'columnClassName', 'fdbLinkCell', 'fdbContribCell', 'protectionOf', 'isFdbLinked', 'rowSendMode', 'sendButtonLabel', 'tableAction', 'renderTableGroups', `
  const selectedFilamentIds = new Set(), filamentContribEntries = new Map(), filamentLinkIssues = new Map(), getCurrency = () => 'EUR', t = () => '', inStockActive = () => false;
  const compactPicker = false, selectForSpool = false, createFilamentHref = '/filaments/new', updateBulkBar = () => {};
  const showRowActions = true, filamentColumnCount = 36, canEditFilament = false, canDeleteFilament = false, filamentContribReady = true;
  let fdbCanContribute = false;
  const filamentExtraFields = [{ key: 'notes', label: 'Notes', field_type: 'text' }];
  const filReorder = { applyOrder() {} }, filResize = { refreshColumns() {} };
  ${transpileModule(script, {}).outputText}
  const setCanContribute = value => { fdbCanContribute = value };
  return { renderFilaments, renderGroupedFilaments: items => renderGroupedFilaments(items, 'manufacturer'), filamentContribEntries, setCanContribute };
`)(escapeHtml, formatNumericRange, toColorSwatchBackground, formatPrice, formatRemainingWeight, getExtraFieldColumnValue, renderExtraFieldColumn, columnClassName, fdbLinkCell, fdbContribCell, protectionOf, isFdbLinked, rowSendMode, sendButtonLabel, tableAction, renderTableGroups)

afterEach(() => {
  document.body.innerHTML = ''
  render.filamentContribEntries.clear()
  render.setCanContribute(false)
})

it.each(['renderFilaments', 'renderGroupedFilaments'])('%s renders stored text without interpreting markup', mode => {
  document.body.innerHTML = '<table><tbody id="filaments-table"></tbody></table>'
  const text = '<img src=x onerror=alert(1)> &lt;svg&gt; A&B "grade"'
  const attribute = '" onload="alert(1)'
  render[mode]([{
    id: 1, manufacturer_id: 1, manufacturer: { name: text, logo_url: attribute },
    designation: text, material_type: 'PLA', diameter_mm: 1.75,
    manufacturer_sku: text, ams_compatibility: [text, 'AMS'],
    build_plate_compatibility: [text], spool_material: text, custom_fields: { notes: text },
    colors: [{ color: { name: attribute, hex_code: '#FF0000' } }],
  }])
  for (const column of ['sku', 'build_plates', 'spool_material', 'manufacturer', 'designation', 'cf_notes']) {
    expect(document.querySelector(`.col-${column}`)?.textContent?.trim()).toBe(text)
  }
  expect(document.querySelector('.col-ams')?.textContent).toBe(`${text}, AMS`)
  expect(document.querySelectorAll('img')).toHaveLength(1)
  expect(document.querySelector('img')?.getAttribute('src')).toBe(attribute)
  expect(document.querySelectorAll('[onload], svg:not([aria-hidden]), script')).toHaveLength(0)
  expect(document.querySelector('.col-colors span')?.getAttribute('title')).toBe(attribute)
  const group = document.querySelector<HTMLButtonElement>('tr[data-group] button')
  group?.click()
  group?.click()
  expect(document.querySelectorAll('img')).toHaveLength(1)
  if (group) expect(group.textContent).toContain(text)
})

it('preserves missing-value fallbacks and normal text', () => {
  document.body.innerHTML = '<table><tbody id="filaments-table"></tbody></table>'
  render.renderFilaments([{ id: 1, designation: 'PLA <silk>', material_type: 'PLA', diameter_mm: 1.75,
    ams_compatibility: [], build_plate_compatibility: null, colors: [] }])
  expect(document.querySelector('.col-designation')?.textContent?.trim()).toBe('PLA <silk>')
  for (const column of ['sku', 'ams', 'build_plates', 'spool_material', 'cf_notes']) {
    expect(document.querySelector(`.col-${column}`)?.textContent).toBe('-')
  }
})

it('shows the contribution status in its own column, not next to the designation', () => {
  document.body.innerHTML = '<table><tbody id="filaments-table"></tbody></table>'
  render.filamentContribEntries.set(1, { status: 'pending' })
  render.renderFilaments([
    { id: 1, designation: 'PLA A', material_type: 'PLA', diameter_mm: 1.75, colors: [] },
    { id: 2, designation: 'PLA B', material_type: 'PLA', diameter_mm: 1.75, colors: [] },
  ])
  const rows = document.querySelectorAll('tr[data-filament-row]')
  expect(rows[0].querySelector('.col-designation .fdb-status')).toBeNull()
  expect(rows[0].querySelector('.col-fdb_contrib [data-fdb-status]')?.getAttribute('data-fdb-status')).toBe('pending')
  expect(rows[1].querySelector('.col-fdb_contrib [data-fdb-submitted="false"]')).not.toBeNull()
})

it('labels partial and unknown remaining weight in the table', () => {
  document.body.innerHTML = '<table><tbody id="filaments-table"></tbody></table>'
  const filament = { designation: 'PLA', material_type: 'PLA', colors: [] }
  render.renderFilaments([
    { ...filament, id: 1, total_remaining_weight_g: 750, unknown_remaining_weight_spool_count: 1 },
    { ...filament, id: 2, total_remaining_weight_g: null, unknown_remaining_weight_spool_count: 2 },
    { ...filament, id: 3, total_remaining_weight_g: 0, unknown_remaining_weight_spool_count: 0 },
  ])
  expect([...document.querySelectorAll('.col-total_remaining')].map(cell => cell.textContent))
    .toEqual(['750 g known · 1 unknown', 'Unknown', '0 g'])
})

it('allows linked filaments without contribution history to check for an update', () => {
  document.body.innerHTML = '<table><tbody id="filaments-table"></tbody></table>'
  render.setCanContribute(true)
  render.filamentContribEntries.set(2, { status: 'linked', changed: true })
  const filament = { designation: 'PLA', material_type: 'PLA', colors: [] }
  render.renderFilaments([
    { ...filament, id: 1, custom_fields: { filamentdb_id: 101 } },
    { ...filament, id: 2, custom_fields: { filamentdb_id: 102 } },
    { ...filament, id: 3 },
  ])
  expect(document.querySelector('[data-filament-row="1"] .btn-fdb-send')?.getAttribute('aria-label')).toBe(sendButtonLabel('update'))
  expect(document.querySelector('[data-filament-row="2"] .btn-fdb-send')?.getAttribute('aria-label')).toBe(sendButtonLabel('update'))
  expect(document.querySelector('[data-filament-row="3"] .btn-fdb-send')?.getAttribute('aria-label')).toBe(sendButtonLabel('send'))
})

it.each([false, true])('checks server sendability before opening a row preview (%s)', async sendable => {
  const button = document.createElement('button')
  const signal = new AbortController().signal
  const check = vi.fn(async () => {
    expect(button.disabled).toBe(true)
    return sendable
  })
  const open = vi.fn()
  const alert = vi.fn()
  const run = new Function('isContributionSendable', 'openContributeDialog', 'dialogWindow', 't', 'panelSignal', `
    const reloadAfterFdbChange = () => {};
    let latestContributionAttempt = 0;
    ${astroPageFunction('filaments/index', 'sendFilamentContribution')}
    return sendFilamentContribution;
  `)(check, open, { __fmAlert: alert }, (key: string) => key, signal)
  await run(button, 42)
  expect(check).toHaveBeenCalledWith('filament', 42, signal)
  expect(button.disabled).toBe(false)
  if (sendable) {
    expect(open).toHaveBeenCalledWith(expect.objectContaining({ type: 'filament', localId: 42 }))
    expect(alert).not.toHaveBeenCalled()
  } else {
    expect(open).not.toHaveBeenCalled()
    expect(alert).toHaveBeenCalledWith('fdbContrib.notSendable')
  }
})

it.each(['allowed', 'denied', 'failed'])('ignores a superseded eligibility reply (%s)', async outcome => {
  const stale = Promise.withResolvers<boolean>()
  const open = vi.fn()
  const alert = vi.fn()
  const run = new Function('isContributionSendable', 'openContributeDialog', 'dialogWindow', 'panelSignal', `
    const reloadAfterFdbChange = () => {}, t = key => key, contribErrorMessage = String;
    let latestContributionAttempt = 0;
    ${astroPageFunction('filaments/index', 'sendFilamentContribution')}
    return sendFilamentContribution;
  `)((_type: string, id: number) => id === 1 ? stale.promise : Promise.resolve(true), open, { __fmAlert: alert }, new AbortController().signal)
  const firstButton = document.createElement('button')
  const first = run(firstButton, 1)
  await run(document.createElement('button'), 2)
  if (outcome === 'failed') stale.reject(new Error('offline'))
  else stale.resolve(outcome === 'allowed')
  await first
  expect(firstButton.disabled).toBe(false)
  expect(open).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ localId: 2 }))
  expect(alert).not.toHaveBeenCalled()
})

it.each([[0, 1], [1, 2], [2, 2]])('reports the API deletion count %i for %i requested filaments', async (deleted, requested) => {
  const ids = Array.from({ length: requested }, (_, index) => index + 1)
  const fetch = vi.fn(async () => ({ ok: true, json: async () => ({ success: true, count: deleted }) }))
  const alert = vi.fn()
  const success = vi.fn()
  const run = new Function('fetch', 'dialogWindow', 't', `
    const getCsrfToken = () => '', getAbortSignal = () => undefined, panelSignal = { aborted: false };
    const updateBulkBar = () => {}, loadFilaments = () => {};
    const selectedFilamentIds = new Set(), selectedPickerFilaments = new Map();
    ${astroPageFunction('filaments/index', 'deleteFilaments')}
    return deleteFilaments;
  `)(fetch, { __fmConfirm: async () => ({ confirmed: true, checked: false }), __fmAlert: alert, __fmSuccess: success },
    (key: string, values: Record<string, number> = {}) => [key, values.count, values.skipped])
  await run(ids)

  expect(fetch).toHaveBeenCalledWith('/api/v1/filaments/bulk', expect.objectContaining({
    method: 'DELETE', body: JSON.stringify({ filament_ids: ids, force: false }),
  }))
  if (deleted === requested) {
    expect(success).toHaveBeenCalledWith(['filaments.bulkDeleteSuccess', deleted, undefined])
    expect(alert).not.toHaveBeenCalled()
  } else {
    expect(alert).toHaveBeenCalledWith(['filaments.bulkDeleteIncomplete', deleted, requested - deleted])
    expect(success).not.toHaveBeenCalled()
  }
})
