// @vitest-environment happy-dom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  MAX_CLIENT_ERRORS,
  MAX_MESSAGE_LENGTH,
  _resetClientErrorsForTests,
  clearClientErrors,
  getClientErrors,
  installClientErrorCapture,
  recordApiFailure,
  safePath,
} from './client-errors'
import { fetchAllPages, request } from './api'

function fireError(init: ErrorEventInit) {
  window.dispatchEvent(new ErrorEvent('error', init))
}

function fireRejection(reason: unknown) {
  const event = new Event('unhandledrejection') as Event & { reason?: unknown }
  event.reason = reason
  window.dispatchEvent(event)
}

beforeEach(() => {
  vi.useRealTimers()
  _resetClientErrorsForTests()
  sessionStorage.clear()
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  _resetClientErrorsForTests()
})

describe('capture', () => {
  it('records window errors with source position but without the query', () => {
    installClientErrorCapture()
    fireError({ message: 'x is not a function', filename: 'http://h/_astro/app.js?token=SECRET', lineno: 4, colno: 9 })
    const [entry] = getClientErrors()
    expect(entry).toMatchObject({ kind: 'error', message: 'x is not a function', source: '/_astro/app.js:4:9' })
    expect(JSON.stringify(entry)).not.toContain('SECRET')
    expect(Date.parse(entry.time)).not.toBeNaN()
  })

  it('records unhandled rejections for errors, strings and odd values', () => {
    installClientErrorCapture()
    fireRejection(new TypeError('bad thing'))
    fireRejection('plain text')
    fireRejection(undefined)
    fireRejection({ toString() { throw new Error('nope') } })
    const entries = getClientErrors()
    expect(entries.map(e => e.message)).toEqual(['TypeError: bad thing', 'plain text', 'Unhandled rejection', '[unprintable]'])
    expect(entries.every(e => e.kind === 'unhandledrejection')).toBe(true)
  })

  it('ignores aborted work', () => {
    installClientErrorCapture()
    fireRejection(new DOMException('aborted', 'AbortError'))
    recordApiFailure({ url: '/api/v1/x', status: 0, error: new DOMException('aborted', 'AbortError') })
    expect(getClientErrors()).toEqual([])
  })

  it('ignores failed resource loads (img/script targets)', () => {
    installClientErrorCapture()
    const img = document.createElement('img')
    const event = new ErrorEvent('error', { message: '' })
    Object.defineProperty(event, 'target', { value: img })
    window.dispatchEvent(event)
    expect(getClientErrors()).toEqual([])
  })

  it('installs listeners only once', () => {
    installClientErrorCapture()
    installClientErrorCapture()
    fireError({ message: 'once' })
    expect(getClientErrors()).toHaveLength(1)
  })

  it('does nothing before install', () => {
    fireError({ message: 'early' })
    expect(getClientErrors()).toEqual([])
  })

  it('limits message length', () => {
    installClientErrorCapture()
    fireError({ message: 'm'.repeat(5000) })
    const [entry] = getClientErrors()
    expect(entry.message!.length).toBeLessThanOrEqual(MAX_MESSAGE_LENGTH)
    expect(entry.message!.endsWith('…')).toBe(true)
  })
})

describe('api failures', () => {
  it('keeps method, path without query, status, request id and time only', () => {
    recordApiFailure({ method: 'post', url: '/api/v1/spools?search=secret&token=abc', status: 500, requestId: 'req-1' })
    const [entry] = getClientErrors()
    expect(entry).toMatchObject({ kind: 'api', method: 'POST', path: '/api/v1/spools', status: 500, request_id: 'req-1' })
    expect(Object.keys(entry).sort()).toEqual(['kind', 'method', 'path', 'request_id', 'status', 'time'])
    expect(JSON.stringify(entry)).not.toContain('secret')
  })

  it('defaults to GET and drops a missing request id', () => {
    recordApiFailure({ url: '/api/v1/x', status: 404 })
    const [entry] = getClientErrors()
    expect(entry.method).toBe('GET')
    expect('request_id' in entry).toBe(false)
  })

  it('replaces long opaque path segments', () => {
    expect(safePath('/api/v1/scan/' + 'a1B2c3D4'.repeat(5) + '/x?y=1')).toBe('/api/v1/scan/:token/x')
    expect(safePath('/api/v1/spools/12')).toBe('/api/v1/spools/12')
    expect(safePath('http://host:8000/api/v1/a#frag')).toBe('/api/v1/a')
  })

  it('limits request id and path length', () => {
    recordApiFailure({ url: '/' + 'p/'.repeat(500), status: 500, requestId: 'r'.repeat(500) })
    const [entry] = getClientErrors()
    expect(entry.path!.length).toBeLessThanOrEqual(200)
    expect(entry.request_id!.length).toBeLessThanOrEqual(64)
  })

  it('request() records an HTTP failure with the X-Request-Id and still throws', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{"detail":{"code":"x","message":"m"}}', {
      status: 500, headers: { 'X-Request-Id': 'abc-123' },
    })))
    await expect(request('/spools?secret=1')).rejects.toMatchObject({ status: 500 })
    expect(getClientErrors()).toEqual([expect.objectContaining({ kind: 'api', method: 'GET', path: '/api/v1/spools', status: 500, request_id: 'abc-123' })])
  })

  it('request() records a network failure with status 0 and rethrows it', async () => {
    const failure = new TypeError('Failed to fetch')
    vi.stubGlobal('fetch', vi.fn(async () => { throw failure }))
    await expect(request('/x', { method: 'DELETE' })).rejects.toBe(failure)
    expect(getClientErrors()).toEqual([expect.objectContaining({ method: 'DELETE', status: 0 })])
  })

  it('request() does not record aborted requests', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new DOMException('aborted', 'AbortError') }))
    await expect(request('/x')).rejects.toThrow()
    expect(getClientErrors()).toEqual([])
  })

  it('request() does not record successes and never stores bodies or headers', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200 })))
    await request('/ok', { method: 'POST', body: JSON.stringify({ password: 'hunter2' }) })
    expect(getClientErrors()).toEqual([])
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{"password":"hunter2"}', { status: 400 })))
    await request('/bad', { method: 'POST', body: JSON.stringify({ password: 'hunter2' }), headers: { Authorization: 'Bearer zzz' } }).catch(() => {})
    const raw = sessionStorage.getItem('filaman-client-errors') ?? ''
    expect(raw).not.toContain('hunter2')
    expect(raw).not.toContain('Bearer')
  })

  it('fetchAllPages records failing pages', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('', { status: 503, headers: { 'X-Request-Id': 'p-1' } })))
    await expect(fetchAllPages('/api/v1/spools?x=1')).rejects.toThrow()
    expect(getClientErrors()).toEqual([expect.objectContaining({ path: '/api/v1/spools', status: 503, request_id: 'p-1' })])
  })
})

