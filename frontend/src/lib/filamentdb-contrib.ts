/**
 * Beiträge an die FilaMan-DB: Status, Vorschau-Dialog, Fehlertexte.
 * Gegenstück: backend/app/api/v1/filamentdb_contributions.py
 */

import { ApiError, api } from './api'
import { getMe, hasPermission } from './auth'
import { escapeHtml } from './extra-fields'
import { FILAMENTDB_SITE_URL } from './filamentdb-lookup'
import { ADOPTABLE_FILAMENT_FIELDS, bindCompare, renderCompareBox, renderMatchInfo } from './filamentdb-match-compare'
import { bindFormDialog } from './form-dialog'
import { t } from './i18n'

export type ContribType = 'manufacturer' | 'filament' | 'printer_model' | 'print_profile'

export interface ContribRef {
  id: number
  entity_type: ContribType
  local_id: number
  label: string | null
  /** Local object to link to; null when it no longer exists. */
  target?: { type: 'manufacturer' | 'filament' | 'printer'; id: number } | null
  status: string
  changed?: boolean
  no_changes?: boolean
  depends_on?: { entity_type: ContribType; local_id: number; label: string | null; status: string } | null
  remote_entity_id?: number | null
  last_error?: string | null
  last_checked_at?: string | null
  created_by?: number | null
  created_by_name?: string | null
}

export interface ContribMatch {
  type: string
  id: number
  label?: string
  score?: number
  /** Zusatzfelder aus /contribute/check (einfache Werte), z. B. Hersteller, Material, Farbe. */
  details?: Record<string, string | number>
}

export interface ContribPreview {
  type: ContribType
  local_id: number
  mode: 'create' | 'edit' | 'update'
  payload: Record<string, unknown>
  display?: Record<string, string>
  matches: ContribMatch[]
  blockers: { code: string; message: string; field?: string; min?: number; max?: number; profile_id?: number; filament_id?: number; printer_id?: number }[]
  dependencies: { type: ContribType; local_id: number; label: string }[]
}

export interface ContribContext {
  /** Nutzer hat das Recht filamentdb:contribute (unabhängig von Plugin und Token). */
  hasPermission: boolean
  /** ID des angemeldeten Nutzers (für nutzerbezogene Merker), sonst null. */
  userId: number | null
  /** Plugin aktiv, Token gespeichert und Recht filamentdb:contribute. */
  canContribute: boolean
  pluginActive: boolean
  tokenSaved: boolean
  /** Recht ist da, aber es fehlt ein Token: Hinweisbox mit Registrierungs-Link zeigen. */
  needsToken: boolean
}

let contextPromise: Promise<ContribContext> | null = null
let contextGeneration = 0

export function resetContribContext() {
  contextGeneration++
  contextPromise = null
}

// Client-Navigation (ClientRouter) laedt das Modul nicht neu: ohne Reset bliebe der Kontext
// (z. B. canContribute=false vor dem Token-Speichern) bis zum manuellen Neuladen stehen.
if (typeof document !== 'undefined') {
  document.addEventListener('astro:after-swap', resetContribContext)
}

export function loadContribContext(): Promise<ContribContext> {
  if (contextPromise) return contextPromise
  const generation = contextGeneration
  let failed = false
  const promise = (async () => {
    const none: ContribContext = { hasPermission: false, userId: null, canContribute: false, pluginActive: false, tokenSaved: false, needsToken: false }
    try {
      const user = await getMe()
      if (!user) return none
      if (!hasPermission(user, 'filamentdb:contribute')) return { ...none, userId: user.id }
      const status = await api.get<{ plugin_active: boolean; token_saved: boolean }>('/filamentdb/contributions/status')
      return {
        hasPermission: true,
        userId: user.id,
        pluginActive: status.plugin_active,
        tokenSaved: status.token_saved,
        canContribute: status.plugin_active && status.token_saved,
        needsToken: status.plugin_active && !status.token_saved,
      }
    } catch {
      // Fehler (Netz, 5xx) nicht dauerhaft als „kein Zugriff“ merken: nächster Aufruf versucht es neu.
      failed = true
      return none
    }
  })()
  contextPromise = promise
  void promise.then(() => {
    if (failed && contextPromise === promise && generation === contextGeneration) contextPromise = null
  })
  return promise
}

export function statusText(entry: Pick<ContribRef, 'status' | 'depends_on'>): string {
  if (entry.status === 'waiting') {
    const type = entry.depends_on?.entity_type
    return t(`fdbContrib.waitingFor.${type ?? 'generic'}`)
  }
  return t(`fdbContrib.status.${entry.status}`)
}

const STATUS_ICONS = { success: '✓', error: '✕', warning: '…' } as const

let tooltipInstalled = false

