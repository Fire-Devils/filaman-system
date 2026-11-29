// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from 'vitest'
import { colorCleanupFixture } from '../../tests/helpers/color-cleanup'
import { bindColorCleanup, type CleanupColor } from './color-library-cleanup'

const item = (id: number, fields: Record<string, unknown> = {}): CleanupColor => ({ id, name: `Color ${id}`, hex_code: '#AABBCC', usage_count: 0, custom_fields: fields, token: String(id).padStart(64, '0') })
vi.mock('./color-wheel', async importOriginal => ({
  ...await importOriginal<typeof import('./color-wheel')>(), neutralWheelPalette: vi.fn(() => ({ background: 'none' })),
}))
const controllers: AbortController[] = []
afterEach(() => { colorNamesReply = undefined; controllers.splice(0).forEach(controller => controller.abort()); vi.unstubAllGlobals(); document.body.innerHTML = '' })
async function setup(items: CleanupColor[], groups: number[][]) {
  document.body.innerHTML = await colorCleanupFixture()
  const dialog = document.querySelector('dialog')!
  dialog.showModal = () => { dialog.open = true }
  dialog.close = () => { dialog.open = false; dialog.dispatchEvent(new Event('close')) }
  const commands: { url: string; body: { records: { id: number }[]; fields?: Record<string, unknown> } }[] = []
  let rejected = false
  let refreshOffline = false
  vi.stubGlobal('fetch', vi.fn(async (url: string, options?: RequestInit) => {
    if (options?.method === 'POST') {
      commands.push({ url, body: JSON.parse(String(options.body)) })
      return { ok: !rejected, json: async () => rejected ? { detail: { message: 'Review changed' } } : { changed: 1 } }
    }
    if (refreshOffline) return { ok: false }
    return { ok: true, json: async () => ({ items: structuredClone(items), groups: structuredClone(groups) }) }
  }))
  const reload = vi.fn(async () => {})
  const controller = new AbortController(); controllers.push(controller)
  const control = bindColorCleanup({ scope: document.body, getColors: () => items, getVisible: () => items, reload, signal: controller.signal, canMerge: true, canDelete: true })
  return { ...control, dialog, reload, commands, reject: () => { rejected = true }, setRefreshOffline: (value: boolean) => { refreshOffline = value } }
}
async function click(selector: string) {
  document.querySelector<HTMLButtonElement>(selector)!.click()
  await vi.waitFor(() => expect(document.querySelector('#color-cleanup-content')!.textContent).not.toContain('Loading...'))
  await Promise.resolve()
}
it('selects all matching colors including unloaded rows and confirms the exact count', async () => {
  const control = await setup(Array.from({ length: 75 }, (_, i) => item(i + 1)), [])
  const clear = document.querySelector<HTMLButtonElement>('#color-clear-selection')!
  const remove = document.querySelector<HTMLButtonElement>('#color-delete-selected')!
  expect(clear.hidden).toBe(true)
  expect(remove.hidden).toBe(true)
  await click('#color-select-matching')
  expect(clear.hidden).toBe(false)
  expect(remove.hidden).toBe(false)
  await click('#color-clear-selection')
  expect(clear.hidden).toBe(true)
  expect(remove.hidden).toBe(true)
  await click('#color-select-matching')
  expect(document.querySelector('#color-selection-count')!.textContent).toContain('75')
  await click('#color-delete-selected')
  expect(control.dialog.textContent).toContain('75')
  expect(control.dialog.querySelector('[role="note"]')!.textContent).toBe('Delete these 75 colors? Only unused colors can be deleted. This cannot be undone.')
  expect(control.commands).toHaveLength(0)
  await click('[data-dialog-close]')
  expect(control.commands).toHaveLength(0)
  await click('#color-delete-selected')
  expect(control.dialog.querySelector('[data-cleanup-confirm-delete]')!.classList.contains('fm-btn-danger')).toBe(true)
  await click('[data-cleanup-confirm-delete]')
  await vi.waitFor(() => expect(control.reload).toHaveBeenCalledOnce())
  expect(control.commands[0].body.records).toHaveLength(75)
  expect(control.dialog.open).toBe(false)
})
it('merges three duplicates using only the chosen color and name', async () => {
  const control = await setup([item(1, { note: 'legacy data' }), item(2), item(3)], [[1, 2, 3]])
  await click('#btn-review-colors')
  expect(document.querySelectorAll('[data-merge-entry]')).toHaveLength(3)
  expect([...document.querySelectorAll('.fm-cleanup-entry-letter')].map(element => element.textContent)).toEqual(['A', 'B', 'C'])
  expect(control.dialog.textContent).not.toContain('legacy data')
  expect(control.dialog.querySelector('[data-field-choice], textarea, dl')).toBeNull()
  const survivor = document.querySelector<HTMLSelectElement>('#cleanup-survivor')!
  survivor.value = '2'; survivor.dispatchEvent(new Event('change', { bubbles: true }))
  document.querySelector<HTMLInputElement>('#cleanup-name')!.value = 'Combined blue'
  const other = document.querySelector<HTMLInputElement>('[data-merge-entry="1"]')!
  other.checked = false; other.dispatchEvent(new Event('change', { bubbles: true }))
  other.checked = true; other.dispatchEvent(new Event('change', { bubbles: true }))
  await click('[data-cleanup-merge]')
  await vi.waitFor(() => expect(control.commands).toHaveLength(1))
  expect(control.commands[0].body).toEqual({ records: [1, 2, 3].map(id => ({ id, token: String(id).padStart(64, '0') })), survivor_id: 2, name: 'Combined blue', hex_code: '#AABBCC' })
})
it('keeps rejected operations reviewable and never retries without another confirmation', async () => {
  const control = await setup([item(1)], [])
  await click('#color-select-matching'); await click('#color-delete-selected')
  control.reject()
  await click('[data-cleanup-confirm-delete]')
  await vi.waitFor(() => expect(control.dialog.textContent).toContain('Review changed'))
  expect(control.dialog.open).toBe(true)
  expect(control.reload).not.toHaveBeenCalled()
  await click('[data-cleanup-refresh]')
  expect(control.commands).toHaveLength(1)
})
it('skips a group without changing it and reviews the next group', async () => {
  const control = await setup([item(1), item(2), item(3), item(4)], [[1, 2], [3, 4]])
  await click('#btn-review-colors'); await click('[data-cleanup-skip]')
  expect(document.querySelector('[data-merge-entry]')!.getAttribute('data-merge-entry')).toBe('3')
  expect(control.commands).toHaveLength(0)
})

