import asyncio
import os

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.core import audit
from app.core.security import hash_password
from app.models.data_source import DataSource
from app.models.database_credential import DatabaseCredential
from app.models.user import User
from app.services import blob_store
from app.services import data_source_service, database_credential_service
from app.services.data_source_service import (
    strip_secrets,
    test_connection as run_test_connection,
)

API = "/api/v1"


async def _admin_headers(client) -> dict:
    await client.post(
        f"{API}/setup/initialize", json={"username": "admin", "password": "pw-for-tests-only"}
    )
    r = await client.post(
        f"{API}/auth/login", json={"username": "admin", "password": "pw-for-tests-only"}
    )
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _create_user(db, client, username: str) -> dict:
    db.add(User(username=username, password_hash=hash_password("pw-for-tests-only"), role="user"))
    await db.commit()
    r = await client.post(
        f"{API}/auth/login", json={"username": username, "password": "pw-for-tests-only"}
    )
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _create_member(db, client, admin, ws: str, username: str, role: str) -> tuple[int, dict]:
    headers = await _create_user(db, client, username)
    user_id = (await db.execute(select(User.id).where(User.username == username))).scalar_one()
    await client.put(f"{API}/workspaces/{ws}/members", headers=admin, json={"userId": user_id, "role": role})
    return user_id, headers


async def _workspace(client, headers) -> str:
    return (
        await client.post(f"{API}/workspaces", headers=headers, json={"name": {"en": "WS"}})
    ).json()["id"]


async def _upload(client, headers, data: bytes, name: str = "vocab.parquet") -> str:
    r = await client.post(
        f"{API}/uploads", headers=headers, json={"fileName": name, "totalChunks": 1}
    )
    uid = r.json()["uploadId"]
    await client.put(f"{API}/uploads/{uid}/chunk?index=0", headers=headers, content=data)
    return (await client.post(f"{API}/uploads/{uid}/complete", headers=headers)).json()["sha"]


def test_strip_secrets_removes_password_and_token():
    assert strip_secrets(
        {"engine": "postgresql", "host": "localhost", "password": "s3cr3t", "token": "t"}
    ) == {"engine": "postgresql", "host": "localhost"}
    assert strip_secrets(None) == {}


async def test_a_database_is_created_in_a_workspace_only(client):
    headers = await _admin_headers(client)
    body = {"alias": "orphan", "name": "Orphan", "sourceType": "database", "connectionConfig": {"engine": "duckdb"}}
    r = await client.post(f"{API}/data-sources", headers=headers, json=body)
    assert r.status_code == 422 and "workspaceId" in r.text
    r = await client.post(f"{API}/data-sources", headers=headers, json={**body, "workspaceId": None})
    assert r.status_code == 422


async def test_create_strips_password(client):
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    body = {
        "workspaceId": ws,
        "alias": "pg",
        "name": "Local Postgres",
        "sourceType": "database",
        "connectionConfig": {
            "engine": "postgresql",
            "host": "localhost",
            "port": 5432,
            "database": "linkr",
            "username": "boris",
            "password": "s3cr3t",
        },
    }
    r = await client.post(f"{API}/data-sources", headers=headers, json=body)
    assert r.status_code == 201
    ds = r.json()
    # The password never round-trips — it was stripped before persistence.
    assert "password" not in ds["connectionConfig"]
    assert ds["connectionConfig"]["host"] == "localhost"

    fetched = (await client.get(f"{API}/data-sources/{ds['id']}", headers=headers)).json()
    assert "password" not in fetched["connectionConfig"]


async def test_import_preserves_created_at(client):
    """A git-linked database is re-applied from the repo it points at, which
    carries the creation date. The server must keep it on BOTH paths — the
    create, and the update a re-import takes when the row already exists — or
    databases/<name>/entity.json churns on every import→export round trip."""
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    created = "2026-07-24T09:56:57.000Z"
    r = await client.post(
        f"{API}/data-sources",
        headers=headers,
        json={
            "workspaceId": ws,
            "alias": "mimic",
            "name": {"en": "MIMIC-IV"},
            "createdAt": created,
        },
    )
    assert r.status_code == 201
    ds = r.json()
    assert ds["createdAt"] == created

    # The re-import path: the row exists, so applyClonedDatabase PATCHes it.
    r = await client.patch(
        f"{API}/data-sources/{ds['id']}",
        headers=headers,
        json={"name": {"en": "MIMIC-IV"}, "createdAt": created},
    )
    assert r.status_code == 200
    assert r.json()["createdAt"] == created


async def test_clone_update_relinks_author_from_snapshot(client, db):
    """A git-linked database is created from a workspace pointer that publishes no
    author, so stamp_creator attributes the importing user. The clone then PATCHes
    the repo's own author over it. Rewriting the snapshot without an explicit
    createdById must re-resolve the id (ORCID/email match, else NULL): the UI
    re-hydrates the author live from createdById, so a stale importer id showed
    "admin" over a row that stored "Boris Delange"."""
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    r = await client.post(
        f"{API}/data-sources",
        headers=headers,
        json={"workspaceId": ws, "alias": "mimic", "name": {"en": "MIMIC-IV Demo"}},
    )
    ds = r.json()
    assert ds["createdBy"] == "admin"  # pointer create → importer stamped

    r = await client.patch(
        f"{API}/data-sources/{ds['id']}",
        headers=headers,
        json={
            "createdBy": "Boris Delange",
            "createdByDetails": {
                "firstName": "Boris",
                "lastName": "Delange",
                "orcid": "0009-0002-6055-6935",
            },
        },
    )
    assert r.status_code == 200
    updated = r.json()
    assert updated["createdBy"] == "Boris Delange"
    # The importer's id is cleared, so the frozen snapshot is what displays.
    assert updated["createdById"] is None


