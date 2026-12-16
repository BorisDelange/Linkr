"""Server-side connection to external SQL databases (PostgreSQL, MySQL).

Uses DuckDB's ``postgres`` / ``mysql`` extensions to ATTACH a live database
read-only, introspect its schema and run SQL — the same DuckDB SQL dialect the
whole app already speaks, so no per-engine query rewriting and no extra hard
dependency (DuckDB is already required). The password is passed in per call and
never stored: it lives only for the duration of the connection.
"""

import contextlib
import contextvars
import datetime
import logging
import os
import re
import socket
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path

import duckdb

from app.config import DUCKDB_MEMORY_LIMIT_RE, settings
from app.core.redact import redact_secrets
from app.services.data import (
    community_engines,
    connection_pool,
    file_reader,
    query_cancel,
    read_only_logins,
)
from app.services.data import pushdown as remote
from app.services.data.db_host_guard import check_db_host
from app.services.data.db_schemas import (
    _ATTACH_ALIAS,
    _MYSQL_PROTOCOL,
    _SAFE_IDENT,
    _SYSTEM_SCHEMAS_NESTED,
    _external_search_path,
    _scope,
    is_system_schema,
)

logger = logging.getLogger(__name__)

# Safety cap on rows returned to the browser. The UI paginates/displays far less;
# an uncapped SELECT * on a huge table would otherwise overwhelm the response.
MAX_QUERY_ROWS = 10_000

# Ceiling on a request that asks for more than MAX_QUERY_ROWS (a data catalog's
# crossing can hold hundreds of thousands of cells). Paging would re-run the
# whole aggregate once per page, which over a large warehouse costs far more
# than the payload.
MAX_QUERY_ROWS_ALL = 2_000_000

# The row cap of the query the current request runs; the route raises it for a
# caller that needs the whole result. Read in the worker thread, which inherits
# the request's context through `asyncio.to_thread`.
row_cap: contextvars.ContextVar[int] = contextvars.ContextVar("row_cap", default=MAX_QUERY_ROWS)

# Per-engine wiring: the DuckDB extension, the ATTACH TYPE, the passthrough
# query function used to read the source's own information_schema, the call that
# drops the scanner's cached catalog, and whether the ATTACH can be READ_ONLY.
# Doris speaks the MySQL protocol but rejects the `START TRANSACTION READ ONLY`
# a READ_ONLY attach sends, so it attaches writable and the login itself must be
# read-only (_require_read_only_doris_login).
_ENGINES = {
    "postgresql": {"extension": "postgres", "type": "postgres", "query_fn": "postgres_query", "clear_cache": "pg_clear_cache", "read_only": True},
    "mysql": {"extension": "mysql", "type": "mysql", "query_fn": "mysql_query", "clear_cache": "mysql_clear_cache", "read_only": True},
    "doris": {"extension": "mysql", "type": "mysql", "query_fn": "mysql_query", "clear_cache": "mysql_clear_cache", "read_only": False},
    # Community extensions, attached by community_engines; their passthrough
    # functions are refused to user SQL, so the app has none to call either.
    "sqlserver": {"extension": "mssql", "type": "mssql", "query_fn": None, "clear_cache": None, "read_only": True},
    "oracle": {"extension": "oracle_scanner", "type": "oracle_scanner", "query_fn": None, "clear_cache": None, "read_only": True},
}
EXTERNAL_ENGINES = tuple(_ENGINES)


def _engine_spec(config: dict) -> dict:
    engine = config.get("engine")
    spec = _ENGINES.get(engine)
    if spec is None:
        raise ValueError(f"unsupported engine for server-side connection: {engine}")
    return spec


def _ext_dir() -> str:
    d = settings.data_path / "_duckdb_ext"
    d.mkdir(parents=True, exist_ok=True)
    return d.as_posix()


# What ends a `--` comment for DuckDB. A bare \r counts: see _line_comment_end.
_LINE_END_RE = re.compile(r"\r\n|[\r\n]")

# Code points DuckDB's parser skips as blank space while its tokenizer reads them as
# part of a word (scanned on DuckDB 1.5.5; test_sql_guard_unicode.py scans again).
_PARSER_SPACE_CHARS = (
    "\u00a0\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u200b\u202f\u205f\u2060\u3000\ufeff"
)
_PARSER_SPACES = str.maketrans(dict.fromkeys(_PARSER_SPACE_CHARS, " "))


def _require_ident(value: str, what: str) -> str:
    if not isinstance(value, str) or _SAFE_IDENT.fullmatch(value) is None:
        raise ValueError(f"invalid {what}: {value!r}")
    return value


def _quote_ident(name: str) -> str:
    """A double-quoted SQL identifier, any `"` in the name doubled."""
    return '"' + str(name).replace('"', '""') + '"'


def _sql_path(path: str) -> str:
    """A filesystem path escaped for a single-quoted SQL literal."""
    return str(path).replace("'", "''")


_GLOB_CHARS = re.compile(r"[*?\[]")


def skip_glob_path(path: str) -> bool:
    """Whether `read_parquet` would expand `path` as a glob (`a?.parquet` also reads
    `ab.parquet`), logging a warning when it would. Such a file is left out rather
    than escaped: an escaped pattern (`a[?].parquet`) is no longer the path
    `allowed_paths` grants, so the locked-down connection could not read it anyway."""
    if _GLOB_CHARS.search(str(path)) is None:
        return False
    logger.warning("Left out a data file whose path holds a glob character (*, ? or [): %s", path)
    return True


def _lock_down_user_sql(con: duckdb.DuckDBPyConnection) -> None:
    """Harden a DuckDB connection that is about to run arbitrary client SQL:
    forbid auto-installing/loading unknown or community extensions, then lock the
    configuration so the query can't turn any of it back on. Call this AFTER any
    legitimately-needed extension (e.g. excel) has already been loaded and the
    source view created."""
    con.execute("SET autoinstall_known_extensions=false")
    con.execute("SET autoload_known_extensions=false")
    con.execute("SET allow_community_extensions=false")
    con.execute("SET lock_configuration=true")


def _forbid_file_access(con: duckdb.DuckDBPyConnection, readable: list[str] | None = None) -> None:
    """Cut a read-query connection off the server's filesystem, once its source is
    attached or its views created.

    Without this, the "read-only" query route ran `COPY (…) TO '/any/path'` and
    `read_csv('/etc/passwd')` as the server's user — and an agent driving the MCP
    can be talked into sending exactly that. `readable` lists the files the source's
    own views read (a Parquet folder); an already-attached database stays readable.
    Irreversible for the connection: DuckDB refuses to turn external access back on,
    and allowed_paths is frozen with it."""
    if readable:
        paths = ", ".join("'" + p.replace("'", "''") + "'" for p in readable)
        con.execute(f"SET allowed_paths=[{paths}]")
    con.execute("SET enable_external_access=false")


_MEMORY_SHARE = 0.6
_CGROUP_MEMORY_FILES = ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes")


def _physical_memory() -> int | None:
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        return None


def _container_memory(cgroup_files: tuple[str, ...] = _CGROUP_MEMORY_FILES) -> int | None:
    """Bytes the process may use: the cgroup's cap when there is one, else RAM.
    cgroup v2 writes "max" for no cap, v1 a page-rounded 2^63 (9223372036854771712):
    a cap at or above the RAM caps nothing."""
    ram = _physical_memory()
    for path in cgroup_files:
        try:
            raw = Path(path).read_text().strip()
        except OSError:
            continue
        if raw.isdigit() and int(raw) > 0 and int(raw) < (ram or 1 << 60):
            return int(raw)
    return ram


def memory_limit() -> str | None:
    """The `memory_limit` of each DuckDB `_open()` creates — per instance, not a
    total across them (settings.duckdb_memory_limit, else a share of the container)."""
    if settings.duckdb_memory_limit:
        return settings.duckdb_memory_limit
    total = _container_memory()
    return f"{int(total * _MEMORY_SHARE) // (1024 * 1024)}MB" if total else None


def _open() -> duckdb.DuckDBPyConnection:
    """A new in-memory DuckDB, held under `memory_limit()` so it spills to disk
    rather than get the container killed, its query progress readable. Only the
    instances opened here get the limit."""
    con = duckdb.connect()
    limit = memory_limit()
    if limit:
        con.execute(f"SET memory_limit = '{_require_memory(limit)}'")
    # Without it `query_progress()` answers -1: a query job reads it to show how
    # much of the data a long query has read (query_cancel.progress).
    con.execute("SET enable_progress_bar = true")
    con.execute("SET enable_progress_bar_print = false")
    return con


def _require_memory(value: str) -> str:
    """Checked again where it is spliced into SQL: settings validates it at
    startup, but a test or a caller may set it afterwards."""
    if not DUCKDB_MEMORY_LIMIT_RE.fullmatch(value.strip()):
        raise ValueError(f"invalid DuckDB memory limit: {value!r}")
    return value.strip()


_COMMUNITY_ENGINE_OF = {ext: engine for engine, ext in community_engines.COMMUNITY_EXTENSIONS.items()}


def _install(con: duckdb.DuckDBPyConnection, extension: str) -> None:
    """INSTALL (a no-op once in the extension directory) and LOAD `extension`. A
    community extension is only loaded: an administrator installs it on purpose."""
    if engine := _COMMUNITY_ENGINE_OF.get(extension):
        community_engines.load(con, engine)
        return
    _load_or_install(con, extension)


def _load_or_install(con: duckdb.DuckDBPyConnection, extension: str) -> None:
    """LOAD `extension`, INSTALLed first only when the extension directory lacks it:
    INSTALL asks the repository, which an offline server cannot reach."""
    try:
        con.execute(f"LOAD {extension}")
    except duckdb.IOException:
        con.execute(f"INSTALL {extension}")
        con.execute(f"LOAD {extension}")


def _connect(extension: str) -> duckdb.DuckDBPyConnection:
    con = _open()
    # Persist installed extensions under data_dir so INSTALL only hits the
    # network once (and can be pre-warmed at build time in an offline image).
    con.execute(f"SET extension_directory = '{_sql_path(_ext_dir())}'")
    _install(con, extension)
    return con


def _mysql_dsn_value(value: str) -> str:
    """A MySQL-protocol DSN value as one token of the mysql extension's grammar:
    double-quoted, a backslash escaping only a backslash or a double quote. Bare,
    it would end at any blank space, and a leading double-quoted part would end
    the value with the rest read as the next `key=value` (`"d"host=x`)."""
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _dsn_value(value: str) -> str:
    """Escape a libpq (Postgres) DSN value so it stays a single opaque token.

    libpq quotes a value with single quotes, not double ones: a double quote is
    an ordinary character of the value (``host="localhost"`` resolves the name
    ``"localhost"``, quotes included). It also honours backslash escaping: any
    character can be escaped with ``\\``, so we backslash-escape the delimiters
    (blank space, backslash) and the single quote. The MySQL protocol reads
    another grammar: `_mysql_dsn_value`.

    Single quotes matter because the whole DSN is later wrapped in a
    single-quoted SQL literal (``ATTACH '<dsn>' ...``); a raw single quote in a
    value would otherwise interact with that literal.

    Without this, an attacker-controlled field (e.g. a `username` of
    ``x password=secret host=evil``) would inject extra DSN keywords and could
    redirect the connection or smuggle parameters. libpq treats ANY whitespace
    (space, tab, newline, carriage return, form-feed, vertical tab) as a token
    separator, so every whitespace char must be backslash-escaped — not just the
    space — to keep each value one token and prevent an injected ``key=value``
    pair from breaking out.
    """
    escaped = (
        str(value)
        .replace("\\", "\\\\")
        .replace("'", "\\'")
    )
    return re.sub(r"\s", lambda m: "\\" + m.group(0), escaped)


# What the form shows as a blank port's placeholder (DEFAULT_PORTS in the web
# app's lib/database-engines.ts). Left to the driver, a blank Doris port went to
# MySQL's 3306, where Doris does not listen: its FE answers on 9030.
DEFAULT_PORTS = {"postgresql": 5432, "mysql": 3306, "doris": 9030, **community_engines.DEFAULT_PORTS}


def port_of(config: dict) -> int | None:
    """The port a connection goes to: the one set, else the engine's default."""
    port = config.get("port")
    return int(port) if port else DEFAULT_PORTS.get(config.get("engine"))


def _dsn(config: dict, password: str | None) -> str:
    """Build a key=value DSN, for a client that opens the connection itself. Both
    the libpq (Postgres) and MySQL ATTACH strings accept host/port/user/password;
    the database key differs (dbname vs database). Every client-controlled value is
    quoted in its engine's grammar. The host allowlist applies here too."""
    check_db_host(config.get("host"))
    is_mysql = config.get("engine") in _MYSQL_PROTOCOL
    value = _mysql_dsn_value if is_mysql else _dsn_value
    parts: list[str] = []
    if host := config.get("host"):
        parts.append(f"host={value(host)}")
    if port := port_of(config):
        parts.append(f"port={port}")
    if database := config.get("database"):
        key = "database" if is_mysql else "dbname"
        parts.append(f"{key}={value(database)}")
    if username := config.get("username"):
        parts.append(f"user={value(username)}")
    if password:
        parts.append(f"password={value(password)}")
    if not is_mysql and (options := _dsn_options(config)):
        parts.append(options)
    return " ".join(parts)


def _dsn_options(config: dict) -> str:
    """The Postgres connection options that are no part of the login."""
    parts = []
    if sslmode := config.get("sslmode"):
        parts.append(f"sslmode={_dsn_value(sslmode)}")
    if app_name := config.get("application_name"):
        parts.append(f"application_name={_dsn_value(app_name)}")
    return " ".join(parts)


