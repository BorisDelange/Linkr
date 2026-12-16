import { afterEach, describe, expect, it, vi } from 'vitest'
import { computePluginContentHash } from './plugin-hash'

const files = {
  'plugin.json': JSON.stringify({ id: 'p', name: { en: 'P' }, runtime: ['python'], languages: ['python'] }),
  'analysis.py.template': 'print("é")',
}

describe('computePluginContentHash', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('gives the same hash outside a secure context, where crypto.subtle is undefined', async () => {
    const secure = await computePluginContentHash(files)
    vi.stubGlobal('crypto', {})
    expect(await computePluginContentHash(files)).toBe(secure)
    expect(secure).toMatch(/^[0-9a-f]{64}$/)
  })
})
