/**
 * Support tickets: types, validation, request payloads and error texts for /support.
 * Pure logic; the page itself lives in support-page.ts.
 */
import { ApiError } from './api'
import { isValidRequestId } from './support-report'
import type { ClientError } from './client-errors'

export type TicketType = 'bug' | 'feature' | 'question' | 'feedback'
export type TicketStatus = 'draft' | 'new' | 'waiting_for_user' | 'todo' | 'in_progress' | 'done' | 'rejected'
export const TICKET_TYPES: readonly TicketType[] = ['bug', 'feature', 'question', 'feedback']
export const TICKET_STATUSES: readonly TicketStatus[] = ['draft', 'new', 'waiting_for_user', 'todo', 'in_progress', 'done', 'rejected']

export const TITLE_MIN = 5
export const TITLE_MAX = 120
export const BODY_MIN = 20
export const BODY_MAX = 10_000
export const STEPS_MIN = 5
export const STEPS_MAX = 5000
export const NAME_MIN = 1
export const NAME_MAX = 100
export const REPLY_MIN = 2
export const MAX_SCREENSHOTS = 3
export const MAX_SCREENSHOT_BYTES = 2 * 1024 * 1024
export const MAX_DATA_FILE_BYTES = 2 * 1024 * 1024
export const SCREENSHOT_TYPES = ['image/png', 'image/jpeg', 'image/webp'] as const
export const HANDBOOK_KEY_PATTERN = /^[\w.:/#-]{1,100}$/
export const PRIVACY_URL = 'https://db.filaman.app/datenschutz'
export const DB_HOST = 'db.filaman.app'
export const LOG_KINDS = ['app', 'drivers', 'environment', 'browser'] as const
export const SUPPORT_ATTACHMENT_URL = /^\/api\/v1\/support\/tickets\/[^/?#]+\/attachments\/[^/?#]+$/

export interface SendError { code?: string; message?: string; retry_after?: number }

export interface TicketSummary {
  id: string | number
  client_ref?: string
  type: TicketType
  status: TicketStatus
  is_draft: boolean
  connected: boolean
  title: string
  fixed_in_version: string | null
  has_log: boolean
  send_error: SendError | null
  unread: boolean
  created_at: string
  updated_at: string
  closed_at: string | null
  message_count: number
  draft_message_count: number
}

export interface Attachment {
  id: string | number
  /** 'data_file' for a JSON data file; missing or anything else means screenshot. */
  kind?: string
  content_type?: string
  size?: number
  width?: number | null
  height?: number | null
  /** Data files only. */
  filename?: string
  size_bytes?: number
  url: string
}

export const isDataFile = (item: Pick<Attachment, 'kind'>): boolean => item.kind === 'data_file'

export type DataFileRejection = 'name' | 'size' | 'empty' | 'json'

function readText(file: Blob): Promise<string> {
  if (typeof file.text === 'function') return file.text()
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result ?? ''))
    reader.onerror = () => reject(reader.error)
    reader.readAsText(file)
  })
}

/** Client-side check of the optional JSON data file; null means it can be sent. The server checks again. */
export async function checkDataFile(file: File): Promise<DataFileRejection | null> {
  if (!/\.json$/i.test(file.name)) return 'name'
  if (file.size === 0) return 'empty'
  if (file.size > MAX_DATA_FILE_BYTES) return 'size'
  try {
    const value: unknown = JSON.parse(await readText(file))
    return value !== null && typeof value === 'object' ? null : 'json'
  } catch {
    return 'json'
  }
}

export function formatKb(bytes: number | undefined): string {
  const kb = Math.max(1, Math.round((bytes ?? 0) / 1024))
  return `${kb} KB`
}

export interface TicketMessage {
  id: string | number
  author: 'sender' | 'support'
  body: string
  state: 'sent' | 'draft'
  attach_log: boolean
  /** Automatic AI reply of the support; missing on older servers. */
  ai_generated?: boolean
  send_error: SendError | null
  created_at: string
  attachments: Attachment[]
}

export interface TicketDetail extends TicketSummary {
  body: string
  steps: string | null
  handbook_key: string | null
  language: string
  sender_name: string
  attachments: Attachment[]
  messages: TicketMessage[]
}

export interface SupportStatus {
  unread_count: number
  last_sync_at: string | null
  next_sync_allowed_at: string | null
  open_tickets: number
  display_name: string
  is_admin: boolean
  language: string
}