it('keeps skipped duplicate groups skipped when the review refreshes', async () => {
  const control = await setup([item(1), item(2), item(3), item(4)], [[1, 2], [3, 4]])
  await click('#btn-review-colors'); await click('[data-cleanup-skip]')
  // A rejected merge offers refresh without silently retrying it.
  control.reject()
  await click('[data-cleanup-merge]')
  await vi.waitFor(() => expect(control.dialog.textContent).toContain('Review changed'))
  await click('[data-cleanup-refresh]')
  expect(document.querySelector('[data-merge-entry]')!.getAttribute('data-merge-entry')).toBe('3')
})

it('keeps a single duplicate deletion targeted after refresh even with a bulk table selection', async () => {
  const control = await setup([item(1), item(2), item(3), item(4), item(5)], [[1, 2]])
  await click('#color-select-matching'); await click('#btn-review-colors')
  await click('[data-cleanup-delete-one="1"]')
  expect(control.dialog.querySelector('[role="note"]')!.textContent).toBe('Delete this color? Only unused colors can be deleted. This cannot be undone.')
  control.reject()
  await click('[data-cleanup-confirm-delete]')
  await vi.waitFor(() => expect(control.dialog.textContent).toContain('Review changed'))
  await click('[data-cleanup-refresh]')
  await click('[data-cleanup-confirm-delete]')
  await vi.waitFor(() => expect(control.commands).toHaveLength(2))
  expect(control.commands.map(command => command.body.records.map(record => record.id))).toEqual([[1], [1]])
})

