/**
 * Identische Kopie in FilaMan und FilaMan-DB halten.
 *
 * Safe, CommonMark-like Markdown for news texts (contract: docs/news.md).
 * Everything is HTML-escaped FIRST, then only the supported constructs are turned into tags:
 * - inline: *em* / _em_, **strong** / __strong__, ***both***, ~~strike~~, `code`, [text](url),
 *   bare https:// URLs, backslash escapes; underscores inside words (snake_case) stay text
 * - blocks: # to ### headings (rendered as h3 to h5), paragraphs with <br> line breaks, "-", "*", "+"
 *   and "1." lists (one nested level by indentation), > quotes, ``` code blocks, horizontal rules
 * - images ![alt](url) become plain links with the alt text (nothing is ever loaded)
 * Links: https:// (new tab, noopener noreferrer) or a path starting with a single "/" (same tab).
 * Anything else stays plain text. No raw HTML, no attributes from user input except the checked href.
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

// Underscore emphasis must not start or end inside a word (snake_case_name stays text).
const WORD = '\\p{L}\\p{N}_'
const EMPHASIS: Array<[RegExp, string]> = [
  [/\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*/gu, '<strong><em>$1</em></strong>'],
  [new RegExp(`(?<![${WORD}])___(?=\\S)(.+?)(?<=\\S)___(?![${WORD}])`, 'gu'), '<strong><em>$1</em></strong>'],
  [/\*\*(?=\S)(.+?)(?<=\S)\*\*/gu, '<strong>$1</strong>'],
  [new RegExp(`(?<![${WORD}])__(?=\\S)(.+?)(?<=\\S)__(?![${WORD}])`, 'gu'), '<strong>$1</strong>'],
  [/\*(?=\S)(.+?)(?<=\S)\*/gu, '<em>$1</em>'],
  [new RegExp(`(?<![${WORD}])_(?=\\S)(.+?)(?<=\\S)_(?![${WORD}])`, 'gu'), '<em>$1</em>'],
  [/~~(?=\S)(.+?)(?<=\S)~~/gu, '<del>$1</del>'],
]

function emphasis(text: string): string {
  return EMPHASIS.reduce((acc, [re, html]) => acc.replace(re, html), text)
}

function linkHtml(href: string, label: string): string {
  const external = href.startsWith('https://')
  return `<a href="${href}"${external ? ' target="_blank" rel="noopener noreferrer"' : ''}>${emphasis(label)}</a>`
}

const count = (text: string, ch: string) => text.split(ch).length - 1

