// @vitest-environment happy-dom
import { describe, expect, it, vi } from 'vitest'
import { renderFilamentSpoolImage } from './filament-detail'

describe('filament packaging photo', () => {
  it('uses the authenticated catalog proxy and keeps the caption inside the photo figure', () => {
    document.body.innerHTML = renderFilamentSpoolImage('735.png', 'FilaManDB image')
    const figure = document.querySelector('figure')!
    expect(figure.querySelector('img')?.getAttribute('src')).toBe('/api/v1/filamentdb/spool-profile-image?image_file=735.png')
    expect(figure.querySelector('code')?.textContent).toBe('FilaManDB image')
    expect(figure.querySelector('a')?.getAttribute('rel')).toContain('noopener')
  })

  it.each([null, undefined, '', '../735.png', 'a/b.png', 'a\\b.png', '" onerror="x'])('omits unavailable or unsafe filenames: %s', filename => {
    expect(renderFilamentSpoolImage(filename, 'FilaManDB image')).toBe('')
  })

  it('opens a popup on left click, not on modified click, and closes it', () => {
    const proto = HTMLDialogElement.prototype as any
    proto.showModal = vi.fn(function (this: HTMLDialogElement) { this.setAttribute('open', '') })
    proto.close = vi.fn(function (this: HTMLDialogElement) { this.removeAttribute('open') })
    document.body.innerHTML = renderFilamentSpoolImage('735.png', 'FilaManDB image')
    const link = document.querySelector('a')!
    const mk = (init: MouseEventInit) => new MouseEvent('click', { bubbles: true, cancelable: true, ...init })
    const mod = mk({ ctrlKey: true })
    link.dispatchEvent(mod)
    expect(mod.defaultPrevented).toBe(false)
    expect(document.querySelector('dialog')).toBeNull()
    const ev = mk({})
    link.dispatchEvent(ev)
    expect(ev.defaultPrevented).toBe(true)
    const dialog = document.querySelector('dialog.spool-image-popup')!
    expect(dialog.querySelector('img')?.getAttribute('src')).toBe(link.getAttribute('href'))
    expect(dialog.hasAttribute('open')).toBe(true)
    dialog.querySelector<HTMLElement>('.spool-image-popup-close')!.click()
    expect(dialog.hasAttribute('open')).toBe(false)
    link.dispatchEvent(mk({}))
    expect(dialog.hasAttribute('open')).toBe(true)
    dialog.dispatchEvent(mk({}))
    expect(dialog.hasAttribute('open')).toBe(false)
  })
})
