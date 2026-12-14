from dataclasses import replace
import secrets
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from dashboard.api.config import DEV_SECRET_KEY, get_settings
from dashboard.api.main import create_app
from dashboard.api.routers import verify as verify_router


@pytest.fixture
def verify_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_ADMIN_PASSWORD", "verify-test-password")
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", secrets.token_urlsafe(32))
    monkeypatch.setenv("DASHBOARD_PUBLIC", "false")
    monkeypatch.setenv("DASHBOARD_READONLY", "false")
    output = tmp_path / "output.log"
    output.write_text("injected output\n", encoding="utf-8")
    calls = []

    class InjectedService:
        def start_run(self, suites, cases, online, allow_side_effects):
            calls.append(("start", suites, cases, online, allow_side_effects))
            return "injected-run"

        def stream_lines(self, run_id):
            calls.append(("stream", run_id))
            yield output.read_text(encoding="utf-8").strip()

        def latest_report(self):
            calls.append(("report",))
            return {"fixture": True}

        def list_runs(self, limit=20):
            calls.append(("list", limit))
            return [{"run_id": "retained-run", "status": "uncompleted"}]

    monkeypatch.setattr(verify_router, "service", InjectedService())
    monkeypatch.setattr(verify_router, "get_settings", lambda: replace(get_settings(), audit_log_path=str(tmp_path / "audit.log")))
    client = TestClient(create_app())
    assert client.post("/api/auth/login", json={"password": "incorrect"}).status_code == 401
    login = client.post("/api/auth/login", json={"password": "verify-test-password"})
    assert login.status_code == 200
    headers = {"Authorization": "Bearer " + login.json()["data"]["token"]}
    return client, headers, calls


@pytest.mark.parametrize("authorization", [None, "Bearer invalid.jwt.token", "Basic invalid"])
@pytest.mark.parametrize("method,path", [
    ("POST", "/api/verify/runs"),
    ("GET", "/api/verify/runs/injected-run/events"),
    ("GET", "/api/verify/runs"),
    ("GET", "/api/verify/latest-report"),
])
def test_verify_routes_require_real_login_before_any_service_access(verify_client, authorization, method, path):
    client, _, calls = verify_client
    headers = {} if authorization is None else {"Authorization": authorization}
    response = client.request(method, path, headers=headers, json={} if method == "POST" else None)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert calls == []


def test_prelaunch_storage_oserror_returns_sanitized_unavailable(verify_client, monkeypatch):
    client, headers, calls = verify_client

    def unavailable(*args):
        raise OSError("private-path-secret")

    monkeypatch.setattr(verify_router.service, "start_run", unavailable)
    response = client.post("/api/verify/runs", headers=headers, json={})
    assert response.status_code == 503
    assert response.json()["detail"] == "Verification artifact storage unavailable"
    assert "private-path-secret" not in response.text
    assert calls == []


@pytest.mark.anyio
async def test_verify_rejects_streamed_request_body_before_json_parsing(verify_client):
    _, headers, calls = verify_client

    async def request_body():
        yield b"x" * verify_router.MAX_VERIFY_REQUEST_BYTES
        yield b"x"
        pytest.fail("request body kept reading after the limit")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://test") as client:
        response = await client.post(
            "/api/verify/runs", content=request_body(), headers={**headers, "content-type": "application/json"}
        )
    assert response.status_code == 413
    assert calls == []


@pytest.mark.parametrize("payload", [
    {"suites": ["core"] * 21},
    {"cases": ["fixture"] * 101},
    {"suites": ["x" * 257]},
    {"cases": ["x" * 257]},
])
def test_verify_rejects_unbounded_options_before_accessing_service(verify_client, payload):
    client, headers, calls = verify_client
    assert client.post("/api/verify/runs", headers=headers, json=payload).status_code == 422
    assert calls == []


@pytest.mark.parametrize(
    "error_type,status_code,detail",
    [
        ("VerificationAccessDenied", 403, "Verification access was revoked before launch"),
        ("VerificationCancelled", 409, "Verification was cancelled before launch"),
    ],
)
def test_final_launch_denial_is_not_reported_as_storage_failure(verify_client, monkeypatch, error_type, status_code, detail):
    from dashboard.api.services import verify_service

    client, headers, calls = verify_client
    error = getattr(verify_service, error_type)("private detail")

    def denied(*args):
        raise error

    monkeypatch.setattr(verify_router.service, "start_run", denied)
    response = client.post("/api/verify/runs", headers=headers, json={})
    assert response.status_code == status_code
    assert response.json()["detail"] == detail
    assert "private detail" not in response.text
    assert calls == []


