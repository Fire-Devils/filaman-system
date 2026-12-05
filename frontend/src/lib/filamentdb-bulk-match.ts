/**
 * Massenabgleich „Mit FilaMan-DB abgleichen“ (Hersteller- und Filamentliste):
 * unverknüpfte Objekte prüfen, Treffer wählen, Auswahl nacheinander übernehmen.
 * Gegenstück: POST /filamentdb/contributions/bulk-candidates und bulk-check (filamentdb_contributions.py);
 * geprüft wird in Paketen à BULK_BATCH_SIZE, die nacheinander abgerufen werden.
 */

import { ApiError, api } from './api'
import { escapeHtml } from './extra-fields'
import { bindFormDialog } from './form-dialog'
import { t } from './i18n'
import { progressBarHtml, updateProgressBar } from './progress-bar'
import { ADOPTABLE_FILAMENT_FIELDS, bindCompare, buildCompareRows, renderCompareBox, renderCompareTable } from './filamentdb-match-compare'
import { contribErrorMessage, createDialog, matchScoreBadge, type ContribMatch } from './filamentdb-contrib'

export type BulkMatchType = 'manufacturer' | 'filament'
export type BulkCategory = 'linked' | 'suggested' | 'none' | 'blocked'

export interface BulkMatchItem {
  local_id: number
  label: string
  category: BulkCategory
  matches: ContribMatch[]
  blockers: { code: string; message: string }[]
  linked_remote_id?: number
  /** Lokale Vergleichsdaten für die Detailzeile. */
  local?: Record<string, string | number | null>
}

export interface BulkCheckResponse {
  type: BulkMatchType
  items: BulkMatchItem[]
  counts: Record<BulkCategory, number>
  total: number
}

export interface BulkCandidatesResponse {
  type: BulkMatchType
  ids: number[]
  total: number
}

export const BULK_BATCH_SIZE = 20

export function chunk<T>(list: T[], size: number): T[][] {
  const out: T[][] = []
  for (let i = 0; i < list.length; i += size) out.push(list.slice(i, i + size))
  return out
}

export function emptyResponse(type: BulkMatchType): BulkCheckResponse {
  return { type, items: [], counts: { linked: 0, suggested: 0, none: 0, blocked: 0 }, total: 0 }
}

/** Paket-Antwort in die Gesamtantwort einarbeiten (Zähler addieren, Items anhängen). */
export function mergeResponses(into: BulkCheckResponse, part: BulkCheckResponse): BulkCheckResponse {
  const counts = { ...into.counts }
  for (const category of Object.keys(counts) as BulkCategory[]) counts[category] += part.counts[category] ?? 0
  return { type: into.type, items: [...into.items, ...part.items], counts, total: into.total + part.total }
}

export interface BulkRunResult {
  response: BulkCheckResponse
  /** Anzahl bereits abgearbeiteter Kandidaten (auch übersprungene). */
  checked: number
  candidateTotal: number
  /** true, wenn nicht alle Pakete geprüft wurden (Abbruch oder Fehler). */
  incomplete: boolean
  cancelled: boolean
  error?: unknown
}

function isTokenError(error: unknown): boolean {
  return error instanceof ApiError && error.code === 'filamentdb_token_invalid'
}

/**
 * Kandidaten holen, in Pakete teilen und nacheinander prüfen.
 * Ein fehlgeschlagenes Paket wird einmal wiederholt, danach bricht der Lauf mit den bisherigen
 * Ergebnissen ab; Token-Fehler brechen sofort ab. ``isCancelled`` wird vor jedem Paket geprüft.
 * Ein Fehler beim Holen der Kandidaten wird geworfen (noch nichts geprüft).
 */
export async function runBulkCheck(
  type: BulkMatchType,
  autoLink: boolean,
  options: { isCancelled?: () => boolean; onProgress?: (done: number, total: number) => void } = {},
): Promise<BulkRunResult> {
  const candidates = await api.post<BulkCandidatesResponse>('/filamentdb/contributions/bulk-candidates', { type })
  const total = candidates.ids.length
  let response = emptyResponse(type)
  let checked = 0
  const result = (extra: Partial<BulkRunResult>): BulkRunResult => ({
    response, checked, candidateTotal: total, incomplete: checked < total, cancelled: false, ...extra,
  })
  options.onProgress?.(0, total)
  for (const ids of chunk(candidates.ids, BULK_BATCH_SIZE)) {
    if (options.isCancelled?.()) return result({ cancelled: true })
    let part: BulkCheckResponse | null = null
    let lastError: unknown
    for (let attempt = 0; attempt < 2 && !part; attempt++) {
      try {
        part = await api.post<BulkCheckResponse>('/filamentdb/contributions/bulk-check', { type, auto_link_exact: autoLink, ids })
      } catch (error) {
        lastError = error
        if (isTokenError(error) || (error instanceof ApiError && error.code === 'filamentdb_rate_limited')) break
      }
    }
    if (!part) return result({ error: lastError })
    response = mergeResponses(response, part)
    checked += ids.length
    options.onProgress?.(checked, total)
  }
  return result({ incomplete: false })
}

