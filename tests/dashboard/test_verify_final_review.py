import io
import json
import os
import stat
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from dashboard.api.services import verify_artifacts, verify_runner, verify_service
from dashboard.api.services.verify_service import VerificationCancelled, VerificationLaunchGate, VerifyService
from test_verify_artifacts import owned_run


def test_cancellation_during_final_authorization_prevents_spawn_claim():
    gate = VerificationLaunchGate()
    authorizing, release = Event(), Event()

    def authorize():
        authorizing.set()
        assert release.wait(5)

    gate.claim()
    with ThreadPoolExecutor(2) as workers:
        claim = workers.submit(gate.authorize_spawn, "candidate", authorize)
        try:
            assert authorizing.wait(5)
            workers.submit(gate.cancel).result(timeout=5)
            assert gate.snapshot() == {"run_id": "", "phase": "cancelled", "cancelled": True}
        finally:
            release.set()
        with pytest.raises(VerificationCancelled):
            claim.result(timeout=5)


@pytest.mark.parametrize("artifact_context", ["output_file", "run_directory"])
def test_cleanup_exception_after_spawn_keeps_inspectable_run(tmp_path, monkeypatch, artifact_context):
    service = VerifyService(str(tmp_path))
    spawned = []

    def spawn(*args, **kwargs):
        spawned.append(True)

    monkeypatch.setattr(verify_service.subprocess, "Popen", spawn)
    if artifact_context == "output_file":
        real_create = verify_service.create_artifact_file

        @contextmanager
        def close_with_error(root, descriptor, name, **kwargs):
            with real_create(root, descriptor, name, **kwargs) as handle:
                yield handle
            if name == "output.log":
                raise RuntimeError("output cleanup")

        monkeypatch.setattr(verify_service, "create_artifact_file", close_with_error)
    else:
        real_create_directory = verify_service.create_child_directory

        @contextmanager
        def close_directory_with_error(*args):
            with real_create_directory(*args) as directory:
                yield directory
            raise RuntimeError("run directory cleanup")

        monkeypatch.setattr(verify_service, "create_child_directory", close_directory_with_error)

    run_id = service.start_run(["core"], [], False, False)
    assert spawned == [True]
    assert service.get_run(run_id)["status"] == "uncompleted"


def test_invalid_run_metadata_does_not_hide_older_report(tmp_path, monkeypatch):
    service = VerifyService(str(tmp_path))
    legacy = Path(service.runs_root, "20261213-000000")
    legacy.mkdir(parents=True)
    (legacy / "report.json").write_text('{"old":true}', encoding="utf-8")
    malformed_run = legacy.with_name("20261214-000000-" + "b" * 32)
    malformed_run.mkdir()
    (malformed_run / "run.json").write_text('{"owner":', encoding="utf-8")
    assert service.latest_report() == {"old": True}

    monkeypatch.setattr(verify_service, "MAX_REPORT_METADATA_SCAN_BYTES", 1)
    with pytest.raises(verify_service.ArtifactStorageUnavailable, match="metadata scan budget"):
        service.latest_report()


@pytest.mark.parametrize("component", ["root", "ancestor"])
def test_start_rejects_linked_root_before_prune_or_spawn(tmp_path, monkeypatch, component):
    service = VerifyService(str(tmp_path / "repo"))
    outside = tmp_path / "outside"
    outside.mkdir()
    linked = Path(service.runs_root) if component == "root" else Path(service.runs_root).parent
    linked.parent.mkdir(parents=True)
    try:
        linked.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("host cannot create directory links")
    monkeypatch.setattr(service, "_prune_finished_runs", lambda: pytest.fail("unsafe root reached pruning"))
    monkeypatch.setattr(verify_service.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("unsafe root reached spawn"))
    with pytest.raises((ValueError, OSError)):
        service.start_run(["core"], [], False, False)
    assert list(outside.iterdir()) == []


def test_unreadable_capacity_subtree_fails_closed_before_new_run(tmp_path, monkeypatch):
    service = VerifyService(str(tmp_path))
    nested = Path(service.runs_root) / "operator-data" / "blocked"
    nested.mkdir(parents=True)
    (nested / "original.bin").write_bytes(b"preserve")
    original = os.scandir

    def cannot_scan(path):
        if isinstance(path, int) and os.path.samefile(path, nested):
            raise PermissionError("private-storage-path")
        if not isinstance(path, int) and os.path.abspath(path) == str(nested):
            raise PermissionError("private-storage-path")
        return original(path)

    monkeypatch.setattr(verify_service.os, "scandir", cannot_scan)
    monkeypatch.setattr(verify_service.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("under-counted capacity admitted a child"))
    with pytest.raises(PermissionError):
        service.start_run(["core"], [], False, False)
    assert list(Path(service.runs_root).iterdir()) == [nested.parent]
    assert (nested / "original.bin").read_bytes() == b"preserve"


