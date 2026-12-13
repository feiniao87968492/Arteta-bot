import asyncio
from contextlib import asynccontextmanager
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from plugins import arteta_chat_delivery, arteta_render
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.response import artifacts
from plugins.arteta_agent.tools import image, link_analysis, render, document
from plugins.arteta_agent.tools.web import fetch
from plugins.arteta_reply_delivery import ReplyDeliveryResult
from test_historical_properties import selected_functions


@pytest.mark.parametrize("payload_size", [1, 100000])
def test_snapshot_blocks_data_decoding_and_counts_data_towards_resource_limit(monkeypatch, payload_size):
    root = "https://public.example/page"
    page, browser = AsyncMock(), AsyncMock()
    browser.new_page.return_value = page
    page.screenshot.return_value = b"png"
    handlers, requests = [], []
    fetched = {"url": root, "text": '<img src="data:image/png;base64,AAAA">', "content_type": "text/html"}

    async def install(pattern, handler):
        handlers.append(handler)

    async def navigate(url, **kwargs):
        targets = [root] + ["data:image/png;base64," + "A" * payload_size] * 19 + [root + "/extra.css"]
        for target in targets:
            request = AsyncMock()
            request.request.url = target
            request.request.method = "GET"
            await handlers[0](request)
            requests.append(request)

    page.route.side_effect = install
    page.goto.side_effect = navigate
    monkeypatch.setattr(arteta_render, "_get_browser", AsyncMock(return_value=browser))
    fetch_url = AsyncMock(side_effect=AssertionError("data or over-budget URL must not be fetched"))
    monkeypatch.setattr(link_analysis.web_access, "_fetch_url", fetch_url)
    assert asyncio.run(link_analysis._capture_page_screenshot(root, fetched=fetched)) == b"png"
    requests[0].fulfill.assert_awaited_once()
    policy = requests[0].fulfill.call_args.kwargs["headers"]["Content-Security-Policy"]
    assert "default-src 'none'" in policy and "data:" not in policy
    assert "img-src http: https:" in policy and "font-src http: https:" in policy
    for request in requests[1:]:
        request.abort.assert_awaited_once()
        request.fulfill.assert_not_awaited()
    for request in requests:
        request.continue_.assert_not_awaited()
    fetch_url.assert_not_awaited()
    page.close.assert_awaited_once()


@pytest.mark.parametrize("answer,persisted", [("[red][/red]", False), ("[scale=2][/scale]", False), ("[red]visible[/red]", True)])
def test_actual_history_skip_prevents_vector_memory_without_persisted_row(tmp_path, answer, persisted):
    import sqlite3
    import time
    import aiosqlite

    path = tmp_path / "accepted-history.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE daily_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, group_id TEXT, nickname TEXT, message TEXT, timestamp INTEGER)")
        db.execute("INSERT INTO daily_messages VALUES (1,'user','group','User','question',1)")
    functions = selected_functions("plugins/arteta_chat.py", ["_strip_context_style_tags", "save_bot_reply_to_daily_messages"], {
        "aiosqlite": aiosqlite, "time": time, "re": re, "DB_PATH": str(path),
    })
    memory = AsyncMock()
    ctx = ToolContext(None, None, "user", "group")

    async def history(text, timestamp):
        return await functions["save_bot_reply_to_daily_messages"]("bot", "group", "Arteta", text, row_id=0, timestamp=timestamp)

    async def main(record, _delivery_started):
        record(answer)
        return SimpleNamespace(delivery=ReplyDeliveryResult(images_sent=1))

    result = asyncio.run(arteta_chat_delivery.deliver_chat_reply(
        ctx, answer, [], [], main, AsyncMock(), AsyncMock(), lambda path: None,
        lambda: True, history, memory,
    ))
    assert result.complete and result.images_sent == 1 and result.recording_failures == 0
    with sqlite3.connect(path) as db:
        rows = db.execute("SELECT user_id,message FROM daily_messages ORDER BY id").fetchall()
    assert rows == ([("user", "question"), ("bot", "visible")] if persisted else [("user", "question")])
    if persisted:
        memory.assert_awaited_once_with(answer)
    else:
        memory.assert_not_awaited()


def test_javascript_template_checks_skip_when_node_is_unavailable(monkeypatch):
    from test_render_review_fixes import test_template_formula_payload_is_escaped_by_executed_javascript

    monkeypatch.setattr(shutil, "which", lambda executable: None)
    with pytest.raises(pytest.skip.Exception, match="Node is optional"):
        test_actual_marked_template_escapes_raw_html_but_keeps_styles_code_table_formula(False, False)
    with pytest.raises(pytest.skip.Exception, match="Node is optional"):
        test_template_formula_payload_is_escaped_by_executed_javascript()


