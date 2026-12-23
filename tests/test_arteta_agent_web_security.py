import asyncio
import ast
import inspect
import socket
import threading
import time

import pytest
import httpcore

from plugins.arteta_agent.context import ToolContext


def make_context(**overrides):
    data = {
        "bot": None,
        "event": None,
        "user_id": "u1",
        "group_id": "g1",
        "nickname": "Tester",
        "raw_message": "",
        "is_group": True,
        "is_admin": False,
    }
    data.update(overrides)
    return ToolContext(**data)


class _FakeStreamResponse(object):
    def __init__(self, url, status_code=200, headers=None, body=b""):
        self.url = url
        self.status_code = status_code
        self.headers = headers or {"content-type": "text/html"}
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    @property
    def is_redirect(self):
        return self.status_code in (301, 302, 303, 307, 308)

    def raise_for_status(self):
        return None

    async def aiter_bytes(self):
        yield self._body


def _public_dns(host, port, *args, **kwargs):
    return [(
        socket.AF_INET,
        socket.SOCK_STREAM,
        6,
        "",
        ("93.184.216.34", int(port or 443)),
    )]


def test_fetch_url_rejects_dns_resolving_to_private_ip_before_request(monkeypatch):
    from plugins.arteta_agent.tools import web_access

    class Client(object):
        def stream(self, *args, **kwargs):
            raise AssertionError("unsafe DNS target must be rejected before HTTP request")

    def private_dns(host, port, *args, **kwargs):
        return [(
            socket.AF_INET,
            socket.SOCK_STREAM,
            6,
            "",
            ("127.0.0.1", int(port or 443)),
        )]

    monkeypatch.setattr(socket, "getaddrinfo", private_dns)
    from plugins.arteta_agent.tools.web import fetch
    monkeypatch.setattr(fetch, "_http_client", lambda: Client())

    with pytest.raises(ValueError) as exc:
        asyncio.run(web_access._fetch_url("https://public.example/page"))

    assert "URL 不安全" in str(exc.value)


def test_fetch_url_revalidates_each_redirect_before_request(monkeypatch):
    from plugins.arteta_agent.tools import web_access

    calls = []

    class Client(object):
        def stream(self, method, url, **kwargs):
            assert kwargs.get("follow_redirects") is False
            calls.append((url, kwargs.get("headers"), kwargs.get("extensions")))
            if len(calls) == 1:
                return _FakeStreamResponse(
                    url,
                    status_code=302,
                    headers={"location": "https://127.0.0.1/latest", "content-type": "text/html"},
                )
            raise AssertionError("private redirect target must not receive an HTTP request")

    monkeypatch.setattr(socket, "getaddrinfo", _public_dns)
    from plugins.arteta_agent.tools.web import fetch
    monkeypatch.setattr(fetch, "_http_client", lambda: Client())

    with pytest.raises(ValueError) as exc:
        asyncio.run(web_access._fetch_url("https://public.example/start"))

    assert len(calls) == 1
    assert calls[0][0] == "https://93.184.216.34/start"
    assert calls[0][1]["Host"] == "public.example"
    assert calls[0][2]["sni_hostname"] == "public.example"
    assert "URL 不安全" in str(exc.value)


def test_async_public_dns_is_bounded_off_loop_and_keeps_capacity_until_worker_finishes(monkeypatch):
    from plugins.arteta_agent.tools.web import security

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def stalled_validation(url, allowed_ports=None):
        started.set()
        release.wait(2)
        finished.set()
        return object()

    monkeypatch.setattr(security, "DNS_LOOKUP_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(security, "_validate_public_http_url", stalled_validation)

    async def run():
        with pytest.raises(ValueError, match="timed out"):
            await security._validate_public_http_url_async("https://public.example")
        assert started.is_set()
        await asyncio.wait_for(asyncio.sleep(0), timeout=0.1)
        assert security._dns_capacity._value == security.MAX_DNS_LOOKUPS - 1
        release.set()
        deadline = asyncio.get_running_loop().time() + 1
        while not finished.is_set() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.005)
        assert finished.is_set()
        deadline = asyncio.get_running_loop().time() + 1
        while (
            security._dns_capacity._value < security.MAX_DNS_LOOKUPS
            and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.005)
        assert security._dns_capacity._value == security.MAX_DNS_LOOKUPS
        assert security._dns_capacity.acquire(False)
        security._dns_capacity.release()

    asyncio.run(run())


