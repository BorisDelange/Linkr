import { describe, expect, it } from 'vitest'
import { ensureRandomUUID, uuidV4 } from './random-uuid'

const V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/

const filledWith = (value: number) =>
  ({ getRandomValues: (array: Uint8Array) => array.fill(value) }) as unknown as Crypto

const insecureContextCrypto = () =>
  ({ getRandomValues: (array: Uint8Array<ArrayBuffer>) => globalThis.crypto.getRandomValues(array) }) as unknown as Crypto

describe('uuidV4', () => {
  it('sets the version and variant bits whatever the random bytes', () => {
    expect(uuidV4(filledWith(0x00))).toBe('00000000-0000-4000-8000-000000000000')
    expect(uuidV4(filledWith(0xff))).toBe('ffffffff-ffff-4fff-bfff-ffffffffffff')
  })
})

describe('ensureRandomUUID', () => {
  it('defines randomUUID where the browser withholds it', () => {
    const target = insecureContextCrypto()
    ensureRandomUUID(target)
    const ids = Array.from({ length: 1000 }, () => target.randomUUID())
    expect(ids.every((id) => V4.test(id))).toBe(true)
    expect(new Set(ids).size).toBe(ids.length)
  })

  it('keeps the native randomUUID', () => {
    const native = () => '11111111-1111-4111-8111-111111111111' as const
    const target = { randomUUID: native } as unknown as Crypto
    ensureRandomUUID(target)
    expect(target.randomUUID).toBe(native)
  })
})
