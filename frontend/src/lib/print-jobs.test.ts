import { describe, expect, it } from 'vitest'
import { buildCompletePayload, completePrefill, usesMeasured, buildCreatePayload, formatDuration, formatGrams, isAutoCompleted, parseGrams, statusPillStyle } from './print-jobs'

describe('print job helpers', () => {
  it('parses grams with comma or dot and rejects bad input', () => {
    expect(parseGrams('12,5')).toBe(12.5)
    expect(parseGrams(' 40 ')).toBe(40)
    expect(parseGrams('')).toBeNull()
    expect(parseGrams('-3')).toBeNull()
    expect(parseGrams('abc')).toBeNull()
  })

  it('builds the complete payload and refuses invalid weights', () => {
    expect(buildCompletePayload(false, [{ usageId: 4, value: '10,5' }])).toEqual({
      success: false,
      usages: [{ usage_id: 4, used_weight_g: 10.5 }],
      project_id: null,
    })
    expect(buildCompletePayload(true, [{ usageId: 4, value: '1' }], '7')?.project_id).toBe(7)
    expect(buildCompletePayload(true, [{ usageId: 4, value: 'x' }])).toBeNull()
  })

  it('builds the create payload, skipping empty lines', () => {
    const base = {
      name: ' Vase ', projectId: '3', newProjectName: '', printerId: '', notes: ' ', complete: true, success: true,
      rows: [{ spoolId: '7', grams: '25' }, { spoolId: '', grams: '' }],
    }
    expect(buildCreatePayload(base)).toEqual({
      name: 'Vase', project_id: 3, complete: true, success: true, usages: [{ spool_id: 7, planned_weight_g: 25 }],
    })
    expect(buildCreatePayload({ ...base, name: '  ' })).toBeNull()
    expect(buildCreatePayload({ ...base, rows: [{ spoolId: '7', grams: '' }] })).toBeNull()
    expect(buildCreatePayload({ ...base, projectId: 'new' })?.project_id).toBeUndefined()
  })

  it('tells whether the printer completed the job', () => {
    expect(isAutoCompleted({ meta: { auto_completed_by: 'prusalink' } })).toBe(true)
    expect(isAutoCompleted({ meta: null })).toBe(false)
    expect(isAutoCompleted({ meta: { auto_completed_by: '' } })).toBe(false)
  })

  it('formats values for the table', () => {
    expect(formatGrams(12.34)).toBe('12.3 g')
    expect(formatGrams(null)).toBe('–')
    expect(formatDuration(3720)).toBe('1 h 2 min')
    expect(formatDuration(600)).toBe('10 min')
    expect(statusPillStyle('failed')).toContain('--error-text')
  })
})

const usage = (measured: number | null | undefined) => ({ planned_weight_g: 40, measured_weight_g: measured })

describe('completePrefill', () => {
  it('uses measured grams when the printer books consumption', () => {
    expect(completePrefill({ consumption_mode: 'printer' }, usage(12.3))).toBe(12.3)
    expect(usesMeasured({ consumption_mode: 'printer' }, usage(null))).toBe(true)
  })
  it('falls back to the plan without a measurement', () => {
    expect(completePrefill({ consumption_mode: 'printer' }, usage(null))).toBe(40)
  })
  it('auto mode only uses a positive measurement', () => {
    expect(completePrefill({ consumption_mode: 'auto' }, usage(25))).toBe(25)
    expect(completePrefill({ consumption_mode: 'auto' }, usage(0))).toBe(40)
    expect(usesMeasured({ consumption_mode: 'auto' }, usage(null))).toBe(false)
  })
  it('filaman mode and old servers keep the plan', () => {
    expect(completePrefill({ consumption_mode: 'filaman' }, usage(25))).toBe(40)
    expect(completePrefill({}, usage(25))).toBe(40)
  })
})
