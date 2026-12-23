/**
 * Gemeinsamer Vergleich „FilaMan-DB-Eintrag gegen eigenen Eintrag“ für den Sende-Dialog
 * (Ähnliche Einträge) und den Massenabgleich: Feldauswahl, Kurzinfo je Treffer, Vergleichstabelle
 * mit Abweichungs-Markierung und träges Nachladen des vollständigen DB-Eintrags.
 * Remote-Quelle: GET /filamentdb/filaments/{id} bzw. /filamentdb/manufacturers/{id} (Proxy auf die FilaMan-DB);
 * die Feldnamen entsprechen dem Payload des Beitrags (sku, hex_color, temp_nozzle_min …),
 * Hersteller und Material können verschachtelte Objekte mit „name“ sein.
 * Alle Werte werden escaped ausgegeben.
 */

import { api } from './api'
import { toColorSwatchBackground } from './colors'
import { escapeHtml } from './extra-fields'
import { t } from './i18n'

export type CompareType = 'filament' | 'manufacturer'
type Prim = string | number | boolean

export interface MatchLike {
  id: number
  label?: string
  score?: number
  details?: Record<string, string | number>
}

type Kind = 'text' | 'number' | 'hex' | 'bool'

interface FieldSpec {
  key: string
  kind: Kind
  /** Schlüssel in der DB-Antwort bzw. in match.details (erster Treffer gewinnt). */
  remote: string[]
}

const FILAMENT_FIELDS: FieldSpec[] = [
  { key: 'manufacturer', kind: 'text', remote: ['manufacturer', 'manufacturer_name', 'brand'] },
  { key: 'material', kind: 'text', remote: ['material', 'material_name', 'material_key', 'material_type'] },
  { key: 'designation', kind: 'text', remote: ['designation', 'name'] },
  { key: 'color_name', kind: 'text', remote: ['color_name', 'color', 'manufacturer_color_name'] },
  { key: 'hex_color', kind: 'hex', remote: ['hex_color', 'color_hex', 'hex', 'hex_code'] },
  { key: 'color_mode', kind: 'text', remote: ['color_mode'] },
  { key: 'diameter_mm', kind: 'number', remote: ['diameter_mm', 'diameter'] },
  { key: 'density_g_cm3', kind: 'number', remote: ['density_g_cm3', 'density'] },
  { key: 'temp_nozzle_min', kind: 'number', remote: ['temp_nozzle_min'] },
  { key: 'temp_nozzle_max', kind: 'number', remote: ['temp_nozzle_max'] },
  { key: 'temp_bed', kind: 'number', remote: ['temp_bed'] },
  { key: 'nominal_weight_g', kind: 'number', remote: ['nominal_weight_g'] },
  { key: 'sku', kind: 'text', remote: ['sku'] },
  { key: 'discontinued', kind: 'bool', remote: ['discontinued'] },
]

const MANUFACTURER_FIELDS: FieldSpec[] = [
  { key: 'name', kind: 'text', remote: ['name', 'manufacturer', 'manufacturer_name'] },
  { key: 'website', kind: 'text', remote: ['website', 'url'] },
]

/** Vergleichsfelder, die beim Verknüpfen in die passende lokale Spalte übernommen werden können (Server-Allowlist). */
export const ADOPTABLE_FILAMENT_FIELDS: ReadonlySet<string> = new Set([
  'material', 'designation', 'color_name', 'diameter_mm', 'density_g_cm3',
  'nominal_weight_g', 'temp_nozzle_min', 'temp_nozzle_max', 'temp_bed', 'color_mode',
])

export function compareFields(type: CompareType): FieldSpec[] {
  return type === 'manufacturer' ? MANUFACTURER_FIELDS : FILAMENT_FIELDS
}

function prim(value: unknown): Prim | undefined {
  if (typeof value === 'string') return value.trim() === '' ? undefined : value
  if (typeof value === 'number' && Number.isFinite(value)) return value
  if (typeof value === 'boolean') return value
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    const name = (value as { name?: unknown }).name
    if (typeof name === 'string' && name.trim()) return name
  }
  return undefined
}

function pickRemote(source: Record<string, unknown>, spec: FieldSpec): Prim | undefined {
  for (const key of spec.remote) {
    const value = prim(source[key])
    if (value !== undefined) return value
  }
  if (spec.kind === 'hex' && Array.isArray(source.colors)) {
    return prim((source.colors[0] as Record<string, unknown> | undefined)?.hex_code)
  }
  return undefined
}

