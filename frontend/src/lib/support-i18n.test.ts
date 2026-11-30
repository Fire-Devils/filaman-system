import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import de from '../i18n/de.json'
import en from '../i18n/en.json'
import fr from '../i18n/fr.json'
import { handbookTargets, supportHandbookTopics } from './handbook'
import { HANDBOOK_KEY_PATTERN, LOG_KINDS, TICKET_STATUSES, TICKET_TYPES } from './support'

const catalogs = { de, en, fr } as const

function leaves(value: unknown, prefix = ''): string[] {
  if (typeof value === 'string') return [prefix]
  if (!value || typeof value !== 'object') return [`${prefix}:invalid`]
  return Object.entries(value).flatMap(([key, child]) => leaves(child, prefix ? `${prefix}.${key}` : key))
}
const resolve = (catalog: unknown, key: string) => key.split('.').reduce<unknown>((node, part) => (node && typeof node === 'object' ? (node as Record<string, unknown>)[part] : undefined), catalog)

describe('support translations', () => {
  it.each(['de', 'en', 'fr'] as const)('%s has exactly the keys of English for support and the new nav entries', lang => {
    expect(leaves(catalogs[lang].support).sort()).toEqual(leaves(en.support).sort())
    for (const key of ['support', 'help', 'handbookThisPage', 'reportProblem']) expect(resolve(catalogs[lang], `nav.${key}`)).toEqual(expect.any(String))
    expect(leaves(catalogs[lang].support)).not.toContain(expect.stringContaining(':invalid'))
  })

  it.each(['de', 'en', 'fr'] as const)('%s keeps every placeholder of English', lang => {
    const vars = (text: string) => (text.match(/\{\w+\}/g) ?? []).sort().join()
    for (const key of leaves(en.support)) {
      expect(vars(resolve(catalogs[lang].support, key) as string), `${lang} ${key}`).toBe(vars(resolve(en.support, key) as string))
    }
  })

  it('covers every static and dynamic key used by the page', () => {
    const sources = ['support-page.ts', 'support.ts', 'support-badge.ts', 'handbook-button.ts'].map(f => readFileSync(`src/lib/${f}`, 'utf8')).join('\n')
      + readFileSync('src/pages/support.astro', 'utf8')
    const literal = Array.from(sources.matchAll(/['"`]((?:support|nav)\.[A-Za-z_.]+)['"`]/g), m => m[1]).filter(key => !key.endsWith('.'))
    const keys = new Set(literal)
    for (const type of TICKET_TYPES) { keys.add(`support.type.${type}`); keys.add(`support.type.${type}Hint`) }
    for (const status of TICKET_STATUSES) keys.add(`support.status.${status}`)
    for (const kind of LOG_KINDS) keys.add(`support.logs.kind.${kind}`)
    for (const reason of ['type', 'size', 'count']) keys.add(`support.screenshots.rejected.${reason}`)
    for (const topic of supportHandbookTopics) keys.add(`support.topic.${topic}`)
    for (const code of ['support_key_invalid', 'support_key_undecryptable', 'support_ticket_disconnected', 'support_rate_limited', 'support_too_many_drafts', 'support_sync_cooldown', 'support_log_failed', 'log_confirmation_required', 'validation_error', 'server', 'unknown', 'network']) keys.add(`support.error.${code}`)
    for (const key of ['common.loading', 'common.cancel', 'common.delete']) keys.add(key)
    expect(keys.size).toBeGreaterThan(60)
    for (const lang of ['de', 'en', 'fr'] as const) {
      for (const key of keys) expect(resolve(catalogs[lang], key), `${lang}: ${key}`).toEqual(expect.any(String))
    }
  })

  it('has translations for every static data-i18n of the page', () => {
    const page = readFileSync('src/pages/support.astro', 'utf8')
    for (const lang of ['de', 'en', 'fr'] as const) {
      for (const match of page.matchAll(/data-i18n="([^"]+)"/g)) expect(resolve(catalogs[lang], match[1]), `${lang}: ${match[1]}`).toEqual(expect.any(String))
    }
  })

  it('offers only existing handbook chapters whose key fits the ticket field', () => {
    for (const key of supportHandbookTopics) {
      expect(Object.keys(handbookTargets)).toContain(key)
      expect(HANDBOOK_KEY_PATTERN.test(key)).toBe(true)
    }
    expect(new Set(supportHandbookTopics).size).toBe(supportHandbookTopics.length)
  })

  it('keeps the form of address per language (de: du)', () => {
    const text = (lang: keyof typeof catalogs) => JSON.stringify(catalogs[lang].support)
    expect(text('de')).not.toMatch(/\b(Sie|Ihre|Ihr|Ihnen)\b/)
  })
})
