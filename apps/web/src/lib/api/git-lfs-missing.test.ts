import { describe, expect, it } from 'vitest'
import { parseLfsMissing } from './git'

describe('parseLfsMissing', () => {
  it('reads the count and the reason', () => {
    expect(parseLfsMissing('33;tls')).toEqual({ count: 33, reason: 'tls' })
    expect(parseLfsMissing('1;lfs-missing')).toEqual({ count: 1, reason: 'lfs-missing' })
  })

  it('is null when the clone left nothing out', () => {
    expect(parseLfsMissing(null)).toBeNull()
    expect(parseLfsMissing('')).toBeNull()
  })

  it('refuses a count that is not a positive integer', () => {
    expect(parseLfsMissing('0;tls')).toBeNull()
    expect(parseLfsMissing('-2;tls')).toBeNull()
    expect(parseLfsMissing('abc;tls')).toBeNull()
    expect(parseLfsMissing('1.5;tls')).toBeNull()
  })

  it('reads an unknown or absent reason as a download failure', () => {
    expect(parseLfsMissing('4;teapot')).toEqual({ count: 4, reason: 'download' })
    expect(parseLfsMissing('4')).toEqual({ count: 4, reason: 'download' })
  })
})
