// @vitest-environment happy-dom
import { readFileSync } from 'node:fs'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { initSupportPage, type SupportDeps } from './support-page'
import { ApiError } from './api'
import { setLang, t, translatePage } from './i18n'
import { HANDOFF_PREFIX } from './support-report'
import type { SupportApi } from './support-api'
import type { SupportStatus, TicketDetail, TicketSummary } from './support'

const astro = readFileSync('src/pages/support.astro', 'utf8')
const markup = astro.match(/(<div class="support-page">[\s\S]*?)\n\s*<script>/)![1]

const status = (over: Partial<SupportStatus> = {}): SupportStatus => ({
  unread_count: 0, last_sync_at: '2026-11-30T10:00:00Z', next_sync_allowed_at: null, open_tickets: 1, display_name: 'Manuel', is_admin: false, language: 'de', ...over,
})
const summary = (over: Partial<TicketSummary> = {}): TicketSummary => ({
  id: 1, client_ref: 'r', type: 'bug', status: 'new', is_draft: false, connected: true, title: 'Spule fehlt', fixed_in_version: null, has_log: true,
  send_error: null, unread: false, created_at: '2026-11-29T10:00:00Z', updated_at: '2026-11-30T09:00:00Z', closed_at: null, message_count: 0, draft_message_count: 0, ...over,
})
const detail = (over: Partial<TicketDetail> = {}): TicketDetail => ({
  ...summary(), body: 'Beschreibung des Problems', steps: 'Schritt eins', handbook_key: null, language: 'de', sender_name: 'Manuel', attachments: [], messages: [], ...over,
})

let currentStatus = status()
let tickets: TicketSummary[] = []
let api: { [K in keyof SupportApi]: ReturnType<typeof vi.fn> }
let deps: SupportDeps
let confirmAnswer = true
let controller: AbortController
let search = ''
let nowMs = Date.parse('2026-11-30T12:00:00Z')

const settle = () => new Promise(resolve => setTimeout(resolve, 0))
const $ = <T extends HTMLElement = HTMLElement>(selector: string) => document.querySelector<T>(selector)!
const byText = (selector: string, text: string) => Array.from(document.querySelectorAll<HTMLElement>(selector)).find(node => node.textContent?.trim() === text)!
const click = (node: Element) => node.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
const type = (node: HTMLInputElement | HTMLTextAreaElement, value: string) => { node.value = value; node.dispatchEvent(new Event('input', { bubbles: true })) }
const check = (node: HTMLInputElement, checked = true) => { node.checked = checked; node.dispatchEvent(new Event('change', { bubbles: true })) }
const submit = (form: Element) => form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
const pick = (select: HTMLSelectElement, value: string) => { select.value = value; select.dispatchEvent(new Event('change', { bubbles: true })) }
const png = (name = 'a.png', size = 10, mime = 'image/png') => new File([new Uint8Array(size)], name, { type: mime })
const choose = (input: HTMLInputElement, files: File[]) => {
  Object.defineProperty(input, 'files', { value: files, configurable: true })
  input.dispatchEvent(new Event('change', { bubbles: true }))
}
const payloadOf = (call: unknown[]) => JSON.parse((call[0] as FormData).get('payload') as string)

async function start() {
  controller = new AbortController()
  await initSupportPage(deps, controller.signal)
}

beforeEach(() => {
  setLang('de')
  localStorage.clear()
  sessionStorage.clear()
  document.body.innerHTML = markup
  translatePage()
  currentStatus = status()
  tickets = []
  confirmAnswer = true
  search = ''
  nowMs = Date.parse('2026-11-30T12:00:00Z')
  api = {
    status: vi.fn(async () => currentStatus), tickets: vi.fn(async () => ({ items: tickets })), ticket: vi.fn(async (id: string | number) => detail({ id: Number(id) })),
    create: vi.fn(async () => detail()), reply: vi.fn(async () => detail()), resend: vi.fn(async () => detail()), close: vi.fn(async () => detail({ closed_at: '2026-11-30T11:00:00Z' })),
    remove: vi.fn(async () => ({})), removeMessage: vi.fn(async () => ({})), markRead: vi.fn(async () => ({})),
    sync: vi.fn(async () => ({ synced: true, last_sync_at: '2026-11-30T12:00:00Z', next_sync_allowed_at: null })),
    logPreview: vi.fn(async () => ({ log: 'LOG <b>line</b>', size: 15 })), resetConnection: vi.fn(async () => ({})),
    versionCheck: vi.fn(async () => ({ update_available: false })),
  }
  deps = {
    api: api as unknown as SupportApi, t, lang: () => 'de',
    confirm: vi.fn(async () => confirmAnswer), clientErrors: () => [{ kind: 'api', time: 't', path: '/api/v1/x', status: 500 }],
    search: () => search, clearReportParams: vi.fn(), setBadge: vi.fn(), now: () => nowMs,
    createObjectUrl: vi.fn((file: Blob) => `blob:${(file as File).name}`), revokeObjectUrl: vi.fn(), cachedVersion: () => null,
  }
})
afterEach(() => { controller?.abort(); vi.useRealTimers(); document.body.innerHTML = '' })

