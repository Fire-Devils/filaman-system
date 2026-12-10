import { describe, expect, it } from 'vitest'
import {
  MAX_DATA_FILE_BYTES, MAX_SCREENSHOT_BYTES, acceptScreenshots, checkDataFile, formatKb, isDataFile, buildCreatePayload, buildFormData, buildMessagePayload, canClose, canReply,
  describeSupportError, outdatedHints, retryAfterSeconds, safeAttachmentUrl, seconds, validateReply, validateTicketForm,
  type TicketForm,
} from './support'
import { ApiError } from './api'

const base: TicketForm = { type: 'bug', handbookKey: null, title: 'Spule fehlt', body: 'x'.repeat(30), steps: 'öffnen, klicken, absturz', senderName: 'Manuel', logsConfirmed: true }
const file = (name: string, type: string, size: number) => new File([new Uint8Array(size)], name, { type })

describe('validateTicketForm', () => {
  it('accepts a complete bug report', () => {
    expect(validateTicketForm(base)).toEqual({})
  })
  it('requires a type first', () => {
    expect(Object.keys(validateTicketForm({ ...base, type: null }))).toEqual(['type'])
  })
  it('checks lengths of title (5-120), body (20-10000), name (1-100)', () => {
    expect(validateTicketForm({ ...base, title: 'abcd' }).title?.vars).toEqual({ min: 5, max: 120 })
    expect(validateTicketForm({ ...base, title: 'a'.repeat(121) }).title).toBeDefined()
    expect(validateTicketForm({ ...base, title: 'a'.repeat(120) }).title).toBeUndefined()
    expect(validateTicketForm({ ...base, body: 'a'.repeat(19) }).body).toBeDefined()
    expect(validateTicketForm({ ...base, body: 'a'.repeat(10001) }).body).toBeDefined()
    expect(validateTicketForm({ ...base, senderName: '   ' }).name?.key).toBe('support.validation.required')
    expect(validateTicketForm({ ...base, senderName: 'n'.repeat(101) }).name).toBeDefined()
  })
  it('limits steps to 5000 characters', () => {
    expect(validateTicketForm({ ...base, steps: 'a'.repeat(5000) }).steps).toBeUndefined()
    expect(validateTicketForm({ ...base, steps: 'a'.repeat(5001) }).steps?.vars).toEqual({ min: 5, max: 5000 })
  })
  it('needs steps and the log confirmation for bugs only', () => {
    expect(validateTicketForm({ ...base, steps: '' }).steps).toBeDefined()
    expect(validateTicketForm({ ...base, logsConfirmed: false }).logs?.key).toBe('support.validation.confirmLogs')
    const feature = { ...base, type: 'feature' as const, steps: '', logsConfirmed: false }
    expect(validateTicketForm(feature)).toEqual({})
  })
  it('needs a valid handbook topic for questions', () => {
    const question = { ...base, type: 'question' as const, steps: '', logsConfirmed: false }
    expect(validateTicketForm(question).topic).toBeDefined()
    expect(validateTicketForm({ ...question, handbookKey: 'spools' })).toEqual({})
    expect(validateTicketForm({ ...question, handbookKey: 'bad key!' }).topic).toBeDefined()
  })
  it('validates replies', () => {
    expect(validateReply('a', false, false).body).toBeDefined()
    expect(validateReply('ok', false, false)).toEqual({})
    expect(validateReply('ok', true, false).logs).toBeDefined()
    expect(validateReply('ok', true, true)).toEqual({})
  })
})

describe('screenshots', () => {
  it('accepts png/jpeg/webp up to 3 files of 2 MB', () => {
    const result = acceptScreenshots([], [file('a.png', 'image/png', 10), file('b.jpg', 'image/jpeg', 10), file('c.webp', 'image/webp', 10), file('d.png', 'image/png', 10)])
    expect(result.files.map(f => f.name)).toEqual(['a.png', 'b.jpg', 'c.webp'])
    expect(result.rejected).toEqual([{ name: 'd.png', reason: 'count' }])
  })
  it('rejects wrong types and oversized files', () => {
    const result = acceptScreenshots([], [file('a.gif', 'image/gif', 10), file('big.png', 'image/png', MAX_SCREENSHOT_BYTES + 1), file('ok.png', 'image/png', MAX_SCREENSHOT_BYTES)])
    expect(result.files.map(f => f.name)).toEqual(['ok.png'])
    expect(result.rejected.map(r => r.reason)).toEqual(['type', 'size'])
  })
})

