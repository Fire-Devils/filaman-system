// @vitest-environment happy-dom
import { readFileSync } from 'node:fs'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { arrangeSidebarItems } from './sidebar-preferences'
import { _resetSupportBadgeForTests, applySupportBadge, refreshSupportBadge } from './support-badge'
import { setLang, t } from './i18n'

const layout = readFileSync('src/layouts/Layout.astro', 'utf8')

describe('sidebar entry', () => {
  it('sits at the end of the first section: after the spool log, before the plugin and admin groups', () => {
    const support = layout.indexOf('href="/support"')
    expect(support).toBeGreaterThan(layout.indexOf('href="/spool-log"'))
    expect(support).toBeLessThan(layout.indexOf('id="plugin-nav"'))
    expect(support).toBeLessThan(layout.indexOf('id="admin-nav"'))
    expect(layout).toContain('data-i18n="nav.support"')
  })

  it('lands after the last page of the first section for existing sidebar layouts', () => {
    const saved = ['/', '/spools', '/spool-log', 'plugin-nav', 'admin-nav', 'sidebar-color-mode', 'sidebar-profile']
    const all = saved.slice(0, 3).concat('/support', saved.slice(3)).map(id => ({ id }))
    const result = arrangeSidebarItems(all, saved.map(id => ({ id, shown: true })), ['plugin-nav', 'admin-nav', 'sidebar-profile'])
    expect(result.map(item => item.id)).toEqual(['/', '/spools', '/spool-log', '/support', 'plugin-nav', 'admin-nav', 'sidebar-color-mode', 'sidebar-profile'])
  })

  it('only asks for the unread count after the session check succeeded, not when embedded', () => {
    const call = layout.indexOf('void refreshSupportBadge()')
    expect(call).toBeGreaterThan(layout.indexOf('throw new Error(`Session check returned'))
    expect(layout.slice(call - 40, call)).toContain('!embedded')
    expect(layout.match(/refreshSupportBadge\(/g)!.length).toBe(1)
  })

  it('keeps the badge number out of the link text', () => {
    expect(layout).toMatch(/<i class="fm-nav-badge" aria-hidden="true" hidden><\/i>/)
  })
})

describe('error alert link', () => {
  it('goes through the shared alert dialog, once per message, never on login or support pages', () => {
    expect(layout).toContain('const requestId = takeServerErrorFor(message)')
    expect(layout).toContain('requestId && mayOfferReportLink(location.pathname)')
    expect(layout).toContain('id="fm-confirm-report"')
    expect(layout).toMatch(/pendingReportId = null\n/)
  })
})

describe('badge', () => {
  beforeEach(() => {
    setLang('de')
    _resetSupportBadgeForTests()
    document.body.innerHTML = '<a href="/support" id="support-nav-item"><span>Support</span><i class="fm-nav-badge" aria-hidden="true" hidden></i></a>'
  })
  afterEach(() => { vi.unstubAllGlobals() })

  it('shows the count through data-count and names it for screen readers', () => {
    const link = document.querySelector<HTMLAnchorElement>('#support-nav-item')!
    const badge = link.querySelector<HTMLElement>('.fm-nav-badge')!
    applySupportBadge(3)
    expect(badge.hidden).toBe(false)
    expect(badge.dataset.count).toBe('3')
    expect(badge.textContent).toBe('')
    expect(link.getAttribute('aria-label')).toBe(`${t('nav.support')}: ${t('support.nav.unread', { n: 3 })}`)
    applySupportBadge(250)
    expect(badge.dataset.count).toBe('99+')
    applySupportBadge(0)
    expect(badge.hidden).toBe(true)
    expect(link.hasAttribute('aria-label')).toBe(false)
  })

  it('asks the status endpoint at most once a minute and ignores failures', async () => {
    const fetchMock = vi.fn(async (_url: string) => new Response(JSON.stringify({ unread_count: 2 })))
    vi.stubGlobal('fetch', fetchMock)
    expect(await refreshSupportBadge({ now: 100_000 })).toBe(2)
    expect(await refreshSupportBadge({ now: 120_000 })).toBeNull()
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(String(fetchMock.mock.calls[0][0])).toBe('/api/v1/support/status')
    expect(document.querySelector<HTMLElement>('.fm-nav-badge')!.dataset.count).toBe('2')
    fetchMock.mockRejectedValueOnce(new Error('offline'))
    expect(await refreshSupportBadge({ now: 200_000 })).toBeNull()
    expect(document.querySelector<HTMLElement>('.fm-nav-badge')!.dataset.count).toBe('2')
  })
})