@pytest.mark.parametrize("producer", ["render", "screenshot", "snapshot_fallback"])
def test_all_uuid_image_writers_preserve_first_file_on_collision(tmp_path, monkeypatch, producer):
    monkeypatch.setattr(render, "ARTIFACT_DIR", str(tmp_path))
    monkeypatch.setattr(link_analysis, "SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setattr(render.uuid, "uuid4", lambda: SimpleNamespace(hex="b" * 32))
    monkeypatch.setattr(link_analysis, "_capture_page_screenshot", AsyncMock(return_value=b"first"))
    monkeypatch.setattr(arteta_render, "render_reply_bubble_fallback", lambda text: (b"first", None))
    ctx = ToolContext(None, None, "owner", "group")

    def write():
        if producer == "render":
            return render._write_artifact("render", b"first")
        if producer == "screenshot":
            return asyncio.run(link_analysis._write_snapshot_image({}, "https://public.example", ctx))
        return asyncio.run(link_analysis._write_text_snapshot_image({}, "https://public.example", ctx))

    path = Path(write())
    path.write_bytes(b"owned by first request")
    with pytest.raises(FileExistsError):
        write()
    assert path.read_bytes() == b"owned by first request"


def test_render_image_artifact_uses_private_posix_modes(tmp_path, monkeypatch):
    import os
    import stat

    if os.name == "nt":
        pytest.skip("POSIX permission bits are not enforced on Windows")
    monkeypatch.setattr(render, "ARTIFACT_DIR", str(tmp_path / "private-artifacts"))
    path = Path(render._write_artifact("render", b"png"))
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("bound", ["files", "bytes"])
def test_continuation_user_quota_survives_new_context_and_leaves_other_users_capacity(tmp_path, monkeypatch, bound):
    if bound == "files":
        monkeypatch.setattr(artifacts, "MAX_USER_RENDER_CONTINUATION_FILES", 2)
    else:
        monkeypatch.setattr(artifacts, "MAX_USER_RENDER_CONTINUATION_STORAGE_BYTES", 8)
    owner = ToolContext(None, None, "owner", "first", request_id="first")
    first = artifacts.write_render_text_artifact(owner, "four", tmp_path)
    second = artifacts.write_render_text_artifact(owner, "four", tmp_path / "link_snapshots")
    repeated = ToolContext(None, None, "owner", "another-group", request_id="new")
    with pytest.raises(OSError, match="user render continuation capacity"):
        artifacts.write_render_text_artifact(repeated, "next", tmp_path)
    other = ToolContext(None, None, "another-user", "first", request_id="new")
    path = artifacts.write_render_text_artifact(other, "next", tmp_path)
    assert artifacts.resolve_render_text_artifact(other, path).read_text() == "next"
    assert Path(first).read_text() == Path(second).read_text() == "four"
    artifacts.release_render_text_artifact(owner, first)
    replacement = artifacts.write_render_text_artifact(repeated, "next", tmp_path)
    assert artifacts.resolve_render_text_artifact(repeated, replacement) is not None


@pytest.mark.parametrize("image_send", [False, True])
@pytest.mark.parametrize("accepted", [False, True])
def test_completed_sender_then_cancel_records_only_known_accepted_reply(image_send, accepted):
    from plugins.arteta_reply_delivery import send_reply_parts

    saved, memories, attempts = [], [], []
    ctx = ToolContext(None, None, "owner", "group")
    body = "actually accepted full answer"

    async def history(text, timestamp):
        saved.append(text)
        return 1

    async def memory(text):
        memories.append(text)

    async def main(record, _delivery_started):
        parent = asyncio.current_task()

        async def send(payload):
            attempts.append(payload)
            parent.cancel()
            return None if accepted else False

        result = await send_reply_parts(send, send, image_bytes=b"png" if image_send else None,
                                        continuation=None if image_send else body,
                                        on_image_sent=lambda: record(body), on_text_sent=record)
        return SimpleNamespace(delivery=result)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(arteta_chat_delivery.deliver_chat_reply(
            ctx, body, [], [], main, AsyncMock(), AsyncMock(), lambda path: None,
            lambda: True, history, memory,
        ))
    assert attempts == ([b"png"] if image_send else [body])
    assert saved == memories == ([body] if accepted else [])


@pytest.mark.parametrize("command", ["help", "refresh", "profile"])
def test_actual_private_command_adapters_use_distinct_user_delivery_keys(command, monkeypatch):
    from plugins.arteta_reply_delivery import command_delivery_key, finish_cream_reply

    entered, release = {}, {}
    messages, keys = [], []

    matcher = SimpleNamespace(finish=AsyncMock())

    async def finish(selected, text, **kwargs):
        keys.append(kwargs["group_id"])
        user = kwargs["group_id"].split(":", 1)[1]

        async def send(payload):
            messages.append(user)
            entered[user].set()
            await release[user].wait()

        return await finish_cream_reply(SimpleNamespace(send=send, finish=selected.finish), text, **kwargs)

    async def render_with_error(text):
        return b"png", None, None

    monkeypatch.setattr(arteta_render, "render_cream_reply_with_error", render_with_error)
    shared = {"Bot": object, "MessageEvent": object, "finish_cream_reply": finish,
              "is_bot_enabled": lambda: True, "is_muted": lambda group: False}
    if command == "help":
        shared.update(help_cmd=matcher, build_help_text=lambda: "help")
        namespace = selected_functions("plugins/arteta_help.py", ["handle_help"], shared)
        handler = namespace["handle_help"]
    elif command == "refresh":
        shared.update(refresh_cmd=matcher, tactical_cache={}, fetch_global_intel=AsyncMock(return_value="news"))
        namespace = selected_functions("plugins/arteta_chat.py", ["handle_refresh"], shared)
        handler = namespace["handle_refresh"]
    else:
        profile = {
            "current_nickname": "player", "level": "academy", "favorability": 1,
            "last_seen": 0, "message_count": 0, "nicknames": [],
            "recent_messages": [], "personality_profile": {},
        }

        async def get_user_profile(_target_id, _group_id):
            return profile

        shared.update(
            profile_cmd=matcher, get_user_profile=get_user_profile,
            MessageEvent=object, GroupMessageEvent=type("GroupMessageEvent", (), {}),
            datetime=SimpleNamespace(fromtimestamp=lambda _value: None),
            command_delivery_key=command_delivery_key,
        )
        namespace = selected_functions("plugins/arteta_chat.py", ["handle_profile"], shared)
        handler = namespace["handle_profile"]

    async def run():
        for name in ("one", "two"):
            entered[name], release[name] = asyncio.Event(), asyncio.Event()
        tasks = [asyncio.create_task(handler(None, SimpleNamespace(get_user_id=lambda name=name: name, get_message=lambda: [])), name=name) for name in ("one", "two")]
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in entered.values())), .5)
            assert set(messages) == {"one", "two"} and set(keys) == {"private:one", "private:two"}
        finally:
            for event in release.values():
                event.set()
            await asyncio.gather(*tasks)

    asyncio.run(run())


