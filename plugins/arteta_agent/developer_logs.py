import os
import stat
from contextlib import contextmanager


MAX_LOG_TAIL_BYTES = 128 * 1024


def _is_plain_file(info, directory=False):
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    return expected(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & 0x400)


def _same_file(first, second):
    return bool(first.st_ino and second.st_ino) and (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


@contextmanager
def _windows_fd(path, directory=False):
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    flags = 0x00200000 | (0x02000000 if directory else 0)
    handle = create_file(path, 0x80000000, 0x00000001 | 0x00000002, None, 3, flags, None)
    if handle == wintypes.HANDLE(-1).value:
        raise OSError(ctypes.get_last_error(), "Cannot safely open log")
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        close_handle(handle)
        raise
    try:
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def _log_fd(root, name):
    target = os.path.join(root, name)
    root_info = os.lstat(root)
    if not _is_plain_file(root_info, directory=True):
        raise ValueError("log directory not allowed")
    if os.name == "nt":
        with _windows_fd(root, directory=True) as root_fd:
            if not _same_file(root_info, os.fstat(root_fd)):
                raise ValueError("log directory changed")
            expected = os.lstat(target)
            if not _is_plain_file(expected):
                raise ValueError("log name not allowed")
            with _windows_fd(target) as descriptor:
                opened = os.fstat(descriptor)
                if not _is_plain_file(opened) or opened.st_nlink != 1 or not _same_file(expected, opened) or not _same_file(root_info, os.lstat(root)):
                    raise ValueError("log file changed")
                yield descriptor
    else:
        if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            raise ValueError("safe log reads unsupported")
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not _same_file(root_info, os.fstat(root_fd)):
                raise ValueError("log directory changed")
            expected = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
            if not _is_plain_file(expected):
                raise ValueError("log name not allowed")
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
            try:
                opened = os.fstat(descriptor)
                if not _is_plain_file(opened) or opened.st_nlink != 1 or not _same_file(expected, opened):
                    raise ValueError("log name not allowed")
                yield descriptor
            finally:
                os.close(descriptor)
        finally:
            os.close(root_fd)


def read_log_tail(logs_dir, name, limit):
    name = str(name)
    if not name or name != os.path.basename(name) or "/" in name or "\\" in name or ":" in name:
        raise ValueError("log name not allowed")
    if not name.startswith(("arteta_bot", "dashboard_audit")):
        raise ValueError("log name not allowed")
    root = os.path.abspath(str(logs_dir))
    with _log_fd(root, name) as descriptor:
        length = os.fstat(descriptor).st_size
        offset = max(0, length - MAX_LOG_TAIL_BYTES)
        os.lseek(descriptor, max(0, offset - 1), os.SEEK_SET)
        starts_mid_line = offset > 0 and os.read(descriptor, 1) != b"\n"
        data = os.read(descriptor, length - offset)
    if starts_mid_line:
        data = data.partition(b"\n")[2]
    return data.decode("utf-8", errors="replace").splitlines()[-max(1, min(int(limit or 100), 500)):]
