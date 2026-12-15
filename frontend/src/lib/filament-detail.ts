import { escapeHtml, formatNumericRange } from './extra-fields'
import { filamentSections } from './filament-fields'
import { t } from './i18n'
import {
  getAlphaPercent,
  normalizeHexCode,
  toCssColor,
  toOpaqueRgbHex,
} from './colors'

export interface FilamentDetailRow {
  labelKey: string
  value: string
  href?: string
}

export function safeExternalUrl(value: unknown): string {
  if (typeof value !== 'string') return ''
  try {
    const url = new URL(value, window.location.origin)
    return url.protocol === 'http:' || url.protocol === 'https:' ? escapeHtml(url.href) : ''
  } catch {
    return ''
  }
}

export function renderFilamentDetailRow(row: FilamentDetailRow, translate: (key: string) => string): string {
  const href = safeExternalUrl(row.href)
  const value = escapeHtml(row.value)
  return `<div class="filament-spec-row"><span class="filament-spec-label">${escapeHtml(translate(row.labelKey))}</span><span class="filament-spec-value">${href ? `<a href="${href}" target="_blank" rel="noopener noreferrer">${value}</a>` : value}</span></div>`
}

export function spoolProfileImageUrl(filename: unknown): string {
  if (typeof filename !== 'string' || filename.length > 500 || filename.includes('..') || !/^[A-Za-z0-9][A-Za-z0-9_.-]*$/.test(filename)) return ''
  return `/api/v1/filamentdb/spool-profile-image?image_file=${encodeURIComponent(filename)}`
}

let spoolImagePopupInstalled = false
let spoolImagePopupDialog: HTMLDialogElement | null = null

