"""Browser cross-origin configuration."""

from fastapi.testclient import TestClient

from nobookends_sync.api import create_app
from nobookends_sync.config import Settings, parse_cors_origins


ORIGIN = "https://app.example.com"


def preflight(client, origin):
    return client.options("/api/v1/health", headers={
        "Origin": origin,
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization, content-type, if-none-match",
    })


def test_default_has_no_cors(monkeypatch, tmp_path):
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    with TestClient(create_app(Settings(data_dir=tmp_path), start_background=False, gpu=False)) as client:
        assert "access-control-allow-origin" not in client.get(
            "/api/v1/health", headers={"Origin": ORIGIN}).headers
        response = preflight(client, ORIGIN)
        assert response.status_code != 200
        assert "access-control-allow-origin" not in response.headers


def test_allowed_origin(monkeypatch, tmp_path):
    monkeypatch.setenv("CORS_ORIGINS", ORIGIN)
    with TestClient(create_app(Settings(data_dir=tmp_path), start_background=False, gpu=False)) as client:
        response = preflight(client, ORIGIN)
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == ORIGIN
        got = client.get("/api/v1/health", headers={"Origin": ORIGIN})
        assert got.headers["access-control-allow-origin"] == ORIGIN
        assert "etag" in got.headers["access-control-expose-headers"].lower()
        assert "access-control-allow-origin" not in client.get(
            "/api/v1/health", headers={"Origin": "https://other.example.com"}).headers


def test_wildcard_origin(monkeypatch, tmp_path):
    monkeypatch.setenv("CORS_ORIGINS", "*")
    with TestClient(create_app(Settings(data_dir=tmp_path), start_background=False, gpu=False)) as client:
        response = preflight(client, "https://other.example.com")
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == "*"


def test_parse_origins():
    assert parse_cors_origins(" , https://app.example.com , , https://other.example.com, ") == [
        "https://app.example.com", "https://other.example.com"]
    assert parse_cors_origins(" , ") == []
