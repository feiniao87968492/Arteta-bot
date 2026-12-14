import os
import json
import uuid
import hashlib
from contextlib import ExitStack, contextmanager

from plugins.arteta_agent.developer_logs import _directory_fd, _file_fd, _is_plain_file, _log_fd, _same_file, _windows_fd
from .verify_runner import sync_directory


MAX_ARTIFACT_ENTRIES = 10000
MAX_ARTIFACT_DEPTH = 64


@contextmanager
def _windows_artifact_lock(root, path, blocking):
    import ctypes
    from ctypes import wintypes

    normalized = os.path.normcase(os.path.abspath(os.path.join(root, path)))
    mutex_name = "Local\\ArtetaVerifyArtifact-" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel.CreateMutexW
    create_mutex.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    create_mutex.restype = wintypes.HANDLE
    wait_for = kernel.WaitForSingleObject
    wait_for.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    wait_for.restype = wintypes.DWORD
    release = kernel.ReleaseMutex
    release.argtypes = [wintypes.HANDLE]
    release.restype = wintypes.BOOL
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    handle = create_mutex(None, False, mutex_name)
    if not handle:
        raise OSError(ctypes.get_last_error(), "Cannot coordinate verification artifact access")
    acquired = False
    try:
        result = wait_for(handle, 0xFFFFFFFF if blocking else 0)
        if result in {0, 0x80}:
            acquired = True
        elif result == 0x102:
            raise BlockingIOError("verification artifact is being read")
        else:
            raise OSError(ctypes.get_last_error(), "Cannot coordinate verification artifact access")
        yield
    finally:
        if acquired:
            release(handle)
        close(handle)


@contextmanager
def admission_lock(root):
    if os.name == "nt":
        with _windows_artifact_lock(root, ".admission", True):
            yield
        return
    import fcntl

    root = os.path.abspath(root)
    parent = os.path.dirname(os.path.dirname(root))
    if not os.path.isdir(parent):
        raise OSError("verification admission parent is unavailable")
    name = ".arteta-verify-admission-" + hashlib.sha256(root.encode("utf-8")).hexdigest() + ".lock"
    with _directory_fd(parent) as descriptor:
        lock_fd = os.open(
            name,
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
            dir_fd=descriptor,
        )
        try:
            info = os.fstat(lock_fd)
            if not _is_plain_file(info) or info.st_nlink != 1 or not _same_file(info, _stat_at(root, descriptor, name)):
                raise ValueError("verification admission lock is not a private regular file")
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(lock_fd)


@contextmanager
def artifact_root(root, create=False):
    path = os.path.abspath(root)
    missing = []
    while True:
        try:
            os.lstat(path)
            break
        except FileNotFoundError:
            missing.append(os.path.basename(path))
            path = os.path.dirname(path)
    with ExitStack() as stack:
        descriptor = stack.enter_context(_directory_fd(path))
        if create:
            for name in reversed(missing):
                try:
                    if os.name == "nt":
                        os.mkdir(os.path.join(path, name), 0o700)
                    else:
                        os.mkdir(name, 0o700, dir_fd=descriptor)
                except FileExistsError:
                    pass
                child = stack.enter_context(_child_directory(path, descriptor, name))
                sync_directory(path)
                path = os.path.join(path, name)
                descriptor = child
        yield descriptor


@contextmanager
def create_child_directory(root, parent_descriptor, name):
    if not name or name in {".", ".."} or os.path.basename(name) != name or "/" in name or "\\" in name:
        raise ValueError("verification artifact directory name not allowed")
    target = os.path.join(root, name)
    if os.name == "nt":
        os.mkdir(target)
    else:
        os.mkdir(name, 0o700, dir_fd=parent_descriptor)
    with _child_directory(root, parent_descriptor, name) as descriptor:
        yield target, descriptor


