import asyncio
import concurrent.futures
import contextlib
import contextvars
import functools
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException, status
from sqlalchemy import delete as sa_delete, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import audit
from app.models.cohort import Cohort
from app.models.data_catalog import DataCatalog
from app.models.data_source import DataSource, DataSourceFile, alias_key
from app.models.dq_rule_set import DqRuleSet, DqRunHistory
from app.models.etl_pipeline import EtlPipeline
from app.models.project import Project
from app.models.pseudonym_key import PseudonymKey
from app.models.stats_cache import StatsCache
from app.models.user import User
from app.schemas.data_source import (
    DatabaseConnectionInfo,
    DataSourceCreate,
    DataSourceFileImportRequest,
    DataSourceUpdate,
    ParquetTablePath,
)
from app.services import (
    attachment_service,
    author_provenance,
    blob_cleanup,
    blob_store,
    concept_profile_service,
    concept_stats_cache_service,
    database_credential_service,
    fs_browser,
    git_secret,
    stats_cache_service,
)
from app.services.database_credential_service import Login, pool_key, with_login
from app.services.data import (
    concept_cache_fs,
    connection_pool,
    db_connect,
    flight,
    managed_db,
    query_cancel,
)
from app.services.data import parquet_layout as parquet_layout_fs
from app.services.data import pushdown as remote
from app.services.data.db_host_guard import DbHostNotAllowed

# External network databases reached via DuckDB's ATTACH extensions.
_EXTERNAL_ENGINES = db_connect.EXTERNAL_ENGINES
# File databases uploaded to the blob store and attached from disk server-side.
_FILE_ENGINES = ("duckdb", "sqlite")


_PARQUET_SUFFIXES = (".parquet", ".pq")


def _server_path_files(path: str) -> list[tuple[str, str]]:
    """(file_name, absolute_path) for a `serverPath` source. A file is itself the
    single entry; a directory contributes its Parquet files, recursively — the
    layout ETL tools emit (one subfolder per table, possibly sharded).

    Unlike the blob store, these are real paths in a real folder, so the names
    carry their true extension and `_is_parquet_folder` / `group_parquet_tables`
    classify them exactly as they do an upload."""
    target = Path(path)
    # A config persisted before `serverPath` was refused inside Linkr's data
    # folder still sits in the database: never attach it.
    if fs_browser.reserved_refusal(target):
        return []
    if target.is_file():
        return [(target.name, str(target))]
    if not target.is_dir():
        return []
    found = fs_browser.files_under(target, _PARQUET_SUFFIXES)
    # Relative names so a nested layout groups by table the way an upload's
    # webkitRelativePath does.
    return [(str(p.relative_to(target)), str(p)) for p in found]


async def _source_files(db: AsyncSession, source: DataSource) -> list[tuple[str, str]]:
    """(file_name, path) for each file backing the source, in insertion order.

    Four origins, one contract: a `serverPath` source reads the server filesystem
    in place, a managed database its own file, the workspace vocabulary library
    its partitions folder, everything else the blob store."""
    if (source.connection_config or {}).get("vocabularyLibrary"):
        from app.services import vocabulary_library

        return vocabulary_library.library_files(source.workspace_id)
    path = server_path(source)
    if path:
        return _server_path_files(path)
    files = await list_files(db, source.id)
    return [(f.file_name, str(blob_store.path_for(f.content_hash))) for f in files]


_FREE_SQL_KEYS = frozenset({"customSql", "expr", "where"})


def free_sql_fragments(mapping: object) -> set[str]:
    """The SQL a schema mapping or its overrides hold as text (lib/schema-classes)."""
    if isinstance(mapping, list):
        return {fragment for item in mapping for fragment in free_sql_fragments(item)}
    if not isinstance(mapping, dict):
        return set()
    found: set[str] = set()
    for key, value in mapping.items():
        if key in _FREE_SQL_KEYS and isinstance(value, str):
            if value.strip():
                found.add(value.strip())
        else:
            found |= free_sql_fragments(value)
    return found


async def source_files(db: AsyncSession, source: DataSource) -> list[tuple[str, str]]:
    """Public `_source_files`, for the vocabulary library reading an older
    per-project vocabulary database as an export."""
    return await _source_files(db, source)


# Twin of the frontend's `TABLE_HEAD_RE` (lib/ddl-parse.ts); ASCII, as JS `\w` is.
_DDL_TABLE_RE = re.compile(
    r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:"?(\w+)"?\.)?"?(\w+)"?\s*\(',
    re.IGNORECASE | re.ASCII,
)


def _known_tables(source: DataSource) -> list[str]:
    """Table names that identify a Parquet file by its path: the mapping's
    `knownTables` plus every table its DDL declares, schema-qualified when the DDL
    qualifies it. Mirrors the frontend's `fileGroupingTables`."""
    mapping = source.schema_mapping or {}
    known = mapping.get("knownTables")
    names = {str(t).lower() for t in known} if isinstance(known, list) else set()
    ddl = mapping.get("ddl")
    if isinstance(ddl, str):
        names.update(
            (f"{m.group(1)}.{m.group(2)}" if m.group(1) else m.group(2)).lower()
            for m in _DDL_TABLE_RE.finditer(ddl)
        )
    return sorted(names)


def _is_parquet_folder(config: dict, files: list[tuple[str, str]]) -> bool:
    """Multiple files (or a Parquet-typed import) → a folder of Parquet tables
    rather than one attachable DuckDB/SQLite database file."""
    if len(files) > 1:
        return True
    return bool(files) and files[0][0].lower().endswith((".parquet", ".pq"))


def parquet_table_paths(
    source: DataSource, files: list[tuple[str, str]]
) -> dict[str, list[str]]:
    """Table name → blob path(s) for a Parquet source.

    Delegates the grouping to db_connect so the names shown match the ones the
    SQL editor resolves; a file whose name yields no safe identifier is dropped
    there, and is therefore absent here too.
    """
    return db_connect.group_parquet_tables(files, _known_tables(source))


def _file_size(path: Path | str) -> int | None:
    """Bytes on disk, or None when the file cannot be stat'd. None rather than 0
    so the UI can tell "missing" from "empty"."""
    try:
        return Path(path).stat().st_size
    except OSError:
        return None


def _parquet_table_entries(groups: dict[str, list[str]]) -> list[ParquetTablePath]:
    """Build the API rows for grouped Parquet tables, stat'ing each file once.

    Shared by the three branches of `connection_info` (server folder, blob store,
    single file) so the size and existence of a table are decided the same way in
    all of them — they used to each spell out the `exists` check.
    """
    entries: list[ParquetTablePath] = []
    for table, table_paths in sorted(groups.items()):
        # Unreadable or gone files are left out of the total rather than counted
        # as 0, so a partial table does not look complete.
        sizes = [n for n in (_file_size(p) for p in table_paths) if n is not None]
        entries.append(
            ParquetTablePath(
                table=table,
                paths=table_paths,
                exists=all(Path(p).is_file() for p in table_paths),
                size_bytes=sum(sizes) if sizes else None,
            )
        )
    return entries


# Connection-config keys holding a secret credential. Pulled out of the JSON
# config (which the API returns) before it is stored.
_SECRET_KEYS = ("password", "token")


def strip_secrets(config: dict | None) -> dict:
    """Return a copy of `config` with secret credentials removed."""
    if not config:
        return {}
    return {k: v for k, v in config.items() if k not in _SECRET_KEYS}


def _split_login(config: dict | None) -> tuple[dict, tuple[str, str] | None]:
    """A database's config never keeps a login: each user has their own. A
    username + password typed in the create/edit form become the author's own
    login; the stored config keeps only where the database is."""
    config = dict(config or {})
    username = config.get("username")
    password = _extract_secret(config)
    stored = {k: v for k, v in config.items() if k not in database_credential_service.LOGIN_KEYS}
    login = (str(username), password) if username and password else None
    return stored, login


