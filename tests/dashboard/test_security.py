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


@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
@pytest.mark.parametrize("key", [None, "dev-secret"])
def test_unconfigured_key_never_uses_a_process_fallback(monkeypatch, host, key):
    monkeypatch.setenv("DASHBOARD_HOST", host)
    monkeypatch.setenv("DASHBOARD_PUBLIC", "false")
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    if key is None:
        monkeypatch.delenv("DASHBOARD_SECRET_KEY", raising=False)
    else:
        monkeypatch.setenv("DASHBOARD_SECRET_KEY", key)
    with pytest.raises(HTTPException) as rejected:
        create_access_token({"sub": "admin"})
    assert rejected.value.status_code == 500


def test_persistent_key_verifies_across_independent_workers(monkeypatch):
    import os
    import subprocess
    import sys

    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "shared-worker-test-key-23")
    token = create_access_token({"sub": "admin"})
    result = subprocess.run(
        [sys.executable, "-c", "import os; from dashboard.api.security import decode_access_token; print(decode_access_token(os.environ['TEST_TOKEN'])['sub'])"],
        env=dict(os.environ, TEST_TOKEN=token), capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "admin"
