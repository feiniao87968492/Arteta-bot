import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path


_LOCK = threading.RLock()
_LOCAL = threading.local()


@contextmanager
def participation_write_lock():
    if not _LOCK.acquire(timeout=1.0):
        raise OSError("participation lock unavailable")
    try:
        if getattr(_LOCAL, "held", False):
            yield
            return
        path = Path(os.environ.get("ARTETA_PARTICIPATION_LOCK_PATH") or
                    Path(__file__).resolve().parents[2] / "data" / "participation.lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+b") as stream:
            stream.seek(0, os.SEEK_END)
            if not stream.tell():
                stream.write(b"0")
                stream.flush()
            deadline = time.monotonic() + 1.0
            while True:
                try:
                    stream.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise OSError("participation lock unavailable") from None
                    time.sleep(0.01)
            _LOCAL.held = True
            try:
                yield
            finally:
                _LOCAL.held = False
                stream.seek(0)
                if os.name == "nt":
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    finally:
        _LOCK.release()
