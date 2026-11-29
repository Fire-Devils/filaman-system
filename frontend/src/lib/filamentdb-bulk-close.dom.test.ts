// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const post = vi.hoisted(() => vi.fn())
const get = vi.hoisted(() => vi.fn())
vi.mock('./api', async importOriginal => {
  const original = await importOriginal<typeof import('./api')>()
  return { ...original, api: { ...original.api, post, get } }
})
vi.mock('./auth', () => ({ getMe: async () => ({ id: 1 }), hasPermission: () => true }))

import { ApiError } from './api'
import { openBulkSendDialog } from './filamentdb-bulk'
import { loadContribContext, resetContribContext } from './filamentdb-contrib'

const flush = () => new Promise(resolve => setTimeout(resolve, 0))

beforeEach(() => {
  post.mockReset()
  get.mockReset()
  document.body.innerHTML = ''
})
afterEach(() => { document.body.innerHTML = '' })

describe('bulk send dialog', () => {
  async function open(onDone: () => void, ids = [1, 2, 3]) {
    get.mockResolvedValue({ items: [] })
    post.mockImplementation(async (path: string) => {
      if (path.endsWith('/preview')) return { blockers: [], matches: [] }
      return {}
    })
    await openBulkSendDialog({ type: 'filament', ids, label: id => `F${id}`, onDone })
    await flush()
    const dialog = document.querySelector('dialog') as HTMLDialogElement
    return dialog
  }

  it('stops after the current request on close and calls onDone exactly once', async () => {
    const onDone = vi.fn()
    const dialog = await open(onDone)
    let release!: () => void
    const gate = new Promise<void>(resolve => { release = resolve })
    post.mockImplementation(async (path: string) => {
      if (path.endsWith('/submit')) { await gate; return {} }
      return { blockers: [], matches: [] }
    })
    ;(dialog.querySelector('[data-fdb-submit]') as HTMLButtonElement).click()
    await flush()
    dialog.dispatchEvent(new Event('close'))
    expect(onDone).not.toHaveBeenCalled()
    release()
    await flush()
    await flush()
    const submits = post.mock.calls.filter(c => String(c[0]).endsWith('/submit'))
    expect(submits).toHaveLength(1)
    expect(onDone).toHaveBeenCalledTimes(1)
    expect(dialog.querySelector('[data-fdb-body]')!.textContent).not.toContain('F2')
  })

  it('aborts the loop on an invalid token or rate limit', async () => {
    const onDone = vi.fn()
    const dialog = await open(onDone)
    post.mockImplementation(async (path: string) => {
      if (path.endsWith('/submit')) throw new ApiError(429, 'filamentdb_rate_limited', 'slow')
      return { blockers: [], matches: [] }
    })
    ;(dialog.querySelector('[data-fdb-submit]') as HTMLButtonElement).click()
    await flush()
    await flush()
    expect(post.mock.calls.filter(c => String(c[0]).endsWith('/submit'))).toHaveLength(1)
  })
})

describe('loadContribContext', () => {
  it('does not cache a failing request as "no access"', async () => {
    resetContribContext()
    get.mockRejectedValueOnce(new Error('offline'))
    const first = await loadContribContext()
    expect(first.canContribute).toBe(false)
    await flush()
    get.mockResolvedValueOnce({ plugin_active: true, token_saved: true })
    const second = await loadContribContext()
    expect(second.canContribute).toBe(true)
  })
})