async def test_create_login_becomes_the_creators_own(client, db):
    """No shared account: the username + password typed at creation are the
    creator's login, sealed at rest; the database's config keeps neither."""
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    ds = (await client.post(f"{API}/data-sources", headers=headers, json={
        "workspaceId": ws, "alias": "pg", "name": "PG", "sourceType": "database",
        "connectionConfig": {"engine": "postgresql", "host": "h", "username": "me", "password": "s3cr3t"},
    })).json()
    assert "username" not in ds["connectionConfig"]

    row = await data_source_service.get(db, ds["id"])
    cred = (await db.execute(select(DatabaseCredential))).scalar_one()
    assert cred.username == "me" and "s3cr3t" not in cred.secret
    login = await database_credential_service.resolve_login(db, row, cred.user_id)
    assert login.password == "s3cr3t" and login.username == "me"


async def test_update_without_password_keeps_the_login(client, db):
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    ds = (await client.post(f"{API}/data-sources", headers=headers, json={
        "workspaceId": ws, "alias": "pg", "name": "PG", "sourceType": "database",
        "connectionConfig": {"engine": "postgresql", "host": "h", "username": "me", "password": "keep"},
    })).json()
    await client.patch(f"{API}/data-sources/{ds['id']}", headers=headers, json={
        "connectionConfig": {"engine": "postgresql", "host": "h", "schema": "omop"},
    })
    row = await data_source_service.get(db, ds["id"])
    cred = (await db.execute(select(DatabaseCredential))).scalar_one()
    assert (await database_credential_service.resolve_login(db, row, cred.user_id)).password == "keep"


async def test_retargeting_drops_every_login(client, db):
    """Pointing a database at another host must not send anyone's password there."""
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    ds = (await client.post(f"{API}/data-sources", headers=headers, json={
        "workspaceId": ws, "alias": "pg", "name": "PG", "sourceType": "database",
        "connectionConfig": {"engine": "postgresql", "host": "h", "username": "me", "password": "p"},
    })).json()
    await client.patch(f"{API}/data-sources/{ds['id']}", headers=headers, json={
        "connectionConfig": {"engine": "postgresql", "host": "evil.example"},
    })
    assert (await db.execute(select(DatabaseCredential))).first() is None
    r = await client.post(f"{API}/data-sources/{ds['id']}/query", headers=headers, json={"sql": "SELECT 1"})
    assert r.status_code == 428
    assert r.json()["detail"]["code"] == "database_credential_required"


async def test_retest_uses_stored_credentials(client):
    # Unreachable host → retest reports ok=False without the client sending a
    # password (it uses the stored, encrypted one).
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    ds = (await client.post(f"{API}/data-sources", headers=headers, json={
        "workspaceId": ws, "alias": "pg", "name": "PG", "sourceType": "database",
        "connectionConfig": {
            "engine": "postgresql", "host": "127.0.0.1", "port": 59999,
            "database": "x", "username": "u", "password": "p",
        },
    })).json()
    r = await client.post(f"{API}/data-sources/{ds['id']}/retest", headers=headers)
    assert r.status_code == 200
    assert r.json()["ok"] is False and r.json()["error"]


async def test_only_an_instance_admin_reads_the_driver_error(client, db, monkeypatch):
    leak = "could not connect to server: Connection refused (10.0.0.5:5432)"

    async def failed_test(config):
        return False, leak

    def failed_introspect(config, password):
        raise RuntimeError(leak)

    monkeypatch.setattr(data_source_service, "test_connection", failed_test)
    monkeypatch.setattr(data_source_service.db_connect, "introspect_external", failed_introspect)
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    ds = (await client.post(f"{API}/data-sources", headers=headers, json={
        "workspaceId": ws, "alias": "pg", "name": "PG", "sourceType": "database",
        "connectionConfig": {"engine": "postgresql", "host": "10.0.0.5", "username": "u", "password": "p"},
    })).json()

    bob_id, bob = await _create_member(db, client, headers, ws, "bob", "editor")
    await database_credential_service.save(db, await db.get(DataSource, ds["id"]), bob_id, "u", "p", remember=True)

    r = await client.post(f"{API}/data-sources/{ds['id']}/retest", headers=headers)
    assert r.json() == {"ok": False, "error": leak}
    r = await client.get(f"{API}/data-sources/{ds['id']}/schema", headers=headers)
    assert r.status_code == 502 and r.json()["detail"] == leak

    # Everyone else gets the reference of the line that holds the cause.
    r = await client.post(f"{API}/data-sources/{ds['id']}/retest", headers=bob)
    assert r.json()["error"] == f"Connection failed (ref. {r.headers['x-request-id']})"
    r = await client.get(f"{API}/data-sources/{ds['id']}/schema", headers=bob)
    assert r.status_code == 502 and r.json()["detail"] == f"Connection failed (ref. {r.headers['x-request-id']})"
    line = audit.query(filters={"request_id": r.headers["x-request-id"]})[0][0]
    assert line["error"] == leak and line["action"] == "introspect"

    errors = [line["error"] for line in audit.query(limit=50)[0] if line["action"] in ("retest", "introspect")]
    assert errors and set(errors) == {leak}


