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

describe('renderNewsMarkdown: extended Markdown', () => {
  const md = renderNewsMarkdown

  it('renders emphasis with stars and underscores', () => {
    expect(md('*a* _b_ **c** __d__ ***e*** ___f___ ~~g~~')).toBe(
      '<p><em>a</em> <em>b</em> <strong>c</strong> <strong>d</strong> <strong><em>e</em></strong>'
      + ' <strong><em>f</em></strong> <del>g</del></p>',
    )
  })

  it('keeps underscores inside words as text', () => {
    expect(md('snake_case_name und __init__py und a_b_c')).toBe('<p>snake_case_name und __init__py und a_b_c</p>')
    expect(md('my_var_name _echt kursiv_')).toBe('<p>my_var_name <em>echt kursiv</em></p>')
  })

  it('nests emphasis', () => {
    expect(md('**fett _kursiv_**')).toBe('<p><strong>fett <em>kursiv</em></strong></p>')
    expect(md('_kursiv **fett**_')).toBe('<p><em>kursiv <strong>fett</strong></em></p>')
  })

  it('honours backslash escapes', () => {
    expect(md('\\*kein\\* \\_kein\\_ \\`kein\\` \\[x\\](/a)')).toBe('<p>*kein* _kein_ `kein` [x](/a)</p>')
    expect(md('\\\\ und \\<b>')).toBe('<p>\\ und &lt;b&gt;</p>')
  })

  it('renders headings as h3 to h5', () => {
    expect(md('# Eins\n## Zwei\n### Drei\n#### Vier ##\ntext')).toBe(
      '<h3>Eins</h3><h4>Zwei</h4><h5>Drei</h5><h5>Vier</h5><p>text</p>',
    )
    expect(md('#kein Heading')).toBe('<p>#kein Heading</p>')
    expect(md('# Mit **fett**')).toBe('<h3>Mit <strong>fett</strong></h3>')
  })

  it('renders unordered lists with -, * and +', () => {
    expect(md('- a\n- b')).toBe('<ul><li>a</li><li>b</li></ul>')
    expect(md('* a\n* b')).toBe('<ul><li>a</li><li>b</li></ul>')
    expect(md('+ a\n+ b')).toBe('<ul><li>a</li><li>b</li></ul>')
  })

  it('renders ordered lists and respects the start number', () => {
    expect(md('1. a\n2. b')).toBe('<ol><li>a</li><li>b</li></ol>')
    expect(md('3. a\n4. b')).toBe('<ol start="3"><li>a</li><li>b</li></ol>')
    expect(md('1) a\n2) b')).toBe('<ol><li>a</li><li>b</li></ol>')
  })

  it('keeps a list together across a blank line and splits on type change', () => {
    expect(md('1. a\n\n2. b')).toBe('<ol><li>a</li><li>b</li></ol>')
    expect(md('- a\n1. b')).toBe('<ul><li>a</li></ul><ol><li>b</li></ol>')
  })

  it('nests lists by indentation (one level)', () => {
    expect(md('- a\n  - a1\n  - a2\n- b')).toBe('<ul><li>a<ul><li>a1</li><li>a2</li></ul></li><li>b</li></ul>')
    expect(md('1. a\n    - x\n2. b')).toBe('<ol><li>a<ul><li>x</li></ul></li><li>b</li></ol>')
    expect(md('- a\n  - b\n      - c')).toBe('<ul><li>a<ul><li>b</li><li>c</li></ul></li></ul>')
  })

  it('renders quotes, including formatting and lists inside', () => {
    expect(md('> Zitat **fett**\n> zweite Zeile')).toBe('<blockquote><p>Zitat <strong>fett</strong><br>zweite Zeile</p></blockquote>')
    expect(md('> - a\n> - b')).toBe('<blockquote><ul><li>a</li><li>b</li></ul></blockquote>')
    expect(md('> a\n\nnach')).toBe('<blockquote><p>a</p></blockquote><p>nach</p>')
  })

  it('renders code blocks literally and ignores the language', () => {
    expect(md('```js\nconst a = **x** <b>;\n\n_y_\n```\nnach')).toBe(
      '<pre><code>const a = **x** &lt;b&gt;;\n\n_y_</code></pre><p>nach</p>',
    )
    expect(md('```\nunclosed *x*')).toBe('<pre><code>unclosed *x*</code></pre>')
  })

  it('renders horizontal rules', () => {
    expect(md('a\n\n---\n\nb')).toBe('<p>a</p><hr><p>b</p>')
    expect(md('***')).toBe('<hr>')
    expect(md('___')).toBe('<hr>')
    expect(md('- - -')).toBe('<hr>')
  })

  it('turns bare https URLs into links without trailing punctuation', () => {
    expect(md('Siehe https://example.org/a_b?x=1&y=2.')).toBe(
      '<p>Siehe <a href="https://example.org/a_b?x=1&amp;y=2" target="_blank" rel="noopener noreferrer">https://example.org/a_b?x=1&amp;y=2</a>.</p>',
    )
    expect(md('(https://example.org/x)')).toBe(
      '<p>(<a href="https://example.org/x" target="_blank" rel="noopener noreferrer">https://example.org/x</a>)</p>',
    )
    expect(md('http://example.org und https://')).toBe('<p>http://example.org und https://</p>')
  })

  it('does not link a bare URL twice inside a markdown link', () => {
    const html = md('[https://a.example](https://b.example)')
    expect(html.match(/<a /g)).toHaveLength(1)
    expect(html).toContain('href="https://b.example"')
  })

  it('renders images as plain links with the alt text', () => {
    const html = md('![Logo](https://example.org/logo.png) und ![](/bild.png)')
    expect(html).not.toContain('<img')
    expect(html).toBe(
      '<p><a href="https://example.org/logo.png" target="_blank" rel="noopener noreferrer">Logo</a> und <a href="/bild.png">/bild.png</a></p>',
    )
  })

  it('does not render images or links with unsafe targets', () => {
    for (const source of [
      '![x](javascript:alert(1))',
      '![x](data:image/svg+xml,<svg onload=alert(1)>)',
      '![x](http://example.org/a.png)',
      '![x](//evil.example/a.png)',
      '[x](vbscript:msgbox(1))',
    ]) {
      const html = md(source)
      expect(html).not.toContain('<a ')
      expect(html).not.toContain('<img')
      expect(html).not.toContain('href=')
    }
  })

  it('never lets HTML through in any construct', () => {
    const html = md('# <script>alert(1)</script>\n> <img src=x onerror=alert(1)>\n- <b>x</b>\n\n```\n<script>alert(1)</script>\n```\n\n**<i>**')
    expect(html).not.toContain('<script')
    expect(html).not.toContain('<img')
    expect(html).not.toContain('<b>')
    expect(html).not.toContain('<i>')
    expect(html).toContain('&lt;script&gt;')
  })

  it('does not break out of an autolink href', () => {
    const html = md('https://a.example/"onmouseover="alert(1)')
    expect(html).not.toMatch(/<a [^>]*onmouseover/)
    expect(html).toContain('href="https://a.example/"')
  })

  it('does not link autolinks with backslashes', () => {
    expect(md('https://evil.example\\@good.example')).not.toContain('<a ')
  })

  it('does not format inside code spans', () => {
    expect(md('`_a_ *b* [c](/d) https://e.example`')).toBe('<p><code>_a_ *b* [c](/d) https://e.example</code></p>')
    expect(md('``a ` b``')).toBe('<p><code>a ` b</code></p>')
  })

  it('stops nesting quotes after a few levels', () => {
    const html = md('> > > > > deep')
    expect(html.match(/<blockquote>/g)!.length).toBeLessThanOrEqual(3)
    expect(html).toContain('deep')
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
