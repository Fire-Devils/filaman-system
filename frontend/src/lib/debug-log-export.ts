export interface DebugLogEntry { ts: string; dir: string; topic: string; payload: unknown }

export interface DebugLogExport {
  exported_at: string
  filaman_version?: string
  printer_id: string
  driver_key?: string
  entry_count: number
  entries: DebugLogEntry[]
}

// Key names are split into lower-case words (camelCase, snake_case, kebab-case) and
// matched against this list, following backend/app/core/log_redaction.py.
const SECRET_KEY_RE = /pass|secret|token|apikey|accesscode|credential|privatekey|auth|cookie|session|serial|devid|email|ssid|psk|host|username|ipaddr|macaddr/
const SECRET_WORDS = new Set(['sn', 'ip', 'mac', 'user', 'pw', 'pwd'])
const SERIAL_KEY_RE = /serial|devid/
const SERIAL_WORDS = new Set(['sn'])
const MIN_SERIAL_LEN = 4

// Octets without leading zeros, so firmware versions like 01.01.03.00 stay readable.
const IPV4_RE = /\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b/g
const HEX = '[0-9A-Fa-f]{1,4}'
const IPV6_RE = new RegExp(`(?<![\\w:.])(?:(?:${HEX}:){7}${HEX}|(?:${HEX}(?::${HEX}){0,6})?::(?:${HEX}(?::${HEX}){0,6})?)(?![\\w:])`, 'g')
const MAC_RE = /(?<![\w:-])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![\w:-])/g
// Bambu Lab serial numbers, e.g. 01P00A123456789 (same shape as the backend redactor).
const BAMBU_SERIAL_RE = /\b\d{2}[A-Z]\d{2}[A-Z][0-9A-Z]{9}\b/g
// MQTT topics name the printer: device/<serial>/report, device/<serial>/request.
const TOPIC_DEVICE_RE = /(^|\/)device\/[^/]+/g
const URL_CREDS_RE = /\b([a-z][a-z0-9+.-]{1,15}:\/\/)[^\s/@:"'<>]{1,100}(?::[^\s/@"']{0,200})?@/gi
const EMAIL_RE = /[\w.%+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,6}/g

function keyWords(key: string): string[] {
  return key.replace(/([a-z0-9])([A-Z])/g, '$1_$2').toLowerCase().split(/[^a-z0-9]+/).filter(Boolean)
}

function isSecretKey(key: string): boolean {
  const words = keyWords(key)
  return words.some(w => SECRET_WORDS.has(w)) || SECRET_KEY_RE.test(words.join(''))
}

function isSerialKey(key: string): boolean {
  const words = keyWords(key)
  return words.some(w => SERIAL_WORDS.has(w)) || SERIAL_KEY_RE.test(words.join(''))
}

function collectSerials(value: unknown, out: Set<string>): void {
  if (Array.isArray(value)) {
    for (const v of value) collectSerials(v, out)
  } else if (value && typeof value === 'object') {
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
      if (isSerialKey(k) && typeof v === 'string' && v.length >= MIN_SERIAL_LEN) out.add(v)
      else collectSerials(v, out)
    }
  }
}

function redactString(s: string, serials: string[]): string {
  let r = s
  for (const sn of serials) r = r.split(sn).join('***')
  return r
    .replace(URL_CREDS_RE, '$1***@')
    .replace(EMAIL_RE, '***')
    .replace(BAMBU_SERIAL_RE, '***')
    .replace(MAC_RE, 'xx:xx:xx:xx:xx:xx')
    .replace(IPV6_RE, (m) => (m.includes(':') && m.length > 2 ? 'x::x' : m))
    .replace(IPV4_RE, 'x.x.x.x')
}

function redactValue(value: unknown, serials: string[]): unknown {
  if (typeof value === 'string') return redactString(value, serials)
  if (Array.isArray(value)) return value.map(v => redactValue(v, serials))
  if (value && typeof value === 'object') {
    const out: Record<string, unknown> = {}
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
      out[k] = isSecretKey(k) ? '***' : redactValue(v, serials)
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
    topic: redactString(String(e.topic ?? ''), serials).replace(TOPIC_DEVICE_RE, '$1device/***'),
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