async def test_duckdb_file_source_query_and_schema(client):
    # A DuckDB file uploaded to the server can be introspected and queried
    # server-side (no browser WASM) via /schema and /query.
    import tempfile
    from pathlib import Path

    import duckdb

    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    ds = (await client.post(f"{API}/data-sources", headers=headers, json={
        "workspaceId": ws, "alias": "f", "name": "File DB", "sourceType": "database",
        "connectionConfig": {"engine": "duckdb"},
    })).json()

    # Build a real DuckDB file and upload it as the source's backing file.
    d = Path(tempfile.mkdtemp())
    fp = d / "db.duckdb"
    con = duckdb.connect(fp.as_posix())
    con.execute("CREATE TABLE person(person_id INT, gender TEXT)")
    con.execute("INSERT INTO person VALUES (1,'M'),(2,'F'),(3,'M')")
    con.close()
    sha = await _upload(client, headers, fp.read_bytes(), name="db.duckdb")
    await client.post(f"{API}/data-sources/files/import", headers=headers, json={
        "dataSourceId": ds["id"], "sha": sha, "fileName": "db.duckdb", "fileSize": fp.stat().st_size,
    })

    schema = (await client.get(f"{API}/data-sources/{ds['id']}/schema", headers=headers)).json()
    assert any(t["name"] == "person" for t in schema)

    r = await client.post(f"{API}/data-sources/{ds['id']}/query", headers=headers,
                          json={"sql": "SELECT COUNT(*) AS n FROM person"})
    assert r.status_code == 200
    assert r.json()["rows"] == [{"n": 3}]

    # Multi-statement CREATE VIEW + SELECT: the file is read-only, but views land
    # in the writable `memory` catalog so scripts with intermediate views work.
    r = await client.post(f"{API}/data-sources/{ds['id']}/query", headers=headers, json={
        "sql": "CREATE OR REPLACE VIEW males AS SELECT * FROM person WHERE gender='M';"
               " SELECT COUNT(*) AS n FROM males;",
    })
    assert r.status_code == 200
    assert r.json()["rows"] == [{"n": 2}]


async def test_query_unsupported_engine_is_400(client):
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    ds = (await client.post(f"{API}/data-sources", headers=headers, json={
        "workspaceId": ws, "alias": "d", "name": "D", "sourceType": "database",
        "connectionConfig": {"engine": "duckdb"},
    })).json()
    r = await client.post(f"{API}/data-sources/{ds['id']}/query", headers=headers,
                          json={"sql": "SELECT 1"})
    assert r.status_code == 400


async def test_update_strips_password(client):
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    ds = (await client.post(f"{API}/data-sources", headers=headers, json={
        "workspaceId": ws, "alias": "pg", "name": "PG", "sourceType": "database",
        "connectionConfig": {"engine": "postgresql", "host": "a"},
    })).json()
    r = await client.patch(f"{API}/data-sources/{ds['id']}", headers=headers, json={
        "connectionConfig": {"engine": "postgresql", "host": "b", "password": "leak"},
    })
    assert r.status_code == 200
    assert "password" not in r.json()["connectionConfig"]
    assert r.json()["connectionConfig"]["host"] == "b"


async def test_list_by_workspace(client):
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    await client.post(f"{API}/data-sources", headers=headers, json={
        "workspaceId": ws, "alias": "a", "name": "A", "sourceType": "database",
        "connectionConfig": {"engine": "duckdb"},
    })
    r = await client.get(f"{API}/data-sources?workspaceId={ws}", headers=headers)
    assert r.status_code == 200 and len(r.json()) == 1


async def test_file_import_dedup_and_cascade(client):
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)

    async def _source(alias):
        return (await client.post(f"{API}/data-sources", headers=headers, json={
            "workspaceId": ws, "alias": alias, "name": alias, "sourceType": "database",
            "connectionConfig": {"engine": "duckdb"},
        })).json()["id"]

    src_a, src_b = await _source("a"), await _source("b")

    # The same bytes imported into two sources share one blob (dedup by sha).
    payload = b"PAR1_fake_parquet_bytes"
    sha = await _upload(client, headers, payload)
    fa = (await client.post(f"{API}/data-sources/files/import", headers=headers, json={
        "dataSourceId": src_a, "sha": sha, "fileName": "vocab.parquet", "fileSize": len(payload),
    })).json()
    fb = (await client.post(f"{API}/data-sources/files/import", headers=headers, json={
        "dataSourceId": src_b, "sha": sha, "fileName": "vocab.parquet", "fileSize": len(payload),
    })).json()
    assert fa["contentHash"] == fb["contentHash"] == sha
    assert blob_store.exists(sha)

    # Bytes are downloadable for the browser DuckDB mount path.
    r = await client.get(f"{API}/data-sources/files/{fa['id']}/blob", headers=headers)
    assert r.status_code == 200 and r.content == payload
    assert r.headers["x-file-name"] == "vocab.parquet"

    # Deleting source A must NOT free the blob — source B still references it.
    assert (await client.delete(f"{API}/data-sources/{src_a}", headers=headers)).status_code == 204
    assert blob_store.exists(sha)

    # Deleting the last referencing source frees the blob.
    assert (await client.delete(f"{API}/data-sources/{src_b}", headers=headers)).status_code == 204
    assert not blob_store.exists(sha)