export interface SyncResult { synced: boolean; updated?: number; deleted?: number; last_sync_at: string | null; next_sync_allowed_at: string | null }

/* ── Validation ───────────────────────────────────────────────────────── */

export interface Problem { key: string; vars?: Record<string, number> }
export type Problems = Partial<Record<'type' | 'topic' | 'title' | 'body' | 'steps' | 'name' | 'logs', Problem>>

export interface TicketForm {
  type: TicketType | null
  handbookKey: string | null
  title: string
  body: string
  steps: string
  senderName: string
  logsConfirmed: boolean
}

const length = (value: string, min: number, max: number): Problem | undefined => {
  const n = value.trim().length
  if (n === 0) return { key: 'support.validation.required' }
  if (n < min || value.length > max) return { key: 'support.validation.length', vars: { min, max } }
  return undefined
}

export function validateTicketForm(form: TicketForm): Problems {
  const problems: Problems = {}
  if (!form.type || !TICKET_TYPES.includes(form.type)) {
    problems.type = { key: 'support.validation.chooseType' }
    return problems
  }
  if (form.type === 'question' && !(form.handbookKey && HANDBOOK_KEY_PATTERN.test(form.handbookKey))) {
    problems.topic = { key: 'support.validation.chooseTopic' }
  }
  const title = length(form.title, TITLE_MIN, TITLE_MAX)
  if (title) problems.title = title
  const body = length(form.body, BODY_MIN, BODY_MAX)
  if (body) problems.body = body
  if (form.type === 'bug') {
    const steps = length(form.steps, STEPS_MIN, STEPS_MAX)
    if (steps) problems.steps = steps
    if (!form.logsConfirmed) problems.logs = { key: 'support.validation.confirmLogs' }
  }
  const name = length(form.senderName, NAME_MIN, NAME_MAX)
  if (name) problems.name = name
  return problems
}

export function validateReply(body: string, attachLog: boolean, logsConfirmed: boolean): Problems {
  const problems: Problems = {}
  const trimmed = body.trim().length
  if (trimmed === 0) problems.body = { key: 'support.validation.required' }
  else if (trimmed < REPLY_MIN || body.length > BODY_MAX) problems.body = { key: 'support.validation.length', vars: { min: REPLY_MIN, max: BODY_MAX } }
  if (attachLog && !logsConfirmed) problems.logs = { key: 'support.validation.confirmLogs' }
  return problems
}

export type ScreenshotRejection = { name: string; reason: 'type' | 'size' | 'count' }

/** Client-side check; the server validates again. */
export function acceptScreenshots(existing: File[], incoming: File[]): { files: File[]; rejected: ScreenshotRejection[] } {
  const files = existing.slice()
  const rejected: ScreenshotRejection[] = []
  for (const file of incoming) {
    if (!(SCREENSHOT_TYPES as readonly string[]).includes(file.type)) rejected.push({ name: file.name, reason: 'type' })
    else if (file.size > MAX_SCREENSHOT_BYTES) rejected.push({ name: file.name, reason: 'size' })
    else if (file.size === 0) rejected.push({ name: file.name, reason: 'type' })
    else if (files.length >= MAX_SCREENSHOTS) rejected.push({ name: file.name, reason: 'count' })
    else files.push(file)
  }
  return { files, rejected }
}

/* ── Request bodies ───────────────────────────────────────────────────── */

export interface CreateContext {
  language: string
  browserErrors: ClientError[]
  page?: string
  requestId?: string
}

export function buildCreatePayload(form: TicketForm, ctx: CreateContext): Record<string, unknown> {
  const type = form.type as TicketType
  const payload: Record<string, unknown> = {
    type,
    title: form.title.trim(),
    body: form.body.trim(),
    sender_name: form.senderName.trim(),
    language: ctx.language,
    logs_confirmed: type === 'bug' && form.logsConfirmed,
  }
  if (type === 'bug') {
    payload.steps = form.steps.trim()
    payload.browser_errors = ctx.browserErrors.slice(-50)
    if (ctx.page) payload.page = ctx.page
    if (isValidRequestId(ctx.requestId)) payload.request_id = ctx.requestId
  }
  if (type === 'question' && form.handbookKey) payload.handbook_key = form.handbookKey
  return payload
}

