import { describe, expect, it } from 'vitest'
import { ApiError } from './api'
import { isTokenTooShort, tokenErrorMessage } from './filamentdb-token-settings'

describe('token settings', () => {
  it('detects tokens shorter than 8 characters', () => {
    expect(isTokenTooShort('abc')).toBe(true)
    expect(isTokenTooShort('  1234567  ')).toBe(true)
    expect(isTokenTooShort('12345678')).toBe(false)
  })

  it('renders a 422 detail array readably', () => {
    const detail = [{ loc: ['body', 'token'], msg: 'String should have at least 8 characters' }] as unknown as Record<string, unknown>
    const error = new ApiError(422, 'unknown_error', 'HTTP 422', detail)
    expect(tokenErrorMessage(error)).toBe('token: String should have at least 8 characters')
  })

  it('falls back to the normal contribution message', () => {
    expect(tokenErrorMessage(new ApiError(400, 'filamentdb_token_invalid', 'x'))).not.toBe('x')
  })
})