def server_path(source_or_config) -> str | None:
    """The absolute server path this source points at, if it is a `serverPath`
    source (data already on the server, never uploaded). Accepts a DataSource or
    a raw config dict."""
    config = (
        source_or_config
        if isinstance(source_or_config, dict)
        else (source_or_config.connection_config or {})
    )
    raw = config.get("serverPath")
    return str(raw) if raw else None


async def enforce_server_path(
    db: AsyncSession, config: dict | None, user: User | None, workspace_id: str | None = None,
    stored: dict | None = None,
) -> None:
    """Re-enforce the browse-root boundary wherever a config is PERSISTED. The
    picker validates client-side, but create/update take a plain JSON config — so
    without this a hand-made request could point a source at any file the server
    can read (/etc/passwd, Linkr's own database, another project's folder) and
    read it back through the query route. Without a `user` (an internal update
    re-saving a stored config) only the reserved places are refused. Another
    workspace's database files are refused to a path newly set, not to the one
    already `stored`: a mart registered in two workspaces keeps working. Raises
    FsBrowseError."""
    path = server_path(config or {})
    if not path:
        return
    scope = (
        await fs_browser.import_scope(
            db, None, user, workspace_id=workspace_id, other_databases=path != server_path(stored or {}),
        )
        if user is not None
        else fs_browser.FolderScope(whole_fs_allowed=False)
    )
    fs_browser.validate_source_path(path, scope)


async def enforce_root_cert(db: AsyncSession, config: dict | None, user: User | None, stored: dict | None = None) -> None:
    """`sslrootcert` names a file this server reads whenever the source is opened,
    so it stays within what the writer may read, as `serverPath` does. An instance
    admin may name one outside the browse roots (the system's CA folder). A value
    already stored stays editable around. Raises FsBrowseError."""
    path = (config or {}).get("sslrootcert")
    if not path or path == (stored or {}).get("sslrootcert"):
        return
    if not isinstance(path, str) or "\0" in path:
        raise fs_browser.FsBrowseError("sslrootcert is not a file path")
    if user is None or user.role != "admin":
        scope = (
            await fs_browser.import_scope(db, None, user, other_databases=False)
            if user is not None
            else fs_browser.FolderScope(whole_fs_allowed=False)
        )
        fs_browser.validate_source_path(path, scope)
    if not Path(path).is_file():
        raise fs_browser.FsBrowseError("sslrootcert is not a file on this server")


def _extract_secret(config: dict | None) -> str | None:
    """The first secret credential present in the config (password or token)."""
    if not config:
        return None
    for key in _SECRET_KEYS:
        if config.get(key):
            return str(config[key])
    return None


# --- Data sources ----------------------------------------------------------

async def list_all(db: AsyncSession) -> list[DataSource]:
    result = await db.execute(select(DataSource))
    return list(result.scalars().all())


async def list_for_workspace(db: AsyncSession, workspace_id: str) -> list[DataSource]:
    result = await db.execute(
        select(DataSource).where(DataSource.workspace_id == workspace_id)
    )
    return list(result.scalars().all())


async def get(db: AsyncSession, source_id: str) -> DataSource | None:
    return await db.get(DataSource, source_id)


class AliasTaken(ValueError):
    """Another database of the same workspace already has this alias."""


async def _aliases_in_workspace(
    db: AsyncSession, workspace_id: str | None, except_id: str | None = None
) -> dict[str, str]:
    """`alias_key` -> alias of the workspace's databases."""
    # A script finds a database by alias within its project's workspace
    # (linkr.connect), so the alias is unique there — not instance-wide: the same
    # database installed in two workspaces keeps its alias in both.
    query = select(DataSource.id, DataSource.alias).where(DataSource.workspace_id == workspace_id)
    return {alias_key(alias): alias for id_, alias in (await db.execute(query)).all() if id_ != except_id}


async def ensure_alias_free(
    db: AsyncSession, workspace_id: str | None, alias: str, except_id: str | None = None
) -> None:
    other = (await _aliases_in_workspace(db, workspace_id, except_id)).get(alias_key(alias))
    if other is not None:
        raise AliasTaken(f"Another database of this workspace already uses the alias '{other}'.")


async def free_alias(db: AsyncSession, workspace_id: str | None, alias: str) -> str:
    """`alias`, or `alias_2`, `alias_3`… — for a row registered after work already
    done, where refusing would lose it."""
    taken = await _aliases_in_workspace(db, workspace_id)
    if alias_key(alias) not in taken:
        return alias
    n = 2
    while alias_key(f"{alias}_{n}") in taken:
        n += 1
    return f"{alias}_{n}"


async def _commit_alias(db: AsyncSession, alias: str) -> None:
    """Commit, reading the unique constraint's refusal as the 409 the service's
    own check gives: another request took the alias between the two."""
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if "alias" not in str(exc.orig):
            raise
        raise AliasTaken(f"Another database of this workspace already uses the alias '{alias}'.") from exc


def _refuse_file_left_behind(source_id: str | None) -> None:
    """A new database never opens a file it did not build: whatever sits at its
    default path belongs to a database that no longer exists."""
    if source_id and managed_db.file_left_behind(source_id):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "code": "database_file_left_behind",
                "message": (
                    "A file left by a deleted database still occupies this id. It is removed automatically "
                    "by the storage sweep, once it is over an hour old (several hours at most): "
                    "try again later, or choose another id."
                ),
            },
        )


def _refuse_managed_id(source_id: str | None) -> None:
    """A managed database's file is named after its id: lowercase letters, digits, `-` and `_`."""
    if source_id is not None and not managed_db.valid_id(source_id):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            {
                "code": "managed_database_id_invalid",
                "message": (
                    "A database Linkr creates is named after its id, which may hold only lowercase letters, "
                    "digits, '-' and '_' (at most 128 characters)."
                ),
            },
        )


async def create(db: AsyncSession, data: DataSourceCreate, owner: User) -> DataSource:
    payload = data.model_dump(exclude_none=True)
    await ensure_alias_free(db, payload.get("workspace_id"), payload["alias"], payload.get("id"))
    await _refuse_id_naming_a_key(db, payload.get("id"))
    # A foreign instance's created_by_id is meaningless here — never persist it;
    # stamp_creator derives the right local id (ORCID/email match, or NULL).
    payload.pop("created_by_id", None)
    config = payload.get("connection_config")
    await enforce_server_path(db, config, owner, payload.get("workspace_id"))
    await enforce_root_cert(db, config, owner)
    if (config or {}).get("managed"):
        _refuse_managed_id(payload.get("id"))
        _refuse_file_left_behind(payload.get("id"))
    if config is not None:
        config = _keep_managed_path(config, None)
    payload["connection_config"], login = _split_login(config)
    # The git access token never lands in the entity's JSON column (it would be
    # served straight back by the API); git_credential_service holds it per host.
    git_secret.apply_to_entity(None, payload)
    source = DataSource(**payload, owner_id=owner.id)
    await author_provenance.stamp_creator(db, source, payload, owner)
    db.add(source)
    await _commit_alias(db, source.alias)
    await db.refresh(source)
    # Keyed by an id the client may choose, with no row to cascade from.
    concept_cache_fs.invalidate(source.id)
    await stats_cache_service.delete_with_prefix(db, "database", source.id)
    await _forget_results(db, source.id, source.workspace_id, unlink_projects=False)
    await attachment_service.delete_readme_for_owner(db, "data-source", source.id)
    if login and database_credential_service.is_external(source):
        await database_credential_service.save(db, source, owner.id, *login, remember=True)
    return source


async def invalidate_concept_caches(db: AsyncSession, source_id: str) -> None:
    """Drop what the concepts of a database were computed from its data: the
    concept list and its counting run, the stats cached per concept and the
    concept profiles. For every write to its data, so the next visitor
    recomputes against it."""
    concept_cache_fs.invalidate(source_id)
    await concept_stats_cache_service.delete_for_source(db, source_id)
    await concept_profile_service.delete_for_source(db, source_id)


