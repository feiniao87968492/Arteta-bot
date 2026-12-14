import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from dashboard.api.services.verify_service import VerifyService
from dashboard.api.services import verify_artifacts


def test_build_args_for_suite_and_case(tmp_path):
    service = VerifyService(str(tmp_path))
    args = service.build_args(["core", "render"], ["html_to_image"], online=False, allow_side_effects=False)
    assert args.count("--suite") == 2
    assert "core" in args
    assert "render" in args
    assert "--case" in args
    assert "html_to_image" in args
    assert "--online" not in args


def test_build_args_accepts_agent_registry_suite(tmp_path):
    service = VerifyService(str(tmp_path))
    args = service.build_args(["agent_registry"], ["phase5_admin_tools"], online=False, allow_side_effects=False)
    assert args == ["--suite", "agent_registry", "--case", "phase5_admin_tools"]


def test_build_args_accepts_agent_permissions_and_loop_suites(tmp_path):
    service = VerifyService(str(tmp_path))
    args = service.build_args(["agent_permissions", "agent_loop"], [], online=False, allow_side_effects=False)
    assert args == ["--suite", "agent_permissions", "--suite", "agent_loop"]


def test_build_args_rejects_unknown_suite(tmp_path):
    service = VerifyService(str(tmp_path))
    try:
        service.build_args(["bad"], [], online=False, allow_side_effects=False)
    except ValueError as exc:
        assert "suite" in str(exc)
    else:
        raise AssertionError("unknown suite accepted")


def test_run_survives_origin_process_and_streams_in_fresh_service(tmp_path):
    script = tmp_path / "fake_verifier.py"
    script.write_text(
        "import json,pathlib,sys,time\n"
        "time.sleep(0.2)\n"
        "print('begin')\n"
        "print('x' * 200000)\n"
        "print('end')\n"
        "report = pathlib.Path(sys.argv[sys.argv.index('--output-dir') + 1]) / 'fixture'\n"
        "report.mkdir(parents=True)\n"
        "(report / 'report.json').write_text(json.dumps({'fixture': True}))\n"
        "sys.exit(7)\n",
        encoding="utf-8",
    )
    code = (
        "from dashboard.api.services.verify_service import VerifyService;import sys;"
        "service=VerifyService(sys.argv[1]);service.script_path=sys.argv[2];"
        "print(service.start_run(['core'],[],False,False))"
    )
    origin = subprocess.run([sys.executable, "-c", code, str(tmp_path), str(script)], capture_output=True, text=True, timeout=10, check=True)
    run_id = origin.stdout.strip()
    dashboard = VerifyService(str(tmp_path))
    output = list(dashboard.stream_lines(run_id, max_seconds=10))
    assert output[0] == "begin"
    assert "".join(output[1:-2]) == "x" * 200000
    assert output[-2:] == ["end", "[dashboard] verification exited with code 7"]
    status = VerifyService(str(tmp_path)).get_run(run_id)
    assert status["status"] == "finished"
    assert status["returncode"] == 7
    assert status["finished_at"] >= status["created_at"]
    assert dashboard.latest_report() == {"fixture": True}
    assert (Path(dashboard.runs_root) / run_id / "output.log").stat().st_size > 200000


def test_unique_runs_at_identical_timestamp_and_failed_child_completion(tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    monkeypatch.setattr(verify_service.time, "strftime", lambda *args: "20261213-000000")
    service = VerifyService(str(tmp_path))
    service.script_path = str(tmp_path / "missing_verifier.py")
    first = service.start_run(["core"], [], False, False)
    second = service.start_run(["core"], [], False, False)
    assert first != second
    for run_id in (first, second):
        output = list(VerifyService(str(tmp_path)).stream_lines(run_id, max_seconds=10))
        assert output[-1] == "[dashboard] verification exited with code 2"
        assert VerifyService(str(tmp_path)).get_run(run_id)["returncode"] == 2


def test_stream_timeout_does_not_claim_completion_and_is_reconnectable(tmp_path):
    service = VerifyService(str(tmp_path))
    run_id = "20261213-000000-" + "a" * 32
    run_dir = Path(service.runs_root) / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({"owner": "arteta-verify-v1", "run_id": run_id}), encoding="utf-8")
    (run_dir / "output.log").write_text("accepted output\n", encoding="utf-8")
    assert service.get_run(run_id)["status"] == "uncompleted"
    assert list(service.stream_lines(run_id, max_seconds=0)) == ["[dashboard] stream time limit reached; reconnect for output and completion status"]
    (run_dir / "result.json").write_text(json.dumps({"returncode": None, "error": "OSError", "finished_at": 1}), encoding="utf-8")
    assert service.get_run(run_id)["status"] == "failed_to_start"
    assert list(service.stream_lines(run_id)) == ["accepted output", "[dashboard] verification failed to start (OSError)"]


@pytest.mark.parametrize("run_id", ["../private", "", "/absolute", "20261213-000000-" + "f" * 32])
def test_unknown_or_outside_runs_fail_closed(tmp_path, run_id):
    service = VerifyService(str(tmp_path))
    with pytest.raises(KeyError):
        service.get_run(run_id)
    with pytest.raises(KeyError):
        list(service.stream_lines(run_id))


