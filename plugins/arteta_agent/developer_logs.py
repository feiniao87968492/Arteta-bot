import os
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path


MAX_LOG_TAIL_BYTES = 128 * 1024
MAX_MOUNT_INFO_BYTES = 1024 * 1024
REMOTE_FILESYSTEM_TYPES = frozenset({
    "9p", "afs", "ceph", "cifs", "davfs", "glusterfs", "lustre", "ncpfs",
    "nfs", "nfs4", "smb3", "sshfs",
})


def _is_plain_file(info, directory=False):
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    return expected(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & 0x400)


def _same_file(first, second):
    return bool(first.st_ino and second.st_ino) and (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def _mount_type_for_path(path, mountinfo):
    target = os.path.abspath(str(path))
    best_mount = ""
    best_type = None
    for line in mountinfo.splitlines():
        fields = line.split()
        try:
            separator = fields.index("-")
            mount_point = (fields[4].replace("\\040", " ").replace("\\011", "\t")
                           .replace("\\012", "\n").replace("\\134", "\\"))
            filesystem_type = fields[separator + 1].lower()
        except (IndexError, ValueError):
            continue
        mount_point = os.path.normpath(mount_point)
        try:
            within_mount = os.path.commonpath((target, mount_point)) == mount_point
        except ValueError:
            within_mount = False
        if within_mount and len(mount_point) > len(best_mount):
            best_mount = mount_point
            best_type = filesystem_type
    return best_type


def require_local_controlled_path(path):
    target = os.path.realpath(os.path.abspath(str(path)))
    if os.name == "nt":
        import ctypes

        drive, _ = os.path.splitdrive(target)
        if not drive or drive.startswith("\\\\"):
            raise ValueError("operational paths must use a local fixed drive")
        drive_type = ctypes.windll.kernel32.GetDriveTypeW(drive + "\\")
        if drive_type != 3:
            raise ValueError("operational paths must use a local fixed drive")
        return
    if not os.path.exists("/proc/self/mountinfo"):
        raise ValueError("cannot verify local operational storage")
    with open("/proc/self/mountinfo", "rb") as mount_file:
        raw = mount_file.read(MAX_MOUNT_INFO_BYTES + 1)
    if len(raw) > MAX_MOUNT_INFO_BYTES:
        raise ValueError("mount table exceeds the local-storage check limit")
    mount_type = _mount_type_for_path(target, raw.decode("utf-8", errors="replace"))
    if not mount_type:
        raise ValueError("cannot verify local operational storage")
    if mount_type in REMOTE_FILESYSTEM_TYPES or mount_type.startswith("fuse"):
        raise ValueError("operational paths must use local controlled storage")


@contextmanager
def _windows_fd(path, directory=False, delete_access=False):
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
    access = 0x80000000 | (0x00010000 if delete_access else 0)
    handle = create_file(path, access, 0x00000001 | 0x00000002, None, 3, flags, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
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
def _directory_fd(root):
    parts = Path(root).parts
    with ExitStack() as stack:
        parent = None
        current = parts[0]
        for part in parts:
            current = part if parent is None else os.path.join(current, part)
            if os.name == "nt":
                expected = os.lstat(current)
                descriptor = stack.enter_context(_windows_fd(current, directory=True))
            else:
                if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
                    raise ValueError("safe log reads unsupported")
                expected = os.stat(part, dir_fd=parent, follow_symlinks=False)
                descriptor = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                stack.callback(os.close, descriptor)
            opened = os.fstat(descriptor)
            if not _is_plain_file(expected, directory=True) or not _is_plain_file(opened, directory=True) or not _same_file(expected, opened):
                raise ValueError("log directory not allowed")
            parent = descriptor
        yield parent


@contextmanager
def _file_fd(root, root_fd, name):
    target = os.path.join(root, name)
    root_info = os.fstat(root_fd)
    if os.name == "nt":
        expected = os.lstat(target)
        if not _is_plain_file(expected):
            raise ValueError("log name not allowed")
        with _windows_fd(target) as descriptor:
            opened = os.fstat(descriptor)
            if not _is_plain_file(opened) or opened.st_nlink != 1 or not _same_file(expected, opened) or not _same_file(root_info, os.lstat(root)):
                raise ValueError("log file changed")
            yield descriptor
    else:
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


@contextmanager
def _log_fd(root, name):
    with _directory_fd(root) as root_fd:
        with _file_fd(root, root_fd, name) as descriptor:
            yield descriptor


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
        os.lseek(descriptor, offset, os.SEEK_SET)
        remaining = length - offset
        chunks = []
        while True:
            chunk = os.read(descriptor, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
            if not remaining:
                break
        data = b"".join(chunks)
    if starts_mid_line:
        data = data.partition(b"\n")[2]
    return data.decode("utf-8", errors="replace").splitlines()[-max(1, min(int(limit or 100), 500)):]


def read_controlled_file(path, max_bytes):
    absolute = os.path.abspath(str(path))
    parent, name = os.path.dirname(absolute), os.path.basename(absolute)
    if not name:
        raise ValueError("file path not allowed")
    with _log_fd(parent, name) as descriptor:
        size = os.fstat(descriptor).st_size
        if size > max_bytes:
            raise ValueError("file exceeds size limit")
        chunks = []
        remaining = max_bytes + 1
        while remaining:
            chunk = os.read(descriptor, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise ValueError("file exceeds size limit")
        return data


def controlled_file_stat(root, name):
    with _log_fd(root, name) as descriptor:
        return os.fstat(descriptor)
