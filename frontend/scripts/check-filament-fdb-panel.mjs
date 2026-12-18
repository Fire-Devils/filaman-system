/** Run against Astro dev: node scripts/check-filament-fdb-panel.mjs <base URL> <out dir>. Renders the filament form's FilaMan-DB panel (new/edit, themes brand/light/dark) with stubbed API answers. */
import assert from 'node:assert/strict'
import { chromium } from 'playwright-core'

const baseUrl = process.argv[2] || 'http://127.0.0.1:4321'
const outDir = process.argv[3] || process.env.FDB_PANEL_OUT || '/tmp'
const lang = process.env.FDB_PANEL_LANG || 'de'
const photo = '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"><rect width="64" height="64" fill="#fff"/><circle cx="32" cy="32" r="26" fill="#c9a36b"/><circle cx="32" cy="32" r="9" fill="#fff"/></svg>'
const manufacturers = [
  { id: 7, name: 'GST 3D', empty_spool_weight_g: 210, spool_material: 'Cardboard', spool_outer_diameter_mm: 200, spool_width_mm: 65 },
  { id: 8, name: 'Bambu Lab', empty_spool_weight_g: 250, spool_material: 'Plastic', spool_outer_diameter_mm: 200, spool_width_mm: 55 },
]
const colors = [{ id: 11, name: 'Rot', hex_code: '#E53935' }, { id: 12, name: 'Blau', hex_code: '#1E88E5' }]
const catalog = [
  { id: 1, name: 'PLA Basic Jade White', material: { key: 'PLA' }, manufacturer: { id: 8, name: 'Bambu Lab' }, nominal_weight_g: 1000, colors: [{ hex_code: '#FFFFFF' }] },
  { id: 2, name: 'PLA Matte Charcoal', material: { key: 'PLA' }, manufacturer: { id: 8, name: 'Bambu Lab' }, nominal_weight_g: 1000, colors: [{ hex_code: '#333333' }] },
  { id: 3, name: 'PLA+ Signal Red', material: { key: 'PLA' }, manufacturer: { id: 7, name: 'GST 3D' }, nominal_weight_g: 1000, colors: [{ hex_code: '#E53935' }] },
]
const profiles = [{ id: 1, name: '170g Spool', empty_weight_g: 170, spool_material: 'Cardboard', outer_diameter_mm: 200, width_mm: 68, image_file: '1.png' }]
const filament = { id: 10, designation: 'PLA Basic', manufacturer_id: 7, manufacturer: manufacturers[0], material_type: 'PLA', diameter_mm: 1.75, color_mode: 'single', colors: [{ color_id: 11, position: 1, color: colors[0] }], default_spool_weight_g: 210, spool_material: 'Cardboard', spool_outer_diameter_mm: 200, spool_width_mm: 65 }
const browser = await chromium.launch({ executablePath: process.env.CHROME_EXECUTABLE_PATH, headless: true })
try {
  for (const theme of ['brand', 'light', 'dark']) {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1100 } })
    page.setDefaultTimeout(15000)
    page.on('pageerror', error => console.error(error.message))
    await page.addInitScript(([l, t]) => { localStorage.setItem('lang', l); localStorage.setItem('sidebar-collapsed', 'false'); localStorage.setItem('filaman-theme-cache', t) }, [lang, theme])
    await page.route(/\/(?:api\/|auth\/me$)/, async route => {
      const url = new URL(route.request().url())
      const path = url.pathname
      if (path.endsWith('/events/stream')) return route.fulfill({ status: 204 })
      if (path.endsWith('/spool-profile-image')) return route.fulfill({ contentType: 'image/svg+xml', body: photo })
      if (path.endsWith('/me/preferences/sidebar')) return route.fulfill({ json: { sidebar: null, theme, expanded: true } })
      if (path.endsWith('/filamentdb/prepare-filament')) return route.fulfill({ json: { manufacturer_id: 7, colors_created: 0, prefilled: { designation: 'PLA+ Signal Red', material_type: 'PLA', diameter_mm: 1.75, color_ids: [11], colors: [{ color_id: 11, position: 1 }] } } })
      if (route.request().method() !== 'GET') return route.fulfill({ status: 422, json: { detail: { message: 'Fixture intercepted' } } })
      let json = []
      if (path.endsWith('/me')) json = { id: 1, email: 'fixture@example.invalid', language: lang, is_superadmin: true, permissions: [], roles: [] }
      else if (path.endsWith('/public-info')) json = { currency: 'EUR', filament_lookup_source: 'filamandb' }
      else if (path === '/api/v1/filamentdb/status') json = { active: true }
      else if (path.endsWith('/manufacturers')) json = { items: manufacturers, total: 2 }
      else if (path.endsWith('/types')) json = ['ABS', 'PLA', 'PETG']
      else if (path.endsWith('/colors')) json = { items: colors, total: 2 }
      else if (path.endsWith('/filamentdb/filaments')) {
        const q = (url.searchParams.get('search') || url.searchParams.get('q') || '').toLowerCase()
        const maker = url.searchParams.get('manufacturer_name')
        const items = catalog.filter(f => (!q || f.name.toLowerCase().includes(q)) && (!maker || f.manufacturer.name === maker))
        json = { items, total: items.length }
      } else if (path.endsWith('/spool-profiles')) json = { items: profiles, total: 1 }
      else if (path.includes('/filaments/10')) json = filament
      await route.fulfill({ json })
    })
    const shot = async (name, locator) => {
      await page.waitForTimeout(350)
      await (locator ?? page).screenshot({ path: `${outDir}/filament-fdb-${theme}-${name}.png` })
    }
    // --- new, no manufacturer
    await page.goto(new URL('/filaments/new', baseUrl).href, { waitUntil: 'domcontentloaded' })
    await page.waitForFunction(t => document.documentElement.dataset.theme === t, theme)
    const panel = page.locator('#fil-fdb-section')
    await panel.locator('.fdb-lookup-input').waitFor()
    assert.equal(await page.locator('#fil-search-scope').isVisible(), false, 'no manufacturer: no scope switch')
    assert.equal(await page.locator('#filament-editor-type').count(), 0, 'the loose material pill is gone')
    assert.equal(await page.locator('#fil-applied').isVisible(), false, 'nothing applied yet')
    await shot('new-no-maker', page.locator('#filament-editor-hero'))
    await panel.locator('.fdb-lookup-input').fill('pla')
    await page.locator('.fdb-lookup-item').first().waitFor()
    await shot('new-no-maker-results')
    // --- new, manufacturer chosen
    await page.locator('#manufacturer_id').selectOption('7')
    await page.locator('#fil-search-scope').waitFor({ state: 'visible' })
    assert.equal(await page.locator('#fil-search-scope [data-scope="manufacturer"]').getAttribute('aria-pressed'), 'true')
    await panel.locator('.fdb-lookup-input').fill('pla')
    await page.locator('.fdb-lookup-item').first().waitFor()
    assert.equal(await page.locator('.fdb-lookup-item').count(), 1, 'scoped to the manufacturer')
    await shot('new-maker-results')
    await page.locator('#fil-search-scope [data-scope="all"]').click()
    await panel.locator('.fdb-lookup-input').fill('pla')
    await page.waitForFunction(() => document.querySelectorAll('.fdb-lookup-item').length === 3)
    await page.locator('.fdb-lookup-item').nth(1).hover()
    await shot('new-maker-all')
    // --- adopt a PLA filament: the confirmation must name PLA (the select preselects ABS, which must not show up)
    assert.equal(await page.locator('#type').inputValue(), 'ABS', 'fixture: the select preselects its first entry')
    await page.locator('.fdb-lookup-item', { hasText: 'Signal Red' }).click()
    await page.locator('#fil-applied').waitFor({ state: 'visible' })
    assert.equal(await page.locator('#type').inputValue(), 'PLA')
    const appliedText = await page.locator('#fil-applied').innerText()
    assert.match(appliedText, /PLA\+ Signal Red/)
    assert.match(appliedText, /PLA/)
    assert.doesNotMatch(appliedText, /ABS/, 'the preselected default is not shown as imported material')
    assert.equal(await page.locator('#fil-search-area').isVisible(), false, 'search is tucked away after import')
    await shot('new-applied', page.locator('#filament-editor-hero'))
    await page.locator('#fil-applied-change').click()
    assert.equal(await page.locator('#fil-applied').isVisible(), false)
    assert.equal(await page.locator('.fdb-lookup-input').isVisible(), true)
    // --- spool section
    const spool = page.locator('#filament-spool-profile')
    await spool.waitFor({ state: 'visible' })
    await spool.scrollIntoViewIfNeeded()
    await shot('spool-section', page.locator('[data-filament-section="spool"]'))
    await page.close()
    // --- edit
    const edit = await browser.newPage({ viewport: { width: 1440, height: 1100 } })
    edit.setDefaultTimeout(15000)
    await edit.addInitScript(([l, t]) => { localStorage.setItem('lang', l); localStorage.setItem('sidebar-collapsed', 'false'); localStorage.setItem('filaman-theme-cache', t) }, [lang, theme])
    await edit.route(/\/(?:api\/|auth\/me$)/, async route => {
      const url = new URL(route.request().url()); const path = url.pathname
      if (path.endsWith('/events/stream')) return route.fulfill({ status: 204 })
      if (path.endsWith('/spool-profile-image')) return route.fulfill({ contentType: 'image/svg+xml', body: photo })
      if (path.endsWith('/me/preferences/sidebar')) return route.fulfill({ json: { sidebar: null, theme, expanded: true } })
      let json = []
      if (path.endsWith('/me')) json = { id: 1, email: 'fixture@example.invalid', language: lang, is_superadmin: true, permissions: [], roles: [] }
      else if (path.endsWith('/public-info')) json = { currency: 'EUR', filament_lookup_source: 'filamandb' }
      else if (path === '/api/v1/filamentdb/status') json = { active: true }
      else if (path.endsWith('/manufacturers')) json = { items: manufacturers, total: 2 }
      else if (path.endsWith('/types')) json = ['ABS', 'PLA', 'PETG']
      else if (path.endsWith('/colors')) json = { items: colors, total: 2 }
      else if (path.endsWith('/filamentdb/filaments')) json = { items: catalog, total: 3 }
      else if (path.endsWith('/spool-profiles')) json = { items: profiles, total: 1 }
      else if (path.includes('/filaments/10')) json = filament
      await route.fulfill({ json })
    })
    await edit.goto(new URL('/filaments/10?edit=1', baseUrl).href, { waitUntil: 'domcontentloaded' })
    await edit.waitForFunction(() => document.querySelector('#designation')?.value === 'PLA Basic')
    await edit.locator('#fil-fdb-section .fdb-lookup-input').waitFor()
    await edit.waitForTimeout(400)
    assert.equal(await edit.locator('.filament-step-num').first().isVisible(), false, 'edit: no step numbers')
    await edit.screenshot({ path: `${outDir}/filament-fdb-${theme}-edit.png` })
    await edit.close()
  }
} finally { await browser.close() }
