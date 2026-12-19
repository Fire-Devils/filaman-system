export const sidebarStorageKey = 'sidebar-preferences'
export const legacyColorKey = 'sidebar-color-library'
export const expandedStorageKey = 'sidebar-plugins-expanded'
export const sidebarSyncKey = 'sidebar-preferences-changed'
export const colorModeId = 'sidebar-color-mode'
export const sidebarNavigationLimit = 128
export const sidebarPluginLimit = 512
export const sidebarLayoutLimit = 768
export const pluginsGroupId = 'plugin-nav'
export const adminGroupId = 'admin-nav'
export const profileId = 'sidebar-profile'

export type ColorMode = 'brand' | 'light' | 'dark'

export interface SidebarItemPreference {
  id: string
  shown: boolean
  pinned?: boolean | null
}

export interface SidebarPreferences {
  navigation: SidebarItemPreference[]
  plugins: SidebarItemPreference[]
  compact: boolean | null
  hover: boolean
  remember: boolean
  showColorMode: boolean
}

export interface AccountSidebarPreferences {
  sidebar: SidebarPreferences | null
  theme: ColorMode | null
  expanded: boolean | null
  layout?: SidebarLayout | null
  group_expanded?: Record<string, boolean>
}

export interface SidebarLayoutLink { kind: 'link'; id: string; shown: boolean }
export interface SidebarLayoutDivider { kind: 'divider'; id: string }
export interface SidebarLayoutMember { id: string; shown: boolean; pinned: boolean }
export type SidebarLayoutGroupItem = SidebarLayoutMember | SidebarLayoutDivider
export interface SidebarLayoutGroup {
  kind: 'group'
  id: string
  label?: string | null
  shown: boolean
  show_header: boolean
  caret: boolean
  hover: boolean
  remember: boolean
  links: SidebarLayoutGroupItem[]
}
export type SidebarRow = SidebarLayoutLink | SidebarLayoutDivider | SidebarLayoutGroup
export interface SidebarLayout { rows: SidebarRow[]; compact: boolean | null }
interface SidebarCatalog { navigation: string[]; plugins: string[]; adminLink: string }

export const generatedDividerIds = {
  plugins: 'divider/plugins', admin: 'divider/admin', adminEnd: 'divider/admin-end',
}

/** Generated dividers to hide: no visible content since the previous visible divider, or none after. */
export function hiddenGeneratedDividers(rows: { id: string; divider: boolean; visible: boolean }[]): Set<string> {
  const generated = new Set<string>(Object.values(generatedDividerIds))
  const hidden = new Set<string>()
  let contentBefore = false
  rows.forEach((row, index) => {
    if (row.divider) {
      if (!generated.has(row.id)) { contentBefore = false; return }
      const contentAfter = rows.slice(index + 1).some(next => !next.divider && next.visible)
      if (!contentBefore || !contentAfter) hidden.add(row.id)
      else contentBefore = false
    } else if (row.visible) contentBefore = true
  })
  return hidden
}

export function sidebarGroup(id: string, label: string | null = null): SidebarLayoutGroup {
  return { kind: 'group', id, label, shown: true, show_header: true, caret: false, hover: false, remember: false, links: [] }
}

function sidebarLink(id: string, shown = true): SidebarLayoutLink {
  return { kind: 'link', id, shown }
}