it('offers Next only with another group and always lets Close leave the group unchanged', async () => {
  const control = await setup([item(1), item(2), item(3), item(4)], [[1, 2], [3, 4]])
  await click('#btn-review-colors')
  expect(document.querySelector('[data-cleanup-skip]')!.textContent).toBe('Next')
  await click('[data-cleanup-skip]')
  expect(document.querySelector('[data-cleanup-skip]')).toBeNull()
  await click('[data-dialog-close]')
  expect(control.dialog.open).toBe(false)
  expect(control.commands).toHaveLength(0)
})


it('keeps a non-JSON server failure reviewable without exposing a parser error', async () => {
  const control = await setup([item(1)], [])
  await click('#color-select-matching'); await click('#color-delete-selected')
  vi.stubGlobal('fetch', vi.fn(async () => new Response('<html>Bad gateway</html>', { status: 502 })))
  await click('[data-cleanup-confirm-delete]')
  await vi.waitFor(() => expect(control.dialog.querySelector('[role="alert"]')!.textContent).toBe('Color cleanup failed (502)'))
  expect(control.dialog.open).toBe(true)
  expect(control.reload).not.toHaveBeenCalled()
  expect(control.dialog.querySelector<HTMLButtonElement>('[data-cleanup-confirm-delete]')!.disabled).toBe(false)
})

it('combines the captured matching selection with a custom alpha HEX and preserves its draft after refresh', async () => {
  const items = Array.from({ length: 75 }, (_, i) => ({ ...item(i + 1), hex_code: i % 2 ? '#FF0000' : '#0000FF80' }))
  const control = await setup(items, [])
  const merge = document.querySelector<HTMLButtonElement>('#color-merge-selected')!
  expect(merge.hidden).toBe(true)
  const checkbox = document.querySelector<HTMLInputElement>('[data-color-select="1"]')!
  checkbox.checked = true; checkbox.dispatchEvent(new Event('change', { bubbles: true }))
  expect(merge.hidden).toBe(true)
  await click('#color-select-matching')
  expect(merge.hidden).toBe(false)
  await click('#color-merge-selected')
  expect(document.querySelectorAll('[data-merge-entry]')).toHaveLength(75)
  const name = document.querySelector<HTMLInputElement>('#cleanup-name')!
  const hex = document.querySelector<HTMLInputElement>('#cleanup-hex')!
  name.value = 'Chosen'; name.dispatchEvent(new Event('input', { bubbles: true }))
  hex.value = '#ABCDEF80'; hex.dispatchEvent(new Event('input', { bubbles: true }))
  const excluded = document.querySelector<HTMLInputElement>('[data-merge-entry="1"]')!
  excluded.checked = false; excluded.dispatchEvent(new Event('change', { bubbles: true }))
  expect(name.value).toBe('Chosen'); expect(hex.value).toBe('#ABCDEF80')
  expect(document.querySelector<HTMLSelectElement>('#cleanup-survivor')!.value).toBe('2')
  expect(control.dialog.querySelector('[data-cleanup-warning]')!.textContent).toContain('cannot be undone')
  control.reject()
  await click('[data-cleanup-merge]')
  await vi.waitFor(() => expect(control.dialog.textContent).toContain('Review changed'))
  await click('[data-cleanup-refresh]')
  expect(name.value).toBe('Chosen'); expect(hex.value).toBe('#ABCDEF80')
  expect(control.commands[0].url).toBe('/api/v1/colors/combine')
  expect(control.commands[0].body.records.map(x => x.id)).toEqual(items.slice(1).map(x => x.id))
  await click('[data-dialog-close]')
  expect(control.commands).toHaveLength(1)
})

