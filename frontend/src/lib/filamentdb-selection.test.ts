import { describe, expect, it } from 'vitest'
import { mfrSelectionKey, retainIds, visibleSelectedIds } from './filamentdb-selection'

describe('filamentdb-selection', () => {
  it('builds an order independent key', () => {
    expect(mfrSelectionKey([3, 1, 2])).toBe(mfrSelectionKey(new Set([2, 3, 1])))
  })

  it('retainIds keeps only ids still present', () => {
    const s = new Set([1, 2, 3])
    retainIds(s, [2, 3, 4])
    expect([...s].sort()).toEqual([2, 3])
  })

  it('visibleSelectedIds ignores hidden but selected filaments', () => {
    const fils = [{ id: 1, m: 'PLA' }, { id: 2, m: 'PETG' }, { id: 3, m: 'PLA' }]
    const ids = visibleSelectedIds(fils, new Set([1, 2]), f => f.m === 'PLA')
    expect(ids).toEqual([1])
  })
})
