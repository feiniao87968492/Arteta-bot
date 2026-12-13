import json
import subprocess
import sys
from pathlib import Path

import pytest

from dashboard.api.services.verify_service import VerifyService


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
    (run_dir / "run.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
    (run_dir / "output.log").write_text("accepted output\n", encoding="utf-8")
    assert service.get_run(run_id)["status"] == "uncompleted"
    assert list(service.stream_lines(run_id, max_seconds=0)) == ["[dashboard] stream time limit reached; reconnect for output and completion status"]
    (run_dir / "result.json").write_text(json.dumps({"returncode": None, "error": "OSError"}), encoding="utf-8")
    assert service.get_run(run_id)["status"] == "failed_to_start"
    assert list(service.stream_lines(run_id)) == ["accepted output", "[dashboard] verification failed to start (OSError)"]


@pytest.mark.parametrize("run_id", ["../private", "", "/absolute", "20261213-000000-" + "f" * 32])
def test_unknown_or_outside_runs_fail_closed(tmp_path, run_id):
    service = VerifyService(str(tmp_path))
    with pytest.raises(KeyError):
        service.get_run(run_id)
    with pytest.raises(KeyError):
        list(service.stream_lines(run_id))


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
    with pytest.raises(ValueError):
        (legacy / "oversize.json").write_text(" " * 65537, encoding="utf-8")
        service._read_metadata(str(legacy / "oversize.json"))
