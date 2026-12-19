import { navigate as navigatePanel, type TransitionBeforePreparationEvent } from 'astro:transitions/client'
import { t } from './i18n'
import { createEditHistory } from './edit-history'
import { createSidebarExpansion, type SidebarBaseline } from './sidebar-expansion'
import { setupSidebarPresets } from './sidebar-presets'
import { navHrefFor } from './plugin-nav'
import { createPluginIcon } from './plugin-icon'
import type { AppDialogs } from './form-dialog'
import { api, ApiError } from './api'
import { isAbortError } from './abort'
import { createSidebarGroups, orderSidebarChildren } from './sidebar-groups'
import {
  adminGroupId, colorModeId, expandedStorageKey, layoutForSave, legacyColorKey, moveSidebarItem, pluginsGroupId, profileId,
  readLegacySidebarPreferences, removeSidebarGroup, resolveSidebarLayout, sidebarGroup,
  sidebarStorageKey, sidebarSyncKey, type AccountSidebarPreferences, type ColorMode, type SidebarLayout,
  type SidebarLayoutGroup, type SidebarPreferences, type SidebarRow,
  generatedDividerIds, hiddenGeneratedDividers,
} from './sidebar-preferences'

interface SidebarLink {
  id: string
  name: string
  element: HTMLElement
  iconUrl?: string | null
}

interface PluginLink {
  plugin_key: string
  name: string
  page_url: string
  icon_url?: string | null
}

function sidebarPluginIcon(url?: string | null) {
  const icon = createPluginIcon(url)
  icon.classList.add('fm-nav-icon')
  return icon
}

