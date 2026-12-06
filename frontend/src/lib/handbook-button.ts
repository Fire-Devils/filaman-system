import { getHandbookUrl, findOpenHandbookKey, isHandbookKey } from './handbook'
import { getLang, t } from './i18n'
import { createNewsButton } from './news'
import { buildReportUrl, mayOfferReportLink } from './support-report'

const TOOLBARS = '.fm-list-toolbar, .fm-admin-toolbar, .dashboard-header'
const PAGE_HELP_LINK = '.fm-help-menu, .fm-help-btn:not(.fm-help-btn--dialog)'
const MOBILE_HELP_SLOT = '[data-mobile-help-slot]'
const MOBILE_HELP_QUERY = '(max-width: 640px)'

/** Things that count as a dialog: native dialogs, overlay modals, and anything marked `data-help-dialog`. */
export const DIALOG_ROOTS = 'dialog, .fm-modal-overlay, [data-help-dialog]'

/** Prefer the mobile title slot when available, then the ordinary page help slot. */
export function findHelpSlot(main: ParentNode, mobile = false): { parent: Element; row: boolean } | null {
  const titleSlot = mobile ? main.querySelector(MOBILE_HELP_SLOT) : null
  if (titleSlot) return { parent: titleSlot, row: false }
  const slot = Array.from(main.querySelectorAll('[data-help-slot]')).find(el => !el.closest(DIALOG_ROOTS))
  if (slot) return { parent: slot, row: false }
  const detail = main.querySelector('.detail-page-toolbar')
  if (detail) return { parent: detail, row: false }
  const h1 = main.querySelector('h1')
  if (!h1) return null
  const toolbar = h1.closest(TOOLBARS)
  if (toolbar) return { parent: toolbar.querySelector(':scope > .fm-list-controls') ?? toolbar, row: false }
  const parent = h1.parentElement
  return parent ? { parent, row: true } : null
}

export function updateHandbookHref(link: HTMLAnchorElement): void {
  link.href = getHandbookUrl({
    pathname: location.pathname,
    lang: getLang(),
    dialogKey: findOpenHandbookKey(document),
  })
}

let menuSequence = 0

/**
 * The page help button is a small menu (ARIA menu button pattern): "Manual for this page" and
 * "Report a problem". Both items open in a new tab, so unsaved input on the page stays intact.
 */
export function createHelpMenu(proto: HTMLAnchorElement): HTMLElement {
  const id = `fm-help-menu-${++menuSequence}`
  const wrap = document.createElement('div')
  wrap.className = 'fm-help-menu'
  const button = document.createElement('button')
  button.type = 'button'
  button.className = 'fm-btn fm-btn-outline fm-help-btn fm-help-menu-btn'
  button.setAttribute('aria-haspopup', 'menu')
  button.setAttribute('aria-expanded', 'false')
  button.setAttribute('aria-controls', id)
  button.setAttribute('aria-label', t('nav.help'))
  button.title = t('nav.help')
  proto.querySelectorAll('svg').forEach(svg => button.append(svg.cloneNode(true)))

  const list = document.createElement('div')
  list.className = 'fm-help-menu-list'
  list.id = id
  list.hidden = true
  list.setAttribute('role', 'menu')
  list.setAttribute('aria-label', t('nav.help'))

  const item = (name: string, label: string) => {
    const a = document.createElement('a')
    a.className = 'fm-help-menu-item'
    a.dataset.helpItem = name
    a.setAttribute('role', 'menuitem')
    a.tabIndex = -1
    a.target = '_blank'
    a.rel = 'noopener noreferrer'
    a.textContent = label
    return a
  }
  const manual = item('manual', t('nav.handbookThisPage'))
  const report = item('report', t('nav.reportProblem'))
  list.append(manual, report)
  wrap.append(button, list)

  const items = () => [manual, report].filter(a => !a.hidden)
  const refreshManual = () => updateHandbookHref(manual)
  const refreshReport = () => { report.href = buildReportUrl() }
  const refresh = () => {
    report.hidden = !mayOfferReportLink(location.pathname)
    refreshManual()
    if (!report.hidden) refreshReport()
  }
  for (const type of ['pointerdown', 'focus', 'mouseenter', 'click', 'contextmenu', 'auxclick'] as const) manual.addEventListener(type, refreshManual)
  for (const type of ['click', 'contextmenu', 'auxclick'] as const) report.addEventListener(type, refreshReport)

  const isOpen = () => !list.hidden
  function place() {
    list.style.insetInlineStart = ''
    list.style.insetInlineEnd = ''
    const rect = list.getBoundingClientRect()
    if (rect.width && (rect.left < 8 || rect.right > window.innerWidth - 8)) {
      list.style.insetInlineStart = '0'
      list.style.insetInlineEnd = 'auto'
    }
  }
  function open(which: 'first' | 'last' = 'first') {
    refresh()
    list.hidden = false
    button.setAttribute('aria-expanded', 'true')
    place()
    const all = items()
    ;(which === 'last' ? all[all.length - 1] : all[0])?.focus()
  }
  function close(returnFocus: boolean) {
    if (!isOpen()) return
    list.hidden = true
    button.setAttribute('aria-expanded', 'false')
    if (returnFocus) button.focus()
  }

  button.addEventListener('click', () => (isOpen() ? close(true) : open('first')))
  button.addEventListener('keydown', event => {
    if (event.key === 'ArrowDown') { event.preventDefault(); open('first') }
    else if (event.key === 'ArrowUp') { event.preventDefault(); open('last') }
    else if (event.key === 'Escape' && isOpen()) { event.preventDefault(); close(true) }
  })
  list.addEventListener('keydown', event => {
    const all = items()
    const index = all.indexOf(document.activeElement as HTMLAnchorElement)
    switch (event.key) {
      case 'ArrowDown': event.preventDefault(); all[(index + 1) % all.length]?.focus(); break
      case 'ArrowUp': event.preventDefault(); all[(index - 1 + all.length) % all.length]?.focus(); break
      case 'Home': event.preventDefault(); all[0]?.focus(); break
      case 'End': event.preventDefault(); all[all.length - 1]?.focus(); break
      case 'Escape': event.preventDefault(); close(true); break
      case 'Tab': close(false); break
      case ' ': event.preventDefault(); (document.activeElement as HTMLElement | null)?.click(); break
    }
  })
  list.addEventListener('click', () => { setTimeout(() => close(true), 0) })

  const outside = (event: Event) => {
    if (!wrap.isConnected) {
      document.removeEventListener('pointerdown', outside, true)
      document.removeEventListener('focusin', outside, true)
      return
    }
    if (isOpen() && !wrap.contains(event.target as Node)) close(false)
  }
  document.addEventListener('pointerdown', outside, true)
  document.addEventListener('focusin', outside, true)
  return wrap
}