# The fields a database's data and concept list are read through.
_CACHE_INPUTS = ("connection_config", "schema_mapping", "schema_overrides", "derived_from")


async def update(
    db: AsyncSession,
    source: DataSource,
    data: DataSourceUpdate,
    *,
    editor_id: int | None = None,
    managed_path_set: str | None = None,
    built_managed_file: bool = False,
) -> DataSource:
    """`managed_path_set` is create-from-ddl's alone: the validated location of the
    file it just created. Every other caller keeps the stored one. So is
    `built_managed_file`: the file at the default path is the one it just built.

    A login typed in the edit form becomes the editor's own (`editor_id`).
    Changing where the database points drops every user's login to it."""
    changes = data.model_dump(exclude_unset=True)
    if changes.get("alias") is not None and changes["alias"] != source.alias:
        await ensure_alias_free(db, source.workspace_id, changes["alias"], source.id)
    login = None
    before = dict(source.connection_config or {})
    if "connection_config" in changes:
        editor = await db.get(User, editor_id) if editor_id is not None else None
        await enforce_server_path(db, changes["connection_config"], editor, source.workspace_id, source.connection_config)
        await enforce_root_cert(db, changes["connection_config"], editor, source.connection_config)
        if (changes["connection_config"] or {}).get("managed") and not before.get("managed") and not built_managed_file:
            _refuse_file_left_behind(source.id)
        changes["connection_config"] = _keep_managed_path(
            changes["connection_config"] or {}, source.connection_config
        )
        if managed_path_set:
            changes["connection_config"]["managedPath"] = managed_path_set
        changes["connection_config"], login = _split_login(changes["connection_config"])
    retargeted = "connection_config" in changes and database_credential_service.target_changed(
        before, changes["connection_config"]
    )
    now_session_only = changes.get("require_session_only") and not source.require_session_only
    # What the caches are computed from. Not the status, the stats, the name…: a
    # re-test writes those back every time a database page opens, and dropping
    # the concepts loaded from it there made them vanish on every visit.
    data_changed = any(
        key in changes and changes[key] != (before if key == "connection_config" else getattr(source, key))
        for key in _CACHE_INPUTS
    )
    git_secret.apply_to_entity(source, changes)
    for key, value in changes.items():
        setattr(source, key, value)
    # A database is created from the workspace pointer, which publishes no author,
    # so the create stamped the importing user. The clone then writes the repo's
    # real author a moment later — without re-resolving the id, the UI kept
    # re-hydrating the importer's name over the snapshot it just stored.
    # After the setattr loop, like the other services: it must overwrite whatever
    # created_by_id the changes carried, not be overwritten by it.
    await author_provenance.relink_creator_on_update(
        db, source, changes, await db.get(User, editor_id) if editor_id is not None else None,
    )
    await _commit_alias(db, source.alias)
    await db.refresh(source)
    if retargeted or now_session_only:
        await database_credential_service.forget_all(db, source.id)
    if retargeted:
        await stats_cache_service.delete_with_prefix(db, "database", source.id)
    # A changed host/credential/file must not keep being served through a warm
    # connection opened against the old config.
    if data_changed or login:
        connection_pool.invalidate(source.id)
    # The concept caches reflect the old data; drop them so the next visitor
    # recomputes against the new config.
    if data_changed:
        await invalidate_concept_caches(db, source.id)
    if login and editor_id is not None and database_credential_service.is_external(source):
        await database_credential_service.save(
            db, source, editor_id, *login, remember=not source.require_session_only
        )
    return source


def created_data(source: DataSource) -> str | None:
    """What Linkr created for this database and may remove with it: `file` for a
    DuckDB file in a server folder the user chose, `schema` for the SQL schema a
    cohort was derived into (a database declared on it). None for anything else
    — a connection someone added points at data Linkr never made. A file in
    Linkr's own folder is not listed: it always goes with its database."""
    config = source.connection_config or {}
    if is_managed(source) and config.get("managedPath"):
        return "file"
    created = source.linkr_created or {}
    # Only the schema a derivation recorded creating, and only while the
    # connection still points at it: a schema edited in by hand is not Linkr's.
    schema = created.get("schema")
    if (
        schema and config.get("schema") == schema and config.get("engine") not in (None, "duckdb")
        and created.get("server") == server_of(config)
    ):
        return "schema"
    return None


def server_of(config: dict) -> list:
    """Which server a connection reaches — what a recorded schema belongs to."""
    return [config.get("engine"), config.get("host"), config.get("port"), config.get("database")]


async def _drop_created_data(source: DataSource, kind: str, login: Login | None) -> None:
    config = source.connection_config or {}
    if kind == "file":
        path = managed_path(source)
        for part in (path, path.with_name(path.name + ".wal")):
            part.unlink(missing_ok=True)
        return
    from app.services.data import cohort_derive

    target = cohort_derive.TargetSpec(
        "external", config=with_login(config, login), password=login.password if login else None,
        schema=config["schema"],
    )
    await asyncio.to_thread(cohort_derive.drop_schema, target)


def _names_key_of(database_id: str):
    """Rows that may name a key of derivations into `database_id` — narrowed
    case-sensitively by `_is_key_of`, SQLite's LIKE ignoring case."""
    return or_(PseudonymKey.id == database_id, PseudonymKey.id.startswith(f"{database_id}.", autoescape=True))


def _is_key_of(key_id: str, database_id: str) -> bool:
    return key_id == database_id or key_id.startswith(f"{database_id}.")


async def _forget_pseudonym_keys(db: AsyncSession, source: DataSource, dropped_schema: bool) -> None:
    """The keys of the derivations written into this database, and of the schema
    it was declared for when that schema is dropped with it: nothing they drew
    is left. Only its own workspace's: a key's name is built from a database id
    the client may choose, so it may also read as the name of another
    workspace's derivation."""
    created = source.linkr_created or {}
    schema_key = (
        f"{created['targetId']}.{created['schema']}"
        if dropped_schema and created.get("targetId") and created.get("schema") else None
    )
    candidates = (await db.execute(
        select(PseudonymKey).where(
            PseudonymKey.workspace_id == source.workspace_id,
            or_(_names_key_of(source.id), PseudonymKey.id == (schema_key or source.id)),
        )
    )).scalars().all()
    for row in candidates:
        if _is_key_of(row.id, source.id) or row.id == schema_key:
            await db.delete(row)


async def _refuse_id_naming_a_key(db: AsyncSession, source_id: str | None) -> None:
    """A database id never reads as the name of a kept key, which is the
    database's id or `<id>.<schema>`."""
    if not source_id:
        return
    rows = (await db.execute(select(PseudonymKey.id).where(_names_key_of(source_id)))).scalars().all()
    if any(_is_key_of(key_id, source_id) for key_id in rows):
        raise HTTPException(status.HTTP_409_CONFLICT, "This id is already in use: choose another one.")


