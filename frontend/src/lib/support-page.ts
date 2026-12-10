/**
 * /support: ticket list, detail, new ticket form.
 *
 * All text that comes from outside (titles, messages, versions, server errors) is inserted with
 * textContent / text nodes only; nothing is ever assigned to innerHTML.
 */
import { handbookUrlForKey, supportHandbookTopics } from './handbook'
import {
  BODY_MAX, DB_HOST, STEPS_MAX, isKeyErrorCode, LOG_KINDS, MAX_SCREENSHOTS, MAX_SCREENSHOT_BYTES, NAME_MAX, PRIVACY_URL, SCREENSHOT_TYPES, TICKET_TYPES, TITLE_MAX,
  MAX_DATA_FILE_BYTES, acceptScreenshots, buildCreatePayload, buildFormData, checkDataFile, formatKb, isDataFile, buildMessagePayload, canClose, canReply, describeSupportError, hasOutdated,
  outdatedHints, safeAttachmentUrl, seconds, sortTickets, validateReply, validateTicketForm,
  type Attachment, type ErrorInfo, type Problem, type Problems, type SendError, type SupportStatus, type TicketDetail, type TicketForm,
  type TicketMessage, type TicketSummary, type TicketType, type VersionInfo,
} from './support'
import { mergeClientErrors, parseReportParams, takeHandoff, type ReportContext } from './support-report'
import type { SupportApi } from './support-api'
import type { ClientError } from './client-errors'

type Vars = Record<string, string | number>
type Child = Node | string | null | false | undefined

export interface SupportDeps {
  api: SupportApi
  t: (key: string, vars?: Vars) => string
  lang: () => string
  /** In-app confirmation dialog (never window.confirm). */
  confirm: (message: string, options: { title?: string; okLabel?: string; isDanger?: boolean }) => Promise<boolean>
  clientErrors: () => ClientError[]
  search: () => string
  /** Called after the handoff has been read, so a reload does not repeat it. */
  clearReportParams: () => void
  setBadge: (count: number) => void
  now: () => number
  createObjectUrl: (file: Blob) => string
  revokeObjectUrl: (url: string) => void
  cachedVersion: () => VersionInfo | null
}

export function el<K extends keyof HTMLElementTagNameMap>(
  tag: K, attrs: Record<string, string | number | boolean | undefined> = {}, ...children: Child[]
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag)
  for (const [name, value] of Object.entries(attrs)) {
    if (value === undefined || value === false) continue
    if (name === 'class') node.className = String(value)
    else node.setAttribute(name, value === true ? '' : String(value))
  }
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue
    node.append(typeof child === 'string' ? document.createTextNode(child) : child)
  }
  return node
}

let uid = 0
const nextId = (prefix: string) => `${prefix}-${++uid}`

