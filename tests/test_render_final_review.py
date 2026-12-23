import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins import arteta_chat_delivery
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.response import artifacts
from plugins.arteta_agent.tools import link_analysis
from plugins.arteta_agent.tools.web import security
from plugins.arteta_reply_delivery import ReplyDeliveryResult, send_render_text_artifacts


def test_one_dns_caller_cannot_exhaust_other_callers_capacity(monkeypatch):
    release = threading.Event()
    def resolve(url, allowed_ports=None):
        if "stalled" in url:
            release.wait(2)
        return url

    monkeypatch.setattr(security, "_validate_public_http_url", resolve)
    monkeypatch.setattr(security, "DNS_LOOKUP_TIMEOUT_SECONDS", 0.01)

    async def run():
        try:
            with security.public_dns_caller("slow-user"):
                for index in range(security.MAX_CALLER_DNS_LOOKUPS):
                    with pytest.raises(ValueError, match="timed out"):
                        await security._validate_public_http_url_async("https://stalled%d.example" % index)
                with pytest.raises(ValueError, match="caller DNS"):
                    await security._validate_public_http_url_async("https://another.example")
            assert security._dns_caller_counts["slow-user"] == 2
            with security.public_dns_caller("other-user"):
                assert await security._validate_public_http_url_async("https://working.example") == "https://working.example"
            assert "other-user" not in security._dns_caller_counts
        finally:
            release.set()
            for attempt in range(200):
                if "slow-user" not in security._dns_caller_counts:
                    break
                await asyncio.sleep(0.005)
        assert "slow-user" not in security._dns_caller_counts
        assert security._dns_capacity._value == security.MAX_DNS_LOOKUPS

    asyncio.run(run())


def test_actual_executor_binds_dns_to_user_and_restores_scope():
    from plugins.arteta_agent.executor import _run_tool_handler
    from plugins.arteta_agent.registry import ToolSpec

    observed = []

    async def handler(ctx):
        observed.append(security._dns_caller.get())
        await asyncio.sleep(0)
        return "public result"

    ctx = ToolContext(None, None, "bound-user", "group")
    spec = ToolSpec("dns_scope_test", "test", {"type": "object", "properties": {}}, handler)
    result = asyncio.run(_run_tool_handler(spec, {}, ctx, None, spec.name))
    assert result.status == "ok" and observed == ["bound-user"]
    assert security._dns_caller.get() == "unbound"


@pytest.mark.parametrize("error", [OSError("private error"), asyncio.TimeoutError()])
@pytest.mark.parametrize("mixed", [False, True])
def test_link_status_uses_structured_outcomes_not_external_text(monkeypatch, error, mixed):
    async def fetch(url):
        raise error

    monkeypatch.setattr(link_analysis.web_access, "_fetch_url", fetch)
    urls = "https://files.example/valid.pdf " if mixed else ""
    ctx = ToolContext(None, None, "user", "group", raw_message=urls + "https://public.example/failing")
    result = asyncio.run(link_analysis._analyze_links_result(ctx))
    assert result.status == ("timeout" if isinstance(error, asyncio.TimeoutError) else "error")
    assert result.artifacts == []
    assert "private error" not in result.content
    if mixed:
        assert "链接 1/2" in result.content and "链接 2/2" in result.content


@pytest.mark.parametrize("enabled", [True, False])
def test_partial_main_still_attempts_independent_artifacts_under_gate(tmp_path, enabled):
    ctx = ToolContext(None, None, "user", "group")
    image = tmp_path / "image.png"
    image.write_bytes(b"image")
    text = artifacts.write_render_text_artifact(ctx, "tool text", tmp_path)
    sent = []

    async def main(record, _delivery_started):
        record("accepted main")
        return SimpleNamespace(delivery=ReplyDeliveryResult(complete=False, text_chars=13))

    async def send(value):
        sent.append(value)

    history, memory = AsyncMock(), AsyncMock()
    result = asyncio.run(arteta_chat_delivery.deliver_chat_reply(
        ctx, "accepted main", [str(image)], [text], main, send, send,
        lambda path: Path(path), lambda: enabled, history, memory,
    ))
    assert not result.complete
    assert sent == ([b"image", "tool text", "部分内容未能送达，请稍后重试或重新请求完整内容。"] if enabled else [])
    assert result.images_sent == int(enabled)
    history.assert_awaited_once()
    assert history.call_args.args[0] == "accepted main" + ("tool text" if enabled else "")
    memory.assert_awaited_once_with("accepted main")
    assert not Path(text).exists()


def test_cleanup_failure_revokes_registration_before_retry(monkeypatch, tmp_path):
    ctx = ToolContext(None, None, "user", "group")
    path = artifacts.write_render_text_artifact(ctx, "accepted", tmp_path)
    original = Path.unlink

    def unlink(candidate, *args, **kwargs):
        if str(candidate) == path:
            raise OSError("cleanup unavailable")
        return original(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    send = AsyncMock()
    first = asyncio.run(send_render_text_artifacts(send, [path], ctx))
    second = asyncio.run(send_render_text_artifacts(send, [path], ctx, notify_incomplete=False))
    assert first.complete and first.recording_failures == 1
    assert not second.complete and Path(path).exists()
    send.assert_awaited_once_with("accepted")


def test_cancelled_continuation_is_retired_without_replay(tmp_path):
    ctx = ToolContext(None, None, "user", "group")
    path = artifacts.write_render_text_artifact(ctx, "body" * 1000, tmp_path)
    sent = []

    async def send(text):
        sent.append(text)
        if len(sent) == 2:
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(send_render_text_artifacts(send, [path], ctx))
    assert len(sent) == 2
    assert not Path(path).exists()
    assert artifacts.resolve_render_text_artifact(ctx, path) is None
