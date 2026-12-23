import { describe, expect, it } from 'vitest'

import de from '../i18n/de.json'
import en from '../i18n/en.json'
import fr from '../i18n/fr.json'
import { ApiError } from './api'
import { starsText, renderCommunityCard } from './community-profiles'
import {
  contribErrorMessage,
  fdbFilterValues,
  fdbContribFilterValues,
  formatPayloadValue,
  noTokenNoticeHtml,
  renderPreviewBody,
  statusBadge,
  statusText,
  type ContribPreview,
} from './filamentdb-contrib'
import { planBulkSend } from './filamentdb-bulk'
import { ALL_PROFILE_FIELDS } from './print-profiles'
import { tokenStatusText } from './filamentdb-token-settings'

function leafPaths(value: unknown, prefix = ''): string[] {
  if (typeof value === 'string') return [prefix]
  if (!value || typeof value !== 'object') return []
  return Object.entries(value).flatMap(([key, child]) => leafPaths(child, prefix ? `${prefix}.${key}` : key))
}

const basePreview: ContribPreview = {
  type: 'filament',
  local_id: 1,
  mode: 'create',
  payload: { designation: 'Acme <PLA>', discontinued: false, colors: [{ hex_code: '#ff0000', color_name: 'Rot' }] },
  matches: [],
  blockers: [],
  dependencies: [],
}

describe('FilaMan-DB contribution texts', () => {
  it('has the same fdbContrib keys in de, en and fr', () => {
    const keys = (dict: unknown) => leafPaths((dict as Record<string, unknown>).fdbContrib, 'fdbContrib').sort()
    expect(keys(en)).toEqual(keys(de))
    expect(keys(fr)).toEqual(keys(de))
    expect(keys(de).length).toBeGreaterThan(100)
  })

  it('has the build plate label in all languages', () => {
    for (const dict of [de, en, fr]) {
      expect((dict as { printProfiles: { fields: Record<string, string> } }).printProfiles.fields.build_plate).toBeTruthy()
    }
    expect(ALL_PROFILE_FIELDS.find(field => field.key === 'build_plate')?.maxLength).toBe(100)
  })

  it('labels every payload field the backend can send', () => {
    const labels = (de as unknown as { fdbContrib: { fields: Record<string, string> } }).fdbContrib.fields
    const profileLabels = (de as unknown as { printProfiles: { fields: Record<string, string> } }).printProfiles.fields
    const backendKeys = [
      'name', 'website', 'manufacturer', 'model', 'default_nozzle_mm', 'manufacturer_id', 'material_id', 'designation',
      'material_subtype', 'color_name', 'hex_color', 'colors', 'color_mode', 'multi_color_style', 'diameter_mm',
      'density_g_cm3', 'temp_nozzle_min', 'temp_nozzle_max', 'temp_bed', 'fan_speed_min', 'fan_speed_max', 'chamber_temp',
      'max_volumetric_speed', 'flow_ratio', 'k_value', 'softening_temp', 'dry_temp', 'dry_time_hours', 'nominal_weight_g',
      'sku', 'datasheet_url', 'discontinued', 'ams_compatible', 'build_plates', 'filament_id', 'printer_model_id',
    ]
    for (const key of backendKeys) expect(labels[key], key).toBeTruthy()
    for (const field of ALL_PROFILE_FIELDS) expect(profileLabels[field.key], field.key).toBeTruthy()
  })
})