/** Ein gemeinsamer Tooltip fuer `.fdb-status`/`.fdb-link-none`/`.fm-btn` mit data-tooltip: erscheint sofort beim Hover/Fokus. */
export function ensureFdbTooltip(): void {
  if (tooltipInstalled || typeof document === 'undefined') return
  tooltipInstalled = true
  const selector = '.fdb-status[data-tooltip], .fdb-link-none[data-tooltip], .fdb-lock[data-tooltip], .fm-btn[data-tooltip]'
  let tip: HTMLDivElement | null = null
  let owner: HTMLElement | null = null
  const hide = () => {
    if (tip) tip.hidden = true
    owner?.removeAttribute('aria-describedby')
    owner = null
  }
  const show = (target: Element | null) => {
    const el = target instanceof Element ? target.closest<HTMLElement>(selector) : null
    if (!el) return hide()
    if (owner && owner !== el) owner.removeAttribute('aria-describedby')
    // Nach Astro-Navigation ersetzt der neue body das alte Tooltip-Element.
    if (!tip || !tip.isConnected) {
      tip = document.createElement('div')
      tip.className = 'fdb-tooltip'
      tip.id = 'fdb-tooltip'
      tip.setAttribute('role', 'tooltip')
    }
    // Modale <dialog> liegen im Top-Layer: dort einhaengen, sonst verschwindet der Tooltip dahinter.
    const host = el.closest('dialog') ?? document.body
    if (tip.parentElement !== host) host.appendChild(tip)
    tip.toggleAttribute('data-wide', el.classList.contains('fm-btn'))
    tip.textContent = el.dataset.tooltip ?? ''
    tip.hidden = false
    owner = el
    el.setAttribute('aria-describedby', tip.id)
    const rect = el.getBoundingClientRect()
    const half = Math.min(tip.offsetWidth, window.innerWidth - 16) / 2
    const x = Math.max(8 + half, Math.min(window.innerWidth - 8 - half, rect.left + rect.width / 2))
    const below = rect.top - tip.offsetHeight - 8 < 0
    tip.toggleAttribute('data-below', below)
    tip.style.left = `${x}px`
    tip.style.top = `${below ? rect.bottom + 8 : rect.top - 8}px`
  }
  document.addEventListener('mouseover', (event) => show(event.target as Element))
  document.addEventListener('mouseout', (event) => {
    const to = (event as MouseEvent).relatedTarget
    if (!(to instanceof Element) || !to.closest(selector)) hide()
  })
  document.addEventListener('focusin', (event) => show(event.target as Element))
  document.addEventListener('focusout', hide)
  document.addEventListener('keydown', (event) => { if (event.key === 'Escape') hide() })
  document.addEventListener('astro:before-swap', hide)
  window.addEventListener('scroll', hide, true)
}

/** Statuspille; mit `compact` nur ein Symbol (Text als sofortiger Tooltip und für Screenreader). */
export function statusBadge(entry: Pick<ContribRef, 'status' | 'depends_on'>, options: { compact?: boolean } = {}): string {
  const tone = ['approved', 'published', 'linked'].includes(entry.status)
    ? 'success'
    : ['rejected', 'error'].includes(entry.status) ? 'error' : 'warning'
  const text = escapeHtml(statusText(entry))
  if (options.compact) {
    ensureFdbTooltip()
    return `<span class="fdb-status fdb-status-icon fdb-status-${tone}" data-fdb-status="${escapeHtml(entry.status)}" data-tooltip="${text}" aria-label="${text}" role="img">${STATUS_ICONS[tone]}</span>`
  }
  return `<span class="fdb-status fdb-status-${tone}" data-fdb-status="${escapeHtml(entry.status)}">${text}</span>`
}

export type FdbFilterValue = 'linked' | 'unlinked' | 'pending' | 'rejected' | 'link_issue' | 'protected'

/** Verknüpft = positive filamentdb_id (Zahl oder Zahl als Text, wie auf der Detailseite). */
export function isFdbLinked(customFields: Record<string, unknown> | null | undefined): boolean {
  const id = Number(customFields?.filamentdb_id)
  return Number.isFinite(id) && id > 0
}

export type Protection = 'data' | 'all' | 'own' | 'inherited' | null

interface ProtectionFields {
  fdb_protected?: unknown
  fdb_protect_filaments?: unknown
  fdb_protected_by_manufacturer?: unknown
}

/** Schutzstufe vor dem FilaMan-DB-Abgleich; fehlende Felder gelten als ungeschuetzt. */
export function protectionOf(type: ContribType, record: object | null | undefined): Protection {
  if (!record) return null
  const r = record as ProtectionFields
  if (type === 'manufacturer') return r.fdb_protected === true ? (r.fdb_protect_filaments === true ? 'all' : 'data') : null
  if (r.fdb_protected === true) return 'own'
  return r.fdb_protected_by_manufacturer === true ? 'inherited' : null
}

