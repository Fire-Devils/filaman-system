export interface DebugLogEntry { ts: string; dir: string; topic: string; payload: unknown }

export interface DebugLogExport {
  exported_at: string
  filaman_version?: string
  printer_id: string
  driver_key?: string
  entry_count: number
  entries: DebugLogEntry[]
}

const REDACT_KEYS = new Set(['sn', 'serial', 'serial_number', 'dev_id', 'access_code', 'password', 'token', 'ip', 'ip_address', 'host'])
const SERIAL_KEYS = new Set(['sn', 'serial', 'serial_number', 'dev_id'])
// Octets without leading zeros, so firmware versions like 01.01.03.00 stay readable.
const IPV4_RE = /\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b/g
const MIN_SERIAL_LEN = 4

function collectSerials(value: unknown, out: Set<string>): void {
  if (Array.isArray(value)) {
    for (const v of value) collectSerials(v, out)
  } else if (value && typeof value === 'object') {
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
      if (SERIAL_KEYS.has(k.toLowerCase()) && typeof v === 'string' && v.length >= MIN_SERIAL_LEN) out.add(v)
      else collectSerials(v, out)
    }
  }
}

function redactString(s: string, serials: string[]): string {
  let r = s
  for (const sn of serials) r = r.split(sn).join('***')
  return r.replace(IPV4_RE, 'x.x.x.x')
}

function redactValue(value: unknown, serials: string[]): unknown {
  if (typeof value === 'string') return redactString(value, serials)
  if (Array.isArray(value)) return value.map(v => redactValue(v, serials))
  if (value && typeof value === 'object') {
    const out: Record<string, unknown> = {}
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
      out[k] = REDACT_KEYS.has(k.toLowerCase()) ? '***' : redactValue(v, serials)
    }
    return out
  }
  return value
}

/** Returns a redacted deep copy of the entries; the input is not mutated. */
export function redactDebugEntries(entries: DebugLogEntry[]): DebugLogEntry[] {
  const found = new Set<string>()
  for (const e of entries) collectSerials(e.payload, found)
  const serials = [...found].sort((a, b) => b.length - a.length)
  return entries.map(e => ({
    ...e,
    topic: redactString(String(e.topic ?? ''), serials),
    payload: redactValue(e.payload, serials),
  }))
}

export function buildDebugExport(
  entries: DebugLogEntry[],
  meta: { printerId: string; driverKey?: string; version?: string; now?: Date },
): DebugLogExport {
  const redacted = redactDebugEntries(entries)
  const out: DebugLogExport = {
    exported_at: (meta.now ?? new Date()).toISOString(),
    printer_id: meta.printerId,
    entry_count: redacted.length,
    entries: redacted,
  }
  if (meta.version) out.filaman_version = meta.version
  if (meta.driverKey) out.driver_key = meta.driverKey
  return out
}

export function debugExportFilename(printerId: string, now: Date = new Date()): string {
  const p = (n: number) => String(n).padStart(2, '0')
  const stamp = `${now.getFullYear()}${p(now.getMonth() + 1)}${p(now.getDate())}-${p(now.getHours())}${p(now.getMinutes())}${p(now.getSeconds())}`
  return `filaman-mqtt-printer-${printerId}-${stamp}.json`
}