def _secret_literal(value) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def attach_login(
    con: duckdb.DuckDBPyConnection, config: dict, password: str | None, alias: str, options: str,
) -> None:
    """ATTACH a PostgreSQL or MySQL-protocol database under `alias` (already a safe
    identifier), its login in a temporary secret. DuckDB shows an attached
    database's path to any query (`duckdb_databases()`, `PRAGMA database_list`),
    so the path holds no part of the login. The host allowlist applies here."""
    check_db_host(config.get("host"))
    fields = []
    if host := config.get("host"):
        fields.append(f"HOST {_secret_literal(host)}")
    if port := port_of(config):
        fields.append(f"PORT {int(port)}")
    if database := config.get("database"):
        fields.append(f"DATABASE {_secret_literal(database)}")
    if username := config.get("username"):
        fields.append(f"USER {_secret_literal(username)}")
    if password:
        fields.append(f"PASSWORD {_secret_literal(password)}")
    spec = _engine_spec(config)
    secret = community_engines.secret_name(alias)
    con.execute(f'CREATE OR REPLACE TEMPORARY SECRET "{secret}" (TYPE {spec["type"]}, {", ".join(fields)})')
    path = "" if config.get("engine") in _MYSQL_PROTOCOL else _dsn_options(config)
    attach_dsn(con, path, alias, f'{options}, SECRET "{secret}"')


def attach_recipe(config: dict, password: str | None) -> dict:
    """The ATTACH ingredients for an external database, for a client that opens the
    connection itself (the R/Python libraries) rather than asking the server to run
    the query. Same DSN and scope `_attach` uses here, so a client-side connection
    behaves exactly like the app's own."""
    spec = _engine_spec(config)
    if config.get("engine") in community_engines.COMMUNITY_EXTENSIONS:
        raise ValueError(f"{community_engines.ENGINE_LABELS[config['engine']]} is not available from project code yet")
    return {
        "type": spec["type"],
        "dsn": _dsn(config, password),
        "scope": _scope(config),
        "readOnly": spec["read_only"],
    }


# Doris privileges that only read. Anything else on a data object (Load, Alter,
# Create, Drop) or globally (Admin, Node, Grant) lets the login write.
_DORIS_READ_PRIVS = {"select_priv", "show_view_priv"}
# SHOW GRANTS columns that grant rights on data. The others (workload groups,
# compute groups, resources, storage vaults) only grant usage of capacity.
_DORIS_DATA_PRIV_COLUMNS = ("GlobalPrivs", "CatalogPrivs", "DatabasePrivs", "TablePrivs", "ColPrivs")
# Without these two the result is not the SHOW GRANTS the check reads.
_DORIS_REQUIRED_PRIV_COLUMNS = ("GlobalPrivs", "DatabasePrivs")
_DORIS_PRIV_NAME = re.compile(r"[A-Za-z_]+_priv", re.IGNORECASE)


def _doris_write_privileges(grants: list[dict]) -> list[str]:
    """The write-capable privileges in a Doris `SHOW GRANTS` result. Role grants
    are already merged into these columns by Doris.

    Fails closed: a result with no row, or without the global and database
    privilege columns, cannot prove the login read-only — Doris may have renamed
    them, or the attach may not be talking to a Doris at all."""
    if not grants:
        raise ValueError(
            "cannot verify that this Doris login is read-only: "
            "unexpected SHOW GRANTS shape (no row)"
        )
    missing = [c for c in _DORIS_REQUIRED_PRIV_COLUMNS if not all(c in row for row in grants)]
    if missing:
        raise ValueError(
            "cannot verify that this Doris login is read-only: "
            f"unexpected SHOW GRANTS shape (no {', '.join(missing)} column)"
        )
    found: set[str] = set()
    for row in grants:
        for column in _DORIS_DATA_PRIV_COLUMNS:
            for name in _DORIS_PRIV_NAME.findall(str(row.get(column) or "")):
                if name.lower() not in _DORIS_READ_PRIVS:
                    found.add(name)
    return sorted(found)


def _require_read_only_doris_login(con: duckdb.DuckDBPyConnection, alias: str) -> None:
    """Refuse a Doris login that can write. Doris cannot be attached READ_ONLY, so
    this is what keeps a query from writing to the warehouse."""
    cur = con.execute(f"SELECT * FROM mysql_query('{alias}', 'SHOW GRANTS')")
    names = [d[0] for d in cur.description]
    grants = [dict(zip(names, row)) for row in cur.fetchall()]
    writes = _doris_write_privileges(grants)
    if writes:
        raise ValueError(
            "Linkr only connects to Doris with a read-only login (SELECT only); "
            f"this one also holds {', '.join(writes)}"
        )


class ConnectionFailed(Exception):
    """An external database did not open. The driver's text names the hosts and
    ports that answer, so the exception reads as a reference to the logs, where
    the text goes; `driver_text` keeps it for an instance admin
    (routes/data_sources._connection_error). Linkr's own refusals (a host not
    allowed, a login that is not read-only) are ValueErrors and stay readable."""

    def __init__(self, driver_text: str):
        from app.core import audit

        self.driver_text = driver_text
        logger.info("connection to an external database failed: %s", driver_text)
        audit.bind(connection_error=driver_text)
        super().__init__(audit.with_reference("Connection failed"))


def error_text(exc: BaseException) -> str:
    """The whole text of `exc`, a connection failure's driver text included."""
    return exc.driver_text if isinstance(exc, ConnectionFailed) else str(exc)


def _attach_external(
    con: duckdb.DuckDBPyConnection, alias: str, config: dict, password: str | None,
) -> None:
    """ATTACH an external database under `alias` (already a safe identifier),
    read-only — by the ATTACH where the engine allows it, else by its login."""
    if config.get("engine") in community_engines.COMMUNITY_EXTENSIONS:
        check_db_host(config.get("host"))
        try:
            community_engines.attach(con, alias, config, password)
        except duckdb.Error as exc:
            raise ConnectionFailed(redact_secrets(str(exc))) from None
        return
    spec = _engine_spec(config)
    options = f"TYPE {spec['type']}" + (", READ_ONLY" if spec["read_only"] else "")
    attach_login(con, config, password, alias, options)
    if config.get("engine") == "doris":
        _require_read_only_doris_login(con, alias)
        read_only_logins.remember(con, alias, None, read_only_logins.READ_ONLY)
    else:
        read_only_logins.check(con, alias, config)


def attach_dsn(con: duckdb.DuckDBPyConnection, dsn: str, alias: str, options: str) -> None:
    """ATTACH a DSN under `alias` (already a safe identifier).

    The postgres and mysql extensions quote the whole DSN in their connection
    error, password included: it is redacted here, where it is raised, and kept
    out of replies (ConnectionFailed). `from None`: the original would otherwise
    travel on as the cause, in every traceback."""
    # The DSN goes into a single-quoted SQL literal; double any single quote a
    # value may still legitimately contain (e.g. a password) so it can't close it.
    literal = dsn.replace("'", "''")
    try:
        con.execute(f"ATTACH '{literal}' AS \"{alias}\" ({options})")
    except duckdb.Error as exc:
        raise ConnectionFailed(redact_secrets(str(exc))) from None


def _attach(con: duckdb.DuckDBPyConnection, config: dict, password: str | None) -> None:
    _attach_external(con, _ATTACH_ALIAS, config, password)


def _row_to_json(row: dict) -> dict:
    out: dict = {}
    for k, v in row.items():
        if isinstance(v, (datetime.date, datetime.datetime)):
            out[k] = v.isoformat()
        elif isinstance(v, Decimal):
            out[k] = float(v)
        else:
            out[k] = v
    return out


def _dollar_tag(sql: str, at: int) -> str | None:
    """The dollar-quote tag opening at `at` (`$$` or `$name$`), or None.

    A tag is `$` + optional identifier + `$`, and the identifier may not start
    with a digit (`$1` is a parameter, not a tag). Right after an identifier
    character the `$` belongs to that identifier, as it does for DuckDB's parser."""
    if sql[at] != "$":
        return None
    before = sql[at - 1] if at > 0 else " "
    if before.isalnum() or before in "_$" or (ord(before) >= 0x80 and before not in _PARSER_SPACE_CHARS):
        return None
    j = at + 1
    while j < len(sql) and (sql[j].isalnum() or sql[j] == "_"):
        if j == at + 1 and sql[j].isdigit():
            return None
        j += 1
    return sql[at:j + 1] if j < len(sql) and sql[j] == "$" else None


def _line_comment_end(sql: str, i: int) -> int:
    """Index just past the `--` comment starting at `i`.

    DuckDB ends a line comment at a bare carriage return, not only at `\\n`, so
    scanning for `\\n` alone let `--\\rINSTALL httpfs;` be swallowed whole as a
    "comment" — hiding the keyword from `_reject_forbidden_statements` while
    DuckDB happily executed it. Same bypass class as the leading `/* */` one,
    a different terminator.
    """
    m = _LINE_END_RE.search(sql, i)
    return len(sql) if m is None else m.end()


def _strip_leading_noise(stmt: str) -> str:
    """A statement without the comments and blank space in front of its first
    keyword, so a check anchored on that keyword cannot be dodged by prefixing
    one. `/* x */ INSTALL httpfs` reads as `INSTALL httpfs`."""
    i = 0
    n = len(stmt)
    while i < n:
        if stmt[i].isspace() or stmt[i] in _PARSER_SPACE_CHARS:
            i += 1
        elif stmt.startswith("--", i):
            i = _line_comment_end(stmt, i)
        elif stmt.startswith("/*", i):
            end = stmt.find("*/", i + 2)
            i = n if end == -1 else end + 2
        else:
            break
    return stmt[i:]


def _is_escape_string_prefix(sql: str, quote: int) -> bool:
    """Whether the quote at `quote` opens an E'...' literal — an E right before
    it that does not end a longer word. Mirrors sql-tokenizer.ts."""
    before = sql[quote - 1] if quote >= 1 else ""
    earlier = sql[quote - 2] if quote >= 2 else ""
    return before in ("e", "E") and not (earlier.isalnum() or earlier in "_$")


