// @vitest-environment happy-dom
import { beforeEach, describe, expect, it } from 'vitest'
import { addDialogHelpButton, findHelpSlot, placeDialogHelpButtons, placeHandbookButton } from './handbook-button'
import { findOpenHandbookKey } from './handbook'
import { setLang } from './i18n'

const proto = '<a id="fm-handbook-proto" href="https://docu.filaman.app" hidden class="fm-btn fm-btn-outline"></a>'

function page(main: string, path = '/spools') {
  history.replaceState({}, '', path)
  document.body.innerHTML = `${proto}<main>${main}</main>`
}

describe('placeHandbookButton', () => {
  beforeEach(() => { document.body.innerHTML = ''; setLang('de') })

  it('appends to the explicit data-help-slot as last child', () => {
    page('<div class="fm-list-toolbar"><h1>Spools</h1><div class="fm-list-controls" data-help-slot><button id="a"></button></div></div>')
    const link = placeHandbookButton()!
    const slot = document.querySelector('[data-help-slot]')!
    expect(slot.lastElementChild).toBe(link)
    expect(link.hidden).toBe(false)
    expect(link.id).toBe('')
    expect(link.classList.contains('fm-help-menu')).toBe(true)
    link.querySelector<HTMLButtonElement>('button')!.click()
    expect(link.querySelector('[data-help-item="manual"]')!.getAttribute('href')).toContain('/Docs/')
  })

  it('uses the title slot on mobile and the action slot on desktop', () => {
    page('<header><div data-mobile-help-slot><h1>Spools</h1></div><div data-help-slot></div></header>')
    const main = document.querySelector('main')!
    expect(findHelpSlot(main, true)?.parent).toBe(main.querySelector('[data-mobile-help-slot]'))
    expect(findHelpSlot(main, false)?.parent).toBe(main.querySelector('[data-help-slot]'))
  })

  it('uses the toolbar itself without controls, and the h1 row as fallback', () => {
    page('<div class="fm-list-toolbar"><h1>Log</h1></div>')
    expect(findHelpSlot(document.querySelector('main')!)?.parent.className).toBe('fm-list-toolbar')
    page('<div><h1>Plain</h1></div>')
    const slot = findHelpSlot(document.querySelector('main')!)!
    expect(slot.row).toBe(true)
    expect(slot.parent.tagName).toBe('DIV')
    page('<p>no heading</p>')
    expect(placeHandbookButton()).toBeNull()
  })

  it('keeps page help out of a dialog with its own help slot', () => {
    page('<header><h1>Plugins</h1></header><dialog><header data-help-slot><h2>Browse Plugins</h2></header></dialog>', '/admin/system')
    const link = placeHandbookButton()!
    placeDialogHelpButtons()
    expect(link.previousElementSibling?.classList.contains('fm-news-btn')).toBe(true)
    expect(link.previousElementSibling?.previousElementSibling?.tagName).toBe('H1')
    expect(document.querySelectorAll('dialog .fm-help-btn')).toHaveLength(1)
  })

  it('does not duplicate and refreshes the href on click with an open dialog', () => {
    page('<div class="detail-page-toolbar"><a>back</a></div><dialog open data-handbook="spoolRfid"></dialog>', '/spools/9')
    const link = placeHandbookButton()!
    expect(placeHandbookButton()).toBe(link)
    expect(document.querySelectorAll('.fm-help-btn').length).toBe(1)
    const manual = link.querySelector<HTMLAnchorElement>('[data-help-item="manual"]')!
    manual.dispatchEvent(new Event('pointerdown'))
    expect(manual.href).toBe('https://docu.filaman.app/Docs/De/07-Spulen#rfid-tags-einer-spule')
  })

  it('finds the innermost open data-handbook element', () => {
    document.body.innerHTML = `
      <section data-handbook="spoolBulk" id="outer"><div><div data-handbook="spoolRfid" id="inner"></div></div></section>
      <div data-handbook="spoolFromEmpty" id="closed"></div>`
    expect(findOpenHandbookKey(document, el => el.id !== 'closed')).toBe('spoolRfid')
    expect(findOpenHandbookKey(document, el => el.id === 'outer')).toBe('spoolBulk')
    expect(findOpenHandbookKey(document, () => false)).toBeNull()
  })
})