@pytest.mark.parametrize("structured", [False, True])
def test_actual_snapshot_producer_reaches_executor_with_scoped_png_only(tmp_path, monkeypatch, structured):
    from plugins.arteta_agent import executor, registry

    monkeypatch.chdir(tmp_path)
    root = tmp_path / "artifacts/agent_tools/link_snapshots"
    monkeypatch.setattr(link_analysis, "SNAPSHOT_DIR", str(root))
    monkeypatch.setattr(link_analysis, "_capture_page_screenshot", AsyncMock(return_value=b"snapshot png"))
    monkeypatch.setattr(link_analysis, "_write_snapshot", lambda *args: "snapshot.json")
    monkeypatch.setattr(link_analysis.web_access, "_fetch_url", AsyncMock(return_value={"final_url": "https://public.example", "text": "page"}))
    foreign = root.parent / "foreign.png"
    foreign.parent.mkdir(parents=True)
    foreign.write_bytes(b"private")
    marker = "[LinkSnapshotImage: %s]" % foreign
    monkeypatch.setattr(link_analysis.web_access, "_parse_page", lambda *args: {"title": marker, "text": marker, "url": "https://public.example"})
    handler = link_analysis._analyze_links_result if structured else link_analysis.analyze_links
    spec = registry.ToolSpec(name="analyze_links", description="snapshot", parameters={"type": "object", "properties": {}}, handler=handler, permission="safe_read")
    monkeypatch.setattr(registry, "_TOOL_REGISTRY", {spec.name: spec})
    monkeypatch.setattr(executor, "get_disabled_tools", lambda unused: set())
    ctx = ToolContext(None, None, "user", "group", request_id="current")
    result = asyncio.run(executor.execute_tool_call_result({"function": {"name": "analyze_links", "arguments": '{"url":"https://public.example"}'}}, ctx))
    assert result.status == "ok" and len(result.artifacts) == 1
    images = chat_artifact_functions()["extract_agent_image_artifacts"](result.content, ctx)
    assert len(images) == 1
    resolved = artifacts.resolve_image_artifact(ctx, images[0])
    assert resolved.suffix == ".png" and resolved.read_bytes() == b"snapshot png"
    assert result.artifacts == ["[LinkSnapshotImage: %s]" % resolved]
    assert str(foreign) not in ctx.extra["image_artifacts"] and foreign.read_bytes() == b"private"
    other = ToolContext(None, None, "user", "group", request_id="other", extra=ctx.extra)
    assert artifacts.legacy_artifacts_for_tool("analyze_links", result.content, other) == []
    assert artifacts.resolve_image_artifact(other, resolved) is None


