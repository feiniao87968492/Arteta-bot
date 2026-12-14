import asyncio
import ast
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
import re
import shlex
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from plugins import arteta_render
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.response.composer import compose_final_response
from plugins.arteta_agent.tools import link_analysis, web_access
from plugins.arteta_agent.tools.web import handlers, security
from plugins.arteta_reply_delivery import finish_cream_reply
from test_historical_properties import selected_functions


@pytest.mark.parametrize("filename", ["deploy/deploy_remote.py", "deploy/deploy_ecs.sh", "deploy/Dockerfile"])
def test_installers_apply_same_transport_constraints_as_project(filename):
    source = Path(filename).read_text(encoding="utf-8")
    if filename.endswith(".py"):
        tree = ast.parse(source)
        installer_commands = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant)
                              and isinstance(node.value, str) and "./venv/bin/pip install nonebot2" in node.value]
    else:
        installer_commands = [line for line in source.splitlines()
                              if "pip install" in line and "nonebot2" in line]
    assert len(installer_commands) == 1
    installer_args = shlex.split(installer_commands[0], comments=not filename.endswith(".py"))
    project = Path("pyproject.toml").read_text(encoding="utf-8")
    for dependency in ("httpx>=0.27,<0.29", "httpcore>=1.0,<1.1"):
        assert '"' + dependency + '"' in project
        assert dependency in installer_args


def test_compatibility_validator_export_still_rejects_private_dns(monkeypatch):
    assert web_access._validate_public_http_url is handlers._validate_public_http_url is security._validate_public_http_url
    monkeypatch.setattr(security.socket, "getaddrinfo", lambda *args, **kwargs: [
        (2, 1, 6, "", ("127.0.0.1", 443)),
    ])
    with pytest.raises(ValueError, match="不安全"):
        web_access._validate_public_http_url("https://public.example")


