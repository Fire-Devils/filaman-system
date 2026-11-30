import { api } from './api'
import { t } from './i18n'

const MIN_INTERVAL_MS = 60_000
let lastFetch = 0
let inflight: Promise<number | null> | null = null

/** Shows the number of unread support replies on the sidebar entry (text only via CSS, so the link name stays clean). */
export function applySupportBadge(count: number, root: ParentNode = document): void {
  const link = root.querySelector<HTMLAnchorElement>('#support-nav-item')
  const badge = link?.querySelector<HTMLElement>('.fm-nav-badge')
  if (!link || !badge) return
  const n = Number.isFinite(count) ? Math.max(0, Math.trunc(count)) : 0
  badge.hidden = n === 0
  badge.dataset.count = n > 99 ? '99+' : String(n)
  if (n > 0) {
    const label = `${t('nav.support')}: ${t('support.nav.unread', { n })}`
    link.setAttribute('aria-label', label)
    link.title = label
  } else {
    link.removeAttribute('aria-label')
    link.removeAttribute('title')
  }
}

/** One status call per minute at most; call only for a signed-in user. */
export function refreshSupportBadge(options: { force?: boolean; now?: number } = {}): Promise<number | null> {
  const now = options.now ?? Date.now()
  if (inflight) return inflight
  if (!options.force && now - lastFetch < MIN_INTERVAL_MS) return Promise.resolve(null)
  lastFetch = now
  inflight = api.get<{ unread_count?: number }>('/support/status', { cache: 'no-store' })
    .then(status => {
      const count = Number(status.unread_count) || 0
      applySupportBadge(count)
      return count
    })
    .catch(() => null)
    .finally(() => { inflight = null })
  return inflight
}

export function _resetSupportBadgeForTests(): void {
  lastFetch = 0
  inflight = null
}
