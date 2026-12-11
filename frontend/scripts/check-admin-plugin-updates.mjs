import assert from 'node:assert/strict'
import { once } from 'node:events'
import { chromium } from 'playwright-core'

const origin = new URL(process.argv[2] || 'http://127.0.0.1:4321').origin
const browser = await chromium.launch({ executablePath: process.env.CHROME_EXECUTABLE_PATH, headless: true })

async function checkUpdate(olderFirst) {
  const releaseOlderStatus = Promise.withResolvers()
  const releaseCurrentStatus = Promise.withResolvers()
  const requests = new EventTarget()
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } })
  try {
    let version = '1.0.0'
    let holdOverviewStatus = false
    let overviewRequests = 0
    const plugin = () => ({
      plugin_key: 'test_plugin', name: 'Test plugin', version, description: 'Test integration',
      plugin_type: 'integration', is_active: true, installed_by: 1,
    })
    const release = () => ({
      ...plugin(), version: '1.1.0', installed_version: version, is_installed: true,
      update_available: version === '1.0.0', is_compatible: true, publisher: 'Fixture', release_id: 'test',
      repository_url: 'https://github.com/fixture/test-plugin', download_url: 'https://example.test/test-plugin.zip',
    })
    await context.route('https://fonts.googleapis.com/**', route => route.abort())
    const overview = await context.newPage()
    const plugins = await context.newPage()
    await context.route(/\/(api|auth)\//, async route => {
      const path = new URL(route.request().url()).pathname
      if (path.endsWith('/me')) return route.fulfill({ json: {
        id: 1, email: 'preview@example.test', display_name: 'Preview', is_superadmin: true, roles: [], permissions: [], language: 'en',
      } })
      if (path.endsWith('/public-info')) return route.fulfill({ json: { login_enabled: false } })
      if (path.endsWith('/preferences/sidebar')) return route.fulfill({ json: { sidebar: null, theme: 'light', expanded: null } })
      if (path.endsWith('/version-check')) {
        const data = { installed_version: '3.8.0', latest_version: '3.8.0', update_available: false, latest_plugins: [release()], firmware_updates: [] }
        if (route.request().frame().page() === overview) {
          overviewRequests++
          if (holdOverviewStatus) {
            holdOverviewStatus = false
            data.latest_plugins.push({ update_available: true })
            requests.dispatchEvent(new Event('older-status'))
            await releaseOlderStatus.promise
          } else if (!data.latest_plugins[0].update_available && olderFirst) {
            requests.dispatchEvent(new Event('current-status'))
            await releaseCurrentStatus.promise
          }
        }
        return route.fulfill({ json: data })
      }
      if (path.endsWith('/plugins/available')) return route.fulfill({ json: [release()] })
      if (path.endsWith('/plugins/install-from-registry')) {
        assert.equal(route.request().postDataJSON().update_only, true)
        version = '1.1.0'
        return route.fulfill({ json: { plugin: plugin() } })
      }
      if (path.endsWith('/system/plugins')) return route.fulfill({ json: [plugin()] })
      if (path.endsWith('/print-requests/pending')) return route.fulfill({ json: null })
      return route.fulfill({ json: [] })
    })

    const checkStatus = count => overview.waitForFunction(count => {
      const badge = document.querySelector('#admin-update-badge')
      return badge?.dataset.count === count && badge.hidden === (count === '0')
        && document.querySelector('#plugin-update-count')?.textContent === count
    }, count, { timeout: 5000 })

    await overview.goto(origin + '/admin')
    await checkStatus('1')
    const initialOverviewRequests = overviewRequests
    await plugins.goto(origin + '/admin/system')
    await plugins.locator('.btn-update[data-key="test_plugin"]').waitFor()

    holdOverviewStatus = true
    const olderStatusStarted = once(requests, 'older-status', { signal: AbortSignal.timeout(5000) })
    // Start an older status request before the real update broadcasts from this tab.
    await plugins.evaluate(() => localStorage.setItem('filaman:plugin-nav-changed', JSON.stringify({ revision: 'earlier' })))
    await olderStatusStarted
    const currentStatusStarted = olderFirst && once(requests, 'current-status', { signal: AbortSignal.timeout(5000) })
    await plugins.locator('.btn-update[data-key="test_plugin"]').click()
    await plugins.locator('#fm-confirm-overlay[open] #fm-confirm-ok').click()
    if (currentStatusStarted) await currentStatusStarted
    else await checkStatus('0')
    assert.equal(initialOverviewRequests, 1, 'the overview and sidebar share a version check')

    const pendingResponse = overview.waitForResponse(async response => response.url().endsWith('/version-check')
      && (await response.json()).latest_plugins[0].update_available)
    releaseOlderStatus.resolve()
    await pendingResponse
    await overview.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    if (olderFirst) await checkStatus('1')
    releaseCurrentStatus.resolve()
    await checkStatus('0')

    await overview.reload()
    await checkStatus('0')
  } finally {
    releaseOlderStatus.resolve()
    releaseCurrentStatus.resolve()
    await context.close()
  }
}

try {
  await checkUpdate(false)
  await checkUpdate(true)
  console.log('Admin notices share one check, clear across tabs, and ignore older responses in either order.')
} finally {
  await browser.close()
}
