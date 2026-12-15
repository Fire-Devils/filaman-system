import { api } from './api'
import { escapeHtml } from './extra-fields'

export const FIRMWARE_RELEASES_URL = 'https://github.com/Fire-Devils/FilaMan-System-ESP32/releases'

export interface ChangeEntry { type: string; text: string }
export interface FirmwareVersionNotes {
  version: string
  date: string | null
  changes: Record<string, ChangeEntry[]>
  body: string | null
}
export interface FirmwareChangelog { versions: FirmwareVersionNotes[]; stale: boolean }

type ChangelogLang = 'de' | 'en' | 'fr' | 'it' | 'es' | 'nl' | 'pl' | 'cs'
type TypeStyle = { icon: string; color: string } & Record<ChangelogLang, string>

const typeLabels: Record<string, TypeStyle> = {
  feature: { icon: '✦', color: 'var(--success-text, #22c55e)', de: 'Neu', en: 'New', fr: 'Nouveau', it: 'Nuovo', es: 'Nuevo', nl: 'Nieuw', pl: 'Nowe', cs: 'Nové' },
  fix: { icon: '✓', color: 'var(--info-text, #3b82f6)', de: 'Behoben', en: 'Fixed', fr: 'Corrigé', it: 'Corretto', es: 'Corregido', nl: 'Opgelost', pl: 'Naprawione', cs: 'Opraveno' },
  change: { icon: '↻', color: 'var(--warning-text, #f59e0b)', de: 'Geändert', en: 'Changed', fr: 'Modifié', it: 'Modificato', es: 'Cambiado', nl: 'Gewijzigd', pl: 'Zmienione', cs: 'Změněno' },
  breaking: { icon: '!', color: 'var(--error-text, #ef4444)', de: 'Breaking', en: 'Breaking', fr: 'Rupture', it: 'Incompatibile', es: 'Incompatible', nl: 'Brekend', pl: 'Niezgodne', cs: 'Nekompatibilní' },
  security: { icon: '⚠', color: 'var(--error-text, #ef4444)', de: 'Sicherheit', en: 'Security', fr: 'Sécurité', it: 'Sicurezza', es: 'Seguridad', nl: 'Beveiliging', pl: 'Bezpieczeństwo', cs: 'Zabezpečení' },
  improved: { icon: '↑', color: 'var(--accent, #6366f1)', de: 'Verbessert', en: 'Improved', fr: 'Amélioré', it: 'Migliorato', es: 'Mejorado', nl: 'Verbeterd', pl: 'Ulepszone', cs: 'Vylepšeno' },
  removed: { icon: '−', color: 'var(--text-muted, #6b7280)', de: 'Entfernt', en: 'Removed', fr: 'Supprimé', it: 'Rimosso', es: 'Eliminado', nl: 'Verwijderd', pl: 'Usunięte', cs: 'Odstraněno' },
  warning: { icon: '⚠', color: 'var(--warning-text, #f59e0b)', de: 'Hinweis', en: 'Notice', fr: 'Remarque', it: 'Avviso', es: 'Aviso', nl: 'Let op', pl: 'Uwaga', cs: 'Upozornění' },
}
// Synonyme, die in aelteren Changelog-Eintraegen vorkommen
typeLabels.added = typeLabels.feature
typeLabels.improvement = typeLabels.improved

export function typeStyle(type: string): TypeStyle {
  return Object.hasOwn(typeLabels, type) ? typeLabels[type] : typeLabels.change
}

export function typeLabel(type: string, lang: string): string {
  const style = typeStyle(type)
  return style[lang as ChangelogLang] || style.en
}

/** Language choice: requested language, then English, then German. */
export function pickChanges(changes: Record<string, ChangeEntry[]> | null | undefined, lang: string): ChangeEntry[] {
  const source = changes || {}
  for (const key of [lang, 'en', 'de']) {
    if (Object.hasOwn(source, key) && Array.isArray(source[key]) && source[key].length) return source[key]
  }
  return []
}

export function renderChangeRows(changes: ChangeEntry[], lang: string): string {
  return changes.map(change => {
    const style = typeStyle(change.type)
    return `<div style="display: flex; align-items: start; gap: 10px; padding: 4px 0;">
          <span style="color: ${style.color}; font-weight: 700; font-size: 1rem; line-height: 1.4; flex-shrink: 0;">${style.icon}</span>
          <span style="font-size: 0.75rem; font-weight: 600; color: ${style.color}; padding: 1px 6px; border-radius: 4px; background: color-mix(in srgb, ${style.color} 12%, transparent); flex-shrink: 0; line-height: 1.6;">${escapeHtml(typeLabel(change.type, lang))}</span>
          <span style="font-size: 0.85rem; line-height: 1.4;">${escapeHtml(change.text)}</span>
        </div>`
  }).join('')
}

export function hasNotes(version: FirmwareVersionNotes | undefined, lang: string): boolean {
  return !!version && (pickChanges(version.changes, lang).length > 0 || !!version.body)
}

/** Notes of one firmware version: structured rows, else the release body as escaped plain text. */
export function renderVersionNotes(version: FirmwareVersionNotes, lang: string): string {
  const changes = pickChanges(version.changes, lang)
  if (changes.length) return renderChangeRows(changes, lang)
  if (version.body) return `<div class="fm-changelog-body" style="white-space: pre-wrap; font-size: 0.85rem; line-height: 1.4;">${escapeHtml(version.body)}</div>`
  return ''
}

