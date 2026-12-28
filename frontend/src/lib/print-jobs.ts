export type PrintJobStatus = 'pending' | 'completed' | 'failed' | 'cancelled'

export interface PrintUsage {
  id: number
  spool_id: number | null
  slot_no: number | null
  planned_weight_g: number
  used_weight_g: number | null
  cost: number | null
  spool_event_id: number | null
  spool_name: string | null
  material_type: string | null
  /** Grams the printer booked itself while the job ran; null when unknown. */
  measured_weight_g?: number | null
}

export interface PrintJob {
  id: number
  name: string
  project_id: number | null
  project_name: string | null
  printer_id: number | null
  printer_name: string | null
  status: PrintJobStatus
  source: string
  started_at: string | null
  finished_at: string | null
  print_time_s: number | null
  notes: string | null
  has_photo: boolean
  total_weight_g: number
  total_cost: number | null
  consumption_mode?: 'printer' | 'filaman' | 'auto'
  meta?: Record<string, unknown> | null
  created_at: string
  updated_at: string
  usages: PrintUsage[]
}

export interface PrintProject {
  id: number
  name: string
  description: string | null
  is_archived: boolean
  job_count: number
  total_weight_g: number
  total_cost: number | null
}

export const PRINT_JOB_STATUSES: PrintJobStatus[] = ['pending', 'completed', 'failed', 'cancelled']

const STATUS_COLORS: Record<PrintJobStatus, string> = {
  pending: 'var(--accent-3)',
  completed: '#10b981',
  failed: 'var(--error-text)',
  cancelled: 'var(--text-muted)',
}

export function statusPillStyle(status: string): string {
  const color = STATUS_COLORS[status as PrintJobStatus] ?? 'var(--text-muted)'
  return `border-color: ${color}; color: ${color};`
}

/** Whether a printer driver closed the job by itself when the print ended. */
export function isAutoCompleted(job: Pick<PrintJob, 'meta'>): boolean {
  return !!job.meta?.auto_completed_by
}

export function formatGrams(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '–'
  return `${Math.round(value * 10) / 10} g`
}

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds == null || seconds < 0) return '–'
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  return hours > 0 ? `${hours} h ${minutes} min` : `${minutes} min`
}

/** Grams typed by a user ("12,5" or "12.5"); null for blank, negative or non-numeric input. */
export function parseGrams(raw: string): number | null {
  const text = raw.trim().replace(',', '.')
  if (!text || !/^\d+(\.\d+)?$/.test(text)) return null
  const value = Number(text)
  return Number.isFinite(value) ? value : null
}

/** Whether the confirm dialog shows the printer's measured grams for this usage. */
export function usesMeasured(job: Pick<PrintJob, 'consumption_mode'>, usage: Pick<PrintUsage, 'measured_weight_g'>): boolean {
  const measured = usage.measured_weight_g
  if (job.consumption_mode === 'printer') return true
  return job.consumption_mode === 'auto' && measured != null && measured > 0
}

/** Value to prefill the confirm dialog input with: measured grams when the printer booked them, else the plan. */
export function completePrefill(job: Pick<PrintJob, 'consumption_mode'>, usage: Pick<PrintUsage, 'measured_weight_g' | 'planned_weight_g'>): number {
  return usesMeasured(job, usage) && usage.measured_weight_g != null ? usage.measured_weight_g : usage.planned_weight_g
}

export interface CompleteRow { usageId: number; value: string }

/** Body of POST /print-jobs/{id}/complete, or null when a weight is invalid. */
export function buildCompletePayload(success: boolean, rows: CompleteRow[], projectId: string = ''):
  { success: boolean; usages: { usage_id: number; used_weight_g: number }[]; project_id: number | null } | null {
  const usages: { usage_id: number; used_weight_g: number }[] = []
  for (const row of rows) {
    const grams = parseGrams(row.value)
    if (grams === null) return null
    usages.push({ usage_id: row.usageId, used_weight_g: grams })
  }
  const project = Number(projectId)
  return { success, usages, project_id: projectId && Number.isInteger(project) && project > 0 ? project : null }
}

export interface CreateForm {
  name: string
  projectId: string
  newProjectName: string
  printerId: string
  notes: string
  complete: boolean
  success: boolean
  rows: { spoolId: string; grams: string }[]
}

export interface CreatePayload {
  name: string
  project_id?: number
  printer_id?: number
  notes?: string
  complete: boolean
  success: boolean
  usages: { spool_id: number; planned_weight_g: number }[]
}

/** Body of POST /print-jobs from the capture dialog; null when the form is not valid. */
export function buildCreatePayload(form: CreateForm): CreatePayload | null {
  const name = form.name.trim()
  if (!name) return null
  const usages: CreatePayload['usages'] = []
  for (const row of form.rows) {
    if (!row.spoolId && !row.grams.trim()) continue // empty line
    const grams = parseGrams(row.grams)
    const spoolId = Number(row.spoolId)
    if (!spoolId || grams === null) return null
    usages.push({ spool_id: spoolId, planned_weight_g: grams })
  }
  const payload: CreatePayload = { name, complete: form.complete, success: form.success, usages }
  if (form.projectId && form.projectId !== 'new') payload.project_id = Number(form.projectId)
  if (form.printerId) payload.printer_id = Number(form.printerId)
  if (form.notes.trim()) payload.notes = form.notes.trim()
  return payload
}
