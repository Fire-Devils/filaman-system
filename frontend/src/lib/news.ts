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

/** Anonymous counter: the news was displayed. Fire and forget, never disturbs the page. */
export function reportNewsShown(id: number): void {
  void api.post<void>(`/news/${id}/shown`).catch(() => { /* optional */ })
}

export function markAllNewsRead(): Promise<void> {
  return api.post<void>('/news/read-all')
}

const ENVELOPE_SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect width="20" height="16" x="2" y="4" rx="2"/><path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"/></svg>'
const NEWS_BUTTON = '.fm-news-btn'

/** Last known state; null until the first answer. New buttons (page swaps) start from it. */
let state: { enabled: boolean; count: number } | null = null

/** Icon button next to the help button in the page header; hidden until news are known to be on. */
export function createNewsButton(): HTMLAnchorElement {
  const link = document.createElement('a')
  link.href = '/news'
  link.className = 'fm-btn fm-btn-outline fm-news-btn'
  link.hidden = true
  link.innerHTML = `${ENVELOPE_SVG}<i class="fm-news-badge" aria-hidden="true" hidden></i>`
  applyToButton(link)
  return link
}

function applyToButton(link: HTMLElement): void {
  const badge = link.querySelector<HTMLElement>('.fm-news-badge')
  const enabled = state?.enabled === true
  const n = enabled ? state!.count : 0
  link.hidden = !enabled
  if (badge) {
    badge.hidden = n === 0
    badge.dataset.count = n > 99 ? '99+' : String(n)
  }
  const label = n > 0 ? t('news.nav.withCount', { n }) : t('nav.news')
  link.setAttribute('aria-label', label)
  link.title = label
}

/** Sets the unread count on every news button (text only via CSS, so the link name stays clean). */
export function applyNewsBadge(count: number, root: ParentNode = document, enabled = true): void {
  const n = Number.isFinite(count) ? Math.max(0, Math.trunc(count)) : 0
  state = { enabled, count: n }
  root.querySelectorAll<HTMLElement>(NEWS_BUTTON).forEach(applyToButton)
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
      applyNewsBadge(count, document, !!news.enabled)
      return count
    })
    .catch(() => null)
    .finally(() => { inflight = null })
  return inflight
}

export function _resetNewsBadgeForTests(): void {
  lastFetch = 0
  inflight = null
  state = null
}
