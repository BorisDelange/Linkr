"""Reaching an external database: the connection test is bounded and never a job;
listing the tables is one only when it lasts, and is stoppable there."""

import asyncio
import socket
import threading

import pytest

from app.core import deferred
from app.services import data_source_service
from app.services.data import db_connect

API = "/api/v1"


@pytest.fixture
def silent_server():
    """Accepts connections and never sends a byte, as a port that expects TLS or
    HTTP does to a MySQL client."""
    held = []
    with socket.create_server(("127.0.0.1", 0)) as server:
        def accept():
            while True:
                try:
                    held.append(server.accept()[0])
                except OSError:
                    return

        threading.Thread(target=accept, daemon=True).start()
        yield server.getsockname()[1]
    for conn in held:
        conn.close()


def _config(engine, port):
    return {"engine": engine, "host": "127.0.0.1", "port": port, "username": "u", "database": "d"}


@pytest.mark.parametrize("engine", ["doris", "mysql"])
def test_a_server_that_sends_no_greeting_is_reported_not_waited_for(silent_server, monkeypatch, engine):
    monkeypatch.setattr(db_connect, "CONNECT_TIMEOUT_S", 0.2)
    with pytest.raises(db_connect.ConnectionFailed) as failed:
        db_connect.introspect_external(_config(engine, silent_server), "pw-for-tests-only")
    assert "sent nothing" in failed.value.driver_text
    assert "127.0.0.1" not in str(failed.value), "only the logs and an admin read the address"


@pytest.mark.parametrize(("greeting", "accepted"), [
    (b"\x4a\x00\x00\x00\x0a5.7.99\x00", True),
    (b"\x17\x00\x00\x00\xff\x10\x04Too many connections", True),
    (b"\x00\x00\x18\x04\x00\x00\x00\x00\x00", False),  # HTTP/2 settings: Arrow Flight's port
    (b"HTTP/1.1 400 Bad Request\r\n", False),
    (b"", True),  # closed at once: the driver words it
])
def test_another_protocol_is_told_from_mysql(greeting, accepted):
    with socket.create_server(("127.0.0.1", 0)) as server:
        def greet():
            conn = server.accept()[0]
            conn.sendall(greeting)
            conn.close()

        threading.Thread(target=greet, daemon=True).start()
        config = _config("doris", server.getsockname()[1])
        if accepted:
            db_connect.require_answering_server(config)
        else:
            with pytest.raises(db_connect.ConnectionFailed) as failed:
                db_connect.require_answering_server(config)
            assert "does not speak the MySQL protocol" in failed.value.driver_text


def test_a_postgres_server_is_not_expected_to_speak_first(silent_server, monkeypatch):
    monkeypatch.setattr(db_connect, "CONNECT_TIMEOUT_S", 0.2)
    db_connect.require_answering_server(_config("postgresql", silent_server))


def test_an_address_that_drops_packets_is_reported(monkeypatch):
    def dropped(address, timeout):
        raise TimeoutError

    monkeypatch.setattr(db_connect.socket, "create_connection", dropped)
    with pytest.raises(db_connect.ConnectionFailed) as failed:
        db_connect.require_answering_server(_config("doris", 9030))
    assert "did not answer" in failed.value.driver_text