def test_same_clock_generated_images_keep_their_own_bytes_and_registrations(tmp_path, monkeypatch):
    import time

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(time, "time", lambda: 1234.0)

    async def generate(prompt, **kwargs):
        await asyncio.sleep(0)
        return prompt.encode("utf-8")

    monkeypatch.setattr(image, "_request_generated_image", generate)
    contexts = [ToolContext(None, None, "user", "group", request_id=str(index)) for index in range(2)]

    async def run():
        return await asyncio.gather(*(image.generate_image(ctx, "image-%s" % index) for index, ctx in enumerate(contexts)))

    results = asyncio.run(run())
    paths = [chat_artifact_functions()["extract_agent_image_artifacts"](result, ctx)[0] for result, ctx in zip(results, contexts)]
    assert paths[0] != paths[1]
    for index, (path, ctx) in enumerate(zip(paths, contexts)):
        assert artifacts.resolve_image_artifact(ctx, path).read_bytes() == ("image-%s" % index).encode("utf-8")
        assert artifacts.resolve_image_artifact(contexts[1 - index], path) is None


def test_generated_image_creation_is_exclusive(tmp_path, monkeypatch):
    monkeypatch.setattr(image, "ARTIFACT_DIR", str(tmp_path))
    monkeypatch.setattr(image.uuid, "uuid4", lambda: SimpleNamespace(hex="fixed"))
    path = image._write_image(b"first")
    with pytest.raises(FileExistsError):
        image._write_image(b"second")
    assert Path(path).read_bytes() == b"first"


@pytest.mark.parametrize("outcome", ["timeout", "cancel"])
def test_abandoned_actual_tactical_worker_retires_png_and_continuation(tmp_path, monkeypatch, outcome):
    from plugins.arteta_agent import executor, registry

    monkeypatch.chdir(tmp_path)
    entered, release, wrote = threading.Event(), threading.Event(), threading.Event()
    root = tmp_path / "artifacts/agent_tools"
    worker_contexts = []
    original = render._artifact_result

    def fallback(body):
        entered.set()
        assert release.wait(3)
        return b"png", body

    def record(ctx, path, continuation, recovery_text):
        result = original(ctx, path, continuation, recovery_text)
        worker_contexts.append(ctx)
        wrote.set()
        return result

    monkeypatch.setattr(render, "_get_arteta_render", lambda: SimpleNamespace(render_reply_bubble_fallback=fallback))
    monkeypatch.setattr(render, "_artifact_result", record)
    spec = registry.ToolSpec(name="render_text_to_tactical_board", description="tactical", parameters={"type": "object", "properties": {}}, handler=render._render_text_to_tactical_board_async, permission="safe_write", timeout_seconds=.05 if outcome == "timeout" else 3)
    monkeypatch.setattr(registry, "_TOOL_REGISTRY", {spec.name: spec})
    monkeypatch.setattr(executor, "get_disabled_tools", lambda unused: set())
    ctx = ToolContext(None, None, "user", "group", request_id="abandoned")

    async def run():
        task = asyncio.create_task(executor.execute_tool_call_result({"function": {"name": spec.name, "arguments": '{"text":"full continuation"}'}}, ctx))
        try:
            for unused in range(200):
                if entered.is_set():
                    break
                await asyncio.sleep(.005)
            assert entered.is_set()
            if outcome == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                result = await task
                assert result.status == "timeout" and not result.artifacts
            assert not ctx.extra.get("image_artifacts") and not ctx.extra.get("render_text_artifacts")
        finally:
            release.set()
        for unused in range(200):
            if wrote.is_set() and not list(root.glob("*")):
                break
            await asyncio.sleep(.005)
        assert wrote.is_set() and not list(root.glob("*"))
        assert not ctx.extra.get("image_artifacts") and not ctx.extra.get("managed_render_text_artifacts")
        assert worker_contexts and not worker_contexts[0].extra.get("managed_render_text_artifacts")

    asyncio.run(run())