it('closes a successful selected merge and blocks missing sources or invalid result HEX', async () => {
  const items = [{ ...item(1), hex_code: 'legacy invalid' }, { ...item(2), hex_code: '#FF0000' }]
  const control = await setup(items, [])
  await click('#color-select-matching'); await click('#color-merge-selected')
  const submit = document.querySelector<HTMLButtonElement>('[data-cleanup-merge]')!
  expect(submit.disabled).toBe(true)
  const hex = document.querySelector<HTMLInputElement>('#cleanup-hex')!
  hex.value = '#abc8'; hex.dispatchEvent(new Event('input', { bubbles: true }))
  expect(submit.disabled).toBe(false)
  await click('[data-cleanup-merge]')
  await vi.waitFor(() => expect(control.reload).toHaveBeenCalledOnce())
  expect(control.dialog.open).toBe(false)
  expect(control.getSelectedIds()).toEqual([])
  await click('#color-select-matching')
  items.pop()
  await click('#color-merge-selected')
  expect(control.dialog.querySelector('[role="alert"]')!.textContent).toContain('removed')
  expect(document.querySelector<HTMLFormElement>('[data-cleanup-merge-form]')!.hidden).toBe(true)
})

it('gates fewer than two included colors and cancels/reopens without duplicate wheel controls', async () => {
  const control = await setup([item(1), { ...item(2), hex_code: '#FF000080' }], [])
  await click('#color-select-matching'); await click('#color-merge-selected')
  const count = control.dialog.querySelectorAll('[data-wheel-color]').length
  const first = document.querySelector<HTMLInputElement>('[data-merge-entry="1"]')!
  first.checked = false; first.dispatchEvent(new Event('change', { bubbles: true }))
  expect(document.querySelector<HTMLButtonElement>('[data-cleanup-merge]')!.disabled).toBe(true)
  await click('[data-cleanup-merge]')
  expect(control.commands).toHaveLength(0)
  await click('[data-dialog-close]')
  await click('#color-merge-selected')
  expect(control.dialog.querySelectorAll('[data-wheel-color]')).toHaveLength(count)
  expect(document.querySelector<HTMLButtonElement>('[data-cleanup-merge]')!.disabled).toBe(false)
  await click('[data-dialog-close]')
  expect(control.commands).toHaveLength(0)
})

it('requires a valid result or explicit RGB choice before opacity can replace a legacy HEX', async () => {
  const control = await setup([{ ...item(1), hex_code: 'legacy invalid' }, item(2)], [])
  await click('#color-select-matching'); await click('#color-merge-selected')
  const opacity = document.querySelector<HTMLInputElement>('#cleanup-alpha-enabled')!
  opacity.click()
  expect(document.querySelector<HTMLInputElement>('#cleanup-hex')!.value).toBe('legacy invalid')
  expect(opacity.disabled).toBe(true)
  expect(document.querySelector<HTMLButtonElement>('[data-cleanup-merge]')!.disabled).toBe(true)
  const rgb = document.querySelector<HTMLInputElement>('#cleanup-picker')!
  rgb.value = '#123456'; rgb.dispatchEvent(new Event('input', { bubbles: true }))
  expect(opacity.disabled).toBe(false)
  expect(document.querySelector<HTMLInputElement>('#cleanup-hex')!.value).toBe('#123456')
  expect(control.commands).toHaveLength(0)
})

