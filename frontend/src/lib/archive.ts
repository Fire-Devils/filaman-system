/** Pure helpers for the archive page: query building, period presets, group drill-down, buy-again payload. */

export type ArchiveGroupBy = '' | 'manufacturer' | 'material' | 'year' | 'filament'
export type ArchiveSortKey = 'archived_at' | 'manufacturer' | 'filament' | 'material' | 'purchase_price' | 'consumed_weight_g'

export interface ArchiveColor { name: string | null; hex: string | null }
export interface ArchiveItem {
  id: number
  filament_id: number
  filament_name: string | null
  manufacturer_id: number | null
  manufacturer_name: string | null
  material_type: string | null
  material_subgroup: string | null
  colors: ArchiveColor[]
  lot_number: string | null
  archived_at: string | null
  purchase_date: string | null
  purchase_price: number | null
  remaining_weight_g: number | null
  consumed_weight_g: number
  consumed_unknown: boolean
}
export interface ArchiveGroup { key: string; label: string | null; spool_count: number; consumed_weight_g: number; total_spent: number }
export interface ArchiveTopFilament {
  filament_id: number; filament_name: string | null; manufacturer_name: string | null; material_type: string | null
  colors: ArchiveColor[]; spool_count: number; consumed_weight_g: number; active_spool_count: number
}
export interface ArchiveSummary {
  spool_count: number; consumed_weight_g: number; total_spent: number
  unpriced_count: number; no_consumption_count: number; undated_count: number
}
export interface ArchiveResponse {
  items: ArchiveItem[]
  total: number
  page: number
  page_size: number
  summary: ArchiveSummary
  groups: ArchiveGroup[]
  top_filaments: ArchiveTopFilament[]
  filter_options: { manufacturers: { id: number; name: string }[]; materials: string[]; years: number[]; has_undated: boolean }
}

export interface ArchiveFilters {
  search: string
  manufacturerId: string
  material: string
  /** 'all' | 'this_year' | 'unknown' | 'custom' | 'year:2025' */
  period: string
  from: string
  to: string
  groupBy: ArchiveGroupBy
}

export const archiveSortKeys: ArchiveSortKey[] = ['archived_at', 'manufacturer', 'filament', 'material', 'purchase_price', 'consumed_weight_g']
export const archivePageSizes = [25, 50, 100, 150, 200]
export const archivePageSizeKey = 'filaman-pagesize-archive'
export const duplicateStorageKey = 'filaman_duplicate_spool'

export function defaultArchiveFilters(): ArchiveFilters {
  return { search: '', manufacturerId: '', material: '', period: 'all', from: '', to: '', groupBy: '' }
}

export function hasActiveArchiveFilters(f: ArchiveFilters): boolean {
  return !!(f.search.trim() || f.manufacturerId || f.material || f.period !== 'all' || f.groupBy)
}

export function readArchivePageSize(raw: string | null | undefined): number {
  const size = parseInt(raw || '', 10)
  return archivePageSizes.includes(size) ? size : 50
}

