import { astroPageFunction } from '../../tests/helpers/astro-script'
import { expect, it, vi } from 'vitest'
import { colorFilterFromIds } from './color-library-links'

it('retains color IDs with and without a facet label', () => {
  const options = [
    { value: 'Red', color_stops: [{ id: 1 }, { id: 2 }] },
    { value: 'Blue', colorStops: [{ id: 3 }] },
  ]
  expect(colorFilterFromIds(['2', '3'], options)).toEqual({
    type: 'multi', values: ['Red', 'Blue'], colorStopIds: [['Red', [2]], ['Blue', [3]]],
  })
  expect(colorFilterFromIds(['2', '99', 'abc', '', '0', '-1', '1e2', '9007199254740992', '2147483648'], options)).toEqual({
    type: 'multi', values: ['Red', '#color'], colorStopIds: [['Red', [2]], ['#color', [99]]],
  })
  expect(colorFilterFromIds(['abc', '2147483648'], options)).toBeNull()
  expect(colorFilterFromIds(['2147483647'], [])).toEqual({
    type: 'multi', values: ['#color'], colorStopIds: [['#color', [2147483647]]],
  })
  expect(colorFilterFromIds(['2147483648'], [{ value: 'Red', colorStops: [{ id: 2147483648 }] }])).toEqual({
    type: 'multi', values: ['Red'], colorStopIds: [['Red', [2147483648]]],
  })
})

it.each([
  ['filaments', [{ value: 'Red', color_stops: [{ id: 5 }] }]],
  ['spools', null],
])('%s page presets the colors filter from color_id even when a facet is missing', (page, colors) => {
  const run = (search: string) => {
    const columnFilters: Record<string, unknown> = {}
    const setValue = vi.fn()
    const removeFilterUrlParams = vi.fn()
    const deps = {
      urlParams: new URLSearchParams(search), columnFilters, colorFilterFromIds, removeFilterUrlParams,
      updateFilterResets: vi.fn(), filHeaderFilters: { setValue }, splHeaderFilters: { setValue },
      spoolFilterFacets: { by_status: { 1: { colors: [{ value: 'Red', color_stops: [{ id: 5 }] }] } } },
    }
    const names = Object.keys(deps).join(',')
    const fn = new Function(...Object.keys(deps), `${astroPageFunction(`${page}/index`, 'applyUrlColorFilter')}; return applyUrlColorFilter;`)(...Object.values(deps))
    fn(colors)
    return { columnFilters, setValue, removeFilterUrlParams, names }
  }
  const hit = run('?color_id=5')
  expect(hit.columnFilters.colors).toEqual({ type: 'multi', values: ['Red'], colorStopIds: [['Red', [5]]] })
  expect(hit.setValue).toHaveBeenCalledWith('colors', hit.columnFilters.colors)
  expect(hit.removeFilterUrlParams).toHaveBeenCalledWith('color_id')
  const miss = run('?color_id=404')
  expect(miss.columnFilters.colors).toEqual({ type: 'multi', values: ['#color'], colorStopIds: [['#color', [404]]] })
  expect(miss.setValue).toHaveBeenCalledWith('colors', miss.columnFilters.colors)
  expect(run('?color_id=abc&color_id=').columnFilters.colors).toBeUndefined()
  expect(run('?color_id=5&color_id=&color_id=2147483648').columnFilters.colors).toEqual(hit.columnFilters.colors)
})
