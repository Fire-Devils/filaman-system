/** Fehleranzeige der Import-Seite: übersetzt Backend-Codes, sonst Rückfall auf die Meldung. */

import { t } from './i18n'

const KNOWN_CODES = ['sync_failed', 'connection_failed', 'internal_error']

/** `data` ist der JSON-Body einer Fehlerantwort (`{ detail: { code, message } }`). */
export function fdbDetailMessage(data: unknown, fallback: string): string {
  const detail = (data as { detail?: { code?: unknown; message?: unknown } } | null | undefined)?.detail
  const code = typeof detail?.code === 'string' ? detail.code : ''
  if (code && KNOWN_CODES.includes(code)) {
    const key = `filamentdb.apiErrors.${code}`
    const text = t(key)
    if (text !== key) return text
  }
  const message = typeof detail?.message === 'string' ? detail.message : ''
  return message || fallback
}
