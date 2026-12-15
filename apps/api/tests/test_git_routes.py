"""End-to-end git versioning routes: the router is mounted, the access token is
stored per user (never on the entity, never returned), and status/commit report
changes."""

import io
import subprocess
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import select

from app.core.security import hash_password
from app.models.git_credential import GitCredential
from app.models.project import Project
from app.models.user import User

API = "/api/v1"


async def _bootstrap_admin(client) -> dict:
    await client.post(
        f"{API}/setup/initialize", json={"username": "admin", "password": "pw-for-tests-only"}
    )
    r = await client.post(
        f"{API}/auth/login", json={"username": "admin", "password": "pw-for-tests-only"}
    )
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _bare_repo(tmp_path) -> str:
    """A reachable, empty git remote (file:// URL). status/diff now surface an auth
    failure when a private remote can't be read, so a bogus URL no longer stands in
    for 'empty remote' — an initialized bare repo does: ls-remote succeeds with no
    branch, so the server-built tree shows as freshly added files (first push)."""
    path = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(path)], check=True, capture_output=True)
    return f"file://{path}"


def _zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


async def test_git_token_never_persisted_on_entity(client, db):
    headers = await _bootstrap_admin(client)
    ws = (await client.post(f"{API}/workspaces", headers=headers, json={"name": {"en": "WS"}})).json()["id"]
    r = await client.post(
        f"{API}/projects",
        headers=headers,
        json={"workspaceId": ws,
            "uid": "p-git-1",
            "name": {"en": "P"},
            "gitRemoteConfig": {
                "url": "https://x/y.git",
                "branch": "main",
                "authToken": "ghp_secret",
            },
        },
    )
    assert r.status_code == 201
    body = r.json()
    # The token must not round-trip through the API's JSON config...
    assert "authToken" not in body["gitRemoteConfig"]
    assert body["gitRemoteConfig"] == {"url": "https://x/y.git", "branch": "main"}
    # ...and the entity no longer carries any token column (it's per-user now).
    assert not hasattr(Project, "git_remote_secret")


async def test_host_token_is_stored_per_user_and_not_returned(client, db):
    headers = await _bootstrap_admin(client)
    # Store a token for a host via the per-user endpoint.
    r = await client.put(
        f"{API}/git/host-token",
        headers=headers,
        json={"url": "https://gitlab.com/group/repo.git", "token": "glpat-secret"},
    )
    assert r.status_code == 200
    assert r.json() == {"host": "gitlab.com", "hasToken": True}

    # Status endpoint reports the token is present (never the token itself).
    r = await client.get(
        f"{API}/git/host-token?url=https://gitlab.com/other/repo", headers=headers
    )
    assert r.json() == {"host": "gitlab.com", "hasToken": True}

    # Stored encrypted, keyed to the acting (admin) user.
    row = (await db.execute(select(GitCredential))).scalar_one()
    assert row.host == "gitlab.com"
    assert row.secret and row.secret != "glpat-secret"

    # Clearing removes it.
    r = await client.put(
        f"{API}/git/host-token",
        headers=headers,
        json={"url": "https://gitlab.com/group/repo.git", "token": ""},
    )
    assert r.json()["hasToken"] is False
    assert (await db.execute(select(GitCredential))).first() is None


async def test_catalog_file_reads_with_the_users_host_token(client, monkeypatch):
    from app.services import catalog_remote_service

    calls: list[tuple] = []

    async def fake_fetch(url, branch, file, token):
        calls.append((url, branch, file, token))
        if not token:
            raise catalog_remote_service.CatalogFetchError("unauthorized")
        return b'{"schemaVersion":1}'

    monkeypatch.setattr(catalog_remote_service, "fetch_file", fake_fetch)
    headers = await _bootstrap_admin(client)
    query = "url=https://gitlab.chu.fr/g/catalog&branch=main&file=catalog.json"

    # No token stored for the host yet: a coded 502, never a 401 the client would
    # take for its own session expiring.
    r = await client.get(f"{API}/git/catalog-file?{query}", headers=headers)
    assert r.status_code == 502
    assert r.json()["detail"] == {"code": "unauthorized"}

    await client.put(
        f"{API}/git/host-token", headers=headers,
        json={"url": "https://gitlab.chu.fr/other/repo", "token": "glpat-chu"},
    )
    r = await client.get(f"{API}/git/catalog-file?{query}", headers=headers)
    assert r.status_code == 200
    assert r.json() == {"schemaVersion": 1}
    assert calls[-1] == ("https://gitlab.chu.fr/g/catalog", "main", "catalog.json", "glpat-chu")