describe('dialog help buttons', () => {
  beforeEach(() => { document.body.innerHTML = ''; setLang('de') })

  const formDialog = (attrs = '') => `<dialog ${attrs}><header class="fm-section-header fm-form-dialog-header"><h2>T</h2><div class="fm-header-actions"><button class="save">Save</button><button data-dialog-close>Cancel</button></div></header><div class="fm-section-body"></div></dialog>`

  it('adds one button to the header actions, not twice, with the dialog key', () => {
    page(formDialog('data-handbook="spoolRfid"'), '/spools')
    placeDialogHelpButtons()
    placeDialogHelpButtons()
    const buttons = document.querySelectorAll('dialog .fm-help-btn--dialog')
    expect(buttons.length).toBe(1)
    const link = buttons[0] as HTMLAnchorElement
    expect(link.hidden).toBe(false)
    expect(link.parentElement!.className).toBe('fm-header-actions')
    expect(link.previousElementSibling).toBeNull()
    expect(link.nextElementSibling!.className).toBe('save')
    expect(link.href).toBe('https://docu.filaman.app/Docs/De/07-Spulen#rfid-tags-einer-spule')
  })

  it('falls back to the route key and follows the language', () => {
    page(formDialog(), '/locations')
    placeDialogHelpButtons()
    const link = document.querySelector('dialog .fm-help-btn--dialog') as HTMLAnchorElement
    expect(link.href).toBe('https://docu.filaman.app/Docs/De/08-Lagerorte')
    setLang('en')
    link.dispatchEvent(new Event('pointerdown'))
    expect(link.href).toBe('https://docu.filaman.app/Docs/En/08-Locations')
  })

  it('never lands between text buttons, also with only a Cancel button', () => {
    page('<dialog><header class="fm-section-header fm-form-dialog-header"><h2>T</h2><div class="fm-header-actions"><button data-dialog-close>Cancel</button></div></header></dialog>')
    placeDialogHelpButtons()
    const link = document.querySelector('.fm-help-btn--dialog')!
    expect(link.previousElementSibling).toBeNull()
  })

  it('appends after content that does not start with a button', () => {
    page('<dialog><div data-help-slot><span>changed</span><button>Save</button></div></dialog>')
    placeDialogHelpButtons()
    const link = document.querySelector('.fm-help-btn--dialog')!
    expect(link.nextElementSibling).toBeNull()
  })

  it('inserts left of a lone close button and honours data-help-slot', () => {
    page('<div class="fm-modal-overlay" data-handbook="spoolBulk"><div class="fm-card"><div data-help-slot><h3>T</h3><button id="close-x">×</button></div></div></div>')
    placeDialogHelpButtons()
    const link = document.querySelector('.fm-help-btn--dialog')!
    expect(link.nextElementSibling!.id).toBe('close-x')
    expect(link.parentElement!.hasAttribute('data-help-slot')).toBe(true)
  })

  it('adds nothing to dialogs without a head, confirm dialogs and skipped dialogs', () => {
    page('<dialog id="bare"><h2>Title</h2><p>Text</p></dialog><dialog id="fm-confirm-overlay"><div class="fm-section-header"><h3>x</h3></div></dialog>'
      + '<dialog data-help-skip><div class="fm-section-header"><h3>x</h3></div></dialog>')
    placeDialogHelpButtons()
    expect(document.querySelectorAll('.fm-help-btn').length).toBe(0)
  })

  it('does nothing without the prototype (embedded mode)', () => {
    history.replaceState({}, '', '/spools')
    document.body.innerHTML = `<main>${formDialog()}</main>`
    placeDialogHelpButtons()
    expect(document.querySelectorAll('.fm-help-btn').length).toBe(0)
  })

  it('keeps dialog buttons when the page button is placed again', () => {
    page(`<div class="fm-list-toolbar"><h1>X</h1></div>${formDialog()}`)
    placeDialogHelpButtons()
    placeHandbookButton()
    placeHandbookButton()
    expect(document.querySelectorAll('.fm-help-btn--dialog').length).toBe(1)
    expect(document.querySelectorAll('.fm-help-btn').length).toBe(2)
  })

  it('can add a button directly', () => {
    page(formDialog())
    const proto = document.querySelector<HTMLAnchorElement>('#fm-handbook-proto')!
    const dialog = document.querySelector('dialog')!
    expect(addDialogHelpButton(dialog, proto)).not.toBeNull()
    expect(addDialogHelpButton(dialog, proto)).toBeNull()
  })
})