async def test_files_listed_and_deletable(client):
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    src = (await client.post(f"{API}/data-sources", headers=headers, json={
        "workspaceId": ws, "alias": "a", "name": "A", "sourceType": "database",
        "connectionConfig": {"engine": "duckdb"},
    })).json()["id"]
    sha = await _upload(client, headers, b"bytes-1", name="f1.parquet")
    f = (await client.post(f"{API}/data-sources/files/import", headers=headers, json={
        "dataSourceId": src, "sha": sha, "fileName": "f1.parquet", "fileSize": 7,
    })).json()

    listed = (await client.get(f"{API}/data-sources/{src}/files", headers=headers)).json()
    assert [x["id"] for x in listed] == [f["id"]]

    assert (await client.delete(f"{API}/data-sources/files/{f['id']}", headers=headers)).status_code == 204
    assert not blob_store.exists(sha)  # last reference gone


async def test_import_missing_blob_is_400(client):
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    src = (await client.post(f"{API}/data-sources", headers=headers, json={
        "workspaceId": ws, "alias": "a", "name": "A", "sourceType": "database",
        "connectionConfig": {"engine": "duckdb"},
    })).json()["id"]
    r = await client.post(f"{API}/data-sources/files/import", headers=headers, json={
        "dataSourceId": src, "sha": "0" * 64, "fileName": "x.parquet", "fileSize": 1,
    })
    assert r.status_code == 400


async def test_test_connection_unsupported_engine(client):
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    r = await client.post(f"{API}/data-sources/test-connection", headers=headers, json={
        "workspaceId": ws, "connectionConfig": {"engine": "duckdb"},
    })
    assert r.status_code == 200
    assert r.json() == {"ok": False, "error": "unsupported engine for server-side test: duckdb"}


async def test_test_connection_needs_databases_write(client, db, monkeypatch):
    # Open to any account, it made the server connect to any host:port and
    # return the driver's error — a scanner of the network it sits in.
    reached = []

    async def fake(config):
        reached.append(config)
        return False, "could not connect to server: Connection refused (10.0.0.5:5432)"

    monkeypatch.setattr(data_source_service, "test_connection", fake)
    admin = await _admin_headers(client)
    ws = await _workspace(client, admin)
    bob = await _create_user(db, client, "bob")
    body = {"workspaceId": ws, "connectionConfig": {"engine": "postgresql", "host": "10.0.0.5", "port": 5432}}

    assert (await client.post(f"{API}/data-sources/test-connection", headers=bob, json=body)).status_code == 403
    no_ws = {"connectionConfig": body["connectionConfig"]}
    assert (await client.post(f"{API}/data-sources/test-connection", headers=bob, json=no_ws)).status_code == 422
    assert reached == []

    r = await client.post(f"{API}/data-sources/test-connection", headers=admin, json=body)
    assert r.json()["error"] == "could not connect to server: Connection refused (10.0.0.5:5432)"
    _, carol = await _create_member(db, client, admin, ws, "carol", "editor")
    r = await client.post(f"{API}/data-sources/test-connection", headers=carol, json=body)
    assert r.json()["error"].startswith("Connection failed (ref. ") and "10.0.0.5" not in r.json()["error"]


async def test_non_member_cannot_access(client, db):
    admin = await _admin_headers(client)
    ws = await _workspace(client, admin)
    ds = (await client.post(f"{API}/data-sources", headers=admin, json={
        "workspaceId": ws, "alias": "a", "name": "A", "sourceType": "database",
        "connectionConfig": {"engine": "duckdb"},
    })).json()

    other = await _create_user(db, client, "bob")
    assert (await client.get(f"{API}/data-sources?workspaceId={ws}", headers=other)).status_code == 403
    assert (await client.get(f"{API}/data-sources/{ds['id']}", headers=other)).status_code == 403
    assert (await client.delete(f"{API}/data-sources/{ds['id']}", headers=other)).status_code == 403
    # A workspace-filtered list they can't see returns 403; unfiltered omits it.
    assert (await client.get(f"{API}/data-sources", headers=other)).json() == []


def _duckdb_file(path, tag: str) -> str:
    import duckdb

    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE person AS SELECT 42 AS person_id, ? AS tag", [tag])
    con.close()
    return str(path)


