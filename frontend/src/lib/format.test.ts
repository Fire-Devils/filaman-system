import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { formatPrice, suggestSpoolPurchasePrice } from './format'

describe('suggestSpoolPurchasePrice', () => {
  it.each([
    [19.99, 'eur', 'EUR', '19.99'],
    [19.99, 'EUR', 'eur', '19.99'],
    [19.99, null, 'EUR', '19.99'],
    [19.99, undefined, 'EUR', '19.99'],
    [19.99, '', 'EUR', '19.99'],
    [19.99, 'USD', 'EUR', ''],
    [null, 'EUR', 'EUR', ''],
    [undefined, 'EUR', 'EUR', ''],
    [0, 'EUR', 'EUR', '0'],
  ])('suggests %s %s in %s as %s', (price, sourceCurrency, appCurrency, expected) => {
    expect(suggestSpoolPurchasePrice(price, sourceCurrency, appCurrency)).toBe(expected)
  })
})

describe('formatPrice', () => {
  beforeEach(() => {
    const store = new Map<string, string>()
    vi.stubGlobal('localStorage', {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => { store.set(k, v) },
      removeItem: (k: string) => { store.delete(k) },
    })
  })
  afterEach(() => vi.unstubAllGlobals())

  it('uses a decimal point for USD even with German UI (#34)', () => {
    localStorage.setItem('lang', 'de')
    expect(formatPrice(1234.5, 'USD')).toBe('$1,234.50')
  })

  it('uses the UK format for GBP', () => {
    localStorage.setItem('lang', 'de')
    expect(formatPrice(1234.5, 'GBP')).toBe('£1,234.50')
  })

  it('keeps EUR in the UI language', () => {
    localStorage.setItem('lang', 'de')
    expect(formatPrice(1234.5, 'EUR')).toMatch(/^1\.234,50\s€$/)
    localStorage.setItem('lang', 'en')
    expect(formatPrice(1234.5, 'EUR')).toBe('€1,234.50')
  })
})
