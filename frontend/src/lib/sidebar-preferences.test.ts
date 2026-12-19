import { describe, expect, it } from 'vitest'
import type { SidebarLayout, SidebarLayoutGroup } from './sidebar-preferences'
import { arrangeSidebarItems, readLegacySidebarPreferences } from './sidebar-preferences'
import { hiddenGeneratedDividers, layoutForSave, moveSidebarItem, removeSidebarGroup, resolveSidebarLayout, sidebarGroup, sidebarLayoutLimit } from './sidebar-preferences'

it('preserves legacy placement and removes a group without losing unavailable links', () => {
  const catalog = { navigation: ['/', '/spools', 'plugin-nav', 'admin-nav', 'sidebar-profile'], plugins: ['found'], adminLink: '/admin' }
  const layout = resolveSidebarLayout(null, {
    navigation: [{ id: '/', shown: true }, { id: 'plugin/promoted', shown: true }],
    plugins: [{ id: 'promoted', shown: false }, { id: 'missing', shown: false, pinned: false }],
    compact: null, hover: false, remember: true, showColorMode: true,
  }, catalog)
  expect(layout.rows[1]).toEqual({ kind: 'link', id: 'plugin/promoted', shown: false })
  expect(layout.rows.find(row => row.id === 'plugin-nav')).toMatchObject({
    kind: 'group', hover: false, remember: true,
    links: [{ id: 'plugin/missing', shown: false, pinned: false }, { id: 'plugin/found', shown: true, pinned: true }],
  })
  const custom = { kind: 'group' as const, id: 'group/work', label: 'Work', shown: true,
    show_header: true, caret: true, hover: false, remember: false, links: [] }
  const moved = moveSidebarItem({ ...layout, rows: [custom, ...layout.rows] }, 'plugin/missing', custom.id)
  expect(moved.rows[0]).toMatchObject({ links: [{ id: 'plugin/missing', shown: false, pinned: false }] })
  expect(removeSidebarGroup(moved, custom.id).rows[0]).toEqual({ kind: 'link', id: 'plugin/missing', shown: false })
})

it('places links at the chosen position in or beside a group', () => {
  const group = sidebarGroup('group/work')
  group.links = [{ id: '/member', shown: true, pinned: true }]
  const layout = { compact: null, rows: [
    { kind: 'link' as const, id: '/loose', shown: false }, group,
  ] }
  const grouped = moveSidebarItem(layout, '/loose', group.id, { id: '/member', after: false })
  expect(grouped.rows).toMatchObject([{ links: [
    { id: '/loose', shown: false, pinned: false }, { id: '/member', shown: true, pinned: true },
  ] }])
  const reordered = moveSidebarItem(grouped, '/member', group.id, 'start')
  expect(reordered.rows).toMatchObject([{ links: [
    { id: '/member', shown: true, pinned: true }, { id: '/loose', shown: false, pinned: false },
  ] }])
  expect(moveSidebarItem(reordered, '/loose', null, { id: group.id, after: false }).rows)
    .toMatchObject([{ id: '/loose', shown: false }, { id: group.id, links: [{ id: '/member' }] }])
  expect(moveSidebarItem(layout, '/loose', group.id, { id: '/missing', after: false })).toBe(layout)
})

it('keeps grouped controls in one place after reloading and moving them back out', () => {
  const controls = ['sidebar-color-mode', 'sidebar-profile']
  const catalog = { navigation: ['plugin-nav', 'admin-nav', ...controls], plugins: [], adminLink: '/admin' }
  const initial = resolveSidebarLayout(null, null, catalog)
  const grouped = controls.reduce((layout, id) => moveSidebarItem(layout, id, 'admin-nav'), initial)
  expect(grouped.rows.map(row => row.id)).toEqual(['divider/plugins', 'plugin-nav', 'divider/admin', 'admin-nav', 'divider/admin-end'])
  const restored = resolveSidebarLayout(grouped, null, catalog)
  expect(restored).toEqual(grouped)
  // Moving out lands right after the group, so now before the generated closing divider.
  const moved = controls.reduceRight((layout, id) => moveSidebarItem(layout, id, null), restored)
  expect(moved.rows.map(row => row.id)).toEqual([
    'divider/plugins', 'plugin-nav', 'divider/admin', 'admin-nav', ...controls, 'divider/admin-end'])
})