/** Inline formatting of ALREADY ESCAPED text. */
function inline(escaped: string): string {
  const stash: string[] = []
  const keep = (html: string) => `\u0000${stash.push(html) - 1}\u0000`
  // Escapes and code spans in one left-to-right pass, so "\`" is never a code delimiter.
  let text = escaped.replace(
    /\\([\\`*_{}[\]()#+\-.!~|])|\\(&(?:lt|gt|amp|quot|#39);)|``([^\n]+?)``(?!`)|`([^`\n]+)`/g,
    (_m, ch?: string, entity?: string, code2?: string, code1?: string) =>
      ch !== undefined ? keep(ch) : entity !== undefined ? keep(entity) : keep(`<code>${code2 ?? code1}</code>`),
  )
  const link = (match: string, label: string, href: string) => {
    if (!isSafeNewsLink(href.replace(/&amp;/g, '&'))) return match
    return keep(linkHtml(href, label))
  }
  // Images never load: they become a normal link with the alt text.
  text = text.replace(/!\[([^\]\n]*)\]\(([^)\s]+)\)/g, (m: string, alt: string, href: string) => link(m, alt || href, href))
  text = text.replace(/\[([^\]\n]+)\]\(([^)\s]+)\)/g, link)
  // Bare https:// URLs (stop at escaped quotes/angle brackets, drop trailing punctuation).
  text = text.replace(/https:\/\/(?:(?!&(?:lt|gt|quot|#39);)[^\s\u0000])+/g, (match: string) => {
    let end = match.length
    for (;;) {
      const head = match.slice(0, end)
      const last = head[end - 1]
      if (last === ';' && /&[a-z#0-9]+;$/i.test(head)) break
      if ((last && '.,;:!?*_~'.includes(last)) || (last === ')' && count(head, '(') < count(head, ')'))) end--
      else break
    }
    const url = match.slice(0, end)
    if (!isSafeNewsLink(url.replace(/&amp;/g, '&'))) return match
    return keep(linkHtml(url, url)) + match.slice(end)
  })
  text = emphasis(text)
  while (/\u0000\d+\u0000/.test(text)) text = text.replace(/\u0000(\d+)\u0000/g, (_m, index: string) => stash[Number(index)])
  return text
}

interface ListItem { lines: string[]; child?: ListBlock }
interface ListBlock { ordered: boolean; start: number; items: ListItem[] }

function renderList(list: ListBlock): string {
  const tag = list.ordered ? 'ol' : 'ul'
  const start = list.ordered && list.start !== 1 ? ` start="${list.start}"` : ''
  const items = list.items
    .map(item => `<li>${item.lines.map(inline).join('<br>')}${item.child ? renderList(item.child) : ''}</li>`)
    .join('')
  return `<${tag}${start}>${items}</${tag}>`
}

const FENCE = /^ {0,3}```[^`]*$/
const FENCE_END = /^ {0,3}```+\s*$/
const RULE = /^ {0,3}([-*_])(?:[ \t]*\1){2,}$/
const HEADING = /^ {0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?$/
const QUOTE = /^ {0,3}&gt;/
const ITEM = /^( *)([-*+]|\d{1,9}[.)])[ \t]+(\S.*)$/

/** Block structure of ALREADY ESCAPED lines. */
function renderBlocks(lines: string[], depth: number): string {
  const html: string[] = []
  let paragraph: string[] = []
  let list: ListBlock | null = null
  const flushParagraph = () => { if (paragraph.length) html.push(`<p>${paragraph.map(inline).join('<br>')}</p>`); paragraph = [] }
  const flushList = () => { if (list) html.push(renderList(list)); list = null }

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i].replace(/^\t+/, tabs => '    '.repeat(tabs.length)).replace(/\s+$/, '')
    if (!line.trim()) { flushParagraph(); continue }
    if (FENCE.test(line)) {
      flushParagraph(); flushList()
      const code: string[] = []
      for (i++; i < lines.length && !FENCE_END.test(lines[i]); i++) code.push(lines[i])
      html.push(`<pre><code>${code.join('\n')}</code></pre>`)
      continue
    }
    if (RULE.test(line)) { flushParagraph(); flushList(); html.push('<hr>'); continue }
    const heading = HEADING.exec(line)
    if (heading) {
      flushParagraph(); flushList()
      const level = Math.min(heading[1].length, 3) + 2
      html.push(`<h${level}>${inline(heading[2])}</h${level}>`)
      continue
    }
    if (depth < 3 && QUOTE.test(line)) {
      flushParagraph(); flushList()
      const inner: string[] = []
      for (; i < lines.length && QUOTE.test(lines[i]); i++) inner.push(lines[i].replace(/^ {0,3}&gt; ?/, ''))
      i--
      html.push(`<blockquote>${renderBlocks(inner, depth + 1)}</blockquote>`)
      continue
    }
    const item = ITEM.exec(line)
    if (item) {
      flushParagraph()
      const indent = item[1].length
      const ordered = /\d/.test(item[2][0])
      const entry: ListItem = { lines: [item[3].trim()] }
      if (list && indent >= 2 && list.items.length) {
        // One nested level: deeper items share the same child list.
        const parent: ListItem = list.items[list.items.length - 1]
        if (parent.child) parent.child.items.push(entry)
        else parent.child = { ordered, start: ordered ? parseInt(item[2], 10) : 1, items: [entry] }
      } else {
        if (list && list.ordered !== ordered) flushList()
        if (!list) list = { ordered, start: ordered ? parseInt(item[2], 10) : 1, items: [] }
        list.items.push(entry)
      }
      continue
    }
    const open: ListBlock | null = list
    if (open && /^ {2,}\S/.test(line)) {
      // Indented continuation of the last list item.
      const last: ListItem = open.items[open.items.length - 1]
      const target: ListItem = last.child ? last.child.items[last.child.items.length - 1] : last
      target.lines.push(line.trim())
      continue
    }
    flushList()
    paragraph.push(line.trim())
  }
  flushParagraph()
  flushList()
  return html.join('')
}

export function renderNewsMarkdown(source: string): string {
  const text = escapeHtml(String(source ?? '').replace(/\u0000/g, '').replace(/\r\n?/g, '\n')).trim()
  if (!text) return ''
  return renderBlocks(text.split('\n'), 0)
}
