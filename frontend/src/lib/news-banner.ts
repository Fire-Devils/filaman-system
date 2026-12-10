/**
 * Dashboard banner for unread "important" news. Dismissing a banner marks the news as read.
 * Target page: pages/index.astro
 */

import { isAbortError } from './abort'
import { getLang, t } from './i18n'
import { applyNewsBadge, fetchNews, markNewsRead, pickText, reportNewsShown, type NewsItem } from './news'
import { escapeHtml, renderNewsMarkdown } from './news-markdown'

export function renderNewsBanner(item: NewsItem, lang: string): string {
  const label = pickText(item.link_label, lang)
  const link = item.link_url
    ? `<a class="fm-btn fm-btn-outline news-banner-link" href="${escapeHtml(item.link_url)}"${item.link_url.startsWith('https://') ? ' target="_blank" rel="noopener noreferrer"' : ''}>${escapeHtml(label || t('news.openLink'))}</a>`
    : ''
  return `<div class="fm-alert-warning news-banner" role="region" aria-label="${escapeHtml(t('news.banner.label'))}" data-news-id="${item.id}">
    <div class="news-banner-text">
      <strong>${escapeHtml(pickText(item.title, lang))}</strong>
      <div class="news-body">${renderNewsMarkdown(pickText(item.body, lang))}</div>
      ${link}
    </div>
    <button type="button" class="news-banner-close" data-news-close title="${escapeHtml(t('news.dismiss'))}" aria-label="${escapeHtml(t('news.dismiss'))}">&#10005;</button>
  </div>`
}

export async function mountNewsBanner(host: HTMLElement | null, signal?: AbortSignal): Promise<void> {
  if (!host) return
  host.innerHTML = ''
  let unread: NewsItem[]
  let remaining = 0
  try {
    const news = await fetchNews()
    if (signal?.aborted || !news.enabled) return
    unread = news.items.filter(item => item.type === 'important' && !item.read)
    remaining = news.unread_count
  } catch (error) {
    if (!isAbortError(error)) console.warn('News banner unavailable', error)
    return
  }
  if (!unread.length) return
  const lang = getLang()
  host.innerHTML = unread.map(item => renderNewsBanner(item, lang)).join('')
  for (const item of unread) reportNewsShown(item.id)
  host.addEventListener('click', event => {
    const close = (event.target as HTMLElement).closest('[data-news-close]')
    const banner = close?.closest<HTMLElement>('[data-news-id]')
    if (!banner) return
    const id = Number(banner.dataset.newsId)
    banner.remove()
    remaining = Math.max(0, remaining - 1)
    applyNewsBadge(remaining)
    void markNewsRead(id).catch(() => { /* stays unread and shows again next time */ })
  }, { signal })
}
