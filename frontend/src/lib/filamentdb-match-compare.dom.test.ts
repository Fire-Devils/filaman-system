// @vitest-environment happy-dom
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('./auth', () => ({ getMe: async () => ({ id: 1 }), hasPermission: () => true }))
import { api } from './api'
import { openContributeDialog, localCompareValues, type ContribPreview } from './filamentdb-contrib'
import {
  bindCompare, buildCompareRows, normalizeValue, renderCompareBox, renderCompareTable, renderMatchInfo,
} from './filamentdb-match-compare'

const match = { id: 5, label: 'Enzo Red', score: 0.9, details: { material: 'PLA', diameter_mm: 1.75, hex_color: '#FF0000', sku: 'A-1', color_name: 'Red' } }

describe('buildCompareRows', () => {
  it('marks differing rows only, normalizing case, numbers and hex', () => {
    const rows = buildCompareRows('filament', match, { designation: 'Enzo', temp_nozzle_min: 200 }, {
      material: ' pla ', diameter_mm: '1.750', hex_color: '#ff0000', sku: 'B-2', designation: 'enzo', temp_nozzle_min: 210, color_name: undefined,
    })
    const by = Object.fromEntries(rows.map(r => [r.key, r]))
    expect(by.material.diff).toBe(false)
    expect(by.diameter_mm.diff).toBe(false)
    expect(by.hex_color.diff).toBe(false)
    expect(by.designation.diff).toBe(false)
    expect(by.sku.diff).toBe(true)
    expect(by.temp_nozzle_min.diff).toBe(true)
    // nur eine Seite vorhanden: keine Abweichung, Zeile bleibt sichtbar
    expect(by.color_name.diff).toBe(false)
    expect(by.color_name.local).toBeUndefined()
    // beide leer: Zeile entfällt
    expect(by.density_g_cm3).toBeUndefined()
  })

  it('normalizes values', () => {
    expect(normalizeValue('hex', 'FF00aa')).toBe('#ff00aa')
    expect(normalizeValue('number', '1,75')).toBe('1.75')
    expect(normalizeValue('bool', 'true')).toBe('1')
    expect(normalizeValue('bool', false)).toBe('0')
  })

  it('reads nested remote values and the first colour as fallback', () => {
    const rows = buildCompareRows('filament', { id: 1 }, { manufacturer: { name: 'Acme' }, material: { name: 'PETG' }, colors: [{ hex_code: '#00ff00' }] }, { hex_color: '#00FF00' })
    const by = Object.fromEntries(rows.map(r => [r.key, r]))
    expect(by.manufacturer.remote).toBe('Acme')
    expect(by.material.remote).toBe('PETG')
    expect(by.hex_color.diff).toBe(false)
  })
})

describe('rendering', () => {
  it('treats #rrggbbff as opaque and shows alpha swatches with the original text', () => {
    expect(normalizeValue('hex', '#FF0000FF')).toBe(normalizeValue('hex', '#ff0000'))
    expect(normalizeValue('hex', '#FF000080')).not.toBe(normalizeValue('hex', '#ff0000'))
    const html = renderMatchInfo('filament', { id: 1, details: { hex_color: '#FF000080' } })
    expect(html).toContain('rgba(255, 0, 0, 0.502)')
    expect(html).toContain('#FF000080')
    expect(renderMatchInfo('filament', { id: 1, details: { hex_color: '#ff0000;x' } })).not.toContain('fdb-swatch')
  })

  it('escapes hostile values and shows a non-color diff indicator', () => {
    const evil = '<img src=x onerror=alert(1)>'
    const rows = buildCompareRows('filament', { id: 1, details: { sku: evil, hex_color: '#12345"><b>' } }, undefined, { sku: 'x', hex_color: evil })
    const html = renderCompareTable(rows, [{ label: evil, remote: evil, local: evil }])
    expect(html).not.toContain('<img')
    expect(html).not.toContain('<b>')
    expect(html).toContain('&lt;img')
    expect(html).toContain('fdb-cmp-diff')
    expect(html).toContain('≠')
    expect(html).toContain('fm-sr-only')
  })

  it('renders a short info line from details and omits missing values', () => {
    const html = renderMatchInfo('filament', { id: 1, details: { material: '<b>PLA</b>', diameter_mm: 1.75, hex_color: '#ff0000', sku: 'A-1' } })
    expect(html).toContain('&lt;b&gt;PLA')
    expect(html).toContain('1.75 mm')
    expect(html).toContain('fdb-swatch')
    expect(html).toContain('A-1')
    expect(renderMatchInfo('filament', { id: 2 })).toBe('')
  })
})

describe('bindCompare (lazy loading)', () => {
  beforeEach(() => { vi.restoreAllMocks() })

  function setup() {
    document.body.innerHTML = `<div id="root">${renderCompareBox('data-t', 'filament:5', '<button data-fdb-link="5">x</button>')}</div>`
    const root = document.getElementById('root')!
    bindCompare(root, 'data-t', () => ({ type: 'filament', match, local: { sku: 'B-2' } }))
    return root.querySelector('details')!
  }
  const open = async (box: HTMLDetailsElement) => {
    box.open = true
    box.dispatchEvent(new Event('toggle'))
    await new Promise(r => setTimeout(r, 0))
  }

  it('loads the remote entry once on first open and renders the table', async () => {
    const get = vi.spyOn(api, 'get').mockResolvedValue({ sku: 'A-1', temp_bed: 60 })
    const box = setup()
    await open(box)
    await open(box)
    expect(get).toHaveBeenCalledTimes(1)
    expect(get).toHaveBeenCalledWith('/filamentdb/filaments/5')
    expect(box.querySelector('.fdb-cmp-diff')).not.toBeNull()
    expect(box.textContent).toContain('60')
  })

  it('falls back to match.details when loading fails', async () => {
    vi.spyOn(api, 'get').mockRejectedValue(new Error('boom'))
    const box = setup()
    await open(box)
    expect(box.querySelector('[role="status"]')).not.toBeNull()
    expect(box.textContent).toContain('A-1')
  })
})

