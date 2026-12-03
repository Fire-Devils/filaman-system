// @vitest-environment happy-dom
import { readFileSync } from 'node:fs'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import de from '../i18n/de.json'
import en from '../i18n/en.json'
import fr from '../i18n/fr.json'
import { setLang } from './i18n'
import { _resetNewsBadgeForTests, applyNewsBadge, pickText, refreshNewsBadge } from './news'
import { renderNewsBanner } from './news-banner'
import { renderNewsCard } from './news-page'

const layout = readFileSync('src/layouts/Layout.astro', 'utf8')
const catalogs = { de, en, fr } as const
const leaves = (value: unknown, prefix = ''): string[] =>
  typeof value === 'string' ? [prefix] : Object.entries(value as object).flatMap(([k, v]) => leaves(v, prefix ? `${prefix}.${k}` : k))

describe('pickText', () => {
  it('prefers the user language, then en, then de', () => {
    expect(pickText({ de: 'a', en: 'b', fr: 'c' }, 'fr')).toBe('c')
    expect(pickText({ de: 'a', en: 'b' }, 'fr')).toBe('b')
    expect(pickText({ de: 'a' }, 'fr')).toBe('a')
    expect(pickText({ de: 'a', en: 'b' }, 'de-AT')).toBe('a')
    expect(pickText(null, 'en')).toBe('')
  })
})

describe('sidebar entry', () => {
  it('sits at the end of the first section, before the plugin and admin groups', () => {
    const news = layout.indexOf('href="/news"')
    expect(news).toBeGreaterThan(layout.indexOf('href="/support"'))
    expect(news).toBeLessThan(layout.indexOf('id="plugin-nav"'))
    expect(layout).toContain('data-i18n="nav.news"')
    expect(layout.match(/refreshNewsBadge\(/g)!.length).toBe(1)
  })
})

describe('badge', () => {
  beforeEach(() => {
    setLang('de')
    _resetNewsBadgeForTests()
    document.body.innerHTML = '<a href="/news" id="news-nav-item"><span>News</span><i class="fm-nav-badge" aria-hidden="true" hidden></i></a>'
  })
  afterEach(() => { vi.unstubAllGlobals() })

  it('shows the count and hides at zero', () => {
    const badge = document.querySelector<HTMLElement>('.fm-nav-badge')!
    applyNewsBadge(120)
    expect(badge.hidden).toBe(false)
    expect(badge.dataset.count).toBe('99+')
    applyNewsBadge(0)
    expect(badge.hidden).toBe(true)
  })

  it('shows no count while news are switched off', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ enabled: false, items: [], unread_count: 4 }), { status: 200, headers: { 'Content-Type': 'application/json' } })))
    expect(await refreshNewsBadge({ force: true })).toBe(0)
    expect(document.querySelector<HTMLElement>('.fm-nav-badge')!.hidden).toBe(true)
  })
})

describe('rendering', () => {
  const item = {
    id: 3, type: 'important' as const, title: { de: 'Titel <b>', en: 'Title' }, body: { de: 'Text **x**', en: 'Text' },
    link_url: 'https://example.org/a', link_label: { de: 'Los', en: 'Go' }, published_at: '2026-12-03T10:00:00Z', read: false,
  }
  it('escapes the title and renders the link safely in cards and banners', () => {
    const t = (key: string) => key
    const card = renderNewsCard(item, 'de', t)
    expect(card).toContain('Titel &lt;b&gt;')
    expect(card).toContain('<strong>x</strong>')
    expect(card).toContain('target="_blank" rel="noopener noreferrer"')
    expect(card).toContain('news-card--unread')
    const banner = renderNewsBanner(item, 'en')
    expect(banner).toContain('data-news-id="3"')
    expect(banner).toContain('>Go<')
  })
})

describe('translations', () => {
  it.each(['de', 'fr'] as const)('%s has exactly the news keys of English', lang => {
    expect(leaves(catalogs[lang].news).sort()).toEqual(leaves(en.news).sort())
    for (const key of ['newsTitle', 'newsEnabled', 'newsEnabledHint']) expect((catalogs[lang].admin as unknown as Record<string, string>)[key]).toEqual(expect.any(String))
    expect(catalogs[lang].nav.news).toEqual(expect.any(String))
  })

  it('keeps the German texts in the informal form', () => {
    const texts = [...leaves(de.news).map(k => k.split('.').reduce((n: any, p) => n[p], de.news as any) as string), de.admin.newsEnabledHint]
    for (const text of texts) expect(text).not.toMatch(/\b(Sie|Ihre|Ihr|Ihnen)\b/)
  })
})
