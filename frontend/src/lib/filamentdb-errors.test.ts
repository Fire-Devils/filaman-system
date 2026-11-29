// @vitest-environment happy-dom
import { describe, expect, it } from 'vitest'
import { fdbDetailMessage } from './filamentdb-errors'
import { setLang } from './i18n'

describe('fdbDetailMessage', () => {
  it('translates known backend codes', () => {
    setLang('de')
    expect(fdbDetailMessage({ detail: { code: 'sync_failed', message: 'raw' } }, 'x')).toBe('Der Abgleich mit der FilaMan-DB ist fehlgeschlagen.')
    expect(fdbDetailMessage({ detail: { code: 'connection_failed', message: 'raw' } }, 'x')).toContain('Verbindung')
    expect(fdbDetailMessage({ detail: { code: 'internal_error', message: 'boom', type: 'ValueError' } }, 'x')).toContain('Interner Fehler')
  })

  it('falls back to the message, then to the fallback text', () => {
    expect(fdbDetailMessage({ detail: { code: 'other', message: 'Eigene Meldung' } }, 'fb')).toBe('Eigene Meldung')
    expect(fdbDetailMessage({ detail: {} }, 'fb')).toBe('fb')
    expect(fdbDetailMessage(null, 'fb')).toBe('fb')
    expect(fdbDetailMessage({ detail: 'string' }, 'fb')).toBe('fb')
  })
})
