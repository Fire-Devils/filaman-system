import { readdirSync, readFileSync, writeFileSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

// Cloudflare Rocket Loader rewrites script types and defers them, which breaks
// the Astro ClientRouter page switches. data-cfasync="false" opts a script out.
// It is added after the build because attributes in .astro files would make
// Astro treat the scripts as is:inline. It must be the first attribute (before src).

const SCRIPT_RE = /<script((?:"[^"]*"|'[^']*'|[^>"'])*)>([\s\S]*?)<\/script\s*>/gi;

export function protectScripts(html) {
  return html.replace(SCRIPT_RE, (match, attrs, body) => {
    if (/(^|\s)data-cfasync\s*=/i.test(attrs)) return match;
    return `<script data-cfasync="false"${attrs}>${body}</script>`;
  });
}

export function protectBuiltHtml(dir) {
  const root = typeof dir === 'string' && dir.startsWith('file:') ? fileURLToPath(dir)
    : dir instanceof URL ? fileURLToPath(dir) : dir;
  const walk = (d) => {
    for (const name of readdirSync(d)) {
      const p = join(d, name);
      if (statSync(p).isDirectory()) walk(p);
      else if (/\.html$/i.test(name)) {
        const src = readFileSync(p, 'utf8');
        const out = protectScripts(src);
        if (out !== src) writeFileSync(p, out);
      }
    }
  };
  walk(root);
}
