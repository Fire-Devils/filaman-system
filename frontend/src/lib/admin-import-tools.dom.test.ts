// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from 'vitest'
import { bootAstroPage } from '../../tests/helpers/astro-page'
import { initSpoolmanImportController } from './spoolman-import-controller'
import { initSpoolmanRepairController } from './spoolman-repair-controller'
import { fakeSpoolmanApi } from './spoolman-controller-test-support'

afterEach(() => { document.body.replaceChildren(); vi.unstubAllGlobals() })
const dependencies = {
  initI18n: async () => {},
  t: (key: string) => key,
  getAbortSignal: () => new AbortController().signal,
}

it('connects Spoolman preview, import and offline repair through the page controls', async () => {
  Object.assign(window, { __fmConfirm: vi.fn(async () => true), __fmAlert: vi.fn(async () => undefined) })
  const api = fakeSpoolmanApi({
    loadPreview: vi.fn(async () => ({
      summary: { vendors: 0, filaments: 0, spools: 0, locations: 0, colors: 0 },
      vendors: [], filaments: [], spools: [], locations: [], colors: [],
      extra_field_fingerprint: 'reviewed-preview', extra_field_targets: ['filament', 'spool'],
    })),
  })
  await bootAstroPage('admin/system/spoolman-import', {
    ...dependencies,
    createSpoolmanApi: () => api,
    initSpoolmanImportController,
    initSpoolmanRepairController,
  })
  expect(document.querySelector('.fm-admin-back')?.getAttribute('href')).toBe('/admin/system')
  expect(document.querySelector('h1')?.textContent).toBe('Spoolman Import')
  const step = document.getElementById('step-import')!
  expect(step.style.pointerEvents).toBe('none')
  const input = document.querySelector<HTMLInputElement>('#spoolman-url')!
  expect(document.querySelector('label[for="spoolman-url"]')).not.toBeNull()
  input.value = 'http://spoolman'
  document.querySelector<HTMLButtonElement>('#btn-test')!.click()
  await vi.waitFor(() => expect(document.getElementById('step-preview')?.style.pointerEvents).toBe('auto'))
  document.querySelector<HTMLButtonElement>('#btn-preview')!.click()
  await vi.waitFor(() => expect(step.style.pointerEvents).toBe('auto'))
  document.querySelector<HTMLButtonElement>('#btn-import')!.click()
  await vi.waitFor(() => expect(api.executeImport).toHaveBeenCalledWith(expect.objectContaining({
    url: 'http://spoolman', extra_field_mode: 'system', extra_field_fingerprint: 'reviewed-preview',
  }), expect.any(AbortSignal)))
  await vi.waitFor(() => expect(document.getElementById('import-result')?.style.display).toBe('block'))
  document.querySelector<HTMLButtonElement>('#btn-repair-preview')!.click()
  await vi.waitFor(() => expect(api.previewRepair).toHaveBeenCalledWith(expect.objectContaining({ mode: 'offline' }), expect.any(AbortSignal)))
})

it('keeps FilamentDB import unavailable after a failed preview and permits retry', async () => {
  const fetch = vi.fn(async () => Response.json({ detail: { message: 'Preview unavailable' } }, { status: 503 }))
  vi.stubGlobal('fetch', fetch)
  await bootAstroPage('admin/system/filamentdb-import', {
    ...dependencies, checkFilamentDbActive: async () => true,
    isAbortError: () => false, toColorSwatchBackground: () => '',
  })
  expect(document.getElementById('step-filaments')?.style.pointerEvents).toBe('none')
  expect(document.querySelector<HTMLInputElement>('input[name="spool-detail-target"]:checked')?.value).toBe('filament')
  document.querySelector<HTMLButtonElement>('#btn-preview')!.click()
  await vi.waitFor(() => expect(document.getElementById('preview-result')?.textContent).toContain('Preview unavailable'))
  expect(fetch).toHaveBeenCalledWith('/api/v1/admin/system/filamentdb-import/preview', expect.objectContaining({ method: 'POST', credentials: 'include' }))
  expect(document.getElementById('step-import')?.style.pointerEvents).toBe('none')
  expect(document.querySelector<HTMLButtonElement>('#btn-preview')?.disabled).toBe(false)
})

it('mounts Swagger on the page with the API schema and try-it-out disabled', async () => {
  const SwaggerUI = vi.fn()
  await bootAstroPage('admin/api-docs', { ...dependencies, SwaggerUI })
  expect(document.querySelector('h1')?.textContent).toBe('API Documentation')
  expect(document.getElementById('swagger-container')).not.toBeNull()
  expect(SwaggerUI).toHaveBeenCalledWith(expect.objectContaining({ dom_id: '#swagger-container', url: '/openapi.json', tryItOutEnabled: false }))
})

const linkIssue = (over: Record<string, unknown>) => ({
  entity: 'filament', local_id: 7, name: '<b>Gone PLA</b>', manufacturer_name: 'Acme', fdb_id: 99, reason: 'missing', ...over,
})

