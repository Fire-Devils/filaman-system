import { describe, expect, it } from 'vitest'
import { arrangeSidebarItems, mergeSidebarOrder, readLegacySidebarPreferences } from './sidebar-preferences'

describe('legacy sidebar preferences', () => {
  it('keeps a hidden Color Library within the API navigation limit', () => {
    const values = new Map([
      ['sidebar-preferences', JSON.stringify({ navigation: Array.from({ length: 128 }, (_, index) => ({ id: '/item-' + index, shown: true })) })],
      ['sidebar-color-library', 'false'],
    ])
    const result = readLegacySidebarPreferences({ getItem: key => values.get(key) ?? null } as Storage)
    expect(result?.navigation).toHaveLength(128)
    expect(result?.navigation.at(-1)).toEqual({ id: '/filaments/colors', shown: false })
  })
})

describe('sidebar order within the API limits', () => {
  it.each([128, 512])('keeps every current row ahead of unavailable rows at the %i-row limit', limit => {
    const saved = Array.from({ length: limit }, (_, index) => ({ id: '/old-' + index, shown: true }))
    const current = [{ id: '/new', shown: true }, { id: '/old-1', shown: false }, { id: '/other', shown: true }]
    const merged = mergeSidebarOrder(saved, current, limit)
    expect(merged).toHaveLength(limit)
    expect(merged.filter(row => current.some(item => item.id === row.id))).toEqual(current)
    expect(merged[0]).toEqual(saved[0])
  })
})

describe('new built-in pages in a saved sidebar order', () => {
  const boundary = ['plugin-nav', 'admin-nav', 'sidebar-profile']
  const ids = (rows: { id: string }[]) => rows.map(row => row.id)
  const items = (list: string[]) => list.map(id => ({ id }))
  const pref = (list: string[], hidden: string[] = []) => list.map(id => ({ id, shown: !hidden.includes(id) }))
  const saved = ['/', '/spools', '/spool-log', 'plugin-nav', 'admin-nav', 'sidebar-color-mode', 'sidebar-profile']

  it('puts a missing page after the last page of the first section', () => {
    const all = items(['/', '/spools', '/spool-log', '/archive', 'plugin-nav', 'admin-nav', 'sidebar-color-mode', 'sidebar-profile'])
    const result = arrangeSidebarItems(all, pref(saved), boundary)
    expect(ids(result)).toEqual(['/', '/spools', '/spool-log', '/archive', 'plugin-nav', 'admin-nav', 'sidebar-color-mode', 'sidebar-profile'])
    expect(result[3]).toMatchObject({ shown: true, pinned: true })
  })

  it('keeps the original order of several new pages', () => {
    const all = items([...saved.slice(0, 3), '/a', '/b', ...saved.slice(3)])
    expect(ids(arrangeSidebarItems(all, pref(saved), boundary))).toEqual(['/', '/spools', '/spool-log', '/a', '/b', ...saved.slice(3)])
  })

  it('handles a section moved to the top', () => {
    const order = ['plugin-nav', '/', '/spools', 'admin-nav', 'sidebar-profile']
    const all = items(['/', '/spools', '/new', 'plugin-nav', 'admin-nav', 'sidebar-profile'])
    expect(ids(arrangeSidebarItems(all, pref(order), boundary))).toEqual(['plugin-nav', '/', '/spools', '/new', 'admin-nav', 'sidebar-profile'])
  })

  it('places a page above a profile moved to the middle', () => {
    const order = ['/', '/spools', 'sidebar-profile', '/spool-log', 'plugin-nav']
    const all = items([...order, '/new'])
    expect(ids(arrangeSidebarItems(all, pref(order), boundary))).toEqual(['/', '/spools', '/new', 'sidebar-profile', '/spool-log', 'plugin-nav'])
  })

  it('does not stop at the color mode in the middle of pages', () => {
    const order = ['/', 'sidebar-color-mode', '/spools', 'plugin-nav', 'sidebar-profile']
    const all = items([...order, '/new'])
    expect(ids(arrangeSidebarItems(all, pref(order), boundary))).toEqual(['/', 'sidebar-color-mode', '/spools', '/new', 'plugin-nav', 'sidebar-profile'])
  })

  it('counts a hidden last page as anchor', () => {
    const all = items([...saved, '/new'])
    const result = arrangeSidebarItems(all, pref(saved, ['/spool-log']), boundary)
    expect(ids(result).indexOf('/new')).toBe(3)
    expect(result[2].shown).toBe(false)
  })

  it('leaves the default order unchanged without preferences', () => {
    const all = items(['/', '/spools', 'plugin-nav', 'sidebar-profile'])
    expect(ids(arrangeSidebarItems(all, [], boundary))).toEqual(ids(all))
  })

  it('still appends missing non-page items at the end', () => {
    const order = ['/', '/spools', 'plugin-nav', 'sidebar-profile']
    const all = items([...order, 'admin-nav', 'sidebar-color-mode', 'plugin/x', '/new'])
    expect(ids(arrangeSidebarItems(all, pref(order), boundary))).toEqual(['/', '/spools', '/new', 'plugin-nav', 'sidebar-profile', 'admin-nav', 'sidebar-color-mode', 'plugin/x'])
  })

  it('appends at the end without boundary ids as before', () => {
    const all = items([...saved, '/archive'])
    expect(ids(arrangeSidebarItems(all, pref(saved)))).toEqual([...saved, '/archive'])
  })

  it('persists the position through mergeSidebarOrder', () => {
    const all = items([...saved, '/archive'])
    const rows = arrangeSidebarItems(all, pref(saved), boundary).map(({ id, shown }) => ({ id, shown }))
    expect(ids(mergeSidebarOrder(pref(saved), rows))).toEqual(['/', '/spools', '/spool-log', '/archive', 'plugin-nav', 'admin-nav', 'sidebar-color-mode', 'sidebar-profile'])
  })
})