describe('FilaMan-DB contribution rendering', () => {
  it('formats payload values', () => {
    expect(formatPayloadValue(null)).toBe('—')
    expect(formatPayloadValue(215)).toBe('215')
    expect(formatPayloadValue([{ hex_code: '#ff0000', color_name: 'Rot' }])).toBe('Rot #ff0000')
    expect(formatPayloadValue(['A', 'B'])).toBe('A, B')
  })

  it('escapes payload values in the preview and lists matches, dependencies and blockers', () => {
    const html = renderPreviewBody({
      ...basePreview,
      matches: [{ type: 'filament', id: 9, label: 'Acme PLA', score: 0.9 }],
      dependencies: [{ type: 'manufacturer', local_id: 2, label: 'Acme' }],
      blockers: [{ code: 'implausible_value', message: 'x', field: 'nozzle_temp_c', min: 150, max: 500 }],
    })
    expect(html).not.toContain('<PLA>')
    expect(html).toContain('Acme &lt;PLA&gt;')
    expect(html).toContain('data-fdb-link="9"')
    expect(html).toMatch(/<details[^>]*data-fdb-cmp="filament:9"[\s\S]*data-fdb-link="9"[\s\S]*<\/details>/)
    expect(html).toContain('150')
    expect(html).toContain('Acme')
  })

  it('puts the similar-entries warning first, with score badges and a primary button', () => {
    const html = renderPreviewBody({
      ...basePreview,
      matches: [{ type: 'filament', id: 9, label: 'A', score: 0.95 }, { type: 'filament', id: 10, label: 'B', score: 0.7 }],
      dependencies: [{ type: 'manufacturer', local_id: 2, label: 'Acme' }],
    })
    const matches = html.indexOf('fdb-matches')
    expect(matches).toBeGreaterThan(-1)
    expect(matches).toBeLessThan(html.indexOf('fdb-deps'))
    expect(matches).toBeLessThan(html.indexOf('fdb-payload'))
    expect(html).toContain('role="status"')
    expect(html).toContain('fdb-score-strong')
    expect(html).toContain('fdb-score-weak')
    expect(html).toContain('fm-btn fm-btn-fdb')
  })

  it('shows "already linked" as an info note, not as a missing item', () => {
    const html = renderPreviewBody({
      ...basePreview,
      blockers: [{ code: 'already_linked', message: 'Manufacturer is already linked' }],
    })
    expect(html).toContain('fm-alert-info')
    expect(html).not.toContain('fm-alert-error')
    expect(html).toContain('nothing to send')
  })

  it('shows names instead of ids when display values exist', () => {
    const html = renderPreviewBody({
      ...basePreview,
      payload: { manufacturer_id: 994, material_id: 30 },
      display: { manufacturer_id: 'Prusament', material_id: 'PLA' },
    })
    expect(html).toContain('Prusament')
    expect(html).toContain('PLA')
    expect(html).not.toContain('994')
    expect(html).not.toContain('>30<')
    expect(html).not.toContain('(FilaMan-DB)')
  })

  it('maps status and waiting dependencies to text keys', () => {
    expect(statusText({ status: 'pending' })).toBe('In review')
    expect(statusText({ status: 'waiting', depends_on: { entity_type: 'filament', local_id: 1, label: null, status: 'pending' } }))
      .toBe('Waiting for the filament to be approved')
    expect(statusBadge({ status: 'published' })).toContain('fdb-status-success')
    expect(statusBadge({ status: 'rejected' })).toContain('fdb-status-error')
    expect(statusBadge({ status: 'pending' })).toContain('fdb-status-warning')
    const compact = statusBadge({ status: 'approved' }, { compact: true })
    expect(compact).toContain('fdb-status-icon')
    expect(compact).toContain('>✓</span>')
    expect(compact).toMatch(/data-tooltip="[^"]+"/)
  })

  it('shows the registration hint with a link to db.filaman.app', () => {
    expect(noTokenNoticeHtml()).toContain('fm-db-hint')
  })

  it('turns backend error codes into messages', () => {
    const limit = contribErrorMessage(new ApiError(429, 'daily_limit_reached', 'raw'))
    expect(limit).toContain('daily limit')
    expect(contribErrorMessage(new ApiError(400, 'something_else', 'Backend text'))).toBe('Backend text')
    expect(contribErrorMessage(new Error('boom'))).toBe('boom')
    const invalid = contribErrorMessage(new ApiError(422, 'validation_error', 'Input should be less than or equal to 200', { field: 'temp_bed', max: 200 }))
    expect(invalid).not.toContain('Input should')
    expect(invalid).toContain('200')
  })

  it('has messages for the withdraw error codes', () => {
    for (const code of ['contribution_not_withdrawable', 'contribution_already_decided', 'filamentdb_withdraw_unsupported', 'contribution_not_found']) {
      expect(contribErrorMessage(new ApiError(409, code, 'raw'))).not.toBe('raw')
    }
  })

  it('describes token status', () => {
    expect(tokenStatusText({ saved: false })).toBe('No token saved')
    expect(tokenStatusText({ saved: true, display_name: 'Maker' })).toBe('Saved for Maker')
  })
})

describe('community profile cards', () => {
  it('draws stars from the average', () => {
    expect(starsText(4.4)).toBe('★★★★☆')
    expect(starsText(null)).toBe('☆☆☆☆☆')
  })

  it('does not offer rating or reporting on own profiles', () => {
    const own = renderCommunityCard({ id: 1, is_own: true, rating_count: 2, rating_avg: 4, nozzle_temp_c: 215 }, { canRate: true, canAdopt: true })
    expect(own).not.toContain('data-cp-rate')
    expect(own).not.toContain('data-cp-report')
    expect(own).toContain('data-cp-adopt="1"')
    const other = renderCommunityCard({ id: 2, is_own: false, author_display_name: '<b>x</b>' }, { canRate: true, canAdopt: false })
    expect(other).toContain('data-cp-rate="2"')
    expect(other).toContain('data-cp-report="2"')
    expect(other).not.toContain('data-cp-adopt')
    expect(other).not.toContain('<b>x</b>')
  })

  it('hides rating without a token', () => {
    const card = renderCommunityCard({ id: 3, is_own: false }, { canRate: false, canAdopt: true })
    expect(card).not.toContain('data-cp-rate')
  })
})

