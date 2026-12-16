import { useMemo } from 'react'
import { create } from 'zustand'
import { getStorage } from '@/lib/storage'
import { dataSeedSettled, takeSeedMounted } from '@/lib/data-seed-gate'
import { clearPatientQueries } from '@/features/projects/warehouse/patient-data/patient-prefetch'
import { isServerMode } from '@/lib/api-client'
import { useCohortStore } from '@/stores/cohort-store'
import { createFromDdlOnServer, deleteDataSourceOnServer, deriveOnServer, fetchDataSourceSchema, retestConnectionOnServer, testConnectionOnServer, uploadDataSourceFile } from '@/lib/api/data-sources'
import { DB_ERROR_NO_DATA_ON_IMPORT } from '@/lib/entity-io'
import { derivedDatabaseRow } from '@/lib/cohort-derive'
import type { SchemaOverrides } from '@/types/schema-mapping'
import type { DeriveRequest } from '@/lib/api/data-sources'
import type { DerivationJobResult, Job } from '@/lib/api/environments'
import * as engine from '@/lib/duckdb/engine'
import { generateAlias, ensureUniqueAlias } from '@/lib/duckdb/engine'
import { aliasesInScope } from '@/lib/alias'
import { sanitizeSchemaMapping, sanitizeSchemaOverrides } from '@/lib/schema-helpers'
import { isMappingV1 } from '@/lib/schema-classes/v1'
import { effectiveMapping, withoutFreeSql } from '@/lib/schema-classes/overrides'
import { classRelation } from '@/lib/schema-classes/relations'
import { localized } from '@/lib/localized'
import { createConcurrencyLimit } from '@/lib/concurrency-limit'
import { sha256Hex } from '@/lib/sha256'
import { useAppStore, stampAuthored, stampLineage } from '@/stores/app-store'
import { useWorkspaceStore } from '@/stores/workspace-store'
import { isExternalEngine } from '@/lib/database-engines'
import type {
  DataSource,
  DatabaseConnectionConfig,
  DataSourceType,
  ConnectionConfig,
  DataSourceStatus,
  DataSourceStats,
  SchemaMapping,
  SchemaSource,
  StoredFile,
  StoredFileHandle,
  ProjectBadge,
  LocalizedString,
} from '@/types'

/**
 * The database a project feature (patient board, cohort, concepts) should query.
 *
 * Each of those carries its own `dataSourceId` now, but it is optional: rows
 * written before the field existed have none, and an import into another
 * instance may not resolve one. Rather than showing an empty screen, they fall
 * back to a usable database — the same one the whole project used to share.
 *
 * The asked-for database must still be linked to the project and connected: a
 * stale id (unlinked since, or deleted) resolves to the fallback instead of to
 * nothing, so the screen keeps working while the user fixes the choice.
 *
 * The fallback requires `schemaMapping.patient` because every caller reads
 * patient-scoped OMOP tables through it; an unmapped database cannot answer.
 */
/**
 * The row as the store publishes it: `schemaMapping` is the EFFECTIVE mapping
 * (the stored base with the database's overrides applied) — what every query
 * reads — and `schemaBaseMapping` keeps the base. Storage always holds the base
 * in `schemaMapping` and never `schemaBaseMapping`: see `persisted`.
 */
function published(ds: DataSource): DataSource {
  const base = ds.schemaBaseMapping ?? ds.schemaMapping
  if (!base) return ds
  const effective = effectiveMapping(base, ds.schemaOverrides)
  return { ...ds, schemaBaseMapping: base, schemaMapping: ds.unacceptedFreeSql?.length ? withoutFreeSql(effective) : effective }
}

/** Changes as storage takes them: the published-only field dropped. */
function persisted<T extends Partial<DataSource>>(changes: T): T {
  if (!('schemaBaseMapping' in changes)) return changes
  const { schemaBaseMapping: _inMemory, ...rest } = changes
  return rest as T
}

export function resolveProjectSource(
  dataSources: DataSource[],
  linkedIds: string[],
  dataSourceId?: string,
): DataSource | undefined {
  const eligible = dataSources.filter(
    (ds) => linkedIds.includes(ds.id) && ds.status === 'connected',
  )
  if (dataSourceId) {
    const asked = eligible.find((ds) => ds.id === dataSourceId)
    if (asked) return asked
  }
  return eligible.find((ds) => !!ds.schemaMapping?.patient)
}

/**
 * `resolveProjectSource` as a hook, so a screen re-renders when the database it
 * resolved to connects, is unlinked, or disappears.
 */
export function useProjectSource(
  projectUid: string | undefined,
  dataSourceId?: string,
): DataSource | undefined {
  const dataSources = useDataSourceStore((s) => s.dataSources)
  const projectsRaw = useAppStore((s) => s._projectsRaw)
  return useMemo(() => {
    if (!projectUid) return undefined
    const linkedIds =
      projectsRaw.find((p) => p.uid === projectUid)?.linkedDataSourceIds ?? []
    return resolveProjectSource(dataSources, linkedIds, dataSourceId)
  }, [dataSources, projectsRaw, projectUid, dataSourceId])
}

interface DataSourceState {
  dataSources: DataSource[]
  dataSourcesLoaded: boolean

  /** `force` re-reads storage even while a load is in flight — for a caller that
   *  just wrote rows (an import's clones) and must not get the pre-write result. */
  loadDataSources: (force?: boolean) => Promise<void>

  /** Get data sources for a specific workspace. */
  getWorkspaceSources: (workspaceId: string) => DataSource[]
  getProjectSources: (projectUid: string) => DataSource[]

  /**
   * The database a project feature should query: the one it asks for, or a
   * usable stand-in. See `resolveProjectSource`.
   */
  resolveProjectSource: (projectUid: string, dataSourceId?: string) => DataSource | undefined

  addDataSource: (source: {
    name: LocalizedString
    description: LocalizedString
    sourceType: DataSourceType
    connectionConfig: ConnectionConfig
    schemaMapping?: SchemaMapping
    /** Which published schema the mapping was copied from. The mapping is inlined
     *  into the row, so this is the only record of where it came from. */
    schemaSource?: SchemaSource
    /** Kept when a database's files are re-imported under the same preset. */
    schemaOverrides?: SchemaOverrides | null
    files?: File[]
    /** File System Access API handles for zero-copy import (Chrome/Edge). */
    fileHandles?: { fileName: string; handle: FileSystemFileHandle; fileSize: number }[]
    /** Mark as vocabulary reference (hidden from database pages). */
    isVocabularyReference?: boolean
    /** Server mode, external database: users' passwords are never stored. */
    requireSessionOnly?: boolean
    /** Override auto-generated alias (slug). */
    alias?: string
    badges?: ProjectBadge[]
    version?: string
    /**
     * Identity and provenance of a row this one REPLACES, carried over verbatim.
     *
     * Re-importing a database's files goes through remove + create (stored files are
     * keyed by data source id, so they cannot be swapped underneath the row). That
     * makes the result a different entity to every consumer keyed on identity: the
     * export diffs `lineageId`/`createdAt`, and a git-linked database loses the
     * pointer saying which repo it belongs to. Passing the old row here keeps the
     * replacement the same entity, with only its data changed.
     */
    inherit?: Pick<
      DataSource,
      | 'entityId'
      | 'lineageId'
      | 'parentLineageId'
      | 'createdAt'
      | 'createdById'
      | 'createdBy'
      | 'createdByDetails'
      | 'organization'
      | 'gitRemoteConfig'
      | 'readme'
      | 'license'
    >
  }) => Promise<string>