async def test_a_database_without_workspace_is_not_open_to_everyone(client, db, tmp_path):
    from app.services import cohort_access

    admin = await _admin_headers(client)
    ws = await _workspace(client, admin)
    served = _duckdb_file(tmp_path / "a.duckdb", "WS-A-ROW")
    await client.post(f"{API}/data-sources", headers=admin, json={
        "workspaceId": ws, "alias": "a", "name": "A", "sourceType": "database",
        "connectionConfig": {"engine": "duckdb", "serverPath": served},
    })
    db.add(DataSource(id="free", alias="free", name={"en": "Free"}, source_type="database",
                      connection_config={"engine": "duckdb"}, workspace_id=None))
    await db.commit()
    mallory = await _create_user(db, client, "mallory")
    mallory_user = (await db.execute(select(User).where(User.username == "mallory"))).scalar_one()

    created = await client.post(f"{API}/data-sources", headers=mallory, json={
        "alias": "m1", "name": {"en": "m1"}, "sourceType": "database",
        "connectionConfig": {"engine": "duckdb", "serverPath": served}, "status": "connected",
    })
    assert created.status_code == 422
    assert (await client.get(f"{API}/data-sources", headers=mallory)).json() == []
    assert (await client.get(f"{API}/data-sources/free", headers=mallory)).status_code == 403
    assert (await client.patch(f"{API}/data-sources/free", headers=mallory, json={"alias": "x"})).status_code == 403
    assert (await client.post(f"{API}/data-sources/free/query", headers=mallory, json={"sql": "select 1"})).status_code == 403
    assert (await client.delete(f"{API}/data-sources/free", headers=mallory)).status_code == 403
    free = await db.get(DataSource, "free")
    with pytest.raises(HTTPException):
        await cohort_access.require_database_access(db, free.id, mallory_user, "cohorts:read")
    assert (await client.get(f"{API}/data-sources/free", headers=admin)).status_code == 200


async def test_create_from_ddl_cannot_read_server_files_without_code_execution(client, db, tmp_path, monkeypatch):
    from app.config import settings
    from app.models.role import Role
    from app.models.workspace_member import WorkspaceMember

    monkeypatch.setattr(type(settings), "data_path", property(lambda _: tmp_path / "data"))
    admin = await _admin_headers(client)
    ws = await _workspace(client, admin)
    member = await _create_user(db, client, "member")
    member_id = (await db.execute(select(User.id).where(User.username == "member"))).scalar_one()
    db.add(Role(name="db-editor", scope="workspace", permissions=["databases:read", "databases:write"]))
    db.add(WorkspaceMember(workspace_id=ws, user_id=member_id, role="db-editor"))
    await db.commit()
    sentinel = tmp_path / "outside" / "sentinel.txt"
    sentinel.parent.mkdir()
    sentinel.write_text("SERVER-ONLY")
    ds = (await client.post(f"{API}/data-sources", headers=member, json={
        "workspaceId": ws, "alias": "m", "name": "M", "sourceType": "database",
        "connectionConfig": {"engine": "duckdb", "managed": True},
    })).json()

    ddl = (
        f"CREATE TABLE t1 AS SELECT content FROM read_text('{sentinel}');"
        f"COPY (SELECT 'w') TO '{tmp_path / 'outside' / 'written.csv'}' (FORMAT csv, HEADER false);"
    )
    r = await client.post(f"{API}/data-sources/{ds['id']}/create-from-ddl", headers=member, json={"ddl": ddl})

    assert r.status_code == 422
    assert not (tmp_path / "outside" / "written.csv").exists()
    ok = await client.post(f"{API}/data-sources/{ds['id']}/create-from-ddl", headers=member,
                           json={"ddl": "CREATE TABLE person (person_id BIGINT);"})
    assert ok.status_code == 200


# Opt-in live test: set LINKR_TEST_PG_DSN to a JSON connectionConfig, e.g.
#   LINKR_TEST_PG_DSN='{"engine":"postgresql","host":"127.0.0.1","port":5432,
#                       "database":"linkr","username":"me","password":"pw-for-tests-only"}'
@pytest.mark.skipif(
    not os.environ.get("LINKR_TEST_PG_DSN"),
    reason="set LINKR_TEST_PG_DSN to run the live Postgres introspection test",
)
async def test_live_postgres_introspection():
    import json

    from app.services.data import db_connect

    config = json.loads(os.environ["LINKR_TEST_PG_DSN"])
    ok, error = await run_test_connection(config)
    assert ok, error
    tables = await asyncio.to_thread(db_connect.introspect_external, config, config.get("password"))
    assert isinstance(tables, list)
    for t in tables:
        assert "name" in t and isinstance(t["columns"], list)


@pytest.mark.skipif(
    not os.environ.get("LINKR_TEST_PG_DSN"),
    reason="set LINKR_TEST_PG_DSN to run the live Postgres query test",
)
async def test_live_postgres_query():
    import json

    from app.services.data import db_connect

    config = json.loads(os.environ["LINKR_TEST_PG_DSN"])
    rows = await asyncio.to_thread(
        db_connect.query_external, config, config.get("password"), "SELECT 1 AS one"
    )
    assert rows == [{"one": 1}]