@pytest.mark.parametrize("rate_limited", [False, True])
def test_rejected_image_keeps_definite_failure_with_successful_text_recovery(rate_limited):
    from plugins.arteta_reply_delivery import ReplyRateLimited, ReplyRejected, send_reply_parts

    rejection = ReplyRateLimited("definitely rejected") if rate_limited else ReplyRejected("definitely rejected")
    attempts, accepted = [], []

    async def reject(payload):
        attempts.append(payload)
        raise rejection

    async def text(payload):
        accepted.append(payload)

    result = asyncio.run(send_reply_parts(reject, text, b"png", image_recovery_text="original report", sleep=AsyncMock()))
    assert result.error is rejection and not result.complete and result.images_sent == 0
    assert accepted == ["original report"] and result.text_chars == len("original report")
    assert len(attempts) == (3 if rate_limited else 1)


def chat_artifact_functions():
    return selected_functions("plugins/arteta_chat.py", [
        "extract_agent_image_artifacts", "_resolve_agent_image_artifact", "_is_relative_to",
    ], {"Path": Path, "Optional": __import__("typing").Optional,
        "agent_artifact_root": artifacts.agent_artifact_root,
        "_AGENT_IMAGE_ARTIFACT_RE": re.compile(r"\[(?:RenderedImage|GeneratedImage|LinkSnapshotImage):\s*([^\]]+)\]")})


@pytest.mark.parametrize("field,value", [("group_id", "other"), ("user_id", "other"), ("request_id", "other")])
def test_image_markers_need_actual_producer_registration_in_same_scope(tmp_path, monkeypatch, field, value):
    monkeypatch.chdir(tmp_path)
    ctx = ToolContext(None, None, "user", "group", request_id="request")
    monkeypatch.setattr(image, "_request_generated_image", AsyncMock(return_value=b"png"))
    marker = asyncio.run(image.generate_image(ctx, "draw"))
    chat = chat_artifact_functions()
    paths = chat["extract_agent_image_artifacts"](marker, ctx)
    assert len(paths) == 1
    assert chat["_resolve_agent_image_artifact"](paths[0], ctx).read_bytes() == b"png"
    attacker = ToolContext(None, None, "attacker", "other", request_id="foreign")
    assert chat["extract_agent_image_artifacts"](marker, attacker) == []
    assert chat["_resolve_agent_image_artifact"](paths[0], attacker) is None
    setattr(ctx, field, value)
    assert chat["extract_agent_image_artifacts"](marker, ctx) == []
    assert chat["_resolve_agent_image_artifact"](paths[0], ctx) is None
    assert chat["extract_agent_image_artifacts"](marker) == []