def test_latest_report_storage_error_returns_sanitized_unavailable(verify_client, monkeypatch):
    client, headers, calls = verify_client

    def unavailable():
        from dashboard.api.services.verify_service import ArtifactStorageUnavailable
        raise ArtifactStorageUnavailable("private-report-path")

    monkeypatch.setattr(verify_router.service, "latest_report", unavailable)
    response = client.get("/api/verify/latest-report", headers=headers)
    assert response.status_code == 503
    assert "private-report-path" not in response.text
    assert calls == []


def test_readonly_blocks_start_but_authenticated_inspection_still_works(verify_client, tmp_path, monkeypatch):
    client, headers, calls = verify_client
    monkeypatch.setenv("DASHBOARD_READONLY", "true")
    response = client.post("/api/verify/runs", headers=headers, json={"suites": ["core"]})
    assert response.status_code == 403
    assert calls == []
    assert not (tmp_path / "audit.log").exists()
    assert not (tmp_path / "artifacts").exists()
    events = client.get("/api/verify/runs/injected-run/events", headers=headers)
    assert events.status_code == 200
    assert "injected output" in events.text
    report = client.get("/api/verify/latest-report", headers=headers)
    assert report.status_code == 200
    assert report.json()["data"] == {"fixture": True}
    runs = client.get("/api/verify/runs", headers=headers)
    assert runs.status_code == 200
    assert runs.json()["data"][0]["run_id"] == "retained-run"
    assert calls == [("stream", "injected-run"), ("report",), ("list", 50)]
    monkeypatch.setenv("DASHBOARD_READONLY", "false")
    started = client.post("/api/verify/runs", headers=headers, json={"suites": ["core"], "cases": ["fixture"]})
    assert started.status_code == 200
    assert started.json()["data"]["run_id"] == "injected-run"
    assert calls[-1] == ("start", ["core"], ["fixture"], False, False)
    assert "verify.start" in (tmp_path / "audit.log").read_text(encoding="utf-8")


def test_started_run_survives_route_audit_failure(verify_client, tmp_path, monkeypatch, caplog):
    from dashboard.api.services.verify_service import VerifyService

    client, headers, _ = verify_client
    script = tmp_path / "injected.py"
    script.write_text("print('route injected start')\n", encoding="utf-8")
    starts = []

    class InjectedService(VerifyService):
        def start_run(self, *args):
            self.script_path = str(script)
            run_id = super().start_run(*args)
            starts.append(run_id)
            return run_id

    def failed_audit(*args):
        raise OSError("password=do-not-leak-route-detail")

    monkeypatch.setattr(verify_router, "service", InjectedService(str(tmp_path)))
    monkeypatch.setattr(verify_router.AuditService, "record", failed_audit)
    response = client.post("/api/verify/runs", headers=headers, json={"suites": ["core"]})
    assert response.status_code == 200
    data = response.json()["data"]
    assert starts == [data["run_id"]]
    assert data["audit_status"] == "failed"
    assert "do not start again" in data["warning"]
    assert "do-not-leak" not in response.text + caplog.text
    assert [record.getMessage() for record in caplog.records if record.name == verify_router.__name__] == ["OSError"]
    fresh = VerifyService(str(tmp_path))
    assert list(fresh.stream_lines(data["run_id"], max_seconds=10)) == ["route injected start", "[dashboard] verification exited with code 0"]


def test_run_listing_maps_filesystem_errors_to_sanitized_unavailable(verify_client, monkeypatch):
    client, headers, calls = verify_client

    class UnavailableService:
        def list_runs(self, limit=20):
            calls.append(("list-failed", limit))
            raise OSError("private filesystem detail")

    monkeypatch.setattr(verify_router, "service", UnavailableService())
    response = client.get("/api/verify/runs", headers=headers)
    assert response.status_code == 503
    assert "private filesystem detail" not in response.text
    assert "discovery unavailable" in response.text
    assert calls == [("list-failed", 50)]


def test_event_route_emits_sanitized_storage_failure_event(verify_client, monkeypatch):
    client, headers, _ = verify_client

    class UnavailableService:
        def stream_lines(self, run_id):
            raise PermissionError("private-artifact-path")
            yield "unreachable"

    monkeypatch.setattr(verify_router, "service", UnavailableService())
    response = client.get("/api/verify/runs/injected-run/events", headers=headers)
    assert response.status_code == 200
    assert "verification artifacts unavailable" in response.text
    assert "private-artifact-path" not in response.text


