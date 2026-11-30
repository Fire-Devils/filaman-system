/**
 * "Report a problem": context handoff between tabs and the conditions for the error link.
 *
 * The browser error ring buffer lives in sessionStorage, which is per tab. A link that opens
 * /support in a new tab therefore passes the errors through a short-lived localStorage entry
 * (same origin only). The URL carries nothing but a random id: `?report=1&handoff=<id>`.
 * The target tab reads the entry once and deletes it right away.
 */
import { getClientErrors, safePath, type ClientError, type ClientErrorKind } from './client-errors'

export const SUPPORT_PATH = '/support'
export const HANDOFF_PREFIX = 'filaman-support-handoff:'
export const HANDOFF_TTL_MS = 5 * 60 * 1000
const HANDOFF_ID = /^[a-f0-9]{32}$/
export const REQUEST_ID_PATTERN = /^[A-Za-z0-9-]{1,64}$/
const PAGE_PATTERN = /^\/[\w.:~/-]{0,199}$/
const MAX_ERRORS = 50
const KINDS: ClientErrorKind[] = ['error', 'unhandledrejection', 'api']

export interface ReportContext {
  /** Anonymised path of the page the report started on. */
  page?: string
  /** X-Request-Id of the failed response. */
  request_id?: string
  /** Browser errors of the originating tab. */
  errors?: ClientError[]
}

export function isValidRequestId(value: unknown): value is string {
  return typeof value === 'string' && REQUEST_ID_PATTERN.test(value)
}

/** Path only (no query/hash); ids, uuids, hex strings and long opaque segments are replaced. */
export function reportPagePath(pathname: string): string {
  let raw = '/'
  try { raw = new URL(pathname || '/', 'http://localhost').pathname } catch { return '/' }
  const path = safePath(
    raw
      .split('/')
      .map(part => {
        if (/^\d+$/.test(part)) return ':id'
        if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(part)) return ':id'
        if (/^[0-9a-f]{8,}$/i.test(part)) return ':id'
        return part
      })
      .join('/'),
  )
  const normalised = path.replace(/\/+$/, '') || '/'
  return PAGE_PATTERN.test(normalised) ? normalised : '/'
}

function storage(): Storage | null {
  try {
    return typeof localStorage === 'undefined' ? null : localStorage
  } catch {
    return null
  }
}

function newHandoffId(): string {
  const bytes = new Uint8Array(16)
  if (typeof crypto !== 'undefined' && crypto.getRandomValues) crypto.getRandomValues(bytes)
  else for (let i = 0; i < bytes.length; i++) bytes[i] = Math.floor(Math.random() * 256)
  return Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('')
}

/** Removes expired or malformed handoff entries. */
export function sweepHandoffs(now = Date.now()): void {
  const store = storage()
  if (!store) return
  try {
    const stale: string[] = []
    for (let i = 0; i < store.length; i++) {
      const key = store.key(i)
      if (!key?.startsWith(HANDOFF_PREFIX)) continue
      let time = NaN
      try { time = Number((JSON.parse(store.getItem(key) || 'null') as { t?: unknown } | null)?.t) } catch { /* malformed */ }
      if (!Number.isFinite(time) || now - time > HANDOFF_TTL_MS || time - now > HANDOFF_TTL_MS) stale.push(key)
    }
    stale.forEach(key => store.removeItem(key))
  } catch {
    // ignore
  }
}

/** Stores the context for the next tab and returns the URL to open. Falls back to a bare URL. */
export function buildReportUrl(options: { requestId?: string | null; pathname?: string; now?: number } = {}): string {
  const base = `${SUPPORT_PATH}?report=1`
  const store = storage()
  if (!store) return base
  const now = options.now ?? Date.now()
  try {
    sweepHandoffs(now)
    const pathname = options.pathname ?? (typeof location !== 'undefined' ? location.pathname : '/')
    const entry: { v: 1; t: number; page: string; request_id?: string; errors: ClientError[] } = {
      v: 1,
      t: now,
      page: reportPagePath(pathname),
      errors: getClientErrors().slice(-MAX_ERRORS),
    }
    if (isValidRequestId(options.requestId)) entry.request_id = options.requestId
    const id = newHandoffId()
    store.setItem(HANDOFF_PREFIX + id, JSON.stringify(entry))
    return `${base}&handoff=${id}`
  } catch {
    return base
  }
}

function text(value: unknown, max: number): string | undefined {
  return typeof value === 'string' ? (value.length > max ? value.slice(0, max - 1) + '…' : value) : undefined
}

