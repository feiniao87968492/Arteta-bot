import pytest
from fastapi import HTTPException
from jose import jwt

from dashboard.api.config import DEV_SECRET_KEY
from dashboard.api.security import (
    ALGORITHM,
    create_access_token,
    decode_access_token,
    require_verified_auth,
    verify_admin_password,
)


def test_verify_admin_password_requires_configured_password(monkeypatch):
    monkeypatch.setenv("DASHBOARD_ADMIN_PASSWORD", "secret")
    assert verify_admin_password("secret") is True
    assert verify_admin_password("wrong") is False


def test_verify_admin_password_rejects_when_unconfigured(monkeypatch):
    monkeypatch.delenv("DASHBOARD_ADMIN_PASSWORD", raising=False)
    assert verify_admin_password("") is False
    assert verify_admin_password("anything") is False


def test_token_round_trip(monkeypatch):
    monkeypatch.delenv("DASHBOARD_SECRET_KEY", raising=False)
    token = create_access_token({"sub": "admin"})
    payload = decode_access_token(token)
    assert payload["sub"] == "admin"


def test_local_login_rejects_tokens_signed_with_legacy_development_key(monkeypatch):
    monkeypatch.setenv("DASHBOARD_HOST", "127.0.0.1")
    monkeypatch.setenv("DASHBOARD_PUBLIC", "false")
    monkeypatch.delenv("DASHBOARD_SECRET_KEY", raising=False)
    legacy_token = jwt.encode({"sub": "admin"}, DEV_SECRET_KEY, algorithm=ALGORITHM)

    with pytest.raises(HTTPException) as rejected:
        require_verified_auth("Bearer " + legacy_token)

    assert rejected.value.status_code == 401
    current_token = create_access_token({"sub": "admin"})
    assert require_verified_auth("Bearer " + current_token) == {"sub": "admin"}
