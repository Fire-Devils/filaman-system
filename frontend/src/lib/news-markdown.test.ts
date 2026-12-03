import { describe, expect, it } from 'vitest'
import { isSafeNewsLink, renderNewsMarkdown } from './news-markdown'

describe('renderNewsMarkdown', () => {
  it('renders paragraphs, line breaks, emphasis, code and lists', () => {
    const html = renderNewsMarkdown('Hallo **fett** und *kursiv* mit `code`.\nZweite Zeile\n\n- eins\n- zwei **x**\n\nEnde')
    expect(html).toBe(
      '<p>Hallo <strong>fett</strong> und <em>kursiv</em> mit <code>code</code>.<br>Zweite Zeile</p>'
      + '<ul><li>eins</li><li>zwei <strong>x</strong></li></ul><p>Ende</p>',
    )
  })

  it('escapes HTML instead of passing it on', () => {
    const html = renderNewsMarkdown('<script>alert(1)</script> <img src=x onerror=alert(1)> "q" \'s\' &')
    expect(html).not.toContain('<script')
    expect(html).not.toContain('<img')
    expect(html).toContain('&lt;script&gt;')
    expect(html).toContain('&quot;q&quot;')
    expect(html).toContain('&amp;')
  })

  it('keeps code content literal', () => {
    expect(renderNewsMarkdown('`**nicht fett** <b>`')).toBe('<p><code>**nicht fett** &lt;b&gt;</code></p>')
  })

  it('opens https links in a new tab with noopener noreferrer', () => {
    expect(renderNewsMarkdown('[Doku](https://docu.filaman.app/a?b=1&c=2)')).toBe(
      '<p><a href="https://docu.filaman.app/a?b=1&amp;c=2" target="_blank" rel="noopener noreferrer">Doku</a></p>',
    )
  })

  it('keeps FilaMan paths in the same tab', () => {
    expect(renderNewsMarkdown('[Plugins](/plugins)')).toBe('<p><a href="/plugins">Plugins</a></p>')
  })

  it.each([
    '[x](javascript:alert(1))',
    '[x](JaVaScRiPt:alert(1))',
    '[x](data:text/html,<script>alert(1)</script>)',
    '[x](//evil.example/x)',
    '[x](http://example.com)',
    '[x](/\\evil.example)',
    '[x](vbscript:msgbox(1))',
    '[x](mailto:a@b.c)',
    '[x](relative/path)',
    '[x](javascript&#58;alert(1))',
  ])('does not link %s', source => {
    const html = renderNewsMarkdown(source)
    expect(html).not.toContain('<a ')
    expect(html).not.toContain('href=')
  })

  it('cannot break out of the href attribute', () => {
    const html = renderNewsMarkdown('[x](https://a.example/"onmouseover="alert(1))')
    expect(html).toContain('href="https://a.example/&quot;onmouseover=&quot;alert(1"')
    expect(html).not.toMatch(/"\s*onmouseover/)
    expect(html.match(/"/g)!.length % 2).toBe(0)
  })

  it('handles formatting inside link text and ignores NUL placeholders in the source', () => {
    expect(renderNewsMarkdown('[**a**](/x)')).toBe('<p><a href="/x"><strong>a</strong></a></p>')
    expect(renderNewsMarkdown('\u00000\u0000 `c`')).toBe('<p>0 <code>c</code></p>')
  })

  it('returns an empty string for empty input', () => {
    expect(renderNewsMarkdown('')).toBe('')
    expect(renderNewsMarkdown('  \n\n ')).toBe('')
  })
})

describe('isSafeNewsLink', () => {
  it('accepts only https and single-slash paths', () => {
    expect(isSafeNewsLink('https://x.example')).toBe(true)
    expect(isSafeNewsLink('/plugins')).toBe(true)
    expect(isSafeNewsLink('//x.example')).toBe(false)
    expect(isSafeNewsLink('http://x.example')).toBe(false)
    expect(isSafeNewsLink('https://')).toBe(false)
  })
})
