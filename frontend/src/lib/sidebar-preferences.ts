export const sidebarStorageKey = 'sidebar-preferences'
export const legacyColorKey = 'sidebar-color-library'
export const expandedStorageKey = 'sidebar-plugins-expanded'
export const sidebarSyncKey = 'sidebar-preferences-changed'
export const colorModeId = 'sidebar-color-mode'
export const sidebarNavigationLimit = 128
export const sidebarPluginLimit = 512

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
}

export function defaultSidebarPreferences(): SidebarPreferences {
  return { navigation: [], plugins: [], compact: null, hover: true, remember: false, showColorMode: true }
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

export function mergeSidebarOrder(saved: SidebarItemPreference[], rows: SidebarItemPreference[], limit = Infinity) {
  const available = new Set(rows.map(row => row.id))
  const seen = new Set<string>()
  let next = 0
  let remainingSlots = limit - rows.length
  const merged: SidebarItemPreference[] = []
  // Fill the existing visible slots in editor order, keeping unavailable items in place.
  for (const row of saved) {
    if (!row?.id || seen.has(row.id)) continue
    seen.add(row.id)
    if (available.has(row.id)) merged.push(rows[next++])
    else if (remainingSlots > 0) {
      merged.push(row)
      remainingSlots--
    }
  }
  return merged.concat(rows.slice(next))
}