def test_run_directory_rejects_unowned_metadata_and_output(tmp_path):
    service = VerifyService(str(tmp_path))
    run_id = "20261213-000000-" + "b" * 32
    run_dir = Path(service.runs_root) / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({"owner": "someone-else", "run_id": run_id}), encoding="utf-8")
    (run_dir / "output.log").write_text("private unrelated output", encoding="utf-8")

    with pytest.raises(KeyError):
        list(service.stream_lines(run_id))


def test_receipt_cannot_replace_authoritative_run_metadata(tmp_path):
    service = VerifyService(str(tmp_path))
    run_id = "20261213-000000-" + "c" * 32
    run_dir = Path(service.runs_root) / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({"owner": "arteta-verify-v1", "run_id": run_id, "created_at": 10, "args": ["trusted"]}), encoding="utf-8")
    (run_dir / "result.json").write_text(json.dumps({"owner": "attacker", "run_id": "other", "created_at": 999, "args": ["untrusted"], "returncode": 0, "finished_at": 11}), encoding="utf-8")

    result = service.get_run(run_id)
    assert result["owner"] == "arteta-verify-v1"
    assert result["run_id"] == run_id
    assert result["created_at"] == 10
    assert result["args"] == ["trusted"]
    assert result["returncode"] == 0


@pytest.mark.parametrize("receipt", [{"returncode": 0}, {"returncode": 0, "finished_at": "later"}])
def test_incomplete_terminal_receipt_remains_uncompleted(tmp_path, receipt):
    service = VerifyService(str(tmp_path))
    run_id = "20261213-000000-" + "d" * 32
    run_dir = Path(service.runs_root) / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({"owner": "arteta-verify-v1", "run_id": run_id, "created_at": 10}), encoding="utf-8")
    (run_dir / "result.json").write_text(json.dumps(receipt), encoding="utf-8")

    result = service.get_run(run_id)
    assert result["status"] == "uncompleted"
    assert "unknown" in result["diagnosis"].lower()


def test_metadata_and_arguments_are_bounded_and_legacy_report_remains_readable(tmp_path):
    service = VerifyService(str(tmp_path))
    with pytest.raises(ValueError):
        service.build_args(["core"], ["x" * 257], False, False)
    with pytest.raises(ValueError):
        service.build_args(["core"], ["x"] * 101, False, False)
    with pytest.raises(ValueError):
        service.start_run(["core"], ["\u4e2d" * 256] * 100, False, False)
    legacy = Path(service.runs_root) / "20260101-000000"
    legacy.mkdir(parents=True)
    (legacy / "report.json").write_text('{"legacy": true}', encoding="utf-8")
    assert service.latest_report() == {"legacy": True}
    with pytest.raises(ValueError, match="metadata exceeds limits"):
        (legacy / "oversize.json").write_text(json.dumps({"padding": "x" * 65536}), encoding="utf-8")
        service._read_metadata(str(legacy / "oversize.json"))


def test_metadata_reader_handles_short_reads(tmp_path, monkeypatch):
    service = VerifyService(str(tmp_path))
    legacy = Path(service.runs_root) / "20260101-000000"
    legacy.mkdir(parents=True)
    metadata = json.dumps({"owner": "arteta-verify-v1", "run_id": "legacy"}).encode("utf-8")
    (legacy / "run.json").write_bytes(metadata)

    original_read = os.read

    def short_read(fd, size):
        return original_read(fd, min(size, 3))

    monkeypatch.setattr(os, "read", short_read)
    @contextmanager
    def opened_file(path, _descriptor, name):
        descriptor = os.open(str(Path(path) / name), os.O_RDONLY)
        try:
            yield descriptor
        finally:
            os.close(descriptor)

    monkeypatch.setattr(verify_artifacts, "_file_fd", opened_file)
    value = verify_artifacts.read_metadata_at(str(legacy), None, "run.json")
    assert value["owner"] == "arteta-verify-v1"


def test_verification_artifact_root_rejects_nonlocal_storage_before_access(tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))

    def reject_remote(path):
        raise ValueError("operational paths must use local controlled storage")

    monkeypatch.setattr(verify_service, "require_local_controlled_path", reject_remote)
    with pytest.raises(verify_service.ArtifactStorageUnavailable):
        service.start_run(["core"], [], False, False)
    with pytest.raises(verify_service.ArtifactStorageUnavailable):
        service.list_runs()
    with pytest.raises(verify_service.ArtifactStorageUnavailable):
        list(service.stream_lines("20261214-000000-" + "a" * 32))
    with pytest.raises(verify_service.ArtifactStorageUnavailable):
        service.latest_report()
    assert not Path(service.runs_root).exists()


def test_capacity_admission_is_serialized_across_processes(tmp_path):
    import subprocess
    import sys
    import time

    service = VerifyService(str(tmp_path))
    runs = Path(service.runs_root)
    assert not runs.exists()
    gate = tmp_path / "start"
    ready_paths = [tmp_path / "ready-1", tmp_path / "ready-2"]
    code = """
import sys, time
from pathlib import Path
import dashboard.api.services.verify_service as module
from dashboard.api.services.verify_service import VerifyService
module.MAX_STORED_RUNS = 1
original_capacity = VerifyService._check_capacity
def slow_capacity(self):
    original_capacity(self)
    time.sleep(0.4)
VerifyService._check_capacity = slow_capacity
module.subprocess.Popen = lambda *args, **kwargs: object()
ready, gate = Path(sys.argv[2]), Path(sys.argv[3])
ready.write_text("ready", encoding="utf-8")
deadline = time.monotonic() + 10
while not gate.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
try:
    VerifyService(sys.argv[1]).start_run(["core"], [], False, False)
    print("started")
except ValueError:
    print("denied")
"""
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(tmp_path), str(ready), str(gate)],
            cwd=os.getcwd(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for ready in ready_paths
    ]
    deadline = time.monotonic() + 15
    while not all(path.exists() for path in ready_paths) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert all(path.exists() for path in ready_paths)
    gate.write_text("go", encoding="utf-8")
    outcomes = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=20)
        assert process.returncode == 0, stderr
        outcomes.append(stdout.strip())
    assert sorted(outcomes) == ["denied", "started"]
    assert len(list(runs.iterdir())) == 1