describe('list', () => {
  it('shows the empty state', async () => {
    await start()
    expect($('#support-list-state').textContent).toBe(t('support.list.empty'))
  })

  it('escapes foreign text, sorts by update and marks unread tickets, and sets the badge', async () => {
    currentStatus = status({ unread_count: 1 })
    tickets = [
      summary({ id: 1, title: 'Alt', updated_at: '2026-11-01T00:00:00Z' }),
      summary({ id: 2, title: '<img src=x onerror=alert(1)>', unread: true, updated_at: '2026-11-30T00:00:00Z' }),
    ]
    await start()
    const rows = Array.from(document.querySelectorAll('.support-row-title')).map(n => n.textContent)
    expect(rows).toEqual(['<img src=x onerror=alert(1)>', 'Alt'])
    expect($('#support-list').querySelector('img')).toBeNull()
    expect($('#support-list').textContent).toContain(t('support.badge.unread'))
    expect(deps.setBadge).toHaveBeenLastCalledWith(1)
  })

  it('shows drafts, send errors and disconnected tickets', async () => {
    tickets = [summary({ id: 3, status: 'draft', is_draft: true, send_error: { code: 'x', message: 'FilaMan-DB nicht erreichbar', retry_after: 30 } }), summary({ id: 4, connected: false })]
    await start()
    const text = $('#support-list').textContent!
    expect(text).toContain(t('support.status.draft'))
    expect(text).toContain('FilaMan-DB nicht erreichbar')
    expect(text).toContain(t('support.badge.disconnected'))
  })
})

