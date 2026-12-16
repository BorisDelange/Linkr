# Linkr v2 — Architecture Reference

## Repository Structure

```
linkr/
├── apps/
│   ├── web/                      # React frontend (Vite + TypeScript)
│   │   └── src/
│   │       ├── app/              # App entry (App.tsx: routing, providers, WorkspaceGuard)
│   │       ├── components/
│   │       │   ├── ui/           # shadcn/ui components
│   │       │   ├── layout/       # Sidebar, Header, StatusBar
│   │       │   ├── editor/       # CodeEditor, MarkdownRenderer, MarkdownToolbar, CellOutput
│   │       │   └── terminal/     # TerminalPanel (xterm.js)
│   │       ├── features/         # Domain modules (see Component Organization below)
│   │       ├── stores/           # Zustand state stores
│   │       ├── hooks/            # Custom React hooks
│   │       ├── lib/
│   │       │   ├── duckdb/       # DuckDB-WASM engine, OMOP queries, stats, cohort, DQ
│   │       │   ├── runtimes/     # Pyodide + WebR execution engines + bridge + shared-fs
│   │       │   ├── storage/      # IndexedDB persistence layer (idb)
│   │       │   ├── plugins/      # Plugin system (registry, builtin widgets)
│   │       │   ├── concept-mapping/ # Concept mapping queries + export
│   │       │   ├── dcat-ap/      # DCAT-AP catalog vocabulary, JSON-LD, HTML export
│   │       │   ├── format-helpers.ts # Date/gender formatting, SQL escaping (escSql)
│   │       │   ├── entity-io.ts  # Import/export for projects and plugins (ZIP)
│   │       │   ├── fuzzy-search.ts   # Shared fuzzy search SQL helper (buildFuzzySearchSql)
│   │       │   └── sanitize.ts   # HTML sanitizer for dangerouslySetInnerHTML
│   │       ├── types/            # TypeScript type definitions
│   │       └── locales/          # i18n JSON files (en.json, fr.json)
│   └── api/                      # FastAPI backend (Python 3.12+)
│       └── app/
│           ├── core/             # logging, database, security
│           ├── models/           # SQLAlchemy models
│           ├── schemas/          # Pydantic schemas
│           ├── api/v1/routes/    # REST routes, one file per area
│           └── services/         # execution, data, git, exports
├── packages/
│   ├── default-plugins/          # Built-in analysis plugins (table1, plot-builder)
│   ├── linkr-format/             # What a valid entity IS: schemas, id/key derivation,
│   │                             #   validator, authoring serializer. No I/O, no deps —
│   │                             #   usable from the browser, Node and CI alike.
│   ├── linkr-mcp/                # MCP server `linkr`: drives a running instance (REST)
│   ├── linkr-py/                 # Python client library for IDE scripts
│   └── linkr-r/                  # R client library for IDE scripts
├── docker/                       # Docker configs
└── docs/                         # Documentation (index: docs/README.md)
```

---

## Navigation Architecture

The app uses a **3-level hierarchy**: App → Workspace → Project. The sidebar switches context based on `activeWorkspaceId` and `activeProjectUid`.

### App-level (`/`)
```
/ Home
/workspaces
/catalog
/settings
```

### Workspace-level (`/workspaces/:wsUid/...`)
```
home, projects, wiki, plugins
warehouse/
  schemas, databases, catalog, data-quality, concept-mapping, etl, sql-scripts
versioning
settings
```

### Project-level (`/workspaces/:wsUid/projects/:uid/...`)
```
summary, ide, pipeline
warehouse/  databases, concepts, cohorts, patient-data
lab/        datasets, dashboards/:id, reports (stub)
versioning
settings
```

---

## Data Flow

- **Warehouse** = OMOP long-format, read-only. Concepts, cohorts, data quality.
- **Pipeline** = Transforms (long → wide). Source never modified. Each transform is meant to produce a new output dataset; today the Lab Pipeline page only edits the diagram, nothing executes it.
- **Lab** = Wide-format analytics. IDE, dashboards, statistical analyses.
- Two entry points to datasets: (1) warehouse → pipeline → dataset, (2) direct import (CSV, Excel, Parquet).

---

## Dual Deployment

Where each mode fits in a clinical data warehouse (server mode = the per-project SPE deployment; client-only = demos and open/synthetic data only): `docs/deployment-context.md`.

Via `queryDataSource(dataSourceId, sql)` abstraction:
- **Local mode**: DuckDB-WASM + Pyodide + webR + IndexedDB (static site, no backend)
- **Server mode**: FastAPI + SQLite (default) or PostgreSQL

All data sources are mounted as DuckDB schemas (`ds_<id>`).

---

## Component Organization

```
features/
├── workspaces/        # list, home, settings, create dialog
├── wiki/              # page editor, tree sidebar, search, history, attachments
├── warehouse/         # Workspace-level warehouse:
│   ├── etl/           # ETL builder (script editor, vocabulary, profiling)
│   ├── concept-mapping/ # Mapping editor, concept sets, progress, export
│   ├── data-quality/  # Rule sets, checks, quality profiles, run history, scoring
│   ├── catalog/       # DCAT-AP, anonymization, export
│   └── sql-scripts/   # Editor, execution, list
├── projects/
│   ├── summary/       # Overview (entity counts), Readme editor, Tasks
│   ├── pipeline/      # React Flow DAG canvas, node palette, config panel
│   ├── files/         # IDE: file tree, Monaco, RmdNotebook, IpynbNotebook, terminal
│   ├── warehouse/     # Project-level warehouse:
│   │   ├── databases/ # Database cards, import dialog, stats dashboard
│   │   ├── concepts/  # OMOP concept browser (TanStack Table, SQL pagination)
│   │   ├── subsets/   # Cohort builder (criteria: age, sex, concept, period, duration)
│   │   ├── cohorts/   # ATLAS-style cohort builder, SQL generation, results
│   │   └── patient-data/ # Patient timeline, built-in widgets, plugin executor
│   ├── lab/
│   │   ├── datasets/  # Dataset management, Table1/KeyIndicator/PlotBuilder analyses
│   │   └── dashboard/ # react-grid-layout, widget renderers (inline code, plugin)
│   └── versioning/    # Git-like versioning (remote git, export — server only)
└── settings/          # Users, organizations, plugin editor, schema presets ERD
```

---

## State Management (Zustand Stores)

The main stores; `apps/web/src/stores/` holds more.

| Store | Responsibility |
|-------|---------------|
| `useAppStore` | Projects, active project/workspace, user, UI prefs, editor settings |
| `useWorkspaceStore` | Workspaces (containers, git remote config) |
| `useOrganizationStore` | Organizations (author metadata, institutional info) |
| `useDataSourceStore` | Data sources, file uploads, DuckDB mounting, schema mapping |
| `useCohortStore` | Cohort definitions and results |
| `usePipelineStore` | Pipeline DAG (nodes, edges, execution state) |
| `useDashboardStore` | Dashboards, tabs, widgets, layout persistence |
| `useDatasetStore` | Dataset files, data cache, column metadata, analyses |
| `useFileStore` | IDE file tree, content, execution state, output cache |
| `useConnectionStore` | IDE database connections |
| `usePatientChartStore` | Patient selection, chart tabs, widget configs |
| `useVersioningStore` | Commits, remote git, branches, export |
| `usePluginEditorStore` | Plugin file editing, metadata, testing |
| `useRuntimeStore` | Code execution environment state (Pyodide/WebR) |
| `useSharedFsStore` | File System Access API handles + shared virtual filesystem |
| `useShortcutStore` | Keyboard shortcut definitions |
| `useWikiStore` | Wiki pages, hierarchies, snapshots (workspace-level) |
| `useEtlStore` | ETL pipelines, files, execution results, run logs |
| `useDqStore` | Data quality rule sets, checks, run history |
| `useDqProfileStore` | Quality profiles, the checks of the rule sets they draw from, their run history |
| `useConceptMappingStore` | Concept sets, mapping projects, mappings |
| `useCatalogStore` | Data catalogs, service mappings, dimension configs |
| `useSqlScriptsStore` | Workspace SQL script files, execution state |
| `useWorkspaceVersioningStore` | Workspace-level versioning (git remote, branches) |

---

## Project File Structure (Canonical)

Each project: **IDE view = Export ZIP = Git repo**

```
my-project/
├── entity.json               # Project metadata + identity (declares "type": "project")
├── README.md
├── tasks.json                # Todos + notes (separate from entity.json for clean git history)
├── .gitignore                # Excludes datasets/**/*.csv + .cache/ by default
├── scripts/                  # User code — ONLY editable folder in IDE
├── pipeline/pipeline.json    # Full DAG (single file — DAG is a connected graph)
├── databases/                # One JSON per database (connection config + schema mapping)
├── cohorts/                  # One JSON per cohort (criteria + metadata)
├── dashboards/               # One JSON per dashboard (tabs + widgets + layouts)
├── datasets/                 # Analysis configs + data files (data gitignored by default)
│   ├── _tree.json
│   └── {name}/_columns.json, *.json analyses, *.csv data
├── attachments/              # README images (versioned); paths: attachments/filename.png
└── .cache/                   # GITIGNORED
```

System folders (pipeline, databases, cohorts, dashboards, datasets, attachments) are read-only in the IDE, hidden by default (toggle to show).

---

## Export format: one shape for every entity (as-built)

Nine kinds are exportable (project, workspace, mapping project, SQL collection, ETL
pipeline, schema preset, DQ rule set, data catalog, user plugin). They used to be
developed separately and looked it. They now share one shape.

**One manifest name.** Every entity writes `entity.json` at the root of its tree and
declares what it is in `type` — the same vocabulary the catalog entry schema uses. Kind
detection reads that field rather than guessing from a filename. Readers stay tolerant of
the historical per-kind names (`project.json`, `preset.json`, `_pipeline.json`, …) so
already-published repos keep importing; writers only ever emit `entity.json`.

**The manifest is metadata; payload lives beside it.** A schema preset's mapping is
`mapping.json`, its DDL `schema.ddl`; a DQ rule set's checks are `checks.json`. Measured
on the published `omop-cdm-5.4`, the mapping was 88% of the manifest — identity buried
under payload in the file a human opens first.

**One field order**, on every kind:

```
entityId, type, name, description   identity
… the kind's own payload …
createdAt                           when
createdBy, createdByDetails, organization   by whom (person AND publishing org)
lineageId, parentLineageId          from what
version, license                    how it is published
appVersion, minAppVersion?          the file's format version, last
```

**`minAppVersion` — the oldest Linkr able to read the tree.** `appVersion` records who
wrote a file, not who can read it: most exports stay readable by older apps, so refusing
every newer `appVersion` would block trees that import fine. The readers are tolerant, so
a structure change an older app does not know makes it import the tree *partly and
silently* (a 2.4.2 reads a v2 `mapping.json` as an empty mapping). When a kind's structure
changes that way, raise its entry in `MIN_APP_VERSION` — `packages/linkr-format/src/app-version.ts`
and its twin in `apps/api/app/export_version.py` (a parity test reads the Python dict) —
to the first release carrying the change. Every export of that kind then stamps
`minAppVersion`, capped at the writer's own `VERSION` so a build still numbered before
that release reads its own exports. Kinds with no entry stamp nothing.

It is enforced at three places, before anything is written: every ZIP parser
(`loadImportZip` and the project / database / workspace parsers), every clone applied
(`applyClonedEntity`, the database pull), and the catalog install. The check
(`lib/app-version-compat.ts`) reads every manifest in the tree, nested ones included, and
throws `IncompatibleAppVersionError`, whose message names both versions. The catalog
scanner copies the field into the entry, so the card is greyed out, with the reason,
before any clone.

`organization` sits with the author rather than beside `version`/`license`: the Edit
dialog's authoring section edits the two together — it is co-authorship, not packaging.

**Three identity fields, and only two of them travel:**

| Field | Role |
|---|---|
| `entityId` | portable readable slug. The entity's *name*. |
| `lineageId` | cross-instance identity — what `isSameEntity` matches on, and what makes a re-import update in place instead of duplicating. |
| `id` | the writing instance's local primary key. **Never exported.** |

Every import path either mints its own key or keeps the row it already has, so an
exported `id` had no third job — and `isSameEntity` explicitly refuses it as identity,
since a hostile catalog entry must not be able to destroy a local entity by id-collision.
Without a `lineageId`, the catalog falls back to comparing git URLs, which breaks when a
repo moves host, when an entry declares `https://` against a local `git@` remote, or on a
fork. Publish one.

**A git-linked entity** writes a pointer instead of its content:
`uid?, entityId, type, name, createdAt?, lineageId, gitRemoteConfig`. `lineageId` is
written even when null — omitting it is what made a pointer re-import as a duplicate.

This section is the reference: the harmonization effort that produced it is finished and
its plan retired.

## Format package (as-built)

The export format is now described in **two** places, and they must be kept in step:

| | Where | Role |
|---|---|---|
| Writer | `apps/web/src/lib/entity-io.ts` | the app's export/import — the reference implementation |
| Format | `packages/linkr-format/` | schemas, id/key derivation, **validator**, authoring serializer |

> ⚠️ **Change the shape of an exported entity → update the format package in the same
> change.** A field added to `entity.json`, `dashboards/*.json`, `_tree.json` or any
> entity metadata file is invisible to the validator until its schema learns about it —
> and the failure is silent: trees keep validating while the new field goes unchecked, or
> a legitimate tree starts reporting a spurious issue. Run
> `npx tsx packages/linkr-format/src/node/cli.ts <a real entity tree>` after such a
> change; the golden fixtures under `apps/web/src/lib/__fixtures__/export-golden/` are
> the cheapest thing to point it at.

**Already shared, not duplicated** — `packages/linkr-format/src/keys.ts` owns content-key
derivation (dashboard / tab / widget), imported by `entity-io.ts`. A key computed two
ways is destructive, not cosmetic: a widget whose key drifts re-imports as a *different*
widget, orphaning whatever pointed at it. `column-id.ts` is still duplicated (app +
package + a Python twin in `apps/api`), guarded by the shared
`column-id.fixture.json` parity tests.

