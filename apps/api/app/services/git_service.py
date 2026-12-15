"""Server-side git versioning for projects and workspaces (push-only).

The versioned content is the *export tree* — the same file layout the frontend
produces when it exports an entity to a ZIP (project.json, README.md,
dashboards/…, scripts/…). The frontend still builds that ZIP (it owns the
DB→files logic); this service unpacks it into a git working tree, commits, and
pushes. So the diff a user sees in git mirrors what an export would contain.

The working tree lives under the project's hidden cache dir (never shown in the
IDE, see project_fs._IGNORE), separate from the live scripts/ tree:

    data_dir/projects/<uid>/.cache/versioning/   ← git repo for the project
    data_dir/workspaces/<id>/versioning/         ← git repo for the workspace

Auth tokens for private remotes are decrypted just-in-time and injected into the
remote URL for the single push/clone invocation; they are never written to
.git/config (we set the remote without credentials and override per-call).

All git work is blocking, so every git invocation is wrapped in
asyncio.to_thread to keep the event loop responsive (mirrors blob_store).
"""

import asyncio
import csv
import difflib
import hashlib
import io
import ipaddress
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import zipfile
import zlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import NamedTuple
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import httpx
import structlog

from app.config import settings
from app.core import path_ids, safe_zip
from app.core.tls import forge_verify
from app.services.export_layout import ENTITY_MANIFEST

logger = structlog.get_logger()

# git identity for server-made commits (the human author is tracked separately
# in the commit message / by the app; this is just what git records locally).
_COMMIT_NAME = "Linkr"
_COMMIT_EMAIL = "versioning@linkr"

# Never let a hung git subprocess (e.g. auth prompt, dead remote) block a worker.
_GIT_TIMEOUT = 120

# `git lfs pull` downloads file CONTENT, not refs — a published dataset is tens of
# files and can be hundreds of megabytes, so it needs a budget of its own. Sharing
# _GIT_TIMEOUT made an ordinary demo database look like a hung clone.
_LFS_TIMEOUT = 900

# One lock per repo path: status/branches/commit for the same entity can arrive
# concurrently (the sync panel fires several at mount), and two `git` processes
# writing .git/config at once collide with "could not lock config file".
_repo_locks: dict[str, asyncio.Lock] = {}


def _lock_for(repo: Path) -> asyncio.Lock:
    key = str(repo)
    lock = _repo_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _repo_locks[key] = lock
    return lock


class GitError(RuntimeError):
    """A git invocation failed. `message` is the credential-scrubbed raw stderr;
    `code` is a stable machine label the UI maps to a friendly message."""

    def __init__(self, message: str, code: str = "unknown") -> None:
        super().__init__(message)
        self.code = code


# A branch name is client-supplied and reaches git as a positional refspec (with
# no `--` separator in _run), so a value like "--upload-pack=<cmd>" would be
# option-injection / RCE on the host. Restrict to a conservative git-refname
# subset: no leading dash, and only word chars plus ./-/_ (covers "main",
# "release/1.2", "feature-x"; rejects options, spaces, and shell metacharacters).
_REF_RE = re.compile(r"^[A-Za-z0-9_][\w./-]*$")


def _safe_ref(branch: str) -> str:
    if not isinstance(branch, str) or not _REF_RE.match(branch):
        raise GitError(f"invalid branch name: {branch!r}", "unknown")
    return branch


# A git object id fed as a positional refspec (fetch <url> <oid>) needs the same
# no-leading-dash guard as a branch. The API schema already validates it, but the
# service is also called with anchors read back from the DB — validate here too
# so a bad value can never reach argv regardless of the caller.
_OID_RE = re.compile(r"^[0-9a-f]{7,64}$")


def _safe_oid(oid: str) -> str:
    if not isinstance(oid, str) or not _OID_RE.match(oid):
        raise GitError(f"invalid git object id: {oid!r}", "unknown")
    return oid


def _classify_error(text: str) -> str:
    """Map git's raw stderr to a stable error code for the UI. Order matters:
    auth-denied often also mentions the URL, so check credentials first."""
    low = text.lower()
    if any(s in low for s in ("access denied", "authentication failed", "http basic", "invalid username or password", "403")):
        return "auth_failed"
    if any(s in low for s in ("could not read from remote", "repository not found", "not found", "404")):
        return "not_found"
    if any(s in low for s in ("could not resolve host", "unable to access", "timed out", "network")):
        return "network"
    if "authentication" in low or "credential" in low:
        return "auth_failed"
    return "unknown"


def _project_repo(project_uid: str) -> Path:
    from app.services import project_fs

    return project_fs.cache_dir(project_uid) / "versioning"


def _workspace_repo(workspace_id: str) -> Path:
    d = path_ids.child_dir(settings.data_path / "workspaces", workspace_id) / "versioning"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _mapping_project_repo(mapping_project_id: str) -> Path:
    d = path_ids.child_dir(settings.data_path / "mapping-projects", mapping_project_id) / "versioning"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _sql_collection_repo(collection_id: str) -> Path:
    d = path_ids.child_dir(settings.data_path / "sql-collections", collection_id) / "versioning"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _entity_repo(kind: str, entity_id: str) -> Path:
    """Working-tree dir for a workspace-scoped versionable entity (kind = a stable
    folder name under data_path). One repo per entity, mirroring the others."""
    d = path_ids.child_dir(settings.data_path / kind, entity_id) / "versioning"
    d.mkdir(parents=True, exist_ok=True)
    return d


def remove_repo(kind: str, entity_id: str) -> None:
    """Delete an entity's on-disk versioning working tree (the whole
    data_path/<kind>/<id>/ dir, git repo included). Called when the entity is
    deleted so its versioning folder doesn't linger as an orphan. `kind` is the
    same folder segment the *_repo helpers use ("workspaces", "mapping-projects",
    "sql-collections", …). No-op if the dir is absent (never versioned)."""
    # Only ever one entity's own folder: an id that is not a single safe segment
    # removes nothing.
    if not path_ids.is_safe_segment(entity_id):
        logger.warning("not removing the versioning tree of %s/%r: invalid id", kind, entity_id)
        return
    shutil.rmtree(path_ids.child_dir(settings.data_path / kind, entity_id), ignore_errors=True)


def rename_repo(kind: str, old_id: str, new_id: str) -> bool:
    """Rename an entity's on-disk versioning tree when its key changes.

    Used by the schema-preset key move (preset_id → id): the repo path embeds
    the key, so a preset whose key changed would otherwise keep a working tree
    under a name nothing points at any more.

    Idempotent and defensive on purpose — it runs at startup, possibly against a
    tree that a previous run already moved:
      - same name → nothing to do
      - source absent → nothing to do (never versioned, or already renamed)
      - destination already there → leave both alone and report it, rather than
        clobber a tree that may hold unpushed commits

    Returns True when a directory was actually moved.
    """
    if old_id == new_id:
        return False
    if not (path_ids.is_safe_segment(old_id) and path_ids.is_safe_segment(new_id)):
        return False
    base = settings.data_path / kind
    src = path_ids.child_dir(base, old_id)
    dst = path_ids.child_dir(base, new_id)
    if not src.is_dir():
        return False
    if dst.exists():
        logger.warning(
            "not renaming %s/%s → %s: destination already exists", kind, old_id, new_id
        )
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dst)
    return True


_GH_NAV_SEGMENTS = ("tree", "blob", "commit", "commits", "pull", "pulls", "releases", "tags", "branches", "find", "raw")


def _clean_url(url: str) -> str:
    """Strip browser-navigation cruft from a pasted repo URL (defense in depth;
    the frontend cleans too). A schemeless host/path (`gitlab.com/g/repo`) gets an
    `https://` prefix. GitLab uses a `/-/` separator; GitHub uses known path
    segments. Query/fragment are dropped. SSH URLs are left untouched."""
    url = (url or "").strip()
    # Infer https:// for a schemeless host/path, but leave SSH-style (git@host:…)
    # and anything already carrying a scheme alone. Only when the first segment
    # looks like a domain, so a bare local path isn't taken for a remote.
    if url and not re.match(r"[a-z][a-z0-9+.-]*://", url, re.I) and not re.match(r"[\w.-]+@[^/]+:", url):
        host = url.split("/", 1)[0]
        if "." in host:
            url = "https://" + url
    if not url.lower().startswith(("http://", "https://")):
        return url
    url = url.split("?", 1)[0].split("#", 1)[0]
    cut = url.find("/-/")
    if cut != -1:
        url = url[:cut]
    parts = url.split("/")
    # parts[:3] = scheme, "", host; scan the path segments after the host. Only
    # cut at a nav keyword that is *followed* by something (so a repo literally
    # named "tree" with nothing after it survives).
    for i in range(3, len(parts) - 1):
        if parts[i] in _GH_NAV_SEGMENTS:
            url = "/".join(parts[:i])
            break
    return url.rstrip("/")


# Remotes are network repositories only: a local path or file:// would have the
# server clone its own disk (and hand it back as a ZIP), and ext:: runs a command.
# Tests flip this to use local bare repos as remotes; a dev instance through
# LINKR_GIT_ALLOW_LOCAL_REMOTES.
_LOCAL_REMOTES_ALLOWED = settings.git_allow_local_remotes


def _allowed_hosts() -> list[tuple[str, int | None]]:
    out: list[tuple[str, int | None]] = []
    for entry in settings.git_allowed_hosts.split(","):
        entry = entry.strip().lower()
        if not entry:
            continue
        host, _, port = entry.rpartition(":") if entry.count(":") == 1 else (entry, "", "")
        out.append((host, int(port)) if port.isdigit() else (entry, None))
    return out


def _is_allowed_internal_host(url: str) -> bool:
    """Is this http(s) remote on a host the admin listed in LINKR_GIT_ALLOWED_HOSTS?
    Matched on the hostname as written, never on what it resolves to: the list is
    what lets a private address through, so resolution cannot be what decides."""
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return False
    host = parts.hostname.lower()
    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    return any(h == host and (p is None or p == port) for h, p in _allowed_hosts())

_SCP_LIKE = re.compile(r"[\w.+-]+@([\w.-]+):(?!//)\S+")


def _require_network_remote(url: str) -> None:
    if _LOCAL_REMOTES_ALLOWED or _is_allowed_internal_host(url):
        return
    parts = urlsplit(url)
    if parts.scheme.lower() in ("https", "ssh"):
        host = parts.hostname or ""
    else:
        scp = _SCP_LIKE.fullmatch(url)
        if scp is None:
            raise GitError("remote must be an https:// or ssh URL", "network")
        host = scp.group(1)
    # A host starting with "-" would be read by ssh as an option.
    if not host or host.startswith("-"):
        raise GitError("remote URL has no valid host", "network")


def _reject_internal_host(url: str) -> None:
    """Refuse anything but an https/ssh remote, and an http(s) remote whose host
    resolves to a loopback/link-local/private/reserved address — the clone & sync
    flows make the server open a connection to a URL a user typed, so block SSRF
    to the metadata endpoint (169.254.169.254), localhost, and the internal network.

    ssh remotes are left to the OS (no server-side HTTP fetch); a host that fails
    to resolve is left for git to error on (network code), not blocked here.
    """
    _require_network_remote(url)
    if _is_allowed_internal_host(url):
        return
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return
    host = parts.hostname
    if not host:
        raise GitError("remote URL has no host", "network")
    # git's http client decodes a percent-encoded host (an IPv6 zone id included)
    # and maps *.localhost to loopback, neither of which the lookup below sees.
    bare = host.rstrip(".")
    if "%" in host or bare == "localhost" or bare.endswith(".localhost"):
        raise GitError("remote host is not allowed (internal address)", "network")
    try:
        infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except OSError:
        return  # unresolvable → let git fail with a network error, don't leak resolvability
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_loopback or ip.is_link_local or ip.is_private or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise GitError("remote host is not allowed (internal address)", "network")


def _inject_token(url: str, token: str | None) -> str:
    """The token goes in the *password* with a fixed ``oauth2`` username. GitLab
    requires this for push (the older ``<token>:x-oauth-basic`` form authenticates
    read/clone but is rejected on push with "HTTP Basic: Access denied"); GitHub
    accepts it too (it ignores the username for a PAT)."""
    if not token:
        return url
    parts = urlsplit(url)
    netloc = parts.netloc.rsplit("@", 1)[-1]  # drop any existing credentials
    return urlunsplit(parts._replace(netloc=f"oauth2:{quote(token, safe='')}@{netloc}"))


def _url_candidates(url: str) -> list[str]:
    """The forms of an https remote worth trying, in order: as written, then with
    ``.git``. GitLab (framagit included) answers `…/repo/info/refs` with a 301 to
    `…/repo.git/info/refs`, and redirects are off (_git_env: a redirect would slip
    past the internal-host check), so a remote written without `.git` — every
    catalog entry is — needs the suffix. Hosts such as Azure DevOps serve the
    repo only without it, so the written form goes first."""
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    as_written = urlunsplit(parts._replace(path=path))
    if not path or path.endswith(".git"):
        return [as_written]
    return [as_written, urlunsplit(parts._replace(path=path + ".git"))]


_REDIRECTED_OR_MISSING = re.compile(
    r"returned error: (30\d|404)|repository '[^']*' not found|repository not found", re.IGNORECASE
)
# Credential-less written URL → the candidate that answered. Successes only.
_answering_form: dict[str, str] = {}


