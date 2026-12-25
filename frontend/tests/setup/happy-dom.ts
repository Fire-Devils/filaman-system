import { afterEach, vi } from 'vitest'

// DOM tests opt into happy-dom per file; Node tests have no window.
if (typeof window !== 'undefined') {
  // happy-dom has no dialogs, and vi.spyOn() needs an existing function to replace.
  window.alert ??= () => {}
  window.confirm ??= () => false
  window.print ??= () => {}

  // happy-dom's Storage proxy ignores `delete` for methods, so a restored spy stays installed and the
  // next vi.spyOn() would reuse it together with its old implementation. Put the real method back.
  const originals = new Map(([localStorage, sessionStorage] as const).map(storage => [storage, Object.getPrototypeOf(storage)]))
  afterEach(() => {
    for (const [storage, prototype] of originals) {
      for (const name of ['getItem', 'setItem', 'removeItem', 'clear', 'key'] as const) {
        if (vi.isMockFunction(storage[name])) {
          Object.defineProperty(storage, name, { configurable: true, writable: true, value: prototype[name] })
        }
      }
    }
  })
}
