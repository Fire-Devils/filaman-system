import { describe, expect, it } from 'vitest'
import {
  barWidths, buildArchiveParams, buildDuplicatePayload, defaultArchiveFilters, groupDrilldownParams,
  isInvalidRange, nextSort, periodToParams, readArchivePageSize,
} from './archive'

const today = new Date(2026, 10, 28)
const opts = { page: 2, pageSize: 50, sortKey: 'archived_at' as const, sortOrder: 'desc' as const }

describe('archive params', () => {
  it('maps period presets', () => {
    expect(periodToParams('all', '', '', today)).toEqual({})
    expect(periodToParams('this_year', '', '', today)).toEqual({ from: '2026-01-01', to: '2026-12-31' })
    expect(periodToParams('year:2024', '', '', today)).toEqual({ from: '2024-01-01', to: '2024-12-31' })
    expect(periodToParams('unknown', '', '', today)).toEqual({ year: 'unknown' })
    expect(periodToParams('custom', '2026-02-01', '', today)).toEqual({ from: '2026-02-01' })
    expect(isInvalidRange('2026-03-01', '2026-02-01')).toBe(true)
  })

  it('builds the query with filters, sort and group_by', () => {
    const filters = { ...defaultArchiveFilters(), search: ' 100% PLA ', manufacturerId: '3', material: 'PLA', period: 'this_year', groupBy: 'year' as const }
    const p = buildArchiveParams(filters, opts, today)
    expect(p.get('search')).toBe('100% PLA')
    expect(p.get('manufacturer_id')).toBe('3')
    expect(p.get('material')).toBe('PLA')
    expect(p.get('from')).toBe('2026-01-01')
    expect(p.get('group_by')).toBe('year')
    expect(p.get('page')).toBe('2')
    expect(buildArchiveParams(filters, { ...opts, withGroups: false }, today).has('group_by')).toBe(false)
  })
})

describe('group drill-down', () => {
  const base = (extra: Record<string, string> = {}) => new URLSearchParams({ page: '3', page_size: '50', group_by: 'material', ...extra })

  it('adds the group filter and resets the page', () => {
    const p = groupDrilldownParams(base({ search: 'x' }), 'material', 'PETG')!
    expect(p.get('material')).toBe('PETG')
    expect(p.get('search')).toBe('x')
    expect(p.get('page')).toBe('1')
    expect(p.has('group_by')).toBe(false)
  })

  it('replaces a same-dimension filter instead of OR-ing', () => {
    const p = groupDrilldownParams(base({ manufacturer_id: '1' }), 'manufacturer', '2')!
    expect(p.getAll('manufacturer_id')).toEqual(['2'])
  })

  it('uses year param without a period, intersects with from/to, and rejects conflicts', () => {
    expect(groupDrilldownParams(base(), 'year', '2025')!.get('year')).toBe('2025')
    expect(groupDrilldownParams(base(), 'year', 'unknown')!.get('year')).toBe('unknown')
    const mid = groupDrilldownParams(base({ from: '2025-06-01', to: '2026-03-31' }), 'year', '2025')!
    expect([mid.get('from'), mid.get('to'), mid.has('year')]).toEqual(['2025-06-01', '2025-12-31', false])
    expect(groupDrilldownParams(base({ from: '2026-01-01', to: '2026-12-31' }), 'year', '2024')).toBeNull()
    expect(groupDrilldownParams(base({ from: '2026-01-01' }), 'year', 'unknown')).toBeNull()
    expect(groupDrilldownParams(base({ year: 'unknown' }), 'year', '2025')).toBeNull()
  })
})

describe('buy again payload', () => {
  it('copies only whitelisted physical fields', () => {
    const payload = buildDuplicatePayload({
      id: 9, filament_id: 4, initial_total_weight_g: 1000, empty_spool_weight_g: 200, spool_material: 'Plastic',
      purchase_price: 19.9, custom_fields: { a: 1 }, rfid_uid: 'AA', rfid_uid_2: 'BB', external_id: 'x', location_id: 2,
      status_id: 1, remaining_weight_g: 0, archived_at: '2026-01-01', opened_at: '2026-01-01', purchase_date: '2025-01-01',
      lot_number: 'L1', last_dried_at: 'x',
    })
    expect(payload).toEqual({
      filament_id: 4, initial_total_weight_g: 1000, empty_spool_weight_g: 200, spool_material: 'Plastic',
      purchase_price: 19.9, custom_fields: { a: 1 },
    })
  })
})

describe('misc', () => {
  it('cycles sort, validates page size and scales bars', () => {
    expect(nextSort({ key: 'archived_at', order: 'desc' }, 'archived_at')).toEqual({ key: 'archived_at', order: 'asc' })
    expect(nextSort({ key: 'archived_at', order: 'desc' }, 'material')).toEqual({ key: 'material', order: 'asc' })
    expect(readArchivePageSize('77')).toBe(50)
    expect(readArchivePageSize('100')).toBe(100)
    expect(barWidths([10, 5, 0])).toEqual([100, 50, 0])
    expect(barWidths([0, 0])).toEqual([0, 0])
  })
})