describe('planBulkSend', () => {
  const ok = { ...basePreview, blockers: [], matches: [] }
  it('sends, skips and flags duplicates', () => {
    const plan = planBulkSend([
      { id: 1, preview: ok },
      { id: 2, entry: { status: 'pending', changed: false }, preview: ok },
      { id: 3, preview: { ...ok, blockers: [{ code: 'material_unknown', message: 'x' }] } },
      { id: 4, preview: { ...ok, matches: [{ type: 'filament', id: 9, label: 'A', score: 0.9 }] } },
      { id: 5, entry: { status: 'published', changed: true }, preview: ok },
      { id: 6, error: 'boom' },
    ])
    expect(plan.map(d => [d.id, d.action, d.reason])).toEqual([
      [1, 'send', null],
      [2, 'skip', 'unchanged'],
      [3, 'skip', 'blocked'],
      [4, 'duplicate', 'duplicate'],
      [5, 'send', null],
      [6, 'skip', 'error'],
    ])
  })
})

describe('formatPayloadValue colors', () => {
  it('hides a color name that only repeats the hex code', () => {
    expect(formatPayloadValue([{ color_name: 'eeff00', hex_code: '#EEFF00' }])).toBe('#EEFF00')
    expect(formatPayloadValue([{ color_name: '#EEFF00', hex_code: '#eeff00' }])).toBe('#eeff00')
    expect(formatPayloadValue([{ hex_code: '#ff0000' }])).toBe('#ff0000')
  })
  it('keeps real names', () => {
    expect(formatPayloadValue([{ color_name: 'Rot', hex_code: '#ff0000' }, { color_name: 'Blau', hex_code: '#0000ff' }])).toBe('Rot #ff0000, Blau #0000ff')
  })
})

describe('fdbFilterValues', () => {
  it('maps the link to filter values', () => {
    expect(fdbFilterValues({ filamentdb_id: 3 })).toEqual(['linked'])
    expect(fdbFilterValues({ filamentdb_id: 0 })).toEqual(['unlinked'])
    expect(fdbFilterValues(null)).toEqual(['unlinked'])
  })
})

describe('fdbContribFilterValues', () => {
  it('maps the contribution status to filter values', () => {
    expect(fdbContribFilterValues('waiting')).toEqual(['pending'])
    expect(fdbContribFilterValues('pending')).toEqual(['pending'])
    expect(fdbContribFilterValues('rejected')).toEqual(['rejected'])
    expect(fdbContribFilterValues('error')).toEqual(['rejected'])
    expect(fdbContribFilterValues('approved')).toEqual([])
    expect(fdbContribFilterValues(undefined)).toEqual([])
  })
})


import { rowSendMode, fdbLinkCell, linkIssueNoticeHtml, payloadSwatches, linkIssueBlocksSend, protectionOf, protectionLockHtml, fdbFilterValues as fdbFilterValues2 } from './filamentdb-contrib'
describe('rowSendMode', () => {
  const linked = { filamentdb_id: 5 }
  it('unlinked manufacturers behave like sendButtonMode', () => {
    expect(rowSendMode('manufacturer', {}, null)).toBe('send')
    expect(rowSendMode('manufacturer', null, { status: 'published', changed: true })).toBe('update')
  })
  it('linked manufacturers send updates only after an own change or a rejected contribution', () => {
    expect(rowSendMode('manufacturer', linked, null)).toBeNull()
    expect(rowSendMode('manufacturer', linked, { status: 'published' })).toBeNull()
    expect(rowSendMode('manufacturer', linked, { status: 'published', changed: true })).toBe('update')
    expect(rowSendMode('manufacturer', linked, { status: 'rejected' })).toBe('update')
    expect(rowSendMode('manufacturer', linked, { status: 'changes_requested' })).toBe('update')
  })
  it('never offers linked printer models and keeps send for linked filaments', () => {
    expect(rowSendMode('printer_model', linked, { status: 'rejected' })).toBeNull()
    expect(rowSendMode('filament', linked, null)).toBe('send')
  })
  it('hides the button for missing or inactive links only', () => {
    expect(rowSendMode('manufacturer', linked, { status: 'rejected' }, { local_id: 1, fdb_id: 5, reason: 'missing' })).toBeNull()
    expect(rowSendMode('filament', linked, null, { local_id: 1, fdb_id: 5, reason: 'inactive' })).toBeNull()
    expect(linkIssueBlocksSend({ local_id: 1, fdb_id: 5, reason: 'merge_conflict' })).toBe(false)
    expect(rowSendMode('manufacturer', linked, { status: 'rejected' }, { local_id: 1, fdb_id: 5, reason: 'merge_conflict' })).toBe('update')
  })
})