def _remote_form(url: str, token: str | None) -> str:
    candidates = _url_candidates(url)
    if len(candidates) == 1:
        return candidates[0]
    known = _answering_form.get(candidates[0])
    if known:
        return known
    for candidate in candidates:
        try:
            proc = subprocess.run(
                ["git", "ls-remote", _inject_token(candidate, token), "HEAD"],
                capture_output=True, text=True, timeout=_GIT_TIMEOUT, env=_git_env(),
            )
        except subprocess.TimeoutExpired as exc:
            raise GitError("git ls-remote timed out", "network") from exc
        if proc.returncode == 0:
            _answering_form[candidates[0]] = candidate
            return candidate
        if _REDIRECTED_OR_MISSING.search(proc.stderr):
            continue
        # An unreachable host would only time out again on the caller's own call.
        if _classify_error(proc.stderr) == "network":
            raise _failure(proc.stderr.strip(), token, ["ls-remote", candidate])
        break
    return candidates[0]


def _with_credentials(url: str, token: str | None) -> str:
    """The URL handed to git for one network call: an https remote in the form its
    host answers to (`_url_candidates`), with the access token injected when there
    is one. Non-https URLs (ssh) are returned unchanged — the token doesn't apply."""
    if urlsplit(url).scheme not in ("http", "https"):
        return url
    return _inject_token(_remote_form(url, token), token)


def _is_ssh_remote(arg: str) -> bool:
    return arg.startswith("ssh://") or _SCP_LIKE.fullmatch(arg) is not None


def _failure(text: str, token: str | None, args) -> GitError:
    """A GitError for a failed git call. ssh remotes are not checked against
    internal addresses (`_reject_internal_host`), so ssh's own text — which hosts
    and ports answer — stays in the server log: returned, it would scan the network."""
    msg = _scrub(text, token)
    code = _classify_error(msg)
    if any(_is_ssh_remote(a) for a in args):
        logger.info("git_ssh_failure", detail=msg)
        msg = "The ssh remote could not be reached, or refused access."
    return GitError(msg, code)


def _scrub(text: str, token: str | None) -> str:
    if token and token in text:
        text = text.replace(token, "***")
    return text


def _git_env() -> dict:
    """Environment that keeps git non-interactive AND isolated from the host's
    ambient credentials. Linkr must authenticate ONLY with the token the user
    supplies for the entity — never a credential helper / keychain / ~/.gitconfig
    on the machine running the backend (which in local dev would silently clone a
    "private" repo using the developer's own gitlab.com token).

    - GIT_TERMINAL_PROMPT=0 / GIT_ASKPASS=true: a missing/bad token fails fast.
    - GIT_CONFIG_NOSYSTEM + HOME=/dev/null-ish: ignore system & user gitconfig.
    - credential.helper='' via GIT_CONFIG_COUNT: disable any credential helper
      (osxkeychain, cache, store) so no ambient credentials are ever used.
    - GIT_ALLOW_PROTOCOL + http.followRedirects=false: whatever path reaches git,
      it only speaks https/ssh, and a redirect cannot carry a request past the
      internal-host check (which resolved the original host only).
    - Windows: SYSTEMROOT (networking) and the schannel TLS backend.
    """
    import os

    config = [
        # No ambient credentials: disable keychain/cache/store helpers.
        ("credential.helper", ""),
        # We ignore user gitconfig, so pin the default branch (git would
        # otherwise fall back to 'master' on `git init`).
        ("init.defaultBranch", "main"),
        ("http.followRedirects", "false"),
    ]
    platform_env: dict[str, str] = {}
    if sys.platform == "win32":
        # Without SYSTEMROOT, Winsock cannot initialise and every https remote
        # fails as "Could not resolve host".
        platform_env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", r"C:\Windows")
        # Verify TLS against the Windows certificate store, which carries the
        # CA of an inspecting proxy (hospital networks); the user gitconfig
        # that usually sets this is ignored above.
        config.append(("http.sslBackend", "schannel"))

    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        **platform_env,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "true",
        # LFS content comes only through _lfs_pull, which checks where it is sent.
        "GIT_LFS_SKIP_SMUDGE": "1",
        # No user/system gitconfig → no inherited credential.helper.
        "HOME": "/nonexistent-linkr-git-home",
        "GIT_CONFIG_NOSYSTEM": "1",
        # Injected for every invocation, independent of any machine config.
        "GIT_CONFIG_COUNT": str(len(config)),
        **{f"GIT_CONFIG_KEY_{i}": key for i, (key, _) in enumerate(config)},
        **{f"GIT_CONFIG_VALUE_{i}": value for i, (_, value) in enumerate(config)},
        # http only reaches git once _require_network_remote let it through, i.e.
        # for a host listed in LINKR_GIT_ALLOWED_HOSTS.
        "GIT_ALLOW_PROTOCOL": ":".join(
            ["https", "ssh"]
            + (["http"] if settings.git_allowed_hosts.strip() else [])
            + (["file"] if _LOCAL_REMOTES_ALLOWED else [])
        ),
    }


def _run(repo: Path, *args: str, token: str | None = None, check: bool = True, env_extra: dict | None = None) -> str:
    """Run a git command in `repo`; return stdout. Raise GitError on failure.

    Credentials that may appear in args/output are scrubbed from any error.
    `env_extra` adds/overrides env vars for this call (e.g. GIT_LFS_SKIP_SMUDGE).
    """
    env = _git_env()
    if env_extra:
        env.update(env_extra)
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {args[0]} timed out", "network") from exc
    if check and proc.returncode != 0:
        raise _failure(proc.stderr.strip() or proc.stdout.strip(), token, args)
    return proc.stdout


def _sync_remote_branch(repo: Path, branch: str, remote_url: str | None, token: str | None) -> bool:
    """Fetch origin/<branch> and point the local branch at it, so the diff is
    computed against the *actual remote content* (an already-pushed project.json
    shows as 'modified', not 'added'). The working tree is left for the caller to
    overwrite with the export. Returns True if the remote branch exists.

    Push-only: we only read the remote here; nothing is merged back into the DB.
    """
    if not remote_url:
        return False
    _reject_internal_host(remote_url)
    fetch_url = _with_credentials(remote_url, token)
    # ls-remote with check=True so an AUTH failure (private repo, no/invalid token)
    # is surfaced as a GitError instead of being mistaken for an empty remote — the
    # latter would make every file show as "added" (looks like the repo is empty)
    # and silently hide that a token is required. A genuinely new/empty remote
    # succeeds here with no matching ref, which we still treat as "first push".
    out = _run(repo, "ls-remote", "--heads", fetch_url, branch, token=token)
    if f"refs/heads/{branch}" not in out:
        # Remote branch doesn't exist yet (first push) — start from an empty tree,
        # with no history: an orphan branch. `checkout -B` kept the local HEAD as
        # parent, so an entity relinked to a new, empty repository committed on top
        # of the OLD repository's history — and when its content had not changed
        # since that commit, git found nothing to commit and nothing was pushed.
        _run(repo, "checkout", "-q", "--detach", check=False)
        _run(repo, "branch", "-D", branch, check=False)
        _run(repo, "checkout", "-q", "--orphan", branch, check=False)
        _run(repo, "rm", "-r", "-q", "--cached", ".", check=False)
        return False
    # Skip downloading LFS objects here: status/diff only need the tree + pointers
    # to compare, not the (potentially ~100 MB) file contents. This is what makes
    # "Computing changes" fast on a repo with large LFS files.
    skip_lfs = {"GIT_LFS_SKIP_SMUDGE": "1"}
    _run(repo, "fetch", "-q", fetch_url, branch, token=token, env_extra=skip_lfs)
    # Reset index+HEAD to the fetched commit but keep the working tree (we replace
    # it with the export next), so status compares export vs the remote content.
    _run(repo, "checkout", "-B", branch, check=False, env_extra=skip_lfs)
    _run(repo, "reset", "-q", "--mixed", "FETCH_HEAD", env_extra=skip_lfs)
    return True


def _stage_paths(repo: Path, paths: list[str]) -> None:
    """Stage exactly the given paths: `add` if present in the working tree,
    `rm --cached`+worktree delete if the path is a deletion (gone from the export
    but tracked in HEAD).

    A renamed path carries its old name with it. Git reports a rename as ONE
    entry under the new path (`R entity.json`, old name in a trailing field), so
    the status list has no row for the old one and the caller cannot select it.
    Staging the new path alone committed the addition and left the deletion
    behind, so the old file survived on the remote — then read back as an
    incoming deletion, the "changes to pull" that never cleared. The manifest
    rename (project.json -> entity.json) hit this on every entity at once.
    """
    renames = _rename_sources(repo)
    for rel in paths:
        if _safe_join(repo, rel).is_file():
            _run(repo, "add", "--", rel)
            old = renames.get(rel)
            # `git rm --cached` would untrack it without recording a deletion;
            # the file is already gone from the working tree, so plain `rm` is
            # what stages the removal.
            if old:
                _run(repo, "rm", "-q", "--", old, check=False)
        else:
            _run(repo, "rm", "-q", "--", rel, check=False)


def _rename_sources(repo: Path) -> dict[str, str]:
    """new path → the path it was renamed FROM, per git's own rename detection.

    Uses git's own pairing rather than a second opinion: it is a similarity
    heuristic, so recomputing it here could disagree with the status list the
    user actually acted on.

    Detection needs BOTH sides in the index — with an untracked new file and an
    unstaged deletion git reports `?? new` + ` D old` and no pair at all. The
    selective-staging path deliberately leaves the index clean, so this stages
    everything into a THROWAWAY index (`GIT_INDEX_FILE`) purely to ask the
    question, leaving the real one untouched for the caller to fill in.
    """
    with tempfile.TemporaryDirectory() as tmp:
        probe_index = Path(tmp) / "index"
        env = {"GIT_INDEX_FILE": str(probe_index)}
        # Seed from HEAD so the probe compares against the committed tree, then
        # add the working tree on top: that is what pairs a removal with its
        # replacement.
        _run(repo, "read-tree", "HEAD", check=False, env_extra=env)
        _run(repo, "add", "-A", check=False, env_extra=env)
        out = _run(repo, "status", "--porcelain", "-z", check=False, env_extra=env)
    records = out.split("\0")
    sources: dict[str, str] = {}
    i = 0
    while i < len(records):
        entry = records[i]
        i += 1
        if not entry:
            continue
        code = entry[:2].strip() or entry[:2]
        if code and code[0] in ("R", "C"):
            source = records[i] if i < len(records) else None
            i += 1
            # A copy keeps its source; only a rename removes it.
            if code[0] == "R" and source:
                sources[entry[3:]] = source
    return sources


_lfs_available: bool | None = None  # cached probe result


def _has_git_lfs() -> bool:
    global _lfs_available
    if _lfs_available is None:
        try:
            proc = subprocess.run(["git", "lfs", "version"], capture_output=True, timeout=10, env=_git_env())
            _lfs_available = proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            _lfs_available = False
        if not _lfs_available:
            logger.warning(
                "git-lfs not available: large files (e.g. similarity-scores.parquet) will be "
                "committed as normal git blobs. Install git-lfs on the server (see Dockerfile.api)."
            )
    return _lfs_available


#: First bytes of a Git LFS pointer file. The spec fixes this as the first line,
#: and a pointer is always a small text file, so the prefix identifies one safely.
_LFS_POINTER_PREFIX = b"version https://git-lfs.github.com/spec/v1"
#: A pointer is a few short lines; anything larger is real content.
_LFS_POINTER_MAX_BYTES = 1024


def _is_lfs_pointer(path: Path) -> bool:
    try:
        if path.stat().st_size > _LFS_POINTER_MAX_BYTES:
            return False
        with path.open("rb") as fh:
            return fh.read(len(_LFS_POINTER_PREFIX)) == _LFS_POINTER_PREFIX
    except OSError:
        return False


def _tree_files(repo: Path):
    """The regular files of a checked-out tree, .git excluded.

    A remote decides what its tree holds, links included, so a committed symlink
    is skipped rather than followed: its target is a server file, not repository
    content."""
    root = repo.resolve()
    for p in repo.rglob("*"):
        if ".git" in p.relative_to(repo).parts or p.is_symlink() or not p.is_file():
            continue
        if root not in p.resolve().parents:
            continue
        yield p


def _drop_unresolved_lfs_pointers(repo: Path) -> int:
    """Delete files still holding an LFS pointer, and return how many.

    A pointer that reaches the caller is worse than a missing file: it is 130
    bytes of text wearing the name (and extension) of the real thing, so it flows
    all the way into the blob store and only fails much later, where nothing can
    name the cause — a Parquet reader saying "No magic bytes found at end of
    file". Every import path already tolerates a missing data file (the metadata
    imports, the table is absent), so removing it degrades gracefully where
    keeping it corrupts silently.
    """
    dropped = 0
    for p in _tree_files(repo):
        if _is_lfs_pointer(p):
            p.unlink(missing_ok=True)
            dropped += 1
    if dropped:
        logger.warning(
            "dropped %d unresolved git-lfs pointer(s) from the clone; the entity will "
            "import without that content rather than with placeholder bytes", dropped,
        )
    return dropped


def _lfs_endpoint(remote_url: str) -> str:
    """The LFS endpoint git-lfs derives from `remote_url` itself: `<repo>.git/info/lfs`
    for an http(s) remote, the remote as written otherwise (ssh, local)."""
    parts = urlsplit(remote_url)
    if parts.scheme not in ("http", "https"):
        return remote_url
    path = parts.path.rstrip("/")
    if not path.endswith(".git"):
        path += ".git"
    return urlunsplit(parts._replace(path=f"{path}/info/lfs", query="", fragment=""))


# git-lfs takes an upload endpoint from `lfs.pushurl` before `lfs.url`, and both are
# readable from a committed `.lfsconfig`: every one is pinned, or the other wins.
_LFS_ENDPOINT_KEYS = ("lfs.url", "lfs.pushurl")


