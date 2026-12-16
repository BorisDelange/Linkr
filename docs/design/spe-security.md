# Security inside a secure processing environment

Linkr runs inside a project's secure processing environment (SPE), one instance per
SPE, next to a global instance that holds no patient data — the frame is
[../deployment-context.md](../deployment-context.md). This document says what Linkr
guarantees in that frame, how, and why some protections were deliberately left out.
It came out of an audit of 2026-09-30, which used the CNIL framework for health data
warehouses (délibération n° 2021-118) as its checklist; the guarantees themselves are not
specific to one country.

The user-facing side lives on the website: *Deploying in an SPE*
(`administration/spe-checklist`), *Database passwords*
(`administration/database-passwords`), *Configuration*, *Authentication and permissions*.

Paths are relative to `apps/api/app/` unless stated.

## The split with the SPE

The SPE provides, and Linkr does not: two-factor authentication and control of who
enters, network isolation, disk encryption, pseudonymisation and datamart extraction,
approval of every file that leaves, log collection (SIEM), TLS and HSTS, package mirrors.

Linkr guarantees three things the SPE cannot see from outside:

1. **No escalation inside an instance** — a user gets the rights their roles give, and
   no way around them through the server.
2. **Traceability** of what happens in Linkr: who read which data, ran which code,
   downloaded or exported which file.
3. **Nothing patient-level towards the global instance** in what is meant to travel
   there.

## 1. No escalation inside an instance

**Every project belongs to a workspace.** `projects.workspace_id` is NOT NULL and
`ProjectCreate.workspace_id` required; a project's rights come from its workspace and
project roles (`core/permissions.py`), with no fallback. Moving a project checks
`projects:write` in both the source and the destination workspace (`routes/projects.py`,
`update_project`, `_check_target_workspace`): a project-level role alone cannot take a
project out of its workspace.
Migration `d3e4f5a6b7c8` gave every former unassigned project a personal workspace of
its owner. Why: an unassigned project used to make *any* user its owner, and owner
carries `ide:execute` — the entry point to everything below.

**Code runs with an allowlisted environment.** Kernels, the PTY terminal and the package
provisioners start from `services/execution/child_env.py`: a fixed list of names and
prefixes (locale, paths, runtime variables), plus proxy and `UV_`/`PIP_` settings for
installers only. `LINKR_SECRET_KEY`, `LINKR_ENCRYPTION_KEY`, `LINKR_ENCRYPTION_OLD_KEYS`
and `LINKR_DATABASE_URL` are named in `SECRET_NAMES` so that no later widening of the
list lets them through. Why an allowlist rather than a denylist: the API's environment
holds whatever the deployer put there, and code a user wrote must see none of it.

**The server never runs as root.** The image creates a `linkr` user; the entrypoint
(`docker/api-entrypoint.sh`) hands the data directory to it and re-executes itself with
`setpriv` before migrations and uvicorn. Data lives in `/var/lib/linkr`. The API port is
published on `127.0.0.1` only, so the way in is the front proxy.

**What code can still reach.** At startup the API makes itself non-dumpable
(`core/hardening.py`, `prctl(PR_SET_DUMPABLE, 0)` on Linux, a logged no-op elsewhere), so
a same-user kernel can neither read `/proc/<api pid>/environ` — where `LINKR_SECRET_KEY`,
`LINKR_ENCRYPTION_KEY` and the trusted-proxy secret live — nor attach a debugger to it;
kernels reset the flag on exec and are unaffected. The files are another matter: a
kernel runs as the same system user as the server, so it can read `data_dir` —
`secret.key`, `linkr.db`, the access log files. This is accepted:
inside a per-project SPE, everyone with `ide:execute` is a project member already
authorised on the same data, and the remaining risk is traceability within the team
(using a colleague's saved database password, rewriting Linkr's local log copy — the
stdout copy the SIEM collects is out of reach). The docs state it as
"`ide:execute` means: trusted with the instance". Running kernels under their own system
identity is parked (see *Not built*).