def _split_statements(sql: str) -> list[str]:
    """Split SQL on top-level semicolons — those not inside a string, a quoted
    identifier, a comment or a dollar-quoted block.

    Mirrors the frontend's splitSqlStatements (lib/duckdb/sql-tokenizer.ts) so
    multi-statement scripts behave the same in both engines. Block comments and
    dollar quotes are part of that contract, not a detail: without them a `;`
    inside `/* ... */` or `$$ ... $$` cuts a statement in half, and a leading
    block comment hides the statement's first keyword from
    `_reject_forbidden_statements` — which is how `/* x */ INSTALL httpfs`
    slipped past the extension guard.

    An unterminated region runs to end-of-input rather than being dropped, so the
    rest of the script is never silently treated as executable structure."""
    stmts: list[str] = []
    current = ""
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            stop = _line_comment_end(sql, i)
            current += sql[i:stop]
            i = stop
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            stop = n if end == -1 else end + 2
            current += sql[i:stop]
            i = stop
        elif ch == "$" and (tag := _dollar_tag(sql, i)) is not None:
            close = sql.find(tag, i + len(tag))
            stop = n if close == -1 else close + len(tag)
            current += sql[i:stop]
            i = stop
        elif ch in ("'", '"', "`"):
            # A backslash escapes the next char inside an E'...\'...' literal
            # only: in a plain one DuckDB reads '\' as a whole string, and taking
            # its quote as escaped hid the statements after it from the guards.
            backslash_escapes = ch == "'" and _is_escape_string_prefix(sql, i)
            j = i + 1
            while j < n:
                if backslash_escapes and sql[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            stop = n if j >= n else j + 1
            current += sql[i:stop]
            i = stop
        elif ch == ";":
            if current.strip():
                stmts.append(current.strip())
            current = ""
            i += 1
        else:
            current += ch
            i += 1
    if current.strip():
        stmts.append(current.strip())
    return stmts


# Statements a user script may never run. `enable_external_access` is the real
# filesystem/network gate: it can be switched off on a running connection, with
# `allowed_paths` naming the files that stay reachable (`_forbid_file_access`, which
# every read route and the ETL runner apply). The extension surface is closed here
# as well, so an explicit `INSTALL httpfs; LOAD httpfs` is refused before it reaches
# DuckDB rather than relying on that one setting alone.
#
# ATTACH is included because it opens arbitrary database files (and would also
# collide with the role attaches the runner owns); the roles it legitimately needs
# are attached by the server before the script runs.
_FORBIDDEN_IN_USER_SQL = re.compile(
    r"^\s*(?:FORCE\s+)?(INSTALL|LOAD|ATTACH)\b", re.IGNORECASE
)


class StatementRefused(ValueError):
    """A refusal stated by code (`api_errors.<code>`), so the client words it in its
    language; `str()` is the English text a log, a job or the MCP shows."""

    def __init__(self, code: str, message: str, **values: str) -> None:
        super().__init__(message)
        self.code = code
        self.detail = {"code": code, "message": message, **values}


# Functions that send SQL to an attached database past its READ_ONLY flag
# (community_engines, and the postgres/mysql extensions' `*_execute`), or that run
# a statement held in a string, which hides any of those from this token check
# (`json_execute_serialized_sql(json_serialize_sql('…'))`). `query()` and
# `query_table()` too, in a pipeline script or a cohort query always, elsewhere
# where a database with such a function is attached: they would build the call
# from a string.
_PASSTHROUGH_CALL = re.compile(r"(MSSQL_|ORACLE_)\w+|POSTGRES_EXECUTE|MYSQL_EXECUTE|JSON_EXECUTE_SERIALIZED_SQL")
_DYNAMIC_SQL_CALL = re.compile(r"QUERY|QUERY_TABLE")
# Extension functions that open the file or the connection named in their arguments
# themselves, so neither allowed_paths nor the host check applies. A query reads the
# databases Linkr attached for it, nothing else. SQLite's own functions that only
# describe the library may stay in a view stored in a SQLite file.
_OWN_ACCESS_CALL = re.compile(
    r"SQLITE_(?!(?:VERSION|SOURCE_ID|COMPILEOPTION_USED|COMPILEOPTION_GET|OFFSET)$)\w+"
    r"|POSTGRES_SCAN|POSTGRES_SCAN_PUSHDOWN|POSTGRES_ATTACH|READ_POSTGRES_BINARY")
# Every other function of the postgres and mysql extensions: some send text of their
# own past the READ_ONLY flag (`postgres_configure_pool(health_check_query := …)` runs
# it in autocommit), and a new release may add more. Allowed: the text functions,
# checked apart, and those that only read a value or drop a cache.
_EXTENSION_CALL = re.compile(r"(?:READ_)?(?:POSTGRES|MYSQL)_\w+")
_EXTENSION_CALL_ALLOWED = frozenset({
    "POSTGRES_HSTORE_GET", "POSTGRES_HSTORE_TO_JSON", "POSTGRES_CLEAR_CACHE", "MYSQL_CLEAR_CACHE",
})
# The stream of the institution's collector holds only what Linkr writes to it.
_SERVER_LOG_CALL = re.compile(r"ENABLE_LOGGING|DISABLE_LOGGING|TRUNCATE_DUCKDB_LOGS|WRITE_LOG")
_PLAIN_STRING = re.compile(r"'((?:[^']|'')*)'")
# The extensions' functions that send their text to the database as is: past the
# READ_ONLY flag too, so their text must be one read.
_TEXT_TO_DATABASE_CALL = frozenset({"POSTGRES_QUERY", "MYSQL_QUERY"})
_READ_HEAD = re.compile(r"\s*(?:\(\s*)*(?:SELECT|WITH|SHOW|EXPLAIN|VALUES|TABLE|DESCRIBE|DESC)\b", re.IGNORECASE)
# What turns a read into a write after its first keyword: a data-modifying CTE
# (PostgreSQL), `SELECT … INTO`, `EXPLAIN ANALYZE` of a write.
_WRITE_WORD = re.compile(
    r"(?<![\w`$])(INSERT|UPDATE|DELETE|MERGE|INTO|CREATE|EXECUTE|CALL|COPY)(?![\w`$])", re.IGNORECASE,
)
_SHOW_CREATE = re.compile(r"\bSHOW\s+CREATE\b", re.IGNORECASE)
_PASSTHROUGH_ENGINES = frozenset({"postgres", "mysql", "mssql"})


def _has_passthrough_attach(con: duckdb.DuckDBPyConnection) -> bool:
    """Whether a database that runs SQL handed to it as text is reachable from
    `con`: PostgreSQL, MySQL or SQL Server attached, or Oracle's views over
    oracle_query (community_engines). Read before a script runs, so a statement
    dropping them cannot lift the guard."""
    types = {str(t).lower() for (t,) in con.execute("SELECT DISTINCT type FROM duckdb_databases()").fetchall()}
    if types & _PASSTHROUGH_ENGINES:
        return True
    return bool(con.execute(
        "SELECT COUNT(*) FROM duckdb_views() WHERE sql ILIKE '%oracle_query(%'"
    ).fetchall()[0][0])


def _has_sqlserver_attach(con: duckdb.DuckDBPyConnection) -> bool:
    return bool(con.execute("SELECT COUNT(*) FROM duckdb_databases() WHERE type = 'mssql'").fetchall()[0][0])


def _materialization_left_to_duckdb(stmt: str) -> str:
    """`stmt` without the `NOT MATERIALIZED` hints of its CTEs. The mssql extension's
    build for DuckDB 1.5 fails a NOT MATERIALIZED CTE read twice ("mssql_catalog_scan
    does not exist"); without the hint DuckDB chooses, and the answer is the same.
    Only `AS NOT MATERIALIZED (` is a hint: the same words anywhere else are left
    for the parser to refuse."""
    tokens = _tokens(stmt)
    texts = [t for t, _ in _token_texts(stmt)]
    cuts = [(tokens[i][0], tokens[i + 2][0]) for i in range(1, len(tokens) - 2)
            if texts[i - 1] == "AS" and texts[i] == "NOT" and texts[i + 1] == "MATERIALIZED"
            and texts[i + 2].startswith("(")]
    for start, end in reversed(cuts):
        stmt = stmt[:start] + stmt[end:]
    return stmt


def _reject_query_text_unread(stmt: str, call: int, con: duckdb.DuckDBPyConnection | None = None) -> None:
    """`query(...)` beside local databases: its text is checked like the statement's,
    which takes a plain string literal as its only argument."""
    tokens = _tokens(stmt)
    ends = [pos for pos, _ in tokens[1:]] + [len(stmt)]
    literal = _PLAIN_STRING.match(stmt[tokens[call + 2][0]:ends[call + 2]]) if call + 3 < len(tokens) else None
    if literal is None or not stmt[tokens[call + 3][0]:].startswith(")"):
        raise ValueError("query() is not allowed here unless its text is one plain string")
    _reject_passthrough_calls(literal.group(1).replace("''", "'"), con=con)


def _names_a_relation(texts: list[tuple[str, "duckdb.token_type"]], i: int) -> bool:
    """Whether `name(` at token `i` names a table or a CTE with its columns
    (`INSERT INTO query (a)`, `WITH query(a) AS (…)`) rather than calling a function:
    DuckDB's grammar takes no call in these places."""
    if i > 0 and texts[i - 1][0] in ("INTO", "TABLE", "EXISTS", "COPY"):
        return True
    if not _heads_a_cte(texts, i):
        return False
    # A CTE's parentheses hold column names only, then `AS [[NOT] MATERIALIZED] (`:
    # a call — `FROM t, query('…') AS materialized (x)` — holds anything else.
    j = i + 2
    while j < len(texts) and (texts[j][1] == duckdb.token_type.identifier or texts[j][0] == ","):
        j += 1
    after = [t for t, _ in texts[j:j + 5]]
    if after[:2] != [")", "AS"]:
        return False
    rest = after[2:]
    if rest[:1] == ["NOT"]:
        rest = rest[1:]
        if rest[:1] != ["MATERIALIZED"]:
            return False
    if rest[:1] == ["MATERIALIZED"]:
        rest = rest[1:]
    return rest[:1] == ["("]


_CTE_LIST_WORDS = frozenset({"AS", "MATERIALIZED", "NOT", "USING", "KEY"})


def _heads_a_cte(texts: list[tuple[str, "duckdb.token_type"]], i: int) -> bool:
    """Whether token `i` starts an item of a WITH list: right after WITH, RECURSIVE
    or a comma that, read back at its own depth, reaches WITH through CTE items only."""
    if i == 0 or texts[i - 1][0] not in ("WITH", "RECURSIVE", ","):
        return False
    depth = 0
    for j in range(i - 1, -1, -1):
        text, kind = texts[j]
        if kind == duckdb.token_type.operator and ("(" in text or ")" in text):
            depth += text.count(")") - text.count("(")
            if depth < 0:
                return False
            continue
        if depth:
            continue
        if text in ("WITH", "RECURSIVE"):
            return True
        if text == "," or kind == duckdb.token_type.identifier or text in _CTE_LIST_WORDS:
            continue
        return False
    return False


def _remote_code(function: str, text: str) -> str:
    """`text` as the database's lexer reads it, its strings and comments blanked:
    MySQL's (Doris too) through pushdown's, PostgreSQL's through DuckDB's, whose
    grammar it shares. Where the two could disagree on a string's end (`\\'`
    with `standard_conforming_strings` off), the text is refused."""
    if function == "MYSQL_QUERY":
        return remote._native_code(text)
    if "\\'" in text:
        raise StatementRefused(
            "passthrough_text_backslash_quote", f"{function.lower()}() text must not hold \\'", function=function.lower(),
        )
    tokens = duckdb.tokenize(text)
    raw = text.encode("utf-8")
    ends = [pos for pos, _ in tokens[1:]] + [len(raw)]
    out = []
    for (pos, kind), end in zip(tokens, ends):
        piece = raw[pos:end].decode("utf-8", "replace")
        if kind == duckdb.token_type.string_const or (kind == duckdb.token_type.identifier and piece.startswith('"')):
            out.append(" x ")
        elif kind != duckdb.token_type.comment:
            out.append(_TOKEN_END.split(piece, 1)[0] + " ")
    return "".join(out)


def _reject_text_to_database(
    stmt: str, call: int, function: str, con: duckdb.DuckDBPyConnection | None = None,
) -> None:
    """`postgres_query(db, text)` / `mysql_query(db, text)`: `text`, a plain string,
    is one read — and, given `con`, `db` has a login proven read-only, since a read
    may still call a function that writes (read_only_logins)."""
    tokens = _tokens(stmt)
    texts = [t for t, _ in _token_texts(stmt)]
    ends = [pos for pos, _ in tokens[1:]] + [len(stmt)]
    if con is not None:
        named = _PLAIN_STRING.fullmatch(stmt[tokens[call + 2][0]:ends[call + 2]].rstrip()) if call + 2 < len(tokens) else None
        read_only_logins.require_read_only(con, named.group(1).replace("''", "'") if named else None, function)
    literal = (
        _PLAIN_STRING.fullmatch(stmt[tokens[call + 4][0]:ends[call + 4]].rstrip())
        if call + 5 < len(tokens) and texts[call + 3] == "," and texts[call + 5] == ")" else None
    )
    if literal is None:
        raise StatementRefused(
            "passthrough_text_not_literal", f"{function.lower()}() is not allowed unless its text is one plain string",
            function=function.lower(),
        )
    code = _remote_code(function, literal.group(1).replace("''", "'")).rstrip()
    while code.endswith(";"):
        code = code[:-1].rstrip()
    if ";" in code or not _READ_HEAD.match(code) or _WRITE_WORD.search(_SHOW_CREATE.sub("SHOW", code)):
        raise StatementRefused(
            "passthrough_text_not_read", f"{function.lower()}() is only allowed with one statement that reads",
            function=function.lower(),
        )


def _reject_passthrough_calls(
    stmt: str, dynamic_sql: bool = False, dynamic_hint: str = "", con: duckdb.DuckDBPyConnection | None = None,
) -> None:
    """Raise on a call user SQL may not make. `con`: the connection it runs on,
    whose databases' logins decide whether the text functions may reach them."""
    texts = [(t.strip('"'), kind) for t, kind in _token_texts(stmt)]
    for i, (text, kind) in enumerate(texts[:-1]):
        if kind not in (duckdb.token_type.identifier, duckdb.token_type.keyword) or not texts[i + 1][0].startswith("("):
            continue
        if text in _TEXT_TO_DATABASE_CALL:
            _reject_text_to_database(stmt, i, text, con)
            continue
        if _DYNAMIC_SQL_CALL.fullmatch(text) and _names_a_relation(texts, i):
            continue
        if _SERVER_LOG_CALL.fullmatch(text):
            raise ValueError(f"{text.lower()}() is not allowed: only Linkr writes to the server's log")
        if _PASSTHROUGH_CALL.fullmatch(text):
            raise ValueError(f"{text.lower()}() is not allowed: it would run SQL on the database past Linkr's read-only guard")
        if _OWN_ACCESS_CALL.fullmatch(text):
            raise ValueError(f"{text.lower()}() is not allowed: a query reads only the databases Linkr attached for it")
        if _EXTENSION_CALL.fullmatch(text) and text not in _EXTENSION_CALL_ALLOWED:
            raise ValueError(
                f"{text.lower()}() is not allowed: a PostgreSQL or MySQL database is read through its tables, "
                "postgres_query() or mysql_query()"
            )
        if dynamic_sql and _DYNAMIC_SQL_CALL.fullmatch(text):
            raise ValueError(
                f"{text.lower()}() is not allowed: it runs SQL built from text, "
                f"which Linkr's read-only guard cannot check{dynamic_hint}"
            )
        if text == "QUERY":
            _reject_query_text_unread(stmt, i, con)


def _pivot_expansion(stmt: str, parsed: list) -> list | None:
    """What DuckDB makes of one PIVOT whose columns come from the data (no `IN`
    list): a `CREATE TYPE … AS ENUM` per ON column, then the statement itself,
    wrapped in its own BEGIN … COMMIT when it writes a table (`CREATE TABLE … AS`,
    `INSERT … PIVOT`) — which leaves a caller's open transaction as it was. None
    when `parsed` is anything else; text after the PIVOT gives its statements text."""
    if len(parsed) < 2 or any(s.query for s in parsed):
        return None
    if not any(text in ("PIVOT", "PIVOT_WIDER") for text, _ in _token_texts(stmt)):
        return None
    body = list(parsed)
    transaction = duckdb.StatementType.TRANSACTION
    if len(body) >= 4 and body[0].type == transaction and body[-1].type == transaction:
        body = body[1:-1]
    *enums, last = body
    if not enums or any(s.type != duckdb.StatementType.CREATE for s in enums) or last.type == transaction:
        return None
    return body


def _parsed(stmt: str) -> list:
    """DuckDB's statements of `stmt`, a PIVOT's expansion read as its statements
    without the transaction DuckDB wraps them in."""
    parsed = duckdb.extract_statements(stmt)
    return _pivot_expansion(stmt, parsed) or parsed


def _reject_hidden_statements(stmt: str) -> None:
    """Every check reads one split statement as one statement: where DuckDB's parser
    would run several from that text, the checks would not have seen them. A PIVOT
    over the data's own values is one statement DuckDB expands into several."""
    try:
        parsed = duckdb.extract_statements(stmt)
    except duckdb.Error:
        return
    if len(parsed) > 1 and _pivot_expansion(stmt, parsed) is None:
        raise StatementRefused("statement_not_single", "this statement could not be read as a single statement")


def _statements_to_run(con: duckdb.DuckDBPyConnection, sql: str) -> list[str]:
    """`sql` split as it will run: the passthrough check reads the final text."""
    statements = _split_statements(sql)
    for stmt in statements:
        _reject_hidden_statements(stmt)
    if _has_sqlserver_attach(con):
        statements = [_materialization_left_to_duckdb(stmt) for stmt in statements]
    dynamic_sql = _has_passthrough_attach(con)
    for stmt in statements:
        _reject_passthrough_calls(stmt, dynamic_sql, con=con)
    return statements


def _reject_stored_passthrough(con: duckdb.DuckDBPyConnection, databases: list[str]) -> None:
    """A macro or a view stored in a file a script attaches runs under the script's
    guard without appearing in its text, so beside a database that runs SQL handed
    to it as text, or beside a SQLite database, whose extension brings functions that
    open files, those definitions are held to the same check."""
    sqlite_attached = con.execute(
        "SELECT COUNT(*) FROM duckdb_databases() WHERE type = 'sqlite'"
    ).fetchall()[0][0]
    if not (sqlite_attached or _has_passthrough_attach(con)):
        return
    rows = con.execute(
        "SELECT macro_definition FROM duckdb_functions() "
        "WHERE macro_definition IS NOT NULL AND database_name IN (SELECT unnest(?)) "
        "UNION ALL SELECT sql FROM duckdb_views() WHERE database_name IN (SELECT unnest(?))",
        [databases, databases],
    ).fetchall()
    for (definition,) in rows:
        _reject_passthrough_calls(definition, dynamic_sql=True, con=con)


# The generated vocabulary fill script ran `query(getvariable(...))` before it
# read TARGET_CONCEPT_IDS_VIEW; a pipeline still holding that version is told how
# to replace it.
_REGENERATE_FILL_HINT = (
    ". If this is the vocabulary fill script (or, in an older pipeline, 99_prune_vocabulary.sql), "
    "regenerate it from the pipeline's Vocabulary tab"
)


def _reject_forbidden_statements(sql: str, dynamic_hint: str = "") -> None:
    """Raise when a user script contains a statement it must never run.

    Checked per split statement, with whatever comments precede the first keyword
    stripped: the pattern is anchored, so `/* x */ INSTALL httpfs` would otherwise
    not match and the extension guard could be dodged with a two-character prefix.

    The splitter keeps string literals intact, so `SELECT '-- install httpfs'` is
    still not a false positive."""
    for stmt in _split_statements(sql):
        _reject_hidden_statements(stmt)
        m = _leading_match(_FORBIDDEN_IN_USER_SQL, stmt)
        if m:
            raise ValueError(f"{m.group(1).upper()} is not allowed in a pipeline script")
        _reject_passthrough_calls(stmt, dynamic_sql=True, dynamic_hint=dynamic_hint)
        for kind, _, _ in _classified(stmt):
            if kind in (duckdb.StatementType.ATTACH, duckdb.StatementType.LOAD):
                raise ValueError(f"{kind.name} is not allowed in a pipeline script")


# Where a token's own text stops: DuckDB's tokenizer only gives start offsets, so
# the slice up to the next token also carries the whitespace and any comment glued
# to it (`TO/**/'x'` slices as `TO/**/`).
_TOKEN_END = re.compile(r"\s|/\*|--")


def _as_parsed(stmt: str) -> str:
    """`stmt` as the parser reads it, for the checks: its blank code points made
    spaces, one character for one, so an offset in it is an offset in `stmt`."""
    return stmt.translate(_PARSER_SPACES)


def _tokens(stmt: str) -> list[tuple[int, "duckdb.token_type"]]:
    """DuckDB's tokens of `stmt` but its comments, which 2.0 reports as tokens, at
    character offsets into `stmt`: tokenize counts UTF-8 bytes."""
    text = _as_parsed(stmt)
    tokens = [t for t in duckdb.tokenize(text) if t[1] != duckdb.token_type.comment]
    if text.isascii():
        return tokens
    out = []
    char = byte = 0
    for pos, kind in tokens:
        while byte < pos:
            byte += len(text[char].encode("utf-8"))
            char += 1
        out.append((char, kind))
    return out


def _token_texts(stmt: str) -> list[tuple[str, "duckdb.token_type"]]:
    """(text, kind) per token, upper-cased, without the trailing whitespace or comment."""
    text = _as_parsed(stmt)
    tokens = _tokens(text)
    ends = [pos for pos, _ in tokens[1:]] + [len(text)]
    out = []
    for i, (pos, kind) in enumerate(tokens):
        raw = text[pos:ends[i]]
        m = _TOKEN_END.search(raw)
        out.append(((raw[:m.start()] if m else raw).upper(), kind))
    return out


def _leading_match(pattern: re.Pattern[str], stmt: str) -> re.Match[str] | None:
    """`pattern` matched on the statement's opening, as written and as its first two
    tokens: a comment between them (`FORCE/**/INSTALL httpfs`) hides the pair from
    a regex but not from DuckDB."""
    text = _strip_leading_noise(stmt)
    return pattern.match(text) or pattern.match(" ".join(t for t, _ in _token_texts(text)[:2]))


def _copies_to_a_file(stmt: str) -> bool:
    """Whether `stmt` is a `COPY … TO` (writes out) rather than a `COPY … FROM`
    (loads in), read from the grammar: COPY, then a parenthesised query or a dotted
    name with an optional column list, then the direction. A name part may be a
    keyword (`main.from`); only operator tokens count as parentheses, so a `')'`
    literal or a `"("` name cannot end a group."""
    tokens = _token_texts(stmt)
    if not tokens or tokens[0][1] != duckdb.token_type.keyword or tokens[0][0] != "COPY":
        return False
    n = len(tokens)
    operator = duckdb.token_type.operator

    def opens_group(i: int) -> bool:
        return i < n and tokens[i][1] == operator and tokens[i][0].startswith("(")

    def past_group(i: int) -> int:
        depth = 0
        while i < n:
            if tokens[i][1] == operator:
                depth += tokens[i][0].count("(") - tokens[i][0].count(")")
            i += 1
            if depth <= 0:
                break
        return i

    i = 1
    if opens_group(i):
        i = past_group(i)
    else:
        while i < n:
            i += 1
            if i < n and tokens[i][0] == ".":
                i += 1
            else:
                break
        if opens_group(i):
            i = past_group(i)
    return i < n and tokens[i][0] == "TO"


def _explained(stmt: str) -> tuple[str, bool] | None:
    """The statement an EXPLAIN wraps and whether EXPLAIN runs it (`ANALYZE`, bare
    or among the parenthesised options), or None when its target cannot be read."""
    tokens = _tokens(stmt)
    texts = [text.strip('"') for text, _ in _token_texts(stmt)]
    if not texts or texts[0] != "EXPLAIN":
        return None
    i, analyze = 1, False
    if i < len(texts) and texts[i] == "ANALYZE":
        i, analyze = i + 1, True
    if i >= len(tokens):
        return None
    try:
        duckdb.extract_statements(stmt[tokens[i][0]:])
        return stmt[tokens[i][0]:], analyze
    except duckdb.Error:
        pass
    if texts[i] != "(":
        return None
    depth = 0
    for j in range(i, len(texts)):
        depth += texts[j].count("(") - texts[j].count(")")
        if texts[j] == "ANALYZE":
            analyze = True
        if depth == 0:
            return (stmt[tokens[j + 1][0]:], analyze) if j + 1 < len(tokens) else None
    return None


def _classified(stmt: str) -> list[tuple[duckdb.StatementType, str, bool | None]]:
    """What DuckDB's parser makes of `stmt`: (type, text, explain) per statement,
    an EXPLAIN reported as the statement it wraps with `explain` saying whether it
    runs it (None when there is no EXPLAIN). A statement the parser refuses yields
    nothing: running it fails the same way. An EXPLAIN whose target cannot be read
    comes back as INVALID. A PIVOT's expansion has no text of its own: its last
    statement is reported with `stmt`'s."""
    try:
        parsed = _parsed(stmt)
    except duckdb.Error:
        return []
    out: list[tuple[duckdb.StatementType, str, bool | None]] = []
    for i, s in enumerate(parsed):
        query = s.query or (stmt if i == len(parsed) - 1 else "")
        if s.type != duckdb.StatementType.EXPLAIN:
            out.append((s.type, query, None))
            continue
        target = _explained(_strip_leading_noise(query))
        if target is None:
            out.append((duckdb.StatementType.INVALID, query, True))
            continue
        inner, analyze = target
        out.extend((t, text, analyze) for t, text, _ in _classified(inner) or [(duckdb.StatementType.INVALID, inner, None)])
    return out


def _reject_copy_to_file(sql: str) -> None:
    """An ETL script loads files (`COPY t FROM 'mapping.x'`) but never writes one:
    the only files it can reach are its roles' Parquet inputs and its mapping CSVs,
    and `allowed_paths` would let a `COPY … TO` overwrite those shared blobs.

    The parser is asked as well, since a COPY also runs inside `EXPLAIN ANALYZE`
    and through `PREPARE … AS COPY` + `EXECUTE`, neither of which starts with COPY.
    Only a SELECT may be explained, so whether an option list really says ANALYZE
    never has to be decided; EXPORT DATABASE and COPY FROM DATABASE write files too."""
    for stmt in _split_statements(sql):
        if _copies_to_a_file(_strip_leading_noise(stmt)):
            raise ValueError("COPY … TO a file is not allowed in a pipeline script")
        if [t for t, _ in _token_texts(_strip_leading_noise(stmt))[:3]] == ["COPY", "FROM", "DATABASE"]:
            # DuckDB 2.0's parser reports it as a PRAGMA, not COPY_DATABASE.
            raise ValueError("COPY FROM DATABASE is not allowed in a pipeline script")
        for kind, text, explain in _classified(stmt):
            if kind in _FORBIDDEN_TYPES_IN_ETL:
                raise ValueError(f"{kind.name} is not allowed in a pipeline script")
            if explain is not None and kind != duckdb.StatementType.SELECT:
                raise ValueError("EXPLAIN is only allowed on a SELECT in a pipeline script")
            if kind == duckdb.StatementType.COPY and _copies_to_a_file(_strip_leading_noise(text)):
                raise ValueError("COPY … TO a file is not allowed in a pipeline script")


_FORBIDDEN_TYPES_IN_ETL = frozenset({
    duckdb.StatementType.PREPARE, duckdb.StatementType.EXECUTE,
    duckdb.StatementType.EXPORT, duckdb.StatementType.COPY_DATABASE,
})


# On a pooled connection shared by every user of a file/Parquet source, these would
# outlive the request: DETACH/USE change the catalog for everyone, and ending the
# transaction `_run_isolated` wraps the query in would let DDL persist.
#
# COPY/EXPORT because DuckDB's `allowed_paths` grants write as well as read: a
# `COPY … TO '<the source's own parquet>' (USE_TMP_FILE FALSE)` overwrites it in
# place, and those files are shared (content-addressed blobs, the concept cache).
_FORBIDDEN_IN_SHARED_READ = re.compile(
    r"^\s*(?:FORCE\s+)?"
    r"(INSTALL|LOAD|ATTACH|DETACH|USE|BEGIN|START|COMMIT|END|ROLLBACK|ABORT|COPY|EXPORT)\b",
    re.IGNORECASE,
)

# The same, as the parser sees it — which also catches them behind `PREPARE … AS`
# + `EXECUTE` (refused outright) and inside an EXPLAIN (only a SELECT may be explained).
_FORBIDDEN_TYPES_IN_SHARED_READ = frozenset({
    duckdb.StatementType.LOAD, duckdb.StatementType.ATTACH, duckdb.StatementType.DETACH,
    duckdb.StatementType.TRANSACTION, duckdb.StatementType.COPY, duckdb.StatementType.COPY_DATABASE,
    duckdb.StatementType.EXPORT, duckdb.StatementType.PREPARE, duckdb.StatementType.EXECUTE,
})


def _reject_session_statements(sql: str) -> None:
    for stmt in _split_statements(sql):
        _reject_hidden_statements(stmt)
        m = _leading_match(_FORBIDDEN_IN_SHARED_READ, stmt)
        if m:
            raise ValueError(f"{m.group(1).upper()} is not allowed in a query")
        _reject_passthrough_calls(stmt)
        for kind, _, explain in _classified(stmt):
            if explain is not None and kind != duckdb.StatementType.SELECT:
                raise ValueError("EXPLAIN is only allowed on a SELECT in a query")
            if kind in _FORBIDDEN_TYPES_IN_SHARED_READ:
                raise ValueError(f"{kind.name} is not allowed in a query")


def _run_isolated(con: duckdb.DuckDBPyConnection, search_path: str, sql: str, arrow: bool):
    """`_run_read` inside a transaction that is always rolled back, so a view, table
    or macro the query creates never reaches the next caller of the connection.
    Session variables are not transactional, hence the explicit reset."""
    _reject_session_statements(sql)
    con.execute("BEGIN TRANSACTION")
    try:
        return _run_read(con, search_path, sql, arrow)
    finally:
        con.execute("ROLLBACK")
        for (name,) in con.execute("SELECT name FROM duckdb_variables()").fetchall():
            quoted = '"' + name.replace('"', '""') + '"'
            con.execute(f"RESET VARIABLE {quoted}")


def _run_statements(
    con: duckdb.DuckDBPyConnection, search_path: str, sql: str,
    max_rows: int | None = MAX_QUERY_ROWS,
    on_statement: Callable[[int, int, str], None] | None = None,
) -> list[dict]:
    """Execute each statement in `sql` sequentially, returning the last result's
    rows. `search_path` puts DuckDB's writable `memory` catalog first (so CREATE
    VIEW / temp tables land there) then the read-only attached source for reads.

    `max_rows` caps the payload (a `SELECT *` on a billion-row table would blow
    up the response). Pass `None` for internal server-side consumers that need
    the full result (e.g. materializing the cross-project table cache).

    `on_statement(index, total, sql)` is called BEFORE each statement runs, so a
    caller can report progress. Every statement shares this one connection, which
    is what lets a script carry `SET VARIABLE` or a temp table from one statement
    to the next — splitting the script across requests loses that."""
    con.execute(f"SET search_path='{_sql_path(search_path)}'")
    result: duckdb.DuckDBPyConnection | None = None
    statements = _statements_to_run(con, sql)
    for i, stmt in enumerate(statements):
        if on_statement is not None:
            on_statement(i, len(statements), stmt)
        query_cancel.raise_if_interrupted()
        result = con.execute(stmt)
    if result is None or result.description is None:
        return []
    names = [d[0] for d in result.description]
    rows = result.fetchall() if max_rows is None else result.fetchmany(max_rows)
    return [_row_to_json(dict(zip(names, row))) for row in rows]


def _run_read(con: duckdb.DuckDBPyConnection, search_path: str, sql: str, arrow: bool):
    with query_cancel.tracking(con):
        return _run_to_arrow(con, search_path, sql) if arrow else _run_statements(con, search_path, sql, row_cap.get())


def _run_to_arrow(con: duckdb.DuckDBPyConnection, search_path: str, sql: str):
    """`_run_statements` without the row cap, returning the last result as an Arrow
    table — for server-side consumers that write the whole result somewhere (a
    dataset from a query) and must not truncate it."""
    con.execute(f"SET search_path='{_sql_path(search_path)}'")
    result: duckdb.DuckDBPyConnection | None = None
    statements = _statements_to_run(con, sql)
    for stmt in statements:
        query_cancel.raise_if_interrupted()
        result = con.execute(stmt)
    if result is None or result.description is None:
        raise ValueError("the query returns no rows")
    return result.fetch_arrow_table()


def query_external(
    config: dict, password: str | None, sql: str, pool_key: str | None = None,
    arrow: bool = False, pushdown: bool = False, native: bool = False,
):
    """Run SQL against the attached source and return rows as dicts.

    Bare table names (``FROM patients``) resolve to the source via search_path,
    matching the DuckDB-WASM path. The source is attached read-only; CREATE VIEW
    / temp tables land in DuckDB's local `memory` catalog (writable), so
    multi-statement scripts work. Date/time values come back as ISO strings.

    When `pool_key` is given, the connection (extension loaded + source ATTACHed)
    is kept warm and reused across calls (connection_pool) — the setup cost
    (~150 ms + the remote handshake) is then paid only on the first query.
    `search_path` is re-set on every call, so reuse is safe. Without a key the
    connection is opened and closed per call (used by one-shot paths like
    test_connection, where reuse would defeat the point).

    `pushdown`: let the external database compute the query when it is portable
    (remote_sql). It admits only SQL whose result is the same on both sides, so a
    user's SQL may ask for it too.
    `native`: `sql` is the database's own SQL, sent as written (pushdown.run_native);
    only for an engine the pushdown serves.
    """
    spec = _engine_spec(config)
    if native and config.get("engine") not in remote.remote_sql.NATIVE_ENGINES:
        raise ValueError(f"native SQL is not available for {config.get('engine')}")

    def _setup() -> duckdb.DuckDBPyConnection:
        con = _connect(spec["extension"])
        _attach(con, config, password)
        _forbid_file_access(con)
        _lock_down_user_sql(con)
        return con

    def _read(con: duckdb.DuckDBPyConnection):
        try:
            return _read_once(con)
        except duckdb.CatalogException as e:
            # The scanner lists a schema's tables once per ATTACH: on a warm
            # connection, a table created since reads as missing while the
            # introspection (a fresh connection) lists it, so the app keeps it.
            if "Table with name" not in str(e) or not spec["clear_cache"]:
                raise
            con.execute(f"CALL {spec['clear_cache']}()")
            return _read_once(con)

    def _read_once(con: duckdb.DuckDBPyConnection):
        search_path = _external_search_path(con, config)
        bulk = arrow or row_cap.get() > MAX_QUERY_ROWS
        if native:
            return remote.run_native(con, config, password, sql, lambda q: _run_read(con, search_path, q, arrow),
                                     max_rows=None if bulk else row_cap.get())
        if not pushdown:
            return _run_read(con, search_path, sql, arrow)
        return remote._with_pushdown(con, config, password, sql, lambda q: _run_read(con, search_path, q, arrow), bulk)

    if pool_key is None:
        con = _setup()
        try:
            return _read(con)
        finally:
            con.close()

    return connection_pool.run_pooled(pool_key, _setup, _read)


def plan_external(config: dict, password: str | None, sql: str) -> None:
    remote.plan_external(config, password, sql)


def _load_sqlite(con: duckdb.DuckDBPyConnection) -> None:
    """The sqlite extension, on a connection that will read a SQLite file.

    DuckDB (1.5) fails with "INTERNAL Error: Attempted to access index 0 within
    vector of size 0" when a CTE over a SQLite table is inlined twice into one
    query (a class relation read by two branches of a UNION, as the concept and
    catalog counts do). Materialising CTEs on these connections avoids it; a
    SQLite file is small enough that the lost filter push-down does not matter.
    The setting is the connection's, not the file's: an ETL run with one SQLite
    role materialises the CTEs it runs over its other roles too. Results are the
    same, and the data such a run moves is the SQLite file's size; DuckDB has no
    per-database switch, and `AS MATERIALIZED` would mean rewriting user SQL.
    Covered by the database matrix (tests/db-matrix)."""
    _load_or_install(con, "sqlite")
    con.execute("SET disabled_optimizers = 'cte_inlining'")


def _attach_file(con: duckdb.DuckDBPyConnection, engine: str, path: str) -> None:
    """ATTACH a local database file read-only. DuckDB files attach natively;
    SQLite needs the sqlite extension."""
    literal = _sql_path(path)
    if engine == "sqlite":
        _load_sqlite(con)
        con.execute(f"ATTACH '{literal}' AS {_ATTACH_ALIAS} (TYPE sqlite, READ_ONLY)")
    else:  # duckdb
        con.execute(f"ATTACH '{literal}' AS {_ATTACH_ALIAS} (READ_ONLY)")


def query_file(
    engine: str, path: str, sql: str, pool_key: str | None = None, arrow: bool = False,
):
    """Run SQL against a local DuckDB/SQLite file (server-side). Read-only file;
    CREATE VIEW / temp tables land in the writable `memory` catalog and are rolled
    back after the call. With `pool_key`, the ATTACHed connection is kept warm
    across calls — shared by every user of the source, hence `_run_isolated`."""

    def _setup() -> duckdb.DuckDBPyConnection:
        con = _open()
        con.execute(f"SET extension_directory = '{_sql_path(_ext_dir())}'")
        _attach_file(con, engine, path)
        _forbid_file_access(con)
        _lock_down_user_sql(con)
        return con

    def _run(con: duckdb.DuckDBPyConnection):
        # On each run: the file may have changed under a warm connection.
        _reject_stored_passthrough(con, [_ATTACH_ALIAS])
        return _run_isolated(con, _file_search_path(con), sql, arrow)

    if pool_key is None:
        con = _setup()
        try:
            return _run(con)
        finally:
            con.close()

    return connection_pool.run_pooled(pool_key, _setup, _run)


def _file_search_path(con: duckdb.DuckDBPyConnection) -> str:
    """`memory`, the attached file, then each of the file's own schemas.

    Without the schemas, a file holding tables outside `main` — a database
    derived from a multi-schema source keeps MIMIC-IV's `hosp`/`icu` — answered
    `hosp.patients` with "schema does not exist": a two-part name is looked up
    through the search path, which named the file's catalog but none of its
    schemas. Read each run, since a derivation may add a schema to a warm file."""
    rows = con.execute(
        "SELECT schema_name FROM information_schema.schemata WHERE catalog_name = ? "
        "AND schema_name NOT IN ('main', 'information_schema', 'pg_catalog') ORDER BY schema_name",
        [_ATTACH_ALIAS],
    ).fetchall()
    # A name that is not a plain identifier is left off rather than raised on: it
    # stays reachable fully qualified, and must not break every query on the file.
    schemas = [f'{_ATTACH_ALIAS}."{r[0]}"' for r in rows if _SAFE_IDENT.fullmatch(str(r[0]))]
    return ",".join(["memory", _ATTACH_ALIAS, *schemas])


def query_file_source(
    path: str,
    file_name: str | None,
    parse_options: dict | None,
    select_sql: str,
    dedup_partition: str,
    sql: str,
    max_rows: int | None = MAX_QUERY_ROWS,
) -> list[dict]:
    """Run SQL over a mapping project's file source blob (CSV/Parquet/Excel).

    `select_sql` is the column-normalizing projection (built from the project's
    columnMapping, mirroring the DuckDB-WASM mount) that becomes the view
    ``source_concepts`` — the table name the frontend's SQL references. The read
    expression (reader + sheet/delimiter options + Excel extension) is built by
    the shared `file_reader.build_read_expr`, the same one dataset import uses.
    """
    con = _open()
    con.execute(f"SET extension_directory = '{_sql_path(_ext_dir())}'")
    try:
        reader = file_reader.build_read_expr(
            con, path, file_name, parse_options or {}, nullstr="NA"
        )
        # Only the blob, or its UTF-8 transcode, stays readable from here on.
        _forbid_file_access(con, [path, *file_reader.transcoded_paths(con)])
        # Raw (pre-dedup) projection, then the deduped view the frontend queries.
        # Keeping the raw one lets the editor count dropped duplicates via
        # `COUNT(*) FROM source_concepts_raw - COUNT(*) FROM source_concepts`,
        # mirroring the browser mount.
        con.execute(
            f"CREATE VIEW source_concepts_raw AS SELECT {select_sql} FROM {reader}"
        )
        # Drop duplicate source concepts (same vocabulary_id + concept_code),
        # keeping the first row — mirrors the frontend mount so a CSV with
        # duplicates yields the same rows and ids on both sides.
        con.execute(
            f"CREATE VIEW source_concepts AS "
            f"SELECT * FROM source_concepts_raw "
            f"QUALIFY row_number() OVER "
            f"(PARTITION BY {dedup_partition} ORDER BY concept_id) = 1"
        )
        # `sql` is arbitrary client SQL (editor-authored, mirroring the in-browser
        # DuckDB-WASM path).
        _reject_session_statements(sql)
        _lock_down_user_sql(con)
        return _run_statements(con, "memory", sql, max_rows=max_rows)
    finally:
        file_reader.cleanup_transcoded(con)
        con.close()


def file_source_columns(
    path: str, file_name: str | None, parse_options: dict | None,
    preview_rows: int = 0,
) -> tuple[list[str], int, list[dict]]:
    """Column names + total row count (+ optional preview rows) of a raw file
    blob, before any project / columnMapping exists. Used to preview a file whose
    columns can't be read client-side (Parquet in server mode, or any file in
    server mode once the browser parse is removed) so the user can map them.

    Reads the schema for names (LIMIT 0) plus a COUNT(*); materializes at most
    ``preview_rows`` rows (0 = none). Keeps the mapping mount's ``nullstr='NA'``
    so a literal "NA" cell becomes NULL identically to the browser DuckDB-WASM
    path and the eventual server-side query."""
    con = _open()
    con.execute(f"SET extension_directory = '{_sql_path(_ext_dir())}'")
    try:
        reader = file_reader.build_read_expr(
            con, path, file_name, parse_options or {}, nullstr="NA"
        )
        _forbid_file_access(con, [path, *file_reader.transcoded_paths(con)])
        cols = [d[0] for d in con.execute(f"SELECT * FROM {reader} LIMIT 0").description]
        total = con.execute(f"SELECT COUNT(*) FROM {reader}").fetchone()[0]
        rows: list[dict] = []
        if preview_rows > 0:
            res = con.execute(f"SELECT * FROM {reader} LIMIT {int(preview_rows)}")
            names = [d[0] for d in res.description]
            rows = [_row_to_json(dict(zip(names, r))) for r in res.fetchall()]
        return cols, int(total), rows
    finally:
        file_reader.cleanup_transcoded(con)
        con.close()


def introspect_file(engine: str, path: str) -> list[dict]:
    """Tables + columns of a local DuckDB/SQLite file. Types are DuckDB-normalized
    (the file has no separate native catalog to passthrough to)."""
    con = _open()
    con.execute(f"SET extension_directory = '{_sql_path(_ext_dir())}'")
    try:
        _attach_file(con, engine, path)
        rows = con.execute(
            "SELECT table_name, column_name, data_type, is_nullable "
            "FROM information_schema.columns "
            f"WHERE table_catalog = '{_ATTACH_ALIAS}' "
            "ORDER BY table_name, ordinal_position"
        ).fetchall()
    finally:
        con.close()

    tables: dict[str, list[dict]] = {}
    for table_name, column_name, data_type, is_nullable in rows:
        tables.setdefault(str(table_name), []).append(
            {
                "name": str(column_name),
                "type": str(data_type),
                "nullable": str(is_nullable).upper() == "YES",
            }
        )
    return [{"name": name, "columns": cols} for name, cols in tables.items()]


# Numbered shards, bare numbers/dates, the vocabulary library's per-vocabulary
# partitions (`concept/vocab-SNOMED.parquet`) and single file of its shared
# tables (`domain/shared.parquet`), and pyarrow's `<uuid hex>-0` files.
# ASCII like the frontend's `isShardFileName`, whose `\w`/`\d` are ASCII.
_SHARD_RE = re.compile(
    r"(part|chunk|data|file)[-_.]\d+([-_.]\w+)*|\d+([-_.]\d+)*|vocab-[\w-]+|shared|[0-9a-f]{32}(-\d+)?",
    re.ASCII,
)
# A shard named after its table directory (`document/document_1999-01`): only a
# numeric/date suffix counts, so `ehop/ehop_patient` stays a table of its own.
_NAMED_SHARD_SUFFIX_RE = re.compile(r"[-_.]\d+([-_.]\d+)*", re.ASCII)
# A hive partition directory (`measurement/year=2020/…`): neither a table nor a schema.
_HIVE_SEGMENT_RE = re.compile(r"[^=]+=[^=]*")


def _path_parts(file_name: str) -> list[str]:
    """Path segments of a Parquet file, hive partition directories left out."""
    parts = [p for p in file_name.replace("\\", "/").split("/") if p]
    return [p for p in parts[:-1] if not _HIVE_SEGMENT_RE.fullmatch(p)] + parts[-1:]


def _table_of(file_name: str, known: list[str]) -> str:
    """Table name for a Parquet file, mirroring the frontend's extractTableName:
    prefer a known-table segment, else the file stem — falling back to the parent
    dir only for numbered shards (`admissions/part-00000.parquet`), where the
    directory carries the table identity."""
    parts = _path_parts(file_name)
    known_set = {k.rsplit(".", 1)[-1].lower() for k in known}
    stem = re.sub(r"\.[^.]+$", "", parts[-1]).lower()
    if stem in known_set:
        return stem
    # A known directory claims only the files that carry no name of their own, so
    # an undeclared `document/document_type.parquet` stays a table.
    for seg in reversed(parts[:-1]):
        dir_name = re.sub(r"\.[^.]+$", "", seg).lower()
        if dir_name in known_set and _is_shard_of(stem, dir_name):
            return dir_name
    if len(parts) >= 2 and _is_shard_of(stem, parts[-2].lower()):
        return parts[-2].lower()
    return stem


def _is_shard_of(stem: str, dir_name: str) -> bool:
    return bool(_SHARD_RE.fullmatch(stem)) or (
        stem.startswith(dir_name) and bool(_NAMED_SHARD_SUFFIX_RE.fullmatch(stem[len(dir_name):]))
    )


def _common_dir(names: list[str]) -> list[str]:
    """Deepest directory shared by every path — the folder that was selected.

    Mirrors the frontend's `commonDirPrefix`. It is what tells a schema directory
    apart from the download folder itself."""
    dirs = [[p for p in n.replace("\\", "/").split("/") if p][:-1] for n in names]
    if not dirs:
        return []
    shared: list[str] = []
    for i in range(min(len(d) for d in dirs)):
        seg = dirs[0][i]
        if all(d[i].lower() == seg.lower() for d in dirs):
            shared.append(seg)
        else:
            break
    return shared


def _table_ref_of(file_name: str, root: list[str], known: list[str]) -> tuple[str | None, str]:
    """`(schema, table)` for a Parquet file, mirroring the frontend's
    `extractTableRef`.

    A directory *below* the selected root names a schema — MIMIC-IV's `hosp`/`icu`,
    eHOP's Oracle schemas. The root itself never does: it is the download folder,
    and treating it as a schema would put every flat import inside one."""
    table = _table_of(file_name, known)
    parts = _path_parts(file_name)
    root = [r for r in root if not _HIVE_SEGMENT_RE.fullmatch(r)]
    below = (
        parts[len(root):]
        if len(parts) > len(root)
        and all(parts[i].lower() == r.lower() for i, r in enumerate(root))
        else parts
    )
    dirs = below[:-1]
    # Drop the directory that already named the table (the shard layout); one
    # remaining segment is the schema.
    if dirs and dirs[-1].lower() == table:
        dirs = dirs[:-1]
    return (dirs[-1].lower() if dirs else _known_schema_of(table, known)), table


def _known_schema_of(table: str, known: list[str]) -> str | None:
    """The schema the known tables give `table` when exactly one declares it, so a
    schema-qualified preset still resolves over a folder imported without its
    schema directories. Mirrors the frontend's `knownSchemaOf`."""
    schemas = {
        k.rsplit(".", 1)[0].lower()
        for k in known
        if "." in k and k.rsplit(".", 1)[1].lower() == table
    }
    return schemas.pop() if len(schemas) == 1 else None


def _group_parquet(
    files: list[tuple[str, str]], known: list[str]
) -> dict[tuple[str | None, str], list[str]]:
    """Parquet files grouped by the `(schema, table)` they belong to.

    `schema` is None for a flat folder, which is the overwhelmingly common shape
    and the one every source imported before schemas were understood."""
    root = _common_dir([n for n, _ in files if n.lower().endswith((".parquet", ".pq"))])
    groups: dict[tuple[str | None, str], list[str]] = {}
    for file_name, path in files:
        if not file_name.lower().endswith((".parquet", ".pq")):
            continue
        if skip_glob_path(path):
            continue
        schema, table = _table_ref_of(file_name, root, known)
        # Both are interpolated into quoted identifiers; a name that doesn't yield
        # a plain identifier is skipped rather than risking a broken (or injected)
        # CREATE VIEW.
        if _SAFE_IDENT.fullmatch(table) is None:
            continue
        if schema is not None and _SAFE_IDENT.fullmatch(schema) is None:
            schema = None
        groups.setdefault((schema, table), []).append(path)
    return groups


def group_parquet_tables(
    files: list[tuple[str, str]], known: list[str]
) -> dict[str, list[str]]:
    """Public view of the table grouping, for callers that need to report which
    table maps to which blob path without opening a connection.

    Keyed by a flat name — `schema.table` when the folder carried module
    directories — because this feeds the table list a client library globs by
    name, where a tuple key has no meaning."""
    return {
        (table if schema is None else f"{schema}.{table}"): paths
        for (schema, table), paths in _group_parquet(files, known).items()
    }


def _reader(paths: list[str]) -> str:
    if len(paths) == 1:
        return f"read_parquet('{_sql_path(paths[0])}')"
    lst = ", ".join(f"'{_sql_path(p)}'" for p in paths)
    return f"read_parquet([{lst}])"


def _attach_parquet_views(
    con: duckdb.DuckDBPyConnection, groups: dict[tuple[str | None, str], list[str]]
) -> None:
    """Expose each Parquet group as a view under the `ext` schema.

    The source's own schemas become one schema each, so `hosp.patients` reads as
    it does in the warehouse; `ext` stays on the search path, which is what keeps
    an unqualified `patients` resolving for every source imported flat."""
    con.execute(f"CREATE SCHEMA IF NOT EXISTS {_ATTACH_ALIAS}")
    for (schema, table), paths in groups.items():
        target = _ATTACH_ALIAS if schema is None else f'"{schema}"'
        if schema is not None:
            con.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        # OR REPLACE so a warm pooled connection can re-run setup idempotently.
        con.execute(
            f'CREATE OR REPLACE VIEW {target}."{table}" AS '
            f"SELECT * FROM {_reader(paths)}"
        )


def _parquet_search_path(groups: dict[tuple[str | None, str], list[str]]) -> str:
    """Search path for a Parquet folder: `ext` first, then the source's own
    schemas, so a bare table name resolves whether or not the folder carried
    module directories. Sorted, so the winner of a name present in two schemas
    never depends on file order."""
    schemas = sorted({s for s, _ in groups if s is not None})
    return ",".join([_ATTACH_ALIAS, "memory", *(_quote_ident(s) for s in schemas)])


def query_parquet_folder(
    files: list[tuple[str, str]], known: list[str], sql: str,
    pool_key: str | None = None, arrow: bool = False,
):
    """Run read-only SQL against a folder of Parquet files exposed as views, one
    per table (mirrors the browser mountFileFolder path). With `pool_key`, the
    connection (views created) is kept warm across calls."""
    groups = _group_parquet(files, known)
    search_path = _parquet_search_path(groups)

    def _setup() -> duckdb.DuckDBPyConnection:
        con = _open()
        con.execute(f"SET extension_directory = '{_sql_path(_ext_dir())}'")
        _attach_parquet_views(con, groups)
        _forbid_file_access(con, [p for paths in groups.values() for p in paths])
        _lock_down_user_sql(con)
        return con

    if pool_key is None:
        con = _setup()
        try:
            return _run_isolated(con, search_path, sql, arrow)
        finally:
            con.close()

    return connection_pool.run_pooled(
        pool_key, _setup, lambda con: _run_isolated(con, search_path, sql, arrow)
    )


def _source_setup(
    config: dict,
    password: str | None,
    files: list[tuple[str, str]] | None,
    known: list[str] | None,
) -> tuple[Callable[[], duckdb.DuckDBPyConnection], Callable[[duckdb.DuckDBPyConnection], str], list[str]]:
    """Return (setup, search_path, readable): a setup that connects to the source,
    the search path that makes its tables resolvable by bare name on that
    connection — the same wiring query_external/query_file/query_parquet_folder
    use, factored out so materialize_parquet can reuse it — and the files its
    views read lazily, which must stay readable once file access is cut (an
    attached database stays readable on its own)."""
    engine = config.get("engine")
    if engine in EXTERNAL_ENGINES:
        spec = _engine_spec(config)

        def _setup_ext() -> duckdb.DuckDBPyConnection:
            con = _connect(spec["extension"])
            _attach(con, config, password)
            return con

        return _setup_ext, lambda con: _external_search_path(con, config), []

    if not files:
        raise ValueError("no files for file/parquet source materialization")

    if len(files) > 1 or any(
        f.lower().endswith((".parquet", ".pq")) for f, _ in files
    ):
        groups = _group_parquet(files, known or [])

        def _setup_pq() -> duckdb.DuckDBPyConnection:
            con = _open()
            con.execute(f"SET extension_directory = '{_sql_path(_ext_dir())}'")
            _attach_parquet_views(con, groups)
            return con

        search_path = _parquet_search_path(groups)
        return (
            _setup_pq, lambda _con: search_path,
            [p for paths in groups.values() for p in paths],
        )

    path = files[0][1]

    def _setup_file() -> duckdb.DuckDBPyConnection:
        con = _open()
        con.execute(f"SET extension_directory = '{_sql_path(_ext_dir())}'")
        _attach_file(con, str(engine), path)
        _reject_stored_passthrough(con, [_ATTACH_ALIAS])
        return con

    return _setup_file, lambda _con: f"memory,{_ATTACH_ALIAS}", []


_SELECT_HEAD = re.compile(r"(SELECT|WITH)\b", re.IGNORECASE)


def _single_query(sql: str) -> str:
    """`sql` if it is exactly one SELECT (or WITH … SELECT), else ValueError.

    It is spliced into `COPY (…) TO`, and `allowed_paths` lets the connection write
    the source's own files as well as read them: a second statement, or a query
    that closes the parenthesis itself (`SELECT 1) TO '<source file>' … --`), would
    overwrite shared data. DuckDB's own parser has the last word — a statement it
    reads as one complete SELECT cannot reach past the parenthesis around it."""
    statements = _split_statements(sql)
    if len(statements) != 1 or not _SELECT_HEAD.match(_strip_leading_noise(statements[0])):
        raise ValueError("the query must be a single SELECT")
    with duckdb.connect() as parser:
        parsed = parser.extract_statements(statements[0])
    if len(parsed) != 1 or parsed[0].type != duckdb.StatementType.SELECT:
        raise ValueError("the query must be a single SELECT")
    return statements[0]


def materialize_parquet(
    config: dict,
    password: str | None,
    files: list[tuple[str, str]] | None,
    known: list[str] | None,
    select_sql: str,
    dest_path: str,
    views: dict[str, tuple[str, list[str]]] | None = None,
    pushdown: bool = False,
) -> None:
    """Run `select_sql` against the source and write the full result to a Parquet
    file at `dest_path`, via a one-shot (non-pooled) connection.

    `views` maps a view name to (its SELECT, the files it reads): created before
    the connection is cut off the filesystem, those files staying readable. The
    COPY is cancellable like a read query (`query_cancel`).

    Non-pooled on purpose: this can be a long full scan, and using the source's
    pooled connection (keyed by source id) would serialise — and thus block — every
    normal page query on that source for the whole materialization. A throwaway
    connection lets refresh run alongside reads.

    Written to a temp file then atomically renamed over `dest_path`, so concurrent
    readers always see either the previous complete cache or the new one — never a
    half-written file.

    `pushdown`: let an external database compute the query (see query_external).
    """
    select_sql = _single_query(select_sql)
    setup, search_path, readable = _source_setup(config, password, files, known)
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + f".tmp-{os.getpid()}-{uuid.uuid4().hex}")
    con = setup()
    try:
        view_files: list[str] = []
        for name, (view_sql, files_read) in (views or {}).items():
            con.execute(f'CREATE VIEW memory.main."{name}" AS {view_sql}')
            view_files.extend(files_read)
        _forbid_file_access(con, [*readable, *view_files, tmp.as_posix()])
        _lock_down_user_sql(con)
        con.execute(f"SET search_path='{_sql_path(search_path(con))}'")
        select_sql = _statements_to_run(con, select_sql)[0]

        def _copy(query: str) -> None:
            with query_cancel.tracking(con):
                con.execute(f"COPY (\n{query}\n) TO '{_sql_path(tmp.as_posix())}' (FORMAT PARQUET)")

        if pushdown and config.get("engine") in EXTERNAL_ENGINES:
            remote._with_pushdown(con, config, password, select_sql, _copy, bulk=True)
        else:
            _copy(select_sql)
        tmp.replace(dest)
    finally:
        con.close()
        tmp.unlink(missing_ok=True)


