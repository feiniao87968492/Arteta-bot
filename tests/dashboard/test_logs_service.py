import pytest

from dashboard.api.services.logs_service import LogsService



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
    lines = service.tail(linked.name, limit=20)
    assert lines[-1] == "last"
    assert sum(len(line.encode("utf-8")) for line in lines) <= 32