describe('link issues', () => {
  it('shows a warning cell per reason and keeps linked in the filter values', () => {
    for (const reason of ['missing', 'inactive', 'merge_conflict'] as const) {
      const html = fdbLinkCell({ filamentdb_id: 5 }, { local_id: 1, fdb_id: 5, reason })
      expect(html).toContain('fdb-status-warning')
      expect(html).toContain(`data-fdb-link-issue="${reason}"`)
      expect(html).toMatch(/data-tooltip="[^"]*#5/)
    }
    expect(fdbLinkCell({ filamentdb_id: 5 })).toContain('fdb-status-success')
    expect(fdbFilterValues({ filamentdb_id: 5 }, { local_id: 1, fdb_id: 5, reason: 'missing' })).toEqual(['linked', 'link_issue'])
    expect(fdbFilterValues({}, { local_id: 1, fdb_id: 5, reason: 'missing' })).toEqual(['unlinked'])
  })
  it('renders the notice with an unlink button only when allowed', () => {
    const issue = { local_id: 1, fdb_id: 5, reason: 'missing' as const }
    expect(linkIssueNoticeHtml(issue, true)).toContain('data-fdb-issue-unlink')
    expect(linkIssueNoticeHtml(issue)).not.toContain('data-fdb-issue-unlink')
  })
})

describe('preview body', () => {
  const base = { type: 'filament' as const, local_id: 1, mode: 'edit' as const, payload: {}, matches: [], dependencies: [] }
  it('shows no_changes as info, not as error', () => {
    const html = renderPreviewBody({ ...base, blockers: [{ code: 'no_changes', message: 'x' }] })
    expect(html).toContain('data-fdb-no-changes')
    expect(html).not.toContain('fm-alert-error')
  })
  it('draws alpha colours on a checkerboard and #rrggbbff like opaque', () => {
    expect(payloadSwatches('hex_color', '#ff000080')).toContain('rgba(255, 0, 0, 0.502)')
    expect(payloadSwatches('hex_color', '#ff000080')).toContain('conic-gradient')
    expect(payloadSwatches('hex_color', '#FF8800FF')).toBe(payloadSwatches('hex_color', '#FF8800'))
    expect(payloadSwatches('hex_color', '#ff00008')).toBe('')
  })

  it('shows colour swatches only for valid hex values', () => {
    expect(payloadSwatches('hex_color', '#FF8800')).toContain('background:#FF8800')
    expect(payloadSwatches('colors', [{ hex_code: '#00ff00' }, { hex_code: 'red;x' }]).match(/fdb-swatch/g)).toHaveLength(1)
    expect(payloadSwatches('designation', '#ff0000')).toBe('')
  })
})

describe('protection', () => {
  it('maps flags to levels; missing fields mean unprotected', () => {
    expect(protectionOf('manufacturer', {})).toBeNull()
    expect(protectionOf('manufacturer', { fdb_protected: true })).toBe('data')
    expect(protectionOf('manufacturer', { fdb_protected: true, fdb_protect_filaments: true })).toBe('all')
    expect(protectionOf('filament', { fdb_protected: true })).toBe('own')
    expect(protectionOf('filament', { fdb_protected_by_manufacturer: true })).toBe('inherited')
    expect(protectionOf('filament', null)).toBeNull()
  })
  it('adds a lock with a level specific tooltip, the protected filter value and hides send for linked protected entries', () => {
    expect(protectionLockHtml(null)).toBe('')
    expect(protectionLockHtml('inherited')).toContain('data-fdb-protected="inherited"')
    expect(protectionLockHtml('own')).not.toBe(protectionLockHtml('inherited'))
    expect(fdbLinkCell({ filamentdb_id: 5 }, null, 'data')).toContain('fdb-lock')
    expect(fdbLinkCell({}, null, 'own')).toContain('fdb-lock')
    expect(fdbFilterValues2({ filamentdb_id: 5 }, null, 'inherited')).toEqual(['linked', 'protected'])
    expect(rowSendMode('manufacturer', { filamentdb_id: 5 }, { status: 'rejected' }, null, 'data')).toBeNull()
    expect(rowSendMode('filament', { filamentdb_id: 5 }, null, null, 'inherited')).toBeNull()
    expect(rowSendMode('manufacturer', {}, null, null, 'data')).toBe('send')
  })
})