  updateDataSource: (id: string, changes: Partial<DataSource>) => Promise<void>
  /** The person accepted this mapping's SQL: its relations are read from now on. */
  markFreeSqlAccepted: (id: string) => void
  /**
   * Keep the patient/visit counts of a full statistics run on the source itself,
   * so a list page can show them without loading every source's stats cache. A
   * no-op when they have not changed, since each write bumps the server row.
   */
  recordRowCounts: (id: string, counts: Partial<Pick<DataSourceStats, 'patientCount' | 'visitCount'>>) => Promise<void>
  /**
   * Count the patients of a connected database (one `COUNT(*)` on its patient
   * table) and keep the number on the row, so list cards show it without
   * running the full statistics. Without `force`, a database that already has
   * a count is not queried again — the card of every database opened once
   * reads its stored number; opening the database refreshes it.
   */
  refreshPatientCount: (id: string, opts?: { force?: boolean }) => Promise<void>
  /**
   * Recreate an empty database from the DDL its schema mapping carries.
   *
   * A database built from a schema holds no files — the tables live in a
   * server-owned (or in-browser) DuckDB file that the export deliberately does
   * not carry. So an imported one arrives with its mapping and DDL but no
   * tables anywhere, and nothing could rebuild them: creation was the only code
   * path that ever applied the DDL. Throws so the caller can surface why.
   */
  rebuildFromSchema: (id: string) => Promise<void>
  /** Re-validate a server-mode external source (Postgres) using its stored
   *  credentials, refreshing status + stats. No-op in front-only mode. */
  /** `background`: a check the user did not ask for — never prompts for their
   *  login, leaves the database as it was when one is needed, and keeps its
   *  status until the answer (no 'configuring' gating its tabs meanwhile). */
  retestDataSource: (id: string, opts?: { background?: boolean }) => Promise<void>
  /** `deleteData` (server mode) also removes what Linkr created for it — see
   *  `createdData`. Never offered for a connection someone added. */
  removeDataSource: (id: string, opts?: { deleteData?: boolean }) => Promise<void>
  testConnection: (id: string) => Promise<void>
  /** Unmount a data source from DuckDB and set status to 'disconnected'. */
  disconnectDataSource: (id: string) => Promise<void>
  mountProjectSources: (projectUid: string) => Promise<void>
  /** Re-request File System Access permissions for a disconnected data source. */
  reconnectDataSource: (id: string) => Promise<void>
  /** Ensure a data source is mounted in DuckDB (mount if needed). */
  ensureMounted: (id: string) => Promise<void>
  /** Drop a source's mount so the next query re-mounts it (front-only) — after
   *  the vocabulary library's owners changed. */
  invalidateMount: (id: string) => Promise<void>

  /**
   * Create an empty database from a schema preset's DDL.
   * Creates an in-memory DuckDB schema with the DDL tables.
   * Returns the new data source ID.
   */
  createEmptyDatabase: (source: {
    name: LocalizedString
    description: LocalizedString
    schemaMapping: SchemaMapping
    /** Which published schema the DDL and mapping came from. */
    schemaSource?: SchemaSource
    ddl: string
    alias?: string
    /** Server mode: a new `.duckdb` in a server folder, instead of Linkr's data
     *  folder. */
    managedPath?: string
  }) => Promise<string>

  /**
   * Derive a cohort of `parentId` into a new Linkr-owned DuckDB database. The row
   * is created first (the server writes into a database it already knows); the
   * copy is a job of the workspace, returned queued, and the server removes the
   * row again if that job fails. Server mode only.
   */
  deriveIntoNewDatabase: (input: {
    parentId: string
    name: LocalizedString
    /** A new `.duckdb` in a server folder; omitted = Linkr's data folder. */
    path?: string
    request: Omit<DeriveRequest, 'target'>
  }) => Promise<{ job: Job; dataSourceId: string }>
  /** Start a derivation into a database that exists (a new SQL schema, or a
   *  rebuild), as a job. */
  runDerivation: (parentId: string, request: DeriveRequest) => Promise<Job>
  /** A derivation job ended: re-read what it changed — the database it wrote or
   *  declared (or removed, on a failed first build) and the cohort's record. */
  derivationFinished: (job: Job) => Promise<void>
  /** Another client (an agent) changed or removed this database: re-read it. */
  applyRemoteChange: (id: string, deleted: boolean) => Promise<void>
}

/** Timeout for DuckDB mount operations (ms). */
const MOUNT_TIMEOUT = 30_000
/** Timeout for DuckDB stat computation (ms). */
const STATS_TIMEOUT = 15_000

/** Wrap a promise with a timeout to avoid hanging on DuckDB worker issues. */
function withTimeout<T>(promise: Promise<T>, ms: number, label: string): Promise<T> {
  return Promise.race([
    promise,
    new Promise<never>((_, reject) =>
      setTimeout(() => reject(new Error(`Timeout after ${ms}ms: ${label}`)), ms),
    ),
  ])
}

/** Reset DuckDB worker if the error looks like a timeout/worker crash. */
function handleDuckDBError(err: unknown): void {
  if (err instanceof Error && err.message.startsWith('Timeout after')) {
    console.warn('[DuckDB] Worker appears hung, resetting…')
    engine.resetDuckDB()
    mountedSources.clear()
  }
}

/** Drop the undefined-valued keys of an object, so spreading it cannot blank a field. */
function definedOnly<T extends object>(obj: T): Partial<T> {
  return Object.fromEntries(
    Object.entries(obj).filter(([, v]) => v !== undefined),
  ) as Partial<T>
}

/**
 * Re-read rows the server just rewrote (a derivation): their config, stats and
 * provenance changed underneath the store, and their cached statistics describe
 * data that is gone.
 */
async function rereadSources(
  set: (fn: (s: DataSourceState) => Partial<DataSourceState>) => void,
  ids: string[],
): Promise<void> {
  for (const id of new Set(ids)) {
    await getStorage().databaseStatsCache.delete(id).catch(() => {})
    const fresh = await getStorage().dataSources.getById(id).catch(() => undefined)
    if (!fresh) continue
    set((s) => ({ dataSources: s.dataSources.map((d) => (d.id === id ? fresh : d)) }))
  }
}

/** Sources whose patient count is being taken, so two cards cannot both ask. */
const countingSources = new Set<string>()

/**
 * Patient counts run two at a time: a list page asks for every database it
 * shows at once, and each count is a query on a table that may be large.
 */
const inCountQueue = createConcurrencyLimit(2)

/**
 * Which data sources are currently mounted in DuckDB. What is mounted under an
 * id changing is its data changing (a re-import, a remount), so the patient rows
 * kept for it are dropped on every move.
 */
class MountedSources extends Set<string> {
  add(id: string) {
    clearPatientQueries(id)
    return super.add(id)
  }
  delete(id: string) {
    clearPatientQueries(id)
    return super.delete(id)
  }
  clear() {
    clearPatientQueries()
    super.clear()
  }
}
const mountedSources = new MountedSources()

/** Track in-flight mount promises to avoid concurrent mounts of the same source. */
const mountingPromises = new Map<string, Promise<void>>()

