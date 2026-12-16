import { describe, expect, it } from 'vitest'
import { applyInstallEvent, installStepCount, type InstallEvent, type InstallProgress } from './install-progress'

const play = (events: InstallEvent[]) =>
  events.reduce<InstallProgress | null>((p, event, i) => applyInstallEvent(p, event, (i + 1) * 1000), null)!

const START: InstallEvent[] = [
  { kind: 'entry', phase: 'download' },
  { kind: 'entry', phase: 'write' },
  { kind: 'children', children: [{ type: 'database', name: 'Demo' }, { type: 'project', name: 'ICU' }] },
  { kind: 'entry-done' },
]

describe('applyInstallEvent', () => {
  it('lists the children as pending as soon as the tree names them', () => {
    const progress = play(START.slice(0, 3))
    expect(progress.entry).toBe('write')
    expect(progress.entryStartedAt).toBe(2000)
    expect(progress.children.map((c) => c.status)).toEqual(['pending', 'pending'])
  })

  it('keeps a child clock running from its download through its write', () => {
    const progress = play([...START, { kind: 'child', index: 0, status: 'download' }, { kind: 'child', index: 0, status: 'write' }])
    expect(progress.children[0]).toMatchObject({ status: 'write', startedAt: 5000 })
    expect(progress.children[1]).toMatchObject({ status: 'pending' })
  })
})

describe('installStepCount', () => {
  it('counts the entry download and write, then each child', () => {
    expect(installStepCount(play(START.slice(0, 1)))).toEqual({ done: 0, total: 2 })
    expect(installStepCount(play(START.slice(0, 3)))).toEqual({ done: 1, total: 4 })
    expect(installStepCount(play(START))).toEqual({ done: 2, total: 4 })
  })

  it('reaches the end when a child failed', () => {
    const progress = play([...START, { kind: 'child', index: 0, status: 'error' }, { kind: 'child', index: 1, status: 'done' }])
    expect(installStepCount(progress)).toEqual({ done: 4, total: 4 })
  })
})
