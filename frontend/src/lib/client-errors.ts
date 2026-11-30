/**
 * Browser error ring buffer for support tickets.
 *
 * Keeps the last 50 window errors, unhandled rejections and failed API calls
 * in sessionStorage. Only method, path (no query), status, X-Request-Id and
 * time are kept for API calls: no bodies, no headers. The server attaches the
 * matching log; `request_id` links an entry to its log lines.
 *
 * API failures are reported by `request()` / `fetchAllPages()` in api.ts
 * instead of patching `window.fetch`: the global would also catch third-party
 * and plugin code and make every fetch depend on this file, while api.ts is
 * the one place that already sees status, headers and aborts.
 *
 * Nothing in here may throw, and nothing may feed back into itself.
 */

export type ClientErrorKind = 'error' | 'unhandledrejection' | 'api'

export interface ClientError {
  kind: ClientErrorKind
  time: string
  message?: string
  source?: string
  method?: string
  path?: string
  status?: number
  request_id?: string
  count?: number
}

const STORAGE_KEY = 'filaman-client-errors'
export const MAX_CLIENT_ERRORS = 50
export const MAX_MESSAGE_LENGTH = 300
const MAX_PATH_LENGTH = 200
const MAX_REQUEST_ID_LENGTH = 64
/** At most this many records per window; further ones are dropped (error loops). */
const BURST_LIMIT = 100
const BURST_WINDOW_MS = 10_000
const DUPLICATE_WINDOW_MS = 1_000

let memory: ClientError[] = []
let recording = false
let burstStart = 0
let burstCount = 0
let installed = false

function clip(value: unknown, max: number): string {
  let text: string
  try {
    text = typeof value === 'string' ? value : value instanceof Error ? `${value.name}: ${value.message}` : String(value)
  } catch {
    text = '[unprintable]'
  }
  return text.length > max ? text.slice(0, max - 1) + '…' : text
}

/** Path without query/hash; long opaque segments (tokens) are replaced. */
export function safePath(url: string): string {
  try {
    const pathname = new URL(url, 'http://localhost').pathname
    return clip(
      pathname
        .split('/')
        .map(part => (part.length >= 24 && /^[\w.~%-]+$/.test(part) ? ':token' : part))
        .join('/'),
      MAX_PATH_LENGTH,
    )
  } catch {
    return '[invalid]'
  }
}

function load(): ClientError[] {
  try {
    const raw = sessionStorage.getItem(STORAGE_KEY)
    if (raw === null) return memory.slice()
    const parsed: unknown = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    return parsed.filter(item => item && typeof item === 'object' && typeof (item as ClientError).kind === 'string')
      .slice(-MAX_CLIENT_ERRORS) as ClientError[]
  } catch {
    return memory.slice()
  }
}

function save(list: ClientError[]): void {
  memory = list.slice()
  try {
    sessionStorage.setItem(STORAGE_KEY, JSON.stringify(list))
  } catch {
    // Storage full or blocked: the in-memory copy still serves this page.
  }
}

function sameEntry(a: ClientError, b: ClientError): boolean {
  return a.kind === b.kind && a.message === b.message && a.path === b.path && a.method === b.method
    && a.status === b.status && a.source === b.source
}

function record(entry: Omit<ClientError, 'time'>): void {
  if (recording) return // an error raised while recording must not record again
  recording = true
  try {
    const now = Date.now()
    if (now - burstStart > BURST_WINDOW_MS) {
      burstStart = now
      burstCount = 0
    }
    if (++burstCount > BURST_LIMIT) return
    const full: ClientError = { ...entry, time: new Date(now).toISOString() }
    const list = load()
    const last = list[list.length - 1]
    if (last && sameEntry(last, full) && now - Date.parse(last.time) <= DUPLICATE_WINDOW_MS) {
      last.count = Math.min((last.count ?? 1) + 1, 9999)
    } else {
      list.push(full)
    }
    save(list.slice(-MAX_CLIENT_ERRORS))
  } catch {
    // Never throw from error handling.
  } finally {
    recording = false
  }
}

export function getClientErrors(): ClientError[] {
  try {
    return load()
  } catch {
    return []
  }
}

export function clearClientErrors(): void {
  memory = []
  try {
    sessionStorage.removeItem(STORAGE_KEY)
  } catch {
    // ignore
  }
}

export interface ApiFailure {
  method?: string
  url: string
  /** 0 for a network failure without response. */
  status: number
  requestId?: string | null
  /** The raised error, if any: aborted requests are not recorded. */
  error?: unknown
}

export function isAbort(error: unknown): boolean {
  return typeof error === 'object' && error !== null && (error as { name?: string }).name === 'AbortError'
}

export function recordApiFailure(failure: ApiFailure): void {
  try {
    if (isAbort(failure.error)) return
    record({
      kind: 'api',
      method: clip((failure.method || 'GET').toUpperCase(), 10),
      path: safePath(failure.url),
      status: Number.isFinite(failure.status) ? failure.status : 0,
      request_id: failure.requestId ? clip(failure.requestId, MAX_REQUEST_ID_LENGTH) : undefined,
    })
  } catch {
    // ignore
  }
}

function onError(event: ErrorEvent): void {
  try {
    // Resource load errors (img/script) arrive here only when capturing; they have no message.
    const target = event.target as { tagName?: string } | null
    if (target && target !== (window as unknown) && target.tagName) return
    const source = event.filename ? `${safePath(event.filename)}:${event.lineno ?? 0}:${event.colno ?? 0}` : undefined
    record({ kind: 'error', message: clip(event.message || event.error || 'Unknown error', MAX_MESSAGE_LENGTH), source })
  } catch {
    // ignore
  }
}

function onRejection(event: PromiseRejectionEvent): void {
  try {
    if (isAbort(event.reason)) return
    record({ kind: 'unhandledrejection', message: clip(event.reason ?? 'Unhandled rejection', MAX_MESSAGE_LENGTH) })
  } catch {
    // ignore
  }
}

/** Register the global listeners once; later calls do nothing. */
export function installClientErrorCapture(): void {
  try {
    if (installed || typeof window === 'undefined') return
    installed = true
    window.addEventListener('error', onError)
    window.addEventListener('unhandledrejection', onRejection)
  } catch {
    // ignore
  }
}

/** Test helper: reset module state. */
export function _resetClientErrorsForTests(): void {
  if (typeof window !== 'undefined' && installed) {
    window.removeEventListener('error', onError)
    window.removeEventListener('unhandledrejection', onRejection)
  }
  installed = false
  recording = false
  burstStart = 0
  burstCount = 0
  memory = []
}