async function bootLinkCheck(issues: unknown[], extra: Record<string, unknown> = {}) {
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/diff-linked')) {
      return Response.json({
        snapshot_id: 'snap', linked_count: 1, unlinked_count: 0, identical_count: 1, missing_in_db: [],
        manufacturers: [], link_issues: issues, relinked: [], ...extra,
      })
    }
    return Response.json({ linked: 1, warnings: [] }, { status: init?.method === 'DELETE' ? 204 : 200 })
  })
  vi.stubGlobal('fetch', fetch)
  const lookup = vi.fn((opts: { onSelect: (item: Record<string, unknown>) => void }) => {
    ;(globalThis as { __pick?: unknown }).__pick = opts.onSelect
    return { destroy: vi.fn(), reset: vi.fn(), search: vi.fn() }
  })
  await bootAstroPage('admin/system/filamentdb-import', {
    ...dependencies, checkFilamentDbActive: async () => true, isAbortError: () => false,
    toColorSwatchBackground: () => '', createFilamentDbLookup: lookup, fuzzyTokenScore: () => 0,
    FILAMENTDB_SITE_URL: 'https://db.example',
  })
  document.querySelector<HTMLButtonElement>('#btn-sync-linked')!.click()
  await vi.waitFor(() => expect(document.getElementById('link-issues')).not.toBeNull())
  return { fetch, lookup }
}

it('lists link issues escaped, shows relinked info and the up-to-date state next to issues', async () => {
  await bootLinkCheck([linkIssue({}), linkIssue({ entity: 'manufacturer', local_id: 3, name: 'Acme', reason: 'merge_conflict', target_fdb_id: 9, target_name: 'Acme', conflict_local_id: 4, conflict_local_name: 'Acme 2' })], {
    relinked: [{ local_id: 5, name: 'Renamed', from_id: 1, to_id: 2 }],
  })
  const section = document.getElementById('link-issues')!
  expect(section.querySelectorAll('.link-issue-row')).toHaveLength(2)
  expect(section.querySelector('b')).toBeNull()
  expect(section.textContent).toContain('<b>Gone PLA</b>')
  expect(section.textContent).toContain('filamentdb.linkIssueMergeConflict')
  expect(section.querySelectorAll('button.fm-btn-fdb')).toHaveLength(4)
  expect(document.getElementById('sync-linked-result')?.textContent).toContain('filamentdb.linkCheckRelinked')
  expect(document.getElementById('sync-linked-result')?.textContent).toContain('filamentdb.syncLinkedNoDiffIssues')
})

it('unlinks a filament via contributions and a manufacturer via its link endpoint, rows disappear', async () => {
  const { fetch } = await bootLinkCheck([linkIssue({}), linkIssue({ entity: 'manufacturer', local_id: 3, name: 'Acme' })])
  const rows = () => [...document.querySelectorAll<HTMLElement>('.link-issue-row')]
  rows()[0].querySelector<HTMLButtonElement>('[data-link-action="unlink"]')!.click()
  await vi.waitFor(() => expect(rows()).toHaveLength(1))
  expect(fetch).toHaveBeenCalledWith('/api/v1/filamentdb/contributions/unlink', expect.objectContaining({
    method: 'POST', body: JSON.stringify({ type: 'filament', local_id: 7 }),
  }))
  rows()[0].querySelector<HTMLButtonElement>('[data-link-action="unlink"]')!.click()
  await vi.waitFor(() => expect(document.getElementById('link-issues')?.textContent).toContain('filamentdb.linkCheckAllResolved'))
  expect(fetch).toHaveBeenCalledWith('/api/v1/manufacturers/3/filamentdb-link', expect.objectContaining({ method: 'DELETE' }))
})

it('relinks a filament with replace=true and a manufacturer through the existing link endpoint', async () => {
  const { fetch, lookup } = await bootLinkCheck([linkIssue({}), linkIssue({ entity: 'manufacturer', local_id: 3, name: 'Acme' })])
  const rows = () => [...document.querySelectorAll<HTMLElement>('.link-issue-row')]
  rows()[0].querySelector<HTMLButtonElement>('[data-link-action="relink"]')!.click()
  expect(lookup).toHaveBeenCalledWith(expect.objectContaining({ endpoint: '/filamentdb/filaments' }))
  ;(globalThis as unknown as { __pick: (item: Record<string, unknown>) => void }).__pick({ id: 71 })
  await vi.waitFor(() => expect(rows()).toHaveLength(1))
  expect(fetch).toHaveBeenCalledWith('/api/v1/admin/system/filamentdb-import/link', expect.objectContaining({
    method: 'POST', body: JSON.stringify({ snapshot_id: 'snap', items: [{ local_id: 7, fdb_id: 71 }], replace: true }),
  }))
  rows()[0].querySelector<HTMLButtonElement>('[data-link-action="relink"]')!.click()
  expect(lookup).toHaveBeenLastCalledWith(expect.objectContaining({ endpoint: '/filamentdb/manufacturers' }))
  ;(globalThis as unknown as { __pick: (item: Record<string, unknown>) => void }).__pick({ id: 9 })
  await vi.waitFor(() => expect(document.getElementById('link-issues')?.textContent).toContain('filamentdb.linkCheckAllResolved'))
  expect(fetch).toHaveBeenCalledWith('/api/v1/manufacturers/3/filamentdb-link', expect.objectContaining({
    method: 'PUT', body: JSON.stringify({ fdb_manufacturer_id: 9 }),
  }))
})

it('keeps the row and shows the server message when a link action fails', async () => {
  const { fetch } = await bootLinkCheck([linkIssue({})])
  fetch.mockImplementationOnce(async () => Response.json({ detail: { message: 'Nope' } }, { status: 409 }))
  document.querySelector<HTMLButtonElement>('[data-link-action="unlink"]')!.click()
  await vi.waitFor(() => expect(document.querySelector('.link-issue-error')?.textContent).toBe('Nope'))
  expect(document.querySelectorAll('.link-issue-row')).toHaveLength(1)
  expect(document.querySelector<HTMLButtonElement>('[data-link-action="unlink"]')?.disabled).toBe(false)
})