async def _forget_results(db: AsyncSession, source_id: str, workspace_id: str | None, *, unlink_projects: bool) -> None:
    """What the entities of `workspace_id` computed from database `source_id` and
    keep under its plain id: frozen cohorts, data-quality runs, catalog and ETL
    results. The entities and their pointer stay, for a re-import. Another
    workspace's rows are left alone: the id is the client's choice."""
    projects = (await db.execute(select(Project).where(Project.workspace_id == workspace_id))).scalars().all()
    cohorts = (await db.execute(select(Cohort).where(
        Cohort.data_source_id == source_id, Cohort.project_uid.in_([p.uid for p in projects]),
    ))).scalars().all() if projects else []
    for cohort in cohorts:
        cohort.materialization = None
        cohort.result_count = None
        cohort.attrition = None
    if unlink_projects:
        for project in projects:
            ids = project.linked_data_source_ids or []
            if source_id not in ids:
                continue
            refs = project.linked_data_source_refs or []
            keep = [i for i, linked in enumerate(ids) if linked != source_id]
            project.linked_data_source_ids = [ids[i] for i in keep]
            project.linked_data_source_refs = [refs[i] if i < len(refs) else {} for i in keep]
    await db.execute(sa_delete(DqRunHistory).where(
        DqRunHistory.data_source_id == source_id, DqRunHistory.workspace_id == workspace_id,
    ))
    rule_sets = (await db.execute(select(DqRuleSet).where(
        DqRuleSet.data_source_id == source_id, DqRuleSet.workspace_id == workspace_id,
    ))).scalars().all()
    for rule_set in rule_sets:
        rule_set.last_score = None
        rule_set.last_run_at = None
        rule_set.last_run_duration_ms = None
    catalogs = (await db.execute(select(DataCatalog).where(
        DataCatalog.data_source_id == source_id, DataCatalog.workspace_id == workspace_id,
    ))).scalars().all()
    for catalog in catalogs:
        catalog.status = "draft"
        catalog.last_computed_at = None
        catalog.last_compute_duration_ms = None
        catalog.computed_steps = None
        catalog.last_error = None
    pipelines = (await db.execute(select(EtlPipeline.id).where(
        EtlPipeline.workspace_id == workspace_id,
        or_(EtlPipeline.source_data_source_id == source_id, EtlPipeline.target_data_source_id == source_id),
    ))).scalars().all()
    stale = [("catalog", c.id) for c in catalogs] + [("etl-quality", pid) for pid in pipelines]
    for scope, key in stale:
        await db.execute(sa_delete(StatsCache).where(StatsCache.scope == scope, StatsCache.cache_key == key))
    await db.commit()


async def delete(
    db: AsyncSession, source: DataSource, delete_data: bool = False, login: Login | None = None,
) -> None:
    """Remove a database. `delete_data` also removes what Linkr created for it
    (see `created_data`) — never data a connection merely points at; dropping a
    schema is done with `login`, the deleting user's own."""
    from app.services.server_runs import runs

    # Before its rows cascade away: a run going on stops, and its files go.
    await runs.forget_database(db, source.id)
    created = created_data(source) if delete_data else None
    if created:
        connection_pool.invalidate(source.id)
        # Before the row: dropping a schema needs the connection's credentials.
        await _drop_created_data(source, created, login)
    files = (
        await db.execute(
            select(DataSourceFile).where(DataSourceFile.data_source_id == source.id)
        )
    ).scalars().all()
    shas = {f.content_hash for f in files}
    # A file created in a server folder the user chose is left there: they put it
    # outside Linkr's data folder to keep it, and may still use it outside Linkr.
    owns_default_file = is_managed(source) and not (source.connection_config or {}).get("managedPath")
    source_id, workspace_id = source.id, source.workspace_id
    if created == "schema":
        await _forget_created_schema(db, source)
    await _forget_pseudonym_keys(db, source, dropped_schema=created == "schema")
    await _forget_derivations_into(db, source_id)
    await database_credential_service.forget_all(db, source_id)
    await db.delete(source)  # cascades to data_source_files via FK
    await db.commit()
    connection_pool.invalidate(source_id)
    # Every cache keyed by the id goes with it: a database created later under
    # the same id must start empty, not read what this one computed.
    await invalidate_concept_caches(db, source_id)
    await stats_cache_service.delete_with_prefix(db, "database", source_id)
    await _forget_results(db, source_id, workspace_id, unlink_projects=True)
    await attachment_service.delete_readme_for_owner(db, "data-source", source_id)
    from app.services import git_service

    git_service.remove_repo("databases", source_id)
    # A managed file is owned by this source alone — nothing else references it.
    if owns_default_file:
        managed_db.delete(source_id)
    await blob_cleanup.deref_blobs(db, shas)


async def _forget_created_schema(db: AsyncSession, source: DataSource) -> None:
    """The dropped schema is no longer one the database it was derived into holds."""
    created = source.linkr_created or {}
    target = await db.get(DataSource, created["targetId"]) if created.get("targetId") else None
    if target is None:
        return
    held = dict(target.linkr_created or {})
    held["schemas"] = [s for s in held.get("schemas", []) if s != created.get("schema")]
    target.linkr_created = held


async def _forget_derivations_into(db: AsyncSession, source_id: str) -> None:
    """Drop the cohorts' records of derivations built into (or declared as)
    this database: once it is gone there is nothing to rebuild or open."""
    cohorts = (await db.execute(select(Cohort).where(Cohort.derivations.is_not(None)))).scalars().all()
    for cohort in cohorts:
        kept = [
            d for d in cohort.derivations or []
            if source_id not in (d.get("targetId"), d.get("registeredId"))
        ]
        if len(kept) != len(cohort.derivations or []):
            cohort.derivations = kept or None


# --- Files (blob-backed, deduplicated by sha) ------------------------------

async def list_files(db: AsyncSession, source_id: str) -> list[DataSourceFile]:
    result = await db.execute(
        select(DataSourceFile).where(DataSourceFile.data_source_id == source_id)
    )
    return list(result.scalars().all())


async def get_file(db: AsyncSession, file_id: str) -> DataSourceFile | None:
    return await db.get(DataSourceFile, file_id)


async def holds_files_or_cohorts(db: AsyncSession, source_id: str) -> bool:
    """Whether removing the database row would take uploaded files or cohorts
    with it (both cascade)."""
    has_file = select(DataSourceFile.id).where(DataSourceFile.data_source_id == source_id).limit(1)
    has_cohort = select(Cohort.id).where(Cohort.owner_data_source_id == source_id).limit(1)
    return (await db.execute(has_file)).first() is not None or (await db.execute(has_cohort)).first() is not None