export function fdbFilterValues(customFields: Record<string, unknown> | null | undefined, issue?: LinkIssue | null, protection?: Protection): FdbFilterValue[] {
  const values: FdbFilterValue[] = isFdbLinked(customFields) ? (issue ? ['linked', 'link_issue'] : ['linked']) : ['unlinked']
  if (protection) values.push('protected')
  return values
}

export type LinkIssueReason = 'missing' | 'inactive' | 'merge_conflict'
export interface LinkIssue { local_id: number; fdb_id: number; reason: LinkIssueReason }
export interface LinkIssues { manufacturer: Map<number, LinkIssue>; filament: Map<number, LinkIssue> }

/** Verknuepfungen, deren FilaMan-DB-ID fehlt/inaktiv/zusammengefuehrt ist. null: Endpunkt fehlt, schlaegt fehl oder meldet "nicht verfuegbar" (dann Verhalten wie bisher). */
export async function fetchLinkIssues(): Promise<LinkIssues | null> {
  try {
    const data = await api.get<{ available?: boolean; manufacturers?: LinkIssue[]; filaments?: LinkIssue[] }>('/filamentdb/link-issues')
    if (!data || data.available === false) return null
    const toMap = (items?: LinkIssue[]) => new Map((items ?? []).filter(i => i && Number.isFinite(Number(i.local_id))).map(i => [Number(i.local_id), i]))
    return { manufacturer: toMap(data.manufacturers), filament: toMap(data.filaments) }
  } catch {
    return null
  }
}

export function linkIssueText(issue: LinkIssue): string {
  return t(`fdbContrib.linkIssue.${issue.reason}`, { id: String(issue.fdb_id) })
}

/** Hinweisbox zu einer kaputten Verknuepfung; mit canUnlink zusaetzlich der Knopf "Verknuepfung trennen". */
export function linkIssueNoticeHtml(issue: LinkIssue, canUnlink = false): string {
  const e = escapeHtml
  const unlink = canUnlink
    ? `<p><button type="button" class="fm-btn fm-btn-fdb fm-btn-sm" data-fdb-issue-unlink>${e(t('fdbContrib.linkIssue.unlink'))}</button></p>`
    : ''
  return `<div class="fm-alert-warning" role="status" data-fdb-link-issue-notice="${e(issue.reason)}"><p>${e(linkIssueText(issue))}</p><p class="fm-field-hint">${e(t('fdbContrib.linkIssue.relinkHint'))}</p>${unlink}<p class="fm-field-hint" data-fdb-issue-error role="alert"></p></div>`
}

/** Verdrahtet "Verknuepfung trennen" in einer Hinweisbox (POST /filamentdb/contributions/unlink). */
export function bindLinkIssueNotice(root: HTMLElement, type: ContribType, localId: number, onUnlinked: () => void): void {
  const button = root.querySelector<HTMLButtonElement>('[data-fdb-issue-unlink]')
  button?.addEventListener('click', async () => {
    button.disabled = true
    const error = root.querySelector<HTMLElement>('[data-fdb-issue-error]')
    if (error) error.textContent = ''
    try {
      await api.post('/filamentdb/contributions/unlink', { type, local_id: localId })
      onUnlinked()
    } catch {
      button.disabled = false
      if (error) error.textContent = t('fdbContrib.linkIssue.unlinkFailed')
    }
  })
}

/** Beim Senden relevant: fehlende/inaktive Ziel-ID blockiert den Knopf. */
export function linkIssueBlocksSend(issue?: LinkIssue | null): boolean {
  return !!issue && (issue.reason === 'missing' || issue.reason === 'inactive')
}

/** Werte des Einreichungs-Spaltenfilters: Prüf-/Ablehnungsstatus des Beitrags (leer ohne Einreichung). */
export function fdbContribFilterValues(contribStatus?: string | null): FdbFilterValue[] {
  const values: FdbFilterValue[] = []
  if (contribStatus && ['pending', 'waiting'].includes(contribStatus)) values.push('pending')
  if (contribStatus && ['rejected', 'error'].includes(contribStatus)) values.push('rejected')
  return values
}

/** Einreichungsspalte der Listen: Statuspille des eigenen Beitrags, ohne Einreichung gedämpfter Strich. */
export function fdbContribCell(entry?: Pick<ContribRef, 'status' | 'depends_on'> | null): string {
  if (entry) return statusBadge(entry)
  const text = escapeHtml(t('fdbContrib.notSubmitted'))
  return `<span class="fdb-link-none" data-fdb-submitted="false" aria-label="${text}">–</span>`
}

/** Verknüpfungsspalte der Listen: grünes Häkchen bei positiver filamentdb_id, sonst gedämpfter Strich. */
const LOCK_SVG = '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true" focusable="false"><path fill="currentColor" d="M8 1a3 3 0 0 0-3 3v2H4a1 1 0 0 0-1 1v7a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1V7a1 1 0 0 0-1-1h-1V4a3 3 0 0 0-3-3Zm-1.5 3a1.5 1.5 0 0 1 3 0v2h-3V4Z"/></svg>'

