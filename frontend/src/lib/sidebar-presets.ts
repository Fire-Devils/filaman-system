import { api, ApiError } from './api'
import { bindFormDialog, type AppDialogs } from './form-dialog'
import { t } from './i18n'
import type { SidebarLayout } from './sidebar-preferences'

interface Preset { name: string; version: string; layout: SidebarLayout }

export function setupSidebarPresets(form: HTMLFormElement, actions: {
  accountId: () => number | undefined
  current: () => string | null
  layout: () => SidebarLayout | null
  matches: (layout: SidebarLayout | null) => boolean
  load: (preset: { id: string; layout: SidebarLayout } | 'default' | 'saved' | 'opening') => void
  select: (id: string | null) => void
  write: (operation: () => Promise<boolean>) => void
}) {
  const trigger = form.querySelector<HTMLButtonElement>('#sidebar-layouts')!
  const menu = form.querySelector<HTMLElement>('#sidebar-layout-menu')!
  const personal = menu.querySelector<HTMLElement>('#sidebar-personal')!
  const status = menu.querySelector<HTMLElement>('#sidebar-preset-status')!
  const update = menu.querySelector<HTMLButtonElement>('#sidebar-preset-update')!
  const standard = menu.querySelector<HTMLButtonElement>('#sidebar-default')!
  const dialog = form.parentElement!.querySelector<HTMLDialogElement>('#sidebar-preset-dialog')!
  const input = dialog.querySelector('input')!
  const error = dialog.querySelector<HTMLElement>('[role="alert"]')!
  const dialogForm = dialog.querySelector('form')!
  const modal = bindFormDialog(dialog, { canClose: () => !dialogForm.inert })
  const events = new AbortController()
  // Only versions written here share an undo identity. Another tab's version must be reloaded.
  const localIds = new Map<string, string>()
  const presetId = (version: string) => localIds.get(version) ?? version
  let generation = 0
  const url = (version?: string) => '/me/preferences/sidebar-presets'
    + (version ? '/' + encodeURIComponent(version) : '') + '?account_id=' + actions.accountId()

  function close(focus = false) {
    ++generation
    menu.hidden = true
    trigger.setAttribute('aria-expanded', 'false')
    if (focus) trigger.focus()
  }

  function load(preset: Parameters<typeof actions.load>[0]) {
    close(true)
    actions.load(preset)
  }

  function feedback(message: string, failed = false) {
    status.toggleAttribute('data-error', failed)
    status.textContent = message
  }

  async function refresh(message = '') {
    const request = ++generation
    personal.replaceChildren()
    update.hidden = true
    if (!actions.current() && actions.matches(null)) standard.setAttribute('aria-current', 'true')
    else standard.removeAttribute('aria-current')
    feedback(t('common.loading'))
    try {
      const presets = await api.get<Preset[]>(url(), { cache: 'no-store', signal: AbortSignal.timeout(5000) })
      if (request !== generation) return
      for (const preset of presets) {
        const row = document.createElement('div')
        const choose = document.createElement('button')
        choose.type = 'button'
        choose.textContent = preset.name
        const id = presetId(preset.version)
        choose.onclick = () => load({ id, layout: preset.layout })
        if (actions.current() === id) {
          update.hidden = false
          update.textContent = t('settings.sidebarUpdate').replace('{name}', () => preset.name)
          update.disabled = actions.matches(preset.layout)
          update.onclick = () => save(preset.name, preset.version)
          if (update.disabled) choose.setAttribute('aria-current', 'true')
        }
        const remove = document.createElement('button')
        remove.type = 'button'
        remove.className = 'sidebar-delete'
        remove.title = t('settings.sidebarRemoveNamed').replace('{name}', () => preset.name)
        remove.setAttribute('aria-label', remove.title)
        remove.append(form.parentElement!.querySelector<HTMLTemplateElement>('#sidebar-settings-row')!
          .content.querySelector('[data-action="remove"] svg')!.cloneNode(true))
        remove.onclick = async () => {
          const confirmed = await (window as typeof window & AppDialogs).__fmConfirm(
            t('settings.sidebarDeletePreset').replace('{name}', () => preset.name),
            { title: t('common.delete'), okLabel: t('common.delete'), isDanger: true })
          if (confirmed && request === generation) save(preset.name, preset.version, true)
        }
        row.append(choose, remove)
        personal.append(row)
      }
      if (!presets.length) {
        const empty = document.createElement('p')
        empty.className = 'fm-field-hint'
        empty.textContent = t('settings.sidebarNoPresets')
        personal.append(empty)
      }
      feedback(message)
    } catch {
      if (request === generation) feedback(t('settings.sidebarPresetError'), true)
    }
  }

  function save(name: string, version: string | null, remove = false) {
    const layout = remove ? null : actions.layout()
    const creating = version === null
    const report = (message: string) => {
      if (creating) error.textContent = message
      else feedback(message, true)
    }
    if (!remove && !layout) return report(t('settings.sidebarLayoutLimit'))
    const user = actions.accountId()
    if (user === undefined) return
    actions.write(async () => {
      menu.inert = dialogForm.inert = true
      try {
        const signal = AbortSignal.timeout(15000)
        const saved = remove
          ? await api.delete<void>(url(version!), { signal })
          : await api.put<Preset>(url(), { name, layout, expected_version: version }, { signal })
        if (user !== actions.accountId() || events.signal.aborted) return false
        if (version !== null) {
          const id = presetId(version)
          localIds.delete(version)
          if (saved) localIds.set(saved.version, id)
          else if (actions.current() === id) actions.select(null)
        }
        if (saved) actions.select(presetId(saved.version))
        if (creating) {
          dialogForm.inert = false
          modal.close()
        }
        if (!menu.hidden) void refresh(t(remove ? 'settings.sidebarPresetRemoved' : 'settings.sidebarPresetSaved'))
        return true
      } catch (reason) {
        if (user !== actions.accountId() || events.signal.aborted) return false
        const conflict = reason instanceof ApiError && reason.status === 409
        const limit = reason instanceof ApiError && reason.code === 'sidebar_preset_limit'
        report(t(limit ? 'settings.sidebarPresetLimit' : conflict
          ? creating ? 'settings.sidebarDuplicate' : 'settings.sidebarPresetChanged'
          : 'settings.sidebarPresetError'))
        return false
      } finally {
        menu.inert = dialogForm.inert = false
      }
    })
  }

  trigger.onclick = () => {
    if (!menu.hidden) return close()
    menu.hidden = false
    trigger.setAttribute('aria-expanded', 'true')
    void refresh()
  }
  standard.onclick = () => load('default')
  menu.querySelector<HTMLButtonElement>('#sidebar-last-saved')!.onclick = () => load('saved')
  menu.querySelector<HTMLButtonElement>('#sidebar-opening')!.onclick = () => load('opening')
  menu.querySelector<HTMLButtonElement>('#sidebar-preset-new')!.onclick = () => {
    close(true)
    input.value = error.textContent = ''
    modal.open()
  }
  dialogForm.onsubmit = event => {
    event.preventDefault()
    const name = input.value.trim()
    if (!name || name.toLowerCase() === t('settings.sidebarDefault').toLowerCase()) {
      error.textContent = t('settings.sidebarDuplicate')
      return
    }
    save(name, null)
  }
  function dismissOutside(event: Event) {
    if (menu.hidden || menu.inert || document.querySelector('dialog[open]')) return
    if (!event.composedPath().some(node => node === menu || node === trigger || node instanceof HTMLDialogElement)) close()
  }
  document.addEventListener('click', dismissOutside, { signal: events.signal })
  document.addEventListener('focusin', dismissOutside, { signal: events.signal })
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !menu.hidden && !document.querySelector('dialog[open]')) close(true)
  }, { signal: events.signal })
  return {
    close,
    disable() { close(); localIds.clear(); dialogForm.inert = false; modal.close(); personal.replaceChildren() },
    dispose() { ++generation; events.abort(); dialogForm.inert = false; modal.close() },
  }
}
