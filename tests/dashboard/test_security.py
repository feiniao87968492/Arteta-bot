from dashboard.api.security import create_access_token, decode_access_token, verify_admin_password
from fastapi import HTTPException
import pytest


def test_verify_admin_password_requires_configured_password(monkeypatch):
    monkeypatch.setenv("DASHBOARD_ADMIN_PASSWORD", "secret")
    assert verify_admin_password("secret") is True
    assert verify_admin_password("wrong") is False


def test_verify_admin_password_rejects_when_unconfigured(monkeypatch):
    monkeypatch.delenv("DASHBOARD_ADMIN_PASSWORD", raising=False)
    assert verify_admin_password("") is False
    assert verify_admin_password("anything") is False


def test_token_round_trip(monkeypatch):
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "unit-test-secret")
    token = create_access_token({"sub": "admin"})
    payload = decode_access_token(token)
    assert payload["sub"] == "admin"


def test_multiple_workers_require_stable_dashboard_key(monkeypatch):
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    monkeypatch.setenv("DASHBOARD_PUBLIC", "false")
    monkeypatch.delenv("DASHBOARD_SECRET_KEY", raising=False)
    with pytest.raises(HTTPException, match="multiple Dashboard workers"):
        create_access_token({"sub": "admin"})
