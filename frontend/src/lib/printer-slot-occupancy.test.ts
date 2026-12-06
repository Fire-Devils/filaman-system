import { describe, expect, it } from 'vitest'
import { renderSlotOccupancy } from './printer-slot-occupancy'

const t = (k: string) => k

describe('renderSlotOccupancy', () => {
  it('returns nothing without units', () => {
    expect(renderSlotOccupancy({ ams: [] }, t)).toBe('')
    expect(renderSlotOccupancy(null, t)).toBe('')
  })
  it('renders linked, unlinked, empty and active slots, escaped', () => {
    const html = renderSlotOccupancy({
      active: { ams_id: 0, slot: 0 },
      ams: [{ ams_id: 0, kind: 'toolhead', label: 'Tool<heads>', slots: [
        { ams_id: 0, slot: 0, label: 'T1', color: '#FF0000', material: 'PLA', manufacturer: 'Acme', filament: 'Red', spool_id: 7 },
        { ams_id: 0, slot: 1, label: 'T2', color: '#00FF00', material: 'PETG', spool_id: null },
        { ams_id: 0, slot: 2, label: 'T3', empty: true },
      ] }],
    }, t)
    expect(html).toContain('Tool&lt;heads&gt;')
    expect(html).toContain('href="/spools/7"')
    expect(html).toContain('printers.slotNoSpool')
    expect(html).toContain('printers.slotEmptyLower')
    expect(html.match(/slot-occ-active/g)).toHaveLength(1)
  })
})