const pad = (n: number) => String(n).padStart(2, '0')
export const isoDate = (d: Date) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`

export interface PeriodParams { from?: string; to?: string; year?: string }

/** Period select value to from/to/year params. Year presets use from/to, `unknown` uses the year=unknown alternative. */
export function periodToParams(period: string, from: string, to: string, today = new Date()): PeriodParams {
  if (period === 'this_year') return yearRange(today.getFullYear())
  if (period === 'unknown') return { year: 'unknown' }
  if (period === 'custom') {
    const out: PeriodParams = {}
    if (from) out.from = from
    if (to) out.to = to
    return out
  }
  const match = /^year:(\d{4})$/.exec(period)
  if (match) return yearRange(Number(match[1]))
  return {}
}

function yearRange(year: number): PeriodParams {
  return { from: `${year}-01-01`, to: `${year}-12-31` }
}

/** True when a custom range is invalid (from after to). The API would answer 422. */
export function isInvalidRange(from: string, to: string): boolean {
  return !!from && !!to && from > to
}

export interface ArchiveQueryOptions {
  page: number
  pageSize: number
  sortKey: ArchiveSortKey
  sortOrder: 'asc' | 'desc'
  /** Include group_by in the query (not for group drill-down requests). */
  withGroups?: boolean
}

export function buildArchiveParams(filters: ArchiveFilters, opts: ArchiveQueryOptions, today = new Date()): URLSearchParams {
  const params = new URLSearchParams({
    page: String(opts.page), page_size: String(opts.pageSize), sort_by: opts.sortKey, sort_order: opts.sortOrder,
  })
  const search = filters.search.trim()
  if (search) params.set('search', search.slice(0, 200))
  if (filters.manufacturerId) params.set('manufacturer_id', filters.manufacturerId)
  if (filters.material) params.set('material', filters.material)
  const period = periodToParams(filters.period, filters.from, filters.to, today)
  for (const [key, value] of Object.entries(period)) if (value) params.set(key, value)
  if (opts.withGroups !== false && filters.groupBy) params.set('group_by', filters.groupBy)
  return params
}

/**
 * Params for expanding a group: the group's own filter is applied IN ADDITION to the current filters.
 * Manufacturer/material/filament groups replace the same-dimension filter (repeated API params would OR).
 * A year group combines with an active from/to period by intersecting the ranges; if they do not overlap
 * the result is null (nothing to load). With period `unknown`, only the `unknown` year group is valid.
 */
export function groupDrilldownParams(base: URLSearchParams, groupBy: ArchiveGroupBy, key: string): URLSearchParams | null {
  const params = new URLSearchParams(base)
  params.delete('group_by')
  params.set('page', '1')
  switch (groupBy) {
    case 'manufacturer': params.set('manufacturer_id', key); return params
    case 'material': params.set('material', key); return params
    case 'filament': params.set('filament_id', key); return params
    case 'year': break
    default: return params
  }
  const baseYear = params.get('year')
  const hasRange = params.has('from') || params.has('to')
  if (key === 'unknown') {
    if (hasRange) return null
    params.set('year', 'unknown')
    return params
  }
  if (baseYear === 'unknown') return null
  const yearFrom = `${key}-01-01`
  const yearTo = `${key}-12-31`
  if (!hasRange) { params.set('year', key); return params }
  const from = [params.get('from'), yearFrom].filter(Boolean).sort().at(-1)!
  const to = [params.get('to'), yearTo].filter(Boolean).sort()[0]!
  if (from > to) return null
  params.set('from', from)
  params.set('to', to)
  params.delete('year')
  return params
}

/** Year groups are only meaningful together with a period when the ranges can overlap; used to disable the select option. */
export function groupByAllowed(groupBy: ArchiveGroupBy, period: string): boolean {
  return !(groupBy === 'year' && period === 'unknown')
}

const duplicateFields = [
  'filament_id', 'initial_total_weight_g', 'empty_spool_weight_g', 'spool_core_weight_g', 'spool_material',
  'spool_outer_diameter_mm', 'spool_width_mm', 'low_weight_threshold_g', 'purchase_price', 'custom_fields',
  'custom_field_definitions',
] as const

/** Whitelist of physical/product fields for "buy again". Identity, tags, location, status, weights and dates are never copied. */
export function buildDuplicatePayload(spool: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  for (const key of duplicateFields) if (spool[key] !== undefined) out[key] = spool[key]
  return out
}

export function nextSort(current: { key: ArchiveSortKey; order: 'asc' | 'desc' }, key: ArchiveSortKey) {
  if (current.key === key) return { key, order: current.order === 'asc' ? 'desc' as const : 'asc' as const }
  return { key, order: key === 'archived_at' || key === 'consumed_weight_g' || key === 'purchase_price' ? 'desc' as const : 'asc' as const }
}

/** Bar widths in percent relative to the largest value. */
export function barWidths(values: number[]): number[] {
  const max = Math.max(0, ...values)
  return values.map(v => max > 0 && v > 0 ? Math.max(2, (v / max) * 100) : 0)
}

export function formatGrams(value: number): string {
  return value >= 1000 ? `${(value / 1000).toFixed(2)} kg` : `${Math.round(value)} g`
}

export function getPageNumbers(page: number, totalPages: number): (number | string)[] {
  if (totalPages <= 7) return Array.from({ length: totalPages }, (_, i) => i + 1)
  const pages = new Set([1, totalPages])
  for (let i = Math.max(2, page - 1); i <= Math.min(totalPages - 1, page + 1); i++) pages.add(i)
  const sorted = [...pages].sort((a, b) => a - b)
  const result: (number | string)[] = []
  sorted.forEach((p, i) => {
    if (i > 0 && p - sorted[i - 1] > 1) result.push('…')
    result.push(p)
  })
  return result
}

export function normalizeHex(hex: string | null | undefined): string {
  const value = (hex || '').trim()
  if (!value) return ''
  return value.startsWith('#') ? value : `#${value}`
}