def _lfs_env(remote_url: str) -> dict:
    """`_git_env()` with the LFS endpoint pinned to the remote that was checked,
    whatever a committed `.lfsconfig` names: configuration given to git outranks it.
    """
    env = _git_env()
    n = int(env["GIT_CONFIG_COUNT"])
    endpoint = _lfs_endpoint(remote_url)
    for key in _LFS_ENDPOINT_KEYS:
        env[f"GIT_CONFIG_KEY_{n}"] = key
        env[f"GIT_CONFIG_VALUE_{n}"] = endpoint
        n += 1
    env["GIT_CONFIG_COUNT"] = str(n)
    return env


_LFS_MEDIA_TYPE = "application/vnd.git-lfs+json"
_LFS_BATCH_SIZE = 100
_LFS_MAX_REDIRECTS = 3
_LFS_WORKERS = 4
_LFS_SIZE_RE = re.compile(rb"^size (\d+)$", re.MULTILINE)


class _LfsTransferRefused(Exception):
    pass


def _lfs_pointers(repo: Path, include: str | None) -> dict[str, tuple[int, list[Path]]]:
    """The tree's LFS pointers: {oid: (size, the files naming it)}."""
    found: dict[str, tuple[int, list[Path]]] = {}
    for path in ([repo / include] if include else _tree_files(repo)):
        if not path.is_file() or not _is_lfs_pointer(path):
            continue
        data = path.read_bytes()
        oid, size = _lfs_pointer_oid(data), _LFS_SIZE_RE.search(data)
        if oid and size:
            found.setdefault(oid, (int(size.group(1)), []))[1].append(path)
    return found


def _lfs_download(client: httpx.Client, action: dict, auth, auth_host: str | None, oid: str, size: int, dest: Path) -> None:
    """One object into `dest`, its hash checked. Where it lives is the server's answer,
    so every hop passes the check a remote URL passes; git-lfs follows such a link
    with no check, which is why it does not fetch them."""
    url, headers = action["href"], dict(action.get("header") or {})
    for _ in range(_LFS_MAX_REDIRECTS + 1):
        _reject_internal_host(url)
        same_host = urlsplit(url).hostname == auth_host
        with client.stream("GET", url, headers=headers, auth=auth if same_host and "Authorization" not in headers else None) as res:
            if res.is_redirect:
                url = urljoin(url, res.headers.get("location", ""))
                if urlsplit(url).hostname != auth_host:
                    headers = {}
                continue
            if res.status_code != 200:
                raise _LfsTransferRefused(f"HTTP {res.status_code}")
            digest, written = hashlib.sha256(), 0
            with dest.open("wb") as f:
                for chunk in res.iter_bytes():
                    written += len(chunk)
                    if written > size:
                        raise _LfsTransferRefused("larger than its pointer says")
                    digest.update(chunk)
                    f.write(chunk)
            if written != size or digest.hexdigest() != oid:
                raise _LfsTransferRefused("content is not what its pointer names")
            return
    raise _LfsTransferRefused("too many redirects")


def _lfs_pull_http(repo: Path, remote_url: str, include: str | None) -> str | None:
    """The LFS batch download of an http(s) remote. `None`, `"auth"` or `"other"`,
    as `_lfs_pull`."""
    pointers = _lfs_pointers(repo, include)
    if not pointers:
        return None
    parts = urlsplit(_lfs_endpoint(remote_url))
    auth = httpx.BasicAuth(unquote(parts.username), unquote(parts.password or "")) if parts.username else None
    batch_url = urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1], path=f"{parts.path}/objects/batch"))
    tmp = repo / ".git" / "linkr-lfs"
    tmp.mkdir(exist_ok=True)
    try:
        _reject_internal_host(batch_url)
        oids = list(pointers)
        with httpx.Client(
            timeout=httpx.Timeout(_LFS_TIMEOUT, connect=30), follow_redirects=False, verify=forge_verify()
        ) as client:
            for start in range(0, len(oids), _LFS_BATCH_SIZE):
                wanted = [{"oid": oid, "size": pointers[oid][0]} for oid in oids[start:start + _LFS_BATCH_SIZE]]
                res = client.post(
                    batch_url, auth=auth,
                    headers={"Accept": _LFS_MEDIA_TYPE, "Content-Type": _LFS_MEDIA_TYPE},
                    json={"operation": "download", "transfers": ["basic"], "objects": wanted},
                )
                if res.status_code in (401, 403):
                    return "auth"
                if res.status_code != 200:
                    raise _LfsTransferRefused(f"batch answered HTTP {res.status_code}")

                def fetch(entry: dict) -> None:
                    oid, action = entry["oid"], entry["actions"]["download"]
                    if oid not in pointers:
                        raise _LfsTransferRefused("an object nobody asked for")
                    dest = tmp / oid
                    _lfs_download(client, action, auth, parts.hostname, oid, pointers[oid][0], dest)
                    for path in pointers[oid][1]:
                        shutil.copyfile(dest, path)
                    dest.unlink()

                with ThreadPoolExecutor(_LFS_WORKERS) as pool:
                    list(pool.map(fetch, res.json()["objects"]))
    except (httpx.HTTPError, GitError, _LfsTransferRefused, KeyError, TypeError, ValueError, OSError) as exc:
        logger.warning("git lfs download failed: %s", _scrub(str(exc), parts.password))
        return "tls" if _is_tls_failure(exc) else "other"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return None


def _is_tls_failure(exc: BaseException) -> bool:
    """Whether a failed download came down to TLS (an untrusted certificate, a
    proxy's own CA): httpx keeps the ssl error as the cause of its own."""
    visited: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in visited:
        if isinstance(current, ssl.SSLError):
            return True
        visited.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _lfs_new_objects(repo: Path, commit: str, base: str | None) -> dict[str, int]:
    """The LFS objects `commit`'s tree names that `base`'s does not: {oid: size}."""
    known = set(_tree_oids(repo, base).values())
    found: dict[str, int] = {}
    for line in _run(repo, "ls-tree", "-r", "-l", commit).splitlines():
        meta = line.partition("\t")[0].split()
        if len(meta) != 4 or meta[1] != "blob" or meta[2] in known or not meta[3].isdigit():
            continue
        if int(meta[3]) > _LFS_POINTER_MAX_BYTES:
            continue
        data = _blob_bytes(repo, meta[2])
        oid, size = _lfs_pointer_oid(data), _LFS_SIZE_RE.search(data or b"")
        if oid and size:
            found[oid] = int(size.group(1))
    return found


def _lfs_action(client: httpx.Client, method: str, action: dict, auth, auth_host: str | None, **kwargs) -> None:
    """One upload or verify call. The address is the server's answer, so it passes
    the check a remote URL passes, and a redirect is not followed."""
    url, headers = action["href"], {**(action.get("header") or {}), **kwargs.pop("headers", {})}
    _reject_internal_host(url)
    same_host = urlsplit(url).hostname == auth_host
    res = client.request(
        method, url, headers=headers, auth=auth if same_host and "Authorization" not in headers else None, **kwargs,
    )
    if not 200 <= res.status_code < 300:
        raise _LfsTransferRefused(f"{method} answered HTTP {res.status_code}")


def _lfs_push_http(repo: Path, push_url: str, commit: str, base: str | None) -> None:
    """Send the LFS objects `commit` adds over `base` to an http(s) remote's LFS
    endpoint, before its refs. git-lfs would send them wherever the batch answer
    says, so the push runs with GIT_LFS_SKIP_PUSH and this does it. Raises GitError."""
    objects = _lfs_new_objects(repo, commit, base)
    if not objects:
        return
    parts = urlsplit(_lfs_endpoint(push_url))
    auth = httpx.BasicAuth(unquote(parts.username), unquote(parts.password or "")) if parts.username else None
    batch_url = urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1], path=f"{parts.path}/objects/batch"))
    store = repo / ".git" / "lfs" / "objects"

    def upload(client: httpx.Client, entry: dict) -> None:
        oid, actions = entry["oid"], entry.get("actions") or {}
        if entry.get("error"):
            raise _LfsTransferRefused(f"the server refused an object: {entry['error'].get('message', '')}")
        if oid not in objects or "upload" not in actions:
            return
        path = store / oid[:2] / oid[2:4] / oid
        if not path.is_file():
            raise _LfsTransferRefused(f"object {oid} is not in the local store")

        def chunks():
            with path.open("rb") as f:
                while chunk := f.read(1024 * 1024):
                    yield chunk

        _lfs_action(
            client, "PUT", actions["upload"], auth, parts.hostname, content=chunks(),
            headers={"Content-Type": "application/octet-stream", "Content-Length": str(objects[oid])},
        )
        if "verify" in actions:
            _lfs_action(
                client, "POST", actions["verify"], auth, parts.hostname,
                json={"oid": oid, "size": objects[oid]},
                headers={"Accept": _LFS_MEDIA_TYPE, "Content-Type": _LFS_MEDIA_TYPE},
            )

    try:
        _reject_internal_host(batch_url)
        oids = list(objects)
        with httpx.Client(
            timeout=httpx.Timeout(_LFS_TIMEOUT, connect=30), follow_redirects=False, verify=forge_verify()
        ) as client:
            for start in range(0, len(oids), _LFS_BATCH_SIZE):
                wanted = [{"oid": oid, "size": objects[oid]} for oid in oids[start:start + _LFS_BATCH_SIZE]]
                res = client.post(
                    batch_url, auth=auth,
                    headers={"Accept": _LFS_MEDIA_TYPE, "Content-Type": _LFS_MEDIA_TYPE},
                    json={"operation": "upload", "transfers": ["basic"], "objects": wanted},
                )
                if res.status_code in (401, 403):
                    raise GitError("the LFS server refused the credentials", "auth_failed")
                if res.status_code != 200:
                    raise _LfsTransferRefused(f"batch answered HTTP {res.status_code}")
                with ThreadPoolExecutor(_LFS_WORKERS) as pool:
                    list(pool.map(lambda entry: upload(client, entry), res.json()["objects"]))
    except GitError as exc:
        raise GitError(_scrub(str(exc), parts.password), exc.code) from exc
    except (httpx.HTTPError, _LfsTransferRefused, KeyError, TypeError, ValueError, OSError) as exc:
        raise GitError(f"LFS upload failed: {_scrub(str(exc), parts.password)}") from exc


def _push_env(repo: Path, push_url: str, commit: str, base: str | None) -> dict:
    """The environment of the ref push, once an http(s) remote got its LFS objects
    from `_lfs_push_http`. An ssh remote's are left to git-lfs, as its pull is."""
    env = _lfs_env(push_url)
    if urlsplit(push_url).scheme in ("http", "https") and _has_git_lfs():
        _lfs_push_http(repo, push_url, commit, base)
        env["GIT_LFS_SKIP_PUSH"] = "1"
    return env


def _lfs_over_http(remote_url: str) -> bool:
    return urlsplit(remote_url).scheme in ("http", "https")


def _lfs_pull(repo: Path, token: str | None, remote_url: str, include: str | None = None) -> str | None:
    """Download this repo's LFS objects from `remote_url`'s own LFS endpoint (with
    the credentials it carries). Returns None on success, else why it failed.

    ``"auth"`` when the LFS batch API refused the credentials — the caller can
    retry anonymously, which is what a public repo needs. ``"tls"`` when an http(s)
    download failed on the certificate. ``"other"`` for anything else (network,
    missing objects, timeout). Never raises: the tree and its metadata are still
    worth returning without the large files.

    Only an ssh remote needs the git-lfs binary: http(s) objects are fetched here.
    """
    if _lfs_over_http(remote_url):
        return _lfs_pull_http(repo, remote_url, include)
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "lfs", "pull", *(["--include", include] if include else [])],
            # LFS pulls the file CONTENT, which is the whole point of tracking it —
            # a demo database is tens of files. The plain git timeout is sized for
            # refs and metadata, so reusing it made an ordinary dataset look like a
            # hung clone.
            capture_output=True, text=True, timeout=_LFS_TIMEOUT, env=_lfs_env(remote_url),
        )
    except subprocess.TimeoutExpired:
        # Left unhandled this killed the whole clone, losing the metadata too.
        logger.warning("git lfs pull timed out after %ss; large files remain pointers", _LFS_TIMEOUT)
        return "other"
    if proc.returncode == 0:
        return None
    err = _scrub((proc.stderr or proc.stdout).strip(), token)
    logger.warning("git lfs pull failed (rc=%s): %s", proc.returncode, err[:400])
    lowered = err.lower()
    if "authentication required" in lowered or "authorization error" in lowered:
        return "auth"
    return "other"


def _ensure_lfs(repo: Path) -> None:
    """Install LFS filters for this repo (idempotent). No-op if git-lfs is absent."""
    if _has_git_lfs():
        _run(repo, "lfs", "install", "--local", check=False)


def _ensure_repo(repo: Path, remote_url: str | None) -> None:
    """Init the repo (idempotent) and set/refresh 'origin' without credentials.

    The repository is shared by every user of the entity, and what it holds was
    fetched from its remote with the token of whoever fetched it, so it is bound to
    that remote: once the entity is unlinked or linked elsewhere, it starts empty
    and its content is reachable again only through the remote, with the caller's
    own credentials."""
    repo.mkdir(parents=True, exist_ok=True)
    if (repo / ".git").is_dir() and _run(repo, "remote", "get-url", "origin", check=False).strip() != (remote_url or ""):
        shutil.rmtree(repo)
        repo.mkdir(parents=True)
    if not (repo / ".git").is_dir():
        _run(repo, "init", "-q")
        _run(repo, "config", "user.name", _COMMIT_NAME)
        _run(repo, "config", "user.email", _COMMIT_EMAIL)
        # Default branch name is set on first commit via `checkout -B`.
    # Enable LFS smudge/clean filters for this repo so a .gitattributes marking
    # *.parquet (etc.) filter=lfs actually stores those as LFS objects. Best
    # effort: if git-lfs isn't installed, warn but don't block — the file would
    # then commit as a normal blob (see the Dockerfile which installs git-lfs).
    _ensure_lfs(repo)
    if remote_url:
        if not _run(repo, "remote", "get-url", "origin", check=False).strip():
            _run(repo, "remote", "add", "origin", remote_url)
        # Every LFS transfer of this tree (smudge on checkout, pre-push upload) goes
        # to the remote's own endpoint, never one the content names (_lfs_env).
        for key in _LFS_ENDPOINT_KEYS:
            _run(repo, "config", key, _lfs_endpoint(remote_url), check=False)


