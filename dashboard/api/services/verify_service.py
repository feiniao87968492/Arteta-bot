import io
import json
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from contextlib import ExitStack
from typing import Dict, Generator, List, Optional

from plugins.arteta_agent.developer_logs import _directory_fd, _is_plain_file, _same_file, require_local_controlled_path
from .verify_runner import sync_directory, write_result
from .verify_artifacts import _child_directory, _stat_at, admission_lock, artifact_reader, artifact_root, create_artifact_file, create_child_directory, open_artifact, read_metadata_at, remove_artifact_tree, write_cleanup_receipt


MAX_STORED_RUNS = 100
MAX_STORED_BYTES = 256 * 1024 * 1024
MAX_REPORT_BYTES = 16 * 1024 * 1024
MAX_REPORT_CANDIDATES = 200
MAX_REPORT_SCAN_BYTES = 32 * 1024 * 1024
MAX_REPORT_METADATA_SCAN_BYTES = 8 * 1024 * 1024
MAX_ARTIFACT_ENTRIES = 10000
MAX_ARTIFACT_DEPTH = 64
FINISHED_RUNS_TO_KEEP = 20
FINISHED_RETENTION_SECONDS = 7 * 86400
RUN_OWNER = "arteta-verify-v1"
RUN_ID_RE = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{32}")
_ADMISSION_LOCK = threading.RLock()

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


class VerificationCancelled(Exception):
    pass


class VerificationAccessDenied(PermissionError):
    pass


class ArtifactStorageUnavailable(OSError):
    pass


class VerificationLaunchGate:
    def __init__(self):
        self.lock = threading.Lock()
        self.cancelled = False
        self.run_id = ""
        self.phase = "preparing"

    def check_cancelled(self):
        with self.lock:
            if self.cancelled and self.phase != "launching":
                raise VerificationCancelled("Verification cancelled before launch")

    def cancel(self):
        self.cancelled = True
        if self.lock.acquire(False):
            try:
                if self.phase == "preparing":
                    self.phase = "cancelled"
            finally:
                self.lock.release()

    def claim_prune(self, authorize=None):
        with self.lock:
            if self.cancelled:
                self.phase = "cancelled"
                raise VerificationCancelled("Verification cancelled before artifact cleanup")
            try:
                if authorize is not None:
                    authorize()
            except PermissionError as error:
                self.phase = "access_denied"
                raise VerificationAccessDenied("Verification access revoked before artifact cleanup") from error
            self.phase = "pruning"

    def publish(self, run_id):
        with self.lock:
            self.run_id = str(run_id)

    def claim(self, run_id, authorize=None):
        with self.lock:
            if self.cancelled:
                self.phase = "cancelled"
                raise VerificationCancelled("Verification cancelled before launch")
            try:
                if authorize is not None:
                    authorize()
            except PermissionError as error:
                self.phase = "access_denied"
                raise VerificationAccessDenied("Verification access revoked before launch") from error
            self.run_id = str(run_id)
            self.phase = "launching"

    def started(self):
        with self.lock:
            if self.phase == "spawning":
                self.phase = "started"

    def authorize_spawn(self, authorize=None):
        with self.lock:
            if self.cancelled:
                self.phase = "cancelled"
                raise VerificationCancelled("Verification cancelled before child launch")
            try:
                if authorize is not None:
                    authorize()
            except PermissionError as error:
                self.phase = "access_denied"
                raise VerificationAccessDenied("Verification access revoked before child launch") from error
            if self.cancelled:
                self.phase = "cancelled"
                raise VerificationCancelled("Verification cancelled before child launch")
            self.phase = "spawning"

    def snapshot(self):
        with self.lock:
            return {"run_id": self.run_id, "phase": self.phase, "cancelled": self.cancelled}


