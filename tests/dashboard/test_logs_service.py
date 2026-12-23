import pytest
from types import SimpleNamespace

from dashboard.api.services.logs_service import LogsService, LogsUnavailable



def test_list_logs_includes_only_allowed_log_names(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "arteta_bot.log").write_text("line\n", encoding="utf-8")
    (logs / "dashboard_audit.log").write_text("audit\n", encoding="utf-8")
    (logs / "other.log").write_text("skip\n", encoding="utf-8")
    service = LogsService(str(logs))

    result = service.list_logs()

    names = [item["name"] for item in result]
    assert names == ["arteta_bot.log", "dashboard_audit.log"]
    assert result[0]["size"] > 0
    assert result[0]["mtime"] > 0



def test_tail_returns_last_lines(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "arteta_bot.log").write_text("one\ntwo\nthree\n", encoding="utf-8")
    service = LogsService(str(logs))

    assert service.tail("arteta_bot.log", limit=2) == ["two", "three"]


def test_dashboard_tail_redacts_credentials_and_listing_excludes_rejected_links(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "arteta_bot.log").write_text(
        "Authorization: Bearer private-token\npassword=private-password\n",
        encoding="utf-8",
    )
    outside = tmp_path / "outside.log"
    outside.write_text("private outside data", encoding="utf-8")
    try:
        (logs / "dashboard_audit_link.log").symlink_to(outside)
    except OSError:
        pytest.skip("host cannot create file links")
    service = LogsService(str(logs))

    listed = {item["name"] for item in service.list_logs()}
    tail = "\n".join(service.tail("arteta_bot.log"))

    assert listed == {"arteta_bot.log"}
    assert "private-token" not in tail
    assert "private-password" not in tail
    assert "<masked>" in tail



def test_path_traversal_rejected(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    service = LogsService(str(logs))

    try:
        service.tail("../secret.log")
    except ValueError as exc:
        assert "not allowed" in str(exc)
    else:
        raise AssertionError("path traversal was not rejected")


def test_dashboard_tail_rejects_symlink_and_caps_bytes(tmp_path, monkeypatch):
    import os
    from plugins.arteta_agent import developer_logs

    logs = tmp_path / "logs"
    logs.mkdir()
    outside = tmp_path / "private.log"
    outside.write_text("outside-secret\n", encoding="utf-8")
    linked = logs / "arteta_bot.log"
    try:
        linked.symlink_to(outside)
    except OSError:
        pytest.skip("host does not support symlink fixtures")
    service = LogsService(str(logs))
    with pytest.raises((OSError, ValueError)):
        service.tail(linked.name)
    linked.unlink()
    linked.write_text("x" * 10000 + "\nlast\n", encoding="utf-8")
    monkeypatch.setattr(developer_logs, "MAX_LOG_TAIL_BYTES", 32)
    original_read = os.read
    read_bytes = []

    def tracked_read(descriptor, size):
        data = original_read(descriptor, size)
        try:
            if os.fstat(descriptor).st_ino == linked.stat().st_ino:
                read_bytes.append(len(data))
        except OSError:
            pass
        return data

    monkeypatch.setattr(developer_logs.os, "read", tracked_read)
    lines = service.tail(linked.name, limit=20)
    assert lines[-1] == "last"
    assert sum(len(line.encode("utf-8")) for line in lines) <= 32
    assert sum(read_bytes) <= 33


def test_log_directory_failure_is_not_reported_as_empty(tmp_path, monkeypatch):
    from dashboard.api.services import logs_service

    service = LogsService(str(tmp_path / "logs"))

    def unavailable(path):
        raise ValueError("private remote mount")

    monkeypatch.setattr(logs_service, "require_local_controlled_path", unavailable)
    with pytest.raises(logs_service.LogsUnavailable, match="log storage unavailable"):
        service.list_logs()
    with pytest.raises(logs_service.LogsUnavailable, match="log storage unavailable"):
        service.tail("arteta_bot.log")


def test_missing_log_directory_is_not_reported_as_empty(tmp_path):
    service = LogsService(str(tmp_path / "missing-logs"))

    with pytest.raises(LogsUnavailable):
        service.list_logs()

    with pytest.raises(LogsUnavailable):
        service.tail("arteta_bot.log")


def test_log_listing_is_bounded(tmp_path, monkeypatch):
    from dashboard.api.services import logs_service

    logs = tmp_path / "logs"
    logs.mkdir()
    for index in range(logs_service.MAX_LOG_ENTRIES + 20):
        (logs / "arteta_bot_{0:03d}.log".format(index)).write_text("line\n", encoding="utf-8")
    observed = []
    original_stat = logs_service.controlled_file_stat

    def tracked_stat(root, name):
        observed.append(name)
        return original_stat(root, name)

    monkeypatch.setattr(logs_service, "controlled_file_stat", tracked_stat)
    result = LogsService(str(logs)).list_logs()

    assert len(result) == logs_service.MAX_LOG_ENTRIES
    assert len(observed) == logs_service.MAX_LOG_ENTRIES + 20


def test_log_listing_bounds_unrelated_directory_entries(tmp_path, monkeypatch):
    from dashboard.api.services import logs_service

    logs = tmp_path / "logs"
    logs.mkdir()
    inspected = []

    class Entries:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def __iter__(self):
            for index in range(logs_service.MAX_LOG_SCAN_ENTRIES * 10):
                inspected.append(index)
                yield SimpleNamespace(name="unrelated-{0}".format(index))

    monkeypatch.setattr(logs_service.os, "scandir", lambda _source: Entries())
    assert LogsService(str(logs)).list_logs() == []
    assert len(inspected) == logs_service.MAX_LOG_SCAN_ENTRIES + 1


def test_log_listing_prefers_latest_and_reports_cap(tmp_path):
    import os
    from dashboard.api.services.logs_service import MAX_LOG_ENTRIES

    logs = tmp_path / "logs"
    logs.mkdir()
    for index in range(MAX_LOG_ENTRIES + 5):
        path = logs / "arteta_bot_{0:03d}.log".format(index)
        path.write_text("line\n", encoding="utf-8")
        os.utime(path, (index, index))

    service = LogsService(str(logs))
    result = service.list_logs()

    assert len(result) == MAX_LOG_ENTRIES
    assert service.last_list_truncated is True
    assert "arteta_bot_204.log" in {item["name"] for item in result}
    assert "arteta_bot_000.log" not in {item["name"] for item in result}


def test_per_file_io_failure_is_unavailable_not_incomplete_success(tmp_path, monkeypatch):
    from dashboard.api.services import logs_service

    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "arteta_bot.log").write_text("line\n", encoding="utf-8")
    service = LogsService(str(logs))

    def fail_io(*args, **kwargs):
        raise PermissionError("private path detail")

    monkeypatch.setattr(logs_service, "controlled_file_stat", fail_io)
    with pytest.raises(logs_service.LogsUnavailable):
        service.list_logs()
    monkeypatch.setattr(logs_service, "read_log_tail", fail_io)
    with pytest.raises(logs_service.LogsUnavailable):
        service.tail("arteta_bot.log")


