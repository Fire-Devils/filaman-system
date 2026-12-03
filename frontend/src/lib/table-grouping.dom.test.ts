// @vitest-environment happy-dom
import { expect, it, vi } from 'vitest'
import { emptyColumnFilter, inventoryColorGroup, matchesColorFilter } from './table-column-filters'
import { initTableGrouping, renderTableGroups, restoreGroupColumn } from './table-grouping'

it('assigns one family per swatch and one group per inventory row', () => {
  expect(inventoryColorGroup(['#0000ff', '#0066ff']).key).toBe('blue')
  expect(inventoryColorGroup(['#ff0000', '#0000ff']).key).toBe('multicolor')
  expect(inventoryColorGroup(['#fc3f00']).key).toBe('orange')
  expect(inventoryColorGroup(['#000000']).key).toBe('black')
  expect(inventoryColorGroup(['#ffffff']).key).toBe('white')
  expect(inventoryColorGroup(['#808080']).key).toBe('grey')
  expect(inventoryColorGroup(['invalid']).key).toBe('none')
  expect(inventoryColorGroup(['#FF000080']).key).toBe('red')
  expect(inventoryColorGroup(['#0000FF', '#FF000080']).key).toBe('multicolor')
  expect(inventoryColorGroup(['#FF000000', '#0000FF']).key).toBe('blue')
  expect(inventoryColorGroup(['#FF000000']).key).toBe('clear')
})

it('uses the existing neutral filter presets, including their brightness gap', () => {
  const filter = emptyColumnFilter('color')
  if (filter.type !== 'color') throw new Error('Expected a color filter')
  for (const [hex, group] of [['#303030', 'black'], ['#404040', 'other'], ['#606060', 'grey']] as const) {
    const matchingPreset = (['black', 'grey'] as const).find(mode => matchesColorFilter(hex, { ...filter, mode }))
    expect(matchingPreset ?? 'other').toBe(group)
    expect(inventoryColorGroup([hex]).key).toBe(group)
  }
})

it('restores checkbox preferences and validates saved columns', () => {
  const columns = { colors: '', manufacturer: '' }
  expect(restoreGroupColumn(true, columns, 'manufacturer')).toBe('manufacturer')
  expect(restoreGroupColumn('colors', columns, 'manufacturer')).toBe('colors')
  expect(restoreGroupColumn('toString', columns, 'manufacturer')).toBeNull()
  expect(restoreGroupColumn(false, columns, 'manufacturer')).toBeNull()
})

it('switches one grouping at a time without triggering sorting and can clear from the toolbar', () => {
  document.body.innerHTML = '<input id="filter-search"><button data-clear-group hidden><span></span></button><table><thead><tr><th class="col-colors"></th><th class="col-material"></th></tr></thead></table>'
  const table = document.querySelector('table')!
  const clear = document.querySelector<HTMLButtonElement>('[data-clear-group]')!
  const sort = vi.fn()
  table.tHead!.addEventListener('click', sort)
  const change = vi.fn()
  const grouping = initTableGrouping(table, clear, { colors: 'Colors', material: 'Material' }, null, change, new AbortController().signal)
  const [colors, material] = table.querySelectorAll<HTMLButtonElement>('.fm-header-group-trigger')
  colors.click()
  expect(grouping.active).toBe('colors')
  material.click()
  expect(grouping.active).toBe('material')
  expect([colors, material].map(button => button.getAttribute('aria-pressed'))).toEqual(['false', 'true'])
  expect(sort).not.toHaveBeenCalled()
  expect(clear.hidden).toBe(false)
  clear.click()
  expect(grouping.active).toBeNull()
  expect(clear.hidden).toBe(true)
  expect(change).toHaveBeenCalledTimes(3)
})

it('keeps row order within groups and collapses only the selected group', () => {
  document.body.innerHTML = '<table><thead><tr><th></th><th></th></tr></thead><tbody></tbody></table>'
  const body = document.querySelector('tbody')!
  const items = [{ id: 3, name: 'PLA' }, { id: 1, name: '<PETG>' }, { id: 2, name: 'PLA' }]
  const change = vi.fn()
  renderTableGroups(body, items, row => ({ key: row.name, label: row.name }),
    row => `<tr data-item="${row.id}"><td>${row.id}</td><td></td></tr>`, rows => String(rows.length), change, 'material')
  const [first, second] = body.querySelectorAll<HTMLButtonElement>('button')
  expect(first.textContent).toContain('PLA')
  expect(second.textContent).toContain('<PETG>')
  expect([...body.querySelectorAll('[data-item]')].map(row => row.getAttribute('data-item'))).toEqual(['3', '2', '1'])
  first.click()
  expect(first.getAttribute('aria-expanded')).toBe('false')
  expect([...body.querySelectorAll('[data-item][hidden]')]).toHaveLength(2)
  expect(change).toHaveBeenCalledOnce()
})

it('keeps collapse and keyboard focus on the same group after rows reorder', () => {
  document.body.innerHTML = '<table><tbody></tbody></table>'
  const body = document.querySelector('tbody')!
  const items = [{ id: 1, name: 'PLA' }, { id: 2, name: 'PETG' }]
  const draw = (rows: typeof items, column: string) => renderTableGroups(body, rows,
    row => ({ key: row.name, label: row.name }),
    row => `<tr data-item="${row.id}"><td>${row.id}</td></tr>`,
    group => String(group.length), () => {}, column)

  draw(items, 'material')
  const first = body.querySelector('button')!
  first.focus()
  first.click()
  draw([{ id: 3, name: 'PETG' }, ...items], 'material')
  const [petg, pla] = body.querySelectorAll('button')
  expect(petg.getAttribute('aria-expanded')).toBe('true')
  expect(pla.getAttribute('aria-expanded')).toBe('false')
  expect(body.querySelector('[data-item="1"]')?.hasAttribute('hidden')).toBe(true)
  expect(document.activeElement).toBe(pla)

  draw(items, 'manufacturer')
  expect(body.querySelector('button')?.getAttribute('aria-expanded')).toBe('true')
})