/** Takes over a mount the data seed made itself, so it is not mounted a second time. */
function adoptSeedMount(id: string): boolean {
  if (!takeSeedMounted(id) || !engine.isAttached(id)) return false
  mountedSources.add(id)
  return true
}

/** The check a new external database is still waiting for, by data source id. */
const firstChecks = new Map<string, symbol>()

/** Track data sources currently being processed (mounting, testing, reconnecting). */
const busySources = new Set<string>()

/** Guard against concurrent loadDataSources calls. */
let loadingPromise: Promise<void> | null = null
/** Identifies the load that owns `loadingPromise`, so an overlapping forced
 *  reload's `finally` cannot clear a slot that is no longer its own. */
let loadingToken: symbol | null = null

export const useDataSourceStore = create<DataSourceState>((set, get) => ({
  dataSources: [],
  dataSourcesLoaded: false,

  loadDataSources: async (force = false) => {
    // Joining the in-flight load is right for concurrent READERS, but wrong for a
    // caller that just WROTE: an import's clones rewrite rows after the load
    // started, so the shared promise resolves with pre-clone data and the store
    // stays stale until a manual page reload — which is exactly how a cohort's
    // database dropdown came up empty right after installing a workspace.
    if (loadingPromise && !force) return loadingPromise
    // A plain token, not the promise itself: referring to the promise from inside
    // its own executor is a use-before-assignment if the body throws synchronously.
    const token = Symbol('load')
    loadingToken = token
    const mine: Promise<void> = (async () => {
      try {
        const all = await getStorage().dataSources.getAll()
        // Migrate: assign alias to data sources that don't have one yet
        const existingAliases = all.filter((ds) => ds.alias).map((ds) => ds.alias)
        // Migrate: assign workspaceId to data sources that don't have one
        const activeWsId = useWorkspaceStore.getState().activeWorkspaceId
        for (const ds of all) {
          let dirty = false
          if (!ds.alias) {
            const base = generateAlias(localized(ds.name, 'en'))
            ds.alias = ensureUniqueAlias(base, existingAliases)
            existingAliases.push(ds.alias)
            dirty = true
          }
          if (!ds.workspaceId && activeWsId) {
            ds.workspaceId = activeWsId
            dirty = true
          }
          if (dirty) getStorage().dataSources.update(ds.id, { alias: ds.alias, workspaceId: ds.workspaceId })
          engine.registerAlias(ds.id, ds.alias)
          // Validated on the way OUT of storage, not only on the way in: a row
          // can be written by an imported ZIP, a cloned repo or the seed loader
          // without passing through this store, and every warehouse query
          // interpolates these table/column names straight into SQL. This array
          // is what those queries read, so this is the one gate they all share.
          if (ds.schemaMapping) {
            const wasV1 = isMappingV1(ds.schemaMapping)
            ds.schemaMapping = sanitizeSchemaMapping(ds.schemaMapping)
            // Converted from format v1 on read: written back once, so storage
            // (and the server's exports) only ever hold v2.
            if (wasV1) getStorage().dataSources.update(ds.id, { schemaMapping: ds.schemaMapping }).catch(() => {})
          }
          if (ds.schemaOverrides) ds.schemaOverrides = sanitizeSchemaOverrides(ds.schemaOverrides)
        }
        // Only the newest load may publish. In server mode `getAll()` is an HTTP
        // request, so a plain read that started first can resolve AFTER a forced
        // reload and overwrite it with pre-write rows — putting back exactly the
        // staleness `force` was added to clear.
        if (loadingToken !== token) return
        set({ dataSources: all.map(published), dataSourcesLoaded: true })
        // Re-check what is marked broken, once per session load. `status:
        // 'error'` is written by whichever call failed and nothing clears it, so
        // a transient cause — a file locked by a running ETL, a server that was
        // briefly down — outlived itself and the database kept reading as
        // broken. Server mode only: `retestDataSource` returns immediately
        // otherwise.
        //
        // Deliberately not awaited: this is repair, not part of loading, and the
        // UI must not wait on one database per failed row before it renders.
        if (isServerMode()) {
          const broken = all.filter((ds) => ds.status === 'error')
          void Promise.all(broken.map((ds) => get().retestDataSource(ds.id, { background: true }).catch(() => {})))
        }
      } finally {
        // Only clear the slot if it is still ours: a forced reload started while
        // this one was in flight owns it now, and nulling it would let the next
        // reader start a third load against the same rows.
        if (loadingToken === token) loadingPromise = null
      }
    })()
    loadingPromise = mine
    return mine
  },

  getWorkspaceSources: (workspaceId: string) => {
    return get().dataSources.filter((ds) => ds.workspaceId === workspaceId)
  },

  getProjectSources: (projectUid: string) => {
    const linkedIds = useAppStore.getState().getProjectLinkedDataSourceIds(projectUid)
    return get().dataSources.filter((ds) => linkedIds.includes(ds.id))
  },

  resolveProjectSource: (projectUid, dataSourceId) => {
    const linkedIds = useAppStore.getState().getProjectLinkedDataSourceIds(projectUid)
    return resolveProjectSource(get().dataSources, linkedIds, dataSourceId)
  },

  addDataSource: async (source) => {
    const id = crypto.randomUUID()
    const now = new Date().toISOString()

    const useFileHandles = !!(source.fileHandles && source.fileHandles.length > 0)
    const connectionConfig = { ...source.connectionConfig } as Record<string, unknown>

    // --- Path A: File System Access handles (zero-copy) ---
    const storedHandles: StoredFileHandle[] = []
    const storedFiles: StoredFile[] = []
    // Server mode: files streamed to the server *after* the source row is created.
    let serverFilesToUpload: File[] | null = null

    // FS Access handles are client-only; never persist them in server mode
    // (the picker is hidden there, but guard the write defensively).
    if (useFileHandles && source.fileHandles && !isServerMode()) {
      for (const fh of source.fileHandles) {
        const stored: StoredFileHandle = {
          id: crypto.randomUUID(),
          dataSourceId: id,
          fileName: fh.fileName,
          fileSize: fh.fileSize,
          handle: fh.handle,
          createdAt: now,
        }
        storedHandles.push(stored)
        await getStorage().fileHandles.create(stored)
      }
      connectionConfig.useFileHandles = true
      if (storedHandles.length === 1) {
        connectionConfig.fileId = storedHandles[0].id
      } else {
        connectionConfig.fileIds = storedHandles.map((h) => h.id)
        connectionConfig.fileNames = storedHandles.map((h) => h.fileName)
      }
    }
    // --- Path B: Full copy to IndexedDB (classic) ---
    else if (source.files && source.files.length > 0) {
      const fileNameOf = (f: File) =>
        (f as File & { webkitRelativePath?: string }).webkitRelativePath || f.name

      if (isServerMode()) {
        // Server mode: the actual upload happens AFTER the source row exists on
        // the server (see below) — /files/import 404s otherwise. Here we only
        // set the config markers (single file vs folder), computable up front.
        const names = source.files.map(fileNameOf)
        if (names.length === 1 && source.sourceType === 'database') {
          connectionConfig.fileId = crypto.randomUUID()
        } else if (names.length > 0) {
          connectionConfig.fileIds = names.map(() => crypto.randomUUID())
          connectionConfig.fileNames = names
        }
        serverFilesToUpload = source.files
      } else {
        for (const file of source.files) {
          const data = await file.arrayBuffer()
          const fileName = fileNameOf(file)

          // Content-hash dedup: scoped to vocabulary reference imports for now. The same
          // OHDSI Athena vocabulary used across multiple mapping projects is a common case
          // and would otherwise pile up gigabytes of duplicate bytes in IDB.
          let contentHash: string | undefined
          let dedupRef: string | undefined
          let bytesToStore: ArrayBuffer = data
          if (source.isVocabularyReference) {
            contentHash = await sha256Hex(new Uint8Array(data))
            const canonical = await getStorage().files.findByHash(contentHash)
            if (canonical) {
              dedupRef = canonical.id
              // Store an empty buffer — readers follow the dedupRef to fetch real bytes.
              bytesToStore = new ArrayBuffer(0)
            }
          }

          const storedFile: StoredFile = {
            id: crypto.randomUUID(),
            dataSourceId: id,
            fileName,
            fileSize: file.size,
            data: bytesToStore,
            createdAt: now,
            ...(contentHash ? { contentHash } : {}),
            ...(dedupRef ? { dedupRef } : {}),
          }
          storedFiles.push(storedFile)
          await getStorage().files.create(storedFile)
        }
        if (storedFiles.length === 1 && source.sourceType === 'database') {
          connectionConfig.fileId = storedFiles[0].id
        } else if (storedFiles.length > 0) {
          connectionConfig.fileIds = storedFiles.map((f) => f.id)
          connectionConfig.fileNames = storedFiles.map((f) => f.fileName)
        }
      }
    }

    // Generate unique alias from name (or use explicit override)
    const existingAliases = aliasesInScope(get().dataSources, useWorkspaceStore.getState().activeWorkspaceId ?? undefined, { instanceWide: !isServerMode() })
    const baseAlias = source.alias ?? generateAlias(localized(source.name, 'en'))
    const alias = ensureUniqueAlias(baseAlias, existingAliases)

    const newSource: DataSource = {
      id,
      alias,
      name: source.name,
      description: source.description,
      sourceType: source.sourceType,
      connectionConfig: connectionConfig as unknown as ConnectionConfig,
      schemaMapping: sanitizeSchemaMapping(source.schemaMapping),
      // Provenance of the copied mapping. The caller passed it and it was dropped:
      // the field was missing from this signature, so a database installed from a
      // published schema recorded nothing about where its schema came from.
      ...(source.schemaSource ? { schemaSource: source.schemaSource } : {}),
      ...(source.schemaOverrides ? { schemaOverrides: source.schemaOverrides } : {}),
      status: 'configuring' as DataSourceStatus,
      ...(source.isVocabularyReference ? { isVocabularyReference: true } : {}),
      ...(source.requireSessionOnly ? { requireSessionOnly: true } : {}),
      // The add dialog has offered these since databases gained badges and a
      // version; they were being passed and dropped on the floor here.
      ...(source.badges?.length ? { badges: source.badges } : {}),
      version: source.version || '0.1.0',
      workspaceId: useWorkspaceStore.getState().activeWorkspaceId ?? undefined,
      ...stampAuthored(),
      // Cross-instance identity, like every other exportable entity: without it a
      // re-imported database matched nothing and landed as a duplicate.
      ...stampLineage(),
      createdAt: now,
      updatedAt: now,
      // Last: a replacement keeps the identity of the row it stands in for, so the
      // stamps above only apply to a genuinely new database. Undefined entries are
      // dropped first — spreading them raw would blank fields the stamps just set.
      ...(source.inherit ? definedOnly(source.inherit) : {}),
    }

    await getStorage().dataSources.create(persisted(newSource))
    set((s) => ({ dataSources: [...s.dataSources, published(newSource)] }))

    // Now that the source row exists on the server, stream its files up. Doing
    // this before creation would 404 (the import endpoint loads the source).
    if (serverFilesToUpload) {
      for (const file of serverFilesToUpload) {
        const fileName = (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name
        await uploadDataSourceFile(id, file, fileName)
      }
    }

    // Server mode: the source lives on the server — no browser WASM mount.
    // External DBs (Postgres/MySQL/Doris) open a live connection; file DBs
    // (DuckDB/SQLite are an `engine`, not a separate sourceType) were uploaded
    // to the blob store above. Either way the schema + counts are read
    // server-side. sourceType is only 'database' | 'fhir'; 'fhir' has no WASM
    // mount path, so gating on 'database' covers every mountable case.
    if (isServerMode() && source.sourceType === 'database') {
      const external = isExternalEngine(connectionConfig.engine)
      const check = Symbol(id)
      firstChecks.set(id, check)
      const testAndRecord = async () => {
        let updated: Partial<DataSource>
        try {
          if (external) {
            const result = await testConnectionOnServer(connectionConfig, newSource.workspaceId)
            if (!result.ok) throw new Error(result.error ?? 'Connection failed')
            updated = { status: 'connected', errorMessage: undefined }
          } else {
            // Only the (free) table count from the schema — no COUNT(*) on connect,
            // so huge databases aren't scanned. Row counts wait for "Load statistics".
            const stats = await engine.computeStats(id, source.schemaMapping, false)
            updated = { status: 'connected', errorMessage: undefined, stats }
          }
        } catch (err) {
          updated = {
            status: 'error',
            errorMessage: err instanceof Error ? err.message : String(err),
          }
        }
        // A re-test of an edited connection answered first: it knows better.
        if (firstChecks.get(id) !== check) return
        firstChecks.delete(id)
        await getStorage().dataSources.update(id, updated)
        set((s) => ({
          dataSources: s.dataSources.map((ds) =>
            ds.id === id ? { ...ds, ...updated } : ds,
          ),
        }))
      }
      // An external server can take long to answer: the database exists meanwhile,
      // 'configuring' on its card, and nobody waits for it.
      if (external) testAndRecord().catch((err) => console.error('Failed to record a connection check:', err))
      else await testAndRecord()
      return id
    }

    // Mount in DuckDB and compute stats
    try {
      if (useFileHandles) {
        await withTimeout(engine.mountDataSourceFromHandles(newSource, storedHandles), MOUNT_TIMEOUT, 'mountDataSourceFromHandles')
      } else {
        await withTimeout(engine.mountDataSource(newSource, storedFiles), MOUNT_TIMEOUT, 'mountDataSource')
      }
      mountedSources.add(id)
      const stats = await withTimeout(engine.computeStats(id, source.schemaMapping), STATS_TIMEOUT, 'computeStats')
      const updated: Partial<DataSource> = { status: 'connected', stats, errorMessage: undefined }
      await getStorage().dataSources.update(id, updated)
      set((s) => ({
        dataSources: s.dataSources.map((ds) =>
          ds.id === id ? { ...ds, ...updated } : ds,
        ),
      }))
    } catch (err) {
      handleDuckDBError(err)
      console.error('Failed to mount data source:', err)
      const errorMessage = err instanceof Error ? err.message : String(err)
      const updated: Partial<DataSource> = { status: 'error', errorMessage }
      await getStorage().dataSources.update(id, updated)
      set((s) => ({
        dataSources: s.dataSources.map((ds) =>
          ds.id === id ? { ...ds, ...updated } : ds,
        ),
      }))
    }

    return id
  },

  updateDataSource: async (id, rawChanges) => {
    // A mapping attached to a source is interpolated into SQL by every
    // warehouse query, and reaches here from an imported or cloned workspace as
    // readily as from the editor — validate its identifiers first.
    const changes = { ...rawChanges }
    if (changes.schemaMapping) changes.schemaMapping = sanitizeSchemaMapping(changes.schemaMapping)
    if (changes.schemaOverrides) changes.schemaOverrides = sanitizeSchemaOverrides(changes.schemaOverrides) ?? null
    // Await persistence: a follow-up retest reads the stored (encrypted)
    // password server-side, so the write must land before it runs.
    await getStorage().dataSources.update(id, persisted(changes))
    // `schemaMapping` in `changes` is a new BASE (a preset copy): re-applied the
    // overrides on top, like every published row.
    set((s) => ({
      dataSources: s.dataSources.map((d) =>
        d.id === id
          ? published({ ...d, schemaMapping: d.schemaBaseMapping ?? d.schemaMapping, ...persisted(changes), schemaBaseMapping: undefined, updatedAt: new Date().toISOString() })
          : d,
      ),
    }))
    // SQL that is new to this person, even saved by them from a preset, waits for
    // their acceptance like anyone's. The server alone knows what they accepted.
    if (isServerMode() && (changes.schemaMapping || 'schemaOverrides' in changes)) {
      const stored = await getStorage().dataSources.getById(id)
      set((s) => ({
        dataSources: s.dataSources.map((d) => (d.id === id ? published({ ...d, unacceptedFreeSql: stored?.unacceptedFreeSql }) : d)),
      }))
    }
  },

  markFreeSqlAccepted: (id) => {
    set((s) => ({
      dataSources: s.dataSources.map((d) => (d.id === id ? published({ ...d, unacceptedFreeSql: [] }) : d)),
    }))
  },

  recordRowCounts: async (id, counts) => {
    const ds = get().dataSources.find((d) => d.id === id)
    if (!ds) return
    const known = definedOnly(counts)
    if (Object.entries(known).every(([k, v]) => ds.stats?.[k as keyof typeof known] === v)) return
    const updated: Partial<DataSource> = { stats: { ...ds.stats, ...known } as DataSourceStats }
    await getStorage().dataSources.update(id, updated)
    set((s) => ({
      dataSources: s.dataSources.map((d) => (d.id === id ? { ...d, ...updated } : d)),
    }))
  },

  refreshPatientCount: async (id, opts) => {
    const ds = get().dataSources.find((d) => d.id === id)
    const patient = ds?.schemaMapping ? classRelation(ds.schemaMapping, 'patient') : undefined
    if (!ds || !patient || ds.status !== 'connected' || countingSources.has(id)) return
    if (!opts?.force && ds.stats?.patientCount != null) return
    countingSources.add(id)
    try {
      const rows = await inCountQueue(() => engine.queryDataSource(id, `SELECT COUNT(*) AS n FROM ${patient.name}`, { origin: `Database “${localized(ds.name, 'en') || ds.alias}” · Patient count` }))
      const n = Number(rows[0]?.n)
      if (Number.isFinite(n)) await get().recordRowCounts(id, { patientCount: n })
    } catch {
      // A card without a count is the state it was already in.
    } finally {
      countingSources.delete(id)
    }
  },

  rebuildFromSchema: async (id) => {
    const ds = get().dataSources.find((d) => d.id === id)
    const ddl = ds?.schemaMapping?.ddl
    if (!ds || !ddl) return
    set((s) => ({
      dataSources: s.dataSources.map((d) =>
        d.id === id ? { ...d, status: 'configuring' as DataSourceStatus } : d,
      ),
    }))
    try {
      if (isServerMode()) {
        await createFromDdlOnServer(id, ddl)
      } else {
        await withTimeout(engine.mountEmptyFromDDL(id, ddl, ds.alias), MOUNT_TIMEOUT, 'mountEmptyFromDDL')
        mountedSources.add(id)
      }
      const stats = await withTimeout(engine.computeStats(id, ds.schemaMapping), STATS_TIMEOUT, 'computeStats')
      const updated: Partial<DataSource> = { status: 'connected', stats, errorMessage: undefined }
      await getStorage().dataSources.update(id, updated)
      set((s) => ({
        dataSources: s.dataSources.map((d) => (d.id === id ? { ...d, ...updated } : d)),
      }))
    } catch (err) {
      handleDuckDBError(err)
      const updated: Partial<DataSource> = {
        status: 'error',
        errorMessage: err instanceof Error ? err.message : String(err),
      }
      await getStorage().dataSources.update(id, updated)
      set((s) => ({
        dataSources: s.dataSources.map((d) => (d.id === id ? { ...d, ...updated } : d)),
      }))
      throw err
    }
  },

  retestDataSource: async (id, opts) => {
    if (!isServerMode()) return
    engine.forgetSourceTables(id)
    const ds = get().dataSources.find((d) => d.id === id)
    if (!ds) return
    if (!opts?.background) {
      set((s) => ({
        dataSources: s.dataSources.map((d) =>
          d.id === id ? { ...d, status: 'configuring' as DataSourceStatus } : d,
        ),
      }))
    }
    // A file source (Parquet/CSV/DuckDB/SQLite) has no live connection to test:
    // the server attaches its files on demand, and /retest only knows external
    // engines — it would answer `ok: false` and mark a perfectly good database
    // as broken. Reading its schema back IS the test: tables mean it works.
    // Without this branch a file database had no way out of 'configuring',
    // which gates the Schema tab while the Statistics tab happily queries it.
    const fileEngine = (ds.connectionConfig as { engine?: string } | undefined)?.engine
    if (ds.sourceType !== 'database' || fileEngine === 'duckdb' || fileEngine === 'sqlite') {
      let fileUpdate: Partial<DataSource>
      try {
        const tables = await fetchDataSourceSchema(id)
        fileUpdate = tables.length > 0
          ? { status: 'connected', errorMessage: undefined, stats: { ...ds.stats, tableCount: tables.length } }
          : { status: 'disconnected', errorMessage: DB_ERROR_NO_DATA_ON_IMPORT }
      } catch (e) {
        fileUpdate = { status: 'error', errorMessage: e instanceof Error ? e.message : String(e) }
      }
      await getStorage().dataSources.update(id, fileUpdate)
      set((s) => ({
        dataSources: s.dataSources.map((d) => (d.id === id ? { ...d, ...fileUpdate } : d)),
      }))
      return
    }
    let result
    try {
      result = await retestConnectionOnServer(id, { promptLogin: !opts?.background })
    } catch (e) {
      // Nothing was learned (no login yet, or the request failed): put back what
      // the row said, instead of leaving it stuck on 'configuring'.
      set((s) => ({
        dataSources: s.dataSources.map((d) => (d.id === id ? { ...d, status: ds.status, errorMessage: ds.errorMessage } : d)),
      }))
      if (opts?.background) return
      throw e
    }
    // The connection alone: the tables are read by the pages that show them.
    const updated: Partial<DataSource> = result.ok
      ? { status: 'connected', errorMessage: undefined }
      : { status: 'error', errorMessage: result.error ?? 'Connection failed' }
    firstChecks.delete(id)
    await getStorage().dataSources.update(id, updated)
    set((s) => ({
      dataSources: s.dataSources.map((d) => (d.id === id ? { ...d, ...updated } : d)),
    }))
  },

  removeDataSource: async (id, opts) => {
    // Unmount from DuckDB
    if (mountedSources.has(id)) {
      try {
        await engine.unmountDataSource(id)
      } catch {
        // Ignore unmount errors
      }
      mountedSources.delete(id)
    }

    // Unlink from all projects that reference this data source
    const appStore = useAppStore.getState()
    for (const project of appStore._projectsRaw) {
      if (project.linkedDataSourceIds?.includes(id)) {
        appStore.unlinkDataSource(project.uid, id)
      }
    }

    // Delete files/handles, stats cache, and data source from IDB
    await getStorage().files.deleteByDataSource(id)
    await getStorage().fileHandles.deleteByDataSource(id)
    await getStorage().databaseStatsCache.delete(id)
    // The database's own cohorts and patient board go with it. The server
    // cascades; the browser's storage has no foreign keys, so they go here.
    if (!isServerMode()) {
      const storage = getStorage()
      for (const c of await storage.cohorts.getByDatabase(id)) await storage.cohorts.delete(c.id)
      for (const board of await storage.patientDashboards.getByDatabase(id)) {
        for (const tab of await storage.patientDashboardTabs.getByDashboard(board.id)) {
          await storage.patientDashboardWidgets.deleteByTab(tab.id)
        }
        await storage.patientDashboardTabs.deleteByDashboard(board.id)
        await storage.patientDashboards.delete(board.id)
      }
    }
    if (opts?.deleteData && isServerMode()) await deleteDataSourceOnServer(id, { deleteData: true })
    else await getStorage().dataSources.delete(id)
    useCohortStore.setState((s) => ({ cohorts: s.cohorts.filter((c) => c.ownerDataSourceId !== id) }))

    // Entities pointing at this database keep their now-dangling `dataSourceId`:
    // `resolveProjectSource` drops it for them, and clearing it here would lose
    // the user's choice when the database is only briefly gone (a re-import).
    set((s) => ({ dataSources: s.dataSources.filter((d) => d.id !== id) }))
  },

  deriveIntoNewDatabase: async ({ parentId, name, path, request }) => {
    const parent = get().dataSources.find((d) => d.id === parentId)
    if (!parent) throw new Error('unknown database')
    const id = crypto.randomUUID()
    const now = new Date().toISOString()
    const existingAliases = aliasesInScope(get().dataSources, parent.workspaceId, { instanceWide: !isServerMode() })
    const created: DataSource = {
      id,
      ...derivedDatabaseRow(parent, name, existingAliases),
      ...stampAuthored(),
      ...stampLineage(),
      createdAt: now,
      updatedAt: now,
    }
    await getStorage().dataSources.create(persisted(created))
    set((s) => ({ dataSources: [...s.dataSources, published(created)] }))
    try {
      const job = await deriveOnServer(parentId, { ...request, target: { kind: 'new-database', dataSourceId: id, path } })
      return { job, dataSourceId: id }
    } catch (err) {
      // Refused before any job started: left in place it would be an empty
      // database named after the cohort.
      await get().removeDataSource(id).catch(() => {})
      throw err
    }
  },

  runDerivation: (parentId, request) => deriveOnServer(parentId, request),

  derivationFinished: async (job) => {
    const result = job.result as unknown as DerivationJobResult | null | undefined
    // The row list first: a first build that failed was removed server-side,
    // and a declared SQL schema is a row this store has never seen.
    await get().loadDataSources(true)
    if (result) {
      await rereadSources(set, [result.targetId, ...(result.dataSourceId ? [result.dataSourceId] : [])])
      if (result.cohortId) await useCohortStore.getState().reloadCohort(result.cohortId).catch(() => {})
    }
  },

  applyRemoteChange: async (id, deleted) => {
    await get().loadDataSources(true)
    if (!deleted) await rereadSources(set, [id])
  },

  createEmptyDatabase: async (source) => {
    const id = crypto.randomUUID()
    const now = new Date().toISOString()

    // Front-only keeps the tables in the browser's own DuckDB (in-memory).
    // In server mode they must exist on disk, so the server materialises a
    // managed file from the DDL below and flags the config `managed`.
    const connectionConfig: DatabaseConnectionConfig = isServerMode()
      ? { engine: 'duckdb', managed: true }
      : { engine: 'duckdb', inMemory: true }

    // Generate unique alias
    const existingAliases = aliasesInScope(get().dataSources, useWorkspaceStore.getState().activeWorkspaceId ?? undefined, { instanceWide: !isServerMode() })
    const baseAlias = source.alias ?? generateAlias(localized(source.name, 'en'))
    const alias = ensureUniqueAlias(baseAlias, existingAliases)

    const newSource: DataSource = {
      id,
      alias,
      name: source.name,
      description: source.description,
      sourceType: 'database',
      connectionConfig: connectionConfig as unknown as ConnectionConfig,
      schemaMapping: sanitizeSchemaMapping(source.schemaMapping),
      ...(source.schemaSource ? { schemaSource: source.schemaSource } : {}),
      status: 'configuring' as DataSourceStatus,
      workspaceId: useWorkspaceStore.getState().activeWorkspaceId ?? undefined,
      ...stampAuthored(),
      // Cross-instance identity, like every other exportable entity: without it a
      // re-imported database matched nothing and landed as a duplicate.
      ...stampLineage(),
      createdAt: now,
      updatedAt: now,
    }

    await getStorage().dataSources.create(persisted(newSource))
    set((s) => ({ dataSources: [...s.dataSources, published(newSource)] }))

    try {
      if (isServerMode()) {
        const created = await createFromDdlOnServer(id, source.ddl, source.managedPath)
        // The server stamps where the file landed; keep it, so the next edit of
        // this source does not send a config without it.
        if (created?.connectionConfig) {
          set((s) => ({
            dataSources: s.dataSources.map((ds) =>
              ds.id === id ? { ...ds, connectionConfig: created.connectionConfig! } : ds,
            ),
          }))
        }
      } else {
        await withTimeout(engine.mountEmptyFromDDL(id, source.ddl, alias), MOUNT_TIMEOUT, 'mountEmptyFromDDL')
        mountedSources.add(id)
      }
      const stats = await withTimeout(engine.computeStats(id, source.schemaMapping), STATS_TIMEOUT, 'computeStats')
      const updated: Partial<DataSource> = { status: 'connected', stats, errorMessage: undefined }
      await getStorage().dataSources.update(id, updated)
      set((s) => ({
        dataSources: s.dataSources.map((ds) =>
          ds.id === id ? { ...ds, ...updated } : ds,
        ),
      }))
    } catch (err) {
      handleDuckDBError(err)
      console.error('Failed to create empty database:', err)
      // Left in place, a rebuild would recreate it in Linkr's data folder — not
      // where the user asked. Undo and let the dialog say why.
      if (source.managedPath) {
        await get().removeDataSource(id).catch(() => {})
        throw err
      }
      const errorMessage = err instanceof Error ? err.message : String(err)
      const updated: Partial<DataSource> = { status: 'error', errorMessage }
      await getStorage().dataSources.update(id, updated)
      set((s) => ({
        dataSources: s.dataSources.map((ds) =>
          ds.id === id ? { ...ds, ...updated } : ds,
        ),
      }))
    }

    return id
  },

  testConnection: async (id) => {
    // Server mode: nothing mounts in the browser. The server owns the connection
    // and runs queries; re-validating goes through retestDataSource, not a WASM
    // mount. Callers that just want to run SQL don't need to do anything here.
    if (isServerMode()) return
    const ds = get().dataSources.find((d) => d.id === id)
    if (!ds || busySources.has(id)) return

    busySources.add(id)
    // Only while there is something to configure. Announcing `configuring` for an
    // already-mounted source made every consumer that gates on `connected` tear
    // its content down for the length of a check that had nothing to do — the
    // schema browser calls this on mount, so it unmounted itself mid-listing and
    // came straight back, over and over.
    const needsMount = !mountedSources.has(id)
    if (needsMount) {
      set((s) => ({
        dataSources: s.dataSources.map((d) =>
          d.id === id ? { ...d, status: 'configuring' as DataSourceStatus } : d,
        ),
      }))
    }

    try {
      // Through the shared registry: the schema browser calls this and lists the
      // tables in the same tick, and a second mount of its own interleaved the
      // two schema drops and ATTACHes ("database ds_… already exists").
      await get().ensureMounted(id)

      const stats = await withTimeout(engine.computeStats(id, ds.schemaMapping), STATS_TIMEOUT, 'computeStats')
      const updated: Partial<DataSource> = { status: 'connected', stats, errorMessage: undefined }
      await getStorage().dataSources.update(id, updated)
      set((s) => ({
        dataSources: s.dataSources.map((d) =>
          d.id === id ? { ...d, ...updated } : d,
        ),
      }))
    } catch (err) {
      handleDuckDBError(err)
      console.error('[testConnection] failed:', err)
      const errorMessage = err instanceof Error ? err.message : String(err)
      const updated: Partial<DataSource> = { status: 'error', errorMessage }
      await getStorage().dataSources.update(id, updated)
      set((s) => ({
        dataSources: s.dataSources.map((d) =>
          d.id === id ? { ...d, ...updated } : d,
        ),
      }))
    } finally {
      busySources.delete(id)
    }
  },

  invalidateMount: async (id) => {
    engine.forgetSourceTables(id, { schema: true })
    if (isServerMode() || !mountedSources.has(id)) return
    try {
      await engine.unmountDataSource(id)
    } catch {
      // Ignore — may already be unmounted
    }
    mountedSources.delete(id)
  },

  disconnectDataSource: async (id) => {
    const ds = get().dataSources.find((d) => d.id === id)
    if (!ds || ds.status === 'disconnected') return

    try {
      await engine.unmountDataSource(id)
    } catch {
      // Ignore — may already be unmounted
    }
    mountedSources.delete(id)

    const updated: Partial<DataSource> = { status: 'disconnected' }
    await getStorage().dataSources.update(id, updated)
    set((s) => ({
      dataSources: s.dataSources.map((d) =>
        d.id === id ? { ...d, ...updated } : d,
      ),
    }))
  },

  mountProjectSources: async (projectUid: string) => {
    // Server mode: sources are queried server-side, nothing is mounted in the
    // browser (mounting would download the file bytes — the very thing we avoid).
    if (isServerMode()) return

    /**
     * A source with nothing to mount, recorded as such.
     *
     * These two branches used to `continue` in silence, which left whatever
     * status the row already carried — `configuring` for a freshly seeded
     * database — with no console trace and no path back: the source is never
     * added to `mountedSources`, so every later call repeats the same no-op.
     * The UI then read "Not connected" for good, and the Schema tab stayed on
     * its "connect the database" placeholder.
     */
    const markUnmountable = async (id: string, reason: string) => {
      console.warn(`[mountProjectSources] ${id}: ${reason}`)
      const updated: Partial<DataSource> = { status: 'disconnected', errorMessage: reason }
      await getStorage().dataSources.update(id, updated)
      set((s) => ({
        dataSources: s.dataSources.map((d) => (d.id === id ? { ...d, ...updated } : d)),
      }))
      busySources.delete(id)
    }
    const linkedIds = useAppStore.getState().getProjectLinkedDataSourceIds(projectUid)
    // `mountingPromises` counts as busy too: ensureMounted (every front-only
    // query) mounts under that registry alone, and without this we started a
    // second mount of a source it already had in flight.
    const candidateIds = get().dataSources
      .filter((ds) => linkedIds.includes(ds.id) && !mountedSources.has(ds.id)
        && !busySources.has(ds.id) && !mountingPromises.has(ds.id))
      .map((ds) => ds.id)

    await dataSeedSettled()
    for (const id of candidateIds) {
      if (busySources.has(id) || mountingPromises.has(id)) continue
      if (mountedSources.has(id) || adoptSeedMount(id)) continue
      // Read back after the seed, as ensureMounted does: the copy taken before
      // it predates the seed's connection (no file list yet).
      const inStore = get().dataSources.find((d) => d.id === id)
      const stored = await getStorage().dataSources.getById(id).catch(() => undefined)
      const ds = inStore && stored ? { ...inStore, connectionConfig: stored.connectionConfig } : inStore ?? stored
      if (!ds || busySources.has(id) || mountingPromises.has(id) || mountedSources.has(id)) continue
      busySources.add(ds.id)
      const config = ds.connectionConfig as DatabaseConnectionConfig
      try {
        let skip: 'no-handles' | 'no-files' | 'denied' | undefined
        // The mount itself goes through the shared registry, so ensureMounted —
        // which every front-only query now goes through — joins this one instead
        // of starting a second mount of the same source. The two used to guard
        // themselves separately (busySources here, mountingPromises there), and
        // a page reached directly ran both at once: one ATTACHed a database the
        // other had just ATTACHed, and the query died with "database with name
        // ds_… already exists". Visiting Databases first mounted everything
        // before any page asked, which is why that looked like a workaround.
        const mount = (async () => {
          if (config.inMemory && ds.schemaMapping?.ddl) {
            await withTimeout(engine.mountEmptyFromDDL(ds.id, ds.schemaMapping.ddl, ds.alias), MOUNT_TIMEOUT, 'mountEmptyFromDDL')
          } else if (config.useFileHandles) {
            const handles = await getStorage().fileHandles.getByDataSource(ds.id)
            if (handles.length === 0) { skip = 'no-handles'; return }
            const granted = await engine.requestHandlePermissions(handles)
            if (!granted) { skip = 'denied'; return }
            await withTimeout(engine.mountDataSourceFromHandles(ds, handles), MOUNT_TIMEOUT, 'mountDataSourceFromHandles')
          } else {
            const files = await getStorage().files.getByDataSource(ds.id)
            if (files.length === 0) { skip = 'no-files'; return }
            await withTimeout(engine.mountDataSource(ds, files), MOUNT_TIMEOUT, 'mountDataSource')
          }
          mountedSources.add(ds.id)
        })()
        mountingPromises.set(ds.id, mount)
        try {
          await mount
        } finally {
          mountingPromises.delete(ds.id)
        }

        if (skip === 'no-handles') { await markUnmountable(ds.id, 'no file handles stored'); continue }
        if (skip === 'no-files') { await markUnmountable(ds.id, 'no files stored'); continue }
        if (skip === 'denied') {
          const updated: Partial<DataSource> = { status: 'disconnected' }
          await getStorage().dataSources.update(ds.id, updated)
          set((s) => ({
            dataSources: s.dataSources.map((d) =>
              d.id === ds.id ? { ...d, ...updated } : d,
            ),
          }))
          busySources.delete(ds.id)
          continue
        }
        const stats = await withTimeout(engine.computeStats(ds.id, ds.schemaMapping), STATS_TIMEOUT, 'computeStats')
        const updated: Partial<DataSource> = { status: 'connected', stats, errorMessage: undefined }
        await getStorage().dataSources.update(ds.id, updated)
        set((s) => ({
          dataSources: s.dataSources.map((d) =>
            d.id === ds.id ? { ...d, ...updated } : d,
          ),
        }))
      } catch (err) {
        handleDuckDBError(err)
        console.error(`[mountProjectSources] failed ${ds.id}:`, err)
        const errorMessage = err instanceof Error ? err.message : String(err)
        const errUpdated: Partial<DataSource> = { status: 'error', errorMessage }
        await getStorage().dataSources.update(ds.id, errUpdated)
        set((s) => ({
          dataSources: s.dataSources.map((d) =>
            d.id === ds.id ? { ...d, ...errUpdated } : d,
          ),
        }))
      } finally {
        busySources.delete(ds.id)
      }
    }
  },

  reconnectDataSource: async (id) => {
    // Server mode: no browser-side FS Access handles to re-permission.
    if (isServerMode()) return
    const ds = get().dataSources.find((d) => d.id === id)
    if (!ds || busySources.has(id)) return
    const config = ds.connectionConfig as DatabaseConnectionConfig
    if (!config.useFileHandles) return

    busySources.add(id)
    set((s) => ({
      dataSources: s.dataSources.map((d) =>
        d.id === id ? { ...d, status: 'configuring' as DataSourceStatus } : d,
      ),
    }))

    try {
      const handles = await getStorage().fileHandles.getByDataSource(id)
      const granted = await engine.requestHandlePermissions(handles)
      if (!granted) {
        const updated: Partial<DataSource> = { status: 'disconnected' }
        await getStorage().dataSources.update(id, updated)
        set((s) => ({
          dataSources: s.dataSources.map((d) =>
            d.id === id ? { ...d, ...updated } : d,
          ),
        }))
        return
      }
      await withTimeout(engine.mountDataSourceFromHandles(ds, handles), MOUNT_TIMEOUT, 'mountDataSourceFromHandles')
      mountedSources.add(id)
      const stats = await withTimeout(engine.computeStats(id, ds.schemaMapping), STATS_TIMEOUT, 'computeStats')
      const updated: Partial<DataSource> = { status: 'connected', stats, errorMessage: undefined }
      await getStorage().dataSources.update(id, updated)
      set((s) => ({
        dataSources: s.dataSources.map((d) =>
          d.id === id ? { ...d, ...updated } : d,
        ),
      }))
    } catch (err) {
      handleDuckDBError(err)
      console.error('Reconnect failed:', err)
      const errorMessage = err instanceof Error ? err.message : String(err)
      const updated: Partial<DataSource> = { status: 'error', errorMessage }
      await getStorage().dataSources.update(id, updated)
      set((s) => ({
        dataSources: s.dataSources.map((d) =>
          d.id === id ? { ...d, ...updated } : d,
        ),
      }))
    } finally {
      busySources.delete(id)
    }
  },

  ensureMounted: async (id) => {
    // Server mode: nothing is mounted in the browser — the server holds the data
    // and runs queries. Callers (e.g. stats) proceed straight to server queries.
    if (isServerMode()) return
    if (mountedSources.has(id)) return
    // Deduplicate concurrent mount calls for the same source
    const existing = mountingPromises.get(id)
    if (existing) return existing
    // A first visit's data seed writes and mounts these very databases: mounting
    // one meanwhile read a row or files still being written (lib/data-seed-gate.ts).
    // Waited for, then the connection is read back from storage: the store's copy
    // predates the seed (no file list) until App reloads it.
    await dataSeedSettled()
    if (mountedSources.has(id) || adoptSeedMount(id)) return
    const pending = mountingPromises.get(id)
    if (pending) return pending
    // Registered before anything is awaited, so a concurrent caller joins it.
    const promise = (async () => {
      const inStore = get().dataSources.find((d) => d.id === id)
      const stored = await getStorage().dataSources.getById(id)
      const ds = inStore && stored ? { ...inStore, connectionConfig: stored.connectionConfig } : inStore ?? stored
      if (!ds) throw new Error(`Data source ${id} not found`)
      // Every front-only query lands here through the mount guard, so without this
      // a database the user had just disconnected came straight back on the next
      // query. Connecting is explicit: testConnection flips the status first.
      if (ds.status === 'disconnected') {
        throw new Error(`Data source "${localized(ds.name, 'en')}" is disconnected — connect it first`)
      }
      const config = ds.connectionConfig as DatabaseConnectionConfig
      if (config.vocabularyLibrary) {
        const { libraryMountPlan } = await import('@/lib/vocabulary-library/library')
        const plan = libraryMountPlan(ds, get().dataSources)
        for (const owner of plan.owners) await get().ensureMounted(owner.dataSourceId)
        await withTimeout(engine.mountVocabularyLibrary(ds, plan.owners, plan.sharedFromId), MOUNT_TIMEOUT, 'mountVocabularyLibrary')
      } else if (config.inMemory && ds.schemaMapping?.ddl) {
        await withTimeout(engine.mountEmptyFromDDL(id, ds.schemaMapping.ddl, ds.alias), MOUNT_TIMEOUT, 'mountEmptyFromDDL')
      } else if (config.useFileHandles) {
        const handles = await getStorage().fileHandles.getByDataSource(id)
        const granted = await engine.requestHandlePermissions(handles)
        if (!granted) throw new Error('File access permission denied')
        await withTimeout(engine.mountDataSourceFromHandles(ds, handles), MOUNT_TIMEOUT, 'mountDataSourceFromHandles')
      } else {
        const files = await getStorage().files.getByDataSource(id)
        await withTimeout(engine.mountDataSource(ds, files), MOUNT_TIMEOUT, 'mountDataSource')
      }
      mountedSources.add(id)
    })()
    mountingPromises.set(id, promise)
    try {
      await promise
    } finally {
      mountingPromises.delete(id)
    }
  },
}))

// Every front-only query now waits for its source to be mounted, instead of
// each caller having to remember to call ensureMounted first.
engine.setMountGuard((id) => useDataSourceStore.getState().ensureMounted(id))
// A failed query may be a connection gone (a database dropped, a password
// changed): re-tested in the background, at most once a minute per database, so
// the page says so rather than each query failing on its own.
const QUERY_FAILURE_RETEST_MS = 60_000
const lastFailureRetest = new Map<string, number>()
engine.setQueryFailureHook((id) => {
  const store = useDataSourceStore.getState()
  if (store.dataSources.find((d) => d.id === id)?.status !== 'connected') return
  const now = Date.now()
  if (now - (lastFailureRetest.get(id) ?? 0) < QUERY_FAILURE_RETEST_MS) return
  lastFailureRetest.set(id, now)
  void store.retestDataSource(id, { background: true }).catch(() => {})
})
engine.setMappingResolver((id) => useDataSourceStore.getState().dataSources.find((d) => d.id === id)?.schemaMapping)