describe('payloads', () => {
  const ctx = { language: 'de', browserErrors: Array.from({ length: 60 }, (_, i) => ({ kind: 'error' as const, time: String(i) })), page: '/spools/:id', requestId: 'req-1' }

  it('builds a bug payload with logs, browser errors (max 50), page and request id', () => {
    const payload = buildCreatePayload({ ...base, title: '  Spule fehlt ' }, ctx)
    expect(payload).toMatchObject({ type: 'bug', title: 'Spule fehlt', sender_name: 'Manuel', language: 'de', logs_confirmed: true, steps: base.steps, page: '/spools/:id', request_id: 'req-1' })
    expect((payload.browser_errors as unknown[]).length).toBe(50)
    expect(payload).not.toHaveProperty('handbook_key')
  })
  it('drops an invalid request id and leaves bug-only fields out of other types', () => {
    expect(buildCreatePayload(base, { ...ctx, requestId: 'bad id' })).not.toHaveProperty('request_id')
    const feature = buildCreatePayload({ ...base, type: 'feature', logsConfirmed: true }, ctx)
    expect(feature).toMatchObject({ type: 'feature', logs_confirmed: false })
    const feedback = buildCreatePayload({ ...base, type: 'feedback', logsConfirmed: true }, ctx)
    expect(feedback).toMatchObject({ type: 'feedback', logs_confirmed: false })
    for (const key of ['steps', 'browser_errors', 'page', 'request_id', 'handbook_key']) expect(feedback).not.toHaveProperty(key)
    for (const key of ['steps', 'browser_errors', 'page', 'request_id', 'handbook_key']) expect(feature).not.toHaveProperty(key)
    const question = buildCreatePayload({ ...base, type: 'question', handbookKey: 'spools' }, ctx)
    expect(question).toMatchObject({ type: 'question', handbook_key: 'spools' })
  })
  it('builds message payloads and multipart bodies', () => {
    expect(buildMessagePayload({ body: ' hi ', attachLog: false, logsConfirmed: true, browserErrors: [] })).toEqual({ body: 'hi', attach_log: false, logs_confirmed: false })
    const withLog = buildMessagePayload({ body: 'hi', attachLog: true, logsConfirmed: true, browserErrors: [{ kind: 'error', time: 't' }] })
    expect(withLog).toMatchObject({ attach_log: true, logs_confirmed: true })
    const data = buildFormData({ a: 1 }, [file('a.png', 'image/png', 3), file('b.png', 'image/png', 3)])
    expect(JSON.parse(data.get('payload') as string)).toEqual({ a: 1 })
    expect(data.getAll('screenshots')).toHaveLength(2)
  })
})

describe('errors and helpers', () => {
  it('maps known codes and reads retry_after from the body or the header', () => {
    const limited = new ApiError(429, 'support_sync_cooldown', 'wait', { retry_after: 42 })
    expect(describeSupportError(limited)).toMatchObject({ key: 'support.error.support_sync_cooldown', retryAfter: 42, keyInvalid: false })
    expect(retryAfterSeconds(new ApiError(429, 'x', 'm', undefined, '30'))).toBe(30)
    expect(describeSupportError(new ApiError(409, 'support_key_invalid', 'k')).keyInvalid).toBe(true)
    expect(describeSupportError(new ApiError(422, 'whatever', 'Titel zu kurz')).key).toBe('support.error.validation_error')
    expect(describeSupportError(new ApiError(500, 'support_log_failed', 'n')).key).toBe('support.error.support_log_failed')
    expect(describeSupportError(new ApiError(500, 'x', 'HTTP 500')).key).toBe('support.error.server')
    expect(describeSupportError(new TypeError('fetch')).key).toBe('support.error.network')
  })
  it('knows when a ticket accepts replies', () => {
    const open = { connected: true, is_draft: false, closed_at: null, status: 'new' as const }
    expect(canReply(open)).toBe(true)
    expect(canClose(open)).toBe(true)
    expect(canReply({ ...open, connected: false })).toBe(false)
    expect(canReply({ ...open, is_draft: true })).toBe(false)
    expect(canReply({ ...open, status: 'rejected' })).toBe(false)
    expect(canReply({ ...open, closed_at: '2026-01-01' })).toBe(false)
  })
  it('only allows attachment urls under the support endpoint', () => {
    expect(safeAttachmentUrl('/api/v1/support/tickets/5/attachments/9')).toBe('/api/v1/support/tickets/5/attachments/9')
    for (const bad of ['https://evil.example/x.png', 'javascript:alert(1)', '/api/v1/support/tickets/5/attachments/9/../../x', '//evil.example/a', null, 5]) expect(safeAttachmentUrl(bad)).toBeNull()
  })
  it('reads outdated hints from the version check', () => {
    expect(outdatedHints({ update_available: true, latest_version: '2.1.0', latest_plugins: [{ name: 'A', version: '1', is_installed: true, update_available: true }, { name: 'B', is_installed: false, update_available: true }] }))
      .toEqual({ core: '2.1.0', plugins: [{ name: 'A', version: '1' }] })
    expect(outdatedHints(null)).toEqual({ core: null, plugins: [] })
  })
  it('counts seconds until a time', () => {
    expect(seconds(new Date(10_500).toISOString(), 10_000)).toBe(1)
    expect(seconds(null)).toBe(0)
    expect(seconds(new Date(5_000).toISOString(), 10_000)).toBe(0)
  })
})

describe('data file', () => {
  const json = (name: string, content: string) => new File([content], name, { type: 'application/json' })

  it('accepts a JSON object or array with a .json name', async () => {
    expect(await checkDataFile(json('a.json', '{"a":1}'))).toBeNull()
    expect(await checkDataFile(json('A.JSON', '[1]'))).toBeNull()
  })

  it('names the reason for a rejected file', async () => {
    expect(await checkDataFile(json('a.txt', '{}'))).toBe('name')
    expect(await checkDataFile(json('a.json', ''))).toBe('empty')
    expect(await checkDataFile(json('a.json', 'nope'))).toBe('json')
    expect(await checkDataFile(json('a.json', '"text"'))).toBe('json')
    expect(await checkDataFile(json('a.json', 'null'))).toBe('json')
    expect(await checkDataFile(new File([new Uint8Array(MAX_DATA_FILE_BYTES + 1)], 'a.json'))).toBe('size')
  })

  it('appends the file as data_file, only when given', () => {
    const f = json('d.json', '{}')
    expect(buildFormData({ a: 1 }, [], f).getAll('data_file')).toHaveLength(1)
    expect(buildFormData({ a: 1 }, []).has('data_file')).toBe(false)
  })

  it('treats a missing kind as screenshot and rounds sizes up to at least 1 KB', () => {
    expect(isDataFile({ kind: 'data_file' })).toBe(true)
    expect(isDataFile({})).toBe(false)
    expect(isDataFile({ kind: 'screenshot' })).toBe(false)
    expect(formatKb(10)).toBe('1 KB')
    expect(formatKb(3000)).toBe('3 KB')
  })
})
