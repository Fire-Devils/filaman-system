import type { ColumnFilterValue } from './table-column-filters'

type ColorOption = { value: string; colorStops?: { id: number }[]; color_stops?: { id: number }[] }

/** Retain URL color IDs even when no facet supplies their display label. */
export function colorFilterFromIds(rawIds: string[], options: ColorOption[]): ColumnFilterValue | null {
  const wanted = new Set(rawIds.filter(value => /^\d+$/.test(value)).map(Number).filter(id => Number.isSafeInteger(id) && id > 0))
  const matched = new Set<number>()
  const stopsByName = new Map<string, Set<number>>()
  for (const option of options) {
    if (!option.value) continue
    for (const { id } of option.colorStops ?? option.color_stops ?? []) {
      if (!wanted.has(id)) continue
      const ids = stopsByName.get(option.value) ?? new Set<number>()
      ids.add(id)
      stopsByName.set(option.value, ids)
      matched.add(id)
    }
  }
  // IDs without a facet must fit PostgreSQL's signed integer column.
  const unlisted = [...wanted].filter(id => id <= 2 ** 31 - 1 && !matched.has(id))
  if (unlisted.length) stopsByName.set('#color', new Set([...(stopsByName.get('#color') ?? []), ...unlisted]))
  if (!stopsByName.size) return null
  return {
    type: 'multi',
    values: [...stopsByName.keys()],
    colorStopIds: [...stopsByName].map(([name, ids]) => [name, [...ids]]),
  }
}
