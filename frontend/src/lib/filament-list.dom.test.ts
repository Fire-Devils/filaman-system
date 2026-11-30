// @vitest-environment happy-dom
import { readFileSync } from 'node:fs'
import { transpileModule } from 'typescript'
import { afterEach, expect, it } from 'vitest'
import { escapeHtml, formatNumericRange, getExtraFieldColumnValue, renderExtraFieldColumn } from './extra-fields'
import { toColorSwatchBackground } from './colors'
import { formatPrice } from './format'
import { formatRemainingWeight } from './remaining-weight'
import { columnClassName } from './column-key'
import { fdbContribCell, fdbLinkCell, protectionOf } from './filamentdb-contrib'

const source = readFileSync('src/pages/filaments/index.astro', 'utf8')
const script = source.slice(source.indexOf('    function renderColorDots'), source.indexOf('    function setupHeaderFilters'))
const render = new Function('escapeHtml', 'formatNumericRange', 'toColorSwatchBackground', 'formatPrice', 'formatRemainingWeight', 'getExtraFieldColumnValue', 'renderExtraFieldColumn', 'columnClassName', 'fdbLinkCell', 'fdbContribCell', 'protectionOf', `
  const selectedFilamentIds = new Set(), filamentContribEntries = new Map(), filamentLinkIssues = new Map(), getCurrency = () => 'EUR', t = () => '', inStockActive = () => false;
  const compactPicker = false, selectForSpool = false, createFilamentHref = '/filaments/new', updateBulkBar = () => {};
  const filamentExtraFields = [{ key: 'notes', label: 'Notes', field_type: 'text' }];
  const filReorder = { applyOrder() {} }, filResize = { refreshColumns() {} };
  ${transpileModule(script, {}).outputText}
  return { renderFilaments, renderGroupedFilaments, filamentContribEntries };
`)(escapeHtml, formatNumericRange, toColorSwatchBackground, formatPrice, formatRemainingWeight, getExtraFieldColumnValue, renderExtraFieldColumn, columnClassName, fdbLinkCell, fdbContribCell, protectionOf)

afterEach(() => { document.body.innerHTML = '' })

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
  expect(document.querySelectorAll('[onload], svg, script')).toHaveLength(0)
  expect(document.querySelector('.col-colors span')?.getAttribute('title')).toBe(attribute)
  const group = document.querySelector<HTMLElement>('tr[data-group]')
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