**Deliberately NOT shared**: the entity → file mapping. `entity-io.ts` writes fields the
authoring spec has no notion of (a dashboard's `version`, `widgetSpacing`, `fitToHeight`…;
a filter's per-tab/per-widget `scope`). `ProjectSpec` is a *simplified authoring view* of
an entity, not the entity — routing the export through the serializer would lose data.

**Validated** (kind detected from the metadata file at the tree root): project,
sql-collection, etl-pipeline, schema-preset, dq-rule-set, data-catalog, mapping-project,
database, plus a project's cohorts. **Writable**: the project via `serializeProject`, the
six standalone kinds via `serializeEntity`, a database via `serializeDatabase`. Only
**cohorts** are validate-only — a cohort belongs to a project and compiles to SQL, so a
wrong criteria tree silently returns a different population instead of failing; it is
built in the app, where the editor shows the attrition at each step.

A **database** is the one tree carrying data, so its serializer returns `{ files, copies }`
rather than files alone: Parquet is binary and megabytes wide, and this package has no
I/O — it declares where each file goes and the MCP tool performs the copy. The app can
**import** such a tree (`applyClonedDatabase`) but never **writes** one: see the
asymmetry enforced by `INSTALL_ONLY_TYPES` in `lib/catalog/scope.ts`, which is what keeps
a push button off it.

A schema preset's canonical key order lives in `src/schema-mapping.ts` and is imported by
`entity-io.ts` rather than duplicated — the writer must reproduce an exported preset byte
for byte. The Python twin (`_canonical_schema_mapping` in `workspace_export_assemble.py`)
still has to be kept in step by hand; the export golden tests guard it.

A mapping project and a plain project both carry `entity.json`; `mappings.json` is what
tells them apart (`detectTreeKind`). Getting that backwards would validate one against
the other's schema and report a pile of nonsense.

The validator also runs on **import** (`parseProjectZip` → `lib/import-validation.ts`),
reported after a successful import and never blocking: reads stay tolerant by design.

The authoring MCP server (`linkr-files`) and its skills (`linkr-authoring`,
`create-project`) are removed: agents act on a running instance through the `linkr` MCP
server instead. `serializeProject` is left without a caller.

---

## Database Management

- Imported databases are **always read-only** (DuckDB files, Parquet folders).
- "Copy" creates a **Parquet folder** copy (never DuckDB copy — avoids write lock issues). Uses `read_parquet()` + `COPY ... TO`.
- **Parquet folder → tables** (`engine.ts` `extractTableRef` / `db_connect.py` `_table_ref_of`, twins): a file is its own table (`admissions.parquet`), unless it is a shard — `part-00000`, `0001`, a date like `1999-01`, or a name suffixed after its directory (`document/document_1.parquet`) — whose directory then names the table; a directory below the picked root is a schema (`hosp/`, `icu/`). A table the mapping's DDL declares in exactly one schema borrows it when the folder is flat. **`role.table` without its schema** finds a table in any schema of the role when exactly one schema holds that name (`main` included); a name two schemas hold has to be qualified. A source is a catalog, and DuckDB reads `ds_x.admissions` as `ds_x.main.admissions`, so the front mount aliases each such table in `main` (`defaultSchemaAliases`, hidden from discovery). A server ETL run puts each multi-schema role's schemas on the search path, `main` first since DuckDB stops looking in a catalog's `main` once another of its schemas is listed, and refuses an ambiguous `role.table` before running, naming the candidates (`_role_schema_path`, `_reject_ambiguous_role_refs`). **Remounting after e93acd0a merges `document_1`, `document_2` shards into one `document` table**: saved SQL naming the old per-file tables must be updated.
- **Active database**: one per project, persisted in `localStorage` key `linkr-active-datasources`. Use `getActiveSource(projectUid)` from `useDataSourceStore` (fallback to first connected mapped source).
- **Edit mode**: `editingSource` prop on Add Database dialog. New files → remove + recreate source. Source type locked after creation.
- **Storage modes**: IndexedDB copy ("Browser copy") or File System Access API handles ("Direct link", Chrome/Edge only).
- **Statistics**: `database-stats.ts`, cached in IndexedDB (`databaseStatsCache`). Sections: Patients (count + gender pie) + Visits (descriptive stats, age histogram, admission timeline). The patient/visit counts of the last run are also kept on `DataSource.stats`, which is what the database cards show (server mode counts nothing on connect).
- **Database cohorts**: a cohort has exactly one owner — a project (`projectUid`) or a database (`ownerDataSourceId`, its detail page's *Cohorts* tab, route `…/databases/:dbId/cohorts/:cohortId`); a database's cohort always runs on it. Same entity, builder and SQL as a project's: the cohort pages read a `CohortHost` context (`cohorts/cohort-host.tsx`: owner, permissions, source, links) instead of the route. Server: `owner_data_source_id` FK cascades with the database, gated by `databases:read/write`. Export: `databases/<eid>/cohorts/<key>.json`, same shape and keys as a project's (`cohortExportShape` / `_cohort_export_shape` — never `materialization`, the frozen patient ids); import and pull make the database's cohorts exactly the tree's (`replaceDatabaseCohorts`, ids `deterministicId(dataSourceId, key)`), except a tree with none, which leaves them alone (git keeps no empty folder, so it cannot say "all deleted").
- **Cohort SQL** (`lib/duckdb/cohort-query.ts`): a cohort is its level (*One row per*: the base relation and its id) plus its criteria tree, compiled into one FROM + WHERE (`buildCohortQueryParts`) that four queries dress differently — count, attrition (one per top-level criterion, cumulated), results page, membership `(id, patient_id)` (freeze, derivation, report). The SQL tab shows and edits one query, the **membership** query, the level's id under its Linkr name, in one of two formats picked above it: on the database's own tables (default, `buildCohortNativeSql` → `lib/schema-classes/native-sql.ts`: each relation in a FROM becomes its source table, each of its columns the expression the mapping gives it, a relation with joins, a filter or hand-written SQL a subquery of the columns read — `inlineRelation`; null, and Linkr only, when a reference cannot be followed), or on the `linkr_*` relations (`buildCohortCriteriaSql`, portable). A saved query is shown in the format it was written in, with no way back. A saved edit (`customSql`) may read the `linkr_*` relations or the database's own tables, and must return that column — `patient_id`, `visit_id` or `visit_detail_id`, case-insensitive (a native `stay_id` is aliased); it replaces the criteria inside `buildCohortQueryParts` as `<level id> IN (SELECT COLUMNS('(?i)^<level id>$') FROM (<customSql>))`, and a query missing the column fails as `CUSTOM_SQL_NO_ID:<column>` (`cohortRunError`), explained in the results panel — so the count, results, freeze, derivation (`derivedFrom.customSql` for rebuilds), report and Patient data all follow it; attrition is then a single `CUSTOM_SQL_STEP_ID` step. The generated SQL is laid out for reading (a `--` comment per criterion via `sqlComment`, which strips line breaks from user labels; one condition per line; parentheses only where AND > OR needs them); the user's own SQL is never re-indented inside a string literal. The `id_list` criterion matches pasted patient / visit / visit-detail ids as text (`CAST(… AS VARCHAR) IN (…)`), through an EXISTS when the list's level differs from the cohort's.
- **Cohort Tables tab** (`lib/cohort-tables.ts`, `results/CohortTablesPanel.tsx`): every table of the database filtered on the cohort the way a derivation filters it — the finest id the table carries at or above the level (unit stay → parent stay → patient), read from the mapping's native column names; mirror of `cohort_derive.id_columns` / `keyed_levels` / `classify` at the cohort's level (a table carrying only a finer id is filtered on the kept stays or unit stays), keep both in step. Per table, on demand: the cohort's rows over all rows and the distinct patient / stay / unit-stay ids they cover, and the first rows to browse. *Count all* sends every table not counted yet as one query (`buildTablesStatsSql`: the members in a `MATERIALIZED` CTE, one row per table), falling back to one query per table if it fails.
- **Derive a database from a cohort** (`services/data/cohort_derive.py`, `services/cohort_derive_service.py`, dialog `cohorts/derive/`, request built by `lib/cohort-derive.ts`): three tabs — *Destination* (a new DuckDB, or a SQL schema of a managed DuckDB, or of a Postgres, SQL Server, Doris or Oracle database with `allowWrites` — written by `services/data/derive_writers.py`, one writer per engine: DuckDB `CREATE TABLE … AS` for a file, Postgres and SQL Server, the DDL by hand and the rows by Stream Load for Doris (`httpPort`), python-oracledb with direct path load into an existing, empty schema for Oracle, whose schemas are users only a DBA creates; SQL Server, Doris and Oracle with the user's **write login**, `database_credentials.purpose = 'write'`, asked by a 428 whose detail says `purpose`, sealed apart and tested writable — their read logins stay checked read-only), *Content* and *Pseudonymisation*. Content is data minimisation on two axes: the **scope** (the cohort's level or a wider one — `check_scope`; each table filtered on the id that fits it best, `classify` over the kept sets `_keep_patient|visit|visit_detail` that `keyed_levels` says the mapping can list; a table carrying an id no kept set lists is never copied, `unfilterable`, nor one carrying no id unless it is known to hold no patient row — a dictionary the mapping reads as concepts or a reference table of OMOP or MIMIC, `proven_personless`; the others are `unproven`: listed unticked with a warning, and copied whole, unfiltered and with no id replaced, only when the request names each one in `copyUnprovenTables`. That opt-in is per build, never in `derivedFrom.options` and never restored by the draft: a rebuild leaves them out unless told again. What a build copied that way is in `derivedFrom.copiedUnproven` and the cohort's derivation, set by the server, and on the job's access-log line) and the **variables** (all, or concepts — picked, or the criteria's — each event table keeping the rows whose concept or source-concept column holds one, as a concept criterion searches it, `variableFilters`; one with none is created empty so every relation still binds), then a box per table (the *Tables without patient data* button ticks those proven ones). Pseudonymisation (CNIL warehouse referential SEC-PSE-1 / SEC-ESP-2, on by default): every patient, stay and unit-stay id column of every table replaced by a 63-bit pseudonym — HMAC-SHA-256 of `<level>:<id>` under a 32-byte key, or a CSPRNG draw — through `_pseudo_<level>` maps built in Python, so joins still hold; an id with no pseudonym is emptied, never copied. The HMAC key is kept sealed in `pseudonym_keys` (one row per derivation, `derivationId` = the database or `<database>.<schema>`, sealed to that id, never returned), so a rebuild draws the same pseudonyms and another derivation can reuse it (`reuseKeyOf`: a cohort followed over time, SEC-ESP-3). The correspondence table, if asked, goes into another writable database than the derived one (`(derivation_id, derivation, kind, original_id, pseudonym, built_at)`, a rebuild replacing its own rows). Birth dates are truncated to the year or month, OMOP's `day_of_birth` / `month_of_birth` emptied beside them. The copy's connection is cut off the filesystem once every database is attached (`_lock_down_copy`), as a view or macro stored in the source's file runs with its rights. The options are recorded in `derivedFrom.options` and on the cohort's derivation, so a rebuild keeps the same. An export of the derived database leaves out what describes this instance's build — `patientCount`, `schemaName`, `derivationId`, and the pseudonymisation's `reuseKeyOf` and `correspondence` (`portableDerivedFrom` / `_portable_derived_from`); a pull onto the row it was exported from keeps the row's own.
- **Cohort report** (`lib/cohort-report/`, *Report* button of any cohort): `buildCohortReportModel` runs the report's queries (`queries.ts`, all over the cohort's membership SQL, column names from the mapping) and suppresses small cells **in the model** (`suppress.ts`, default 11, `<N` and no bar), so no renderer can leak one; `renderReportHtml` writes one self-contained A4 file (inline CSS/SVG/logo), printed for the PDF (`printHtml`), and `renderReportDocx` (lazy `docx`) lays out the same model with the same SVG charts rasterised. Event-level cohorts are refused (no single id); a custom-SQL cohort reports like any other — its attrition is one step and its criteria section is empty, since the SQL replaces them — and the methodology shows the SQL the SQL tab shows. The sections are one query over the members computed once (`buildReportSectionsSql`: `WITH cohort_members AS MATERIALIZED`, one block per section, every block naming every column so an external database is sent a plain `UNION ALL`; the month is a number, `year × 100 + month`, which every engine computes alike). The attrition's first step is a block of it and its last step is the cohort's own count, so only the steps between run apart. The queries' rows (`computeCohortReportData`, then `withReportFlow` for the attrition steps) are kept apart from their shaping (`shapeCohortReportModel`: names, sorting, suppression, language), so the figures are computed once per definition and shared: they live outside any dialog (`report/report-runs.ts`, keyed by `reportDataKey` — the database and the definition, one run per cohort; `report/cohort-figures.ts` starts or completes one), the cohort's **Statistics** results tab (`CohortStatisticsPanel`: counts, mortality, age, sex, admissions per month, care units, exact counts) reads them without the attrition steps, and the report adds only those. Closing the dialog lets a run go on, reopening it takes it up, a new threshold or language only reshapes, *Stop* cancels its queries.
- **Membership queries search each concept only where the concept count found it** (`cohortRelationNarrowing`): the run, the SQL tab, the report, the Tables tab, the patient list of a cohort not frozen, freezing and deriving. A patient list reads a run's members instead of the criteria when the run kept them all (`runMaterialization`): a cohort's Patients tab, and Patient data when the cohort picked was run in this session after its last edit.
- **Cohort boards**: `PatientDashboard` has the same one-owner rule, and every cohort — a database's or a project's — has **its own board, one per cohort** (`ownerCohortId`, cascading with the cohort; the server refuses a second, 409, and a cohort of another owner, 422), created lazily (`ensureCohortBoard`) and shown in the cohort's *Patients* results tab (`CohortPatientsPanel`: the last execution's rows as the patient list, the board beside it). A database's boards are all its cohorts' (`ownerDataSourceId` for access and cleanup, reading that database). A project cohort's board is a project row (`projectUid` + `ownerCohortId`, reading the database the cohort runs on) that is **not** a Patient data board: `loadProjectDashboards` / `isProjectBoard` leave it out, and so do the project export's `patient-dashboards/` and the pull's patient-board group. Store maps are keyed `cohortBoardKey(id)` = `cohort:<id>` in place of a project uid (`boardOwnerKey`: `ownerCohortId` wins); the selection a project cohort's widgets read stays under the project uid, since they still resolve its datasets, concept lists and sessions. `PatientChartContext.can` / `codeWidgets` carry the role (project `patient-data:*`, database `databases:*`) and the fact that server-mode R/Python needs a project session (so a database cohort's board offers only SQL widgets there). Exported as `cohort-boards/<cohort key>.json` beside `cohorts/<cohort key>.json` — under `databases/<eid>/` or in the project tree — the shape of a project's `patient-dashboards/*.json` (shared `patientBoardBundle` / `_build_patient_dashboard_json`, no `dataSourceRef`: the file name is the link and the cohort names the database); read back by `readCohortBoards` onto the cohort the same key lands on, ids derived from the owner, the cohort key and the content keys (`replaceDatabaseBoards` for a database, `projectCohortBoardKeyId` in `importProjectContent` and the seed loader for a project). A project pull carries a cohort's board with its cohort: a changed board offers its cohort, and pulling the cohort replaces the board (`deleteCohortBoard`, which also backs `removeCohort` in IndexedDB mode, where nothing cascades).

---

## Plugin System

- Manifest: `plugin.json`. One plugin = one self-contained directory under
  `packages/default-plugins/<scope>/<name>/` — `analyses/` for the Lab,
  `patient-data/` for the Warehouse patient boards. User plugins live in
  IDB/API as `UserPlugin` rows whose `files` map holds the same manifest.
- `manifest.runtime` picks how a plugin renders:
  - `["script"]` — a `<name>.py.template` / `<name>.R.template` resolved against
    the config, executed in backend mode (WebSocket) or WASM (Pyodide/webR).
  - `["component"]` — a React component registered by a lazy loader, so heavy
    charting libs stay out of the initial bundle. Two registries, deliberately
    NOT merged: `component-registry` (Lab) passes a dataset's `columns`/`rows`;
    `patient-component-registry` passes the OMOP patient context (`personId`,
    `visitOccurrenceId`, `dataSourceId`, `schemaMapping`). A single union would
    leave each side carrying fields it never reads.
- `manifest.configSchema` drives `GenericConfigPanel` for every scope, so no
  per-plugin settings UI is ever written. `needsConceptPicker` adds the OMOP
  concept picker (patient-data scope).
- A widget references a plugin by id only; the registry resolves it at render time.

### Dashboard events (as-built)

- `dashboard.events` — dated markers shared by the dashboard's time charts: `{ id, date, label, color }`, `date` a `YYYY-MM-DD` or `YYYY-MM-DDTHH:MM[:SS]` local wall time (never a timestamp, so the day does not shift with the viewer's zone), `label` a `LocalizedString`, `color` a palette name of `COLOR_MAP` or `#rrggbb`. `null` or absent on a dashboard that never had one.
- A widget selects the events it draws through a config field of type **`dashboard-events`** (`eventIds` on the SPC plugin: a `string[]` of ids). `DashboardEventsField` renders it as a multi-select plus the dialog editing the dashboard's events (`DashboardEventsDialog`, label typed in the app language and seeded into the other); `useTabDashboardEvents` gives a widget its dashboard's events, `selectEvents` the ones it chose, and `SpcComponent` draws each as a `ReferenceLine`.
- Readers are tolerant: `readDashboardEvents` (`lib/dashboard-events.ts`) skips an entry without an id or with a date no calendar has, fills a missing colour, spreads a plain-string label, dedupes ids and sorts by date; the format validator (`validate/dashboards.ts`) reports exactly what that reader would drop, the two agreeing on dates through `lib/event-date.fixture.json`. The export writes `events` only when there are some, and a widget selecting an id the dashboard lacks is a validator warning, not an app error. `MIN_APP_VERSION` for project and workspace is 2.4.5 for this field.
- Deleting an event prunes it from every widget of the dashboard, nested tabs included: `setDashboardEvents` (dashboard store) and the MCP `update_dashboard` (which replaces the whole list, validating dates and colours) both run `pruneEventIds`, keyed on the plugin's `dashboard-events` fields (`eventIds` when the plugin is unknown), and persist each changed widget. `selectEvents` still ignores a dead id, so an export written before the pruning renders unchanged.

### Plugin & Project Traceability

- `contentHash` — SHA-256 of functional content, auto-computed on save (`lib/plugin-hash.ts`). Machine identity, separate from human `version` label.
- `origin` — original creator (`pluginId`, `organizationId`, `repository`)
- `parentRef` — parent version forked from (`contentHash`, `organizationId`, `version`)
- `changelog` — human-written release notes per version, each linked to a `contentHash`
- `catalogVisibility` — `'listed' | 'unlisted'` for community catalog

Types in `types/index.ts`: `OrganizationInfo`, `CatalogVisibility`, `PluginOrigin`, `ParentRef`, `ChangelogEntry`.

---

## Schema classes: queries read a contract, not the mapping (as-built)

A database's schema mapping is turned, in ONE place, into one SQL relation per
clinical class: `linkr_patient`, `linkr_visit`, `linkr_visit_detail`,
`linkr_note`, `linkr_concept_<key>`, `linkr_event_<label slug>`,
`linkr_drug_<label slug>`. Each relation
exposes a fixed column contract (`patient_id`, `start_datetime`, `unit_name`,
`concept_id`, `value_number`…); every query builder writes against those
columns and never reads `patientTable` / `eventTables` itself. Plan and
decisions: `docs/design/schema-classes-plan.md`.

- **Where**: `lib/schema-classes/` — `contracts.ts` (the columns, required or
  not), `relations.ts` (generation from the mapping, `has(rel, column)` for what
  a mapping fills), `inject.ts` (`withClassRelations` / `injectClassRelations`).
- **Injection at execution, never in builders**: builders return
  `… FROM linkr_visit …`; `queryDataSource` prepends the referenced relations as
  `WITH linkr_x AS NOT MATERIALIZED (…)`, resolving the mapping through
  `setMappingResolver` (registered by the data-source store, like the mount
  guard). So any user SQL (cohort custom SQL, widget SQL) can use them too.
  `NOT MATERIALIZED` is required: DuckDB materialises a CTE referenced twice,
  which stops a per-patient filter from reaching the table.
- **SQL that bypasses `queryDataSource` must inject itself**: server-side cohort
  materialization, cohort derivation, the concept cache refresh (`COPY (…) TO`),
  and the MCP's `api.ts` routes. Injection is idempotent.
- **Tolerant by construction**: every mapped column is padded with an empty
  `UNION ALL BY NAME SELECT NULL AS "<col>" … WHERE false` branch, so a column
  the table lacks (a stale preset) reads as NULL instead of failing the whole
  relation. Free under a filter or GROUP BY; only a bare whole-table `COUNT(*)`
  loses DuckDB's metadata shortcut.
- **Semantics centralised here**: birth year (date first, else year, else
  MIMIC-IV anchor pair), death (patient column, else `MIN` over the death
  table), normalised `gender` beside the raw `gender_source_value` (saved cohorts
  still store raw codes), ward name (`unit_name` = source value, else lookup
  name, else raw code) and `unit_category` (lookup name, else raw code — what the
  care-site criterion and the catalog services compare with).
- **Composite concept key**: an event whose terminology and code are mapped, as
  are its dictionary's, holds no dictionary id of its own (the mapping's
  "concept id" is the code). Its relation looks the id up in the dictionary on
  (terminology, code) (`resolveConceptId`), so `concept_id` is the dictionary's
  id for every consumer — counts, cohorts, catalogs, DQ; the native-SQL
  rewrite writes the same lookup on the source tables. A dictionary repeating
  a (terminology, code) pair under several ids is reduced to the smallest id
  before the join, so rows never multiply — but the larger ids of that pair
  then match no event and show **zero counts**, silently: a duplicate pair in
  a dictionary is a data issue to fix at the source, not something the counts
  reveal. The concept count refuses to start when an event's id and its
  dictionary's are text vs number and the text side holds an id that is not a
  number (`findConceptIdTypeMismatches`: types read from one row first, the
  full scan only for a pair whose types differ), and its resume signature
  hashes each unit with the relations it reads, so a mapping edit restarts
  the run.
- **Concept identity untouched**: a dictionary with no id column still gets
  `hash(code) % 2147483647` in the concept-mapping builders, and a missing
  vocabulary still falls back to the table name — mapping projects store both.

### The mapping format (v2)

`SchemaMapping` (`formatVersion: 2`, `types/schema-mapping.ts`) holds the
relations themselves: singletons `patient`, `visit`, `visitDetail`, `note`, and
lists `concepts[]` (by `key`), `events[]` and `drugs[]` (by `label`, one
namespace for both). Each is a `RelationSpec`: either visual — `from`, `joins`,
`where`, `fields` (`'alias.column'`, `{ expr }` or `{ value }`) — or hand-written
`customSql` (+ `sqlColumns`, what the contract check recorded), the Cohort
"Modified" pattern. The form edits the simple case only — one table, its
columns or constants, a filter; joins and expressions (a v1 conversion) are kept
and shown read-only, and anything specific is written in SQL.

- **v1 is converted, then forgotten**: `mappingV1ToV2` (`schema-classes/v1.ts`)
  runs only at the trust boundary — `sanitizeSchemaMapping`, entity import (after
  the DDL is merged back), the MCP's `api.ts`. Stores write converted rows back
  once. `packages/linkr-format` still reads v1 with a `legacy-format` warning and
  orders v2 canonically (`RELATION_COLUMN_ORDER` mirrors `CLASS_CONTRACTS`; a
  test keeps them equal, and the Python twin in `workspace_export_assemble.py`).
- **Custom SQL is projected onto the contract** through a padded `_c` wrapper:
  a column it does not return reads NULL, one beyond the contract is dropped, a
  non-single statement becomes an `error()` relation.
- **Drug relations carry the event columns** (`value_number` ← amount_value ??
  quantity, `unit` ← amount_unit, `value_string` ← dose_source_value, unless
  mapped), so `eventRelations()` returns them too and drugs work wherever events
  do. The patient widgets tell a drug by its class (`is_drug`), keeping the name
  heuristic only for drugs mapped as plain events.

### Per-database override

A database stores its preset's mapping as its base plus `schemaOverrides`
(whole `relations`, replaced or added, and `baseAtOverride` fingerprints) — a
site that records a code differently overrides that relation's SQL. The
data-source store publishes `schemaMapping` = `effectiveMapping(base,
overrides)` and keeps the base in memory as `schemaBaseMapping`; storage holds
the base (`published()` / `persisted()`). A preset update is an explicit action
that keeps the overrides and flags those whose base relation changed
(`staleOverrides`, FNV fingerprints over the canonical relation). Exported as
`mapping-overrides.json`; the server stores it in `data_sources.schema_overrides`
and cohort derivation reads the effective mapping too.

### OMOP ETL generation

`generateOmopEtl` (`schema-classes/omop-etl.ts`) inverts the target preset's
visual mapping (a plain column reference names the OMOP column a contract column
fills) and composes it with the source database's relations: one script per
class, the source relation inlined as a CTE, written through the Scripts tab's
"Generate from the schemas" dialog. OMOP rules live there only: `*_date` from
`*_datetime`, an unknown end date = the start, `*_type_concept_id` constant,
NOT NULL concept ids to 0, gender through the target's `genderValues`, deaths in
their own table, companion `INSERT OR IGNORE` for tables a target relation joins
(care sites). Concepts resolve through the pipeline's generated vocabulary —
`(vocabulary_id, concept_code)` as `sourceConceptKeyExprs` keys them, then
'Maps to' (or STCM) — or are kept as is. Each script's header ends with the hash
of its body (`generatedScriptState`): regenerating overwrites an untouched
script and asks before an edited one.

## Data quality rule sets (as-built)