async def test_create_from_ddl_materialises_the_database(client, tmp_path, monkeypatch):
    """Server mode must build the tables on disk: the browser path only creates
    them in its own WASM database, leaving the server with an empty catalog."""
    from app.config import settings
    from app.services.data import managed_db

    monkeypatch.setattr(type(settings), "data_path", property(lambda _: tmp_path))

    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    created = (
        await client.post(
            f"{API}/data-sources",
            headers=headers,
            json={
                "workspaceId": ws,
                "alias": "omop",
                "name": "OMOP",
                "sourceType": "database",
                "connectionConfig": {"engine": "duckdb", "managed": True},
            },
        )
    ).json()

    ddl = (
        "CREATE TABLE person (person_id BIGINT);"
        "CREATE TABLE concept (concept_id BIGINT);"
        # DuckDB rejects ADD CONSTRAINT; the OMOP DDL is full of them.
        "ALTER TABLE person ADD CONSTRAINT fk FOREIGN KEY (person_id)"
        " REFERENCES concept (concept_id);"
    )
    r = await client.post(
        f"{API}/data-sources/{created['id']}/create-from-ddl",
        headers=headers,
        json={"ddl": ddl},
    )
    assert r.status_code == 200, r.text
    assert r.json()["connectionConfig"]["managed"] is True
    assert managed_db.exists(created["id"])

    rows = (
        await client.post(
            f"{API}/data-sources/{created['id']}/query",
            headers=headers,
            json={"sql": "SELECT count(*) AS n FROM person"},
        )
    ).json()["rows"]
    assert rows == [{"n": 0}]

    # The schema browser reads this endpoint: a managed database has no blob in
    # the file store, so introspection must look at the managed file instead of
    # reporting an empty schema.
    schema = (
        await client.get(
            f"{API}/data-sources/{created['id']}/schema", headers=headers
        )
    ).json()
    assert {t["name"] for t in schema} == {"person", "concept"}


async def test_an_etl_run_holding_the_database_is_a_409_and_can_be_stopped(client, tmp_path, monkeypatch):
    """Reads of a database an ETL run is writing say so, rather than passing on
    DuckDB's "Unique file handle conflict", and any page can stop the run."""
    from app.config import settings
    from app.services import data_source_service
    from app.services.data import db_connect

    monkeypatch.setattr(type(settings), "data_path", property(lambda _: tmp_path))
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    source_id = (
        await client.post(
            f"{API}/data-sources",
            headers=headers,
            json={"workspaceId": ws, "alias": "omop", "name": "OMOP",
                  "sourceType": "database", "connectionConfig": {"engine": "duckdb", "managed": True}},
        )
    ).json()["id"]
    r = await client.post(
        f"{API}/data-sources/{source_id}/create-from-ddl",
        headers=headers, json={"ddl": "CREATE TABLE person (person_id BIGINT);"},
    )
    assert r.status_code == 200, r.text

    handle = db_connect.EtlRunHandle()
    data_source_service._claim_for_etl([source_id], handle)
    try:
        for r in (
            await client.get(f"{API}/data-sources/{source_id}/schema", headers=headers),
            await client.post(f"{API}/data-sources/{source_id}/query", headers=headers,
                              json={"sql": "SELECT 1"}),
        ):
            assert r.status_code == 409, r.text
            assert r.json()["detail"]["code"] == "database_etl_running"

        r = await client.post(f"{API}/data-sources/{source_id}/etl-run/stop", headers=headers)
        assert r.status_code == 204, r.text
        assert handle.cancelled
        r = await client.get(f"{API}/data-sources/{source_id}/schema", headers=headers)
        assert r.json()["detail"]["stopping"] is True
    finally:
        data_source_service._release_from_etl([source_id], handle)

    r = await client.get(f"{API}/data-sources/{source_id}/schema", headers=headers)
    assert r.status_code == 200, r.text
    r = await client.post(f"{API}/data-sources/{source_id}/etl-run/stop", headers=headers)
    assert r.status_code == 404


async def test_managed_database_exposes_its_file_path(client, tmp_path, monkeypatch):
    """The user attaches the same .duckdb from an R/Python script outside Linkr,
    so the sidebar needs the real disk path."""
    from app.config import settings
    from app.services.data import managed_db

    monkeypatch.setattr(type(settings), "data_path", property(lambda _: tmp_path))

    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    created = (
        await client.post(
            f"{API}/data-sources",
            headers=headers,
            json={
                "workspaceId": ws,
                "alias": "omop",
                "name": "OMOP",
                "sourceType": "database",
                "connectionConfig": {"engine": "duckdb", "managed": True},
            },
        )
    ).json()

    # Before materialisation: the file it will be is not made yet.
    before = (
        await client.get(f"{API}/data-sources/{created['id']}/connection-info", headers=headers)
    ).json()
    assert before["exists"] is False

    await client.post(
        f"{API}/data-sources/{created['id']}/create-from-ddl",
        headers=headers,
        json={"ddl": "CREATE TABLE person (person_id BIGINT);"},
    )

    after = (
        await client.get(f"{API}/data-sources/{created['id']}/connection-info", headers=headers)
    ).json()
    assert after["exists"] is True
    assert after["kind"] == "file"
    assert after["path"] == str(managed_db.path_for(created["id"]))
    assert after["path"].endswith(".duckdb")
    # A managed file is named by the source id, not content-addressed.
    assert after["blob"] is False


async def test_connection_info_requires_read_access(client, db):
    """It discloses a server filesystem path, so it is permission-gated."""
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    created = (
        await client.post(
            f"{API}/data-sources",
            headers=headers,
            json={
                "workspaceId": ws,
                "alias": "omop",
                "name": "OMOP",
                "sourceType": "database",
                "connectionConfig": {"engine": "duckdb"},
            },
        )
    ).json()
    other = await _create_user(db, client, "mallory")
    r = await client.get(f"{API}/data-sources/{created['id']}/connection-info", headers=other)
    assert r.status_code in (403, 404)