export function createHelpLink(proto: HTMLAnchorElement): HTMLAnchorElement {
  const link = proto.cloneNode(true) as HTMLAnchorElement
  link.removeAttribute('id')
  link.hidden = false
  link.classList.add('fm-help-btn')
  link.rel = 'noopener noreferrer'
  for (const type of ['pointerdown', 'focus', 'mouseenter', 'click', 'contextmenu'] as const) link.addEventListener(type, () => updateHandbookHref(link))
  updateHandbookHref(link)
  return link
}

/**
 * The layout renders one hidden prototype link (its icon and href are the template). Pages are
 * swapped without a reload (ClientRouter), so a fresh menu is attached to the new page header
 * every time.
 */
export function placeHandbookButton(root: ParentNode = document): HTMLElement | null {
  const proto = root.querySelector<HTMLAnchorElement>('#fm-handbook-proto')
  const main = root.querySelector('main')
  if (!proto || !main) return null
  const slot = findHelpSlot(main, window.matchMedia(MOBILE_HELP_QUERY).matches)
  if (!slot) return null
  const existing = main.querySelector<HTMLElement>(PAGE_HELP_LINK)
  if (existing) {
    if (existing.parentElement !== slot.parent) {
      const focused = existing.contains(document.activeElement) ? document.activeElement as HTMLElement : null
      slot.parent.append(existing)
      focused?.focus({ preventScroll: true })
    }
    placeNewsButton(main, existing)
    return existing
  }
  // With a single entry (the support page itself) the button just opens the manual.
  const menu = mayOfferReportLink(location.pathname) ? createHelpMenu(proto) : createHelpLink(proto)
  if (slot.row) slot.parent.classList.add('fm-help-row')
  slot.parent.append(menu)
  placeNewsButton(main, menu)
  return menu
}

/** The news button sits directly left of the help button, exactly once per page. */
function placeNewsButton(main: ParentNode, help: HTMLElement): void {
  const all = Array.from(main.querySelectorAll<HTMLElement>('.fm-news-btn'))
  const news = all[0] ?? createNewsButton()
  all.slice(1).forEach(extra => extra.remove())
  if (news.nextElementSibling !== help) help.before(news)
}

/**
 * Where the help button goes inside a dialog, first match wins. Dialogs without any of these
 * (plain confirm/alert boxes, a bare title without a header) get no button.
 * Special cases: put `data-help-slot` on the header (or its actions) of the dialog.
 */