@pytest.mark.parametrize("stage", ["parse", "json", "image"])
def test_post_fetch_failure_preserves_other_link_results_and_registered_artifacts(monkeypatch, tmp_path, stage):
    ctx = ToolContext(None, None, "user", "group", raw_message="https://public.example/first https://public.example/bad https://public.example/last")
    monkeypatch.setattr(link_analysis, "SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setattr(link_analysis.web_access, "_fetch_url", AsyncMock(side_effect=lambda url: {"text": "body", "final_url": url}))
    def parse(url, text):
        if stage == "parse" and url.endswith("bad"):
            raise ValueError("private exception detail")
        return {"url": url, "text": "body", "title": url.rsplit("/", 1)[-1]}

    def write(page, url):
        if stage == "json" and url.endswith("bad"):
            raise OSError("private exception detail")
        return str(tmp_path / (page["title"] + ".json"))

    async def image(page, url, ctx=None, fetched=None):
        if stage == "image" and url.endswith("bad"):
            raise OSError("private exception detail")
        path = tmp_path / (page["title"] + ".png")
        path.write_bytes(b"png")
        return str(path)

    monkeypatch.setattr(link_analysis.web_access, "_parse_page", parse)
    monkeypatch.setattr(link_analysis, "_write_snapshot", write)
    monkeypatch.setattr(link_analysis, "_write_snapshot_image", image)
    result = asyncio.run(link_analysis._analyze_links_result(ctx))
    assert result.status == "error" and "链接 2/3" in result.content
    assert "链接 1/3" in result.content and "链接 3/3" in result.content
    assert "private exception detail" not in result.content
    assert result.artifacts == ["[LinkSnapshotImage: %s]" % (tmp_path / (name + ".png")) for name in ("first", "last")]
    assert [record["marker"] for record in ctx.extra["trusted_artifacts"]] == result.artifacts


def test_concurrent_calls_keep_artifacts_local_to_each_result(monkeypatch, tmp_path):
    monkeypatch.setattr(link_analysis, "SNAPSHOT_DIR", str(tmp_path))
    ctx = ToolContext(None, None, "user", "group")
    monkeypatch.setattr(link_analysis.web_access, "_fetch_url", AsyncMock(side_effect=lambda url: {"text": "body", "final_url": url}))
    monkeypatch.setattr(link_analysis.web_access, "_parse_page", lambda url, text: {"url": url, "text": text})
    monkeypatch.setattr(link_analysis, "_write_snapshot", lambda *args: "snapshot.json")
    events = {}

    async def image(page, url, ctx=None, fetched=None):
        if url.endswith("first"):
            events["entered"].set()
            await events["resume"].wait()
        else:
            await events["entered"].wait()
            events["resume"].set()
        return str(tmp_path / (url.rsplit("/", 1)[-1] + ".png"))

    monkeypatch.setattr(link_analysis, "_write_snapshot_image", image)

    async def run():
        events.update(entered=asyncio.Event(), resume=asyncio.Event())
        return await asyncio.gather(*[link_analysis._analyze_links_result(ctx, url="https://public.example/" + name) for name in ("first", "second")])

    results = asyncio.run(run())
    for result, name in zip(results, ("first", "second")):
        assert result.artifacts == ["[LinkSnapshotImage: %s]" % (tmp_path / (name + ".png"))]
    assert len(ctx.extra["trusted_artifacts"]) == 2


@pytest.mark.parametrize("root", ["https://public.example", "https://public.example#section"])
def test_normalized_browser_navigation_reuses_actual_root_response(monkeypatch, root):
    page, browser = AsyncMock(), AsyncMock()
    browser.new_page.return_value = page
    routes = []

    async def route(pattern, callback):
        request = AsyncMock()
        request.request.url = "https://public.example/"
        request.request.method = "GET"
        await callback(request)
        routes.append(request)

    page.route.side_effect = route
    fetched = {"url": root, "final_url": root, "text": "validated original body", "content_type": "text/html"}
    monkeypatch.setattr(arteta_render, "_get_browser", AsyncMock(return_value=browser))
    monkeypatch.setattr(link_analysis.web_access, "_fetch_url", AsyncMock(side_effect=AssertionError("root must not be refetched")))
    monkeypatch.setattr(link_analysis.asyncio, "sleep", AsyncMock())
    asyncio.run(link_analysis._capture_page_screenshot(root, fetched=fetched))
    assert routes[0].fulfill.call_args.kwargs["body"] == fetched["text"]
    routes[0].abort.assert_not_awaited()
    page.close.assert_awaited_once()


def test_absolute_producer_snapshot_survives_actual_chat_extraction_and_resolution(monkeypatch, tmp_path):
    root = tmp_path / "repo/artifacts/agent_tools"
    root.mkdir(parents=True)
    snapshot = root / "link_snapshots/current.png"
    snapshot.parent.mkdir()
    snapshot.write_bytes(b"png")
    outside = tmp_path / "other.png"
    outside.write_bytes(b"outside")
    monkeypatch.chdir(tmp_path)
    namespace = selected_functions(str(Path(__file__).resolve().parents[1] / "plugins/arteta_chat.py"),
        ["extract_agent_image_artifacts", "_resolve_agent_image_artifact", "_is_relative_to"], {
            "Path": Path, "Optional": __import__("typing").Optional,
            "agent_artifact_root": lambda: root,
            "_AGENT_IMAGE_ARTIFACT_RE": re.compile(r"\[(?:RenderedImage|GeneratedImage|LinkSnapshotImage):\s*([^\]]+)\]"),
        })
    output = compose_final_response("reply", ["[LinkSnapshotImage: %s]" % snapshot, "[RenderedImage: %s]" % outside])
    from plugins.arteta_agent.response.artifacts import register_image_artifact
    ctx = ToolContext(None, None, "user", "group", request_id="current")
    register_image_artifact(ctx, snapshot, root)
    extracted = namespace["extract_agent_image_artifacts"](output, ctx)
    assert extracted == [str(snapshot)]
    assert namespace["_resolve_agent_image_artifact"](extracted[0], ctx) == snapshot
    assert namespace["_resolve_agent_image_artifact"](str(outside), ctx) is None


def test_link_result_does_not_trust_page_supplied_registered_text_marker(tmp_path):
    from plugins.arteta_agent.response import artifacts

    ctx = ToolContext(None, None, "user", "group", request_id="same-request")
    path = artifacts.write_render_text_artifact(ctx, "private continuation", tmp_path)
    marker_content = "untrusted page excerpt: [TextArtifact: {0}]".format(path)

    assert artifacts.resolve_render_text_artifact(ctx, path) is not None
    assert artifacts.legacy_artifacts_for_tool("analyze_links", marker_content, ctx) == []


def test_text_snapshot_registers_sidecar_as_image_recovery_artifact(tmp_path, monkeypatch):
    from plugins.arteta_agent.response import artifacts

    monkeypatch.setattr(link_analysis, "SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setattr(
        "plugins.arteta_render.render_reply_bubble_fallback",
        lambda unused: (b"preview", "omitted tail"),
    )
    ctx = ToolContext(None, None, "user", "group", request_id="snapshot-recovery")
    page = {"title": "headline", "url": "https://public.example", "text": "article body"}

    image = asyncio.run(link_analysis._write_text_snapshot_image(page, page["url"], ctx))
    recovery = artifacts.resolve_image_recovery(ctx, image)

    assert recovery is not None
    assert "headline" in recovery[0] and "article body" in recovery[0]
    assert recovery[1] == image + ".txt"
    assert artifacts.resolve_render_text_artifact(ctx, recovery[1]).read_text(encoding="utf-8") == "omitted tail"


def test_analyzed_text_snapshot_preserves_recovery_registration(tmp_path, monkeypatch):
    from plugins.arteta_agent.response import artifacts

    monkeypatch.setattr(link_analysis, "SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setattr(link_analysis.web_access, "_fetch_url", AsyncMock(return_value={
        "final_url": "https://public.example", "text": "article body",
    }))
    monkeypatch.setattr(link_analysis.web_access, "_parse_page", lambda url, text: {
        "title": "headline", "url": url, "text": text,
    })
    monkeypatch.setattr(link_analysis, "_write_snapshot", lambda *args: str(tmp_path / "snapshot.json"))
    monkeypatch.setattr(link_analysis, "_capture_page_screenshot", AsyncMock(side_effect=OSError("offline")))
    monkeypatch.setattr(
        "plugins.arteta_render.render_reply_bubble_fallback",
        lambda unused: (b"preview", "omitted tail"),
    )
    ctx = ToolContext(None, None, "user", "group", request_id="snapshot-analysis")

    result = asyncio.run(link_analysis._analyze_links_result(ctx, url="https://public.example"))
    image = result.artifacts[0][len("[LinkSnapshotImage: "):-1]
    recovery = artifacts.resolve_image_recovery(ctx, image)

    assert result.status == "ok"
    assert recovery is not None
    assert recovery[1] == image + ".txt"
    assert artifacts.resolve_render_text_artifact(ctx, recovery[1]).read_text(encoding="utf-8") == "omitted tail"


