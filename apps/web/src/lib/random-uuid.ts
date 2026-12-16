/**
 * Defines `crypto.randomUUID` where the browser withholds it: outside a secure
 * context (a server reached over plain HTTP, other than localhost) it is
 * undefined, while `crypto.getRandomValues` stays available. Imported first in
 * `main.tsx`, so the rest of the app calls `crypto.randomUUID()` directly.
 */
export function ensureRandomUUID(target: Crypto): void {
  if (typeof target.randomUUID === 'function') return
  Object.defineProperty(target, 'randomUUID', {
    value: () => uuidV4(target),
    configurable: true,
    writable: true,
  })
}

/** A random (version 4, RFC 9562) UUID drawn from `source.getRandomValues`. */
export function uuidV4(source: Pick<Crypto, 'getRandomValues'>): ReturnType<Crypto['randomUUID']> {
  const bytes = source.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

ensureRandomUUID(globalThis.crypto)
