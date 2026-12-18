/** Run against Astro dev: renders "New spool" with stubbed API answers, opens the FilaMan-DB spool type picker and screenshots it. */
import assert from 'node:assert/strict'
import { chromium } from 'playwright-core'

const baseUrl = process.argv[2] || 'http://127.0.0.1:4321'
const outDir = process.argv[3] || process.env.SPOOL_PICKER_OUT || '/tmp'
const lang = process.env.SPOOL_PICKER_LANG || 'de'
const filament = { id: 10, designation: 'PLA Basic', material_type: 'PLA', diameter_mm: 1.75, manufacturer: { name: 'GST 3D', custom_fields: { filamentdb_id: 12 } }, colors: [] }
const photo = '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"><rect width="64" height="64" fill="#fff"/><circle cx="32" cy="32" r="26" fill="#c9a36b"/><circle cx="32" cy="32" r="9" fill="#fff"/></svg>'
const profiles = [
  { id: 1, name: '170g Spool', empty_weight_g: 170, spool_material: 'Cardboard', outer_diameter_mm: 200, width_mm: 68, image_file: '1.png' },
  { id: 2, name: 'GST 3D Plastic reel 1kg', empty_weight_g: 235, spool_material: 'Plastic', outer_diameter_mm: 200, width_mm: 55, image_file: '2.png' },
  { id: 3, name: 'Refill cardboard core without any photo and a very long name to test wrapping', empty_weight_g: 38, spool_material: 'Cardboard', outer_diameter_mm: 70, width_mm: 62, image_file: null },
  { id: 4, name: 'Metal reel 500g', empty_weight_g: 120, spool_material: 'Metal', outer_diameter_mm: 150, width_mm: 52, image_file: '4.png' },
]
const browser = await chromium.launch({ executablePath: process.env.CHROME_EXECUTABLE_PATH, headless: true })
try {
  for (const theme of ['brand', 'light', 'dark']) {
    const page = await browser.newPage({ viewport: { width: 1280, height: 1000 } })
    page.setDefaultTimeout(15000)
    await page.addInitScript(([l, t]) => { localStorage.setItem('lang', l); localStorage.setItem('sidebar-collapsed', 'false'); localStorage.setItem('filaman-theme-cache', t) }, [lang, theme])
    await page.route(/\/(?:api\/|auth\/me$)/, async route => {
      const url = new URL(route.request().url())
      const path = url.pathname
      if (path.endsWith('/events/stream')) return route.fulfill({ status: 204 })
      if (path.endsWith('/spool-profile-image')) return route.fulfill({ contentType: 'image/svg+xml', body: photo })
      if (path.endsWith('/me/preferences/sidebar')) return route.fulfill({ json: { sidebar: null, theme, expanded: true } })
      let json = []
      if (path.endsWith('/me')) json = { id: 1, email: 'fixture@example.invalid', language: lang, is_superadmin: true, permissions: [], roles: [] }
      else if (path.endsWith('/filaments')) json = { items: [filament], total: 1 }
      else if (path.includes('/filaments/10')) json = filament
      else if (path.endsWith('/locations')) json = { items: [], total: 0 }
      else if (path.endsWith('/public-info')) json = { currency: 'EUR', filament_lookup_source: 'disabled' }
      else if (path.endsWith('/status')) json = { active: true }
      else if (path.endsWith('/spool-profiles')) {
        const q = (url.searchParams.get('search') || '').toLowerCase()
        const items = profiles.filter(p => !q || p.name.toLowerCase().includes(q))
        json = { items, total: items.length }
      }
      await route.fulfill({ json })
    })
    await page.goto(new URL('/spools/new?filament_id=10', baseUrl).href, { waitUntil: 'domcontentloaded' })
    await page.waitForFunction(t => document.documentElement.dataset.theme === t, theme)
    const host = page.locator('#spool-profile-picker')
    await host.waitFor({ state: 'visible' })
    const shot = async name => { await host.scrollIntoViewIfNeeded(); await page.waitForTimeout(350); await host.screenshot({ path: `${outDir}/spool-picker-${theme}-${name}.png` }); await page.screenshot({ path: `${outDir}/spool-picker-${theme}-${name}-page.png` }) }
    await shot('closed')
    await page.locator('.spool-profile-choose').click()
    await page.locator('.fdb-lookup-item').first().waitFor()
    await page.locator('.fdb-lookup-input').focus()
    await shot('open')
    assert.equal(await page.locator('.spool-profile-filter-toggle').count(), 2)
    await page.locator('.spool-profile-filter-toggle[data-scope="all"]').click()
    await page.locator('.fdb-lookup-item').first().waitFor()
    await page.locator('.spool-profile-lookup .fdb-lookup-item').nth(0).hover()
    await shot('all-hover')
    await page.locator('.fdb-lookup-item').first().click()
    await page.waitForTimeout(300)
    assert.match(await page.locator('#spool-profile-picker [role="status"]').textContent(), /170g Spool/)
    await shot('applied')
    await page.close()
  }
} finally { await browser.close() }
