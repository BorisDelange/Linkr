"""Forge HTTPS trust: the Windows system store there, httpx's default elsewhere,
and never a client with verification turned off."""

import ssl

import httpx
import pytest

from app.core import tls
from app.services import forge_service, git_service

POINTER = (
    b"version https://git-lfs.github.com/spec/v1\n"
    b"oid sha256:1adfb887c7b18ab9fcf3e1b78caa937316e063c4e0d8027335a0ccb1a9c65560\n"
    b"size 15956\n"
)


@pytest.fixture(autouse=True)
def _fresh_cache():
    tls.forge_verify.cache_clear()
    yield
    tls.forge_verify.cache_clear()


def test_outside_windows_httpx_keeps_its_default(monkeypatch):
    monkeypatch.setattr(tls.sys, "platform", "linux")
    assert tls.forge_verify() is True


def test_on_windows_the_system_store_still_verifies(monkeypatch):
    pytest.importorskip("truststore")
    monkeypatch.setattr(tls.sys, "platform", "win32")
    ctx = tls.forge_verify()
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname


def test_forge_api_client_uses_the_forge_trust(monkeypatch):
    sentinel = ssl.create_default_context()
    monkeypatch.setattr(forge_service, "forge_verify", lambda: sentinel)
    seen = {}
    monkeypatch.setattr(forge_service.httpx, "AsyncClient", lambda **kw: seen.update(kw))
    forge_service._client("t", "gitlab")
    assert seen["verify"] is sentinel


def test_lfs_download_client_uses_the_forge_trust(tmp_path, monkeypatch):
    sentinel = ssl.create_default_context()
    monkeypatch.setattr(git_service, "forge_verify", lambda: sentinel)
    monkeypatch.setattr(git_service, "_reject_internal_host", lambda url: None)
    seen = {}

    def client(**kw):
        seen.update(kw)
        raise httpx.ConnectError("stop before any network")

    monkeypatch.setattr(git_service.httpx, "Client", client)
    (tmp_path / ".git").mkdir()
    (tmp_path / "data.parquet").write_bytes(POINTER)

    assert git_service._lfs_pull_http(tmp_path, "https://framagit.org/g/r.git", None) == "other"
    assert seen["verify"] is sentinel