def query_cached_parquet(path: str, sql: str) -> list[dict]:
    """Run read-only SQL against a materialized cache Parquet exposed as the view
    `concepts` — the table name the page query references."""
    con = _open()
    con.execute(f"SET extension_directory = '{_sql_path(_ext_dir())}'")
    try:
        con.execute(
            f"CREATE VIEW concepts AS SELECT * FROM read_parquet('{_sql_path(path)}')"
        )
        _reject_session_statements(sql)
        _forbid_file_access(con, [path])
        _lock_down_user_sql(con)
        with query_cancel.tracking(con):
            return _run_statements(con, "memory", sql)
    finally:
        con.close()


def introspect_parquet_folder(
    files: list[tuple[str, str]], known: list[str]
) -> list[dict]:
    """Tables + columns for a folder of Parquet files (one table per group).

    A table from a schema directory is reported as `schema.table`: two modules may
    hold the same table name, and a flat list would show one of them twice."""
    groups = _group_parquet(files, known)
    con = _open()
    con.execute(f"SET extension_directory = '{_sql_path(_ext_dir())}'")
    result: list[dict] = []
    try:
        for (schema, table), paths in groups.items():
            cols = con.execute(f"DESCRIBE SELECT * FROM {_reader(paths)}").fetchall()
            result.append(
                {
                    "name": table if schema is None else f"{schema}.{table}",
                    "columns": [
                        {"name": str(c[0]), "type": str(c[1]), "nullable": True}
                        for c in cols
                    ],
                }
            )
    finally:
        con.close()
    return result