def _safe_join(tree: Path, rel: str) -> Path:
    """Resolve `rel` under `tree`, refusing anything that escapes it (a client
    `path`/`paths` entry could be `../../etc/passwd`) or reaches the repository's
    own metadata, as written or once links are followed. Raises GitError."""
    dest = (tree / rel).resolve()
    root = tree.resolve()
    if dest != root and root not in dest.parents:
        raise GitError(f"path escapes tree: {rel}")
    if _names_git_dir(rel) or _names_git_dir(dest.relative_to(root).as_posix()):
        raise GitError(f"path inside .git: {rel}")
    return dest


# The settings bounding an export tree, as an administrator sets them.
_DISK_BOUND = "LINKR_MAX_EXPORT_TREE_MB"
_MEMORY_BOUND = "LINKR_MAX_EXPORT_TREE_MEMORY_MB"


def _too_large(what: str, setting: str) -> GitError:
    return GitError(f"{what}; an administrator can raise {setting} (in MB) to allow it", "archive_too_large")


@contextmanager
def _export_archive_errors(setting: str) -> Iterator[None]:
    """A refused or unreadable export answers as a GitError, the routes' 400."""
    try:
        yield
    except GitError:
        raise
    except safe_zip.ZipTooLarge as exc:
        raise _too_large(str(exc), setting) from exc
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as exc:
        raise GitError(f"the export is not a readable ZIP: {exc}") from exc


def read_archive(zip_bytes: bytes, max_bytes: int, setting: str = _MEMORY_BOUND) -> dict[str, bytes]:
    """An archive's files in memory, within `max_bytes` once decompressed (`setting`
    names that bound in the refusal). Raises GitError."""
    with _export_archive_errors(setting):
        return safe_zip.read_all(zip_bytes, max_bytes=max_bytes)


def _check_room_for(members: list[zipfile.ZipInfo], tree: Path) -> None:
    needed = sum(info.file_size for info in members)
    replaced = sum(p.lstat().st_size for p in _tree_files(tree))
    if needed * 1.05 > shutil.disk_usage(tree).free + replaced:
        raise safe_zip.ZipTooLarge(f"not enough free disk space to expand the export ({needed} bytes)")