/** Kleines Schloss fuer geschuetzte Eintraege; Tooltip nennt die Stufe. */
export function protectionLockHtml(protection: Protection): string {
  if (!protection) return ''
  ensureFdbTooltip()
  const text = escapeHtml(t(`fdbContrib.protection.${protection}`))
  return `<span class="fdb-lock" data-fdb-protected="${protection}" data-tooltip="${text}" aria-label="${text}" role="img">${LOCK_SVG}</span>`
}

/** Verknuepfungsspalte plus Schloss (geschuetzt) im Wrapper. */
export function fdbLinkCell(customFields: Record<string, unknown> | null | undefined, issue?: LinkIssue | null, protection?: Protection): string {
  const cell = fdbLinkCellBase(customFields, issue)
  return protection ? `<span class="fdb-link-wrap">${cell}${protectionLockHtml(protection)}</span>` : cell
}

function fdbLinkCellBase(customFields: Record<string, unknown> | null | undefined, issue?: LinkIssue | null): string {
  ensureFdbTooltip()
  // Gilt nur fuer die gepruefte ID: nach Neuverknuepfung ist die alte Warnung hinfaellig.
  if (issue && isFdbLinked(customFields) && Number(customFields?.filamentdb_id) === Number(issue.fdb_id)) {
    const text = escapeHtml(linkIssueText(issue))
    return `<span class="fdb-status fdb-status-icon fdb-status-warning" data-fdb-linked="true" data-fdb-link-issue="${escapeHtml(issue.reason)}" data-tooltip="${text}" aria-label="${text}" role="img">!</span>`
  }
  if (isFdbLinked(customFields)) {
    const text = escapeHtml(t('fdbContrib.linkedYes'))
    return `<span class="fdb-status fdb-status-icon fdb-status-success" data-fdb-linked="true" data-tooltip="${text}" aria-label="${text}" role="img">${STATUS_ICONS.success}</span>`
  }
  const text = escapeHtml(t('fdbContrib.linkedNo'))
  return `<span class="fdb-link-none" data-fdb-linked="false" data-tooltip="${text}" aria-label="${text}" role="img">–</span>`
}

export type SendButtonMode = 'send' | 'update' | null

/** Welcher Senden-Knopf zu einem Beitrag passt (null: nur die Statuspille). */
export function sendButtonMode(entry?: Pick<ContribRef, 'status' | 'changed'> | null): SendButtonMode {
  if (!entry || ['rejected', 'changes_requested', 'error', 'draft'].includes(entry.status)) return 'send'
  if (['waiting', 'pending', 'approved', 'published', 'linked'].includes(entry.status) && entry.changed) return 'update'
  return null
}

/**
 * Senden-Knopf einer Listenzeile. Verknuepfte Hersteller/Filamente koennen nach eigener Aenderung als
 * Update gesendet werden; verknuepfte Druckermodelle nie.
 */
export function rowSendMode(
  type: ContribType,
  customFields: Record<string, unknown> | null | undefined,
  entry?: Pick<ContribRef, 'status' | 'changed'> | null,
  issue?: LinkIssue | null,
  protection?: Protection,
): SendButtonMode {
  if (!isFdbLinked(customFields)) return sendButtonMode(entry)
  if (protection) return null
  if (linkIssueBlocksSend(issue)) return null
  if (type === 'printer_model') return null
  if (type === 'manufacturer') {
    if (!entry) return null
    if (['rejected', 'changes_requested', 'error', 'draft'].includes(entry.status)) return 'update'
    return entry.changed ? 'update' : null
  }
  return sendButtonMode(entry)
}

export function sendButtonLabel(mode: Exclude<SendButtonMode, null>): string {
  return t(mode === 'update' ? 'fdbContrib.sendUpdate' : 'fdbContrib.send')
}

export function noTokenNoticeHtml(): string {
  const link = `<a href="${FILAMENTDB_SITE_URL}" target="_blank" rel="noopener noreferrer">db.filaman.app</a>`
  const more = `<a href="/filamentdb" data-fdb-learn-more>${t('fdbConnect.learnMore')}</a>`
  return `<p class="fm-field-hint fm-db-hint" data-fdb-no-token>${t('fdbContrib.noToken', { link })} ${more}</p>`
}

