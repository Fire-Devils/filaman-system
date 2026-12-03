/**
 * Safe Markdown for news texts. Everything is HTML-escaped first, then only paragraphs,
 * line breaks, **bold**, *italic*, `code`, "-" lists and [links](url) are turned into tags.
 * Links: https:// (new tab, noopener noreferrer) or a path starting with a single "/" (same tab).
 * Anything else stays plain text.
 */

const ESCAPES: Record<string, string> = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }

export function escapeHtml(value: string): string {
  return value.replace(/[&<>"']/g, ch => ESCAPES[ch])
}

/** Link target check on the raw (unescaped) URL. */
export function isSafeNewsLink(url: string): boolean {
  if (url.length > 2048 || /[\s\\\u0000-\u001f]/.test(url)) return false
  if (url.startsWith('https://')) return url.length > 'https://'.length
  return url.startsWith('/') && !url.startsWith('//')
}

function emphasis(text: string): string {
  return text
    .replace(/\*\*(?=\S)(.+?)(?<=\S)\*\*/g, '<strong>$1</strong>')
    .replace(/\*(?=\S)(.+?)(?<=\S)\*/g, '<em>$1</em>')
}

function inline(escaped: string): string {
  const stash: string[] = []
  const keep = (html: string) => `\u0000${stash.push(html) - 1}\u0000`
  let text = escaped.replace(/`([^`\n]+)`/g, (_m, code: string) => keep(`<code>${code}</code>`))
  text = text.replace(/\[([^\]\n]+)\]\(([^)\s]+)\)/g, (match: string, label: string, href: string) => {
    const raw = href.replace(/&amp;/g, '&')
    if (!isSafeNewsLink(raw)) return match
    const external = raw.startsWith('https://')
    return keep(`<a href="${href}"${external ? ' target="_blank" rel="noopener noreferrer"' : ''}>${emphasis(label)}</a>`)
  })
  text = emphasis(text)
  while (/\u0000\d+\u0000/.test(text)) text = text.replace(/\u0000(\d+)\u0000/g, (_m, index: string) => stash[Number(index)])
  return text
}

export function renderNewsMarkdown(source: string): string {
  const text = escapeHtml(String(source ?? '').replace(/\u0000/g, '').replace(/\r\n?/g, '\n')).trim()
  if (!text) return ''
  const html: string[] = []
  for (const block of text.split(/\n{2,}/)) {
    let paragraph: string[] = []
    let list: string[] = []
    const flushParagraph = () => { if (paragraph.length) html.push(`<p>${paragraph.map(inline).join('<br>')}</p>`); paragraph = [] }
    const flushList = () => { if (list.length) html.push(`<ul>${list.map(item => `<li>${inline(item)}</li>`).join('')}</ul>`); list = [] }
    for (const line of block.split('\n')) {
      const item = /^\s*-\s+(.*\S)\s*$/.exec(line)
      if (item) { flushParagraph(); list.push(item[1]) } else if (line.trim()) { flushList(); paragraph.push(line.trim()) }
    }
    flushParagraph()
    flushList()
  }
  return html.join('')
}