def _unpack_zip_into(zip_bytes: bytes, tree: Path) -> None:
    """Replace the working tree's tracked content with the ZIP's, preserving .git.

    Everything except .git is wiped first so deletions in the export show up as
    git deletions (a stale file left on disk would never be removed otherwise).

    The ZIP comes from the client and is working-tree content only: no member may
    land in the repository's metadata, because git runs what its own config names
    (filters, hooks) on the next `git add`. Raises GitError otherwise. Its size is
    bounded before the tree is touched, so a refused export leaves the tree as it was.
    """
    with _export_archive_errors(_DISK_BOUND), zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        members = safe_zip.checked_members(zf, max_bytes=settings.max_export_tree_mb * 1024 * 1024)
        _check_room_for(members, tree)
        for entry in tree.iterdir():
            if entry.name == ".git":
                continue
            # A link left by a remote checkout is removed as a link: rmtree refuses to
            # follow one and would leave it, and a member written through it later
            # could resolve into .git.
            if entry.is_symlink() or not entry.is_dir():
                entry.unlink(missing_ok=True)
            else:
                shutil.rmtree(entry, ignore_errors=True)
        metadata = (tree / ".git").resolve()
        for info in members:
            name = info.filename
            if _names_git_dir(name):
                raise GitError(f"export member inside .git: {name}")
            if _names_lfs_config(name):
                raise GitError(f"export member is repository configuration: {name}")
            dest = _safe_join(tree, name)
            if dest == metadata or metadata in dest.parents:
                raise GitError(f"export member inside .git: {name}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with open(dest, "wb") as out:
                safe_zip.copy_member(zf, info, out)


def _crosses_link(tree: Path, rel: str) -> bool:
    """True when `rel`, or a folder on the way to it, is a symbolic link in `tree`."""
    node = tree
    for part in PurePosixPath(rel.replace("\\", "/")).parts:
        node = node / part
        if node.is_symlink():
            return True
    return False


def _names_lfs_config(name: str) -> bool:
    """True for the root `.lfsconfig` git-lfs reads its endpoints from. Linkr's
    exports never write one: the endpoints are the checked remote's own."""
    parts = PurePosixPath(name.replace("\\", "/")).parts
    return len(parts) == 1 and parts[0].rstrip(". ").casefold() == ".lfsconfig"


def _names_git_dir(name: str) -> bool:
    """True when a path component is git's metadata dir, under any spelling a
    case-insensitive or Windows filesystem maps to it (`.GIT`, `.git.`, `git~1`)."""
    for part in PurePosixPath(name.replace("\\", "/")).parts:
        folded = part.rstrip(". ").casefold()
        if folded in (".git", "git~1"):
            return True
    return False


_STATUS_CODE = {"M": "modified", "A": "added", "D": "deleted", "R": "renamed", "??": "added"}


def _porcelain_status(repo: Path) -> list[dict]:
    """Parse `git status --porcelain -z` into [{path, changeType, size, oldPath}]
    against HEAD+worktree. `size` is the working-tree byte size (0 for deletions),
    used by the UI to decide LFS tracking.

    The `-z` (NUL-delimited) format is mandatory here: plain `--porcelain` wraps
    paths containing spaces/UTF-8 in double quotes with C-style escapes (e.g.
    `"datasets/table agregee vf/_data.json"`), and those quotes would leak into
    the path we hand back to the client and later to `git rm`, so a deletion of a
    spaced path could never be staged. `-z` emits raw, unquoted bytes and uses a
    trailing NUL field for the rename/copy source.

    `oldPath` (that source field) is carried through rather than dropped: a
    rename is reported under its NEW path, so a diff that looked HEAD up by that
    path alone would find nothing at HEAD and render the whole file as added —
    an empty left pane. A rename whose content also changed (git pairs the two up
    to a similarity threshold, so `R` does NOT mean "identical") is exactly the
    case that needs the old path to show a real before/after.
    """
    out = _run(repo, "status", "--porcelain", "-z")
    records = out.split("\0")
    files: list[dict] = []
    i = 0
    while i < len(records):
        entry = records[i]
        i += 1
        if not entry:
            continue
        code = entry[:2].strip() or entry[:2]
        path = entry[3:]
        old_path = None
        # A rename/copy carries its source path in the FOLLOWING NUL field.
        if code and code[0] in ("R", "C"):
            old_path = records[i] if i < len(records) else None
            i += 1
        fp = repo / path
        size = fp.stat().st_size if fp.is_file() else 0
        record = {
            "path": path,
            "changeType": _STATUS_CODE.get(code, "modified"),
            "size": size,
        }
        if old_path:
            record["oldPath"] = old_path
        files.append(record)
    return files


def _summarize(files: list[dict]) -> dict:
    counts = {"modified": 0, "added": 0, "deleted": 0}
    for f in files:
        key = f["changeType"] if f["changeType"] in counts else "modified"
        counts[key] += 1
    return counts


# --- public API (async wrappers) ------------------------------------------


async def status(repo_getter, uid: str, zip_bytes: bytes, branch: str, remote_url: str | None, token: str | None = None) -> dict:
    """Materialize the export into the repo and report what would be committed
    against the actual remote content (fetched first)."""
    _safe_ref(branch)

    def work() -> dict:
        repo = repo_getter(uid)
        _ensure_repo(repo, remote_url)
        _sync_remote_branch(repo, branch, remote_url, token)
        _unpack_zip_into(zip_bytes, repo)
        _run(repo, "add", "-A")
        files = _porcelain_status(repo)
        summary = _summarize(files)
        return {"branch": branch, "files": files, **summary}

    async with _lock_for(repo_getter(uid)):
        return await asyncio.to_thread(work)


async def tracked_paths(repo_getter, uid: str, branch: str, remote_url: str | None) -> set[str] | None:
    """The files committed on `branch` as the entity's clone last fetched it (no
    network), or None when the clone of that remote has no such branch yet."""
    _safe_ref(branch)

    def work() -> set[str] | None:
        repo = repo_getter(uid)
        if not remote_url or not (repo / ".git").is_dir():
            return None
        if _run(repo, "remote", "get-url", "origin", check=False).strip() != remote_url:
            return None
        ref = f"refs/heads/{branch}"
        if not _run(repo, "rev-parse", "-q", "--verify", ref, check=False).strip():
            return None
        out = _run(repo, "ls-tree", "-r", "-z", "--name-only", ref, check=False)
        return {p for p in out.split("\0") if p}

    async with _lock_for(repo_getter(uid)):
        return await asyncio.to_thread(work)


async def sync_state(
    repo_getter,
    uid: str,
    branch: str,
    remote_url: str | None,
    synced_oid: str | None,
    token: str | None = None,
    reviewed_oid: str | None = None,
) -> dict:
    """Report where the entity stands vs the remote branch, given the DB cursors.

    `synced_oid` is the content anchor (last commit whose content we hold);
    `reviewed_oid` is the decision cursor (last commit every item of which got an
    explicit decision). **behind/diverged are computed against the decision
    cursor**, falling back to the anchor when it is unset — a partial pull that
    was fully deliberated must clear the banner and unblock the push even though
    the content anchor deliberately stayed behind (see models/git_sync_state.py).

    Cheap by design: it only fetches the remote ref and compares oids via
    merge-base — it does NOT need the local export (no ZIP upload, no unpack), so
    the client can call it without rebuilding the potentially-heavy export tree.
    Detecting whether the local content differs (ahead / dirty) is the status
    endpoint's job; here we only answer "did the remote move past our anchor?".

    Returns, in git terms only:
      remote_head : oid of origin/<branch>, or None if the branch/remote is absent
      synced_oid  : the anchor passed in (echoed for the response)
      behind      : remote moved past our anchor (anchor is an ancestor of remote_head)
      diverged    : anchor is set but is NOT an ancestor of remote_head (history was
                    rewritten/force-pushed, or the anchor is stale) — treat as "needs
                    attention on pull" like behind, distinct wording.

    The anchor is initialised at import time (set-sync-state) and moved on push, so
    an unanchored+existing-remote case here just means "no baseline yet" → neither
    behind nor diverged until the first push/import anchors it.
    """
    _safe_ref(branch)
    if synced_oid is not None:
        _safe_oid(synced_oid)
    if reviewed_oid is not None:
        _safe_oid(reviewed_oid)
    # What "up to date" is measured against: the user's last complete deliberation
    # if there is one, else the content anchor.
    cursor = reviewed_oid or synced_oid

    def work() -> dict:
        repo = repo_getter(uid)
        _ensure_repo(repo, remote_url)
        base = {
            "syncedOid": synced_oid,
            "reviewedOid": reviewed_oid,
            "behind": False,
            "diverged": False,
        }
        if not remote_url:
            return {"remoteHead": None, **base}
        _reject_internal_host(remote_url)
        ls_url = _with_credentials(remote_url, token)
        # A single ls-remote gives the remote head without fetching any objects —
        # far cheaper than _sync_remote_branch (no fetch, no LFS, no working tree).
        out = _run(repo, "ls-remote", "--heads", ls_url, branch, token=token, check=False)
        remote_head = None
        for line in out.splitlines():
            if f"refs/heads/{branch}" in line:
                remote_head = line.split()[0].strip()
                break
        if not remote_head:
            return {"remoteHead": None, **base}

        # The anchor is ONLY ever what a pull/import recorded (`set-sync-state`).
        #
        # It used to be backfilled from the scratch repo's `rev-parse HEAD` when
        # the DB had no row, on the reasoning "we were here, the remote moved on".
        # That reasoning does not hold here: this repo is a shared scratch area
        # that `_sync_remote_branch` resets to FETCH_HEAD on every status/diff/push,
        # so its HEAD tracks the REMOTE, never the content applied to the database.
        # A status call landing before sync_state (both run from the same mount and
        # serialize on the same repo lock) left HEAD == remote_head, the adoption
        # fired, and the anchor was persisted — clearing the behind banner and
        # disarming the pull-first push guard for content that was never imported,
        # permanently. An entity with no anchor stays unanchored: reporting nothing
        # is honest, claiming a sync that never happened is not.
        anchor = cursor

        behind = diverged = False
        if anchor and anchor != remote_head:
            # The remote moved off our anchor → at least "behind". To tell a clean
            # fast-forward (behind) from a rewrite (diverged) we need both commits
            # locally and a merge-base test. Fetch the tip's history (no --depth, so
            # the shared ancestor is reachable) and the anchor object; skip LFS blobs.
            skip_lfs = {"GIT_LFS_SKIP_SMUDGE": "1"}
            _run(repo, "fetch", "-q", ls_url, remote_head, token=token, env_extra=skip_lfs, check=False)
            _run(repo, "fetch", "-q", ls_url, anchor, token=token, env_extra=skip_lfs, check=False)
            anc = subprocess.run(
                ["git", "-C", str(repo), "merge-base", "--is-ancestor", anchor, remote_head],
                capture_output=True, timeout=_GIT_TIMEOUT, env=_git_env(),
            )
            # exit 0 → anchor is an ancestor of remote_head (clean fast-forward = behind).
            # exit 1 → not an ancestor (diverged/rewritten). Any other code (anchor
            # object still missing) → can't prove ancestry; report the less alarming
            # "behind" rather than "diverged".
            diverged = anc.returncode == 1
            behind = not diverged

        return {
            "remoteHead": remote_head,
            "syncedOid": synced_oid,
            "reviewedOid": reviewed_oid,
            "behind": behind,
            "diverged": diverged,
        }

    async with _lock_for(repo_getter(uid)):
        return await asyncio.to_thread(work)


async def pull_file_bytes(
    repo_getter,
    uid: str,
    branch: str,
    path: str,
    remote_url: str | None,
    token: str | None = None,
) -> bytes:
    """Return the raw bytes of a managed file at the remote head, LFS resolved.

    Used by the pull's whole-list families (source-concepts.csv, scores parquet)
    where the block choice is "take the remote version": the client needs the
    actual content to write into the DB, which the (stats-only) preview omits.
    """
    _safe_ref(branch)

    def work() -> bytes:
        repo = repo_getter(uid)
        _safe_join(repo, path)  # reject a traversing path before any git use
        _ensure_repo(repo, remote_url)
        if not remote_url:
            raise GitError("mapping project is not linked to a git remote", "unknown")
        has_remote = _sync_remote_branch(repo, branch, remote_url, token)
        if not has_remote:
            raise GitError("remote branch not found", "not_found")
        remote_head = _run(repo, "rev-parse", "FETCH_HEAD", check=False).strip()
        data = _materialize_at(repo, remote_head, path, remote_url, token)
        if data is None:
            raise GitError(f"file not found at remote head: {path}", "not_found")
        return data

    async with _lock_for(repo_getter(uid)):
        return await asyncio.to_thread(work)


def _materialize_at(
    repo: Path, commit: str, path: str, remote_url: str, token: str | None
) -> bytes | None:
    """Check `path` out of `commit` and return its real bytes, LFS resolved.

    `git show <commit>:<path>` is NOT enough for an LFS-tracked file: it returns
    the 3-line pointer, since our fetches deliberately skip the smudge filter. Any
    caller that needs the actual content (and not just a content fingerprint) must
    go through here, or it silently gets the pointer text instead of the file.
    """
    _safe_join(repo, path)  # reject a traversing path before any git use
    _run(repo, "checkout", commit, "--", path, check=False)
    target = _safe_join(repo, path)
    if _crosses_link(repo, path):
        raise GitError(f"path is a symbolic link: {path}")
    if not target.is_file():
        return None
    data = target.read_bytes()
    over_http = _lfs_over_http(remote_url)
    if data[:40].startswith(b"version https://git-lfs") and (over_http or _has_git_lfs()):
        # The pointer needs smudging. `lfs pull` fetches via the origin remote,
        # which _ensure_repo set WITHOUT credentials — point it at the tokenized
        # URL for the pull, then restore the clean URL (mirrors clone_to_zip).
        ls_url = _with_credentials(remote_url, token)
        if not over_http:
            _run(repo, "lfs", "install", "--local", check=False)
        _run(repo, "remote", "set-url", "origin", ls_url, check=False)
        try:
            _lfs_pull(repo, token, ls_url, include=path)
        finally:
            _run(repo, "remote", "set-url", "origin", remote_url, check=False)
        data = target.read_bytes()
    return data


# Files a mapping-project pull merges as JSON (small — full content is returned).
#
# source-concept-ids/ rides along because the badge registry was pushed but never
# pulled: two instances allocating ids in parallel diverged silently, and those ids
# end up in generated OMOP concepts. Its merge is monotone (keep the local id on a
# collision, nextId = max), so it needs no user choice — it is applied on every
# pull like a CRDT counter.
_PULL_TEXT_FILES = (
    "mappings.json",
    ENTITY_MANIFEST,
    # A repo published before the manifest rename still carries project.json; the
    # tolerant readers accept either, so the pull must fetch either.
    "project.json",
    "source-concept-ids/entries.json",
    "source-concept-ids/ranges.json",
)

# Docs the entity owns as fields (readme / license) rather than as tree content.
# Enumerated from the commit instead of hardcoded, because the README has one file
# per language (README.md + README.<lang>.md, see writeReadmeFiles) and a fixed
# tuple would silently drop every translation.
# Twin of README_FILE_RE in apps/web/src/lib/entity-tree.ts — keep the language
# shape in sync (bare `fr` or regional `pt-BR`). They diverged once, and the
# narrower half silently dropped regional translations.
_DOCS_RE = re.compile(
    r"^(README(\.[a-z]{2,3}(-[A-Za-z]{2,4})?)?|LICENSE)\.md$", re.IGNORECASE
)


def _docs_files_at(repo: Path, commit: str) -> list[str]:
    """Root-level README/LICENSE paths present at `commit`."""
    out = _run(repo, "ls-tree", "--name-only", commit, check=False)
    return [line.strip() for line in out.splitlines() if _DOCS_RE.match(line.strip())]
# Whole-list families: too big to ship for a 3-way, so we return stats only; the
# actual bytes are pulled on resolution. (line count for CSV.)
#
# similarity-scores.parquet is NOT here: it is gitignored (re-derivable, and
# ~100 MB), so it is never in a repo. The versioned methods travel as
# similarity-scores/<method>.csv instead — listed by `_score_files_at`.
_PULL_STAT_FILES = ("source-concepts.csv",)

_SCORES_CSV_DIR = "similarity-scores"


def _score_files_at(repo: Path, commit: str) -> dict[str, str]:
    """`{path: blob oid}` of the per-method score CSVs at `commit`. Oids only:
    they tell which methods moved since BASE without reading megabytes of CSV."""
    out = _run(repo, "ls-tree", "-r", commit, "--", f"{_SCORES_CSV_DIR}/", check=False)
    files: dict[str, str] = {}
    for line in out.splitlines():
        meta, _, path = line.partition("\t")
        parts = meta.split()
        if len(parts) == 3 and parts[1] == "blob" and path.endswith(".csv"):
            files[path] = parts[2]
    return files


def _blob_at(repo: Path, commit: str, path: str) -> str | None:
    """Text content of `path` at `commit`, or None if the file is absent there.
    An unresolved LFS pointer is returned as-is (the caller decides)."""
    out = _run(repo, "show", f"{commit}:{path}", check=False)
    return out if out else None


def _csv_line_count(text: str) -> int:
    """Data-row count of a CSV (excludes the header, ignores a trailing newline)."""
    n = text.count("\n")
    if text and not text.endswith("\n"):
        n += 1
    return max(0, n - 1)  # minus the header row


# Column names the source-concepts CSV may use for the identity pair. Twin of
# VOCAB_COLUMNS/CODE_COLUMNS in apps/web/src/lib/concept-mapping/source-concepts-diff.ts.
_VOCAB_COLUMNS = ("vocabulary_id", "terminology", "terminology_name")
_CODE_COLUMNS = ("concept_code", "code")
_NAME_COLUMNS = ("concept_name", "name", "label")

# The review dialog lists the rows that moved; a full 60 000-row list would be
# pointless to scroll and expensive to ship, so we cap it and tell the client the
# list was truncated (the COUNTS above stay exact — only the listing is capped).
_MAX_LISTED_CONCEPT_CHANGES = 2000


def _key_source_concepts_named(
    text: str | None,
    column_mapping: dict | None = None,
) -> tuple[dict[str, str], dict[str, str]] | None:
    """Like `_key_source_concepts`, plus a `{key: concept_name}` map for the UI.

    The name is what makes a review meaningful — "5 concepts disappear" is only
    actionable if the user can see WHICH ones.

    `column_mapping` is the project's own `fileSourceData.columnMapping`, which
    NAMES the identity columns. It takes priority over the guessed names: a source
    CSV is the user's file, so its headers are whatever they were on import
    (`terminology_code`, …) and guessing from a fixed list mis-declared real files
    as "not comparable". The guesses remain as the fallback for a project whose
    mapping is absent or stale.
    """
    if not text or text.startswith("version https://git-lfs"):
        return None
    reader = csv.reader(io.StringIO(text))
    try:
        headers = next(reader)
    except StopIteration:
        return None
    except csv.Error:
        # Not actually delimited text: some sites export source-concepts.csv as
        # Parquet under the .csv name, and its bytes decode into stray newlines
        # the csv module rejects. Unkeyable, like an LFS pointer — not a crash.
        return None
    lower = [h.strip().lower() for h in headers]

    def find(names: tuple[str, ...], mapped: str | None = None) -> int:
        # The project's declared column wins when the CSV actually carries it.
        if mapped and mapped.strip().lower() in lower:
            return lower.index(mapped.strip().lower())
        for name in names:
            if name in lower:
                return lower.index(name)
        return -1

    mapping = column_mapping or {}
    vocab_idx = find(_VOCAB_COLUMNS, mapping.get("terminologyColumn"))
    code_idx = find(_CODE_COLUMNS, mapping.get("conceptCodeColumn"))
    if vocab_idx < 0 or code_idx < 0:
        return None
    name_idx = find(_NAME_COLUMNS, mapping.get("conceptNameColumn"))

    rows: dict[str, str] = {}
    names: dict[str, str] = {}
    # A (vocabulary, code) pair is NOT unique in a real source file: MIMIC ships
    # "Acetaminophen" and "Acetaminophen " (trailing space) as separate concepts,
    # 345 such pairs in the RiCDC export alone. Keying on the pair alone collapsed
    # them silently, under-counting the diff. A repeat gets an occurrence suffix so
    # every physical row keeps its own identity. Twin of source-concepts-diff.ts.
    seen: dict[str, int] = {}
    try:
        rows_iter = list(reader)
    except csv.Error:
        # csv parses lazily, so a binary payload can survive the header read and
        # blow up mid-iteration instead.
        return None
    for cells in rows_iter:
        if not cells:
            continue
        vocabulary = (cells[vocab_idx] if vocab_idx < len(cells) else "").strip()
        code = (cells[code_idx] if code_idx < len(cells) else "").strip()
        if not code:
            continue
        pair = f"{vocabulary}|{code}"
        n = seen.get(pair, 0)
        seen[pair] = n + 1
        key = pair if n == 0 else f"{pair}#{n}"
        rows[key] = "".join(
            c for i, c in enumerate(cells) if i not in (vocab_idx, code_idx)
        )
        if 0 <= name_idx < len(cells):
            names[key] = cells[name_idx].strip()
    return rows, names


def _key_source_concepts(text: str | None) -> dict[str, str] | None:
    """Map every row of a source-concepts CSV to ``{vocabulary|code: content}``.

    None when the file cannot be keyed (absent, an unsmudged LFS pointer, or a
    CSV without both identity columns) — the caller must then fall back to a
    whole-file choice instead of reporting a diff computed from nothing.

    Done server-side because both sides are already on disk here: shipping two
    ~5 MB CSVs to the browser just to count rows would cost more than the pull.
    """
    if not text or text.startswith("version https://git-lfs"):
        return None
    reader = csv.reader(io.StringIO(text))
    try:
        headers = next(reader)
    except (StopIteration, csv.Error):
        return None
    lower = [h.strip().lower() for h in headers]

    def find(names: tuple[str, ...]) -> int:
        for name in names:
            if name in lower:
                return lower.index(name)
        return -1

    vocab_idx = find(_VOCAB_COLUMNS)
    code_idx = find(_CODE_COLUMNS)
    if vocab_idx < 0 or code_idx < 0:
        return None

    rows: dict[str, str] = {}
    try:
        rows_iter = list(reader)
    except csv.Error:
        return None
    for cells in rows_iter:
        if not cells:
            continue
        vocabulary = (cells[vocab_idx] if vocab_idx < len(cells) else "").strip()
        code = (cells[code_idx] if code_idx < len(cells) else "").strip()
        # A row with no code has no identity — counting it would be pure churn.
        if not code:
            continue
        content = "".join(
            c for i, c in enumerate(cells) if i not in (vocab_idx, code_idx)
        )
        rows[f"{vocabulary}|{code}"] = content
    return rows


def _diff_source_concepts(
    local_csv: str | None,
    remote_csv: str | None,
    column_mapping: dict | None = None,
) -> dict[str, object]:
    """Added / removed / modified source concepts, keyed by (vocabulary, code).

    "The blob changed" is useless for a 60 000-row file — it reads the same
    whether two concepts were added or every one was replaced. This gives the
    pull UI the same +N/-M vocabulary the mappings merge already speaks.

    Both sides are keyed with the project's own `columnMapping`, so a user CSV
    keeps working whatever its headers are called.
    """
    local_keyed = _key_source_concepts_named(local_csv, column_mapping)
    remote_keyed = _key_source_concepts_named(remote_csv, column_mapping)
    if local_keyed is None or remote_keyed is None:
        return {
            "keyed": False,
            "added": 0,
            "removed": 0,
            "modified": 0,
            "unchanged": 0,
            "localTotal": len(local_keyed[0]) if local_keyed else 0,
            "remoteTotal": len(remote_keyed[0]) if remote_keyed else 0,
            "changes": [],
            "changesTruncated": False,
        }
    local, local_names = local_keyed
    remote, remote_names = remote_keyed

    added = modified = unchanged = 0
    changes: list[dict] = []

    def record(key: str, state: str, names: dict[str, str]) -> None:
        if len(changes) >= _MAX_LISTED_CONCEPT_CHANGES:
            return
        # Strip the occurrence suffix a duplicated pair carries (see the keying).
        base = key.rsplit("#", 1)[0] if "#" in key else key
        vocabulary, _, code = base.partition("|")
        changes.append(
            {
                "key": key,
                "state": state,
                "vocabulary": vocabulary,
                "code": code,
                "name": names.get(key, ""),
            }
        )

    for key, remote_content in remote.items():
        if key not in local:
            added += 1
            record(key, "add", remote_names)
        elif local[key] != remote_content:
            modified += 1
            record(key, "modify", remote_names)
        else:
            unchanged += 1
    removed = 0
    for key in local:
        if key not in remote:
            removed += 1
            # Names come from the LOCAL side here: the row is gone remotely, so
            # only we still know what it was called.
            record(key, "delete", local_names)

    return {
        "keyed": True,
        "added": added,
        "removed": removed,
        "modified": modified,
        "unchanged": unchanged,
        "localTotal": len(local),
        "remoteTotal": len(remote),
        "changes": changes,
        "changesTruncated": (added + removed + modified) > len(changes),
    }


async def pull_preview(
    repo_getter,
    uid: str,
    branch: str,
    remote_url: str | None,
    synced_oid: str | None,
    token: str | None = None,
    local_source_csv: bytes | None = None,
    source_column_mapping: dict | None = None,
) -> dict:
    """Fetch BASE (synced_oid) and REMOTE (remote head), returning the managed
    files' content for the client to 3-way merge against its own DB (LOCAL).

    JSON families (mappings/project) come back as full text; the heavy source CSV
    comes back as stats only — its bytes are fetched on resolution, not for the
    preview. LOCAL is NOT read here (the client has it in the database), with one
    exception: `local_source_csv` lets us diff the source concept list row by row
    server-side, where both sides already sit on disk.
    """
    _safe_ref(branch)
    if synced_oid is not None:
        _safe_oid(synced_oid)

    def work() -> dict:
        repo = repo_getter(uid)
        _ensure_repo(repo, remote_url)
        if not remote_url:
            raise GitError("mapping project is not linked to a git remote", "unknown")
        # Fetch both commits' trees + LFS for the CSV line count. This is the one
        # place we DO want file contents (unlike sync_state), so smudge LFS.
        has_remote = _sync_remote_branch(repo, branch, remote_url, token)
        if not has_remote:
            raise GitError("remote branch not found", "not_found")
        remote_head = _run(repo, "rev-parse", "FETCH_HEAD", check=False).strip()
        ls_url = _with_credentials(remote_url, token)
        if synced_oid:
            _run(repo, "fetch", "-q", ls_url, synced_oid, token=token,
                 env_extra={"GIT_LFS_SKIP_SMUDGE": "1"}, check=False)

        def side(commit: str | None) -> dict:
            if not commit:
                return {"files": {}, "stats": {}, "scoreFiles": {}}
            files: dict[str, str | None] = {}
            for name in _PULL_TEXT_FILES:
                files[name] = _blob_at(repo, commit, name)
            # README/LICENSE ride along as text: they are small, and the client
            # merges them like any other field the entity owns.
            for name in _docs_files_at(repo, commit):
                files[name] = _blob_at(repo, commit, name)
            stats: dict[str, dict] = {}
            for name in _PULL_STAT_FILES:
                # The git blob oid uniquely fingerprints the file's content at this
                # commit (for an LFS file, the blob IS the pointer, whose oid changes
                # iff the tracked content changes). Comparing base↔remote oids tells
                # us "did the remote change this file" WITHOUT smudging the LFS blob —
                # a row count would need the real content (expensive, and impossible
                # here since we skip smudge). So oid is the reliable "changed" signal.
                oid = _run(repo, "rev-parse", f"{commit}:{name}", check=False).strip() or None
                if oid is None:
                    stats[name] = {"present": False}
                    continue
                raw = _blob_at(repo, commit, name)
                stat: dict = {"present": True, "oid": oid}
                if raw and raw.startswith("version https://git-lfs"):
                    stat["lfs"] = True
                    for line in raw.splitlines():
                        if line.startswith("size "):
                            stat["byteSize"] = int(line.split(" ", 1)[1] or 0)
                elif raw is not None:
                    stat["byteSize"] = len(raw.encode("utf-8", "ignore"))
                    if name.endswith(".csv"):
                        stat["rowCount"] = _csv_line_count(raw)  # only when not LFS
                stats[name] = stat
            return {"files": files, "stats": stats, "scoreFiles": _score_files_at(repo, commit)}

        # Row-level source-concept diff: LOCAL (from the DB blob) vs REMOTE, so
        # the UI can say "+2 / -5 concepts" instead of "the file changed".
        #
        # Materialised, not `git show`: the CSV is routinely LFS-tracked (it is the
        # big file in a mapping-project repo), and `git show` hands back the 3-line
        # pointer, which cannot be keyed — the diff then reported "not comparable"
        # for exactly the repos that need it most.
        remote_csv_bytes = (
            _materialize_at(repo, remote_head, "source-concepts.csv", remote_url, token)
            if remote_head
            else None
        )
        remote_csv = (
            remote_csv_bytes.decode("utf-8", "replace") if remote_csv_bytes else None
        )
        source_concepts_diff = _diff_source_concepts(
            local_source_csv.decode("utf-8", "replace") if local_source_csv else None,
            remote_csv,
            source_column_mapping,
        )

        return {
            "branch": branch,
            "remoteHead": remote_head,
            "syncedOid": synced_oid,
            "base": side(synced_oid),
            "remote": side(remote_head),
            "sourceConceptsDiff": source_concepts_diff,
        }

    async with _lock_for(repo_getter(uid)):
        return await asyncio.to_thread(work)


# --- 3-way pull, every scope -------------------------------------------------
#
# The pull of any versioned entity is a merge over its export tree
# (docs/design/collaborative-versioning-plan.md §9.2): BASE = the sync anchor,
# REMOTE = the remote head, LOCAL = the export as it stands now. `three_way`
# describes what came in; `merged_tree` builds the tree the client re-imports.

_THREE_WAY_TEXT_MAX = 2 * 1024 * 1024


def _blob_oid(data: bytes) -> str:
    """git's blob id of `data` (sha1 of "blob <len>\\0" + data), so a local file
    compares with the trees' entries without writing it into the repository."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _zip_files(zip_bytes: bytes) -> dict[str, bytes]:
    return read_archive(zip_bytes, settings.max_export_tree_memory_mb * 1024 * 1024)


def _tree_oids(repo: Path, commit: str | None) -> dict[str, str]:
    if not commit:
        return {}
    out = _run(repo, "ls-tree", "-r", commit, check=False)
    oids: dict[str, str] = {}
    for line in out.splitlines():
        meta, _, path = line.partition("\t")
        parts = meta.split()
        if len(parts) == 3 and parts[1] == "blob":
            oids[path] = parts[2]
    return oids


def _is_ancestor(repo: Path, commit: str, of: str) -> bool:
    """True when `commit` is `of` or one of its ancestors."""
    proc = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", commit, of],
        capture_output=True, timeout=_GIT_TIMEOUT, env=_git_env(),
    )
    return proc.returncode == 0


def _blob_bytes(repo: Path, oid: str) -> bytes | None:
    """A blob's raw bytes (`_run` decodes as text, which a binary file breaks)."""
    proc = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "blob", oid],
        capture_output=True, timeout=_GIT_TIMEOUT, env=_git_env(),
    )
    return proc.stdout if proc.returncode == 0 else None