def test_a_refused_connection_and_a_socket_directory_are_left_to_the_driver(monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
    db_connect.require_answering_server(_config("doris", port))
    monkeypatch.setattr(db_connect.socket, "create_connection", lambda *a: pytest.fail("no TCP connection expected"))
    db_connect.require_answering_server({"engine": "postgresql", "host": "/var/run/postgresql"})


async def _setup(client):
    await client.post(f"{API}/setup/initialize", json={"username": "admin", "password": "pw-for-tests-only"})
    r = await client.post(f"{API}/auth/login", json={"username": "admin", "password": "pw-for-tests-only"})
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    ws = (await client.post(f"{API}/workspaces", headers=headers, json={"name": {"en": "W"}})).json()["id"]
    return headers, ws


async def _database(client, headers, ws):
    r = await client.post(f"{API}/data-sources", headers=headers, json={
        "workspaceId": ws, "alias": "d", "name": "D", "sourceType": "database",
        "connectionConfig": {**_config("doris", 9030), "password": "pw-for-tests-only"},
    })
    return r.json()["id"]


async def _jobs(client, headers, ws):
    return (await client.get(f"{API}/workspaces/{ws}/jobs", headers=headers)).json()


async def _ended(client, headers, ws):
    for _ in range(100):
        (job,) = await _jobs(client, headers, ws)
        if job["status"] not in ("queued", "running"):
            return job
        await asyncio.sleep(0.02)
    raise AssertionError(f"still {job['status']}")


async def test_a_connection_that_never_completes_fails_and_is_no_job(client, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(db_connect, "check_external", lambda config, password: release.wait(10))
    monkeypatch.setattr(data_source_service, "CONNECTION_TEST_S", 0.1)
    monkeypatch.setattr(data_source_service, "_TEST_LET_GO_S", 0.05)
    headers, ws = await _setup(client)
    source_id = await _database(client, headers, ws)
    try:
        body = {"workspaceId": ws, "connectionConfig": _config("doris", 9030)}
        for r in (
            await client.post(f"{API}/data-sources/test-connection", headers=headers, json=body),
            await client.post(f"{API}/data-sources/{source_id}/retest", headers=headers),
        ):
            assert r.status_code == 200
            assert r.json()["ok"] is False and "127.0.0.1:9030 did not complete the connection" in r.json()["error"]
    finally:
        release.set()
    assert await _jobs(client, headers, ws) == []


async def test_a_connection_test_reads_no_table(client, monkeypatch):
    monkeypatch.setattr(db_connect, "check_external", lambda config, password: None)
    monkeypatch.setattr(db_connect, "introspect_external", lambda *a: pytest.fail("the test listed the tables"))
    headers, ws = await _setup(client)
    body = {"workspaceId": ws, "connectionConfig": _config("doris", 9030)}
    r = await client.post(f"{API}/data-sources/test-connection", headers=headers, json=body)
    assert r.json() == {"ok": True, "error": None}


async def _listing(client, monkeypatch, introspect):
    monkeypatch.setattr(data_source_service, "introspect", introspect)
    headers, ws = await _setup(client)
    source_id = await _database(client, headers, ws)
    return headers, ws, await client.get(f"{API}/data-sources/{source_id}/schema", headers=headers)


async def test_a_quick_listing_of_the_tables_is_no_job(client, monkeypatch):
    async def answers(db, source, login):
        return [{"name": "person", "columns": []}]

    headers, ws, r = await _listing(client, monkeypatch, answers)
    assert r.status_code == 200 and [t["name"] for t in r.json()] == ["person"]
    assert await _jobs(client, headers, ws) == []


async def test_a_long_listing_is_a_job_that_says_how_it_ended(client, monkeypatch):
    gate = asyncio.Event()

    async def answers_late(db, source, login):
        await gate.wait()
        return [{"name": "person", "columns": []}]

    monkeypatch.setattr(deferred, "WAIT_SECONDS", 0.05)
    headers, ws, r = await _listing(client, monkeypatch, answers_late)
    assert r.status_code == 202
    gate.set()
    job = await _ended(client, headers, ws)
    assert job["status"] == "done" and job["summary"] == "1 tables"
    r = await client.get(f"{API}/deferred/{r.json()['deferredTaskId']}", headers=headers)
    assert r.json() == [{"name": "person", "columns": []}]


async def test_a_long_listing_is_stopped_from_the_panel(client, monkeypatch):
    async def never(db, source, login):
        await asyncio.Event().wait()

    monkeypatch.setattr(deferred, "WAIT_SECONDS", 0.05)
    monkeypatch.setattr("app.api.v1.routes.data_sources._CHECK_LET_GO_S", 0.05)
    headers, ws, r = await _listing(client, monkeypatch, never)
    (job,) = await _jobs(client, headers, ws)
    assert job["status"] == "running" and job["cancellable"] is True
    assert (await client.post(f"{API}/jobs/{job['id']}/cancel", headers=headers)).status_code == 204
    assert (await _ended(client, headers, ws))["status"] == "cancelled"
    assert (await client.get(f"{API}/deferred/{r.json()['deferredTaskId']}", headers=headers)).status_code == 499