const VERSION_PARTS = /^v?(\d+)\.(\d+)\.(\d+)(.*)$/

export function compareVersions(a: string, b: string): number {
  const left = VERSION_PARTS.exec(a.trim())
  const right = VERSION_PARTS.exec(b.trim())
  if (!left || !right) return a.localeCompare(b)
  for (let i = 1; i <= 3; i++) {
    const diff = Number(left[i]) - Number(right[i])
    if (diff) return diff < 0 ? -1 : 1
  }
  // A pre-release (suffix) sorts below the release itself.
  if (!left[4] !== !right[4]) return left[4] ? -1 : 1
  return left[4] === right[4] ? 0 : left[4] < right[4] ? -1 : 1
}

/** Versions in (from, to], newest first. `from` null yields only the target version. */
export function versionsBetween<T extends { version: string }>(list: T[], from: string | null, to: string): T[] {
  return list
    .filter(item => from === null
      ? compareVersions(item.version, to) === 0
      : compareVersions(item.version, from) > 0 && compareVersions(item.version, to) <= 0)
    .sort((x, y) => compareVersions(y.version, x.version))
}

export async function loadFirmwareChangelog(version?: string, signal?: AbortSignal): Promise<FirmwareChangelog> {
  const query = version ? `?version=${encodeURIComponent(version)}` : ''
  return api.get<FirmwareChangelog>(`/admin/firmware/changelog${query}`, signal ? { signal } : undefined)
}

export interface FirmwareDevice { id: number; name: string; is_active: boolean; firmware_version: string | null }
export interface FirmwareNoticeGroup { from: string; to: string; names: string[]; ids: number[] }
export interface FirmwareNoticePlan {
  /** Versions to store right away (first sighting, downgrades). */
  silent: Record<string, string>
  /** Updated devices, grouped by identical from/to. */
  groups: FirmwareNoticeGroup[]
}

/** Compare reported device firmware with the versions seen before (map device id -> version). */
export function planFirmwareNotice(devices: FirmwareDevice[], seen: Record<string, string>): FirmwareNoticePlan {
  const silent: Record<string, string> = {}
  const groups = new Map<string, FirmwareNoticeGroup>()
  for (const device of devices) {
    const version = device.firmware_version
    if (!device.is_active || !version) continue
    const key = String(device.id)
    const previous = Object.hasOwn(seen, key) && typeof seen[key] === 'string' ? seen[key] : null
    if (previous === null) { silent[key] = version; continue }
    const order = compareVersions(version, previous)
    if (order < 0) silent[key] = version
    if (order <= 0) continue
    const groupKey = `${previous}\u0000${version}`
    const group = groups.get(groupKey) || { from: previous, to: version, names: [], ids: [] }
    group.names.push(device.name)
    group.ids.push(device.id)
    groups.set(groupKey, group)
  }
  return { silent, groups: [...groups.values()] }
}

export const FIRMWARE_SEEN_KEY = 'firmware-seen-versions'

export function readSeenVersions(): Record<string, string> {
  try {
    const parsed = JSON.parse(localStorage.getItem(FIRMWARE_SEEN_KEY) || '{}')
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {}
    return Object.fromEntries(Object.entries(parsed).filter(([, value]) => typeof value === 'string')) as Record<string, string>
  } catch { return {} }
}

export function writeSeenVersions(updates: Record<string, string>): void {
  if (!Object.keys(updates).length) return
  try { localStorage.setItem(FIRMWARE_SEEN_KEY, JSON.stringify({ ...readSeenVersions(), ...updates })) } catch { /* storage unavailable */ }
}

export interface UpdateInfo { installed: string; latest: string }

/** Upstream versions in (installed, latest], newest first. */
export function newerVersions<T extends { version: string }>(list: T[], installed: string, latest: string): T[] {
  return list
    .filter(item => compareVersions(item.version, installed) > 0 && compareVersions(item.version, latest) <= 0)
    .sort((x, y) => compareVersions(y.version, x.version))
}

/** Highlighted box on top of the changelog when an update is available. */
export function renderUpdateIntro(info: UpdateInfo, texts: { title: string; intro: string; unavailable?: string }): string {
  const title = texts.title.replace('{latest}', info.latest)
  const intro = texts.intro.replace('{installed}', info.installed)
  return `<div style="border: 1px solid var(--accent, #6366f1); border-left-width: 4px; border-radius: 8px; padding: 12px 16px; background: color-mix(in srgb, var(--accent, #6366f1) 10%, transparent);">
          <div style="font-weight: 700;">${escapeHtml(title)}</div>
          <div style="font-size: 0.85rem; margin-top: 2px;">${escapeHtml(intro)}</div>
          ${texts.unavailable ? `<div style="font-size: 0.85rem; margin-top: 6px; color: var(--text-muted);">${escapeHtml(texts.unavailable)}</div>` : ''}
        </div>`
}

/** Small badge next to a version heading. */
export function renderVersionBadge(label: string, accent: boolean): string {
  const color = accent ? 'var(--accent, #6366f1)' : 'var(--text-muted, #6b7280)'
  return `<span style="font-size: 0.75rem; font-weight: 600; color: ${color}; padding: 1px 8px; border-radius: 999px; background: color-mix(in srgb, ${color} 14%, transparent); margin-left: 8px; vertical-align: middle;">${escapeHtml(label)}</span>`
}
