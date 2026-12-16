import hashlib
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import List


ARTIFACT_MARKER_RE = re.compile(r"\[(?:RenderedImage|GeneratedImage|LinkSnapshotImage|TextArtifact):\s*[^\]]+\]")
TEXT_ARTIFACT_RE = re.compile(r"\[TextArtifact:\s*([^\]]+)\]")
LEGACY_ARTIFACT_TOOL_NAMES = {
    "render_markdown_to_image",
    "render_text_to_tactical_board",
    "generate_image",
}
MAX_RENDER_CONTINUATION_BYTES = 1024 * 1024
MAX_RENDER_CONTINUATION_STORAGE_BYTES = 8 * MAX_RENDER_CONTINUATION_BYTES
MAX_RENDER_CONTINUATION_FILES = 64
MAX_USER_RENDER_CONTINUATION_FILES = 16
MAX_USER_RENDER_CONTINUATION_STORAGE_BYTES = 2 * MAX_RENDER_CONTINUATION_BYTES
RENDER_CONTINUATION_RETENTION_SECONDS = 86400
RENDER_CONTINUATION_ACTIVE_LEASE_SECONDS = 300
_CONTINUATION_NAME = re.compile(r"(?:render_continuation_(?:[0-9a-f]{16}_)?[0-9a-f]{32}\.txt|link_snapshot_(?:[0-9a-f]{16}_)?[0-9a-f]{32}\.png\.txt)$")
_continuation_lock = threading.Lock()
_active_continuations = set()


def agent_artifact_root():
    return Path(__file__).resolve().parents[3] / "artifacts" / "agent_tools"


def ensure_private_artifact_directory(path):
    directory = Path(path)
    if directory.is_symlink() or os.path.ismount(str(directory)):
        raise OSError("artifact directory must be a local owned directory")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        os.chmod(str(directory), 0o700)
    return directory.resolve()


def create_private_artifact_file(path, mode="wb", encoding=None):
    if mode not in ("wb", "w"):
        raise ValueError("unsupported private artifact file mode")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(str(path), flags, 0o600)
    if mode == "w":
        return os.fdopen(descriptor, mode, encoding=encoding or "utf-8")
    return os.fdopen(descriptor, mode)


def validate_render_continuation(text):
    if len(text) > MAX_RENDER_CONTINUATION_BYTES:
        raise ValueError("render continuation exceeds 1 MiB; split the input and retry")
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_RENDER_CONTINUATION_BYTES:
        raise ValueError("render continuation exceeds 1 MiB; split the input and retry")
    return encoded


def continuation_owner_key(ctx):
    return hashlib.sha256(str(getattr(ctx, "user_id", "")).encode("utf-8")).hexdigest()[:16]


@contextmanager
def _continuation_storage_lock(base):
    lock_path = base.parent / (".{0}.render_continuation.lock".format(base.name))
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            if handle.seek(0, os.SEEK_END) == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            acquire = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            release = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            acquire = lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            release = lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        try:
            acquire()
        except OSError:
            raise OSError("render continuation storage busy; retry after current write") from None
        try:
            yield
        finally:
            release()


def _continuation_storage_base(path):
    folder = Path(path).resolve()
    if not folder.is_dir():
        folder = folder.parent
    return folder.parent if folder.name == "link_snapshots" else folder


def _continuation_lease_path(path):
    resolved = Path(path).resolve()
    return resolved.with_name(resolved.name + ".lease")


def _active_lease(path, now=None):
    lease = _continuation_lease_path(path)
    try:
        age = (time.time() if now is None else now) - lease.stat().st_mtime
    except FileNotFoundError:
        return False
    return age < RENDER_CONTINUATION_ACTIVE_LEASE_SECONDS