describe('ring buffer', () => {
  it('keeps the newest 50', () => {
    for (let i = 0; i < 80; i++) recordApiFailure({ url: `/api/v1/r${i}`, status: 500 })
    const entries = getClientErrors()
    expect(entries).toHaveLength(MAX_CLIENT_ERRORS)
    expect(entries[0].path).toBe('/api/v1/r30')
    expect(entries.at(-1)!.path).toBe('/api/v1/r79')
  })

  it('survives a reload (sessionStorage) and clears on demand', () => {
    recordApiFailure({ url: '/api/v1/a', status: 500 })
    _resetClientErrorsForTests()
    expect(getClientErrors()).toHaveLength(1)
    clearClientErrors()
    expect(getClientErrors()).toEqual([])
    expect(sessionStorage.getItem('filaman-client-errors')).toBeNull()
  })

  it('merges identical errors in a burst into one entry with a count', () => {
    installClientErrorCapture()
    for (let i = 0; i < 5; i++) fireError({ message: 'same' })
    const entries = getClientErrors()
    expect(entries).toHaveLength(1)
    expect(entries[0].count).toBe(5)
  })

  it('keeps distinct errors apart', () => {
    installClientErrorCapture()
    fireError({ message: 'a' })
    fireError({ message: 'b' })
    expect(getClientErrors()).toHaveLength(2)
  })

  it('drops floods: a loop of different errors cannot grow without bound', () => {
    installClientErrorCapture()
    for (let i = 0; i < 1000; i++) fireError({ message: `loop ${i}` })
    expect(getClientErrors().length).toBeLessThanOrEqual(MAX_CLIENT_ERRORS)
    expect(getClientErrors().at(-1)!.message).toBe('loop 99')
  })

  it('does not recurse when storage itself raises error events', () => {
    installClientErrorCapture()
    const setItem = vi.spyOn(sessionStorage, 'setItem').mockImplementation(() => {
      fireError({ message: 'raised while saving' })
      throw new Error('quota')
    })
    expect(() => fireError({ message: 'outer' })).not.toThrow()
    expect(setItem).toHaveBeenCalledTimes(1)
  })
})

describe('never throws', () => {
  it('works when sessionStorage is unavailable (memory fallback)', () => {
    vi.spyOn(sessionStorage, 'getItem').mockImplementation(() => { throw new Error('blocked') })
    vi.spyOn(sessionStorage, 'setItem').mockImplementation(() => { throw new Error('blocked') })
    vi.spyOn(sessionStorage, 'removeItem').mockImplementation(() => { throw new Error('blocked') })
    expect(() => recordApiFailure({ url: '/api/v1/x', status: 500 })).not.toThrow()
    expect(getClientErrors()).toHaveLength(1)
    expect(() => clearClientErrors()).not.toThrow()
    expect(getClientErrors()).toEqual([])
  })

  it('ignores corrupt storage content', () => {
    sessionStorage.setItem('filaman-client-errors', '{not json')
    expect(getClientErrors()).toEqual([])
    sessionStorage.setItem('filaman-client-errors', '{"a":1}')
    expect(getClientErrors()).toEqual([])
    sessionStorage.setItem('filaman-client-errors', JSON.stringify([1, null, { kind: 'api', time: 't' }]))
    expect(getClientErrors()).toHaveLength(1)
    expect(() => recordApiFailure({ url: '/x', status: 500 })).not.toThrow()
  })

  it('handles garbage input', () => {
    expect(() => recordApiFailure({ url: undefined as unknown as string, status: NaN })).not.toThrow()
    expect(() => recordApiFailure({ url: 'http://[bad', status: 500, method: 5 as unknown as string })).not.toThrow()
  })
})