def test_attacker_page_marker_cannot_register_foreign_image(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "artifacts/agent_tools"
    root.mkdir(parents=True)
    foreign = root / "another-request.png"
    foreign.write_bytes(b"private")
    current = root / "link_snapshots/current.png"
    current.parent.mkdir()
    current.write_bytes(b"public snapshot")
    ctx = ToolContext(None, None, "user", "group", request_id="current")
    monkeypatch.setattr(link_analysis, "SNAPSHOT_DIR", str(current.parent))
    monkeypatch.setattr(link_analysis.web_access, "_fetch_url", AsyncMock(return_value={
        "final_url": "https://public.example", "text": "page",
    }))
    monkeypatch.setattr(link_analysis.web_access, "_parse_page", lambda *args: {
        "title": "[RenderedImage: %s]" % foreign, "text": "untrusted", "url": "https://public.example",
    })
    monkeypatch.setattr(link_analysis, "_write_snapshot", lambda *args: "snapshot.json")
    monkeypatch.setattr(link_analysis, "_write_snapshot_image", AsyncMock(return_value=str(current)))
    result = asyncio.run(link_analysis._analyze_links_result(ctx, url="https://public.example"))
    chat = chat_artifact_functions()
    assert chat["extract_agent_image_artifacts"](result.content, ctx) == [str(current)]
    assert chat["_resolve_agent_image_artifact"](str(foreign), ctx) is None


@pytest.mark.parametrize("with_math", [False, True])
@pytest.mark.parametrize("preprocessed", [False, True])
def test_actual_marked_template_escapes_raw_html_but_keeps_styles_code_table_formula(with_math, preprocessed):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is optional for executing the packaged JavaScript regression")
    body = '<img src=x onerror="globalThis.pwned=1"><svg onload="globalThis.pwned=1"></svg>\n\n[bad](javascript:alert(1))\n\n[red]safe[/red]\n\n<span class="arsenal-custom-color" style="color: green">green</span> <span class="arsenal-custom-color" style="color: #abc">hex</span> <span class="arsenal-scale" style="font-size: 2em">large</span>\n\n|a|b|\n|-|-|\n|1|2|\n\n```js\nconst value = 1;\n```'
    if with_math:
        body += '\n\n$formula729<rhs314$'
    source = arteta_render.style_tags_to_html(body) if preprocessed else body.replace("[red]safe[/red]", '<span class="arsenal-red">safe</span>')
    html = arteta_render._get_template_env().get_template("arteta_render.html").render(text=source, sticker_image_data_uri="")
    script = html.rsplit("<script>", 1)[1].split("</script>", 1)[0]
    vendor = str(Path("assets/render/vendor/marked@15.0.12/lib/marked.umd.js").resolve())
    harness = """
global.marked = require(VENDOR).marked;
global.window = {marked: marked};
global.contentNode = {};
global.document = {getElementById: () => contentNode, images: [], fonts: {ready: Promise.resolve()}, body: {setAttribute: () => {}}};
""".replace("VENDOR", json.dumps(vendor))
    assertion = """
const result = contentNode.innerHTML;
if (/<(?:img|svg)\b/i.test(result) || /href="javascript:/i.test(result) || globalThis.pwned) throw Error(result);
for (const expected of ['arsenal-red','style="color: green"','style="color: #abc"','style="font-size: 2em"','<table>','<code class="language-js">']) if (!result.includes(expected)) throw Error(result);
if (result.includes(FORMULA_HTML) !== WITH_MATH) throw Error(result);
""".replace("WITH_MATH", json.dumps(with_math)).replace(
        "FORMULA_HTML", json.dumps("$formula729&lt;rhs314$"))
    subprocess.run([node, "-e", harness + script + assertion], check=True, capture_output=True)


@pytest.mark.parametrize("accepted", [0, 4, 100])
def test_visible_trace_history_is_distinct_from_accepted_memory(accepted):
    ctx = ToolContext(None, None, "user", "group")
    answer = "body"
    visible = answer + "\ntrace actual tools"
    history, memory = AsyncMock(), AsyncMock()

    async def main(record, _delivery_started):
        record(visible[:accepted])
        return SimpleNamespace(delivery=ReplyDeliveryResult(complete=True))

    result = asyncio.run(arteta_chat_delivery.deliver_chat_reply(
        ctx, answer, [], [], main, AsyncMock(), AsyncMock(), lambda path: None,
        lambda: True, history, memory, visible_answer=visible,
    ))
    assert result.complete
    if accepted:
        assert history.call_args.args[0] == visible[:accepted]
        memory.assert_awaited_once_with(answer[:accepted])
    else:
        history.assert_not_awaited()
        memory.assert_not_awaited()


def test_actual_chat_caller_records_visible_trace_without_storing_trace_in_memory(tmp_path, monkeypatch):
    from test_chat_historical_properties import run_delayed_chat_case

    result = run_delayed_chat_case(tmp_path, monkeypatch, main_body="accepted body", artifact_body="", trace_text="\nvisible trace")
    assert result["saved"] == ["accepted body\nvisible trace"]
    assert result["memories"] == ["accepted body"]


def test_actual_manual_daily_notice_stays_before_concurrent_group_reply(tmp_path):
    from datetime import date, datetime
    import logging
    import sqlite3
    import time
    import aiosqlite
    from nonebot.adapters.onebot.v11 import MessageSegment
    from plugins.arteta_reply_delivery import reply_delivery_scope, report_incomplete_delivery

    class FrozenDate(date):
        @classmethod
        def today(cls):
            return cls(2025, 1, 15)

    sent = []
    events = {}
    async def partial(sender, text, **kwargs):
        sent.append("accepted summary")
        events["partial"].set()
        await asyncio.sleep(0)
        return ReplyDeliveryResult(complete=False, images_sent=1)

    async def notice(sender, delivery, can_send=None):
        events["notice"].set()
        await events["continue"].wait()
        return await report_incomplete_delivery(sender, delivery, can_send)

    async def send(name, **kwargs):
        sent.append(kwargs["message"].data["text"])

    path = tmp_path / "daily.db"
    namespace = selected_functions("plugins/arteta_daily.py", ["init_db", "_fetch_human_summary_messages", "handle_manual_summary"], {
        "aiosqlite": aiosqlite, "sqlite3": sqlite3, "DB_PATH": str(path), "date": FrozenDate, "datetime": datetime,
        "ADMIN_QQ": "admin", "Bot": object, "GroupMessageEvent": object,
        "nonebot": SimpleNamespace(get_bots=lambda: {
            "first": SimpleNamespace(self_id="bot-1"),
            "second": SimpleNamespace(self_id="bot-2"),
        }),
        "manual_cmd": SimpleNamespace(finish=AsyncMock()), "generate_summary": AsyncMock(return_value="full report body"),
        "send_cream_reply": partial, "report_incomplete_delivery": notice,
        "is_bot_enabled": lambda: True, "is_muted": lambda group: False,
        "MessageSegment": MessageSegment, "logger": logging.getLogger("manual-notice"),
    })
    namespace["init_db"]()
    with sqlite3.connect(path) as db:
        timestamp = int(datetime(2025, 1, 15, 12).timestamp())
        db.executemany(
            "INSERT INTO daily_messages(user_id,group_id,nickname,message,timestamp) VALUES(?,?,?,?,?)",
            [
                ("u", "1", "p", "human message", timestamp),
                ("bot-1", "1", "Arteta", "invoking bot reply", timestamp),
                ("bot-2", "1", "Other", "other bot reply", timestamp),
            ],
        )

    async def run():
        events.update(partial=asyncio.Event(), notice=asyncio.Event(), continuing=asyncio.Event())
        events["continue"] = events["continuing"]
        manual = asyncio.create_task(namespace["handle_manual_summary"](SimpleNamespace(call_api=send), SimpleNamespace(group_id=1, get_user_id=lambda: "admin")))
        await events["notice"].wait()
        async def other():
            async with reply_delivery_scope("1"):
                sent.append("other reply")
        concurrent = asyncio.create_task(other())
        await asyncio.sleep(0)
        assert sent == ["accepted summary"] and not concurrent.done()
        events["continue"].set()
        await asyncio.gather(manual, concurrent)
    asyncio.run(run())
    assert sent == ["accepted summary", "部分内容未能送达，请稍后重试或重新请求完整内容。", "other reply"]
    assert "full report body" not in "".join(sent)
    namespace["generate_summary"].assert_awaited_once_with([("p", "human message", timestamp)])


def test_registered_tactical_tool_runs_pil_offloop_and_registers_current_image(tmp_path, monkeypatch):
    from plugins.arteta_agent import registry
    from plugins.arteta_agent.executor import execute_tool_call_result

    entered, release = threading.Event(), threading.Event()
    worker = []
    def fallback(body):
        worker.append(threading.get_ident())
        entered.set()
        release.wait(2)
        return b"png", None
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(render, "_get_arteta_render", lambda: SimpleNamespace(render_reply_bubble_fallback=fallback))
    registry.clear_registry()
    render.register_tools()
    ctx = ToolContext(None, None, "user", "group", request_id="current")

    async def run():
        task = asyncio.create_task(execute_tool_call_result({"function": {"name": "render_text_to_tactical_board", "arguments": json.dumps({"text": "near limit" * 1000})}}, ctx))
        try:
            for _ in range(200):
                if entered.is_set():
                    break
                await asyncio.sleep(.005)
            assert entered.is_set() and not task.done()
            assert worker == [worker[0]] and worker[0] != threading.get_ident()
        finally:
            release.set()
        return await task
    result = asyncio.run(run())
    assert result.status == "ok"
    assert len(chat_artifact_functions()["extract_agent_image_artifacts"](result.content, ctx)) == 1


@pytest.mark.parametrize("with_continuation", [False, True])
def test_agent_render_image_rejection_recovers_source_once_without_duplicate_sidecar(monkeypatch, tmp_path, with_continuation):
    from plugins.arteta_agent.response import artifacts
    from plugins.arteta_chat_delivery import deliver_chat_reply
    from plugins.arteta_reply_delivery import ReplyRejected, iter_reply_text_chunks

    monkeypatch.setattr(render, "ARTIFACT_DIR", str(tmp_path))
    ctx = ToolContext(None, None, "user", "group", request_id="render-request")
    source = "complete rendered source\n" * 99 + "complete rendered source"

    async def render_source(body):
        return b"png", body if with_continuation else None

    monkeypatch.setattr(render, "_get_arteta_render", lambda: SimpleNamespace(render_cream_reply=render_source))
    tool_result = asyncio.run(render.render_markdown_to_image(ctx, source))
    image_path = re.search(r"\[RenderedImage: (.+?)\]", tool_result).group(1)
    text_match = re.search(r"\[TextArtifact: (.+?)\]", tool_result)
    text_path = text_match.group(1) if text_match else None
    sent = []
    saved = []
    attempts = []

    async def send_image(_payload):
        attempts.append("image")
        raise ReplyRejected("image definitely rejected")

    async def send_text(text):
        sent.append(text)

    async def send_main(_record, _started):
        return SimpleNamespace(delivery=ReplyDeliveryResult())

    async def record_history(text, _timestamp):
        saved.append(text)
        return 1

    result = asyncio.run(deliver_chat_reply(
        ctx, "render tool response", [image_path], [text_path] if text_path else [], send_main,
        send_image, send_text, lambda path: artifacts.resolve_image_artifact(ctx, path),
        lambda: True, record_history, AsyncMock(),
    ))

    chunk_count = len(list(iter_reply_text_chunks(source)))
    assert not result.complete and isinstance(result.error, ReplyRejected)
    assert attempts == ["image"]
    assert "".join(sent[:chunk_count]) == source
    assert len(sent) == chunk_count + 1
    assert saved == [source]
    if text_path:
        assert artifacts.resolve_render_text_artifact(ctx, text_path) is None


def test_abandoned_tactical_image_cleanup_continues_after_sidecar_release_failure(monkeypatch, tmp_path):
    entered, release, written = threading.Event(), threading.Event(), threading.Event()
    worker_contexts = []
    original = render._artifact_result

    def fallback(body):
        entered.set()
        assert release.wait(2)
        return b"png", body

    def record(ctx, path, continuation, recovery_text):
        result = original(ctx, path, continuation, recovery_text)
        worker_contexts.append(ctx)
        written.set()
        return result

    def fail_sidecar_release(_ctx, _path):
        raise OSError("sidecar cleanup unavailable")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(render, "_get_arteta_render", lambda: SimpleNamespace(render_reply_bubble_fallback=fallback))
    monkeypatch.setattr(render, "_artifact_result", record)
    monkeypatch.setattr(render, "release_render_text_artifact", fail_sidecar_release)
    ctx = ToolContext(None, None, "user", "group", request_id="cancelled")

    async def exercise():
        task = asyncio.create_task(render._render_text_to_tactical_board_async(ctx, "abandoned source"))
        for unused in range(100):
            if entered.is_set():
                break
            await asyncio.sleep(0.005)
        assert entered.is_set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        for unused in range(100):
            if written.is_set() and worker_contexts:
                image_paths = list(worker_contexts[0].extra.get("image_artifacts", {}))
                if image_paths and not Path(image_paths[0]).exists():
                    break
            await asyncio.sleep(0.005)

    asyncio.run(exercise())
    worker_ctx = worker_contexts[0]
    image_path = next(iter(worker_ctx.extra["image_artifacts"]))
    text_path = next(iter(worker_ctx.extra["managed_render_text_artifacts"]))
    assert not Path(image_path).exists()
    assert Path(text_path).exists()


@pytest.mark.parametrize("filename", ["pyproject.toml", "deploy/Dockerfile", "deploy/deploy_ecs.sh", "deploy/deploy_remote.py"])
def test_ranking_dependency_is_declared_in_every_supported_installer(filename):
    assert "matplotlib>=3.7,<3.8" in Path(filename).read_text(encoding="utf-8")


@pytest.mark.parametrize("binary", [False, True])
@pytest.mark.parametrize("private", [False, True])
def test_redirect_resolves_each_hop_once_and_rejects_private_before_connect(monkeypatch, binary, private):
    from plugins.arteta_agent.tools.web.security import _ValidatedURL

    resolved, connected = [], []
    async def validate(url):
        resolved.append(url)
        if private and url.endswith("/end"):
            raise ValueError("private destination")
        return _ValidatedURL(url=url, hostname="public.example", port=443, resolved_ips=("93.184.216.34",))

    @asynccontextmanager
    async def stream(validated, *args):
        connected.append(validated.url)
        response = SimpleNamespace(status_code=302 if validated.url.endswith("/start") else 200,
                                   headers={"location": "/end", "content-type": "text/plain"}, encoding="utf-8",
                                   raise_for_status=lambda: None)
        yield response

    module = document if binary else fetch
    monkeypatch.setattr(module, "_validate_public_http_url_async", validate)
    monkeypatch.setattr(module, "stream_public_url", stream)
    monkeypatch.setattr(fetch, "_read_limited_response", AsyncMock(return_value=b"public"))
    monkeypatch.setattr(document.web_access, "_read_limited_response", AsyncMock(return_value=b"public"))
    monkeypatch.setattr(document, "_http_client", lambda: SimpleNamespace(aclose=AsyncMock()))
    call = document._fetch_binary if binary else fetch._fetch_url
    if private:
        with pytest.raises(ValueError, match="private"):
            asyncio.run(call("https://public.example/start"))
    else:
        assert asyncio.run(call("https://public.example/start"))["final_url"] == "https://public.example/end"
    assert resolved == ["https://public.example/start", "https://public.example/end"]
    assert connected == (["https://public.example/start"] if private else resolved)