**Stored code that starts on its own waits for its reader.** That trust covers code a
user chose to run, not code the app starts because a page opened: dashboard widgets,
dataset analyses, patient-board and user plugins. `POST /execute` and `/execute/run-as-job`
with any purpose but `ide` refuse (428 `code_acceptance_required`) a text the calling user
has not accepted (`services/code_acceptance_service.py`, `code_acceptances`: user + SHA-256
of the code), whoever stored it and by whatever route: an edit, a pull and an import are all
a new text. Accepting takes a session token (`get_session_user`), never an API key or a
kernel token, since neither means a person read it. The client shows the code in a dialog
on that refusal (`CodeAcceptancePromptHost`). What varies per run travels as values
(`contextVars`), outside the accepted text. The client still chooses the purpose, so this
protects a user from stored content, not from their own modified client, which `ide:execute`
lets run anything anyway. Client-only (WASM) deployments have no such gate: code runs in the
visitor's browser and no server holds a kernel or a secret.

A project environment's spec is stored code too: building it runs the package code it names.
A run of any purpose, a terminal or a web app that would first build it
(`environments.ensure_ready`) is refused (428 `environment_acceptance_required` with the text,
an error message on a terminal) until the running user has accepted `environments.spec_text`:
every spec file and the install options, headed by the project, since a relative path in a
spec names that project's files. Building it oneself or changing its packages, both behind
`ide:execute`, records that acceptance. An environment already built asks nothing.

**A tree does not set trust-bearing workspace settings.** `workspaceFromManifest` lists what
a workspace manifest may say; package index, default packages, git remote, push policy and
the local key are out. Landing on an existing workspace by lineage asks first
(`workspaceLanding`, used by the ZIP/git import page and by catalog install).

## 2. Outbound connections

**External databases: an allowlist of hosts.** Every external DSN is built by
`db_connect._dsn`, which checks `LINKR_DB_ALLOWED_HOSTS`
(`services/data/db_host_guard.py`: names, IPs, CIDRs, libpq host lists and socket paths).
`POST /data-sources/test-connection` needs `databases:write` in the workspace it names
and answers "Connection failed"; so do `/retest`, `/schema` and `/flight` of a stored
external source (a managed or uploaded file keeps its message, which names only its own
file), `PUT /my-login` (for both purposes, worded as a login to check), and every route
whose ATTACH fails: the failure is raised as `db_connect.ConnectionFailed`, which reads
as that reference wherever it surfaces (a query, a query job, a cohort freeze, a dataset
from a query), while the caller's own SQL errors and Linkr's refusals (a host not
allowed, a login that is not read-only) keep their text. Only an instance admin gets the
driver's text in the reply, on the routes that pass it through
`routes/data_sources._connection_error`; for everyone else it goes to the server log and
the access log's error column, and the reply quotes the request's reference to find it
there. The password the postgres/mysql extensions
quote back in that text is redacted where the ATTACH raises it (`db_connect.attach_dsn`,
`core/redact.py`), and again by `audit.bind`. Why an
allowlist and not a block of private addresses: in an SPE the datamart *is* on a
private address; what must be prevented is reaching the rest of the warehouse's
network. Empty means unrestricted, so the SPE checklist sets it.

**Git: network remotes only.** `git_service._require_network_remote` accepts https,
`ssh://` and `user@host:path`, never a local path, `file://` or a host starting with
`-`; `_git_env` sets `GIT_ALLOW_PROTOCOL=https:ssh` and `http.followRedirects=false` (the
http(s) host check runs at DNS time, a redirect would bypass it). Clone and
verify-remote need a write permission in the workspace they name, or global
`workspaces:write`. Why: a server-side clone came back as a ZIP, so a local path read the
server's own disk. ssh remotes are not checked against internal addresses, because an
institution's internal GitLab over ssh is a normal setup; their failures answer a generic
message, ssh's own text (which hosts and ports answer) going to the server log
(`git_service._failure`). An https remote is tried as written, then with `.git` when the
host redirects or answers not found (`_url_candidates`).

The http(s) host check resolves the name once, and git resolves it again: a DNS answer
that changes in between (rebinding) could still reach an internal address, and the same
holds for `db_host_guard` and external databases. Accepted: pinning the resolved address
(libpq `hostaddr`, a git `--resolve`-style override) is not built, since inside an SPE
the resolver is the institution's and the allowlist (`LINKR_DB_ALLOWED_HOSTS`) names
hosts the deployer chose.