it('keeps a draft accessible after a source is deleted and tells the user to reselect', async () => {
  const items = [item(1), item(2), item(3)]
  const control = await setup(items, [])
  await click('#color-select-matching'); await click('#color-merge-selected')
  const name = document.querySelector<HTMLInputElement>('#cleanup-name')!
  const hex = document.querySelector<HTMLInputElement>('#cleanup-hex')!
  name.value = 'Keep my result'; name.dispatchEvent(new Event('input', { bubbles: true }))
  hex.value = '#12345680'; hex.dispatchEvent(new Event('input', { bubbles: true }))
  items.pop(); control.reject()
  await click('[data-cleanup-merge]')
  await vi.waitFor(() => expect(control.dialog.textContent).toContain('Review changed'))
  await click('[data-cleanup-refresh]')
  expect(document.querySelector<HTMLFormElement>('[data-cleanup-merge-form]')!.hidden).toBe(false)
  expect(name.value).toBe('Keep my result'); expect(hex.value).toBe('#12345680')
  expect(document.querySelector<HTMLButtonElement>('[data-cleanup-merge]')!.disabled).toBe(true)
  expect(control.dialog.querySelector('[role="alert"]')!.textContent).toContain('select colors again')
  await click('[data-cleanup-merge]')
  expect(control.commands).toHaveLength(1)
  expect(control.commands[0].body.records.map(x => x.id)).toEqual([1, 2, 3])
})


it('keeps the draft available and blocks merge through repeated failed review refreshes', async () => {
  const control = await setup([item(1), item(2)], [])
  await click('#color-select-matching'); await click('#color-merge-selected')
  const form = control.dialog.querySelector<HTMLFormElement>('[data-cleanup-merge-form]')!
  const name = form.querySelector<HTMLInputElement>('#cleanup-name')!
  const hex = form.querySelector<HTMLInputElement>('#cleanup-hex')!
  const merge = form.querySelector<HTMLButtonElement>('[data-cleanup-merge]')!
  name.value = 'My result'; name.dispatchEvent(new Event('input', { bubbles: true }))
  hex.value = '#12345680'; hex.dispatchEvent(new Event('input', { bubbles: true }))
  control.reject()
  await click('[data-cleanup-merge]')
  await vi.waitFor(() => expect(control.dialog.textContent).toContain('Review changed'))
  control.setRefreshOffline(true)
  for (let attempt = 0; attempt < 2; attempt++) {
    await click('[data-cleanup-refresh]')
    expect(control.dialog.querySelector('[role="alert"]')!.textContent).toBe('Failed to load colors')
    expect(form.hidden).toBe(false)
    expect(name.value).toBe('My result')
    expect(hex.value).toBe('#12345680')
    expect(merge.disabled).toBe(true)
  }
  control.setRefreshOffline(false)
  await click('[data-cleanup-refresh]')
  expect(name.value).toBe('My result')
  expect(hex.value).toBe('#12345680')
  expect(merge.disabled).toBe(false)
  expect(control.commands).toHaveLength(1)
})

let colorNamesReply: (() => Promise<unknown>) | undefined
const colorNameCalls: string[] = []
async function setupTabs(extra: Record<string, unknown>, flags: { canMerge?: boolean; canDelete?: boolean; canRename?: boolean; canAdopt?: boolean } = {}, status = 200) {
  colorNameCalls.length = 0
  document.body.innerHTML = await colorCleanupFixture()
  const dialog = document.querySelector('dialog')!
  dialog.showModal = () => { dialog.open = true }
  dialog.close = () => { dialog.open = false; dialog.dispatchEvent(new Event('close')) }
  const items = [{ ...item(1), name: '<i>Used</i>', usage_count: 3 }, item(2), item(3), { ...item(4), name: '', hex_code: '#112233' }, { ...item(5), name: '', hex_code: '#445566' }]
  const commands: { url: string; body: any }[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, options?: RequestInit) => {
    if (options?.method === 'POST') {
      commands.push({ url, body: JSON.parse(String(options.body)) })
      return { ok: status === 200, status, json: async () => status === 200 ? {} : { detail: { message: 'Reload and check again' } } }
    }
    if (url.includes('/filamentdb/color-names')) {
      colorNameCalls.push(url)
      if (!colorNamesReply) return { ok: false, status: 404, json: async () => ({}) }
      return { ok: true, json: colorNamesReply }
    }
    return { ok: true, json: async () => ({ items: structuredClone(items), groups: [], ...extra }) }
  }))
  const reload = vi.fn(async () => {})
  const controller = new AbortController(); controllers.push(controller)
  bindColorCleanup({ scope: document.body, getColors: () => items, getVisible: () => items, reload, signal: controller.signal,
    canMerge: true, canDelete: true, canRename: true, canAdopt: true, ...flags })
  return { dialog, commands, reload }
}
const tabs = () => [...document.querySelectorAll('[data-cleanup-tab]')].map(el => el.textContent)
const change = (selector: string, checked: boolean) => { const el = document.querySelector<HTMLInputElement>(selector)!; el.checked = checked; el.dispatchEvent(new Event('change', { bubbles: true })) }
const tab = (name: string) => click(`[data-cleanup-tab="${name}"]`)
const fixtureExtra = {
  unnamed: [{ id: 4, suggestion: 'Navy <b>', filament_count: 2 }, { id: 5, suggestion: null, filament_count: 1 }],
  hidden_names: [{ color_id: 1, name: 'Shown <b>name</b>', filament_count: 4 }, { color_id: 2, name: 'Other', filament_count: 1 }],
}

