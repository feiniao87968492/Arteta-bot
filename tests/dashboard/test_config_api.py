import pytest
from fastapi.testclient import TestClient

from dashboard.api.main import create_app
from dashboard.api.routers import config as config_router


def _client(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("DEEPSEEK_API_KEY=old-secret\nOTHER=keep\n", encoding="utf-8")
    monkeypatch.setenv("DASHBOARD_ADMIN_PASSWORD", "secret")
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "unit-test-secret")
    monkeypatch.setenv("DASHBOARD_ENV_FILE", str(env_file))
    client = TestClient(create_app())
    login = client.post("/api/auth/login", json={"password": "secret"})
    return client, {"Authorization": "Bearer " + login.json()["data"]["token"]}, env_file


def test_provider_config_requires_a_verified_login(monkeypatch, tmp_path):
    client, headers, _ = _client(monkeypatch, tmp_path)
    assert client.get("/api/config/providers").status_code == 401
    assert client.post("/api/config/providers/magpie/test", json={}).status_code == 401
    assert client.get("/api/config/providers", headers=headers).status_code == 200


@pytest.mark.parametrize("path", [
    "/api/config/keys", "/api/config/restart-bot",
    "/api/config/providers/chat/validate", "/api/config/providers/chat/apply",
    "/api/config/providers/image_generation/apply",
])
def test_configuration_write_endpoints_are_removed(monkeypatch, tmp_path, path):
    client, headers, env_file = _client(monkeypatch, tmp_path)
    before = env_file.read_bytes()
    response = client.post(path, json={"values": {"DEEPSEEK_API_KEY": "new"}}, headers=headers)
    assert response.status_code in (404, 405)
    assert env_file.read_bytes() == before


def test_connectivity_endpoint_has_no_configuration_inputs_or_side_effects(monkeypatch, tmp_path):
    client, headers, env_file = _client(monkeypatch, tmp_path)
    before = env_file.read_bytes()
    calls = []

    class Service:
        async def test(self, provider_id):
            calls.append(provider_id)
            return {"provider": provider_id, "ok": True, "duration_ms": 4}

    monkeypatch.setattr(config_router, "_connectivity_service", lambda: Service())
    monkeypatch.setenv("DASHBOARD_READONLY", "true")
    response = client.post("/api/config/providers/magpie/test", headers=headers, json={})
    assert response.status_code == 200
    assert response.json()["data"]["ok"] is True
    invalid = client.post(
        "/api/config/providers/magpie/test", headers=headers,
        json={"values": {"ARTETA_MAGPIE_URL": "https://attacker.example"}},
    )
    assert invalid.status_code == 422
    assert calls == ["magpie"]
    assert env_file.read_bytes() == before


def test_provider_listing_exposes_no_saved_keys(monkeypatch, tmp_path):
    client, headers, _ = _client(monkeypatch, tmp_path)
    response = client.get("/api/config/providers", headers=headers)
    assert "old-secret" not in response.text
    for provider in response.json()["data"]:
        assert "fields" not in provider and "values" not in provider


def test_connectivity_error_is_reported_without_writing_config(monkeypatch, tmp_path):
    from dashboard.api.services.connectivity_service import ConnectivityError
    client, headers, env_file = _client(monkeypatch, tmp_path)
    before = env_file.read_bytes()

    class Service:
        async def test(self, provider_id):
            raise ConnectivityError("服务返回 HTTP 401")

    monkeypatch.setattr(config_router, "_connectivity_service", lambda: Service())
    response = client.post("/api/config/providers/magpie/test", headers=headers, json={})
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "服务返回 HTTP 401"
    assert env_file.read_bytes() == before