_LFS_OID_RE = re.compile(rb"^oid sha256:([0-9a-f]{64})$", re.MULTILINE)


def _lfs_pointer_oid(data: bytes | None) -> str | None:
    """The sha256 an LFS pointer blob names, or None when `data` is not one."""
    if data is None or len(data) > _LFS_POINTER_MAX_BYTES or not data.startswith(_LFS_POINTER_PREFIX):
        return None
    m = _LFS_OID_RE.search(data)
    return m.group(1).decode() if m else None


def _content_id(data: bytes | None) -> str | None:
    """`sha256:<hex>` of a file's content; an LFS pointer gives the id it names."""
    if data is None:
        return None
    return f"sha256:{_lfs_pointer_oid(data) or hashlib.sha256(data).hexdigest()}"


def _local_id(data: bytes | None, like: str) -> str | None:
    """The id of a local file in the form `like` has (a git blob oid, or a
    `sha256:` content id for an LFS file), for comparing with it."""
    if like.startswith("sha256:"):
        return _content_id(data)
    return _blob_oid(data) if data is not None else None


class LocalChangedError(GitError):
    """The local export moved since the three-way the decisions were made on."""

    def __init__(self, paths: list[str]) -> None:
        super().__init__("the local content changed since the pull was prepared", "local_changed")
        self.paths = paths


def _as_text(data: bytes | None) -> str | None:
    if data is None or len(data) > _THREE_WAY_TEXT_MAX or b"\0" in data[:8192]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


async def three_way(
    repo_getter, uid: str, zip_bytes: bytes, branch: str, remote_url: str | None,
    synced_oid: str | None, token: str | None = None,
) -> dict:
    """Every file the remote changed since BASE, with its three versions: text
    when it is text and not too large, else only the blob ids (the client then
    offers the file whole). A file stored in LFS is always whole, its three ids
    the content's sha256 (`sha256:<hex>`), and `merged_tree` materialises what
    is taken. Each file's `localOid` is what `merged_tree` checks the local
    export against before applying a decision computed on it."""
    _safe_ref(branch)
    if synced_oid is not None:
        _safe_oid(synced_oid)

    def work() -> dict:
        repo = repo_getter(uid)
        _ensure_repo(repo, remote_url)
        if not remote_url:
            raise GitError("entity is not linked to a git remote", "unknown")
        if not _sync_remote_branch(repo, branch, remote_url, token):
            raise GitError("remote branch not found", "not_found")
        remote_head = _run(repo, "rev-parse", "FETCH_HEAD", check=False).strip() or None
        if synced_oid:
            _run(repo, "fetch", "-q", _with_credentials(remote_url, token), synced_oid,
                 token=token, env_extra={"GIT_LFS_SKIP_SMUDGE": "1"}, check=False)
        base = _tree_oids(repo, synced_oid)
        remote = _tree_oids(repo, remote_head)
        local = _zip_files(zip_bytes)
        files = []
        for path in sorted(set(base) | set(remote)):
            if base.get(path) == remote.get(path):
                continue
            local_bytes = local.get(path)
            base_bytes = _blob_bytes(repo, base[path]) if path in base else None
            remote_bytes = _blob_bytes(repo, remote[path]) if path in remote else None
            lfs = _lfs_pointer_oid(base_bytes) is not None or _lfs_pointer_oid(remote_bytes) is not None
            if lfs:
                # The trees hold pointers and the export real content: compare
                # them all by the content's sha256, the id a pointer names.
                entry: dict = {
                    "path": path,
                    "baseOid": _content_id(base_bytes),
                    "localOid": _content_id(local_bytes),
                    "remoteOid": _content_id(remote_bytes),
                    "binary": True,
                }
                files.append(entry)
                continue
            entry = {
                "path": path,
                "baseOid": base.get(path),
                "localOid": _blob_oid(local_bytes) if local_bytes is not None else None,
                "remoteOid": remote.get(path),
            }
            texts = {
                "base": _as_text(base_bytes),
                "remote": _as_text(remote_bytes),
                "local": _as_text(local_bytes),
            }
            binary = any(
                texts[side] is None and present
                for side, present in (("base", path in base), ("remote", path in remote), ("local", local_bytes is not None))
            )
            entry["binary"] = binary
            if not binary:
                entry.update(texts)
            files.append(entry)
        return {"branch": branch, "remoteHead": remote_head, "syncedOid": synced_oid, "files": files}

    async with _lock_for(repo_getter(uid)):
        return await asyncio.to_thread(work)


async def merged_tree(
    repo_getter, uid: str, zip_bytes: bytes, branch: str, remote_url: str | None,
    remote_head: str, overrides: dict[str, dict], token: str | None = None,
) -> bytes:
    """The local export with the pull's decisions applied, as a ZIP: per path,
    `{"text": …}` writes that content, `{"remote": true}` takes the file as it is
    at `remote_head` (LFS resolved), `{"delete": true}` removes it. An op's
    `localOid` is the file's id in the three-way the decision was made on (null:
    absent); a file that has since changed locally refuses the whole tree with
    `LocalChangedError`, so an edit made meanwhile is never overwritten."""
    _safe_ref(branch)
    _safe_oid(remote_head)

    def work() -> bytes:
        repo = repo_getter(uid)
        _ensure_repo(repo, remote_url)
        if not remote_url:
            raise GitError("entity is not linked to a git remote", "unknown")
        has_remote = _sync_remote_branch(repo, branch, remote_url, token)
        if any(op.get("remote") for op in overrides.values()) and not (
            has_remote and _is_ancestor(repo, remote_head, "FETCH_HEAD")
        ):
            raise GitError("the pull's remote commit is not on the remote branch any more", "not_found")
        files = _zip_files(zip_bytes)
        changed = [
            path for path, op in overrides.items()
            if "localOid" in op and (op["localOid"] or None) != _local_id(files.get(path), op["localOid"] or "")
        ]
        if changed:
            raise LocalChangedError(sorted(changed))
        for path, op in overrides.items():
            _safe_join(repo, path)
            if op.get("delete"):
                files.pop(path, None)
            elif "text" in op:
                files[path] = str(op["text"]).encode("utf-8")
            elif op.get("remote"):
                data = _materialize_at(repo, remote_head, path, remote_url, token)
                if data is None:
                    files.pop(path, None)
                else:
                    files[path] = data
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            for path in sorted(files):
                zf.writestr(path, files[path])
        return out.getvalue()

    async with _lock_for(repo_getter(uid)):
        return await asyncio.to_thread(work)