@pytest.mark.parametrize("secret", ["", DEV_SECRET_KEY])
@pytest.mark.parametrize("method,path", [
    ("POST", "/api/verify/runs"),
    ("GET", "/api/verify/runs/injected-run/events"),
    ("GET", "/api/verify/latest-report"),
])
def test_sensitive_verify_routes_reject_development_signing_key_even_when_not_public(verify_client, monkeypatch, secret, method, path):
    from jose import jwt
    from dashboard.api.security import ALGORITHM

    client, _, calls = verify_client
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", secret)
    forged = jwt.encode({"sub": "admin"}, DEV_SECRET_KEY, algorithm=ALGORITHM)
    response = client.request(method, path, headers={"Authorization": "Bearer " + forged}, json={} if method == "POST" else None)
    assert response.status_code == 503
    assert "non-default DASHBOARD_SECRET_KEY" in response.json()["detail"]
    assert calls == []
    assert client.get("/api/health").status_code == 200
    login = client.post("/api/auth/login", json={"password": "verify-test-password"})
    if secret == DEV_SECRET_KEY:
        assert login.status_code == 503
        assert calls == []
        return
    assert login.status_code == 200
    response = client.request(method, path, headers={"Authorization": "Bearer " + login.json()["data"]["token"]}, json={} if method == "POST" else None)
    assert response.status_code == 503
    assert calls == []


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/verify/runs"),
    ("GET", "/api/verify/runs/injected-run/events"),
    ("GET", "/api/verify/latest-report"),
])
def test_default_key_forgery_fails_against_explicit_ops_secret(verify_client, method, path):
    from jose import jwt
    from dashboard.api.security import ALGORITHM

    client, _, calls = verify_client
    forged = jwt.encode({"sub": "admin"}, DEV_SECRET_KEY, algorithm=ALGORITHM)
    response = client.request(method, path, headers={"Authorization": "Bearer " + forged}, json={} if method == "POST" else None)
    assert response.status_code == 401
    assert calls == []


@pytest.mark.parametrize("secret", ["short-but-nondefault", "a" * 64, "changeme" * 4,
                                    "0123456789abcdef" * 2, "abcdefghijklmnopqrstuvwxyzABCDEF",
                                    "A" * 32])
@pytest.mark.parametrize("path", ["/api/verify/runs", "/api/verify/latest-report", "/api/verify/runs/injected/events"])
def test_weak_explicit_secret_denies_sensitive_operations_and_new_login(verify_client, monkeypatch, secret, path):
    client, headers, calls = verify_client
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", secret)
    login = client.post("/api/auth/login", json={"password": os.environ["DASHBOARD_ADMIN_PASSWORD"]})
    assert login.status_code == 503
    response = client.post(path, headers=headers, json={}) if path.endswith("/runs") else client.get(path, headers=headers)
    assert response.status_code == 503
    assert "32 bytes" in response.json()["detail"]
    assert calls == []


def test_known_spawn_failure_returns_inspectable_id_and_truthful_route_status(verify_client, tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    client, headers, _ = verify_client
    service = verify_service.VerifyService(str(tmp_path))
    attempts = []

    def cannot_spawn(*args, **kwargs):
        attempts.append(args)
        raise OSError("private-spawn-error")

    monkeypatch.setattr(verify_router, "service", service)
    monkeypatch.setattr(verify_service.subprocess, "Popen", cannot_spawn)
    response = client.post("/api/verify/runs", headers=headers, json={})
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == "failed_to_start"
    assert data["audit_status"] == "recorded"
    assert len(attempts) == 1
    fresh = verify_service.VerifyService(str(tmp_path))
    assert fresh.get_run(data["run_id"])["status"] == "failed_to_start"
    events = client.get("/api/verify/runs/" + data["run_id"] + "/events", headers=headers)
    assert "failed to start (OSError)" in events.text
    assert "private-spawn-error" not in response.text + events.text


@pytest.mark.parametrize("secret", ["", DEV_SECRET_KEY])
@pytest.mark.parametrize("method,path", [
    ("POST", "/api/verify/runs"), ("GET", "/api/verify/runs"),
    ("GET", "/api/verify/runs/injected/events"), ("GET", "/api/verify/latest-report"),
])
def test_public_missing_ops_key_returns_503_before_decoding_or_storage(verify_client, monkeypatch, secret, method, path):
    from dashboard.api import security

    client, _, calls = verify_client
    monkeypatch.setenv("DASHBOARD_PUBLIC", "true")
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", secret)
    monkeypatch.setattr(security, "decode_access_token", lambda *args: pytest.fail("misconfigured ops decoded token"))
    response = client.request(method, path, headers={"Authorization": "Bearer invalid.jwt.token"}, json={} if method == "POST" else None)
    assert response.status_code == 503
    assert "DASHBOARD_SECRET_KEY" in response.json()["detail"]
    assert calls == []


def test_run_discovery_capacity_returns_explicit_service_unavailable(verify_client, monkeypatch):
    from dashboard.api.services.verify_service import VerifyService

    client, headers, calls = verify_client

    def full(*args, **kwargs):
        raise ValueError("private-artifact-capacity-path")

    monkeypatch.setattr(VerifyService, "list_runs", full)
    monkeypatch.setattr(verify_router, "service", VerifyService("unused"))
    response = client.get("/api/verify/runs", headers=headers)
    assert response.status_code == 503
    assert "capacity" in response.json()["detail"]
    assert "private-artifact" not in response.text
    assert calls == []
