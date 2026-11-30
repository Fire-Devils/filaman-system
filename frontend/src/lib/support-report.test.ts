// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  HANDOFF_PREFIX, HANDOFF_TTL_MS, _resetServerErrorForTests, buildReportUrl, isReportableServerError, mayOfferReportLink,
  mergeClientErrors, parseReportParams, rememberServerError, reportPagePath, sweepHandoffs, takeHandoff, takeServerErrorFor,
} from './support-report'
import { ApiError, request } from './api'
import { _resetClientErrorsForTests } from './client-errors'

beforeEach(() => { localStorage.clear(); sessionStorage.clear(); _resetClientErrorsForTests(); _resetServerErrorForTests() })
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

describe('reportPagePath', () => {
  it('drops query and hash and anonymises ids, uuids, hex and long segments', () => {
    expect(reportPagePath('/spools/42/edit?token=secret#x')).toBe('/spools/:id/edit')
    expect(reportPagePath('/print-jobs/3f2b8c1e-1111-4222-8333-444455556666')).toBe('/print-jobs/:id')
    expect(reportPagePath('/x/deadbeefcafe')).toBe('/x/:id')
    expect(reportPagePath('/login/' + 'z'.repeat(30))).toBe('/login/:token')
    expect(reportPagePath('/')).toBe('/')
    expect(reportPagePath('/filaments/colors/')).toBe('/filaments/colors')
  })
})

describe('handoff', () => {
  const seedErrors = () => sessionStorage.setItem('filaman-client-errors', JSON.stringify([
    { kind: 'api', time: new Date().toISOString(), method: 'GET', path: '/api/v1/spools', status: 500, request_id: 'abc-123' },
  ]))

  it('puts only a random id in the URL and the context in localStorage', () => {
    seedErrors()
    const url = buildReportUrl({ pathname: '/spools/7', requestId: 'req-1' })
    const params = new URL(url, 'http://x').searchParams
    expect(params.get('report')).toBe('1')
    expect(params.get('handoff')).toMatch(/^[a-f0-9]{32}$/)
    expect(url).not.toContain('req-1')
    expect(url).not.toContain('spools')
    const stored = JSON.parse(localStorage.getItem(HANDOFF_PREFIX + params.get('handoff'))!)
    expect(stored).toMatchObject({ v: 1, page: '/spools/:id', request_id: 'req-1' })
    expect(stored.errors).toHaveLength(1)
  })

  it('is read exactly once and deleted immediately', () => {
    seedErrors()
    const id = new URL(buildReportUrl({ pathname: '/spools' }), 'http://x').searchParams.get('handoff')!
    const first = takeHandoff(id)
    expect(first?.page).toBe('/spools')
    expect(first?.errors?.[0].status).toBe(500)
    expect(localStorage.getItem(HANDOFF_PREFIX + id)).toBeNull()
    expect(takeHandoff(id)).toBeNull()
  })

  it('rejects expired, malformed and foreign entries', () => {
    const id = 'a'.repeat(32)
    localStorage.setItem(HANDOFF_PREFIX + id, JSON.stringify({ v: 1, t: Date.now() - HANDOFF_TTL_MS - 1, page: '/x', errors: [] }))
    expect(takeHandoff(id)).toBeNull()
    expect(localStorage.getItem(HANDOFF_PREFIX + id)).toBeNull()
    localStorage.setItem(HANDOFF_PREFIX + id, 'not json')
    expect(takeHandoff(id)).toBeNull()
    localStorage.setItem(HANDOFF_PREFIX + id, JSON.stringify({ v: 2, t: Date.now() }))
    expect(takeHandoff(id)).toBeNull()
    expect(takeHandoff('../etc')).toBeNull()
    expect(takeHandoff(null)).toBeNull()
  })

  it('validates the structure: bad kinds, bad request ids and bad pages are dropped, lengths clipped', () => {
    const id = 'b'.repeat(32)
    localStorage.setItem(HANDOFF_PREFIX + id, JSON.stringify({
      v: 1, t: Date.now(), page: 'javascript:alert(1)', request_id: 'bad id!',
      errors: [{ kind: 'evil', time: 'x' }, 'str', null, { kind: 'error', time: 't', message: 'm'.repeat(1000) }, { kind: 'api', time: 't', request_id: '<script>', status: 500 }],
    }))
    const context = takeHandoff(id)!
    expect(context.page).toBeUndefined()
    expect(context.request_id).toBeUndefined()
    expect(context.errors).toHaveLength(2)
    expect(context.errors![0].message!.length).toBeLessThanOrEqual(300)
    expect(context.errors![1].request_id).toBeUndefined()
  })

  it('sweeps stale entries when a new one is created', () => {
    localStorage.setItem(HANDOFF_PREFIX + 'c'.repeat(32), JSON.stringify({ v: 1, t: 1 }))
    buildReportUrl({ pathname: '/' })
    expect(localStorage.getItem(HANDOFF_PREFIX + 'c'.repeat(32))).toBeNull()
    sweepHandoffs()
  })

  it('falls back to a bare URL when storage is blocked', () => {
    vi.stubGlobal('localStorage', { length: 0, key: () => null, getItem: () => null, removeItem: () => undefined, setItem: () => { throw new Error('blocked') } })
    expect(buildReportUrl({ pathname: '/' })).toBe('/support?report=1')
  })

  it('parses only the expected parameters', () => {
    expect(parseReportParams('?report=1&handoff=' + 'a'.repeat(32))).toEqual({ report: true, handoff: 'a'.repeat(32) })
    expect(parseReportParams('?report=1&handoff=zzz')).toEqual({ report: true, handoff: null })
    expect(parseReportParams('')).toEqual({ report: false, handoff: null })
  })
})