export function resolveSidebarLayout(
  saved: SidebarLayout | null, legacy: SidebarPreferences | null, catalog: SidebarCatalog,
): SidebarLayout {
  const pluginId = (key: string) => 'plugin/' + key
  const boundaries = [pluginsGroupId, adminGroupId, profileId]
  const pluginKeys = [...new Set([...(legacy?.plugins.map(row => row.id) ?? []), ...catalog.plugins])]

  if (!saved) {
    const navigation = legacy?.navigation ?? []
    const pluginRows = new Map(legacy?.plugins.map(row => [pluginId(row.id), row]))
    const top = navigation.filter(({ id }) => !['sidebar-admin-header', 'sidebar-plugins-header'].includes(id)
      && !id.startsWith('group/') && !id.startsWith('divider/'))
      .map(row => row.id === catalog.adminLink ? { ...row, id: adminGroupId } : row)
    const promoted = new Set(top.filter(row => row.id.startsWith('plugin/')).map(row => row.id))
    const ids = [...new Set([...catalog.navigation, ...top.map(row => row.id)])]
    const rows = arrangeSidebarItems(ids.map(id => ({ id })), top, boundaries)
    const showPluginsHeader = navigation.find(row => row.id === 'sidebar-plugins-header')?.shown !== false
    const plugins = { ...sidebarGroup(pluginsGroupId), caret: true, hover: legacy?.hover ?? true,
      remember: legacy?.remember ?? false, show_header: showPluginsHeader }
    plugins.links = pluginKeys.filter(key => !promoted.has(pluginId(key))).map(key => {
      const id = pluginId(key)
      const entry = pluginRows.get(id)
      const onlyInstalledPlugin = catalog.plugins.length === 1 && catalog.plugins[0] === key
      return { id, shown: entry?.shown !== false, pinned: onlyInstalledPlugin || entry?.pinned !== false }
    })
    const admin = { ...sidebarGroup(adminGroupId),
      show_header: navigation.find(row => row.id === 'sidebar-admin-header')?.shown !== false,
      links: [{ id: catalog.adminLink, shown: true, pinned: false }] }
    const resolved = rows.map((row): SidebarRow => {
      if (row.id === pluginsGroupId) return { ...plugins, shown: row.shown }
      if (row.id === adminGroupId) return { ...admin, shown: row.shown }
      if (row.id === profileId) return sidebarLink(row.id)
      if (row.id === colorModeId && !top.some(item => item.id === row.id)) return sidebarLink(row.id, legacy?.showColorMode !== false)
      return sidebarLink(row.id, promoted.has(row.id) ? pluginRows.get(row.id)?.shown !== false : row.shown)
    })
    const withDividers: SidebarRow[] = []
    resolved.forEach((row, index) => {
      const section = row.kind === 'group' && row.shown && row.show_header
      if (section && row.id === pluginsGroupId) withDividers.push({ kind: 'divider', id: generatedDividerIds.plugins })
      if (section && row.id === adminGroupId) withDividers.push({ kind: 'divider', id: generatedDividerIds.admin })
      withDividers.push(row)
      const next = resolved[index + 1]
      const pluginsFollow = next?.kind === 'group' && next.id === pluginsGroupId && next.shown && next.show_header
      if (section && row.id === adminGroupId && !pluginsFollow) withDividers.push({ kind: 'divider', id: generatedDividerIds.adminEnd })
    })
    return { compact: legacy?.compact ?? null, rows: withDividers }
  }

  const rows = structuredClone(saved.rows)
  const known = new Set(rows.flatMap(row => row.kind === 'group' ? row.links.map(link => link.id) : [row.id]))
  const missingPages = catalog.navigation.filter(id => id.startsWith('/') && !known.has(id))
  if (missingPages.length && !rows.some(row => row.kind === 'link' && row.id.startsWith('/'))) {
    // Without a top-level page link the pages would land below the profile; put them next to the other pages.
    const members = missingPages.map(id => ({ id, shown: true, pinned: true }))
    const host = rows.find((row): row is SidebarLayoutGroup => row.kind === 'group' && row.id !== pluginsGroupId
      && row.id !== adminGroupId && row.shown && row.links.some(link => link.id.startsWith('/')))
    if (host) host.links.splice(1 + host.links.findLastIndex(link => link.id.startsWith('/')), 0, ...members)
    else rows.unshift(...missingPages.map(id => sidebarLink(id)))
  }
  const present = new Set(rows.flatMap(row => row.kind === 'group' ? [row.id, ...row.links.map(link => link.id)] : [row.id]))
  const candidates = [...rows, ...catalog.navigation.filter(id => !present.has(id)).map(id => {
      if (id === pluginsGroupId) return { ...sidebarGroup(id), caret: true, hover: true }
      if (id === adminGroupId) return sidebarGroup(id)
      return sidebarLink(id)
  })]
  const byId = new Map(candidates.map(row => [row.id, row]))
  const ordered = arrangeSidebarItems(
    candidates.map(({ id }) => ({ id })),
    rows.map(row => ({ id: row.id, shown: true })),
    [...boundaries, ...rows.filter(row => row.kind === 'group').map(row => row.id)],
  ).map(({ id }) => byId.get(id)!)
  const plugins = ordered.find(row => row.kind === 'group' && row.id === pluginsGroupId) as SidebarLayoutGroup | undefined
  const admin = ordered.find(row => row.kind === 'group' && row.id === adminGroupId) as SidebarLayoutGroup | undefined
  if (plugins) for (const key of catalog.plugins) {
    const id = pluginId(key)
    if (!present.has(id)) plugins.links.push({ id, shown: true, pinned: true })
  }
  if (admin && !present.has(catalog.adminLink)) admin.links.push({ id: catalog.adminLink, shown: true, pinned: false })
  return { ...saved, rows: ordered }
}