it('moves a divider into and out of a section without turning it into a link', () => {
  const group = sidebarGroup('group/work')
  const divider = { kind: 'divider' as const, id: 'divider/work' }
  group.links = [{ id: '/spools', shown: true, pinned: true }]
  const original = { compact: null, rows: [divider, group] }
  const grouped = moveSidebarItem(original, divider.id, group.id, 'start')
  expect(grouped.rows).toMatchObject([{ links: [divider, { id: '/spools', pinned: true }] }])
  expect(moveSidebarItem(grouped, divider.id, null, { id: group.id, after: false })).toEqual(original)
  expect(removeSidebarGroup(grouped, group.id).rows).toMatchObject([divider, { kind: 'link', id: '/spools' }])
})

it('saves an unrelated change at the limit after a new plugin is discovered', () => {
  const plugins = sidebarGroup('plugin-nav')
  plugins.links = Array.from({ length: sidebarLayoutLimit - 1 }, (_, index) =>
    ({ id: 'plugin/archived-' + index, shown: false, pinned: false }))
  const catalog = { navigation: ['plugin-nav'], plugins: ['found'], adminLink: '/admin' }
  const saved = { compact: false, rows: [plugins] }
  const layout = { ...resolveSidebarLayout(saved, null, catalog), compact: true }
  const compact = layoutForSave(layout, saved, null, catalog)
  expect(compact).toEqual({ ...saved, compact: true })
  expect(resolveSidebarLayout(compact, null, catalog)).toEqual(layout)
})

it('keeps an edited discovery and omits the untouched one when they cannot both fit', () => {
  const plugins = sidebarGroup('plugin-nav')
  plugins.links = Array.from({ length: sidebarLayoutLimit - 2 }, (_, index) =>
    ({ id: 'plugin/archived-' + index, shown: false, pinned: false }))
  const saved = { compact: false, rows: [plugins] }
  const catalog = { navigation: ['plugin-nav'], plugins: ['first', 'second'], adminLink: '/admin' }
  const layout = resolveSidebarLayout(saved, null, catalog)
  const group = layout.rows[0]
  if (group.kind !== 'group') throw new Error('Expected Plugins group')
  const discovered = group.links[plugins.links.length]
  if (!('shown' in discovered)) throw new Error('Expected discovered link')
  discovered.shown = false
  const compact = layoutForSave(layout, saved, null, catalog)
  const packed = compact?.rows[0]
  expect(packed?.kind === 'group' && packed.links.length).toBe(sidebarLayoutLimit - 1)
  expect(packed?.kind === 'group' && packed.links.at(-1)).toEqual({ id: 'plugin/first', shown: false, pinned: true })
  expect(resolveSidebarLayout(compact, null, catalog)).toEqual(layout)
})

it('converts a legacy layout with reserved IDs and preserves the hidden Plugins header and its caret setting', () => {
  const catalog = { navigation: ['/', 'plugin-nav'], plugins: ['installed'], adminLink: '/admin' }
  const legacy = {
    navigation: ['/', 'group/archived', 'divider/archived', 'sidebar-plugins-header']
      .map(id => ({ id, shown: id !== 'sidebar-plugins-header' })),
    plugins: [{ id: 'installed', shown: true, pinned: false }],
    compact: false, hover: true, remember: true, showColorMode: true,
  }
  const layout = resolveSidebarLayout(null, legacy, catalog)
  expect(layout.rows.map(row => row.id)).toEqual(['/', 'plugin-nav'])
  expect(layout.rows[1]).toMatchObject({
    show_header: false, caret: true, remember: true,
    links: [{ id: 'plugin/installed', shown: true, pinned: true }],
  })
  expect(legacy.navigation.map(row => row.id)).toContain('group/archived')
})

describe('legacy sidebar preferences', () => {
  it('uses Auto by default and preserves explicitly saved row spacing', () => {
    const catalog = { navigation: ['/'], plugins: [], adminLink: '/admin' }
    expect(resolveSidebarLayout(null, null, catalog).compact).toBeNull()
    for (const compact of [undefined, null, false, true]) {
      const legacy = readLegacySidebarPreferences({ getItem: key =>
        key === 'sidebar-preferences' ? JSON.stringify({ compact }) : null } as Storage)
      expect(resolveSidebarLayout(null, legacy, catalog).compact).toBe(compact ?? null)
    }
  })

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
})

