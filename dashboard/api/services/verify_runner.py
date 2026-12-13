import json
import os
import subprocess
import sys
import time


MAX_OUTPUT_BYTES = 2 * 1024 * 1024


def write_result(run_dir, result):
    result["finished_at"] = time.time()
    temporary = os.path.join(run_dir, "result.tmp")
    with open(temporary, "x", encoding="utf-8") as output:
        json.dump(result, output)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, os.path.join(run_dir, "result.json"))


def main():
    run_dir = sys.argv[1]
    try:
        process = subprocess.Popen(sys.argv[2:], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, shell=False)
    except (OSError, ValueError) as exc:
        write_result(run_dir, {"returncode": None, "error": type(exc).__name__})
        return
    try:
        remaining = MAX_OUTPUT_BYTES
        omitted = False
        with process.stdout as source:
            while True:
                chunk = source.read1(65536)
                if not chunk:
                    break
                kept = chunk[:remaining]
                sys.stdout.buffer.write(kept)
                sys.stdout.buffer.flush()
                remaining -= len(kept)
                omitted = omitted or len(kept) != len(chunk)
        if omitted:
            print("\n[dashboard] verification output truncated at byte limit", flush=True)
        result = {"returncode": process.wait(), "output_truncated": omitted}
    except Exception as exc:
        print(type(exc).__name__, file=sys.stderr)
        return
    write_result(run_dir, result)


if __name__ == "__main__":
    main()