@pytest.mark.parametrize("failure", ["output", "spawn"])
def test_known_start_failure_is_terminal_and_sanitized(tmp_path, monkeypatch, failure):
    from contextlib import contextmanager
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    starts = []
    original_create = verify_service.create_artifact_file

    @contextmanager
    def create_file(root, descriptor, name, **kwargs):
        if name == "output.log" and failure == "output":
            raise PermissionError("secret-output-details")
        with original_create(root, descriptor, name, **kwargs) as output:
            yield output

    def cannot_spawn(*args, **kwargs):
        starts.append(args)
        raise OSError("secret-spawn-details")

    monkeypatch.setattr(verify_service, "create_artifact_file", create_file)
    monkeypatch.setattr(verify_service.subprocess, "Popen", cannot_spawn)
    returned_id = service.start_run(["core"], [], False, False)
    assert len(starts) == (1 if failure == "spawn" else 0)
    run_id = next(Path(service.runs_root).iterdir()).name
    assert returned_id == run_id
    fresh = VerifyService(str(tmp_path))
    result = fresh.get_run(run_id)
    assert result["status"] == "failed_to_start"
    assert result["error"] == ("OSError" if failure == "spawn" else "PermissionError")
    output = list(fresh.stream_lines(run_id))
    assert output == ["[dashboard] verification failed to start ({})".format(result["error"])]
    assert "secret-" not in json.dumps(result) + str(output)


def test_unknown_spawn_outcome_never_claims_failure_or_replays(tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    attempts = []

    def interrupted(*args, **kwargs):
        attempts.append(args)
        raise RuntimeError("unknown spawn outcome")

    monkeypatch.setattr(verify_service.subprocess, "Popen", interrupted)
    service = VerifyService(str(tmp_path))
    run_id = service.start_run(["core"], [], False, False)
    assert len(attempts) == 1
    result = service.get_run(run_id)
    assert result["status"] == "unknown"
    assert "do not automatically replay" in result["diagnosis"]


def test_launch_claim_and_cancellation_share_one_boundary(tmp_path, monkeypatch):
    from dashboard.api.services.verify_service import VerificationCancelled, VerificationLaunchGate

    gate = VerificationLaunchGate()
    service = VerifyService(str(tmp_path))
    service.launch_gate = gate
    started = []
    checks = []

    def cancel_before_claim():
        checks.append(True)
        if len(checks) == 1:
            gate.cancel()

    service.before_start = cancel_before_claim

    def unexpected_spawn(*args, **kwargs):
        started.append(args)

    monkeypatch.setattr("dashboard.api.services.verify_service.subprocess.Popen", unexpected_spawn)
    with pytest.raises(VerificationCancelled):
        service.start_run(["core"], [], False, False)
    assert started == []
    assert not Path(service.runs_root).exists()

    gate = VerificationLaunchGate()
    service = VerifyService(str(tmp_path))
    service.launch_gate = gate

    class StartedProcess:
        pass

    def claim_wins(*args, **kwargs):
        gate.cancel()
        return StartedProcess()

    monkeypatch.setattr("dashboard.api.services.verify_service.subprocess.Popen", claim_wins)
    run_id = service.start_run(["core"], [], False, False)
    assert gate.snapshot()["phase"] == "started"
    assert service.get_run(run_id)["status"] == "uncompleted"


def test_cancellation_before_prune_delete_claim_preserves_completed_evidence(tmp_path, monkeypatch):
    from dashboard.api.services import verify_artifacts, verify_service
    from test_verify_artifacts import owned_run
    from dashboard.api.services.verify_service import VerificationCancelled, VerificationLaunchGate

    service = VerifyService(str(tmp_path))
    run = owned_run(service)
    before = {path.name: path.read_bytes() for path in run.iterdir()}
    service.launch_gate = VerificationLaunchGate()
    original_clear = verify_artifacts._clear_directory
    calls = []

    def cancel_after_preflight(path, descriptor, metadata_only=False, delete=True):
        result = original_clear(path, descriptor, metadata_only=metadata_only, delete=delete)
        if not delete and path == str(run):
            calls.append(True)
            service.launch_gate.cancel()
        return result

    monkeypatch.setattr(verify_artifacts, "_clear_directory", cancel_after_preflight)
    with pytest.raises(VerificationCancelled):
        service._prune_finished_runs()
    assert calls
    assert {path.name: path.read_bytes() for path in run.iterdir()} == before


def test_prune_keeps_terminal_proof_when_payload_delete_fails(tmp_path, monkeypatch):
    import errno
    from dashboard.api.services import verify_service
    from test_verify_artifacts import owned_run

    service = VerifyService(str(tmp_path))
    run = owned_run(service)
    (run / "a-payload.txt").write_text("payload", encoding="utf-8")
    (run / "z-payload.txt").write_text("retained", encoding="utf-8")
    original_unlink = os.unlink

    def fail_payload(path, *args, **kwargs):
        if os.path.basename(path) == "z-payload.txt":
            raise OSError(errno.EIO, "injected cleanup failure")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(verify_service.os, "unlink", fail_payload)
    with pytest.raises(OSError, match="injected cleanup failure"):
        service._prune_finished_runs()
    assert (run / "run.json").exists()
    assert (run / "result.json").exists()
    assert (run / "z-payload.txt").exists()


@pytest.mark.skipif(os.name != "nt", reason="native Windows reader-sharing witness")
def test_prune_defers_candidate_held_by_active_output_reader(tmp_path):
    from dashboard.api.services.verify_artifacts import open_artifact
    from test_verify_artifacts import owned_run

    service = VerifyService(str(tmp_path))
    run = owned_run(service)
    (run / "output.log").write_text("held output", encoding="utf-8")
    context = open_artifact(service.runs_root, str(run / "output.log"), text=True)
    source = context.__enter__()
    try:
        service._prune_finished_runs()
        assert run.exists()
        assert (run / "run.json").exists()
    finally:
        context.__exit__(None, None, None)


def test_get_run_holds_reader_lock_through_metadata_snapshot(tmp_path, monkeypatch):
    import threading
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    run_id = "20261213-000000-" + "a" * 32
    run = Path(service.runs_root) / run_id
    run.mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({"run_id": run_id, "owner": verify_service.RUN_OWNER}), encoding="utf-8")
    (run / "result.json").write_text(json.dumps({"finished_at": 1, "returncode": 0}), encoding="utf-8")
    monkeypatch.setattr(verify_service.time, "time", lambda: verify_service.FINISHED_RETENTION_SECONDS + 100)
    snapshot_entered = threading.Event()
    release_snapshot = threading.Event()
    original_snapshot = service._read_run_snapshot

    def blocked_snapshot(candidate):
        snapshot_entered.set()
        assert release_snapshot.wait(5)
        return original_snapshot(candidate)

    monkeypatch.setattr(service, "_read_run_snapshot", blocked_snapshot)
    results = []

    def read_snapshot():
        try:
            results.append(service.get_run(run_id))
        except Exception as exc:
            results.append(exc)

    reader = threading.Thread(target=read_snapshot)
    reader.start()
    assert snapshot_entered.wait(5)
    service._prune_finished_runs()
    assert run.exists()
    release_snapshot.set()
    reader.join(5)
    assert not reader.is_alive()
    assert len(results) == 1
    assert not isinstance(results[0], Exception)
    assert results[0]["status"] == "finished"