/** Auswahl je Zeile: eine Treffer-ID oder 'new' (neu einreichen). */
export type BulkChoice = number | 'new'

export interface BulkSelection {
  checked: Set<number>
  choice: Map<number, BulkChoice>
  /** Zu übernehmende FilaMan-DB-Felder je Zeile und Treffer (Schlüssel „lokale ID:Treffer-ID“), nur Filamente. */
  adopt?: Map<string, Set<string>>
}

export function adoptKey(localId: number, matchId: number): string {
  return `${localId}:${matchId}`
}

export interface BulkAction {
  local_id: number
  action: 'link' | 'submit'
  match_id?: number
  shown_matches: { type?: string; id: number; score?: number }[]
  adopt_fields?: string[]
}

export function sortMatches(matches: ContribMatch[]): ContribMatch[] {
  return [...matches].sort((a, b) => (b.score ?? 0) - (a.score ?? 0))
}

export function groupItems(items: BulkMatchItem[]): Record<BulkCategory, BulkMatchItem[]> {
  const groups: Record<BulkCategory, BulkMatchItem[]> = { linked: [], suggested: [], none: [], blocked: [] }
  for (const item of items) groups[item.category].push(item)
  return groups
}

/** Vorschläge sind mit dem besten Treffer vorausgewählt; „nichts gefunden“ muss bewusst angehakt werden. */
export function defaultSelection(items: BulkMatchItem[]): BulkSelection {
  const selection: BulkSelection = { checked: new Set(), choice: new Map() }
  for (const item of items) {
    if (item.category === 'suggested' && item.matches.length) {
      selection.checked.add(item.local_id)
      selection.choice.set(item.local_id, sortMatches(item.matches)[0].id)
    } else if (item.category === 'none') {
      selection.choice.set(item.local_id, 'new')
    }
  }
  return selection
}

/** Zeile nach erfolgreichem Trennen neu einordnen (ohne Treffer: „nichts gefunden“). */
export function applyUnlinked(response: BulkCheckResponse, selection: BulkSelection, item: BulkMatchItem): void {
  item.linked_remote_id = undefined
  response.counts.linked = Math.max(0, response.counts.linked - 1)
  const best = sortMatches(item.matches)[0]
  if (best) {
    item.category = 'suggested'
    response.counts.suggested += 1
    selection.checked.add(item.local_id)
    selection.choice.set(item.local_id, best.id)
  } else {
    item.category = 'none'
    response.counts.none += 1
    selection.checked.delete(item.local_id)
    selection.choice.set(item.local_id, 'new')
  }
}

/** Auswahl in die Aufrufe von /contributions/submit übersetzen (nur angehakte, nicht blockierte Zeilen). */
export function planApply(items: BulkMatchItem[], selection: BulkSelection, dismissed: Set<number> = new Set(), type: BulkMatchType = 'filament'): BulkAction[] {
  const actions: BulkAction[] = []
  for (const item of items) {
    if (dismissed.has(item.local_id)) continue
    if (!selection.checked.has(item.local_id)) continue
    if (item.category !== 'suggested' && item.category !== 'none') continue
    const shown = sortMatches(item.matches).map(m => ({ type: m.type, id: m.id, score: m.score }))
    const choice = selection.choice.get(item.local_id) ?? (item.category === 'none' ? 'new' : undefined)
    if (typeof choice === 'number' && item.matches.some(m => m.id === choice)) {
      const adopt = type === 'filament'
        ? [...(selection.adopt?.get(adoptKey(item.local_id, choice)) ?? [])].filter(k => ADOPTABLE_FILAMENT_FIELDS.has(k))
        : []
      actions.push({ local_id: item.local_id, action: 'link', match_id: choice, shown_matches: shown, ...(adopt.length ? { adopt_fields: adopt } : {}) })
    } else if (choice === 'new') {
      actions.push({ local_id: item.local_id, action: 'submit', shown_matches: shown })
    }
  }
  return actions
}