**Package indexes: chosen by the instance or the workspace.** A plain-http index or a
`trustedHost` (TLS checks off) may be set in the server and workspace layers; a
project's `options.json` may use plain http only for a host one of those layers itself
reaches over http, and `trustedHost` only as one of them set it — never to downgrade a
mirror they reach over https (`services/execution/env_options.py`, `_confine_override`). Once the
deployment names its own mirror (`LINKR_PIP_INDEX_URL` / `LINKR_R_REPOS` changed from the
public default), a project's index stays on the hosts the server and workspace layers use,
over https too, and every package installed comes from that mirror: an R install, update or
build refuses, naming each package, a `renv.lock` record or requested package that renv
would fetch from anywhere else (`renv_provisioner._require_mirror_sources`; a Bioconductor
record included, since the R mirror setting is a single CRAN-type repository), and restores
from a copy of `renv.lock` reduced to each record's repository fields, since renv also fetches
a record from a git URL or a local path it carries (`_mirror_lockfile`). A Python build
installs the dependencies, never the environment itself (`uv sync --no-install-project`); under
a mirror it refuses a manifest that would build the environment as a package
(`[build-system]`, dynamic dependencies, `tool.uv.package`) and a lock source on the server's
own files (`uv_provisioner._require_mirror_sources`). Why: the project file travels with git, so it must not be able to point
installs at a host of its author's choosing. Resolving, installing or building packages
runs their code on the server, so those routes take `ide:execute` on top of `ide:write`;
`ide:write` alone edits the spec and the options.

## 3. Database passwords and agents

