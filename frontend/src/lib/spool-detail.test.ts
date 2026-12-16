import { describe, expect, it } from 'vitest'

import { buildSpoolDetailSections, renderSpoolFieldInput, buildSpoolUpdatePayload, formatSpoolDate } from './spool-detail'

describe('spool detail', () => {
  it('shows remaining purchase value as a read-only purchase detail', () => {
    const section = buildSpoolDetailSections({}, { remainingValue: '€8.00' }).find(section => section.key === 'purchase')!
    expect(section.rows.find(row => row.key === 'remaining_value')).toEqual({ key: 'remaining_value', labelKey: 'inventoryValue.remaining', value: '€8.00' })
    const unknown = buildSpoolDetailSections({}).find(section => section.key === 'purchase')!
    expect(unknown.rows.find(row => row.key === 'remaining_value')?.value).toBe('—')
  })

  it('keeps threshold editing in physical Spool details without repeating hero facts', () => {
    const sections = buildSpoolDetailSections({ status: 'Opened', remaining: '500 g', location: 'Shelf A', low_weight_threshold_g: 100 })
    expect(sections.flatMap(section => section.rows).map(row => row.key)).not.toContain('status')
    expect(sections.flatMap(section => section.rows).map(row => row.key)).not.toContain('remaining')
    expect(sections.flatMap(section => section.rows).map(row => row.key)).not.toContain('location')
    expect(sections.find(section => section.key === 'spool')?.rows.find(row => row.key === 'low_weight_threshold_g'))
      .toMatchObject({ value: '100 g', field: { type: 'number', unit: 'g' } })
  })
  it('keeps operational values read-only while exposing standard spool fields', () => {
    const sections = buildSpoolDetailSections({
      status: 'Opened',
      remaining: '742 g',
      location: 'Workshop',
      initial_total_weight_g: 1250,
      empty_spool_weight_g: 250,
      low_weight_threshold_g: 100,
    })

    const rows = sections.flatMap((section) => section.rows)
    expect(rows.find((row) => row.key === 'status')?.field).toBeUndefined()
    expect(rows.find((row) => row.key === 'remaining')?.field).toBeUndefined()
    expect(rows.find((row) => row.key === 'location')?.field).toBeUndefined()
    expect(rows.find((row) => row.key === 'empty_spool_weight_g')?.field).toMatchObject({ type: 'number' })
    expect(rows.find((row) => row.key === 'empty_spool_weight_g')?.field?.unit).toBe('g')
    expect(rows.find((row) => row.key === 'spool_width_mm')?.field?.unit).toBe('mm')
    expect(rows.find((row) => row.key === 'lot_number')?.value).toBe('—')
    expect(rows.find((row) => row.key === 'filament_id')?.field?.type).toBe('select')
    expect(rows.find((row) => row.key === 'rfid_uid')?.field?.type).toBe('text')
    expect(rows.find((row) => row.key === 'rfid_uid_2')?.field?.type).toBe('text')
  })

  it('builds a patch containing only inline-editable fields', () => {
    const values = new FormData()
    values.set('initial_total_weight_g', '1250')
    values.set('empty_spool_weight_g', '250')
    values.set('spool_core_weight_g', '42')
    values.set('spool_material', 'Cardboard')
    values.set('spool_outer_diameter_mm', '200.5')
    values.set('spool_width_mm', '')
    values.set('low_weight_threshold_g', '100')
    values.set('lot_number', ' LOT-1 ')
    values.set('external_id', '')
    values.set('purchase_price', '24.95')
    values.set('purchase_date', '2026-09-28')
    values.set('stocked_in_at', '2026-09-29')
    values.set('status_id', '4')
    values.set('location_id', '2')
    values.set('remaining_weight_g', '1')
    values.set('filament_id', '12')
    values.set('rfid_uid', ' aa:bb:cc:dd ')
    values.set('rfid_uid_2', '')

    expect(buildSpoolUpdatePayload(values, true)).toEqual({
      initial_total_weight_g: 1250,
      empty_spool_weight_g: 250,
      spool_core_weight_g: 42,
      spool_material: 'Cardboard',
      spool_outer_diameter_mm: 200.5,
      spool_width_mm: null,
      low_weight_threshold_g: 100,
      lot_number: 'LOT-1',
      external_id: null,
      purchase_price: 24.95,
      purchase_date: '2026-09-28',
      stocked_in_at: '2026-09-29',
      filament_id: 12,
      rfid_uid: 'aa:bb:cc:dd',
      rfid_uid_2: null,
      is_refill: false,
      resealed: false,
    })
  })

  it('stores zero when the spool core is explicitly disabled', () => {
    expect(buildSpoolUpdatePayload(new FormData(), false).spool_core_weight_g).toBe(0)
  })

  it('omits unavailable identity controls instead of clearing existing data', () => {
    const payload = buildSpoolUpdatePayload(new FormData(), false)
    expect(payload).not.toHaveProperty('filament_id')
    expect(payload).not.toHaveProperty('rfid_uid')
    expect(payload).not.toHaveProperty('rfid_uid_2')
  })

  it('keeps every core/adapter state visible on the detail page', () => {
    const coreValue = (spoolCoreWeight: number | null) => buildSpoolDetailSections({
      spool_core_weight_g: spoolCoreWeight,
    }).flatMap((section) => section.rows).find((row) => row.key === 'spool_core_weight_g')?.value

    expect(coreValue(0)).toBe('Off')
    expect(coreValue(null)).toBe('Global default')
    expect(coreValue(42)).toBe('42 g')
  })

  it('keeps a date-only purchase date stable across timezones', () => {
    expect(formatSpoolDate('2026-09-28T00:00:00Z')).toBe('2026-09-28')
    expect(formatSpoolDate(null)).toBeNull()
  })

  it('exposes the refill flag as an inline-editable checkbox and always sends it', () => {
    const row = buildSpoolDetailSections({ is_refill: true }, { yes: 'Yes', no: 'No' }).flatMap(section => section.rows).find(item => item.key === 'is_refill')!
    expect(row).toMatchObject({ value: 'Yes', field: { type: 'checkbox', helpKey: 'spools.refillHint' } })
    expect(buildSpoolDetailSections({}).flatMap(section => section.rows).find(item => item.key === 'is_refill')?.value).toBe('No')
    expect(renderSpoolFieldInput(row, true, key => key, 'is_refill')).toContain('type="checkbox" id="is_refill" name="is_refill" checked')
    expect(renderSpoolFieldInput(row, false, key => key)).not.toContain('checked')

    const on = new FormData()
    on.set('is_refill', 'on')
    expect(buildSpoolUpdatePayload(on, true).is_refill).toBe(true)
    expect(buildSpoolUpdatePayload(new FormData(), true).is_refill).toBe(false)
  })
})