@contextmanager
def create_artifact_file(root, directory_descriptor, name, binary=False):
    if not name or name in {".", ".."} or os.path.basename(name) != name or "/" in name or "\\" in name:
        raise ValueError("verification artifact file name not allowed")
    mode = "xb" if binary else "x"
    if os.name == "nt":
        with open(os.path.join(root, name), mode, **({} if binary else {"encoding": "utf-8"})) as output:
            yield output
        return
    descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory_descriptor)
    with os.fdopen(descriptor, "wb" if binary else "w", **({} if binary else {"encoding": "utf-8"})) as output:
        yield output


@contextmanager
def open_artifact(root, path, text=False):
    root = os.path.abspath(root)
    path = os.path.abspath(path)
    if os.path.commonpath([root, path]) != root or path == root:
        raise ValueError("verification artifact path not allowed")
    with _log_fd(os.path.dirname(path), os.path.basename(path)) as descriptor:
        with os.fdopen(os.dup(descriptor), "r" if text else "rb", **({"encoding": "utf-8", "errors": "replace"} if text else {})) as source:
            yield source


@contextmanager
def artifact_reader(root, path):
    root, path = os.path.abspath(root), os.path.abspath(path)
    if os.path.dirname(path) != root or path == root:
        raise ValueError("verification artifact path not allowed")
    if os.name == "nt":
        with ExitStack() as reader:
            with _windows_artifact_lock(root, os.path.basename(path), True):
                descriptor = reader.enter_context(_directory_fd(path))
                if not _same_file(os.fstat(descriptor), os.lstat(path)):
                    raise FileNotFoundError(path)
            yield
        return
    import fcntl

    with _directory_fd(path) as descriptor:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        if not _same_file(os.fstat(descriptor), os.lstat(path)):
            raise FileNotFoundError(path)
        yield