describe('detail', () => {
  beforeEach(() => { tickets = [summary({ id: 7, unread: true })]; currentStatus = status({ unread_count: 1 }) })

  it('renders the thread with escaped text, authors, fixed-in version and only safe attachments, and marks it read', async () => {
    api.ticket.mockResolvedValue(detail({
      id: 7, unread: true, body: '<script>alert(1)</script>', fixed_in_version: '2.9.0<b>', handbook_key: 'spools',
      attachments: [
        { id: 1, content_type: 'image/png', size: 1, url: '/api/v1/support/tickets/7/attachments/1' },
        { id: 2, content_type: 'image/png', size: 1, url: 'https://evil.example/x.png' },
        { id: 3, content_type: 'image/png', size: 1, url: 'javascript:alert(1)' },
      ],
      messages: [
        { id: 10, author: 'support', body: '<img src=x onerror=alert(2)>', state: 'sent', attach_log: false, send_error: null, created_at: '2026-11-30T10:00:00Z', attachments: [] },
        { id: 11, author: 'sender', body: 'Danke', state: 'sent', attach_log: true, send_error: null, created_at: '2026-11-30T11:00:00Z', attachments: [] },
      ],
    }))
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('#support-detail-view').hidden).toBe(false))
    const view = $('#support-detail-view')
    expect(view.querySelector('script')).toBeNull()
    expect(view.querySelectorAll('img').length).toBe(1)
    expect(view.querySelector('img')!.getAttribute('src')).toBe('/api/v1/support/tickets/7/attachments/1')
    expect(view.textContent).toContain('<script>alert(1)</script>')
    expect(view.textContent).toContain('<img src=x onerror=alert(2)>')
    expect(view.textContent).toContain(t('support.detail.fixedIn', { version: '2.9.0<b>' }))
    expect(view.textContent).toContain(t('support.author.support'))
    expect(view.textContent).toContain(t('support.author.sender'))
    expect(view.querySelector<HTMLAnchorElement>('a[href^="https://docu.filaman.app"]')!.rel).toContain('noopener')
    expect(api.markRead).toHaveBeenCalledWith(7)
    expect(deps.setBadge).toHaveBeenLastCalledWith(0)
    expect(document.activeElement).toBe(view.querySelector('h2'))
  })

  it('marks only support messages with ai_generated === true by a text badge', async () => {
    const base = { state: 'sent' as const, attach_log: false, send_error: null, created_at: '2026-11-30T10:00:00Z', attachments: [] }
    api.ticket.mockResolvedValue(detail({
      id: 7,
      messages: [
        { ...base, id: 1, author: 'support', body: 'KI', ai_generated: true },
        { ...base, id: 2, author: 'support', body: 'Mensch', ai_generated: false },
        { ...base, id: 3, author: 'support', body: 'Alt' },
        { ...base, id: 4, author: 'sender', body: 'Ich', ai_generated: true },
      ],
    }))
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('#support-detail-view').hidden).toBe(false))
    const messages = Array.from(document.querySelectorAll('.support-message'))
    const label = t('support.badge.aiReply')
    expect(messages.map(m => m.querySelector('header')!.textContent!.includes(label))).toEqual([true, false, false, false])
  })

  it('sends a reply (at least 2 characters), then shows the result', async () => {
    api.ticket.mockResolvedValue(detail({ id: 7, type: 'feature' }))
    api.reply.mockResolvedValue(detail({ id: 7, type: 'feature', messages: [{ id: 1, author: 'sender', body: 'Mehr Info', state: 'sent', attach_log: false, send_error: null, created_at: '2026-11-30T11:00:00Z', attachments: [] }] }))
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('.support-reply')).not.toBeNull())
    const form = $('.support-reply')
    type(form.querySelector('textarea')!, 'x')
    submit(form)
    expect(api.reply).not.toHaveBeenCalled()
    expect(form.querySelector('.support-field-error')!.textContent).toBe(t('support.validation.length', { min: 2, max: 10000 }))
    type(form.querySelector('textarea')!, 'Mehr Info')
    submit(form)
    await vi.waitFor(() => expect(api.reply).toHaveBeenCalled())
    expect(payloadOf(api.reply.mock.calls[0].slice(1))).toMatchObject({ body: 'Mehr Info', attach_log: false, logs_confirmed: false })
    await vi.waitFor(() => expect($('#support-notice').textContent).toContain(t('support.sent.replied')))
    expect($('#support-detail-view').textContent).toContain('Mehr Info')
  })

  it('requires the log confirmation for a log attached to a bug reply', async () => {
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('.support-reply')).not.toBeNull())
    const form = $('.support-reply')
    type(form.querySelector('textarea')!, 'Hier ist mehr')
    check(form.querySelector<HTMLInputElement>('input[id^="support-attach"]')!)
    const confirmBox = form.querySelector<HTMLInputElement>('.support-confirm input')!
    expect(confirmBox.checked).toBe(false)
    submit(form)
    expect(api.reply).not.toHaveBeenCalled()
    check(confirmBox)
    submit(form)
    await vi.waitFor(() => expect(api.reply).toHaveBeenCalled())
    expect(payloadOf(api.reply.mock.calls[0].slice(1))).toMatchObject({ attach_log: true, logs_confirmed: true })
  })

  it('deletes only after the in-app confirmation', async () => {
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('#support-detail-view').hidden).toBe(false))
    confirmAnswer = false
    click(byText('#support-detail-view button', t('common.delete')))
    await settle()
    expect(deps.confirm).toHaveBeenCalled()
    expect(api.remove).not.toHaveBeenCalled()
    confirmAnswer = true
    click(byText('#support-detail-view button', t('common.delete')))
    await vi.waitFor(() => expect(api.remove).toHaveBeenCalledWith(7))
    await vi.waitFor(() => expect($('#support-list-view').hidden).toBe(false))
  })

  it('closes a ticket', async () => {
    api.close.mockResolvedValue(detail({ id: 7, closed_at: '2026-11-30T11:00:00Z' }))
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('#support-detail-view').hidden).toBe(false))
    click(byText('#support-detail-view button', t('support.detail.close')))
    await vi.waitFor(() => expect(api.close).toHaveBeenCalledWith(7))
    await vi.waitFor(() => expect($('#support-detail-view').textContent).toContain(t('support.detail.noReply')))
  })

  it('offers a yellow close button above and below, and closes without sending a reply', async () => {
    api.close.mockResolvedValue(detail({ id: 7, closed_at: '2026-11-30T11:00:00Z' }))
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('#support-detail-view').hidden).toBe(false))
    const closes = Array.from(document.querySelectorAll<HTMLButtonElement>('#support-detail-view button.fm-btn-warning')).filter(b => b.textContent === t('support.detail.close'))
    expect(closes).toHaveLength(2)
    expect(closes[1].closest('.support-reply')).not.toBeNull()
    click(closes[1])
    await vi.waitFor(() => expect(api.close).toHaveBeenCalledWith(7))
    expect(api.reply).not.toHaveBeenCalled()
    await vi.waitFor(() => expect($('#support-detail-view').textContent).toContain(t('support.detail.noReply')))
    expect(Array.from(document.querySelectorAll('#support-detail-view button')).some(b => b.textContent === t('support.detail.close'))).toBe(false)
  })

  it('asks before closing over a typed reply and keeps the ticket open when declined', async () => {
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('.support-reply')).not.toBeNull())
    type($('.support-reply textarea') as HTMLTextAreaElement, 'unsent text')
    confirmAnswer = false
    click(byText('.support-reply button', t('support.detail.close')))
    await settle()
    expect(api.close).not.toHaveBeenCalled()
  })

  it('shows a ticket draft with its send error and resends or discards it', async () => {
    api.ticket.mockResolvedValue(detail({ id: 7, status: 'draft', is_draft: true, send_error: { code: 'support_rate_limited', message: 'Zu viele <b>Anfragen</b>', retry_after: 90 } }))
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('#support-detail-view').hidden).toBe(false))
    const view = $('#support-detail-view')
    expect(view.textContent).toContain('Zu viele <b>Anfragen</b>')
    expect(view.querySelector('b')).toBeNull()
    expect(view.querySelector('.support-reply')).toBeNull()
    click(byText('#support-detail-view button', t('support.detail.resend')))
    await vi.waitFor(() => expect(api.resend).toHaveBeenCalledWith(7))
    api.ticket.mockResolvedValue(detail({ id: 7, status: 'draft', is_draft: true }))
    click(byText('#support-detail-view button', t('support.detail.discard')))
    await vi.waitFor(() => expect(api.remove).toHaveBeenCalledWith(7))
  })

  it('shows a stored draft message with resend and discard (DELETE of the message)', async () => {
    api.ticket.mockResolvedValue(detail({ id: 7, messages: [{ id: 55, author: 'sender', body: 'Entwurf', state: 'draft', attach_log: false, send_error: { code: 'x', message: 'offline' }, created_at: '2026-11-30T11:00:00Z', attachments: [] }] }))
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('.support-message--draft')).not.toBeNull())
    expect($('.support-message--draft').textContent).toContain('offline')
    click(byText('.support-message--draft button', t('support.detail.discard')))
    await vi.waitFor(() => expect(api.removeMessage).toHaveBeenCalledWith(7, 55))
    click(byText('.support-message--draft button', t('support.detail.resend')))
    await vi.waitFor(() => expect(api.resend).toHaveBeenCalledWith(7))
  })

  it('treats a disconnected ticket as read-only apart from deleting', async () => {
    api.ticket.mockResolvedValue(detail({ id: 7, connected: false, is_draft: true, status: 'draft' }))
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('#support-detail-view').hidden).toBe(false))
    const view = $('#support-detail-view')
    expect(view.textContent).toContain(t('support.detail.disconnected'))
    const buttons = Array.from(view.querySelectorAll('button')).map(b => b.textContent)
    expect(buttons).toEqual([t('support.detail.back'), t('common.delete')])
    expect(view.querySelector('form')).toBeNull()
  })
})