export function buildMessagePayload(input: { body: string; attachLog: boolean; logsConfirmed: boolean; browserErrors: ClientError[] }): Record<string, unknown> {
  const payload: Record<string, unknown> = {
    body: input.body.trim(),
    attach_log: input.attachLog,
    logs_confirmed: input.attachLog && input.logsConfirmed,
  }
  if (input.attachLog) payload.browser_errors = input.browserErrors.slice(-50)
  return payload
}

export function buildFormData(payload: Record<string, unknown>, files: File[], dataFile?: File | null): FormData {
  const data = new FormData()
  data.append('payload', JSON.stringify(payload))
  for (const file of files) data.append('screenshots', file, file.name)
  if (dataFile) data.append('data_file', dataFile, dataFile.name)
  return data
}

/* ── Errors ───────────────────────────────────────────────────────────── */

export interface ErrorInfo { key: string; vars?: Record<string, string | number>; code: string; keyInvalid: boolean; retryAfter: number | null; serverMessage: string | null }

const KNOWN_CODES = new Set([
  'support_key_invalid', 'support_key_undecryptable', 'support_ticket_disconnected', 'support_rate_limited', 'support_too_many_drafts',
  'support_sync_cooldown', 'support_log_failed', 'log_confirmation_required', 'validation_error',
  'data_file_too_large', 'data_file_invalid', 'too_many_data_files',
])

export const isKeyErrorCode = (code: unknown): boolean => code === 'support_key_invalid' || code === 'support_key_undecryptable'

export function retryAfterSeconds(error: unknown): number | null {
  if (!(error instanceof ApiError)) return null
  const candidates = [error.detail?.retry_after, error.retryAfter]
  for (const value of candidates) {
    const n = typeof value === 'string' ? Number(value) : value
    if (typeof n === 'number' && Number.isFinite(n) && n > 0) return Math.ceil(n)
  }
  return null
}

export function describeSupportError(error: unknown): ErrorInfo {
  if (error instanceof ApiError) {
    const retryAfter = retryAfterSeconds(error)
    const code = error.code || 'unknown_error'
    const known = KNOWN_CODES.has(code) ? code : error.status === 422 ? 'validation_error' : null
    return {
      key: known ? `support.error.${known}` : error.status >= 500 ? 'support.error.server' : 'support.error.unknown',
      code,
      keyInvalid: isKeyErrorCode(code),
      retryAfter,
      serverMessage: error.message && !/^HTTP \d+$/.test(error.message) ? error.message : null,
    }
  }
  return { key: 'support.error.network', code: 'network', keyInvalid: false, retryAfter: null, serverMessage: null }
}

/* ── Misc ─────────────────────────────────────────────────────────────── */

export function canReply(ticket: Pick<TicketDetail, 'connected' | 'is_draft' | 'closed_at' | 'status'>): boolean {
  return ticket.connected && !ticket.is_draft && !ticket.closed_at && ticket.status !== 'rejected'
}

export function canClose(ticket: Pick<TicketDetail, 'connected' | 'is_draft' | 'closed_at' | 'status'>): boolean {
  return canReply(ticket)
}

export function safeAttachmentUrl(url: unknown): string | null {
  return typeof url === 'string' && SUPPORT_ATTACHMENT_URL.test(url) ? url : null
}

export function sortTickets<T extends { updated_at: string }>(tickets: T[]): T[] {
  return tickets.slice().sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at))
}

export interface VersionInfo {
  update_available?: boolean
  latest_version?: string | null
  installed_version?: string
  latest_plugins?: Array<{ name?: string; version?: string; is_installed?: boolean; update_available?: boolean }>
}

export interface OutdatedHints { core: string | null; plugins: Array<{ name: string; version: string }> }

/** What is outdated according to the existing version check (no new external service). */
export function outdatedHints(info: VersionInfo | null | undefined): OutdatedHints {
  const plugins = (info?.latest_plugins ?? [])
    .filter(plugin => plugin && plugin.is_installed && plugin.update_available && typeof plugin.name === 'string')
    .map(plugin => ({ name: String(plugin.name), version: String(plugin.version ?? '') }))
  return { core: info?.update_available ? String(info.latest_version ?? '') : null, plugins }
}

export function hasOutdated(hints: OutdatedHints): boolean {
  return hints.core !== null || hints.plugins.length > 0
}

export function seconds(until: string | null | undefined, now = Date.now()): number {
  if (!until) return 0
  const ms = Date.parse(until) - now
  return Number.isFinite(ms) && ms > 0 ? Math.ceil(ms / 1000) : 0
}