export function contribErrorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    const key = `fdbContrib.errors.${error.code}`
    const field = error.detail?.field ? fieldLabel(String(error.detail.field)) : ''
    const min = error.detail?.min ?? ''
    const max = error.detail?.max ?? ''
    const range = error.code === 'validation_error' && max !== ''
      ? t('fdbContrib.errors.validation_range', { min: String(min === '' ? 0 : min), max: String(max) })
      : ''
    const text = t(key, { field, min: String(min), max: String(max), range })
    if (text !== key) return text
    const blocker = `fdbContrib.blockers.${error.code}`
    const blockerText = t(blocker)
    if (blockerText !== blocker) return blockerText
    if (error.message) return error.message
  }
  return error instanceof Error && error.message ? error.message : t('fdbContrib.errors.generic')
}

export async function fetchContributions(type?: ContribType, localId?: number): Promise<ContribRef[]> {
  const params = new URLSearchParams()
  if (type) params.set('entity_type', type)
  if (localId) params.set('local_id', String(localId))
  const query = params.toString()
  const data = await api.get<{ items: ContribRef[] }>(`/filamentdb/contributions${query ? `?${query}` : ''}`)
  return data.items
}

const REFRESH_KEY = 'fdbContribRefreshAt'
const REFRESH_MIN_INTERVAL_MS = 2 * 60 * 1000
const REFRESH_STATUSES = ['waiting', 'pending', 'changes_requested']

/**
 * Stößt höchstens alle 2 Minuten je Browser-Tab einen Abgleich an, wenn Beiträge
 * auf eine Entscheidung warten. Gibt true zurück, wenn abgeglichen wurde (dann neu laden).
 * Fehler werden still ignoriert; der Zeitstempel wird vorher gesetzt, es gibt keine Wiederholschleife.
 */
export async function refreshContributionsIfStale(entries: Pick<ContribRef, 'status'>[]): Promise<boolean> {
  if (!entries.some(entry => REFRESH_STATUSES.includes(entry.status))) return false
  const now = Date.now()
  try {
    const last = Number(sessionStorage.getItem(REFRESH_KEY) ?? 0)
    if (last && now - last < REFRESH_MIN_INTERVAL_MS) return false
    sessionStorage.setItem(REFRESH_KEY, String(now))
  } catch { /* ohne sessionStorage nicht abgleichen, sonst gäbe es keine Drosselung */ return false }
  try {
    await api.post('/filamentdb/contributions/refresh')
    return true
  } catch {
    return false
  }
}

/** Beiträge laden und bei Bedarf einmal abgleichen und neu laden. */
export async function fetchContributionsFresh(type?: ContribType, localId?: number): Promise<ContribRef[]> {
  const items = await fetchContributions(type, localId)
  if (await refreshContributionsIfStale(items)) {
    try { return await fetchContributions(type, localId) } catch { return items }
  }
  return items
}

