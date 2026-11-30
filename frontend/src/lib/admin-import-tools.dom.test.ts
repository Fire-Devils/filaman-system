// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from 'vitest'
import { bootAstroPage } from '../../tests/helpers/astro-page'
import { initSpoolmanImportController } from './spoolman-import-controller'
import { initSpoolmanRepairController } from './spoolman-repair-controller'
import { fakeSpoolmanApi } from './spoolman-controller-test-support'
import { progressBarHtml, updateProgressBar } from './progress-bar'
import * as filamentdbErrors from './filamentdb-errors'
import * as filamentdbSelection from './filamentdb-selection'

afterEach(() => { document.body.replaceChildren(); vi.unstubAllGlobals() })
const dependencies = { ...filamentdbErrors, ...filamentdbSelection,
  progressBarHtml,
  updateProgressBar,
  initI18n: async () => {},
  initFdbTabs: async () => {},
  t: (key: string) => key,
  getAbortSignal: () => new AbortController().signal,
  ensureFdbTooltip: () => {},
  loadContribContext: async () => ({ canContribute: true }),
  openContributeDialog: vi.fn(),
  statusBadge: (entry: { status: string }) => `<span class="fdb-status" data-fdb-status="${entry.status}">${entry.status}</span>`,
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

async function bootDiff(manufacturers: unknown[], extra: Record<string, unknown> = {}, deps: Record<string, unknown> = {}) {
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/diff-linked')) {
      return Response.json({
        snapshot_id: 'snap', linked_count: 2, unlinked_count: 0, identical_count: 0, linked_manufacturer_count: 2,
        manufacturers, link_issues: [], relinked: [], ...extra,
      })
    }
    if (url.endsWith('/update-linked')) return Response.json({ filaments_updated: 0, manufacturers_updated: 1, errors: [], warnings: [] })
    return Response.json({}, { status: init?.method === 'DELETE' ? 204 : 200 })
  })
  vi.stubGlobal('fetch', fetch)
  await bootAstroPage('admin/system/filamentdb-import', {
    ...dependencies, checkFilamentDbActive: async () => true, isAbortError: () => false,
    toColorSwatchBackground: () => '', createFilamentDbLookup: vi.fn(), fuzzyTokenScore: () => 0,
    FILAMENTDB_SITE_URL: 'https://db.example', ...deps,
  })
  document.querySelector<HTMLButtonElement>('#btn-sync-linked')!.click()
  await vi.waitFor(() => expect(document.getElementById('sync-linked-result')?.textContent).not.toContain('syncLinkedLoading'))
  return { fetch }
}

it('shows manufacturer groups without filaments, preselects all but the name and sends the chosen fields', async () => {
  const { fetch } = await bootDiff([{
    fdb_manufacturer_id: 5, local_id: 1, name: 'Acme', filaments: [],
    changes: [{ field: 'name', old: 'Acme', new: 'ACME Inc' }, { field: 'url', old: 'a.com', new: 'acme.com' }],
  }])
  const boxes = [...document.querySelectorAll<HTMLInputElement>('.chg-cb')]
  expect(boxes.find(b => b.dataset.field === 'name')!.checked).toBe(false)
  expect(boxes.find(b => b.dataset.field === 'url')!.checked).toBe(true)
  const group = document.querySelector<HTMLInputElement>('.mfr-cb')!
  expect(group.indeterminate).toBe(true)
  expect(document.getElementById('sync-linked-result')?.textContent).toContain('filamentdb.syncLinkedMfrSummary')
  document.getElementById('btn-sync-linked-apply')!.click()
  await vi.waitFor(() => expect(fetch).toHaveBeenCalledWith('/api/v1/admin/system/filamentdb-import/update-linked', expect.anything()))
  const body = JSON.parse(fetch.mock.calls.find(c => String(c[0]).endsWith('/update-linked'))![1]!.body as string)
  expect(body.manufacturers).toEqual([{ fdb_manufacturer_id: 5, fields: ['url'] }])
})

it('renders colors changes as swatch, hex and name for strings and objects, escaped', async () => {
  await bootDiff([{
    fdb_manufacturer_id: 5, local_id: 1, name: 'Acme', filaments: [],
    changes: [{ field: 'colors', old: ['#112233'], new: [{ hex_code: '#AABBCC', name: '<b>Sky</b>' }, '#445566'] }],
  }])
  const values = [...document.querySelectorAll('.fdb-color-value')]
  expect(values.map(v => v.textContent!.trim())).toEqual(['#112233', '#AABBCC <b>Sky</b>', '#445566'])
  expect(document.querySelectorAll('.fdb-color-swatch')).toHaveLength(3)
  expect(document.querySelector('#sync-linked-result b')).toBeNull()
})