def test_capacity_walk_uses_opened_directory_after_path_replacement(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("Windows directory handles deny replacement while held")
    service = VerifyService(str(tmp_path))
    victim = Path(service.runs_root) / "operator-data"
    victim.mkdir(parents=True)
    (victim / "inside.bin").write_bytes(b"safe" * 32)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "short.bin").write_bytes(b"x")
    moved = victim.with_name("operator-data-held")
    original = verify_service._child_directory
    replaced = []

    @contextmanager
    def replace_after_open(path, descriptor, name):
        with original(path, descriptor, name) as child:
            if path == service.runs_root and name == victim.name and not replaced:
                victim.rename(moved)
                victim.symlink_to(outside, target_is_directory=True)
                replaced.append(True)
            yield child

    monkeypatch.setattr(verify_service, "_child_directory", replace_after_open)
    monkeypatch.setattr(verify_service, "MAX_STORED_BYTES", 64)

    with pytest.raises(ValueError, match="artifact capacity reached"):
        service._check_capacity()

    assert replaced == [True]
    assert (moved / "inside.bin").read_bytes() == b"safe" * 32
    assert (outside / "short.bin").read_bytes() == b"x"
    assert victim.is_symlink()


@pytest.mark.skipif(os.name != "nt", reason="native Windows capacity-scan handle witness")
def test_windows_capacity_scan_denies_replacing_scanned_directory(tmp_path, monkeypatch):
    service = VerifyService(str(tmp_path))
    victim = Path(service.runs_root) / "operator-data"
    victim.mkdir(parents=True)
    (victim / "inside.bin").write_bytes(b"safe")
    original = verify_service.os.scandir
    attempts = []

    def try_replace(path):
        if isinstance(path, str) and os.path.abspath(path) == str(victim):
            attempts.append(path)
            with pytest.raises(OSError):
                victim.rename(victim.with_name("operator-data-replaced"))
        return original(path)

    monkeypatch.setattr(verify_service.os, "scandir", try_replace)
    service._check_capacity()

    assert attempts
    assert (victim / "inside.bin").read_bytes() == b"safe"
    assert not victim.with_name("operator-data-replaced").exists()


@pytest.mark.parametrize("revocation", ["denied", "cancelled", "during_scan"])
def test_revoked_request_keeps_expired_owned_evidence(tmp_path, monkeypatch, revocation):
    service = VerifyService(str(tmp_path))
    run = owned_run(service)
    before = {path.name: path.read_bytes() for path in run.iterdir()}
    allowed = [revocation != "denied"]

    def authorize():
        if not allowed[0]:
            raise PermissionError("access revoked")

    service.before_start = authorize
    service.launch_gate = VerificationLaunchGate()
    if revocation == "cancelled":
        service.launch_gate.cancel()
    if revocation == "during_scan":
        original = verify_service.read_metadata_at

        def revoke(*args):
            value = original(*args)
            allowed[0] = False
            return value

        monkeypatch.setattr(verify_service, "read_metadata_at", revoke)
    monkeypatch.setattr(verify_service.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("revoked request spawned"))
    expected = VerificationCancelled if revocation == "cancelled" else verify_service.VerificationAccessDenied
    with pytest.raises(expected):
        service.start_run(["core"], [], False, False)
    assert {path.name: path.read_bytes() for path in run.iterdir()} == before
    assert list(Path(service.runs_root).iterdir()) == [run]


@pytest.mark.parametrize("revocation", ["cancelled", "denied"])
def test_revocation_after_claim_cleans_owned_artifacts_without_spawning(tmp_path, monkeypatch, revocation):
    service = VerifyService(str(tmp_path))
    gate = VerificationLaunchGate()
    service.launch_gate = gate
    allowed = [True]

    def authorize():
        if revocation == "denied" and not allowed[0]:
            raise PermissionError("revoked")

    service.before_start = authorize
    original_create = verify_service.create_artifact_file

    @contextmanager
    def revoke_before_spawn(root, descriptor, name, **kwargs):
        with original_create(root, descriptor, name, **kwargs) as opened:
            if name == "output.log":
                if revocation == "cancelled":
                    gate.cancel()
                else:
                    allowed[0] = False
            yield opened

    monkeypatch.setattr(verify_service, "create_artifact_file", revoke_before_spawn)
    monkeypatch.setattr(verify_service.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("revoked child spawned"))
    expected = VerificationCancelled if revocation == "cancelled" else verify_service.VerificationAccessDenied
    with pytest.raises(expected):
        service.start_run(["core"], [], False, False)
    assert list(Path(service.runs_root).iterdir()) == []


