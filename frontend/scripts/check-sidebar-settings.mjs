import assert from 'node:assert/strict'
import { chromium } from 'playwright-core'

const browser = await chromium.launch({ executablePath: process.env.CHROME_EXECUTABLE_PATH, headless: true })
const origin = new URL(process.argv[2] || 'http://127.0.0.1:4321').origin
const installed = ['Moonraker', 'Bambuddy', 'Swatch'].map(name => ({
  plugin_key: name.toLowerCase(), name, page_url: '/plugin-page/' + name.toLowerCase(),
}))
let plugins = [...installed]
let admin = true
let language = 'en'
let failSave = false
let versionCheck
let account = {
  sidebar: {
    navigation: [{ id: '/manufacturers', shown: true }, { id: 'plugin/swatch', shown: true }, { id: '/admin', shown: true }],
    plugins: [{ id: 'moonraker', shown: true, pinned: false }],
    remember: true, compact: false, hover: true, showColorMode: true,
  },
  theme: 'light', expanded: false, layout: null, group_expanded: {},
}

try {
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } })
  await context.route('https://fonts.googleapis.com/**', route => route.abort())
  await context.route(origin + '/plugin-page/**', route => route.fulfill({
    contentType: 'text/html', body: '<h1>Plugin fixture</h1>',
  }))
  await context.route(/\/(api|auth)\//, async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path.endsWith('/me/preferences/sidebar-layout')) {
      if (request.method() === 'GET') return route.fulfill({ json: account })
      const data = request.postDataJSON()
      if (failSave) {
        failSave = false
        return route.fulfill({ status: 503 })
      }
      try {
        if ('expected_layout' in data) assert.deepEqual(data.expected_layout, account.layout)
        if ('expected_sidebar' in data) assert.deepEqual(data.expected_sidebar, account.sidebar)
        for (const [id, value] of Object.entries(data.expected_group_expanded ?? {})) {
          assert.equal(account.group_expanded[id] ?? null, value)
        }
      } catch {
        return route.fulfill({ status: 409 })
      }
      const layout = data.layout ?? account.layout
      const expanded = { ...account.group_expanded, ...data.group_expanded }
      account = {
        ...account, theme: data.theme ?? account.theme, expanded: data.expanded ?? account.expanded, layout,
        group_expanded: Object.fromEntries((layout?.rows ?? [])
          .filter(row => row.kind === 'group' && row.caret && row.remember && typeof expanded[row.id] === 'boolean')
          .map(row => [row.id, expanded[row.id]])),
      }
      return route.fulfill({ json: account })
    }
    if (path.endsWith('/me')) return route.fulfill({
      json: { id: 1, email: 'review@example.test', display_name: 'Review', roles: [], permissions: [], language, is_superadmin: admin },
      headers: { 'X-Filaman-Theme': account.theme },
    })
    if (path.endsWith('/plugin-nav')) return route.fulfill({ json: plugins })
    if (path.endsWith('/admin/system/version-check') && versionCheck) return route.fulfill({ json: await versionCheck })
    if (path.endsWith('/public-info')) return route.fulfill({ json: { login_enabled: false } })
    return route.fulfill({ json: [] })
  })
  const page = await context.newPage()
  page.setDefaultTimeout(6000)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  const editor = page.locator('#sidebar-navigation-order')
  const status = page.locator('#sidebar-settings-status')
  const saveButton = page.getByRole('button', { name: 'Save', exact: true })
  const undo = page.locator('#sidebar-revert')
  const defaults = page.locator('#sidebar-reset')
  const nav = page.locator('#sidebar-nav')
  const row = id => editor.locator('li[data-id="' + id + '"]')
  const group = editor.locator('[data-kind="group"]').filter({ has: page.getByRole('button', { name: 'Print workflow', exact: true }) })
  const headerMode = section => section.getByRole('combobox', { name: 'Header', exact: true })
  const ids = locator => locator.evaluateAll(rows => rows.map(row => row.dataset.id))
  const members = locator => ids(locator.locator('.sidebar-editor-members > li'))
  const caret = nav.getByRole('button', { name: 'Print workflow', exact: true })
  const dialog = page.getByRole('dialog', { name: 'Sidebar settings changed' })
  const editorRow = id => row(id).locator(':scope > .sidebar-settings-row')
  async function dragLink(id, targetId, offset = .6, checkMarker) {
    const grip = editorRow(id).locator('.sidebar-reorder')
    const target = editorRow(targetId)
    await grip.evaluate(node => node.scrollIntoView({ block: 'center', behavior: 'instant' }))
    const from = await grip.boundingBox()
    await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2)
    await page.mouse.down()
    await target.evaluate(node => node.scrollIntoView({ block: 'center', behavior: 'instant' }))
    const to = await target.boundingBox()
    await page.mouse.move(to.x + to.width / 2, to.y + to.height * offset, { steps: 5 })
    await checkMarker?.()
    await page.mouse.up()
  }
  async function load() {
    await page.goto(origin + '/settings/sidebar')
    await page.locator('#sidebar-reset:enabled').waitFor()
    if (plugins.some(plugin => plugin.plugin_key === 'swatch')) {
      await editor.locator('[data-id="plugin/swatch"]').waitFor({ state: 'attached' })
    }
  }
  async function save() {
    await saveButton.click()
    try {
      await status.filter({ hasText: /Saved$/ }).waitFor()
    } catch (error) {
      throw new Error('Sidebar save status: ' + await status.innerText() + '. Page errors: ' + errors.join(', '), { cause: error })
    }
  }
  const focusPage = () => page.evaluate(() => window.dispatchEvent(new Event('focus')))
  const collapse = async () => { await caret.focus(); await caret.press('Enter') }
  async function screenshot(name) {
    if (process.env.SIDEBAR_SCREENSHOTS) await page.screenshot({
      path: process.env.SIDEBAR_SCREENSHOTS + '/' + name + '.png', animations: 'disabled',
      style: 'astro-dev-toolbar { display: none !important; }',
    })
  }

  const originalAccount = account
  account = { ...originalAccount, sidebar: null, expanded: null }
  await load()
  const autoSpacing = page.getByRole('radio', { name: 'Auto', exact: true })
  const dashboardHeight = () => editorRow('/').evaluate(node => node.getBoundingClientRect().height)
  assert.equal(await autoSpacing.isChecked(), true)
  await page.getByRole('radio', { name: 'Comfortable' }).check()
  const comfortableHeight = await dashboardHeight()
  await page.getByRole('radio', { name: 'Compact' }).check()
  assert.ok(await dashboardHeight() < comfortableHeight, 'Compact spacing reduces editor row height')
  await autoSpacing.check()
  assert.equal(await editor.evaluate(node => node.closest('form').hasAttribute('data-compact')
    === document.querySelector('#sidebar-nav').classList.contains('sidebar-nav-compact')), true)

  assert.equal(await saveButton.isDisabled(), true)
  await page.getByRole('radio', { name: 'Compact' }).check()
  await undo.click()
  assert.equal(await autoSpacing.isChecked(), true)
  account = originalAccount

  plugins = installed.filter(plugin => plugin.plugin_key === 'moonraker')
  await load()
  await nav.getByRole('link', { name: 'Moonraker', exact: true }).waitFor({ timeout: 1500 })
  await page.getByRole('radio', { name: 'Compact' }).check()
  await save()
  await load()
  await nav.getByRole('link', { name: 'Moonraker', exact: true }).waitFor()
  account = originalAccount
  plugins = [...installed]

  await load()
  assert.equal(await page.locator('html').getAttribute('data-theme'), 'light')
  const themePicker = editorRow('sidebar-color-mode').getByRole('group', { name: 'Color mode' })
  assert.deepEqual(await themePicker.getByRole('button').allTextContents(), ['Default', 'Light', 'Dark'])
  await themePicker.getByRole('button', { name: 'Dark' }).click()
  await themePicker.getByRole('button', { name: 'Dark' }).and(themePicker.locator('[aria-pressed="true"]:not([aria-disabled])')).waitFor()
  assert.equal(await nav.locator('#sidebar-color-mode [data-theme="dark"]').getAttribute('aria-pressed'), 'true')
  await themePicker.getByRole('button', { name: 'Light' }).click()
  await themePicker.getByRole('button', { name: 'Light' }).and(themePicker.locator('[aria-pressed="true"]:not([aria-disabled])')).waitFor()
  const profilePreview = editorRow('sidebar-profile').getByRole('group', { name: 'Profile' })
  await profilePreview.getByText('Review', { exact: true }).waitFor()
  assert.equal(await profilePreview.getByRole('button').count(), 0)
  assert.equal(await profilePreview.getByRole('link').count(), 0)
  assert.equal((await ids(editor.locator(':scope > li')))[0], '/manufacturers')
  assert.equal(await row('plugin/swatch').getAttribute('data-parent'), null)
  const pinMoonraker = page.getByRole('button', { name: 'Pin Moonraker', exact: true })
  assert.equal(await pinMoonraker.count(), 1, 'Pinning uses a row toggle button')
  assert.equal(await pinMoonraker.getAttribute('aria-pressed'), 'false')
  assert.equal(await nav.getByRole('link', { name: 'Moonraker' }).isVisible(), false)
  await nav.getByRole('button', { name: 'Plugins', exact: true }).click()
  await nav.getByRole('link', { name: 'Moonraker' }).waitFor()
  assert.equal(await nav.locator('[data-sidebar-group] hr').count(), 0, 'Dividers use only the standalone rows')

  await page.getByRole('button', { name: 'Add header' }).click()
  await page.getByRole('button', { name: 'Add header' }).click()
  assert.equal(await editor.getByRole('button', { name: 'New group', exact: true }).count(), 1)
  await editor.locator(':scope > li').first().getByRole('textbox', { name: 'Header name' }).press('Escape')
  assert.equal(await editor.locator(':scope > li').first().getByRole('button', { name: 'New group 2', exact: true }).count(), 1)
  assert.equal(await editorRow('/spools').locator('.sidebar-reorder + [data-action="shown"]').count(), 1)
  assert.equal(await editorRow('/spools').getByRole('combobox').count(), 0)
  await undo.click()
  await page.getByRole('button', { name: 'Add header' }).click()
  const name = page.getByRole('textbox', { name: 'Header name' })
  await name.fill('Print workflow')
  await name.press('Tab')
  const groupId = await group.getAttribute('data-id')
  const sidebarGroup = nav.locator('[id="' + groupId + '"]')
  const groupTitle = sidebarGroup.locator(':scope > .sidebar-plugin-label').filter({ hasText: 'Print workflow' })
  assert.equal(await groupTitle.isVisible(), true, 'An empty custom header appears immediately')
  assert.equal(await group.getByRole('button', { name: 'Show Print workflow', exact: true }).getAttribute('aria-pressed'), 'true')
  assert.equal(await group.getByRole('button', { name: 'Reorder Print workflow' }).count(), 1)
  const pencil = group.getByRole('button', { name: 'Rename Print workflow', exact: true })
  assert.equal(await pencil.locator('use').getAttribute('href'), '/icons.svg?v=4#icon-edit')
  await pencil.click()
  await name.fill('Canceled name')
  await name.press('Escape')
  assert.equal(await pencil.evaluate(button => button === document.activeElement), true)
  assert.equal(await group.getByRole('textbox', { name: 'Header name' }).count(), 0)
  await page.getByRole('button', { name: 'Add divider' }).click()
  assert.equal(await editor.locator('[data-kind="divider"]').count(), 1)
  assert.equal(await editor.locator(':scope > li').first().getByRole('separator', { name: 'Divider' }).isVisible(), true)
  const dividerDelete = editor.getByRole('button', { name: 'Remove Divider', exact: true })
  assert.ok(await dividerDelete.evaluate(button => {
    const theme = getComputedStyle(button)
    return button.classList.contains('fm-row-action-danger')
      && button.querySelector('use').getAttribute('href').endsWith('#icon-trash')
      && theme.color !== getComputedStyle(button.parentElement).color
  }))
  const separator = nav.locator(':scope > hr.fm-divider')
  assert.equal(await separator.isVisible(), true)
  const separatorId = await editor.locator(':scope > [data-kind="divider"]').getAttribute('data-id')
  await dragLink(separatorId, groupId)
  assert.equal(await row(separatorId).getAttribute('data-parent'), groupId)
  assert.deepEqual(await members(group), [separatorId])
  assert.equal(await sidebarGroup.locator(':scope > .sidebar-pinned-plugins > hr').isVisible(), true)
  await editorRow(separatorId).getByRole('button', { name: 'Move up', exact: true }).press('Enter')
  assert.equal(await row(separatorId).getAttribute('data-parent'), null)
  assert.equal(await separator.isVisible(), true)
  assert.equal(await editorRow(groupId).locator('.sidebar-editor-gear > use').getAttribute('href'), '/icons.svg?v=4#icon-settings')
  assert.equal(await group.locator('.sidebar-editor-content > select').count(), 1)
  assert.equal(await headerMode(group).isVisible(), true)
  for (const [id, label] of [['plugin-nav', 'Plugins'], ['admin-nav', 'Admin']]) {
    const options = row(id).getByRole('button', { name: label, exact: true })
    const title = headerMode(row(id))
    const wasClosed = await options.getAttribute('aria-expanded') === 'false'
    if (wasClosed) await options.click()
    const beforeTitle = await title.inputValue()
    await title.selectOption('hidden')
    assert.equal(await nav.locator('#' + id + ' > .sidebar-plugin-label').isVisible(), false)
    assert.equal(await separator.isVisible(), true)
    await title.selectOption(beforeTitle)
    if (wasClosed) await options.click()
  }
  const header = headerMode(group)
  await header.selectOption('hidden')
  assert.equal(await groupTitle.isVisible(), false)
  assert.equal(await separator.isVisible(), true)
  await dragLink('/spools', groupId)
  await editorRow('/spools').getByRole('button', { name: 'Move up', exact: true }).press('Enter')
  assert.equal(await row('/spools').getAttribute('data-parent'), null)
  await editorRow('/spools').getByRole('button', { name: 'Move down', exact: true }).press('Enter')
  assert.equal(await row('/spools').getAttribute('data-parent'), groupId)
  await dragLink('plugin/moonraker', '/spools')
  const moonrakerShow = editorRow('plugin/moonraker').getByRole('button', { name: 'Show Moonraker' })
  const moonrakerColor = () => editorRow('plugin/moonraker').locator('.sidebar-item-label').evaluate(label => getComputedStyle(label).color)
  const visibleColor = await moonrakerColor()
  await moonrakerShow.click()
  assert.notEqual(await moonrakerColor(), visibleColor)
  assert.equal(await moonrakerShow.getAttribute('aria-pressed'), 'false')
  await moonrakerShow.click()
  assert.equal(await sidebarGroup.getByRole('link', { name: 'Moonraker' }).isVisible(), true)
  assert.equal(await groupTitle.isVisible(), false)
  await header.selectOption('title')
  assert.equal(await groupTitle.isVisible(), true)
  await row('admin-nav').getByRole('button', { name: 'Admin', exact: true }).click()
  await dragLink('/admin', 'plugin/moonraker')
  assert.deepEqual(await members(group), ['/spools', 'plugin/moonraker', '/admin'])
  const original = await ids(editor.locator(':scope > li'))
  const moveGroupUp = group.locator(':scope > .sidebar-settings-row').getByRole('button', { name: 'Move up' })
  await moveGroupUp.click()
  assert.equal((await ids(editor.locator(':scope > li'))).indexOf(groupId), original.indexOf(groupId) - 1)
  assert.deepEqual(await members(group), ['/spools', 'plugin/moonraker', '/admin'])
  const divider = editor.locator('[data-kind="divider"] > .sidebar-settings-row')
  await divider.evaluate(row => row.scrollIntoView({ block: 'center', behavior: 'instant' }))
  const handle = await group.getByRole('button', { name: 'Reorder Print workflow' }).boundingBox()
  const target = await divider.boundingBox()
  await page.mouse.move(handle.x + handle.width / 2, handle.y + handle.height / 2)
  await page.mouse.down()
  await page.mouse.move(target.x + target.width / 2, target.y + target.height - 4, { steps: 5 })
  await page.mouse.up()
  const dropped = await ids(editor.locator(':scope > li'))
  const dividerId = await divider.evaluate(row => row.parentElement.dataset.id)
  assert.equal(dropped.indexOf(groupId), dropped.indexOf(dividerId) + 1)
  assert.deepEqual(await members(group), ['/spools', 'plugin/moonraker', '/admin'])
  await header.selectOption('collapsible')
  for (const label of ['Preview on hover', 'Remember expanded']) {
    await group.getByRole('checkbox', { name: label, exact: true }).check()
  }
  const pinSpools = group.getByRole('button', { name: 'Pin Spools', exact: true })
  await pinSpools.press('Space')
  assert.equal(await pinSpools.getAttribute('aria-pressed'), 'true')
  await collapse()
  assert.equal(await caret.getAttribute('aria-expanded'), 'false')
  assert.equal(await nav.getByRole('link', { name: 'Spools', exact: true }).isVisible(), true)
  const moonraker = nav.getByRole('link', { name: 'Moonraker', exact: true })
  assert.equal(await moonraker.isVisible(), false)
  await caret.hover()
  await moonraker.waitFor()
  assert.equal(await caret.getAttribute('aria-expanded'), 'true')
  assert.notEqual(account.group_expanded[groupId], true)
  await caret.press('Escape')
  await moonraker.waitFor({ state: 'hidden' })
  assert.equal(await caret.getAttribute('aria-expanded'), 'false')
  await save()
  assert.equal(account.group_expanded[groupId], false)

  await header.selectOption('hidden')
  assert.equal(await group.getByRole('checkbox', { name: 'Remember expanded' }).count(), 0)
  await save()
  await load()
  assert.equal(await caret.isVisible(), false)
  assert.equal(await groupTitle.isVisible(), false)
  assert.equal(await separator.isVisible(), true)
  assert.equal(await moonraker.isVisible(), true)
  await group.getByRole('button', { name: 'Print workflow', exact: true }).click()
  await header.selectOption('collapsible')
  await save()

  await load()
  assert.equal(await caret.getAttribute('aria-expanded'), 'false')
  await page.getByRole('radio', { name: 'Compact' }).check()
  await collapse()
  assert.equal(await caret.getAttribute('aria-expanded'), 'true')
  await undo.click()
  assert.equal(await caret.getAttribute('aria-expanded'), 'false')
  assert.equal(account.group_expanded[groupId], false)
  await page.getByRole('radio', { name: 'Compact' }).check()
  await collapse()
  await page.getByRole('radio', { name: 'Comfortable' }).check()
  assert.equal(await saveButton.isEnabled(), true, 'A remembered caret change keeps the draft dirty on its own')
  await save()
  assert.equal(account.group_expanded[groupId], true)
  await undo.click()
  assert.equal(await caret.getAttribute('aria-expanded'), 'false')
  await save()
  assert.equal(account.group_expanded[groupId], false)
  await group.getByRole('button', { name: 'Print workflow', exact: true }).click()
  const longName = 'X'.repeat(80)
  await pencil.click()
  await name.fill(longName)
  // Plugin discovery redraws while the editor still has an active name field.
  plugins = installed.filter(item => item.plugin_key !== 'swatch')
  await focusPage()
  await row('plugin/swatch').waitFor({ state: 'detached' })
  assert.equal(await name.inputValue(), longName)
  assert.equal(await name.evaluate(field => field === document.activeElement), true)
  await name.press('Tab')
  assert.equal(await editorRow(groupId).getByRole('button', { name: longName, exact: true }).isVisible(), true)
  const longHeading = await nav.getByRole('button', { name: longName, exact: true }).boundingBox()
  const sidebar = await page.locator('#sidebar-content').boundingBox()
  assert.ok(longHeading.x + longHeading.width <= sidebar.x + sidebar.width)
  const renamedPencil = editorRow(groupId).locator('[data-action="rename"]')
  assert.equal(await renamedPencil.getAttribute('aria-label'), 'Rename ' + longName)
  await renamedPencil.click()
  await name.fill('Print workflow')
  await name.press('Tab')
  plugins = [...installed]
  await focusPage()
  await row('plugin/swatch').waitFor({ state: 'attached' })
  await group.getByRole('button', { name: 'Print workflow', exact: true }).click()

  const other = await context.newPage()
  try {
    await other.goto(origin + '/plugin-view?p=moonraker')
    const otherCaret = other.locator('#sidebar-nav').getByRole('button', { name: 'Print workflow', exact: true })
    await otherCaret.and(other.locator('[aria-current="location"]')).waitFor()
    await collapse()
    await otherCaret.and(other.locator('[aria-expanded="true"]')).waitFor()
    await other.locator('#sidebar-nav').getByRole('link', { name: 'Moonraker', exact: true }).focus()
    await collapse()
    await otherCaret.and(other.locator('[aria-expanded="false"]')).waitFor()
    assert.equal(await otherCaret.evaluate(button => button === document.activeElement), true)
  } finally {
    await other.close()
  }
  await group.getByRole('button', { name: 'Print workflow', exact: true }).click()
  await header.selectOption('title')
  await header.selectOption('collapsible')
  assert.equal(await saveButton.isDisabled(), true)
  assert.equal(await caret.getAttribute('aria-expanded'), 'false')
  await row('admin-nav').getByRole('button', { name: 'Admin', exact: true }).click()
  await dragLink('plugin/bambuddy', 'admin-nav')
  await headerMode(row('admin-nav')).selectOption('collapsible')
  await row('admin-nav').getByRole('checkbox', { name: 'Remember expanded', exact: true }).check()
  failSave = true
  await saveButton.click()
  await status.filter({ hasText: 'Could not save' }).waitFor()
  assert.deepEqual(await members(row('admin-nav')), ['plugin/bambuddy'])
  account.layout = { ...account.layout, compact: true }
  await saveButton.click()
  await dialog.getByRole('button', { name: 'Cancel' }).click()
  assert.equal(await row('plugin/bambuddy').getAttribute('data-parent'), 'admin-nav')
  await saveButton.click()
  await dialog.getByRole('button', { name: 'Overwrite' }).click()
  await status.filter({ hasText: /Saved$/ }).waitFor()

  plugins = installed.filter(item => item.plugin_key !== 'moonraker')
  await focusPage()
  await row('plugin/moonraker').waitFor({ state: 'detached' })
  await page.getByRole('radio', { name: 'Compact' }).check()
  await save()
  assert.ok(account.layout.rows.find(item => item.id === groupId).links.some(item => item.id === 'plugin/moonraker'))
  plugins = [...installed]
  await focusPage()
  await row('plugin/moonraker').waitFor({ state: 'attached' })
  assert.equal(await row('plugin/moonraker').getAttribute('data-parent'), groupId)

  await caret.hover()
  await nav.getByRole('link', { name: 'Admin Panel', exact: true }).waitFor()
  admin = false
  await page.locator('.sidebar-settings-identity a').evaluate(link => link.click())
  await page.locator('main[data-panel="settings"][data-panel-authorized]').waitFor()
  assert.equal(await nav.locator('a[href="/admin"]').count(), 0)
  await load()
  assert.equal(await row('/admin').count(), 0)
  const adminGroup = row('admin-nav')
  await adminGroup.getByRole('button', { name: 'Admin', exact: true }).click()
  assert.deepEqual(await members(adminGroup), ['plugin/bambuddy'])
  await adminGroup.getByRole('button', { name: 'Admin', exact: true }).click()
  assert.equal(await editorRow('plugin/bambuddy').isVisible(), true, 'Group membership remains visible with settings closed')
  assert.equal(await nav.getByRole('link', { name: 'Bambuddy', exact: true }).isVisible(), true)
  await editorRow('plugin/bambuddy').getByRole('button', { name: 'Move down', exact: true }).press('Enter')
  assert.equal(await row('plugin/bambuddy').getAttribute('data-parent'), null)
  await undo.click()
  assert.equal(await nav.locator('a[href="/admin"]').count(), 0)
  await caret.hover()
  assert.equal(await nav.locator('a[href="/admin"]').count(), 0)
  admin = true
  for (const width of [1440, 320]) {
    await page.setViewportSize({ width, height: 1000 })
    for (const theme of ['brand', 'light', 'dark']) {
      account = { ...account, theme }
      await load()
      await group.getByRole('button', { name: 'Print workflow', exact: true }).click()
      assert.equal(await row('/admin').getAttribute('data-parent'), groupId)
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)
      const groupLabel = editorRow(groupId).locator('.sidebar-item-label')
      if (width === 320) assert.equal(await page.locator('.sidebar-density-short').isVisible(), true)
      const labelSize = await groupLabel.evaluate(node => [node.scrollWidth, node.clientWidth])
      assert.ok(labelSize[0] <= labelSize[1], 'The header fits at ' + width + 'px in ' + theme + ': ' + labelSize)
      if (process.env.SIDEBAR_SCREENSHOTS && theme === 'light') {
        await profilePreview.evaluate(element => element.scrollIntoView({ block: 'center' }))
        await screenshot('sidebar-account-' + width + '-light')
        await page.getByRole('button', { name: 'Add divider', exact: true }).click()
        const sectionDivider = await editor.locator(':scope > li').first().getAttribute('data-id')
        await dragLink(sectionDivider, groupId)
        assert.equal(await row(sectionDivider).getAttribute('data-parent'), groupId)
        await page.evaluate(() => window.scrollTo(0, 0))
        await screenshot('sidebar-grouped-divider-' + width + '-light')
        await editorRow(sectionDivider).getByRole('button', { name: 'Remove Divider', exact: true }).click()
        assert.equal(await row(sectionDivider).count(), 0)
      }
      await page.evaluate(() => window.scrollTo(0, 0))
      if (width === 320 && theme === 'dark') {
        await group.getByRole('button', { name: 'Print workflow', exact: true }).click()
        await moonrakerShow.click()
        await screenshot('sidebar-pr-phone')
        await moonrakerShow.click()
        await group.getByRole('button', { name: 'Print workflow', exact: true }).click()
      }
      await screenshot('sidebar-controls-' + width + '-' + theme)
      await group.scrollIntoViewIfNeeded()
      await screenshot('sidebar-' + width + '-' + theme)
    }
  }
  await pencil.click()
  await name.fill(longName)
  await name.press('Enter')
  const longHeader = row(groupId).locator('[data-action="editor-expand"]')
  await longHeader.scrollIntoViewIfNeeded()
  assert.equal(await longHeader.locator(':scope > span').textContent(), longName)
  const longLabelSize = await longHeader.evaluate(label => [label.scrollWidth, label.clientWidth])
  assert.ok(longLabelSize[0] <= longLabelSize[1], 'The long title fits at phone width: ' + longLabelSize)
  await screenshot('sidebar-320-long-header')
  await editorRow(groupId).getByRole('button', { name: 'Rename ' + longName, exact: true }).click()
  await name.fill('Print workflow')
  await name.press('Tab')
  await moveGroupUp.focus()
  await moveGroupUp.press('Enter')
  assert.deepEqual(await members(group), ['/spools', 'plugin/moonraker', '/admin'])
  const moveGroupDown = group.locator(':scope > .sidebar-settings-row').getByRole('button', { name: 'Move down' })
  await moveGroupDown.scrollIntoViewIfNeeded()
  const touch = await page.context().newCDPSession(page)
  const bounds = await moveGroupDown.boundingBox()
  const x = bounds.x + bounds.width / 2
  const y = bounds.y + bounds.height / 2
  const beforeTouch = (await ids(editor.locator(':scope > li'))).indexOf(groupId)
  await touch.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] })
  await touch.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
  assert.equal((await ids(editor.locator(':scope > li'))).indexOf(groupId), beforeTouch + 1)
  await page.setViewportSize({ width: 320, height: 740 })
  await page.evaluate(() => window.scrollTo(0, 0))
  const drag = page.getByRole('button', { name: 'Reorder Dashboard', exact: true })
  await drag.evaluate(button => button.scrollIntoView({ block: 'center' }))
  const grip = await drag.boundingBox()
  const initialScroll = await page.evaluate(() => window.scrollY)
  const beforeDrag = await ids(editor.locator(':scope > li'))
  await page.mouse.move(grip.x + grip.width / 2, grip.y + grip.height / 2)
  await page.mouse.down()
  await page.mouse.move(grip.x + grip.width / 2, 720, { steps: 8 })
  assert.ok(await page.evaluate(before => window.scrollY > before, initialScroll))
  await page.keyboard.press('Escape')
  await page.mouse.up()
  assert.deepEqual(await ids(editor.locator(':scope > li')), beforeDrag)
  await page.setViewportSize({ width: 1440, height: 1000 })
  await group.getByRole('button', { name: 'Remove Print workflow', exact: true }).click()
  assert.equal(await row('/admin').getAttribute('data-parent'), null)
  assert.equal(await row('plugin/moonraker').getAttribute('data-parent'), null)
  await undo.click()
  assert.equal(await row('/admin').getAttribute('data-parent'), groupId)
  await defaults.click()
  assert.equal(await autoSpacing.isChecked(), true)
  assert.equal(await row(groupId).count(), 0)
  assert.equal(await separator.count(), 0)
  assert.ok(account.layout.rows.some(item => item.id === groupId), 'Defaults are only a draft before Save')
  await save()
  assert.equal(account.layout.compact, null)
  assert.equal(account.layout.rows.some(item => item.id.startsWith('group/') || item.kind === 'divider'), false)
  assert.equal(await row('plugin/moonraker').getAttribute('data-parent'), 'plugin-nav')
  await undo.click()
  assert.equal(await row(groupId).count(), 1)
  assert.equal(await separator.isVisible(), true)
  assert.equal(await saveButton.isEnabled(), true, 'Undo restores the layout from when the editor opened')
  assert.equal(await undo.isDisabled(), true, 'The opening layout is already visible')
  await save()
  await load()
  assert.equal(await row(groupId).count(), 1)
  assert.equal(await undo.isDisabled(), true, 'Opening the editor starts a new undo session')
  await defaults.click()
  await save()
  await page.setViewportSize({ width: 320, height: 1000 })
  for (const [lang, header, dividerLabel, title, up, resetLabel, undoLabel] of [
    ['en', 'Add header', 'Add divider', 'Header', 'Move up', 'Reset', 'Undo'],
    ['de', 'Überschrift hinzufügen', 'Trennlinie hinzufügen', 'Überschrift', 'Nach oben',
      'Zurücksetzen', 'Rückgängig'],
    ['fr', 'Ajouter un en-tête', 'Ajouter un séparateur', 'En-tête', 'Monter',
      'Réinitialiser', 'Annuler'],
    ['ru', 'Добавить заголовок', 'Добавить разделитель', 'Заголовок', 'Переместить вверх',
      'Сбросить', 'Отменить'],
    ['uk', 'Додати заголовок', 'Додати роздільник', 'Заголовок', 'Перемістити вгору',
      'Скинути', 'Скасувати'],
  ]) {
    language = lang
    await load()
    assert.equal(await page.getByRole('button', { name: resetLabel, exact: true }).isEnabled(), true)
    assert.equal(await page.getByRole('button', { name: undoLabel, exact: true }).isDisabled(), true)
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)
    const toolbarButtons = page.locator('.sidebar-settings-toolbar .fm-list-controls > button')
    assert.equal(await toolbarButtons.locator('svg').filter({ visible: true }).count(), 3, 'Toolbar icons stay visible in ' + lang)
    const actionTops = await toolbarButtons.evaluateAll(buttons => buttons.map(button => button.getBoundingClientRect().top))
    assert.equal(new Set(actionTops).size, 1, 'The short toolbar labels fit in one row in ' + lang)
    await screenshot('sidebar-reset-320-' + lang)
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%' })
    assert.equal(await toolbarButtons.evaluateAll(buttons => buttons.every(button => {
      const bounds = button.getBoundingClientRect()
      const label = Array.from(button.querySelectorAll('span')).find(span => span.getClientRects().length)
      const range = document.createRange()
      range.selectNodeContents(label)
      const textFits = Array.from(range.getClientRects()).every(text => text.left >= bounds.left && text.right <= bounds.right)
      return bounds.left >= 0 && bounds.right <= innerWidth && bounds.height >= 44
        && range.getClientRects().length === 1 && textFits
    })), true, 'Enlarged toolbar text stays visible and whole in ' + lang)
    await page.evaluate(() => { document.documentElement.style.fontSize = '' })
    const pluginMove = row('plugin/moonraker').getByRole('button', { name: up, exact: true })
    await row('plugin/moonraker').locator('button[data-action="shown"]').click()
    assert.equal(await pluginMove.getAttribute('title'), up)
    await page.getByRole('button', { name: header, exact: true }).click()
    await editor.locator('[data-id^="group/"]').getByRole('combobox', { name: title, exact: true }).selectOption('hidden')
    await page.getByRole('button', { name: dividerLabel, exact: true }).click()
    assert.equal(await separator.count(), 1)
  }

  language = 'en'
  const keyboardGroup = { kind: 'group', id: 'group/keyboard', label: 'Keyboard group', links: [] }
  const savedRows = account.layout.rows
  const pluginIndex = savedRows.findIndex(row => row.id === 'plugin-nav')
  account = { ...account, layout: { ...account.layout,
    rows: [...savedRows.slice(0, pluginIndex), keyboardGroup, ...savedRows.slice(pluginIndex)],
  } }
  await page.setViewportSize({ width: 320, height: 568 })
  await load()
  const keyboardMove = row('group/keyboard').getByRole('button', { name: 'Move down', exact: true })
  await keyboardMove.evaluate(button => button.scrollIntoView({ block: 'center' }))
  await keyboardMove.focus()
  await keyboardMove.press('Enter')
  assert.equal(await keyboardMove.evaluate(button => {
    const bounds = button.getBoundingClientRect()
    return document.activeElement === button
      && button.contains(document.elementFromPoint(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2))
  }), true, 'The moved group keeps visible keyboard focus')
  account = { ...account, layout: { ...account.layout, rows: savedRows } }
  await page.setViewportSize({ width: 1440, height: 1000 })
  await load()
  const adminOptions = row('admin-nav').getByRole('button', { name: 'Admin', exact: true })
  const showAdmin = row('/admin').locator('[data-action="shown"]')
  await adminOptions.click()
  await showAdmin.click()
  assert.equal(await showAdmin.getAttribute('aria-pressed'), 'false')
  await save()
  await page.evaluate(() => sessionStorage.removeItem('fm_version_check'))
  const updates = Promise.withResolvers()
  versionCheck = updates.promise
  try {
    await load()
    assert.equal(await nav.locator('a[href="/admin"]').count(), 0)
    updates.resolve({ update_available: false, latest_plugins: [{ update_available: true }] })
    await page.waitForFunction(() => Boolean(JSON.parse(sessionStorage.getItem('fm_version_check') ?? '{}').data?.latest_plugins))
  } finally {
    updates.resolve({})
  }
  await adminOptions.click()
  await showAdmin.click()
  const badge = nav.locator('#admin-update-badge')
  assert.equal(await badge.getAttribute('data-count'), '1', 'An update received while Admin is hidden appears when it is shown')
  assert.equal(await badge.isVisible(), true)

  account = { ...account, layout: { ...account.layout, compact: null } }
  await load()
  await page.getByRole('radio', { name: 'Compact' }).check()
  await save()
  const otherEditor = await context.newPage()
  try {
    await otherEditor.goto(origin + '/settings/sidebar')
    await otherEditor.locator('#sidebar-reset:enabled').waitFor()
    await otherEditor.getByRole('radio', { name: 'Comfortable' }).check()
    await otherEditor.locator('button[type="submit"]').click()
    await otherEditor.locator('#sidebar-settings-status').filter({ hasText: /Saved$/ }).waitFor()
    await focusPage()
    await page.getByRole('radio', { name: 'Comfortable' }).and(page.locator(':checked')).waitFor()
    await undo.click()
    assert.equal(await autoSpacing.isChecked(), true)
    await saveButton.click()
    await dialog.getByRole('button', { name: 'Cancel' }).click()
    assert.equal(account.layout.compact, false, 'Cancel leaves the newer save from the other tab intact')
    await saveButton.click()
    await dialog.getByRole('button', { name: 'Overwrite' }).click()
    await status.filter({ hasText: /Saved$/ }).waitFor()
    assert.equal(account.layout.compact, null)
  } finally {
    await otherEditor.close()
  }

  const pluginMembers = await members(row('plugin-nav'))
  assert.ok(pluginMembers.length > 0)
  await dragLink('admin-nav', 'plugin-nav', .8, async () => {
    assert.equal(await row('plugin-nav').evaluate(section =>
      section.dataset.dropTarget === 'after' && getComputedStyle(section, '::after').bottom === '0px'
      && getComputedStyle(section, '::after').height === '2px'
      && getComputedStyle(section.firstElementChild, '::after').content === 'none'), true,
    'The whole-section drop marker is anchored to the bottom of the group')
  })
  const sectionOrder = await ids(editor.locator(':scope > li'))
  assert.equal(sectionOrder.indexOf('admin-nav'), sectionOrder.indexOf('plugin-nav') + 1)
  assert.deepEqual(await members(row('plugin-nav')), pluginMembers)
  assert.deepEqual(errors, [])
  console.log('Sidebar settings passed in one list, including group movement, permission changes, conflicts, and narrow layouts.')
} finally {
  await browser.close()
}
