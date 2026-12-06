import { escapeHtml } from './extra-fields'
import { amsSwatchFill, amsSwatchHexes } from './ams-swatch'

/** The slice of the Display API payload (`GET /api/v1/display/printers/{id}`) this card reads. */
export interface OccupancySlot {
  ams_id: number; slot: number; label: string
  empty?: boolean; active?: boolean
  color?: string; colors?: string[]; color_style?: string
  color_name?: string | null; material?: string | null
  manufacturer?: string | null; filament?: string | null
  spool_id?: number | null
}
export interface OccupancyUnit { ams_id: number; kind: string; label: string; slots?: OccupancySlot[] }
export interface OccupancyPrinter { active?: { ams_id: number, slot: number } | null; ams?: OccupancyUnit[] }

type Translate = (key: string) => string

export interface SlotWarning { code: string; level: string; nozzle_diameter_mm?: number; min_nozzle_mm?: number }
/** The slice of a FilaMan printer slot needed to match it to a display-payload slot. */
export interface PrinterSlotRef { slot_no: number; custom_fields?: Record<string, unknown> | null; warnings?: SlotWarning[] }

const TOOLHEAD_UNIT_ID = -1

function canonicalSlotKey(ams: number, tray: number): [number, number] {
  if (ams === 254) return tray === 1 || tray === 255 ? [255, 1] : [255, 0]
  if (ams === 255) return tray === 254 ? [255, 0] : tray === 255 ? [255, 1] : [255, tray]
  return [ams, tray]
}

/** Mirrors backend `parse_slot_index`: `custom_fields.slot_index = "<ams>-<tray>"`, else 4 slots per unit. */
export function slotKey(slot: PrinterSlotRef): string {
  const cf = slot.custom_fields || {}
  let key: [number, number] = [Math.floor(slot.slot_no / 4), slot.slot_no % 4]
  const raw = cf.slot_index
  if (typeof raw === 'string' && raw.includes('-')) {
    const i = raw.indexOf('-')
    const a = Number(raw.slice(0, i)), b = Number(raw.slice(i + 1))
    if (Number.isInteger(a) && Number.isInteger(b)) key = canonicalSlotKey(a, b)
  }
  if (cf.slot_kind === 'toolhead') key = [TOOLHEAD_UNIT_ID, key[1]]
  return `${key[0]}-${key[1]}`
}

/** Warnings per display-payload slot (`"<ams_id>-<slot>"`). */
export function warningsBySlot(slots: PrinterSlotRef[] | null | undefined): Map<string, SlotWarning[]> {
  const m = new Map<string, SlotWarning[]>()
  for (const s of slots || []) if (s.warnings?.length) m.set(slotKey(s), s.warnings)
  return m
}

const HEX_NAME = /^#?([0-9a-f]{3}|[0-9a-f]{6}|[0-9a-f]{8})$/i
/** The Display API sometimes reports a raw hex code as the colour name; that is not a name. */
export function isHexColorName(name: string | null | undefined): boolean {
  return !!name && HEX_NAME.test(name.trim())
}

/** Units that have at least one slot; the card is hidden otherwise. */
export function occupancyUnits(p: OccupancyPrinter | null | undefined): OccupancyUnit[] {
  return (p?.ams || []).filter(u => (u.slots || []).length > 0)
}

function isActive(s: OccupancySlot, p: OccupancyPrinter): boolean {
  if (s.empty) return false
  if (p.active) return p.active.ams_id === s.ams_id && p.active.slot === s.slot
  return !!s.active
}

