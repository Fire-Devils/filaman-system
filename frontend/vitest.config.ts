/// <reference types="vitest/config" />
import { getViteConfig } from 'astro/config'

// Node >= 25 ships a global localStorage that shadows happy-dom's in DOM tests.
const nodeMajor = Number(process.versions.node.split('.')[0])
const execArgv = nodeMajor >= 22 ? ['--no-experimental-webstorage'] : []

export default getViteConfig({
  // happy-dom tests run in Vite's client environment, where Astro 6+ compiles components to empty
  // modules. Treat it as a server so tests can render the shared shells with the Container API.
  environments: { client: { consumer: 'server' } },
  test: {
    execArgv,
    setupFiles: ['./tests/setup/happy-dom.ts'],
    // happy-dom 21 no longer loads frames and stylesheets by default; the tests rely on it.
    environmentOptions: {
      happyDOM: { settings: { enableIframePageLoading: true, enableCSSFileLoading: true } },
    },
  },
})