# How long a server may take to accept a connection and, for the MySQL protocol, to
# send the greeting that opens it. The drivers wait without a limit of their own.
CONNECT_TIMEOUT_S = 10.0


def _is_mysql_greeting(start: bytes) -> bool:
    """Whether a server's first bytes open a MySQL handshake: packet number 0, then
    a protocol version, or 0xff for an error (too many connections, host blocked)."""
    return len(start) < 5 or (start[3] == 0 and start[4] in (9, 10, 0xFF))


def require_answering_server(config: dict) -> None:
    """Raise ConnectionFailed when the database's server leaves a connection without
    an answer: an address a firewall drops, or a port of another protocol, whose
    bytes or silence the MySQL driver waits on for good. An outright refusal is left
    to the driver, which words it. The host allowlist applies here."""
    host, port = config.get("host"), port_of(config)
    check_db_host(host)
    # libpq also takes a socket directory, and several hosts.
    if not host or not port or host.startswith("/") or "," in host:
        return
    waited = f"{CONNECT_TIMEOUT_S:.0f} s"
    try:
        with socket.create_connection((host, port), CONNECT_TIMEOUT_S) as sock:
            if config.get("engine") not in _MYSQL_PROTOCOL:
                return
            try:
                start = sock.recv(5, socket.MSG_WAITALL)
            except TimeoutError:
                raise ConnectionFailed(
                    f"{host}:{port} accepted the connection but sent nothing within {waited}: "
                    "check that this is the SQL port (MySQL protocol), not an HTTP, Flight or TLS-only one"
                ) from None
        if not _is_mysql_greeting(start):
            raise ConnectionFailed(
                f"{host}:{port} does not speak the MySQL protocol: check that this is the SQL port, "
                "not an HTTP or Arrow Flight one"
            )
    except TimeoutError:
        raise ConnectionFailed(f"{host}:{port} did not answer within {waited}: check the address, the port and the firewall") from None
    except OSError:
        return