export function installSpoolImagePopup(doc: Document = document): void {
  if (spoolImagePopupInstalled) return
  spoolImagePopupInstalled = true
  doc.addEventListener('click', event => {
    const e = event as MouseEvent
    if (e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return
    const link = (e.target as Element | null)?.closest?.('a[data-spool-image-popup]') as HTMLAnchorElement | null
    if (!link) return
    e.preventDefault()
    if (!spoolImagePopupDialog || !spoolImagePopupDialog.isConnected) {
      const dialog = doc.createElement('dialog')
      dialog.className = 'spool-image-popup'
      dialog.innerHTML = '<button type="button" class="spool-image-popup-close">\u00d7</button><img alt="">'
      dialog.addEventListener('click', ev => {
        if (ev.target === dialog || (ev.target as Element).closest('.spool-image-popup-close')) dialog.close()
      })
      doc.body.appendChild(dialog)
      spoolImagePopupDialog = dialog
    }
    const caption = link.getAttribute('aria-label') || ''
    const img = spoolImagePopupDialog.querySelector('img')!
    img.setAttribute('src', link.getAttribute('href') || '')
    img.setAttribute('alt', caption)
    spoolImagePopupDialog.querySelector('button')!.setAttribute('aria-label', t('common.close'))
    spoolImagePopupDialog.showModal()
  })
}

export function renderFilamentSpoolImage(filename: unknown, caption: string): string {
  const url = spoolProfileImageUrl(filename)
  if (!url) return ''
  if (typeof document !== 'undefined') installSpoolImagePopup()
  return `<figure class="filament-spool-image"><a href="${url}" data-spool-image-popup target="_blank" rel="noopener noreferrer" aria-label="${escapeHtml(caption)}"><img src="${url}" alt="${escapeHtml(caption)}" width="64" height="64" loading="lazy" onerror="this.closest('figure').remove()"><span class="filament-spool-image-caption"><code>${escapeHtml(caption)}</code></span></a></figure>`
}

export interface FilamentDetailSection {
  key: string
  titleKey: string
  rows: FilamentDetailRow[]
}

interface FilamentDetailDisplay {
  price?: string
  finish?: string
  discontinued?: string
  spoolTitleKey?: string
  translate?: (key: string) => string
}

interface FilamentDetailData {
  [key: string]: unknown
  material_type?: string | null
  material_subgroup?: string | null
  is_abrasive?: boolean | null
  abrasive?: boolean | null
  min_nozzle_mm?: number | null
  finish_type?: string | null
  diameter_mm?: number | null
  density_g_cm3?: number | null
  is_discontinued?: boolean | null
  fdb_protected?: boolean | null
  raw_material_weight_g?: number | null
  default_spool_weight_g?: number | null
  low_stock_threshold_g?: number | null
  spool_outer_diameter_mm?: number | null
  spool_width_mm?: number | null
  spool_material?: string | null
  extruder_temp_range_c?: unknown
  bed_temp_range_c?: unknown
  chamber_temp_c?: number | null
  softening_temp_c?: number | null
  drying_temp_c?: number | null
  drying_time_hours?: number | null
  drying_interval_days?: number | null
  cooling_fan_range_percent?: unknown
  max_volumetric_speed_mm3_s?: number | null
  flow_ratio?: number | null
  pressure_advance_k?: number | null
  ams_compatibility?: string[] | null
  build_plate_compatibility?: string[] | null
  manufacturer_sku?: string | null
  shop_url?: string | null
  datasheet_url?: string | null
  image_url?: string | null
}

function rgba(hex: string, alpha: number): string {
  const value = toOpaqueRgbHex(hex).slice(1)
  return `rgba(${parseInt(value.slice(0, 2), 16)}, ${parseInt(value.slice(2, 4), 16)}, ${parseInt(value.slice(4, 6), 16)}, ${alpha})`
}

type FilamentColors = {
  color_mode?: string | null
  colors?: Array<{ position?: number; color?: { hex_code?: string | null } | null }>
  multi_color_style?: string | null
} | null | undefined

function orderedColors<T extends { position?: number }>(filament: { colors?: T[]; color_mode?: string | null } | null | undefined): T[] {
  const colors = [...(filament?.colors || [])].sort((a, b) => (a.position ?? 0) - (b.position ?? 0))
  return filament?.color_mode === 'single' ? colors.slice(0, 1) : colors
}

export function getFilamentColors(filament: FilamentColors): string[] {
  return orderedColors(filament)
    .map((entry) => normalizeHexCode(entry.color?.hex_code))
    .filter(Boolean)
}

export function buildFilamentHeroStyle(
  filament: FilamentColors,
): string {
  const colors = getFilamentColors(filament)

  if (!colors.length) return 'background: var(--bg-soft); border: 1px solid var(--border)'

  if (colors.length === 1) {
    const color = colors[0]
    if (getAlphaPercent(color) < 100) {
      const tint = toCssColor(color)
      return `background-image: linear-gradient(${tint}, ${tint}), conic-gradient(var(--border) 25%, var(--bg-elevated) 0 50%, var(--border) 0 75%, var(--bg-elevated) 0); background-size: auto, 18px 18px; border: 1px solid ${rgba(color, 0.5)}`
    }
    return `background-image: linear-gradient(135deg, ${rgba(color, 0.3)}, ${rgba(color, 0.1)}); border: 1px solid ${rgba(color, 0.5)}`
  }

  const hasTransparency = colors.some((color) => getAlphaPercent(color) < 100)
  const tint = (color: string) => hasTransparency && getAlphaPercent(color) < 100 ? toCssColor(color) : rgba(color, 0.68)
  const checkerboard = ', conic-gradient(var(--border) 25%, var(--bg-elevated) 0 50%, var(--border) 0 75%, var(--bg-elevated) 0)'
  const backgroundSize = hasTransparency ? '; background-size: auto, 18px 18px' : ''

  if (filament?.multi_color_style === 'gradient') {
    const stops = colors.map((color, index) => `${tint(color)} ${(index * 100) / (colors.length - 1)}%`).join(', ')
    return `background-image: linear-gradient(135deg, ${stops})${hasTransparency ? checkerboard : ''}${backgroundSize}; border: 1px solid ${rgba(colors[0], 0.5)}`
  }

  const width = 100 / colors.length
  const stops = colors.map((color, index) => `${tint(color)} ${index * width}% ${(index + 1) * width}%`).join(', ')
  return `background-image: linear-gradient(to right, ${stops})${hasTransparency ? checkerboard : ''}${backgroundSize}; border: 1px solid ${rgba(colors[0], 0.5)}`
}

export function buildFilamentSwatchStyle(filament: FilamentColors): string {
  const colors = getFilamentColors(filament)
  if (!colors.length) return ''

  const cssColors = colors.map((color) => toCssColor(color))
  const hasTransparency = colors.some((color) => getAlphaPercent(color) < 100)
  const fill = colors.length === 1
    ? `linear-gradient(${cssColors[0]}, ${cssColors[0]})`
    : filament?.multi_color_style === 'gradient'
      ? `linear-gradient(90deg, ${cssColors.join(', ')})`
      : `linear-gradient(90deg, ${cssColors.map((color, index) => `${color} ${(index * 100) / colors.length}% ${((index + 1) * 100) / colors.length}%`).join(', ')})`
  const checkerboard = hasTransparency
    ? ', conic-gradient(#D1D5DB 25%, #FFFFFF 0 50%, #D1D5DB 0 75%, #FFFFFF 0)'
    : ''
  return `background-image: ${fill}${checkerboard}; background-size: ${hasTransparency ? 'auto, 8px 8px' : '100% 100%'}`
}

interface FilamentHeaderData {
  color_mode?: string | null
  multi_color_style?: string | null
  manufacturer?: { name?: string | null } | null
  material_type?: string | null
  material_subgroup?: string | null
  designation?: string | null
  manufacturer_color_name?: string | null
  colors?: Array<{
    position?: number
    display_name_override?: string | null
    color?: { name?: string | null; hex_code?: string | null } | null
  }>
}

export function formatHeaderId(id: number | string): string {
  return String(id).padStart(2, '0')
}

export function buildFilamentHeaderName(filament: FilamentHeaderData): string {
  const designation = filament.designation?.trim() || ''
  const words = (value: string) => value.toLowerCase().replace(/[®™©]/g, '').split(/[^\p{L}\p{N}]+/u).filter(Boolean)
  const normalizedProduct = ` ${words(designation).join(' ')} `
  const appearsInProduct = (value: string) => normalizedProduct.includes(` ${words(value).join(' ')} `)
  const materialType = filament.material_type?.trim() || ''
  const variant = filament.material_subgroup?.trim() || ''
  const manufacturer = filament.manufacturer?.name?.trim() || ''
  const manufacturerTokens = words(manufacturer)
  const startsWithFirstToken = manufacturerTokens.length >= 2 && manufacturerTokens[0].length >= 3
    && normalizedProduct.startsWith(` ${manufacturerTokens[0]} `)
  return [
    manufacturer && !appearsInProduct(manufacturer) && !startsWithFirstToken ? manufacturer : '',
    materialType && !appearsInProduct(materialType) ? materialType : '',
    variant && !appearsInProduct(variant) ? variant : '',
    designation,
  ].filter(Boolean).join(' ')
}

export function renderFilamentHeaderColors(filament: FilamentHeaderData, soldAsLabel: string): string {
  const colors = orderedColors(filament).filter(entry => entry.color)
  if (!colors.length) return ''
  const names = colors.map(entry => entry.display_name_override?.trim() || entry.color?.name?.trim() || normalizeHexCode(entry.color?.hex_code) || '—')
  const hexes = colors.map(entry => `<code>${escapeHtml(normalizeHexCode(entry.color?.hex_code) || '—')}</code>`).join('')
  const makerName = filament.manufacturer_color_name?.trim()
  const showMakerName = makerName && !names.some(name => name.toLowerCase() === makerName.toLowerCase())
  return `<div class="filament-color-list"><div class="filament-color">
    <span class="filament-color-visual" style="--color-count:${colors.length}">
      <span class="filament-color-dot" style="${buildFilamentSwatchStyle(filament)}"></span>
      <span class="filament-color-hexes" style="grid-template-columns:repeat(${colors.length},minmax(0,1fr))">${hexes}</span>
    </span>
    <span class="filament-color-labels"><span class="filament-color-name">${names.map(escapeHtml).join(' · ')}</span>${showMakerName ? `<span class="filament-color-maker-name">${escapeHtml(soldAsLabel)}: ${escapeHtml(makerName)}</span>` : ''}</span>
  </div></div>`
}

export function buildFilamentDetailSections(
  filament: FilamentDetailData,
  display: FilamentDetailDisplay = {},
): FilamentDetailSection[] {
  const row = (labelKey: string, value: unknown, suffix = '', href?: string | null): FilamentDetailRow => {
    const missing = value === null || value === undefined || value === ''
    return { labelKey, value: missing ? '—' : `${value}${suffix}`, ...(!missing && href ? { href } : {}) }
  }
  return filamentSections.map(section => ({
    key: section.key,
    titleKey: section.key === 'spool' ? display.spoolTitleKey ?? section.titleKey : section.titleKey,
    rows: section.fields.filter(field => !field.editOnly && !(field.key === 'fdb_protected' && !filament.fdb_protected)).map(field => {
      const raw = field.key === 'is_abrasive'
        ? (filament.is_abrasive === true ? 'true' : filament.is_abrasive === false ? 'false' : '')
        : filament[field.key]
      let value = raw
      if (field.display && display[field.display] != null) value = display[field.display]
      else if (field.display === 'price') value = undefined
      else if (field.kind === 'checkbox') value = raw == null || !display.translate ? undefined : display.translate(raw ? 'common.yes' : 'common.no')
      else if (field.kind === 'range') value = formatNumericRange(raw)
      else if (field.kind === 'list') value = (raw as string[] | null | undefined)?.join(', ')
      else if (field.options && display.translate) {
        const labelKey = field.options.find(([option]) => option === raw)?.[1]
        value = labelKey ? display.translate(labelKey) : raw
      }
      if (field.key === 'is_abrasive' && raw === '' && display.translate && typeof filament.abrasive === 'boolean') {
        // Auto-detected: say so and show the detected result.
        value = `${display.translate('filaments.abrasiveAuto')} (${display.translate(filament.abrasive ? 'common.yes' : 'common.no')})`
      }
      const suffix = field.unit ? `${field.unit === '%' ? '' : ' '}${field.unit}` : ''
      return row(field.labelKey, value, suffix, field.link ? raw as string | null : undefined)
    }),
  }))
}

export function renderAbrasiveBadge(
  filament: object,
  translate: (key: string) => string,
  withMinNozzle = true,
): string {
  const { abrasive, min_nozzle_mm: minNozzle } = filament as { abrasive?: boolean | null; min_nozzle_mm?: number | null }
  if (!abrasive) return ''
  const min = withMinNozzle && minNozzle != null
    ? ` · ${escapeHtml(translate('filaments.minNozzle'))}: ${escapeHtml(String(minNozzle))} mm`
    : ''
  return `<span class="abrasive-badge" role="note" style="display:inline-block;margin-top:6px;padding:2px 8px;border-radius:999px;font-size:.75rem;background:color-mix(in srgb, #d97706 18%, transparent);color:#b45309;border:1px solid #d97706">⚠ ${escapeHtml(translate('filaments.abrasiveBadge'))}${min}</span>`
}