export function moveSidebarItem(
  layout: SidebarLayout, id: string, groupId: string | null,
  position?: 'start' | { id: string; after: boolean },
): SidebarLayout {
  const rows = structuredClone(layout.rows)
  const groups = rows.filter(row => row.kind === 'group')
  const destination = groups.find(row => row.id === groupId)
  if (groupId && !destination) return layout
  const source = groups.find(row => row.links.some(link => link.id === id))
  if (source === destination && !position) return layout
  const item = source?.links.find(row => row.id === id)
    ?? rows.find((row): row is SidebarLayoutLink | SidebarLayoutDivider => row.kind !== 'group' && row.id === id)
  if (!item) return layout
  if (source) source.links = source.links.filter(row => row.id !== id)
  else rows.splice(rows.findIndex(row => row.id === id), 1)

  const siblings = destination?.links ?? rows
  let index = position === 'start' ? 0 : destination ? siblings.length : rows.indexOf(source!) + 1
  if (typeof position === 'object') {
    const anchor = siblings.findIndex(row => row.id === position.id)
    if (anchor === -1) return layout
    index = anchor + Number(position.after)
  }
  if (destination) {
    const pinned = source === destination && 'pinned' in item && item.pinned
    destination.links.splice(index, 0, 'shown' in item ? { id, shown: item.shown, pinned } : item)
  } else rows.splice(index, 0, 'shown' in item ? sidebarLink(id, item.shown) : item)
  return { ...layout, rows }
}

export function removeSidebarGroup(layout: SidebarLayout, id: string): SidebarLayout {
  if (!id.startsWith('group/')) return layout
  return { ...layout, rows: layout.rows.flatMap(row =>
    row.kind === 'group' && row.id === id ? row.links.map(item => 'shown' in item ? sidebarLink(item.id, item.shown) : item) : [row]) }
}

export function sidebarLayoutSize({ rows }: SidebarLayout) {
  return rows.reduce((total, row) => total + 1 + (row.kind === 'group' ? row.links.length : 0), 0)
}