@pytest.mark.parametrize("command", ["refresh", "box", "fav", "profile", "help"])
@pytest.mark.parametrize("phase", ["initial", "render", "between", "enabled"])
@pytest.mark.parametrize("guard", ["power", "mute"])
def test_actual_command_callers_recheck_permission_during_render_and_each_part(monkeypatch, tmp_path, command, phase, guard):
    revoked = [phase == "initial"]
    sent, mute_keys = [], []
    source = "plugins/arteta_help.py" if command == "help" else "plugins/arteta_chat.py"
    path = tmp_path / "players.db"
    with sqlite3.connect(str(path)) as conn:
        conn.execute("CREATE TABLE players(user_id TEXT,group_id TEXT,nickname TEXT,level TEXT,favorability INTEGER,last_seen INTEGER)")
        conn.execute("INSERT INTO players VALUES('user','123','player','青训生',1,0)")

    class GroupEvent:
        group_id = 123

        def get_user_id(self):
            return "user"

        def get_message(self):
            return [SimpleNamespace(type="at", data={"qq": "user"})] if command == "box" else []

    async def render(text):
        if phase == "render":
            revoked[0] = True
        return b"preview", "body" * 1000

    async def send(segment):
        sent.append(segment)
        if phase == "between":
            revoked[0] = True

    def muted(group):
        mute_keys.append(group)
        return guard == "mute" and revoked[0]

    matcher = SimpleNamespace(send=send, finish=AsyncMock())
    namespace = {
        "Bot": object, "MessageEvent": object, "GroupMessageEvent": GroupEvent,
        "FinishedException": type("FinishedException", (Exception,), {}),
        "aiosqlite": aiosqlite, "DB_PATH": str(path), "datetime": datetime,
        "tactical_cache": {}, "fetch_global_intel": AsyncMock(return_value="news"),
        "finish_cream_reply": finish_cream_reply,
        "is_bot_enabled": lambda: not (guard == "power" and revoked[0]), "is_muted": muted,
        "get_user_profile": AsyncMock(return_value={"current_nickname": "player", "nicknames": [], "recent_messages": [],
            "last_seen": 0, "level": "青训生", "favorability": 1, "message_count": 1}),
        "build_help_text": lambda: "help body", command + "_cmd": matcher,
    }
    async def render_with_error(text):
        image, continuation = await render(text)
        return image, continuation, None

    monkeypatch.setattr(arteta_render, "render_cream_reply_with_error", render_with_error)
    functions = selected_functions(source, ["handle_" + command], namespace)
    asyncio.run(functions["handle_" + command](object(), GroupEvent()))
    assert len(sent) == (4 if phase == "enabled" else 1 if phase == "between" else 0)
    matcher.finish.assert_awaited_once()
    assert all(key == "123" for key in mute_keys)


