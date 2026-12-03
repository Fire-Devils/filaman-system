// @vitest-environment happy-dom
import { readFileSync } from 'node:fs'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import de from '../i18n/de.json'
import en from '../i18n/en.json'
import fr from '../i18n/fr.json'
import { setLang } from './i18n'
import { _resetNewsBadgeForTests, applyNewsBadge, pickText, refreshNewsBadge } from './news'
import { placeHandbookButton } from './handbook-button'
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

describe('header button', () => {
  const page = (inner = '<div class="fm-list-toolbar"><h1>Titel</h1></div>') => {
    document.body.innerHTML = `<a id="fm-handbook-proto" href="https://docu.filaman.app" hidden><svg></svg></a><main>${inner}</main>`
    window.matchMedia = ((q: string) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia
  }
  beforeEach(() => { setLang('de'); _resetNewsBadgeForTests() })
  afterEach(() => { vi.unstubAllGlobals() })

  it('is no longer a sidebar entry and is refreshed once', () => {
    expect(layout).not.toContain('news-nav-item')
    expect(layout).not.toContain('href="/news"')
    expect(layout.match(/refreshNewsBadge\(/g)!.length).toBe(1)
  })

  it('sits directly left of the help button, once, also after placing again', () => {
    page()
    placeHandbookButton()
    placeHandbookButton()
    const buttons = document.querySelectorAll('main .fm-news-btn')
    expect(buttons.length).toBe(1)
    expect(buttons[0].getAttribute('href')).toBe('/news')
    expect(buttons[0].nextElementSibling?.matches('.fm-help-menu, .fm-help-btn')).toBe(true)
    expect(buttons[0].classList.contains('fm-btn-outline')).toBe(true)
  })

  it('shows the count as badge and label, none at zero, hidden when switched off', () => {
    page()
    applyNewsBadge(3)
    placeHandbookButton()
    const button = document.querySelector<HTMLElement>('.fm-news-btn')!
    const badge = button.querySelector<HTMLElement>('.fm-news-badge')!
    expect(button.hidden).toBe(false)
    expect(badge.hidden).toBe(false)
    expect(badge.dataset.count).toBe('3')
    expect(button.getAttribute('aria-label')).toBe('Neuigkeiten (3 ungelesen)')
    applyNewsBadge(120)
    expect(badge.dataset.count).toBe('99+')
    applyNewsBadge(0)
    expect(badge.hidden).toBe(true)
    expect(button.getAttribute('aria-label')).toBe('Neuigkeiten')
    applyNewsBadge(5, document, false)
    expect(button.hidden).toBe(true)
  })

  it('stays hidden until news are known to be on, and uses the state on new pages', async () => {
    page()
    placeHandbookButton()
    expect(document.querySelector<HTMLElement>('.fm-news-btn')!.hidden).toBe(true)
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ enabled: false, items: [], unread_count: 4 }), { status: 200, headers: { 'Content-Type': 'application/json' } })))
    expect(await refreshNewsBadge({ force: true })).toBe(0)
    expect(document.querySelector<HTMLElement>('.fm-news-btn')!.hidden).toBe(true)
    applyNewsBadge(2)
    page()
    placeHandbookButton()
    expect(document.querySelector<HTMLElement>('.fm-news-btn')!.hidden).toBe(false)
    expect(document.querySelector<HTMLElement>('.fm-news-badge')!.dataset.count).toBe('2')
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
    for (const key of ['newsTitle', 'newsEnabled', 'newsEnabledHint', 'newsStatsEnabled', 'newsStatsEnabledHint']) expect((catalogs[lang].admin as unknown as Record<string, string>)[key]).toEqual(expect.any(String))
    expect(catalogs[lang].nav.news).toEqual(expect.any(String))
  })

  it('keeps the German texts in the informal form', () => {
    const texts = [...leaves(de.news).map(k => k.split('.').reduce((n: any, p) => n[p], de.news as any) as string), de.admin.newsEnabledHint, de.admin.newsStatsEnabled, de.admin.newsStatsEnabledHint]
    for (const text of texts) expect(text).not.toMatch(/\b(Sie|Ihre|Ihr|Ihnen)\b/)
  })
})