describe('new ticket', () => {
  const openForm = async (kind: 'bug' | 'feature' | 'question') => {
    await start()
    click($('#support-new'))
    expect($('#support-create-view').hidden).toBe(false)
    expect($('#support-create-view').querySelector('form')!.hidden).toBe(true)
    click($(`#support-create-view input[value="${kind}"]`))
    check($(`#support-create-view input[value="${kind}"]`))
  }
  const fill = (form: HTMLElement, title = 'Spule fehlt', body = 'x'.repeat(30)) => {
    const inputs = form.querySelectorAll<HTMLInputElement | HTMLTextAreaElement>('input[type="text"], textarea')
    type(inputs[0], title)
    type(inputs[1], body)
  }

  it('asks for the type first and keeps the form hidden until one is chosen', async () => {
    await start()
    click($('#support-new'))
    expect(Array.from(document.querySelectorAll('#support-create-view input[name="support-type"]')).map(n => (n as HTMLInputElement).value)).toEqual(['bug', 'feature', 'question', 'feedback'])
    expect($('#support-create-view form').hidden).toBe(true)
    expect(document.activeElement).toBe($('#support-create-view h2'))
  })

  it('question: topic first, chapter link in the user language, form only after "the manual does not answer"', async () => {
    await openForm('question')
    const view = $('#support-create-view')
    const form = view.querySelector('form')!
    expect(form.hidden).toBe(true)
    const select = view.querySelector<HTMLSelectElement>('select')!
    expect(select.options.length).toBeGreaterThan(20)
    const notAnswered = byText('#support-create-view button', t('support.create.notAnswered'))
    expect(notAnswered.hidden).toBe(true)
    pick(select, 'spools')
    const link = view.querySelector<HTMLAnchorElement>('.support-chapter-link')!
    expect(link.href).toBe('https://docu.filaman.app/Docs/De/07-Spulen')
    expect(link.target).toBe('_blank')
    expect(link.rel).toContain('noopener')
    expect(form.hidden).toBe(true)
    expect(notAnswered.hidden).toBe(false)
    click(notAnswered)
    expect(form.hidden).toBe(false)
    expect(form.querySelector('textarea[rows="5"]')!.closest('.support-field')!.hasAttribute('hidden')).toBe(true) // steps are bug-only
    fill(form)
    submit(form)
    await vi.waitFor(() => expect(api.create).toHaveBeenCalled())
    const payload = payloadOf(api.create.mock.calls[0])
    expect(payload).toMatchObject({ type: 'question', handbook_key: 'spools', language: 'de', sender_name: 'Manuel', logs_confirmed: false })
    expect(payload).not.toHaveProperty('browser_errors')
    expect(payload).not.toHaveProperty('steps')
  })

  it('question: the "does not answer" button needs a topic', async () => {
    await openForm('question')
    // The button only appears with a topic, so choosing none keeps the form closed.
    expect($('#support-create-view form').hidden).toBe(true)
  })

  it('bug: lists every log kind, a not preselected confirmation, and blocks sending without it', async () => {
    await openForm('bug')
    const form = $('#support-create-view form')
    const logs = form.querySelector('.support-logs')!
    for (const kind of ['app', 'drivers', 'environment', 'browser']) expect(logs.textContent).toContain(t(`support.logs.kind.${kind}`))
    expect(logs.textContent).toContain('200 KB')
    const confirm = logs.querySelector<HTMLInputElement>('input[type="checkbox"]')!
    expect(confirm.checked).toBe(false)
    fill(form)
    const textareas = form.querySelectorAll<HTMLTextAreaElement>('textarea')
    type(textareas[1], 'öffnen, klicken, absturz')
    submit(form)
    expect(api.create).not.toHaveBeenCalled()
    expect(logs.querySelector('.support-confirm .support-field-error')!.textContent).toBe(t('support.validation.confirmLogs'))
    expect(document.activeElement).toBe(confirm)
    check(confirm)
    submit(form)
    await vi.waitFor(() => expect(api.create).toHaveBeenCalled())
    const payload = payloadOf(api.create.mock.calls[0])
    expect(payload).toMatchObject({ type: 'bug', logs_confirmed: true, steps: 'öffnen, klicken, absturz', title: 'Spule fehlt' })
    expect(payload.browser_errors).toEqual([{ kind: 'api', time: 't', path: '/api/v1/x', status: 500 }])
  })

  it('bug: validates title/description/steps and shows counters', async () => {
    await openForm('bug')
    const form = $('#support-create-view form')
    submit(form)
    expect(api.create).not.toHaveBeenCalled()
    const errors = Array.from(form.querySelectorAll('.support-field-error')).map(n => n.textContent).filter(Boolean)
    expect(errors.length).toBeGreaterThanOrEqual(4)
    expect(form.querySelector('.support-summary')!.textContent).toBe(t('support.validation.summary'))
    type(form.querySelector<HTMLInputElement>('input[type="text"]')!, 'abc')
    expect(form.querySelector('.support-counter')!.textContent).toBe('3/120')
  })

  it('shows the privacy note with the FilaMan-DB host and a safe link', async () => {
    await openForm('feature')
    const form = $('#support-create-view form')
    expect(form.textContent).toContain('db.filaman.app')
    const link = form.querySelector<HTMLAnchorElement>('.support-privacy a')!
    expect(link.href).toBe('https://db.filaman.app/datenschutz')
    expect(link.target).toBe('_blank')
    expect(link.rel).toBe('noopener noreferrer')
  })

  it('shows the outdated hint without blocking, with foreign names escaped', async () => {
    api.versionCheck.mockResolvedValue({ update_available: true, latest_version: '9.9.9', latest_plugins: [{ name: '<i>Plug</i>', version: '1.0', is_installed: true, update_available: true }] })
    await openForm('bug')
    const stale = $('.support-stale')
    await vi.waitFor(() => expect(stale.textContent).toContain('9.9.9'))
    expect(stale.textContent).toContain('<i>Plug</i>')
    expect(stale.querySelector('i')).toBeNull()
    const form = $('#support-create-view form')
    expect(form.querySelector<HTMLButtonElement>('button[type="submit"]')!.disabled).toBe(false)
  })

  it('keeps the form and shows the error when sending fails', async () => {
    api.create.mockRejectedValue(new ApiError(500, 'support_log_failed', 'x'))
    await openForm('feature')
    const form = $('#support-create-view form')
    fill(form)
    submit(form)
    await vi.waitFor(() => expect(form.querySelector('.support-summary')!.textContent).toContain(t('support.error.support_log_failed')))
    expect(form.querySelector<HTMLInputElement>('input[type="text"]')!.value).toBe('Spule fehlt')
  })

  it('says clearly when the ticket was only saved as a draft', async () => {
    api.create.mockImplementation(async () => {
      tickets = [summary({ id: 9, status: 'draft', is_draft: true })]
      return detail({ id: 9, status: 'draft', is_draft: true, send_error: { code: 'support_unavailable', message: 'nicht erreichbar' } })
    })
    await openForm('feature')
    fill($('#support-create-view form'))
    submit($('#support-create-view form'))
    await vi.waitFor(() => expect($('#support-notice').textContent).toContain(t('support.draftSaved')))
    expect($('#support-notice').textContent).toContain('nicht erreichbar')
    expect($('#support-detail-view').hidden).toBe(false)
  })

  it('previews screenshots, enforces 3 files and removes them again', async () => {
    await openForm('feature')
    const view = $('#support-create-view')
    const input = view.querySelector<HTMLInputElement>('input[type="file"]')!
    choose(input, [png('a.png'), png('b.png'), png('c.png'), png('d.png'), png('x.gif', 5, 'image/gif'), png('big.png', 3 * 1024 * 1024)])
    const shots = view.querySelectorAll('.support-shot')
    expect(shots.length).toBe(3)
    expect(shots[0].querySelector('img')!.getAttribute('src')).toBe('blob:a.png')
    const errors = view.querySelector('.support-shot-list')!.parentElement!.querySelector('.support-field-error')!.textContent!
    expect(errors).toContain('x.gif')
    expect(errors).toContain('big.png')
    expect(errors).toContain('d.png')
    click(shots[0].querySelector('button')!)
    expect(view.querySelectorAll('.support-shot').length).toBe(2)
    expect(deps.revokeObjectUrl).toHaveBeenCalledWith('blob:a.png')
    fill(view.querySelector('form')!)
    submit(view.querySelector('form')!)
    await vi.waitFor(() => expect(api.create).toHaveBeenCalled())
    expect((api.create.mock.calls[0][0] as FormData).getAll('screenshots').map(f => (f as File).name)).toEqual(['b.png', 'c.png'])
  })

  it('takes pasted images as screenshots but leaves pasted text alone', async () => {
    await openForm('feature')
    const view = $('#support-create-view')
    const form = view.querySelector('form')!
    const pasteEvent = (items: { kind: string; type: string; file?: File }[]) => {
      const event = new Event('paste', { bubbles: true, cancelable: true }) as Event & { clipboardData: unknown }
      event.clipboardData = {
        items: items.map(i => ({ kind: i.kind, type: i.type, getAsFile: () => i.file ?? null })),
        files: items.filter(i => i.file).map(i => i.file),
      }
      form.dispatchEvent(event)
      return event
    }
    const text = pasteEvent([{ kind: 'string', type: 'text/plain' }])
    expect(text.defaultPrevented).toBe(false)
    expect(view.querySelectorAll('.support-shot').length).toBe(0)
    const image = pasteEvent([{ kind: 'file', type: 'image/png', file: png('shot.png') }])
    expect(image.defaultPrevented).toBe(true)
    expect(view.querySelectorAll('.support-shot').length).toBe(1)
  })

  it('asks before discarding typed input with the in-app dialog', async () => {
    await openForm('feature')
    fill($('#support-create-view form'))
    confirmAnswer = false
    click(byText('#support-create-view button', t('common.cancel')))
    await settle()
    expect(deps.confirm).toHaveBeenCalled()
    expect($('#support-create-view').hidden).toBe(false)
    confirmAnswer = true
    click(byText('#support-create-view button', t('common.cancel')))
    await vi.waitFor(() => expect($('#support-list-view').hidden).toBe(false))
  })

  it('previews the log only for admins and renders it as text', async () => {
    await openForm('bug')
    expect(document.querySelector('.support-preview')).toBeNull()
    controller.abort()
    document.body.innerHTML = markup
    translatePage()
    currentStatus = status({ is_admin: true })
    await openForm('bug')
    const button = byText('#support-create-view button', t('support.logs.preview'))
    click(button)
    await vi.waitFor(() => expect(document.querySelector('.support-log-preview')).not.toBeNull())
    expect(document.querySelector('.support-log-preview')!.textContent).toBe('LOG <b>line</b>')
    expect(document.querySelector('.support-log-preview b')).toBeNull()
    expect(api.logPreview).toHaveBeenCalledWith([{ kind: 'api', time: 't', path: '/api/v1/x', status: 500 }])
  })
})

