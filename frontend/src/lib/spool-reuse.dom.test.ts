// @vitest-environment happy-dom
import { readFileSync } from 'node:fs'
import { ScriptTarget, transpileModule } from 'typescript'
import { afterEach, expect, it, vi } from 'vitest'
import { isAbortError } from './abort'

const page = readFileSync('src/pages/spools/index.astro', 'utf8')
const markup = page.slice(page.indexOf('<div id="from-empty-modal"'), page.indexOf('<!-- RFID Modal -->'))
const script = page.slice(page.indexOf('let selectedEmptySpoolId'), page.lastIndexOf('    })'))

afterEach(() => { sessionStorage.clear(); document.body.replaceChildren() })

it('requires a saved draft before archiving and clears a failed attempt before retrying', async () => {
  document.body.innerHTML = `<button id="btn-add-from-empty"></button>${markup}`
  const button = (id: string) => document.getElementById(id) as HTMLButtonElement
  const location = { href: '/spools' }
  const spool = { id: 42, empty_spool_weight_g: 185, rfid_uid: '1234' }
  let finishArchive!: (response: Response) => void
  let archiveCalls = 0
  let storageBlocked = true
  const storage = {
    getItem: (key: string) => sessionStorage.getItem(key),
    setItem(key: string, value: string) {
      if (storageBlocked) throw new DOMException('Storage unavailable', 'QuotaExceededError')
      sessionStorage.setItem(key, value)
    },
    removeItem: (key: string) => sessionStorage.removeItem(key),
  }
  const fetch = vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method !== 'DELETE') return Response.json(spool)
    archiveCalls++
    if (storageBlocked) return new Response(null, { status: 204 })
    return archiveCalls === 1 ? new Promise<Response>(resolve => { finishArchive = resolve }) : new Response(null, { status: 204 })
  })
  const signal = new AbortController().signal
  new Function('fetch', 'fetchAllPages', 'window', 'isAbortError', 'panelSignal', 'sessionStorage', `
    const statuses = [{ id: 5, key: 'empty' }];
    const getAbortSignal = () => panelSignal, getCsrfToken = () => '', t = key => key;
    ${transpileModule(script, { compilerOptions: { target: ScriptTarget.ES2022 } }).outputText}
  `)(fetch, async () => ({ items: [spool] }), { location }, isAbortError, signal, storage)

  button('btn-add-from-empty').click()
  await vi.waitFor(() => expect(document.querySelector('[data-empty-spool-id="42"]')).not.toBeNull())
  button('from-empty-trigger').click()
  document.querySelector<HTMLElement>('[data-empty-spool-id="42"]')!.click()
  const confirm = button('from-empty-confirm')
  confirm.click()
  await vi.waitFor(() => expect(document.querySelector('#from-empty-error')?.textContent).toBe('spools.reuseEmptySpoolError'))
  expect(archiveCalls).toBe(0)
  expect(location.href).toBe('/spools')

  storageBlocked = false
  confirm.click()
  await vi.waitFor(() => expect(archiveCalls).toBe(1))
  expect(sessionStorage.getItem('filaman_duplicate_spool')).toContain('1234')
  const disabledWhileArchiving = confirm.disabled
  confirm.click()
  finishArchive(new Response(null, { status: 403 }))

  await vi.waitFor(() => expect(document.querySelector('#from-empty-error:not([hidden])')?.textContent).toBe('spools.reuseEmptySpoolError'))
  expect(disabledWhileArchiving).toBe(true)
  expect(location.href).toBe('/spools')
  expect(sessionStorage.getItem('filaman_duplicate_spool')).toBeNull()
  expect(document.getElementById('from-empty-modal')!.classList.contains('open')).toBe(true)
  expect(confirm.disabled).toBe(false)

  confirm.click()
  await vi.waitFor(() => expect(location.href).toBe('/spools/new'))
  expect(archiveCalls).toBe(2)
  expect(document.getElementById('from-empty-modal')!.classList.contains('open')).toBe(false)
  expect(JSON.parse(sessionStorage.getItem('filaman_duplicate_spool')!)).toEqual({ empty_spool_weight_g: 185, rfid_uid: '1234' })
})