export function normalizeValue(kind: Kind, value: Prim | undefined): string {
  if (value === undefined) return ''
  if (kind === 'bool') {
    const v = typeof value === 'string' ? value.trim().toLowerCase() : value
    return v === true || v === 1 || v === '1' || v === 'true' || v === 'yes' || v === 'ja' ? '1' : '0'
  }
  if (kind === 'number') {
    const n = typeof value === 'number' ? value : Number(String(value).trim().replace(',', '.'))
    return Number.isFinite(n) ? String(Math.round(n * 1e6) / 1e6) : String(value).trim().toLowerCase()
  }
  if (kind === 'hex') {
    const h = String(value).trim().toLowerCase().replace(/^#/, '')
    // Alpha ff ist deckend: #rrggbbff und #rrggbb sind gleich.
    return `#${/^[0-9a-f]{6}ff$/.test(h) ? h.slice(0, 6) : h}`
  }
  return String(value).trim().replace(/\s+/g, ' ').toLowerCase()
}

export interface CompareRow {
  key: string
  label: string
  kind: Kind
  remote?: Prim
  local?: Prim
  diff: boolean
}

function fieldLabel(key: string): string {
  for (const candidate of [`fdbContrib.compare.field.${key}`, `fdbContrib.fields.${key}`]) {
    const text = t(candidate)
    if (text !== candidate) return text
  }
  return key
}

/** Zeilen für Felder, bei denen mindestens eine Seite einen Wert hat. `local` ist nach Feldschlüssel eingeteilt. */
export function buildCompareRows(
  type: CompareType,
  match: MatchLike,
  remote: Record<string, unknown> | undefined,
  local: Record<string, unknown> | undefined,
): CompareRow[] {
  const source: Record<string, unknown> = { ...(match.details ?? {}), ...(remote ?? {}) }
  const rows: CompareRow[] = []
  for (const spec of compareFields(type)) {
    let r = pickRemote(source, spec)
    if (r === undefined && type === 'manufacturer' && spec.key === 'name') r = prim(match.label)
    const l = prim(local?.[spec.key])
    if (r === undefined && l === undefined) continue
    const diff = r !== undefined && l !== undefined && normalizeValue(spec.kind, r) !== normalizeValue(spec.kind, l)
    rows.push({ key: spec.key, label: fieldLabel(spec.key), kind: spec.kind, remote: r, local: l, diff })
  }
  return rows
}

/** Farbfeld fuer #rrggbb bzw. #rrggbbaa (Schachbrett); nur streng gepruefte Hex-Werte, sonst ''. */
export function hexSwatch(hex: string): string {
  if (!/^#(?:[0-9a-f]{6}|[0-9a-f]{8})$/i.test(hex)) return ''
  const background = hex.length === 9 && !/ff$/i.test(hex) ? toColorSwatchBackground(hex) : hex.slice(0, 7)
  return `<span class="fdb-swatch" style="background:${background}" aria-hidden="true"></span>`
}

function cellHtml(kind: Kind, value: Prim | undefined): string {
  if (value === undefined) return '–'
  if (kind === 'bool') return escapeHtml(t(normalizeValue('bool', value) === '1' ? 'fdbContrib.yes' : 'fdbContrib.no'))
  if (kind === 'hex') {
    return `${hexSwatch(normalizeValue('hex', value))}${escapeHtml(String(value))}`
  }
  return escapeHtml(String(value))
}

export interface CompareExtraRow { label: string; remote: string; local?: string }

/** Tabelle Feld | FilaMan-DB | Dein Eintrag; abweichende Zeilen: Klasse fdb-cmp-diff und Zeichen „≠“ samt Lesehinweis. */
export function renderCompareTable(rows: CompareRow[], extra: CompareExtraRow[] = [], adopt?: Set<string>): string {
  const e = escapeHtml
  const adoptable = (row: CompareRow) => Boolean(adopt) && row.diff && row.remote !== undefined && ADOPTABLE_FILAMENT_FIELDS.has(row.key)
  const body = rows.map(row => {
    const adoptBox = adoptable(row)
      ? `<label class="fdb-cmp-adopt"><input type="checkbox" data-fdb-adopt="${e(row.key)}"${adopt!.has(row.key) ? ' checked' : ''}> <span>${e(t('fdbContrib.compare.adopt'))}</span></label>`
      : ''
    const mark = row.diff ? `<span class="fdb-cmp-mark" title="${e(t('fdbContrib.compare.differs'))}" aria-hidden="true">≠</span><span class="fm-sr-only"> (${e(t('fdbContrib.compare.differs'))})</span>` : ''
    return `<tr${row.diff ? ' class="fdb-cmp-diff" data-fdb-diff="1"' : ''}><th scope="row">${e(row.label)}</th><td>${cellHtml(row.kind, row.remote)}${adoptBox}</td><td>${cellHtml(row.kind, row.local)}${mark}</td></tr>`
  })
  for (const x of extra) body.push(`<tr><th scope="row">${e(x.label)}</th><td>${e(x.remote || '–')}</td><td>${e(x.local || '–')}</td></tr>`)
  const hint = rows.some(adoptable) ? `<p class="fm-field-hint fdb-cmp-adopt-hint">${e(t('fdbContrib.compare.adoptHint'))}</p>` : ''
  return `${hint}<div class="fdb-cmp-scroll"><table class="fdb-cmp-table"><thead><tr><th></th><th>${e(t('fdbContrib.compare.remote'))}</th><th>${e(t('fdbContrib.compare.local'))}</th></tr></thead><tbody>${body.join('')}</tbody></table></div>`
}

/** Kurzinfo unter dem Treffer-Titel aus match.details: Material, Durchmesser, Farbe mit Farbfeld und Hex, Artikelnummer. */
export function renderMatchInfo(type: CompareType, match: MatchLike): string {
  if (type !== 'filament') return ''
  const e = escapeHtml
  const source = match.details ?? {}
  const get = (key: string) => {
    const spec = FILAMENT_FIELDS.find(s => s.key === key)!
    return spec ? pickRemote(source, spec) : undefined
  }
  const chips: string[] = []
  const manufacturer = get('manufacturer')
  if (manufacturer !== undefined) chips.push(`<span>${e(String(manufacturer))}</span>`)
  const material = get('material')
  if (material !== undefined) chips.push(`<span>${e(String(material))}</span>`)
  const diameter = get('diameter_mm')
  if (diameter !== undefined) chips.push(`<span>${e(String(diameter))} mm</span>`)
  const colorName = get('color_name')
  const hex = get('hex_color')
  if (colorName !== undefined || hex !== undefined) {
    const h = hex === undefined ? '' : normalizeValue('hex', hex)
    const swatch = hexSwatch(h)
    chips.push(`<span>${swatch}${e([colorName, hex].filter(v => v !== undefined).join(' '))}</span>`)
  }
  const sku = get('sku')
  if (sku !== undefined) chips.push(`<span>${e(t('fdbContrib.compare.field.sku'))} ${e(String(sku))}</span>`)
  return chips.length ? `<span class="fdb-match-info">${chips.join('')}</span>` : ''
}

/** `<details>` mit Zusammenfassung „Vergleichen“; Inhalt wird beim ersten Öffnen von bindCompare gefüllt. */
export function renderCompareBox(attr: string, value: string, actionHtml = ''): string {
  const e = escapeHtml
  return `<details class="fdb-cmp" ${attr}="${e(value)}"><summary>${e(t('fdbContrib.compare.summary'))}</summary><div class="fdb-cmp-body" data-fdb-cmp-body></div>${actionHtml ? `<div class="fdb-cmp-actions">${actionHtml}</div>` : ''}</details>`
}

export interface CompareContext {
  type: CompareType
  match: MatchLike
  local: Record<string, unknown> | undefined
  extra?: CompareExtraRow[]
  /** Nur beim Verknüpfen von Filamenten: vom Aufrufer gehaltene Menge der angehakten Felder (wird hier gepflegt). */
  adopt?: Set<string>
}

/**
 * Hängt das träge Laden an einen Container: beim ersten Öffnen eines `<details [attr]>` wird der
 * vollständige DB-Eintrag geholt (Cache je Typ:ID und Container), bei Fehler zeigt die Tabelle nur match.details.
 */
export function bindCompare(root: HTMLElement, attr: string, resolve: (box: HTMLElement) => CompareContext | null): { fetchRemote: (type: CompareType, id: number) => Promise<Record<string, unknown> | undefined> } {
  const cache = new Map<string, Record<string, unknown> | undefined>()
  async function fetchRemote(type: CompareType, id: number): Promise<Record<string, unknown> | undefined> {
    const key = `${type}:${id}`
    if (cache.has(key)) return cache.get(key)
    let value: Record<string, unknown> | undefined
    try {
      value = await api.get<Record<string, unknown>>(`/filamentdb/${type === 'filament' ? 'filaments' : 'manufacturers'}/${id}`)
    } catch {
      value = undefined
    }
    cache.set(key, value)
    return value
  }
  const contexts = new WeakMap<HTMLElement, CompareContext>()
  root.addEventListener('change', event => {
    const input = event.target as HTMLInputElement
    const key = input instanceof HTMLInputElement ? input.dataset.fdbAdopt : undefined
    if (!key) return
    const box = input.closest<HTMLElement>(`[${attr}]`)
    const adopt = box ? contexts.get(box)?.adopt : undefined
    if (!adopt) return
    if (input.checked) adopt.add(key)
    else adopt.delete(key)
  })
  root.addEventListener('toggle', event => {
    const box = event.target as HTMLElement
    if (!(box instanceof HTMLElement) || !box.hasAttribute(attr) || !(box as HTMLDetailsElement).open) return
    if (box.dataset.fdbCmpLoaded) return
    box.dataset.fdbCmpLoaded = '1'
    const ctx = resolve(box)
    const target = box.querySelector<HTMLElement>('[data-fdb-cmp-body]')
    if (!ctx || !target) return
    contexts.set(box, ctx)
    target.innerHTML = `<p class="fm-field-hint">${escapeHtml(t('fdbContrib.compare.loading'))}</p>`
    void fetchRemote(ctx.type, ctx.match.id).then(remote => {
      const note = remote ? '' : `<p class="fm-field-hint" role="status">${escapeHtml(t('fdbContrib.compare.loadFailed'))}</p>`
      target.innerHTML = note + renderCompareTable(buildCompareRows(ctx.type, ctx.match, remote, ctx.local), ctx.extra, ctx.adopt)
    })
  }, true)
  return { fetchRemote }
}