async def import_file(
    db: AsyncSession, req: DataSourceFileImportRequest
) -> DataSourceFile:
    """Register an already-uploaded blob (by sha) as a file of the source. The
    blob store is content-addressed, so identical bytes are stored once."""
    row = DataSourceFile(
        data_source_id=req.data_source_id,
        file_name=req.file_name,
        file_size=req.file_size,
        content_hash=req.sha,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    # The source's file set changed — a warm connection holds views over the old
    # files, so drop it and let the next query rebuild from the new set.
    connection_pool.invalidate(req.data_source_id)
    await invalidate_concept_caches(db, req.data_source_id)
    return row


async def delete_file(db: AsyncSession, file: DataSourceFile) -> None:
    sha = file.content_hash
    source_id = file.data_source_id
    await db.delete(file)
    await db.commit()
    connection_pool.invalidate(source_id)
    await invalidate_concept_caches(db, source_id)
    await blob_cleanup.deref_blobs(db, {sha})


def is_managed(source: DataSource) -> bool:
    """A server-owned, writable DuckDB file (created from a schema's DDL)."""
    return bool((source.connection_config or {}).get("managed"))


def managed_path(source: DataSource) -> Path:
    """Where a managed source's file lives — Linkr's data folder, or the server
    folder it was created in."""
    return managed_db.path_of(source.id, source.connection_config)


def claim_managed_location(source: DataSource, requested: str | None) -> tuple[dict, str | None]:
    """The config a managed file is written under, and the location newly claimed.

    `requested` is a new `*.duckdb` in a server folder; omitted, the file stays
    where it was first created (or goes to Linkr's data folder). A location is
    claimed once here — moving it later is `move_managed_file`'s job; see
    `fs_browser.check_new_database_file` for why an existing file is refused. Raises ValueError with the reason."""
    config = dict(source.connection_config or {})
    if not requested:
        return config, None
    stored = config.get("managedPath")
    if stored:
        if Path(requested).expanduser().resolve() != Path(stored):
            raise ValueError("a database file cannot be moved once created")
        return config, None
    try:
        location = str(fs_browser.validate_new_database_file(requested))
    except fs_browser.FsBrowseError as exc:
        raise ValueError(str(exc)) from exc
    config["managedPath"] = location
    return config, location


def _move_file(src: Path, dest: Path) -> None:
    # `shutil.move` renames on one filesystem and copies then deletes across
    # two; DuckDB's write-ahead log goes with the file, or the move loses the
    # last writes that were not checkpointed yet.
    import shutil

    dest.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", ".wal"):
        part = src.with_name(src.name + suffix)
        if part.exists():
            shutil.move(str(part), str(dest.with_name(dest.name + suffix)))


async def move_managed_file(db: AsyncSession, source: DataSource, requested: str | None) -> DataSource:
    """Move a Linkr-owned database file to a new `*.duckdb` in a server folder
    (`requested`), or back to Linkr's data folder (None), and point the source at
    it. The one sanctioned way to change `managedPath` after creation: the new
    location goes through the same check as a creation (a new file, inside the
    browse roots, in a writable folder). Raises ValueError with the reason."""
    if not is_managed(source):
        raise ValueError("only a database Linkr created can be moved")
    state = compaction_state(source.id)
    if state is not None and state.status == "running":
        raise ValueError("the database is being compacted; move it once that is done")
    current = managed_path(source)
    if requested:
        try:
            dest = fs_browser.validate_new_database_file(requested)
        except fs_browser.FsBrowseError as exc:
            raise ValueError(str(exc)) from exc
    else:
        dest = managed_db.path_for(source.id)
        if dest.exists() and dest.resolve() != current.resolve():
            raise ValueError("a file already exists in Linkr's data folder for this database")
    if dest.resolve() == current.resolve():
        return source
    # A pooled connection holds the file open; DuckDB must let go before it moves.
    connection_pool.invalidate(source.id)
    await asyncio.to_thread(_move_file, current, dest)
    config = dict(source.connection_config or {})
    if requested:
        config["managedPath"] = str(dest)
    else:
        config.pop("managedPath", None)
    source.connection_config = config
    await db.commit()
    await db.refresh(source)
    return source


def _keep_managed_path(config: dict, current: dict | None) -> dict:
    """`managedPath` as the server stored it, whatever the client sent.

    Only create-from-ddl sets it, once, after validating a NEW file inside the
    browse roots. Taking it from a plain create/PATCH would let a request point a
    source at any file the server can write — which the ETL then writes into and
    a rebuild deletes."""
    out = {k: v for k, v in config.items() if k != "managedPath"}
    stored = (current or {}).get("managedPath")
    if stored:
        out["managedPath"] = stored
    return out


@dataclass
class CompactionState:
    """Live state of one compaction, polled by the client.

    In memory, for the byte count the page polls; the compaction is also a job
    of the database's workspace, for the panel, which can stop it. Losing this on
    restart only stops the progress report — the compaction itself is a temp file
    plus an atomic rename, which is safe to interrupt at any point.
    """

    status: str  # 'running' | 'done' | 'error' | 'cancelled'
    size_before: int
    #: Denominator for the bar: bytes the data occupies, free blocks excluded.
    #: None when DuckDB would not answer — the UI then shows bytes without a %.
    data_size: int | None
    bytes_written: int = 0
    size_after: int | None = None
    error: str | None = None


_compactions: dict[str, CompactionState] = {}
_compactions_lock = threading.Lock()
_compaction_tasks: set[asyncio.Task] = set()


def compaction_state(source_id: str) -> CompactionState | None:
    with _compactions_lock:
        return _compactions.get(source_id)


async def start_compaction(source: DataSource, user_id: int | None = None) -> CompactionState:
    """Begin compacting a managed database, returning once it is under way.

    Runs detached so the request returns immediately: a multi-GB rewrite outlives
    any sensible HTTP timeout, and the client polls `compaction_state` instead.
    Only for managed files — an uploaded blob is content-addressed (rewriting it
    would invalidate the sha every reference uses) and an external engine has no
    file here to compact.
    """
    if not is_managed(source):
        raise ValueError("only a server-owned database can be compacted")

    _require_no_etl_run(source)
    source_id = source.id
    path = managed_path(source)
    if not path.exists():
        raise ValueError("the database file is missing")

    size_before = path.stat().st_size
    data_size = await asyncio.to_thread(managed_db.data_size, path)

    # Checked and registered under one acquisition: two requests arriving together
    # would otherwise both see "not running" and start a second rewrite of the
    # same file, the loser's os.replace silently discarding the winner's work.
    state = CompactionState(
        status="running", size_before=size_before, data_size=data_size
    )
    with _compactions_lock:
        running = _compactions.get(source_id)
        if running is not None and running.status == "running":
            raise ValueError("a compaction is already running for this database")
        _compactions[source_id] = state

    # The compaction swaps a new file in under this path. A warm pooled handle
    # would go on serving the replaced inode — reads would silently keep working
    # against a file that is no longer on disk. `invalidate` waits for any
    # in-flight query before closing, so nothing is cut off mid-statement.
    connection_pool.invalidate(source_id)

    def _on_bytes(n: int) -> None:
        # Plain assignment of an int, and the only writer — the poll reads a
        # value that is either the old one or the new one, never a torn one.
        state.bytes_written = n

    cancel = threading.Event()

    def _run() -> None:
        try:
            before, after = managed_db.compact(path, _on_bytes, cancel)
        except Exception as e:  # noqa: BLE001 — reported through the polled state
            if cancel.is_set():
                state.status = "cancelled"
                return
            state.status = "error"
            state.error = str(e)
            raise

        state.size_before = before
        state.size_after = after
        state.bytes_written = after
        state.status = "done"

    # Held in a module-level set: asyncio keeps only a weak reference to a task,
    # so one nobody holds can be collected mid-flight and the compaction would
    # stop silently part-way through.
    async def _supervise() -> None:
        try:
            await asyncio.to_thread(_run)
        except asyncio.CancelledError:
            # Stopped from the jobs panel: the thread interrupts its copy.
            cancel.set()
            raise

    task = asyncio.create_task(_supervise())
    _compaction_tasks.add(task)
    task.add_done_callback(_compaction_tasks.discard)
    if source.workspace_id and user_id is not None:
        from app.core import deferred
        from app.services.execution import jobs

        async with deferred.session() as db:
            job = await jobs.create(db, None, user_id, "compact", f"Compact {source.name}", workspace_id=source.workspace_id)
        await jobs.adopt(job.id, task)
    else:
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
    return state


def is_external_engine(engine: str | None) -> bool:
    """A network database (Postgres/MySQL) rather than a local file."""
    return engine in _EXTERNAL_ENGINES


async def connection_info(db: AsyncSession, source: DataSource, user_id: int) -> DatabaseConnectionInfo:
    """How to reach `source` from outside Linkr — never a password. For an
    external database the username is `user_id`'s own login, if they have one.

    Shared by GET /data-sources/{id}/connection-info and the per-project database
    listing the client libraries read, so a script and the UI are told the same
    thing about the same database. Callers must have checked `databases:read`.
    """
    config = dict(source.connection_config or {})
    engine = config.get("engine")

    if is_external_engine(engine):
        return DatabaseConnectionInfo(
            engine=engine,
            kind="external",
            host=config.get("host"),
            port=db_connect.port_of(config),
            database=config.get("database"),
            schema_name=config.get("schema"),
            username=(await database_credential_service.status_for(db, source, user_id))["username"],
        )

    if is_managed(source):
        path = managed_path(source)
        return DatabaseConnectionInfo(
            engine="duckdb",
            kind="file",
            path=str(path),
            exists=path.exists(),
            size_bytes=_file_size(path),
        )

    sp = server_path(source)
    if sp:
        target = Path(sp)
        pairs = _server_path_files(sp)
        if target.is_file():
            return DatabaseConnectionInfo(
                engine=engine,
                kind="file",
                path=sp,
                exists=True,
                file_names=[target.name],
                size_bytes=_file_size(target),
            )
        # A real folder, unlike the blob store: `path` is meaningful here (the
        # files keep their names and extensions), so a client library can glob it.
        groups = parquet_table_paths(source, pairs)
        return DatabaseConnectionInfo(
            engine=engine,
            kind="parquet-folder",
            path=sp,
            exists=target.is_dir(),
            file_names=[name for name, _ in pairs],
            tables=_parquet_table_entries(groups),
        )

    files = await list_files(db, source.id)
    if not files:
        return DatabaseConnectionInfo(engine=engine)

    paths = [blob_store.path_for(f.content_hash) for f in files]
    names = [f.file_name for f in files]
    # A Parquet source is addressed table by table, NOT by the directory holding
    # the blobs: that directory is the shared content-addressed store, so it mixes
    # in every other source's files and its entries have no .parquet suffix for a
    # glob to match. `path` is deliberately left unset.
    if len(files) > 1 or names[0].lower().endswith((".parquet", ".pq")):
        pairs = [(f.file_name, str(blob_store.path_for(f.content_hash))) for f in files]
        groups = parquet_table_paths(source, pairs)
        return DatabaseConnectionInfo(
            engine=engine,
            kind="parquet-folder",
            exists=all(p.is_file() for p in paths),
            blob=True,
            file_names=names,
            tables=_parquet_table_entries(groups),
        )

    return DatabaseConnectionInfo(
        engine=engine,
        kind="file",
        path=str(paths[0]),
        exists=paths[0].is_file(),
        size_bytes=_file_size(paths[0]),
        # Content-addressed: the file is named by its sha, with no extension, so
        # a tool that keys off ".duckdb" needs telling.
        blob=True,
        file_names=names,
    )


async def role_attachments(
    db: AsyncSession, sources: dict[str, DataSource], user_id: int
) -> dict[str, dict]:
    """Describe how to ATTACH each role database for an ETL run, an external one
    with `user_id`'s own login (CredentialRequired if they have none).

    Shape mirrors `db_connect.run_etl_sql`'s `roles` argument. A role whose
    source cannot be attached (no file uploaded yet) is skipped, so the script
    fails naming that role rather than failing to open the connection at all.
    """
    out: dict[str, dict] = {}
    for role, source in sources.items():
        if source is None:
            continue
        config = dict(source.connection_config or {})
        engine = config.get("engine")
        if engine in _EXTERNAL_ENGINES:
            login = await database_credential_service.resolve_login(db, source, user_id)
            out[role] = {
                "kind": "external",
                "config": with_login(config, login),
                "password": login.password if login else None,
            }
            continue
        if is_managed(source):
            path = managed_path(source)
            if path.exists():
                out[role] = {"kind": "file", "engine": "duckdb", "path": str(path)}
            continue
        if engine in _FILE_ENGINES:
            files = await _source_files(db, source)
            if not files:
                continue
            if _is_parquet_folder(config, files):
                out[role] = {
                    "kind": "parquet",
                    "files": files,
                    "known": _known_tables(source),
                }
            else:
                out[role] = {
                    "kind": "file",
                    "engine": engine,
                    "path": files[0][1],
                }
    return out


# --- Databases held by an ETL run ---------------------------------------------

@dataclass
class EtlRunState:
    handle: db_connect.EtlRunHandle
    started_at: datetime


# In memory: a run lives in this process's worker thread, so a restart ends both.
_etl_runs: dict[str, EtlRunState] = {}
_etl_runs_lock = threading.Lock()


class DatabaseBusy(HTTPException):
    """An ETL run holds this database's file.

    DuckDB opens a file once per process and the run holds it writable with an
    exclusive lock, so nothing else can attach it — READ_ONLY included — until
    the run has closed its connection. Without this check a read failed with
    DuckDB's "Unique file handle conflict ... already attached by database
    'target'", which names neither the run nor the way out. 409 with a
    machine-readable code: the front says so and offers to stop the run."""

    def __init__(self, source_id: str, run: EtlRunState):
        stopping = run.handle.cancelled
        message = (
            "An ETL run that was stopped still holds this database while it rolls back; "
            "it can be read again once that is done."
            if stopping
            else "An ETL run is using this database; it can be opened again once the run ends or is stopped."
        )
        super().__init__(
            status.HTTP_409_CONFLICT,
            {
                "code": "database_etl_running",
                "dataSourceId": source_id,
                "stopping": stopping,
                "startedAt": run.started_at.isoformat(),
                "message": message,
            },
        )

    def __str__(self) -> str:
        # Routes that fold every error into a 422 still pass on a readable reason.
        return self.detail["message"]


def _require_no_etl_run(source: DataSource) -> None:
    if not is_managed(source):
        return
    with _etl_runs_lock:
        run = _etl_runs.get(source.id)
    if run is not None:
        raise DatabaseBusy(source.id, run)


def _claim_for_etl(source_ids: list[str], handle: db_connect.EtlRunHandle) -> None:
    """Register the run on its target and on every managed database it reads (a
    role's file is attached too); checked and set under one acquisition so two
    runs started together cannot both pass."""
    with _etl_runs_lock:
        for source_id in source_ids:
            run = _etl_runs.get(source_id)
            if run is not None:
                raise DatabaseBusy(source_id, run)
        state = EtlRunState(handle, datetime.now(timezone.utc))
        for source_id in source_ids:
            _etl_runs[source_id] = state


def _release_from_etl(source_ids: list[str], handle: db_connect.EtlRunHandle) -> None:
    with _etl_runs_lock:
        for source_id in source_ids:
            run = _etl_runs.get(source_id)
            if run is not None and run.handle is handle:
                del _etl_runs[source_id]


def _etl_held_ids(target: DataSource, roles: dict[str, DataSource]) -> list[str]:
    managed = [s for s in roles.values() if s is not None and is_managed(s)]
    return list(dict.fromkeys([target.id, *(s.id for s in managed)]))


def stop_etl_run(source_id: str) -> bool:
    """Interrupt the run holding this database, whoever started it. The run
    rolls its statement back and releases the file; False when none is running."""
    with _etl_runs_lock:
        run = _etl_runs.get(source_id)
    if run is None:
        return False
    run.handle.cancel()
    return True


async def run_etl(
    db: AsyncSession,
    target: DataSource,
    sql: str,
    roles: dict[str, DataSource],
    user_id: int,
    mapping_data: dict[str, str] | None = None,
    on_statement: Callable[[int, int, str], None] | None = None,
    handle: db_connect.EtlRunHandle | None = None,
) -> list[dict]:
    """Run ETL SQL with the target writable and the other roles attached read-only.

    `on_statement(index, total, sql)` is invoked from the worker THREAD before
    each statement, so a streaming caller must marshal it back to the loop
    (`call_soon_threadsafe`) rather than await inside it. `handle`: the run's,
    for a caller that reads its progress."""
    if not is_managed(target):
        raise ValueError(
            "the pipeline target must be a database created from a schema"
        )
    target_path = managed_path(target)
    if not target_path.exists():
        raise ValueError("the target database file is missing; recreate it")

    # DuckDB refuses to attach the same FILE twice in one process, whatever the
    # alias. Browsing a managed database leaves a warm pooled connection holding
    # it READ_ONLY as `ext` (query_file), so a later ETL run asking for it as a
    # writable `target` failed with "Unique file handle conflict" — and stayed
    # broken until the server restarted, because the pool kept the handle.
    #
    # Evicting first hands the file to the run. `invalidate` waits for any
    # in-flight query on that connection, so nothing is closed mid-statement; the
    # next browse simply re-establishes a warm connection.
    for source in (target, *roles.values()):
        if source is not None:
            _require_no_etl_run(source)
    for source in (target, *roles.values()):
        if source is not None:
            connection_pool.invalidate(source.id)
    audit_use(target, "etl_run", sql)

    attachments = await role_attachments(db, {k: v for k, v in roles.items() if k != "target"}, user_id)

    # `asyncio.to_thread` cannot be cancelled: if the client goes away mid-run (a
    # browser reload), the await returns but the worker thread keeps going, holding
    # the target ATTACHed — every retry then failed with "Unique file handle
    # conflict ... already attached by database 'target'" until it finished.
    # The handle lets us interrupt the statement so the thread unwinds and frees
    # the file. Shielded so the cancellation reaches us here rather than tearing
    # down the await while the thread is still bound to the connection.
    handle = handle or db_connect.EtlRunHandle()
    held = _etl_held_ids(target, roles)
    _claim_for_etl(held, handle)
    task = asyncio.create_task(
        asyncio.to_thread(
            db_connect.run_etl_sql,
            str(target_path),
            sql,
            attachments,
            mapping_data,
            handle,
            on_statement,
        )
    )
    # Released when the THREAD ends, not when this await does: a cancelled run
    # keeps the file until its rollback is over, and reads must wait for that.
    task.add_done_callback(lambda _: _release_from_etl(held, handle))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        handle.cancel()
        # Wait for the thread to actually release the file, so the next request
        # (the user retrying) does not race the attach it is about to drop.
        with contextlib.suppress(BaseException):
            await task
        raise
    finally:
        # Each statement commits on its own: a run that failed or was stopped
        # midway may still have written to the target.
        await invalidate_concept_caches(db, target.id)


async def client_recipe(db: AsyncSession, source: DataSource, login: Login | None) -> dict:
    """How the R/Python client libraries open this database themselves.

    Unlike `query`, which runs the SQL here and returns rows, this hands the script
    what it needs to hold its own DuckDB connection — so it gets a real DBI/DBAPI
    handle and everything built on one (dbplyr, joins against local Parquet). For an
    external engine that includes the caller's own password (`login`), since the
    ATTACH happens in the script's process; without a login the database is listed
    as not connectable. The caller MUST have checked `databases:read` first.
    """
    config = dict(source.connection_config or {})
    engine = config.get("engine")

    if engine in _EXTERNAL_ENGINES:
        if login is None:
            return {"engine": engine, "kind": "external", "connectable": False, "needs_login": True}
        try:
            recipe = db_connect.attach_recipe(with_login(config, login), login.password)
        except DbHostNotAllowed:
            return {"engine": engine, "kind": "external", "connectable": False}
        # A password handed to user code: one line per database it went out for.
        audit.write({**audit.actor(), "method": "GET", "route": "client-recipe",
                     "action": "client_recipe", "data_source_id": source.id,
                     "workspace_id": source.workspace_id, "status": 200})
        return {
            "engine": engine,
            "kind": "external",
            "connectable": True,
            "attach_type": recipe["type"],
            "attach_dsn": recipe["dsn"],
            "attach_scope": recipe["scope"],
            "attach_read_only": recipe["readOnly"],
        }

    if is_managed(source):
        path = managed_path(source)
        return {
            "engine": "duckdb",
            "kind": "managed",
            "connectable": path.exists(),
            "path": str(path),
        }

    if engine in _FILE_ENGINES:
        files = await _source_files(db, source)
        if not files:
            return {"engine": engine, "kind": "file", "connectable": False}
        if _is_parquet_folder(config, files):
            groups = parquet_table_paths(source, files)
            return {
                "engine": engine,
                "kind": "parquet-folder",
                "connectable": bool(groups),
                "tables": [
                    {
                        "table": table,
                        "paths": paths,
                        "exists": all(Path(p).is_file() for p in paths),
                    }
                    for table, paths in sorted(groups.items())
                ],
            }
        return {
            "engine": engine,
            "kind": "file",
            "connectable": Path(files[0][1]).is_file(),
            "path": files[0][1],
        }

    return {"engine": engine, "kind": None, "connectable": False}


async def flight_status(source: DataSource, login: Login | None) -> dict:
    """See schemas.FlightStatus."""
    config = dict(source.connection_config or {})
    if flight.port(config) is None:
        return {"status": "not_applicable"}
    if login is None:
        raise database_credential_service.CredentialRequired(source)
    found = await asyncio.to_thread(remote.flight_problem, with_login(config, login), login.password)
    status = {"port": flight.port(config), "tls": flight.tls(config)}
    if found is None:
        return {"status": "ok", **status}
    return {"status": found[0], "detail": found[1], **status}


# --- Live connection test (external databases) -----------------------------

def audit_use(source: DataSource, action: str, detail: str | None = None) -> None:
    audit.bind(action=action, data_source_id=source.id, workspace_id=source.workspace_id, detail=detail)


# Queries run on threads of their own: a burst of long ones then waits for each
# other, never for the threads the rest of the API runs its file and database
# work on (the loop's default executor).
_QUERY_THREADS = concurrent.futures.ThreadPoolExecutor(
    max_workers=min(32, (os.cpu_count() or 1) + 4), thread_name_prefix="linkr-query",
)


async def in_query_thread(fn: Callable, *args):
    """`asyncio.to_thread`, on the query threads."""
    return await _in_thread_of(_QUERY_THREADS, fn, *args)


async def _in_thread_of(threads: concurrent.futures.ThreadPoolExecutor, fn: Callable, *args):
    ctx = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(threads, functools.partial(ctx.run, fn, *args))


async def query(
    db: AsyncSession, source: DataSource, login: Login | None, sql: str, arrow: bool = False,
    pushdown: bool = False, native: bool = False,
):
    """Run read-only SQL server-side: ATTACH a network DB with the caller's own
    `login` (see database_credential_service.resolve_login) or a local
    DuckDB/SQLite file from the blob store. JSON-ready rows, capped; or, with
    `arrow`, the whole result as an Arrow table. Logged (core/audit).
    `pushdown`, `native`: see db_connect.query_external."""
    audit_use(source, "query", sql)
    try:
        result = await _query(db, source, login, sql, arrow, pushdown, native)
    except Exception as exc:
        audit.bind(error=str(exc))
        raise
    audit.bind(row_count=result.num_rows if arrow else len(result))
    return result


async def plan_query(source: DataSource, login: Login | None, sql: str) -> None:
    """Records who would compute `sql` (pushdown.execution) without running it:
    only an external database the pushdown serves has a say, the rest is local."""
    config = dict(source.connection_config or {})
    if config.get("engine") not in _EXTERNAL_ENGINES:
        return
    if login is None:
        raise database_credential_service.CredentialRequired(source)
    await asyncio.to_thread(db_connect.plan_external, with_login(config, login), login.password, sql)


async def _query(
    db: AsyncSession, source: DataSource, login: Login | None, sql: str, arrow: bool,
    pushdown: bool = False, native: bool = False,
):
    config = dict(source.connection_config or {})
    engine = config.get("engine")
    if native and engine not in _EXTERNAL_ENGINES:
        raise ValueError("native SQL needs an external database")
    if engine in _EXTERNAL_ENGINES:
        if login is None:
            raise database_credential_service.CredentialRequired(source)
        return await in_query_thread(
            db_connect.query_external, with_login(config, login), login.password, sql,
            pool_key(source, login), arrow, pushdown, native,
        )
    if is_managed(source):
        # Server-owned file: nothing in the blob store, read it where it lives.
        _require_no_etl_run(source)
        path = managed_path(source)
        if not path.exists():
            raise ValueError("the database file is missing; recreate it")
        return await in_query_thread(
            db_connect.query_file, "duckdb", str(path), sql, source.id, arrow
        )
    if engine in _FILE_ENGINES:
        files = await _source_files(db, source)
        if not files:
            if server_path(source):
                raise ValueError(
                    "the server path holds no readable database file; check it still exists"
                )
            raise ValueError("no database file uploaded for this source")
        if _is_parquet_folder(config, files):
            known = _known_tables(source)
            return await in_query_thread(
                db_connect.query_parquet_folder, files, known, sql, source.id, arrow
            )
        return await in_query_thread(
            db_connect.query_file, engine, files[0][1], sql, source.id, arrow
        )
    raise ValueError(f"queries not supported for engine: {engine}")


async def materialize_inputs(
    db: AsyncSession, source: DataSource, login: Login | None
) -> tuple[dict, str | None, list[tuple[str, str]] | None, list[str] | None]:
    """(config, password, files, known) to materialize a query of the source as
    `login` sees it — the same connection inputs as `query`."""
    config = dict(source.connection_config or {})
    engine = config.get("engine")
    password = None
    if engine in _EXTERNAL_ENGINES:
        if login is None:
            raise database_credential_service.CredentialRequired(source)
        config, password = with_login(config, login), login.password
    files = None
    known = None
    if is_managed(source):
        # Server-owned file: nothing in the blob store, so hand the materializer
        # the path where it lives — same single-DuckDB-file shape as an upload.
        _require_no_etl_run(source)
        path = managed_path(source)
        if not path.exists():
            raise ValueError("the database file is missing; recreate it")
        files = [(path.name, str(path))]
    elif engine in _FILE_ENGINES:
        files = await _source_files(db, source)
        if not files:
            raise ValueError("no database file uploaded for this source")
        known = _known_tables(source)
    return config, password, files, known


async def start_concept_run(source: DataSource, manifest: dict, reset: bool) -> None:
    """Store the counting run's manifest; `reset` starts it over."""
    await asyncio.to_thread(concept_cache_fs.write_manifest, source.id, manifest, reset)


async def write_concept_unit(
    db: AsyncSession, source: DataSource, login: Login | None, key: str, select_sql: str, run_id: str
) -> None:
    """Run one unit of the concept counts for run `run_id` and keep its rows."""
    audit_use(source, "concept_cache_unit", select_sql)
    config, password, files, known = await materialize_inputs(db, source, login)
    await asyncio.to_thread(
        concept_cache_fs.write_unit, config, password, files, known, select_sql, source.id, key, run_id,
    )


async def assemble_concept_cache(
    db: AsyncSession, source: DataSource, login: Login | None, select_sql: str
) -> float:
    """Write the concept list from the units done so far; returns the new mtime."""
    audit_use(source, "concept_cache_refresh", select_sql)
    config, password, files, known = await materialize_inputs(db, source, login)
    return await in_query_thread(
        concept_cache_fs.assemble, config, password, files, known, select_sql, source.id,
    )


# Each check reads the footers of every file of its table; the notice asks for a
# few (table, patient column) pairs, so anything beyond this is not worth serving.
PARQUET_LAYOUT_MAX_CHECKS = 40


async def parquet_layout(db: AsyncSession, source: DataSource, checks: list[dict]) -> list[dict]:
    """For each (schema, table, column) asked, how a lookup by that column reads
    the table's Parquet files (`parquet_layout.column_layout`). Empty for a
    source that is not a Parquet folder, or a table it does not hold."""
    files = await _source_files(db, source)
    if not _is_parquet_folder(dict(source.connection_config or {}), files):
        return []
    tables = {name.lower(): paths for name, paths in parquet_table_paths(source, files).items()}
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for check in checks:
        table = str(check.get("table") or "")
        schema = check.get("schema")
        key = f"{schema}.{table}".lower() if schema else table.lower()
        column = str(check.get("column") or "")
        if (key, column.lower()) in seen:
            continue
        seen.add((key, column.lower()))
        if len(seen) > PARQUET_LAYOUT_MAX_CHECKS:
            break
        # A schema-qualified table is looked up as such only: falling back to the
        # bare name would report another schema's table of the same name.
        paths = tables.get(key)
        if not paths:
            continue
        layout = await asyncio.to_thread(parquet_layout_fs.column_layout, paths, column)
        out.append({"schema": schema, "table": table, "column": check.get("column"), **layout})
    return out


async def query_concept_cache(source_id: str, sql: str) -> list[dict]:
    """Run a page query against the source's cached concept Parquet."""
    return await in_query_thread(concept_cache_fs.query_page, source_id, sql)


async def introspect(db: AsyncSession, source: DataSource, login: Login | None) -> list[dict]:
    """Introspect a stored source's schema (tables + columns) server-side — for
    network DBs as `login` sees them (grants hide tables), for file DBs via the
    uploaded blob."""
    audit_use(source, "introspect")
    config = dict(source.connection_config or {})
    engine = config.get("engine")
    if engine in _EXTERNAL_ENGINES:
        if login is None:
            raise database_credential_service.CredentialRequired(source)
        return await asyncio.to_thread(
            db_connect.introspect_external, with_login(config, login), login.password
        )
    if is_managed(source):
        # Server-owned file: nothing in the blob store, introspect it in place.
        _require_no_etl_run(source)
        path = managed_path(source)
        if not path.exists():
            return []
        return await asyncio.to_thread(db_connect.introspect_file, "duckdb", str(path))
    if engine in _FILE_ENGINES:
        files = await _source_files(db, source)
        if not files:
            return []
        if _is_parquet_folder(config, files):
            known = _known_tables(source)
            return await asyncio.to_thread(db_connect.introspect_parquet_folder, files, known)
        return await asyncio.to_thread(db_connect.introspect_file, engine, files[0][1])
    return []


async def test_connection_stored(
    source: DataSource, login: Login | None,
) -> tuple[bool, str | None]:
    """Re-test a stored source with the caller's own login (no client secret)."""
    # A managed file has no credentials to re-send: the test is whether the file
    # is there and can be opened. Without this it fell through to the external
    # path and answered "unsupported engine", so a managed database that failed
    # once — a held lock, a run interrupted mid-write — stayed `error` forever,
    # its only offered way out being the rebuild that empties it.
    if is_managed(source):
        _require_no_etl_run(source)
        path = managed_path(source)
        if not path.exists():
            return False, f"database file not found: {path}"
        try:
            await asyncio.to_thread(db_connect.introspect_file, "duckdb", str(path))
            return True, None
        except Exception as e:  # noqa: BLE001 — the driver's message is the diagnosis
            return False, str(e)

    if login is None:
        raise database_credential_service.CredentialRequired(source)
    config = with_login(dict(source.connection_config or {}), login)
    config["password"] = login.password
    return await test_connection(config)


# How long a connection may take to open, log in and answer a first query: past it
# the test fails, whatever the driver still waits for.
CONNECTION_TEST_S = 20.0
# How long a test past it is waited for once interrupted.
_TEST_LET_GO_S = 1.0
# Threads of their own: one whose driver never returns is let go of, and must not
# be one the rest of the API needs.
_TEST_THREADS = concurrent.futures.ThreadPoolExecutor(max_workers=16, thread_name_prefix="linkr-connect")


async def probe_connection(config: dict) -> None:
    """Open a live connection using the (unpersisted) password in `config`, within
    `CONNECTION_TEST_S`. Raises: a ValueError for Linkr's own refusals, any
    other exception for the database's."""
    engine = config.get("engine")
    if engine not in _EXTERNAL_ENGINES:
        raise ValueError(f"unsupported engine for server-side test: {engine}")

    async def check() -> None:
        await _in_thread_of(_TEST_THREADS, db_connect.check_external, config, config.get("password"))

    try:
        await asyncio.wait_for(
            query_cancel.within_limit(check, "connection-test", give_up_after=_TEST_LET_GO_S), CONNECTION_TEST_S,
        )
    except TimeoutError:
        raise db_connect.ConnectionFailed(
            f"{config.get('host')}:{db_connect.port_of(config)} did not complete the connection "
            f"within {CONNECTION_TEST_S:.0f} s"
        ) from None


async def test_connection(config: dict) -> tuple[bool, str | None]:
    """`probe_connection` as (ok, error): the error's whole text, for the routes to
    pass through `_connection_error`."""
    try:
        await probe_connection(config)
        return True, None
    except Exception as e:  # noqa: BLE001 — surface driver/connection errors to the UI
        return False, db_connect.error_text(e)
