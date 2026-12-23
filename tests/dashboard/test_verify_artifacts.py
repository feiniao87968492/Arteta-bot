import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from dashboard.api.services import verify_artifacts, verify_runner, verify_service
from dashboard.api.services.verify_service import VerifyService


def owned_run(service):
    run_id = "20261213-000000-" + "a" * 32
    run = Path(service.runs_root) / run_id
    run.mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({"owner": verify_service.RUN_OWNER, "run_id": run_id, "created_at": 1}), encoding="utf-8")
    (run / "result.json").write_text(json.dumps({"returncode": 7, "finished_at": 1}), encoding="utf-8")
    return run


@pytest.mark.parametrize("filename", ["run.json", "result.json", "output.log"])
@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_run_readers_reject_planted_link_files(tmp_path, filename, kind):
    service = VerifyService(str(tmp_path))
    run = owned_run(service)
    outside = tmp_path / "secret.json"
    outside.write_text('{"secret":"outside-private"}', encoding="utf-8")
    target = run / filename
    target.unlink(missing_ok=True)
    try:
        if kind == "symlink":
            target.symlink_to(outside)
        else:
            os.link(outside, target)
    except OSError:
        pytest.skip("host does not support this link fixture")
    if filename == "result.json":
        result = service.get_run(run.name)
        assert result["status"] == "uncompleted"
        assert "outside-private" not in json.dumps(result)
        assert "secret" not in result
    elif filename == "output.log":
        lines = list(service.stream_lines(run.name))
        assert any("verification artifacts unavailable" in line for line in lines)
        assert "outside-private" not in "\n".join(lines)
    else:
        with pytest.raises((ValueError, OSError)):
            service.get_run(run.name)
    assert outside.read_text(encoding="utf-8") == '{"secret":"outside-private"}'


@pytest.mark.parametrize("kind", ["file", "directory", "hardlink"])
def test_latest_report_rejects_linked_legacy_report_with_valid_fallback(tmp_path, kind):
    service = VerifyService(str(tmp_path))
    root = Path(service.runs_root)
    older = root / "20260101-000000"
    older.mkdir(parents=True)
    (older / "report.json").write_text('{"legacy":true}', encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "report.json").write_text('{"private":"do-not-return"}', encoding="utf-8")
    newer = root / "20260102-000000"
    try:
        if kind == "directory":
            newer.symlink_to(outside, target_is_directory=True)
        else:
            newer.mkdir()
            if kind == "file":
                (newer / "report.json").symlink_to(outside / "report.json")
            else:
                os.link(outside / "report.json", newer / "report.json")
    except OSError:
        pytest.skip("host does not support this link fixture")
    assert service.latest_report() == {"legacy": True}


def test_prune_rejects_directory_substitution_before_open_and_preserves_both_trees(tmp_path, monkeypatch):
    service = VerifyService(str(tmp_path))
    run = owned_run(service)
    saved = run.with_name("preserved-owned")
    original_remove = verify_service.remove_artifact_tree

    def replaced(root, path, **kwargs):
        run.rename(saved)
        run.mkdir()
        (run / "private.txt").write_text("substitute evidence", encoding="utf-8")
        return original_remove(root, path, **kwargs)

    monkeypatch.setattr(verify_service, "remove_artifact_tree", replaced)
    with pytest.raises(ValueError, match="changed"):
        service._prune_finished_runs()
    assert (saved / "run.json").exists()
    assert (run / "private.txt").read_text(encoding="utf-8") == "substitute evidence"


@pytest.mark.skipif(os.name != "nt", reason="native Windows held-directory replacement witness")
def test_windows_cleanup_holds_directory_identity_while_validating_and_deleting(tmp_path, monkeypatch):
    service = VerifyService(str(tmp_path))
    run = owned_run(service)
    original_clear = verify_artifacts._clear_directory
    attempts = []

    def try_replace(path, descriptor, **kwargs):
        attempts.append(path)
        with pytest.raises(OSError):
            Path(path).rename(Path(path).with_name("replaced"))
        return original_clear(path, descriptor, **kwargs)

    monkeypatch.setattr(verify_artifacts, "_clear_directory", try_replace)
    service._prune_finished_runs()
    assert attempts
    assert not run.exists()
    assert not run.with_name("replaced").exists()