class VerifyService:
    def __init__(self, repo_root: str):
        self.repo_root = os.path.abspath(repo_root)
        self.script_path = os.path.join(self.repo_root, "tools", "verify_features.py")
        self.runs_root = os.path.join(self.repo_root, "artifacts", "verify")
        self.before_start = None
        self.launch_gate = None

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
        self._require_local_artifacts()
        with _ADMISSION_LOCK:
            with admission_lock(self.runs_root):
                return self._admit_run(suites, cases, online, allow_side_effects)

    def _require_local_artifacts(self):
        try:
            require_local_controlled_path(self.runs_root)
            if os.path.lexists(self.runs_root):
                with artifact_root(self.runs_root):
                    pass
        except (OSError, ValueError) as exc:
            raise ArtifactStorageUnavailable("verification artifact storage unavailable") from exc

    def _admit_run(self, suites, cases, online, allow_side_effects):
        options = self.build_args(suites, cases, online, allow_side_effects)
        self._check_start_allowed()
        with artifact_root(self.runs_root):
            self._prune_finished_runs()
            self._check_capacity()
            self._check_start_allowed()
        if os.path.lexists(self.runs_root):
            with artifact_root(self.runs_root) as root_descriptor:
                return self._start_in_root(options, root_descriptor)
        self._prune_finished_runs()
        self._check_capacity()
        self._check_start_allowed()
        with artifact_root(self.runs_root, create=True) as root_descriptor:
            return self._start_in_root(options, root_descriptor)

    def _check_start_allowed(self):
        if self.launch_gate is not None:
            self.launch_gate.check_cancelled()
        if self.before_start is not None:
            try:
                self.before_start()
            except PermissionError as error:
                raise VerificationAccessDenied("Verification access revoked before launch") from error

    def _start_in_root(self, options, root_descriptor):
        if os.name != "nt":
            os.fchmod(root_descriptor, 0o700)
        run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex
        run_dir = os.path.join(self.runs_root, run_id)
        if self.launch_gate is not None:
            self.launch_gate.check_cancelled()
            self.launch_gate.claim(run_id, self.before_start)
        elif self.before_start is not None:
            self.before_start()
        created = None
        try:
            with create_child_directory(self.runs_root, root_descriptor, run_id) as (run_dir, run_descriptor):
                created = os.fstat(run_descriptor)
                return self._start_in_run_dir(options, run_id, run_dir, root_descriptor, run_descriptor)
        except Exception:
            if created is not None:
                try:
                    self._remove_incomplete_run(run_dir, created)
                except (OSError, ValueError) as cleanup_error:
                    self._record_incomplete_cleanup_failure(run_dir, run_id, created, cleanup_error)
            raise

    def _start_in_run_dir(self, options, run_id, run_dir, root_descriptor, run_descriptor):
        if os.name != "nt" and not os.path.isdir("/dev/fd"):
            raise ValueError("descriptor-based verification output paths are unavailable")
        run_argument = run_dir if os.name == "nt" else "/dev/fd/{}".format(run_descriptor)
        args = [sys.executable, self.script_path] + options + ["--output-dir", os.path.join(run_dir, "reports")]
        runner_args = [sys.executable, self.script_path] + options + ["--output-dir", os.path.join(run_argument, "reports")]
        metadata = json.dumps({"run_id": run_id, "owner": RUN_OWNER, "args": args, "created_at": time.time()})
        if len(metadata) > 65536:
            raise ValueError("verification metadata exceeds limits")
        with create_artifact_file(run_dir, run_descriptor, "run.json") as output:
            output.write(metadata)
            output.flush()
            os.fsync(output.fileno())
        if os.name != "nt":
            os.fsync(run_descriptor)
            os.fsync(root_descriptor)
        runner = os.path.join(os.path.dirname(__file__), "verify_runner.py")
        started = False
        try:
            with create_artifact_file(run_dir, run_descriptor, "output.log", binary=True) as output:
                try:
                    command = [sys.executable, runner, run_argument] + runner_args
                    popen_options = {
                        "cwd": self.repo_root,
                        "stdin": subprocess.DEVNULL,
                        "stdout": output,
                        "stderr": subprocess.STDOUT,
                        "shell": False,
                        "env": dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1"),
                    }
                    if os.name != "nt":
                        popen_options["pass_fds"] = (run_descriptor,)
                    if self.launch_gate is not None:
                        self.launch_gate.authorize_spawn(self.before_start)
                        subprocess.Popen(command, **popen_options)
                    else:
                        if self.before_start is not None:
                            self.before_start()
                        subprocess.Popen(command, **popen_options)
                    started = True
                    if self.launch_gate is not None:
                        self.launch_gate.started()
                except (VerificationCancelled, VerificationAccessDenied):
                    raise
                except (OSError, ValueError) as exc:
                    self._write_terminal_receipt(run_dir, run_id, {"status": "failed_to_start", "returncode": None, "error": type(exc).__name__})
                    return run_id
                except Exception as exc:
                    self._write_terminal_receipt(run_dir, run_id, {"status": "unknown", "returncode": None, "error": type(exc).__name__})
                    logging.getLogger(__name__).warning("Verification launch outcome unknown for %s (%s)", run_id, type(exc).__name__)
                    return run_id
        except VerificationCancelled:
            self._write_terminal_receipt(run_dir, run_id, {"status": "cancelled", "returncode": None})
            return run_id
        except VerificationAccessDenied:
            self._write_terminal_receipt(run_dir, run_id, {"status": "access_denied", "returncode": None})
            return run_id
        except (OSError, ValueError) as exc:
            if started:
                logging.getLogger(__name__).warning("%s", type(exc).__name__)
                return run_id
            self._write_terminal_receipt(run_dir, run_id, {"status": "failed_to_start", "returncode": None, "error": type(exc).__name__})
            return run_id
        return run_id

    @staticmethod
    def _write_terminal_receipt(run_dir, run_id, result):
        try:
            write_result(run_dir, result)
        except OSError as receipt_error:
            logging.getLogger(__name__).warning(
                "Verification terminal receipt unavailable for %s (%s); reconcile manually, do not replay",
                run_id,
                type(receipt_error).__name__,
            )

    def _remove_incomplete_run(self, run_dir, created) -> None:
        remove_artifact_tree(self.runs_root, run_dir, expected=created, metadata_only=True)

    def _record_incomplete_cleanup_failure(self, run_dir, run_id, created, error):
        logger = logging.getLogger(__name__)
        logger.warning("Incomplete verification artifact cleanup failed for %s (%s); inspect retained run", run_id, type(error).__name__)
        try:
            with artifact_root(run_dir) as descriptor:
                if not _same_file(created, os.fstat(descriptor)):
                    return
                marker = {
                    "owner": RUN_OWNER,
                    "run_id": run_id,
                    "created_at": time.time(),
                    "status": "cleanup_failed",
                    "error": type(error).__name__,
                }
                with create_artifact_file(run_dir, descriptor, "cleanup-failure.json") as output:
                    json.dump(marker, output, sort_keys=True)
                    output.flush()
                    os.fsync(output.fileno())
                if os.name != "nt":
                    os.fsync(descriptor)
                    sync_directory(self.runs_root)
        except (OSError, ValueError, TypeError) as marker_error:
            logger.warning("Incomplete verification cleanup evidence unavailable for %s (%s)", run_id, type(marker_error).__name__)

    @staticmethod
    def _validate_finished(path, descriptor):
        try:
            metadata = read_metadata_at(path, descriptor, "run.json")
            result = read_metadata_at(path, descriptor, "result.json")
        except FileNotFoundError:
            receipt = read_metadata_at(path, descriptor, "cleanup.json")
            metadata = receipt.get("metadata", {})
            result = receipt.get("result", {})
        if not isinstance(metadata, dict) or not isinstance(result, dict):
            raise ValueError("verification cleanup receipt invalid")
        if metadata.get("owner") != RUN_OWNER or metadata.get("run_id") != os.path.basename(path):
            raise ValueError("verification artifact owner changed")
        if VerifyService._terminal_result_status(result) not in {"finished", "failed_to_start", "cancelled", "access_denied"}:
            raise ValueError("verification artifact not finished")
        return {"metadata": metadata, "result": result}

    @staticmethod
    def _terminal_result_status(result):
        if "returncode" not in result:
            return ""
        finished_at = result.get("finished_at")
        if isinstance(finished_at, bool) or not isinstance(finished_at, (int, float)):
            return ""
        try:
            valid_time = math.isfinite(finished_at) and finished_at >= 0
        except OverflowError:
            return ""
        if not valid_time:
            return ""
        if type(result.get("returncode")) is int:
            return "finished"
        status = result.get("status")
        error = result.get("error")
        valid_error = isinstance(error, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", error)
        if result.get("returncode") is None and status == "failed_to_start" and valid_error:
            return "failed_to_start"
        if result.get("returncode") is None and status in {"cancelled", "access_denied"}:
            return status
        if result.get("returncode") is None and status in {None, "failed_to_start"} and valid_error:
            return "failed_to_start"
        if result.get("returncode") is None and status == "unknown" and valid_error:
            return "unknown"
        return ""

    def _prune_finished_runs(self) -> None:
        with _ADMISSION_LOCK:
            self._prune_unlocked()

    def _prune_unlocked(self):
        self._check_start_allowed()
        candidates = []
        if os.path.isdir(self.runs_root):
            with os.scandir(self.runs_root) as source:
                for index, entry in enumerate(source):
                    if index >= MAX_ARTIFACT_ENTRIES:
                        raise ValueError("verification artifact entry capacity reached; inspect artifacts")
                    path = entry.path
                    run_id = entry.name
                    if not RUN_ID_RE.fullmatch(run_id) or entry.is_symlink():
                        continue
                    try:
                        with artifact_root(path) as descriptor:
                            receipt = self._validate_finished(path, descriptor)
                        result = receipt["result"]
                        candidates.append((float(result["finished_at"]), path, os.lstat(path)))
                    except (OSError, ValueError, KeyError, TypeError, OverflowError):
                        continue
        for index, (finished_at, path, expected) in enumerate(sorted(candidates, reverse=True)):
            if index < FINISHED_RUNS_TO_KEEP and finished_at >= time.time() - FINISHED_RETENTION_SECONDS:
                continue
            try:
                remove_artifact_tree(
                    self.runs_root,
                    path,
                    expected=expected,
                    validate=self._validate_prune_allowed,
                    before_delete=self._prepare_prune_effect,
                )
            except FileNotFoundError:
                continue
            except BlockingIOError:
                continue
            except PermissionError as error:
                if os.name == "nt" and getattr(error, "winerror", None) in {32, 33}:
                    continue
                raise

    def _validate_prune_allowed(self, path, descriptor):
        self._validate_finished(path, descriptor)
        self._check_start_allowed()

    def _prepare_prune_effect(self, path, descriptor):
        if self.launch_gate is not None:
            self.launch_gate.claim_prune(self.before_start)
        elif self.before_start is not None:
            self.before_start()
        return write_cleanup_receipt(path, descriptor, self._validate_finished(path, descriptor))

    def _check_capacity(self) -> None:
        if not os.path.lexists(self.runs_root):
            return
        total = 0
        count = 0
        entries = 0
        with artifact_root(self.runs_root) as root_descriptor:
            def scan(directory_path, directory_descriptor, depth, direct_children):
                nonlocal total, count, entries
                child_count = 0
                source = directory_path if os.name == "nt" else directory_descriptor
                with os.scandir(source) as children:
                    for entry in children:
                        entries += 1
                        if entries >= MAX_ARTIFACT_ENTRIES:
                            raise ValueError("verification artifact entry capacity reached; inspect incomplete artifacts")
                        child_count += 1
                        is_directory = entry.is_dir(follow_symlinks=False)
                        if is_directory:
                            if depth >= MAX_ARTIFACT_DEPTH:
                                raise ValueError("verification artifact depth limit reached; inspect incomplete artifacts")
                            child_path = os.path.join(directory_path, entry.name)
                            with _child_directory(directory_path, directory_descriptor, entry.name) as child_descriptor:
                                nested_count = scan(child_path, child_descriptor, depth + 1, False)
                            if direct_children:
                                if not RUN_ID_RE.fullmatch(entry.name) or nested_count:
                                    count += 1
                                if count >= MAX_STORED_RUNS:
                                    raise ValueError("verification artifact capacity reached; archive completed runs before starting another")
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                            if total >= MAX_STORED_BYTES:
                                raise ValueError("verification artifact capacity reached; archive completed runs before starting another")
                return child_count

            scan(self.runs_root, root_descriptor, 0, True)

    def _run_dir(self, run_id: str) -> str:
        if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{32}", run_id):
            raise KeyError("unknown verification run: " + run_id)
        run_dir = os.path.join(self.runs_root, run_id)
        try:
            metadata = self._read_metadata(os.path.join(run_dir, "run.json"))
        except FileNotFoundError:
            raise KeyError("unknown verification run: " + run_id)
        if metadata.get("owner") != RUN_OWNER or metadata.get("run_id") != run_id:
            raise KeyError("unknown verification run: " + run_id)
        return run_dir

    def _read_metadata(self, path: str) -> Dict[str, object]:
        return self._read_metadata_with_size(path)[0]

    def _read_metadata_with_size(self, path: str):
        with open_artifact(self.runs_root, path) as source:
            size = os.fstat(source.fileno()).st_size
            if size > 65536:
                raise ValueError("verification metadata exceeds limits")
            data = source.read(65537)
        if len(data) > 65536:
            raise ValueError("verification metadata exceeds limits")
        result = json.loads(data.decode("utf-8"))
        if not isinstance(result, dict):
            raise ValueError("invalid verification metadata")
        return result, len(data)

    def get_run(self, run_id: str) -> Dict[str, object]:
        self._require_local_artifacts()
        if not RUN_ID_RE.fullmatch(run_id):
            raise KeyError("unknown verification run: " + run_id)
        run_dir = os.path.join(self.runs_root, run_id)
        try:
            with artifact_reader(self.runs_root, run_dir):
                return self._get_run_snapshot(run_id)
        except FileNotFoundError:
            raise KeyError("unknown verification run: " + run_id)

    def _get_run_snapshot(self, run_id: str) -> Dict[str, object]:
        run_dir = os.path.join(self.runs_root, run_id)
        with ExitStack() as snapshot_files:
            try:
                snapshot_files.enter_context(open_artifact(self.runs_root, os.path.join(run_dir, "result.json")))
            except (FileNotFoundError, OSError, ValueError):
                pass
            snapshot_files.enter_context(open_artifact(self.runs_root, os.path.join(run_dir, "run.json")))
            return self._read_run_snapshot(run_id)

    def _read_run_snapshot(self, run_id: str) -> Dict[str, object]:
        run_dir = self._run_dir(run_id)
        result = self._read_metadata(os.path.join(run_dir, "run.json"))
        try:
            completed = self._read_metadata(os.path.join(run_dir, "result.json"))
        except FileNotFoundError:
            result["status"] = "uncompleted"
            result["diagnosis"] = "No terminal receipt: job may be active or outcome unknown. Inspect output and reconcile manually; do not automatically replay."
        except (OSError, ValueError):
            result["status"] = "uncompleted"
            result["diagnosis"] = "Terminal receipt is malformed or unreadable; outcome is unknown. Inspect output and reconcile manually; do not automatically replay."
        else:
            protected = {"owner", "run_id", "created_at", "args"}
            result.update({key: value for key, value in completed.items() if key not in protected})
            result["status"] = self._terminal_result_status(completed) or "uncompleted"
            if result["status"] == "uncompleted":
                result["diagnosis"] = "Terminal receipt does not prove completion, denial, cancellation, or spawn failure. Outcome is unknown; inspect and reconcile manually; do not automatically replay."
            elif result["status"] == "unknown":
                result["diagnosis"] = "Launch outcome is unknown. Inspect and reconcile manually; do not automatically replay."
        return result

    def list_runs(self, limit: int = 20) -> List[Dict[str, object]]:
        self._require_local_artifacts()
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("run list limit must be between 1 and 50")
        if not os.path.lexists(self.runs_root):
            return []
        try:
            root_context = _directory_fd(self.runs_root)
            with root_context as root_descriptor:
                source_path = self.runs_root if os.name == "nt" else root_descriptor
                with os.scandir(source_path) as source:
                    entries = []
                    for entry in source:
                        if len(entries) >= MAX_ARTIFACT_ENTRIES:
                            raise ValueError("verification run discovery capacity reached; inspect artifacts")
                        entries.append(entry)
                summaries = self._summarize_runs(entries, limit)
                return summaries
        except FileNotFoundError:
            return []

    def _summarize_runs(self, entries, limit):
        summaries = []
        for entry in entries:
            if not RUN_ID_RE.fullmatch(entry.name) or entry.is_symlink():
                continue
            try:
                try:
                    marker = self._read_metadata(os.path.join(self.runs_root, entry.name, "cleanup-failure.json"))
                except FileNotFoundError:
                    marker = None
                if (isinstance(marker, dict) and marker.get("owner") == RUN_OWNER
                        and marker.get("run_id") == entry.name and marker.get("status") == "cleanup_failed"):
                    state = marker
                else:
                    state = self.get_run(entry.name)
                if state.get("owner") != RUN_OWNER or state.get("run_id") != entry.name:
                    continue
                created_at = self._creation_timestamp(state.get("created_at"))
                if created_at is None:
                    continue
            except OSError:
                raise
            except (KeyError, ValueError, TypeError, OverflowError):
                continue
            summaries.append({"run_id": entry.name, "status": state.get("status", "uncompleted"), "created_at": created_at})
        summaries.sort(key=lambda item: float(item.get("created_at") or 0), reverse=True)
        return summaries[:limit]

    @staticmethod
    def _creation_timestamp(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            if not math.isfinite(value) or value < 0:
                return None
        except (TypeError, OverflowError):
            return None
        return float(value)

    def stream_lines(self, run_id: str, max_seconds: float = 300.0) -> Generator[str, None, None]:
        self._require_local_artifacts()
        if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{32}", run_id):
            raise KeyError("unknown verification run: " + run_id)
        run_dir = os.path.join(self.runs_root, run_id)
        try:
            with artifact_reader(self.runs_root, run_dir):
                self._run_dir(run_id)
                yield from self._stream_lines(run_id, max_seconds)
        except FileNotFoundError:
            raise KeyError("unknown verification run: " + run_id)
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning("Verification event stream unavailable (%s)", type(exc).__name__)
            yield "[dashboard] verification artifacts unavailable; inspect this run before retry"

    def _stream_lines(self, run_id, max_seconds):
        run_dir = self._run_dir(run_id)
        deadline = time.monotonic() + max_seconds
        initial = self._get_run_snapshot(run_id)
        completed = initial if initial["status"] != "uncompleted" else None
        try:
            source_context = open_artifact(self.runs_root, os.path.join(run_dir, "output.log"), text=True)
            source = source_context.__enter__()
        except FileNotFoundError:
            if self._get_run_snapshot(run_id)["status"] != "failed_to_start":
                raise
            source_context = io.StringIO("")
            source = source_context.__enter__()
        try:
            while time.monotonic() < deadline:
                line = source.readline(65536)
                if line:
                    yield line.rstrip("\n")
                elif completed is not None:
                    if completed["status"] == "finished":
                        yield "[dashboard] verification exited with code {}".format(completed["returncode"])
                    elif completed["status"] == "failed_to_start":
                        yield "[dashboard] verification failed to start ({})".format(completed.get("error", "unknown"))
                    elif completed["status"] == "unknown":
                        yield "[dashboard] verification launch outcome unknown; inspect this run, do not automatically replay"
                    else:
                        yield "[dashboard] verification {} before launch".format(completed["status"])
                    if completed.get("output_unavailable"):
                        yield "[dashboard] verification output unavailable; terminal exit code retained"
                    return
                else:
                    status = self._get_run_snapshot(run_id)
                    if status["status"] != "uncompleted":
                        completed = status
                    else:
                        time.sleep(0.1)
        finally:
            source_context.__exit__(None, None, None)
        yield "[dashboard] stream time limit reached; reconnect for output and completion status"

    def latest_report(self) -> Optional[Dict[str, object]]:
        self._require_local_artifacts()
        verify_root = self.runs_root
        if not os.path.lexists(verify_root):
            return None
        reports = []
        visited = [0]
        run_metadata = {}
        metadata_bytes = [0]

        def visit_entry():
            visited[0] += 1
            if visited[0] > MAX_ARTIFACT_ENTRIES:
                raise ArtifactStorageUnavailable("verification report discovery entry limit reached")

        try:
            with artifact_root(verify_root) as root_descriptor:
                source = verify_root if os.name == "nt" else root_descriptor
                with os.scandir(source) as run_entries:
                    for run_entry in run_entries:
                        visit_entry()
                        if not run_entry.is_dir(follow_symlinks=False):
                            continue
                        run_path = os.path.join(verify_root, run_entry.name)
                        if RUN_ID_RE.fullmatch(run_entry.name):
                            try:
                                metadata, metadata_size = self._read_metadata_with_size(os.path.join(run_path, "run.json"))
                                metadata_bytes[0] += metadata_size
                                if metadata_bytes[0] > MAX_REPORT_METADATA_SCAN_BYTES:
                                    raise ArtifactStorageUnavailable("verification metadata scan budget reached")
                                run_metadata[run_entry.name] = metadata
                            except FileNotFoundError:
                                continue
                            except ArtifactStorageUnavailable:
                                raise
                            except (OSError, ValueError) as exc:
                                raise ArtifactStorageUnavailable("verification run metadata unavailable") from exc
                            if (not isinstance(metadata, dict)
                                    or metadata.get("owner") != RUN_OWNER
                                    or metadata.get("run_id") != run_entry.name):
                                continue
                        try:
                            with _child_directory(verify_root, root_descriptor, run_entry.name) as run_descriptor:
                                try:
                                    info = _stat_at(run_path, run_descriptor, "report.json")
                                    if _is_plain_file(info) and info.st_nlink == 1:
                                        reports.append(os.path.join(run_path, "report.json"))
                                except FileNotFoundError:
                                    pass
                                reports_info = None
                                try:
                                    reports_info = _stat_at(run_path, run_descriptor, "reports")
                                except FileNotFoundError:
                                    pass
                                if reports_info is None or not _is_plain_file(reports_info, directory=True):
                                    continue
                                reports_path = os.path.join(run_path, "reports")
                                with _child_directory(run_path, run_descriptor, "reports") as reports_descriptor:
                                    reports_source = reports_path if os.name == "nt" else reports_descriptor
                                    with os.scandir(reports_source) as report_entries:
                                        for report_entry in report_entries:
                                            visit_entry()
                                            if not report_entry.is_dir(follow_symlinks=False):
                                                continue
                                            try:
                                                with _child_directory(reports_path, reports_descriptor, report_entry.name) as report_descriptor:
                                                    try:
                                                        report_info = _stat_at(os.path.join(reports_path, report_entry.name), report_descriptor, "report.json")
                                                    except FileNotFoundError:
                                                        continue
                                                    if _is_plain_file(report_info) and report_info.st_nlink == 1:
                                                        reports.append(os.path.join(reports_path, report_entry.name, "report.json"))
                                            except ValueError:
                                                continue
                        except ValueError:
                            continue
        except ArtifactStorageUnavailable:
            raise
        except OSError as exc:
            logging.getLogger(__name__).warning("Verification report discovery unavailable (%s)", type(exc).__name__)
            raise ArtifactStorageUnavailable("verification report discovery unavailable") from exc
        except ValueError as exc:
            logging.getLogger(__name__).warning("Verification report discovery unavailable or exceeded its entry limit")
            raise ArtifactStorageUnavailable("verification report discovery unavailable") from exc
        candidates = []
        for path in reports:
            relative = os.path.relpath(path, verify_root).split(os.sep)
            parent_name = relative[0]
            try:
                metadata = run_metadata.get(parent_name)
                if metadata is None and os.path.lexists(os.path.join(verify_root, parent_name, "run.json")):
                    metadata, metadata_size = self._read_metadata_with_size(
                        os.path.join(verify_root, parent_name, "run.json")
                    )
                    metadata_bytes[0] += metadata_size
                    if metadata_bytes[0] > MAX_REPORT_METADATA_SCAN_BYTES:
                        raise ArtifactStorageUnavailable("verification metadata scan budget reached")
                    run_metadata[parent_name] = metadata
                if metadata is not None:
                    created_at = self._creation_timestamp(metadata.get("created_at"))
                    if created_at is None:
                        continue
                else:
                    if RUN_ID_RE.fullmatch(parent_name):
                        continue
                    if re.fullmatch(r"[0-9]{13}", parent_name):
                        created_at = int(parent_name) / 1000.0
                    else:
                        created_at = time.mktime(time.strptime(parent_name, "%Y%m%d-%H%M%S"))
            except FileNotFoundError:
                if RUN_ID_RE.fullmatch(parent_name):
                    continue
                try:
                    if re.fullmatch(r"[0-9]{13}", parent_name):
                        created_at = int(parent_name) / 1000.0
                    else:
                        created_at = time.mktime(time.strptime(parent_name, "%Y%m%d-%H%M%S"))
                except (ValueError, OverflowError):
                    continue
            except OSError as exc:
                raise ArtifactStorageUnavailable("verification report metadata unavailable") from exc
            except (ValueError, KeyError, TypeError, OverflowError):
                continue
            if not math.isfinite(created_at):
                continue
            candidates.append((created_at, path))
        scanned_bytes = 0
        for _, path in sorted(candidates, reverse=True)[:MAX_REPORT_CANDIDATES]:
            try:
                with open_artifact(self.runs_root, path) as source:
                    size = os.fstat(source.fileno()).st_size
                    if size > MAX_REPORT_BYTES:
                        continue
                    if scanned_bytes + size > MAX_REPORT_SCAN_BYTES:
                        logging.getLogger(__name__).warning("Verification report scan reached its byte limit")
                        continue
                    read_limit = min(MAX_REPORT_BYTES + 1, MAX_REPORT_SCAN_BYTES - scanned_bytes)
                    data = source.read(read_limit)
                    scanned_bytes += len(data)
                if len(data) > MAX_REPORT_BYTES:
                    continue
                report = json.loads(data.decode("utf-8"))
                if isinstance(report, dict):
                    return report
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ArtifactStorageUnavailable("verification report storage unavailable") from exc
            except ValueError:
                continue
        return None
