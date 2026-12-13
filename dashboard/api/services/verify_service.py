import io
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from glob import glob
from typing import Dict, Generator, List, Optional

from .verify_runner import write_result


MAX_STORED_RUNS = 100
MAX_STORED_BYTES = 256 * 1024 * 1024
MAX_REPORT_BYTES = 16 * 1024 * 1024
FINISHED_RUNS_TO_KEEP = 20
FINISHED_RETENTION_SECONDS = 7 * 86400
RUN_OWNER = "arteta-verify-v1"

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
        self._prune_finished_runs()
        self._check_capacity()
        run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex
        run_dir = os.path.join(self.runs_root, run_id)
        args = [sys.executable, self.script_path] + options + ["--output-dir", os.path.join(run_dir, "reports")]
        metadata = json.dumps({"run_id": run_id, "owner": RUN_OWNER, "args": args, "created_at": time.time()})
        if len(metadata) > 65536:
            raise ValueError("verification metadata exceeds limits")
        os.makedirs(run_dir)
        created = os.lstat(run_dir)
        try:
            with open(os.path.join(run_dir, "run.json"), "x", encoding="utf-8") as output:
                output.write(metadata)
        except Exception:
            try:
                self._remove_incomplete_run(run_dir, created)
            except (OSError, ValueError) as cleanup_error:
                logging.getLogger(__name__).warning("%s", type(cleanup_error).__name__)
            raise
        runner = os.path.join(os.path.dirname(__file__), "verify_runner.py")
        started = False
        try:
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
                started = True
        except (OSError, ValueError) as exc:
            if started:
                logging.getLogger(__name__).warning("%s", type(exc).__name__)
                return run_id
            try:
                write_result(run_dir, {"returncode": None, "error": type(exc).__name__})
            except OSError as receipt_error:
                logging.getLogger(__name__).warning("%s", type(receipt_error).__name__)
            raise
        return run_id

    def _remove_incomplete_run(self, run_dir, created) -> None:
        root = os.path.realpath(self.runs_root)
        resolved = os.path.realpath(run_dir)
        current = os.lstat(run_dir)
        if (os.path.dirname(resolved) != root or resolved == root
                or not stat.S_ISDIR(current.st_mode) or not os.path.samestat(current, created)
                or os.path.islink(run_dir) or getattr(current, "st_file_attributes", 0) & 0x400):
            raise ValueError("incomplete verification artifact path not allowed")
        entries = os.listdir(run_dir)
        if any(name != "run.json" for name in entries):
            raise ValueError("incomplete verification artifact has unexpected data")
        for name in entries:
            path = os.path.join(run_dir, name)
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("incomplete verification artifact file not allowed")
            os.unlink(path)
        os.rmdir(run_dir)

    def _prune_finished_runs(self) -> None:
        candidates = []
        for path in glob(os.path.join(self.runs_root, "*")):
            run_id = os.path.basename(path)
            if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{32}", run_id) or os.path.islink(path):
                continue
            try:
                metadata = self._read_metadata(os.path.join(path, "run.json"))
                result = self._read_metadata(os.path.join(path, "result.json"))
                if metadata.get("owner") != RUN_OWNER or metadata.get("run_id") != run_id:
                    continue
                if not isinstance(result.get("returncode"), int) and not (result.get("returncode") is None and isinstance(result.get("error"), str)):
                    continue
                candidates.append((float(result["finished_at"]), path))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        for index, (finished_at, path) in enumerate(sorted(candidates, reverse=True)):
            if index < FINISHED_RUNS_TO_KEEP and finished_at >= time.time() - FINISHED_RETENTION_SECONDS:
                continue
            root = os.path.realpath(self.runs_root)
            resolved = os.path.realpath(path)
            if os.path.dirname(resolved) != root or resolved == root:
                raise ValueError("verification artifact path not allowed")
            try:
                for directory, subdirs, files in os.walk(path, followlinks=False):
                    for name in [directory] + [os.path.join(directory, entry) for entry in subdirs + files]:
                        info = os.lstat(name)
                        if os.path.islink(name) or getattr(info, "st_file_attributes", 0) & 0x400:
                            raise ValueError("verification artifact link not allowed")
                shutil.rmtree(resolved)
            except FileNotFoundError:
                continue

    def _check_capacity(self) -> None:
        if not os.path.isdir(self.runs_root):
            return
        total = 0
        count = 0
        for root, directories, files in os.walk(self.runs_root, followlinks=False):
            if root == self.runs_root:
                count = len(directories)
            if count >= MAX_STORED_RUNS:
                raise ValueError("verification artifact capacity reached; archive completed runs before starting another")
            for name in files:
                info = os.lstat(os.path.join(root, name))
                total += info.st_size
                if total >= MAX_STORED_BYTES:
                    raise ValueError("verification artifact capacity reached; archive completed runs before starting another")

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
        try:
            source = open(os.path.join(run_dir, "output.log"), "r", encoding="utf-8", errors="replace")
        except FileNotFoundError:
            if self.get_run(run_id)["status"] != "failed_to_start":
                raise
            source = io.StringIO("")
        with source:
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
        candidates = []
        for path in reports:
            relative = os.path.relpath(path, verify_root).split(os.sep)
            try:
                if len(relative) > 2:
                    created_at = float(self._read_metadata(os.path.join(verify_root, relative[0], "run.json"))["created_at"])
                else:
                    created_at = time.mktime(time.strptime(relative[0], "%Y%m%d-%H%M%S"))
            except (OSError, ValueError, KeyError, TypeError):
                continue
            candidates.append((created_at, path))
        for _, path in sorted(candidates, reverse=True):
            try:
                with open(path, "rb") as source:
                    data = source.read(MAX_REPORT_BYTES + 1)
                if len(data) > MAX_REPORT_BYTES:
                    continue
                report = json.loads(data.decode("utf-8"))
                if isinstance(report, dict):
                    return report
            except (OSError, ValueError):
                continue
        return None