async def test_connection_info_for_an_external_engine_omits_the_password(client):
    """Postgres/MySQL answer with host/port/database so the user can reconnect from
    another tool — but the password must never come back out."""
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    created = (
        await client.post(
            f"{API}/data-sources",
            headers=headers,
            json={
                "workspaceId": ws,
                "alias": "pg",
                "name": "PG",
                "sourceType": "database",
                "connectionConfig": {
                    "engine": "postgresql",
                    "host": "db.example.org",
                    "port": 5432,
                    "database": "omop",
                    "schema": "cdm",
                    "username": "reader",
                    "password": "s3cret",
                },
            },
        )
    ).json()

    info = (
        await client.get(f"{API}/data-sources/{created['id']}/connection-info", headers=headers)
    ).json()
    assert info["kind"] == "external"
    assert info["host"] == "db.example.org" and info["port"] == 5432
    assert info["database"] == "omop" and info["schemaName"] == "cdm"
    assert info["username"] == "reader"
    assert "password" not in info
    assert "s3cret" not in str(info)
    # No local file for a network database.
    assert info["path"] is None


async def test_connection_info_for_a_parquet_folder_points_at_the_directory(client, tmp_path, monkeypatch):
    """A script outside Linkr addresses a Parquet source table by table.

    NOT by the directory: uploaded blobs live in the shared content-addressed
    store, so that directory mixes in every other source's files and its entries
    carry no .parquet suffix for a glob to match. `path` is therefore unset and
    the table -> blob path pairing is the only usable address.
    """
    from app.config import settings

    monkeypatch.setattr(type(settings), "data_path", property(lambda _: tmp_path))

    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    created = (
        await client.post(
            f"{API}/data-sources",
            headers=headers,
            json={
                "workspaceId": ws,
                "alias": "pq",
                "name": "PQ",
                "sourceType": "database",
                "connectionConfig": {"engine": "duckdb"},
            },
        )
    ).json()

    for name in ("person.parquet", "visit_occurrence.parquet"):
        data = f"{name} contents".encode()
        sha = await _upload(client, headers, data, name=name)
        await client.post(
            f"{API}/data-sources/files/import",
            headers=headers,
            json={
                "dataSourceId": created["id"],
                "sha": sha,
                "fileName": name,
                "fileSize": len(data),
            },
        )

    info = (
        await client.get(f"{API}/data-sources/{created['id']}/connection-info", headers=headers)
    ).json()
    assert info["kind"] == "parquet-folder"
    assert sorted(info["fileNames"]) == ["person.parquet", "visit_occurrence.parquet"]
    # No directory to glob — the shared blob store is not this source's folder.
    assert info["path"] is None
    assert info["blob"] is True
    # One entry per logical table, each naming the blob(s) to read. The name is
    # only recoverable from this pairing: the blob path is a bare sha.
    assert [t["table"] for t in info["tables"]] == ["person", "visit_occurrence"]
    for table in info["tables"]:
        assert table["paths"], f"{table['table']} must name at least one blob"
        assert table["exists"] is True
        assert not any(p.endswith(".parquet") for p in table["paths"])


def test_client_database_flattens_a_localized_name():
    """Every source created through the UI stores `name` as a LocalizedString, so a
    schema declaring it a plain `str` rejected all of them and the client endpoint
    500-ed for the whole list — `linkr_databases()` and `linkr_connect()` with it."""
    from app.schemas.data_source import ClientDatabase

    localized = ClientDatabase(
        id="a", alias="mimic_iv", name={"en": "MIMIC-IV", "fr": "MIMIC-IV (fr)"},
        kind="managed",
    )
    assert localized.name == "MIMIC-IV"
    # The alias is what a script addresses the database by, and is never localized.
    assert localized.alias == "mimic_iv"

    # No English: fall through to the first non-blank language rather than error.
    assert ClientDatabase(id="b", alias="e", name={"fr": "Entrepôt"}).name == "Entrepôt"
    # Blank English does not win — it would render as an unnamed database.
    assert ClientDatabase(
        id="c", alias="e", name={"en": "   ", "fr": "Entrepôt"}
    ).name == "Entrepôt"
    # A bare string (seed data, older manifests) is still accepted as-is.
    assert ClientDatabase(id="d", alias="p", name="Plain").name == "Plain"


async def test_server_path_outside_the_roots_is_a_400_not_a_500(client, monkeypatch, tmp_path):
    from app.config import settings

    allowed = tmp_path / "allowed"
    allowed.mkdir()
    monkeypatch.setattr(settings, "fs_browse_roots", str(allowed))
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    outside = {"engine": "duckdb", "serverPath": str(tmp_path / "secret.duckdb")}

    r = await client.post(f"{API}/data-sources", headers=headers, json={
        "workspaceId": ws, "alias": "db", "name": {"en": "DB"}, "sourceType": "database",
        "connectionConfig": outside,
    })
    assert r.status_code == 400

    r = await client.post(f"{API}/data-sources", headers=headers, json={
        "workspaceId": ws, "alias": "db", "name": {"en": "DB"}, "sourceType": "database",
        "connectionConfig": {"engine": "duckdb"},
    })
    assert r.status_code == 201
    r = await client.patch(f"{API}/data-sources/{r.json()['id']}", headers=headers, json={"connectionConfig": outside})
    assert r.status_code == 400


