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
export interface PrinterSlotRef { slot_no: number; name?: string | null; custom_fields?: Record<string, unknown> | null; warnings?: SlotWarning[] }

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

/** Everything the per-slot card shows; both the stored-slot list and the live occupancy card feed it. */
export interface SlotCardData {
  /** Plain text, escaped here. */
  name: string
  present: boolean
  /** CSS `background` value of the colour dot; '' = no dot. */
  colorBackground?: string
  spoolId?: number | null
  spoolName?: string | null
  /** Material line below a linked spool. */
  materialType?: string
  /** Italic material shown when a loaded slot has no linked spool. */
  trayMaterial?: string
  warnings?: SlotWarning[]
  /** Pre-escaped extra markup below the warnings (tray details). */
  extraHtml?: string
  active?: boolean
}

export function slotWarningsHtml(warnings: SlotWarning[] | undefined, t: Translate): string {
  return (warnings ?? []).map((w) => {
    const text = w.code === 'abrasive_soft_nozzle'
      ? t(w.level === 'warning' ? 'printers.warnAbrasiveSoft' : 'printers.warnAbrasiveUnknown')
      : t('printers.warnNozzleTooSmall').replace('{min}', String(w.min_nozzle_mm ?? '')).replace('{diameter}', String(w.nozzle_diameter_mm ?? ''))
    return `<div class="slot-warning" role="alert" style="margin-top:6px;font-size:0.8rem;color:#b45309;">\u26a0 ${escapeHtml(text)}</div>`
  }).join('')
}

/** One slot card (name + badge, colour dot + spool link or italic material, warnings). */
export function renderSlotCard(c: SlotCardData, t: Translate): string {
  const colorDot = c.colorBackground
    ? `<span style="display:inline-block;width:14px;height:14px;border-radius:50%;background:${c.colorBackground};border:1px solid var(--border);flex-shrink:0;"></span>`
    : ''
  let occupiedHtml: string
  if (c.present) {
    if (c.spoolId && c.spoolName) {
      occupiedHtml = `
                  <div style="display:flex;align-items:center;gap:6px;margin-top:6px;">
                    ${colorDot}
                    <a href="/spools/${c.spoolId}" style="color:var(--accent);text-decoration:none;font-size:0.85rem;font-weight:500;" onclick="event.stopPropagation()">${escapeHtml(c.spoolName)}</a>
                  </div>
                  <div style="font-size:0.75rem;color:var(--text-muted);margin-top:2px;">${escapeHtml(c.materialType || '')}</div>`
    } else {
      const trayMaterial = c.trayMaterial ? escapeHtml(c.trayMaterial) : t('printers.unknownFilament')
      occupiedHtml = `
                  <div style="display:flex;align-items:center;gap:6px;margin-top:6px;">
                    ${colorDot}
                    <span style="font-size:0.85rem;color:var(--text-muted);font-style:italic;">${trayMaterial}</span>
                  </div>`
    }
  } else {
    occupiedHtml = `<div style="font-size:0.85rem;color:var(--text-muted);margin-top:6px;">${t('printers.slotEmpty')}</div>`
  }
  const presentBadge = c.present
    ? `<span style="padding:2px 8px;font-size:0.7rem;border-radius:999px;background:var(--bg-soft);color:var(--success-text);">${t('printers.slotOccupied')}</span>`
    : `<span style="padding:2px 8px;font-size:0.7rem;border-radius:999px;background:var(--bg-soft);color:var(--text-muted);">${t('printers.slotEmpty')}</span>`
  const chip = c.active
    ? ` <span class="slot-occ-active" style="margin-left:6px;padding:1px 8px;font-size:0.7rem;font-weight:400;border-radius:999px;background:var(--bg-soft);color:var(--success-text);">${escapeHtml(t('printers.slotActive'))}</span>`
    : ''
  return `
              <div class="printer-item">
                <div style="display:flex;justify-content:space-between;align-items:center;">
                  <div style="font-weight:600;font-size:0.95rem;">${escapeHtml(c.name)}${chip}</div>
                  ${presentBadge}
                </div>
                ${occupiedHtml}
                ${slotWarningsHtml(c.warnings, t)}
                ${c.extraHtml || ''}
              </div>`
}

function slotHtml(s: OccupancySlot, p: OccupancyPrinter, t: Translate, warnings: Map<string, SlotWarning[]>, names: Map<string, string>): string {
  const hexes = amsSwatchHexes(s.colors, s.color)
  const fill = s.empty || !hexes.length ? '' : amsSwatchFill(hexes, s.color_style)
  const spoolId = Number(s.spool_id)
  const linked = s.spool_id != null && Number.isFinite(spoolId) && spoolId > 0
  const material = [s.material, isHexColorName(s.color_name) ? '' : s.color_name].filter(Boolean).join(' \u00b7 ')
  const key = `${s.ams_id}-${s.slot}`
  return renderSlotCard({
    name: names.get(key) || s.label,
    present: !s.empty,
    colorBackground: fill,
    spoolId: linked ? spoolId : null,
    spoolName: linked ? ([s.manufacturer, s.filament].filter(Boolean).join(' ') || `#${spoolId}`) : null,
    materialType: material,
    trayMaterial: material,
    warnings: warnings.get(key),
    active: isActive(s, p),
  }, t)
}

/** The slot list in the same look as the stored-slot section, or '' when there is nothing to show. */
export function renderSlotOccupancy(p: OccupancyPrinter | null | undefined, t: Translate, printerSlots?: PrinterSlotRef[] | null): string {
  const units = occupancyUnits(p)
  if (!p || !units.length) return ''
  const warnings = warningsBySlot(printerSlots)
  const names = new Map<string, string>()
  for (const s of printerSlots || []) if (s.name) names.set(slotKey(s), s.name)
  const count = units.reduce((n, u) => n + (u.slots || []).length, 0)
  const multi = units.length > 1
  const groups = units.map(u => `${multi ? `<div class="slot-occ-unit-label" style="font-size:0.8rem;color:var(--text-muted);margin:8px 0 6px;">${escapeHtml(u.label)}</div>` : ''}
            <div class="slot-occ-unit printer-items" data-kind="${escapeHtml(u.kind)}" style="display:grid;gap:var(--field-gap);min-width:0;">${(u.slots || []).map(s => slotHtml(s, p, t, warnings, names)).join('')}</div>`).join('')
  return `
          <section class="fm-card fm-section" id="slot-occupancy">
            <header class="fm-section-header"><h2>${t('printers.slots').replace('{count}', String(count))}</h2></header>
            <div class="fm-section-body${multi ? '' : ' printer-items'}">
              ${multi ? groups : (units[0].slots || []).map(s => slotHtml(s, p, t, warnings, names)).join('')}
            </div>
          </section>`
}