describe('Feld übernehmen', () => {
  const rows = buildCompareRows('filament', match, { designation: 'Enzo' }, { material: 'PLA Silk+', designation: 'Enzo', sku: 'B-2' })

  it('shows the checkbox only on differing adoptable rows and only when linking is possible', () => {
    const withAdopt = renderCompareTable(rows, [], new Set(['material']))
    expect(withAdopt).toMatch(/data-fdb-adopt="material" checked/)
    expect(withAdopt).not.toContain('data-fdb-adopt="sku"') // abweichend, aber nicht übernehmbar
    expect(withAdopt).not.toContain('data-fdb-adopt="designation"') // gleich
    expect(withAdopt).toContain('fdb-cmp-adopt-hint')
    expect(renderCompareTable(rows)).not.toContain('data-fdb-adopt')
  })

  it('tracks ticks in the set owned by the caller', async () => {
    document.body.innerHTML = `<div id="root">${renderCompareBox('data-t', 'filament:5')}</div>`
    const root = document.getElementById('root')!
    const adopt = new Set<string>()
    bindCompare(root, 'data-t', () => ({ type: 'filament', match, local: { material: 'PLA Silk+' }, adopt }))
    vi.spyOn(api, 'get').mockResolvedValue({})
    const box = root.querySelector('details')!
    box.open = true
    box.dispatchEvent(new Event('toggle'))
    await new Promise(r => setTimeout(r, 0))
    const input = box.querySelector<HTMLInputElement>('[data-fdb-adopt="material"]')!
    input.checked = true
    input.dispatchEvent(new Event('change', { bubbles: true }))
    expect([...adopt]).toEqual(['material'])
    input.checked = false
    input.dispatchEvent(new Event('change', { bubbles: true }))
    expect(adopt.size).toBe(0)
  })

  it('send dialog passes the ticked fields as adopt_fields', async () => {
    const preview = {
      type: 'filament', local_id: 3, mode: 'create', payload: { sku: 'A-1' }, display: { material_id: 'PLA Silk+' },
      matches: [match], blockers: [], dependencies: [],
    } as unknown as ContribPreview
    vi.restoreAllMocks()
    vi.spyOn(api, 'get').mockResolvedValue({})
    const post = vi.spyOn(api, 'post').mockImplementation(async (url: string) => (url.endsWith('/preview') ? preview : { status: 'linked' }) as never)
    HTMLDialogElement.prototype.showModal ??= function () { this.setAttribute('open', '') }
    await openContributeDialog({ type: 'filament', localId: 3 })
    const dialog = document.getElementById('fdb-contrib-dialog')!
    const box = dialog.querySelector<HTMLDetailsElement>('details[data-fdb-cmp]')!
    box.open = true
    box.dispatchEvent(new Event('toggle'))
    await new Promise(r => setTimeout(r, 0))
    const input = dialog.querySelector<HTMLInputElement>('[data-fdb-adopt="material"]')!
    input.checked = true
    input.dispatchEvent(new Event('change', { bubbles: true }))
    dialog.querySelector<HTMLButtonElement>('[data-fdb-link="5"]')!.click()
    await new Promise(r => setTimeout(r, 0))
    expect(post).toHaveBeenCalledWith('/filamentdb/contributions/submit', expect.objectContaining({ action: 'link', match_id: 5, adopt_fields: ['material'] }))
  })
})

describe('send dialog', () => {
  it('keeps the link button working inside the comparison', async () => {
    const preview: ContribPreview = {
      type: 'filament', local_id: 3, mode: 'create', payload: { sku: 'B-2', diameter_mm: 1.75 }, display: { manufacturer_id: 'Acme' },
      matches: [match], blockers: [], dependencies: [],
    } as unknown as ContribPreview
    const post = vi.spyOn(api, 'post').mockImplementation(async (url: string) => (url.endsWith('/preview') ? preview : { status: 'linked' }) as never)
    HTMLDialogElement.prototype.showModal ??= function () { this.setAttribute('open', '') }
    await openContributeDialog({ type: 'filament', localId: 3 })
    const dialog = document.getElementById('fdb-contrib-dialog')!
    const link = dialog.querySelector<HTMLButtonElement>('details [data-fdb-link="5"]')
    expect(link).not.toBeNull()
    expect(dialog.querySelector('.fdb-match-info')?.textContent).toContain('PLA')
    link!.click()
    await new Promise(r => setTimeout(r, 0))
    expect(post).toHaveBeenCalledWith('/filamentdb/contributions/submit', expect.objectContaining({ action: 'link', match_id: 5 }))
    expect(localCompareValues('filament', { sku: 'x' }, { material_id: 'PLA' }).material).toBe('PLA')
  })
})