describe('report handoff', () => {
  it('opens the bug form with page, request id and the errors of the origin tab, and consumes the handoff', async () => {
    const id = 'd'.repeat(32)
    localStorage.setItem(HANDOFF_PREFIX + id, JSON.stringify({
      v: 1, t: nowMs, page: '/spools/:id', request_id: 'rid-77', errors: [{ kind: 'error', time: 't', message: 'Origin tab error' }],
    }))
    search = `?report=1&handoff=${id}`
    await start()
    expect(localStorage.getItem(HANDOFF_PREFIX + id)).toBeNull()
    expect(deps.clearReportParams).toHaveBeenCalled()
    const view = $('#support-create-view')
    expect(view.hidden).toBe(false)
    expect(view.querySelector<HTMLInputElement>('input[value="bug"]')!.checked).toBe(true)
    expect(view.querySelector('form')!.hidden).toBe(false)
    const form = view.querySelector('form')!
    const inputs = form.querySelectorAll<HTMLInputElement | HTMLTextAreaElement>('input[type="text"], textarea')
    type(inputs[0], 'Fehler auf der Seite')
    type(inputs[1], 'y'.repeat(30))
    type(inputs[2], 'Schritt 1 und 2')
    check(form.querySelector<HTMLInputElement>('.support-confirm input')!)
    submit(form)
    await vi.waitFor(() => expect(api.create).toHaveBeenCalled())
    const payload = payloadOf(api.create.mock.calls[0])
    expect(payload).toMatchObject({ type: 'bug', page: '/spools/:id', request_id: 'rid-77' })
    expect(payload.browser_errors).toEqual([{ kind: 'error', time: 't', message: 'Origin tab error' }, { kind: 'api', time: 't', path: '/api/v1/x', status: 500 }])
  })

  it('still opens the bug form when the handoff is missing and falls back to the own errors', async () => {
    search = `?report=1&handoff=${'e'.repeat(32)}`
    await start()
    const form = $('#support-create-view form')
    expect(form.hidden).toBe(false)
    const inputs = form.querySelectorAll<HTMLInputElement | HTMLTextAreaElement>('input[type="text"], textarea')
    type(inputs[0], 'Fehler auf der Seite')
    type(inputs[1], 'y'.repeat(30))
    type(inputs[2], 'Schritt 1 und 2')
    check(form.querySelector<HTMLInputElement>('.support-confirm input')!)
    submit(form)
    await vi.waitFor(() => expect(api.create).toHaveBeenCalled())
    const payload = payloadOf(api.create.mock.calls[0])
    expect(payload).not.toHaveProperty('page')
    expect(payload).not.toHaveProperty('request_id')
    expect((payload.browser_errors as unknown[]).length).toBe(1)
  })
})