def introspect_external(config: dict, password: str | None) -> list[dict]:
    """ATTACH the source read-only and return its tables + columns.

    Shape mirrors the frontend's IntrospectedTable[]:
        [{ "name": str, "columns": [{ "name", "type", "nullable" }] }]
    Reads the source's own information_schema via the engine's passthrough query
    function so column types come back as native names (integer, text, date).
    Every data schema is read: a table of the default schema is named bare, any
    other `schema.table`, as a Parquet folder's module directories are.
    Raises on connection/permission failure — the caller turns it into a result.
    """
    default = (_scope(config) or "").lower()
    with _fresh_connection(config, password) as con:
        return _introspected(_external_columns(con, _engine_spec(config)), default)


def check_external(config: dict, password: str | None) -> None:
    """Raise unless the source connects, `password` logs in and it answers a query.
    Its tables are not read: on a large catalog that takes long and proves no more."""
    with _fresh_connection(config, password) as con:
        if query_fn := _engine_spec(config)["query_fn"]:
            con.execute(f"SELECT * FROM {query_fn}('{_ATTACH_ALIAS}', 'SELECT 1 AS ok')").fetchall()


@contextlib.contextmanager
def _fresh_connection(config: dict, password: str | None) -> Iterator[duckdb.DuckDBPyConnection]:
    """The source attached on a connection of its own, closed at the end; the login
    is checked again, as its grants may have just been fixed."""
    read_only_logins.forget(config)
    require_answering_server(config)
    con = _connect(_engine_spec(config)["extension"])
    try:
        with query_cancel.tracking(con):
            _attach(con, config, password)
            query_cancel.raise_if_interrupted()
            yield con
    finally:
        con.close()


