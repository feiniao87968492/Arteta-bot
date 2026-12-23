import json
import os
import subprocess
import sys
import time


MAX_OUTPUT_BYTES = 2 * 1024 * 1024
CHILD_STOP_TIMEOUT_SECONDS = 2


def sync_directory(path):
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_result(run_dir, result):
    result["finished_at"] = time.time()
    temporary = os.path.join(run_dir, "result.tmp")
    created = False
    try:
        with open(temporary, "x", encoding="utf-8") as output:
            created = True
            json.dump(result, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, os.path.join(run_dir, "result.json"))
        sync_directory(run_dir)
    except OSError:
        if created:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        raise


def record_result(run_dir, result):
    try:
        write_result(run_dir, result)
    except OSError as exc:
        print("[dashboard] terminal receipt unavailable ({}); outcome unknown to Dashboard; inspect output and reconcile manually, do not replay".format(type(exc).__name__), file=sys.stderr, flush=True)


def _stop_child(process):
    try:
        if process.poll() is None:
            process.terminate()
    except Exception:
        try:
            process.terminate()
        except Exception:
            pass
    try:
        return process.wait(timeout=CHILD_STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except Exception:
            pass
        try:
            return process.wait(timeout=CHILD_STOP_TIMEOUT_SECONDS)
        except Exception:
            return None
    except Exception:
        try:
            process.kill()
            return process.wait(timeout=CHILD_STOP_TIMEOUT_SECONDS)
        except Exception:
            return None


def _run_directory_fd(run_dir):
    if os.name == "nt" or not run_dir.startswith("/dev/fd/"):
        return None
    try:
        return int(run_dir.rsplit("/", 1)[1])
    except ValueError:
        return None


def main():
    run_dir = sys.argv[1]
    if os.name != "nt":
        os.umask(0o077)
    try:
        options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "shell": False}
        run_fd = _run_directory_fd(run_dir)
        if run_fd is not None:
            options["pass_fds"] = (run_fd,)
        process = subprocess.Popen(sys.argv[2:], **options)
    except (OSError, ValueError) as exc:
        record_result(run_dir, {"returncode": None, "error": type(exc).__name__})
        return
    try:
        remaining = MAX_OUTPUT_BYTES
        omitted = False
        output_unavailable = False
        with process.stdout as source:
            while True:
                chunk = source.read1(65536)
                if not chunk:
                    break
                if output_unavailable:
                    continue
                kept = chunk[:remaining]
                try:
                    sys.stdout.buffer.write(kept)
                    sys.stdout.buffer.flush()
                except OSError:
                    output_unavailable = True
                    continue
                remaining -= len(kept)
                omitted = omitted or len(kept) != len(chunk)
        if omitted and not output_unavailable:
            try:
                print("\n[dashboard] verification output truncated at byte limit", flush=True)
            except OSError:
                output_unavailable = True
        result = {"returncode": process.wait(), "output_truncated": omitted, "output_unavailable": output_unavailable}
    except Exception as exc:
        child_returncode = _stop_child(process)
        try:
            print("[dashboard] verifier output or wait failed ({}); outcome unknown".format(type(exc).__name__), file=sys.stderr, flush=True)
        except OSError:
            pass
        record_result(run_dir, {
            "returncode": None,
            "status": "unknown",
            "error": type(exc).__name__,
            "child_returncode": child_returncode,
            "output_unavailable": True,
        })
        return
    record_result(run_dir, result)


if __name__ == "__main__":
    main()