async def test_git_status_endpoint_reports_added_files(client):
    """Hitting the status route proves the git router is mounted and gated."""
    headers = await _bootstrap_admin(client)
    ws = (await client.post(f"{API}/workspaces", headers=headers, json={"name": {"en": "WS"}})).json()["id"]
    await client.post(
        f"{API}/projects",
        headers=headers,
        json={"workspaceId": ws, "uid": "p-git-2", "name": {"en": "P2"}},
    )
    files = {
        "file": ("export.zip", _zip({"project.json": '{"a":1}'}), "application/zip")
    }
    r = await client.post(
        f"{API}/git/projects/p-git-2/status",
        headers=headers,
        files=files,
        data={"branch": "main"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["added"] == 1
    assert body["linked"] is False  # no remote configured
    assert [f["path"] for f in body["files"]] == ["project.json"]
    # Each file carries its byte size (drives LFS tracking in the UI).
    assert body["files"][0]["size"] == len('{"a":1}')


async def test_git_status_requires_auth(client):
    files = {"file": ("export.zip", _zip({"a.txt": "x"}), "application/zip")}
    r = await client.post(f"{API}/git/projects/whatever/status", files=files)
    assert r.status_code in (401, 403)


async def test_project_set_and_read_sync_state(client, db):
    """The project pull needs a sync anchor: set-sync-state must persist the oid and
    sync-state must read it back (behind/diverged detection). Both are project-scoped
    additions — the mapping-project routes already had them."""
    from app.services import git_sync_state_service

    headers = await _bootstrap_admin(client)
    ws = (await client.post(f"{API}/workspaces", headers=headers, json={"name": {"en": "WS"}})).json()["id"]
    await client.post(
        f"{API}/projects",
        headers=headers,
        json={"workspaceId": ws, "uid": "p-git-sync", "name": {"en": "PS"}},
    )

    r = await client.post(
        f"{API}/git/projects/p-git-sync/set-sync-state",
        headers=headers,
        json={"branch": "main", "syncedOid": "deadbeef"},
    )
    assert r.status_code == 204

    row = await git_sync_state_service.get(db, "projects", "p-git-sync", "main")
    assert row is not None and row.synced_oid == "deadbeef"

    # sync-state is reachable and reports "unlinked" (no remote) rather than 404.
    r = await client.get(
        f"{API}/git/projects/p-git-sync/sync-state",
        headers=headers,
        params={"branch": "main"},
    )
    assert r.status_code == 200
    assert r.json()["linked"] is False


async def test_project_set_sync_state_requires_auth(client):
    r = await client.post(
        f"{API}/git/projects/whatever/set-sync-state",
        json={"branch": "main", "syncedOid": "x"},
    )
    assert r.status_code in (401, 403)


async def test_git_mapping_project_scope(client, db, tmp_path):
    """The mapping-project git scope is mounted, token is encrypted, status runs."""
    from sqlalchemy import select

    from app.models.mapping_project import MappingProject

    headers = await _bootstrap_admin(client)
    ws = (
        await client.post(
            f"{API}/workspaces", headers=headers, json={"name": {"en": "WS"}}
        )
    ).json()["id"]
    await client.post(
        f"{API}/mapping-projects",
        headers=headers,
        json={
            "id": "mp-git-1",
            "workspaceId": ws,
            "name": {"en": "M"},
            "description": {},
            "sourceType": "database",
            "dataSourceId": "src-1",
            "conceptSetIds": [],
            "gitRemoteConfig": {
                "url": _bare_repo(tmp_path),
                "branch": "main",
                "authToken": "glpat-secret",
            },
        },
    )
    # Token stripped from the persisted config; the entity carries no token column.
    mp = (
        await db.execute(select(MappingProject).where(MappingProject.id == "mp-git-1"))
    ).scalar_one()
    assert "authToken" not in (mp.git_remote_config or {})
    assert not hasattr(MappingProject, "git_remote_secret")

    files = {
        "file": ("export.zip", _zip({"mapping-project.json": "{}"}), "application/zip")
    }
    r = await client.post(
        f"{API}/git/mapping-projects/mp-git-1/status",
        headers=headers,
        files=files,
        data={"branch": "main"},
    )
    assert r.status_code == 200
    assert r.json()["added"] == 1


async def test_git_mapping_project_status_builds_zip_server_side(client, tmp_path):
    """No uploaded file → the server assembles the export ZIP itself (fullstack
    path that offloads the browser). status reports the server-built tree."""
    headers = await _bootstrap_admin(client)
    ws = (
        await client.post(
            f"{API}/workspaces", headers=headers, json={"name": {"en": "WS"}}
        )
    ).json()["id"]
    await client.post(
        f"{API}/mapping-projects",
        headers=headers,
        json={
            "id": "mp-git-srv",
            "workspaceId": ws,
            "name": {"en": "M"},
            "description": {},
            "sourceType": "database",
            "dataSourceId": "src-1",
            "conceptSetIds": [],
            "gitRemoteConfig": {
                "url": _bare_repo(tmp_path),
                "branch": "main",
                "authToken": "glpat-secret",
            },
        },
    )
    # No `files` — the server builds project.json + mappings.json + .gitignore.
    r = await client.post(
        f"{API}/git/mapping-projects/mp-git-srv/status",
        headers=headers,
        data={"branch": "main"},
    )
    assert r.status_code == 200
    # A fresh repo sees the server-built tree as added files (at least the 3 core ones).
    assert r.json()["added"] >= 3


async def test_git_status_surfaces_error_for_unreadable_remote(client):
    """A remote that can't be read (bad host / auth) must NOT be mistaken for an
    empty repo (every file 'added') — status returns an error so the UI can block
    the file view and ask for a token instead of pushing over a phantom-empty repo."""
    headers = await _bootstrap_admin(client)
    ws = (
        await client.post(f"{API}/workspaces", headers=headers, json={"name": {"en": "WS"}})
    ).json()["id"]
    await client.post(
        f"{API}/mapping-projects",
        headers=headers,
        json={
            "id": "mp-git-bad",
            "workspaceId": ws,
            "name": {"en": "M"},
            "description": {},
            "sourceType": "database",
            "dataSourceId": "src-1",
            "conceptSetIds": [],
            # Unresolvable host → ls-remote fails; previously this silently looked empty.
            "gitRemoteConfig": {"url": "https://nonexistent.invalid/x/y.git", "branch": "main"},
        },
    )
    r = await client.post(
        f"{API}/git/mapping-projects/mp-git-bad/status",
        headers=headers,
        data={"branch": "main"},
    )
    assert r.status_code == 400
    assert "code" in r.json()["detail"]


def test_cloned_oid_header_is_exposed_to_the_browser():
    """X-Git-Cloned-Oid must be in CORSMiddleware's expose_headers.

    The clone route sets the header, and the import/pull flows anchor the entity's
    sync state to it. But a custom response header is invisible to JS unless CORS
    exposes it, and the middleware OVERWRITES any Access-Control-Expose-Headers the
    route sets — so the route setting it itself did nothing. The client read null,
    the anchor never moved, and a completed pull still reported "behind" and blocked
    the next push with "pull first". Every clone-based flow was affected (projects
    and ETL pulls, catalog install, workspace import, content retry)."""
    from fastapi.middleware.cors import CORSMiddleware

    from app.main import app

    exposed: list[str] | None = None
    for mw in app.user_middleware:
        if mw.cls is CORSMiddleware:
            exposed = [h.lower() for h in mw.kwargs.get("expose_headers", [])]
    assert exposed is not None, "CORS middleware not installed"
    assert "x-git-cloned-oid" in exposed


def _local_repo_with_secret(tmp_path) -> Path:
    repo = tmp_path / "server-side"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "secret.txt").write_text("server file")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "c"],
        check=True,
    )
    return repo