# Shipping megabytes to the browser (and diffing them, LCS is O(n²)) would freeze
# the UI, so an oversized text file is truncated to a preview rather than dropped:
# the user still sees the head of a big CSV/JSON instead of "too large".
_DIFF_MAX_BYTES = 256 * 1024
_DIFF_MAX_LINES = 1000
# For an oversized *modified* file we don't truncate by position (that hides any
# change past line 1000); instead we condense to just the changed blocks + a few
# context lines — the first _DIFF_MAX_HUNKS of them — like GitHub's big-file view.
_DIFF_HUNK_CONTEXT = 3
_DIFF_MAX_HUNKS = 1000
# difflib is ~O(n·m); on a huge file where most lines differ it can take minutes.
# Above this line count on either side we don't attempt a hunk diff and fall back
# to the head preview, keeping the request responsive. _condense_hunks trims the
# common prefix/suffix first, so a large-but-barely-changed file (the usual case
# for a generated mappings.json) costs almost nothing and this cap only bites when
# the content genuinely differs throughout.
_DIFF_HUNK_MAX_LINES = 200_000
# The cap above is on the RAW size, which the affix trim usually reduces to
# nothing — but only when the changes are clustered. Scattered edits (one changed
# line in each of ~1500 JSON objects) trim to almost the whole file and difflib
# then runs for minutes: measured 1.7s at 2k lines, 14s at 4k, 110s at 8k, i.e.
# quadratic. So cap the CORE that actually reaches difflib; past this we can't
# show a diff at all and the viewer offers a download instead.
_DIFF_HUNK_MAX_CORE_LINES = 3_000


