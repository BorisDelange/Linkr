/**
 * Where a catalog install stands, built from the events `install.ts` sends as it goes.
 * A workspace entry is many repos cloned one after the other: its children are what
 * takes minutes, so each has its own state.
 */
import type { GitLinkedEntity } from '@/lib/entity-io'

export type InstallPhase = 'download' | 'write'

export type InstallEvent =
  /** The entry's own repo. */
  | { kind: 'entry'; phase: InstallPhase }
  /** The git-linked children a workspace tree announces, in the order they are cloned. */
  | { kind: 'children'; children: Pick<GitLinkedEntity, 'type' | 'name'>[] }
  /** The entry is written: what follows is its children. */
  | { kind: 'entry-done' }
  | { kind: 'child'; index: number; status: InstallPhase | 'done' | 'error' }

export type OnInstallEvent = (event: InstallEvent) => void

export interface InstallChildProgress {
  type: GitLinkedEntity['type']
  name: string
  status: 'pending' | InstallPhase | 'done' | 'error'
  /** When its download began (epoch ms). */
  startedAt?: number
}

export interface InstallProgress {
  entry: InstallPhase | 'done'
  /** When the entry's current phase began (epoch ms). */
  entryStartedAt: number
  children: InstallChildProgress[]
}

export function applyInstallEvent(progress: InstallProgress | null, event: InstallEvent, now: number): InstallProgress {
  const current = progress ?? { entry: 'download', entryStartedAt: now, children: [] }
  switch (event.kind) {
    case 'entry':
      return { ...current, entry: event.phase, entryStartedAt: now }
    case 'entry-done':
      return { ...current, entry: 'done' }
    case 'children':
      return { ...current, children: event.children.map(({ type, name }) => ({ type, name, status: 'pending' })) }
    case 'child':
      return {
        ...current,
        children: current.children.map((child, i) => (i === event.index
          ? { ...child, status: event.status, startedAt: child.startedAt ?? now }
          : child)),
      }
  }
}

/** Steps settled (a failed child is settled too) out of those known: the entry's
 *  download and write, then each child. */
export function installStepCount(progress: InstallProgress): { done: number; total: number } {
  const entrySteps = { download: 0, write: 1, done: 2 }[progress.entry]
  const settled = progress.children.filter((c) => c.status === 'done' || c.status === 'error').length
  return { done: entrySteps + settled, total: 2 + progress.children.length }
}
