import pytest
from fastapi import HTTPException

from dashboard.api.security import create_access_token, decode_access_token, verify_admin_password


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


@pytest.mark.parametrize("host", ["0.0.0.0", "127.0.0.1"])
def test_dashboard_rejects_guessable_jwt_key_for_any_configured_host(monkeypatch, host):
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "guessable-key")
    monkeypatch.setenv("DASHBOARD_HOST", host)
    with pytest.raises(HTTPException) as error:
        create_access_token({"sub": "admin"})
    assert error.value.status_code == 503
    assert "DASHBOARD_SECRET_KEY" in error.value.detail
