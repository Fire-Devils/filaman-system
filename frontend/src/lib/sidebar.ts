import { navigate as navigatePanel, type TransitionBeforePreparationEvent } from 'astro:transitions/client'
import { t } from './i18n'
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
  const settingsLink = document.querySelector<HTMLAnchorElement>('#sidebar-plugin-settings-link')!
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

  const themeButtons = () => document.querySelectorAll<HTMLButtonElement>('.fm-sidebar .fm-theme-toggle button[data-theme], .settings-appearance .fm-theme-toggle button[data-theme], .sidebar-editor-theme button[data-theme]')
  let accountId: number | undefined
  let account: AccountSidebarPreferences | null = null
  let savedSidebar: SidebarPreferences | null = null
  let savedLayout: SidebarLayout | null = null
  let draftLayout: SidebarLayout | null = null
  let resetExpansion = false
  const localExpansion = new Map<string, boolean>()
  const draftExpansion = new Map<string, boolean>()
  const pendingExpansion = new Map<string, { value: boolean }>()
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
    if (settings) settings.setStatus(message)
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

  const layout = () => resolveSidebarLayout(draftLayout ?? savedLayout, savedSidebar, catalog())
  const groups = createSidebarGroups(nav, { label: groupLabel, toggle: toggleGroup, update: highlightActiveNav, divider: sidebarDividerElement, settingsLink })

  function rememberedExpansion(row: SidebarLayoutGroup, preferences: AccountSidebarPreferences | null) {
    return preferences?.group_expanded?.[row.id]
      ?? (row.id === pluginsGroupId ? (!preferences?.layout && preferences?.expanded === true) : true)
  }

  function expanded(row: SidebarLayoutGroup, includeDraft = true) {
    const draft = includeDraft ? draftExpansion.get(row.id) : undefined
    if (draft !== undefined) return draft
    const pending = pendingExpansion.get(row.id)
    if (pending) return pending.value
    if (!resetExpansion && localExpansion.has(row.id)) return localExpansion.get(row.id)!
    if (!resetExpansion && row.remember) return rememberedExpansion(row, account)
    return row.id !== pluginsGroupId
  }

  function toggleGroup(row: SidebarLayoutGroup) {
    if (isLeaving() || sidebarSave) return
    const value = !expanded(row)
    if (dirty() && settings) {
      if (value === expanded(row, false)) draftExpansion.delete(row.id)
      else draftExpansion.set(row.id, value)
      settings.updateDraft(layout(), false)
      return
    }
    const saved = account?.layout?.rows.find(item => item.kind === 'group' && item.id === row.id)
    const remembered = !resetExpansion && row.remember && saved?.kind === 'group' && saved.caret && saved.remember
    const legacy = !resetExpansion && !account?.layout && account?.sidebar?.remember && row.id === pluginsGroupId && row.remember
    if (!remembered && !legacy) {
      localExpansion.set(row.id, value)
      renderNav()
      return
    }
    const user = accountId
    const pending = { value }
    pendingExpansion.set(row.id, pending)
    draftExpansion.delete(row.id)
    localExpansion.delete(row.id)
    renderNav()
    void patchAccount(legacy ? { expanded: value } : { group_expanded: { [row.id]: value } })
      .catch(error => {
        if (user === accountId) {
          reportSaveError(error)
          void refreshAccount()
        }
      }).finally(() => {
        if (user === accountId && pendingExpansion.get(row.id) === pending) {
          pendingExpansion.delete(row.id)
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
    if (typeof (draftLayout ?? savedLayout ?? savedSidebar)?.compact !== 'boolean') updateDensity(null)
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
    const ordered: HTMLElement[] = []
    for (const row of current.rows) {
      if (row.kind === 'group') {
        ordered.push(groups.render(row, links, expanded(row), Boolean(sidebarSave)))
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
    savedSidebar = account?.sidebar ?? null
    savedLayout = account?.layout ?? null
    draftLayout = null
    draftExpansion.clear()
    resetExpansion = false
  }

  function applyAccount(result: AccountSidebarPreferences) {
    const changed = JSON.stringify([savedSidebar, savedLayout]) !== JSON.stringify([result.sidebar, result.layout ?? null])
    account = result
    if (!changingTheme) applyTheme(result.theme ?? 'brand')
    if (!dirty() && changed) {
      restoreSavedLayout()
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
    const reset = settingsForm.querySelector<HTMLButtonElement>('#sidebar-reset')!
    const revert = settingsForm.querySelector<HTMLButtonElement>('#sidebar-revert')!
    const save = settingsForm.querySelector<HTMLButtonElement>('[type="submit"]')!
    const status = settingsForm.querySelector<HTMLElement>('#sidebar-settings-status')!
    const template = document.querySelector<HTMLTemplateElement>('#sidebar-settings-row')!
    const gear = document.querySelector<HTMLTemplateElement>('#sidebar-editor-settings-icon')!
    const renameControl = document.querySelector<HTMLTemplateElement>('#sidebar-editor-rename-control')!
    const identity = profile.querySelector<HTMLElement>('.hide-collapsed')!
    const profileObserver = new MutationObserver(() => {
      list.querySelector('.sidebar-editor-identity')?.replaceWith(copyProfileIdentity())
    })
    profileObserver.observe(identity, { subtree: true, childList: true, characterData: true, attributes: true })
    const opened = new Set<string>()
    let openingAccount: AccountSidebarPreferences | null = null
    let lastEditedAccount: AccountSidebarPreferences | null = null
    let undoingSave = false
    let renaming: string | undefined
    let replacingRows = false
    let drag: { row: HTMLElement; id: number; y: number } | undefined
    type Placement = { row: HTMLElement; position: 'before' | 'after' | 'inside' | 'inside-end' }
    let dropTarget: Placement | undefined

    const openingLayout = () => resolveSidebarLayout(openingAccount?.layout ?? null, openingAccount?.sidebar ?? null, catalog())
    const sameLayout = (a: SidebarLayout, b: SidebarLayout) =>
      a.compact === b.compact && JSON.stringify(a.rows) === JSON.stringify(b.rows)

    function labelRowActions(row: Element, name: string) {
      const label = (key: string) => t(key).replace('{name}', () => name)
      row.querySelector('.sidebar-reorder')!.setAttribute('aria-label', label('settings.sidebarReorder'))
      const visibility = row.querySelector<HTMLButtonElement>('[data-action="shown"]')!
      visibility.title = label('settings.sidebarShowItem')
      visibility.setAttribute('aria-label', visibility.title)
      const pencil = row.querySelector<HTMLButtonElement>('[data-action="rename"]')
      if (pencil) {
        pencil.title = label('settings.sidebarRenameHeader')
        pencil.setAttribute('aria-label', pencil.title)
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
      preview.setAttribute('aria-label', t('settings.profile'))
      const actions = profile.querySelector<HTMLElement>('.sidebar-profile-actions')!.cloneNode(true) as HTMLElement
      actions.setAttribute('aria-hidden', 'true')
      for (const action of actions.querySelectorAll<HTMLElement>('a, button')) {
        const icon = document.createElement('span')
        icon.className = action.className
        icon.style.cssText = action.style.cssText
        icon.append(...action.childNodes)
        action.replaceWith(icon)
      }
      preview.append(copyProfileIdentity(), actions)
      return preview
    }

    function render() {
      const current = layout()
      const links = currentLinks()
      const visibleGroups = current.rows.filter(row =>
        row.kind === 'group' && (row.id !== adminGroupId || adminAllowed || row.links.some(item => 'kind' in item || links.has(item.id))))
      const focused = document.activeElement as HTMLElement | null
      const focusedId = focused?.closest<HTMLElement>('li[data-id]')?.dataset.id
      const focusAction = focused?.dataset.action ?? focused?.dataset.step ?? focused?.dataset.theme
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
        const label = item.querySelector('.sidebar-item-label')!
        for (const arrow of item.querySelectorAll<HTMLButtonElement>('[data-step]')) {
          const label = t(arrow.dataset.i18nAriaLabel!)
          arrow.setAttribute('aria-label', label)
          arrow.title = label
        }
        const controls = item.querySelector<HTMLElement>('.sidebar-item-controls')!
        if (row.kind === 'group') {
          const expand = document.createElement('button')
          expand.type = 'button'
          expand.dataset.action = 'editor-expand'
          expand.className = 'sidebar-plugin-label sidebar-editor-disclosure'
          const title = document.createElement('span')
          title.textContent = name
          expand.append(title, gear.content.cloneNode(true))
          label.append(expand)
          expand.setAttribute('aria-expanded', String(opened.has(row.id)))
          expand.id = 'sidebar-editor-heading-' + row.id
          expand.setAttribute('aria-controls', 'sidebar-editor-' + row.id)
          if (row.id.startsWith('group/')) {
            const input = document.createElement('input')
            input.className = 'fm-input sidebar-editor-name'
            input.type = 'text'
            input.dataset.action = 'label'
            input.maxLength = 80
            input.value = row.label ?? ''
            input.setAttribute('aria-label', t('settings.sidebarHeaderName'))
            const pencil = renameControl.content.firstElementChild!.cloneNode(true) as HTMLButtonElement
            expand.hidden = pencil.hidden = renaming === row.id
            input.hidden = !expand.hidden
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
          picker.classList.add('sidebar-editor-theme')
          label.append(picker)
        } else {
          const icon = links.get(row.id)?.element.querySelector('.fm-nav-icon')
          if (icon) label.append(icon.cloneNode(true))
          label.append(name)
        }
        if (row.kind !== 'divider' && row.id !== profileId) {
          const visibility = item.querySelector<HTMLButtonElement>('[data-action="shown"]')!
          visibility.hidden = false
          visibility.setAttribute('aria-pressed', String(row.shown))
        }
        labelRowActions(item, name)
        if (row.kind === 'link' && parent?.show_header && parent.caret) {
          const pin = controls.querySelector<HTMLButtonElement>('[data-action="pinned"]')!
          pin.hidden = false
          pin.title = t('settings.sidebarPinItem').replace('{name}', () => name)
          pin.setAttribute('aria-label', pin.title)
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
          const content = document.createElement('div')
          content.id = 'sidebar-editor-' + row.id
          content.className = 'sidebar-editor-content'
          content.hidden = !opened.has(row.id)
          const header = document.createElement('select')
          header.className = 'fm-input'
          header.dataset.action = 'header'
          header.add(new Option(t('settings.sidebarHeaderHidden'), 'hidden'))
          header.add(new Option(t('settings.sidebarHeaderTitle'), 'title'))
          header.add(new Option(t('settings.sidebarCollapsible'), 'collapsible'))
          header.value = !row.show_header ? 'hidden' : row.caret ? 'collapsible' : 'title'
          header.setAttribute('aria-label', t('settings.sidebarHeaderMode'))
          content.append(header)
          if (row.show_header && row.caret) {
            checkbox(content, 'hover', t('settings.sidebarGroupHover'), row.hover)
            checkbox(content, 'remember', t('settings.sidebarGroupRemember'), row.remember)
          }
          item.append(content)
          const members = document.createElement('ul')
          members.className = 'sidebar-settings-list sidebar-editor-members'
          members.setAttribute('aria-labelledby', 'sidebar-editor-heading-' + row.id)
          for (const member of row.links) {
            if ('kind' in member) members.append(makeRow(member, row))
            else if (links.has(member.id)) members.append(makeRow({ ...member, kind: 'link' }, row))
          }
          item.append(members)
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
      // Removing the focused input can fire focusout before its replacement is mounted.
      replacingRows = true
      list.replaceChildren(...rows)
      replacingRows = false
      for (const row of list.querySelectorAll<HTMLElement>('li[data-id]')) {
        row.querySelector<HTMLButtonElement>('[data-step="-1"]')!.disabled = !stepTarget(row, false)
        row.querySelector<HTMLButtonElement>('[data-step="1"]')!.disabled = !stepTarget(row, true)
      }
      settingsForm.querySelector<HTMLInputElement>('[value="' + (current.compact === null ? 'auto' : current.compact ? 'compact' : 'comfortable') + '"]')!.checked = true
      setPluginsStatus(pluginStatus)
      if (focusedId && focusAction) {
        const row = list.querySelector<HTMLElement>('li[data-id="' + CSS.escape(focusedId) + '"]')
        const controls = row?.querySelectorAll<HTMLElement>(
          ':scope > .sidebar-settings-row :is([data-action], [data-step], .sidebar-editor-theme button[data-theme]), :scope > .sidebar-editor-content [data-action]',
        )
        const control = Array.from(controls ?? [])
          .find(candidate => (candidate.dataset.action ?? candidate.dataset.step ?? candidate.dataset.theme) === focusAction && !candidate.matches(':disabled, [hidden]'))
        if (editingName && control instanceof HTMLInputElement) {
          control.value = editingName.value
          control.setSelectionRange(editingName.selectionStart, editingName.selectionEnd, editingName.selectionDirection ?? undefined)
        }
        ;(control ?? row?.querySelector<HTMLElement>(':scope > .sidebar-settings-row [data-step]:enabled') ?? settingsForm.querySelector<HTMLElement>('#sidebar-navigation-title'))
          ?.focus({ preventScroll: true })
      }
    }

    function updateDraft(next: SidebarLayout, redraw = true) {
      const previous = resolveSidebarLayout(savedLayout, savedSidebar, catalog())
      const expansionChanged = next.rows.some(row => row.kind === 'group' && row.caret && row.remember
        && draftExpansion.has(row.id) && draftExpansion.get(row.id) !== expanded(row, false))
      const changed = !sameLayout(next, previous)
        || expansionChanged || resetExpansion && (savedLayout !== null || savedSidebar !== null)
      draftLayout = changed ? next : null
      if (!changed) {
        undoingSave = false
        restoreSavedLayout()
      }
      settingsForm.toggleAttribute('data-dirty', changed)
      save.disabled = !changed
      revert.disabled = !changed && !lastEditedAccount
      status.textContent = changed ? t('settings.sidebarUnsaved') : ''
      renderNav()
      if (redraw) render()
    }

    function canGroup(row: HTMLElement) {
      return row.dataset.kind === 'divider'
        || row.dataset.kind === 'link' && row.dataset.id !== profileId && row.dataset.id !== colorModeId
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
        return
      }
      const source = current.rows.findIndex(row => row.id === id)
      if (source === -1 || target.dataset.parent) return
      const [row] = current.rows.splice(source, 1)
      const anchor = current.rows.findIndex(row => row.id === targetId)
      if (anchor === -1) return
      current.rows.splice(anchor + Number(after), 0, row)
      updateDraft(current)
    }

    list.addEventListener('pointerdown', event => {
      const handle = (event.target as Element).closest<HTMLElement>('.sidebar-reorder')
      if (!handle || event.button !== 0) return
      const row = handle.closest<HTMLElement>('li[data-id]')!
      drag = { row, id: event.pointerId, y: event.clientY }
      row.setAttribute('data-dragging', '')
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
    function clearDrag() {
      drag?.row.removeAttribute('data-dragging')
      dropTarget?.row.removeAttribute('data-drop-target')
      drag = dropTarget = undefined
    }
    list.addEventListener('pointermove', event => {
      if (!drag || event.pointerId !== drag.id) return
      dropTarget?.row.removeAttribute('data-drop-target')
      dropTarget = Math.abs(event.clientY - drag.y) > 6 ? dragTarget(event, drag.row) : undefined
      if (dropTarget) dropTarget.row.dataset.dropTarget = dropTarget.position
      if (Math.abs(event.clientY - drag.y) <= 6) return
      if (event.clientY < toolbar.getBoundingClientRect().bottom + 24) window.scrollBy(0, -16)
      else if (event.clientY > innerHeight - 64) window.scrollBy(0, 16)
    })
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
      const expand = item.querySelector<HTMLButtonElement>('[data-action="editor-expand"]')!
      const pencil = item.querySelector<HTMLButtonElement>('[data-action="rename"]')!
      renaming = editing ? item.dataset.id : undefined
      expand.hidden = pencil.hidden = editing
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
      item.querySelector<HTMLElement>('[data-action="editor-expand"] > span')!.textContent = value
      labelRowActions(item.firstElementChild!, value)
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
      if (field === 'header') {
        row.show_header = input.value !== 'hidden'
        if (row.show_header) {
          if (input.value === 'collapsible' && !draftExpansion.has(id)) {
            const saved = resolveSidebarLayout(savedLayout, savedSidebar, catalog()).rows.find(entry => entry.id === id)
            if (saved?.kind === 'group' && !saved.caret) draftExpansion.set(id, true)
          }
          row.caret = input.value === 'collapsible'
        }
      } else if (field === 'hover' || field === 'remember') {
        row[field] = input.checked
      }
      updateDraft(current)
    })

    settingsForm.addEventListener('click', event => {
      const button = (event.target as Element).closest<HTMLButtonElement>('button')
      if (!button) return
      const item = button.closest<HTMLElement>('li[data-id]')
      const action = button.dataset.action
      if (item && (action === 'shown' || action === 'pinned')) {
        const current = layout()
        const row = editedRow(current, item)
        if (row && action in row) {
          if (action === 'shown' && 'shown' in row) row.shown = !row.shown
          if (action === 'pinned' && 'pinned' in row) row.pinned = !row.pinned
          updateDraft(current)
        }
        return
      }
      if (button.dataset.step && item) {
        const target = stepTarget(item, button.dataset.step === '1')
        if (!target) return
        reorder(item, target)
        if (event.detail === 0 && document.activeElement instanceof HTMLElement && list.contains(document.activeElement)) {
          const bounds = document.activeElement.getBoundingClientRect()
          const toolbarBottom = Math.max(0, toolbar.getBoundingClientRect().bottom)
          if (bounds.top < toolbarBottom || bounds.bottom > innerHeight) {
            window.scrollBy({ top: bounds.top - (toolbarBottom + innerHeight - bounds.height) / 2, behavior: 'instant' })
          }
        }
      } else if (action === 'rename' && item) {
        toggleRename(item, true)
      } else if (button.dataset.action === 'editor-expand' && item) {
        const id = item.dataset.id!
        if (opened.has(id)) opened.delete(id)
        else opened.add(id)
        button.setAttribute('aria-expanded', String(opened.has(id)))
        item.querySelector<HTMLElement>('.sidebar-editor-content')!.hidden = !opened.has(id)
      } else if (button.dataset.action === 'remove' && item) {
        const current = layout()
        const id = item.dataset.id!
        if (item.dataset.kind === 'group') {
          opened.delete(id)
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
        if (!layoutForSave(current, savedLayout, savedSidebar, catalog())) {
          status.textContent = t('settings.sidebarLayoutLimit')
          return
        }
        if (header) opened.add(id)
        updateDraft(current)
        const row = list.querySelector<HTMLElement>('li[data-id="' + CSS.escape(id) + '"]')
        if (header && row) toggleRename(row, true)
        else row?.querySelector<HTMLElement>('[data-action="remove"]')?.focus()
      }
    })

    reset.addEventListener('click', () => {
      resetExpansion = true
      draftExpansion.clear()
      updateDraft(resolveSidebarLayout(null, null, catalog()))
    })
    revert.addEventListener('click', () => {
      restoreSavedLayout()
      undoingSave = Boolean(lastEditedAccount)
      if (lastEditedAccount) {
        const original = openingLayout()
        for (const row of original.rows) {
          if (row.kind !== 'group' || !row.caret || !row.remember) continue
          const value = rememberedExpansion(row, openingAccount)
          if (value !== rememberedExpansion(row, lastEditedAccount) && value !== expanded(row, false)) {
            draftExpansion.set(row.id, value)
          }
        }
        updateDraft(original)
        revert.disabled = true
        return
      }
      settingsForm.removeAttribute('data-dirty')
      save.disabled = revert.disabled = true
      status.textContent = ''
      render()
      renderNav()
      void refreshAccount()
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
      const desired = layoutForSave(layout(), savedLayout, savedSidebar, catalog())
      if (!desired) {
        status.textContent = t('settings.sidebarLayoutLimit')
        return false
      }
      save.disabled = revert.disabled = reset.disabled = true
      status.textContent = t('common.saving')
      lists.inert = true
      const undoBaseline = undoingSave ? lastEditedAccount : null
      const persist = (baseline: SidebarLayout | null, legacy: SidebarPreferences | null, disclosureBaseline?: AccountSidebarPreferences) => {
        const group_expanded: Record<string, boolean | null> = {}
        if (resetExpansion) {
          for (const row of desired.rows) if (row.kind === 'group') group_expanded[row.id] = null
        } else {
          for (const row of desired.rows) {
            if (row.kind !== 'group' || !row.caret || !row.remember) continue
            if (baseline === null && legacy?.remember && row.id === pluginsGroupId && !draftExpansion.has(row.id)) continue
            const previous = baseline?.rows.find(item => item.kind === 'group' && item.id === row.id)
            if (draftExpansion.has(row.id) || previous?.kind !== 'group' || !previous.caret || !previous.remember) {
              group_expanded[row.id] = expanded(row)
            }
          }
        }
        const expected_group_expanded = disclosureBaseline && Object.fromEntries(
          Object.keys(group_expanded).map(id => [id, disclosureBaseline.group_expanded?.[id] ?? null]),
        )
        return patchAccount({ layout: desired, expected_layout: baseline, group_expanded,
          ...(expected_group_expanded && { expected_group_expanded }),
          ...(baseline === null && { expected_sidebar: legacy }) })
      }
      try {
        let result: AccountSidebarPreferences
        try {
          result = undoBaseline
            ? await persist(undoBaseline.layout ?? null, undoBaseline.sidebar, undoBaseline)
            : await persist(savedLayout, savedSidebar)
        } catch (error) {
          if (!(error instanceof ApiError && error.status === 409)) throw error
          const latest = await readAccount()
          applyAccount(latest)
          const confirmed = await (window as typeof window & AppDialogs).__fmConfirm(t('settings.sidebarConflictMessage'), {
            title: t('settings.sidebarConflictTitle'), okLabel: t('settings.sidebarOverwrite'),
          })
          if (!confirmed) {
            status.textContent = t('settings.sidebarUnsaved')
            return false
          }
          result = await persist(latest.layout ?? null, latest.sidebar, undoBaseline ? latest : undefined)
        }
        if (resetExpansion) localExpansion.clear()
        for (const [id, value] of draftExpansion) localExpansion.set(id, value)
        for (const id of Object.keys(result.group_expanded ?? {})) localExpansion.delete(id)
        account = result
        restoreSavedLayout()
        settingsForm.removeAttribute('data-dirty')
        applyAccount(result)
        const original = openingLayout()
        const savedEdits = !sameLayout(original, layout()) || original.rows.some(row => row.kind === 'group' && row.caret && row.remember
          && rememberedExpansion(row, openingAccount) !== rememberedExpansion(row, result))
        lastEditedAccount = savedEdits ? result : null
        undoingSave = false
        render()
        status.textContent = t('common.saved')
        return true
      } catch (error) {
        if (error instanceof ApiError && error.status === 409) status.textContent = t('settings.sidebarChangedAgain')
        else reportSaveError(error)
        return false
      } finally {
        lists.inert = false
        reset.disabled = false
        save.disabled = !dirty()
        revert.disabled = !dirty() && !lastEditedAccount
      }
    }
    render()
    return {
      render,
      updateDraft,
      dispose() { toolbarObserver.disconnect(); profileObserver.disconnect() },
      setStatus(message: string) { status.textContent = message },
      enable() {
        openingAccount ??= account
        lists.inert = false
        reset.disabled = false
      },
      disable() {
        openingAccount = null
        renaming = undefined
        lastEditedAccount = null
        undoingSave = false
        lists.inert = true
        save.disabled = revert.disabled = reset.disabled = true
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
      localExpansion.clear()
      pendingExpansion.clear()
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
      settings?.setStatus(t('settings.sidebarLoadError'))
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