@pytest.mark.skipif(os.name != "nt", reason="native Windows mutex crash-recovery witness")
def test_windows_artifact_lock_recovers_after_process_exit(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    code = (
        "import os, sys; "
        "from dashboard.api.services.verify_artifacts import _windows_artifact_lock; "
        "lock = _windows_artifact_lock(sys.argv[1], sys.argv[2], True); "
        "lock.__enter__(); os._exit(0)"
    )
    child = subprocess.run([sys.executable, "-c", code, str(root), "crash-recovery"], timeout=10)
    assert child.returncode == 0

    with verify_artifacts._windows_artifact_lock(str(root), "crash-recovery", True):
        pass


def test_cleanup_prevalidation_preserves_metadata_on_unexpected_nested_link(tmp_path):
    service = VerifyService(str(tmp_path))
    run = owned_run(service)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_text("preserve", encoding="utf-8")
    try:
        (run / "z-link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("host does not support links")
    with pytest.raises(ValueError, match="link"):
        service._prune_finished_runs()
    assert (run / "run.json").exists()
    assert (run / "result.json").exists()
    assert (outside / "private.txt").read_text(encoding="utf-8") == "preserve"


def test_cleanup_entry_budget_fails_closed_before_deleting(tmp_path, monkeypatch):
    from dashboard.api.services import verify_artifacts

    root = tmp_path / "runs"
    run = root / ("20261213-000000-" + "a" * 32)
    run.mkdir(parents=True)
    files = [run / ("payload-{}".format(index)) for index in range(3)]
    for path in files:
        path.write_text("preserve", encoding="utf-8")
    monkeypatch.setattr(verify_artifacts, "MAX_ARTIFACT_ENTRIES", 2)

    with pytest.raises(ValueError, match="entry capacity"):
        verify_artifacts.remove_artifact_tree(str(root), str(run))

    assert all(path.read_text(encoding="utf-8") == "preserve" for path in files)


def test_cleanup_never_deletes_file_added_after_validated_snapshot(tmp_path, monkeypatch):
    root = tmp_path / "runs"
    run = root / ("20261213-000000-" + "b" * 32)
    run.mkdir(parents=True)
    known = run / "known.txt"
    known.write_text("validated", encoding="utf-8")
    late = run / "late.txt"
    original_clear = verify_artifacts._clear_directory
    injected = []

    def add_after_validation(path, descriptor, **kwargs):
        snapshot = original_clear(path, descriptor, **kwargs)
        if path == str(run) and kwargs.get("delete") is False and not injected:
            late.write_text("concurrent writer data", encoding="utf-8")
            injected.append(True)
        return snapshot

    monkeypatch.setattr(verify_artifacts, "_clear_directory", add_after_validation)
    with pytest.raises(OSError):
        verify_artifacts.remove_artifact_tree(str(root), str(run))

    assert injected == [True]
    assert late.read_text(encoding="utf-8") == "concurrent writer data"


def test_empty_interrupted_directories_do_not_exhaust_run_slots_or_get_deleted(tmp_path, monkeypatch):
    service = VerifyService(str(tmp_path))
    root = Path(service.runs_root)
    root.mkdir(parents=True)
    for number in range(3):
        (root / ("20261213-000000-" + format(number, "032x"))).mkdir()
    monkeypatch.setattr(verify_service, "MAX_STORED_RUNS", 1)
    service._check_capacity()
    assert len(list(root.iterdir())) == 3
    monkeypatch.setattr(verify_service, "MAX_ARTIFACT_ENTRIES", 3)
    with pytest.raises(ValueError, match="entry capacity"):
        service._check_capacity()
    assert len(list(root.iterdir())) == 3
    monkeypatch.setattr(verify_service, "MAX_ARTIFACT_ENTRIES", 100)
    (next(root.iterdir()) / "unknown.txt").write_text("operator evidence", encoding="utf-8")
    with pytest.raises(ValueError, match="capacity"):
        service._check_capacity()


@pytest.mark.parametrize("failure", ["create", "write", "fsync", "replace"])
def test_terminal_receipt_failure_is_truthful_sanitized_and_never_replayed(tmp_path, monkeypatch, capsys, failure):
    import builtins

    service = VerifyService(str(tmp_path))
    run = owned_run(service)
    (run / "result.json").unlink()
    starts, waits = [], []

    def spawned(*args, **kwargs):
        starts.append(args)
        return SimpleNamespace(stdout=io.BytesIO(b"observed-output"), wait=lambda: waits.append(7) or 7)

    def unavailable(*args, **kwargs):
        raise OSError("password=private-storage-error")

    original_open = builtins.open

    def open_file(path, mode="r", *args, **kwargs):
        if str(path).endswith("result.tmp") and failure == "create":
            unavailable()
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", open_file)
    if failure == "write":
        monkeypatch.setattr(verify_runner.json, "dump", unavailable)
    if failure == "fsync":
        monkeypatch.setattr(verify_runner.os, "fsync", unavailable)
    if failure == "replace":
        monkeypatch.setattr(verify_runner.os, "replace", unavailable)
    monkeypatch.setattr(verify_runner.subprocess, "Popen", spawned)
    monkeypatch.setattr(verify_runner.sys, "argv", ["runner", str(run), "injected-only"])
    monkeypatch.setattr(verify_runner.sys, "stdout", SimpleNamespace(buffer=io.BytesIO()))
    verify_runner.main()
    assert len(starts) == len(waits) == 1
    assert not (run / "result.json").exists()
    assert not (run / "result.tmp").exists()
    message = capsys.readouterr().err
    assert "terminal receipt unavailable (OSError)" in message
    assert "reconcile manually, do not replay" in message
    assert "private-storage-error" not in message
    status = service.get_run(run.name)
    assert status["status"] == "uncompleted"
    assert "outcome unknown" in status["diagnosis"]
    service._prune_finished_runs()
    assert run.exists()
