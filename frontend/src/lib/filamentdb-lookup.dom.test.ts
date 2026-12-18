// @vitest-environment happy-dom

import { describe, expect, it, vi } from 'vitest'

import * as filamentLookup from './filamentdb-lookup'
import type { LookupInstance } from './filamentdb-lookup'

describe('catalog lookup keyboard handling', () => {
  it.each([
    ['Enter', true],
    ['Escape', false],
    ['Tab', false],
    ['a', false],
  ])('cancels implicit form submission only for Enter: %s', (key, canceled) => {
    document.body.innerHTML = '<form><div></div><button type="submit">Save</button></form>'
    const lookup = filamentLookup.createFilamentDbLookup({
      container: document.querySelector('div')!,
      endpoint: '/filamentdb/manufacturers',
      renderItem: () => '',
      onSelect: () => {},
    })
    const event = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true })

    document.querySelector('input')!.dispatchEvent(event)

    expect(event.defaultPrevented).toBe(canceled)
    lookup.destroy()
  })
})

describe('manufacturer filament lookup', () => {
  it('shows and rebuilds the search field as the manufacturer changes', () => {
    document.body.innerHTML = `
      <select>
        <option value="">Select manufacturer...</option>
        <option value="1">First Brand</option>
        <option value="2">Second Brand</option>
      </select>
      <input id="search-all" type="checkbox">
      <div style="display:none"></div>
    `
    const select = document.querySelector('select')!
    const searchAll = document.querySelector<HTMLInputElement>('#search-all')!
    const section = document.querySelector('div')!
    const destroy = vi.fn()
    const createLookup = vi.fn(() => ({ destroy, reset: vi.fn(), search: vi.fn() }) satisfies LookupInstance)
    filamentLookup.bindFilamentDbLookupToManufacturer(select, searchAll, section, createLookup)

    select.value = '1'
    select.dispatchEvent(new Event('change'))

    expect(section.style.display).toBe('')
    expect(searchAll.checked).toBe(false)
    expect(createLookup).toHaveBeenLastCalledWith(true)

    searchAll.checked = true
    searchAll.dispatchEvent(new Event('change'))
    expect(createLookup).toHaveBeenLastCalledWith(false)

    select.value = '2'
    select.dispatchEvent(new Event('change'))

    expect(destroy).toHaveBeenCalledTimes(3)
    expect(createLookup).toHaveBeenCalledTimes(4)

    select.value = ''
    select.dispatchEvent(new Event('change'))

    expect(section.style.display).toBe('')
    expect(searchAll.checked).toBe(true)
    expect(createLookup).toHaveBeenLastCalledWith(false)
    expect(destroy).toHaveBeenCalledTimes(4)
  })

  it('searches all manufacturers by itself before a manufacturer is selected', () => {
    document.body.innerHTML = `
      <select><option value="">Select manufacturer...</option><option value="1">First Brand</option></select>
      <input id="search-all" type="checkbox">
      <div style="display:none"></div>
    `
    const select = document.querySelector('select')!
    const searchAll = document.querySelector<HTMLInputElement>('#search-all')!
    const section = document.querySelector('div')!
    const destroy = vi.fn()
    const createLookup = vi.fn(() => ({ destroy, reset: vi.fn(), search: vi.fn() }) satisfies LookupInstance)
    filamentLookup.bindFilamentDbLookupToManufacturer(select, searchAll, section, createLookup)

    expect(section.style.display).toBe('')
    expect(searchAll.checked).toBe(true)
    expect(createLookup).toHaveBeenLastCalledWith(false)

    select.value = '1'
    select.dispatchEvent(new Event('change'))

    expect(searchAll.checked).toBe(false)
    expect(createLookup).toHaveBeenLastCalledWith(true)
  })

})
