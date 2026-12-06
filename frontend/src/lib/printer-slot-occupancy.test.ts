import { describe, expect, it } from 'vitest'
import { renderSlotOccupancy, slotKey } from './printer-slot-occupancy'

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
  it('hides a colour name that is only a hex code', () => {
    const mk = (color_name: string) => renderSlotOccupancy({ ams: [{ ams_id: 0, kind: 'ams', label: 'AMS A', slots: [
      { ams_id: 0, slot: 0, label: 'A1', material: 'PLA+', color_name }] }] }, t)
    for (const hex of ['ffe100', '#ffe100', 'FFF', 'ffe100ff']) expect(mk(hex)).not.toContain(hex)
    expect(mk('ffe100')).toContain('PLA+')
    expect(mk('Sunrise')).toContain('PLA+ · Sunrise')
  })
  it('renders warnings on the matching slot and uses the grid markup', () => {
    const html = renderSlotOccupancy({ ams: [
      { ams_id: -1, kind: 'toolhead', label: 'Toolheads', slots: [
        { ams_id: -1, slot: 0, label: 'T1', material: 'PLA' }, { ams_id: -1, slot: 1, label: 'T2', material: 'CF' }] },
    ] }, t, [
      { slot_no: 1, custom_fields: { slot_index: '0-1', slot_kind: 'toolhead' }, warnings: [{ code: 'abrasive_soft_nozzle', level: 'warning' }] },
      { slot_no: 0, custom_fields: { slot_index: '0-0' }, warnings: [{ code: 'x', level: 'warning', min_nozzle_mm: 0.6, nozzle_diameter_mm: 0.4 }] },
    ])
    expect(html).toContain('class="printer-items"')
    expect(html.match(/printer-item slot-occ-slot/g)).toHaveLength(2)
    expect(html.match(/slot-warning/g)).toHaveLength(1)
    expect(html).toContain('printers.warnAbrasiveSoft')
    expect(slotKey({ slot_no: 5 })).toBe('1-1')
    expect(slotKey({ slot_no: 0, custom_fields: { slot_index: '254-255' } })).toBe('255-1')
  })
})