describe('sync', () => {
  it('shows the last sync and syncs on click', async () => {
    await start()
    expect($('#support-sync-status').textContent).toContain(t('support.sync.last', { date: new Date('2026-11-30T10:00:00Z').toLocaleString('de') }))
    click($('#support-sync'))
    await vi.waitFor(() => expect(api.sync).toHaveBeenCalled())
    await vi.waitFor(() => expect($('#support-notice').textContent).toContain(t('support.sync.done')))
    expect(api.tickets.mock.calls.length).toBeGreaterThan(1)
  })

  it('locks the button after a 429 with the retry time and unlocks later', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    api.sync.mockRejectedValue(new ApiError(429, 'support_sync_cooldown', 'wait', { retry_after: 3 }, '3'))
    await start()
    click($('#support-sync'))
    await vi.waitFor(() => expect($('#support-error').textContent).toContain(t('support.wait.seconds', { n: 3 })))
    const button = $<HTMLButtonElement>('#support-sync')
    expect(button.disabled).toBe(true)
    expect($('#support-sync-status').textContent).toContain(t('support.sync.wait', { wait: t('support.wait.seconds', { n: 3 }) }))
    nowMs += 3000
    await vi.advanceTimersByTimeAsync(1000)
    await vi.advanceTimersByTimeAsync(1000)
    await vi.advanceTimersByTimeAsync(1000)
    expect(button.disabled).toBe(false)
  })

  it('starts locked when the status says the next sync is not yet allowed', async () => {
    currentStatus = status({ next_sync_allowed_at: new Date(nowMs + 30_000).toISOString() })
    await start()
    expect($<HTMLButtonElement>('#support-sync').disabled).toBe(true)
    expect($('#support-sync-status').textContent).toContain(t('support.wait.seconds', { n: 30 }))
  })
})

