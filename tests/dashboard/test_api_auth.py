import pytest
from fastapi.testclient import TestClient

from dashboard.api.main import create_app


def test_health_returns_ok():
    client = TestClient(create_app())
    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["data"]["status"] == "healthy"


def test_unconfigured_key_cannot_authenticate_a_forged_development_token(monkeypatch):
    from jose import jwt
    from dashboard.api.config import DEV_SECRET_KEY
    from dashboard.api.security import ALGORITHM

    monkeypatch.delenv("DASHBOARD_SECRET_KEY", raising=False)
    monkeypatch.setenv("DASHBOARD_PUBLIC", "false")
    monkeypatch.setenv("DASHBOARD_ADMIN_PASSWORD", "fixture-password")
    client = TestClient(create_app())
    forged = jwt.encode({"sub": "admin"}, DEV_SECRET_KEY, algorithm=ALGORITHM)
    assert client.get("/api/auth/me", headers={"Authorization": "Bearer " + forged}).status_code == 401
    login = client.post("/api/auth/login", json={"password": "fixture-password"})
    assert login.status_code == 200
    token = login.json()["data"]["token"]
    assert client.get("/api/auth/me", headers={"Authorization": "Bearer " + token}).status_code == 200


def test_login_requires_the_configured_dashboard_password(monkeypatch):
    monkeypatch.setenv("DASHBOARD_ADMIN_PASSWORD", "secret")
    monkeypatch.delenv("DASHBOARD_SECRET_KEY", raising=False)
    client = TestClient(create_app())

    rejected = client.post("/api/auth/login", json={"password": "wrong"})
    accepted = client.post("/api/auth/login", json={"password": "secret"})

    assert rejected.status_code == 401
    assert accepted.status_code == 200
    assert accepted.json()["data"]["token"]


@pytest.mark.parametrize("method,path,payload", [
    ("GET", "/api/overview", None),
    ("GET", "/api/logs", None),
    ("GET", "/api/groups", None),
    ("GET", "/api/memories?group_id=auth-test", None),
    ("GET", "/api/prompts", None),
    ("GET", "/api/docs/tree", None),
    ("GET", "/api/bot-power", None),
    ("POST", "/api/bot-chat/messages", {"message": "hello", "group_id": "g", "user_id": "u"}),
    ("GET", "/api/auth/me", None),
])
@pytest.mark.parametrize("authorization", [None, "Bearer invalid.jwt.token"])
def test_dashboard_private_routes_require_a_valid_login_token(monkeypatch, method, path, payload, authorization):
    monkeypatch.setenv("DASHBOARD_ADMIN_PASSWORD", "auth-test-password")
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "auth-test-signing-key")
    monkeypatch.setenv("DASHBOARD_PUBLIC", "false")
    client = TestClient(create_app())
    headers = {} if authorization is None else {"Authorization": authorization}

    response = client.request(method, path, json=payload, headers=headers)

    assert response.status_code == 401


def test_dashboard_private_route_accepts_token_from_password_login(monkeypatch):
    monkeypatch.setenv("DASHBOARD_ADMIN_PASSWORD", "auth-test-password")
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "auth-test-signing-key")
    monkeypatch.setenv("DASHBOARD_PUBLIC", "false")
    client = TestClient(create_app())
    login = client.post("/api/auth/login", json={"password": "auth-test-password"})
    assert login.status_code == 200

    response = client.get("/api/docs/tree", headers={"Authorization": "Bearer " + login.json()["data"]["token"]})

    assert response.status_code == 200


def test_public_dashboard_rejects_forged_token_signed_with_guessable_key(monkeypatch):
    from jose import jwt
    from dashboard.api.security import ALGORITHM

    weak_key = "guessable-" + "A" * 40
    monkeypatch.setenv("DASHBOARD_HOST", "0.0.0.0")
    monkeypatch.setenv("DASHBOARD_PUBLIC", "true")
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", weak_key)
    token = jwt.encode({"sub": "admin"}, weak_key, algorithm=ALGORITHM)
    response = TestClient(create_app()).get("/api/overview", headers={"Authorization": "Bearer " + token})

    assert response.status_code == 503
    assert "generated with secrets.token_urlsafe(32)" in response.json()["detail"]
