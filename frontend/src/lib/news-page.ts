/** Logic of pages/news.astro: list, mark as read when seen, "mark all as read". */

import { isAbortError } from './abort'
import { getLang } from './i18n'
import {
  applyNewsBadge, fetchNews, markAllNewsRead, markNewsRead, pickText, reportNewsShown, type NewsItem, type NewsResponse,
} from './news'
import { escapeHtml, renderNewsMarkdown } from './news-markdown'

export interface NewsPageElements {
  list: HTMLElement
  state: HTMLElement
  error: HTMLElement
  readAll: HTMLButtonElement
  t: (key: string, vars?: Record<string, string | number>) => string
}

const TYPES = ['info', 'plugin', 'release', 'important']

function formatDate(value: string | null): string {
  const date = value ? new Date(value) : null
  return date && !Number.isNaN(date.getTime()) ? date.toLocaleDateString(getLang()) : ''
}

export function renderNewsCard(item: NewsItem, lang: string, t: NewsPageElements['t']): string {
  const type = TYPES.includes(item.type) ? item.type : 'info'
  const label = pickText(item.link_label, lang)
  const link = item.link_url
    ? `<a class="fm-btn fm-btn-outline" href="${escapeHtml(item.link_url)}"${item.link_url.startsWith('https://') ? ' target="_blank" rel="noopener noreferrer"' : ''}>${escapeHtml(label || t('news.openLink'))}</a>`
    : ''
  const date = formatDate(item.published_at)
  return `<li class="news-card news-card--${type}${item.read ? '' : ' news-card--unread'}" data-news-id="${item.id}">
    <header>
      <span class="fm-pill news-pill news-pill--${type}">${escapeHtml(t(`news.type.${type}`))}</span>
      ${date ? `<time datetime="${escapeHtml(item.published_at ?? '')}">${escapeHtml(date)}</time>` : ''}
      <span class="news-new"${item.read ? ' hidden' : ''}>${escapeHtml(t('news.unread'))}</span>
    </header>
    <h2>${escapeHtml(pickText(item.title, lang))}</h2>
    <div class="news-body">${renderNewsMarkdown(pickText(item.body, lang))}</div>
    ${link}
  </li>`
}

export async function initNewsPage(el: NewsPageElements, signal: AbortSignal): Promise<void> {
  const { t } = el
  let news: NewsResponse
  el.error.innerHTML = ''
  el.state.textContent = t('common.loading')
  try {
    news = await fetchNews()
  } catch (error) {
    if (signal.aborted || isAbortError(error)) return
    el.state.textContent = ''
    el.error.innerHTML = `<div class="fm-alert-error">${escapeHtml(t('news.loadFailed'))}</div>`
    return
  }
  if (signal.aborted) return
  if (!news.enabled) {
    el.state.textContent = t('news.disabled')
    applyNewsBadge(0)
    return
  }
  if (!news.items.length) {
    el.state.textContent = t('news.empty')
    applyNewsBadge(0)
    return
  }
  el.state.textContent = ''
  const lang = getLang()
  el.list.innerHTML = news.items.map(item => renderNewsCard(item, lang, t)).join('')
  let unread = news.items.filter(item => !item.read).length
  const pending = new Set<number>()

  const refresh = () => {
    applyNewsBadge(unread)
    el.readAll.hidden = unread === 0
  }
  const settle = (id: number) => {
    const card = el.list.querySelector<HTMLElement>(`[data-news-id="${id}"]`)
    if (!card || !card.classList.contains('news-card--unread')) return
    card.classList.remove('news-card--unread')
    card.querySelector<HTMLElement>('.news-new')!.hidden = true
    unread = Math.max(0, unread - 1)
    refresh()
  }
  const reported = new Set<number>()
  const shown = (id: number) => {
    if (reported.has(id)) return
    reported.add(id)
    reportNewsShown(id)
  }
  const seen = (id: number) => {
    const item = news.items.find(i => i.id === id)
    if (!item || item.read || pending.has(id)) return
    pending.add(id)
    item.read = true
    markNewsRead(id).then(() => settle(id), () => { item.read = false; pending.delete(id) })
  }

  refresh()
  const cards = Array.from(el.list.querySelectorAll<HTMLElement>('[data-news-id]'))
  if (typeof IntersectionObserver === 'function') {
    const shownObserver = new IntersectionObserver(entries => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue
        shownObserver.unobserve(entry.target)
        shown(Number((entry.target as HTMLElement).dataset.newsId))
      }
    }, { threshold: 0.6 })
    signal.addEventListener('abort', () => shownObserver.disconnect(), { once: true })
    const observer = new IntersectionObserver(entries => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue
        observer.unobserve(entry.target)
        const id = Number((entry.target as HTMLElement).dataset.newsId)
        shown(id)
        seen(id)
      }
    }, { threshold: 0.6 })
    for (const card of cards) {
      if (card.classList.contains('news-card--unread')) observer.observe(card)
      else shownObserver.observe(card)
    }
    signal.addEventListener('abort', () => observer.disconnect(), { once: true })
  } else {
    for (const card of cards) { shown(Number(card.dataset.newsId)); seen(Number(card.dataset.newsId)) }
  }

  el.readAll.addEventListener('click', async () => {
    el.readAll.disabled = true
    try {
      await markAllNewsRead()
      for (const item of news.items) item.read = true
      for (const card of cards) {
        card.classList.remove('news-card--unread')
        card.querySelector<HTMLElement>('.news-new')!.hidden = true
      }
      unread = 0
      refresh()
    } catch {
      el.error.innerHTML = `<div class="fm-alert-error">${escapeHtml(t('news.loadFailed'))}</div>`
    } finally {
      el.readAll.disabled = false
    }
  }, { signal })
}