export interface ApplyResult {
  done: number[]
  failed: { local_id: number; message: string }[]
  notSent: number[]
}

/** Nacheinander abarbeiten; Fehler je Zeile sammeln, bei Tageslimit oder ungültigem Token abbrechen. */
export async function runApply(
  type: BulkMatchType,
  actions: BulkAction[],
  onProgress?: (done: number, total: number) => void,
  isCancelled?: () => boolean,
): Promise<ApplyResult> {
  const result: ApplyResult = { done: [], failed: [], notSent: [] }
  let aborted = false
  for (const [index, action] of actions.entries()) {
    if (aborted || isCancelled?.()) { result.notSent.push(action.local_id); continue }
    onProgress?.(index, actions.length)
    try {
      await api.post('/filamentdb/contributions/submit', {
        type,
        local_id: action.local_id,
        action: action.action,
        match_id: action.match_id,
        shown_matches: action.shown_matches,
        ...(action.adopt_fields?.length ? { adopt_fields: action.adopt_fields } : {}),
      })
      result.done.push(action.local_id)
    } catch (error) {
      result.failed.push({ local_id: action.local_id, message: contribErrorMessage(error) })
      if (error instanceof ApiError && (error.code === 'daily_limit_reached' || error.code === 'filamentdb_token_invalid' || error.code === 'filamentdb_rate_limited')) aborted = true
    }
  }
  return result
}

const e = escapeHtml

/** Lokale Seite des Vergleichs: Schlüssel der Bulk-Antwort auf die gemeinsamen Vergleichsfelder abbilden. */
function localCompareValues(type: BulkMatchType, local: BulkMatchItem['local']): Record<string, unknown> {
  if (type === 'manufacturer') return { name: local?.manufacturer }
  return {
    manufacturer: local?.manufacturer,
    material: local?.material,
    designation: local?.name,
    color_name: local?.color_name,
    hex_color: local?.color_hex,
    diameter_mm: local?.diameter_mm,
    density_g_cm3: local?.density_g_cm3,
    nominal_weight_g: local?.nominal_weight_g,
    temp_nozzle_min: local?.temp_nozzle_min,
    temp_nozzle_max: local?.temp_nozzle_max,
    temp_bed: local?.temp_bed,
    color_mode: local?.color_mode,
  }
}

/** Vergleichstabelle DB-Eintrag gegen lokales Objekt (gemeinsames Modul); alle Werte escaped, fehlende als „–“. */
export function renderDetails(
  type: BulkMatchType,
  item: BulkMatchItem,
  match: ContribMatch,
  remote?: Record<string, unknown>,
): string {
  const score = match.score == null ? '–' : `${Math.round(match.score * 100)} %`
  return renderCompareTable(
    buildCompareRows(type, match, remote, localCompareValues(type, item.local)),
    [{ label: t('fdbContrib.compare.field.score'), remote: score }],
  )
}

function detailsBlock(item: BulkMatchItem, match: ContribMatch): string {
  return renderCompareBox('data-bm-details', `${item.local_id}:${Number(match.id)}`)
}

function sectionHeader(category: BulkCategory, count: number, selectable: boolean): string {
  const tools = selectable
    ? `<span class="fdb-bm-tools"><button type="button" class="fm-btn fm-btn-fdb fm-btn-sm" data-bm-all="${category}">${e(t('fdbContrib.bulkMatchSelectAll'))}</button> <button type="button" class="fm-btn fm-btn-fdb fm-btn-sm" data-bm-nothing="${category}">${e(t('fdbContrib.bulkMatchSelectNone'))}</button></span>`
    : ''
  return `<div class="fdb-bm-head"><h3>${e(t(`fdbContrib.bulkMatch.${category}`, { count }))}</h3>${tools}</div><p class="fm-field-hint">${e(t(`fdbContrib.bulkMatch.${category}Hint`))}</p>`
}