def test_missing_safe_read_support_is_storage_unavailable_not_bad_filename(tmp_path, monkeypatch):
    from dashboard.api.services import logs_service

    logs = tmp_path / "logs"
    logs.mkdir()
    service = LogsService(str(logs))

    def unsupported(*_args, **_kwargs):
        raise ValueError("safe log reads unsupported")

    monkeypatch.setattr(logs_service, "read_log_tail", unsupported)
    with pytest.raises(LogsUnavailable, match="safe log reads unavailable"):
        service.tail("arteta_bot.log")


def test_logs_routes_map_storage_faults_to_service_unavailable(monkeypatch):
    from fastapi import HTTPException
    from dashboard.api.routers import logs as logs_router
    from dashboard.api.services.logs_service import LogsUnavailable
    from starlette.responses import Response

    class FailingService:
        def list_logs(self):
            raise LogsUnavailable("secret path")

        def tail(self, *args):
            raise LogsUnavailable("secret path")

    monkeypatch.setattr(logs_router, "_service", lambda: FailingService())
    with pytest.raises(HTTPException) as list_error:
        logs_router.list_logs(Response())
    with pytest.raises(HTTPException) as tail_error:
        logs_router.tail()
    assert list_error.value.status_code == 503
    assert tail_error.value.status_code == 503
    assert "secret path" not in list_error.value.detail
    assert "secret path" not in tail_error.value.detail


def test_logs_route_exposes_truncation_without_leaking_paths(monkeypatch):
    from fastapi.testclient import TestClient
    from dashboard.api.main import create_app
    from dashboard.api.routers import logs as logs_router
    from dashboard.api.security import require_auth

    class Service:
        last_list_truncated = True

        def list_logs(self):
            return [{"name": "arteta_bot.log", "size": 1, "mtime": 1}]

    monkeypatch.setattr(logs_router, "_service", lambda: Service())
    monkeypatch.setenv("DASHBOARD_ALLOWED_ORIGINS", "http://localhost:5173")
    app = create_app()
    app.dependency_overrides[require_auth] = lambda: {"sub": "admin"}
    with TestClient(app) as client:
        response = client.get("/api/logs", headers={"Origin": "http://localhost:5173"})
    assert response.status_code == 200
    assert response.json()["data"][0]["name"] == "arteta_bot.log"
    assert response.headers["X-Logs-Truncated"] == "true"
    assert "x-logs-truncated" in response.headers["Access-Control-Expose-Headers"].lower()