describe('sync with an open ticket', () => {
  const supportMessage = { id: 20, author: 'support' as const, body: 'Neue Antwort vom Team', state: 'sent' as const, attach_log: false, send_error: null, created_at: '2026-11-30T11:30:00Z', attachments: [] }
  beforeEach(() => { tickets = [summary({ id: 7, unread: true })]; currentStatus = status({ unread_count: 1 }) })
  const openSeven = async () => {
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('#support-detail-view').hidden).toBe(false))
    await vi.waitFor(() => expect(api.markRead).toHaveBeenCalledTimes(1))
  }

  it('shows new messages of the open ticket after Sync now and marks them read', async () => {
    await openSeven()
    api.ticket.mockResolvedValue(detail({ id: 7, unread: true, messages: [supportMessage] }))
    tickets = [summary({ id: 7, unread: true })]
    currentStatus = status({ unread_count: 1 })
    click($('#support-sync'))
    await vi.waitFor(() => expect($('#support-detail-view').textContent).toContain('Neue Antwort vom Team'))
    await vi.waitFor(() => expect(api.markRead).toHaveBeenCalledTimes(2))
    expect(deps.setBadge).toHaveBeenLastCalledWith(0)
    expect($('#support-detail-view').hidden).toBe(false)
  })

  it('keeps a typed reply and still asks before leaving', async () => {
    await openSeven()
    const area = $<HTMLTextAreaElement>('#support-detail-view textarea')
    type(area, 'Meine halbe Antwort')
    api.ticket.mockResolvedValue(detail({ id: 7, messages: [supportMessage] }))
    click($('#support-sync'))
    await vi.waitFor(() => expect($('#support-detail-view').textContent).toContain('Neue Antwort vom Team'))
    expect($('#support-detail-view textarea')).toBe(area)
    expect(area.value).toBe('Meine halbe Antwort')
    confirmAnswer = false
    click($('#support-detail-view .support-back'))
    await settle()
    expect(deps.confirm).toHaveBeenCalled()
    expect($('#support-detail-view').hidden).toBe(false)
  })

  it('does not pull the user back into the ticket after going to the list meanwhile', async () => {
    await openSeven()
    let release!: (value: TicketDetail) => void
    api.ticket.mockImplementation(() => new Promise<TicketDetail>(resolve => { release = resolve }))
    click($('#support-sync'))
    await vi.waitFor(() => expect(api.ticket).toHaveBeenCalledTimes(2))
    click($('#support-detail-view .support-back'))
    await vi.waitFor(() => expect($('#support-list-view').hidden).toBe(false))
    release(detail({ id: 7, messages: [supportMessage] }))
    await settle()
    await settle()
    expect($('#support-list-view').hidden).toBe(false)
    expect($('#support-detail-view').hidden).toBe(true)
  })
})

describe('admin connection reset', () => {
  it('hides the reset button for normal users', async () => {
    await start()
    expect($('#support-admin').hidden).toBe(true)
  })

  it('resets only after the in-app confirmation that explains the consequences', async () => {
    currentStatus = status({ is_admin: true })
    await start()
    expect($('#support-admin').hidden).toBe(true) // only shown after a key error
    controller.abort()
    tickets = [summary({ id: 3, status: 'draft', is_draft: true, send_error: { code: 'support_key_undecryptable', message: 'x' } })]
    await start()
    expect($('#support-admin').hidden).toBe(false)
    confirmAnswer = false
    click($('#support-reset'))
    await settle()
    expect(api.resetConnection).not.toHaveBeenCalled()
    expect((deps.confirm as ReturnType<typeof vi.fn>).mock.calls[0][0]).toBe(t('support.admin.resetMessage'))
    confirmAnswer = true
    click($('#support-reset'))
    await vi.waitFor(() => expect(api.resetConnection).toHaveBeenCalled())
    await vi.waitFor(() => expect($('#support-notice').textContent).toContain(t('support.admin.resetDone')))
  })

  it('support_key_invalid points admins to the reset button and users to an admin', async () => {
    api.tickets.mockRejectedValue(new ApiError(409, 'support_key_invalid', 'Key invalid'))
    currentStatus = status({ is_admin: true })
    await start()
    expect($('#support-error').textContent).toContain(t('support.error.support_key_invalid'))
    expect(byText('#support-error button', t('support.admin.reset'))).toBeDefined()
    controller.abort()
    currentStatus = status({ is_admin: false })
    await start()
    expect($('#support-error').textContent).toContain(t('support.error.keyInvalidUser'))
    expect(document.querySelector('#support-error button')).toBeNull()
  })
})

describe('leaving forms with content', () => {
  it('asks via the in-app dialog before leaving a reply with text, and not when empty', async () => {
    tickets = [summary({ id: 7 })]
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('.support-reply')).not.toBeNull())
    const back = () => click(byText('#support-detail-view button', t('support.detail.back')))
    back()
    await vi.waitFor(() => expect($('#support-list-view').hidden).toBe(false))
    expect(deps.confirm).not.toHaveBeenCalled()
    click($('.support-row'))
    await vi.waitFor(() => expect($('.support-reply')).not.toBeNull())
    type($('.support-reply textarea') as HTMLTextAreaElement, 'halbe Antwort')
    confirmAnswer = false
    back()
    await settle()
    expect(deps.confirm).toHaveBeenCalledTimes(1)
    expect($('#support-detail-view').hidden).toBe(false)
    confirmAnswer = true
    back()
    await vi.waitFor(() => expect($('#support-list-view').hidden).toBe(false))
  })

  it('asks before "New ticket" replaces a typed reply, and warns on tab close only with content', async () => {
    tickets = [summary({ id: 7 })]
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('.support-reply')).not.toBeNull())
    const unload = () => { const e = new Event('beforeunload', { cancelable: true }); window.dispatchEvent(e); return e.defaultPrevented }
    expect(unload()).toBe(false)
    type($('.support-reply textarea') as HTMLTextAreaElement, 'x')
    expect(unload()).toBe(true)
    confirmAnswer = false
    click($('#support-new'))
    await settle()
    expect($('#support-create-view').hidden).toBe(true)
    controller.abort()
    expect(unload()).toBe(false)
  })
})

describe('foreign text in errors', () => {
  it('shows server error messages as text', async () => {
    api.status.mockRejectedValue(new ApiError(422, 'validation_error', '<img src=x onerror=alert(1)>'))
    await start()
    expect($('#support-error').querySelector('img')).toBeNull()
    expect($('#support-error').textContent).toContain('<img src=x onerror=alert(1)>')
  })
})

