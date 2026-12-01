"""Tests for the POST /proxy-fetch route (proxy and httpx fully mocked)."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sweatpants.api.auth import AuthPrincipal, get_auth_principal
from sweatpants.api.routes import router


@pytest.fixture(autouse=True)
def fake_proxy_settings(monkeypatch):
    monkeypatch.setenv("SWEATPANTS_PROXY_URL", "http://user:pass@proxy.test.invalid:12345")
    monkeypatch.setenv(
        "SWEATPANTS_PROXY_ROTATION_URL",
        "http://user-session-{session}:pass@proxy.test.invalid:12345",
    )


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_auth_principal] = lambda: AuthPrincipal(
        kind="signed", sub=1, scopes=("proxy:fetch",)
    )
    with TestClient(app) as c:
        yield c


@pytest.fixture
def mock_async_client():
    """Patch httpx.AsyncClient inside the proxy client; no network."""
    response = MagicMock(spec=httpx.Response)
    response.text = "upstream body"
    response.status_code = 200
    response.headers = {"content-type": "text/plain"}

    with patch("sweatpants.proxy.client.httpx.AsyncClient") as mock_cls:
        instance = AsyncMock()
        instance.request.return_value = response
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        mock_cls.return_value = instance
        yield mock_cls, instance, response


def test_proxy_fetch_without_geo(client, mock_async_client):
    mock_cls, instance, _ = mock_async_client
    resp = client.post("/proxy-fetch", json={"url": "https://example.com"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["status_code"] == 200
    assert body["content"] == "upstream body"
    assert mock_cls.call_args.kwargs["proxy"] == "http://user:pass@proxy.test.invalid:12345"
    assert instance.request.call_args.args == ("GET", "https://example.com")


def test_proxy_fetch_with_geo(client, mock_async_client):
    mock_cls, _, _ = mock_async_client
    resp = client.post("/proxy-fetch", json={"url": "https://example.com", "geo": "us"})

    assert resp.status_code == 200
    assert resp.json()["success"] is True
    assert mock_cls.call_args.kwargs["proxy"] == (
        "http://user-country-us:pass@proxy.test.invalid:12345"
    )


def test_proxy_fetch_with_geo_and_session(client, mock_async_client):
    mock_cls, _, _ = mock_async_client
    resp = client.post(
        "/proxy-fetch",
        json={"url": "https://example.com", "geo": "CA", "session_id": "s1"},
    )

    assert resp.status_code == 200
    assert mock_cls.call_args.kwargs["proxy"] == (
        "http://user-session-s1-country-ca:pass@proxy.test.invalid:12345"
    )


def test_upstream_error_status_passes_through(client, mock_async_client):
    _, _, response = mock_async_client
    response.status_code = 403
    response.text = "blocked"

    resp = client.post("/proxy-fetch", json={"url": "https://example.com"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["status_code"] == 403
    assert body["content"] == "blocked"


def test_proxy_not_configured_returns_503(client, monkeypatch, mock_async_client):
    monkeypatch.setenv("SWEATPANTS_PROXY_URL", "")
    resp = client.post("/proxy-fetch", json={"url": "https://example.com"})

    assert resp.status_code == 503
    body = resp.json()
    assert body["success"] is False
    assert "Proxy not configured" in body["error"]


def test_transport_failure_returns_502(client, mock_async_client):
    _, instance, _ = mock_async_client
    instance.request.side_effect = httpx.ConnectError("proxy unreachable")

    resp = client.post("/proxy-fetch", json={"url": "https://example.com"})

    assert resp.status_code == 502
    body = resp.json()
    assert body["success"] is False
    assert "proxy unreachable" in body["error"]


def test_invalid_geo_returns_400(client, mock_async_client):
    mock_cls, _, _ = mock_async_client
    resp = client.post("/proxy-fetch", json={"url": "https://example.com", "geo": "usa"})

    assert resp.status_code == 400
    assert resp.json()["success"] is False
    mock_cls.assert_not_called()
