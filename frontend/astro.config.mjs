import { defineConfig } from 'astro/config';
import node from '@astrojs/node';
import tailwindcss from '@tailwindcss/vite';
import { buildLabelSvg } from './scripts/build-label-svg.mjs';
import { protectBuiltHtml } from './scripts/protect-scripts.mjs';

const isStatic = process.env.BUILD_MODE === 'static';
const backendUrl = process.env.BACKEND_URL || 'http://localhost:8000';

export default defineConfig({
  prefetch: { prefetchAll: false },
  // Astro 7 defaults to JSX whitespace rules, which drop spaces between inline elements.
  compressHTML: true,
  integrations: [
    { name: 'label-svg-bundle', hooks: { 'astro:build:done': () => buildLabelSvg() } },
    { name: 'protect-scripts', hooks: { 'astro:build:done': ({ dir }) => protectBuiltHtml(dir) } },
  ],
  output: isStatic ? 'static' : 'server',
  adapter: isStatic ? undefined : node({
    mode: 'standalone',
  }),
  vite: {
    plugins: [tailwindcss()],
    server: {
      proxy: {
        '/auth': {
          target: backendUrl,
          changeOrigin: true,
          cookieDomainRewrite: {
            '*': '',
          },
        },
        '/api': {
          target: backendUrl,
          changeOrigin: true,
          cookieDomainRewrite: {
            '*': '',
          },
        },
        '/plugin-page': {
          target: backendUrl,
          changeOrigin: true,
        },
        '/plugins': {
          target: backendUrl,
          changeOrigin: true,
          ws: true,
        },
        '/spoolman': {
          target: backendUrl,
          changeOrigin: true,
        },
        '/mcp': {
          target: backendUrl,
          changeOrigin: true,
        },
      },
    },
  },
});