it('shows four tabs with counts and keeps duplicates as default', async () => {
  await setupTabs(fixtureExtra)
  await click('#btn-review-colors')
  expect(tabs()).toEqual(['Duplicates (0)', 'Unused (4)', 'Unnamed (2)', 'Hidden names (2)'])
  expect(document.querySelector('[data-cleanup-tab="duplicates"]')!.getAttribute('aria-selected')).toBe('true')
})
it('hides tabs without the needed permissions', async () => {
  await setupTabs(fixtureExtra, { canDelete: false, canRename: false, canAdopt: true })
  await click('#btn-review-colors')
  expect(tabs()).toEqual(['Duplicates (0)', 'Hidden names (2)'])
})
it('unused tab: checks all by default, deletes only checked ones after confirmation, stays on the tab', async () => {
  const control = await setupTabs(fixtureExtra)
  await click('#btn-review-colors'); await tab('unused')
  const act = document.querySelector<HTMLButtonElement>('[data-cleanup-act]')!
  expect(act.textContent).toContain('Delete 4')
  change('[data-unused-entry="2"]', false)
  expect(act.textContent).toContain('Delete 3')
  await click('[data-cleanup-none]'); expect(act.disabled).toBe(true)
  await click('[data-cleanup-all]'); expect(act.textContent).toContain('Delete 4')
  change('[data-unused-entry="2"]', false)
  await click('[data-cleanup-act]')
  expect(control.commands).toHaveLength(0)
  await click('[data-cleanup-confirm-delete]')
  await vi.waitFor(() => expect(control.commands).toHaveLength(1))
  expect(control.commands[0].url).toBe('/api/v1/colors/bulk-delete')
  expect(control.commands[0].body.records.map((r: { id: number }) => r.id)).toEqual([3, 4, 5])
  await vi.waitFor(() => expect(document.querySelector('[data-cleanup-tab="unused"]')!.getAttribute('aria-selected')).toBe('true'))
  expect(control.dialog.open).toBe(true)
})
it('unnamed tab: prefilled suggestions, only checked and filled rows are renamed, output escaped', async () => {
  const control = await setupTabs(fixtureExtra)
  await click('#btn-review-colors'); await tab('unnamed')
  expect(document.querySelector<HTMLInputElement>('[data-unnamed-name="4"]')!.value).toBe('Navy <b>')
  expect(document.querySelector<HTMLInputElement>('[data-unnamed-check="5"]')!.checked).toBe(false)
  expect(control.dialog.querySelector('#color-cleanup-content b')).toBeNull()
  const input = document.querySelector<HTMLInputElement>('[data-unnamed-name="5"]')!
  input.value = '  Rose  '; input.dispatchEvent(new Event('input', { bubbles: true }))
  expect(document.querySelector<HTMLButtonElement>('[data-cleanup-act]')!.textContent).toContain('Rename 1')
  change('[data-unnamed-check="5"]', true)
  expect(document.querySelector<HTMLButtonElement>('[data-cleanup-act]')!.textContent).toContain('Rename 2')
  change('[data-unnamed-check="4"]', false)
  await click('[data-cleanup-act]')
  await vi.waitFor(() => expect(control.commands).toHaveLength(1))
  expect(control.commands[0]).toEqual({ url: '/api/v1/colors/rename-unnamed', body: { items: [{ id: 5, token: String(5).padStart(64, '0'), name: 'Rose' }] } })
  await vi.waitFor(() => expect(control.reload).toHaveBeenCalled())
  expect(document.querySelector('[data-cleanup-tab="unnamed"]')!.getAttribute('aria-selected')).toBe('true')
})
it('hidden names tab: explains, adopts only checked entries with their tokens', async () => {
  const control = await setupTabs(fixtureExtra)
  await click('#btn-review-colors'); await tab('hidden')
  expect(control.dialog.textContent).toContain('These names exist only on the filament and are missing from the library.')
  expect(control.dialog.querySelector('#color-cleanup-content b')).toBeNull()
  change('[data-hidden-check="1"]', false)
  expect(document.querySelector<HTMLButtonElement>('[data-cleanup-act]')!.textContent).toContain('Adopt 1')
  await click('[data-cleanup-act]')
  await vi.waitFor(() => expect(control.commands).toHaveLength(1))
  expect(control.commands[0]).toEqual({ url: '/api/v1/colors/adopt-names', body: { items: [{ color_id: 1, token: String(1).padStart(64, '0'), name: 'Shown <b>name</b>' }] } })
})
it('shows the server message on 409 and offers refresh while staying on the tab', async () => {
  const control = await setupTabs(fixtureExtra, {}, 409)
  await click('#btn-review-colors'); await tab('hidden'); await click('[data-cleanup-act]')
  await vi.waitFor(() => expect(control.dialog.textContent).toContain('Reload and check again'))
  expect(control.reload).not.toHaveBeenCalled()
  await click('[data-cleanup-refresh]')
  expect(document.querySelector('[data-cleanup-tab="hidden"]')!.getAttribute('aria-selected')).toBe('true')
})
it('treats missing unnamed and hidden_names fields as empty lists', async () => {
  const control = await setupTabs({})
  await click('#btn-review-colors')
  expect(tabs()).toEqual(['Duplicates (0)', 'Unused (4)', 'Unnamed (0)', 'Hidden names (0)'])
  await tab('unnamed'); expect(control.dialog.textContent).toContain('No unnamed colors.')
  await tab('hidden'); expect(control.dialog.textContent).toContain('No hidden names.')
})

