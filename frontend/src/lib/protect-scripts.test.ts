// @vitest-environment node
import { describe, it, expect } from 'vitest';
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
// @ts-ignore plain mjs
import { protectScripts, protectBuiltHtml } from '../../scripts/protect-scripts.mjs';

describe('protectScripts', () => {
  it('puts the attribute before src', () => {
    expect(protectScripts('<script type="module" src="/a.js"></script>')).toBe(
      '<script data-cfasync="false" type="module" src="/a.js"></script>',
    );
  });
  it('handles plain inline scripts', () => {
    expect(protectScripts('<SCRIPT>var a=1;</SCRIPT>')).toBe('<script data-cfasync="false">var a=1;</script>');
  });
  it('leaves "<script" inside an inline body untouched', () => {
    const out = protectScripts('<script>var s = "<script src=x>";</script>');
    expect(out).toBe('<script data-cfasync="false">var s = "<script src=x>";</script>');
  });
  it('handles > in attribute values', () => {
    expect(protectScripts('<script data-x="a>b" src="/a.js"></script>')).toBe(
      '<script data-cfasync="false" data-x="a>b" src="/a.js"></script>',
    );
  });
  it('is idempotent', () => {
    const once = protectScripts('<script src="/a.js"></script><script>1</script>');
    expect(protectScripts(once)).toBe(once);
  });
  it('rewrites html files recursively', () => {
    const dir = mkdtempSync(join(tmpdir(), 'protect-'));
    mkdirSync(join(dir, 'sub'));
    writeFileSync(join(dir, 'a.html'), '<script src="/a.js"></script>');
    writeFileSync(join(dir, 'sub', 'b.html'), '<script>1</script>');
    writeFileSync(join(dir, 'c.txt'), '<script>1</script>');
    protectBuiltHtml(pathToFileURL(dir + '/'));
    expect(readFileSync(join(dir, 'a.html'), 'utf8')).toContain('<script data-cfasync="false" src');
    expect(readFileSync(join(dir, 'sub', 'b.html'), 'utf8')).toContain('data-cfasync="false"');
    expect(readFileSync(join(dir, 'c.txt'), 'utf8')).toBe('<script>1</script>');
    protectBuiltHtml(dir);
  });
});