export async function initSupportPage(deps: SupportDeps, signal: AbortSignal): Promise<void> {
  const { t, api } = deps
  const $ = <T extends HTMLElement>(id: string) => document.getElementById(id) as T
  const syncButton = $<HTMLButtonElement>('support-sync')
  const newButton = $<HTMLButtonElement>('support-new')
  const syncStatus = $('support-sync-status')
  const noticeBox = $('support-notice')
  const errorBox = $('support-error')
  const adminBox = $('support-admin')
  const resetButton = $<HTMLButtonElement>('support-reset')
  const listView = $('support-list-view')
  const listEl = $('support-list')
  const listState = $('support-list-state')
  const detailView = $('support-detail-view')
  const createView = $('support-create-view')

  const state: {
    status: SupportStatus | null
    tickets: TicketSummary[]
    loaded: boolean
    detail: TicketDetail | null
    report: ReportContext | null
    syncUntil: number
    syncing: boolean
    keyProblem: boolean
    dirty: (() => boolean) | null
    cleanups: Array<() => void>
  } = { status: null, tickets: [], loaded: false, detail: null, report: null, syncUntil: 0, syncing: false, keyProblem: false, dirty: null, cleanups: [] }

  let timer: ReturnType<typeof setTimeout> | undefined
  const beforeUnload = (event: BeforeUnloadEvent) => {
    if (state.dirty?.()) { event.preventDefault(); event.returnValue = '' }
  }
  window.addEventListener('beforeunload', beforeUnload)
  signal.addEventListener('abort', () => {
    clearTimeout(timer)
    window.removeEventListener('beforeunload', beforeUnload)
    state.dirty = null
    runCleanups()
  })

  /** Leaving a form with content asks first (in-app dialog). */
  async function confirmLeave(): Promise<boolean> {
    if (!state.dirty?.()) return true
    const ok = await deps.confirm(t('support.create.discardMessage'), { title: t('support.create.discardTitle'), okLabel: t('support.create.discardOk'), isDanger: true })
    if (ok) state.dirty = null
    return ok && !signal.aborted
  }

  function updateAdminBox() {
    adminBox.hidden = !(isAdmin() && state.keyProblem)
  }

  const fmtDate = (iso: string | null | undefined): string => {
    if (!iso) return ''
    const date = new Date(iso)
    return Number.isNaN(date.getTime()) ? '' : date.toLocaleString(deps.lang())
  }
  const isAdmin = () => state.status?.is_admin === true
  const typeLabel = (type: string) => t(`support.type.${type}`)
  const statusLabel = (status: string) => t(`support.status.${status}`)

  function runCleanups() {
    state.cleanups.splice(0).forEach(fn => fn())
  }

  function formatWait(total: number): string {
    return total >= 120 ? t('support.wait.minutes', { n: Math.ceil(total / 60) }) : t('support.wait.seconds', { n: total })
  }

  /* ── Messages ───────────────────────────────────────────────────────── */

  function clearMessages() {
    noticeBox.replaceChildren()
    errorBox.replaceChildren()
  }

  function showNotice(text: string, kind: 'success' | 'warning' | 'info' = 'success', detail?: string | null) {
    noticeBox.replaceChildren(el('div', { class: kind === 'warning' ? 'fm-alert-warning' : kind === 'info' ? 'fm-alert-info support-info' : 'fm-alert-success', tabindex: -1 },
      el('p', {}, text), detail ? el('p', { class: 'support-send-error' }, detail) : null))
  }

  function errorText(info: ErrorInfo): string {
    const vars: Vars = { n: info.retryAfter ? formatWait(info.retryAfter) : '' }
    let text = t(info.key, vars)
    if (info.code === 'validation_error' || info.key === 'support.error.unknown' || info.key === 'support.error.server') {
      if (info.serverMessage) text += ` (${info.serverMessage})`
    }
    return text
  }

  function showError(error: unknown, into: HTMLElement = errorBox) {
    const info = describeSupportError(error)
    if (info.keyInvalid) { state.keyProblem = true; updateAdminBox() }
    const box = el('div', { class: 'fm-alert-error support-error-box' }, el('p', {}, errorText(info)))
    if (info.keyInvalid) {
      if (isAdmin()) {
        box.append(el('p', {}, t('support.error.keyInvalidAdmin')))
        const button = el('button', { type: 'button', class: 'fm-btn fm-btn-outline' }, t('support.admin.reset'))
        button.addEventListener('click', () => void resetConnection(button))
        box.append(button)
      } else {
        box.append(el('p', {}, t('support.error.keyInvalidUser')))
      }
    }
    into.replaceChildren(box)
  }

  function sendErrorText(error: SendError | null | undefined): string | null {
    if (!error) return null
    const base = error.message ? t('support.sendFailed', { message: error.message }) : t('support.sendFailedPlain')
    return error.retry_after ? `${base} ${t('support.retryIn', { wait: formatWait(error.retry_after) })}` : base
  }

  let replySending = false

  async function guarded<T>(button: HTMLButtonElement | null, action: () => Promise<T>): Promise<T | undefined> {
    button?.setAttribute('aria-busy', 'true')
    if (button) button.disabled = true
    try {
      return await action()
    } catch (error) {
      if (!signal.aborted) showError(error)
      return undefined
    } finally {
      if (button?.isConnected) {
        button.disabled = false
        button.removeAttribute('aria-busy')
      }
    }
  }

  /* ── Sync ───────────────────────────────────────────────────────────── */

  function renderSync() {
    clearTimeout(timer)
    const remaining = Math.max(0, Math.ceil((state.syncUntil - deps.now()) / 1000))
    const last = fmtDate(state.status?.last_sync_at)
    const parts = [last ? t('support.sync.last', { date: last }) : t('support.sync.never')]
    if (remaining > 0) parts.push(t('support.sync.wait', { wait: formatWait(remaining) }))
    syncStatus.textContent = parts.join(' · ')
    syncButton.disabled = state.syncing || remaining > 0
    if (remaining > 0 && !signal.aborted) timer = setTimeout(renderSync, 1000)
  }

  function lockSync(secondsToWait: number) {
    state.syncUntil = deps.now() + secondsToWait * 1000
    renderSync()
  }

  async function syncNow() {
    if (state.syncing) return
    clearMessages()
    state.syncing = true
    syncButton.setAttribute('aria-busy', 'true')
    renderSync()
    try {
      const result = await api.sync()
      if (signal.aborted) return
      if (state.status) {
        state.status.last_sync_at = result.last_sync_at
        state.status.next_sync_allowed_at = result.next_sync_allowed_at
      }
      const wait = seconds(result.next_sync_allowed_at, deps.now())
      if (wait > 0) state.syncUntil = deps.now() + wait * 1000
      showNotice(t('support.sync.done'), 'success')
      await reload()
      await refreshOpenTicket()
    } catch (error) {
      if (signal.aborted) return
      const info = describeSupportError(error)
      if (info.code === 'support_sync_cooldown' || info.code === 'support_rate_limited') lockSync(info.retryAfter ?? 60)
      showError(error)
    } finally {
      state.syncing = false
      syncButton.removeAttribute('aria-busy')
      renderSync()
    }
  }

  /* ── Loading ────────────────────────────────────────────────────────── */

  function updateBadge() {
    const count = state.status?.unread_count ?? state.tickets.filter(ticket => ticket.unread).length
    deps.setBadge(count)
  }

  async function reload(): Promise<void> {
    const [status, tickets] = await Promise.allSettled([api.status(), api.tickets()])
    if (signal.aborted) return
    if (status.status === 'fulfilled') {
      state.status = status.value
      const wait = seconds(status.value.next_sync_allowed_at, deps.now())
      if (wait > 0) state.syncUntil = Math.max(state.syncUntil, deps.now() + wait * 1000)
      updateBadge()
    } else showError(status.reason)
    if (tickets.status === 'fulfilled') {
      state.tickets = sortTickets(tickets.value.items ?? [])
      state.loaded = true
    } else showError(tickets.reason)
    if (state.tickets.some(ticket => isKeyErrorCode(ticket.send_error?.code))) state.keyProblem = true
    updateAdminBox()
    renderSync()
    renderList()
    if (state.detail) {
      const summary = state.tickets.find(ticket => String(ticket.id) === String(state.detail?.id))
      if (!summary && state.loaded) showList()
    }
  }

  /* ── List ───────────────────────────────────────────────────────────── */

  function pill(text: string, modifier: string): HTMLElement {
    return el('span', { class: `fm-pill support-pill support-pill--${modifier}` }, text)
  }

  function ticketPills(ticket: TicketSummary): HTMLElement[] {
    const pills = [pill(typeLabel(ticket.type), 'type'), pill(statusLabel(ticket.status), ticket.status)]
    if (!ticket.connected) pills.push(pill(t('support.badge.disconnected'), 'disconnected'))
    if (ticket.unread) pills.push(pill(t('support.badge.unread'), 'unread'))
    if (ticket.draft_message_count > 0) pills.push(pill(t('support.badge.draftMessages', { n: ticket.draft_message_count }), 'draft'))
    return pills
  }

  function renderList() {
    listEl.replaceChildren()
    listState.textContent = ''
    if (!state.loaded) {
      listState.textContent = t('common.loading')
      return
    }
    if (state.tickets.length === 0) {
      listState.textContent = t('support.list.empty')
      return
    }
    for (const ticket of state.tickets) {
      const button = el('button', { type: 'button', class: 'support-row', 'data-ticket-id': String(ticket.id) },
        el('span', { class: 'support-row-title' }, ticket.title),
        el('span', { class: 'support-row-pills' }, ...ticketPills(ticket)),
        el('span', { class: 'support-row-meta' }, t('support.list.updated', { date: fmtDate(ticket.updated_at) })),
        ticket.send_error ? el('span', { class: 'support-row-error' }, sendErrorText(ticket.send_error)) : null)
      button.addEventListener('click', () => void openTicket(ticket.id))
      listEl.append(el('li', {}, button))
    }
  }

  function setView(view: 'list' | 'detail' | 'create') {
    listView.hidden = view !== 'list'
    detailView.hidden = view !== 'detail'
    createView.hidden = view !== 'create'
    newButton.hidden = view === 'create'
  }

  function showList() {
    runCleanups()
    state.detail = null
    state.dirty = null
    detailView.replaceChildren()
    createView.replaceChildren()
    setView('list')
    renderList()
  }

  /* ── Screenshots ────────────────────────────────────────────────────── */

  interface Picker { root: HTMLElement; files: () => File[]; reset: () => void; paste: (event: ClipboardEvent) => void }

  function screenshotPicker(): Picker {
    let files: File[] = []
    let urls = new Map<File, string>()
    const inputId = nextId('support-shots')
    const input = el('input', { type: 'file', id: inputId, class: 'support-file-input', accept: SCREENSHOT_TYPES.join(','), multiple: true })
    const hint = el('p', { class: 'fm-field-hint', id: `${inputId}-hint` },
      t('support.screenshots.hint', { count: MAX_SCREENSHOTS, mb: MAX_SCREENSHOT_BYTES / 1024 / 1024 }))
    input.setAttribute('aria-describedby', hint.id)
    const pasteHint = el('p', { class: 'fm-field-hint' }, t('support.screenshots.pasteHint'))
    const problems = el('p', { class: 'support-field-error', role: 'alert' })
    const list = el('ul', { class: 'support-shot-list' })
    const root = el('div', { class: 'support-field' },
      el('span', { class: 'fm-label', id: `${inputId}-title` }, t('support.screenshots.label')), hint, pasteHint, input,
      el('label', { class: 'fm-btn fm-btn-outline support-file-button', for: inputId }, t('support.screenshots.choose')), problems, list)

    const revoke = (file: File) => {
      const url = urls.get(file)
      if (url) deps.revokeObjectUrl(url)
      urls.delete(file)
    }
    const dispose = () => { for (const file of urls.keys()) revoke(file) }
    state.cleanups.push(dispose)

    function render() {
      list.replaceChildren()
      for (const file of files) {
        let url = urls.get(file)
        if (!url) { url = deps.createObjectUrl(file); urls.set(file, url) }
        const remove = el('button', { type: 'button', class: 'fm-btn fm-btn-outline', 'aria-label': t('support.screenshots.remove', { name: file.name }) }, t('support.screenshots.removeShort'))
        remove.addEventListener('click', () => {
          revoke(file)
          files = files.filter(f => f !== file)
          render()
          input.focus()
        })
        list.append(el('li', { class: 'support-shot' }, el('img', { src: url, alt: file.name }), el('span', { class: 'support-shot-name' }, file.name), remove))
      }
    }

    function addFiles(incoming: File[]) {
      const result = acceptScreenshots(files, incoming)
      files = result.files
      problems.textContent = result.rejected
        .map(item => t(`support.screenshots.rejected.${item.reason}`, { name: item.name, count: MAX_SCREENSHOTS, mb: MAX_SCREENSHOT_BYTES / 1024 / 1024 }))
        .join(' ')
      render()
    }

    input.addEventListener('change', () => {
      const incoming = Array.from(input.files ?? [])
      input.value = ''
      addFiles(incoming)
    })

    function paste(event: ClipboardEvent) {
      const data = event.clipboardData
      if (!data) return
      const images: File[] = []
      for (const item of Array.from(data.items ?? [])) {
        if (item.kind === 'file' && item.type.startsWith('image/')) {
          const file = item.getAsFile()
          if (file) images.push(file)
        }
      }
      if (!images.length) {
        for (const file of Array.from(data.files ?? [])) if (file.type.startsWith('image/')) images.push(file)
      }
      if (!images.length) return
      event.preventDefault()
      addFiles(images)
    }

    return {
      root,
      paste,
      files: () => files.slice(),
      reset: () => { dispose(); files = []; urls = new Map(); problems.textContent = ''; render() },
    }
  }

  /* ── JSON data file (one, optional) ─────────────────────────────────── */

  interface DataPicker { root: HTMLElement; file: () => File | null; reset: () => void }

  function dataFilePicker(): DataPicker {
    let current: File | null = null
    const inputId = nextId('support-data')
    const input = el('input', { type: 'file', id: inputId, class: 'support-file-input', accept: '.json,application/json' })
    const hint = el('p', { class: 'fm-field-hint', id: `${inputId}-hint` }, t('support.dataFile.hint'))
    input.setAttribute('aria-describedby', hint.id)
    const problems = el('p', { class: 'support-field-error', role: 'alert' })
    const chosen = el('p', { class: 'support-data-file-chosen' })
    const remove = el('button', { type: 'button', class: 'fm-btn fm-btn-outline', hidden: true }, t('support.dataFile.removeShort'))
    const root = el('div', { class: 'support-field support-data-file' },
      el('span', { class: 'fm-label', id: `${inputId}-title` }, t('support.dataFile.label')), hint, input,
      el('label', { class: 'fm-btn fm-btn-outline support-file-button', for: inputId }, t('support.dataFile.choose')), problems, chosen, remove)

    function show() {
      chosen.textContent = current ? t('support.dataFile.chosen', { name: current.name, size: formatKb(current.size) }) : ''
      remove.hidden = !current
    }
    remove.addEventListener('click', () => { current = null; show(); input.focus() })
    input.addEventListener('change', () => {
      const incoming = Array.from(input.files ?? [])[0]
      input.value = ''
      if (!incoming) return
      void checkDataFile(incoming).then(reason => {
        if (reason) {
          problems.textContent = t(`support.dataFile.rejected.${reason}`, { name: incoming.name, mb: MAX_DATA_FILE_BYTES / 1024 / 1024 })
          return
        }
        problems.textContent = ''
        current = incoming
        show()
      })
    })
    return { root, file: () => current, reset: () => { current = null; problems.textContent = ''; show() } }
  }

  /* ── Log disclosure (bug tickets and replies) ───────────────────────── */

  function logList(): HTMLElement {
    return el('div', { class: 'support-log-info' },
      el('p', {}, t('support.logs.intro')),
      el('ul', {}, ...LOG_KINDS.map(kind => el('li', {}, t(`support.logs.kind.${kind}`)))),
      el('p', { class: 'fm-field-hint' }, t('support.logs.note')))
  }

  function confirmBox(): { root: HTMLElement; input: HTMLInputElement; error: HTMLElement } {
    const id = nextId('support-logs-ok')
    const input = el('input', { type: 'checkbox', id, class: 'fm-checkbox' })
    input.checked = false
    const error = el('p', { class: 'support-field-error', role: 'alert', id: `${id}-error` })
    return {
      input, error,
      root: el('div', { class: 'support-field support-confirm' },
        el('label', { class: 'support-check', for: id }, input, el('span', {}, t('support.logs.confirm'))), error),
    }
  }

  function showProblem(target: HTMLElement, input: HTMLElement | null, problem: Problem | undefined) {
    target.textContent = problem ? t(problem.key, problem.vars as Vars | undefined) : ''
    if (input) {
      if (problem) { input.setAttribute('aria-invalid', 'true'); input.setAttribute('aria-describedby', target.id) } else input.removeAttribute('aria-invalid')
    }
  }

  /* ── Create ─────────────────────────────────────────────────────────── */

  async function openCreate(preset?: { type?: TicketType; report?: ReportContext | null }) {
    clearMessages()
    runCleanups()
    state.detail = null
    detailView.replaceChildren()
    if (preset?.report !== undefined) state.report = preset.report
    const picker = screenshotPicker()
    const dataPicker = dataFilePicker()
    const form: TicketForm = {
      type: preset?.type ?? null, handbookKey: null, title: '', body: '', steps: '',
      senderName: state.status?.display_name ?? '', logsConfirmed: false,
    }
    state.dirty = () => Boolean(form.title.trim() || form.body.trim() || form.steps.trim() || picker.files().length || dataPicker.file())
    let questionConfirmed = false
    let attempted = false
    let sending = false

    const heading = el('h2', { tabindex: -1 }, t('support.create.heading'))
    const typeSet = el('fieldset', { class: 'support-types' }, el('legend', { class: 'fm-label' }, t('support.create.typeLegend')))
    const typeProblem = el('p', { class: 'support-field-error', role: 'alert', id: nextId('support-err') })
    const radios = new Map<TicketType, HTMLInputElement>()
    for (const type of TICKET_TYPES) {
      const id = nextId('support-type')
      const radio = el('input', { type: 'radio', name: 'support-type', id, value: type })
      radio.checked = form.type === type
      radios.set(type, radio)
      radio.addEventListener('change', () => {
        if (!radio.checked) return
        if (form.type !== type) questionConfirmed = false
        form.type = type
        showProblem(typeProblem, null, undefined)
        sync()
      })
      typeSet.append(el('label', { class: 'support-type-option', for: id }, radio,
        el('span', {}, el('strong', {}, typeLabel(type)), el('small', {}, t(`support.type.${type}Hint`)))))
    }
    typeSet.append(typeProblem)

    // Question: topic first.
    const topicId = nextId('support-topic')
    const topicSelect = el('select', { id: topicId, class: 'fm-input fm-select' }, el('option', { value: '' }, t('support.create.topicPlaceholder')),
      ...supportHandbookTopics.map(key => el('option', { value: key }, t(`support.topic.${key}`))))
    const topicLink = el('a', { class: 'support-chapter-link', target: '_blank', rel: 'noopener noreferrer' })
    const topicLinkBox = el('p', { hidden: true }, topicLink)
    const notAnswered = el('button', { type: 'button', class: 'fm-btn fm-btn-primary', hidden: true }, t('support.create.notAnswered'))
    const topicProblem = el('p', { class: 'support-field-error', role: 'alert', id: nextId('support-err') })
    const topicStep = el('div', { class: 'support-step', hidden: true },
      el('p', { class: 'fm-field-hint' }, t('support.create.handbookFirst')),
      el('label', { class: 'fm-label', for: topicId }, t('support.create.topicLabel')), topicSelect, topicProblem, topicLinkBox, notAnswered)
    topicSelect.addEventListener('change', () => {
      form.handbookKey = topicSelect.value || null
      if (form.handbookKey) {
        topicLink.href = handbookUrlForKey(form.handbookKey, deps.lang())
        topicLink.textContent = t('support.create.openChapter', { topic: t(`support.topic.${form.handbookKey}`) })
      }
      showProblem(topicProblem, topicSelect, undefined)
      sync()
    })
    notAnswered.addEventListener('click', () => {
      if (!form.handbookKey) {
        showProblem(topicProblem, topicSelect, { key: 'support.validation.chooseTopic' })
        topicSelect.focus()
        return
      }
      questionConfirmed = true
      sync()
      ticketForm.querySelector<HTMLElement>('input, textarea')?.focus()
    })

    // The form.
    const ticketForm = el('form', { class: 'support-form', novalidate: true, hidden: true })
    ticketForm.addEventListener('paste', picker.paste)
    const stale = el('div', { class: 'support-stale', role: 'status', 'aria-live': 'polite' })

    function textField(label: string, key: 'title' | 'body' | 'steps' | 'senderName', max: number, kind: 'input' | 'textarea', hint?: string) {
      const id = nextId('support-field')
      const control = kind === 'input'
        ? el('input', { type: 'text', id, class: 'fm-input', maxlength: max, autocomplete: 'off' })
        : el('textarea', { id, class: 'fm-input support-textarea', rows: key === 'body' ? 8 : 5, maxlength: max })
      control.value = form[key]
      const counter = el('small', { class: 'support-counter', 'aria-hidden': 'true' })
      const problem = el('p', { class: 'support-field-error', role: 'alert', id: `${id}-error` })
      const update = () => { counter.textContent = t('support.counter', { n: control.value.length, max }) }
      update()
      control.addEventListener('input', () => {
        form[key] = control.value
        update()
        if (attempted) revalidate()
      })
      const root = el('div', { class: 'support-field' }, el('label', { class: 'fm-label', for: id }, label),
        hint ? el('p', { class: 'fm-field-hint', id: `${id}-hint` }, hint) : null, control, el('div', { class: 'support-field-foot' }, problem, counter))
      return { root, control, problem }
    }

    const titleField = textField(t('support.create.titleLabel'), 'title', TITLE_MAX, 'input')
    const bodyField = textField(t('support.create.bodyLabel'), 'body', BODY_MAX, 'textarea', t('support.create.bodyHint'))
    const stepsField = textField(t('support.create.stepsLabel'), 'steps', STEPS_MAX, 'textarea', t('support.create.stepsHint'))
    const nameField = textField(t('support.create.nameLabel'), 'senderName', NAME_MAX, 'input', t('support.create.nameHint'))

    // Bug: logs.
    const confirm = confirmBox()
    confirm.input.addEventListener('change', () => {
      form.logsConfirmed = confirm.input.checked
      if (attempted) revalidate()
    })
    const previewButton = el('button', { type: 'button', class: 'fm-btn fm-btn-outline' }, t('support.logs.preview'))
    const previewOut = el('div', { class: 'support-preview', hidden: true })
    previewButton.addEventListener('click', () => {
      void guarded(previewButton, async () => {
        const result = await api.logPreview(currentBrowserErrors())
        if (signal.aborted) return
        const pre = el('pre', { class: 'support-log-preview', tabindex: 0, 'aria-label': t('support.logs.previewLabel') })
        pre.textContent = result.log
        previewOut.replaceChildren(el('p', { class: 'fm-field-hint' }, t('support.logs.previewSize', { size: result.size })), pre)
        previewOut.hidden = false
      })
    })
    const logSection = el('fieldset', { class: 'support-logs', hidden: true },
      el('legend', { class: 'fm-label' }, t('support.logs.heading')), logList(),
      isAdmin() ? el('div', { class: 'support-field' }, previewButton, previewOut) : null, confirm.root)

    const privacy = el('p', { class: 'fm-field-hint support-privacy' },
      t('support.privacy.sentTo', { host: DB_HOST }), ' ',
      el('a', { href: PRIVACY_URL, target: '_blank', rel: 'noopener noreferrer' }, t('support.privacy.link')))

    const summary = el('div', { class: 'support-summary', role: 'alert' })
    const submit = el('button', { type: 'submit', class: 'fm-btn fm-btn-primary' }, t('support.create.submit'))
    const cancel = el('button', { type: 'button', class: 'fm-btn fm-btn-outline' }, t('common.cancel'))
    ticketForm.append(stale, titleField.root, bodyField.root, stepsField.root, nameField.root, picker.root, dataPicker.root, logSection, privacy, summary,
      el('div', { class: 'support-actions' }, submit, cancel))

    function currentBrowserErrors(): ClientError[] {
      return mergeClientErrors(state.report?.errors, deps.clientErrors())
    }

    function revalidate(): Problems {
      const problems = validateTicketForm(form)
      showProblem(typeProblem, null, problems.type)
      showProblem(topicProblem, topicSelect, problems.topic)
      showProblem(titleField.problem, titleField.control, problems.title)
      showProblem(bodyField.problem, bodyField.control, problems.body)
      showProblem(stepsField.problem, stepsField.control, problems.steps)
      showProblem(nameField.problem, nameField.control, problems.name)
      showProblem(confirm.error, confirm.input, problems.logs)
      return problems
    }

    function sync() {
      const type = form.type
      topicStep.hidden = type !== 'question'
      topicLinkBox.hidden = type !== 'question' || !form.handbookKey
      notAnswered.hidden = type !== 'question' || questionConfirmed || !form.handbookKey
      ticketForm.hidden = type === null || (type === 'question' && !questionConfirmed)
      stepsField.root.hidden = type !== 'bug'
      logSection.hidden = type !== 'bug'
      stale.hidden = type !== 'bug'
      if (type === 'bug') void showOutdated()
      if (attempted) revalidate()
    }

    let outdatedShown = false
    async function showOutdated() {
      if (outdatedShown) return
      outdatedShown = true
      let info = deps.cachedVersion()
      if (!info) info = await api.versionCheck().catch(() => null)
      if (signal.aborted || !stale.isConnected || !info) return
      const hints = outdatedHints(info)
      if (!hasOutdated(hints)) return
      const box = el('div', { class: 'fm-alert-warning' }, el('p', {}, el('strong', {}, t('support.outdated.title'))))
      if (hints.core !== null) box.append(el('p', {}, t('support.outdated.core', { version: hints.core })))
      if (hints.plugins.length) {
        box.append(el('p', {}, t('support.outdated.plugins')),
          el('ul', {}, ...hints.plugins.map(plugin => el('li', {}, `${plugin.name} ${plugin.version}`.trim()))))
      }
      box.append(el('p', {}, t('support.outdated.note')))
      stale.replaceChildren(box)
    }

    ticketForm.addEventListener('submit', event => {
      event.preventDefault()
      if (sending) return
      attempted = true
      const problems = revalidate()
      const order: Array<[keyof Problems, HTMLElement]> = [['type', typeSet], ['topic', topicSelect], ['title', titleField.control], ['body', bodyField.control],
        ['steps', stepsField.control], ['name', nameField.control], ['logs', confirm.input]]
      const first = order.find(([key]) => problems[key])
      if (first) {
        summary.textContent = t('support.validation.summary')
        first[1].focus()
        return
      }
      summary.textContent = ''
      sending = true
      void (async () => {
        submit.disabled = true
        submit.setAttribute('aria-busy', 'true')
        submit.textContent = t('support.create.sending')
        try {
          const payload = buildCreatePayload(form, {
            language: deps.lang(), browserErrors: currentBrowserErrors(), page: state.report?.page, requestId: state.report?.request_id,
          })
          const detail = await api.create(buildFormData(payload, picker.files(), dataPicker.file()))
          if (signal.aborted) return
          state.report = null
          state.dirty = null
          runCleanups()
          createView.replaceChildren()
          await afterSave(detail, 'created')
        } catch (error) {
          if (!signal.aborted) {
            showError(error, summary)
            summary.scrollIntoView?.({ block: 'nearest' })
          }
        } finally {
          sending = false
          if (submit.isConnected) {
            submit.disabled = false
            submit.removeAttribute('aria-busy')
            submit.textContent = t('support.create.submit')
          }
        }
      })()
    })

    cancel.addEventListener('click', () => {
      void (async () => {
        if (!(await confirmLeave())) return
        state.report = null
        showList()
        newButton.focus()
      })()
    })

    createView.replaceChildren(heading, typeSet, topicStep, ticketForm)
    setView('create')
    sync()
    heading.focus()
  }

  /* ── Detail ─────────────────────────────────────────────────────────── */

  async function afterSave(detail: TicketDetail, mode: 'created' | 'replied' | 'resent') {
    state.detail = detail
    const failed = detail.send_error ?? detail.messages?.find(m => m.state === 'draft' && m.send_error)?.send_error ?? null
    const draft = detail.is_draft || detail.messages?.some(m => m.state === 'draft')
    if (draft) showNotice(t('support.draftSaved'), 'warning', sendErrorText(failed))
    else showNotice(t(mode === 'created' ? 'support.sent.created' : mode === 'replied' ? 'support.sent.replied' : 'support.sent.resent'), 'success')
    renderDetail(true)
    await reload()
  }

  async function openTicket(id: string | number) {
    if (!(await confirmLeave())) return
    clearMessages()
    const detail = await guarded(null, () => api.ticket(id))
    if (!detail || signal.aborted) return
    runCleanups()
    createView.replaceChildren()
    state.detail = detail
    renderDetail(true)
    markDetailRead(detail)
  }

  function markDetailRead(detail: TicketDetail) {
    if (detail.unread) {
      const status = state.status
      if (status && status.unread_count > 0) status.unread_count -= 1
      const summary = state.tickets.find(ticket => String(ticket.id) === String(detail.id))
      if (summary) summary.unread = false
      updateBadge()
    }
    // Always mark as read; a failure here must not disturb reading.
    void api.markRead(detail.id).catch(() => undefined)
  }

  /** After a sync: fetch the open ticket again so new messages show up, keeping a started reply. */
  async function refreshOpenTicket() {
    const before = state.detail
    if (!before || detailView.hidden || replySending) return
    const fresh = await guarded(null, () => api.ticket(before.id))
    if (!fresh || signal.aborted || state.detail !== before || detailView.hidden || replySending) return
    state.detail = fresh
    renderDetail(false, true)
    markDetailRead(fresh)
    renderList()
  }

  function attachmentList(attachments: Attachment[] | undefined): HTMLElement | null {
    const items = (attachments ?? []).filter(item => !isDataFile(item)).map(item => ({ item, url: safeAttachmentUrl(item.url) })).filter(entry => entry.url)
    if (!items.length) return null
    return el('ul', { class: 'support-attachments' }, ...items.map(({ url }, index) => el('li', {},
      el('a', { href: url as string, target: '_blank', rel: 'noopener noreferrer' },
        el('img', { src: url as string, alt: t('support.detail.attachmentAlt', { n: index + 1 }), loading: 'lazy' })))))
  }

  /** Download links of JSON data files; the name comes from outside, so it goes in as text only. */
  function dataFileList(attachments: Attachment[] | undefined): HTMLElement | null {
    const items = (attachments ?? []).filter(isDataFile).map(item => ({ item, url: safeAttachmentUrl(item.url) })).filter(entry => entry.url)
    if (!items.length) return null
    return el('ul', { class: 'support-data-files' }, ...items.map(({ item, url }) => {
      const name = typeof item.filename === 'string' && item.filename ? item.filename : 'data.json'
      const link = el('a', { href: url as string, download: name, rel: 'noopener noreferrer' })
      link.textContent = `${name} (${formatKb(item.size_bytes ?? item.size)})`
      return el('li', {}, link)
    }))
  }

  function block(label: string, text: string | null | undefined): HTMLElement | null {
    if (!text) return null
    return el('section', { class: 'support-block' }, el('h3', {}, label), el('p', { class: 'support-text' }, text))
  }

  function messageView(ticket: TicketDetail, message: TicketMessage): HTMLElement {
    const mine = message.author === 'sender'
    const draft = message.state === 'draft'
    const article = el('article', { class: `support-message support-message--${mine ? 'sender' : 'support'}${draft ? ' support-message--draft' : ''}` },
      el('header', {}, el('strong', {}, t(mine ? 'support.author.sender' : 'support.author.support')), ' ',
        !mine && message.ai_generated === true ? pill(t('support.badge.aiReply'), 'ai') : null,
        el('time', { datetime: message.created_at }, fmtDate(message.created_at)), draft ? pill(t('support.badge.draftMessage'), 'draft') : null),
      el('p', { class: 'support-text' }, message.body),
      message.attach_log ? el('p', { class: 'fm-field-hint' }, t('support.detail.logSent')) : null,
      attachmentList(message.attachments), dataFileList(message.attachments))
    if (draft) {
      const error = sendErrorText(message.send_error)
      if (error) article.append(el('p', { class: 'support-send-error', role: 'status' }, error))
      if (ticket.connected) {
        const resend = el('button', { type: 'button', class: 'fm-btn fm-btn-primary' }, t('support.detail.resend'))
        const discard = el('button', { type: 'button', class: 'fm-btn fm-btn-outline' }, t('support.detail.discard'))
        resend.addEventListener('click', () => void resendTicket(resend))
        discard.addEventListener('click', () => void discardMessage(message, discard))
        article.append(el('div', { class: 'support-actions' }, resend, discard))
      }
    }
    return article
  }

  function renderDetail(focus = false, keepReply = false) {
    const ticket = state.detail
    if (!ticket) return
    const oldForm = keepReply ? detailView.querySelector<HTMLElement>('form.support-reply') : null
    const oldDirty = state.dirty
    const keep = oldForm && (canReply(ticket) || oldDirty?.()) ? oldForm : null
    const active = document.activeElement
    const refocus = keep && active instanceof HTMLElement && keep.contains(active) ? active : null
    const selection = refocus instanceof HTMLTextAreaElement ? [refocus.selectionStart, refocus.selectionEnd, refocus.selectionDirection] as const : null
    state.dirty = keep ? oldDirty : null
    if (isKeyErrorCode(ticket.send_error?.code) || ticket.messages?.some(m => isKeyErrorCode(m.send_error?.code))) {
      state.keyProblem = true
      updateAdminBox()
    }
    const header = el('div', { class: 'support-detail-head' })
    const back = el('button', { type: 'button', class: 'support-back' }, t('support.detail.back'))
    back.addEventListener('click', () => { void (async () => { if (!(await confirmLeave())) return; showList(); clearMessages(); Array.from(listEl.querySelectorAll<HTMLElement>('[data-ticket-id]')).find(row => row.dataset.ticketId === String(ticket.id))?.focus() })() })
    const heading = el('h2', { tabindex: -1 }, ticket.title)
    const actions = el('div', { class: 'support-actions' })
    if (canClose(ticket)) {
      actions.append(closeButton())
    }
    const del = el('button', { type: 'button', class: 'fm-btn fm-btn-danger' }, t('common.delete'))
    del.addEventListener('click', () => void deleteTicket(del))
    actions.append(del)
    header.append(back, heading, el('div', { class: 'support-row-pills' }, ...ticketPills(ticket)), actions)

    const facts = el('p', { class: 'fm-field-hint support-facts' },
      [t('support.detail.created', { date: fmtDate(ticket.created_at) }), ticket.sender_name ? t('support.detail.sender', { name: ticket.sender_name }) : '',
        ticket.closed_at ? t('support.detail.closedAt', { date: fmtDate(ticket.closed_at) }) : ''].filter(Boolean).join(' · '))
    const notes: Array<HTMLElement | null> = [
      ticket.fixed_in_version ? el('div', { class: 'fm-alert-success support-fixed' }, t('support.detail.fixedIn', { version: ticket.fixed_in_version })) : null,
      ticket.connected ? null : el('div', { class: 'fm-alert-info support-info' }, t('support.detail.disconnected')),
    ]
    if (ticket.is_draft && ticket.connected) {
      const resend = el('button', { type: 'button', class: 'fm-btn fm-btn-primary' }, t('support.detail.resend'))
      const discard = el('button', { type: 'button', class: 'fm-btn fm-btn-outline' }, t('support.detail.discard'))
      resend.addEventListener('click', () => void resendTicket(resend))
      discard.addEventListener('click', () => void discardTicket(discard))
      const error = sendErrorText(ticket.send_error)
      notes.push(el('div', { class: 'fm-alert-warning' }, el('p', {}, t('support.detail.draftNote')),
        error ? el('p', { class: 'support-send-error', role: 'status' }, error) : null, el('div', { class: 'support-actions' }, resend, discard)))
    }

    const handbook = ticket.handbook_key
      ? el('section', { class: 'support-block' }, el('h3', {}, t('support.detail.topic')),
        el('p', {}, el('a', { href: handbookUrlForKey(ticket.handbook_key, deps.lang()), target: '_blank', rel: 'noopener noreferrer' },
          (supportHandbookTopics as readonly string[]).includes(ticket.handbook_key) ? t(`support.topic.${ticket.handbook_key}`) : ticket.handbook_key)))
      : null
    const thread = el('div', { class: 'support-thread' },
      block(t('support.detail.description'), ticket.body), block(t('support.detail.steps'), ticket.steps), handbook,
      ticket.has_log ? el('p', { class: 'fm-field-hint' }, t('support.detail.logSent')) : null, attachmentList(ticket.attachments), dataFileList(ticket.attachments),
      el('h3', { class: 'support-thread-title' }, t('support.detail.messages')),
      ticket.messages?.length ? el('div', {}, ...ticket.messages.map(message => messageView(ticket, message))) : el('p', { class: 'fm-field-hint' }, t('support.detail.noMessages')))

    const parts: Child[] = [header, facts, ...notes, thread]
    if (keep) parts.push(keep)
    else if (canReply(ticket)) parts.push(replyForm(ticket))
    else if (ticket.connected && !ticket.is_draft) parts.push(el('p', { class: 'fm-field-hint' }, t('support.detail.noReply')))
    if (!keep) runCleanups()
    detailView.replaceChildren(...parts.filter((part): part is Node | string => Boolean(part)))
    setView('detail')
    if (focus) heading.focus()
    if (refocus) {
      refocus.focus({ preventScroll: true })
      if (selection && refocus instanceof HTMLTextAreaElement && selection[0] !== null && selection[1] !== null) refocus.setSelectionRange(selection[0], selection[1], selection[2] ?? undefined)
    }
  }

  function closeButton(): HTMLButtonElement {
    const close = el('button', { type: 'button', class: 'fm-btn fm-btn-warning' }, t('support.detail.close'))
    close.addEventListener('click', () => void closeTicket(close))
    return close
  }

  function replyForm(ticket: TicketDetail): HTMLElement {
    const picker = screenshotPicker()
    const dataPicker = dataFilePicker()
    const id = nextId('support-reply')
    const textarea = el('textarea', { id, class: 'fm-input support-textarea', rows: 5, maxlength: BODY_MAX })
    const problem = el('p', { class: 'support-field-error', role: 'alert', id: `${id}-error` })
    const confirm = confirmBox()
    const attachId = nextId('support-attach')
    const attach = el('input', { type: 'checkbox', id: attachId, class: 'fm-checkbox' })
    const logBox = el('div', { class: 'support-logs', hidden: true }, logList(), confirm.root)
    attach.addEventListener('change', () => { logBox.hidden = !attach.checked })
    const submit = el('button', { type: 'submit', class: 'fm-btn fm-btn-primary' }, t('support.reply.submit'))
    const summary = el('div', { class: 'support-summary', role: 'alert' })
    const form = el('form', { class: 'support-form support-reply', novalidate: true },
      el('h3', {}, t('support.reply.heading')),
      el('div', { class: 'support-field' }, el('label', { class: 'fm-label', for: id }, t('support.reply.label')), textarea, problem), picker.root, dataPicker.root,
      ticket.type === 'bug' ? el('div', { class: 'support-field' }, el('label', { class: 'support-check', for: attachId }, attach, el('span', {}, t('support.reply.attachLog'))), logBox) : null,
      summary, el('div', { class: 'support-actions' }, submit, closeButton()))
    form.addEventListener('paste', picker.paste)
    state.dirty = () => Boolean(textarea.value.trim() || picker.files().length || dataPicker.file())
    let sending = false
    form.addEventListener('submit', event => {
      event.preventDefault()
      if (sending) return
      const attachLog = ticket.type === 'bug' && attach.checked
      const problems = validateReply(textarea.value, attachLog, confirm.input.checked)
      showProblem(problem, textarea, problems.body)
      showProblem(confirm.error, confirm.input, problems.logs)
      if (problems.body || problems.logs) {
        summary.textContent = t('support.validation.summary')
        ;(problems.body ? textarea : confirm.input).focus()
        return
      }
      summary.textContent = ''
      sending = true
      replySending = true
      void (async () => {
        submit.disabled = true
        submit.setAttribute('aria-busy', 'true')
        try {
          const payload = buildMessagePayload({
            body: textarea.value, attachLog, logsConfirmed: confirm.input.checked, browserErrors: deps.clientErrors(),
          })
          const detail = await api.reply(ticket.id, buildFormData(payload, picker.files(), dataPicker.file()))
          if (signal.aborted) return
          await afterSave(detail, 'replied')
        } catch (error) {
          if (!signal.aborted) showError(error, summary)
        } finally {
          sending = false
          replySending = false
          if (submit.isConnected) { submit.disabled = false; submit.removeAttribute('aria-busy') }
        }
      })()
    })
    return form
  }

  async function updateDetail(detail: TicketDetail) {
    state.detail = detail
    renderDetail()
    await reload()
  }

  async function resendTicket(button: HTMLButtonElement) {
    const ticket = state.detail
    if (!ticket) return
    clearMessages()
    const detail = await guarded(button, () => api.resend(ticket.id))
    if (detail && !signal.aborted) await afterSave(detail, 'resent')
  }

  async function closeTicket(button: HTMLButtonElement) {
    const ticket = state.detail
    if (!ticket || replySending) return
    if (!(await confirmLeave())) return
    clearMessages()
    const detail = await guarded(button, () => api.close(ticket.id))
    if (detail && !signal.aborted) {
      showNotice(t('support.closed'), 'success')
      await updateDetail(detail)
    }
  }

  async function deleteTicket(button: HTMLButtonElement) {
    const ticket = state.detail
    if (!ticket) return
    const ok = await deps.confirm(t('support.delete.message'), { title: t('support.delete.title'), okLabel: t('common.delete'), isDanger: true })
    if (!ok || signal.aborted) return
    await removeTicket(ticket, button)
  }

  async function discardTicket(button: HTMLButtonElement) {
    const ticket = state.detail
    if (!ticket) return
    const ok = await deps.confirm(t('support.discard.ticketMessage'), { title: t('support.discard.title'), okLabel: t('support.detail.discard'), isDanger: true })
    if (!ok || signal.aborted) return
    await removeTicket(ticket, button)
  }

  async function removeTicket(ticket: TicketDetail, button: HTMLButtonElement) {
    clearMessages()
    const done = await guarded(button, async () => { await api.remove(ticket.id); return true })
    if (!done || signal.aborted) return
    showList()
    showNotice(t('support.deleted'), 'success')
    await reload()
    newButton.focus()
  }

  async function discardMessage(message: TicketMessage, button: HTMLButtonElement) {
    const ticket = state.detail
    if (!ticket) return
    const ok = await deps.confirm(t('support.discard.messageMessage'), { title: t('support.discard.title'), okLabel: t('support.detail.discard'), isDanger: true })
    if (!ok || signal.aborted) return
    clearMessages()
    const done = await guarded(button, async () => { await api.removeMessage(ticket.id, message.id); return true })
    if (!done || signal.aborted) return
    const detail = await guarded(null, () => api.ticket(ticket.id))
    if (detail && !signal.aborted) {
      showNotice(t('support.discard.messageDone'), 'success')
      await updateDetail(detail)
    }
  }

  async function resetConnection(button: HTMLButtonElement) {
    const ok = await deps.confirm(t('support.admin.resetMessage'), { title: t('support.admin.resetTitle'), okLabel: t('support.admin.resetOk'), isDanger: true })
    if (!ok || signal.aborted) return
    clearMessages()
    const done = await guarded(button, async () => { await api.resetConnection(); return true })
    if (!done || signal.aborted) return
    state.keyProblem = false
    showList()
    showNotice(t('support.admin.resetDone'), 'success')
    await reload()
  }

  /* ── Wiring ─────────────────────────────────────────────────────────── */

  syncButton.addEventListener('click', () => void syncNow())
  newButton.addEventListener('click', () => {
    if (!state.dirty?.()) { void openCreate({ report: null }); return }
    void confirmLeave().then(ok => (ok ? openCreate({ report: null }) : undefined))
  })
  resetButton.addEventListener('click', () => void resetConnection(resetButton))

  renderList()
  renderSync()
  const params = parseReportParams(deps.search())
  if (params.report) {
    // The handoff entry is read once and deleted; the URL is cleaned so a reload does not repeat it.
    const context = params.handoff ? takeHandoff(params.handoff, deps.now()) : null
    deps.clearReportParams()
    await reload()
    if (!signal.aborted) await openCreate({ type: 'bug', report: context })
    return
  }
  await reload()
}