function renderRow(item: BulkMatchItem, selection: BulkSelection): string {
  const reject = item.category === 'suggested'
    ? ` <button type="button" class="fm-btn fm-btn-outline fm-btn-sm" data-bm-dismiss="${item.local_id}">${e(t('fdbContrib.bulkMatch.dismiss'))}</button>`
    : ''
  const checked = selection.checked.has(item.local_id) ? ' checked' : ''
  const name = `bm-choice-${item.local_id}`
  const current = selection.choice.get(item.local_id)
  const radios = sortMatches(item.matches).map(m => `<label class="fdb-bm-option"><input type="radio" name="${name}" value="${Number(m.id)}" data-bm-choice="${item.local_id}"${current === m.id ? ' checked' : ''}> <span>${e(m.label ?? `#${m.id}`)}</span> ${matchScoreBadge(m.score)}</label>${detailsBlock(item, m)}`).join('')
  const newOption = item.category === 'suggested'
    ? `<label class="fdb-bm-option"><input type="radio" name="${name}" value="new" data-bm-choice="${item.local_id}"${current === 'new' ? ' checked' : ''}> <span>${e(t('fdbContrib.bulkMatchNoneOfThese'))}</span></label>`
    : ''
  return `<li class="fdb-bm-row" data-bm-row="${item.local_id}"><label class="fdb-bm-name"><input type="checkbox" data-bm-check="${item.local_id}"${checked}> <strong>${e(item.label)}</strong></label>${reject}${radios || newOption ? `<div class="fdb-bm-options">${radios}${newOption}</div>` : ''}</li>`
}

function renderLinkedRow(item: BulkMatchItem): string {
  const match = item.matches.find(m => m.id === item.linked_remote_id) ?? item.matches[0]
  return `<li data-bm-linked="${item.local_id}">${e(item.label)}${match?.label ? ` <span class="fm-field-hint">→ ${e(match.label)}</span>` : ''} <button type="button" class="fm-btn fm-btn-outline fm-btn-sm" data-bm-unlink="${item.local_id}">${e(t('fdbContrib.bulkMatch.unlink'))}</button>${match ? detailsBlock(item, match) : ''}</li>`
}

export function renderResult(response: BulkCheckResponse, selection: BulkSelection, dismissed: Set<number> = new Set()): string {
  const groups = groupItems(response.items.filter(i => !dismissed.has(i.local_id)))
  const parts: string[] = []
  if (!response.total) return `<p class="fm-field-hint" role="status">${e(t('fdbContrib.bulkMatchNothing'))}</p>`
  if (groups.linked.length) {
    parts.push(`<section class="fdb-bm-section" data-bm-section="linked">${sectionHeader('linked', groups.linked.length, false)}<ul>${groups.linked.map(renderLinkedRow).join('')}</ul></section>`)
  }
  for (const category of ['suggested', 'none'] as const) {
    if (!groups[category].length) continue
    parts.push(`<section class="fdb-bm-section" data-bm-section="${category}">${sectionHeader(category, groups[category].length, true)}<ul class="fdb-bm-list">${groups[category].map(i => renderRow(i, selection)).join('')}</ul></section>`)
  }
  if (groups.blocked.length) {
    const rows = groups.blocked.map(i => `<li><strong>${e(i.label)}</strong>: <span class="fm-field-hint">${e(i.blockers.map(b => t(`fdbContrib.blockers.${b.code}`) === `fdbContrib.blockers.${b.code}` ? b.message : t(`fdbContrib.blockers.${b.code}`)).join('; '))}</span></li>`).join('')
    parts.push(`<section class="fdb-bm-section" data-bm-section="blocked">${sectionHeader('blocked', groups.blocked.length, false)}<ul>${rows}</ul></section>`)
  }
  return parts.join('')
}

export interface BulkMatchOptions {
  type: BulkMatchType
  onDone?: () => void
}

export async function openBulkMatchDialog(options: BulkMatchOptions): Promise<void> {
  const dialog = createDialog()
  dialog.classList.add('fdb-bulk-match')
  if (options.type === 'manufacturer') dialog.dataset.handbook = 'manufacturerBulkMatch'
  const body = dialog.querySelector('[data-fdb-body]') as HTMLElement
  const submit = dialog.querySelector('[data-fdb-submit]') as HTMLButtonElement
  const closeButton = dialog.querySelector('[data-dialog-close]') as HTMLButtonElement
  ;(dialog.querySelector('#fdb-contrib-title') as HTMLElement).textContent = `${t('fdbContrib.bulkMatchTitle')}: ${t(`fdbContrib.types.${options.type}`)}`
  closeButton.textContent = t('fdbContrib.close')
  const controller = bindFormDialog(dialog)
  let changed = false
  let closed = false
  let running = 0
  let doneCalled = false
  let cancelRequested = false
  /** onDone genau einmal: erst wenn der Dialog zu ist und kein Lauf mehr aktiv ist. */
  function maybeDone() {
    if (closed && running === 0 && changed && !doneCalled) {
      doneCalled = true
      options.onDone?.()
    }
  }
  dialog.addEventListener('close', () => { closed = true; cancelRequested = true; maybeDone() })

  body.innerHTML = `<p class="fm-field-hint">${e(t('fdbContrib.bulkMatchIntro'))}</p>
    <label class="fdb-bm-auto"><input type="checkbox" data-bm-auto checked> ${e(t('fdbContrib.bulkMatchAutoLink'))}</label>`
  submit.textContent = t('fdbContrib.bulkMatchStart')
  submit.classList.remove('hidden')
  controller.open()

  let response: BulkCheckResponse | null = null
  let selection: BulkSelection = { checked: new Set(), choice: new Map() }
  const dismissed = new Set<number>()

  function updateApplyButton() {
    const count = response ? planApply(response.items, selection, dismissed, response.type).length : 0
    submit.textContent = t('fdbContrib.bulkMatchApply', { count })
    submit.disabled = count === 0
  }

  function showResult(notes = '') {
    if (!response) return
    if (response.counts.linked) changed = true
    if (closed) return
    body.innerHTML = `${notes}<p role="status"><strong>${e(t('fdbContrib.bulkMatchSummary', { ...response.counts, total: response.total }))}</strong></p>${renderResult(response, selection, dismissed)}`
    const actionable = response.counts.suggested + response.counts.none
    submit.classList.toggle('hidden', actionable === 0)
    submit.removeEventListener('click', onStart)
    submit.addEventListener('click', onApply)
    updateApplyButton()
  }

  async function onStart() {
    running++
    try { await startRun() } finally { running--; maybeDone() }
  }

  async function startRun() {
    const auto = (body.querySelector('[data-bm-auto]') as HTMLInputElement | null)?.checked ?? false
    submit.classList.add('hidden')
    cancelRequested = closed // neuer Lauf nach einem Abbruch
    const showProgress = (done: number, total: number) => {
      if (closed) return
      const label = total ? t('fdbContrib.bulkMatch.progress', { done, total }) : t('fdbContrib.bulkMatchRunning')
      if (updateProgressBar(body, done, total, label)) return
      body.innerHTML = `${progressBarHtml(done, total, label)}
        <button type="button" class="fm-btn fm-btn-outline fm-btn-sm" data-bm-cancel>${e(t('fdbContrib.bulkMatch.cancel'))}</button>`
    }
    showProgress(0, 0)
    let run: BulkRunResult
    try {
      run = await runBulkCheck(options.type, auto, { isCancelled: () => cancelRequested, onProgress: showProgress })
    } catch (error) {
      if (closed) return
      body.innerHTML = `<div class="fm-alert-error" role="alert">${e(contribErrorMessage(error))}</div>`
      submit.classList.remove('hidden')
      return
    }
    if (run.cancelled && !run.checked) {
      if (closed) return
      body.innerHTML = `<p class="fm-field-hint" role="status">${e(t('fdbContrib.bulkMatch.cancelled'))}</p>`
      submit.classList.remove('hidden')
      return
    }
    if (!run.candidateTotal) {
      if (closed) return
      body.innerHTML = `<p class="fm-field-hint" role="status">${e(t('fdbContrib.bulkMatch.allLinked'))}</p>`
      return
    }
    response = run.response
    selection = defaultSelection(response.items)
    const notes: string[] = []
    if (run.error) notes.push(`<div class="fm-alert-error" role="alert">${e(t('fdbContrib.bulkMatch.failed', { message: contribErrorMessage(run.error) }))}</div>`)
    if (run.incomplete) notes.push(`<div class="fm-alert-info" role="status">${e(t('fdbContrib.bulkMatch.incomplete', { done: run.checked, total: run.candidateTotal }))}</div>`)
    showResult(notes.join(''))
  }

  async function onApply() {
    running++
    try { await applyRun() } finally { running--; maybeDone() }
  }

  async function applyRun() {
    if (!response) return
    const actions = planApply(response.items, selection, dismissed, response.type)
    if (!actions.length) return
    submit.classList.add('hidden')
    const progress = (done: number, total: number) => {
      if (closed) return
      const label = t('fdbContrib.bulkMatchProgress', { done, total })
      if (!updateProgressBar(body, done, total, label)) body.innerHTML = progressBarHtml(done, total, label)
    }
    progress(0, actions.length)
    const result = await runApply(options.type, actions, progress, () => closed)
    if (result.done.length) changed = true
    if (closed) return
    const labels = new Map(response.items.map(i => [i.local_id, i.label]))
    const name = (id: number) => e(labels.get(id) ?? `#${id}`)
    const lines = (list: string[]) => `<ul>${list.map(x => `<li>${x}</li>`).join('')}</ul>`
    body.innerHTML = `<p role="status"><strong>${e(t('fdbContrib.bulkMatchDone', { done: result.done.length, failed: result.failed.length + result.notSent.length }))}</strong></p>`
      + (result.failed.length ? `<div class="fm-alert-error" role="alert">${lines(result.failed.map(f => `${name(f.local_id)}: ${e(f.message)}`))}</div>` : '')
      + (result.notSent.length ? `<p class="fm-field-hint">${e(t('fdbContrib.bulkNotSent'))}</p>${lines(result.notSent.map(name))}` : '')
  }

  submit.addEventListener('click', onStart)

  bindCompare(body, 'data-bm-details', box => {
    if (!response) return null
    const [localId, matchId] = (box.getAttribute('data-bm-details') ?? '').split(':').map(Number)
    const item = response.items.find(i => i.local_id === localId)
    const match = item?.matches.find(m => m.id === matchId)
    if (!item || !match) return null
    // Übernehmen nur dort, wo verknüpft werden kann: Filament-Vorschläge, nicht bereits verknüpfte Zeilen.
    let adopt: Set<string> | undefined
    if (response.type === 'filament' && item.category === 'suggested') {
      selection.adopt ??= new Map()
      const key = adoptKey(localId, matchId)
      adopt = selection.adopt.get(key) ?? new Set<string>()
      selection.adopt.set(key, adopt)
    }
    return {
      type: response.type,
      match,
      adopt,
      local: localCompareValues(response.type, item.local),
      extra: [{ label: t('fdbContrib.compare.field.score'), remote: match.score == null ? '–' : `${Math.round(match.score * 100)} %` }],
    }
  })

  body.addEventListener('click', async event => {
    const target = event.target as HTMLElement
    const dismiss = target.closest<HTMLElement>('[data-bm-dismiss]')
    if (dismiss && response) {
      const id = Number(dismiss.dataset.bmDismiss)
      dismissed.add(id)
      selection.checked.delete(id)
      showResult()
      return
    }
    const unlink = target.closest<HTMLButtonElement>('[data-bm-unlink]')
    if (unlink && response) {
      const id = Number(unlink.dataset.bmUnlink)
      const item = response.items.find(i => i.local_id === id)
      if (!item) return
      unlink.disabled = true
      try {
        await api.post('/filamentdb/contributions/unlink', { type: response.type, local_id: id })
      } catch (error) {
        unlink.disabled = false
        showResult(`<div class="fm-alert-error" role="alert">${e(contribErrorMessage(error))}</div>`)
        return
      }
      applyUnlinked(response, selection, item)
      showResult()
      return
    }
    if (target.closest('[data-bm-cancel]')) {
      cancelRequested = true
      const cancel = body.querySelector<HTMLButtonElement>('[data-bm-cancel]')
      if (cancel) cancel.disabled = true
      return
    }
    const all = target.closest<HTMLElement>('[data-bm-all]')
    const none = target.closest<HTMLElement>('[data-bm-nothing]')
    const button = all ?? none
    if (!button || !response) return
    const category = (all?.dataset.bmAll ?? none?.dataset.bmNothing) as BulkCategory
    for (const item of response.items.filter(i => i.category === category)) {
      if (all) selection.checked.add(item.local_id)
      else selection.checked.delete(item.local_id)
      const box = body.querySelector<HTMLInputElement>(`[data-bm-check="${item.local_id}"]`)
      if (box) box.checked = Boolean(all)
    }
    updateApplyButton()
  })
  body.addEventListener('change', event => {
    const target = event.target as HTMLInputElement
    if (target.dataset.bmCheck) {
      const id = Number(target.dataset.bmCheck)
      if (target.checked) selection.checked.add(id)
      else selection.checked.delete(id)
    } else if (target.dataset.bmChoice) {
      const id = Number(target.dataset.bmChoice)
      selection.choice.set(id, target.value === 'new' ? 'new' : Number(target.value))
      selection.checked.add(id)
      const box = body.querySelector<HTMLInputElement>(`[data-bm-check="${id}"]`)
      if (box) box.checked = true
    } else return
    updateApplyButton()
  })
}
