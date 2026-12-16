import { escapeHtml } from './extra-fields'

export interface SpoolDetailField {
  type: 'number' | 'text' | 'date' | 'select' | 'checkbox'
  step?: string
  options?: string[]
  unit?: string
  helpKey?: string
}

export interface SpoolDetailRow {
  key: string
  labelKey: string
  value: string
  field?: SpoolDetailField
}

export interface SpoolDetailSection {
  key: string
  titleKey: string
  rows: SpoolDetailRow[]
}

interface SpoolDetailData {
  [key: string]: unknown
  initial_total_weight_g?: number | null
  empty_spool_weight_g?: number | null
  spool_core_weight_g?: number | null
  spool_material?: string | null
  spool_outer_diameter_mm?: number | null
  spool_width_mm?: number | null
  low_weight_threshold_g?: number | null
  purchase_price?: number | null
  purchase_date?: string | null
  stocked_in_at?: string | null
  lot_number?: string | null
  external_id?: string | null
  rfid_uid?: string | null
  rfid_uid_2?: string | null
  archived_at?: string | null
  is_refill?: boolean | null
  resealed?: boolean | null
}

interface SpoolDetailDisplay {
  remainingValue?: string
  coreDisabled?: string
  coreGlobalDefault?: string
  yes?: string
  no?: string
}

const empty = (value: unknown) => value === null || value === undefined || value === '' ? '—' : String(value)
const weight = (value: unknown) => value === null || value === undefined || value === '' ? '—' : `${value} g`
const millimeters = (value: unknown) => value === null || value === undefined || value === '' ? '—' : `${value} mm`

export function formatSpoolDate(value: string | null | undefined): string | null {
  return value ? value.split('T')[0] : null
}

export function buildSpoolDetailSections(spool: SpoolDetailData, display: SpoolDetailDisplay = {}): SpoolDetailSection[] {
  return [
    {
      key: 'spool',
      titleKey: 'spools.spoolDetails',
      rows: [
        { key: 'low_weight_threshold_g', labelKey: 'spools.lowThresholdLabel', value: weight(spool.low_weight_threshold_g), field: { type: 'number', step: '1', unit: 'g' } },
        { key: 'initial_total_weight_g', labelKey: 'spools.initialWeightLabel', value: weight(spool.initial_total_weight_g), field: { type: 'number', step: '1', unit: 'g' } },
        { key: 'empty_spool_weight_g', labelKey: 'spools.emptySpoolWeightLabel', value: weight(spool.empty_spool_weight_g), field: { type: 'number', step: '1', unit: 'g' } },
        {
          key: 'spool_core_weight_g',
          labelKey: 'spools.spoolCoreWeightLabel',
          value: spool.spool_core_weight_g === 0
            ? display.coreDisabled ?? 'Off'
            : spool.spool_core_weight_g == null
              ? display.coreGlobalDefault ?? 'Global default'
              : weight(spool.spool_core_weight_g),
          field: { type: 'number', step: '1', unit: 'g' },
        },
        { key: 'is_refill', labelKey: 'spools.refillLabel', value: spool.is_refill ? display.yes ?? 'Yes' : display.no ?? 'No', field: { type: 'checkbox', helpKey: 'spools.refillHint' } },
        { key: 'resealed', labelKey: 'moisture.resealed', value: spool.resealed ? display.yes ?? 'Yes' : display.no ?? 'No', field: { type: 'checkbox', helpKey: 'moisture.resealedHint' } },
        { key: 'spool_material', labelKey: 'spools.spoolMaterial', value: empty(spool.spool_material), field: { type: 'select', options: ['', 'Plastic', 'Cardboard', 'Metal', 'Other'] } },
        { key: 'spool_outer_diameter_mm', labelKey: 'spools.spoolOuterDiameterLabel', value: millimeters(spool.spool_outer_diameter_mm), field: { type: 'number', step: '0.1', unit: 'mm' } },
        { key: 'spool_width_mm', labelKey: 'spools.spoolWidthLabel', value: millimeters(spool.spool_width_mm), field: { type: 'number', step: '0.1', unit: 'mm' } },
      ],
    },
    {
      key: 'purchase',
      titleKey: 'spools.purchaseDetails',
      rows: [
        { key: 'purchase_price', labelKey: 'spools.purchasePrice', value: empty(spool.purchase_price), field: { type: 'number', step: '0.01' } },
        { key: 'remaining_value', labelKey: 'inventoryValue.remaining', value: display.remainingValue ?? '—' },
        { key: 'purchase_date', labelKey: 'spools.purchaseDate', value: empty(spool.purchase_date), field: { type: 'date' } },
        { key: 'stocked_in_at', labelKey: 'spools.stockedInAt', value: empty(spool.stocked_in_at), field: { type: 'date' } },
        { key: 'lot_number', labelKey: 'spools.lotNumber', value: empty(spool.lot_number), field: { type: 'text' } },
      ],
    },
    {
      key: 'identity',
      titleKey: 'spools.identityDetails',
      rows: [
        { key: 'external_id', labelKey: 'spools.externalId', value: empty(spool.external_id), field: { type: 'text' } },
        { key: 'filament_id', labelKey: 'spools.filament', value: empty(spool.filament_id), field: { type: 'select' } },
        { key: 'rfid_uid', labelKey: 'spools.rfidUid', value: empty(spool.rfid_uid), field: { type: 'text' } },
        { key: 'rfid_uid_2', labelKey: 'spools.rfidUid2', value: empty(spool.rfid_uid_2), field: { type: 'text' } },
        ...(spool.archived_at ? [{ key: 'archived_at', labelKey: 'archive.archivedAt', value: String(spool.archived_at) }] : []),
      ],
    },
  ]
}