def test_async_dns_module_avoids_post_python38_asyncio_apis():
    from pathlib import Path

    production_modules = (
        "plugins/arteta_agent/tools/web/security.py",
        "plugins/arteta_agent/tools/web/fetch.py",
        "plugins/arteta_agent/tools/document.py",
        "plugins/arteta_render.py",
        "plugins/arteta_reply_delivery.py",
        "plugins/arteta_chat_delivery.py",
    )
    forbidden = {"to_thread", "TaskGroup", "timeout", "timeout_at"}
    for filename in production_modules:
        tree = ast.parse(Path(filename).read_text(encoding="utf-8"), filename=filename, feature_version=(3, 8))
        for node in ast.walk(tree):
            assert not (
                isinstance(node, ast.Attribute)
                and node.attr in forbidden
                and isinstance(node.value, ast.Name)
                and node.value.id == "asyncio"
            ), "post-Python-3.8 asyncio API in {0}:{1}".format(filename, node.lineno)


def test_pinned_stream_forces_direct_httpx_transport_and_preserves_ipv6_origin(monkeypatch):
    from plugins.arteta_agent.tools.web import fetch
    from plugins.arteta_agent.tools.web.security import _ValidatedURL

    calls = {}

    class Response(_FakeStreamResponse):
        pass

    class Client(object):
        def stream(self, method, url, **kwargs):
            calls["request"] = (method, url, kwargs)
            return Response(url)

        async def aclose(self):
            calls["closed"] = True

    def fake_client(**kwargs):
        calls["client_options"] = kwargs
        return Client()

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:8888")
    monkeypatch.setattr(fetch.httpx, "AsyncClient", fake_client)
    validated = _ValidatedURL(
        "https://v6.example/resource", "v6.example", 443, ("2001:4860:4860::8888",),
    )

    async def run():
        async with fetch.stream_public_url(validated) as response:
            assert response.status_code == 200

    asyncio.run(run())
    method, url, options = calls["request"]
    assert calls["client_options"] == {"trust_env": False}
    assert method == "GET"
    assert url == "https://[2001:4860:4860::8888]/resource"
    assert options["headers"]["Host"] == "v6.example"
    assert options["extensions"]["sni_hostname"] == "v6.example"
    assert options["follow_redirects"] is False
    assert calls["closed"] is True


def test_web_fetch_owns_direct_client_without_closing_shared_provider_client(monkeypatch):
    from plugins.arteta_agent.providers.http_client import (
        close_shared_async_client, get_shared_async_client, set_shared_async_client_factory,
    )
    from plugins.arteta_agent.tools import web_access
    from plugins.arteta_agent.tools.web import fetch

    class Client(object):
        def __init__(self):
            self.closed = False
            self.calls = []

        def stream(self, method, url, **kwargs):
            self.calls.append((method, url, kwargs))
            return _FakeStreamResponse(url, body=b"<html>ok</html>")

        async def aclose(self):
            self.closed = True

        async def get(self, url):
            self.calls.append(("shared", url))

    shared = Client()
    direct = Client()
    set_shared_async_client_factory(lambda: shared)
    try:
        assert get_shared_async_client() is shared
        monkeypatch.setattr(fetch, "_http_client", lambda: direct)
        monkeypatch.setattr(socket, "getaddrinfo", _public_dns)
        result = asyncio.run(web_access._fetch_url("https://public.example/page"))
        assert result["text"] == "<html>ok</html>"
        assert direct.closed
        assert not shared.closed
        asyncio.run(shared.get("https://llm-provider.example/request"))
        assert shared.calls[-1][0] == "shared"
    finally:
        asyncio.run(close_shared_async_client())
        set_shared_async_client_factory(None)


def test_httpcore_connects_to_pinned_ip_and_keeps_original_tls_name_and_host():
    from plugins.arteta_agent.tools.web.fetch import stream_public_url
    from plugins.arteta_agent.tools.web.security import _ValidatedURL

    observations = {}

    class Stream(httpcore.AsyncNetworkStream):
        def __init__(self):
            self.response = (
                b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                b"Content-Type: text/plain\r\n\r\nok"
            )

        async def read(self, max_bytes, timeout=None):
            value, self.response = self.response[:max_bytes], self.response[max_bytes:]
            return value

        async def write(self, buffer, timeout=None):
            observations["request"] = observations.get("request", b"") + buffer

        async def aclose(self):
            return None

        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            observations["tls_server_hostname"] = server_hostname
            return self

    class Backend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(self, host, port, **kwargs):
            observations["connect"] = (host, port)
            return Stream()

    async def run():
        pool = httpcore.AsyncConnectionPool(network_backend=Backend())
        request = httpcore.Request(
            "GET",
            "https://[2001:4860:4860::8888]/resource",
            headers=[(b"host", b"v6.example")],
            extensions={"sni_hostname": "v6.example"},
        )
        response = await pool.handle_async_request(request)
        await response.aread()
        await pool.aclose()

    asyncio.run(run())
    assert observations["connect"] == ("2001:4860:4860::8888", 443)
    assert observations["tls_server_hostname"] == "v6.example"
    assert b"host: v6.example" in observations["request"].lower()