function sanitiseError(item: unknown): ClientError | null {
  if (!item || typeof item !== 'object') return null
  const raw = item as Record<string, unknown>
  if (!KINDS.includes(raw.kind as ClientErrorKind)) return null
  const time = text(raw.time, 40)
  if (!time) return null
  const entry: ClientError = { kind: raw.kind as ClientErrorKind, time }
  const message = text(raw.message, 300)
  if (message !== undefined) entry.message = message
  const source = text(raw.source, 200)
  if (source !== undefined) entry.source = source
  const method = text(raw.method, 10)
  if (method !== undefined) entry.method = method
  const path = text(raw.path, 200)
  if (path !== undefined) entry.path = path
  if (typeof raw.status === 'number' && Number.isFinite(raw.status)) entry.status = raw.status
  if (isValidRequestId(raw.request_id)) entry.request_id = raw.request_id
  if (typeof raw.count === 'number' && Number.isFinite(raw.count)) entry.count = Math.min(Math.max(1, Math.trunc(raw.count)), 9999)
  return entry
}

/** Reads and deletes a handoff entry. Returns null when missing, expired or malformed. */
export function takeHandoff(id: string | null | undefined, now = Date.now()): ReportContext | null {
  if (!id || !HANDOFF_ID.test(id)) return null
  const store = storage()
  if (!store) return null
  const key = HANDOFF_PREFIX + id
  let raw: string | null = null
  try {
    raw = store.getItem(key)
    store.removeItem(key)
  } catch {
    return null
  }
  if (!raw) return null
  try {
    const data: unknown = JSON.parse(raw)
    if (!data || typeof data !== 'object') return null
    const entry = data as Record<string, unknown>
    const time = Number(entry.t)
    if (entry.v !== 1 || !Number.isFinite(time) || now - time > HANDOFF_TTL_MS || time - now > HANDOFF_TTL_MS) return null
    const context: ReportContext = {}
    if (typeof entry.page === 'string' && PAGE_PATTERN.test(entry.page)) context.page = entry.page
    if (isValidRequestId(entry.request_id)) context.request_id = entry.request_id
    if (Array.isArray(entry.errors)) {
      context.errors = entry.errors.map(sanitiseError).filter((e): e is ClientError => e !== null).slice(-MAX_ERRORS)
    }
    return context
  } catch {
    return null
  }
}

export interface ReportParams { report: boolean; handoff: string | null }

export function parseReportParams(search: string): ReportParams {
  const params = new URLSearchParams(search)
  const handoff = params.get('handoff')
  return { report: params.get('report') === '1', handoff: handoff && HANDOFF_ID.test(handoff) ? handoff : null }
}

/* ── Unexpected server errors ─────────────────────────────────────────── */

/** 500 and 501/505+ from FilaMan itself (X-Request-Id present). Never 4xx, 502/503/504 or network errors. */
export function isReportableServerError(failure: { status: number; requestId?: string | null; url?: string }): boolean {
  const { status, requestId, url } = failure
  if (!Number.isInteger(status) || status < 500 || status > 599) return false
  if (status === 502 || status === 503 || status === 504) return false
  if (!isValidRequestId(requestId)) return false
  if (url && /\/api\/v1\/support(?:[/?]|$)/.test(url)) return false
  return true
}

interface RememberedError { message: string; requestId: string; at: number }
const ATTRIBUTION_WINDOW_MS = 3000
const REMEMBER_MS = 30_000
let remembered: RememberedError | null = null

export function rememberServerError(error: { message: string; requestId: string | null; status: number }, url: string, now = Date.now()): void {
  if (!isReportableServerError({ status: error.status, requestId: error.requestId, url })) return
  remembered = { message: error.message, requestId: error.requestId as string, at: now }
}

/**
 * Called when an error message is about to be shown. Returns the request id of the matching
 * server error, once: a second message never gets the same link.
 */
export function takeServerErrorFor(message: string, now = Date.now()): string | null {
  const error = remembered
  if (!error) return null
  if (now - error.at > REMEMBER_MS) { remembered = null; return null }
  const matches = (error.message.length > 3 && message.includes(error.message)) || now - error.at <= ATTRIBUTION_WINDOW_MS
  if (!matches) return null
  remembered = null
  return error.requestId
}

/** The link is not offered on the login page or on the support page itself. */
export function mayOfferReportLink(pathname: string): boolean {
  const path = pathname.split(/[?#]/)[0].replace(/\/index(\.html)?$/, '').replace(/\/+$/, '') || '/'
  return path !== '/login' && path !== SUPPORT_PATH
}

export function _resetServerErrorForTests(): void {
  remembered = null
}

/** Browser errors of the originating tab and of this tab: by time, without duplicates, the last 50. */
export function mergeClientErrors(...lists: Array<ClientError[] | undefined>): ClientError[] {
  const seen = new Set<string>()
  const merged: ClientError[] = []
  for (const list of lists) {
    for (const entry of list ?? []) {
      const key = JSON.stringify(entry)
      if (seen.has(key)) continue
      seen.add(key)
      merged.push(entry)
    }
  }
  const time = (e: ClientError) => { const n = Date.parse(e.time); return Number.isFinite(n) ? n : 0 }
  return merged.map((e, i) => ({ e, i })).sort((a, b) => time(a.e) - time(b.e) || a.i - b.i).map(x => x.e).slice(-MAX_ERRORS)
}
