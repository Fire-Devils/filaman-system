import { astroPageFunction } from '../../tests/helpers/astro-script'
import { expect, it, vi } from 'vitest'
import { colorFilterFromIds } from './color-library-links'
import type { HeaderFilterOption } from './table-column-filters'

const production = astroPageFunction('filaments/index', 'populateFilterDropdowns')

it.each([false, true])('clears unavailable filament colors after failed facets, preserving aborts (aborted=%s)', async (aborted) => {
  const original: HeaderFilterOption[] = [{ value: 'Blue', label: 'Blue', colorHexes: ['#0000FF'] }]
  let colors = original
  const applyUrlColorFilter = vi.fn()
  const populate = new Function('getAbortSignal', 'cachedFetch', 'CACHE_KEYS', 'filHeaderFilters', 'isAbortError', 'console', 'applyUrlColorFilter', `${production}; return populateFilterDropdowns;`)(
    () => undefined, async () => { throw new Error('Offline') }, { FILAMENT_FILTER_OPTIONS: 'test' },
    { setOptions: (key: string, options: HeaderFilterOption[]) => { if (key === 'colors') colors = options } },
    () => aborted, { error: () => {} }, applyUrlColorFilter,
  )
  await populate()
  expect(colors).toEqual(aborted ? original : [])
  expect(applyUrlColorFilter.mock.calls).toEqual(aborted ? [] : [[[]]])
})

it('preserves a cleared color filter when facets refresh after opening a color link', () => {
  const urlParams = new URLSearchParams('color_id=19')
  const columnFilters: Record<string, unknown> = {}
  const applyUrlColorFilter = new Function('urlParams', 'columnFilters', 'colorFilterFromIds', `
    const filHeaderFilters = null, updateFilterResets = () => {}, removeFilterUrlParams = () => {};
    ${astroPageFunction('filaments/index', 'applyUrlColorFilter')}
    return applyUrlColorFilter;
  `)(urlParams, columnFilters, colorFilterFromIds)
  const facets = [{ value: 'Blue', color_stops: [{ id: 19 }] }]
  applyUrlColorFilter(facets)
  expect(columnFilters.colors).toEqual({ type: 'multi', values: ['Blue'], colorStopIds: [['Blue', [19]]] })
  delete columnFilters.colors

  applyUrlColorFilter(facets)
  expect(columnFilters.colors).toBeUndefined()
})