describe('help menu', () => {
  beforeEach(() => { document.body.innerHTML = ''; localStorage.clear(); sessionStorage.clear(); setLang('de') })

  const menu = (path = '/spools') => {
    page('<div class="fm-list-toolbar"><h1>X</h1><div class="fm-list-controls" data-help-slot></div></div><input id="draft" value="unsaved"><dialog open data-handbook="spoolRfid"><div class="fm-section-header"><h2>d</h2></div></dialog>', path)
    const wrap = placeHandbookButton()!
    const button = wrap.querySelector<HTMLButtonElement>('button')!
    const list = wrap.querySelector<HTMLElement>('[role="menu"]')!
    const items = () => Array.from(list.querySelectorAll<HTMLAnchorElement>('[role="menuitem"]')).filter(a => !a.hidden)
    return { wrap, button, list, items }
  }
  const key = (target: Element, name: string) => target.dispatchEvent(new KeyboardEvent('keydown', { key: name, bubbles: true, cancelable: true }))

  it('is a menu button with two items that open in a new tab without opener', () => {
    const { button, list, items } = menu()
    expect(button.getAttribute('aria-haspopup')).toBe('menu')
    expect(button.getAttribute('aria-expanded')).toBe('false')
    expect(list.hidden).toBe(true)
    expect(items().map(a => a.textContent)).toEqual(['Handbuch zu dieser Seite', 'Problem melden'])
    for (const a of items()) {
      expect(a.target).toBe('_blank')
      expect(a.rel).toContain('noopener')
    }
  })

  it('opens with click, focuses the first item and closes with Escape returning focus', () => {
    const { button, list, items } = menu()
    button.focus()
    button.click()
    expect(list.hidden).toBe(false)
    expect(button.getAttribute('aria-expanded')).toBe('true')
    expect(document.activeElement).toBe(items()[0])
    key(items()[0], 'Escape')
    expect(list.hidden).toBe(true)
    expect(document.activeElement).toBe(button)
  })

  it('opens with the arrow keys and cycles, Home and End included', () => {
    const { button, list, items } = menu()
    button.focus()
    key(button, 'ArrowUp')
    expect(list.hidden).toBe(false)
    expect(document.activeElement).toBe(items()[1])
    key(items()[1], 'ArrowDown')
    expect(document.activeElement).toBe(items()[0])
    key(items()[0], 'ArrowUp')
    expect(document.activeElement).toBe(items()[1])
    key(items()[1], 'Home')
    expect(document.activeElement).toBe(items()[0])
    key(items()[0], 'End')
    expect(document.activeElement).toBe(items()[1])
    key(items()[1], 'Tab')
    expect(list.hidden).toBe(true)
  })

  it('closes on a click outside and keeps unsaved input untouched', () => {
    const { button, list } = menu()
    button.click()
    document.querySelector('#draft')!.dispatchEvent(new Event('pointerdown', { bubbles: true }))
    expect(list.hidden).toBe(true)
    expect((document.querySelector('#draft') as HTMLInputElement).value).toBe('unsaved')
  })

  it('points the manual item to the innermost open dialog', () => {
    const { button, items } = menu('/spools')
    button.click()
    expect(items()[0].href).toBe('https://docu.filaman.app/Docs/De/07-Spulen#rfid-tags-einer-spule')
  })

  it('hands the browser errors over without putting them in the URL', () => {
    sessionStorage.setItem('filaman-client-errors', JSON.stringify([{ kind: 'error', time: new Date().toISOString(), message: 'boom' }]))
    const { button, items } = menu('/spools/42')
    button.click()
    const url = new URL(items()[1].href, 'http://localhost')
    expect(url.pathname).toBe('/support')
    expect([...url.searchParams.keys()].sort()).toEqual(['handoff', 'report'])
    expect(url.searchParams.get('report')).toBe('1')
    expect(url.searchParams.get('handoff')).toMatch(/^[a-f0-9]{32}$/)
    const stored = JSON.parse(localStorage.getItem(`filaman-support-handoff:${url.searchParams.get('handoff')}`)!)
    expect(stored.page).toBe('/spools/:id')
    expect(stored.errors[0].message).toBe('boom')
  })

  it('on the support page the question mark opens the manual directly, without a menu', () => {
    page('<div class="fm-list-toolbar"><h1>X</h1><div class="fm-list-controls" data-help-slot></div></div>', '/support')
    const link = placeHandbookButton()!
    expect(link.tagName).toBe('A')
    expect(link.querySelector('[role="menu"]')).toBeNull()
    expect(link.classList.contains('fm-help-btn')).toBe(true)
    expect((link as HTMLAnchorElement).href).toContain('https://docu.filaman.app/Docs/De/')
    expect(link.getAttribute('aria-label')).toBeNull()
    expect(placeHandbookButton()).toBe(link)
  })
})
