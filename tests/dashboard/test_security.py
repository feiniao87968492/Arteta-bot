import os
import secrets
import subprocess
import sys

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
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", secrets.token_urlsafe(32))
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


@pytest.mark.parametrize("host", [None, "127.0.0.1", "localhost", "0.0.0.0", "::"])
def test_missing_signing_key_is_rejected_without_inferring_server_bind(monkeypatch, host):
    monkeypatch.delenv("DASHBOARD_SECRET_KEY", raising=False)
    monkeypatch.setenv("DASHBOARD_PUBLIC", "false")
    if host is None:
        monkeypatch.delenv("DASHBOARD_HOST", raising=False)
    else:
        monkeypatch.setenv("DASHBOARD_HOST", host)
    with pytest.raises(HTTPException) as error:
        create_access_token({"sub": "admin"})
    assert error.value.status_code == 503
    assert "explicit DASHBOARD_SECRET_KEY" in error.value.detail


def test_explicit_signing_key_verifies_tokens_across_independent_processes(monkeypatch):
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", secrets.token_urlsafe(32))
    monkeypatch.setenv("DASHBOARD_PUBLIC", "false")
    monkeypatch.setenv("DASHBOARD_HOST", "127.0.0.1")
    root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    issued = subprocess.run(
        [sys.executable, "-c", "from dashboard.api.security import create_access_token; print(create_access_token({'sub': 'admin'}))"],
        cwd=root, capture_output=True, text=True, check=True, timeout=15,
    ).stdout.strip()
    for attempt in range(2):
        verified = subprocess.run(
            [sys.executable, "-c", "import sys; from dashboard.api.security import decode_access_token; print(decode_access_token(sys.stdin.read())['sub'])"],
            input=issued, cwd=root, capture_output=True, text=True, check=True, timeout=15,
        )
        assert verified.stdout.strip() == "admin"