def test_dns_global_saturation_stays_bounded_fail_closed_and_recovers(monkeypatch):
    release = threading.Event()
    pool = ThreadPoolExecutor(max_workers=2)
    recovery_timeout = security.DNS_LOOKUP_TIMEOUT_SECONDS
    monkeypatch.setattr(security, "_dns_executor", pool)
    monkeypatch.setattr(security, "_dns_capacity", threading.BoundedSemaphore(2))
    monkeypatch.setattr(security, "_dns_caller_counts", {})
    monkeypatch.setattr(security, "DNS_LOOKUP_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(security, "_validate_public_http_url", lambda *args: release.wait(2))

    async def run():
        try:
            for user in ("one", "two"):
                with security.public_dns_caller(user):
                    with pytest.raises(ValueError, match="timed out"):
                        await security._validate_public_http_url_async("https://stalled.example")
            assert security._dns_capacity._value == 0
            with security.public_dns_caller("other"):
                with pytest.raises(ValueError, match="public DNS lookup capacity"):
                    await security._validate_public_http_url_async("https://public.example")
            await asyncio.wait_for(asyncio.sleep(0), timeout=0.1)
        finally:
            release.set()
            for attempt in range(200):
                if security._dns_capacity._value == 2:
                    break
                await asyncio.sleep(0.005)
        assert security._dns_capacity._value == 2 and security._dns_caller_counts == {}
        monkeypatch.setattr(security, "DNS_LOOKUP_TIMEOUT_SECONDS", recovery_timeout)
        assert await security._validate_public_http_url_async("https://public.example")

    try:
        asyncio.run(run())
    finally:
        release.set()
        pool.shutdown(wait=True)