@pytest.mark.parametrize("failure", ["file", "directory"])
def test_failed_metadata_durability_never_spawns(tmp_path, monkeypatch, failure):
    service = VerifyService(str(tmp_path))
    run_directories = []
    original_create = verify_service.create_child_directory

    @contextmanager
    def observe_run_directory(root, descriptor, name):
        with original_create(root, descriptor, name) as created:
            run_directories.append(created[0])
            yield created

    monkeypatch.setattr(verify_service, "create_child_directory", observe_run_directory)

    real_fsync = os.fsync
    metadata_path = []

    def unavailable_file_sync(descriptor):
        info = os.fstat(descriptor)
        if stat.S_ISREG(info.st_mode):
            metadata_path.append(descriptor)
            assert run_directories and Path(run_directories[0], "run.json").is_file()
            raise OSError("durability unavailable")
        return real_fsync(descriptor)

    if failure == "file":
        monkeypatch.setattr(verify_service.os, "fsync", unavailable_file_sync)
    else:
        if os.name == "nt":
            pytest.skip("directory fsync is not supported on Windows")

        def directory_sync_unavailable(descriptor):
            info = os.fstat(descriptor)
            if stat.S_ISDIR(info.st_mode) and run_directories and os.path.samefile(descriptor, run_directories[0]):
                assert Path(run_directories[0], "run.json").is_file()
                metadata_path.append(descriptor)
                raise OSError("durability unavailable")
            return real_fsync(descriptor)

        monkeypatch.setattr(verify_service.os, "fsync", directory_sync_unavailable)
    monkeypatch.setattr(verify_service.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("non-durable receipt spawned"))
    with pytest.raises(OSError, match="durability"):
        service.start_run(["core"], [], False, False)
    assert run_directories and metadata_path
    assert list(Path(service.runs_root).iterdir()) == []


def test_receipt_file_and_directory_flushes_precede_popen(tmp_path, monkeypatch):
    service = VerifyService(str(tmp_path))
    Path(service.runs_root).mkdir(parents=True)
    observed = []
    real_fsync = os.fsync

    def synced(descriptor):
        info = os.fstat(descriptor)
        observed.append(Path(service.runs_root).name if stat.S_ISDIR(info.st_mode) and Path(service.runs_root).exists() and os.path.samefile(descriptor, service.runs_root) else "directory" if stat.S_ISDIR(info.st_mode) else "file")
        return real_fsync(descriptor)

    def spawned(*args, **kwargs):
        run = next(Path(service.runs_root).iterdir())
        assert json.loads((run / "run.json").read_text(encoding="utf-8"))["run_id"] == run.name
        expected_syncs = ["file"] if os.name == "nt" else ["file", "directory", "verify"]
        assert observed == expected_syncs
        observed.append("spawn")
        return object()

    monkeypatch.setattr(verify_service.os, "fsync", synced)
    monkeypatch.setattr(verify_service.subprocess, "Popen", spawned)
    service.start_run(["core"], [], False, False)
    assert observed[-1] == "spawn"


def test_result_directory_sync_observes_replaced_flushed_receipt(tmp_path, monkeypatch):
    synced = []

    def sync(path):
        assert json.loads((Path(path) / "result.json").read_text(encoding="utf-8"))["returncode"] == 7
        assert not (Path(path) / "result.tmp").exists()
        synced.append(path)

    monkeypatch.setattr(verify_runner, "sync_directory", sync)
    verify_runner.write_result(str(tmp_path), {"returncode": 7})
    assert synced == [str(tmp_path)]


