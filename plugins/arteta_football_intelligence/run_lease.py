import errno
import os


class SyncRunLease(object):
    def __init__(self, db_path):
        canonical_db_path = os.path.normcase(os.path.realpath(os.path.abspath(db_path)))
        self.path = canonical_db_path + ".football-sync.lock"
        self.handle = None

    def acquire(self):
        handle = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(handle.fileno()).st_size == 0:
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                return False
            raise
        self.handle = handle
        return True

    def release(self):
        if self.handle is not None:
            self.handle.close()
            self.handle = None
