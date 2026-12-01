import { expect, it } from 'vitest'
import { tableAction } from './table-actions'

it('renders a compact contribution button with the action name and database upload icon', () => {
  const html = tableAction('fdb-send', { id: 7 }, { title: 'Send update' })
  expect(html).toContain('btn-fdb-send fm-btn fm-btn-fdb')
  expect(html).toContain('aria-label="Send update" title="Send update"')
  expect(html).toContain('#icon-database-upload')
})

it('renders color navigation as a named link with the inventory icon', () => {
  const html = tableAction('show-spools', {}, { href: '/spools?color_id=4', title: 'Show spools with this color' })
  expect(html).toContain('<a href="/spools?color_id=4"')
  expect(html).toContain('aria-label="Show spools with this color"')
  expect(html).toContain('#icon-spools')
})