it('renders sendable-only manufacturer groups without checkboxes and replaces the send button by a status pill', async () => {
  const openContributeDialog = vi.fn((o: { onDone: (e: { status: string }) => void }) => o.onDone({ status: 'pending' }))
  await bootDiff([{
    fdb_manufacturer_id: 5, local_id: 1, name: 'Acme', changes: [], filaments: [],
    sendable_fields: [{ field: 'name', local: 'Acme', remote: 'ACME' }],
  }, {
    fdb_manufacturer_id: 6, local_id: 2, name: 'Pending Co', changes: [], filaments: [], contribution_status: 'pending',
    sendable_fields: [{ field: 'url', local: 'x.com', remote: 'y.com' }],
  }], {}, { openContributeDialog })
  const text = document.getElementById('sync-linked-result')!.textContent!
  expect(document.querySelectorAll('.chg-cb, .mfr-cb')).toHaveLength(0)
  expect(document.getElementById('btn-sync-linked-apply')).toBeNull()
  expect(text).not.toContain('filamentdb.syncLinkedUpToDate')
  expect(document.querySelectorAll('.btn-mfr-send')).toHaveLength(1)
  expect(document.querySelector('.btn-mfr-send')!.getAttribute('data-tooltip')).toBe('filamentdb.sendableTooltip')
  expect(document.querySelectorAll('[data-fdb-status="pending"]')).toHaveLength(1)
  document.querySelector<HTMLButtonElement>('.btn-mfr-send')!.click()
  expect(openContributeDialog).toHaveBeenCalledWith(expect.objectContaining({ type: 'manufacturer', localId: 1 }))
  expect(document.querySelector('.btn-mfr-send')).toBeNull()
  expect(document.querySelectorAll('[data-fdb-status="pending"]')).toHaveLength(2)
})

const filGroup = (count: number, withMfr = true) => [{
  fdb_manufacturer_id: 5, local_id: 1, name: 'Acme',
  changes: withMfr ? [{ field: 'url', old: 'a.com', new: 'acme.com' }] : [],
  filaments: Array.from({ length: count }, (_, i) => ({
    fdb_id: 100 + i, local_id: 10 + i, designation: `PLA ${i}`, changes: [{ field: 'price', old: 1, new: 2 }, { field: 'name', old: 'a', new: 'b' }],
  })),
}]
const updateCalls = (fetch: { mock: { calls: unknown[][] } }) => fetch.mock.calls.filter(c => String(c[0]).endsWith('/update-linked'))
  .map(c => JSON.parse((c[1] as RequestInit).body as string))

it('shows an indeterminate progress bar while checking and sends the selection in packages, manufacturers first', async () => {
  let release: () => void = () => {}
  const gate = new Promise<void>(resolve => { release = resolve })
  const fetch = vi.fn(async (url: string) => {
    if (url.endsWith('/diff-linked')) {
      await gate
      return Response.json({ snapshot_id: 'snap', linked_count: 25, unlinked_count: 0, identical_count: 0, manufacturers: filGroup(25), link_issues: [], relinked: [] })
    }
    return Response.json({ filaments_updated: 10, manufacturers_updated: 1, logos_downloaded: 0, errors: [], warnings: [] })
  })
  vi.stubGlobal('fetch', fetch)
  await bootAstroPage('admin/system/filamentdb-import', {
    ...dependencies, checkFilamentDbActive: async () => true, isAbortError: () => false,
    toColorSwatchBackground: () => '', createFilamentDbLookup: vi.fn(), fuzzyTokenScore: () => 0, FILAMENTDB_SITE_URL: 'https://db.example',
  })
  document.querySelector<HTMLButtonElement>('#btn-sync-linked')!.click()
  await vi.waitFor(() => expect(document.querySelector('#sync-linked-result .fm-progress-indeterminate')).not.toBeNull())
  expect(document.querySelector('#sync-linked-result [role="progressbar"]')!.hasAttribute('aria-valuenow')).toBe(false)
  release()
  await vi.waitFor(() => expect(document.getElementById('btn-sync-linked-apply')).not.toBeNull())
  document.getElementById('btn-sync-linked-apply')!.click()
  await vi.waitFor(() => expect(document.querySelector('[data-sync-done]')).not.toBeNull())
  const calls = updateCalls(fetch)
  expect(calls).toHaveLength(4)
  expect(calls.every(c => c.snapshot_id === 'snap')).toBe(true)
  expect(calls[0].manufacturers).toHaveLength(1)
  expect(calls[0].filaments).toEqual([])
  expect(calls.slice(1).map(c => c.filaments.length)).toEqual([10, 10, 5])
  expect(calls.slice(1).every(c => c.manufacturers.length === 0)).toBe(true)
  expect(calls[1].filaments[0].fields).toHaveLength(2)
})