const materialLabels: Record<string, string> = {
  Plastic: 'spools.spoolMaterialPlastic',
  Cardboard: 'spools.spoolMaterialCardboard',
  Metal: 'spools.spoolMaterialMetal',
  Other: 'spools.spoolMaterialOther',
}

export function renderSpoolFieldInput(row: SpoolDetailRow, rawValue: unknown, translate: (key: string) => string, id?: string): string {
  if (!row.field) return ''
  const attrs = `${id ? ` id="${escapeHtml(id)}"` : ''} name="${escapeHtml(row.key)}"`
  if (row.field.type === 'select') {
    return `<select class="fm-select spool-edit-input"${attrs}>${(row.field.options ?? []).map(option => {
      const labelKey = materialLabels[option]
      return `<option value="${escapeHtml(option)}"${rawValue === option ? ' selected' : ''}${labelKey ? ` data-i18n="${labelKey}"` : ''}>${option ? escapeHtml(labelKey ? translate(labelKey) : option) : '—'}</option>`
    }).join('')}</select>`
  }
  if (row.field.type === 'checkbox') {
    const hint = row.field.helpKey ? `<small class="fm-field-hint" data-i18n="${escapeHtml(row.field.helpKey)}">${escapeHtml(translate(row.field.helpKey))}</small>` : ''
    return `<span class="spool-checkbox-field"><input class="fm-checkbox" type="checkbox"${attrs}${rawValue ? ' checked' : ''}>${hint}</span>`
  }
  const value = row.field.type === 'date' && rawValue ? String(rawValue).split('T')[0] : rawValue ?? ''
  const input = `<input class="fm-input spool-edit-input"${attrs} type="${row.field.type}"${row.field.step ? ` step="${escapeHtml(row.field.step)}"` : ''} value="${escapeHtml(String(value))}">`
  return row.field.unit ? `<span class="spool-input-unit">${input}<span>${escapeHtml(row.field.unit)}</span></span>` : input
}

const numericFields = [
  'initial_total_weight_g',
  'empty_spool_weight_g',
  'spool_outer_diameter_mm',
  'spool_width_mm',
  'low_weight_threshold_g',
  'purchase_price',
] as const

export function buildSpoolUpdatePayload(form: Pick<FormData, 'get'>, usesSpoolCore: boolean): Record<string, unknown> {
  const payload: Record<string, unknown> = {}
  for (const key of numericFields) {
    const value = String(form.get(key) ?? '').trim()
    payload[key] = value ? Number(value) : null
  }
  for (const key of ['spool_material', 'lot_number', 'external_id', 'purchase_date', 'stocked_in_at', 'rfid_uid', 'rfid_uid_2'] as const) {
    if ((key === 'rfid_uid' || key === 'rfid_uid_2') && form.get(key) === null) continue
    const value = String(form.get(key) ?? '').trim()
    payload[key] = value || null
  }
  payload.is_refill = form.get('is_refill') !== null
  payload.resealed = form.get('resealed') !== null
  if (form.get('filament_id') !== null) payload.filament_id = Number(form.get('filament_id'))
  const coreWeight = String(form.get('spool_core_weight_g') ?? '').trim()
  payload.spool_core_weight_g = usesSpoolCore ? (coreWeight ? Number(coreWeight) : null) : 0
  return payload
}
