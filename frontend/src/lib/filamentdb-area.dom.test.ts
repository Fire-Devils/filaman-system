// @vitest-environment happy-dom
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { bootAstroPage } from '../../tests/helpers/astro-page'
import { countOpenOwn, initFdbTabs, setOpenCount } from './filamentdb-tabs'
import { initColumnReorder } from './column-reorder'
import { initColumnPicker } from './column-picker'
import * as filters from './table-column-filters'
import { escapeHtml } from './extra-fields'

const state = vi.hoisted(() => ({ user: null as unknown, contributions: [] as unknown[] }))
vi.mock('./auth', () => ({
  getMe: async () => state.user,
  hasPermission: (user: { is_superadmin: boolean; permissions: string[] }, permission: string) => user.is_superadmin || user.permissions.includes(permission),
}))
vi.mock('./api', () => ({ api: { get: vi.fn(async () => ({ items: state.contributions })) } }))
vi.mock('./i18n', () => ({ t: (key: string, params?: { count?: number }) => params?.count !== undefined ? `${params.count} open` : key }))

const admin = { id: 1, is_superadmin: true, permissions: [] as string[] }
const normal = { id: 2, is_superadmin: false, permissions: ['filamentdb:contribute'] }
const noRights = { id: 3, is_superadmin: false, permissions: [] as string[] }

beforeEach(() => { state.user = admin; state.contributions = [] })
afterEach(() => { document.body.replaceChildren(); vi.unstubAllGlobals() })

const context = (overrides: Record<string, unknown> = {}) => ({
  hasPermission: true, userId: 1, canContribute: true, pluginActive: true, tokenSaved: true, needsToken: false, ...overrides,
})

async function bootOverview(user: unknown, ctx: unknown, active = true) {
  state.user = user
  const openBulkMatchDialog = vi.fn()
  const { getMe, hasPermission } = await import('./auth')
  await bootAstroPage('filamentdb', {
    api: { get: async () => ({ active }) }, getMe, hasPermission, initI18n: async () => {}, t: (key: string) => key,
    loadContribContext: async () => ctx, openBulkMatchDialog, initFdbTabs,
  })
  return openBulkMatchDialog
}

const shown = () => [...document.querySelectorAll<HTMLElement>('.fdbp-card')].filter(card => !card.hidden).map(card => card.dataset.action)

it('shows every action to an admin with token and opens the bulk match directly', async () => {
  const open = await bootOverview(admin, context())
  expect(shown()).toEqual(['import', 'sync', 'match-manufacturer', 'match-filament', 'submissions', 'token', 'site'])
  document.querySelector<HTMLButtonElement>('[data-action="match-filament"] button')!.click()
  expect(open).toHaveBeenCalledWith({ type: 'filament' })
  expect(document.querySelector('[data-action="import"] a')?.getAttribute('href')).toBe('/admin/system/filamentdb-import#step-manufacturers')
  expect(document.querySelector('[data-action="sync"] a')?.getAttribute('href')).toBe('/admin/system/filamentdb-import#step-sync-linked')
  expect(document.getElementById('fdbp-info')).toHaveProperty('open', false)
})

it('hides import, sync and matching for a normal user without token, but keeps submissions and token', async () => {
  await bootOverview(normal, context({ canContribute: false, tokenSaved: false, userId: 2 }))
  expect(shown()).toEqual(['submissions', 'token', 'site'])
  expect(document.querySelector('[data-state-item="token"]')?.getAttribute('data-ok')).toBe('false')
  expect(document.querySelector('[data-state-item="token"]')?.getAttribute('href')).toBe('/settings#fdb-token-wrap')
  expect(document.querySelector('[data-state-item="plugin"]')?.hasAttribute('href')).toBe(false)
  expect(document.getElementById('fdbp-info')).toHaveProperty('open', true)
  expect([...document.querySelectorAll<HTMLElement>('.fdbp-group')].map(group => group.hidden)).toEqual([true, true, false])
})

it('hides everything that needs the plugin when it is inactive', async () => {
  await bootOverview(admin, context({ canContribute: false, pluginActive: false }), false)
  expect(shown()).toEqual(['submissions', 'token', 'site'])
  expect(document.querySelector('[data-state-item="plugin"]')?.getAttribute('data-ok')).toBe('false')
  expect(document.querySelector('[data-state-item="plugin"]')?.getAttribute('href')).toBe('/admin/system')
})

it('shows tabs by permission and counts only own open submissions', async () => {
  state.contributions = [
    { status: 'pending', created_by: 2 }, { status: 'waiting', created_by: 2 }, { status: 'published', created_by: 2 }, { status: 'pending', created_by: 9 },
  ]
  await bootOverview(normal, context({ userId: 2 }))
  const tab = (id: string) => document.querySelector<HTMLElement>(`[data-fdb-tab="${id}"]`)!
  expect(tab('import').hidden).toBe(true)
  expect(tab('token').hidden).toBe(false)
  expect(tab('token').getAttribute('href')).toBe('/settings#fdb-token-wrap')
  expect(tab('import').textContent).toContain('Match & import')
  expect(document.querySelector('.fdb-area-sub')?.textContent).toContain('Match, adopt and submit data.')
  expect(document.querySelector('[data-action="token"] a')?.getAttribute('href')).toBe('/settings#fdb-token-wrap')
  expect(tab('overview').getAttribute('aria-current')).toBe('page')
  expect(document.querySelector('[data-fdb-tabs]')?.getAttribute('aria-label')).toBeTruthy()
  await vi.waitFor(() => expect(tab('submissions').querySelector('[data-fdb-open-count]')?.textContent).toBe('2'))
  expect(countOpenOwn(state.contributions as never, 2)).toBe(2)
})