A rule set is a list of **stored** SQL checks run against one database
(`dataSourceId` + portable `dataSourceRef`, resolved by lineage on import). There
are no built-in checks computed at run time: when a rule set is created from a
schema preset, `lib/dq-templates.ts` writes that schema's checks into it once,
and from then on they are ordinary checks — editable, disableable, deletable.

- **From the DDL** (raw tables): columns exist, NOT NULL, primary key unique,
  foreign keys resolve. Checked rather than assumed: Parquet/CSV sources enforce
  no constraint, and OMOP loads usually skip the constraint scripts.
- **From the mapping** (`linkr_*` relations, so they follow each database's
  effective mapping): required contract columns, one row per id, orphans,
  end ≥ start, during life (after birth, ≤ 60 days after death), plausible age,
  unmapped codes (`concept_id = 0`, OMOP-style relations only), values with a
  unit, no negative dose. A mapping check a DDL constraint already covers is
  skipped (`DdlFacts`).
- Every check returns one row `violated_rows`, `total_rows`; it fails when
  `violated / total × 100 > threshold` (0 = zero tolerance), `total = 0` → N/A
  (`checkStatus`, shared by Test and Run).
- A check has a second, optional query, `exploreSql`, listing the rows it counts
  as violations (OHDSI DQD's "violated rows" query). Generated checks get both
  from one definition (`rowsBreaking` / `duplicatedKeys`), so they cannot
  disagree. **Investigate** (Checks toolbar, Results detail) opens it — or the
  count query when there is none — in the rule set's Investigation tab, which is
  the database SQL console (`DatabaseSqlTab`, own `draftKey`, `initialSql`).
- **Taxonomy**: Kahn et al. 2016 (the one OHDSI DQD uses) — category
  conformance / completeness / plausibility, subcategory value · relational ·
  computational / — / uniqueness · atemporal · temporal (`lib/dq-taxonomy.ts`).
  The pre-Kahn names (validity, consistency, uniqueness) and severity `info` are
  mapped on read.
- `templateKey` records which schema rule produced a check and `schemaPresetRef`
  which preset the rule set came from. **+ › From the DDL / From the mapping**
  (`AddSchemaChecksDialog`) offers only the schema checks the rule set does not
  hold, matched on `templateKey`.
- Check key order is the server's `DqCustomCheckResponse` order (`makeCheck`):
  client and server exports must be byte-identical (dq-rule-set golden).
- **`checkKey`** — a check's portable key, unique in its rule set, set once at
  creation (template key, else the slug of the name, `#<n>` on a collision) and
  never changed: a rename keeps it. `checks.json` writes it first; the local id
  on import is `deterministicId(ruleSetId, checkKey)`. One rule, three homes:
  `dqCheckKeys` (`@linkr/format` `keys.ts`, used by the app and the serializer),
  `check_keys` (`services/dq_check_portable.py`, which assigns it on every server
  create, free of the keys the rule set holds). Checks stored before it got
  theirs from migration `a1c3e5f7b9d1` (server) or on first load
  (`loadKeyedChecks`, IndexedDB); an export from before it derives it on import.
- **Names in two languages**: a check's `name` and `description` are
  LocalizedStrings, edited EN and FR side by side (`LocalizedFields`); generated
  checks are named in both from the app's own wording (`Translate` →
  `bilingual`, `checkNames()`). Plain strings from before (migration
  `d6f8a0c2e4b6`, IndexedDB, older exports) are read as English
  (`readStoredCheck`, `readStoredReport`).
- **Groups**: a check points at its group by `groupKey`; the rule set declares
  its groups in `checkGroups: [{key, name, parentKey}]`, a tree by `parentKey`.
  A key no group declares is a top-level group named by its key — generated
  checks use their table, so they need no declaration. Keys never change:
  renaming touches the name, moving the `parentKey`, so neither touches a check.
  Logic in `lib/dq-groups.ts` (pure, tested); the sidebar is `DqCheckTree`
  (shared with a profile's Checks tab), where checks and groups are dragged
  onto a group (or the empty space below: back to the top). Deleting a group
  keeps its checks by moving them, and its sub-groups, up one level. A run
  snapshots each check's group path (`DqCheck.groupPath`), so a past run keeps
  the names it had.

## Data quality profiles (as-built)

The Data quality page is a home with two widgets (`DqPage`): **Rule sets**
(`…/data-quality/rule-sets`, a rule set keeps `…/data-quality/:ruleSetId`),
where checks are written and tested on the rule set's own database, and
**Quality profiles** (`…/data-quality/profiles[/:profileId]`).

- A profile (`DqProfile`, table `dq_profiles`, IDB `dq_profiles`) is a list of
  checks chosen from several rule sets, **applied to one database** chosen at
  creation (`dataSourceId` + `dataSourceRef`). It references checks, never copies
  them: `sources: [{ruleSetId, ruleSetRef, mode: 'all' | 'selected', checkKeys?}]`.
  `all` takes the whole rule set (checks added later join on their own),
  `selected` the keys listed. Logic in `lib/dq-profile.ts` (pure, tested).
- **Checks tab** (`DqProfileChecksTab`): the profile's checks grouped by rule
  set, with the rule set Checks tab's sidebar (filters, search, select several —
  `DqCheckRow` is shared). **+** opens `AddProfileChecksDialog`, a `DataTable` of
  every check the profile does not take yet (rule set, group, origin, category,
  subcategory, severity). A check is only read here (Test and Investigate run it
  on the profile's database, `useCheckTest` shared with the rule set); it is
  edited in its rule set. A rule set's group menu switches between following it
  (`all`, the ↻ mark) and keeping today's list. A rule set deleted or a selected
  key gone is reported, with *Remove from the profile*.
- **Runs**: same machinery as a rule set's (`dq-run.ts`, `DqResultsView` takes
  `runKind` + `runKey` + `checks` + `history`; server runs below). Each check of a run
  carries `ruleSetId`, `ruleSetName`, `ruleSetVersion`, `checkKey` in the report,
  so a past run says which rule set (and version) each result came from; the
  Results table then shows a Rule set column. Disabled checks are left out.
- **Results** (`DqResultsView`, shared with a rule set's Test results): a
  summary (score, checks by status, bars per Kahn dimension and severity,
  `results/DqResultsSummary`), then *By group* (the run's group paths as a
  tree, rule set on top for a profile, failures first, `results/DqResultsTree`)
  or *Table*. Counting lives in `lib/dq-report/tally.ts`.
- **Report** (profiles): *Report* in the Results toolbar reports the run shown
  (latest or picked in History) — HTML, PDF (print) or Word, with or without the
  passed checks and the SQL (`results/DqReportDialog`, model and renderers in
  `lib/dq-report/`, on the cohort report's stylesheet and helpers).
  History: `dq_run_history.profile_id` (a run belongs to exactly one rule set or
  one profile, `DqRunHistoryCreate`), `GET/DELETE /dq-profiles/{id}/runs`.
- **Export / versioning**: kind `dq-profile` in `@linkr/format` (validated:
  each source names its rule set by `ruleSetRef`), git scope `dq-profiles`. The
  tree is `entity.json` + docs: `dataSourceId` blanked, each source without its
  local `ruleSetId` (`buildDqProfileFolder`, Python twin `build_dq_profile_tree`,
  golden `__fixtures__/export-golden/dq-profile`). Import, clone and pull resolve
  the database and each `ruleSetRef` in the workspace (`resolveProfileSources`;
  none found → `ruleSetId: ''`, reported as missing).
- Not yet: profiles inside the workspace export / seed / catalog, MCP tools,
  per-check overrides, review of a rule set's new release
  (`docs/planning/dq-standards-plan.md`).

## Workspace vocabularies & data dictionaries (as-built)

Both are **workspace resources**, managed on the workspace **Vocabularies** page (warehouse sidebar, `features/warehouse/vocabularies/`: a landing with two widgets, then *OHDSI vocabularies* and *Data dictionaries*, each with a Browse tab and a tab managing the imports), read by every feature of the workspace. The concept browser (`VocabularyBrowser`) is shared with a mapping project's Target concepts tab; its Info button opens `ConceptDetailSheet`. Decisions: one library per workspace with one version per vocabulary (a newer ATHENA release preselects *replace* where the version moved; keeping some gives a library flagged *mixed releases*; concept ids are stable, so links hold); a dictionary is imported from any repository following the expected layout; client-only mode keeps each import as a hidden vocabulary database, read through the library's views, because a full ATHENA does not fit rewritten in the browser.

- **Vocabulary library** — one per workspace, one version per vocabulary (`VOCABULARY.vocabulary_version`; the `None` row is the ATHENA release). It is a data source flagged `connectionConfig.vocabularyLibrary`, inventory in `connectionConfig.vocabularies`, and reads as the plain ATHENA views (`concept`, `concept_ancestor`, …) through `ATHENA_SCHEMA_MAPPING`, so consumers need nothing special. A row belongs to the vocabulary of its owning concept (`concept`/`vocabulary` by `vocabulary_id`, `concept_relationship` by `concept_id_1`, `concept_ancestor` by the ancestor, `concept_synonym`, `drug_strength`); `domain`/`concept_class`/`relationship` are shared, latest import wins. Import = inspect (per vocabulary: new / same version / other version) then write the ticked ones. **Server**: partitions rewritten by DuckDB under `data_dir/vocabularies/<ws>/<table>/vocab-<id>.parquet` (`services/vocabulary_library.py`, background job polled at `/workspaces/{id}/vocabulary-library/imports/{id}`; `_source_files` lists them). A zipped export is extracted under `vocabularies/.zips/` between inspect and import: every zip of the request is sized before any is written, the extractions kept and new stay within `LINKR_MAX_VOCABULARY_EXTRACTION_MB` and leave free the upload reserve and a tenth of what they hold, only stored/deflated members are read (`core/safe_zip.py`), and a failed inspect keeps nothing. **Front-only**: no rewrite (a full ATHENA does not fit in the browser) — each import stays a hidden vocabulary database (`connectionConfig.vocabularyImport`), and the library mounts views reading each vocabulary from the import that owns it (`lib/vocabulary-library/tables.ts` `libraryViewSql`, `engine.mountVocabularyLibrary`). One facade for both: `lib/vocabulary-library/library.ts`.
- **Who reads it** — `vocabularyDataSourceIdFor` (`lib/vocabulary-library/resolve.ts`): the library once it holds vocabularies, else a mapping project's older per-project vocabulary database, else nothing. Used by `resolveVocabularyTarget` (mapping editor, concept detail, MCP), the Concept sets tab browse, the ETL `vocab.` role (MCP too), concept-set resolution. The older per-project databases are listed in the Vocabularies tab to be added to the library. Nothing about vocabularies travels in exports (the vocabulary databases never did, so `vocabularyDataSourceRef` only churned git and was dropped).
- **Data dictionaries** — `DataDictionary` rows (`data_dictionaries`; IDB `data_dictionaries`) own concept sets (`concept_sets.dictionary_id`) plus `unitConversions` / `recommendedUnits` (INDICATE `units/*.json`). Sync from a repository with the INDICATE layout, any URL (`lib/data-dictionary/repo.ts`: server mode clones through `/git/clone`; front-only reads GitHub through its API), or from JSON files. The sync is keyed on `metadata.uniqueId` (else the file) and **updates sets in place** — same id — so projects keep them; the preview lists added / updated (with versions) / removed (`planDictionarySync`, Python twin `data_dictionary_service.sync`). Sets imported before dictionaries existed are grouped by `sourceRepo` on demand.
- **Dictionaries in a workspace export** — a dictionary synced from a repository travels as a pointer like any git-linked entity (`lib/data-dictionary/dictionary-links.ts`, twin `_build_concept_sets_section`): an entry in `data-dictionaries/_dictionaries.json` (entityId = name slug, name, `git`) and one in `git-links.json` (type `data-dictionary`), its sets left out of `concept-sets/`. `data:fetch` and the portal clone the repo (INDICATE layout, not a Linkr tree) to `data-dictionaries/<entityId>/`; import, seed and pull (`landDictionaries`) sync from that clone, else from the repo, before the mapping projects resolve their concept-set refs — a dictionary that cannot be read is created empty and reported. Hand-imported sets still travel one file each; a pull never deletes a linked dictionary's sets from a removed `concept-sets/` file.
- **Mapping projects** pick sets from the workspace (`PickConceptSetsDialog`); removing one detaches it. The export writes them as portable refs `conceptSets: [{uniqueId, sourceRepo} | {name}]` (`concept-set-refs.ts`, Python `_concept_set_refs`, validated by `@linkr/format`), resolved on every import.
- **Resolution & SQL** — `lib/data-dictionary/resolve.ts` resolves an expression against the library (items ∪ descendants ∪ Maps to/Mapped from, minus the excluded ones — INDICATE `resolve.py`), stored in `resolvedConceptIds` (reset when a sync changes the set). `sql-export.ts` ports INDICATE's `buildOMOPSQL` (one query per domain, measurements converted into a reference unit, flat or per-concept nested CASE); byte-identical to its 12 golden files in `lib/data-dictionary/__fixtures__/sql-export/`. Shown in the concept set sheet's SQL tab.

## Suggestion engines: precomputed scores computed by Linkr (as-built)

A mapping project's precomputed suggestions (`syntactic/*`, `semantic/<slug>`
rows of its scores file) are computed on the server, as jobs, from the
mapping editor's *Manage suggestions* dialog (tabs Methods / Compute; Compute opens *Models and configurations*,
`features/warehouse/concept-mapping/components/suggestion-engines/`). The MCP
(`tools-mapping-engines.ts`) can start them too, for scripts and tests; the
concept-mapping skill never does — the user computes, the agent writes `ai/…`
suggestions from what is there, searching with `semantic_search_vocabulary`.
Server mode only: the static build keeps the scores-file import. Code in
`apps/api/app/services/suggestions/`.

- **Worker** (`worker.py`) — a standalone script, no `app` import, run as a
  child process of the job, never in uvicorn. A semantic index build takes
  gigabytes and torch can crash on a bad driver, and only the job must die.
  It reports on stdout (`@@progress`, `@@result`, log lines). Cancelling the
  job kills it. Syntactic scoring is DuckDB only
  (`jaro_winkler_similarity`, chunked cross join + `QUALIFY`) and runs with
  the API's own interpreter. Everything semantic runs with the runtime's.
- **Runtime** (`runtime.py`) — a venv under `data_dir/runtimes/embeddings/`
  with sentence-transformers + torch. It is installed on demand by uv from
  `pip_index_url`, with `--torch-backend $LINKR_EMBEDDINGS_TORCH_BACKEND`
  (`auto`: CUDA build when an NVIDIA driver is present). It is shared by the
  instance. Workers run offline (`HF_HUB_OFFLINE`), except the download
  (`LINKR_HF_ENDPOINT` for a mirror).
- **Registry** (`registry.py`) — `data_dir/embeddings/<workspace>/`:
  `registry.json` (models + configurations), downloaded weights under
  `models/<id>/`, indexes under `indexes/<config>/`. It is machine-local,
  never exported. It sits outside `vocabularies/<workspace>/` because the
  library data source reads every Parquet file under that folder. A *model*
  is weights, either downloaded from the Hub or a server folder read in place
  (the way into an offline SPE). A *configuration* is a model, a text
  template (`name_class`: `Heart rate [LOINC / Clinical Observation]`, or
  `name`), a target scope (standard / valid, domains, vocabularies, concept
  classes — empty = all; the one-click BioLORD configuration covers every
  standard concept, ~3.5 M, two thirds drugs), a device and a batch size. It
  writes `semantic/<slug>`. Changing the model, template or scope drops its
  index (`registry.index_inputs`, which reads a filter list a configuration
  predates as empty). The same scope narrows a scores computation and a
  search, over an index that holds more — drugs at the Clinical Drug level are
  a class filter, not an index of their own.
- **Index** — per configuration, one pair of files per library vocabulary:
  `<vocab key>.ids.npy` + `.vec.npy` (float16, L2-normalised). There is no
  FAISS: a search is a memory-mapped, blocked matrix product with a running
  top-k (`search_index`), exact like the `IndexFlatIP` it replaces. A
  vocabulary is `stale` when the library re-imported it after the build
  (`importedAt` in `manifest.json`). Chunks under `<key>.parts/` let a stopped
  build resume, for the same import only.
- **Writing scores** — `tasks.score_project` reads the project's source
  concepts through `query_file_source` and gets one CSV per method from the
  worker, then calls `scores_export.replace_methods`. Each computed method's
  rows are replaced, and every other method (`ai/…`) is kept. With
  `onlyMissing`, `scores_service.extend_method_csv` first merges the new rows
  into the method's existing ones.