def test_successful_spawn_is_not_relabeled_when_parent_output_close_fails(tmp_path, monkeypatch, caplog):
    from contextlib import contextmanager
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    script = tmp_path / "injected.py"
    script.write_text("print('started once')\n", encoding="utf-8")
    service.script_path = str(script)
    original = verify_service.create_artifact_file

    @contextmanager
    def output_file(root, directory_descriptor, name, binary=False):
        with original(root, directory_descriptor, name, binary=binary) as output:
            yield output
        if name == "output.log":
            raise OSError("secret-close-detail")

    monkeypatch.setattr(verify_service, "create_artifact_file", output_file)
    run_id = service.start_run(["core"], [], False, False)
    assert list(VerifyService(str(tmp_path)).stream_lines(run_id, max_seconds=10)) == ["started once", "[dashboard] verification exited with code 0"]
    assert "secret-close-detail" not in caplog.text
    assert [record.getMessage() for record in caplog.records] == [
        "Verification post-launch cleanup failed for {} (OSError)".format(run_id)
    ]


def test_case_arguments_remain_literal_without_shell_execution(tmp_path):
    service = VerifyService(str(tmp_path))
    script = tmp_path / "injected.py"
    script.write_text("import json,sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
    service.script_path = str(script)
    case = 'literal;echo should-not-run & $(marker) `marker` "quoted"'
    run_id = service.start_run(["core"], [case], False, False)
    output = list(VerifyService(str(tmp_path)).stream_lines(run_id, max_seconds=10))
    assert json.loads(output[0])[3] == case
    assert output[-1] == "[dashboard] verification exited with code 0"
    assert not (tmp_path / "marker").exists()


def test_runner_caps_output_but_drains_child_and_preserves_exit(tmp_path):
    from dashboard.api.services.verify_runner import MAX_OUTPUT_BYTES

    script = tmp_path / "large.py"
    script.write_text("import sys\nsys.stdout.write('x' * {})\nsys.exit(9)\n".format(MAX_OUTPUT_BYTES * 3), encoding="utf-8")
    service = VerifyService(str(tmp_path))
    service.script_path = str(script)
    run_id = service.start_run(["core"], [], False, False)
    output = list(VerifyService(str(tmp_path)).stream_lines(run_id, max_seconds=10))
    assert output[-2:] == ["[dashboard] verification output truncated at byte limit", "[dashboard] verification exited with code 9"]
    result = VerifyService(str(tmp_path)).get_run(run_id)
    assert result["output_truncated"] is True
    assert result["returncode"] == 9
    assert (Path(service.runs_root) / run_id / "output.log").stat().st_size < MAX_OUTPUT_BYTES + 100


def test_runner_output_write_failure_still_drains_and_records_real_exit(tmp_path, monkeypatch):
    import io
    from types import SimpleNamespace
    from dashboard.api.services import verify_runner

    class BrokenBuffer:
        def write(self, value):
            raise OSError("private output failure")

        def flush(self):
            raise OSError("private output failure")

    class BrokenStdout:
        buffer = BrokenBuffer()

    class TrackingOutput(io.BytesIO):
        consumed = 0

        def read1(self, limit):
            chunk = self.read(limit)
            self.consumed += len(chunk)
            return chunk

    child_output = TrackingOutput(b"a" * 200000)
    process = SimpleNamespace(stdout=child_output, wait=lambda: 17)
    monkeypatch.setattr(verify_runner.sys, "argv", ["runner", str(tmp_path), "injected"])
    monkeypatch.setattr(verify_runner.sys, "stdout", BrokenStdout())
    monkeypatch.setattr(verify_runner.subprocess, "Popen", lambda *args, **kwargs: process)
    verify_runner.main()
    result = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
    assert result["returncode"] == 17
    assert result["output_unavailable"] is True
    assert child_output.consumed == 200000


def test_latest_report_uses_creation_order_and_skips_incomplete_reports(tmp_path):
    service = VerifyService(str(tmp_path))
    for number, created_at in [(1, 100), (2, 200), (3, 300)]:
        run_id = "20261213-000000-" + str(number) * 32
        run = Path(service.runs_root) / run_id
        report = run / "reports" / "20261213-000000" / "report.json"
        report.parent.mkdir(parents=True)
        (run / "run.json").write_text(json.dumps({"owner": "arteta-verify-v1", "run_id": run_id, "created_at": created_at}), encoding="utf-8")
        report.write_text(json.dumps({"number": number}) if number < 3 else '{"partial":', encoding="utf-8")
        os.utime(report, (400 - created_at, 400 - created_at))
    assert service.latest_report() == {"number": 2}


def test_latest_report_caches_metadata_and_enforces_aggregate_metadata_budget(tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    reads = []
    original = service._read_metadata_with_size
    for number in range(3):
        run_id = "20261213-000000-" + str(number + 1) * 32
        run = Path(service.runs_root) / run_id
        run.mkdir(parents=True)
        (run / "run.json").write_text(json.dumps({
            "owner": verify_service.RUN_OWNER,
            "run_id": run_id,
            "created_at": number + 1,
        }), encoding="utf-8")
        (run / "report.json").write_text(json.dumps({"number": number}), encoding="utf-8")

    def tracked(path):
        if str(path).endswith("run.json"):
            reads.append(str(path))
        return original(path)

    monkeypatch.setattr(service, "_read_metadata_with_size", tracked)
    assert service.latest_report() == {"number": 2}
    assert len(reads) == 3
    assert len(set(reads)) == 3

    monkeypatch.setattr(verify_service, "MAX_REPORT_METADATA_SCAN_BYTES", 1)
    with pytest.raises(verify_service.ArtifactStorageUnavailable, match="metadata scan budget"):
        service.latest_report()


def test_latest_report_skips_candidate_removed_by_concurrent_pruner(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    report_paths = []
    for number, created_at in [(1, 100), (2, 200)]:
        run_id = "20261213-000000-" + str(number) * 32
        run = Path(service.runs_root) / run_id
        run.mkdir(parents=True)
        (run / "run.json").write_text(json.dumps({"owner": verify_service.RUN_OWNER, "run_id": run_id, "created_at": created_at}), encoding="utf-8")
        report = run / "report.json"
        report.write_text(json.dumps({"number": number}), encoding="utf-8")
        report_paths.append(str(report))

    original_open = verify_service.open_artifact

    @contextmanager
    def prune_newest(root, path, text=False):
        if path == report_paths[1]:
            raise FileNotFoundError(path)
        with original_open(root, path, text=text) as source:
            yield source

    monkeypatch.setattr(verify_service, "open_artifact", prune_newest)
    assert service.latest_report() == {"number": 1}


def test_latest_report_read_is_bounded_with_valid_legacy_fallback(tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    for stamp, content in [("20260101-000000", '{"legacy":true}'), ("20260102-000000", '{"long":"' + 'x' * 1000 + '"}')]:
        report = Path(service.runs_root) / stamp / "report.json"
        report.parent.mkdir(parents=True)
        report.write_text(content, encoding="utf-8")
    monkeypatch.setattr(verify_service, "MAX_REPORT_BYTES", 100)
    assert service.latest_report() == {"legacy": True}


def test_latest_report_skips_over_budget_report_and_keeps_smaller_older_fallback(tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    root = Path(service.runs_root)
    newest = root / "20260103-000000"
    newest.mkdir(parents=True)
    (newest / "report.json").write_text(json.dumps({"newest": "x" * 90}), encoding="utf-8")
    middle = root / "20260102-000000"
    middle.mkdir()
    (middle / "report.json").write_text("not-json-" + "x" * 35, encoding="utf-8")
    oldest = root / "20260101-000000"
    oldest.mkdir()
    (oldest / "report.json").write_text('{"older":true}', encoding="utf-8")
    monkeypatch.setattr(verify_service, "MAX_REPORT_BYTES", 100)
    monkeypatch.setattr(verify_service, "MAX_REPORT_SCAN_BYTES", 120)

    assert service.latest_report() == {"older": True}


def test_latest_report_caps_candidate_discovery(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    for index in range(3):
        run_id = "20261213-00000{}-{}".format(index, str(index) * 32)
        run = Path(service.runs_root) / run_id
        run.mkdir(parents=True)
        (run / "run.json").write_text(json.dumps({"owner": "arteta-verify-v1", "run_id": run_id, "created_at": index + 1}), encoding="utf-8")
        (run / "report.json").write_text("invalid" if index >= 1 else json.dumps({"number": index}), encoding="utf-8")
    monkeypatch.setattr(verify_service, "MAX_REPORT_CANDIDATES", 2)
    opened = []
    original_open = verify_service.open_artifact

    @contextmanager
    def tracked_open(root, path):
        if str(path).endswith("report.json"):
            opened.append(path)
        with original_open(root, path) as source:
            yield source

    monkeypatch.setattr(verify_service, "open_artifact", tracked_open)
    assert service.latest_report() is None
    assert len(opened) == 2


def test_latest_report_caps_total_bytes_read(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    for index, body in enumerate((b"invalid", b'{"ok":true}')):
        run_id = "20261213-00000{}-{}".format(index, str(index) * 32)
        run = Path(service.runs_root) / run_id
        run.mkdir(parents=True)
        (run / "run.json").write_text(json.dumps({"owner": "arteta-verify-v1", "run_id": run_id, "created_at": index + 1}), encoding="utf-8")
        (run / "report.json").write_bytes(body)
    monkeypatch.setattr(verify_service, "MAX_REPORT_SCAN_BYTES", 7)
    opened = []
    original_open = verify_service.open_artifact

    bytes_read = []
    bounded_report = Path(service.runs_root) / ("20261213-000001-" + "1" * 32) / "report.json"

    class TrackingReader:
        def __init__(self, source):
            self.source = source

        def fileno(self):
            return self.source.fileno()

        def read(self, size=-1):
            data = self.source.read(size)
            bytes_read.append(len(data))
            return data

    @contextmanager
    def tracked_open(root, path):
        if os.path.abspath(path) == str(bounded_report):
            opened.append(path)
            with original_open(root, path) as source:
                yield TrackingReader(source)
        else:
            with original_open(root, path) as source:
                yield source

    monkeypatch.setattr(verify_service, "open_artifact", tracked_open)
    assert service.latest_report() is None
    assert len(opened) == 1 and opened[0].endswith(os.path.join("20261213-000001-" + "1" * 32, "report.json"))
    assert sum(bytes_read) <= verify_service.MAX_REPORT_SCAN_BYTES


def test_list_runs_does_not_hide_unreadable_run(tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    run_id = "20261214-000000-" + "b" * 32
    run = Path(service.runs_root) / run_id
    run.mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({"owner": verify_service.RUN_OWNER, "run_id": run_id, "created_at": 1}), encoding="utf-8")

    def unreadable(_):
        raise PermissionError("private-run-path")

    monkeypatch.setattr(service, "get_run", unreadable)
    with pytest.raises(PermissionError):
        service.list_runs()


def test_verify_stream_reports_sanitized_artifact_errors(tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    run_id = "20261214-000000-" + "c" * 32
    run = Path(service.runs_root) / run_id
    run.mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({"owner": verify_service.RUN_OWNER, "run_id": run_id, "created_at": 1}), encoding="utf-8")
    (run / "result.json").write_text(json.dumps({"returncode": 0, "finished_at": 2}), encoding="utf-8")
    original_open = verify_service.open_artifact

    @contextmanager
    def unavailable_output(root, path, *args, **kwargs):
        if str(path).endswith("output.log"):
            raise PermissionError("private-path-secret")
        with original_open(root, path, *args, **kwargs) as source:
            yield source

    monkeypatch.setattr(verify_service, "open_artifact", unavailable_output)
    lines = list(service.stream_lines(run_id, max_seconds=1))
    assert lines == ["[dashboard] verification artifacts unavailable; inspect this run before retry"]
    assert "private-path-secret" not in "\n".join(lines)


def test_latest_report_bounds_directories_even_without_report_candidates(tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    root = Path(service.runs_root)
    root.mkdir(parents=True)
    for index in range(5):
        (root / "unrelated-{}".format(index)).mkdir()
    monkeypatch.setattr(verify_service, "MAX_ARTIFACT_ENTRIES", 3)
    original_child = verify_service._child_directory
    scanned = []

    @contextmanager
    def count_scanned(path, descriptor, name):
        if os.path.abspath(path) == str(root):
            scanned.append(name)
        with original_child(path, descriptor, name) as child:
            yield child

    monkeypatch.setattr(verify_service, "_child_directory", count_scanned)

    with pytest.raises(verify_service.ArtifactStorageUnavailable):
        service.latest_report()
    assert len(scanned) == 3


def test_latest_report_ignores_uuid_report_with_mismatched_owner(tmp_path):
    service = VerifyService(str(tmp_path))
    run_id = "20261214-000000-" + "d" * 32
    run = Path(service.runs_root) / run_id
    run.mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({"owner": "other", "run_id": run_id, "created_at": 5}), encoding="utf-8")
    (run / "report.json").write_text('{"private":true}', encoding="utf-8")

    assert service.latest_report() is None


def test_latest_report_propagates_discovery_io_errors(tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    service.runs_root = str(tmp_path / "runs")
    Path(service.runs_root).mkdir()
    original_scandir = verify_service.os.scandir

    def fail_scandir(path):
        is_runs_root = os.path.samefile(path, service.runs_root) if isinstance(path, int) else path == service.runs_root
        if is_runs_root:
            raise PermissionError("private report path")
        return original_scandir(path)

    monkeypatch.setattr(verify_service.os, "scandir", fail_scandir)
    with pytest.raises(verify_service.ArtifactStorageUnavailable):
        service.latest_report()


def test_retention_only_removes_verified_owned_finished_runs(tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    roots = []
    now = 1_000_000
    for number, owner, finished in [(1, verify_service.RUN_OWNER, True), (2, verify_service.RUN_OWNER, True), (3, verify_service.RUN_OWNER, False), (4, "old-unowned", True)]:
        run_id = "20261213-000000-" + str(number) * 32
        run = Path(service.runs_root) / run_id
        run.mkdir(parents=True)
        (run / "run.json").write_text(json.dumps({"run_id": run_id, "owner": owner}), encoding="utf-8")
        if finished:
            (run / "result.json").write_text(json.dumps({"finished_at": now - (3 - number), "returncode": 0}), encoding="utf-8")
        roots.append(run)
    legacy = Path(service.runs_root) / "20260101-000000"
    legacy.mkdir()
    monkeypatch.setattr(verify_service, "FINISHED_RUNS_TO_KEEP", 1)
    monkeypatch.setattr(verify_service.time, "time", lambda: now)
    service._prune_finished_runs()
    assert not roots[0].exists()
    assert all(root.exists() for root in roots[1:])
    assert legacy.exists()


@pytest.mark.parametrize("linked", [False, True])
def test_old_owned_completion_retention_rejects_linked_subtree(tmp_path, monkeypatch, linked):
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    run_id = "20261213-000000-" + "a" * 32
    run = Path(service.runs_root) / run_id
    run.mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({"owner": verify_service.RUN_OWNER, "run_id": run_id}), encoding="utf-8")
    (run / "result.json").write_text(json.dumps({"finished_at": 1, "returncode": 0}), encoding="utf-8")
    outside = tmp_path / "unowned"
    outside.mkdir()
    original = outside / "original.txt"
    original.write_text("preserve original", encoding="utf-8")
    if linked:
        try:
            (run / "linked").symlink_to(outside, target_is_directory=True)
        except OSError:
            pytest.skip("host does not permit creating symlinks")
    monkeypatch.setattr(verify_service.time, "time", lambda: verify_service.FINISHED_RETENTION_SECONDS + 2)
    if linked:
        with pytest.raises(ValueError, match="link"):
            service._prune_finished_runs()
        assert run.exists()
    else:
        service._prune_finished_runs()
        assert not run.exists()
    assert original.read_text(encoding="utf-8") == "preserve original"


def test_capacity_rejects_before_creating_child_or_deleting_unowned_data(tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    unowned = Path(service.runs_root) / "legacy"
    unowned.mkdir(parents=True)
    (unowned / "original.txt").write_text("keep original", encoding="utf-8")
    monkeypatch.setattr(verify_service, "MAX_STORED_RUNS", 1)

    def no_spawn(*args, **kwargs):
        pytest.fail("capacity denial must not start a child")

    monkeypatch.setattr(verify_service.subprocess, "Popen", no_spawn)
    with pytest.raises(ValueError, match="capacity"):
        service.start_run(["core"], [], False, False)
    assert (unowned / "original.txt").read_text(encoding="utf-8") == "keep original"
    assert list(Path(service.runs_root).iterdir()) == [unowned]


def test_runner_records_only_known_spawn_failures(tmp_path, monkeypatch):
    from dashboard.api.services import verify_runner

    def denied(*args, **kwargs):
        raise OSError("credential=hidden-spawn-detail")

    monkeypatch.setattr(verify_runner.sys, "argv", ["runner", str(tmp_path), "injected-command"])
    monkeypatch.setattr(verify_runner.subprocess, "Popen", denied)
    verify_runner.main()
    result = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
    assert result["returncode"] is None
    assert result["error"] == "OSError"
    assert "hidden-spawn-detail" not in str(result)


def test_runner_does_not_label_started_process_as_failed_to_start(tmp_path, monkeypatch, capsys):
    import json
    from types import SimpleNamespace
    from dashboard.api.services import verify_runner

    class BrokenOutput:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read1(self, limit):
            raise OSError("credential=hidden-output-detail")

    monkeypatch.setattr(verify_runner.sys, "argv", ["runner", str(tmp_path), "injected-command"])
    starts = []

    def started(*args, **kwargs):
        starts.append(args)
        return SimpleNamespace(stdout=BrokenOutput())

    monkeypatch.setattr(verify_runner.subprocess, "Popen", started)
    verify_runner.main()
    assert len(starts) == 1
    result = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
    assert result["status"] == "unknown"
    assert result["returncode"] is None
    assert "OSError" in capsys.readouterr().err


@pytest.mark.parametrize("failure", ["open", "write", "close"])
def test_metadata_failure_cleans_only_new_incomplete_directory_without_consuming_capacity(tmp_path, monkeypatch, failure):
    from contextlib import contextmanager
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    original_create = verify_service.create_artifact_file
    monkeypatch.setattr(verify_service, "MAX_STORED_RUNS", 1)

    @contextmanager
    def broken_metadata(root, directory_descriptor, name, binary=False):
        if failure == "open":
            raise OSError("private-metadata-open")
        with original_create(root, directory_descriptor, name, binary=binary) as output:
            if failure == "write":
                class BrokenWriter:
                    def write(self, value):
                        output.write(value[:10])
                        raise OSError("private-metadata-write")

                yield BrokenWriter()
            else:
                yield output
        if failure == "close":
            raise OSError("private-metadata-close")

    def create_file(root, directory_descriptor, name, binary=False):
        if name == "run.json":
            return broken_metadata(root, directory_descriptor, name, binary)
        return original_create(root, directory_descriptor, name, binary)

    def no_spawn(*args, **kwargs):
        pytest.fail("metadata failure must not create any child")

    outside = tmp_path / "unowned"
    outside.mkdir()
    (outside / "original.txt").write_text("preserved", encoding="utf-8")
    monkeypatch.setattr(verify_service, "create_artifact_file", create_file)
    monkeypatch.setattr(verify_service.subprocess, "Popen", no_spawn)
    for unused in range(3):
        with pytest.raises(OSError, match="private-metadata"):
            service.start_run(["core"], [], False, False)
        assert list(Path(service.runs_root).iterdir()) == []
        service._check_capacity()
    assert (outside / "original.txt").read_text(encoding="utf-8") == "preserved"


def test_incomplete_cleanup_refuses_outside_directory_and_unexpected_evidence(tmp_path):
    service = VerifyService(str(tmp_path))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "run.json").write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError, match="path"):
        service._remove_incomplete_run(str(outside), os.lstat(outside))
    assert (outside / "run.json").read_text(encoding="utf-8") == "keep"
    run = Path(service.runs_root) / ("20261213-000000-" + "a" * 32)
    run.mkdir(parents=True)
    (run / "run.json").write_text("partial", encoding="utf-8")
    (run / "unknown.txt").write_text("keep evidence", encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected"):
        service._remove_incomplete_run(str(run), os.lstat(run))
    assert (run / "unknown.txt").read_text(encoding="utf-8") == "keep evidence"
    assert (run / "run.json").read_text(encoding="utf-8") == "partial"


def test_prune_disappearing_finished_candidate_does_not_block_requested_start(tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    run_id = "20261213-000000-" + "a" * 32
    previous = Path(service.runs_root) / run_id
    previous.mkdir(parents=True)
    (previous / "run.json").write_text(json.dumps({"owner": verify_service.RUN_OWNER, "run_id": run_id}), encoding="utf-8")
    (previous / "result.json").write_text(json.dumps({"finished_at": 1, "returncode": 0}), encoding="utf-8")
    original_remove = verify_service.remove_artifact_tree
    removed, started = [], []

    def concurrently_removed(root, path, **kwargs):
        removed.append(path)
        original_remove(root, path, **kwargs)
        raise FileNotFoundError("another pruner already removed the completed candidate")

    def injected_start(*args, **kwargs):
        started.append((args, kwargs))
        return object()

    monkeypatch.setattr(verify_service, "remove_artifact_tree", concurrently_removed)
    monkeypatch.setattr(verify_service.subprocess, "Popen", injected_start)
    current = service.start_run(["core"], [], False, False)
    assert len(removed) == len(started) == 1
    assert not previous.exists()
    assert VerifyService(str(tmp_path)).get_run(current)["status"] == "uncompleted"
    assert started[0][1]["shell"] is False


def test_prune_bounds_direct_entry_discovery_before_processing(tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    service = VerifyService(str(tmp_path))
    Path(service.runs_root).mkdir(parents=True)
    for index in range(4):
        (Path(service.runs_root) / "unowned-{}".format(index)).mkdir()
    monkeypatch.setattr(verify_service, "MAX_ARTIFACT_ENTRIES", 3)

    with pytest.raises(ValueError, match="entry capacity"):
        service._prune_unlocked()

    assert len(list(Path(service.runs_root).iterdir())) == 4


def test_failed_partial_run_cleanup_is_discoverable(tmp_path, monkeypatch, caplog):
    from dashboard.api.services import verify_artifacts, verify_service

    service = VerifyService(str(tmp_path))

    def fail_run_start(*args, **kwargs):
        raise RuntimeError("private startup detail")

    def fail_cleanup(*args, **kwargs):
        raise OSError("private cleanup detail")

    monkeypatch.setattr(service, "_start_in_run_dir", fail_run_start)
    monkeypatch.setattr(service, "_remove_incomplete_run", fail_cleanup)
    with verify_artifacts.artifact_root(service.runs_root, create=True) as root_descriptor:
        with pytest.raises(RuntimeError, match="private startup detail"):
            service._start_in_root([], root_descriptor)

    runs = service.list_runs()
    assert len(runs) == 1
    run_id = runs[0]["run_id"]
    marker = json.loads((Path(service.runs_root) / run_id / "cleanup-failure.json").read_text(encoding="utf-8"))
    assert marker["status"] == "cleanup_failed"
    assert marker["error"] == "OSError"
    assert "private" not in caplog.text
    assert "OSError" in caplog.text
