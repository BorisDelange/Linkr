import re
from functools import cached_property
from pathlib import Path

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings

# apps/api/.env — resolved absolutely so it loads regardless of the working
# directory uvicorn is launched from (config.py lives at apps/api/app/config.py).
_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"

DUCKDB_MEMORY_LIMIT_RE = re.compile(r"\d+(\.\d+)?\s*[KMGT]i?B", re.IGNORECASE)


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # App
    app_name: str = "Linkr"
    app_version: str = "2.0.0-dev"
    debug: bool = False
    app_mode: str = "full"  # full, dashboard, viewer

    # Database — leave unset to default to a SQLite file inside data_dir
    # (so the database and binary blobs live together in one dedicated folder).
    database_url: str | None = None

    # Auth
    secret_key: str = "dev-secret-change-in-production"
    # Asked by the setup page before it creates the first administrator. Empty: not
    # asked, and whoever reaches that page first creates it (core/setup_token).
    setup_token: str = ""
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24  # 24 hours
    refresh_token_expire_days: int = 30
    # Lifetime of the token injected into a kernel/terminal for the R/Python client
    # libraries. Short by design: it sits in an environment variable that any code
    # the user runs in that project can read, so it should outlive a working session
    # and no more. A kernel outliving it re-mints on the next run.
    kernel_token_expire_minutes: int = 12 * 60
    # Where the R/Python client libraries reach this API from inside a kernel. The
    # kernel runs ON the server, so the loopback default holds for every normal
    # deployment (including Docker, where API and kernels share a container); set
    # it only when kernels run somewhere the API is not on localhost.
    kernel_api_url: str = "http://127.0.0.1:8000"
    # Key sealing secrets at rest (DB passwords, git tokens) — see core/crypto.py.
    # Unset: generated once into data_dir/secret.key. Old keys stay readable.
    encryption_key: str | None = None
    encryption_old_keys: str = ""
    auth_provider: str = "local"  # local, ldap, oidc, saml (only local implemented)
    # Shortest password a local account may set (setup, user admin, own change).
    # At least 8, the floor NIST SP 800-63B sets even behind a second factor.
    password_min_length: int = Field(12, ge=8)
    # Sign-in by a header the front proxy sets (e.g. the SPE's two-factor gateway):
    # the header NAMES an existing Linkr user, and is believed only on a request
    # whose peer address is one of trusted_proxies (IPs or CIDRs) AND which
    # carries trusted_proxy_secret in X-Linkr-Proxy-Secret (≥ 32 characters; the
    # peer check alone is void behind the image's nginx, which kernels can reach
    # too). All three must be set; a header without the other two refuses to
    # boot. The proxy must overwrite both headers on every request.
    trusted_header: str = ""
    trusted_proxies: str = ""
    trusted_proxy_secret: str = ""

    # CORS — comma-separated string in env; exposed as a list via cors_origin_list.
    cors_origins: str = "http://localhost:3000"

    # Uploads — hard cap on a single assembled upload (raw files, DB imports).
    # Guards the blob store's disk against an authenticated user filling it.
    max_upload_mb: int = 2048  # 2 GB
    # Largest body of a route that reads its whole body (a JSON model), checked
    # before anything buffers it, so before authentication. Uploads stream past this.
    max_json_body_mb: int = 64
    # Free space an upload must leave on the volume of `data_dir`, which holds the
    # access log, the sealing key and, in the shipped compose, the app database.
    # 0: off, so that an upgrade does not refuse uploads on a small disk.
    upload_free_space_reserve_mb: int = 0
    # Per user: what they have in open upload sessions plus what they uploaded that
    # is still in the blob store. 0: off.
    upload_quota_mb: int = 0
    # Bounds on an entity's export tree once decompressed: on disk (status, diff,
    # commit) and held in memory (three-way pull, merged tree, repository clone).
    # The one in memory sits high enough for the repositories with LFS data that
    # cloned and pulled before it existed: it stops a runaway archive, not a repo.
    max_export_tree_mb: int = 10240
    max_export_tree_memory_mb: int = 4096
    # Bound on an .xlsx once decompressed. The Excel reader loads the shared strings
    # part whole, at about 3.5x its size, so that part gets an eighth of this.
    max_excel_inflated_mb: int = 4096
    # Bound on the vocabulary zips extracted beside the libraries (between an
    # inspect and its import), all of them together. A full ATHENA export
    # expands to about 10 GB.
    max_vocabulary_extraction_mb: int = 30720

    # Code execution
    enable_code_execution: bool = True
    # Cap on a user's concurrent live server processes (R/Python kernels + PTY
    # shells). Renamed from MAX_SESSIONS_PER_USER (still read as a fallback so
    # existing deployments' env vars keep working) once "session" stopped meaning
    # the interpreter — a session is now a namespace over an environment.
    max_kernels_per_user: int = Field(
        default=5,
        validation_alias=AliasChoices("max_kernels_per_user", "max_sessions_per_user"),
    )
    session_timeout_minutes: int = 60
    # Hard wall-clock limit for a single server-side R/Python run (subprocess).
    execution_timeout_seconds: int = 120
    # Dashboard widgets run as ephemeral, isolated processes so they execute in
    # parallel (never sharing one serialised kernel). To keep the interpreter +
    # heavy-import startup off the critical path, a small pool of pre-warmed
    # processes is kept ready per (language, project, interpreter); `pool_size` is
    # how many stay warm, `max_concurrency` caps simultaneous ephemeral runs so a
    # dashboard with many widgets doesn't spawn an unbounded number at once.
    widget_pool_size: int = 2
    widget_max_concurrency: int = 8

    # Web apps started from the IDE (Shiny, Streamlit, Dash…; services/execution/
    # web_apps.py). Each is a long-lived process listening on 127.0.0.1, reached
    # only through the API's own proxy, so no port is ever opened to the network.
    # Counted apart from the kernels: an app must not cost the user a console.
    enable_web_apps: bool = True
    app_port_range: str = "8700-8799"
    max_apps_per_user: int = 2
    # Measured from the last request the proxy forwarded, not from the last run.
    app_idle_timeout_minutes: int = 60
    # R + Shiny can take tens of seconds to boot on a small SPE machine.
    app_start_timeout_seconds: int = 120

    # Managed environments (uv for Python; renv for R lands with step 5). The uv
    # binary and PyPI index stay configurable so a future internal mirror is a
    # config change, not a re-architecture (see ide-environments-plan §1). The
    # package cache is Linkr-wide: one copy of each (package, version) shared by
    # every project's venv, under data_dir/.cache/uv (uv hardlinks from it).
    uv_bin: str = "uv"
    pip_index_url: str = "https://pypi.org/simple"
    # Embeddings runtime (services/suggestions/runtime.py), installed on demand.
    # `auto`: uv picks the torch build for the machine (CUDA with an NVIDIA
    # driver, CPU otherwise) from download.pytorch.org; empty: torch comes from
    # pip_index_url like any package (a mirror that only proxies PyPI). Or name
    # one: `cpu`, `cu126`…
    embeddings_torch_backend: str = "auto"
    # Hugging Face Hub mirror models are downloaded from; empty = the Hub itself.
    hf_endpoint: str = ""
    # R managed environments (renv). Rscript binary + package repo stay configurable
    # (default p3m: public, Docker-independent, ships binaries so Linux servers don't
    # compile from source). renv's cache is pointed at the Linkr-wide store so a
    # version installed for one project is reused by the next.
    rscript_bin: str = "Rscript"
    r_repos: str = "https://packagemanager.posit.co/cran/latest"
    # The R library holding library(linkr)'s dependencies (DBI, duckdb, jsonlite).
    # Empty: data_dir/.cache/client-r-lib, filled on first use. The Docker image
    # names the one it ships built, so no instance compiles duckdb.
    client_r_lib: str = ""
    # Bounded in-process executor for long jobs (env builds): how many run at once
    # before the rest queue. Keeps a burst from exhausting the single uvicorn
    # worker. A real queue (celery/RQ) is only needed if load outgrows this.
    max_build_concurrency: int = 2
    # Hard wall-clock limit for a single env build (uv sync / renv restore). A hung
    # build otherwise holds a max_build_concurrency slot forever, wedging all builds.
    build_timeout_seconds: int = 1800
    # Hard wall-clock limit for a run-as-job (batch script). The per-readline
    # execution timeout does NOT bound total runtime — a script that prints faster
    # than that resets the deadline every line and runs forever, pinning a
    # max_build_concurrency slot (shared with env builds) until it's manually killed.
    job_timeout_seconds: int = 1800
    # Wall-clock limit of a query its user waits for (`/query`, the concept list):
    # past it the query is interrupted and its lane slot, thread and connection
    # freed. 0: no limit. Query jobs and ETL runs are not bound by it.
    query_timeout_seconds: int = 900
    # The same for a query that goes on as a job of the jobs panel once its user
    # stops waiting (a cohort freeze, a dataset from a query). 0: no limit.
    background_query_timeout_seconds: int = 0
    # Heavy queries run as jobs (a data catalog's counts…): how many at once. Each
    # opens its own DuckDB, which sizes its memory on the whole container, so two
    # big ones together can get the container killed. Own queue: never waits on,
    # nor holds up, an env build.
    max_heavy_queries: int = 1
    # Every query a database is sent is a job (kind "sql_query"): kept this many
    # hours once finished, then dropped by storage_gc's loop (and at startup).
    query_log_hours: int = 24
    # What a finished script, pipeline or derivation job printed or returned may
    # hold rows: emptied this long after it ended (its row stays, with its code).
    job_output_hours: int = 168
    # Memory one DuckDB instance opened by db_connect._open (a query, a unit, a
    # materialization over a database) may use before spilling to disk, e.g.
    # "3GB". Per instance, not in total: two heavy queries at once may each take
    # it. Empty: 60 % of the container's memory. DuckDB's own default (80 %)
    # leaves too little for the API itself, and the container is killed.
    duckdb_memory_limit: str = ""

    @field_validator("duckdb_memory_limit")
    @classmethod
    def _memory_limit_is_a_size(cls, value: str) -> str:
        if value.strip() and not DUCKDB_MEMORY_LIMIT_RE.fullmatch(value.strip()):
            raise ValueError(f"LINKR_DUCKDB_MEMORY_LIMIT must be a size such as 3GB or 512MiB, not {value!r}")
        return value.strip()

    # Data
    data_dir: str = "~/.linkr"

    # Server file-browser (project Folders settings): comma-separated absolute
    # roots the browser may traverse when picking an ide_path/datasets_path. Empty
    # = the whole filesystem (confinement is the deployment's job — mount only what
    # the server should reach, like RStudio Server). Set e.g.
    # LINKR_FS_BROWSE_ROOTS="/home,/data" to restrict. A multi-user deployment
    # should: with empty roots, any `databases:write` holder can also CREATE a
    # .duckdb anywhere the server process can write (Create from schema, Location).
    fs_browse_roots: str = ""

    # Hosts external databases may be reached at: comma-separated names, IPs or
    # CIDRs (e.g. "datamart.chu.local,10.20.0.0/16"). A name not listed passes
    # when every address it resolves to is in a listed network. Empty = any host,
    # so anyone with databases:write can make the server connect anywhere; an
    # SPE deployment should set it to the datamart's hosts.
    db_allowed_hosts: str = ""

    # Git hosts a remote may sit on although they resolve to a private or loopback
    # address (the remote-URL guard refuses those, against SSRF): comma-separated
    # `host` or `host:port`, e.g. "gitlab.chu.local,localhost:8929". A listed host
    # may also be reached over plain http://. Empty = none — a hospital's internal
    # GitLab must be listed here to be usable.
    git_allowed_hosts: str = ""
    # Development only: accept a local path or file:// as a git remote, so the
    # versioning flows can be tried against a bare repository on this machine.
    # Never in a deployment — the server would clone (and hand back) its own disk.
    git_allow_local_remotes: bool = False

    # Server-side query engine: how long a warm DuckDB connection to a data
    # source is kept alive between queries before it is closed for inactivity.
    pool_ttl_seconds: int = 300

    # Small-count threshold of what leaves the instance in a mapping project's
    # source-concepts.csv (services/export_masking.py): a count under it becomes
    # "<k", a profile under it is withheld. 1 disables the masking.
    export_min_count: int = 11

    # Access log (core/audit.py): how long its entries are kept. At least 1: 0
    # would delete the whole log at the next compaction.
    audit_retention_days: int = Field(365, ge=1)

    model_config = {"env_prefix": "LINKR_", "env_file": str(_ENV_FILE)}

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @cached_property
    def data_path(self) -> Path:
        """Resolved data directory; created on first access (not at import)."""
        path = Path(self.data_dir).expanduser().resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def resolved_database_url(self) -> str:
        """The database URL to actually connect to.

        Uses LINKR_DATABASE_URL when set; otherwise a SQLite file inside
        data_dir so the database sits alongside the binary blobs.
        """
        if self.database_url:
            return self.database_url
        return f"sqlite+aiosqlite:///{self.data_path / 'linkr.db'}"


settings = Settings()
