// @vitest-environment happy-dom

import { beforeEach, describe, expect, it, vi } from 'vitest'

const request = vi.hoisted(() => vi.fn())
vi.mock('./api', () => ({ request }))

import { createFilamentDbLookup } from './filamentdb-lookup'

type Pending = { resolve: (v: unknown) => void, signal: AbortSignal }

describe('lookup stale responses', () => {
  let pending: Pending[]
  beforeEach(() => {
    pending = []
    request.mockReset()
    request.mockImplementation((_url: string, opts: { signal: AbortSignal }) =>
      new Promise((resolve, reject) => {
        pending.push({ resolve, signal: opts.signal })
        opts.signal.addEventListener('abort', () => reject(Object.assign(new Error('abort'), { name: 'AbortError' })))
      }))
    document.body.innerHTML = '<div></div>'
  })

  function setup() {
    const lookup = createFilamentDbLookup<{ id: number }>({
      container: document.querySelector('div')!,
      endpoint: '/x',
      minChars: 1,
      debounceMs: 0,
      renderItem: (i: { id: number }) => `item${i.id}`,
      extractItems: (d: unknown) => d as { id: number }[],
      onSelect: () => {},
    } as never)
    const input = document.querySelector('input')!
    const type = async (v: string) => { input.value = v; input.dispatchEvent(new Event('input')); await new Promise(r => setTimeout(r, 5)) }
    return { lookup, input, type }
  }

  it('passes an abort signal and ignores an old response after a newer search', async () => {
    const { lookup, type } = setup()
    await type('a')
    await type('ab')
    expect(pending).toHaveLength(2)
    expect(pending[0].signal.aborted).toBe(true)
    pending[1].resolve([{ id: 2 }])
    await new Promise(r => setTimeout(r, 0))
    pending[0].resolve([{ id: 1 }])
    await new Promise(r => setTimeout(r, 0))
    const results = document.querySelector('.fdb-lookup-results')!.innerHTML
    expect(results).toContain('item2')
    expect(results).not.toContain('item1')
    expect((document.querySelector('.fdb-lookup-spinner') as HTMLElement).style.display).toBe('none')
    lookup.destroy()
  })

  it('does not reopen the dropdown after the field was cleared', async () => {
    const { lookup, type } = setup()
    await type('a')
    await type('')
    pending[0].resolve([{ id: 1 }])
    await new Promise(r => setTimeout(r, 0))
    expect((document.querySelector('.fdb-lookup-dropdown') as HTMLElement).style.display).toBe('none')
    expect((document.querySelector('.fdb-lookup-spinner') as HTMLElement).style.display).toBe('none')
    lookup.destroy()
  })
})