def _external_columns(con: duckdb.DuckDBPyConnection, spec: dict) -> list[tuple]:
    if spec["query_fn"] is None:
        # The types as Linkr reads them (Oracle's cast back from text).
        return con.execute(
            "SELECT table_schema, table_name, column_name, data_type, is_nullable, ordinal_position "
            "FROM information_schema.columns WHERE table_catalog = ? "
            "ORDER BY table_schema, table_name, ordinal_position",
            [_ATTACH_ALIAS],
        ).fetchall()
    inner = (
        "SELECT table_schema, table_name, column_name, data_type, is_nullable, ordinal_position "
        "FROM information_schema.columns "
        f"WHERE table_schema NOT IN ({_SYSTEM_SCHEMAS_NESTED}) "
        "ORDER BY table_schema, table_name, ordinal_position"
    )
    return con.execute(
        f"SELECT * FROM {spec['query_fn']}('{_ATTACH_ALIAS}', '{inner}')"
    ).fetchall()


def _introspected(rows: list[tuple], default: str) -> list[dict]:
    tables: dict[str, list[dict]] = {}
    for table_schema, table_name, column_name, data_type, is_nullable, _pos in rows:
        schema = str(table_schema)
        if is_system_schema(schema):
            continue
        name = str(table_name) if schema.lower() == default else f"{schema}.{table_name}"
        tables.setdefault(name, []).append(
            {
                "name": str(column_name),
                "type": str(data_type),
                "nullable": str(is_nullable).upper() == "YES",
            }
        )
    return [{"name": name, "columns": cols} for name, cols in tables.items()]


# --- ETL runs (writable target + read-only role databases) ------------------

class EtlRunCancelled(Exception):
    """The run was stopped because its caller went away (client reload/disconnect)."""


class EtlRunHandle:
    """A live ETL run, so a caller whose request died can stop it.

    `asyncio.to_thread` CANNOT be cancelled: when the client goes away (a browser
    reload mid-run), the request coroutine is cancelled and the `await` returns,
    but the worker thread runs on — still holding the target ATTACHed. Every retry
    then hit "Unique file handle conflict: ... already attached by database
    'target'" until that thread finished, which for a vocabulary script copying
    millions of concept rows meant minutes. It looked permanent, and restarting the
    server "fixed" it only by killing the thread.

    `interrupt()` is safe from another thread and aborts the statement in progress,
    so the run unwinds through its own `finally` and releases the file.
    """

    __slots__ = ("_con", "_lock", "_cancelled", "_done")

    def __init__(self) -> None:
        self._con: duckdb.DuckDBPyConnection | None = None
        self._lock = threading.Lock()
        self._cancelled = False
        self._done = False

    def _bind(self, con: duckdb.DuckDBPyConnection) -> bool:
        """Attach the connection to this handle. False when already cancelled —
        the caller gave up before the connection existed, so don't start."""
        with self._lock:
            if self._cancelled:
                return False
            self._con = con
            return True

    def _finish(self) -> None:
        with self._lock:
            self._con = None
            self._done = True

    def cancel(self) -> None:
        """Abort the run. Safe to call from any thread, before or after the run
        starts, and more than once."""
        with self._lock:
            self._cancelled = True
            con = self._con if not self._done else None
        if con is not None:
            try:
                con.interrupt()
            except Exception:  # already finishing is fine
                pass

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def progress(self) -> float | None:
        """Percent of its data the statement in flight has read; None when not
        running or DuckDB cannot tell (see query_cancel.progress)."""
        with self._lock:
            con = self._con if not self._done else None
            if con is None:
                return None
            try:
                value = con.query_progress()
            except Exception:  # the statement finishing as we read is fine
                return None
        return value if value > 0 else None


def run_etl_sql(
    target_path: str,
    sql: str,
    roles: dict[str, dict] | None = None,
    mapping_data: dict[str, str] | None = None,
    handle: EtlRunHandle | None = None,
    on_statement: Callable[[int, int, str], None] | None = None,
) -> list[dict]:
    """Run an ETL script against a writable managed DuckDB file.

    Scripts address databases by role (`target.`, `source.`, `vocab.`). Each role
    is ATTACHed under its own name in ONE connection, so a statement may read one
    database and write another — `INSERT INTO target.person SELECT ... FROM
    source.patients` — which a per-source connection cannot express.

    Only the target is writable; the others attach READ_ONLY so a script cannot
    modify the data it is reading from.

    `roles` maps a role name to its inputs:
        {"source": {"kind": "file",    "path": "..."},
         "vocab":  {"kind": "parquet", "files": [(name, path), ...],
                    "known": [...]}}

    `mapping_data` maps a `mapping.<name>` export to its CSV text. Each is
    written to a temp file for the duration of the run and the matching
    `'mapping.<name>'` literal is rewritten to that path, so the script can
    read rows that are deliberately absent from the versioned SQL.

    `on_statement(index, total, sql)` reports progress as the script advances.
    The whole script runs on ONE connection, so session state (`SET VARIABLE`,
    temp tables) carries from one statement to the next; sending the statements
    as separate requests would give each its own connection and lose it.
    """
    # An in-memory hub, with every role ATTACHed onto it. Opening the target file
    # directly would name that database after the file and make it impossible to
    # also attach it as `target` (DuckDB refuses the same file twice).
    con = _open()
    # Registered before the first ATTACH: a cancel arriving in that window must
    # still be able to stop the run, or it would attach and hold the file anyway.
    if handle is not None and not handle._bind(con):
        con.close()
        raise EtlRunCancelled()
    with tempfile.TemporaryDirectory(prefix="linkr-mapping-") as tmp:
        try:
            con.execute(f"SET extension_directory = '{_sql_path(_ext_dir())}'")
            con.execute(f"ATTACH '{_sql_path(target_path)}' AS target")

            # Files already attached, by absolute path -> the database name holding
            # them. DuckDB refuses to attach one FILE twice however it is aliased,
            # so a role pointing at an already-attached file is aliased instead.
            attached: dict[str, str] = {_real_path(target_path): "target"}
            readable: list[str] = []
            for role, spec in (roles or {}).items():
                if role.lower() == "target":
                    continue
                same_as = _already_attached_as(spec, attached)
                if same_as is not None:
                    _alias_role(con, role, same_as)
                else:
                    _attach_role(con, role, spec)
                    if spec.get("kind") == "file":
                        attached.setdefault(_real_path(spec["path"]), role)
                readable.extend(_parquet_role_files(spec))

            sql = _resolve_mapping_refs(sql, mapping_data or {}, tmp)
            readable.extend(os.path.join(tmp, name) for name in os.listdir(tmp))

            # Checked on the FINAL sql, after mapping refs are resolved, so nothing
            # can be smuggled in through a `'mapping.<name>'` substitution.
            _reject_forbidden_statements(sql, _REGENERATE_FILL_HINT)
            _reject_copy_to_file(sql)
            _reject_stored_passthrough(con, list(attached.values()))
            if TARGET_CONCEPT_IDS_VIEW in sql.lower():
                _create_target_concept_ids_view(con)

            # Every legitimate attach is done: the script keeps the attached
            # databases, the parquet files its roles' views read and its mapping
            # CSVs — nothing else on the server's filesystem or network.
            _forbid_file_access(con, readable)
            _lock_down_user_sql(con)

            # Unqualified names must not silently fall back to another attached
            # database: keep the writable target first. The role schemas trail it,
            # so `source.patients` resolves without `patients` alone ever reaching
            # a read-only role.
            search_path = ",".join(["target", "memory", *_role_schema_path(con)])
            _reject_ambiguous_role_refs(sql, _ambiguous_role_tables(con), _shadowing_tables(con))

            # DuckDB's interrupt only stops the statement in flight: a cancel
            # landing during the setup above, or between two statements, would
            # otherwise be lost and the next statement run to its end.
            def before_statement(index: int, total: int, stmt: str) -> None:
                if on_statement is not None:
                    on_statement(index, total, stmt)
                if handle is not None and handle.cancelled:
                    raise duckdb.InterruptException("ETL run cancelled")

            return _run_statements(con, search_path, sql, on_statement=before_statement)
        except duckdb.InterruptException as e:
            # Only a cancel raises this — report it as such rather than as a SQL
            # error, so the caller does not surface "Interrupted!" to the user.
            if handle is not None and handle.cancelled:
                raise EtlRunCancelled() from e
            raise
        finally:
            if handle is not None:
                handle._finish()
            con.close()


# What the generated vocabulary fill script scans for the concepts the CDM uses
# (buildFillVocabularyScript). The `*_concept_id` columns differ per CDM version
# and per target, and a pipeline script may not build SQL from text, so the run
# builds the scan itself from the target's catalog.
TARGET_CONCEPT_IDS_VIEW = "linkr_target_concept_ids"


def _create_target_concept_ids_view(con: duckdb.DuckDBPyConnection) -> None:
    """`memory.main.linkr_target_concept_ids(table_name, concept_id)`: every value
    of every `*_concept_id` column of the target's tables and views, as BIGINT
    (TRY_CAST: a staging copy may hold them as text), as the catalog stands when
    the script starts. Names come from the catalog and are only ever quoted."""
    rows = con.execute(
        "SELECT schema_name, table_name, list(column_name ORDER BY column_index) "
        "FROM duckdb_columns() WHERE database_name = 'target' AND NOT internal "
        "AND ends_with(column_name, '_concept_id') "
        "GROUP BY schema_name, table_name ORDER BY schema_name, table_name"
    ).fetchall()
    scans = [
        f"SELECT '{_sql_path(table)}' AS table_name, "
        f"UNNEST([{', '.join(f'TRY_CAST({_quote_ident(c)} AS BIGINT)' for c in columns)}]) AS concept_id "
        f"FROM target.{_quote_ident(schema)}.{_quote_ident(table)}"
        for schema, table, columns in rows
    ]
    body = " UNION ALL ".join(scans) or "SELECT NULL::VARCHAR AS table_name, NULL::BIGINT AS concept_id WHERE false"
    con.execute(f"CREATE OR REPLACE VIEW memory.main.{TARGET_CONCEPT_IDS_VIEW} AS {body}")


# `'mapping.<name>'` inside a string literal — the only place it is meaningful.
# Mirrors MAPPING_REF in apps/web/src/lib/duckdb/mapping-source.ts.
_MAPPING_REF = re.compile(r"""(['"])mapping\.([a-z_][a-z0-9_]*)\1""", re.IGNORECASE)


def _resolve_mapping_refs(sql: str, data: dict[str, str], tmp_dir: str) -> str:
    """Write each referenced export to `tmp_dir` and point the SQL at it.

    An unknown export is left as written, so the error names the missing export
    rather than a path that means nothing."""
    written: dict[str, str] = {}

    def replace(match: re.Match[str]) -> str:
        name = match.group(2).lower()
        if name not in data:
            return match.group(0)
        path = written.get(name)
        if path is None:
            path = os.path.join(tmp_dir, f"{name}.csv")
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(data[name])
            written[name] = path
        escaped = path.replace("'", "''")
        return f"'{escaped}'"

    return _MAPPING_REF.sub(replace, sql)