def _normalize_eol(text: str) -> str:
    """Collapse CRLF/CR to LF so a file that only changed line endings doesn't show
    as modified (and doesn't blow up difflib into its O(n²) worst case, where every
    line differs by a trailing \\r). Line-ending style is not a meaningful diff for
    the text files we version."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _diff_payload(text: str) -> tuple[str, bool, bool]:
    """(content, truncated, binary) for one side of a diff. Binary content is
    dropped (no preview); oversized text is truncated to the first _DIFF_MAX_LINES
    lines or _DIFF_MAX_BYTES bytes, whichever comes first, with truncated=True."""
    if "\x00" in text[:8192]:
        return "", False, True
    over_bytes = len(text.encode("utf-8", errors="ignore")) > _DIFF_MAX_BYTES
    lines = text.split("\n")
    over_lines = len(lines) > _DIFF_MAX_LINES
    if not over_bytes and not over_lines:
        return text, False, False
    # Cap by lines first, then hard-cap bytes in case a few lines are huge.
    preview = "\n".join(lines[:_DIFF_MAX_LINES])
    if len(preview.encode("utf-8", errors="ignore")) > _DIFF_MAX_BYTES:
        preview = preview.encode("utf-8", errors="ignore")[:_DIFF_MAX_BYTES].decode("utf-8", errors="ignore")
    return preview, True, False


def _condense_hunks(old_text: str, new_text: str) -> tuple[str, str, bool] | None:
    """Condense a large file's diff to just the changed blocks + context, so the
    viewer shows every real change (even past line 1000) instead of a positional
    head-of-file preview. Returns (old_condensed, new_condensed, truncated), where
    each side is the changed regions joined by "@@ …" markers; truncated is True
    when more than _DIFF_MAX_HUNKS change groups were dropped. Returns None when
    the changes are too scattered to diff in reasonable time (see
    _DIFF_HUNK_MAX_CORE_LINES) — the caller then reports the file as undiffable.

    Both sides share the same marker lines, so Monaco renders them as identical
    context and only the real +/- lines get highlighted."""
    old_lines = old_text.split("\n")
    new_lines = new_text.split("\n")
    ctx = _DIFF_HUNK_CONTEXT

    # Trim the common prefix/suffix before diffing. difflib is ~O(n*m), and these
    # files are generated: a 59 000-line mappings.json where 3 blocks changed still
    # cost 5.5s to diff line-by-line, because every identical line was compared.
    # Skipping the untouched head and tail leaves ~80 lines and takes 13ms.
    # Offsets are added back below so the @@ markers keep their real line numbers.
    head = 0
    while head < len(old_lines) and head < len(new_lines) and old_lines[head] == new_lines[head]:
        head += 1
    tail = 0
    while (
        tail < min(len(old_lines), len(new_lines)) - head
        and old_lines[len(old_lines) - 1 - tail] == new_lines[len(new_lines) - 1 - tail]
    ):
        tail += 1
    core_old = old_lines[head : len(old_lines) - tail]
    core_new = new_lines[head : len(new_lines) - tail]

    # Bail out BEFORE difflib when the trim left too much: this is the only place
    # the quadratic cost is knowable, and past the cap it runs for minutes with
    # nothing to show for it. None tells the caller to offer a download instead.
    if max(len(core_old), len(core_new)) > _DIFF_HUNK_MAX_CORE_LINES:
        return None

    opcodes = [
        (tag, o1 + head, o2 + head, n1 + head, n2 + head)
        for tag, o1, o2, n1, n2 in difflib.SequenceMatcher(
            a=core_old, b=core_new, autojunk=False
        ).get_opcodes()
    ]

    # Group each change with its surrounding context, merging groups whose context
    # windows touch, so adjacent edits read as one block rather than many tiny ones.
    ranges: list[tuple[int, int, int, int]] = []  # (o1, o2, n1, n2) inclusive-exclusive
    for tag, o1, o2, n1, n2 in opcodes:
        if tag == "equal":
            continue
        lo_o, hi_o = max(0, o1 - ctx), min(len(old_lines), o2 + ctx)
        lo_n, hi_n = max(0, n1 - ctx), min(len(new_lines), n2 + ctx)
        if ranges and lo_o <= ranges[-1][1] and lo_n <= ranges[-1][3]:
            po1, _, pn1, _ = ranges[-1]
            ranges[-1] = (po1, hi_o, pn1, hi_n)
        else:
            ranges.append((lo_o, hi_o, lo_n, hi_n))

    truncated = len(ranges) > _DIFF_MAX_HUNKS
    ranges = ranges[:_DIFF_MAX_HUNKS]

    old_out: list[str] = []
    new_out: list[str] = []
    for o1, o2, n1, n2 in ranges:
        marker = f"@@ -{o1 + 1},{o2 - o1} +{n1 + 1},{n2 - n1} @@"
        old_out.append(marker)
        new_out.append(marker)
        old_out.extend(old_lines[o1:o2])
        new_out.extend(new_lines[n1:n2])
    return "\n".join(old_out), "\n".join(new_out), truncated


async def diff(repo_getter, uid: str, zip_bytes: bytes, branch: str, path: str, remote_url: str | None, token: str | None = None, full: bool = False, old_path: str | None = None) -> dict:
    """Old (remote HEAD) vs new (export) content for one file in the export tree.

    Oversized/binary files return no content (too_large/binary flags) so the
    viewer never tries to render a multi-megabyte or non-text diff.

    `full` skips every size guard and returns both sides verbatim. It is for
    callers that PARSE the content rather than render it (the mappings review
    table, which keys JSON objects by mapping key): a condensed or head-truncated
    payload is not valid JSON, and in server mode the client has no export ZIP of
    its own to read the local side from.

    `old_path` is the pre-rename path, as reported by the status endpoint. A
    renamed file only exists at HEAD under its OLD name, so looking it up by
    `path` would come back empty and render the whole file as added — the left
    pane blank. Git pairs a rename by similarity, not equality, so the content
    can legitimately differ too, and that before/after is the whole point."""
    _safe_ref(branch)

    def work() -> dict:
        repo = repo_getter(uid)
        _safe_join(repo, path)  # reject a traversing path before any git/FS use
        head_path = path
        if old_path:
            _safe_join(repo, old_path)  # same traversal guard for the caller-supplied source
            head_path = old_path
        _ensure_repo(repo, remote_url)
        _sync_remote_branch(repo, branch, remote_url, token)
        old_raw = _run(repo, "show", f"HEAD:{head_path}", check=False)
        _unpack_zip_into(zip_bytes, repo)
        new_file = _safe_join(repo, path)
        new_raw = new_file.read_text(encoding="utf-8", errors="replace") if new_file.is_file() else ""
        # Derived from this file alone, NOT from `git add -A` + porcelain status:
        # the caller may hand us a ZIP holding only the requested file (assembling
        # a real project's whole export costs ~38 MB per diff click), and since
        # _unpack_zip_into wipes the tree first, a global status would then report
        # every other file as deleted. Presence on each side is all we need here.
        # ls-tree prints a line only when the path exists at HEAD. (`cat-file -e`
        # is no good here: _run swallows the exit code under check=False, so a
        # missing file and an empty one both come back as "".)
        had_old = bool(
            _run(repo, "ls-tree", "--name-only", "HEAD", "--", head_path, check=False).strip()
        )
        has_new = new_file.is_file()
        change_type = (
            "renamed"
            if old_path and had_old and has_new
            else "modified" if had_old and has_new else "added" if has_new else "deleted"
        )
        # HEAD content of an LFS-tracked file is just its pointer (we fetch with
        # SKIP_SMUDGE), so a text diff against it is meaningless — flag as binary.
        if old_raw.startswith("version https://git-lfs"):
            old_raw = ""
            old_is_lfs = True
        else:
            old_is_lfs = False
        # Verbatim, before any guard: the caller parses this rather than rendering
        # it, so truncating would hand it invalid JSON (see the `full` docstring).
        if full:
            return {
                "path": path,
                "changeType": change_type,
                "oldContent": old_raw,
                "newContent": new_raw,
                "truncated": False,
                "truncationMode": "none",
                "binary": old_is_lfs,
                **({"oldPath": old_path} if old_path else {}),
            }
        # Byte-identical already? Then git flags "modified" for a reason unrelated
        # to content: a storage-mode switch (a file committed as plain text that
        # .gitattributes now routes through the Git LFS clean filter — HEAD blob =
        # text, working tree = pointer), or an index entry that has not caught up
        # with a rewritten working tree. Which one it is cannot be told from here,
        # so the viewer reports the fact and leaves the cause out. Distinguished
        # from a pure line-ending change, which we CAN identify.
        content_identical = old_raw == new_raw and not old_is_lfs
        # Compare content, not line-ending style: normalize before diffing so an
        # export that rewrote CRLF→LF (or vice-versa) doesn't read as "modified"
        # (and doesn't push difflib into its O(n²) every-line-differs worst case).
        old_raw = _normalize_eol(old_raw)
        new_raw = _normalize_eol(new_raw)
        old, old_trunc, old_bin = _diff_payload(old_raw)
        new, new_trunc, new_bin = _diff_payload(new_raw)
        old_bin = old_bin or old_is_lfs
        binary = old_bin or new_bin
        oversized = old_trunc or new_trunc

        def result(content_old: str, content_new: str, mode: str, trunc: bool) -> dict:
            return {
                "path": path,
                "changeType": change_type,
                "oldContent": content_old,
                "newContent": content_new,
                "truncated": trunc,
                "truncationMode": mode,
                "binary": binary,
                **({"oldPath": old_path} if old_path else {}),
            }

        # Git flags "modified" but the content is unchanged — show a plain notice
        # instead of an empty diff. Two sub-cases, distinguished for a clearer
        # message: identical bytes (storage-mode switch, e.g. text→LFS) vs identical
        # only after normalizing line endings (CRLF↔LF). Done before difflib, which
        # is slow on huge inputs even when they're identical.
        if not binary and old_raw == new_raw:
            return result("", "", "no_content_change" if content_identical else "eol_only", False)

        # Oversized text file modified in place: condense to just the changed blocks
        # so every real change is visible (not only the head). Skip for binary/LFS,
        # pure add/delete (nothing to compare), or files so large difflib would hang
        # — those fall back to the head preview below.
        both_sides = bool(old_raw) and bool(new_raw)
        within_hunk_budget = (
            old_raw.count("\n") < _DIFF_HUNK_MAX_LINES and new_raw.count("\n") < _DIFF_HUNK_MAX_LINES
        )
        if not binary and oversized and both_sides and within_hunk_budget:
            condensed = _condense_hunks(old_raw, new_raw)
            if condensed is not None:
                old_h, new_h, hunk_trunc = condensed
                return result(old_h, new_h, "hunks", hunk_trunc)
            # Too scattered to condense. A head preview would be a lie here (the
            # changes are everywhere, not in the first 1000 lines), so show no
            # content and let the viewer offer the full file as a download.
            return result("", "", "too_large", True)

        return result(old, new, "head" if oversized else "none", oversized)

    async with _lock_for(repo_getter(uid)):
        return await asyncio.to_thread(work)


async def commit_push(
    repo_getter,
    uid: str,
    zip_bytes: bytes,
    branch: str,
    message: str,
    remote_url: str | None,
    token: str | None,
    paths: list[str] | None = None,
    synced_oid: str | None = None,
    reviewed_oid: str | None = None,
    push_branch: str | None = None,
) -> dict:
    """Unpack the export and commit the selected files (all if paths is None) on
    top of the fetched remote branch, then push. Push-only flow.

    With `push_branch` the commit goes to that new branch instead, started from
    the remote `branch` — what a merge request proposes into `branch`. The same
    pull-first guard applies: a proposal built on an out-of-date base would ask
    the forge to revert what others pushed meanwhile.

    Guard against clobbering un-pulled remote work: the commit is built on top of
    the fetched remote head from the LOCAL export, which does NOT contain whatever
    the remote gained since our anchor. Pushing that would fast-forward the remote
    and silently drop those changes. So if the remote moved past our anchor,
    refuse with a `pull_required` GitError — the user must pull first.

    The anchor here is the DECISION cursor (`reviewed_oid`), falling back to the
    content one. A partial pull deliberately leaves `synced_oid` behind — the
    user took some items and kept their own version of the rest — so gating on
    content alone would refuse every subsequent push while the UI reads "up to
    date", with no escape but the complete pull they just declined. Having
    deliberated over the commit is what makes pushing safe: nothing on the remote
    is unseen, and the items they kept are exactly what they mean to push.
    """
    _safe_ref(branch)
    if push_branch is not None:
        _safe_ref(push_branch)
    if synced_oid is not None:
        _safe_oid(synced_oid)
    if reviewed_oid is not None:
        _safe_oid(reviewed_oid)

    def work() -> dict:
        repo = repo_getter(uid)
        _ensure_repo(repo, remote_url)
        has_remote = _sync_remote_branch(repo, branch, remote_url, token)
        # Refuse to push over un-pulled remote changes (see docstring). Any move of
        # the remote head off our anchor — fast-forward or diverged — means the local
        # export lacks remote content, so pushing would drop it. Only guard when we
        # have an anchor; a first push (no anchor / no remote branch) is allowed.
        anchor = reviewed_oid or synced_oid
        if has_remote and anchor:
            remote_head = _run(repo, "rev-parse", "FETCH_HEAD", check=False).strip()
            if remote_head and remote_head != anchor:
                raise GitError("remote has changes you don't have; pull first", "pull_required")
        _unpack_zip_into(zip_bytes, repo)
        if paths is None:
            _run(repo, "add", "-A")
        else:
            # Stage only the chosen paths. Unlisted export files stay untracked
            # (not committed); an unlisted file that exists in the remote HEAD is
            # left as-is (still tracked at its remote version), so unchecking it
            # neither commits nor deletes it.
            _stage_paths(repo, paths)
        # Commit reflects the index, so gate on staged changes (a selective stage
        # can leave untracked files in the tree that must not count as "to commit").
        staged = _run(repo, "diff", "--cached", "--name-only").strip()
        if not staged:
            return {"committed": False, "pushed": False, "nothingToCommit": True}
        base_head = _run(repo, "rev-parse", "-q", "--verify", "HEAD", check=False).strip() or None
        if push_branch:
            # Same index, on the proposal branch: the local base branch stays at
            # the remote head for the next status.
            _run(repo, "checkout", "-q", "-B", push_branch)
        target = push_branch or branch
        pushed = False
        try:
            _run(repo, "commit", "-q", "-m", message)
            head = _run(repo, "rev-parse", "HEAD").strip()
            if remote_url:
                _reject_internal_host(remote_url)
                push_url = _with_credentials(remote_url, token)
                env = _push_env(repo, push_url, head, base_head)
                _run(repo, "push", push_url, f"{target}:{target}", token=token, env_extra=env)
                pushed = True
        finally:
            if push_branch:
                # Back on the base branch AT the remote head, whatever happened: a
                # bare `checkout -B branch` would move it onto the proposal commit.
                if base_head:
                    _run(repo, "checkout", "-q", "-f", "-B", branch, base_head, check=False)
                else:
                    # No base commit: the base branch goes back to unborn, empty index.
                    _run(repo, "symbolic-ref", "HEAD", f"refs/heads/{branch}", check=False)
                    _run(repo, "update-ref", "-d", f"refs/heads/{branch}", check=False)
                    _run(repo, "read-tree", "--empty", check=False)
        return {
            "committed": True,
            "pushed": pushed,
            "nothingToCommit": False,
            "branch": target,
            "commit": {"oid": head, "message": message},
        }

    async with _lock_for(repo_getter(uid)):
        return await asyncio.to_thread(work)


async def branches(repo_getter, uid: str, remote_url: str | None, token: str | None) -> dict:
    """List branches on the remote (fallback to local) plus the current branch."""

    def work() -> dict:
        repo = repo_getter(uid)
        _ensure_repo(repo, remote_url)
        names: list[str] = []
        if remote_url:
            _reject_internal_host(remote_url)
            ls_url = _with_credentials(remote_url, token)
            out = _run(repo, "ls-remote", "--heads", ls_url, token=token, check=False)
            for line in out.splitlines():
                if "refs/heads/" in line:
                    names.append(line.split("refs/heads/", 1)[1].strip())
        if not names:
            out = _run(repo, "branch", "--format=%(refname:short)", check=False)
            names = [b.strip() for b in out.splitlines() if b.strip()]
        current = _run(repo, "rev-parse", "--abbrev-ref", "HEAD", check=False).strip()
        return {"branches": sorted(set(names)), "current": current or None}

    async with _lock_for(repo_getter(uid)):
        return await asyncio.to_thread(work)


async def verify_remote(url: str, token: str | None) -> dict:
    """Check that the remote exists and is reachable with the given credentials,
    without cloning. Returns {ok, branches, default}. Raises GitError otherwise,
    so the caller can refuse to persist an unreachable/unauthorized link."""

    def work() -> dict:
        cleaned = _clean_url(url)
        _reject_internal_host(cleaned)
        ls_url = _with_credentials(cleaned, token)
        proc = subprocess.run(
            ["git", "ls-remote", "--symref", ls_url, "HEAD"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
            env=_git_env(),
        )
        if proc.returncode != 0:
            error = _failure(proc.stderr.strip() or "remote not reachable", token, [cleaned])
            # A private repo probed without a token reads as auth_failed; signal
            # "token required" so the UI can ask for one rather than just erroring.
            if error.code == "auth_failed" and not token:
                error.code = "auth_required"
            raise error
        default = None
        branches_found: list[str] = []
        for line in proc.stdout.splitlines():
            if line.startswith("ref:") and "refs/heads/" in line:
                default = line.split("refs/heads/", 1)[1].split()[0].strip()
            elif "refs/heads/" in line:
                branches_found.append(line.split("refs/heads/", 1)[1].strip())
        return {"ok": True, "branches": sorted(set(branches_found)), "default": default}

    return await asyncio.to_thread(work)


@dataclass(frozen=True)
class LfsShortfall:
    """LFS-tracked files a clone could not fetch, dropped from its tree.

    `reason`: lfs-missing (an ssh remote and no git-lfs binary), auth, tls
    (the certificate was refused) or download (anything else)."""

    count: int
    reason: str

    def header(self) -> str:
        return f"{self.count};{self.reason}"


class ClonedTree(NamedTuple):
    data: bytes
    oid: str | None
    lfs_shortfall: LfsShortfall | None


def _resolve_clone_lfs(repo: Path, cleaned: str, clone_url: str, token: str | None) -> LfsShortfall | None:
    """Replace the clone's LFS pointers by their content; what could not be fetched
    is dropped and reported.

    _git_env() isolates git from the host config, so the smudge filter never ran
    during the clone: a tracked file would otherwise land in the ZIP as a 3-line
    pointer and import as an empty source. Best-effort: a partial LFS failure must
    not lose the rest of the tree."""
    if not (repo / ".gitattributes").is_file():
        return None
    over_http = _lfs_over_http(cleaned)
    if over_http or _has_git_lfs():
        if not over_http:
            _run(repo, "lfs", "install", "--local", check=False)
        failure = _lfs_pull(repo, token, clone_url)
        # LFS authenticates separately from git itself, against the repo's own
        # /info/lfs batch API — and GitLab rejects the `oauth2:<token>` form there
        # that it accepts for clone. So a PUBLIC repo cloned WITH a stored token
        # (any token for that host, saved for an unrelated private repo) cloned
        # fine and then failed every LFS object with "Authentication required".
        # Retry anonymously: a public repo needs no credentials, and this is
        # exactly the case where they are what breaks it.
        if failure == "auth" and token:
            _run(repo, "remote", "set-url", "origin", cleaned, check=False)
            failure = _lfs_pull(repo, None, cleaned)
    else:
        logger.warning(
            "git-lfs is not installed; every LFS-tracked file in %s stays a pointer "
            "and is left out of the import", _scrub(cleaned, token),
        )
        failure = "lfs-missing"
    # Whatever the reason, an unresolved pointer must not be handed back as if it
    # were the file: it imports as a 130-byte blob that every reader then fails
    # on, far from here and with nothing naming the cause.
    dropped = _drop_unresolved_lfs_pointers(repo)
    if not dropped:
        return None
    return LfsShortfall(dropped, failure if failure in ("lfs-missing", "auth", "tls") else "download")


async def clone_to_zip(url: str, branch: str, token: str | None) -> ClonedTree:
    """Shallow-clone a remote into a temp dir and return its tree as a ZIP.

    Used by the import flow in server mode (replaces the in-browser
    isomorphic-git clone, so no CORS proxy is needed). The .git dir is excluded
    — the caller treats the result as an importable export tree. `oid` is
    the HEAD commit of the clone, so the caller can anchor the new entity's
    git_sync_state to it (it IS the base we imported from → later pushes to the
    same remote are detected as "behind" against this anchor). `lfs_shortfall`
    says which LFS files were left out, so the import can say so too.
    """
    if branch:
        _safe_ref(branch)

    def work() -> ClonedTree:
        import tempfile

        tmp = Path(tempfile.mkdtemp(prefix="linkr-clone-"))
        try:
            cleaned = _clean_url(url)
            _reject_internal_host(cleaned)
            clone_url = _with_credentials(cleaned, token)
            args = ["clone", "--depth", "1", "--single-branch"]
            if branch:
                args += ["--branch", branch]
            args += [clone_url, str(tmp / "repo")]
            # Run from tmp (not an existing repo) — plain `git clone`.
            proc = subprocess.run(
                ["git", *args], capture_output=True, text=True, timeout=_GIT_TIMEOUT, env=_git_env()
            )
            if proc.returncode != 0:
                raise _failure(proc.stderr.strip(), token, [cleaned])
            repo = tmp / "repo"
            shortfall = _resolve_clone_lfs(repo, cleaned, clone_url, token)
            cloned_oid = _run(repo, "rev-parse", "HEAD", check=False).strip() or None
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for p in _tree_files(repo):
                    zf.write(p, p.relative_to(repo).as_posix())
                    if buf.tell() > settings.max_export_tree_memory_mb * 1024 * 1024:
                        raise _too_large("the repository is too large to clone here", _MEMORY_BOUND)
            return ClonedTree(buf.getvalue(), cloned_oid, shortfall)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    return await asyncio.to_thread(work)


async def read_remote_file(url: str, branch: str, path: str, token: str | None, max_bytes: int) -> bytes | None:
    """One file at the tip of a remote branch, or None when the branch has no such file.

    Goes through git rather than the host's REST API so that a token scoped for git
    alone (GitLab's read_repository, which the raw-file API refuses) is enough — the
    same token every other git op of this user on this host already uses.
    """
    if branch:
        _safe_ref(branch)
    if not path or path.startswith(("-", "/")) or ".." in path.split("/"):
        raise GitError(f"invalid path: {path!r}", "unknown")

    def work() -> bytes | None:
        import tempfile

        tmp = Path(tempfile.mkdtemp(prefix="linkr-read-"))
        try:
            cleaned = _clean_url(url)
            _reject_internal_host(cleaned)
            # A partial clone brings commit and trees only; the one blob read below
            # is then fetched on demand. A server without partial clone ignores the
            # filter (with a warning) and sends the whole tip, which still works.
            args = ["clone", "--depth", "1", "--single-branch", "--no-checkout", "--filter=blob:none"]
            if branch:
                args += ["--branch", branch]
            args += [_with_credentials(cleaned, token), str(tmp / "repo")]
            proc = subprocess.run(
                ["git", *args], capture_output=True, text=True, timeout=_GIT_TIMEOUT, env=_git_env()
            )
            if proc.returncode != 0:
                raise _failure(proc.stderr.strip(), token, [cleaned])
            repo = tmp / "repo"
            if not _run(repo, "rev-parse", "--verify", "--quiet", f"HEAD:{path}", check=False).strip():
                return None
            size = _run(repo, "cat-file", "-s", f"HEAD:{path}", token=token).strip()
            if int(size) > max_bytes:
                raise GitError(f"{path} is larger than {max_bytes} bytes", "unknown")
            blob = subprocess.run(
                ["git", "cat-file", "blob", f"HEAD:{path}"],
                cwd=repo, capture_output=True, timeout=_GIT_TIMEOUT, env=_git_env(), check=True,
            )
            return blob.stdout
        except subprocess.TimeoutExpired as exc:
            raise GitError("git timed out reading the remote", "network") from exc
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    return await asyncio.to_thread(work)


# Repo-getter bindings per scope (passed to the generic ops above).
def project_repo_getter(uid: str) -> Path:
    return _project_repo(uid)


def workspace_repo_getter(uid: str) -> Path:
    return _workspace_repo(uid)


def mapping_project_repo_getter(uid: str) -> Path:
    return _mapping_project_repo(uid)


def sql_collection_repo_getter(uid: str) -> Path:
    return _sql_collection_repo(uid)


def etl_pipeline_repo_getter(uid: str) -> Path:
    return _entity_repo("etl-pipelines", uid)


def data_catalog_repo_getter(uid: str) -> Path:
    return _entity_repo("data-catalogs", uid)


def dq_rule_set_repo_getter(uid: str) -> Path:
    return _entity_repo("dq-rule-sets", uid)


def dq_profile_repo_getter(uid: str) -> Path:
    return _entity_repo("dq-profiles", uid)


def schema_preset_repo_getter(uid: str) -> Path:
    return _entity_repo("schema-presets", uid)


def data_source_repo_getter(uid: str) -> Path:
    return _entity_repo("databases", uid)


def settings_repo_getter(uid: str) -> Path:
    # Account-level (per-instance) settings repo: organizations + users + roles.
    # Single working tree keyed by the fixed id "account" (addressed by the routes
    # as "settings/account", hence one folder per segment).
    d = settings.data_path / "settings"
    for part in uid.split("/"):
        d = path_ids.child_dir(d, part)
    d = d / "versioning"
    d.mkdir(parents=True, exist_ok=True)
    return d


def user_plugin_repo_getter(uid: str) -> Path:
    return _entity_repo("user-plugins", uid)