it('hides the import tab and token action without permission, and shows import for an admin', async () => {
  await bootOverview(noRights, context({ hasPermission: false, canContribute: false }))
  expect(document.querySelector<HTMLElement>('[data-fdb-tab="import"]')!.hidden).toBe(true)
  expect(document.querySelector<HTMLElement>('[data-action="token"]')!.hidden).toBe(true)
  expect(document.querySelector<HTMLElement>('[data-fdb-tab="token"]')!.hidden).toBe(true)
  expect(document.querySelector('[data-state-item="perm"]')?.getAttribute('href')).toBe('#setup')
  expect(document.getElementById('fdbp-permission-help')?.hidden).toBe(false)
  document.body.replaceChildren()
  await bootOverview(admin, context())
  expect(document.querySelector<HTMLElement>('[data-fdb-tab="import"]')!.hidden).toBe(false)
  setOpenCount(3)
  expect(document.querySelector('[data-fdb-open-count]')?.getAttribute('aria-label')).toBe('3 open')
})

it.each([6, 10])('renders submission links and result counts with %i total submissions', async total => {
  const rows = [
    { id: 1, entity_type: 'manufacturer', local_id: 5, label: 'Acme <b>', status: 'pending', created_by: 1, last_error: 'Add reference <source>', target: { type: 'manufacturer', id: 5 } },
    { id: 2, entity_type: 'filament', local_id: 7, label: 'Acme PLA', status: 'published', target: { type: 'filament', id: 7 } },
    { id: 3, entity_type: 'printer_model', local_id: 4, label: 'Bambu X1C', status: 'published', target: { type: 'printer', id: 4 } },
    { id: 4, entity_type: 'printer_model', local_id: -9, label: 'Bambu P1S', status: 'published', target: { type: 'filament', id: 7 } },
    { id: 5, entity_type: 'print_profile', local_id: 9, label: 'Std (PLA)', status: 'published', target: { type: 'filament', id: 7 } },
    { id: 6, entity_type: 'filament', local_id: 99, label: null, status: 'published', target: null },
  ]
  Object.assign(window, { __fmConfirm: vi.fn(async () => true) })
  const { t } = await vi.importActual<typeof import('./i18n')>('./i18n')
  await bootAstroPage('settings/filamentdb-contributions', {
    ...filters, initColumnReorder, initColumnPicker,
    api: { get: async () => ({ items: rows, all_users: true, total }), post: async () => ({ items: rows }) }, escapeHtml,
    contribErrorMessage: () => '', loadContribContext: async () => context({ canContribute: false }), refreshContributionsIfStale: async () => false,
    statusBadge: () => '<span></span>', initI18n: async () => {}, t, countOpenOwn, setOpenCount, initFdbTabs: async () => {},
  })
  await vi.waitFor(() => expect(document.querySelectorAll('#fdb-contrib-body tr').length).toBe(6))
  const hrefs = [...document.querySelectorAll('#fdb-contrib-body tr')].map(row => row.querySelector('a[data-fdb-target]')?.getAttribute('href') ?? null)
  expect(hrefs).toEqual(['/manufacturers?view=5', '/filaments/7', '/printers/4', '/filaments/7#print-profiles', '/filaments/7#print-profiles', null])
  expect(document.querySelector('#fdb-contrib-body a')?.innerHTML).toBe('Acme &lt;b&gt;')
  expect(document.querySelector('.fm-admin-back')).toBeNull()
  expect(document.querySelector('#fdb-list-scope')?.textContent).toBe(t('fdbContrib.list.subtitleAll'))
  const count = () => document.querySelector('[data-inventory-count]')?.textContent
  const fullCount = total === 6 ? '6 submissions' : '6 of 10 submissions'
  expect(count()).toBe(fullCount)
  expect(document.querySelector('.fdb-submission-details')?.textContent).toContain('Add reference <source>')
  const search = document.querySelector<HTMLInputElement>('#filter-search')!
  search.value = 'ACME'
  search.dispatchEvent(new Event('input'))
  await vi.waitFor(() => expect(document.querySelectorAll('[data-fdb-target]')).toHaveLength(2))
  expect(count()).toBe(total === 6 ? '2 of 6 submissions' : '2 matching · Latest 6 of 10 submissions')
  document.querySelector<HTMLButtonElement>('th.col-status .fm-header-filter-trigger')!.click()
  const panel = document.querySelector('.fm-header-filter-panel.open')!
  panel.querySelector<HTMLInputElement>('input[data-value="pending"]')!.click()
  panel.querySelector<HTMLButtonElement>('.fm-header-filter-actions .fm-btn-primary')!.click()
  expect(document.querySelectorAll('[data-fdb-target]')).toHaveLength(1)
  expect(count()).toBe(total === 6 ? '1 of 6 submissions' : '1 matching · Latest 6 of 10 submissions')
  search.value = 'unknown'
  search.dispatchEvent(new Event('input'))
  await vi.waitFor(() => expect(document.querySelector('#fdb-contrib-body')?.textContent).toContain(t('fdbContrib.list.noMatches')))
  document.querySelector<HTMLButtonElement>('#filter-clear')!.click()
  expect(document.querySelectorAll('[data-fdb-target]')).toHaveLength(5)
  expect(count()).toBe(fullCount)
  expect(document.querySelector<HTMLButtonElement>('#filter-clear')!.hidden).toBe(true)
})