async def test_create_from_ddl_builds_only_a_duckdb_linkr_owns(client, tmp_path, monkeypatch):
    """A database Linkr only connects to — its own DuckDB file named nowhere as
    managed, a server file, another engine — is never swapped for an empty one."""
    from app.config import settings

    files = tmp_path / "files"
    files.mkdir()
    theirs = files / "theirs.duckdb"
    theirs.touch()
    monkeypatch.setattr(type(settings), "data_path", property(lambda _: tmp_path / "data"))
    monkeypatch.setattr(settings, "fs_browse_roots", str(files))
    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    for i, config in enumerate((
        {"engine": "duckdb"},
        {"engine": "duckdb", "managed": True, "serverPath": str(theirs)},
        {"engine": "postgresql", "managed": True, "host": "localhost", "database": "x"},
    )):
        created = await client.post(f"{API}/data-sources", headers=headers, json={
            "workspaceId": ws, "alias": f"db{i}", "name": {"en": "DB"}, "sourceType": "database", "connectionConfig": config,
        })
        assert created.status_code == 201, created.text
        source_id = created.json()["id"]
        r = await client.post(f"{API}/data-sources/{source_id}/create-from-ddl", headers=headers,
                              json={"ddl": "CREATE TABLE person (person_id BIGINT);"})
        assert r.status_code == 400, config
    assert theirs.stat().st_size == 0


async def test_a_query_id_is_a_uuid(client):
    """The ids a cancel remembers come from any reader: only the shape the client
    sends is taken."""
    import uuid as _uuid

    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    source_id = (await client.post(f"{API}/data-sources", headers=headers, json={
        "workspaceId": ws, "alias": "omop", "name": "OMOP", "sourceType": "database",
        "connectionConfig": {"engine": "duckdb"},
    })).json()["id"]
    cancel = f"{API}/data-sources/{source_id}/query/cancel"
    assert (await client.post(cancel, headers=headers, json={"queryId": "x" * 5000})).status_code == 422
    assert (await client.post(cancel, headers=headers, json={"queryId": "job:1"})).status_code == 422
    r = await client.post(cancel, headers=headers, json={"queryId": str(_uuid.uuid4())})
    assert r.status_code == 200 and r.json() == {"cancelled": False}
    bad = await client.post(f"{API}/data-sources/{source_id}/query", headers=headers, json={"sql": "SELECT 1", "queryId": "q"})
    assert bad.status_code == 422


async def test_a_database_created_again_under_a_deleted_id_starts_with_no_cache(client, db):
    admin = await _admin_headers(client)
    ws_a, ws_b = await _workspace(client, admin), await _workspace(client, admin)
    _, bob = await _create_member(db, client, admin, ws_b, "bob", "editor")
    ds_id = "11111111-2222-3333-4444-555555555555"
    body = {"id": ds_id, "alias": "db", "name": "db", "sourceType": "database", "connectionConfig": {"engine": "duckdb"}}
    assert (await client.post(f"{API}/data-sources", headers=admin, json={**body, "workspaceId": ws_a})).status_code == 201
    stats = {"computedAt": "2026-10-22T00:00:00Z", "payload": {"summary": {"patientCount": 4242}}}
    assert (await client.put(f"{API}/data-sources/{ds_id}/stats-cache", headers=admin, json=stats)).status_code == 200
    assert (await client.put(f"{API}/data-sources/{ds_id}/concept-stats/7", headers=admin, json={"stats": {"rowCount": 9}})).status_code == 200
    assert (await client.delete(f"{API}/data-sources/{ds_id}", headers=admin)).status_code == 204

    assert (await client.post(f"{API}/data-sources", headers=bob, json={**body, "workspaceId": ws_b})).status_code == 201
    r = await client.get(f"{API}/data-sources/{ds_id}/stats-cache", headers=bob)
    assert r.status_code == 200 and r.json() is None
    assert (await client.get(f"{API}/data-sources/{ds_id}/concept-stats/7", headers=bob)).status_code == 404


async def test_connection_info_says_whether_a_derivation_is_writing_the_database(client):
    from app.services import cohort_derive_service

    headers = await _admin_headers(client)
    ws = await _workspace(client, headers)
    created = (
        await client.post(
            f"{API}/data-sources",
            headers=headers,
            json={
                "workspaceId": ws,
                "alias": "derived",
                "name": "Derived",
                "sourceType": "database",
                "connectionConfig": {"engine": "duckdb", "managed": True},
            },
        )
    ).json()
    url = f"{API}/data-sources/{created['id']}/connection-info"

    assert (await client.get(url, headers=headers)).json()["building"] is False
    cohort_derive_service.reserve(created["id"])
    try:
        assert (await client.get(url, headers=headers)).json()["building"] is True
    finally:
        cohort_derive_service.release(created["id"])
    assert (await client.get(url, headers=headers)).json()["building"] is False