function slotHtml(s: OccupancySlot, p: OccupancyPrinter, t: Translate, warnings: Map<string, SlotWarning[]>): string {
  const hexes = amsSwatchHexes(s.colors, s.color)
  const fill = s.empty || !hexes.length ? 'transparent' : amsSwatchFill(hexes, s.color_style)
  const swatch = `<span class="slot-occ-swatch" style="display:inline-block;width:18px;height:18px;border-radius:50%;border:1px solid var(--border);flex:none;background:${fill};"></span>`
  const spoolId = Number(s.spool_id)
  const linked = s.spool_id != null && Number.isFinite(spoolId) && spoolId > 0
  const state = s.empty ? t('printers.slotEmptyLower') : t('printers.slotLoaded')
  const material = s.empty ? '' : [s.material, isHexColorName(s.color_name) ? '' : s.color_name].filter(Boolean).join(' · ')
  let spool = ''
  if (!s.empty) {
    if (linked) {
      const name = [s.manufacturer, s.filament].filter(Boolean).join(' ') || `#${spoolId}`
      spool = `<a href="/spools/${spoolId}" style="color:var(--accent);text-decoration:none;font-weight:500;">${escapeHtml(name)}</a>`
    } else {
      spool = `<span style="color:var(--text-muted);">${escapeHtml(t('printers.slotNoSpool'))}</span>`
    }
  }
  const active = isActive(s, p)
    ? `<span class="slot-occ-active" style="padding:1px 8px;font-size:0.7rem;border-radius:999px;background:var(--bg-soft);color:var(--success-text);">${escapeHtml(t('printers.slotActive'))}</span>`
    : ''
  const badge = s.empty
    ? `<span style="padding:2px 8px;font-size:0.7rem;border-radius:999px;background:var(--bg-soft);color:var(--text-muted);">${escapeHtml(state)}</span>`
    : `<span style="padding:2px 8px;font-size:0.7rem;border-radius:999px;background:var(--bg-soft);color:var(--success-text);">${escapeHtml(state)}</span>`
  const warningsHtml = (warnings.get(`${s.ams_id}-${s.slot}`) || []).map((w) => {
    const text = w.code === 'abrasive_soft_nozzle'
      ? t(w.level === 'warning' ? 'printers.warnAbrasiveSoft' : 'printers.warnAbrasiveUnknown')
      : t('printers.warnNozzleTooSmall').replace('{min}', String(w.min_nozzle_mm ?? '')).replace('{diameter}', String(w.nozzle_diameter_mm ?? ''))
    return `<div class="slot-warning" role="alert" style="margin-top:6px;font-size:0.8rem;color:#b45309;">⚠ ${escapeHtml(text)}</div>`
  }).join('')
  return `<div class="printer-item slot-occ-slot" data-empty="${s.empty ? '1' : '0'}">
    <div style="display:flex;align-items:center;gap:8px;">${swatch}<strong>${escapeHtml(s.label)}</strong>${active}<span style="margin-left:auto;">${badge}</span></div>
    ${material ? `<div style="font-size:0.8rem;color:var(--text-muted);margin-top:4px;">${escapeHtml(material)}</div>` : ''}
    ${spool ? `<div style="font-size:0.85rem;margin-top:4px;">${spool}</div>` : ''}
    ${warningsHtml}
  </div>`
}

/** The "Slot occupancy" card, or '' when there is nothing to show. */
export function renderSlotOccupancy(p: OccupancyPrinter | null | undefined, t: Translate, printerSlots?: PrinterSlotRef[] | null): string {
  const units = occupancyUnits(p)
  if (!p || !units.length) return ''
  const warnings = warningsBySlot(printerSlots)
  const groups = units.map(u => `
    <div class="slot-occ-unit" data-kind="${escapeHtml(u.kind)}" style="margin-bottom:12px;">
      <h3 style="font-size:0.95rem;margin:0 0 8px;">${escapeHtml(u.label)}</h3>
      <div class="printer-items">${(u.slots || []).map(s => slotHtml(s, p, t, warnings)).join('')}</div>
    </div>`).join('')
  return `
    <section class="fm-card fm-section" id="slot-occupancy">
      <header class="fm-section-header"><h2>${escapeHtml(t('printers.slotOccupancy'))}</h2></header>
      <div class="fm-section-body">${groups}</div>
    </section>`
}