it('replaces the proposals by a success box after applying and keeps the link check section', async () => {
  const fetch = vi.fn(async (url: string) => {
    if (url.endsWith('/diff-linked')) {
      return Response.json({
        snapshot_id: 'snap', linked_count: 2, unlinked_count: 0, identical_count: 0, manufacturers: filGroup(2),
        link_issues: [linkIssue({})], relinked: [],
      })
    }
    return Response.json({ filaments_updated: 2, manufacturers_updated: 1, logos_downloaded: 1, errors: [], warnings: ['careful <b>'] })
  })
  vi.stubGlobal('fetch', fetch)
  await bootAstroPage('admin/system/filamentdb-import', {
    ...dependencies, checkFilamentDbActive: async () => true, isAbortError: () => false,
    toColorSwatchBackground: () => '', createFilamentDbLookup: vi.fn(), fuzzyTokenScore: () => 0, FILAMENTDB_SITE_URL: 'https://db.example',
  })
  document.querySelector<HTMLButtonElement>('#btn-sync-linked')!.click()
  await vi.waitFor(() => expect(document.getElementById('btn-sync-linked-apply')).not.toBeNull())
  const unchecked = document.querySelector<HTMLInputElement>('.chg-cb[data-field="name"]')!
  unchecked.checked = false; unchecked.dispatchEvent(new Event('change', { bubbles: true }))
  document.getElementById('btn-sync-linked-apply')!.click()
  await vi.waitFor(() => expect(document.querySelector('[data-sync-done]')).not.toBeNull())
  for (const id of ['sync-linked-tree', 'linked-sel-all', 'linked-sel-none', 'btn-sync-linked-apply']) expect(document.getElementById(id)).toBeNull()
  const box = document.querySelector<HTMLElement>('[data-sync-done]')!
  expect(box.getAttribute('role')).toBe('status')
  expect(box.classList.contains('fm-alert-success')).toBe(true)
  expect(box.textContent).toContain('filamentdb.syncDoneTitle')
  expect(box.textContent).toContain('filamentdb.syncDoneCounts')
  expect(box.textContent).toContain('filamentdb.syncDoneUnselected')
  expect(box.textContent).toContain('careful <b>')
  expect(box.querySelector('b')).toBeNull()
  expect(document.activeElement).toBe(box)
  expect(document.getElementById('sync-linked-result')!.firstElementChild).toBe(box)
  expect(document.getElementById('link-issues')).not.toBeNull()
  expect(document.querySelector<HTMLButtonElement>('#btn-sync-linked')!.disabled).toBe(false)
  box.querySelector<HTMLButtonElement>('[data-sync-recheck]')!.click()
  await vi.waitFor(() => expect(fetch.mock.calls.filter(c => String(c[0]).endsWith('/diff-linked'))).toHaveLength(2))
})

it('stops at the first failing package, reports the partial result and sends nothing twice', async () => {
  let n = 0
  const fetch = vi.fn(async (url: string) => {
    if (url.endsWith('/diff-linked')) {
      return Response.json({ snapshot_id: 'snap', linked_count: 25, unlinked_count: 0, identical_count: 0, manufacturers: filGroup(25, false), link_issues: [], relinked: [] })
    }
    n += 1
    if (n === 2) return Response.json({ detail: { message: 'Boom <i>x</i>' } }, { status: 500 })
    return Response.json({ filaments_updated: 10, manufacturers_updated: 0, logos_downloaded: 0, errors: [], warnings: [] })
  })
  vi.stubGlobal('fetch', fetch)
  await bootAstroPage('admin/system/filamentdb-import', {
    ...dependencies, checkFilamentDbActive: async () => true, isAbortError: () => false,
    toColorSwatchBackground: () => '', createFilamentDbLookup: vi.fn(), fuzzyTokenScore: () => 0, FILAMENTDB_SITE_URL: 'https://db.example',
  })
  document.querySelector<HTMLButtonElement>('#btn-sync-linked')!.click()
  await vi.waitFor(() => expect(document.getElementById('btn-sync-linked-apply')).not.toBeNull())
  document.getElementById('btn-sync-linked-apply')!.click()
  await vi.waitFor(() => expect(document.querySelector('[data-sync-done]')).not.toBeNull())
  const calls = updateCalls(fetch)
  expect(calls).toHaveLength(2)
  expect(calls[0].filaments.map((f: { fdb_id: number }) => f.fdb_id)).not.toEqual(calls[1].filaments.map((f: { fdb_id: number }) => f.fdb_id))
  const box = document.querySelector<HTMLElement>('[data-sync-done]')!
  expect(box.getAttribute('role')).toBe('alert')
  expect(box.classList.contains('fm-alert-error')).toBe(true)
  expect(box.textContent).toContain('filamentdb.syncPartialTitle')
  expect(box.textContent).toContain('filamentdb.syncPartialText')
  expect(document.getElementById('sync-linked-tree')).toBeNull()
  expect(box.querySelector('[data-sync-recheck]')).not.toBeNull()
})