const dbReply = (items: unknown[]) => { colorNamesReply = async () => ({ available: true, items }) }
const nameOf = (id: number) => document.querySelector<HTMLInputElement>(`[data-unnamed-name="${id}"]`)!
const checkOf = (id: number) => document.querySelector<HTMLInputElement>(`[data-unnamed-check="${id}"]`)!
const chips = (id: number) => [...document.querySelectorAll<HTMLButtonElement>(`[data-unnamed-chip="${id}"]`)]
it('unnamed tab: a single FilaMan-DB name is filled in and checked', async () => {
  dbReply([{ color_id: 5, names: [{ name: 'Rose', count: 3 }] }])
  const control = await setupTabs(fixtureExtra)
  await click('#btn-review-colors'); await tab('unnamed')
  await vi.waitFor(() => expect(nameOf(5).value).toBe('Rose'))
  expect(checkOf(5).checked).toBe(true)
  expect(chips(5)).toHaveLength(1)
  expect(chips(5)[0].type).toBe('button')
  expect(chips(5)[0].textContent).toContain('FilaMan-DB')
  expect(chips(5)[0].textContent).toContain('3')
  expect(colorNameCalls).toEqual(['/api/v1/filamentdb/color-names'])
  await click('[data-cleanup-act]')
  await vi.waitFor(() => expect(control.commands).toHaveLength(1))
  expect(control.commands[0].body.items.map((i: { id: number; name: string }) => [i.id, i.name])).toEqual([[4, 'Navy <b>'], [5, 'Rose']])
})
it('unnamed tab: several FilaMan-DB names fill the most common one unchecked; chip click fills and checks', async () => {
  dbReply([{ color_id: 5, names: [{ name: 'Rose', count: 3 }, { name: 'Pink', count: 1 }] }, { color_id: 4, names: [{ name: 'Other', count: 9 }] }])
  await setupTabs(fixtureExtra)
  await click('#btn-review-colors'); await tab('unnamed')
  await vi.waitFor(() => expect(nameOf(5).value).toBe('Rose'))
  expect(checkOf(5).checked).toBe(false)
  expect(chips(5)).toHaveLength(2)
  // local suggestion keeps priority, chips still offered
  expect(nameOf(4).value).toBe('Navy <b>')
  expect(chips(4)).toHaveLength(1)
  chips(5)[1].click()
  expect(nameOf(5).value).toBe('Pink')
  expect(checkOf(5).checked).toBe(true)
  await click('[data-cleanup-none]')
  expect(checkOf(5).checked).toBe(false)
  await click('[data-cleanup-all]')
  expect(checkOf(5).checked).toBe(true)
})
it('unnamed tab: Select all only checks rows that have a name', async () => {
  await setupTabs(fixtureExtra)
  await click('#btn-review-colors'); await tab('unnamed')
  await click('[data-cleanup-all]')
  expect(checkOf(4).checked).toBe(true)
  expect(checkOf(5).checked).toBe(false)
})
it('unnamed tab: user input and checkmarks are not overwritten by late DB names', async () => {
  let release: (value: unknown) => void = () => {}
  colorNamesReply = () => new Promise(resolve => { release = resolve })
  await setupTabs(fixtureExtra)
  await click('#btn-review-colors'); await tab('unnamed')
  const input = nameOf(5)
  input.value = 'Mine'; input.dispatchEvent(new Event('input', { bubbles: true }))
  release({ available: true, items: [{ color_id: 5, names: [{ name: 'Rose', count: 1 }] }] })
  await vi.waitFor(() => expect(chips(5)).toHaveLength(1))
  expect(nameOf(5).value).toBe('Mine')
  expect(checkOf(5).checked).toBe(false)
})
it('unnamed tab: DB errors and unavailable DB stay silent', async () => {
  for (const reply of [async () => { throw new Error('boom') }, async () => ({ available: false, items: [] })]) {
    colorNamesReply = reply
    await setupTabs(fixtureExtra)
    await click('#btn-review-colors'); await tab('unnamed')
    await vi.waitFor(() => expect(colorNameCalls).toHaveLength(1))
    await Promise.resolve()
    expect(chips(5)).toHaveLength(0)
    expect(nameOf(5).value).toBe('')
    expect(document.querySelector('#color-cleanup-content [role="alert"]')).toBeNull()
  }
})
it('unnamed tab: DB names are escaped and chip click inserts the raw name', async () => {
  dbReply([{ color_id: 5, names: [{ name: '<img src=x onerror=1>', count: 2 }, { name: 'B', count: 1 }] }])
  await setupTabs(fixtureExtra)
  await click('#btn-review-colors'); await tab('unnamed')
  await vi.waitFor(() => expect(chips(5)).toHaveLength(2))
  expect(document.querySelector('#color-cleanup-content img')).toBeNull()
  expect(chips(5)[0].textContent).toContain('<img src=x onerror=1>')
  chips(5)[0].click()
  expect(nameOf(5).value).toBe('<img src=x onerror=1>')
})