def _write_continuation_lease(path):
    if path.is_symlink():
        raise OSError("render continuation lease must not be a symlink")
    flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(str(path), flags, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as lease:
        lease.write(str(os.getpid()))


def _refresh_continuation_lease(path):
    if path.is_symlink():
        raise OSError("render continuation lease must not be a symlink")
    flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(str(path), flags)
    os.close(descriptor)
    os.utime(str(path), None)


def write_render_text_artifact(ctx, text, root, name=None):
    if ctx is None:
        raise ValueError("render continuations require a request context")
    encoded = validate_render_continuation(text)
    folder = ensure_private_artifact_directory(Path(root).absolute())
    owner = continuation_owner_key(ctx)
    name = name or "render_continuation_{0}_{1}.txt".format(owner, uuid.uuid4().hex)
    if not _CONTINUATION_NAME.fullmatch(name):
        raise ValueError("unsupported producer continuation name")
    prefix = "link_snapshot_" if name.startswith("link_snapshot_") else "render_continuation_"
    if not name.startswith(prefix + owner + "_"):
        if "_" in name[len(prefix):]:
            raise ValueError("continuation name belongs to another user")
        name = prefix + owner + "_" + name[len(prefix):]
    base = folder.parent if folder.name == "link_snapshots" else folder
    with _continuation_lock, _continuation_storage_lock(base):
        count = total = 0
        owner_count = owner_total = 0
        for directory in (base, base / "link_snapshots"):
            if directory.is_symlink() or os.path.ismount(str(directory)) or not directory.is_dir():
                continue
            trusted_directory = directory.resolve()
            for candidate in directory.glob("*.txt"):
                if not _CONTINUATION_NAME.fullmatch(candidate.name) or candidate.is_symlink() or not candidate.is_file():
                    continue
                resolved_candidate = candidate.resolve()
                resolved_candidate.relative_to(trusted_directory)
                active = (
                    str(resolved_candidate) in _active_continuations
                    or _active_lease(resolved_candidate)
                )
                try:
                    stat = candidate.stat()
                except FileNotFoundError:
                    continue
                if time.time() - stat.st_mtime >= RENDER_CONTINUATION_RETENTION_SECONDS and not active:
                    try:
                        candidate.unlink()
                    except FileNotFoundError:
                        continue
                    try:
                        _continuation_lease_path(resolved_candidate).unlink()
                    except FileNotFoundError:
                        pass
                else:
                    count += 1
                    total += stat.st_size
                    if candidate.name.startswith(("render_continuation_" + owner + "_", "link_snapshot_" + owner + "_")):
                        owner_count += 1
                        owner_total += stat.st_size
        if owner_count >= MAX_USER_RENDER_CONTINUATION_FILES or owner_total + len(encoded) > MAX_USER_RENDER_CONTINUATION_STORAGE_BYTES:
            raise OSError("user render continuation capacity reached; consume or retry after expiry")
        if count >= MAX_RENDER_CONTINUATION_FILES or total + len(encoded) > MAX_RENDER_CONTINUATION_STORAGE_BYTES:
            raise OSError("render continuation capacity reached; retry after consumption or expiry")
        path = folder / name
        created = False
        try:
            with create_private_artifact_file(path) as target:
                created = True
                target.write(encoded)
            register_render_text_artifact(ctx, path, folder)
        except BaseException:
            if created:
                path.unlink()
            raise
        ctx.extra.setdefault("managed_render_text_artifacts", {})[str(path)] = str(folder)
        return str(path)


def activate_render_text_artifact(ctx, path):
    with _continuation_lock:
        resolved = resolve_render_text_artifact(ctx, path)
        if resolved is not None:
            try:
                with _continuation_storage_lock(_continuation_storage_base(resolved)):
                    lease = _continuation_lease_path(resolved)
                    _write_continuation_lease(lease)
            except OSError:
                return None
            _active_continuations.add(str(resolved))
        return resolved


def refresh_render_text_artifact_lease(ctx, path):
    resolved = resolve_render_text_artifact(ctx, path)
    if resolved is None or str(resolved) not in _active_continuations:
        return False
    folder = ctx.extra.get("managed_render_text_artifacts", {}).get(str(resolved))
    if folder is None:
        registration = ctx.extra.get("render_text_artifacts", {}).get(str(resolved))
        if isinstance(registration, (tuple, list)) and len(registration) == 4:
            folder = registration[3]
    if folder is None:
        return False
    try:
        with _continuation_storage_lock(_continuation_storage_base(folder)):
            _refresh_continuation_lease(_continuation_lease_path(resolved))
    except OSError:
        return False
    return True


def release_render_text_artifact(ctx, path):
    with _continuation_lock:
        resolved = resolve_render_text_artifact(ctx, path)
        if resolved is None:
            return
        folder = ctx.extra.get("managed_render_text_artifacts", {}).get(str(resolved))
        registration = ctx.extra.get("render_text_artifacts", {}).get(str(resolved))
        if folder is None and isinstance(registration, (tuple, list)) and len(registration) == 4:
            folder = registration[3]
        if folder is None or not _CONTINUATION_NAME.fullmatch(resolved.name) or resolved.is_symlink():
            return
        resolved.relative_to(Path(folder).resolve())
        _revoke_render_text_artifact(ctx, resolved)
        with _continuation_storage_lock(_continuation_storage_base(folder)):
            try:
                resolved.unlink()
            except FileNotFoundError:
                pass
            try:
                _continuation_lease_path(resolved).unlink()
            except FileNotFoundError:
                pass


def _revoke_render_text_artifact(ctx, path):
    resolved = str(Path(path).resolve())
    ctx.extra.get("managed_render_text_artifacts", {}).pop(resolved, None)
    ctx.extra.get("render_text_artifacts", {}).pop(resolved, None)
    _active_continuations.discard(resolved)


def revoke_render_text_artifact(ctx, path):
    if ctx is None:
        return
    with _continuation_lock:
        _revoke_render_text_artifact(ctx, path)


def extract_artifact_markers(text: str) -> List[str]:
    markers = []
    seen = set()
    for match in ARTIFACT_MARKER_RE.finditer(str(text or "")):
        marker = match.group(0)
        if marker not in seen:
            markers.append(marker)
            seen.add(marker)
    return markers


def legacy_artifacts_for_tool(tool_name: str, content: str, ctx=None) -> List[str]:
    if tool_name == "analyze_links":
        if ctx is None:
            return []
        scope = (str(ctx.group_id), str(ctx.user_id), str(ctx.request_id))
        produced = []
        for record in ctx.extra.get("trusted_artifacts", []):
            if (record.get("group_id"), record.get("user_id"), record.get("request_id")) != scope:
                continue
            marker = record.get("marker", "")
            match = re.fullmatch(r"\[LinkSnapshotImage:\s*([^\]]+)\]", marker)
            if match and marker in content and resolve_image_artifact(ctx, match.group(1).strip()) is not None:
                produced.append(marker)
        return list(dict.fromkeys(produced))
    if tool_name not in LEGACY_ARTIFACT_TOOL_NAMES:
        return []
    return extract_artifact_markers(content)


def register_render_text_artifact(ctx, path, root):
    if ctx is None:
        raise ValueError("render text artifacts require a request context")
    resolved = Path(path).resolve()
    resolved.relative_to(Path(root).resolve())
    ctx.extra.setdefault("render_text_artifacts", {})[str(resolved)] = (
        str(ctx.group_id), str(ctx.user_id), str(ctx.request_id), str(Path(root).resolve()),
    )


def register_image_artifact(ctx, path, root, recovery_text=None, recovery_artifact=None):
    if ctx is None:
        raise ValueError("image artifacts require a request context")
    resolved = Path(path).resolve()
    resolved.relative_to(Path(root).resolve())
    if recovery_text is not None:
        validate_render_continuation(recovery_text)
        if recovery_artifact is not None and resolve_render_text_artifact(ctx, recovery_artifact) is None:
            raise ValueError("image recovery artifact is not registered in this request")
    ctx.extra.setdefault("image_artifacts", {})[str(resolved)] = (
        str(ctx.group_id), str(ctx.user_id), str(ctx.request_id), str(Path(root).resolve()),
    )
    if recovery_text is not None:
        ctx.extra.setdefault("image_recovery_artifacts", {})[str(resolved)] = (
            (str(ctx.group_id), str(ctx.user_id), str(ctx.request_id)),
            recovery_text,
            str(Path(recovery_artifact).resolve()) if recovery_artifact is not None else None,
        )


def resolve_image_artifact(ctx, path):
    if ctx is None:
        return None
    try:
        candidate = Path(path).resolve()
        registration = ctx.extra.get("image_artifacts", {}).get(str(candidate))
        scope = (str(ctx.group_id), str(ctx.user_id), str(ctx.request_id))
        if not isinstance(registration, (tuple, list)) or len(registration) != 4 or tuple(registration[:3]) != scope:
            return None
        candidate.relative_to(Path(registration[3]).resolve())
        if candidate.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"} or not candidate.is_file():
            return None
        return candidate
    except (OSError, ValueError, RuntimeError):
        return None


def resolve_image_recovery(ctx, path):
    if resolve_image_artifact(ctx, path) is None:
        return None
    try:
        candidate = Path(path).resolve()
        registration = ctx.extra.get("image_recovery_artifacts", {}).get(str(candidate))
        scope = (str(ctx.group_id), str(ctx.user_id), str(ctx.request_id))
        if not isinstance(registration, (tuple, list)) or len(registration) != 3 or registration[0] != scope:
            return None
        text, artifact = registration[1], registration[2]
        if not isinstance(text, str):
            return None
        if artifact is not None and resolve_render_text_artifact(ctx, artifact) is None:
            return None
        return text, artifact
    except (OSError, ValueError, RuntimeError):
        return None


def resolve_render_text_artifact(ctx, path):
    if ctx is None:
        return None
    try:
        candidate = Path(path).resolve()
        scope = (str(ctx.group_id), str(ctx.user_id), str(ctx.request_id))
        registration = ctx.extra.get("render_text_artifacts", {}).get(str(candidate))
        if not isinstance(registration, (tuple, list)) or tuple(registration[:3]) != scope or len(registration) < 4:
            return None
        candidate.relative_to(Path(registration[3]).resolve())
        if candidate.suffix != ".txt" or not candidate.is_file():
            return None
        return candidate
    except (OSError, ValueError, RuntimeError):
        return None


def extract_render_text_artifacts(text):
    return list(dict.fromkeys(match.group(1).strip() for match in TEXT_ARTIFACT_RE.finditer(str(text or ""))))


def strip_render_text_artifacts(text):
    return TEXT_ARTIFACT_RE.sub("", str(text or "")).strip()
