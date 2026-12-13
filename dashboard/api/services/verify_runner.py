import json
import os
import subprocess
import sys
import time


def main():
    run_dir = sys.argv[1]
    try:
        result = {"returncode": subprocess.call(sys.argv[2:], stdin=subprocess.DEVNULL, shell=False)}
    except Exception as exc:
        result = {"returncode": None, "error": type(exc).__name__}
    result["finished_at"] = time.time()
    temporary = os.path.join(run_dir, "result.tmp")
    with open(temporary, "x", encoding="utf-8") as output:
        json.dump(result, output)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, os.path.join(run_dir, "result.json"))


if __name__ == "__main__":
    main()
