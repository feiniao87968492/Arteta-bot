import json
import os
import re
import subprocess
import sys
import time
import uuid
from glob import glob
from typing import Dict, Generator, List, Optional


ALLOWED_SUITES = set([
    "core",
    "render",
    "memory",
    "chat",
    "commands",
    "football_news",
    "agent_registry",
    "agent_permissions",
    "agent_loop",
    "online",
    "all",
])


class VerifyService:
    def __init__(self, repo_root: str):
        self.repo_root = os.path.abspath(repo_root)
        self.script_path = os.path.join(self.repo_root, "tools", "verify_features.py")
        self.runs_root = os.path.join(self.repo_root, "artifacts", "verify")

    def build_args(self, suites: List[str], cases: List[str], online: bool, allow_side_effects: bool) -> List[str]:
        if len(suites) > 20 or len(cases) > 100 or any(not isinstance(case, str) or len(case) > 256 for case in cases):
            raise ValueError("verification arguments exceed limits")
        args = []  # type: List[str]
        for suite in suites or ["core"]:
            if suite not in ALLOWED_SUITES:
                raise ValueError("unknown suite: " + suite)
            args.extend(["--suite", suite])
        for case in cases:
            args.extend(["--case", case])
        if online:
            args.append("--online")
        if allow_side_effects:
            args.append("--allow-side-effects")
        return args

    def start_run(self, suites: List[str], cases: List[str], online: bool, allow_side_effects: bool) -> str:
        options = self.build_args(suites, cases, online, allow_side_effects)
        run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex
        run_dir = os.path.join(self.runs_root, run_id)
        args = [sys.executable, self.script_path] + options + ["--output-dir", os.path.join(run_dir, "reports")]
        metadata = json.dumps({"run_id": run_id, "args": args, "created_at": time.time()})
        if len(metadata) > 65536:
            raise ValueError("verification metadata exceeds limits")
        os.makedirs(run_dir)
        with open(os.path.join(run_dir, "run.json"), "x", encoding="utf-8") as output:
            output.write(metadata)
        runner = os.path.join(os.path.dirname(__file__), "verify_runner.py")
        with open(os.path.join(run_dir, "output.log"), "xb") as output:
            subprocess.Popen(
                [sys.executable, runner, run_dir] + args,
                cwd=self.repo_root,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                shell=False,
                env=dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1"),
            )
        return run_id

    def _run_dir(self, run_id: str) -> str:
        if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{32}", run_id):
            raise KeyError("unknown verification run: " + run_id)
        run_dir = os.path.join(self.runs_root, run_id)
        if not os.path.isfile(os.path.join(run_dir, "run.json")):
            raise KeyError("unknown verification run: " + run_id)
        return run_dir

    def _read_metadata(self, path: str) -> Dict[str, object]:
        with open(path, "rb") as source:
            data = source.read(65537)
        if len(data) > 65536:
            raise ValueError("verification metadata exceeds limits")
        result = json.loads(data.decode("utf-8"))
        if not isinstance(result, dict):
            raise ValueError("invalid verification metadata")
        return result

    def get_run(self, run_id: str) -> Dict[str, object]:
        run_dir = self._run_dir(run_id)
        result = self._read_metadata(os.path.join(run_dir, "run.json"))
        try:
            completed = self._read_metadata(os.path.join(run_dir, "result.json"))
        except FileNotFoundError:
            result["status"] = "uncompleted"
        else:
            result.update(completed)
            result["status"] = "finished" if isinstance(completed.get("returncode"), int) else "failed_to_start"
        return result

    def stream_lines(self, run_id: str, max_seconds: float = 300.0) -> Generator[str, None, None]:
        run_dir = self._run_dir(run_id)
        deadline = time.monotonic() + max_seconds
        completed = None
        with open(os.path.join(run_dir, "output.log"), "r", encoding="utf-8", errors="replace") as source:
            while time.monotonic() < deadline:
                line = source.readline(65536)
                if line:
                    yield line.rstrip("\n")
                elif completed is not None:
                    if completed["status"] == "finished":
                        yield "[dashboard] verification exited with code {}".format(completed["returncode"])
                    else:
                        yield "[dashboard] verification failed to start ({})".format(completed.get("error", "unknown"))
                    return
                else:
                    status = self.get_run(run_id)
                    if status["status"] != "uncompleted":
                        completed = status
                    else:
                        time.sleep(0.1)
        yield "[dashboard] stream time limit reached; reconnect for output and completion status"

    def latest_report(self) -> Optional[Dict[str, object]]:
        verify_root = self.runs_root
        if not os.path.isdir(verify_root):
            return None
        reports = glob(os.path.join(verify_root, "*", "report.json"))
        reports.extend(glob(os.path.join(verify_root, "*", "reports", "*", "report.json")))
        if reports:
            with open(max(reports, key=os.path.getmtime), "r", encoding="utf-8") as source:
                return json.load(source)
        return None