describe('JSON data file', () => {
  const json = (name: string, content: string) => new File([content], name, { type: 'application/json' })
  const dataInput = (root: ParentNode) => root.querySelector<HTMLInputElement>('input[type="file"][accept=".json,application/json"]')!
  const openFeature = async () => {
    await start()
    click($('#support-new'))
    click($('#support-create-view input[value="feature"]'))
    check($('#support-create-view input[value="feature"]'))
  }
  const fillForm = (form: HTMLElement) => {
    const inputs = form.querySelectorAll<HTMLInputElement | HTMLTextAreaElement>('input[type="text"], textarea')
    type(inputs[0], 'Spule fehlt')
    type(inputs[1], 'x'.repeat(30))
  }

  it('offers a second picker with the hint and accepts one valid file, sent as data_file', async () => {
    await openFeature()
    const view = $('#support-create-view')
    expect(view.textContent).toContain(t('support.dataFile.hint'))
    choose(dataInput(view), [json('filaman-mqtt-printer-3-20261208-101500.json', '{"a":1}')])
    await vi.waitFor(() => expect(view.querySelector('.support-data-file-chosen')!.textContent).toContain('filaman-mqtt-printer-3-20261208-101500.json'))
    fillForm(view.querySelector('form')!)
    submit(view.querySelector('form')!)
    await vi.waitFor(() => expect(api.create).toHaveBeenCalled())
    const sent = (api.create.mock.calls[0][0] as FormData).getAll('data_file')
    expect(sent.length).toBe(1)
    expect((sent[0] as File).name).toBe('filaman-mqtt-printer-3-20261208-101500.json')
  })

  it.each([
    ['notes.txt', '{}', 'name'],
    ['broken.json', '{nope', 'json'],
    ['number.json', '42', 'json'],
    ['empty.json', '', 'empty'],
  ])('rejects %s (%s) with the %s message', async (name, content, reason) => {
    await openFeature()
    const view = $('#support-create-view')
    choose(dataInput(view), [json(name, content)])
    const problems = view.querySelector('.support-data-file .support-field-error')!
    await vi.waitFor(() => expect(problems.textContent).toBe(t(`support.dataFile.rejected.${reason}`, { name, mb: 2 })))
    expect(view.querySelector('.support-data-file-chosen')!.textContent).toBe('')
  })

  it('rejects a file over 2 MB', async () => {
    await openFeature()
    const view = $('#support-create-view')
    choose(dataInput(view), [new File([new Uint8Array(2 * 1024 * 1024 + 1)], 'big.json', { type: 'application/json' })])
    const problems = view.querySelector('.support-data-file .support-field-error')!
    await vi.waitFor(() => expect(problems.textContent).toBe(t('support.dataFile.rejected.size', { name: 'big.json', mb: 2 })))
  })

  it('counts a chosen data file as unsaved content and can remove it again', async () => {
    tickets = [summary({ id: 7 })]
    api.ticket.mockResolvedValue(detail({ id: 7, type: 'feature' }))
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('.support-reply')).not.toBeNull())
    const unload = () => { const e = new Event('beforeunload', { cancelable: true }); window.dispatchEvent(e); return e.defaultPrevented }
    expect(unload()).toBe(false)
    choose(dataInput($('.support-reply')), [json('d.json', '[]')])
    await vi.waitFor(() => expect(unload()).toBe(true))
    click($('.support-reply .support-data-file button'))
    expect(unload()).toBe(false)
  })

  it('sends a reply with the data file', async () => {
    tickets = [summary({ id: 7 })]
    api.ticket.mockResolvedValue(detail({ id: 7, type: 'feature' }))
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('.support-reply')).not.toBeNull())
    const form = $('.support-reply')
    type(form.querySelector('textarea')!, 'Hier die Daten')
    choose(dataInput(form), [json('d.json', '{"x":[1]}')])
    await vi.waitFor(() => expect(form.querySelector('.support-data-file-chosen')!.textContent).toContain('d.json'))
    submit(form)
    await vi.waitFor(() => expect(api.reply).toHaveBeenCalled())
    expect((api.reply.mock.calls[0][1] as FormData).getAll('data_file').length).toBe(1)
  })

  it('shows data files in the history as download links built from text, not as images', async () => {
    tickets = [summary({ id: 7 })]
    api.ticket.mockResolvedValue(detail({
      id: 7,
      attachments: [{ id: 5, kind: 'data_file', filename: '<img src=x onerror=alert(1)>.json', size_bytes: 3000, url: '/api/v1/support/tickets/7/attachments/5' }],
      messages: [{
        id: 10, author: 'sender', body: 'Daten', state: 'sent', attach_log: false, send_error: null, created_at: '2026-11-30T10:00:00Z',
        attachments: [
          { id: 6, kind: 'data_file', filename: 'dump.json', size_bytes: 2048, url: '/api/v1/support/tickets/7/attachments/6' },
          { id: 7, kind: 'data_file', filename: 'evil.json', size_bytes: 1, url: 'https://evil.example/x.json' },
          { id: 8, content_type: 'image/png', size: 1, url: '/api/v1/support/tickets/7/attachments/8' },
        ],
      }],
    }))
    await start()
    click($('.support-row'))
    await vi.waitFor(() => expect($('#support-detail-view').hidden).toBe(false))
    const links = Array.from(document.querySelectorAll<HTMLAnchorElement>('.support-data-files a'))
    expect(links.map(a => a.textContent)).toEqual(['<img src=x onerror=alert(1)>.json (3 KB)', 'dump.json (2 KB)'])
    expect(links[1].getAttribute('href')).toBe('/api/v1/support/tickets/7/attachments/6')
    expect(links[1].getAttribute('download')).toBe('dump.json')
    expect(document.querySelectorAll('.support-data-files img').length).toBe(0)
    expect(document.querySelectorAll('#support-detail-view img').length).toBe(1)
  })
})