def test_failed_truncation_marker_still_waits_for_true_child_and_records_exit(tmp_path, monkeypatch):
    started, waited = [], []
    real_popen = verify_runner.subprocess.Popen

    def spawn(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        started.append(child)

        def wait():
            code = child.wait(timeout=5)
            waited.append(code)
            return code

        return SimpleNamespace(stdout=child.stdout, wait=wait)

    class MarkerFailure:
        buffer = io.BytesIO()

        def write(self, value):
            raise OSError("private-marker-failure")

        def flush(self):
            pass

    monkeypatch.setattr(verify_runner.sys, "argv", ["runner", str(tmp_path), sys.executable, "-c", "import sys;sys.stdout.write('x'*100000);sys.exit(9)"])
    monkeypatch.setattr(verify_runner.sys, "stdout", MarkerFailure())
    monkeypatch.setattr(verify_runner, "MAX_OUTPUT_BYTES", 4)
    monkeypatch.setattr(verify_runner.subprocess, "Popen", spawn)
    verify_runner.main()
    assert len(started) == 1 and waited == [9]
    result = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
    assert result["returncode"] == 9 and result["output_unavailable"] and result["output_truncated"]
    assert "private-marker-failure" not in json.dumps(result)


def test_runner_read_failure_stops_child_and_records_unknown(tmp_path, monkeypatch):
    import subprocess

    child_source = tmp_path / "injected_child.py"
    child_source.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    spawned = []
    real_popen = subprocess.Popen

    class BrokenReader:
        def __init__(self, source):
            self.source = source

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.source.close()

        def read1(self, limit):
            raise OSError("private read failure")

    class TrackedProcess:
        def __init__(self, child):
            self.child = child
            self.stdout = BrokenReader(child.stdout)
            self.terminated = False

        def poll(self):
            return self.child.poll()

        def terminate(self):
            self.terminated = True
            self.child.terminate()

        def kill(self):
            self.child.kill()

        def wait(self, timeout=None):
            return self.child.wait(timeout=timeout)

    def spawn(*args, **kwargs):
        process = TrackedProcess(real_popen(*args, **kwargs))
        spawned.append(process)
        return process

    monkeypatch.setattr(verify_runner.sys, "argv", ["runner", str(tmp_path), sys.executable, str(child_source)])
    monkeypatch.setattr(verify_runner.subprocess, "Popen", spawn)
    verify_runner.main()

    assert len(spawned) == 1 and spawned[0].terminated
    result = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
    assert result["status"] == "unknown"
    assert result["returncode"] is None
    assert result["child_returncode"] is not None
    assert result["error"] == "OSError"
    assert "private read failure" not in json.dumps(result)


def test_run_creation_uses_held_directory_after_root_path_is_replaced(tmp_path, monkeypatch):
    if os.name == "nt" or not os.path.isdir("/dev/fd"):
        pytest.skip("descriptor-backed child path is POSIX-specific")
    service = VerifyService(str(tmp_path))
    root = Path(service.runs_root)
    root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    moved = root.with_name("verify-held")
    script = tmp_path / "held_directory_verifier.py"
    script.write_text(
        "import pathlib,sys\n"
        "reports=pathlib.Path(sys.argv[sys.argv.index('--output-dir')+1])\n"
        "reports.mkdir(parents=True)\n"
        "(reports/'receipt.json').write_text('{}')\n",
        encoding="utf-8",
    )
    service.script_path = str(script)
    calls = []
    real_popen = verify_service.subprocess.Popen

    def fake_spawn(args, **kwargs):
        calls.append((args, kwargs))
        child = real_popen(args, **kwargs)
        assert child.wait(timeout=10) == 0
        return child

    monkeypatch.setattr(verify_service.subprocess, "Popen", fake_spawn)
    with verify_artifacts.artifact_root(str(root)) as descriptor:
        root.rename(moved)
        root.symlink_to(outside, target_is_directory=True)
        run_id = service._start_in_root([], descriptor)

    assert (moved / run_id / "run.json").exists()
    assert (moved / run_id / "output.log").exists()
    assert (moved / run_id / "reports" / "receipt.json").exists()
    assert list(outside.iterdir()) == []
    output_arg = calls[0][0][calls[0][0].index("--output-dir") + 1]
    assert output_arg == calls[0][0][2] + "/reports"
    assert calls and calls[0][1]["shell"] is False
    assert calls[0][1]["pass_fds"]


@pytest.mark.parametrize("created_at", [[1], {"invalid": True}])
def test_list_skips_malformed_creation_metadata_and_keeps_valid_runs(tmp_path, created_at):
    service = VerifyService(str(tmp_path))
    valid = owned_run(service)
    bad = valid.with_name("20261213-000000-" + "b" * 32)
    bad.mkdir()
    (bad / "run.json").write_text(json.dumps({"run_id": bad.name, "owner": verify_service.RUN_OWNER, "created_at": created_at}), encoding="utf-8")
    assert service.list_runs() == [{"run_id": valid.name, "status": "finished", "created_at": 1.0}]


def test_millisecond_legacy_report_ranking_metadata_and_valid_older_fallback(tmp_path):
    service = VerifyService(str(tmp_path))
    root = Path(service.runs_root)
    for name, value in (("1735689600000", '{"old":true}'), ("1735689600001", '{"new":true}'), ("1735689600002", "partial")):
        run = root / name
        run.mkdir(parents=True)
        (run / "report.json").write_text(value, encoding="utf-8")
    assert service.latest_report() == {"new": True}
    (root / "1735689600000" / "run.json").write_text('{"created_at":2000000000}', encoding="utf-8")
    assert service.latest_report() == {"old": True}
