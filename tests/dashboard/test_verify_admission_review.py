import json
import io
import os
import threading
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from dashboard.api.services import verify_artifacts, verify_service
from dashboard.api.services.verify_service import VerifyService
from test_verify_artifacts import owned_run


def test_run_pruned_before_reader_pin_uses_existing_missing_run_contract(tmp_path, monkeypatch):
    from contextlib import contextmanager

    service = VerifyService(str(tmp_path))
    run = owned_run(service)
    original = verify_service.artifact_reader

    @contextmanager
    def prune_before_pin(root, path):
        service._prune_finished_runs()
        with original(root, path):
            yield

    monkeypatch.setattr(verify_service, "artifact_reader", prune_before_pin)
    with pytest.raises(KeyError, match="unknown verification run"):
        list(service.stream_lines(run.name))
    assert not run.exists()


def test_runner_forwards_held_descriptor_to_verifier_child(tmp_path, monkeypatch):
    from dashboard.api.services import verify_runner
    from types import SimpleNamespace

    captured = {}

    def start(command, **options):
        captured.update(options)
        captured["command"] = command
        return SimpleNamespace(stdout=io.BytesIO(b""), wait=lambda: 0)

    monkeypatch.setattr(verify_runner, "_run_directory_fd", lambda path: 42)
    monkeypatch.setattr(verify_runner.sys, "argv", ["runner", str(tmp_path), "fixed-verifier", "--output-dir", "/dev/fd/42/reports"])
    monkeypatch.setattr(verify_runner.subprocess, "Popen", start)
    monkeypatch.setattr(verify_runner, "record_result", lambda *args: None)
    verify_runner.main()
    assert captured["pass_fds"] == (42,)
    assert captured["command"][-1] == "/dev/fd/42/reports"
    assert captured["shell"] is False


@pytest.mark.skipif(os.name == "nt", reason="native POSIX permissions witness")
def test_posix_verifier_reports_are_private_even_with_permissive_umask(tmp_path):
    service = VerifyService(str(tmp_path))
    script = tmp_path / "private_verifier.py"
    script.write_text(
        "import pathlib,sys\n"
        "report=pathlib.Path(sys.argv[sys.argv.index('--output-dir')+1])/'fixture'\n"
        "report.mkdir(parents=True)\n"
        "(report/'report.json').write_text('{}')\n",
        encoding="utf-8",
    )
    service.script_path = str(script)
    Path(service.runs_root).mkdir(parents=True, mode=0o755)
    original = os.umask(0o022)
    try:
        run_id = service.start_run(["core"], [], False, False)
        assert list(service.stream_lines(run_id, max_seconds=10))[-1].endswith("code 0")
    finally:
        os.umask(original)
    for directory, children, files in os.walk(service.runs_root):
        assert os.stat(directory).st_mode & 0o077 == 0
        for filename in files:
            assert os.stat(os.path.join(directory, filename)).st_mode & 0o077 == 0


def test_concurrent_instances_admit_only_one_run_at_capacity(tmp_path, monkeypatch):
    first, second = VerifyService(str(tmp_path)), VerifyService(str(tmp_path))
    entered, release, competing = threading.Event(), threading.Event(), threading.Event()
    original_check = first._check_capacity
    spawned = []

    def paused_check():
        entered.set()
        assert release.wait(timeout=5)
        original_check()

    def compete():
        competing.set()
        return second.start_run(["core"], [], False, False)

    monkeypatch.setattr(first, "_check_capacity", paused_check)
    monkeypatch.setattr(verify_service, "MAX_STORED_RUNS", 1)
    monkeypatch.setattr(verify_service.subprocess, "Popen", lambda *args, **kwargs: spawned.append(args) or object())
    with ThreadPoolExecutor(max_workers=2) as pool:
        initial = pool.submit(first.start_run, ["core"], [], False, False)
        try:
            assert entered.wait(timeout=2)
            other = pool.submit(compete)
            assert competing.wait(timeout=2)
            assert not other.done()
        finally:
            release.set()
        run_id = initial.result(timeout=5)
        with pytest.raises(ValueError, match="capacity"):
            other.result(timeout=5)
    assert len(spawned) == 1
    assert [path.name for path in Path(first.runs_root).iterdir()] == [run_id]


@pytest.mark.parametrize("failed_name", ["output.log", "result.json", "run.json", "cleanup.json"])
def test_partial_prune_retains_owned_completion_proof_and_retries(tmp_path, monkeypatch, failed_name):
    service = VerifyService(str(tmp_path))
    run = owned_run(service)
    (run / "a-payload.bin").write_bytes(b"old payload")
    (run / "output.log").write_text("old output", encoding="utf-8")
    original = verify_artifacts.os.unlink

    def fail_one(path, *args, **kwargs):
        if os.path.basename(path) == failed_name:
            raise OSError("private-storage-failure")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(verify_artifacts.os, "unlink", fail_one)
        with pytest.raises(OSError):
            service._prune_finished_runs()
    assert run.exists()
    with verify_artifacts.artifact_root(str(run)) as descriptor:
        receipt = service._validate_finished(str(run), descriptor)
    assert receipt["metadata"]["owner"] == verify_service.RUN_OWNER
    assert receipt["metadata"]["run_id"] == run.name
    assert receipt["result"]["returncode"] == 7
    VerifyService(str(tmp_path))._prune_finished_runs()
    assert not run.exists()


