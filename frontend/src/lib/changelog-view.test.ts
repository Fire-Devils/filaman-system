// @vitest-environment happy-dom
import { describe, expect, it } from 'vitest'
import {
  compareVersions, hasNotes, pickChanges, planFirmwareNotice, readSeenVersions, renderVersionNotes,
  typeLabel, versionsBetween, writeSeenVersions,
} from './changelog-view'

const v = (version: string, extra: object = {}) => ({ version, date: null, changes: {} as Record<string, { type: string; text: string }[]>, body: null as string | null, ...extra })

describe('compareVersions', () => {
  it('orders numerically and treats suffixes as pre-releases', () => {
    expect(compareVersions('4.10.0', '4.9.9')).toBe(1)
    expect(compareVersions('4.0.0', '4.0.0')).toBe(0)
    expect(compareVersions('v4.0.1', '4.0.2')).toBe(-1)
    expect(compareVersions('4.1.0-rc1', '4.1.0')).toBe(-1)
  })
})

describe('versionsBetween', () => {
  const list = [v('4.3.0'), v('4.2.2'), v('4.2.0'), v('4.1.0')]
  it('returns (from, to] newest first', () => {
    expect(versionsBetween(list, '4.1.0', '4.2.2').map(x => x.version)).toEqual(['4.2.2', '4.2.0'])
  })
  it('only the target without a starting version', () => {
    expect(versionsBetween(list, null, '4.2.0').map(x => x.version)).toEqual(['4.2.0'])
    expect(versionsBetween(list, null, '9.9.9')).toEqual([])
  })
  it('is empty for same or reversed ranges', () => {
    expect(versionsBetween(list, '4.2.2', '4.2.2')).toEqual([])
    expect(versionsBetween(list, '4.3.0', '4.1.0')).toEqual([])
  })
})

describe('rendering', () => {
  it('escapes everything and falls back lang -> en -> de', () => {
    const notes = v('4.2.2', { changes: { de: [{ type: 'fix', text: '<img src=x onerror=1>' }], en: [{ type: 'feature', text: 'EN' }] } })
    expect(renderVersionNotes(notes, 'fr')).toContain('EN')
    const html = renderVersionNotes({ ...notes, changes: { de: [{ type: 'fix', text: '<img src=x onerror=1>' }] } }, 'fr')
    expect(html).toContain('&lt;img src=x onerror=1&gt;')
    expect(html).not.toContain('<img')
    expect(pickChanges({ de: [{ type: 'fix', text: 'a' }] }, 'en')).toHaveLength(1)
  })
  it('renders the release body as escaped pre-wrap text', () => {
    const html = renderVersionNotes(v('4.1.0', { body: '- <b>bold</b>\nline' }), 'en')
    expect(html).toContain('white-space: pre-wrap')
    expect(html).toContain('&lt;b&gt;bold&lt;/b&gt;')
    expect(hasNotes(v('4.1.0'), 'en')).toBe(false)
  })
  it('labels types incl. synonyms and French, unknown types as changed', () => {
    expect(typeLabel('added', 'fr')).toBe('Nouveau')
    expect(typeLabel('improvement', 'de')).toBe('Verbessert')
    expect(typeLabel('weird', 'en')).toBe('Changed')
    expect(typeLabel('__proto__', 'en')).toBe('Changed')
  })
})

describe('planFirmwareNotice', () => {
  const dev = (id: number, version: string | null, extra: object = {}) => ({ id, name: `Scale ${id}`, is_active: true, firmware_version: version, ...extra })
  it('stores first sightings and downgrades silently, announces upgrades grouped', () => {
    const plan = planFirmwareNotice(
      [dev(1, '4.2.0'), dev(2, '4.2.0'), dev(3, '4.2.0'), dev(4, '4.1.0'), dev(5, '4.0.0'), dev(6, '4.2.0', { is_active: false }), dev(7, null), dev(8, '4.3.0')],
      { 2: '4.1.0', 3: '4.1.0', 4: '4.2.0', 5: '4.0.0', 6: '3.0.0', 8: '4.3.0' } as unknown as Record<string, string>,
    )
    expect(plan.silent).toEqual({ 1: '4.2.0', 4: '4.1.0' })
    expect(plan.groups).toEqual([{ from: '4.1.0', to: '4.2.0', names: ['Scale 2', 'Scale 3'], ids: [2, 3] }])
  })
})

describe('seen versions storage', () => {
  it('survives garbage and merges writes', () => {
    localStorage.setItem('firmware-seen-versions', '{nope')
    expect(readSeenVersions()).toEqual({})
    localStorage.setItem('firmware-seen-versions', '[1]')
    expect(readSeenVersions()).toEqual({})
    localStorage.setItem('firmware-seen-versions', JSON.stringify({ 1: '4.0.0', 2: 5 }))
    writeSeenVersions({ 3: '4.1.0' })
    expect(readSeenVersions()).toEqual({ 1: '4.0.0', 3: '4.1.0' })
  })
})