describe('sidebar fix regressions', () => {
  const catalog = { navigation: ['/', '/spools', '/new', 'plugin-nav', 'admin-nav', 'sidebar-profile'], plugins: [], adminLink: '/admin' }
  const pages = { ...catalog, navigation: ['/', '/spools', '/new', 'sidebar-profile'] }
  const savedGroups = (): SidebarLayout => ({ compact: null, rows: [
    { ...sidebarGroup('group/a', 'A'), links: [{ id: '/', shown: true, pinned: true }, { id: '/spools', shown: true, pinned: true }] },
    { kind: 'link', id: 'sidebar-profile', shown: true },
  ] })
  const ids = (layout: SidebarLayout) => layout.rows.map(row => row.id)

  it('puts a new page into the first group with pages and keeps the profile last', () => {
    const saved = savedGroups()
    const copy = structuredClone(saved)
    const result = resolveSidebarLayout(saved, null, pages)
    expect(saved).toEqual(copy)
    expect((result.rows[0] as SidebarLayoutGroup).links.map(link => link.id)).toEqual(['/', '/spools', '/new'])
    expect(result.rows.at(-1)?.id).toBe('sidebar-profile')
    expect(layoutForSave(result, saved, null, pages)).toEqual(result)
  })

  it('falls back to top-level links without a suitable group', () => {
    const saved: SidebarLayout = { compact: null, rows: [{ ...sidebarGroup('group/a'), links: [] }, { kind: 'link', id: 'sidebar-profile', shown: true }] }
    const result = resolveSidebarLayout(saved, null, pages)
    expect(ids(result).slice(0, 3)).toEqual(['/', '/spools', '/new'])
    expect(result.rows.at(-1)?.id).toBe('sidebar-profile')
  })

  it('emits the three dividers in the default layout', () => {
    expect(ids(resolveSidebarLayout(null, null, catalog))).toEqual([
      '/', '/spools', '/new', 'divider/plugins', 'plugin-nav', 'divider/admin', 'admin-nav', 'divider/admin-end', 'sidebar-profile'])
    expect(ids(resolveSidebarLayout(null, null, { ...catalog, navigation: ['/', 'plugin-nav', 'admin-nav'] })))
      .toEqual(['/', 'divider/plugins', 'plugin-nav', 'divider/admin', 'admin-nav', 'divider/admin-end'])
    expect(ids(resolveSidebarLayout(null, null, { ...catalog, navigation: ['/', 'admin-nav', 'plugin-nav'] })))
      .toEqual(['/', 'divider/admin', 'admin-nav', 'divider/plugins', 'plugin-nav'])
  })

  it('emits no divider for hidden headers and none for saved layouts', () => {
    const legacy = { navigation: [{ id: 'sidebar-plugins-header', shown: false }, { id: 'sidebar-admin-header', shown: false }],
      plugins: [], compact: null, hover: true, remember: false, showColorMode: true }
    expect(ids(resolveSidebarLayout(null, legacy, catalog)).filter(id => id.startsWith('divider/'))).toEqual([])
    expect(ids(resolveSidebarLayout(savedGroups(), null, catalog)).filter(id => id.startsWith('divider/'))).toEqual([])
  })

  it('hides generated dividers without content around them but keeps user dividers', () => {
    const row = (id: string, visible = true) => ({ id, divider: id.startsWith('divider/'), visible })
    const hidden = (rows: ReturnType<typeof row>[]) => [...hiddenGeneratedDividers(rows)]
    expect(hidden([row('/'), row('divider/plugins'), row('plugin-nav'), row('divider/admin'), row('admin-nav'), row('divider/admin-end'), row('/z')]))
      .toEqual([])
    // Non-admin: Admin hidden.
    expect(hidden([row('/'), row('divider/plugins'), row('plugin-nav'), row('divider/admin'), row('admin-nav', false), row('divider/admin-end')]))
      .toEqual(['divider/admin', 'divider/admin-end'])
    // No plugins.
    expect(hidden([row('/'), row('divider/plugins'), row('plugin-nav', false), row('divider/admin'), row('admin-nav'), row('divider/admin-end')]))
      .toEqual(['divider/admin', 'divider/admin-end'])
    // Both hidden.
    expect(hidden([row('/'), row('divider/plugins'), row('plugin-nav', false), row('divider/admin'), row('admin-nav', false)]))
      .toEqual(['divider/plugins', 'divider/admin'])
    // User dividers stay.
    expect(hidden([row('/'), row('divider/mine'), row('plugin-nav', false), row('divider/admin'), row('admin-nav', false)]))
      .toEqual(['divider/admin'])
  })
})