def test_web_search_does_not_append_grok_snapshot_marker(monkeypatch):
    from plugins.arteta_agent.tools import web_access

    async def fake_grok_search(query, max_results, freshness="recent"):
        return [{
            "title": "GrokSearch Arsenal source",
            "href": "https://www.arsenal.com/news/grok",
            "body": "Fresh result from GrokSearch.",
            "_backend": "grok",
        }]

    async def forbidden_snapshot(urls):
        raise AssertionError("safe_read search must not create snapshot artifacts")

    monkeypatch.setattr(web_access, "GROKSEARCH_API_URL", "https://grok.example")
    monkeypatch.setattr(web_access, "GROKSEARCH_API_KEY", "sk-test")
    monkeypatch.setattr(web_access, "_groksearch_search", fake_grok_search)
    monkeypatch.setattr(web_access, "_grok_source_snapshot_marker", forbidden_snapshot)

    result = asyncio.run(web_access.web_search(make_context(), query="Arsenal official news", max_results=2))

    assert result.status == "ok"
    assert "GrokSearch Arsenal source" in result.content
    assert "[LinkSnapshotImage:" not in result.content


def test_web_tool_registration_has_schema_bounds_and_explicit_parallel_metadata():
    from plugins.arteta_agent.registry import clear_registry, list_enabled_tools
    from plugins.arteta_agent.tools import register_phase2_tools

    clear_registry()
    register_phase2_tools()
    tools = {tool.name: tool for tool in list_enabled_tools()}

    for name in ("grok_search", "web_search"):
        query_schema = tools[name].parameters["properties"]["query"]
        max_results_schema = tools[name].parameters["properties"]["max_results"]
        assert tools[name].parameters["additionalProperties"] is False
        assert query_schema["minLength"] == 1
        assert query_schema["maxLength"] == 500
        assert max_results_schema["minimum"] == 1
        assert max_results_schema["maximum"] == 8
        assert tools[name].parallel_safe is True
        assert tools[name].concurrency_group == "web_http"

    fetch_url_schema = tools["web_fetch"].parameters["properties"]["url"]
    assert fetch_url_schema["minLength"] == 8
    assert fetch_url_schema["maxLength"] == 2048
    assert tools["web_fetch"].parameters["properties"]["max_chars"]["maximum"] == 4000

    claim_schema = tools["verify_recent_claim"].parameters["properties"]["claim"]
    assert claim_schema["minLength"] == 1
    assert claim_schema["maxLength"] == 1000
    assert tools["verify_recent_claim"].parameters["properties"]["max_results"]["minimum"] == 2


def test_verify_recent_claim_does_not_claim_verdict_for_single_candidate(monkeypatch):
    from plugins.arteta_agent.tools import web_access

    async def fake_search(query, max_results=5, freshness="recent", timelimit=None):
        return [{
            "title": "Arsenal update",
            "href": "https://example.com/arsenal-update",
            "body": "A candidate source mentions Arsenal.",
        }]

    async def fake_fetch(url, timeout_seconds=10.0, max_bytes=500000):
        return {
            "url": url,
            "final_url": url,
            "content_type": "text/html",
            "text": "<html><head><title>Candidate</title></head><body>Candidate source text.</body></html>",
        }

    monkeypatch.setattr(web_access, "_search_web", fake_search)
    monkeypatch.setattr(web_access, "_fetch_url", fake_fetch)

    result = asyncio.run(web_access.verify_recent_claim(make_context(), claim="Arsenal made a current announcement"))

    assert "已找到可核查来源" not in result.content
    assert "核验结论：不明确" in result.content
    assert "unclear" in result.markers


def test_claim_ranking_has_no_task_specific_entity_hardcodes():
    from plugins.arteta_agent.tools import web_access

    source = inspect.getsource(web_access._claim_result_score)

    assert "阿根廷" not in source
    assert "佛得角" not in source
    assert "cape verde" not in source.lower()
    assert "cabo verde" not in source.lower()


def test_remote_proxy_clients_do_not_follow_redirects(monkeypatch):
    from plugins.arteta_agent.tools import web_access

    calls = []

    class Response(object):
        def raise_for_status(self):
            return None

        def json(self):
            return {}

    class Client(object):
        async def post(self, url, **kwargs):
            calls.append((url, kwargs.get("follow_redirects")))
            return Response()

    monkeypatch.setattr(web_access, "_http_client", lambda: Client())
    monkeypatch.setattr(web_access, "GROKSEARCH_API_URL", "https://grok.example")
    monkeypatch.setattr(web_access, "GROKSEARCH_API_KEY", "sk-test")
    monkeypatch.setattr(web_access, "X_FETCH_API_URL", "https://bridge.example")
    monkeypatch.setattr(web_access, "X_FETCH_API_KEY", "bridge-key")

    asyncio.run(web_access._groksearch_post("web_search", {"query": "arsenal"}))
    asyncio.run(web_access._x_fetch_bridge_fetch("https://x.com/Arsenal/status/123"))

    assert calls == [
        ("https://grok.example/web_search", False),
        ("https://bridge.example/fetch", False),
    ]