- **Pause and resume** — the worker prints `@@checkpoint` (per stage, the
  source concepts written for good and each method file's size then). A
  pause cancels the job, cuts each file back to its checkpoint size, writes
  those rows and leaves, under `<embeddings root>/paused/<project>.*`, the
  run's parameters and each stage's source concepts still to do; a resume
  scores only those, with the paused run's parameters. The list is not
  re-read from the project: a source concept removed from it since the pause
  keeps its rows in the scores file, and is still scored if it was left to do.
- **Model folders** — a model with code of its own is refused at install and
  before every load (`worker.unsafe_model_reason`): any `*.py` file, or a
  `modules.json` module outside `sentence_transformers.`; downloads skip
  `*.py` and `trust_remote_code` is always off. Every id that names a folder
  (workspace, model, configuration, project) must match `[A-Za-z0-9_-]+`
  (`registry.check_id`).
- **One job per thing** — `tasks._running` keys (`runtime`,
  `model:<id>`, `index:<id>`, `scores:<project>`, `setup:<ws>`) refuse a
  second concurrent run with 409. Index builds and scoring take the
  `heavy_query` lane, installs and downloads the `build` lane.

## OMOP CDM Patterns

Clinical tables: `measurement`, `condition_occurrence`, `drug_exposure`, `procedure_occurrence`, `observation`.

- Always query both `<table>_concept_id` AND `<table>_source_concept_id` (OR condition).
- Domain mapping: `domainTableMap` in `concept-queries.ts` → `{ table, column, sourceColumn }`.
- **Data overview at scale** (`widgets/use-overview-*.ts`, `patient-overview-queries.ts`): every query reads a table once — the inventory grouped by concept before the dictionary is joined (with each concept's value range), the tiles counted per concept and bucket in a `MATERIALIZED` CTE and summed into the rows on screen through a `VALUES` list. A record's first view counts the range selector's strip in that same read (`totalTables`, `TOTAL_ROW_KEY`); a narrower view reads it apart. The budget — events per row, queries at once, tiles kept — follows the device (`overview-budget.ts`, `navigator.deviceMemory` / `hardwareConcurrency`). Measured on `mimic-iv-demo-dense` (docs/testing.md): a patient of 20 M events draws in about a second of DuckDB-WASM, where a branch per row read the patient's events once per concept.
- Concept counts: precomputed stats cache queried via `queryConceptCache()` (`lib/api/concept-cache.ts`); single-concept detail via `buildDomainCountQuery()` in `concept-queries.ts`. Record units name their event relation and a signature of its SQL (`relation`, `relation_sig`, `countedRelationSignature`); `POST …/concept-cache/relations {conceptIds}` says which counted relations hold any of them, and the patient timeline leaves out the others (`timeline-relations.ts`, server mode). A relation is reported only once every record unit the run's manifest plans for its event table is done (`-std` and `-src` name one relation; one alone would hide the concepts only the other holds — `concept_cache_fs._complete_record_units`). An empty table has no counted row to name it: the run's plan says which record units read it, so a relation whose units are all done and which no row names holds nothing (`emptyCountedRelations`, only for a run planned on the current mapping — `resumable`). A relation not counted, or counted under SQL it no longer has, is always read; rows loaded after the count are not seen until the next one, so the timeline widget says how many relations it skipped and the date of the count (`relationsCountedAt`). The timeline searches each relation for the concepts it holds only (`buildTimelineQuery`'s `held`), and its Code tab shows that SQL, each concept named after its id. **Concept statistics = concept profiles**: the Concepts tab's card takes *Rows*, *Patients* (server mode: count units, below) and *Statistics* — none loads the dictionary alone, still searchable; no concept list ever reads the remote dictionary, so until the cache is loaded the lists are empty and point to the database's Concepts tab (`ConceptCountNotice`). *Statistics* are the concept profiles (`lib/concept-profiles/`, `useConceptProfiles`): one exact profile per (database, dictionary, concept) — counts, numeric stats, histogram (outliers trimmed by IQR/MAD/percentile, Sturges bins), categories, unit, frequency, dates, wards, completeness, records per patient, the sections the card's *What to compute* picks — stored with no threshold (`STORED_TOP_N` categories) in `concept_profiles` (server, shared by the workspace, `concept_profile_service`) or IndexedDB (client-only). They run after the counts, through the mapping extraction's engine: a concept the store answers for is read, not profiled; only missing sections are computed and merged (`missingSections`, `mergeProfile`). A batch of concepts is one query (`buildBatchProfileQuery`: the outlier fences and bin counts computed in it, as `outlierBounds` does). Server mode runs counts and statistics as one **concept run** owned by the server (below); client-only mode runs `extractBatch` in the tab (`extraction-runner.ts`). Each profile carries the data fingerprint it was computed on (`dataFingerprint`: relations' SQL and row counts); *check* compares it, and an ETL write or a derivation drops them (`invalidate_concept_caches`). Readers filter (`filterProfile`): the concept panel shows everything (`ConceptProfileView`, the mapping editor's sections), a mapping project's extraction applies its own k-anonymity threshold, category minimum and top N — and offers to update when the database's profiles are newer than its copy. Without a profile, the panel computes a click's stats (`fetchConceptStats`, shared per concept in `concept_stats_caches`). The per-concept queries (`buildValueDistributionQuery`/`buildValueHistogramQuery`) are spelled within the pushdown's portable subset too (no `STDDEV`, `ANY_VALUE`, `::NUMERIC`), so Doris computes a click rather than shipping the concept's values.
- Measurement extras: distribution (min/max/mean/median/std) + histogram (DuckDB binning).

### Local codes: CONCEPT / CONCEPT_RELATIONSHIP, not SOURCE_TO_CONCEPT_MAP (as-built)

A mapping project's alignments are stored the OMOP v5 way: each local code is a
**concept with an id ≥ 2 000 000 000** (`standard_concept` NULL), linked to its
standard concept by a `concept_relationship` row with `relationship_id = 'Maps to'`
(plus the reverse `'Mapped from'`). `SOURCE_TO_CONCEPT_MAP` stopped being an official
vocabulary table in CDM 5.3 and is unread by ATLAS/Achilles/DQD.

**C/CR is canonical; STCM is derived from it, never built alongside it.** The day STCM
goes, one projection function and one enum value go with it.

- `lib/concept-mapping/source-concept-ids.ts` — allocates the 2B ids, keyed on
  `(vocabulary, code)`, reusing what is stored. Ids must stay **stable**: a renumbered
  concept silently repoints data already loaded, and breaks Atlas cohorts.
- `lib/concept-mapping/ccr-export.ts` — builds `concept.csv` + `concept_relationship.csv`,
  and `stcmFromCcr()`, the STCM projection. A round-trip test holds that projection
  byte-identical to the generator it replaced.
- `concept_class_id` cascade: the source dictionary's class → the target's class →
  an echo of the domain (`Drug`→`Drug`, …, else `Observation`). Never a fixed constant.
- Deriving STCM walks the **concepts**, left-joined to the relationships — an unmapped
  code still owes STCM a `target_concept_id = 0` row, since CDM scripts join it
  unconditionally. Deriving from the relationships alone would drop every unmapped code.

The ETL Vocabulary tab picks the representation per pipeline
(`EtlVocabularyConfig.mode`: `ccr` | `ccr+stcm` | `stcm`). **C/CR is the default**;
when the mode was never chosen, the tab reads the pipeline's own files to decide —
one already holding an STCM export, or a `00_vocabulary.sql` that reads it, stays on
`stcm` so it never silently re-shapes itself. The seed loader pins `stcm` explicitly:
the bundled MIMIC-IV scripts join `source_to_concept_map`, and converting them is
separate work. Export tabs offer the three OHDSI formats behind one picker
(`lib/concept-mapping/export-formats.ts`), C/CR by default.

### Source concepts of a database project: the extraction (as-built)

A database mapping project is never read live: the mapping editor, Mappings,
Progress, the Global summary (client and `global_table_service.py`), Source IDs,
the export, ETL Vocabulary and MCP all read the flat source, and a project not
extracted yet points to its *Source concepts* tab. That tab writes the
dictionary into `source-concepts.csv` (the file-import columns,
`EXTRACTION_COLUMNS`), after which `readsFromFlatSource` is true and the two
kinds of project are read by one path.

- **Runner** — server mode: a concept run of the server (§ Concept runs), the
  tab reading it. Client-only: `lib/concept-mapping/extraction-runner.ts`, one
  run per project in a module registry, so leaving the tab does not stop it;
  batches of 500 are appended, and `SourceExtraction` on the
  project records the global offset, per-dictionary `sizes`, the options, the
  sort, `onlyWithRecords` and, for a ranked walk, `walked` (a fingerprint of the
  concepts already written in the dictionary in progress).
- **Counting pass** (`buildConceptCountsQuery`, one GROUP BY per event table,
  read in one `allRows` request) — run only for a volume sort, "only concepts
  present in the data", or a dictionary spread over several event tables, and
  never with metadata off unless "only concepts present" is on. A row counts
  for every concept it names (`concept_id` and `source_concept_id`); concept 0
  and NULL are never concepts; a code-only dictionary's counts and profile match
  events on the same `hash(code)` as its ids (`eventConceptKey`). `mergeTableCounts` sums records across tables
  and takes patients from the home table (most records), where the concept is
  profiled.
- **Walk order** — a volume sort is ranked client-side; a dictionary sort
  (`id`/`code`/`name`) numbers the ids `row_number() … AS ord`, because server
  mode pages through `queryDataSourceAll`'s `ORDER BY ALL`, which discards an
  outer ORDER BY. `dictionaryWalkIds` restores the order.
- **One row per id** — a hashed id repeats (a code under two vocabularies, a
  collision), so the ids query is DISTINCT and the pages keep one row per id
  (`onePerId`, a QUALIFY; skipped for a key id on an unranked page, where it
  would cost a whole-table window per page).
- **Resume** — dictionaries already written keep their sizes; the others are
  measured again (ranked, or recounted for an unranked walk, from the one
  holding the last concept written). A ranked dictionary in progress continues
  as is when its re-computed ranking starts with the concepts `walked` records;
  otherwise the concepts already written are read back from the CSV
  (`readWritten`) and the rest of the new ranking follows them. Only a CSV that
  cannot be read (or a pre-`sizes` run over several dictionaries) restarts.
  Ranked ids a page no longer finds are dropped from the ranking (`gone`); an
  unranked dictionary that ends short of its size is closed where it ended.

## Data / Caching Patterns

- DuckDB as unifying query layer: all sources mounted as `ds_<id>` schemas.
- SQL pagination: `LIMIT/OFFSET` server-side (not client-side virtualization).
- Active database per project: `getActiveSource(projectUid)` from `useDataSourceStore`, persisted in `localStorage` key `linkr-active-datasources`.
- Page-level caches: use `useRef<Map>` (not Zustand stores) for concept stats, record counts, etc.
- Never copy a database as DuckDB — always copy as Parquet folder (avoids write lock issues).

## Fuzzy Search

Any user-facing text search that needs typo/accent tolerance must use `buildFuzzySearchSql` from `apps/web/src/lib/fuzzy-search.ts`. Do not hand-roll new ranking logic — extend the helper instead.

The helper emits a SQL predicate + a ranking expression for DuckDB; the caller composes them into its own query.

### Normalisation

Every comparand (column value AND query) is run through `strip_accents(LOWER(...))` before matching — `é/e`, `É/e`, `ç/c` etc. are treated as equal. **Do not add accent stripping at the call site** — the helper already handles it.

### Ranking Tiers (lower = better match)

| Tier | Match type |
|------|-----------|
| `0` | Exact numeric id (`idColumn`) |
| `1` | Exact code (folded equality, `codeColumn`) |
| `2` | Exact name (folded equality, `nameColumn`) |
| `3` | Prefix (name starts with full term, folded) |
| `4` | Substring (every space-separated word appears in name OR code) |
| `5` | Jaro-Winkler ≥ 0.75 (whole-string, folded name OR code) |

Within a tier: `jaro_winkler_similarity DESC`.

### Why Whole-String JW (not per-token)

Per-token JW (matching individual words against individual words) produced bad false positives — e.g. "réa" matching "créatinine". Whole-string JW is more discriminating and tolerates a low threshold (0.75) safely. The design philosophy is high recall: show every plausibly relevant row, let the higher tiers (exact/prefix/substring) keep the best hits at the top.

### Where It's Used

- Source-concept search bar in `MappingEditorTab` → `buildFileSourceConceptsQuery` (name, code or id)
- OHDSI target/browse search → `buildStandardConceptSearchQuery`, `buildStandardConceptSearchCountQuery`
- The concept lists' search field (`_searchFuzzy`: project Concepts page, a database's Concepts tab, the concept pickers) → `concept-queries.ts`

### Column filter on a label (`buildLabelFilterSql`)

A datatable's Name column filter runs on every keystroke (debounced), so it does not rank: every word must appear, in any order, folded like the rest, and taken literally (`contains(…)`, not `LIKE`: a typed `%` or `_` is a character, as in the in-memory `labelMatcher`). Only when **no** row contains them does it fall back on Jaro-Winkler ≥ `JW_FILTER_THRESHOLD` (0.85, stricter than the ranked search: a typo, not a loose neighbour) against the whole term — `NOT EXISTS (… words …)`, which DuckDB evaluates once.

- **What the EXISTS looks at.** The `from` the caller passes, without the caller's other filters: a term that only matches rows another column filter (vocabulary, domain…) hides still counts as "something matches", so no typo fallback — the list is then empty rather than showing near misses. On a concept list with several dictionaries, `from` is the union of the active dictionaries' labels, so either all of them filter exactly or all of them fall back.
- **Cost.** Measured on 2 M concepts: 50–160 ms when something matches (the EXISTS stops at the first hit), as fast as the `ILIKE` it replaced, which ignored accents. A term nothing contains costs two scans: the EXISTS reads all of `from`, then the Jaro-Winkler pass reads it again.
- **Server twin.** The mapping projects' global summary filters its source/target name columns server-side with `label_filter_sql` (`apps/api/app/services/data/global_table_service.py`), which emits the same SQL text; `apps/web/src/lib/label-filter.fixture.json` holds the shared cases, and `apps/api/tests/test_label_filter.py` runs them on DuckDB.

### Server mode — the concepts cache, never the remote dictionary

Jaro-Winkler and `strip_accents` exist only in DuckDB; a remote database (Doris…) cannot run them, and a fuzzy predicate sent to it would make Linkr read the whole dictionary through the connection. So in server mode no concept list reads the database's dictionary: they all read the concepts cache (a local Parquet), loaded from the database's Concepts tab — with or without the counts — and the fuzzy rules above always apply. Until it is loaded, the lists are empty and point to that tab.

If you add a new fuzzy search anywhere in the app, route it through this helper so the UX stays consistent.

---

## Fullstack Storage & Compute (as-built)

Two deployment modes; `isServerMode()` (= `!!VITE_API_URL`) decides where compute runs — **the mode alone, never the nature of the data**. Front-only (WASM) must never break.

- **DB / files split**: lightweight metadata in the database (SQLite/Postgres), heavy/binary content in files under `LINKR_DATA_DIR` (default `~/.linkr`): `linkr.db`, `_files/<sha256>` (blobs deduplicated by hash), `projects/<uid>/` (real per-project working tree: `scripts/`, `datasets/`, `.cache/datasets/` derived Parquet cache). For `scripts/` and `datasets/` **disk is the single source** (RStudio/Jupyter style); everywhere else DB = truth of the metadata, files = blobs. Recomputable shareable caches live in a shared server `stats_cache` table (reset = global invalidation).
- **A hash is not a right** (`services/upload_ledger.py`): the blob store is shared and keyed by content, so a route taking a hash from a client (`dataset-files/preview` and `import`, a database's file import, a mapping project's raw and scores files and its scores CSV import, the vocabulary library's inspect and import, an uploaded suggestion model) answers only for a blob the caller put there, by upload or from a server file.
- **Upload limits** (`routes/uploads.py`): besides the per-session cap `max_upload_mb`, an upload must leave `LINKR_UPLOAD_FREE_SPACE_RESERVE_MB` free (0 by default, which turns the check off) on the volume of `data_dir`, which holds the access log, the sealing key and in the shipped compose the app database: checked at init on the declared size, at each chunk counting the chunks being received, and at complete, since assembling takes the file's size again (507, `upload_no_space`). `LINKR_UPLOAD_QUOTA_MB` (0, off, by default) caps per user what they hold in open sessions plus what they uploaded that the blob store still has, read from `_uploads/<user>.ledger` (413, `upload_quota_exceeded`). The client translates a coded refusal through `api_errors.<code>` (`codedRefusal`). Only this route: an IDE upload or a server-file import, which need a write permission, have the size cap alone.
- **Storage GC** (`services/storage_gc.py`): deletion paths free their own disk (entity `delete()` → `rmtree` of the working dir + `remove_repo` of the versioning tree + `deref_blobs`), but interrupted work leaves garbage no row points at. A sweep at startup and every 6 h reclaims three kinds: abandoned chunked-upload sessions in `_tmp/` (only removed on `/uploads/{id}/complete`, so a closed tab leaks them forever), unreferenced `_files/<sha>` blobs, and `projects/<uid>/` dirs with no row. **Age is the safety property**: on-disk state is always created before the row claiming it, so entries younger than the grace period (24 h for uploads — each chunk bumps the session mtime; 1 h for blobs/project dirs) are never collected. Admin endpoints `GET /storage/gc` (dry-run preview) and `POST /storage/gc` (run now) also report *missing* blobs — shas a row points at whose file is gone, which GC can only surface, not fix.
- **Server DuckDB engine**: `queryDataSource`/`computeStats` routed to the server in fullstack mode (read-only attach, connection pool, materialized Parquet cache). Zero WASM runtime and zero IndexedDB opened in server mode (verified at the bundle level).
- **External databases & compute pushdown** (`services/data/db_connect.py` for the ATTACH, `db_schemas.py` for the default schema and the search path, `pushdown.py` for the orchestration, `remote_sql.py`, `flight.py`): Postgres, MySQL and **Apache Doris** are ATTACHed into DuckDB (`_ENGINES`; Doris rides the `mysql` extension on its FE port 9030). **The attach sees every schema the login may read** — a MySQL/Doris `database` is a DuckDB schema of it, whatever database the DSN names — and `_external_search_path` lists them all after the **default schema** (`_scope`: `schema`, else for MySQL/Doris `database`, else `public` for Postgres and none for MySQL/Doris), since DuckDB resolves a two-part `vocab.concept` only through the schemas the search path names; introspection, cohort derivation and the R/Python client libraries read the same set (system schemas excluded, `SYSTEM_SCHEMAS`, mirrored in both libraries). The MySQL/Doris form therefore has one field, *Default schema*, kept under `database` so saved databases and their logins are untouched (`databaseIsSchema`). Doris rejects the `START TRANSACTION READ ONLY` a `READ_ONLY` attach sends, so it attaches writable and `_require_read_only_doris_login` refuses, on every attach, a login whose `SHOW GRANTS` holds anything beyond `Select_priv`/`Show_view_priv` (roles are merged into those columns); the client libraries get `attachReadOnly: false` for it. DuckDB pushes filters and projections into an attached table but **never aggregates**: a `GROUP BY` pulls every row (24 s for 3.4 M rows on Doris, 0.16 s computed by Doris). So an app query flagged `pushdown` (`QueryRequest.pushdown`, on by default in `queryDataSource`/the MCP's `api.query`, **off** for SQL a user or the model wrote — the SQL editors, notebooks, IDE bridge, ETL scripts, `run_sql`, `manual` DQ checks — except the database page's SQL console, which asks for it and shows who computed the query and why not the database (`QueryResult.execution`, recorded by `pushdown.execution`); concept-count units and cohort freezes always set it) is translated by `remote_sql.to_remote` into the engine's own SQL and run through the passthrough (`mysql_query`). The translation admits only a **portable subset**: a single SELECT of the nodes in `_ALLOWED`, typed through its CTEs from the remote `information_schema` (`_remote_tables`, every data schema, cached 5 min; a bare name is looked up in the default schema, a `schema.table` in its own, and each is sent with the remote spelling of its names) so that the typed rules hold — a cast to text only of an integer/text/date, percentiles only of numbers, `EXTRACT`/`DATEDIFF`/`INTERVAL` only of dates, no row values outside `IN`, `LIKE` only on a literal pattern without `\` (an escape in Doris, a character in DuckDB). It rewrites the DuckDB-only forms it knows into standard ones (`FILTER` → `CASE` inside the aggregate, `GROUP BY ALL`, the class relations' `UNION ALL BY NAME` padding read against the real columns — or, for hand-written relation SQL, the columns it names — `UNNEST([a, b])` → `UNION ALL`, `DATE_PART`, `WITHIN GROUP`) and spells the rest in Doris' terms (`MEDIAN`/`QUANTILE_CONT` → `PERCENTILE`, `APPROX_QUANTILE` → `PERCENTILE_APPROX` — approximate on both sides, the one admitted estimate — `STDDEV_SAMP` kept as such (Doris' bare `STDDEV` is the population one, so `STDDEV` is not admitted), `FLOOR` only cast to an integer, `EXTRACT(YEAR FROM AGE())` → `TIMESTAMPDIFF`, the catalog's `md5_number_lower(x) % 2^32` → bytes 17–24 of `MD5` reversed through `CONV`). Anything else raises `NotPortable` and runs through the ATTACH as before — **a query is never answered differently, only faster or not**; this is also why the passthrough is safe (no function outside the list, no table outside the database's data schemas — the system ones, `SYSTEM_SCHEMAS`, never enter the catalogue). The console's **native mode** (`QueryRequest.native`, Doris only) sends the user's SQL as written through the same passthrough (`pushdown.run_native`), for what DuckDB cannot spell (`MATCH_ANY` on an inverted index) — only one SELECT/WITH statement, lexed as Doris lexes it (`_native_statement`): no second statement, no `INTO` (OUTFILE, a variable), no `:=`, no file/remote table function (`s3`, `hdfs`, `local`, `http_stream`, `query`), and no `SET`/`USE` that would outlive the query on the pooled connection; anything Doris might lex otherwise (`#`, a nested comment) is refused. DuckDB's timestamps are spelled `DATETIME(6)` (a bare Doris `DATETIME` is `DATETIME(0)` and drops the sub-seconds). Result columns are re-named by position to DuckDB's names (`_remote(...)`): Doris names a grouped column after the base column it collapsed it into. Only Doris is pushed down (`PUSHDOWN_ENGINES`): MySQL compares text case-insensitively, and DuckDB's Postgres scanner reads fast enough that a pushed-down `COUNT(DISTINCT)` lost to it (3.2 s vs 0.5 s). A statement the database refuses **to prepare** falls back to the ATTACH; one that failed **while running** (out of memory, timeout) is not retried that way, since the ATTACH would pull every row. **Cancel**: DuckDB's `interrupt()` does not stop a passthrough — it waits for the remote statement — so a pushed-down query registers a `query_cancel.on_cancel` hook that sends `KILL QUERY <CONNECTION_ID()>` from a connection of its own (a read-only Doris login may kill its own queries). **Bulk results** (`arrow`, `allRows`, `materialize_parquet`) go over **Arrow Flight SQL**, through `pyarrow.flight` with the statement command built in `flight.py`: the reader is registered as a view of the same locked-down DuckDB connection (100 s → 2.6 s for 3.4 M rows). A driver would follow the backends the frontend announces on its own, so `flight.py` asks for the endpoints itself and reads one only if its host passes `LINKR_DB_ALLOWED_HOSTS` and, for a TLS source, its scheme is `grpc+tls`; any refusal falls back to the MySQL protocol. Doris serves Flight results from its BEs, so `flight.problem` probes with a one-row table read (5 s timeouts), remembers a failure 10 min, and the database page warns (`GET /data-sources/{id}/flight`, `NoticeBanner`) when Flight is missing or unreachable — the rows then go over the MySQL protocol. Flight runs over `grpc+tls://` when the source's `sslmode` asks for TLS (`require` skips the certificate check like libpq, `sslrootcert` supplies a CA: a PEM file within what the writer may read — an instance admin may name one anywhere — refused when saved otherwise, and read bounded), plain `grpc://` otherwise; the database form exposes neither field on purpose, since Doris sits on the SPE's private network next to Linkr — a deployment that reaches Doris across networks sets them in `connectionConfig`. Only an instance admin reads a Flight failure's detail; a member gets `Connection failed` and a reference. The Flight port (`connectionConfig.flightPort`, default 8070) is machine-local and a change of it, or of `sslrootcert`, forgets the stored logins (`_RETARGET_KEYS`), without entering the password seal (`TARGET_KEYS`). The builders whose SQL had no portable form were rewritten in standard SQL that DuckDB runs as well: the patient slices (`buildPatientBoundsQuery`: `ROW_NUMBER` + integer arithmetic instead of `quantile_disc`) and the age pyramid (no `LATERAL`). Times become numbers through exact microsecond differences and integer division (`DATE_DIFF('microsecond', …)` → `MICROSECONDS_DIFF`, `//` → `DIV`, both truncating alike): the patient overview's density, tiles and events (`patient-overview-queries.ts`) use no `EPOCH`, `FLOOR` or `LEAST` (Doris' `UNIX_TIMESTAMP` reads the session zone, its `LEAST` returns NULL on a NULL), cast no column the relation leaves empty, and write `TIMESTAMP 'YYYY-MM-DD HH:MM:SS'`, not ISO `T…Z`. **Plan without running**: `POST …/query {plan: true}` answers only `execution` (`pushdown.plan_external` → `pushdown.plan`, on a connection of its own opened only when the columns are not cached); `planQuery` / `useSlowQueries` ask it, and the overview shows `SlowQueryGate` (load on demand) in place of queries Linkr would compute from whole tables.
- **Kernels**: persistent R/Python processes keyed `(project_uid, user_id, language, session_id)` — the session id selects which live process among a user's own; the managed environment is resolved separately (below), not part of the key. A kernel remembers how its spawner authenticated (`spawned_via`); a web-started one refuses API-key requests (`KernelSessionForeign` → 409), since its kernel token can fetch the user's saved DB passwords — agents run in their own session (`agent`, the MCP default). This keeps passwords out of what the API hands an agent; it does not isolate agent code, which runs as the API's OS user and can read `data_dir` (`secret.key`, `linkr.db`) — only a separate OS identity would (planning README, security). The API process itself is non-dumpable on Linux (`core/hardening.py`), so its environment is not readable from `/proc`. Idle eviction (`session_timeout_minutes`) + `max_kernels_per_user` (old `max_sessions_per_user` env var still read as a fallback); StatusBar shows Ready/Busy/RSS/PID/restart. Dataset injection is server-side (Parquet → `dataset` variable via pandas/arrow), kernel cwd = the project folder. `_make` resolves the launch interpreter from the project's environment: the app interpreter for a `system` env, the project's managed venv / renv library for a `managed` env.
- **Environments**: one managed environment per (project, language) — `environments` table (`kind` system|managed, `status`, resolved `interpreter_path`; unique `(project_uid, language)`). The declarative spec (`environments/<lang>/`: `pyproject.toml`+`uv.lock` / `renv.lock`) lives in the project git; the materialised venv/library lives under `projects/<uid>/.cache/envs/<lang>/` (git-ignored), hardlinked/symlinked into an instance-wide shared cache (`LINKR_DATA_DIR/.cache/{uv,renv}`). Provisioning is declarative — `uv_provisioner` / `renv_provisioner` edit the manifest, re-lock, then `uv sync` / `renv::restore` off the event loop. Python via `uv`, R via `renv` (p3m repos by default). Neither must be installed by hand: `uv` comes with the API's `execution` extra and is found beside its Python when off `PATH` (`uv_provisioner.uv_bin`, `LINKR_UV_BIN` wins); `renv`, when the server's R has none, is installed once from `LINKR_R_REPOS` into `data_dir/.cache/renv-lib` (`renv_provisioner.ensure_renv`), a library no kernel's `.libPaths()` holds. A missing one is logged at boot (`toolchain.missing`, `environment_tool_missing`), and a build that fails stops the run with the end of its log (`EnvironmentBuildFailed`, 422). Linkr's own shared R pieces (sandbox, kernel library, the `linkr` client package) are prepared before the first R session of a server process; when a file check says one is missing (`renv_provisioner.shared_r_ready`), that preparation is a job of the project asking ("Prepare R for Linkr") with its install log streamed live. The client's dependencies (DBI, duckdb, jsonlite), which only `linkr_connect()` and the API helpers use, never hold a session: they install as a background job (`kernel._install_client_deps_in_background`; an R that builds from source compiles duckdb for 10–30 minutes, and `library(linkr)` says to wait meanwhile), and the Docker image ships them built (`LINKR_CLIENT_R_LIB=/opt/linkr/client-r-lib`). Package add/remove/upgrade + build are exposed under `/projects/{uid}/environments…` gated on `ide:read|write`; the `ServerEnvironmentsPanel` (Python + R tabs) drives them. Front-only (WASM) keeps its browser-side package install, unchanged.
- **PostgreSQL and MySQL logins** (`services/data/read_only_logins.py`): attached `READ_ONLY`, so their tables only read whatever the login; but `postgres_query` / `mysql_query` send their text past that flag, so on every attach the login is checked read-only (PostgreSQL: one catalog query over every role it can become — no SUPERUSER/CREATEROLE/CREATEDB/BYPASSRLS/REPLICATION, no writing `pg_*` role, no write or `REFERENCES`/`TRIGGER` on a non-system relation, no USAGE/UPDATE on a sequence, no CREATE on a schema or the database, no owned table or schema, no foreign SECURITY DEFINER function, no dblink; MySQL/MariaDB: the login's rows of `information_schema` `USER_`/`SCHEMA_`/`TABLE_`/`COLUMN_PRIVILEGES`, since `mysql_query` cannot run `SHOW GRANTS` (MySQL does not prepare it), only USAGE/SELECT/SHOW VIEW/SHOW DATABASES/SHOW_ROUTINE/SHOW CREATE ROUTINE read, nothing grantable; a login holding a role, or seeing a routine outside the system schemas, stays unverified, as nothing it can read says what the role allows or whether it may run the routine). The verdict is cached per login 300 s (unverified never). A login that can write, or cannot be checked, still attaches — an upgrade never stops a database that worked — but the text functions are refused on it (`postgres_login_not_read_only` / `mysql_login_not_read_only`, `*_unverified`, with the remedy), on every path user SQL takes; the server logs it once per login. Linkr's own calls (introspection, the check, CONNECTION_ID/KILL) bypass the guard.
- **SQL Server and Oracle** (`services/data/community_engines.py`): reached through DuckDB **community** extensions, `mssql` and `oracle_scanner` — third-party builds DuckDB Labs does not review. The server never downloads them (`db_connect._install` only LOADs them and fails with the install instruction): an administrator runs `npm run duckdb:extensions -- --community`, and the Docker image bundles them. Each login is a temporary DuckDB secret (SQL Server is attached `READ_ONLY` with it), and each extension also ships functions that send SQL past any read-only flag (`mssql_scan` runs a multi-statement batch, `oracle_execute*` / `oracle_plsql*` write), so two guards hold: `_reject_passthrough_calls` refuses any `mssql_*` / `oracle_*` call in every statement Linkr runs (`_run_statements`, `_run_to_arrow`, the ETL and session checks), as well as `postgres_execute` / `mysql_execute` (past an attach's `READ_ONLY` too) and `json_execute_serialized_sql` (it runs a statement held in a string, which would hide any of them) — and `query()` / `query_table()` — always in an ETL script or a cohort query, elsewhere on a connection holding such a database — since they would build the call from a string (the vocabulary fill script reads the `*_concept_id` columns through `linkr_target_concept_ids`, a view the ETL run builds from the target's catalog when a script names it); and the login must be read-only, checked on every attach as for Doris (SQL Server: no `sysadmin` / `db_owner` / `db_datawriter` / `db_ddladmin` role and no database-level INSERT/UPDATE/DELETE/CREATE TABLE/ALTER, and none of INSERT/UPDATE/DELETE/EXECUTE/CONTROL/TAKE OWNERSHIP/IMPERSONATE/ALTER*/CREATE* in `fn_my_permissions` on the database or on any user schema or by grant on a user object (EXECUTE on a T-SQL function — `FN`, `IF`, `TF` — excepted: SQL Server forbids a function any write; procedures and CLR functions still count) — `GRANT … ON SCHEMA::` is invisible at the database level; the refusal names what was found and the statements that remove it (`ALTER ROLE … DROP MEMBER`, `DENY … TO [login]`, and for EXECUTE, often inherited from `public`, `REVOKE EXECUTE FROM public`); Oracle: only `CREATE SESSION` and read privileges, and no table of its own). SQL Server's default schema is `dbo`; its connection is always encrypted, without certificate verification in the extension's build for 1.5, and that build fails a `NOT MATERIALIZED` CTE read twice, so statements run beside an attached SQL Server lose that hint (`_materialization_left_to_duckdb`; same answer, DuckDB chooses). **Oracle** has two paths. *Computed by Oracle* — an app query flagged `pushdown` (and the database page's SQL console) is spelled in Oracle's SQL by `remote_sql` and run by Oracle's own driver, `python-oracledb` in thin mode (`oracle_client`: pure Python, no Oracle Client; a pool per login, each session pinned to ISO date formats, `.` decimals, binary sort and comparison, UTC, each query in a `READ ONLY` transaction), its rows back as Arrow, registered as a view and cast to the types DuckDB gives them (`pushdown._run_on_oracle`, `RemoteQuery.types`); Stop calls the driver's `cancel()` through `query_cancel`. The console's *Native Oracle SQL* switch sends the user's own Oracle SQL as written through the same driver (`pushdown.run_native`): one SELECT or WITH, lexed as Oracle reads it (`_oracle_code`: `''` and `q'[…]'` strings, quoted names, comments and hints), refused with a database link (`@`), PL/SQL (`;`, `WITH FUNCTION`), `INTO` or `FOR UPDATE`, or a package that reaches outside the database whatever was granted to PUBLIC (`UTL_*`, `DBMS_*` but `DBMS_LOB` / `DBMS_RANDOM`, `OWA_*`, the URI types, `BFILENAME`, XQuery). The deny-list matches names as written: a user function with an autonomous transaction, or a synonym to an outward package under another name, passes it, and relies on the `READ ONLY` transaction and the read-only login check (the login check alone for an autonomous transaction, which commits outside the query's); its rows stop at the console's row cap on Oracle's side (fetched by batches), a `NUMBER(p, 0)` as an integer. The Oracle spelling keeps DuckDB's meaning or refuses: names upper-cased and quoted; `x / 0` and `MOD(x, 0)` → NULL via `NULLIF`; `//` → `TRUNC`; a cast to DATE → `TRUNC` (Oracle's DATE keeps the time); ISO literals as `DATE '…'` / `TIMESTAMP '…'`; `IS [NOT] DISTINCT FROM` → `DECODE`; TRUE/FALSE as `1 = 1` in a condition, `1`/`0` as a value (cast back to BOOLEAN); `DATE_DIFF` by day or microsecond; intervals of fixed units only; `GROUP BY` by expression; `FROM DUAL`; a cast to TIMESTAMP of a timestamp dropped (it would hide the column from its indexes); a scalar subquery beside ungrouped aggregates moved to an outer SELECT. Refused, so computed locally: `||` and string aggregation (NULL is '' there), any other `''` than `NULLIF(x, '')`, time parts of EXTRACT, casts to text of non-integers. A statement Oracle cannot compile (ORA-009xx, ORA-00932/00937/00979/01790/22849/30076) runs locally; one that failed while running raises. All 46 queries of the database matrix are computed by Oracle, with the same answers. A stay criterion (`withinStaySql`) leads with a plain range on the event date, so Oracle reads it from an index on (`person_id`, event start datetime) when the database has one — 66 s → 2.6 s on 25k Synthea patients; without it, 45 s. Counting the stays of every concept (the data catalog) joins every event to every stay of its patient: 12 minutes on Oracle Free (2 threads) for 21 M events, against 1 s in DuckDB. *Read by Linkr* — every other path (user SQL in editors, notebooks, ETL, the IDE) reads the extension's build for DuckDB 1.5 (0.2.2), which attaches only the login's own schema — a read-only login owns none — and pushes nothing down: `<alias>` is an in-memory catalog of views (`_oracle_views`), one per table of the schema read, each over `oracle_query`, reading its tables whole; the views cast what arrives as text back to numbers and lower-case the names. Neither engine can be a cohort derivation target, nor be attached from project code (`attach_recipe`).
- **Jobs**: long-running work is a DB-backed `jobs` row (`kind` build|run|derive|query|etl|task|compact|vocab-import, `status` queued|running|done|error|cancelled, `progress`, `log_tail`, `result`), run behind a bounded in-process executor — one semaphore per lane: `build` (`max_build_concurrency`, default 2: env builds, runs, derivations) and `heavy_query` (`max_heavy_queries`, default 1), so a long catalog never holds up a build and two heavy DuckDB queries never run together. Each DuckDB `db_connect._open()` creates (the queries, concept units and materializations over a database) gets `memory_limit` = `LINKR_DUCKDB_MEMORY_LIMIT`, default 60 % of the container's memory (cgroup cap — `max` or v1's 2^63 sentinel, or any cap at or above the RAM, read as none — else RAM): DuckDB's own 80 % left the API too little and got the container OOM-killed on a single heavy query; past the limit it spills to `./.tmp`. The limit is **per instance**, not a total — hence one heavy lane slot by default — and the other `duckdb.connect()` of the API get none. A malformed `LINKR_DUCKDB_MEMORY_LIMIT` stops the startup (settings validator) rather than failing every query. No external broker. A job has exactly one owner: `project_uid` (env builds, batch runs) or `workspace_id` (a database's cohort derivation, `POST /data-sources/{id}/derive` → 202 + the queued job). `/projects/{uid}/jobs`, `/workspaces/{id}/jobs`, `GET /jobs/{id}` (owner only, while they still hold `ide:read` on its project or `databases:read` on its workspace — an agent following its job) + `/jobs/{id}/cancel` (the owner, or an instance admin for anyone's job, logged as `job_cancel`; others get 404); `GET /jobs/running` lists every queued or running job of the instance with its user, for admins only (the panel's *All running jobs* tab); orphaned `running` jobs are reconciled to `error` at startup. Footer `JobsIndicator` polls the open project's and the open workspace's jobs, cancels, and re-reads what a job changed when it ends (`derivationFinished` for a derivation). A derivation reports progress per table and is cancelled by interrupting the statement in flight (`DeriveControl`); what it half-wrote is removed, and a new database created for a first build that fails is deleted.
- **Deferred requests → jobs** (`core/deferred.py`): a route whose work may outlive a gateway's timeout wraps it in `deferred.respond(user, work, AsJob(label, project_uid|workspace_id, lane?))`. Work that ends within 20 s answers as usual; longer work answers `202 {deferredTaskId}`, becomes a `task` job of the panel (`jobs.adopt`: cancellable there, status following the task — the poll then reads 499), and the client polls `GET /deferred/{id}` for the very response the route would have sent, JSON or file (`apiRequest` / `apiFetchFollowing`; the MCP client too). A `lane` makes the work wait its turn behind that lane's jobs from the start. The work runs in its own session (`deferred.session()`), never the request's. Only work past 20 s counts against the per-user cap (4). One user's works run 6 at a time (`MAX_CONCURRENT_PER_USER`), the rest waiting their turn without an app-database session or a thread; past 100 in flight from admission (`MAX_IN_FLIGHT_PER_USER`) a request answers 429 at once. A query its user waits for — `/query`, cohort freeze, dataset from a query, the concept list's assembly and page queries — runs through `query_cancel.within_limit`: stopping its task interrupts the query on its database, and so does `query_timeout_seconds` (`LINKR_QUERY_TIMEOUT_SECONDS`, default 900, 0 = no limit), past which it answers 422 saying so and its job ends `error`, its lane slot, thread and connection freed; query jobs (`query-jobs`, concept-count units) and ETL runs are not bound by it. A query's DuckDB work runs on threads of its own (`data_source_service.in_query_thread`), not the loop's default executor. Routes on it: `/query` (lane `heavy_query` when the app marks the query `heavy`: catalog estimates and sizing, cohort run/report/tables, column profile, ETL quality, extraction ranking), cohort freeze, dataset from query / import / re-import / server-file copy, IDE file copy, git commit-push (every scope), clone, workspace / project / mapping-project export ZIPs, package add/remove/upgrade/preset/update check, mapping overview build, score import and pull, database file move, vocabulary export inspection, the synchronous ETL route. The database compaction and the vocabulary import are jobs too (kinds `compact`, `vocab-import`), stopped from the panel before they swap anything in.
- **Terminal & streaming Run**: WebSocket `/execute/terminal` — Python/R stream over the persistent kernel (Ctrl+C → SIGINT, kernel survives), Bash = real PTY. WS auth via `?token=`. The IDE Run button also streams (`streamOnServer` → live stdout/stderr in the Console tab, figures/table on `done`; Stop SIGINTs the kernel). R streams in real time: `_R_KERNEL_LOOP` evaluates one top-level expression at a time and flushes each immediately (batch/render path still returns one payload).
- **Every query is a job** (`jobs.QUERY_KIND = "sql_query"`): whatever reads or writes a database is a job of its workspace (or project) from its start, listed with the other jobs in the panel (`list_active`: the jobs of its newest `RECENT_JOBS` = 100 rows, at most `LISTED_JOBS` = 1000, plus every job still queued or running with its group, however old; the list carries `summary` — the log's first line — and `cancellable`, the log itself coming with `GET /jobs/{id}`). A finished query is kept `query_log_hours` (24), then dropped by `jobs.purge_old_queries` in `storage_gc`'s loop and at startup, with the `query` jobs and their result files (`data_dir/job-results`, counted from their end); `run`, `etl` and `derive` jobs lose their `log_tail` and `result` after `job_output_hours` (168) and keep their row; other jobs stay until *Clear all*. A job may carry a group (`group_key`, `group_label`; `QueryOptions.group`, the `/query` body's `groupKey`/`groupLabel`): the panel folds a group's jobs into one row, counted as one and stopped together (`components/layout/job-groups.ts`). Opening a patient is one group: `patientQuery` finds the patient its statement filters on (`[alias.]patient_id = '<id>'`, `filtersOnPatient`) and starts a group per opening, which the reads ahead from that patient join (`patient-prefetch.ts`). `/query`, cohort freeze, dataset from a query and the ETL script route pass `AsJob(always=True, kind=QUERY_KIND)` to `deferred.respond`, which creates the job before the work starts (queued while it waits in the heavy lane), sets it in `deferred.current_job` for the work to write its outcome, and adopts the task: stopping the job from the panel interrupts the query (`until_stopped` → `query_cancel`) and the request answers 409 (`CancelledFromPanel`), as a query stopped by its client does (`deferred.Stopped`); either way its job ends `cancelled`, and the client reads that 409 as a stop, not a failure (`lib/api/query-stopped.ts`). Two short routes that still reach the database — derivation plan, DDL — wrap their work in `jobs.tracked` (a job from start to end, not stoppable: `cancellable` false, no Stop in the panel). A connection test or re-test is never a job: it connects, logs in and runs `SELECT 1` (`db_connect.check_external`), reading no table, and fails past `data_source_service.CONNECTION_TEST_S` (20 s), on threads of its own since a driver may never return. Reading the tables (`/schema`) and the Arrow Flight check go through `deferred.respond` (`data_sources._check`): nearly always instant, they are a job, stoppable, only past `WAIT_SECONDS`, whose output is `AsJob.outcome`. All of them start with `db_connect.require_answering_server`, which gives up after `CONNECT_TIMEOUT_S` (10 s) on an address that drops packets or a port that never sends MySQL's greeting, and at once on one that sends something else (Arrow Flight's): the driver waits on both without a limit. A new external database is saved, then checked without the dialog waiting (`firstChecks` in `data-source-store`). A query's label is the `origin` the client sends, saying what it is for (`QueryOptions.origin`; else the page, `lib/duckdb/query-log.ts`); its input the SQL as received; at its end `jobs.record_query` writes the row count — never the rows, which are patient data — who computed it, and appends the SQL the database itself was sent (`pushdown._record(…, sent=remote.sql)`). Every job also says what it is for (`entity_type`/`entity_id`/`entity_name`, `jobs.Entity`): a data source route sets `jobs.current_entity` where it loads the database (`load_source`), so each job its request creates — its queries, its query jobs — is that database's; a project's jobs are the project's, set by `jobs.create`. The panel names every row by it (`<name> · ` before a label that does not say it) and shows type, name, action, status and start on hover; jobs of no group sent within 2 s for one entity fold into one row (`job-groups.ts`, a burst). A concept run is one job per attempt (below), named after its database or mapping project. Stopping a query never lets go of it while it runs: `until_stopped` waits through further cancels, the job reading `stopping` meanwhile; a query still running `query_cancel.STUCK_AFTER_S` (60 s) after its interrupt — some DuckDB phases ignore it — has its connection retired from the pool (`connection_pool.retire`, the database answering again on a fresh one) and the threads' stacks dumped to `data_dir/diagnostics/threads.log` (`core/diagnostics`; also on `kill -USR1 <worker pid>`), and is let go of after `deferred.STOP_WAIT_SECONDS`. A page left stops the queries it still waits on (`stopQueriesOnLeave`, keepalive cancels), not its runs' query jobs. Front-only mode keeps the same list in the tab's memory (`logQuery` in `runOnSource`'s DuckDB-WASM path, a day and at most the last 2000, with their groups), every query run through `cancellableQuery` so the panel's Stop interrupts it. The audit log (`core/audit`) records queries too, for the administrator.
- **Web apps** (`services/execution/web_apps.py`, `routes/apps.py`): *Run as web app* starts Shiny, Streamlit, Dash, Gradio, plumber, Panel, FastAPI or Flask — or any custom command listening on `$PORT` — as its own detached process group, never in a kernel, so the console stays free. Frameworks are presets (detection rule + argv), shared with the IDE through `GET /apps/presets`; the runtime knows only "a process that will listen on 127.0.0.1:$PORT". The browser never reaches that port: the API serves the app at `<gateway prefix>/api/v1/apps/<id>/proxy/` (HTTP streamed, WebSocket pumped, `Location`/cookie paths rewritten), the code-server / jupyter-server-proxy model, so an SPE needs no open port. The browser sends its gateway prefix at start (only it knows it) and frameworks that need their mount point get it (`DASH_REQUESTS_PATHNAME_PREFIX`, `GRADIO_ROOT_PATH`, `--root-path`, `LINKR_APP_BASE_PATH`). Only the user who started an app can open it: the panel first calls `POST /apps/{id}/session`, which sets an HttpOnly, `SameSite=Strict` cookie `linkr_app_<id>` scoped to the app's proxy path and HMAC-signed over (app id, user id, expiry 12 h, issue time); the proxy checks it, and that its owner is active, has not changed password or logged out since and still holds `ide:execute`, on every request and WebSocket handshake, and answers 404 otherwise (open sockets and streams re-check every 30 s). No Linkr credential reaches the app: it gets back only the cookies it has set (names recorded as its `Set-Cookie`s pass, kept as they are so its page can read them), never `Authorization`, the trusted-proxy secret or identity header. Same origin as Linkr, so apps cannot be shared. Idle apps are stopped by a timer (`run_idle_sweeper`), and a restarted API reaps the process groups its previous run left, when `/proc` proves they are Linkr's apps (pid files under `.cache/web-apps/`); otherwise their ports are skipped. `AppManager` owns the lifecycle (quota `max_apps_per_user`, idle stop on the last proxied request, killpg on stop); a `kind="app"` job adopts its watcher task so the jobs panel shows and stops it; closing the app's IDE tab stops it too. R apps run `R_LIB_SETUP` first (launcher file, or `R_PROFILE_USER` for a custom command), from the same `runtime_spec()` as the kernels.
- **Ephemeral widget execution**: dashboard code widgets and built-in renders don't serialise on a shared kernel — each run gets its own fresh process from a **warm pool** (`WarmPool`, pre-imports pandas/matplotlib / arrow/ggplot2), semaphore-bounded (`run_ephemeral`), discarded after the run so namespaces never leak. Dashboards prewarm the pool on open (`POST /execute/prewarm`, sized to the tab's code-widget count); `/execute` honours `body.ephemeral` and `render_component` runs ephemerally on the app interpreter — so a page of N widgets runs warm and in parallel.
- **ETL runs (session per script)**: a pipeline script is sent **whole** as a job, `POST /data-sources/{id}/etl-jobs` (`services/data/etl_jobs.py`, kind `etl`, lane `heavy_query`); the server splits it (`db_connect._split_statements`, the twin of the client's `splitSqlStatements`), runs every statement on **one** DuckDB connection with the roles attached (`target` writable, `source`/`vocab` read-only), and the job reports `{index, total, sql, reading}` — the statement it is on and how much of its data DuckDB has read (`EtlRunHandle.progress`) — while the client polls (`lib/api/etl-jobs.ts`); the last statement's rows are served like a query job's (`…/query-jobs/{job}/results/rows`). One session per script: the earlier per-statement HTTP requests each got their own connection and silently dropped session state (`SET VARIABLE`, temp tables). It replaced a WebSocket that sent nothing while a statement ran, so a gateway's idle timeout cut long statements — and the cut cancelled the run. Stop = cancel the job (the page's Stop, or the jobs panel) → `run_etl` interrupts the statement and waits for DuckDB to release the target file (`asyncio.to_thread` cannot be cancelled, so abandoning the await would leave the file ATTACHed); closing the tab no longer stops the run. `POST …/etl-run` (the MCP's path) runs the same script synchronously, under the `deferred` safety net. Scope is one script, not a whole run. Front-only and unmanaged targets keep the per-statement path.
- **Dataset edit log**: a dataset is editable without its raw file ever being written to. Edits are an ordered, replayable log of operations (`setCell`, `addRow`, `removeRow`, `reorderRows`, `addColumn`, `removeColumn`, `reorderColumns`, `renameColumn`) held in the `ops` section of the same sidecar, and the materialised form is derived: `raw → parse(parseOptions) → replay(ops) → parquet`. The cache is therefore keyed on the raw `(mtime, size)` **and** the ops digest. Ops are keyed by **raw row ordinal**, not position — the table shows a sorted/filtered/paginated slice and server mode holds one page, so a positional op is not replayable; rows added by an op take negative ordinals, disjoint from raw ones by construction. `POST /dataset-files/ops` **appends** (concatenating server-side, idempotent per op id) so two people collecting on different patients cannot drop each other's work; `replace` is kept for compaction and reset-to-raw. The engine is a TS/Python twin pair (`packages/linkr-format/src/dataset-ops.ts`, `app/services/data/dataset_ops.py`) under a shared fixture covering replay, the canonical wire form and its digest — the client replays to render, the server to build the cache, and a drift would make the two disagree silently. Undo appends inverses (grouped, so one user action reverses whole) and so survives a reload, unlike the closure-based `UndoAction` stack. A rename is a **rekey** — ids derive from names — so it repairs dashboard filters and widget configs in the same change (matched by value, never by key name) and refuses a name whose slug would displace another column. The log travels in its OWN file beside the data it applies to — `datasets/<dataset>/<name>.edits.json` — written and gitignored on the same "mark for versioning" as `<name>.csv`. It used to ride inline in `datasets/_tree.json`, which is wrong on privacy grounds: one tree describes every dataset in the project, so it can never be excluded for one of them, and a `setCell` carries its value — for a dataset filled by hand (a manual collection) the journal IS the health data, since the raw file is immutable and may be empty or absent. Gitignoring the CSV therefore did not stop the values leaving. `_tree.json` now keeps structure only (columns, labels, constraints, `parseOptions`); `rowCount` went with the journal, being a count of records. Older trees carrying `ops` inline are still read, so an existing export re-imports with its edits intact. Two consequences: an *edited* `.parquet` stops being its own cache (replay would otherwise have to write the raw), and the cache carries the row key as a non-column only while a log exists. Plan: `docs/design/dataset-edit-plan.md`.
- **Query jobs**: `POST /data-sources/{id}/query-jobs {label, queries: [{key, sql, pushdown?}], pushdown, keepGoing}` runs read queries one after the other as a workspace job in the `heavy_query` lane (`services/data/query_jobs.py`). What a query does is the job's *runner*: by default (`read_rows`) it takes `/query`'s path (caller's login, `allRows` cap, its own access-log line inside the job's `job_scope`, the item's own `pushdown` over the job's) and its rows go to `data_dir/job-results/<job>/<key>.json`, fetched with `GET …/query-jobs/{job}/results/{key}` (owner + `databases:read`); `Job.result` carries only `{done, rows, ms, total, errors?, error?, current?, reading?}`. A failing query ends the job, unless `keepGoing` (a rule set's checks): its error is then kept under `errors[key]` and the next one runs. Cancel interrupts the DuckDB query in flight (`query_cancel`, tag `job:<id>`). **Progress inside a query**: every server DuckDB connection has `enable_progress_bar` on (`db_connect._open`), and while a query runs the job reads `con.query_progress()` each second (`query_cancel.progress`) and publishes `current`/`reading` (percent of the data read) plus a job `progress` that counts the fraction of the query in flight. It is the share of rows scanned, not the time left (a final aggregation sits on its last figure), and a query pushed down to Postgres/MySQL/Doris reports nothing — the UI then shows only the elapsed time (`RunSteps`: `startedAt`, `reading`). Results go with *clear finished* and after 24 h (startup sweep). Front: `lib/api/query-jobs.ts` (`followQueryJob` polls, hands results over in order with their `ms`/`error`, and the in-flight `reading`); `lib/duckdb/run-query-job.ts` prepares the SQL (`engine.prepareQuerySql`, class relations, like `queryDataSource`), starts or re-follows a job. Users, server mode only (WASM and MCP keep query-by-query execution): the **DQ rule-set run** — one keep-going job (`dq-run.ts`, on `lib/run-registry.ts`); the **database statistics** — the blocks are a query list (`database-stats.ts`), one keep-going job for the statistics then one for the table counts. Both remember their job in `localStorage` (`runQueryJob` option `remember`: a name and the signature of the queries it was started for), so a page reopened after its tab was closed follows it (`resumeOnly`) instead of losing the run. Plan and inventory of the other heavy tasks: `docs/planning/heavy-jobs-plan.md`.
- **Server runs**: in server mode every long computation is a durable run the server owns (`server_runs`, `services/server_runs/`): `state.py` (one active run per kind and scope, by a partial unique index; writes fenced by `attempt`; a lease renewed by a heartbeat), `runs.py` (start, pause, cancel, resume, `recover_on_startup`), `executor.py` (the shared attempt: its job — `kind = "server_run"`, cancelling it pauses the run —, its checkpoint writes, its timed log, its outcome; `QueryingExecutor` for a run reading one database), `registry.py` (per kind: the spec the page compiles, the executor, the first state, the job's entity, whether a restart resumes it, whether a resume takes a spec compiled again). The page only reads a run (`GET /server-runs/latest?kind=&scopeId=`, polled every 1.5 s while it goes on, one reader per run however many views show it — `hooks/use-server-run.ts`) and asks (`POST /server-runs` — answering the run already going on —, `/{run}/pause`, `/{run}/cancel`, `/{run}/resume`); who may is per kind (`routes/server_runs.py`), a run's result rows also need read access to its database, and only its starter resumes it (its queries use their login). A reload, a closed tab or a second tab changes nothing. A server shutting down (restart, deploy, `--reload`) leaves its runs going on (`executor.begin_shutdown`); the next process ends those whose page asked a pause or a cancel as asked and takes the others back (`recover_on_startup`), then drops the run folders no row holds. Within a process, a run active with no task left (its last write cut) or queued past its lease reads as `interrupted` (`runs.settled`). Cancelling a run that waits (paused, interrupted, failed) — or starting a new one over it — closes it: its files go and its kind ends what it left open (`Kind.on_closed`: the ETL history row). Deleting a database, workspace, project, pipeline, mapping project, catalog, cohort, rule set or profile stops its runs and drops them with their files (`runs.forget*`). Design: `docs/planning/server-runs-plan.md`, `server-runs-2-plan.md`.
- **Concept runs** (`stats`, scope the database; `extraction`, scope the mapping project; `server_runs/concepts/`): a database's Concepts tab (its counts, then its statistics) and a mapping project's source extraction. The client compiles the run once (`run-spec.ts`: every SQL through `prepareQuerySql`, a batch's ids and a page's ids and positions left as `/*LINKR_IDS*/` and `/*LINKR_POSITIONS*/`, the count units planned by `prepareCountSpec`); the server ranks the concepts once (`data_dir/server-runs/<run>/ranking.json`, so a resume never ranks again), walks them in pages of 500, assembles and merges the profiles in Python (`server_runs/concepts/profiles.py`, a twin of the TypeScript checked on shared fixtures: `src/lib/__fixtures__/concept-runs/`, `run-spec.twin.test.ts` ↔ `test_concept_run_twin.py`), stores them batch by batch, its progress moving with each batch, and writes its checkpoint (`state`) after each page — an extraction also appends its CSV and its `source_extraction`, in the checkpoint's transaction (`state.fence`) so that a page is never appended twice, and stores the database's shared profiles only when its starter may write the database (`state.storesProfiles`, decided at start; it never counts nor starts over); a resume redoes the page it stopped in, reading back the profiles it stored, its progress never going back. Its job shows the query in flight as its input, under a line saying what it computes, and a timed line per step as its output. Only the executor writes `status`; the page writes `requested`, which the executor reads between pages, and a pause also cuts the batch in flight (done again on resume). Runs an earlier process left going on are resumed at startup — or stay `interrupted` when their user's login is not there (a session-only one). **Queries in a process of their own**: a database DuckDB reads itself (Parquet folder, DuckDB or SQLite file) is queried by a child process per run (`server_runs/worker.py`, `spawn`, its own connection locked down as the pooled one, its own spill directory), so a stop always ends: interrupt, re-sent every 0.5 s, then SIGTERM after 10 s, SIGKILL 5 s later. An external database keeps the in-process path. A batch has a deadline learnt from the ones before (`watchdog.py`, RFC 6298's estimator per row); past it, a batch of several concepts is cut in halves at once and caps the next batches at half its size (raised again by a quarter after 20 quick batches in a row: a database can have a plan that turns slow past some size of the batch's list of ids); a concept alone runs once more with twice the time, then is recorded as failed (`state.failed`); five concepts failing in a row fail the run. A query can also hang without being slow — on 1.5.5 a window function sometimes loses its wakeup (duckdb#26720), every thread idle — so the worker also stops, as `QueryStalled`, a query whose process spent under 0.1 s of CPU over 30 s; the run then treats it as a slow batch. The cap never grows back to the smallest batch that failed so, and what the batches taught (the watchdog's estimate, the cap and that ceiling: `state.learnt`) carries over to the next attempt, which would otherwise start with a first deadline of half an hour. Counting units and assemblies stay in the API process (they write the concept cache's files).
- **ETL pipeline runs** (`etl`, scope the managed target — one writer per DuckDB file, so one run per target whatever the pipeline; `server_runs/etl.py`): in server mode with a managed target, the Pipeline and Scripts tabs' Run compiles the scripts as they would run (`compileEtlRunSpec`: role prefixes resolved, left-out scripts kept as skipped, the roles and the mapping exports) and the server runs them in order, each one DuckDB session through `data_source_service.run_etl`. A script is the step: the checkpoint (`state.next`, the scripts' logs) is written as each ends, and the run owns its `etl_run_history` row (id = the run's). Pause cuts the statement in flight and marks the script `stopped`; Resume compiles the scripts left again — fixed meanwhile — and the run carries its position over to them by file (`Kind.respec`). A server restart leaves a cut pipeline `interrupted` for its user: its script left partial writes. The ETL store mirrors the run (`mirrorServerRun`) into the fields its tabs read, and its Pause, Stop and discard go to the server (`serverDriver`); a script run from the editor stays a one-shot `etl` job. The MCP's `run_etl_pipeline` starts the same run and waits up to 4 minutes.
- **Query list runs** (`server_runs/query_list.py`): independent queries the page compiles once (`lib/server-runs/query-plan.ts`: `preparePlan` injects the class relations) and the server runs one after the other, each result kept in `data_dir/server-runs/<run>/results/<key>.json` and read by `GET /server-runs/{run}/results/{key}`; the checkpoint is the next query, a resume goes on there. `keepGoing`: a query that fails is recorded (`state.errors`) and the others run. `meta` is the page's own, copied into the state: the definition a run computed, so a page applies only a run of what it shows. `followServerPlan` starts a plan — or joins the run going on — and hands each query's rows over as they land; a plan signed (`meta.signature`) joins only a run of its signature, and replaces one of another (a cohort edited since). In client-only mode `runPlanLocally` runs the same SQL; either way the page assembles the results the same way. Kinds: `etl_quality` (scope the pipeline: the Quality check's concept comparison, applied when its target and run history still match), `database_stats` (scope `<database>:stats` or `:counts`: a database's statistics and its tables' row counts), `cohort_run` (scope the cohort: its SQL as written, members and count, attrition steps; `lib/cohort-run-plan.ts`) and `cohort_figures` (scope the cohort: its Statistics tab's and report's figures, `cohortFiguresQueries`). The page coming back after a reload finds the run going on, or takes up one that ended meanwhile; a cohort's runs and their files are deleted with it.
- **Data-quality runs** (`dq_rule_set`, scope the rule set — its *Test results* tab; `dq_profile`, scope the quality profile; `server_runs/dq.py`, the query list's executor): the page compiles the checks once (`compileDqRun`: each check as the report keeps it, its SQL through `preparePlan`, `pushdown` off for a hand-written one, `meta.signature` = `dqRunSignature` of the checks) and only reads the run (`useServerRun`). Each check's two counts, or its error (row values scrubbed), land in the checkpoint (`state.results`, by `c<index>`), small enough for the page to show the results as they come (`dqRunReport`, applied only to a run of the checks shown) and a time left from the previous run's durations (`dqRunEta`). Pause cuts the check in flight, run again on resume; a resume keeps the checks the run started with (the page says when they changed since, and *Start over* — confirmed, it discards the checks done — starts a new run, which closes the paused one). When the last check lands the server assembles the report as the browser does (`check_result`, `build_summary`, `run_outcome`, twins of `lib/duckdb/data-quality*.ts` held to `__fixtures__/dq-runs/report.json`, written by `data-quality.twin.test.ts`, checked by `test_server_run_dq.py`), writes the history row (id = the run's) and the owner's last score; the page then reads its history again (`onServerRunDone`). Read-only, so a server restart resumes it. A rule set's or profile's runs are dropped with it (`runs.forget`). Client-only mode runs the checks in the tab (`runAllChecks`, `lib/run-registry`) and the page records the report. The MCP's `run_dq_rule_set` still runs its checks itself (filters, dry runs).
- **Data catalog runs** (`catalog`, scope the catalog, which reads its database; `server_runs/catalog/`): in server mode the Configuration tab's Compute compiles the catalog's plan (`compileCatalogRunSpec`: every query a template built as in client-only mode, class relations in) and the server runs it end to end, page open or not. The values that depend on earlier results are comment tokens the injection leaves alone — the patient slice `/*LINKR_RANGE:WHERE|AND:<col>*/`, the bound picks, the top services, the concept filter `/*LINKR_CONCEPT_IN:<dict>:<col>*/` (a dictionary with nothing in a chunk gets `AND FALSE`) — filled by `fillCatalogSql`, which client-only mode uses too, so both modes run the same SQL. The planning has a Python twin (`server_runs/catalog/compute.py`: slices, base units and their row folding, the crossings planned from the rankings, the cache, the modalities' order), held to a golden fixture written by `catalog-run-spec.twin.test.ts` (`__fixtures__/catalog-runs/`, checked by `test_catalog_run_twin.py`); ties break by UTF-16 code units on both sides, never `localeCompare`. A unit is one query and one step, with a 6 h deadline (the worker stops a hung one sooner), tried once more before the run fails. The checkpoint is the results cache itself (`work`, `completedSteps`), written with the catalog row (`computed_steps`, `status`) in the transaction that renews the run's lease (`state.fence`), every 5 s or longer for a large cache, at phase boundaries, on pause and on failure; a start that is not fresh resumes the stored cache, whichever side wrote it. The anonymization impact stays the page's (the Anonymization tab works it out when missing). The MCP's `compute_data_catalog` starts or resumes the run and waits up to its time budget. The crossings' **size estimate** is the same executor's other mode (kind `catalog_estimate`, `spec.mode: "estimate"`, scope the catalog; starting it needs `catalog:write`, the estimates being shown to every reader, and read access to its database): the page compiles the estimates it lacks (`compileCatalogEstimateSpec`: the rankings, then one `buildCrossingEstimateQuery` template per crossing with its `estimateKey`), the server runs the rankings over the whole warehouse, keeps their top N (`state.fill`, the twin's `plan_crossings`), then each estimate, stored as it lands in `stats_cache` (`catalog-estimate`, by key, the latest 500) with the run's state under its fence; the page reads `GET /data-catalogs/{id}/estimates` as the run moves on. Client-only mode runs the same plan (`estimateCrossings`), its estimates in memory.
- **Catalog audit runs** (`catalog_audit`, scope the catalog; `server_runs/catalog_audit/`): in server mode, for whoever may store the catalog's results (`catalog:write`), the Anonymization tab's disclosure audit is a run of the server's. The page builds what would be published (`compileAuditRun`: `auditInputOf`, masks and perturbation applied — `publish.ts` has no twin) and sends it with the stamp the audit carries (threshold, mode, noise, the results' `computedAt`); the server solves it in a spawned process of the run's own (`compute.child_main`), so the event loop keeps serving and a stop kills it. `compute.py` is the twin of `auditPublished`, held to `__fixtures__/catalog-audit/` (written by `audit.twin.test.ts`, checked by `test_catalog_audit_twin.py`): dicts where the TypeScript iterates Sets and Maps, findings sorted by UTF-16 code units, the variable order checked against the fixture. The checkpoint (next system, unknowns, findings so far, computing time) is a file of the run written every 500 systems or second; the audit is its result file (`results/audit`), which the page keeps with the results (`useCatalogAudit`) once — when the run's stamp matches the current settings and results and it is newer than the audit kept. Client-only mode, and readers, audit in the page (`audit-runner.ts`).
- **Large imports**: an unedited CSV/Excel dataset is parsed into its Parquet cache entirely inside DuckDB (`dataset_parser.convert_to_parquet`: one aggregate pass infers types + row count, one `COPY` writes typed rows; parity with the Python `parse_blob` path is pinned by a test) — rows are only materialized in Python when an edit log must be replayed. A real `.parquet` keeps its native types in preview as at import. Routes that can outlive the gateway's read timeout (dataset stage / preview / import / reimport) wrap their work in `core.deferred.respond`: past 20 s they answer `202 {deferredTaskId}` and keep running, and `apiRequest` polls `GET /deferred/{id}` until it gets the route's own response. In-memory, single worker (like compaction); the work must not touch the request's DB session.
- **Datasets**: raw files on disk are immutable; server-paginated preview/rows (`LIMIT/OFFSET`, `ORDER BY`/`WHERE`) + per-column stats as DuckDB aggregates; `datasets/` surfaced read-only in the IDE tree. A per-dataset sidecar `projects/<uid>/dataset-meta/<hash>.json` carries column metadata (label/description/valueLabels) + `parseOptions` (columnTypes/filterMode/delimiter), merged in `dataset_fs.resolve_cache` and travelling on export/git. A column's `label` and `description` are **LocalizedString** (`{en, fr}`), like every other authored text: read them with `displayColumnName`/`displayColumnDescription`, never `col.label` directly, and write them with `cleanLocalized` so an emptied one drops out instead of storing blank languages. A legacy plain string still reads everywhere (the validator warns rather than errors).
- **LFS downloads** (`git_service._lfs_pull_http`): for an http(s) remote Linkr speaks the LFS batch API itself instead of `git lfs pull`, because the server names where its content lives and git-lfs would follow that with no check: each link and redirect passes `_reject_internal_host`, each object is checked against its pointer's hash. `GIT_LFS_SKIP_SMUDGE` is set for every git command, so nothing else downloads. An LFS store on a private address has to be listed in `LINKR_GIT_ALLOWED_HOSTS`. ssh remotes still use `git lfs pull`.
- **Server file browser & `serverPath` databases**: `services/fs_browser.py` lists the server filesystem for three callers — a project binding its IDE/datasets folders, a **dataset import or IDE upload copying a server file in** (`validate_import_source`: inside the roots, never inside Linkr's own data folder — sealing key, blob store — and never inside a folder bound to **another** project unless the user's global role holds `project-folders:read` (admins do); the nearest bound folder above a file decides, `import_scope`. The same `FolderScope` guards what is **persisted**: a binding (`validate_binding_path`) and a `serverPath` (`validate_source_path`, also the vocabulary-library import) may not be, sit inside or contain Linkr's data folder or a system folder, nor — without `project-folders:read` — overlap another project's binding or the `serverPath`/`managedPath` of a database of another workspace (a `serverPath` already stored stays editable, so a mart registered in two workspaces keeps working); a binding may not claim a whole browse root either, and a legacy foreign binding at or above a root is not treated as private. A `serverPath` persisted before that rule is re-checked against the data folder when attached. Known limit: identities are compared folder by folder, so a **hard link** to a refused file placed in a neutral folder passes — making one needs write access on the server's filesystem, outside Linkr), and a **database pointing at data already on the server** instead of uploading it (a warehouse past the 2 GB `max_upload_mb` ceiling has no other route). One shared dialog, `ServerPathPickerDialog` (`mode` folder|file, `scope` project|project-import|workspace); files are listed in both modes, disabled in folder mode so a folder is recognisable by what it holds. Routes are split by authority: `/projects/{uid}/fs/*` needs `project-settings:write`, `/projects/{uid}/fs/import/{datasets|ide}/*` needs `datasets:write` / `ide:write`, `/workspaces/{id}/fs/*` needs `databases:write` — browsing always answers to an explicit permission. With empty roots, whatever reads any folder as a script would also needs code execution (`ide:execute`): the project folder routes (list, validate, rebind-copy, binding; `require_unconfined_reach`), a project import, and a mapping project's or vocabulary library's server-file import (`ide:execute` in the workspace). The project folder list filters like the import picker, the project's own default folders aside, and a copy skips a link leading out of the roots. **Confinement is `settings.fs_browse_roots`** (CSV of absolute paths, empty = the whole filesystem — the RStudio Server model, where the deployment mounts only what the server should reach; a multi-user deployment should set it, since with empty roots any `databases:write` holder can create a `.duckdb` wherever the server process can write); paths are `resolve()`d so symlinks cannot escape a root. `serverPath` rides in `connection_config` beside the `managed` flag (no migration) and resolves in `data_source_service._source_files()`: a file attaches as a file, a directory contributes its Parquet recursively — and unlike the blob store, a real folder keeps names and extensions, so `connection-info` can hand a client library a path it can glob. Two invariants: the boundary is **re-enforced where the config is persisted** (`enforce_server_path` in create *and* update — the picker's check is a convenience, a hand-made PATCH is not), and a `serverPath` source is never `managed`, so `run_etl_sql` refuses it as a target and Linkr never writes a file it does not own. The converse — a file Linkr **creates** outside its data folder — is `managed` + `managedPath` (Create from schema, *Location*): set only by `create-from-ddl`, once, after `check_new_database_file` (a new `*.duckdb`, in a writable folder inside the roots, **never an existing file**, nor one with a leftover `.wal` DuckDB would replay — Linkr writes into it and a rebuild deletes it); `create`/`update` drop any `managedPath` a client sends and keep the stored one (`_keep_managed_path`), so it can neither be set nor moved by a plain PATCH. Every managed-file operation resolves through `data_source_service.managed_path()`; deleting the database leaves a `managedPath` file in place. Deliberately **not** gated on `enable_code_execution` (unlike `validate_binding_path`): attaching a database read-only is not code execution, so a deployment with the IDE off can still point Linkr at its own data. The path is machine-local like the folder bindings — `EXPORTED_CONNECTION_KEYS` withholds it from exports by construction.
- **Server-side export builders**: in server mode the backend assembles export/versioning ZIPs itself for projects / workspaces / mapping-projects / settings, and has standalone builders for the six workspace-child scopes (`apps/api/app/services/*_export*.py`); the TS builders remain the front-only path (bypassed, never deleted). TS↔Python byte parity is pinned by **golden tests**: one frozen `expected/` extracted tree per scope, checked by a twin TS test + Python test, compared per extracted file (never zip-container bytes).

Remaining work: `docs/planning/README.md` (Fullstack backlog).

---

## Personal API tokens (as-built)

A user mints `lnk_…` keys in Profile → API keys (server mode) for external clients —
the `linkr` MCP server from LibreChat or Claude Code. Model `ApiToken`
(`models/api_token.py`, service `services/api_token_service.py`, routes
`/auth/api-tokens`, migration `83e1d5666f0f`).

- **Only a SHA-256 is stored**; the plaintext is returned once, at creation. A lookup by
  hash is the whole check, so there is nothing to compare in variable time.
- **Resolved by the same dependencies as a JWT** (`get_current_user`,
  `get_current_user_optional`, `get_kernel_user`, the WebSocket `ws_auth`): the key acts
  with its owner's own permissions, and a disabled owner is refused.
- **A key cannot manage keys**: the three `/auth/api-tokens` routes take
  `get_session_user`, which refuses `lnk_…`. A leaked key can neither mint new ones
  nor revoke its siblings to hide itself. Nor can it create, change or delete accounts:
  those `/users` routes take `get_session_admin`, so a key cannot set its owner's
  password or make an admin to sign in as. An admin's own password changes only through
  `/auth/change-password`, with the current one (`PATCH /users/{self}` refuses it).
- Revoke keeps the row (the list shows it revoked); `last_used_at` is written at most
  once a minute.
- Not built: keys scoped to one project, read-only keys.

## Database logins and secrets at rest (as-built)

No shared account to an external database: each user reaches it with their own login.
Plan and rationale: `docs/design/per-user-db-credentials-plan.md`.

- **`DatabaseCredential`** (`models/database_credential.py`), one per (user, database).
  `services/database_credential_service.py` is the only way to open an external
  database: `resolve_login(db, source, user_id)` returns the acting user's `Login`, or
  raises `CredentialRequired` → **HTTP 428** `{code: "database_credential_required"}`.
  Routes resolve it *before* any `except Exception`, which would turn it into a 422.
  The front's `apiFetch` catches the 428, opens `DatabaseLoginPromptHost`'s dialog and
  retries; the MCP turns it into "ask the user to enter it in Linkr".
- **The database form's username + password** become the author's own login
  (`_split_login`); `connection_config` never stores either.
- **Session-only logins** live in process memory, forgotten on logout / idle / restart;
  `DataSource.require_session_only` forbids stored ones.
- **Changing engine/host/port/database/sslmode drops every login** to the database
  (`forget_all`), so nobody can re-point it at their own server to collect passwords.
- **Per user, never shared**: warm connections (`connection_pool` key
  `<source id>:user:<n>`) and database stats (`cache_key` `<id>:user:<n>`). File
  databases keep one shared copy (principal `""`). The database stats cache of an
  external database is writable with `databases:read` — it is the reader's own.
- **Per database, shared**: the concept list Parquet (`<id>.parquet`, its counting run)
  and the concept stats — aggregates every user of the database reads, computed once
  whoever's login ran them, so writing them takes `databases:write` on every engine.
  A user's login changing leaves them in place.
- **Jobs** resolve their launcher's login when they run (derive, ETL); a derived schema
  registered as a database gets the launcher's login as their own.
- **`core/crypto.py`**: AES-256-GCM with associated data — every secret is sealed to a
  context (`db:<user>:<source>:<target…>`, `git:<user>:<host>`, `ide:<connection>`) and
  opens under no other. Own key: `LINKR_ENCRYPTION_KEY`, else generated once into
  `data_dir/secret.key` (0600); never derived from the JWT secret, never in the Linkr
  database. `LINKR_ENCRYPTION_OLD_KEYS` keeps rotated keys readable (`needs_reseal`).
- Postgres connections carry `application_name=linkr`.
- **Not built**: `client_recipe` still hands the user's own password to their kernel,
  which an agent's `run_code` shares (see the plan, §7); per-user IDE connections.

## Access log (as-built)

`core/audit.py`. Not a table: JSON lines in `data_dir/audit/YYYY-MM-DD.jsonl` (+ stdout,
logger `linkr.audit`), compacted every 6 h into `YYYY-MM.parquet` (zstd) and read with
DuckDB; months past `LINKR_AUDIT_RETENTION_DAYS` (365) are deleted.

- **Written by `AuditMiddleware`** (pure ASGI, outermost, HTTP + WebSocket) through a
  context var; the auth dependencies name the actor (`set_actor`, `via` = web /
  api_key / kernel); the data choke points `bind` what they touched (`query`,
  `introspect`, `concept_cache_refresh`, `etl_run`, `run_code`, `derive`,
  `credential_set/forget`, and one line per `client_recipe` password handed out).
  A line is kept when an action was bound, the request was refused (401/403/428) or it
  changed something — not for plain reads. Jobs get `job_scope` with the launcher.
  Work `core/deferred` answers 202 for gets a second line when it ends
  (`audit.follow`): same request id, final status, and what it bound after the 202
  (an export's size, a query's row count).
- **Never result data**; `detail` is SQL/code within 2 KB, a longer one reduced to its two ends and the sha256 of the whole, whose full text is kept in `audit/details/<sha256>.txt.gz` (0600, same retention, a text over 4 MB compressed keeps 1 M characters at each end) and served by `GET /audit-log/details/{sha256}`. A database's `error` passes `redact.log_safe_error`: in full only in a shape known to hold no row value, else its class alone; a connection failure (`bind(connection_error=…)`) passes `scrub_row_values`, which hides what is quoted. Text is written so DuckDB reads it back (a lone surrogate as its escape). The CSV export prefixes a text a spreadsheet would run with a `'`, in the file only. `error` is a refusal's
  reason or a failed access's driver text (password redacted, `core/redact.py`); stack
  traces stay in the server log.
- **Request id**: 12 hex chars per request, returned as `x-request-id`, written on the
  line and bound in structlog's context, so every server-log line of the request (the
  `app.*` stdlib loggers too) carries it. A reply that withholds its cause (a 500,
  "Connection failed") quotes it as `(ref. …)` (`audit.with_reference`).
- **Hash chain** (`seq`, `hash = sha256(prev + line)`), checked by `verify`, which goes on
  past a break and lists the first 100 (`brokenSeqs`). Compaction keeps a day file
  aside (`.quarantine`) when the reader skipped one of its lines. Assumes a
  single API worker. A column added later (`_LATER_COLUMNS`) is hashed only when set,
  so lines written before it still verify.
- Routes: `GET /audit-log` (paged / sorted / filtered server-side: `limit`, `offset`,
  `sort`, `desc`, `filters` = JSON column → text or list; column names whitelisted
  by `VIEW_COLUMNS`, values bound), `/audit-log/export` (CSV of every matching
  line, written by DuckDB), `/audit-log/verify` (global `audit-log:read`),
  `GET /auth/my-activity`. UI: Settings → Access log, on `DataTable`'s server mode.

## Permissions Model (as-built)

What Linkr guarantees inside an SPE, how, and what was left out by decision: `docs/design/spe-security.md`.

- **Three tiers** — Global / Workspace / Project — over a resources × actions catalogue (`apps/api/app/core/permissions.py`): most resources carry `read/write/delete`. `execute` is split by risk: `ide:execute` = run **arbitrary** code (the RCE-sensitive one), while `patient-data`/`datasets`/`dashboards` carry an `execute` that narrows who may run a code-backed widget/analysis — `/execute` and `/execute/run-as-job` run client-sent code, so they require `ide:execute` in addition, whatever the `purpose`. Global resources: `workspaces` (= create), `users`, `roles`, `organizations`, `app-database`, `audit-log`, `project-folders` (import from a folder bound to another project), plus cross-cutting `all-workspaces` / `all-projects`; `reports` is reserved (stub page) so roles can pre-grant.
- **Resolution**: global admin > project override (`project_members` — may broaden, restrict, or set `none` = project hidden) > inherited workspace role. Roles are permission bundles (viewer < editor < owner, plus custom roles).
- **A project always belongs to a workspace** (`projects.workspace_id` NOT NULL; create and move both need `projects:write` on the destination). There is no "unassigned" fallback: it used to resolve to `owner` for every user, i.e. `ide:execute` for anyone.
- **`ide:execute` = trusted with the instance.** Kernels, the terminal and package installs start from an allowlisted environment (`services/execution/child_env.py` — no `LINKR_SECRET_KEY`, encryption keys, DB URL or tokens; the `LINKR_*` bridge is added explicitly), and the Docker image serves as the unprivileged `linkr` user (data in `/var/lib/linkr`, API port on loopback). But a kernel still runs as the API's OS user, so it can read `data_dir` (`secret.key`, `linkr.db`) from disk: grant `ide:execute` only to people trusted with the whole instance, until kernels get their own OS identity.
- **Instance boundary settings** (all in `config.py`, all `LINKR_*`): `DB_ALLOWED_HOSTS` (where external databases may be reached, `services/data/db_host_guard.py`), `EXPORT_MIN_COUNT` (small-count masking of mapping exports, `services/export_masking.py` + twin `lib/concept-mapping/export-masking.ts`, one shared fixture; the front reads the instance value from `/setup/status`), `TRUSTED_HEADER` + `TRUSTED_PROXIES` + `TRUSTED_PROXY_SECRET` (sign-in by the front proxy's header, believed only with the secret in `X-Linkr-Proxy-Secret` — the peer is always nginx in Docker, kernels included; `core/trusted_header.py`), `AUDIT_RETENTION_DAYS` (≥ 1, no other bound: the institution sets its own). `PASSWORD_MIN_LENGTH` (default 12, ≥ 8; `core/security.py` password_policy_error, which also caps at bcrypt's 72 bytes, refuses the username and the 100k most common passwords of `core/data/common-passwords.txt.gz`; its 422 detail is `{code, message}`, which the forms translate through `lib/password-policy.ts`; the front reads the minimum from `/setup/status`). API responses carry a no-render CSP and friends (`core/security_headers.py`); the app's pages get theirs from nginx, without `script-src` (widgets run inline scripts in srcdoc iframes, which inherit it).
- **A signing key from an example** (`LINKR_SECRET_KEY` = `change-me`, `dev-secret-change-in-production`…, outside `LINKR_DEBUG`; `core/example_secret.py`): the process starts but the lifespan starts nothing else, and a middleware outside every layer that reads a token answers each request 503 `{detail: {code: insecure_secret_key, message}}` and refuses each websocket before it opens. Only `/api/v1/health` answers (200, `status: refusing` + `refusal`). The web app shows `InsecureSecretKey` (the rotation steps) from `/setup/status` or any later request; the MCP passes the message on. A key shorter than 32 characters only warns.
- **Access log actions** beyond the query/code ones: `login` / `login_failed`, `download`, `export` (with size), `preview` (dataset rows), `password_change`.
- **Enforcement is server-side** (atomic `resource:action` checks — `require_project_permission` / `check_workspace_permission`; 403). UI gating is cosmetic only: `my-role` returns the effective permission list, the `can('resource:action')` hook disables/hides controls (front-only and admin → always true).
- **PO end-to-end validation of the catalogue is still pending** — see `docs/planning/README.md` (Permissions).

---

## Server-Owned Rendering

Built-in analysis widgets never send code in server mode: the client posts `{kind, spec}` to `POST /execute/render` (spec = column names + options, structured), and the server owns one static Python program per analysis kind (`apps/api/app/services/execution/render/` — table1, correlation-matrix, map, kaplan-meier, sankey, key-indicator, regression, plot-builder, statistical-tests). Each spec is validated (pydantic per kind, unknown keys rejected). `/execute` **refuses** `purpose="render"` (`execution.py`) — free-form code always requires `ide:execute` — which closes the viewer-RCE hole. The app-interpreter processes that run renders (and the `appEnv` prewarm) start in an empty temporary folder with `python -P`, in a warm-pool bucket of their own, so nothing they import or read by relative path comes from the project's files. Front-only keeps computing analyses in the browser.

---

## Versioning (as-built)

- **Detection**: shared table `git_sync_state(scope, entity_id, branch, synced_oid)` anchors the last synced commit. It is written **only where content was actually applied** — at push, and at a pull that took everything on offer. It is never inferred: `sync_state` used to backfill it from the scratch repo's `rev-parse HEAD`, but `_sync_remote_branch` resets that shared repo to `FETCH_HEAD` on every status/diff/push, so its HEAD tracks the *remote* and the adoption persisted a sync that never happened. An entity with no anchor stays unanchored (reporting nothing is honest; claiming a sync is not). Likewise a **partial** pull does not advance it: the anchor asserts "we hold this commit's content", and moving it would clear the banner and hide the un-taken files for good. Behind/diverged banner wired for projects + mapping-projects; **push is refused while behind** (`pull_required`).
- **Pull, two mechanisms**: **mapping-project** = fine-grained 3-way merge (BASE = anchor, REMOTE, LOCAL = DB) at the entity level (`concept-mapping/merge.ts`, `MappingProjectPull`): mappings merged per line keyed by **source+target** (ids are regenerated on import, never used as identity), metadata per field, source-concepts and scores as whole blocks (LFS-resolved via `pull-file`). **Every other scope** (workspace, project, SQL collection, ETL, catalog, DQ, schema preset, database) = the shared 3-way pull over the export tree, below. A pull never makes a git commit: it writes the DB + advances the anchor; the next push reflects the merge.
- **Settings scope `account`**: organizations / users / roles versioned as a first-class GitScope (`settings_repo_getter`, `settings_export_assemble.py`) reusing the same panel UI. **Passwords are never exported**; a re-imported user without a password hash lands disabled; upsert by stable identity (username / role name / org UUID-lineageId).
- **Source-concept-id ownership**: entries belong to each mapping project (`mapping-projects/{slug}/source-concept-ids/entries.json`); the workspace root keeps only `ranges.json` (per-badge allocation). Import/seed reconstruct the registry as the union of per-project entries (root `entries.json` read only as legacy fallback) + a monotone range merge (`nextId = max`) so a stale root never regresses the allocation counter.
- **Server-side ZIP build** for projects / workspaces / mapping-projects / settings (see Fullstack section above); **instance-field stripping** for mapping projects (drop ids/timestamps/local UUIDs and the `scoresFileSha`/`scoresFileName` blob pointers, stable sort, scores parquet gitignored, LFS opt-in).
- **Versioned similarity scores (2026-09-27)**: a parquet cannot be diffed, so the scores parquet stays gitignored and a method the user marks *versioned* (Manage suggestions › toggle per method, with its CSV size) travels as **one CSV per method**, `similarity-scores/<method>.csv` (`ai/claude-opus-4-8` → `similarity-scores/ai/claude-opus-4-8.csv`). The list is `versionedScoreMethods` on the mapping project, portable in `entity.json`. A CSV has no `method` column (the path carries it), rows sorted on the key, score `printf('%.4f')`, optional columns written only when the method fills them — the same DuckDB SQL front (`lib/concept-mapping/scores-csv.ts`, DuckDB-WASM) and back (`services/data/scores_service.py`), so an unchanged method rewrites the same bytes. Server-side, each CSV is cached under `data_dir/.cache/scores-csv/<project>/<sha>/` (`services/scores_export.py`) since the git status rebuilds the export on every refresh. The path rule and a header check live in `@linkr/format` (`scoreCsvPath`, `validateMappingProject`). The **Export tab ZIP** defaults to the same selection (versioned methods, CSV) — a front-only user commits that ZIP by hand — and lets the user pick any methods, as CSVs or one filtered `similarity-scores.parquet`. **Every import** (ZIP, git clone, workspace ZIP, seed via the entity's list) goes through `scores-restore.ts`: parquet first, then each CSV *replaces* its method's rows (`/scores/import-csv`, `replaceScoreMethods` front-only). **Pull**: the preview lists `similarity-scores/*.csv` as `{path: oid}` per side; a method whose oid moved since BASE is one whole-file row in the plan, and taking it runs `POST /git/mapping-projects/{id}/pull-scores` (the server reads the CSV at the remote head — never through the browser) and marks the method versioned locally, or the next push would delete it. Unmoved methods keep their local rows.

- **Pull, as redesigned (2026-08-12)**: the panel is **bidirectional** — when the remote is ahead, the push file list and commit box are *hidden* and the same panel shows what is coming in, in both tabs (cards in Quick actions, files in Details). Four cards are shared by both directions (all / general info / mappings / source concepts), differing only in the verb ("Sync" out, "Pull" in). Two cursors, not one: `synced_oid` = "we hold this commit's content" (the 3-way base, advances only on a *complete* pull) and `reviewed_oid` = "every incoming item got an explicit decision" (what gates the push, and what `behind` is measured against). That split is what makes a *partial* pull expressible — take some items, keep your version of the rest, and the declined ones simply reappear as local changes to push. Finalizing is gated on every item having a verdict: **accepting and declining are both decisions, an untouched row is not**. Conflicts never resolve in bulk (`PullMappingsTable` for mappings, inline sub-rows for metadata fields). The pull diff is a **projection of the merge plan**, not a file diff — only candidate fields/objects are rendered, so a raw `uid`/`createdAt` never appears and a 61 925-row CSV renders as its row tally. `source-concept-ids/` is merged monotonically on every pull with no user choice (local id wins, `nextId = max`) — it was pushed but never pulled, so badge allocations diverged silently. The scores parquet is not in the pull (gitignored, so never in a repo); the versioned methods' CSVs are, one whole-file row each (see *Versioned similarity scores* above). Code: `lib/pull-plan.ts`, `lib/concept-mapping/pull-plan-builder.ts` / `pull-diff.ts` / `pull-source-concept-ids.ts`, `components/versioning/PullPanel.tsx` + `PullFileRow` + `PullDiffDialog` + `MappingProjectPull`.

- **3-way pull over the export tree (2026-10-30)** — `docs/design/collaborative-versioning-plan.md` §9. Server: `POST /git/<scope>/<id>/three-way` lists every file the remote changed since the anchor with its base / local (the export as it stands, server-built) / remote text, binaries by blob id (`git_service.three_way`) — a file in LFS always whole, its three ids the content's `sha256:` (the pointer's oid vs the local content's hash); `POST …/merged-tree` returns the local export with the decisions applied as a ZIP (`{text}` / `{remote}` taken at the remote head, LFS resolved / `{delete}`, each with the `localOid` the decision was computed on: a file changed locally since answers 409 `local_changed` and `ThreeWayPull` prepares the pull again). A remote manifest whose `minAppVersion` is above this app refuses the pull up front (`prepareThreeWay`), and a merged manifest is stamped with the higher of the two sides'. Client (`lib/pull/`): `three-way.ts` turns files into items by kind — Markdown merged by paragraph, JSON objects by top-level field (`appVersion`/`minAppVersion` never items), keyed JSON arrays by element, code/CSV by line (`wiki/markdown-merge.ts`, `PARAGRAPHS`/`LINES`), binaries whole — and back into overrides; `apply.ts` re-imports the merged tree in place with `applyClonedEntity` (a project's accepted script deletions carried out explicitly; a database keeps its stored files when the tree carries no `data/`, `keepData`); the workspace applier writes its info (name, description, badges, README, licence), its wiki page by page, concept sets and service mappings file by file (local-only fields such as a set's dictionary kept), the badge ranges as one list, and each changed inline child — plugins included — through its own importer (matched by lineage, entity id, then folder name — never a local entity of another lineage; the folder's local manifest comes from the preview when its removal was taken): an entity a colleague added gets a shell row (`catalog/install.ts` `createShell`) then the import, one whose folder left the tree is deleted. A plugin pull writes the plugin's files and docs over its row (`readUserPluginFolder`); settings re-import the merged tree through `/settings/account/import-file`, which never deletes and never rewrites the signed-in admin's own account — `splitUnwritable` takes those changes off the plan and reports them, keeping the pull partial. A text result can be written by hand in the pull diff (`PullDiffDialog` `onEdit`, `overridesFor(…, edits)`): it is taken as it stands. A wiki page is keyed in `wiki/_tree.json` by its `entityId` (the name of its `.md`), with `lineageId` and `parentEntityId` — no local `id`/`parentId`; local ids derive as `wikiPageId(workspaceId, entityId)`, attachments travel as `pageEntityId` + `fileName` at `wiki/_attachments/<page>/<file>` (`lib/wiki/wiki-tree.ts`, twin `_wiki_tree`). Its `_tree.json` entry rides on its text row as "Page settings" (`wiki-pages.ts` `groupWikiPages`; decisions mapped back before the merged tree). `run.ts` (`finalizePull`, `pullEverything`) is what `ThreeWayPull` and the journeys run. `GitSyncPanel` uses `ThreeWayPull` for every scope but mapping projects (plugins and settings included; the settings' own pull dialog and its `pull-preview` / `import-remote` routes are gone). Safe on a server because a re-import rebuilds rows at key-derived ids and never touches what the export does not carry (IDE files, unversioned dataset data live on disk). Precondition, tested per kind: export → apply → export identical with ids kept (`lib/versioning-roundtrip.test.ts`, `e2e/server/versioning-roundtrip.spec.ts`) — which is what fixed DQ check ids (`dq-check-portable`), dataset-analysis ids/createdAt, `rawFileSha`, and the non-idempotent source-concepts masking (`masked_k`).
- **Quick-action cards by subject**, push and pull from one definition (`lib/pull-quick-actions.ts`): a workspace's Information / Wiki / Projects / SQL / ETL / DQ / Mapping / Catalogs / Schemas / Databases / Dictionaries / Plugins, a project's Information / Dashboards / Patient boards / Scripts / Cohorts / Datasets / Concept lists…; each file on the first card claiming it, the rest on "Other". Pull cards list elements by their human label (`element-label.ts`) with a take/keep pair each; push cards are "Sync all" then one per subject that changed (mapping projects keep one card).
- **Merge requests** for every scope (set aside 2026-11-05: UI hidden and review mode not enforced, `GIT_PROPOSALS_ENABLED`; routes and tests kept): `POST /git/<scope>/<id>/propose` commits the selection on `linkr/<user>/<time>` from the remote target branch (pull-first guard kept, anchor untouched), opens the MR (GitLab) / PR (GitHub) with the user's token (`forge_service`), records it (`git_proposals`); `GET …/proposals` lists them with the forge state. Workspace push policy (`workspaces.git_push_policy`, instance-only): in `review`, the server refuses direct pushes for the workspace and its entities and the panel only proposes. **Set aside (2026-11-05)**: both flags `GIT_PROPOSALS_ENABLED` (web `lib/git-proposals.ts`, `routes/git.py`) are off — no Propose button nor proposals list, no Settings › Versioning tab, the policy not enforced; the routes stay.
- **Remotes**: `LINKR_GIT_ALLOWED_HOSTS` lists hosts a remote may sit on despite a private address (and over http), for a hospital's internal forge; `LINKR_GIT_ALLOW_LOCAL_REMOTES` (dev only) accepts a local path / file://. The first push to an empty remote starts an orphan branch (a relinked entity no longer commits on the old repository's history). Workspace, project and SQL-collection pushes are anchored like the others.

Remaining work: `docs/planning/README.md` (Versioning).

## Entity documentation: README / LICENSE / attachments (as-built)

Every versionable entity carries its own documentation — workspace, project, mapping project, SQL collection, ETL pipeline, DQ rule set, data catalog, schema preset, user plugin.

- **Files, not metadata.** The docs travel as real files beside the manifest so git, GitHub/GitLab and the portal render them: `README.md` (+ `README.<lang>.md` per extra language), `LICENSE.md`, and `attachments/`. The entity JSON keeps only what a file cannot express — the licence **identity** (`license: {id, name}`, the text lives in `LICENSE.md`) and `readmeLang`. One module owns the writing on each side: `lib/entity-io.ts` (`writeReadmeFiles` / `writeLicenseFile` / `licenseMeta` / `stripEntityDocs` / `writeAttachmentFiles`) and its byte-faithful port `app/services/entity_docs.py`.
- **`readmeLang`.** The suffix-free `README.md` holds the *primary* language, which is English when present and otherwise the first one — so a French-only readme lands in `README.md`. The marker names that language, and is omitted when it is English (existing exports stay byte-identical). Without it the reader assumed `en`, relabelled French content as English on import, and a pull then overwrote the real English readme.
- **One filename rule.** `README_FILE_RE` (`lib/entity-tree.ts`, twinned by `_DOCS_RE` in `git_service.py`) is the single definition of what a README file is called and which language it holds, accepting a bare (`fr`) or regional (`pt-BR`) tag. It replaced seven copies with two different grammars, which disagreed enough that `README.pt-BR.md` classified as docs but matched no reader — its content was silently dropped.
- **Reserved at the root.** `isReservedTreeName` refuses `README*.md`, `LICENSE`/`LICENCE`/`COPYING` (several spellings) and `attachments` at an entity's tree root, in every create / rename / upload path: the export writes those names from the entity's own fields, so a user file of the same name is silently overwritten. Inside a subfolder they are ordinary files.
- **Attachments are polymorphic.** `readme_attachments(owner_type, owner_id, workspace_id, …)` — one table for all nine owners, since a per-owner FK would mean nine tables. That costs the FK cascade, so each entity's delete calls `attachment_service.delete_readme_for_owner`; `workspace_id` is kept (stamped **server-side** from the resolved owner, never trusted from the client) so deleting a workspace still cascades. Authorization always re-derives the owner from the DB and maps `owner_type` through an allowlist, so an attachment is governed by its entity's own resource (an ETL pipeline's README needs `etl:*`, not `workspace-summary:*`). Blobs are content-addressed (`sha256`) and deduplicated.
- **Deterministic order.** `attachments/_meta.json` is sorted by attachment id on both sides — neither the IDB index nor a bare `SELECT` promises an order, and a mismatch is a false git diff that flips on every export.
- **Pull.** `lib/entity-docs-pull.ts` is the shared reader/comparator for all three scopes that pull selectively (project, ETL pipeline, mapping project), including `withEntityDocs`, which folds `README.md`/`LICENSE.md` back onto a manifest during a list-page import.

## Agents (as-built)

Linkr has no assistant of its own and configures no language model. Agents run in external clients (Claude Code, LibreChat) and act on the app through the `linkr` MCP server (`packages/linkr-mcp`, see `docs/design/ai-agents-plan.md`); the model, its keys and whether it is remote are the client's configuration, not Linkr's.

- **Removed**: the in-app dashboard assistant, its model bench and saved conversations (migration `0d1f42d46e99`), then the workspace LLM providers, their proxy, the `llm-config` permission and `LINKR_ALLOW_REMOTE_LLM` (migration `bd2a370a8c3a`), which had no caller left.
- **Concept mapping**: `tools-mapping.ts` reads a mapping project's flat source (`POST /mapping-projects/{id}/query`), searches the workspace vocabulary library with the app's own builders (`mapping-queries.ts`, `concept-detail-queries.ts`; `resolveVocabularyTarget`: the library, else a project's older vocabulary database — never the source database; with neither, the search tools say to import a vocabulary; a database project is read from its extraction only, and until it has one the source-concept tools throw `NOT_EXTRACTED_ERROR`), and writes either AI suggestions — `POST /mapping-projects/{id}/scores/append` merges `ai/<model>` rows into the project's scores parquet server-side (DuckDB, key `(vocabulary, code, concept_id, method)`, existing rows kept, file created when absent) — or mappings through `/concept-mappings/batch`, then refreshes the project's `stats` as the app does. Both writes notify (`entity_type` `mapping_project`); the front refresher reloads the open project's mappings and re-indexes its scores.
- **Cohort freeze & ATLAS import** (`tools-cohorts-extra.ts`): freezing a project cohort is server-side in server mode — the client (app store or MCP) builds the membership query with `buildCohortMembershipSql` and `POST /cohorts/{id}/materialize` runs it whole (Arrow, no 10k row cap) on the cohort's database and stores the materialization (`cohort_service.build_materialization`, mirror of the WASM path's `lib/cohort-materialization.ts`), with the database it was frozen on (`dataSourceId`; a cohort bound to a database is frozen on that one only); `DELETE /cohorts/{id}/materialization` unfreezes. A PATCH moving the cohort to another database unfreezes it too (materialization, `resultCount` and `attrition` dropped, recorded as an unfreeze; `withUnfreezeOnRebind` on the client), and a materialization of another database than the cohort's is never served (`schemas/cohort.served_materialization`; one without `dataSourceId`, frozen before it was recorded, counts as the cohort's). Event-level and database-owned cohorts are refused, as in the UI. Both notify with a `materialization` detail and are undoable. `import_atlas_cohort` runs the Import ATLAS dialog's converter (`cohorts/atlas/atlas-converter.ts`, pure) and returns its warnings — every ATLAS feature the tree does not carry — plus a check of the tree against the database's mapping.
- **Derived databases**: `tools-derive.ts` runs the app's *Derive* flow. The request is the app's own (`lib/cohort-derive`: `derivationRequest` builds the membership SQL and provenance, `derivedDatabaseRow` the row of the new managed database, `lib/cohort-key` the cohort's export key), then, as `deriveIntoNewDatabase` does, `POST /data-sources` creates the target (deleted again if the derivation is refused) and `POST /data-sources/{id}/derive` queues the job. The tool returns the job id at once; `get_job_status` reads `GET /jobs/{id}` (owner only). A project cohort derives from the database it runs on, without `cohortId` (unrecorded on the cohort). For an external client the derive route notifies (`entity_type` `database`, `detail.part` `derivation`) when the job starts, ends and fails, from the job's own session; the front refresher re-reads the database list (`applyRemoteChange`).
- **Skills**: the procedures agents follow live in `packages/linkr-mcp/skills/` in the open Agent Skills format, not in `.claude/` — any model in any client that loads skills uses them (LibreChat imports the zip from `npm run skill:pack`; `.claude/skills/concept-mapping` is a link for Claude Code). The concept-mapping skill is versioned for citation (`metadata.version` + `CHANGELOG.md`).
- **Documentation**: `search_docs` / `read_doc` read the user docs from `/docs-index.json`, which linkr-website builds from its MDX pages (`src/lib/docs-index/`, along with `llms.txt` and `llms-full.txt`). The website stays the single source of the user docs; the MCP only downloads its published index, so any instance searches the docs matching the published site.