export function layoutForSave(
  layout: SidebarLayout, saved: SidebarLayout | null, legacy: SidebarPreferences | null, catalog: SidebarCatalog,
): SidebarLayout | null {
  let size = sidebarLayoutSize(layout)
  if (size <= sidebarLayoutLimit) return layout
  if (!saved) return null
  const explicit = new Set(saved.rows.flatMap(row => row.kind === 'group' ? [row.id, ...row.links.map(link => link.id)] : [row.id]))
  const compact = structuredClone(layout)
  const expected = JSON.stringify(layout)
  // Discovery appends default members in order. Try dropping them from the end and check the round trip.
  for (let index = compact.rows.length - 1; index >= 0; index--) {
    const row = compact.rows[index]
    if (row.kind === 'group') {
      for (let memberIndex = row.links.length - 1; memberIndex >= 0; memberIndex--) {
        const member = row.links[memberIndex]
        if (explicit.has(member.id) || !('shown' in member) || !member.shown || !member.pinned) continue
        row.links.splice(memberIndex, 1)
        if (JSON.stringify(resolveSidebarLayout(compact, legacy, catalog)) !== expected) {
          row.links.splice(memberIndex, 0, member)
        } else if (--size === sidebarLayoutLimit) return compact
      }
    } else if (row.kind === 'link' && row.shown && !explicit.has(row.id)) {
      compact.rows.splice(index, 1)
      if (JSON.stringify(resolveSidebarLayout(compact, legacy, catalog)) !== expected) {
        compact.rows.splice(index, 0, row)
      } else if (--size === sidebarLayoutLimit) return compact
    }
  }
  return null
}

export function readLegacySidebarPreferences(storage: Storage): SidebarPreferences | null {
  let saved: Partial<SidebarPreferences> | null = null
  try {
    saved = JSON.parse(storage.getItem(sidebarStorageKey) ?? 'null')
  } catch { /* Keep the default layout if storage is invalid. */ }
  if (!saved && storage.getItem(legacyColorKey) !== 'false') return null
  const validRows = (rows: SidebarItemPreference[] | undefined, limit: number): SidebarItemPreference[] =>
    Array.isArray(rows) ? rows.filter(row => typeof row?.id === 'string' && /^[A-Za-z0-9_/-]{1,128}$/.test(row.id))
      .slice(0, limit).map(row => ({ id: row.id, shown: row.shown !== false, pinned: row.pinned !== false })) : []
  const navigation = validRows(saved?.navigation, sidebarNavigationLimit)
  if (storage.getItem(legacyColorKey) === 'false' && !navigation.some(row => row.id === '/filaments/colors')) {
    navigation.splice(sidebarNavigationLimit - 1)
    navigation.push({ id: '/filaments/colors', shown: false })
  }
  return {
    navigation,
    plugins: validRows(saved?.plugins, sidebarPluginLimit),
    compact: typeof saved?.compact === 'boolean' ? saved.compact : null,
    hover: saved?.hover !== false,
    remember: saved?.remember === true,
    showColorMode: saved?.showColorMode !== false,
  }
}

export function arrangeSidebarItems<T extends { id: string }>(
  items: T[], preferences: SidebarItemPreference[], boundaryIds: string[] = [],
): (T & { shown: boolean; pinned: boolean })[] {
  const remaining = new Map(items.map(item => [item.id, item]))
  const ordered: (T & { shown: boolean; pinned: boolean })[] = []
  for (const preference of preferences) {
    const item = remaining.get(preference?.id)
    if (!item) continue
    ordered.push({ ...item, shown: preference.shown !== false, pinned: preference.pinned !== false })
    remaining.delete(item.id)
  }
  const missing = [...remaining.values()].map(item => ({ ...item, shown: true, pinned: true }))
  const pages = boundaryIds.length ? missing.filter(item => item.id.startsWith('/')) : []
  if (pages.length) {
    // New built-in pages land at the end of the first section of pages, not below the profile.
    const isPage = (id: string) => id.startsWith('/') || id.startsWith('plugin/')
    const boundary = ordered.findIndex(item => boundaryIds.includes(item.id))
    const end = boundary < 0 ? ordered.length : boundary
    let anchor = -1
    for (let index = end - 1; index >= 0 && anchor < 0; index--) if (isPage(ordered[index].id)) anchor = index
    for (let index = ordered.length - 1; index >= 0 && anchor < 0; index--) if (ordered[index].id.startsWith('/')) anchor = index
    if (anchor >= 0) {
      ordered.splice(anchor + 1, 0, ...pages)
      return ordered.concat(missing.filter(item => !pages.includes(item)))
    }
  }
  return ordered.concat(missing)
}