def read_metadata_at(path, descriptor, name):
    import json

    with _file_fd(path, descriptor, name) as source:
        chunks = []
        remaining = 65537
        while remaining:
            chunk = os.read(source, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    if len(data) > 65536:
        raise ValueError("verification metadata exceeds limits")
    value = json.loads(data.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("invalid verification metadata")
    return value


def _stat_at(path, descriptor, name):
    if os.name == "nt":
        return os.lstat(os.path.join(path, name))
    return os.stat(name, dir_fd=descriptor, follow_symlinks=False)


@contextmanager
def _child_directory(path, descriptor, name, delete_access=False):
    target = os.path.join(path, name)
    expected = _stat_at(path, descriptor, name)
    if not _is_plain_file(expected, directory=True):
        raise ValueError("verification artifact directory not allowed")
    if os.name == "nt":
        with _windows_fd(target, directory=True, delete_access=delete_access) as child:
            if not _same_file(expected, os.fstat(child)):
                raise ValueError("verification artifact directory changed")
            yield child
    else:
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
        try:
            if not _same_file(expected, os.fstat(child)):
                raise ValueError("verification artifact directory changed")
            yield child
        finally:
            os.close(child)


def _remove_empty_at(path, descriptor, name, expected):
    if not _same_file(expected, _stat_at(path, descriptor, name)):
        raise ValueError("verification artifact directory changed")
    if os.name == "nt":
        os.rmdir(os.path.join(path, name))
    else:
        os.rmdir(name, dir_fd=descriptor)


def _clear_directory(path, descriptor, metadata_only=False, delete=True):
    return _clear_directory_bounded(path, descriptor, metadata_only, delete, [0], 0)


def _clear_directory_bounded(path, descriptor, metadata_only, delete, budget, depth, validated=None):
    if depth > MAX_ARTIFACT_DEPTH:
        raise ValueError("verification artifact depth limit reached; inspect incomplete artifacts")
    if validated is None:
        names = []
        validated_by_name = None
        with os.scandir(path if os.name == "nt" else descriptor) as children:
            for entry in children:
                budget[0] += 1
                if budget[0] > MAX_ARTIFACT_ENTRIES:
                    raise ValueError("verification artifact entry capacity reached; inspect incomplete artifacts")
                names.append(entry.name)
    else:
        validated_by_name = {item[0]: item for item in validated}
        names = list(validated_by_name)
    if metadata_only and any(name not in {"run.json", "output.log"} for name in names):
        raise ValueError("incomplete verification artifact has unexpected data")
    names.sort(key=lambda name: (name in {"result.json", "run.json", "cleanup.json"}, name == "cleanup.json", name))
    snapshot = []
    for name in names:
        if validated is None:
            info = _stat_at(path, descriptor, name)
            children = None
        else:
            original = validated_by_name[name]
            info, children = original[1], original[2]
            current = _stat_at(path, descriptor, name)
            if not _same_file(info, current) or info.st_nlink != current.st_nlink:
                raise ValueError("verification artifact entry changed")
        if _is_plain_file(info, directory=True) and not metadata_only:
            if depth >= MAX_ARTIFACT_DEPTH:
                raise ValueError("verification artifact depth limit reached; inspect incomplete artifacts")
            with _child_directory(path, descriptor, name) as child:
                if validated is None:
                    children = _clear_directory_bounded(os.path.join(path, name), child, False, delete, budget, depth + 1)
                else:
                    _clear_directory_bounded(os.path.join(path, name), child, False, delete, budget, depth + 1, children)
            if delete:
                _remove_empty_at(path, descriptor, name, info)
        elif _is_plain_file(info) and info.st_nlink == 1:
            if delete:
                if os.name == "nt":
                    os.unlink(os.path.join(path, name))
                else:
                    os.unlink(name, dir_fd=descriptor)
        else:
            raise ValueError("verification artifact link or file not allowed")
        snapshot.append((name, info, children))
    return snapshot


def write_cleanup_receipt(path, descriptor, receipt):
    data = json.dumps(receipt)
    if len(data.encode("utf-8")) > 65536:
        raise ValueError("verification cleanup receipt exceeds limits")
    name = ".cleanup-" + uuid.uuid4().hex + ".tmp"
    with create_artifact_file(path, descriptor, name) as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
    if os.name == "nt":
        os.replace(os.path.join(path, name), os.path.join(path, "cleanup.json"))
    else:
        os.replace(name, "cleanup.json", src_dir_fd=descriptor, dst_dir_fd=descriptor)
        os.fsync(descriptor)
    return "cleanup.json"


def remove_artifact_tree(root, path, expected=None, metadata_only=False, validate=None, before_delete=None):
    root, path = os.path.abspath(root), os.path.abspath(path)
    if os.path.dirname(path) != root or path == root:
        raise ValueError("verification artifact path not allowed")
    name = os.path.basename(path)
    with _directory_fd(root) as parent:
        if os.name == "nt":
            with _windows_artifact_lock(root, name, False):
                with _child_directory(root, parent, name, delete_access=True) as child:
                    _remove_artifact_tree_locked(path, child, expected, metadata_only, validate, before_delete)
                    opened = os.fstat(child)
                _remove_empty_at(root, parent, name, opened)
        else:
            with _child_directory(root, parent, name) as child:
                import fcntl

                fcntl.flock(child, fcntl.LOCK_EX | fcntl.LOCK_NB)
                _remove_artifact_tree_locked(path, child, expected, metadata_only, validate, before_delete)
                _remove_empty_at(root, parent, name, os.fstat(child))


def _remove_artifact_tree_locked(path, child, expected, metadata_only, validate, before_delete):
    opened = os.fstat(child)
    if expected is not None and not _same_file(expected, opened):
        raise ValueError("verification artifact directory changed")
    if validate is not None:
        validate(path, child)
    validated = _clear_directory(path, child, metadata_only=metadata_only, delete=False)
    if before_delete is not None:
        receipt_name = before_delete(path, child)
        if receipt_name:
            info = _stat_at(path, child, receipt_name)
            if not _is_plain_file(info) or info.st_nlink != 1:
                raise ValueError("verification cleanup receipt is not a regular file")
            validated.append((receipt_name, info, None))
    _clear_directory_bounded(path, child, metadata_only, True, [0], 0, validated)
