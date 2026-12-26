import assert from 'node:assert/strict'
import { chromium } from 'playwright-core'

const origin = process.argv[2] || 'http://127.0.0.1:4321'
const browser = await chromium.launch({ executablePath: process.env.CHROME_EXECUTABLE_PATH, headless: true })
const refresh = Promise.withResolvers()
try {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } })
  const item = { id: 7, local_id: 3, entity_type: 'filament', label: 'Forest PLA', created_by: 1, status: 'changes_requested' }
  let items = [item]
  await page.route(/\/(api|auth)\//, async route => {
    const path = new URL(route.request().url()).pathname
    if (path.endsWith('/me')) return route.fulfill({ json: { id: 1, is_superadmin: true, language: 'en', permissions: [], roles: [] } })
    if (path.endsWith('/public-info')) return route.fulfill({ json: { login_enabled: false } })
    if (path.endsWith('/contributions/status')) return route.fulfill({ json: { plugin_active: true, token_saved: true } })
    if (path.endsWith('/contributions/refresh')) {
      // Let the user open Details before the background refresh inserts a newer submission.
      await refresh.promise
      items = [{ ...item, id: 8, local_id: 4, label: 'Ocean PLA' }, { ...item, last_error: 'Add reference' }]
    }
    if (path.includes('/filamentdb/contributions')) return route.fulfill({ json: { items } })
    return route.fulfill({ json: [] })
  })

  await page.goto(origin + '/settings/filamentdb-contributions')
  const table = page.locator('#fdb-contrib-table')
  const row = table.getByRole('row').filter({ hasText: 'Forest PLA' })
  const summary = row.locator('summary')
  await summary.waitFor()
  assert(await row.locator('.fdb-status').isVisible())
  assert(await row.locator('[data-withdraw]').isVisible())
  assert(await table.evaluate(el => el.parentElement.scrollWidth <= el.parentElement.clientWidth))
  await summary.press('Enter')
  assert(await row.locator('details[open]').isVisible())
  refresh.resolve()
  await table.getByText('Ocean PLA').waitFor()
  assert(await row.locator('details[open]').isVisible(), 'Refresh closed the expanded submission')
  assert(await summary.evaluate(el => el === document.activeElement), 'Refresh lost keyboard focus')
  assert(await row.locator('details').getByText('Add reference').isVisible())
  assert.equal(await table.locator('details[open]').count(), 1)
} finally {
  refresh.resolve()
  await browser.close()
}
