import { describe, expect, it } from 'vitest'
import { IN_STOCK_STORAGE_KEY, readInStock, writeInStock } from './filament-in-stock'

function memoryStorage() {
  const data = new Map<string, string>()
  return {
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => void data.set(key, value),
    removeItem: (key: string) => void data.delete(key),
  }
}

describe('in-stock filament toggle persistence', () => {
  it('defaults to off, remembers on and forgets on off', () => {
    const storage = memoryStorage()
    expect(readInStock(storage)).toBe(false)
    writeInStock(true, storage)
    expect(storage.getItem(IN_STOCK_STORAGE_KEY)).toBe('1')
    expect(readInStock(storage)).toBe(true)
    writeInStock(false, storage)
    expect(readInStock(storage)).toBe(false)
  })

  it('survives unavailable storage', () => {
    const broken = { getItem: () => { throw new Error('x') }, setItem: () => { throw new Error('x') }, removeItem: () => { throw new Error('x') } }
    expect(readInStock(broken)).toBe(false)
    expect(() => writeInStock(true, broken)).not.toThrow()
  })
})