export const DIALOG_HEADS = [
  '[data-help-slot]',
  '.fm-form-dialog-header .fm-header-actions',
  '.fm-form-dialog-header',
  '.fm-section-header',
  '.entity-extra-fields-dialog-header',
  '.filament-color-dialog-header',
]

/** Dialogs that never get a button, even if they have a header (confirm/alert style). */
const DIALOG_SKIP = '#fm-confirm-overlay, [data-help-skip]'

/** Icon-only close button (× or an empty button named close), not a text button like "Cancel". */
function isIconCloseButton(el: Element): boolean {
  if (!el.matches('button, a')) return false
  if (el.classList.contains('fm-help-btn')) return false
  const text = (el.textContent ?? '').trim()
  if (/^[×✕✖xX]$/.test(text)) return true
  const names = Array.from(el.attributes).map(a => a.name).join(' ')
  return text === '' && /close/i.test(`${el.id} ${el.className} ${names}`)
}

export function findDialogHead(root: Element): Element | null {
  for (const selector of DIALOG_HEADS) {
    const head = root.querySelector(selector)
    if (head) return head
  }
  return null
}

/** Manual URL for a button inside a dialog: nearest data-handbook ancestor, else the route. */
export function updateDialogHandbookHref(link: HTMLAnchorElement): void {
  const own = link.closest('[data-handbook]')?.getAttribute('data-handbook')
  link.href = getHandbookUrl({
    pathname: location.pathname,
    lang: getLang(),
    dialogKey: isHandbookKey(own) ? own : null,
  })
}

/** Adds a help button to one dialog head if it has none yet. Returns the button when added. */
export function addDialogHelpButton(root: Element, proto: HTMLAnchorElement): HTMLAnchorElement | null {
  if (root.matches(DIALOG_SKIP) || root.querySelector('.fm-help-btn--dialog')) return null
  const head = findDialogHead(root)
  if (!head) return null
  const link = proto.cloneNode(true) as HTMLAnchorElement
  link.removeAttribute('id')
  link.hidden = false
  link.classList.add('fm-help-btn', 'fm-help-btn--dialog')
  // Never between buttons: left of an action group, left of a lone corner ×, else at the end.
  const last = head.lastElementChild
  const first = head.firstElementChild
  if (last && isIconCloseButton(last)) head.insertBefore(link, last)
  else if (first && first.matches('button, a.fm-btn')) head.prepend(link)
  else head.append(link)
  for (const type of ['pointerdown', 'focus', 'mouseenter', 'click', 'contextmenu'] as const) {
    link.addEventListener(type, () => updateDialogHandbookHref(link))
  }
  updateDialogHandbookHref(link)
  return link
}

/** Walks all dialogs in the document; safe to call repeatedly. */
export function placeDialogHelpButtons(root: ParentNode = document): void {
  const proto = root.querySelector<HTMLAnchorElement>('#fm-handbook-proto')
  if (!proto) return
  root.querySelectorAll(DIALOG_ROOTS).forEach(el => addDialogHelpButton(el, proto))
}

let dialogObserver: MutationObserver | undefined

/** Dialogs are created by pages and scripts at any time, and the body is replaced on navigation. */
function watchDialogs(): void {
  dialogObserver?.disconnect()
  if (typeof MutationObserver === 'undefined') return
  let queued = false
  dialogObserver = new MutationObserver(() => {
    if (queued) return
    queued = true
    requestAnimationFrame(() => {
      queued = false
      placeDialogHelpButtons()
    })
  })
  dialogObserver.observe(document.documentElement, { childList: true, subtree: true })
}

let observer: MutationObserver | undefined

/** Some pages render their header after load (printer, print job): keep an eye on <main>. */
function watchMain(): void {
  observer?.disconnect()
  const main = document.querySelector('main')
  if (!main || typeof MutationObserver === 'undefined') return
  let queued = false
  observer = new MutationObserver(() => {
    if (queued) return
    queued = true
    requestAnimationFrame(() => {
      queued = false
      if (!main.querySelector(PAGE_HELP_LINK)) placeHandbookButton()
    })
  })
  observer.observe(main, { childList: true, subtree: true })
}

export function setupHandbookButton(): void {
  placeHandbookButton()
  placeDialogHelpButtons()
  watchMain()
  watchDialogs()
  window.matchMedia(MOBILE_HELP_QUERY).addEventListener('change', () => {
    if (document.querySelector(`main ${MOBILE_HELP_SLOT}`)) placeHandbookButton()
  })
  document.addEventListener('astro:after-swap', () => {
    placeHandbookButton()
    placeDialogHelpButtons()
    watchMain()
    watchDialogs()
  })
}