/** Farbfelder fuer hex_color/colors der Vorschau; nur streng validierte Hex-Werte. */
export function payloadSwatches(key: string, value: unknown): string {
  const raw = key === 'hex_color' ? [value] : key === 'colors' && Array.isArray(value) ? value.map(item => (item as Record<string, unknown> | null)?.hex_code) : []
  return raw
    .map(v => String(v ?? '').replace(/^#/, ''))
    .filter(v => /^[0-9a-f]{6}$/i.test(v))
    .map(v => `<span class="fdb-swatch" style="background:#${v}" aria-hidden="true"></span>`)
    .join('')
}

export function formatPayloadValue(value: unknown): string {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'boolean') return t(value ? 'fdbContrib.yes' : 'fdbContrib.no')
  if (Array.isArray(value)) {
    return value.map(item => {
      if (!item || typeof item !== 'object') return String(item)
      const { color_name: name, hex_code: hex } = item as Record<string, unknown>
      const bare = (v: unknown) => String(v ?? '').replace(/^#/, '').toLowerCase()
      const showName = name && bare(name) !== bare(hex)
      return [showName ? name : null, hex].filter(Boolean).join(' ')
    }).join(', ')
  }
  return String(value)
}

function fieldLabel(key: string): string {
  for (const candidate of [`fdbContrib.fields.${key}`, `printProfiles.fields.${key}`]) {
    const text = t(candidate)
    if (text !== candidate) return text
  }
  return key
}

export function blockerText(b: ContribPreview['blockers'][number]): string {
  const key = `fdbContrib.blockers.${b.code}`
  let text = t(key) === key ? b.message : t(key)
  if (b.code === 'implausible_value') text = `${text}: ${fieldLabel(String(b.field ?? ''))} (${b.min} – ${b.max})`
  return text
}

/** Links zur Stelle, an der ein Blocker behoben wird (Profil bzw. Drucker bearbeiten). */
export function blockerLinks(b: ContribPreview['blockers'][number]): { href: string; labelKey: string }[] {
  if (b.code !== 'printer_model_missing') return []
  const links: { href: string; labelKey: string }[] = []
  if (b.profile_id && b.filament_id) links.push({ href: `/filaments/${b.filament_id}#print-profiles`, labelKey: 'fdbContrib.blockerLinks.editProfile' })
  if (b.printer_id) links.push({ href: `/printers?edit=${b.printer_id}`, labelKey: 'fdbContrib.blockerLinks.editPrinter' })
  return links
}

/** Prozent-Badge: ab 90 % kräftig grün, sonst neutral. */
export function matchScoreBadge(score: number | undefined): string {
  if (score == null) return ''
  const pct = Math.round(score * 100)
  const strong = pct >= 90
  return `<span class="fdb-score ${strong ? 'fdb-score-strong' : 'fdb-score-weak'}" data-fdb-score="${pct}">${escapeHtml(t('fdbContrib.matchScore', { score: pct }))}</span>`
}

/** Eigene Werte (Beitrags-Payload) nach Vergleichsfeld; der Hersteller-/Materialname kommt aus `display`. */
export function localCompareValues(type: ContribType, payload: Record<string, unknown>, display?: Record<string, string>): Record<string, unknown> {
  if (type === 'manufacturer') return { name: payload.name, website: payload.website }
  return {
    ...payload,
    manufacturer: display?.manufacturer_id,
    material: display?.material_id ?? display?.new_material,
  }
}

/** Auffälliger Block „Ähnliche Einträge“: steht ganz oben, damit keine Duplikate gesendet werden. */
function renderMatchesBlock(matches: ContribMatch[], type: ContribType): string {
  const e = escapeHtml
  const comparable = type === 'filament' || type === 'manufacturer'
  const items = matches.map(m => {
    const link = `<button type="button" class="fm-btn fm-btn-fdb fm-btn-sm" data-fdb-link="${Number(m.id)}">${e(t('fdbContrib.thisIsIt'))}</button>`
    const info = comparable ? renderMatchInfo(type, m) : ''
    if (!comparable) return `<li class="fdb-match"><span class="fdb-match-label">${e(m.label ?? `#${m.id}`)} ${matchScoreBadge(m.score)}</span>${link}</li>`
    return `<li class="fdb-match fdb-match-stack"><span class="fdb-match-label">${e(m.label ?? `#${m.id}`)} ${matchScoreBadge(m.score)}</span>${info}${renderCompareBox('data-fdb-cmp', `${type}:${Number(m.id)}`, link)}</li>`
  }).join('')
  return `<div class="fdb-matches fdb-matches-alert" role="status"><div class="fdb-matches-head"><span class="fdb-matches-icon" aria-hidden="true">⚠</span><strong class="fdb-matches-title">${e(t('fdbContrib.matchesTitle'))}</strong></div><p class="fdb-matches-hint">${e(t('fdbContrib.matchesHint'))}</p><ul>${items}</ul></div>`
}

export function renderPreviewBody(preview: ContribPreview): string {
  const e = escapeHtml
  const parts: string[] = [`<p class="fm-field-hint">${e(t('fdbContrib.previewIntro'))}</p>`]
  if (preview.mode === 'edit') parts.push(`<p class="fm-field-hint">${e(t(preview.type === 'manufacturer' ? 'fdbContrib.noteEditManufacturer' : 'fdbContrib.noteEdit'))}</p>`)
  if (preview.mode === 'update') parts.push(`<p class="fm-field-hint">${e(t('fdbContrib.noteUpdate'))}</p>`)

  // "Schon verknüpft" ist kein Fehler, sondern ein Hinweis: nichts zu senden.
  const alreadyLinked = preview.blockers.some(b => b.code === 'already_linked')
  const noChanges = preview.blockers.some(b => b.code === 'no_changes')
  const realBlockers = preview.blockers.filter(b => b.code !== 'already_linked' && b.code !== 'no_changes')
  if (alreadyLinked) parts.push(`<div class="fm-alert-info" role="status">${e(t('fdbContrib.alreadyLinkedInfo'))}</div>`)
  if (noChanges) parts.push(`<div class="fm-alert-info" role="status" data-fdb-no-changes>${e(t('fdbContrib.blockers.no_changes'))}</div>`)
  if (realBlockers.length) {
    const items = realBlockers.map(b => {
      const links = blockerLinks(b).map(l => `<a href="${e(l.href)}">${e(t(l.labelKey))}</a>`).join(' · ')
      return `<li>${e(blockerText(b))}${links ? ` ${links}` : ''}</li>`
    }).join('')
    parts.push(`<div class="fm-alert-error" role="alert"><strong>${e(t('fdbContrib.blockersTitle'))}</strong><ul>${items}</ul></div>`)
  }

  if (preview.matches.length) parts.push(renderMatchesBlock(preview.matches, preview.type))

  if (preview.dependencies.length) {
    const items = preview.dependencies.map(d => `<li>${e(t(`fdbContrib.types.${d.type}`))}: ${e(d.label)}</li>`).join('')
    parts.push(`<div class="fdb-deps"><strong>${e(t('fdbContrib.dependenciesTitle'))}</strong><ul>${items}</ul><p class="fm-field-hint">${e(t('fdbContrib.dependenciesHint'))}</p></div>`)
  }

  const rows = Object.entries(preview.payload)
    .map(([key, value]) => {
      const name = preview.display?.[key]
      const label = name && t(`fdbContrib.displayFields.${key}`) !== `fdbContrib.displayFields.${key}` ? t(`fdbContrib.displayFields.${key}`) : fieldLabel(key)
      const shown = name ? name : formatPayloadValue(value)
      return `<div><dt>${e(label)}</dt><dd>${payloadSwatches(key, value)}${e(shown)}</dd></div>`
    }).join('')
  parts.push(rows ? `<dl class="fdb-payload">${rows}</dl>` : `<p class="fm-field-hint">${e(t('fdbContrib.noPayload'))}</p>`)
  return parts.join('')
}

/** Jedes Öffnen baut den Dialog neu auf, damit keine Klick-Handler doppelt hängen. */
export function createDialog(): HTMLDialogElement {
  document.getElementById('fdb-contrib-dialog')?.remove()
  const dialog = document.createElement('dialog')
  dialog.id = 'fdb-contrib-dialog'
  dialog.dataset.handbook = 'fdbSend'
  dialog.className = 'fm-form-dialog fm-form-dialog-wide'
  dialog.setAttribute('aria-labelledby', 'fdb-contrib-title')
  dialog.innerHTML = `
    <header class="fm-section-header fm-form-dialog-header"><h2 id="fdb-contrib-title"></h2></header>
    <div class="fm-section-body">
      <div data-fdb-body></div>
      <div class="fdb-actions">
        <button type="button" class="fm-btn fm-btn-outline" data-dialog-close></button>
        <button type="button" class="fm-btn fm-btn-fdb hidden" data-fdb-submit></button>
      </div>
    </div>`
  document.body.appendChild(dialog)
  return dialog
}

export interface ContributeDialogOptions {
  type: ContribType
  localId: number
  onDone?: (entry: ContribRef) => void
}

export async function isContributionSendable(type: ContribType, localId: number, signal?: AbortSignal): Promise<boolean | undefined> {
  const result = await api.post<{ sendable?: boolean }>('/filamentdb/contributions/sendable', { type, local_id: localId }, { signal })
  return result?.sendable
}

/** Vorschau öffnen, Treffer zum Verknüpfen zeigen und das Einreichen auslösen. */
export async function openContributeDialog(options: ContributeDialogOptions): Promise<void> {
  const dialog = createDialog()
  const body = dialog.querySelector('[data-fdb-body]') as HTMLElement
  const submitButton = dialog.querySelector('[data-fdb-submit]') as HTMLButtonElement
  const closeButton = dialog.querySelector('[data-dialog-close]') as HTMLButtonElement
  const heading = dialog.querySelector('#fdb-contrib-title') as HTMLElement
  const controller = bindFormDialog(dialog)
  heading.textContent = `${t('fdbContrib.title')}: ${t(`fdbContrib.types.${options.type}`)}`
  closeButton.textContent = t('fdbContrib.close')
  submitButton.classList.add('hidden')
  body.innerHTML = `<p class="fm-field-hint">${escapeHtml(t('fdbContrib.loading'))}</p>`
  controller.open()

  const submit = submitButton

  let preview: ContribPreview
  try {
    preview = await api.post<ContribPreview>('/filamentdb/contributions/preview', { type: options.type, local_id: options.localId })
  } catch (error) {
    body.innerHTML = `<div class="fm-alert-error" role="alert">${escapeHtml(contribErrorMessage(error))}</div>`
    return
  }
  body.innerHTML = renderPreviewBody(preview)
  const adoptions = new Map<number, Set<string>>()
  if (preview.type === 'filament' || preview.type === 'manufacturer') {
    const compareType = preview.type
    bindCompare(body, 'data-fdb-cmp', box => {
      const id = Number((box.getAttribute('data-fdb-cmp') ?? '').split(':')[1])
      const match = preview.matches.find(m => m.id === id)
      if (!match) return null
      // Felder übernehmen gibt es nur beim Verknüpfen von Filamenten.
      let adopt: Set<string> | undefined
      if (compareType === 'filament') {
        adopt = adoptions.get(id) ?? new Set<string>()
        adoptions.set(id, adopt)
      }
      return { type: compareType, match, adopt, local: localCompareValues(compareType, preview.payload, preview.display) }
    })
  }
  submit.textContent = t(preview.matches.length ? 'fdbContrib.submitAnyway' : 'fdbContrib.submit')
  submit.classList.toggle('hidden', preview.blockers.length > 0)
  const hint = preview.matches.length && !preview.blockers.length
    ? dialog.querySelector('.fdb-actions')?.insertAdjacentElement('beforebegin', Object.assign(document.createElement('p'), {
        className: 'fdb-submit-hint',
        textContent: t('fdbContrib.checkMatchesFirst'),
      }))
    : null

  async function send(action: 'submit' | 'link', matchId?: number) {
    const adoptFields = action === 'link' && options.type === 'filament' && matchId !== undefined
      ? [...(adoptions.get(matchId) ?? [])].filter(k => ADOPTABLE_FILAMENT_FIELDS.has(k))
      : []
    submit.disabled = true
    body.querySelectorAll('button').forEach(b => { (b as HTMLButtonElement).disabled = true })
    try {
      const entry = await api.post<ContribRef>('/filamentdb/contributions/submit', {
        type: options.type,
        local_id: options.localId,
        action,
        match_id: matchId,
        shown_matches: preview.matches.map(m => ({ type: m.type, id: m.id, score: m.score })),
        ...(adoptFields.length ? { adopt_fields: adoptFields } : {}),
      })
      const key = entry.no_changes ? 'no_changes' : entry.status === 'waiting' ? 'waiting' : entry.status === 'linked' ? 'linked' : entry.status === 'published' ? 'published' : 'pending'
      body.innerHTML = `<p role="status">${escapeHtml(t(`fdbContrib.result.${key}`))}</p><p>${statusBadge(entry)}</p>`
      submit.classList.add('hidden')
      hint?.remove()
      options.onDone?.(entry)
    } catch (error) {
      body.querySelectorAll('[data-fdb-send-error]').forEach(node => node.remove())
      body.insertAdjacentHTML('afterbegin', `<div class="fm-alert-error" data-fdb-send-error role="alert">${escapeHtml(contribErrorMessage(error))}</div>`)
      submit.disabled = false
      body.querySelectorAll('button').forEach(b => { (b as HTMLButtonElement).disabled = false })
    }
  }

  submit.addEventListener('click', () => void send('submit'))
  body.addEventListener('click', event => {
    const link = (event.target as HTMLElement).closest('[data-fdb-link]') as HTMLElement | null
    if (link) void send('link', Number(link.dataset.fdbLink))
  })
}

/**
 * Knopf + Status an einem Objekt. Der Knopf erscheint nur, wenn Plugin, Token
 * und Recht passen; fehlt nur der Token, kommt die Hinweisbox.
 */
export async function mountContributeControl(host: HTMLElement, type: ContribType, localId: number, options: { showNotice?: boolean; showIcon?: boolean; linkIssue?: LinkIssue | null; linked?: boolean; protected?: boolean; statusHost?: HTMLElement } = {}): Promise<void> {
  const context = await loadContribContext()
  const { statusHost } = options
  host.innerHTML = ''
  statusHost?.replaceChildren()
  if (context.needsToken && options.showNotice) {
    host.innerHTML = noTokenNoticeHtml()
    return
  }
  if (!context.canContribute) return
  let entries: ContribRef[] = []
  try { entries = await fetchContributionsFresh(type, localId) } catch { /* Status ist optional */ }
  const entry = entries[0]
  const baseMode = linkIssueBlocksSend(options.linkIssue) || (options.linked && options.protected) ? null : sendButtonMode(entry)
  // Verknuepfte Eintraege senden immer ein Update (Aenderungsvorschlag), auch ohne Beitragszeile.
  const mode: SendButtonMode = options.linked && baseMode === 'send' ? 'update' : baseMode
  const token = ++mountSeq.counter
  mountSeq.tokens.set(host, token)
  const stale = () => mountSeq.tokens.get(host) !== token || !host.isConnected
  const render = (withButton: boolean) => {
    const status = entry ? statusBadge(entry) : ''
    if (statusHost) statusHost.innerHTML = status
    const icon = options.showIcon ? '<svg aria-hidden="true"><use href="/icons.svg?v=6#icon-database-upload" /></svg>' : ''
    host.innerHTML = `${statusHost ? '' : status}${withButton && mode ? `<button type="button" class="fm-btn fm-btn-fdb fm-btn-sm" data-fdb-send>${icon}${escapeHtml(sendButtonLabel(mode))}</button>` : ''}`
    host.querySelector('[data-fdb-send]')?.addEventListener('click', () => {
      void openContributeDialog({ type, localId, onDone: () => void mountContributeControl(host, type, localId, options) })
    })
  }
  if (type === 'filament' && mode) {
    // Statuspille sofort, Knopf erst nach der Sendbar-Pruefung (Fehler: Knopf wie bisher).
    render(false)
    let sendable = true
    try { sendable = await isContributionSendable(type, localId) !== false } catch { /* Knopf wie bisher */ }
    if (stale()) return
    if (sendable) render(true)
    return
  }
  render(true)
}

const mountSeq = { counter: 0, tokens: new WeakMap<HTMLElement, number>() }
