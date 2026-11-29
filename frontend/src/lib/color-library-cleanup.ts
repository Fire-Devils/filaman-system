import { escapeHtml } from './extra-fields'
import { bindFormDialog } from './form-dialog'
import { bindColorPickerPopup } from './color-picker-wheel'
import { bindAlphaColorControls, normalizeHexCode, toColorSwatchBackground } from './colors'
import { t } from './i18n'
import { isAbortError } from './abort'

export type LibraryColor = { id: number; name: string; hex_code: string; usage_count: number; custom_fields?: Record<string, unknown> | null }
export type CleanupColor = LibraryColor & { token: string }
export type UnnamedColor = { id: number; suggestion: string | null; filament_count: number }
export type HiddenName = { color_id: number; name: string; filament_count: number }
type Snapshot = { items: CleanupColor[]; groups: number[][]; unnamed: UnnamedColor[]; hidden_names: HiddenName[] }
type Tab = 'duplicates' | 'unused' | 'unnamed' | 'hidden'
const TABS: Tab[] = ['duplicates', 'unused', 'unnamed', 'hidden']

export function bindColorCleanup({ scope, getColors, getVisible, reload, signal, canMerge, canDelete, canSelect = false, canRename = false, canAdopt = false, onSelectionChange }: {
  scope: HTMLElement
  getColors: () => LibraryColor[]
  getVisible: () => LibraryColor[]
  reload: () => Promise<void>
  signal: AbortSignal
  canMerge: boolean
  canDelete: boolean
  canSelect?: boolean
  canRename?: boolean
  canAdopt?: boolean
  onSelectionChange?: () => void
}) {
  const find = <T extends HTMLElement>(selector: string) => scope.querySelector<T>(selector)!
  const dialog = find<HTMLDialogElement>('#color-cleanup-dialog')
  const content = find('#color-cleanup-content')
  const mergeForm = find<HTMLFormElement>('[data-cleanup-merge-form]')
  const survivor = find<HTMLSelectElement>('#cleanup-survivor')
  const name = find<HTMLInputElement>('#cleanup-name')
  const hex = find<HTMLInputElement>('#cleanup-hex')
  name.maxLength = 100
  const colorControls = bindAlphaColorControls({
    picker: find('#cleanup-picker'), hexInput: hex,
    alphaEnabled: find('#cleanup-alpha-enabled'), alphaOptions: find('#cleanup-alpha-options'),
    alphaPreview: find('#cleanup-alpha-preview'), alphaInput: find('#cleanup-alpha'),
    alphaValueInput: find('#cleanup-alpha-value'), alphaHexInput: find('#cleanup-alpha-hex'),
  })
  const selection = new Set<number>()
  let busy = false
  let request = 0
  let snapshot: Snapshot = { items: [], groups: [], unnamed: [], hidden_names: [] }
  let tab: Tab = 'duplicates'
  let returnTab: Tab | undefined
  const unusedOff = new Set<number>()
  const renameDraft = new Map<number, { checked: boolean; name: string; touched?: boolean }>()
  // FilaMan-DB name suggestions per color id; loaded once per dialog opening (best effort, silent on failure).
  let dbNames = new Map<number, { name: string; count: number }[]>()
  let dbState: 'idle' | 'loading' | 'done' = 'idle'
  let dbLoad: AbortController | undefined
  const hiddenOff = new Set<string>()
  const skipped = new Set<string>()
  let groupIndex = 0
  let mode: 'duplicates' | 'selected' | 'delete' = 'duplicates'
  let mergeIds = new Set<number>()
  let selectedIds = new Set<number>()
  let reviewKey = ''
  let incompleteReview = false
  let editedName = false
  let prefilledHex: string | undefined
  let deleteRecords: CleanupColor[] = []
  let deleteIds = new Set<number>()
  let feedback: HTMLElement | undefined
  const wheel = bindColorPickerPopup(find('#cleanup-picker-popup'), hex, signal)
  const formDialog = bindFormDialog(dialog, { canClose: () => !busy })
  const tabList = document.createElement('div')
  tabList.className = 'fm-cleanup-tabs'
  tabList.setAttribute('aria-label', t('colors.cleanup.tabs'))
  tabList.hidden = true
  content.before(tabList)
  const tabAllowed = (value: Tab) => value === 'duplicates' || (value === 'unused' ? canDelete : value === 'unnamed' ? canRename : canAdopt)
  const tabKey = (value: Tab) => ({ duplicates: 'tabDuplicates', unused: 'tabUnused', unnamed: 'tabUnnamed', hidden: 'tabHidden' })[value]
  const unusedItems = () => snapshot.items.filter(color => color.usage_count === 0)
  const hiddenKey = (row: HiddenName) => `${row.color_id}|${row.name}`
  const tabCount = (value: Tab) => value === 'duplicates' ? snapshot.groups.length : value === 'unused' ? unusedItems().length
    : value === 'unnamed' ? snapshot.unnamed.length : snapshot.hidden_names.length
  function renderTabs() {
    tabList.hidden = mode !== 'duplicates'
    tabList.setAttribute('role', 'tablist')
    tabList.innerHTML = TABS.filter(tabAllowed).map(value => `<button type="button" role="tab" id="cleanup-tab-${value}" data-cleanup-tab="${value}" aria-selected="${value === tab}" tabindex="${value === tab ? 0 : -1}" class="fm-btn ${value === tab ? 'fm-btn-primary' : 'fm-btn-outline'}">${t(`colors.cleanup.${tabKey(value)}`)} (${tabCount(value)})</button>`).join('')
    content.setAttribute('role', 'tabpanel')
    content.setAttribute('aria-labelledby', `cleanup-tab-${tab}`)
  }
  const swatchRow = (color: { hex_code: string }) => `<span class="fm-cleanup-swatch" style="background:${toColorSwatchBackground(color.hex_code)}"></span>`
  const itemById = (id: number) => snapshot.items.find(color => color.id === id)
  const bulkButtons = () => `<div class="fm-cleanup-bulk"><button type="button" data-cleanup-all class="fm-btn fm-btn-outline">${t('colors.cleanup.all')}</button> <button type="button" data-cleanup-none class="fm-btn fm-btn-outline">${t('colors.cleanup.none')}</button></div>`

  function renderUnused() {
    const rows = unusedItems()
    if (!rows.length) { content.innerHTML = `<p role="status">${t('colors.cleanup.noUnused')}</p>`; return }
    content.innerHTML = `<p class="fm-field-hint">${t('colors.cleanup.unusedHint')}</p>${bulkButtons()}
      <ul class="fm-cleanup-rows">${rows.map(color => `<li class="fm-cleanup-row"><label><input type="checkbox" class="fm-checkbox" data-unused-entry="${color.id}" aria-label="${escapeHtml(t('colors.cleanup.rowSelect', { name: color.name }))}" ${unusedOff.has(color.id) ? '' : 'checked'} />
        ${swatchRow(color)}<strong>${escapeHtml(color.name)}</strong> <code>${escapeHtml(color.hex_code)}</code></label></li>`).join('')}</ul>
      <button type="button" data-cleanup-act class="fm-btn fm-btn-danger"></button>`
  }

  const dbDefault = (id: number) => { const names = dbNames.get(id); return names?.length ? { checked: names.length === 1, name: names[0].name } : undefined }
  const chipsHtml = (id: number) => {
    const names = dbNames.get(id)
    if (!names?.length) return ''
    return `<span class="fm-field-hint">${escapeHtml(t('colors.cleanup.dbSuggestions'))}</span>${names.map((entry, index) =>
      `<button type="button" class="fm-btn fm-btn-outline fm-cleanup-chip" data-unnamed-chip="${id}" data-chip-index="${index}" ${busy ? 'disabled' : ''} title="${escapeHtml(t('colors.cleanup.dbChip', { name: entry.name, count: entry.count }))}">${escapeHtml(entry.name)} <small>${escapeHtml(t('colors.cleanup.dbSource'))} · ${entry.count}</small></button>`).join('')}`
  }
  function applyDbNames() {
    if (tab !== 'unnamed' || mode !== 'duplicates') return
    for (const row of snapshot.unnamed) {
      const draft = renameDraft.get(row.id)
      const holder = content.querySelector<HTMLElement>(`[data-unnamed-chips="${row.id}"]`)
      if (!draft || !holder) continue
      const suggestion = dbDefault(row.id)
      if (suggestion && !row.suggestion && !draft.touched && !draft.name.trim()) {
        draft.name = suggestion.name; draft.checked = suggestion.checked
        const input = content.querySelector<HTMLInputElement>(`[data-unnamed-name="${row.id}"]`)
        const box = content.querySelector<HTMLInputElement>(`[data-unnamed-check="${row.id}"]`)
        if (input) input.value = draft.name
        if (box) box.checked = draft.checked
      }
      holder.innerHTML = chipsHtml(row.id)
    }
    syncTab()
  }
  async function loadDbNames() {
    if (dbState !== 'idle' || !canRename) return
    dbState = 'loading'
    const controller = new AbortController()
    dbLoad = controller
    const onAbort = () => controller.abort()
    signal.addEventListener('abort', onAbort, { once: true })
    try {
      const response = await fetch('/api/v1/filamentdb/color-names', { credentials: 'include', signal: controller.signal })
      if (!response.ok) return
      const data = await response.json()
      if (controller.signal.aborted || dbLoad !== controller || !data || data.available !== true || !Array.isArray(data.items)) return
      const next = new Map<number, { name: string; count: number }[]>()
      for (const entry of data.items) {
        if (!entry || typeof entry.color_id !== 'number' || !Array.isArray(entry.names)) continue
        const names = entry.names.filter((n: any) => n && typeof n.name === 'string' && n.name.trim()).slice(0, 5)
          .map((n: any) => ({ name: String(n.name), count: Number(n.count) || 0 }))
        if (names.length) next.set(entry.color_id, names)
      }
      dbNames = next
      applyDbNames()
    } catch { /* optional hint: stay silent */ }
    finally { signal.removeEventListener('abort', onAbort); if (dbLoad === controller) dbState = 'done' }
  }

  function renderUnnamed() {
    const rows = snapshot.unnamed.filter(row => itemById(row.id))
    if (!rows.length) { content.innerHTML = `<p role="status">${t('colors.cleanup.noUnnamed')}</p>`; return }
    for (const row of rows) if (!renameDraft.has(row.id)) renameDraft.set(row.id, row.suggestion ? { checked: true, name: row.suggestion } : dbDefault(row.id) ?? { checked: false, name: '' })
    content.innerHTML = `<p class="fm-field-hint">${t('colors.cleanup.unnamedHint')}</p>${bulkButtons()}
      <ul class="fm-cleanup-rows">${rows.map(row => { const color = itemById(row.id)!; const draft = renameDraft.get(row.id)!
        return `<li class="fm-cleanup-row"><label><input type="checkbox" class="fm-checkbox" data-unnamed-check="${row.id}" aria-label="${escapeHtml(t('colors.cleanup.rowSelect', { name: color.hex_code }))}" ${draft.checked ? 'checked' : ''} />
          ${swatchRow(color)}<code>${escapeHtml(color.hex_code)}</code></label>
          <span class="fm-field-hint">${t('colors.cleanup.filamentCount', { count: row.filament_count })}</span>
          <input type="text" class="fm-input" maxlength="100" data-unnamed-name="${row.id}" value="${escapeHtml(draft.name)}" placeholder="${escapeHtml(t('colors.cleanup.noSuggestion'))}" aria-label="${escapeHtml(t('colors.cleanup.nameFor', { hex: color.hex_code }))}" />
          <div class="fm-cleanup-chips" data-unnamed-chips="${row.id}">${chipsHtml(row.id)}</div></li>` }).join('')}</ul>
      <button type="button" data-cleanup-act class="fm-btn fm-btn-primary"></button>`
    content.querySelectorAll<HTMLInputElement>('[data-unnamed-name]').forEach(input => { input.value = renameDraft.get(Number(input.dataset.unnamedName))?.name ?? '' })
    void loadDbNames()
  }

  function renderHidden() {
    const rows = snapshot.hidden_names.filter(row => itemById(row.color_id))
    if (!rows.length) { content.innerHTML = `<p role="status">${t('colors.cleanup.noHidden')}</p>`; return }
    content.innerHTML = `<p class="fm-field-hint">${t('colors.cleanup.hiddenHint')}</p>${bulkButtons()}
      <ul class="fm-cleanup-rows">${rows.map((row, index) => { const color = itemById(row.color_id)!
        return `<li class="fm-cleanup-row"><label><input type="checkbox" class="fm-checkbox" data-hidden-check="${index}" aria-label="${escapeHtml(t('colors.cleanup.rowSelect', { name: row.name }))}" ${hiddenOff.has(hiddenKey(row)) ? '' : 'checked'} />
          ${swatchRow(color)}<span>${escapeHtml(color.name)} &rarr; <strong>${escapeHtml(row.name)}</strong></span></label>
          <span class="fm-field-hint">${t('colors.cleanup.filamentCount', { count: row.filament_count })}</span></li>` }).join('')}</ul>
      <button type="button" data-cleanup-act class="fm-btn fm-btn-primary"></button>`
  }

  const unusedChosen = () => unusedItems().filter(color => !unusedOff.has(color.id))
  const renameChosen = () => snapshot.unnamed.filter(row => itemById(row.id) && renameDraft.get(row.id)?.checked && renameDraft.get(row.id)!.name.trim())
  const hiddenChosen = () => snapshot.hidden_names.filter(row => itemById(row.color_id) && !hiddenOff.has(hiddenKey(row)))
  function syncTab() {
    const act = content.querySelector<HTMLButtonElement>('[data-cleanup-act]')
    if (!act || mode !== 'duplicates') return
    const count = tab === 'unused' ? unusedChosen().length : tab === 'unnamed' ? renameChosen().length : hiddenChosen().length
    const key = tab === 'unused' ? 'deleteN' : tab === 'unnamed' ? 'renameN' : 'adoptN'
    const icon_ = tab === 'unused' ? icon('trash') : ''
    act.innerHTML = `${icon_}${t(`colors.cleanup.${key}`, { count })}`
    act.disabled = busy || count === 0
  }

  function renderTab() {
    feedback?.remove(); mergeForm.hidden = true; wheel.close()
    renderTabs()
    if (tab === 'duplicates') renderGroup(true)
    else { incompleteReview = false; if (tab === 'unused') renderUnused(); else if (tab === 'unnamed') renderUnnamed(); else renderHidden(); syncTab() }
  }

  const record = (color: CleanupColor) => ({ id: color.id, token: color.token })
  const label = (index: number) => index < 26 ? String.fromCharCode(65 + index) : String(index + 1)
  const icon = (name: string) => `<svg width="18" height="18" aria-hidden="true"><use href="/icons.svg?v=3#icon-${name}" /></svg>`
  const action = (attribute: string, key: string) => `<button type="button" ${attribute} class="fm-btn ${key === 'common.delete' ? 'fm-btn-danger' : 'fm-btn-outline'}">${key === 'common.delete' ? icon('trash') : ''}${t(key)}${key === 'colors.cleanup.next' ? icon('next') : ''}</button>`

  function error(message: string) {
    feedback?.remove()
    feedback = document.createElement('div')
    feedback.className = 'fm-compact-form'
    const alert = document.createElement('p')
    alert.setAttribute('role', 'alert')
    alert.className = 'fm-alert-error'
    alert.textContent = message
    const refresh = document.createElement('button')
    refresh.type = 'button'
    refresh.className = 'fm-btn fm-btn-outline'
    refresh.textContent = t('colors.cleanup.refresh')
    refresh.setAttribute('data-cleanup-refresh', '')
    feedback.append(alert, refresh)
    if (mergeForm.hidden) content.prepend(feedback)
    else {
      mergeForm.querySelector('[data-cleanup-warning]')!.after(feedback)
      feedback.scrollIntoView?.({ block: 'nearest' })
    }
  }

  function setBusy(value: boolean) {
    busy = value
    dialog.setAttribute('aria-busy', String(value))
    dialog.querySelectorAll<HTMLButtonElement | HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>('button, input, select, textarea')
      .forEach(element => { element.disabled = value })
    if (!value) { wheel.sync(); syncSelection() }
    syncMerge()
    syncTab()
  }

  function syncSelection() {
    const all = new Set(getColors().map(color => color.id))
    for (const id of selection) if (!all.has(id)) selection.delete(id)
    const inputs = [...scope.querySelectorAll<HTMLInputElement>('[data-color-select]')]
    inputs.forEach(input => { input.checked = selection.has(Number(input.dataset.colorSelect)); input.disabled = !(canSelect || canDelete) || busy })
    const header = find<HTMLInputElement>('#color-select-loaded')
    header.disabled = !(canSelect || canDelete) || busy || inputs.length === 0
    header.checked = inputs.length > 0 && inputs.every(input => input.checked)
    header.indeterminate = inputs.some(input => input.checked) && !header.checked
    onSelectionChange?.()
    find('#color-selection-count').textContent = t('colors.cleanup.selected', { count: selection.size })
    find('#color-merge-selected').hidden = !canMerge || selection.size < 2
    find<HTMLButtonElement>('#color-merge-selected').disabled = !canMerge || busy || selection.size < 2
    find('#color-delete-selected').hidden = !canDelete || selection.size === 0
    find('#color-clear-selection').hidden = selection.size === 0
    find<HTMLButtonElement>('#color-delete-selected').disabled = !canDelete || busy || selection.size === 0
    find<HTMLButtonElement>('#color-clear-selection').disabled = busy || selection.size === 0
    find<HTMLButtonElement>('#color-select-matching').disabled = !(canSelect || canDelete) || busy || getVisible().length === 0
  }

  function groupColors() {
    const ids = mode === 'selected' ? selectedIds : new Set(snapshot.groups[groupIndex] ?? [])
    return snapshot.items.filter(color => ids.has(color.id))
  }

  function syncMerge() {
    const validHex = !!normalizeHexCode(hex.value)
    find<HTMLButtonElement>('[data-cleanup-merge]').disabled = busy || !canMerge || mergeForm.hidden || incompleteReview
      || mergeIds.size < 2 || !mergeIds.has(Number(survivor.value)) || !name.value.trim() || !validHex
    find<HTMLButtonElement>('#cleanup-wheel-trigger').disabled = busy || !validHex
    survivor.disabled = busy || incompleteReview
    mergeForm.querySelectorAll<HTMLInputElement>('.fm-opacity-toggle input, .fm-opacity-options input')
      .forEach(input => { input.disabled = busy || !validHex })
    content.querySelectorAll<HTMLButtonElement>('[data-cleanup-delete-one]').forEach(button => { button.disabled = busy })
  }

  function prefill() {
    const color = groupColors().find(color => color.id === Number(survivor.value))
    if (!color) return
    if (!editedName) name.value = color.name
    if (prefilledHex === undefined || prefilledHex === (normalizeHexCode(hex.value) || hex.value)) {
      const normalized = normalizeHexCode(color.hex_code)
      colorControls.reset(normalized || '#000000')
      wheel.reset()
      if (!normalized) {
        hex.value = color.hex_code
        find('#cleanup-alpha-preview').style.background = ''
      }
      prefilledHex = hex.value
    }
    syncMerge()
  }

  function renderGroup(preserveDraft = false) {
    const colors = groupColors()
    feedback?.remove()
    mergeForm.hidden = true
    incompleteReview = mode === 'selected' && colors.length !== selectedIds.size
    if (incompleteReview) {
      content.replaceChildren()
      mergeForm.hidden = !canMerge || !reviewKey
      error(t('colors.cleanup.selectionChanged'))
      return
    }
    if (!colors.length) {
      content.innerHTML = `<p role="status">${t('colors.cleanup.noDuplicates')}</p>`
      return
    }
    const key = colors.map(color => color.id).join(',')
    const keepDraft = preserveDraft && reviewKey === key
    reviewKey = key
    if (!keepDraft) mergeIds = new Set(colors.map(color => color.id))
    content.innerHTML = `${mode === 'duplicates' ? `<p>${t('colors.cleanup.group', { current: groupIndex + 1, count: snapshot.groups.length })}</p>` : ''}
      <p class="fm-field-hint">${t('colors.cleanup.mergeHint')}</p>
      <div class="fm-cleanup-entries">${colors.map((color, index) => `
        <article class="fm-cleanup-entry">
          <div class="fm-cleanup-entry-heading">
            <label><input type="checkbox" class="fm-checkbox" data-merge-entry="${color.id}" aria-label="${label(index)}: ${escapeHtml(color.name)}" ${mergeIds.has(color.id) ? 'checked' : ''} />
              <span class="fm-cleanup-swatch" style="background:${toColorSwatchBackground(color.hex_code)}"></span>
              <strong>${escapeHtml(color.name)}</strong></label>
            <span class="fm-cleanup-entry-letter" aria-hidden="true">${label(index)}</span>
          </div>
          <p>${escapeHtml(color.hex_code)} · ${t('colors.cleanup.usage', { count: color.usage_count })}</p>
          ${canDelete && color.usage_count === 0 ? action(`data-cleanup-delete-one="${color.id}"`, 'common.delete') : ''}
        </article>`).join('')}</div>
      ${mode === 'duplicates' && groupIndex < snapshot.groups.length - 1 ? action('data-cleanup-skip', 'colors.cleanup.next') : ''}`
    const previous = survivor.value
    survivor.innerHTML = colors.map((color, index) => `<option value="${color.id}" ${mergeIds.has(color.id) ? '' : 'disabled'}>${label(index)}: ${escapeHtml(color.name)}</option>`).join('')
    survivor.value = keepDraft && mergeIds.has(Number(previous)) ? previous : String([...mergeIds][0] ?? '')
    mergeForm.hidden = !canMerge
    if (!keepDraft) { editedName = false; prefilledHex = undefined }
    find('[data-cleanup-warning]').textContent = t('colors.cleanup.confirmMerge')
    prefill()
  }

  function renderDelete() {
    feedback?.remove()
    mergeForm.hidden = true; wheel.close(); tabList.hidden = true
    const count = deleteRecords.length
    const warning = t(count === 1 ? 'colors.cleanup.confirmDeleteOne' : 'colors.cleanup.confirmDelete', { count })
    content.innerHTML = `<p class="fm-alert-error" role="note">${warning}</p>
      <ul class="fm-cleanup-delete-list">${deleteRecords.map(color => `<li>${escapeHtml(color.name)} <code>${escapeHtml(color.hex_code)}</code></li>`).join('')}</ul>
      ${deleteRecords.some(color => color.usage_count > 0) ? `<p role="alert">${t('colors.inUseWarning')}</p>`
        : deleteRecords.length ? action('data-cleanup-confirm-delete', 'common.delete') : `<p>${t('colors.noColors')}</p>`}`
  }

  async function open(nextMode: typeof mode, keepSkipped = false, nextTab?: Tab) {
    if (busy) return
    mode = nextMode
    if (nextTab) tab = nextTab
    if (!tabAllowed(tab)) tab = 'duplicates'
    if (!keepSkipped) {
      returnTab = undefined
      unusedOff.clear(); renameDraft.clear(); hiddenOff.clear()
      dbLoad?.abort(); dbLoad = undefined; dbNames = new Map(); dbState = 'idle'
      skipped.clear(); reviewKey = ''; incompleteReview = false
      if (nextMode === 'delete') deleteIds = new Set(selection)
      if (nextMode === 'selected') selectedIds = new Set(selection)
    }
    const title = find('#color-cleanup-title')
    title.dataset.i18n = mode === 'selected' ? 'colors.cleanup.merge' : 'colors.cleanup.title'
    title.textContent = t(title.dataset.i18n)
    const preserveDraftOnFailure = keepSkipped && !!reviewKey && !mergeForm.hidden
    mergeForm.hidden = true; wheel.close(); tabList.hidden = true
    feedback?.remove()
    const current = ++request
    content.innerHTML = `<p role="status">${t('common.loading')}</p>`
    formDialog.open()
    setBusy(true)
    try {
      const response = await fetch('/api/v1/colors/cleanup', { credentials: 'include', signal })
      if (!response.ok) throw new Error(t('colors.failedLoad'))
      const data: Snapshot = await response.json()
      if (signal.aborted || current !== request) return
      snapshot = { ...data, groups: data.groups.filter(ids => !skipped.has(ids.join(','))), unnamed: data.unnamed ?? [], hidden_names: data.hidden_names ?? [] }
      if (mode === 'duplicates') { groupIndex = 0; renderTabs(); if (tab === 'duplicates') renderGroup(keepSkipped); else renderTab() }
      else if (mode !== 'delete') { groupIndex = 0; renderGroup(keepSkipped) }
      else { deleteRecords = snapshot.items.filter(color => deleteIds.has(color.id)); renderDelete() }
    } catch (err) {
      if (!signal.aborted && !isAbortError(err)) {
        content.replaceChildren()
        if (preserveDraftOnFailure) {
          incompleteReview = true
          mergeForm.hidden = false
        }
        error(err instanceof Error ? err.message : t('colors.failedLoad'))
      }
    } finally { if (!signal.aborted && current === request) setBusy(false) }
  }

  async function command(path: string, body: object) {
    if (busy) return
    setBusy(true)
    feedback?.remove()
    try {
      const csrf = document.cookie.match(/(?:^|;\s*)csrf_token=([^;]*)/)?.[1] ?? ''
      const response = await fetch(`/api/v1/colors/${path}`, {
        method: 'POST', credentials: 'include', signal,
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': decodeURIComponent(csrf) }, body: JSON.stringify(body),
      })
      if (!response.ok) {
        const data = await response.json().catch(() => null)
        throw new Error(data?.detail?.message || data?.message || `${t('colors.cleanup.failed')} (${response.status})`)
      }
      if (signal.aborted) return
      selection.clear()
      await reload()
      setBusy(false)
      if (mode === 'duplicates' && path === 'combine') {
        reviewKey = ''
        await open('duplicates', true)
      } else if (path === 'rename-unnamed' || path === 'adopt-names') {
        renameDraft.clear()
        await open('duplicates', true, tab)
      } else if (path === 'bulk-delete' && returnTab) {
        const back = returnTab
        await open('duplicates', true, back)
      } else formDialog.close()
    } catch (err) {
      if (!signal.aborted && !isAbortError(err)) error(err instanceof Error ? err.message : t('colors.cleanup.failed'))
    } finally { if (!signal.aborted) setBusy(false) }
  }

  find('#btn-review-colors').hidden = !canMerge && !canDelete && !canRename && !canAdopt
  find('#btn-review-colors').addEventListener('click', () => { void open('duplicates', false, 'duplicates') }, { signal })
  find('#color-delete-selected').addEventListener('click', () => { if (canDelete && selection.size) void open('delete') }, { signal })
  find('#color-merge-selected').addEventListener('click', () => { if (canMerge && selection.size >= 2) void open('selected') }, { signal })
  find('#color-select-matching').addEventListener('click', () => { getVisible().forEach(color => selection.add(color.id)); syncSelection() }, { signal })
  find('#color-clear-selection').addEventListener('click', () => { selection.clear(); syncSelection() }, { signal })
  find('#color-select-loaded').addEventListener('change', event => {
    const checked = (event.target as HTMLInputElement).checked
    scope.querySelectorAll<HTMLInputElement>('[data-color-select]').forEach(input => {
      const id = Number(input.dataset.colorSelect)
      if (checked) selection.add(id); else selection.delete(id)
    })
    syncSelection()
  }, { signal })
  find('#colors-list-table').addEventListener('change', event => {
    const input = event.target
    if (!(input instanceof HTMLInputElement) || !input.hasAttribute('data-color-select')) return
    const id = Number(input.dataset.colorSelect)
    if (input.checked) selection.add(id); else selection.delete(id)
    syncSelection()
  }, { signal })
  content.addEventListener('change', event => {
    const target = event.target
    if (target instanceof HTMLInputElement && mode === 'duplicates' && tab !== 'duplicates') {
      if (target.hasAttribute('data-unused-entry')) { const id = Number(target.dataset.unusedEntry); if (target.checked) unusedOff.delete(id); else unusedOff.add(id) }
      else if (target.hasAttribute('data-unnamed-check')) { const draft = renameDraft.get(Number(target.dataset.unnamedCheck)); if (draft) { draft.checked = target.checked; draft.touched = true } }
      else if (target.hasAttribute('data-hidden-check')) { const row = snapshot.hidden_names[Number(target.dataset.hiddenCheck)]; if (row) { if (target.checked) hiddenOff.delete(hiddenKey(row)); else hiddenOff.add(hiddenKey(row)) } }
      syncTab()
      return
    }
    if (target instanceof HTMLInputElement && target.hasAttribute('data-merge-entry')) {
      const id = Number(target.dataset.mergeEntry)
      if (target.checked) mergeIds.add(id); else mergeIds.delete(id)
      Array.from(survivor.options).forEach(option => { option.disabled = !mergeIds.has(Number(option.value)) })
      if (!mergeIds.has(Number(survivor.value))) {
        survivor.value = String([...mergeIds][0] ?? '')
        prefill()
      }
      syncMerge()
    }
  }, { signal })
  content.addEventListener('input', event => {
    const target = event.target
    if (target instanceof HTMLInputElement && target.hasAttribute('data-unnamed-name')) {
      const draft = renameDraft.get(Number(target.dataset.unnamedName))
      if (draft) { draft.name = target.value; draft.touched = true }
      syncTab()
    }
  }, { signal })
  tabList.addEventListener('keydown', event => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return
    const buttons = [...tabList.querySelectorAll<HTMLButtonElement>('[data-cleanup-tab]')]
    const at = buttons.findIndex(button => button === document.activeElement)
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1 : (at + (event.key === 'ArrowRight' ? 1 : -1) + buttons.length) % buttons.length
    event.preventDefault()
    buttons[next]?.focus()
    buttons[next]?.click()
  }, { signal })
  mergeForm.addEventListener('change', event => {
    if (event.target === survivor) prefill()
    syncMerge()
  }, { signal })
  mergeForm.addEventListener('input', event => {
    if (event.target === name) editedName = true
    syncMerge()
  }, { signal })
  mergeForm.addEventListener('keydown', event => {
    // Editing a result must never implicitly confirm an irreversible merge.
    if (event.key === 'Enter' && event.target instanceof HTMLInputElement && ['text', 'number'].includes(event.target.type)) event.preventDefault()
  }, { signal })
  mergeForm.addEventListener('submit', event => {
    event.preventDefault()
    if (busy || !canMerge || mergeForm.hidden || incompleteReview || mergeIds.size < 2 || !mergeIds.has(Number(survivor.value)) || !mergeForm.reportValidity()) return
    const hexCode = normalizeHexCode(hex.value)
    if (!hexCode || !name.value.trim()) return
    void command('combine', { records: groupColors().filter(color => mergeIds.has(color.id)).map(record),
      survivor_id: Number(survivor.value), name: name.value, hex_code: hexCode })
  }, { signal })
  dialog.addEventListener('click', event => {
    const button = (event.target as Element).closest<HTMLButtonElement>('button')
    if (!button || busy) return
    if (button.hasAttribute('data-cleanup-refresh')) { void open(mode, true); return }
    if (button.hasAttribute('data-cleanup-tab')) {
      tab = button.dataset.cleanupTab as Tab
      renderTab()
      tabList.querySelector<HTMLButtonElement>(`[data-cleanup-tab="${tab}"]`)?.focus()
      return
    }
    if (!content.contains(button)) return
    if (button.hasAttribute('data-cleanup-all') || button.hasAttribute('data-cleanup-none')) {
      const on = button.hasAttribute('data-cleanup-all')
      if (tab === 'unused') unusedItems().forEach(color => on ? unusedOff.delete(color.id) : unusedOff.add(color.id))
      else if (tab === 'unnamed') snapshot.unnamed.forEach(row => { const draft = renameDraft.get(row.id); if (draft) { draft.checked = on && !!draft.name.trim(); draft.touched = true } })
      else snapshot.hidden_names.forEach(row => on ? hiddenOff.delete(hiddenKey(row)) : hiddenOff.add(hiddenKey(row)))
      if (tab === 'unnamed') content.querySelectorAll<HTMLInputElement>('[data-unnamed-check]').forEach(input => { input.checked = !!renameDraft.get(Number(input.dataset.unnamedCheck))?.checked })
      else content.querySelectorAll<HTMLInputElement>('input[type="checkbox"]').forEach(input => { input.checked = on })
      syncTab()
      return
    }
    if (button.hasAttribute('data-unnamed-chip')) {
      const id = Number(button.dataset.unnamedChip)
      const draft = renameDraft.get(id)
      if (!draft || tab !== 'unnamed') return
      draft.name = dbNames.get(id)?.[Number(button.dataset.chipIndex)]?.name ?? ''; draft.checked = !!draft.name.trim(); draft.touched = true
      const input = content.querySelector<HTMLInputElement>(`[data-unnamed-name="${id}"]`)
      const box = content.querySelector<HTMLInputElement>(`[data-unnamed-check="${id}"]`)
      if (input) input.value = draft.name
      if (box) box.checked = draft.checked
      syncTab()
      return
    }
    if (button.hasAttribute('data-cleanup-act')) {
      if (tab === 'unused' && canDelete) {
        deleteRecords = unusedChosen(); if (!deleteRecords.length) return
        deleteIds = new Set(deleteRecords.map(color => color.id)); returnTab = 'unused'; mode = 'delete'; renderDelete()
      } else if (tab === 'unnamed' && canRename) {
        const items = renameChosen().map(row => ({ id: row.id, token: itemById(row.id)!.token, name: renameDraft.get(row.id)!.name.trim() }))
        if (items.length) void command('rename-unnamed', { items })
      } else if (tab === 'hidden' && canAdopt) {
        const items = hiddenChosen().map(row => ({ color_id: row.color_id, token: itemById(row.color_id)!.token, name: row.name }))
        if (items.length) void command('adopt-names', { items })
      }
      return
    }
    if (button.hasAttribute('data-cleanup-skip')) { skipped.add(snapshot.groups[groupIndex].join(',')); groupIndex++; renderGroup(); return }
    if (button.hasAttribute('data-cleanup-delete-one')) {
      deleteIds = new Set([Number(button.dataset.cleanupDeleteOne)])
      deleteRecords = groupColors().filter(color => deleteIds.has(color.id))
      returnTab = undefined
      mode = 'delete'; renderDelete(); return
    }
    if (button.hasAttribute('data-cleanup-confirm-delete') && canDelete) {
      void command('bulk-delete', { records: deleteRecords.map(record) }); return
    }
  }, { signal })
  signal.addEventListener('abort', () => { request++; if (dialog.open) dialog.close() }, { once: true })
  syncSelection()
  return { syncSelection, getSelectedIds: () => [...selection] }
}