export function setupSidebar(highlightActiveNav: () => void) {
  const nav = document.getElementById('sidebar-nav')!
  const sidebarContent = document.getElementById('sidebar-content')!
  const group = document.getElementById('plugin-nav')!
  const admin = document.getElementById('admin-nav')!
  const profile = document.getElementById('sidebar-profile')!
  const footer = profile.parentElement!
  const adminLink = admin.querySelector<HTMLAnchorElement>('a')!
  const adminLinkId = adminLink.getAttribute('href')!
  let form = document.querySelector<HTMLFormElement>('#sidebar-settings-form')
  let plugins: SidebarLink[] = []
  let pluginStatus = 'common.loading'
  let adminAllowed = false
  const items: SidebarLink[] = [...nav.children, profile].map(element => ({
    id: element.getAttribute('href') ?? element.id,
    name: element.textContent?.trim() ?? '',
    element: element as HTMLElement,
  }))
  const catalog = () => ({
    navigation: items.map(item => item.id), plugins: plugins.map(plugin => plugin.id), adminLink: adminLinkId,
  })
  const groupLabel = (row: SidebarLayoutGroup) =>
    row.id === pluginsGroupId ? t('nav.plugins') : row.id === adminGroupId ? t('nav.admin') : row.label ?? ''
  const currentLinks = () => new Map<string, SidebarLink>([
    ...items.filter(item => item.element !== group && item.element !== admin).map(item => [item.id, item] as const),
    ...plugins.map(item => ['plugin/' + item.id, item] as const),
    ...(adminAllowed ? [[adminLinkId, { id: adminLinkId, element: adminLink, name: adminLink.textContent?.trim() ?? '' }] as const] : []),
  ])

  // A hidden group member can be detached while the theme changes elsewhere.
  const sidebarThemeButtons = nav.querySelectorAll<HTMLButtonElement>('#sidebar-color-mode button[data-theme]')
  const themeButtons = () => [
    ...sidebarThemeButtons,
    ...document.querySelectorAll<HTMLButtonElement>('.settings-appearance .fm-theme-toggle button[data-theme], .sidebar-editor-theme button[data-theme]'),
  ]
  let accountId: number | undefined
  let account: AccountSidebarPreferences | null = null
  let baseline: SidebarBaseline = { sidebar: null, expanded: null }
  let draftLayout: SidebarLayout | null = null
  const expansion = createSidebarExpansion(() => account)
  let changingTheme = false
  let loadingAccount = false
  let refreshAfterLoad = false
  let refreshGeneration = 0
  let pendingWrites = 0
  let failedWrites = 0
  let writes: Promise<unknown> = Promise.resolve()
  let sidebarSave: Promise<void> | undefined
  let navigationRequest: symbol | undefined
  let committingPanel: AbortSignal | undefined
  const isLeaving = () => navigationRequest || (committingPanel && !committingPanel.aborted)
  const hasPendingWrite = () => Boolean(sidebarSave || pendingWrites)
  const dirty = () => form?.matches('[data-dirty]')
  const preferenceUrl = () => `/me/preferences/sidebar-layout?account_id=${accountId}`
  const readAccount = () => api.get<AccountSidebarPreferences>(preferenceUrl(), {
    cache: 'no-store', signal: AbortSignal.timeout(5000),
  })

  function applyTheme(theme: ColorMode) {
    document.documentElement.dataset.theme = theme
    // Presentation cache only; account preferences remain authoritative.
    if (window.parent === window) {
      try { localStorage.setItem('filaman-theme-cache', theme) } catch { /* Storage may be blocked. */ }
    }
    themeButtons().forEach(button => {
      const selected = button.dataset.theme === theme
      button.classList.toggle('active', selected)
      button.setAttribute('aria-pressed', String(selected))
    })
  }

  function patchAccount(data: Partial<Omit<AccountSidebarPreferences, 'group_expanded'>> & {
    group_expanded?: Record<string, boolean | null>
    expected_group_expanded?: Record<string, boolean | null>
    expected_layout?: SidebarLayout | null
    expected_sidebar?: SidebarPreferences | null
    import_legacy?: boolean
  }) {
    pendingWrites++
    ++refreshGeneration
    const signal = AbortSignal.timeout(15000)
    const requestedAccount = accountId
    const url = preferenceUrl()
    const write = writes.then(async () => {
      const result = await api.patch<AccountSidebarPreferences>(url, data, {
        signal, keepalive: !data.sidebar && !('layout' in data),
      })
      if (requestedAccount !== accountId) throw new DOMException('Account changed', 'AbortError')
      account = result
      try {
        localStorage.setItem(sidebarSyncKey, `${accountId}:${Date.now()}:${Math.random()}`)
      } catch { /* Other tabs refresh when brought to the foreground. */ }
      return result
    }).finally(() => pendingWrites--)
    writes = write.catch(() => {
      // The form handles conflicts and reports its final outcome separately.
      if (!('expected_sidebar' in data) && !('expected_layout' in data)) failedWrites++
    })
    return write
  }

  async function waitForWrites() {
    const failures = failedWrites
    while (hasPendingWrite()) await (sidebarSave ?? writes)
    return failedWrites === failures
  }

  async function navigate(action: () => void | Promise<void>) {
    const request = navigationRequest = Symbol()
    try {
      const saved = await waitForWrites()
      if (saved && request === navigationRequest) await action()
    } finally {
      if (request === navigationRequest) navigationRequest = undefined
    }
  }

  // Observe clicks before Astro's document listener, after controls can prevent navigation.
  document.body.addEventListener('click', event => {
    if (!hasPendingWrite() || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    const link = (event.target as Element).closest<HTMLAnchorElement>('a[href]')
    if (!link || link.hasAttribute('download') || (link.target && link.target !== '_self')) return
    const target = new URL(link.href)
    if (target.origin !== location.origin || (target.href.includes('#') && target.pathname === location.pathname && target.search === location.search)) return
    event.preventDefault()
    void navigate(() => {
      if (document.querySelector('main[data-panel]') && !link.hasAttribute('data-astro-reload')) {
        void navigatePanel(target.href, { sourceElement: link, history: link.dataset.astroHistory === 'replace' ? 'replace' : 'auto' })
      } else location.assign(target.href)
    })
  })

  let panelHistoryIndex: number | undefined = history.state?.index
  let restoreHistoryIndex: number | undefined
  const canceledNavigation = Symbol()
  function guardPanelNavigation(event: TransitionBeforePreparationEvent, prepare: () => Promise<void>) {
    const traversing = event.navigationType === 'traverse'
    const from = panelHistoryIndex
    const to = history.state?.index
    if (traversing) navigationRequest = undefined
    const restoring = traversing && restoreHistoryIndex !== undefined && to === restoreHistoryIndex
    if (traversing) restoreHistoryIndex = undefined
    const failures = failedWrites
    return async () => {
      if (event.info === canceledNavigation || restoring ||
        (traversing && hasPendingWrite() && typeof from === 'number' && from === to)) {
        event.newDocument = document
        return
      }
      if (!hasPendingWrite() || await waitForWrites()) {
        if (event.signal.aborted) return
        await prepare()
        if (event.signal.aborted || (!event.defaultPrevented && event.newDocument === document)) return
        // Save can begin while the outgoing editor is still visible during preparation.
        if (hasPendingWrite()) await waitForWrites()
        if (event.signal.aborted) return
        if (failures === failedWrites) {
          if (!event.defaultPrevented) committingPanel = event.signal
          return
        }
      }
      if (event.signal.aborted) return
      if (traversing && typeof from === 'number' && typeof to === 'number' && from !== to) {
        // Restore the URL and history index without replacing the editor.
        restoreHistoryIndex = from
        const canceled = new Promise<void>(resolve => event.signal.addEventListener('abort', () => resolve(), { once: true }))
        history.go(from - to)
        await canceled
        return
      }
      if (event.defaultPrevented) {
        // Supersede Astro's full-page fallback before it can replace the editor.
        void navigatePanel(event.from.href, { history: 'replace', info: canceledNavigation })
        return
      }
      event.to = event.from
      event.newDocument = document
    }
  }

  window.addEventListener('beforeunload', event => {
    if (!hasPendingWrite()) return
    event.preventDefault()
    event.returnValue = ''
  })

  function reportSaveError(error: unknown) {
    if (isAbortError(error)) return
    const message = t('settings.sidebarSaveError')
    if (settings) settings.setStatus(message, true)
    else void (window as typeof window & AppDialogs).__fmAlert(message)
  }

  themeButtons().forEach(button => { button.disabled = true })
  document.addEventListener('click', async event => {
    if (!(event.target instanceof Element)) return
    const button = event.target.closest<HTMLButtonElement>('.fm-theme-toggle button[data-theme]')
    if (!button || button.disabled || button.closest('[inert]')) return
    if (changingTheme || isLeaving()) return
    const theme = button.dataset.theme as ColorMode
    changingTheme = true
    applyTheme(theme)
    themeButtons().forEach(button => { button.setAttribute('aria-disabled', 'true') })
    try {
      const result = await patchAccount({ theme })
      applyAccount(result)
    } catch (error) {
      reportSaveError(error)
    } finally {
      changingTheme = false
      applyTheme(account?.theme ?? 'brand')
      themeButtons().forEach(button => { button.removeAttribute('aria-disabled') })
    }
  })

  const savedLayout = () => resolveSidebarLayout(baseline.layout ?? null, baseline.sidebar, catalog())
  const layout = () => draftLayout ? resolveSidebarLayout(draftLayout, null, catalog()) : savedLayout()
  const forSave = (current = layout()) => layoutForSave(current, baseline.layout ?? null, baseline.sidebar, catalog())
  const groups = createSidebarGroups(nav, { label: groupLabel, toggle: toggleGroup, update: highlightActiveNav, divider: sidebarDividerElement })

  function toggleGroup(row: SidebarLayoutGroup) {
    if (isLeaving() || sidebarSave) return
    const value = !expansion.expanded(row)
    if (dirty() && settings) {
      expansion.stage(row, value)
      settings.updateDraft(layout(), false)
      return
    }
    const saved = account?.layout?.rows.find(item => item.kind === 'group' && item.id === row.id)
    const remembered = row.remember && saved?.kind === 'group' && saved.caret && saved.remember
    const legacy = !account?.layout && account?.sidebar?.remember && row.id === pluginsGroupId && row.remember
    if (!remembered && !legacy) {
      expansion.local.set(row.id, value)
      renderNav()
      return
    }
    const user = accountId
    const pending = { value }
    expansion.pending.set(row.id, pending)
    expansion.local.delete(row.id)
    settings?.syncExpansion()
    renderNav()
    void patchAccount(legacy ? { expanded: value } : { group_expanded: { [row.id]: value } })
      .then(result => {
        // Acknowledge only this toggle. Other groups may have changed in another tab.
        if (legacy) baseline = { ...baseline, expanded: result.expanded }
        else if (result.group_expanded?.[row.id] === value) {
          baseline = { ...baseline, group_expanded: { ...baseline.group_expanded, [row.id]: value } }
        }
      })
      .catch(error => {
        if (user === accountId) {
          reportSaveError(error)
          void refreshAccount()
        }
      }).finally(() => {
        if (user === accountId && expansion.pending.get(row.id) === pending) {
          expansion.pending.delete(row.id)
          settings?.syncExpansion()
          renderNav()
        }
      })
  }

  function updateDensity(compact: boolean | null) {
    nav.classList.toggle('sidebar-nav-compact', compact === true)
    if (compact === null && sidebarContent.scrollHeight > sidebarContent.clientHeight) {
      nav.classList.add('sidebar-nav-compact')
    }
    form?.toggleAttribute('data-compact', nav.classList.contains('sidebar-nav-compact'))
  }

  const densityObserver = new ResizeObserver(() => {
    if (typeof (draftLayout ?? baseline.layout ?? baseline.sidebar)?.compact !== 'boolean') updateDensity(null)
  })
  densityObserver.observe(sidebarContent)
  densityObserver.observe(nav)
  const dividers = new Map<string, HTMLElement>()

  function sidebarDividerElement(id: string) {
    let divider = dividers.get(id)
    if (!divider) {
      divider = document.createElement('hr')
      divider.className = 'fm-divider'
      dividers.set(id, divider)
    }
    return divider
  }

  function renderNav(removed: SidebarLink[] = []) {
    groups.closePreview()
    const focused = document.activeElement as HTMLElement | null
    const wasFocused = focused && (nav.contains(focused) || profile.contains(focused))
    for (const item of removed) item.element.remove()
    const current = layout()
    const links = new Map([...currentLinks()].map(([id, item]) => [id, item.element]))
    // Keep Settings and Logout reachable when the profile's whole group is hidden.
    const actionsOnly = current.rows.some(row => row.kind === 'group' && row.links.some(member =>
      member.id === profileId && (!row.shown || ('shown' in member && !member.shown))))
    profile.toggleAttribute('data-actions-only', actionsOnly)
    if (actionsOnly) {
      links.delete(profileId)
      if (profile.parentElement !== footer) footer.prepend(profile)
    }
    const ordered: HTMLElement[] = []
    for (const row of current.rows) {
      if (row.kind === 'group') {
        ordered.push(groups.render(row, links, expansion.expanded(row), Boolean(sidebarSave)))
      } else if (row.kind === 'divider') {
        ordered.push(sidebarDividerElement(row.id))
      } else {
        const element = links.get(row.id)
        if (!element) continue
        element.hidden = row.id !== profileId && !row.shown
        if (element === profile && row === current.rows.at(-1)) {
          if (profile.parentElement !== footer) footer.prepend(profile)
        } else ordered.push(element)
      }
    }
    const ids = new Set(current.rows.map(row => row.id))
    groups.prune(ids)
    const groupDividers = new Set(current.rows.flatMap(row =>
      row.kind === 'group' ? row.links.filter(item => 'kind' in item).map(item => item.id) : []))
    for (const id of dividers.keys()) if (!ids.has(id) && !groupDividers.has(id)) dividers.delete(id)
    orderSidebarChildren(nav, ordered)
    const hiddenDividers = hiddenGeneratedDividers(ordered.map(element => {
      const id = [...dividers].find(([, divider]) => divider === element)?.[0]
      return { id: id ?? '', divider: Boolean(id), visible: !element.hidden }
    }))
    for (const [id, divider] of dividers) {
      divider.hidden = hiddenDividers.has(id)
      divider.toggleAttribute('data-generated', Object.values(generatedDividerIds).includes(id))
    }
    highlightActiveNav()
    updateDensity(current.compact)
    const stillInSidebar = document.activeElement instanceof HTMLElement
      && (nav.contains(document.activeElement) || profile.contains(document.activeElement))
      && document.activeElement.getClientRects().length
    if (wasFocused && !stillInSidebar) {
      const next = focused.getClientRects().length ? focused
        : Array.from(nav.querySelectorAll<HTMLElement>('button:not(:disabled), a[href]')).find(item => item.getClientRects().length)
          ?? document.getElementById('sidebar-toggle')
      next?.focus({ preventScroll: true })
    }
  }

  let settings = form && setupSettings(form)
  renderNav()

  document.addEventListener('astro:before-swap', event => {
    if (committingPanel === event.signal) committingPanel = undefined
  })
  document.addEventListener('astro:after-swap', () => {
    panelHistoryIndex = history.state?.index
    const nextForm = document.querySelector<HTMLFormElement>('#sidebar-settings-form')
    if (nextForm !== form) {
      const discardDraft = dirty()
      settings?.dispose()
      if (discardDraft) restoreSavedLayout()
      form = nextForm
      settings = form && setupSettings(form)
      if (account) settings?.enable()
      else if (settings) void refreshAccount()
      if (discardDraft || settings) renderNav()
    }
    themeButtons().forEach(button => { button.disabled = !account })
    if (account) applyTheme(account.theme ?? 'brand')
  })

  function restoreSavedLayout() {
    baseline = account ?? { sidebar: null, expanded: null }
    draftLayout = null
    expansion.clear()
  }

  function hasNewerLayout(result: AccountSidebarPreferences) {
    return JSON.stringify([baseline.sidebar, baseline.layout ?? null]) !== JSON.stringify([result.sidebar, result.layout ?? null])
  }

  function applyAccount(result: AccountSidebarPreferences) {
    account = result
    if (!changingTheme) applyTheme(result.theme ?? 'brand')
    if (!hasNewerLayout(result)) {
      if (settings) settings.receiveExpansion(result)
      else baseline = result
    } else if (!dirty() && !settings?.editingName()) {
      restoreSavedLayout()
      settings?.remoteChange()
      settings?.render()
    }
    renderNav()
  }

  async function refreshAccount() {
    if (accountId === undefined || loadingAccount) return
    if (!account) return loadAccount(accountId)
    await writes
    if (pendingWrites) return
    const generation = ++refreshGeneration
    try {
      const result = await readAccount()
      if (generation === refreshGeneration) applyAccount(result)
    } catch { /* Keep the current settings during a transient read failure. */ }
  }
  window.addEventListener('storage', event => {
    if (event.key !== sidebarSyncKey || !event.newValue?.startsWith(`${accountId}:`)) return
    if (loadingAccount) refreshAfterLoad = true
    else void refreshAccount()
  })
  window.addEventListener('pageshow', event => { if (event.persisted) void refreshAccount() })
  window.addEventListener('focus', () => void refreshAccount())
  document.addEventListener('visibilitychange', () => { if (!document.hidden) void refreshAccount() })

  function setupSettings(settingsForm: HTMLFormElement) {
    const list = settingsForm.querySelector<HTMLUListElement>('#sidebar-navigation-order')!
    const lists = settingsForm.querySelector<HTMLElement>('.sidebar-settings-lists')!
    const toolbar = settingsForm.querySelector<HTMLElement>('.sidebar-settings-toolbar')!
    const toolbarObserver = new IntersectionObserver(([start]) => {
      toolbar.toggleAttribute('data-stuck', start.boundingClientRect.bottom <= 0)
    })
    toolbarObserver.observe(settingsForm.querySelector('.sidebar-settings-start')!)
    // Large text can leave too little room to edit below a sticky toolbar.
    const fitToolbar = () => { toolbar.toggleAttribute('data-scrolls', toolbar.offsetHeight > innerHeight / 2) }
    const toolbarSize = new ResizeObserver(fitToolbar)
    toolbarSize.observe(toolbar)
    window.addEventListener('resize', fitToolbar)
    lists.addEventListener('focusin', event => {
      const control = event.target
      if (!(control instanceof HTMLElement) || !control.matches(':focus-visible') || control.matches('.sidebar-reorder')) return
      const bounds = control.getBoundingClientRect()
      const top = Math.max(0, toolbar.getBoundingClientRect().bottom) + 6
      if (bounds.top < top || bounds.bottom > innerHeight - 6) {
        window.scrollBy({ top: bounds.top - (top + innerHeight - bounds.height) / 2, behavior: 'instant' })
      }
    })
    const layouts = settingsForm.querySelector<HTMLButtonElement>('#sidebar-layouts')!
    const undo = settingsForm.querySelector<HTMLButtonElement>('#sidebar-undo')!
    const redo = settingsForm.querySelector<HTMLButtonElement>('#sidebar-redo')!
    const save = settingsForm.querySelector<HTMLButtonElement>('[type="submit"]')!
    const status = settingsForm.querySelector<HTMLElement>('#sidebar-settings-status')!
    const moveStatus = settingsForm.querySelector<HTMLElement>('#sidebar-move-status')!
    function setStatus(message: string, error = false) {
      status.toggleAttribute('data-error', error)
      if (status.textContent !== message) status.textContent = message
    }
    const template = document.querySelector<HTMLTemplateElement>('#sidebar-settings-row')!
    const renameControl = document.querySelector<HTMLTemplateElement>('#sidebar-editor-rename-control')!
    const identity = profile.querySelector<HTMLElement>('.hide-collapsed')!
    const profileObserver = new MutationObserver(() => {
      list.querySelector('.sidebar-editor-identity')?.replaceWith(copyProfileIdentity())
    })
    profileObserver.observe(identity, { subtree: true, childList: true, characterData: true, attributes: true })
    let openingAccount: AccountSidebarPreferences | null = null
    let externalChange = false
    let restoringOpening = false
    let source: string | null = null
    let savedSource: string | null = null
    let renaming: string | undefined
    let replacingRows = false
    let drag: { row: HTMLElement; id: number; y: number } | undefined
    type Placement = { row: HTMLElement; position: 'before' | 'after' | 'inside' | 'inside-end' }
    let dropTarget: Placement | undefined

    const sameLayout = (a: SidebarLayout, b: SidebarLayout) =>
      a.compact === b.compact && JSON.stringify(a.rows) === JSON.stringify(b.rows)

    function labelRowActions(row: Element, name: string) {
      const label = (key: string) => t(key).replace('{name}', () => name)
      for (const arrow of row.querySelectorAll<HTMLButtonElement>('[data-step]')) {
        arrow.title = t(arrow.dataset.step === '1' ? 'settings.sidebarMoveDown' : 'settings.sidebarMoveUp')
        arrow.setAttribute('aria-label', `${name}, ${arrow.title}`)
      }
      row.querySelector('.sidebar-reorder')!.setAttribute('aria-label', label('settings.sidebarReorder'))
      const visibility = row.querySelector<HTMLButtonElement>('.sidebar-visibility')!
      const titleOnly = visibility.dataset.action === 'show_header'
      const visibilityLabel = label(titleOnly ? 'settings.sidebarShowNamedHeader' : 'settings.sidebarShowItem')
      visibility.setAttribute('aria-label', visibilityLabel)
      visibility.title = titleOnly
        ? t(visibility.getAttribute('aria-pressed') === 'true' ? 'settings.sidebarHideTitle' : 'settings.sidebarShowTitle')
        : visibilityLabel
      const pencil = row.querySelector<HTMLButtonElement>('[data-action="rename"]')
      if (pencil) {
        pencil.title = label('settings.sidebarRenameHeader')
        pencil.setAttribute('aria-label', pencil.title)
      }
    }

    function labelGroupPins(group: HTMLElement, section: string) {
      for (const pin of group.querySelectorAll<HTMLButtonElement>('[data-action="pinned"]:not([hidden])')) {
        const name = pin.closest<HTMLElement>('li[data-name]')!.dataset.name!
        const pinned = pin.getAttribute('aria-pressed') === 'true'
        pin.title = t(pinned ? 'settings.sidebarUnpinTooltip' : 'settings.sidebarPinTooltip')
          .replace(/\{(name|section)\}/g, (_, key) => key === 'name' ? name : section)
      }
    }

    function copyProfileIdentity() {
      const copy = identity.cloneNode(true) as HTMLElement
      copy.classList.replace('hide-collapsed', 'sidebar-editor-identity')
      copy.querySelectorAll('[id]').forEach(node => node.removeAttribute('id'))
      return copy
    }

    function profilePreview() {
      const preview = profile.cloneNode(false) as HTMLElement
      preview.removeAttribute('id')
      preview.classList.add('sidebar-editor-profile')
      preview.setAttribute('role', 'group')
      preview.setAttribute('aria-label', t('settings.sidebarProfilePreview'))
      preview.title = t('settings.sidebarProfilePreview')
      const actions = profile.querySelector<HTMLElement>('.sidebar-profile-actions')!.cloneNode(true) as HTMLElement
      actions.setAttribute('aria-hidden', 'true')
      actions.replaceChildren(...actions.querySelectorAll('svg'))
      preview.append(copyProfileIdentity(), actions)
      return preview
    }

    function render(scrollTop = window.scrollY) {
      const current = layout()
      const links = currentLinks()
      const visibleGroups = current.rows.filter(row =>
        row.kind === 'group' && (row.id !== adminGroupId || adminAllowed || row.links.some(item => 'kind' in item || links.has(item.id))))
      const focused = document.activeElement as HTMLElement | null
      const focusedId = focused?.closest<HTMLElement>('li[data-id]')?.dataset.id
      const focusAction = focused?.dataset.action ?? focused?.dataset.step
      const editingName = focusAction === 'label' && focusedId === renaming && focused instanceof HTMLInputElement ? focused : null
      const names = (id: string) => {
        const item = links.get(id)
        if (id === profileId) return t('settings.profile')
        if (id === colorModeId) return t('theme.colorMode')
        return item?.element.querySelector('[data-i18n]')?.textContent?.trim() || item?.name || ''
      }
      const checkbox = (parent: HTMLElement, field: string, label: string, checked: boolean) => {
        const wrapper = document.createElement('label')
        const input = document.createElement('input')
        input.type = 'checkbox'
        input.className = 'fm-checkbox'
        input.dataset.action = field
        input.checked = checked
        wrapper.append(input, document.createTextNode(label))
        parent.append(wrapper)
        return input
      }
      function makeRow(row: SidebarRow, parent?: SidebarLayoutGroup) {
        const item = template.content.firstElementChild!.cloneNode(true) as HTMLLIElement
        item.dataset.id = row.id
        item.dataset.kind = row.kind
        if (parent) item.dataset.parent = parent.id
        if ('shown' in row && !row.shown && row.id !== profileId) item.dataset.sidebarHidden = ''
        const name = row.kind === 'group' ? groupLabel(row)
          : row.kind === 'divider' ? t('settings.sidebarDivider') : names(row.id)
        item.dataset.name = name
        // iOS browser sheets can pan even with touch-action: none. Claim only the grip's touch.
        item.querySelector('.sidebar-reorder')!.addEventListener('touchstart', event => event.preventDefault(), { passive: false })
        const label = item.querySelector('.sidebar-item-label')!
        const controls = item.querySelector<HTMLElement>('.sidebar-item-controls')!
        if (row.kind === 'group') {
          const title = document.createElement('span')
          title.className = 'sidebar-plugin-label sidebar-editor-title'
          title.toggleAttribute('data-title-hidden', !row.show_header)
          title.id = 'sidebar-editor-heading-' + row.id
          title.textContent = name
          label.append(title)

          const options = document.createElement('div')
          options.className = 'sidebar-header-options'
          options.setAttribute('role', 'group')
          options.setAttribute('aria-labelledby', title.id)
          if (row.show_header) checkbox(options, 'caret', t('settings.sidebarCollapsible'), row.caret)
          const toggle = document.createElement('button')
          toggle.type = 'button'
          toggle.dataset.action = 'shown'
          toggle.textContent = t(row.shown ? 'settings.sidebarHideGroup' : 'settings.sidebarShowGroup')
          options.append(toggle)
          controls.before(options)
          if (row.id.startsWith('group/')) {
            const input = document.createElement('input')
            input.className = 'fm-input sidebar-editor-name'
            input.type = 'text'
            input.dataset.action = 'label'
            input.maxLength = 80
            input.value = row.label ?? ''
            input.setAttribute('aria-label', t('settings.sidebarHeaderName'))
            const pencil = renameControl.content.firstElementChild!.cloneNode(true) as HTMLButtonElement
            title.hidden = pencil.hidden = renaming === row.id
            input.hidden = !title.hidden
            label.append(pencil, input)
          }
        } else if (row.kind === 'divider') {
          const line = document.createElement('hr')
          line.className = 'fm-divider sidebar-editor-divider'
          line.setAttribute('aria-label', name)
          label.append(line)
        } else if (row.id === profileId) {
          label.append(profilePreview())
        } else if (row.id === colorModeId) {
          const picker = links.get(row.id)!.element.cloneNode(true) as HTMLElement
          picker.removeAttribute('id')
          picker.hidden = false
          picker.inert = true
          picker.classList.add('sidebar-editor-theme')
          label.append(picker)
        } else {
          const link = links.get(row.id)
          const icon = link?.iconUrl
            ? sidebarPluginIcon(link.iconUrl)
            : link?.element.querySelector('.fm-nav-icon')?.cloneNode(true)
          if (icon) label.append(icon)
          label.append(name)
        }
        if (row.kind !== 'divider' && row.id !== profileId) {
          const visibility = item.querySelector<HTMLButtonElement>('.sidebar-visibility')!
          visibility.hidden = false
          visibility.dataset.action = row.kind === 'group' ? 'show_header' : 'shown'
          visibility.setAttribute('aria-pressed', String(row.kind === 'group' ? row.show_header : row.shown))
        }
        labelRowActions(item, name)
        if (row.kind === 'link' && parent?.show_header && parent.caret) {
          const pin = controls.querySelector<HTMLButtonElement>('[data-action="pinned"]')!
          pin.hidden = false
          pin.setAttribute('aria-label', t('settings.sidebarPinItem').replace('{name}', () => name))
          pin.setAttribute('aria-describedby', 'sidebar-pin-hint-' + parent.id)
          const member = parent.links.find(item => item.id === row.id)
          pin.setAttribute('aria-pressed', String(Boolean(member && 'pinned' in member && member.pinned)))
        }
        if (row.kind === 'divider' || row.id.startsWith('group/')) {
          const remove = controls.querySelector<HTMLButtonElement>('[data-action="remove"]')!
          remove.hidden = false
          remove.title = t('settings.sidebarRemoveNamed').replace('{name}', () => name)
          remove.setAttribute('aria-label', remove.title)
        }
        if (row.kind === 'group') {
          if (row.show_header && row.caret) {
            const content = document.createElement('div')
            content.className = 'sidebar-editor-content'
            content.setAttribute('role', 'group')
            content.setAttribute('aria-labelledby', 'sidebar-editor-heading-' + row.id)
            checkbox(content, 'hover', t('settings.sidebarGroupHover'), row.hover)
            checkbox(content, 'remember', t('settings.sidebarGroupRemember'), row.remember)
            const hint = document.createElement('p')
            hint.className = 'fm-field-hint'
            hint.id = 'sidebar-pin-hint-' + row.id
            hint.textContent = t('settings.sidebarPinHint')
            content.append(hint)
            item.append(content)
          }
          const members = document.createElement('ul')
          members.className = 'sidebar-settings-list sidebar-editor-members'
          members.setAttribute('aria-labelledby', 'sidebar-editor-heading-' + row.id)
          for (const member of row.links) {
            if ('kind' in member) members.append(makeRow(member, row))
            else if (links.has(member.id)) members.append(makeRow({ ...member, kind: 'link' }, row))
          }
          item.append(members)
          labelGroupPins(item, name)
          if (row.id === pluginsGroupId) {
            const empty = document.createElement('p')
            empty.id = 'sidebar-plugins-empty'
            empty.setAttribute('role', 'status')
            empty.className = 'fm-field-hint'
            item.append(empty)
          }
        }
        return item
      }
      const rows = current.rows.filter(row => row.kind === 'divider'
        || row.kind === 'group' && visibleGroups.includes(row) || row.kind === 'link' && links.has(row.id)).map(row => makeRow(row))
      // Preserve the visible space when hiding title options near the bottom of the list.
      const bounds = lists.getBoundingClientRect()
      lists.style.minHeight = scrollTop && bounds.top < innerHeight
        ? Math.min(bounds.height, innerHeight - bounds.top) + 'px' : ''
      // Removing the focused input can fire focusout before its replacement is mounted.
      replacingRows = true
      list.replaceChildren(...rows)
      replacingRows = false
      // WebKit can reset the page scroll while replacing the tapped row.
      if (window.scrollY !== scrollTop) window.scrollTo({ top: scrollTop, behavior: 'instant' })
      for (const row of list.querySelectorAll<HTMLElement>('li[data-id]')) {
        row.querySelector<HTMLButtonElement>('[data-step="-1"]')!.disabled = !stepTarget(row, false)
        row.querySelector<HTMLButtonElement>('[data-step="1"]')!.disabled = !stepTarget(row, true)
      }
      settingsForm.querySelector<HTMLInputElement>('[value="' + (current.compact === null ? 'auto' : current.compact ? 'compact' : 'comfortable') + '"]')!.checked = true
      setPluginsStatus(pluginStatus)
      if (focusedId && focusAction) {
        const row = list.querySelector<HTMLElement>('li[data-id="' + CSS.escape(focusedId) + '"]')
        const controls = row?.querySelectorAll<HTMLElement>(
          ':scope > .sidebar-settings-row :is([data-action], [data-step]), :scope > .sidebar-editor-content [data-action]',
        )
        const control = Array.from(controls ?? [])
          .find(candidate => (candidate.dataset.action ?? candidate.dataset.step) === focusAction && !candidate.matches(':disabled, [hidden]'))
        if (editingName && control instanceof HTMLInputElement) {
          control.value = editingName.value
          control.setSelectionRange(editingName.selectionStart, editingName.selectionEnd, editingName.selectionDirection ?? undefined)
        }
        ;(control ?? row?.querySelector<HTMLElement>(':scope > .sidebar-settings-row [data-step]:enabled') ?? settingsForm.querySelector<HTMLElement>('#sidebar-navigation-title'))
          ?.focus({ preventScroll: true })
      }
    }

    // History belongs to this visit. Personal presets contain only the layout.
    function snapshot() {
      const current = layout()
      return { layout: current, expansion: expansion.snapshot(current), source, restoringOpening }
    }
    const edits = createEditHistory(snapshot())

    function refreshControls() {
      const busy = !openingAccount || lists.inert
      save.disabled = busy || !dirty()
      layouts.disabled = busy
      undo.disabled = busy || !edits.canUndo()
      redo.disabled = busy || !edits.canRedo()
    }

    function resetHistory() {
      source = savedSource = null
      restoringOpening = false
      edits.reset(snapshot())
      refreshControls()
    }

    function updateDraft(next: SidebarLayout, redraw = true, record = true) {
      const scrollTop = window.scrollY
      const changed = !sameLayout(next, savedLayout()) || expansion.changed(next, baseline)
      draftLayout = changed ? next : null
      if (!changed) {
        restoringOpening = false
        const remote = account && hasNewerLayout(account)
        restoreSavedLayout()
        if (remote) settings?.remoteChange()
      }
      settingsForm.toggleAttribute('data-dirty', changed)
      if (record) edits.push(snapshot())
      refreshControls()
      setStatus(changed ? t('settings.sidebarUnsaved') : '')
      renderNav()
      if (redraw) render(scrollTop)
    }

    function canGroup(row: HTMLElement) {
      return row.dataset.kind !== 'group'
    }

    function stepTarget(row: HTMLElement, down: boolean): Placement | undefined {
      const sibling = (down ? row.nextElementSibling : row.previousElementSibling) as HTMLElement | null
      if (sibling) {
        const position = canGroup(row) && sibling.dataset.kind === 'group'
          ? down ? 'inside' : 'inside-end'
          : down ? 'after' : 'before'
        return { row: sibling, position }
      }
      const group = row.parentElement?.closest<HTMLElement>('li[data-kind="group"]')
      if (group) return { row: group, position: down ? 'after' : 'before' }
    }

    function reorder(from: HTMLElement, { row: target, position }: Placement) {
      const current = layout()
      const id = from.dataset.id!
      const targetId = target.dataset.id!
      const after = position === 'after'
      if (canGroup(from)) {
        const inside = position === 'inside' || position === 'inside-end'
        const group = inside ? targetId : target.dataset.parent ?? null
        const place = inside ? position === 'inside' ? 'start' : undefined : { id: targetId, after }
        updateDraft(moveSidebarItem(current, id, group, place))
      } else {
        const source = current.rows.findIndex(row => row.id === id)
        if (source === -1 || target.dataset.parent) return
        const [row] = current.rows.splice(source, 1)
        const anchor = current.rows.findIndex(row => row.id === targetId)
        if (anchor === -1) return
        current.rows.splice(anchor + Number(after), 0, row)
        updateDraft(current)
      }
      const moved = list.querySelector<HTMLElement>('li[data-id="' + CSS.escape(id) + '"]')
      if (!moved) return
      const siblings = moved.parentElement!
      const group = siblings.closest<HTMLElement>('li[data-kind="group"]')
      moveStatus.textContent = t('settings.sidebarMoved', {
        position: Array.from(siblings.children).indexOf(moved) + 1,
        total: siblings.childElementCount,
      }).replace(/\{(name|group)\}/g, key => key === '{name}' ? moved.dataset.name!
        : group?.dataset.name ?? t('settings.sidebarNavigation'))
    }

    function positionDragLabel(row: HTMLElement, event: PointerEvent) {
      if (event.pointerType !== 'touch') return
      row.style.setProperty('--drag-x', event.clientX + 'px')
      row.style.setProperty('--drag-y', event.clientY + 'px')
    }
    list.addEventListener('pointerdown', event => {
      const handle = (event.target as Element).closest<HTMLElement>('.sidebar-reorder')
      if (!handle || event.button !== 0 || !event.isPrimary) return
      // Touch can leave focus on a previous move button, pulling the page back to it on drop.
      handle.focus({ preventScroll: true })
      const row = handle.closest<HTMLElement>('li[data-id]')!
      drag = { row, id: event.pointerId, y: event.clientY }
      row.dataset.dragging = event.pointerType
      positionDragLabel(row, event)
      handle.setPointerCapture(event.pointerId)
    })
    function dragTarget(event: PointerEvent, source: HTMLElement): Placement | undefined {
      const row = document.elementFromPoint(event.clientX, event.clientY)
        ?.closest('.sidebar-settings-row')?.closest<HTMLElement>('li[data-id]')
      if (!row || row === source || !list.contains(row)) return
      const groupable = canGroup(source)
      if (!groupable && row.dataset.parent) return
      const bounds = row.firstElementChild!.getBoundingClientRect()
      const offset = (event.clientY - bounds.top) / bounds.height
      const position = groupable && row.dataset.kind === 'group' && offset >= .25
        ? 'inside' : offset > .5 ? 'after' : 'before'
      return { row, position }
    }
    let scrollFrame = 0
    function clearDrag() {
      cancelAnimationFrame(scrollFrame)
      drag?.row.removeAttribute('data-dragging')
      drag?.row.style.removeProperty('--drag-x')
      drag?.row.style.removeProperty('--drag-y')
      dropTarget?.row.removeAttribute('data-drop-target')
      drag = dropTarget = undefined
    }
    function trackDrag(event: PointerEvent) {
      if (!drag || event.pointerId !== drag.id) return
      cancelAnimationFrame(scrollFrame)
      positionDragLabel(drag.row, event)
      dropTarget?.row.removeAttribute('data-drop-target')
      const distance = event.clientY - drag.y
      if (Math.abs(distance) <= 6) {
        dropTarget = undefined
        return
      }
      dropTarget = dragTarget(event, drag.row)
      if (dropTarget) dropTarget.row.dataset.dropTarget = dropTarget.position
      // A grip can start inside an edge zone. Scroll only after dragging toward that edge.
      const touch = event.pointerType === 'touch'
      const threshold = touch ? 44 : 6
      const speed = touch ? 5 : 16
      const step = distance < -threshold && event.clientY < Math.max(0, toolbar.getBoundingClientRect().bottom) + 24 ? -speed
        : distance > threshold && event.clientY > innerHeight - (touch ? 32 : 64) ? speed : 0
      if (step) scrollFrame = requestAnimationFrame(() => {
        const before = window.scrollY
        window.scrollBy(0, step)
        if (window.scrollY !== before) trackDrag(event)
      })
    }
    list.addEventListener('pointermove', trackDrag)
    list.addEventListener('pointerup', event => {
      if (!drag || event.pointerId !== drag.id) return
      const { row, y } = drag
      const target = Math.abs(event.clientY - y) > 6 ? dragTarget(event, row) : undefined
      clearDrag()
      if (target) reorder(row, target)
    })
    list.addEventListener('lostpointercapture', clearDrag)
    list.addEventListener('pointercancel', clearDrag)
    settingsForm.addEventListener('keydown', event => {
      if (event.key === 'Escape' && drag) clearDrag()
    })

    function toggleRename(item: HTMLElement, editing: boolean) {
      const input = item.querySelector<HTMLInputElement>('[data-action="label"]')!
      const title = item.querySelector<HTMLElement>('.sidebar-editor-title')!
      const pencil = item.querySelector<HTMLButtonElement>('[data-action="rename"]')!
      renaming = editing ? item.dataset.id : undefined
      title.hidden = pencil.hidden = editing
      input.hidden = !editing
      if (editing) {
        input.focus()
        input.select()
      }
    }

    function finishRename(input: HTMLInputElement, cancel: boolean) {
      const item = input.closest<HTMLElement>('li[data-id]')!
      const current = layout()
      const row = current.rows.find(entry => entry.kind === 'group' && entry.id === item.dataset.id)
      toggleRename(item, false)
      if (row?.kind !== 'group') return
      const value = (!cancel && input.value.trim()) || row.label || ''
      input.value = value
      if (value === row.label) return
      row.label = value
      item.dataset.name = value
      item.querySelector<HTMLElement>('.sidebar-editor-title')!.textContent = value
      labelRowActions(item.firstElementChild!, value)
      labelGroupPins(item, value)
      const remove = item.querySelector<HTMLButtonElement>('[data-action="remove"]')!
      remove.title = t('settings.sidebarRemoveNamed').replace('{name}', () => value)
      remove.setAttribute('aria-label', remove.title)
      updateDraft(current, false)
    }

    list.addEventListener('focusout', event => {
      const input = event.target
      if (!replacingRows && input instanceof HTMLInputElement && input.dataset.action === 'label' && !input.hidden) finishRename(input, false)
    })

    list.addEventListener('keydown', event => {
      const input = event.target
      if (!(input instanceof HTMLInputElement) || input.dataset.action !== 'label' || event.isComposing) return
      if (event.key !== 'Enter' && event.key !== 'Escape') return
      event.preventDefault()
      const id = input.closest<HTMLElement>('li[data-id]')!.dataset.id!
      finishRename(input, event.key === 'Escape')
      render()
      list.querySelector<HTMLElement>('li[data-id="' + CSS.escape(id) + '"] [data-action="rename"]')?.focus()
    })

    function editedRow(current: SidebarLayout, item: HTMLElement) {
      const parent = current.rows.find(row => row.kind === 'group' && row.id === item.dataset.parent)
      const id = item.dataset.id
      return parent?.kind === 'group' ? parent.links.find(link => link.id === id) : current.rows.find(row => row.id === id)
    }

    settingsForm.addEventListener('change', event => {
      const input = event.target as HTMLInputElement
      if (input.dataset.action === 'label') return
      const current = layout()
      if (input.name === 'density') {
        current.compact = input.value === 'auto' ? null : input.value === 'compact'
        updateDraft(current)
        return
      }
      const item = input.closest<HTMLElement>('li[data-id]')
      if (!item) return
      const id = item.dataset.id!
      const field = input.dataset.action
      const row = editedRow(current, item)
      if (!row || !('kind' in row) || row.kind !== 'group') return
      if (field !== 'caret' && field !== 'hover' && field !== 'remember') return
      if (field === 'caret' && input.checked) {
        const saved = savedLayout().rows.find(entry => entry.id === id)
        if (saved?.kind === 'group' && !saved.caret) expansion.enableCaret(id)
      }
      row[field] = input.checked
      updateDraft(current)
    })

    settingsForm.addEventListener('click', event => {
      const button = (event.target as Element).closest<HTMLButtonElement>('button')
      if (!button) return
      const item = button.closest<HTMLElement>('li[data-id]')
      const action = button.dataset.action
      if (item && (action === 'shown' || action === 'show_header' || action === 'pinned')) {
        const current = layout()
        const row = editedRow(current, item)
        if (row && action in row) {
          if (action === 'shown' && 'shown' in row) row.shown = !row.shown
          if (action === 'show_header' && 'show_header' in row) row.show_header = !row.show_header
          if (action === 'pinned' && 'pinned' in row) row.pinned = !row.pinned
          updateDraft(current)
        }
        return
      }
      if (button.dataset.step && item) {
        const target = stepTarget(item, button.dataset.step === '1')
        if (!target) return
        reorder(item, target)
      } else if (action === 'rename' && item) {
        toggleRename(item, true)
      } else if (button.dataset.action === 'remove' && item) {
        const current = layout()
        const id = item.dataset.id!
        if (item.dataset.kind === 'group') {
          updateDraft(removeSidebarGroup(current, id))
        } else {
          const parent = current.rows.find(row => row.id === item.dataset.parent)
          if (parent?.kind === 'group') parent.links = parent.links.filter(member => member.id !== id)
          else current.rows = current.rows.filter(row => row.id !== id)
          updateDraft(current)
        }
      } else if (button.dataset.action === 'add-header' || button.dataset.action === 'add-divider') {
        const current = layout()
        const header = button.dataset.action === 'add-header'
        const token = Array.from(crypto.getRandomValues(new Uint32Array(4)), number => number.toString(16).padStart(8, '0')).join('')
        const id = (header ? 'group/' : 'divider/') + token
        const baseLabel = t('settings.sidebarNewGroup')
        const labels = new Set(current.rows.filter(row => row.kind === 'group').map(groupLabel))
        let label = baseLabel
        for (let suffix = 2; labels.has(label); suffix++) label = baseLabel + ' ' + suffix
        current.rows.unshift(header ? sidebarGroup(id, label) : { kind: 'divider', id })
        if (!forSave(current)) {
          setStatus(t('settings.sidebarLayoutLimit'), true)
          return
        }
        updateDraft(current)
        const row = list.querySelector<HTMLElement>('li[data-id="' + CSS.escape(id) + '"]')
        if (header && row) toggleRename(row, true)
        else row?.querySelector<HTMLElement>('[data-action="remove"]')?.focus()
      }
    })

    function restoreSnapshot(entry: ReturnType<typeof snapshot>) {
      source = entry.source
      restoringOpening = entry.restoringOpening
      const next = resolveSidebarLayout(entry.layout, null, catalog())
      expansion.restore(next, entry.expansion)
      updateDraft(next, true, false)
    }

    undo.onclick = () => restoreSnapshot(edits.undo())
    redo.onclick = () => restoreSnapshot(edits.redo())
    const shortcuts = new AbortController()
    document.addEventListener('keydown', event => {
      if (event.defaultPrevented || event.isComposing || event.altKey || !(event.ctrlKey || event.metaKey)
        || event.key.toLowerCase() !== 'z' || document.querySelector('dialog[open]')
        || event.target instanceof Element && event.target.closest('input:not([type="checkbox"], [type="radio"]), textarea, [contenteditable]')) return
      const action = event.shiftKey ? redo : undo
      if (!action.disabled && settingsForm.getClientRects().length) {
        event.preventDefault()
        presets.close(true)
        action.click()
      }
    }, { signal: shortcuts.signal })

    const presets = setupSidebarPresets(settingsForm, {
      accountId: () => accountId,
      current: () => source,
      matches: preset => sameLayout(layout(), resolveSidebarLayout(preset, null, catalog())),
      layout: forSave,
      select(next) {
        source = next
        edits.amend({ source })
        setStatus(dirty() ? t('settings.sidebarUnsaved') : t(next ? 'settings.sidebarPresetSaved' : 'settings.sidebarPresetRemoved'))
      },
      write(operation) {
        if (sidebarSave || isLeaving()) return
        lists.inert = true
        refreshControls()
        sidebarSave = operation().then(ok => { if (!ok) failedWrites++ }).finally(() => {
          sidebarSave = undefined
          lists.inert = !openingAccount
          refreshControls()
          if (document.activeElement === document.body) layouts.focus({ preventScroll: true })
          renderNav()
        })
      },
      load(preset) {
        expansion.clear(preset === 'default')
        restoringOpening = preset === 'opening'
        source = typeof preset === 'object' ? preset.id
          : preset === 'saved' ? savedSource : null
        if (preset === 'saved') {
          baseline = { ...baseline, group_expanded: account?.group_expanded }
          updateDraft(savedLayout())
        } else if (preset === 'opening') {
          const first = resolveSidebarLayout(openingAccount?.layout ?? null, openingAccount?.sidebar ?? null, catalog())
          expansion.restoreOpening(first, openingAccount)
          updateDraft(first)
        } else {
          updateDraft(resolveSidebarLayout(preset === 'default' ? null : preset.layout, null, catalog()))
        }
      },
    })

    settingsForm.addEventListener('submit', event => {
      event.preventDefault()
      if (sidebarSave || isLeaving() || !dirty()) return
      sidebarSave = saveDraft().then(saved => {
        if (!saved) failedWrites++
      }).finally(() => { sidebarSave = undefined; renderNav() })
      renderNav()
    })

    async function saveDraft() {
      const desired = forSave()
      if (!desired) {
        setStatus(t('settings.sidebarLayoutLimit'), true)
        return false
      }
      presets.close()
      lists.inert = true
      refreshControls()
      setStatus(t('common.saving'))
      const persist = (saved: SidebarBaseline) => patchAccount({
        layout: desired, expected_layout: saved.layout ?? null,
        ...expansion.patch(desired, saved),
        ...(!saved.layout && { expected_sidebar: saved.sidebar }),
      })
      try {
        // Finish queued toggles before reading their acknowledged values.
        await writes
        let result: AccountSidebarPreferences | undefined
        if (!restoringOpening || !externalChange) {
          try {
            result = await persist(baseline)
          } catch (error) {
            if (!(error instanceof ApiError && error.status === 409)) throw error
          }
        }
        if (!result) {
          externalChange = true
          const latest = await readAccount()
          applyAccount(latest)
          const confirmed = await (window as typeof window & AppDialogs).__fmConfirm(t('settings.sidebarConflictMessage'), {
            title: t('settings.sidebarConflictTitle'), okLabel: t('settings.sidebarOverwrite'),
          })
          if (!confirmed) {
            setStatus(t('settings.sidebarUnsaved'))
            return false
          }
          result = await persist(latest)
        }
        expansion.commit(result)
        account = result
        restoreSavedLayout()
        settingsForm.removeAttribute('data-dirty')
        applyAccount(result)
        restoringOpening = false
        savedSource = source
        edits.amend(snapshot())
        render()
        setStatus(t('common.saved'))
        return true
      } catch (error) {
        if (error instanceof ApiError && error.status === 409) setStatus(t('settings.sidebarChangedAgain'), true)
        else if (!isAbortError(error)) setStatus(t('settings.sidebarDraftSaveError'), true)
        return false
      } finally {
        lists.inert = !openingAccount
        refreshControls()
      }
    }
    render()
    return {
      render,
      updateDraft,
      syncExpansion() {
        if (!dirty()) edits.amend({ expansion: expansion.snapshot(layout()) })
      },
      receiveExpansion(latest: AccountSidebarPreferences) {
        const incoming = expansion.incoming(savedLayout(), baseline, latest)
        if (!incoming.length) return
        externalChange = true
        // A synced toggle isn't an editor action. Undo and Redo must leave it alone.
        const saved = { ...baseline.group_expanded }
        for (const row of incoming) {
          const value = latest.group_expanded?.[row.id]
          if (value === undefined) delete saved[row.id]
          else saved[row.id] = value
        }
        baseline = { ...baseline, group_expanded: saved, expanded: latest.expanded }
        edits.amendAll(entry => {
          if (entry.expansion.reset || entry.restoringOpening) return
          for (const row of incoming) {
            if (row.id in entry.expansion.values) entry.expansion.values[row.id] = expansion.expanded(row)
          }
        })
      },
      editingName: () => Boolean(renaming),
      remoteChange() {
        if (openingAccount) {
          externalChange = true
          resetHistory()
        }
      },
      dispose() {
        clearDrag()
        presets.dispose()
        shortcuts.abort()
        toolbarObserver.disconnect()
        toolbarSize.disconnect()
        window.removeEventListener('resize', fitToolbar)
        profileObserver.disconnect()
      },
      setStatus,
      enable() {
        lists.inert = false
        if (!openingAccount) {
          openingAccount = account
          resetHistory()
        }
      },
      disable() {
        openingAccount = null
        renaming = undefined
        externalChange = false
        lists.inert = true
        presets.disable()
        resetHistory()
      },
    }
  }

  function setPluginsStatus(key: string) {
    pluginStatus = key
    const status = document.getElementById('sidebar-plugins-empty')
    if (!status) return
    status.hidden = Boolean(plugins.length)
    status.dataset.i18n = key
    status.textContent = t(key)
  }

  async function loadAccount(userId: number, initialTheme?: string | null) {
    if (accountId !== userId) {
      account = null
      expansion.local.clear()
      expansion.pending.clear()
      restoreSavedLayout()
      form?.removeAttribute('data-dirty')
      settings?.disable()
      renderNav()
      settings?.render()
    }
    accountId = userId
    loadingAccount = true
    if (initialTheme === 'brand' || initialTheme === 'light' || initialTheme === 'dark') applyTheme(initialTheme)
    settings?.setStatus(t('common.loading'))
    try {
      let result = await readAccount()
      const legacySidebar = readLegacySidebarPreferences(localStorage)
      const legacyTheme = localStorage.getItem('theme')
      const theme = legacyTheme === 'light' || legacyTheme === 'dark' || legacyTheme === 'brand' ? legacyTheme : undefined
      if ((!result.sidebar && legacySidebar) || (!result.theme && theme)) {
        if (legacySidebar && !localStorage.getItem(sidebarStorageKey)) {
          legacySidebar.navigation = items.map(item => ({
            id: item.id === adminGroupId ? adminLinkId : item.id, shown: item.id !== '/filaments/colors',
          }))
        }
        result = await patchAccount({
          import_legacy: true, sidebar: legacySidebar, theme,
          expanded: localStorage.getItem(expandedStorageKey) === 'true',
        })
      }
      applyAccount(result)
      for (const key of [sidebarStorageKey, legacyColorKey, expandedStorageKey, 'theme']) localStorage.removeItem(key)
      settings?.setStatus('')
    } catch {
      settings?.setStatus(t('settings.sidebarLoadError'), true)
    } finally {
      loadingAccount = false
      if (account) {
        settings?.enable()
        themeButtons().forEach(button => { button.disabled = false })
      }
      if (refreshAfterLoad) {
        refreshAfterLoad = false
        void refreshAccount()
      }
    }
  }

  return {
    navigate,
    isLeaving,
    guardPanelNavigation,
    loadAccount,
    setAdmin(allowed: boolean) {
      if (adminAllowed === allowed) return
      adminAllowed = allowed
      renderNav()
      settings?.render()
    },
    setPlugins(entries: PluginLink[]) {
      const existing = new Map(plugins.map(plugin => [plugin.id, plugin]))
      const nextKeys = new Set(entries.map(plugin => plugin.plugin_key))
      const removed = plugins.filter(plugin => !nextKeys.has(plugin.id))
      plugins = entries.map(plugin => {
        const href = navHrefFor(plugin.page_url)
        const previous = existing.get(plugin.plugin_key)
        const link = previous?.element as HTMLAnchorElement | undefined ?? document.createElement('a')
        if (link.getAttribute('href') !== href) link.href = href
        if (!previous || previous.name !== plugin.name || previous.iconUrl !== plugin.icon_url) {
          link.classList.add('fm-nav-item')
          const icon = sidebarPluginIcon(plugin.icon_url)
          const name = document.createElement('span')
          name.textContent = plugin.name
          link.replaceChildren(icon, name)
        }
        return { id: plugin.plugin_key, name: plugin.name, element: link, iconUrl: plugin.icon_url }
      })
      setPluginsStatus('settings.sidebarNoPlugins')
      renderNav(removed)
      settings?.render()
    },
    setPluginsUnavailable() {
      setPluginsStatus('settings.sidebarPluginsUnavailable')
    },
  }
}
