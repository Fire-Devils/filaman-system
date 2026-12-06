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

/** Units that have at least one slot; the card is hidden otherwise. */
export function occupancyUnits(p: OccupancyPrinter | null | undefined): OccupancyUnit[] {
  return (p?.ams || []).filter(u => (u.slots || []).length > 0)
}

function isActive(s: OccupancySlot, p: OccupancyPrinter): boolean {
  if (s.empty) return false
  if (p.active) return p.active.ams_id === s.ams_id && p.active.slot === s.slot
  return !!s.active
}

function slotHtml(s: OccupancySlot, p: OccupancyPrinter, t: Translate): string {
  const hexes = amsSwatchHexes(s.colors, s.color)
  const fill = s.empty || !hexes.length ? 'transparent' : amsSwatchFill(hexes, s.color_style)
  const swatch = `<span class="slot-occ-swatch" style="display:inline-block;width:18px;height:18px;border-radius:50%;border:1px solid var(--border);flex:none;background:${fill};"></span>`
  const spoolId = Number(s.spool_id)
  const linked = s.spool_id != null && Number.isFinite(spoolId) && spoolId > 0
  const state = s.empty ? t('printers.slotEmptyLower') : t('printers.slotLoaded')
  const material = s.empty ? '' : [s.material, s.color_name].filter(Boolean).join(' · ')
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
  return `<div class="printer-item slot-occ-slot" data-empty="${s.empty ? '1' : '0'}">
    <div style="display:flex;align-items:center;gap:8px;">${swatch}<strong>${escapeHtml(s.label)}</strong>${active}<span style="margin-left:auto;font-size:0.75rem;color:var(--text-muted);">${escapeHtml(state)}</span></div>
    ${material ? `<div style="font-size:0.8rem;color:var(--text-muted);margin-top:4px;">${escapeHtml(material)}</div>` : ''}
    ${spool ? `<div style="font-size:0.85rem;margin-top:4px;">${spool}</div>` : ''}
  </div>`
}

/** The "Slot occupancy" card, or '' when there is nothing to show. */
export function renderSlotOccupancy(p: OccupancyPrinter | null | undefined, t: Translate): string {
  const units = occupancyUnits(p)
  if (!p || !units.length) return ''
  const groups = units.map(u => `
    <div class="slot-occ-unit" data-kind="${escapeHtml(u.kind)}" style="margin-bottom:12px;">
      <h3 style="font-size:0.95rem;margin:0 0 8px;">${escapeHtml(u.label)}</h3>
      <div class="printer-items">${(u.slots || []).map(s => slotHtml(s, p, t)).join('')}</div>
    </div>`).join('')
  return `
    <section class="fm-card fm-section" id="slot-occupancy">
      <header class="fm-section-header"><h2>${escapeHtml(t('printers.slotOccupancy'))}</h2></header>
      <div class="fm-section-body">${groups}</div>
    </section>`
}
