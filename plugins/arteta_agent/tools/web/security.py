"""URL and response safety helpers for Web access tools."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
import ipaddress
import re
import socket
import threading
from dataclasses import dataclass
from typing import Optional, Set, Tuple
from urllib.parse import parse_qs, urlparse


MAX_URL_CHARS = 2048
ALLOWED_FETCH_PORTS = set([80, 443])
MAX_FETCH_REDIRECTS = 5
DNS_LOOKUP_TIMEOUT_SECONDS = 3.0
MAX_DNS_LOOKUPS = 16
MAX_CALLER_DNS_LOOKUPS = 2
_dns_caller = ContextVar("public_dns_caller", default="unbound")
_dns_caller_counts = {}
_dns_caller_lock = threading.Lock()
_dns_capacity = threading.BoundedSemaphore(MAX_DNS_LOOKUPS)
_dns_executor = ThreadPoolExecutor(max_workers=MAX_DNS_LOOKUPS, thread_name_prefix="arteta-public-dns")
ALLOWED_TEXT_CONTENT_TYPES = (
    "text/html",
    "text/plain",
    "text/css",
    "application/xhtml+xml",
    "application/json",
)

SENSITIVE_REMOTE_QUERY_KEYWORDS = set([
    "access",
    "apikey",
    "auth",
    "authorization",
    "credential",
    "jwt",
    "key",
    "password",
    "secret",
    "session",
    "signature",
    "sig",
    "token",
])


@dataclass(frozen=True)
class _ValidatedURL(object):
    url: str
    hostname: str
    port: int
    resolved_ips: Tuple[str, ...]


def _parsed_port(parsed) -> Optional[int]:
    try:
        return parsed.port
    except ValueError:
        return -1


def _safe_url(url: str) -> str:
    """
    Validate a URL for public http/https fetches at the syntactic/netloc level.

    DNS-aware validation is handled by `_validate_public_http_url`.
    """
    value = str(url or "").strip()
    if not value or len(value) > MAX_URL_CHARS:
        return ""
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"}:
        return ""
    if parsed.username or parsed.password:
        return ""
    hostname = parsed.hostname or ""
    if not hostname:
        return ""
    port = _parsed_port(parsed)
    if port is not None and port not in ALLOWED_FETCH_PORTS:
        return ""
    if not parsed.netloc or _is_private_netloc(hostname):
        return ""
    return value


def _unsafe_url_message() -> str:
    return "[UnsafeURL] URL 不安全：只支持 http/https 公网链接。"


def _has_sensitive_remote_query(url: str) -> bool:
    parsed = urlparse(str(url or ""))
    if not parsed.query:
        return False
    for key in parse_qs(parsed.query, keep_blank_values=True).keys():
        normalized = re.sub(r"[^a-z0-9]+", "_", str(key or "").lower()).strip("_")
        if not normalized:
            continue
        parts = [part for part in normalized.split("_") if part]
        if any(part in SENSITIVE_REMOTE_QUERY_KEYWORDS for part in parts):
            return True
        compact = normalized.replace("_", "")
        if any(compact.endswith(keyword) for keyword in SENSITIVE_REMOTE_QUERY_KEYWORDS):
            return True
    return False


def _is_private_netloc(hostname: str) -> bool:
    host = str(hostname or "").strip().strip("[]").lower().rstrip(".")
    if not host:
        return True
    if host == "localhost" or host.endswith(".localhost"):
        return True
    if host.endswith((".local", ".internal", ".lan")):
        return True
    if "." not in host and ":" not in host:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_unspecified
        or ip.is_multicast
        or not ip.is_global
    )


def _ensure_safe_fetch_url(url: str) -> str:
    safe_url = _safe_url(url)
    if not safe_url:
        raise ValueError(_unsafe_url_message())
    return safe_url


def _resolve_public_ips(hostname: str, port: int) -> Tuple[str, ...]:
    resolved = []
    seen = set()
    try:
        infos = socket.getaddrinfo(hostname, int(port), type=socket.SOCK_STREAM)
    except Exception:
        raise ValueError(_unsafe_url_message())
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_text = str(sockaddr[0] or "").strip()
        if not ip_text or ip_text in seen:
            continue
        try:
            ip = ipaddress.ip_address(ip_text)
        except ValueError:
            raise ValueError(_unsafe_url_message())
        if not ip.is_global:
            raise ValueError(_unsafe_url_message())
        seen.add(ip_text)
        resolved.append(ip_text)
    if not resolved:
        raise ValueError(_unsafe_url_message())
    return tuple(resolved)


def _validate_public_http_url(url: str, allowed_ports: Optional[Set[int]] = None) -> _ValidatedURL:
    safe_url = _ensure_safe_fetch_url(url)
    parsed = urlparse(safe_url)
    hostname = parsed.hostname or ""
    port = _parsed_port(parsed)
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    ports = allowed_ports or ALLOWED_FETCH_PORTS
    if port not in ports:
        raise ValueError(_unsafe_url_message())
    return _ValidatedURL(
        url=safe_url,
        hostname=hostname,
        port=port,
        resolved_ips=_resolve_public_ips(hostname, port),
    )


@contextmanager
def public_dns_caller(user_id):
    token = _dns_caller.set(str(user_id or "unbound"))
    try:
        yield
    finally:
        _dns_caller.reset(token)


async def _validate_public_http_url_async(url: str, allowed_ports: Optional[Set[int]] = None) -> _ValidatedURL:
    caller = _dns_caller.get()
    with _dns_caller_lock:
        if _dns_caller_counts.get(caller, 0) >= MAX_CALLER_DNS_LOOKUPS:
            raise ValueError("[UnsafeURL] caller DNS lookup capacity reached")
        if not _dns_capacity.acquire(False):
            raise ValueError("[UnsafeURL] public DNS lookup capacity reached")
        _dns_caller_counts[caller] = _dns_caller_counts.get(caller, 0) + 1

    def release(_future=None):
        with _dns_caller_lock:
            remaining = _dns_caller_counts[caller] - 1
            if remaining:
                _dns_caller_counts[caller] = remaining
            else:
                _dns_caller_counts.pop(caller, None)
            _dns_capacity.release()

    def resolve():
        return _validate_public_http_url(url, allowed_ports)

    try:
        concurrent_future = _dns_executor.submit(resolve)
    except Exception:
        release()
        raise ValueError("[UnsafeURL] public DNS lookup unavailable")

    concurrent_future.add_done_callback(release)
    try:
        async_future = asyncio.wrap_future(concurrent_future)
        def consume_async_result(done):
            if not done.cancelled():
                done.exception()
        async_future.add_done_callback(consume_async_result)
        return await asyncio.wait_for(asyncio.shield(async_future), timeout=DNS_LOOKUP_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        concurrent_future.cancel()
        raise ValueError("[UnsafeURL] public DNS lookup timed out")
    except asyncio.CancelledError:
        concurrent_future.cancel()
        raise


def _is_allowed_text_content_type(content_type: str) -> bool:
    value = str(content_type or "").split(";", 1)[0].strip().lower()
    if not value:
        return True
    return value in ALLOWED_TEXT_CONTENT_TYPES


def _content_length_exceeds(headers, max_bytes: int) -> bool:
    try:
        value = headers.get("content-length", "")
    except Exception:
        value = ""
    if not value:
        return False
    try:
        return int(value) > int(max_bytes)
    except (TypeError, ValueError):
        return False