def _real_path(path: str) -> str:
    """A file's identity for attach purposes.

    Resolved and case-folded: DuckDB compares open file handles, so a symlink, a
    relative path or a different casing on macOS/Windows all name the same file
    and would collide even though the strings differ."""
    return os.path.normcase(os.path.realpath(path))


def _already_attached_as(spec: dict, attached: dict[str, str]) -> str | None:
    """The database already holding this role's file, or None.

    Only `file` roles can collide: a parquet role attaches a fresh `:memory:`
    database, and an external one opens a network connection — neither is a local
    file handle."""
    if spec.get("kind") != "file":
        return None
    return attached.get(_real_path(spec["path"]))


def _role_schema_path(con: duckdb.DuckDBPyConnection) -> list[str]:
    """`catalog.schema` for every schema of the role databases that have more than
    `main`, `main` first.

    A source published as several schemas (MIMIC-IV's `hosp`/`icu`, eHOP's eleven
    Oracle schemas) would otherwise be unreachable through the two-part
    `source.<table>` that the shipped pipelines use everywhere: DuckDB resolves
    that form through the catalog search path, and a role's schemas were never on
    it. Qualifying only reaches `role.schema.table`, so without this a
    multi-schema source breaks ~24 references per pipeline.

    Once one schema of a catalog is on the path, DuckDB looks `role.table` up in
    that catalog's listed schemas ONLY, no longer in its `main`: `main` has to be
    listed too, or a table it holds stops resolving (`vocab.concept` failed as
    soon as the library carried a stray schema). A role with `main` alone stays
    off the path, where `role.table` already reads `main`. A name held by two
    schemas is refused before the run (`_reject_ambiguous_role_refs`), so the
    order never picks a table silently; it is fixed only to keep runs
    reproducible."""
    rows = con.execute(
        "SELECT DISTINCT catalog_name, schema_name FROM information_schema.schemata "
        "WHERE catalog_name NOT IN ('system', 'temp', 'memory', 'target') "
        "AND schema_name NOT IN ('information_schema', 'pg_catalog') "
        "ORDER BY catalog_name, schema_name <> 'main', schema_name"
    ).fetchall()
    schemas: dict[str, list[str]] = {}
    for cat, schema in rows:
        if not is_system_schema(str(schema)):
            schemas.setdefault(str(cat), []).append(str(schema))
    return [
        f'"{_require_ident(cat, "catalog name")}"."{_require_ident(schema, "schema name")}"'
        for cat, names in schemas.items()
        if names != ["main"]
        for schema in names
    ]


def _ambiguous_role_tables(con: duckdb.DuckDBPyConnection) -> dict[str, dict[str, list[str]]]:
    """Role -> table name -> its schemas, for each name two schemas of one role
    database hold. Lower-cased, as DuckDB matches names."""
    rows = con.execute(
        "SELECT lower(table_catalog), lower(table_name), "
        "list(DISTINCT table_schema ORDER BY table_schema) "
        "FROM information_schema.tables "
        "WHERE table_catalog NOT IN ('system', 'temp', 'memory', 'target') "
        "GROUP BY ALL HAVING count(DISTINCT table_schema) > 1"
    ).fetchall()
    out: dict[str, dict[str, list[str]]] = {}
    for cat, table, schemas in rows:
        out.setdefault(cat, {})[table] = list(schemas)
    return out


def _created_name_positions(texts: list[str]) -> list[int]:
    """Where `CREATE … TABLE|VIEW [x.]name` puts `name`, `texts` lower-cased."""
    out = []
    for i, text in enumerate(texts):
        if text in ("table", "view") and i > 0:
            j = i + 1
            while j < len(texts) and texts[j] in ("if", "not", "exists"):
                j += 1
            while j + 2 < len(texts) and texts[j + 1] == ".":
                j += 2
            if j < len(texts):
                out.append(j)
    return out


def _created_names(tokens: list[tuple[str, "duckdb.token_type"]]) -> set[str]:
    """Lower-cased names a statement creates: a bare reference to one in a LATER
    statement reads that, not a role."""
    texts = [text.strip('"').lower() for text, _ in tokens]
    return {texts[j] for j in _created_name_positions(texts)}


def _cte_names(tokens: list[tuple[str, "duckdb.token_type"]]) -> set[str]:
    """Lower-cased names a statement binds as a CTE (`name AS (`), which only that
    statement sees. `CREATE TABLE name AS (` binds nothing yet."""
    texts = [text.strip('"').lower() for text, _ in tokens]
    created = set(_created_name_positions(texts))
    return {
        texts[i - 1]
        for i, text in enumerate(texts)
        if text == "as" and i > 0 and i - 1 not in created
        and i + 1 < len(texts) and texts[i + 1] in ("(", "materialized")
    }


# Functions whose arguments use FROM as a separator, not as a table clause.
_FROM_ARGUMENT_FUNCTIONS = frozenset({"EXTRACT", "SUBSTRING", "TRIM", "OVERLAY", "POSITION"})


# Keywords that open a query rather than name a table, right after a `(`.
_SUBQUERY_STARTS = frozenset({"SELECT", "WITH", "VALUES", "FROM", "TABLE", "PIVOT", "UNPIVOT"})
# Keywords that end a FROM list at its own nesting level.
_FROM_LIST_ENDS = frozenset({
    "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT", "OFFSET", "QUALIFY", "WINDOW", "UNION",
    "EXCEPT", "INTERSECT", "JOIN", "ON", "USING", "RETURNING", "SET", "SELECT",
})


def _table_list_positions(texts: list[str], start: int) -> list[int]:
    """The table names of the FROM list opening at `start`: the first item, the
    item after each comma of the list, and the same inside `FROM (a, b)`. Commas
    nested deeper (function arguments, column aliases, subqueries) are not items."""
    inner = 1 if texts[start] == "(" and start + 1 < len(texts) and texts[start + 1] not in _SUBQUERY_STARTS else 0
    first = start + inner
    out = [first]
    depth = inner
    for j in range(first + 1, len(texts)):
        text = texts[j]
        if text == "(":
            depth += 1
        elif text == ")":
            depth -= 1
            if depth < 0:
                break
        elif depth == 0 and text in _FROM_LIST_ENDS:
            break
        elif text == "," and depth <= inner and j + 1 < len(texts):
            out.append(j + 1)
    return out


def _table_clause_positions(texts: list[str]) -> list[int]:
    """Indexes of the tokens naming a table in a FROM or JOIN clause — after the
    keyword, after each comma of a FROM list, inside `FROM (t)` — but not after
    `IS [NOT] DISTINCT FROM`, nor the FROM inside `EXTRACT(… FROM …)` and its
    kin."""
    out: set[int] = set()
    openers: list[str] = []
    for i, text in enumerate(texts):
        if i + 1 >= len(texts):
            break
        if text == "(":
            openers.append(texts[i - 1] if i > 0 else "")
        elif text == ")":
            if openers:
                openers.pop()
        elif text == "JOIN":
            out.add(i + 1)
        elif (
            text == "FROM"
            and not (i > 0 and texts[i - 1] == "DISTINCT")
            and not (openers and openers[-1] in _FROM_ARGUMENT_FUNCTIONS)
        ):
            out.update(_table_list_positions(texts, i + 1))
    return sorted(out)


def _shadowing_tables(con: duckdb.DuckDBPyConnection) -> frozenset[str]:
    """Lower-cased tables of the catalogs ahead of the roles on an ETL search path."""
    rows = con.execute(
        "SELECT DISTINCT lower(table_name) FROM information_schema.tables "
        "WHERE table_catalog IN ('target', 'memory') AND table_schema = 'main'"
    ).fetchall()
    return frozenset(name for (name,) in rows)


def _reject_ambiguous_role_refs(
    sql: str, ambiguous: dict[str, dict[str, list[str]]], shadowed: frozenset[str] = frozenset(),
) -> None:
    """Refuse a two-part `role.table` whose table two schemas of that role hold,
    and a bare `FROM|JOIN table` that two schemas of one role hold, unless a table
    of that name sits ahead of the roles on the search path (`shadowed`: the
    target's and memory's), an earlier statement creates it or a CTE of the
    statement binds it.

    The search path would resolve it to whichever schema comes first, reading one
    module's table where the author may have meant the other's. The script has to
    name the schema instead. Tokenized, so a literal or a comment never matches."""
    if not ambiguous:
        return
    names = (duckdb.token_type.identifier, duckdb.token_type.keyword)
    created = set(shadowed)
    for tokens in (_token_texts(stmt) for stmt in _split_statements(sql)):
        texts = [text for text, _ in tokens]
        defined = created | _cte_names(tokens)
        created |= _created_names(tokens)
        for i in _table_clause_positions(texts):
            if tokens[i][1] not in names:
                continue
            if i + 1 < len(tokens) and texts[i + 1] in (".", "("):
                continue
            table = texts[i].strip('"').lower()
            if table in defined:
                continue
            for role, tables in ambiguous.items():
                schemas = tables.get(table)
                if schemas:
                    options = " or ".join(f"{role}.{schema}.{table}" for schema in schemas)
                    raise ValueError(
                        f"{table} is ambiguous: {', '.join(schemas)} of {role} each hold a "
                        f"table {table}. Name the schema: {options}."
                    )
        for i in range(len(tokens) - 2):
            if tokens[i][1] not in names or tokens[i + 2][1] not in names:
                continue
            if texts[i + 1] != "." or (i > 0 and texts[i - 1] == "."):
                continue
            if i + 3 < len(tokens) and texts[i + 3] == ".":
                continue
            role = texts[i].strip('"').lower()
            table = texts[i + 2].strip('"').lower()
            schemas = ambiguous.get(role, {}).get(table)
            if schemas:
                options = " or ".join(f"{role}.{schema}.{table}" for schema in schemas)
                raise ValueError(
                    f"{role}.{table} is ambiguous: {', '.join(schemas)} each hold a "
                    f"table {table}. Name the schema: {options}."
                )


def _alias_role(con: duckdb.DuckDBPyConnection, role: str, target_db: str) -> None:
    """Make `role.` resolve to an already-attached database.

    A pipeline may legitimately point two roles at one database — reading and
    writing the same warehouse (`source` == `target`) is the normal shape for an
    in-place transform. DuckDB rejects the second ATTACH of that file with "Unique
    file handle conflict", which surfaced as an opaque Binder Error that no restart
    could fix, since the pipeline was misread as a stale lock.

    Aliasing rather than re-attaching: a real (empty, in-memory) database named
    after the role, holding a view per table. A schema of that name in `memory`
    would not resolve, because `role.table` is looked up as a schema of the target
    first — the same reasoning as the parquet branch below.

    The views are built from the tables present at attach time. A table the script
    CREATEs later is not visible through the alias, which is the honest limit: the
    alias is a read-only window onto the other role, and the script writes through
    `target`."""
    role = _require_ident(role, "role name")
    con.execute(f'ATTACH \':memory:\' AS "{role}"')
    rows = con.execute(
        "SELECT table_schema, table_name FROM information_schema.tables "
        "WHERE table_catalog = ?",
        [target_db],
    ).fetchall()
    for schema, table in rows:
        safe_schema = _require_ident(str(schema), "schema name")
        safe_table = _require_ident(str(table), "table name")
        # Mirror non-main schemas too, so `source.other.t` keeps working.
        if safe_schema != "main":
            con.execute(f'CREATE SCHEMA IF NOT EXISTS "{role}"."{safe_schema}"')
        con.execute(
            f'CREATE OR REPLACE VIEW "{role}"."{safe_schema}"."{safe_table}" AS '
            f'SELECT * FROM "{target_db}"."{safe_schema}"."{safe_table}"'
        )


def _parquet_role_files(spec: dict) -> list[str]:
    """The files a parquet role's views read lazily, which must stay readable once
    the run is cut off the filesystem. Empty for any other kind of role."""
    if spec.get("kind") != "parquet":
        return []
    groups = _group_parquet(spec.get("files") or [], spec.get("known") or [])
    return [p for paths in groups.values() for p in paths]


def _attach_role(con: duckdb.DuckDBPyConnection, role: str, spec: dict) -> None:
    """ATTACH one role database read-only under its role name.

    `role` comes from client `roles` keys and table names from uploaded Parquet
    filenames, so both are validated as identifiers before being quoted in, and
    every path goes through a single-quote escape."""
    role = _require_ident(role, "role name")
    kind = spec.get("kind")
    if kind == "parquet":
        # A Parquet folder is not a database: expose its tables as views in a
        # schema named after the role, which resolves `role.table` the same way.
        # Attach a real (empty, in-memory) database named after the role and put
        # the views in ITS main schema. A schema of the same name in `memory`
        # would not resolve: `role.table` is looked up as schema-of-target first.
        groups = _group_parquet(spec.get("files") or [], spec.get("known") or [])
        con.execute(f'ATTACH \':memory:\' AS "{role}"')
        for (schema, table), paths in groups.items():
            safe_table = _require_ident(table, "parquet table name")
            # A folder laid out per module keeps its schemas, so `source.hosp.t`
            # works and two modules can hold the same table name. Without one the
            # view lands in main, where `source.t` has always found it.
            safe_schema = "main" if schema is None else _require_ident(schema, "schema name")
            if safe_schema != "main":
                con.execute(f'CREATE SCHEMA IF NOT EXISTS "{role}"."{safe_schema}"')
            con.execute(
                f'CREATE OR REPLACE VIEW "{role}"."{safe_schema}"."{safe_table}" '
                f"AS SELECT * FROM {_reader(paths)}"
            )
        return
    if kind == "file":
        path = _sql_path(spec["path"])
        if spec.get("engine") == "sqlite":
            _load_sqlite(con)
            con.execute(f"ATTACH '{path}' AS \"{role}\" (TYPE sqlite, READ_ONLY)")
        else:
            con.execute(f"ATTACH '{path}' AS \"{role}\" (READ_ONLY)")
        return
    if kind == "external":
        spec_engine = _engine_spec(spec["config"])
        _install(con, spec_engine["extension"])
        _attach_external(con, role, spec["config"], spec.get("password"))
        return
    raise ValueError(f"cannot attach role {role!r}: unknown kind {kind!r}")
