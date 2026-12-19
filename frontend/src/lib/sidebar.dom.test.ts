// @vitest-environment happy-dom
import { readFileSync } from 'node:fs'
import { transpileModule, ScriptTarget } from 'typescript'
import { afterEach, expect, it, vi } from 'vitest'
import { createSidebarGroups } from './sidebar-groups'
import { sidebarGroup } from './sidebar-preferences'

const layout = readFileSync('src/layouts/Layout.astro', 'utf8')
const source = layout.split('/* ── Sidebar toggle')[1].split('/* ── Main panel navigation')[0].replace(/^[\s\S]*?\*\//, '')
const bootstrap = layout.match(/<script is:inline>([\s\S]*?)<\/script>/)![1]
const start = new Function('authRetry', bootstrap + transpileModule(source, { compilerOptions: { target: ScriptTarget.ES2022 } }).outputText)
const cleanups: (() => void)[] = []
afterEach(() => { cleanups.splice(0).forEach(fn => fn()); document.body.innerHTML = ''; document.documentElement.classList.remove('sidebar-collapsed'); localStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

function setup(width: number, saved?: string) {
  if (saved) localStorage.setItem('sidebar-collapsed', saved)
  document.body.innerHTML = '<div id="fm-page"><aside class="fm-sidebar"><button id="sidebar-toggle"></button><div id="sidebar-content"><a href="/spools">Spools</a></div></aside><main></main><div id="session-check-retry" hidden></div><div id="sidebar-backdrop"></div></div>'
  const authRetry = document.getElementById('session-check-retry')!
  const queries = new Map<string, { matches: boolean; listeners: Set<() => void> }>()
  vi.stubGlobal('matchMedia', (query: string) => {
    const state = { matches: width <= Number(query.match(/max-width:\s*(\d+)/)![1]), listeners: new Set<() => void>() }
    queries.set(query, state)
    return { get matches() { return state.matches }, addEventListener: (_: string, fn: () => void) => state.listeners.add(fn) }
  })
  vi.stubGlobal('innerWidth', width)
  const add = document.addEventListener.bind(document)
  vi.spyOn(document, 'addEventListener').mockImplementation((...args: Parameters<typeof document.addEventListener>) => {
    add(...args)
    cleanups.push(() => document.removeEventListener(args[0], args[1], args[2]))
  })
  start(authRetry)
  const collapsed = () => document.documentElement.classList.contains('sidebar-collapsed')
  const resize = (next: number) => {
    vi.stubGlobal('innerWidth', next)
    for (const [query, state] of queries) {
      const matches = next <= Number(query.match(/max-width:\s*(\d+)/)![1])
      if (matches !== state.matches) { state.matches = matches; state.listeners.forEach(fn => fn()) }
    }
  }
  return { collapsed, resize, main: document.querySelector('main')!, authRetry, content: document.getElementById('sidebar-content')!, toggle: document.getElementById('sidebar-toggle')! }
}

it('uses the icon rail before the mobile drawer without overwriting the desktop preference', () => {
  const ui = setup(1440, 'false')
  expect(ui.collapsed()).toBe(false)
  ui.resize(1000)
  expect(ui.collapsed()).toBe(true)
  expect(ui.content.inert).toBe(false)
  expect(localStorage.getItem('sidebar-collapsed')).toBe('false')
  ui.resize(600)
  expect(ui.content.inert).toBe(false)
  ui.resize(599)
  expect(ui.content.inert).toBe(true)
  ui.resize(1440)
  expect(ui.collapsed()).toBe(false)
})
it('starts compact windows in the caret rail and respects a saved desktop collapse', () => {
  const ui = setup(800)
  expect(ui.collapsed()).toBe(true)
  expect(ui.content.inert).toBe(false)
  ui.toggle.click()
  expect(ui.collapsed()).toBe(false)
  ui.toggle.click()
  ui.resize(1920)
  expect(ui.collapsed()).toBe(true)
  expect(ui.main.inert).toBe(false)
})
it('keeps mobile drawer focus protection and Escape without changing desktop state', () => {
  const ui = setup(390, 'false')
  ui.toggle.click()
  expect(ui.main.inert).toBe(true)
  expect(ui.authRetry.inert).toBe(true)
  expect(ui.content.inert).toBe(false)
  document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
  expect(ui.collapsed()).toBe(true)
  expect(ui.main.inert).toBe(false)
  expect(ui.authRetry.inert).toBe(false)
  expect(ui.content.inert).toBe(true)
  expect(localStorage.getItem('sidebar-collapsed')).toBe('false')
})

it('keeps pinned links visible and removes an unauthorized grouped Admin link', () => {
  document.body.innerHTML = '<nav></nav>'
  const nav = document.querySelector('nav')!
  const links = new Map(['/spools', '/admin'].map(id => {
    const anchor = document.createElement('a')
    anchor.href = id
    return [id, anchor] as const
  }))
  const groups = createSidebarGroups(nav, { label: row => row.label ?? row.id, toggle: vi.fn(), update: vi.fn(), divider: () => document.createElement('hr') })
  const row = { ...sidebarGroup('group/work', 'Work'), caret: true,
    links: [{ id: '/spools', shown: true, pinned: true },
      { kind: 'divider' as const, id: 'divider/work' }, { id: '/admin', shown: true, pinned: false }] }
  expect(groups.render(row, links, false, false)?.querySelector('button')?.getAttribute('aria-expanded')).toBe('false')
  expect(nav.querySelector('a[href="/spools"]')?.closest('[hidden]')).toBe(null)
  expect(nav.querySelector('a[href="/admin"]')?.closest('[hidden]')).not.toBe(null)
  expect(nav.querySelector('hr')?.closest('[hidden]')).not.toBe(null)
  groups.render(row, links, true, false)
  expect(nav.querySelector('.sidebar-plugin-preview > hr + a[href="/admin"]')).not.toBe(null)
  expect(nav.querySelector('a[href="/admin"]')?.closest('[hidden]')).toBe(null)
  const reordered = { ...row, links: [...row.links].reverse() }
  groups.render(reordered, links, false, false)
  expect(nav.querySelector('a[href="/spools"]')?.closest('[hidden]')).toBe(null)
  groups.render(reordered, links, true, false)
  expect([...nav.querySelectorAll('a, hr')].map(node => node.getAttribute('href'))).toEqual(['/admin', null, '/spools'])
  groups.render({ ...row, show_header: false }, links, false, false)
  expect(nav.querySelector('button')?.hidden).toBe(true)
  expect(nav.querySelector('a[href="/admin"]')?.closest('[hidden]')).toBe(null)
  links.delete('/admin')
  groups.render(row, links, true, false)
  expect(nav.querySelector('a[href="/admin"]')).toBe(null)
})
