/**
 * News of the FilaMan-DB, as delivered by the local API (contract: docs/news.md).
 * Pages: pages/news.astro and the dashboard banner (news-banner.ts).
 */

import { api } from './api'
import { t } from './i18n'

export type NewsType = 'info' | 'plugin' | 'release' | 'important'
export type LocalizedText = Record<string, string | undefined>

export interface NewsItem {
  id: number
  type: NewsType
  title: LocalizedText
  body: LocalizedText
  link_url: string | null
  link_label: LocalizedText | null
  published_at: string | null
  read: boolean
}

export interface NewsResponse { enabled: boolean; items: NewsItem[]; unread_count: number }

const MIN_INTERVAL_MS = 60_000
let lastFetch = 0
let inflight: Promise<number | null> | null = null

/** Text in the user's language, otherwise English, otherwise German. */
export function pickText(text: LocalizedText | null | undefined, lang: string): string {
  if (!text) return ''
  const base = lang.toLowerCase().split('-')[0]
  return text[lang.toLowerCase()] || text[base] || text.en || text.de || Object.values(text).find(Boolean) || ''
}

export function fetchNews(): Promise<NewsResponse> {
  return api.get<NewsResponse>('/news', { cache: 'no-store' })
}

export function markNewsRead(id: number): Promise<void> {
  return api.post<void>(`/news/${id}/read`)
}

export function markAllNewsRead(): Promise<void> {
  return api.post<void>('/news/read-all')
}

/** Count of unread news on the sidebar entry (text only via CSS, so the link name stays clean). */
export function applyNewsBadge(count: number, root: ParentNode = document): void {
  const link = root.querySelector<HTMLAnchorElement>('#news-nav-item')
  const badge = link?.querySelector<HTMLElement>('.fm-nav-badge')
  if (!link || !badge) return
  const n = Number.isFinite(count) ? Math.max(0, Math.trunc(count)) : 0
  badge.hidden = n === 0
  badge.dataset.count = n > 99 ? '99+' : String(n)
  if (n > 0) {
    const label = `${t('nav.news')}: ${t('news.nav.unread', { n })}`
    link.setAttribute('aria-label', label)
    link.title = label
  } else {
    link.removeAttribute('aria-label')
    link.removeAttribute('title')
  }
}

/** One call per minute at most; call only for a signed-in user. Switched off: no count. */
export function refreshNewsBadge(options: { force?: boolean; now?: number } = {}): Promise<number | null> {
  const now = options.now ?? Date.now()
  if (inflight) return inflight
  if (!options.force && now - lastFetch < MIN_INTERVAL_MS) return Promise.resolve(null)
  lastFetch = now
  inflight = fetchNews()
    .then(news => {
      const count = news.enabled ? Number(news.unread_count) || 0 : 0
      applyNewsBadge(count)
      return count
    })
    .catch(() => null)
    .finally(() => { inflight = null })
  return inflight
}

export function _resetNewsBadgeForTests(): void {
  lastFetch = 0
  inflight = null
}
