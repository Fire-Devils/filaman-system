import {
  pluginsGroupId, type AccountSidebarPreferences, type SidebarLayout, type SidebarLayoutGroup,
} from './sidebar-preferences'

export type SidebarBaseline = Pick<AccountSidebarPreferences, 'sidebar' | 'layout' | 'group_expanded' | 'expanded'>

function rememberedGroups(layout: SidebarLayout) {
  return layout.rows.filter((row): row is SidebarLayoutGroup => row.kind === 'group' && row.caret && row.remember)
}

function remembered(row: SidebarLayoutGroup, account: SidebarBaseline | null) {
  return account?.group_expanded?.[row.id]
    ?? (row.id !== pluginsGroupId || (!account?.layout && account?.expanded === true))
}

export function createSidebarExpansion(account: () => AccountSidebarPreferences | null) {
  const local = new Map<string, boolean>()
  const pending = new Map<string, { value: boolean }>()
  const draft = new Map<string, boolean>()
  let reset = false

  function current(row: SidebarLayoutGroup) {
    if (reset) return row.id !== pluginsGroupId
    return pending.get(row.id)?.value ?? local.get(row.id)
      ?? (row.remember ? remembered(row, account()) : row.id !== pluginsGroupId)
  }

  const expanded = (row: SidebarLayoutGroup) => draft.get(row.id) ?? current(row)

  function stage(row: SidebarLayoutGroup, value: boolean) {
    if (value === current(row)) draft.delete(row.id)
    else draft.set(row.id, value)
  }

  function clear(useDefaults = false) {
    reset = useDefaults
    draft.clear()
  }

  function snapshot(layout: SidebarLayout, read = expanded) {
    return { reset, values: Object.fromEntries(rememberedGroups(layout).map(row => [row.id, read(row)])) }
  }

  function restore(layout: SidebarLayout, state: ReturnType<typeof snapshot>) {
    clear(state.reset)
    for (const row of rememberedGroups(layout)) {
      const value = state.values[row.id]
      if (typeof value === 'boolean') stage(row, value)
    }
  }

  function patch(layout: SidebarLayout, baseline: SidebarBaseline) {
    const group_expanded: Record<string, boolean | null> = {}
    const expected_group_expanded: Record<string, boolean | null> = {}
    const previous = new Set(baseline.layout ? rememberedGroups(baseline.layout).map(row => row.id) : [])
    if (!baseline.layout && baseline.sidebar?.remember) previous.add(pluginsGroupId)
    for (const row of layout.rows) {
      if (row.kind !== 'group') continue
      const remember = row.caret && row.remember
      const edited = remember && (draft.has(row.id) || !previous.has(row.id))
      if (!reset && !edited) continue
      // Reset clears old choices, but a group set to remember still saves its previewed state.
      group_expanded[row.id] = remember ? expanded(row) : null
      expected_group_expanded[row.id] = baseline.group_expanded?.[row.id] ?? null
    }
    return { group_expanded, expected_group_expanded }
  }

  return {
    expanded, stage, clear, snapshot, restore, patch,
    incoming(layout: SidebarLayout, baseline: SidebarBaseline, latest: AccountSidebarPreferences) {
      if (reset) return []
      return rememberedGroups(layout).filter(row => !draft.has(row.id) && !pending.has(row.id)
        && (baseline.layout ? baseline.group_expanded?.[row.id] !== latest.group_expanded?.[row.id]
          : row.id === pluginsGroupId && baseline.expanded !== latest.expanded))
    },
    restoreOpening(layout: SidebarLayout, opening: AccountSidebarPreferences | null) {
      restore(layout, snapshot(layout, row => remembered(row, opening)))
    },
    changed(layout: SidebarLayout, baseline: SidebarBaseline) {
      return (reset && Boolean(baseline.layout || baseline.sidebar))
        || rememberedGroups(layout).some(row => expanded(row) !== current(row))
    },
    enableCaret(id: string) {
      if (!draft.has(id)) draft.set(id, true)
    },
    local, pending,
    commit(result: AccountSidebarPreferences) {
      if (reset) local.clear()
      for (const [id, value] of draft) local.set(id, value)
      for (const id of Object.keys(result.group_expanded ?? {})) local.delete(id)
    },
  }
}