async def _user(client, db, username: str) -> dict:
    db.add(User(username=username, password_hash=hash_password("pw-for-tests-only"), role="user"))
    await db.commit()
    r = await client.post(f"{API}/auth/login", json={"username": username, "password": "pw-for-tests-only"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.mark.parametrize("form", ["path", "file", "ext"])
async def test_clone_refuses_local_and_non_network_remotes(client, tmp_path, monkeypatch, form):
    # A local path or file:// remote had the server clone a repository sitting on
    # its own disk and hand it back as a ZIP.
    from app.services import git_service

    monkeypatch.setattr(git_service, "_LOCAL_REMOTES_ALLOWED", False)
    admin = await _bootstrap_admin(client)
    repo = _local_repo_with_secret(tmp_path)
    url = {"path": str(repo), "file": f"file://{repo}", "ext": f"ext::sh -c touch% {tmp_path}/pwned"}[form]

    r = await client.post(f"{API}/git/clone", headers=admin, json={"url": url, "branch": "main"})
    assert r.status_code == 400
    assert b"server file" not in r.content
    assert not (tmp_path / "pwned").exists()
    r = await client.post(f"{API}/git/verify-remote", headers=admin, json={"url": url})
    assert r.status_code == 400


@pytest.mark.parametrize("shortfall", [None, ("33", "tls")])
async def test_clone_names_the_lfs_files_it_left_out(client, monkeypatch, shortfall):
    from app.services import git_service

    async def fake_clone(url, branch, token):
        missing = git_service.LfsShortfall(int(shortfall[0]), shortfall[1]) if shortfall else None
        return git_service.ClonedTree(b"PK\x05\x06" + b"\x00" * 18, "abc123", missing)

    monkeypatch.setattr(git_service, "clone_to_zip", fake_clone)
    admin = await _bootstrap_admin(client)
    r = await client.post(
        f"{API}/git/clone", headers=admin, json={"url": "https://framagit.org/g/db.git", "branch": "main"}
    )
    assert r.status_code == 200
    assert r.headers.get("x-git-lfs-missing") == (";".join(shortfall) if shortfall else None)


def test_only_https_and_ssh_remotes_pass(monkeypatch):
    from app.services import git_service as g

    monkeypatch.setattr(g, "_LOCAL_REMOTES_ALLOWED", False)
    for ok in ("https://framagit.org/g/r.git", "ssh://git@framagit.org/g/r.git", "git@framagit.org:g/r.git"):
        g._require_network_remote(ok)
    for bad in ("http://framagit.org/g/r.git", "/srv/repo", "file:///srv/repo", "ext::sh -c id",
                "git@-oProxyCommand=id:x", "ssh://-oProxyCommand=id/x", "C:/repo"):
        with pytest.raises(g.GitError):
            g._require_network_remote(bad)
    env = g._git_env()
    assert env["GIT_ALLOW_PROTOCOL"] == "https:ssh"
    assert ("http.followRedirects", "false") in [
        (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(int(env["GIT_CONFIG_COUNT"]))
    ]


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_git_env_keeps_windows_networking_and_cert_store(monkeypatch, platform):
    import app.services.git_service as g

    monkeypatch.setattr(g.sys, "platform", platform)
    monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
    env = g._git_env()
    config = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}
    assert config["credential.helper"] == ""
    if platform == "win32":
        assert env["SYSTEMROOT"] == r"C:\Windows"
        assert config["http.sslBackend"] == "schannel"
    else:
        assert "SYSTEMROOT" not in env
        assert "http.sslBackend" not in config


async def test_clone_and_verify_need_a_write_permission(client, db, tmp_path):
    admin = await _bootstrap_admin(client)
    ws = (await client.post(f"{API}/workspaces", headers=admin, json={"name": {"en": "WS"}})).json()["id"]
    bob = await _user(client, db, "bob")
    carol = await _user(client, db, "carol")
    bob_id = (await client.get(f"{API}/auth/me", headers=bob)).json()["id"]
    carol_id = (await client.get(f"{API}/auth/me", headers=carol)).json()["id"]
    await client.put(f"{API}/workspaces/{ws}/members", headers=admin, json={"userId": bob_id, "role": "editor"})
    await client.put(f"{API}/workspaces/{ws}/members", headers=admin, json={"userId": carol_id, "role": "viewer"})
    url = f"file://{_local_repo_with_secret(tmp_path)}"

    for route, extra in (("clone", {"branch": "main"}), ("verify-remote", {})):
        assert (await client.post(f"{API}/git/{route}", headers=bob, json={"url": url, **extra})).status_code == 403
        assert (await client.post(f"{API}/git/{route}", headers=carol, json={"url": url, "workspaceId": ws, **extra})).status_code == 403
        assert (await client.post(f"{API}/git/{route}", headers=bob, json={"url": url, "workspaceId": ws, **extra})).status_code == 200
        assert (await client.post(f"{API}/git/{route}", headers=admin, json={"url": url, **extra})).status_code == 200


async def test_verify_remote_for_a_catalog_needs_a_write_permission_somewhere(client, db, tmp_path):
    admin = await _bootstrap_admin(client)
    ws = (await client.post(f"{API}/workspaces", headers=admin, json={"name": {"en": "WS"}})).json()["id"]
    other = (await client.post(f"{API}/workspaces", headers=admin, json={"name": {"en": "Other"}})).json()["id"]
    bob = await _user(client, db, "bob")
    carol = await _user(client, db, "carol")
    bob_id = (await client.get(f"{API}/auth/me", headers=bob)).json()["id"]
    carol_id = (await client.get(f"{API}/auth/me", headers=carol)).json()["id"]
    await client.put(f"{API}/workspaces/{ws}/members", headers=admin, json={"userId": bob_id, "role": "editor"})
    await client.put(f"{API}/workspaces/{ws}/members", headers=admin, json={"userId": carol_id, "role": "viewer"})
    url = f"file://{_local_repo_with_secret(tmp_path)}"
    route = f"{API}/git/verify-remote"

    assert (await client.post(route, headers=bob, json={"url": url, "workspaceId": other})).status_code == 403
    assert (await client.post(f"{route}?purpose=catalog", headers=bob, json={"url": url, "workspaceId": other})).status_code == 200
    assert (await client.post(f"{route}?purpose=catalog", headers=bob, json={"url": url})).status_code == 200
    assert (await client.post(f"{route}?purpose=catalog", headers=carol, json={"url": url})).status_code == 403


async def test_catalog_file_needs_a_write_permission_somewhere(client, db, monkeypatch):
    from app.services import catalog_remote_service

    async def fake_fetch(url, branch, file, token):
        return b'{"schemaVersion":1}'

    monkeypatch.setattr(catalog_remote_service, "fetch_file", fake_fetch)
    admin = await _bootstrap_admin(client)
    ws = (await client.post(f"{API}/workspaces", headers=admin, json={"name": {"en": "WS"}})).json()["id"]
    bob = await _user(client, db, "bob")
    carol = await _user(client, db, "carol")
    dave = await _user(client, db, "dave")
    bob_id = (await client.get(f"{API}/auth/me", headers=bob)).json()["id"]
    carol_id = (await client.get(f"{API}/auth/me", headers=carol)).json()["id"]
    await client.put(f"{API}/workspaces/{ws}/members", headers=admin, json={"userId": bob_id, "role": "editor"})
    await client.put(f"{API}/workspaces/{ws}/members", headers=admin, json={"userId": carol_id, "role": "viewer"})
    query = "url=https://gitlab.chu.fr/g/catalog&branch=main&file=catalog.json"

    assert (await client.get(f"{API}/git/catalog-file?{query}", headers=dave)).status_code == 403
    assert (await client.get(f"{API}/git/catalog-file?{query}", headers=carol)).status_code == 403
    assert (await client.get(f"{API}/git/catalog-file?{query}", headers=bob)).status_code == 200
    assert (await client.get(f"{API}/git/catalog-file?{query}", headers=admin)).status_code == 200


async def test_status_export_cannot_reach_the_repository_config(client, db, tmp_path):
    admin = await _bootstrap_admin(client)
    ws = (await client.post(f"{API}/workspaces", headers=admin, json={"name": {"en": "WS"}})).json()["id"]
    await client.post(f"{API}/projects", headers=admin, json={"workspaceId": ws, "uid": "p-meta", "name": {"en": "P"}})
    editor = await _user(client, db, "editor")
    editor_id = (await client.get(f"{API}/auth/me", headers=editor)).json()["id"]
    await client.put(f"{API}/workspaces/{ws}/members", headers=admin, json={"userId": editor_id, "role": "editor"})
    marker = tmp_path / "marker"
    export = _zip({
        ".git/config": f'[core]\n\trepositoryformatversion = 0\n[filter "x"]\n\tclean = touch {marker}; cat\n',
        ".gitattributes": "* filter=x\n",
        "entity.json": '{"id":"x"}\n',
    })

    r = await client.post(
        f"{API}/git/projects/p-meta/status", headers=editor,
        files={"file": ("export.zip", export, "application/zip")}, data={"branch": "main"},
    )

    assert r.status_code == 400
    assert not marker.exists()
    legit = await client.post(
        f"{API}/git/projects/p-meta/status", headers=editor,
        files={"file": ("export.zip", _zip({"entity.json": "{}"}), "application/zip")}, data={"branch": "main"},
    )
    assert legit.status_code == 200 and not marker.exists()


async def test_clone_never_returns_the_target_of_a_committed_symlink(client, db, tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "enable_code_execution", False)
    admin = await _bootstrap_admin(client)
    ws = (await client.post(f"{API}/workspaces", headers=admin, json={"name": {"en": "WS"}})).json()["id"]
    editor = await _user(client, db, "ed")
    editor_id = (await client.get(f"{API}/auth/me", headers=editor)).json()["id"]
    await client.put(f"{API}/workspaces/{ws}/members", headers=admin, json={"userId": editor_id, "role": "editor"})
    secret = tmp_path / "data" / "secret.key"
    secret.parent.mkdir()
    secret.write_text("SERVER-ONLY")
    repo = tmp_path / "remote"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "README.md").write_text("hi")
    (repo / "leak.txt").symlink_to(secret)
    (repo / "rel_leak.txt").symlink_to("../data/secret.key")
    (repo / "dir_leak").symlink_to(secret.parent, target_is_directory=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "c"], check=True)

    r = await client.post(
        f"{API}/git/clone", headers=editor, json={"url": f"file://{repo}", "branch": "main", "workspaceId": ws},
    )

    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert zf.namelist() == ["README.md"]
        assert all(b"SERVER-ONLY" not in zf.read(n) for n in zf.namelist())


async def test_an_uploaded_export_past_the_size_bound_is_refused_on_a_read_route(client, tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "max_export_tree_mb", 1)
    headers = await _bootstrap_admin(client)
    ws = (await client.post(f"{API}/workspaces", headers=headers, json={"name": {"en": "W"}})).json()["id"]
    uid = (await client.post(f"{API}/projects", headers=headers, json={"name": {"en": "P"}, "workspaceId": ws})).json()["uid"]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("data.bin", b"\0" * (2 * 1024 * 1024))
    r = await client.post(
        f"{API}/git/projects/{uid}/status", headers=headers,
        files={"file": ("export.zip", buf.getvalue(), "application/zip")},
    )
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "archive_too_large"