@pytest.mark.parametrize("disconnect", [False, True])
def test_active_stream_keeps_finished_run_until_completion_or_close(tmp_path, disconnect):
    service = VerifyService(str(tmp_path))
    run = owned_run(service)
    (run / "output.log").write_text("first\nsecond\n", encoding="utf-8")
    stream = service.stream_lines(run.name)
    assert next(stream) == "first"
    other = VerifyService(str(tmp_path))
    other._prune_finished_runs()
    assert (run / "run.json").exists()
    if disconnect:
        stream.close()
    else:
        assert list(stream) == ["second", "[dashboard] verification exited with code 7"]
    other._prune_finished_runs()
    assert not run.exists()


def test_stream_pin_releases_when_closed_on_a_different_thread(tmp_path):
    service = VerifyService(str(tmp_path))
    run = owned_run(service)
    (run / "output.log").write_text("first\nsecond\n", encoding="utf-8")
    stream = service.stream_lines(run.name)
    assert next(stream) == "first"
    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(service._prune_finished_runs).result(timeout=5)
        assert (run / "run.json").exists()
        worker.submit(stream.close).result(timeout=5)
        worker.submit(service._prune_finished_runs).result(timeout=5)
        assert not run.exists()


def test_stream_in_separate_process_pins_finished_evidence(tmp_path):
    service = VerifyService(str(tmp_path))
    run = owned_run(service)
    (run / "output.log").write_text("first\nsecond\n", encoding="utf-8")
    script = (
        "import sys\n"
        "from dashboard.api.services.verify_service import VerifyService\n"
        "stream=VerifyService(sys.argv[1]).stream_lines(sys.argv[2])\n"
        "print(next(stream),flush=True)\n"
        "input()\n"
        "print('\\n'.join(stream),flush=True)\n"
    )
    with subprocess.Popen([sys.executable, "-c", script, str(tmp_path), run.name],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, encoding="utf-8") as child:
        try:
            assert child.stdout.readline().strip() == "first"
            service._prune_finished_runs()
            assert (run / "run.json").exists()
            output, errors = child.communicate("\n", timeout=10)
            assert child.returncode == 0, errors
            assert output.splitlines() == ["second", "[dashboard] verification exited with code 7"]
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
    service._prune_finished_runs()
    assert not run.exists()


@pytest.mark.parametrize("created_at", [True, False, float("nan"), float("inf"), float("-inf"), "NaN", "Infinity", 10 ** 400])
def test_nonfinite_creation_dates_do_not_poison_task_listing(tmp_path, created_at):
    service = VerifyService(str(tmp_path))
    valid = owned_run(service)
    bad = valid.with_name("20261213-000000-" + "b" * 32)
    bad.mkdir()
    (bad / "run.json").write_text(json.dumps({"owner": verify_service.RUN_OWNER, "run_id": bad.name, "created_at": created_at}), encoding="utf-8")
    result = service.list_runs()
    assert result == [{"run_id": valid.name, "status": "finished", "created_at": 1.0}]
    json.dumps(result, allow_nan=False)


def test_overflowed_receipt_is_unknown_and_retained_while_valid_report_is_found(tmp_path):
    service = VerifyService(str(tmp_path))
    bad = owned_run(service)
    receipt = {"returncode": 0, "finished_at": 10 ** 400}
    (bad / "result.json").write_text(json.dumps(receipt), encoding="utf-8")
    (bad / "run.json").write_text(json.dumps({"owner": verify_service.RUN_OWNER, "run_id": bad.name, "created_at": 10 ** 400}), encoding="utf-8")
    (bad / "report.json").write_text('{"bad":true}', encoding="utf-8")
    legacy = Path(service.runs_root) / "20260101-000000"
    legacy.mkdir()
    (legacy / "report.json").write_text('{"valid":true}', encoding="utf-8")

    assert service.get_run(bad.name)["status"] == "uncompleted"
    assert service.list_runs() == []
    assert service.latest_report() == {"valid": True}
    service._prune_finished_runs()
    assert bad.exists()


def test_symlinked_verify_root_is_reported_unavailable(tmp_path):
    service = VerifyService(str(tmp_path))
    outside = tmp_path / "outside-runs"
    outside.mkdir()
    try:
        Path(service.runs_root).symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("host cannot create directory symlinks")

    with pytest.raises(verify_service.ArtifactStorageUnavailable):
        service.list_runs()
    with pytest.raises(verify_service.ArtifactStorageUnavailable):
        service.latest_report()


def test_new_nested_report_competes_with_more_than_two_hundred_flat_reports(tmp_path):
    service = VerifyService(str(tmp_path))
    root = Path(service.runs_root)
    for number in range(201):
        directory = root / str(1735689600000 + number)
        directory.mkdir(parents=True)
        (directory / "report.json").write_text('{"old":true}', encoding="utf-8")
    newest = root / ("20261213-000000-" + "a" * 32)
    report = newest / "reports" / "20261213-000000" / "report.json"
    report.parent.mkdir(parents=True)
    (newest / "run.json").write_text(json.dumps({"owner": "arteta-verify-v1", "run_id": newest.name, "created_at": 2000000000}), encoding="utf-8")
    report.write_text('{"newest":true}', encoding="utf-8")
    assert service.latest_report() == {"newest": True}