Each user reaches an external database with their own account, remembered (AES-GCM,
sealed to the user and to the database's address) or session-only; changing a
database's address drops every account on it. The threat model is the website page
*Database passwords*.

The IDE's client libraries (`linkr_connect()`) obtain the user's password through a
**kernel token** minted when the kernel starts. Two rules keep it away from agents:

- **The token says how its kernel was started.** `create_kernel_token(..., via=…)`
  records the auth path of the spawning request (`web`, `api_key`), and
  `get_kernel_user` (`core/deps.py`) accepts only `via == "web"`. A kernel an API key
  started gets no password.
- **An agent cannot run code in a kernel the IDE started.** A kernel remembers its
  `spawned_via`, and `KernelManager.get` raises `KernelSessionForeign` (409) when a
  non-web request reaches a web-started kernel — so do `restart`, `interrupt` and
  `shutdown_session`, or an agent could kill the IDE's kernel and respawn it under its
  own token for the IDE to keep using (`web` and `kernel` count as web: a
  non-web kernel token is refused at auth anyway). The MCP's `run_code` / `run_script`
  default to a session of their own, `agent` (`packages/linkr-mcp/src/live/shared.ts`,
  `AGENT_SESSION`). The other direction stays open: the IDE may open what an agent
  started, whose token holds no password.

What these two rules hold against: an agent fetching a decrypted password **through the
API**. They do not hold against agent code that sets out to find one: its kernel runs as
the API's system user, reads `data_dir/secret.key` and `linkr.db` like any kernel (§1),
and can unseal every saved database password from them. Only kernels under a separate
system identity would close that (*Not built*); until then, an agent given
`ide:execute` is trusted with the instance like any other holder of it.

An agent queries databases with `run_sql`, which the server runs without exposing a
password. A server-side query proxy for code was not built: it would remove the native
DBI / dbplyr handles from user code, for a need nobody has yet.

## 4. Access log

`core/audit.py` writes one line per meaningful request (`_worth_logging`: a bound
action, a refusal, or a mutation with a known actor), to standard output for the SIEM
and to daily files in `data_dir/audit/`, compacted per month and chained by hash.
Actions bound at the choke points: `login` and `login_failed` (attempted username in
`detail`), `logout`, `password_change` / `password_change_failed`, `download` (dataset raw file,
database file blob, mapping-project source file and scores file, a file pulled from a
mapping project's remote, README and wiki attachments, a server-side git clone — its URL
without credentials —, with size), `export` (project,
workspace, mapping-project ZIPs, settings, with size), `preview` (dataset rows with
`row_count`, distinct values, a built-in render of a dataset with its kind), plus queries
and code runs. Downloads and exports carry author and size because that is what the SPE's
export checkpoint matches against the files submitted to it.

Code runs are logged whatever carries them: `/execute`, jobs, web app starts (file and
command), and over the terminal WebSocket one `run_code` line per run, written before it
starts, each `sql_query()` on its own line. `/execute` and jobs write two lines: a
`run_code_start` before the code runs, so a run that takes the API down still leaves its
trace, and `run_code` with the outcome. A Bash terminal logs `terminal_open` and
`terminal_close` only: what is typed into a shell is not logged, since it includes what
the shell does not echo.

When the local file cannot be written (full volume), the line still reaches stdout, marked
`local_log: failed` and outside the chain, and the request is still answered: the log fails
open. The next line that fits is preceded by an `audit_gap` line counting those the file
missed, so the chain verifies and says what it lacks; a restart in between loses that count,
not the lines on stdout. A damaged tail is moved to `*.quarantine` at recovery, noted by an
`audit_tail_set_aside` line, and goes with the retention.

Retention is `LINKR_AUDIT_RETENTION_DAYS`, 365 by default, at least 1 (0 would empty the
log at the next compaction). No other bound and no warning: the right duration is each
institution's rule.

Queries a browser runs on data it already holds (a blob pulled to DuckDB-WASM) cannot be
logged server-side; the blob download itself is.

## 5. What travels to the global instance

A mapping project is what goes up from an SPE. Every exit — ZIP, workspace export, git
push, the Export tab's CSV, the Usagi CSV, `mappings.json` — goes through one masking
pass, `services/export_masking.py` and its byte-identical twin
`apps/web/src/lib/concept-mapping/export-masking.ts`, held together by a shared fixture
(`__fixtures__/export-masking/`). With k the threshold:

- a count cell in 1..k-1 becomes `<k`;
- a concept's profile under k patients or records is withheld, and so is a profile
  cell that is not a JSON object (`NaN`, single quotes) or that nests deeper than
  20 levels (`MAX_PROFILE_DEPTH`: Python's parser gives up near a thousand levels
  where `JSON.parse` does not, so both sides stop at the same depth);
- a profile leaves only over a total known to reach k: a count cell of its row,
  or its own `patients_count`/`rows_count`, must read as a plain non-negative
  integer of at least k. A missing total, `"2e0"`, `-1` or an `n/a`/empty count
  cell is no total, so the profile is withheld (fail closed) — otherwise the
  mean, median and quartiles of one patient would leave;
- a numeric block, and the histogram of the same values, leave only when
  `numeric_data.numeric_patients_count` reads as at least k (and `numeric_count`,
  when given): a concept can reach k with its values held by one patient. A profile
  without that count (shipped in a file, or computed before the field existed)
  loses its numeric block until it is recomputed in the app. A block that is not
  an object is withheld, and so is a `missing_rate` that gives back a count of
  records under k or that cannot be read over a known total;
- only the fields a rule below judges may leave (`PROFILE_FIELDS` and its neighbours in
  `export_masking.py`): anything else in a profile, at its top, in a block or in a cell,
  stays behind whatever its name. A `masked_k` stamp is believed only over a profile
  holding nothing a pass removes, and then only to skip the regrid and the edge trim;
- other profiles lose their extremes (`min`, `max`, `range`, per-patient min/max,
  `temporal_distribution.start_date`/`end_date`) and `p1`/`p5`/`p95`/`p99` under
  100 values;
- a histogram bin, category, ward or year stays only with a readable `count`
  (records) of at least k and, when it carries one, a `patients_count` of at
  least k. A percentage alone is not enough: wards are shares of the records that
  have a ward, years of those that have a date, categories of the kept
  categories — not of `rows_count` — so the count it implies is unknown, and such
  an entry is dropped;
- secondary suppression: when the records a list dropped total under k, the
  smallest kept entries go too, or the section's total minus the rest would give
  them back (an entry dropped without a count weighs 0, so the next one goes);
- histograms are moved onto a round grid (width m × 10^e, edges its multiples):
  profiles built before the profiler used that grid anchored their bins on the
  minimum, so the first and last centres gave the extremes back. The first and
  last bins of the grid then go, since each still holds an extreme within one
  bin width;
- a cell's `patients_count` only decides whether it stays: the exported cell
  keeps `count` and drops it;
- a mapping's `sourceFrequency` under k becomes null (the field is a number);
- every column is judged, not only those holding a role. The concept's own columns
  (code, name, vocabulary… named by the mapping or by their usual header) stay. In
  any other, a column named after a value of the data (sample, min, first, mean…)
  is emptied; a count cell (of a role, or of a column named as a count) under k or
  that is no plain number becomes `<k` and withholds the row's profiles; a cell
  holding JSON is masked as a profile or emptied; any other number under k, or text
  starting as a number, becomes `<k`; other text stays only in a column the project
  chose (`extraColumns`) and never on a row under k.

Profiles the app computes (`concept-profile.ts`) give every histogram bin,
category, year and ward its `count` and `patients_count`. Profiles shipped in a
file source, or computed before these fields existed, have percentages only on
wards and years — those sections then leave empty — and no per-cell patients:
their bins and categories are judged on records alone, so a cell of k records or
more held by fewer than k patients can still leave. Recomputing the profiles in
the app removes that gap. Distinct patients do not add up across cells, so
secondary suppression weighs records only: the total minus the kept cells gives
the records of the dropped ones (at least k), not how many patients hold them.

Quartiles (p5/p95 too from 100 values), mean, median and the shape of the distribution stay:
enough to compare two sites, not enough to find a patient. The source file inside
the instance is untouched, and duplicating a mapping project inside the instance
copies it unmasked. A source file that is neither UTF-8 nor Windows-1252 text (a
leading BOM is dropped) nor readable Parquet, or that the CSV reader refuses,
stops the export, and so does a file not read row for row as the app reads it (an
unbalanced quote, a row of another width, lines to skip that it does not have; both
sides read every line ending alike, the browser with a reader written to refuse
what the server's strict csv module refuses): it is never shipped as it is (the server raises the csv
module's 128 KiB field limit, process-wide, so a large profile cell is read and
masked). k is `LINKR_EXPORT_MIN_COUNT` (default 11, ≤ 1 masks nothing); the front
reads it from `/setup/status`, so exports built in the browser mask like the
server's, and client-only mode uses 11. Both sides write the same bytes because a
client-only and a server user pushing the same repo must not fight over the file —
hence `_js_json` on the Python side, which formats numbers as `JSON.stringify` does,
and a plain-decimal count parser on both.

A repository pushed before these rules keeps the earlier `source-concepts.csv` in
its history; masking applies to what is pushed from now on.

Quality rule sets and SQL collections export definitions only: a file of an entity leaves
only when it is known as code or a document, or when its path is marked for versioning,
in a ZIP as in a push (`isDataExtension`, `_is_data_ext`), and a README attachment only
when it is an image or a PDF. The duplicate of a project is built with both kept, and
stays on the instance. The wiki is free text
that Linkr cannot check; the checklist says to read it before it leaves. Projects and
workspaces with their data files hold patient data and do not go to the global instance.

## 6. Accounts and sign-in

**Behind the SPE's front door.** Linkr has no MFA, no lockout on `/auth/login`, stateless
JWTs (access 24 h, refresh 30 d, revoked only by a password change), tokens in `localStorage`, no idle
timeout in the UI. Each of these is covered by the SPE's two-factor entry, and the
checklist says so; building them inside Linkr would duplicate what the SPE already does.

**Password change.** `POST /auth/change-password` (session only, local provider only)
requires the current password; the new one must pass `password_policy_error` (≥ 12
characters, not the username) and differ from the current one. The same policy applies
to the first admin (`/setup/initialize`) and to passwords an admin sets
(`user_service.create` / `update`). Setting a password stamps `users.password_changed_at`,
and every session token (access, refresh, WebSocket) issued before it is refused
(`security.predates_password_change`): refresh rotation would otherwise keep a stolen
session alive for ever. A session token carries the password state of the row it was
issued from (`pwd`, `security.password_stamp`), compared for equality: a refresh or a login
that read the row before a change committed is refused once it has, however late it
minted. A token from before that claim falls back to `iat_us`. The caller of
`change-password` gets fresh tokens back. API keys are revoked after the change commits,
and `POST /auth/api-tokens` re-reads the row after creating one, so a key created during
the change does not outlive it.
Kernel tokens are not checked — they live in a running kernel's environment and expire
within `kernel_token_expire_minutes` (12 h).

**What ends with a session.** A personal API token older than the password is refused
(`api_token_service.authenticate`) and shown as revoked. Long-lived channels re-check
while open, every 30 s: the terminal and notification sockets their credentials
(`ws_auth.watch_credentials`), the terminal also `ide:execute`, and a web app's cookie
(`apps._session_open`, on each request too) its owner's account, password and
`ide:execute`. Disabling or deleting an account stops its web apps; running kernels stay
until idle, and their token is refused once the account is inactive. A password change,
a disable and a logout forget session-only database logins. `POST /auth/logout`, which
the client calls before reloading the page, also ends the user's web-app sessions in
every browser; session JWTs themselves stay stateless. The reload drops every in-tab
cache, so nothing fetched for one user is shown to the next (another tab that sees the
token removed or owned by someone else reloads too). API responses carry
`Cache-Control: no-store`; a proxied app keeps its own policy and defaults to
`private, no-cache`, so a stored page still goes through the session check.

**Sign-in through the SPE's proxy.** With `LINKR_TRUSTED_HEADER`,
`LINKR_TRUSTED_PROXIES` and `LINKR_TRUSTED_PROXY_SECRET` set, the app calls
`POST /auth/trusted-login` before showing the form (`/setup/status` says when): the
header names an existing active user, and is believed only from a listed peer address
that also sends the shared secret in `X-Linkr-Proxy-Secret` (`core/trusted_header.py`,
compared in constant time). The log records `login` via `trusted_header`. One login for
the user, and the access log carries the identity the two-factor step validated. Off by
default; the gateway must overwrite both headers on every request.

Why a secret on top of the peer address: in the Docker deployment every request reaches
the API from the image's nginx, which passes client headers through, and a kernel can
call that nginx too (`http://web/api/v1/auth/trusted-login`) — the peer check alone would
let any `ide:execute` holder name the admin. The secret is at least 32 characters (the
API refuses to boot with the header set and no usable secret or proxy list), never set
in this nginx (it would vouch for kernels), and kept from kernels like the other secrets
(`child_env.SECRET_NAMES`, §1). uvicorn's `FORWARDED_ALLOW_IPS` stays at its default:
widened to the proxy, the peer address would be read from `X-Forwarded-For`, which the
client writes.

## 7. HTTP surface

API responses carry `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
`Referrer-Policy: no-referrer` and `Content-Security-Policy: default-src 'none';
frame-ancestors 'none'; sandbox` (`core/security_headers.py`, `/api/` only): nothing the
API returns is meant to render. nginx gives the app's pages `frame-ancestors 'self';
base-uri 'self'; object-src 'none'; form-action 'self'` and the usual companion headers.
HSTS belongs to the TLS proxy.

Upload sessions are bound to their uploader (`routes/uploads.py`, `_own_session`): anyone
else gets 404.

FastAPI reads a route's whole body before its dependencies, so size is checked on the raw
request (`core/body_limit.py`): 1 MB under `/auth` and `/setup` (nginx refuses it first),
`LINKR_MAX_JSON_BODY_MB` (64) on any route with a JSON body. Above 1 MB the body needs a
credential checked on the raw request (a session or kernel token's signature, a live API
key), else 401 before it is read: parsing JSON costs many times its size. Form uploads and
raw streams pass, and enforce their own limits.

Until `/setup/initialize` has run, whoever reaches the web port can claim the instance.
With `LINKR_SETUP_TOKEN` set, that route asks for it (`core/setup_token.py`); unset, the
boot log warns while no account exists. A token generated at each boot and read in the
log was required from 2.4.6 and dropped: people installing Linkr could not find it, and
the instance to claim is still empty. An install others can reach first should set it.

## Not built, by decision

- **Aggregate-only access** (members or dashboard viewers who may see counts but not
  rows). It would need a `rows` action separate from `read` on databases, datasets,
  patient data and cohorts; every row route classified; no blob or Parquet sent to such
  a caller; dashboards rendered from a server aggregation endpoint with primary and
  secondary suppression, cell-key noise against differencing, and a minimum filtered
  population. Dropped 2026-10-01: whoever may read a project's data in Linkr may read its
  rows. *deployment-context.md* lists it under what Linkr does not provide.
- **A script policy (`script-src`) for the app's pages.** The R/Python widgets run inline
  scripts in srcdoc iframes, which inherit the page's policy, so it would need a full
  browser pass over widgets, Monaco, DuckDB-WASM workers and maps. Dropped 2026-10-01: a
  second line of defence against injected script, of little value in an SPE where only
  the project's members reach the instance.
- **Kernels under their own system identity**, without read access to `data_dir`
  (§1). Parked (💤 in the planning README): it needs privilege separation for process
  launch, per-project file rights and a different image, for a risk judged minor inside
  a per-project SPE. It is also the only real barrier between a hostile agent's code and
  the saved database passwords (§3).
- **A recommended range for log retention.** Dropped: the duration is each institution's
  rule (§4).