describe('mergeClientErrors', () => {
  const e = (time: string, message: string) => ({ kind: 'error' as const, time, message })
  it('sorts by time, drops duplicates and keeps the last 50', () => {
    const merged = mergeClientErrors([e('2026-01-01T00:00:03Z', 'c'), e('2026-01-01T00:00:01Z', 'a')], [e('2026-01-01T00:00:01Z', 'a'), e('2026-01-01T00:00:02Z', 'b')])
    expect(merged.map(x => x.message)).toEqual(['a', 'b', 'c'])
    const many = Array.from({ length: 60 }, (_, i) => e(new Date(i * 1000).toISOString(), String(i)))
    expect(mergeClientErrors(many.slice(0, 30), many.slice(30))).toHaveLength(50)
    expect(mergeClientErrors(many.slice(0, 30), many.slice(30)).at(-1)!.message).toBe('59')
    expect(mergeClientErrors(undefined, [])).toEqual([])
  })
})

describe('error link conditions', () => {
  const ok = { status: 500, requestId: 'req-ABC-1', url: '/api/v1/spools' }

  it('offers the link for 500 and 501/505+ with an X-Request-Id only', () => {
    expect(isReportableServerError(ok)).toBe(true)
    expect(isReportableServerError({ ...ok, status: 501 })).toBe(true)
    expect(isReportableServerError({ ...ok, status: 505 })).toBe(true)
    expect(isReportableServerError({ ...ok, status: 599 })).toBe(true)
    for (const status of [502, 503, 504, 400, 401, 404, 409, 422, 429, 0, 200]) expect(isReportableServerError({ ...ok, status })).toBe(false)
  })

  it('needs a strict request id and never applies to support endpoints', () => {
    expect(isReportableServerError({ ...ok, requestId: null })).toBe(false)
    expect(isReportableServerError({ ...ok, requestId: '' })).toBe(false)
    expect(isReportableServerError({ ...ok, requestId: 'a'.repeat(65) })).toBe(false)
    expect(isReportableServerError({ ...ok, requestId: 'a b' })).toBe(false)
    expect(isReportableServerError({ ...ok, url: '/api/v1/support/tickets' })).toBe(false)
    expect(isReportableServerError({ ...ok, url: '/api/v1/support/status?x=1' })).toBe(false)
    expect(isReportableServerError({ ...ok, url: '/api/v1/supported' })).toBe(true)
  })

  it('is not offered on the login or support page', () => {
    expect(mayOfferReportLink('/login')).toBe(false)
    expect(mayOfferReportLink('/login/')).toBe(false)
    expect(mayOfferReportLink('/support')).toBe(false)
    expect(mayOfferReportLink('/spools')).toBe(true)
  })

  it('gives at most one link per error message', () => {
    rememberServerError({ message: 'Database exploded', requestId: 'req-1', status: 500 }, '/api/v1/spools', 1000)
    expect(takeServerErrorFor('Failed: Database exploded', 1500)).toBe('req-1')
    expect(takeServerErrorFor('Failed: Database exploded', 1600)).toBeNull()
  })

  it('does not attribute an old or unrelated message', () => {
    rememberServerError({ message: 'Database exploded', requestId: 'req-1', status: 500 }, '/api/v1/spools', 1000)
    expect(takeServerErrorFor('something else', 1000 + 10_000)).toBeNull()
    rememberServerError({ message: 'Database exploded', requestId: 'req-2', status: 500 }, '/api/v1/spools', 1000)
    expect(takeServerErrorFor('x', 1000 + 40_000)).toBeNull()
  })

  it('does not remember 4xx, 503 or support errors', () => {
    rememberServerError({ message: 'm', requestId: 'req-1', status: 404 }, '/api/v1/spools', 1000)
    rememberServerError({ message: 'm', requestId: 'req-1', status: 503 }, '/api/v1/spools', 1000)
    rememberServerError({ message: 'm', requestId: 'req-1', status: 500 }, '/api/v1/support/tickets', 1000)
    expect(takeServerErrorFor('m', 1001)).toBeNull()
  })

  it('request() remembers a 500 with X-Request-Id and exposes it on the ApiError', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: { code: 'boom', message: 'Kaputt hier' } }), { status: 500, headers: { 'X-Request-Id': 'rid-9' } })))
    const error = (await request('/spools').catch(e => e)) as ApiError
    expect(error).toBeInstanceOf(ApiError)
    expect(error.requestId).toBe('rid-9')
    expect(takeServerErrorFor('Fehler: Kaputt hier')).toBe('rid-9')
  })

  it('request() does not remember a proxy 500 without X-Request-Id or a 404', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('', { status: 500 })))
    await request('/spools').catch(() => undefined)
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 404, headers: { 'X-Request-Id': 'rid-1' } })))
    await request('/spools').catch(() => undefined)
    expect(takeServerErrorFor('HTTP 500')).toBeNull()
  })
})
