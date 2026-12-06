import { describe, expect, it } from 'vitest'
import { renderSlotCard, renderSlotOccupancy, slotKey } from './printer-slot-occupancy'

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
    expect(html).not.toContain('Tool')
    expect(renderSlotOccupancy({ ams: [
      { ams_id: 0, kind: 'ams', label: 'A<1>', slots: [{ ams_id: 0, slot: 0, label: 'a', material: 'PLA' }] },
      { ams_id: 1, kind: 'ams', label: 'B', slots: [{ ams_id: 1, slot: 0, label: 'b', material: 'PLA' }] },
    ] }, t)).toContain('A&lt;1&gt;')
    expect(html).toContain('href="/spools/7"')
    expect(html).toContain('PETG')
    expect(html).toContain('printers.slotOccupied')
    expect(html).toContain('printers.slotEmpty')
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
    expect(html).toContain('printer-items')
    expect(html.match(/class="printer-item"/g)).toHaveLength(2)
    expect(html.match(/slot-warning/g)).toHaveLength(1)
    expect(html).toContain('printers.warnAbrasiveSoft')
    expect(html).not.toContain('slot-occ-unit-label')
    expect(slotKey({ slot_no: 5 })).toBe('1-1')
    expect(slotKey({ slot_no: 0, custom_fields: { slot_index: '254-255' } })).toBe('255-1')
  })
  it('uses the shared card markup of the stored-slot section', () => {
    const t2 = (k: string) => k
    const html = renderSlotOccupancy({ ams: [{ ams_id: -1, kind: 'toolhead', label: 'Toolheads', slots: [
      { ams_id: -1, slot: 0, label: 'T1', color: '#ff0000', material: 'PLA', manufacturer: 'A', filament: 'B', spool_id: 3 },
      { ams_id: -1, slot: 1, label: 'T2', color: '#00ff00', material: 'PETG' },
      { ams_id: -1, slot: 2, label: 'T3', empty: true },
    ] }] }, t2, [{ slot_no: 0, name: 'Toolhead 1', custom_fields: { slot_index: '0-0', slot_kind: 'toolhead' } }])
    expect(html).toContain('printers.slots')
    expect(html).toContain('Toolhead 1')
    expect(html).toContain('>T2<')
    const bg = (h: string, i: number) => h.match(/border-radius:50%;background:([^;]+);/g)![i].slice('border-radius:50%;background:'.length, -1)
    const loaded = renderSlotCard({ name: 'Toolhead 1', present: true, colorBackground: bg(html, 0), spoolId: 3, spoolName: 'A B', materialType: 'PLA' }, t2)
    const unlinked = renderSlotCard({ name: 'T2', present: true, colorBackground: bg(html, 1), trayMaterial: 'PETG' }, t2)
    const empty = renderSlotCard({ name: 'T3', present: false }, t2)
    for (const c of [loaded, unlinked, empty]) expect(html).toContain(c.trim())
    expect(unlinked).toContain('font-style:italic')
    expect(empty).toContain('printers.slotEmpty')
  })
  it('shows unit labels only with more than one unit, and the active chip', () => {
    const unit = (id: number, label: string) => ({ ams_id: id, kind: 'ams', label, slots: [{ ams_id: id, slot: 0, label: 'X', material: 'PLA' }] })
    expect(renderSlotOccupancy({ ams: [unit(0, 'AMS A')] }, t)).not.toContain('AMS A')
    const multi = renderSlotOccupancy({ active: { ams_id: 1, slot: 0 }, ams: [unit(0, 'AMS A'), unit(1, 'AMS B')] }, t)
    expect(multi).toContain('AMS A')
    expect(multi).toContain('AMS B')
    expect(multi.match(/slot-occ-active/g)).toHaveLength(1)
  })
})
