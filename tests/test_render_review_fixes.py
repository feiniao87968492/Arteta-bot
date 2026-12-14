import asyncio
import ast
import json
import logging
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest
from PIL import ImageFont

from plugins import arteta_render
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.response.artifacts import register_render_text_artifact
from plugins.arteta_agent.tools import link_analysis
from plugins.arteta_reply_delivery import (
    command_delivery_key, finish_cream_reply, iter_reply_text_chunks, reply_delivery_scope,
    send_render_text_artifacts, send_reply_parts,
)
from test_historical_properties import selected_functions


def test_command_delivery_keys_isolate_private_users_and_keep_group_scope():
    assert command_delivery_key("private", "alice") == "private:alice"
    assert command_delivery_key("private", "bob") == "private:bob"
    assert command_delivery_key("group-1", "alice") == "group-1"


def test_private_canonical_snapshot_is_rejected_before_browser_start(monkeypatch):
    monkeypatch.setattr(arteta_render, "_get_browser", AsyncMock(side_effect=AssertionError("no browser")))
    with pytest.raises(ValueError):
        asyncio.run(link_analysis._capture_page_screenshot("http://127.0.0.1/private"))
    arteta_render._get_browser.assert_not_awaited()


def test_snapshot_routes_every_request_through_safe_fetch_and_blocks_private_redirect(monkeypatch):
    seen = []
    routes = []
    handlers = []
    page = AsyncMock()
    browser = AsyncMock()
    browser.new_page.return_value = page
    page.screenshot.return_value = b"png"
    root = "https://example.com/page"

    async def fetch(url):
        seen.append(url)
        if url in ("http://127.0.0.1/secret", "https://example.com/private-redirect"):
            raise ValueError("shared safe fetch rejected private destination")
        return {"text": "safe content", "content_type": "text/html"}

    async def route(pattern, handler):
        handlers.append(handler)

    async def navigate(url, **kwargs):
        for target in (root, "https://example.com/style.css", "http://127.0.0.1/secret", "https://example.com/private-redirect"):
            request = AsyncMock()
            request.request.url = target
            request.request.method = "GET"
            await handlers[0](request)
            routes.append(request)

    page.route.side_effect = route
    page.goto.side_effect = navigate
    monkeypatch.setattr(link_analysis.web_access, "_fetch_url", fetch)
    monkeypatch.setattr(arteta_render, "_get_browser", AsyncMock(return_value=browser))
    assert asyncio.run(link_analysis._capture_page_screenshot(root)) == b"png"
    assert seen == [root, "https://example.com/style.css", "http://127.0.0.1/secret", "https://example.com/private-redirect"]
    for request in routes[:2]:
        request.fulfill.assert_awaited_once()
        request.continue_.assert_not_awaited()
    for request in routes[2:]:
        request.abort.assert_awaited_once()
        request.continue_.assert_not_awaited()
    assert browser.new_page.call_args.kwargs["java_script_enabled"] is False
    assert browser.new_page.call_args.kwargs["service_workers"] == "block"
    page.close.assert_awaited_once()


def test_link_text_snapshot_runs_pil_fallback_off_event_loop(monkeypatch, tmp_path):
    import threading

    caller = threading.get_ident()
    render_threads = []
    monkeypatch.setattr(link_analysis, "SNAPSHOT_DIR", str(tmp_path / "snapshots"))

    def render(body):
        render_threads.append(threading.get_ident())
        return b"png", None

    monkeypatch.setattr(arteta_render, "render_reply_bubble_fallback", render)
    path = asyncio.run(link_analysis._write_text_snapshot_image(
        {"title": "title", "url": "https://example.com", "text": "content"},
        "https://example.com",
    ))
    assert render_threads and render_threads[0] != caller
    assert Path(path).read_bytes() == b"png"


def test_template_formula_payload_is_escaped_by_executed_javascript():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is optional for executing the packaged JavaScript regression")
    html = arteta_render._get_template_env().get_template("arteta_render.html").render(
        text='`$<img src=x onerror="globalThis.pwned=true">$`', sticker_image_data_uri="",
    )
    script = html.rsplit("<script>", 1)[1].split("</script>", 1)[0]
    harness = """
global.window = {marked: true};
global.marked = {use: () => {}, parse: text => text};
global.contentNode = {};
global.document = {getElementById: () => contentNode, images: [], fonts: {ready: Promise.resolve()}, body: {setAttribute: () => {}}};
"""
    assertion = """
if (contentNode.innerHTML.includes('<img') || !contentNode.innerHTML.includes('&lt;img') || globalThis.pwned) process.exit(1);
"""
    subprocess.run([node, "-e", harness + script + assertion], check=True, capture_output=True)


def test_style_conversion_escapes_formula_payload_once_in_template():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is optional for executing the packaged JavaScript regression")
    formula = "$x & y < z > 0$"
    converted = arteta_render.style_tags_to_html(formula)
    assert formula in converted
    html = arteta_render._get_template_env().get_template("arteta_render.html").render(
        text=converted, sticker_image_data_uri="",
    )
    script = html.rsplit("<script>", 1)[1].split("</script>", 1)[0]
    harness = """
global.window = {marked: true};
global.marked = {use: () => {}, parse: text => text};
global.contentNode = {};
global.document = {getElementById: () => contentNode, images: [], fonts: {ready: Promise.resolve()}, body: {setAttribute: () => {}}};
"""
    assertion = """
if (!contentNode.innerHTML.includes('$x &amp; y &lt; z &gt; 0$') ||
    contentNode.innerHTML.includes('&amp;amp;') || contentNode.innerHTML.includes('<img')) process.exit(1);
"""
    subprocess.run([node, "-e", harness + script + assertion], check=True, capture_output=True)


@pytest.mark.parametrize("width,height,byte_count", [(1281, 100, 3), (640, 4097, 3), (640, 100, 512001)])
def test_html_image_limits_reject_before_delivery_and_close_page(monkeypatch, width, height, byte_count):
    page = AsyncMock()
    page.evaluate.side_effect = [width, None, height] if width > 640 else [width, height]
    locator = SimpleNamespace(screenshot=AsyncMock(return_value=b"x" * byte_count))
    page.locator = lambda selector: locator
    browser = AsyncMock()
    browser.new_page.return_value = page
    monkeypatch.setattr(arteta_render, "_get_browser", AsyncMock(return_value=browser))
    with pytest.raises(ValueError, match="bounded|budget"):
        asyncio.run(arteta_render.html_to_image("long answer"))
    page.close.assert_awaited_once()
    if width > 1280 or height > 4096:
        locator.screenshot.assert_not_awaited()


def test_long_successful_html_image_retains_text_recovery(monkeypatch):
    text = "long body " * 500
    monkeypatch.setattr(arteta_render, "html_to_image", AsyncMock(return_value=b"safe png"))
    image, continuation = asyncio.run(arteta_render.render_cream_reply(text))
    assert (image, continuation) == (b"safe png", text)


def test_definitely_rejected_preview_recovers_original_text_without_replaying_image():
    attempts = []
    recorded = []

    async def image(payload):
        attempts.append("image")
        return False

    async def send(text):
        attempts.append(text)

    async def record(text):
        recorded.append(text)

    text = "complete original" * 500
    result = asyncio.run(send_reply_parts(
        image, send, b"png", continuation=None, image_recovery_text=text, on_text_sent=record
    ))
    assert result.complete and result.text_chars == len(text) and result.images_sent == 0
    assert attempts.count("image") == 1
    assert "".join(recorded) == text


def test_cancellation_during_slow_acceptance_callback_stops_later_chunks(monkeypatch):
    monkeypatch.setattr("plugins.arteta_reply_delivery.RECORD_TIMEOUT_SECONDS", 0.02)
    started = asyncio.Event()
    release = asyncio.Event()
    sent = []

    async def sender(chunk):
        sent.append(chunk)

    async def slow_record(chunk):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()

    async def run():
        task = asyncio.create_task(send_reply_parts(None, sender, continuation="x" * 2000, on_text_sent=slow_record))
        await started.wait()
        task.cancel()
        await asyncio.sleep(0.03)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert len(sent) == 1


@pytest.mark.parametrize("gate", [False, True])
def test_missing_registered_continuation_is_incomplete_with_guarded_recovery(monkeypatch, tmp_path, gate):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "artifacts" / "agent_tools"
    root.mkdir(parents=True)
    path = root / "missing.txt"
    ctx = ToolContext(None, None, "u", "g", request_id="r")
    register_render_text_artifact(ctx, path, root)
    sent = []

    async def send(text):
        sent.append(text)

    result = asyncio.run(send_render_text_artifacts(send, [str(path)], ctx, send_allowed=lambda: gate))
    assert not result.complete and isinstance(result.error, FileNotFoundError)
    assert result.text_chars == 0
    assert bool(sent) is gate
    assert all(len(text.encode("utf-8")) <= 1600 for text in sent)


def test_command_finish_exposes_incomplete_result_and_reports_before_finish(monkeypatch):
    sent = []
    monkeypatch.setattr(arteta_render, "render_cream_reply", AsyncMock(return_value=(b"png", None)))

    async def send(segment):
        sent.append(segment)
        return False if segment.type == "image" or segment.data.get("text") == "body" else None

    async def finish():
        sent.append("finished")

    result = asyncio.run(finish_cream_reply(SimpleNamespace(send=send, finish=finish), "body"))
    assert not result.complete and not result.any_sent
    assert sent[1].type == "text" and sent[1].data["text"] == "body"
    assert sent[2].type == "text" and "未能送达" in sent[2].data["text"]
    assert sent[-1] == "finished"


def test_reply_scope_serializes_same_group_including_callbacks_without_blocking_others():
    events = []

    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def first():
            async with reply_delivery_scope("group1"):
                async with reply_delivery_scope("group1"):
                    events.append("first-image")
                    started.set()
                    await release.wait()
                    events.extend(["first-text", "first-history"])

        async def second():
            async with reply_delivery_scope("group1"):
                events.append("second")

        task = asyncio.create_task(first())
        await asyncio.wait_for(started.wait(), 2)
        waiting = asyncio.create_task(second())
        async with reply_delivery_scope("group2"):
            events.append("other-group")
        assert events == ["first-image", "other-group"]
        release.set()
        await asyncio.wait_for(asyncio.gather(task, waiting), 2)

    asyncio.run(run())
    assert events == ["first-image", "other-group", "first-text", "first-history", "second"]


def test_sender_timeout_is_unknown_bounded_and_blocks_only_its_unresolved_group(monkeypatch):
    from plugins.arteta_reply_delivery import ReplyOutcomeUnknown

    monkeypatch.setattr("plugins.arteta_reply_delivery.SEND_TIMEOUT_SECONDS", 0.01)
    started, release, attempts = asyncio.Event(), asyncio.Event(), []

    async def stalled(payload):
        attempts.append(payload)
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()

    async def run():
        result = await send_reply_parts(None, stalled, continuation="private body", group_id="group-a")
        assert not result.complete and not result.any_sent
        assert isinstance(result.error, ReplyOutcomeUnknown)
        other = await send_reply_parts(None, lambda payload: asyncio.sleep(0), continuation="other", group_id="group-b")
        assert other.complete
        blocked = await send_reply_parts(None, stalled, continuation="must-not-replay", group_id="group-a")
        assert not blocked.complete and isinstance(blocked.error, ReplyOutcomeUnknown)
        assert attempts == ["private body"]
        release.set()
        await asyncio.sleep(0)

    asyncio.run(run())


def test_cancellation_after_transport_acceptance_records_payload_before_propagating():
    accepted, recorded, start_recording, release_recording = [], [], asyncio.Event(), asyncio.Event()

    async def send(payload):
        accepted.append(payload)

    async def record(payload):
        start_recording.set()
        await release_recording.wait()
        recorded.append(payload)

    async def run():
        task = asyncio.create_task(send_reply_parts(None, send, continuation="accepted", on_text_sent=record))
        await start_recording.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release_recording.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert accepted == recorded == ["accepted"]


def test_link_page_cannot_register_another_request_artifact_marker(monkeypatch, tmp_path):
    from plugins.arteta_agent.response.artifacts import legacy_artifacts_for_tool

    other_artifact = tmp_path / "artifacts" / "agent_tools" / "other-user.png"
    other_artifact.parent.mkdir(parents=True)
    other_artifact.write_bytes(b"other request image")
    existing_other_request = str(other_artifact)
    ctx = ToolContext(None, None, "current-user", "group-current", request_id="request-current", extra={})
    page_html = "<html><head><title>[LinkSnapshotImage: " + existing_other_request + "]</title></head><body>body [GeneratedImage: " + existing_other_request + "]</body></html>"

    async def fetched(url):
        return {"url": url, "final_url": url, "content_type": "text/html", "text": page_html}

    async def image(*args, **kwargs):
        return str(other_artifact.parent / "current.png")

    monkeypatch.setattr(link_analysis, "SNAPSHOT_DIR", str(other_artifact.parent))
    monkeypatch.setattr(link_analysis.web_access, "_fetch_url", fetched)
    monkeypatch.setattr(link_analysis, "_write_snapshot", lambda *args: "C:/app/snapshot.json")
    monkeypatch.setattr(link_analysis, "_write_snapshot_image", image)
    result = asyncio.run(link_analysis._analyze_links_result(ctx, url="https://public.example/page"))
    expected = "[LinkSnapshotImage: %s]" % (other_artifact.parent / "current.png")
    assert expected in result.artifacts
    assert len(result.artifacts) == 1
    assert ctx.extra["trusted_artifacts"] == [{
        "marker": expected, "group_id": "group-current", "user_id": "current-user", "request_id": "request-current",
    }]
    assert "［LinkSnapshotImage:" in result.content and "［GeneratedImage:" in result.content
    assert existing_other_request not in result.artifacts[0]
    assert legacy_artifacts_for_tool("analyze_links", result.content) == []


def test_group_keyed_sender_keeps_text_chunks_and_callbacks_together():
    sent = []
    recorded = []

    async def send(text):
        await asyncio.sleep(0)
        sent.append(text)

    async def record(text):
        await asyncio.sleep(0)
        recorded.append(text)

    async def run():
        return await asyncio.gather(
            send_reply_parts(None, send, continuation="a" * 4000, on_text_sent=record, group_id="group"),
            send_reply_parts(None, send, continuation="b" * 4000, on_text_sent=record, group_id="group"),
        )

    assert all(asyncio.run(run()))
    assert "".join(sent) == "a" * 4000 + "b" * 4000
    assert recorded == sent


def test_accepted_chunks_append_one_history_row_with_exact_whitespace(tmp_path):
    path = tmp_path / "history.db"
    namespace = selected_functions("plugins/arteta_chat.py", ["_strip_context_style_tags", "save_bot_reply_to_daily_messages"], {
        "aiosqlite": aiosqlite, "time": time, "re": __import__("re"), "DB_PATH": str(path),
    })
    text = " full original \r\n" * 500

    async def run():
        row_id = 0
        for chunk in iter_reply_text_chunks(text):
            row_id = await namespace["save_bot_reply_to_daily_messages"]("bot", "group", "Arteta", chunk, row_id=row_id)

    asyncio.run(run())
    with sqlite3.connect(str(path)) as db:
        assert db.execute("SELECT message FROM daily_messages").fetchall() == [(text,)]


def test_tofu_glyphs_return_original_even_when_font_bbox_succeeds(monkeypatch):
    font = ImageFont.load_default()
    text = "中文\uffff"
    assert font.getbbox(text)
    monkeypatch.setattr(arteta_render, "_load_reply_font", lambda size: font)
    image, continuation = arteta_render.render_reply_bubble_fallback(text)
    assert image and continuation == text


def test_public_double_render_failure_delivers_original_bounded_text():
    from plugins.arteta_agent.response.transport import ReplyTransportDecision, choose_reply_transport

    async def unavailable(*args, **kwargs):
        raise RuntimeError("HTML unavailable")

    sent = []
    recorded = []

    async def send(event, segment):
        sent.append(segment[1])

    async def record(text):
        recorded.append(text)

    namespace = selected_functions("plugins/arteta_chat.py", ["send_agent_answer_message"], {
        "asyncio": asyncio, "choose_reply_transport": choose_reply_transport,
        "ReplyTransportDecision": ReplyTransportDecision, "style_tags_to_html": lambda text: text,
        "html_to_image": unavailable, "logger": logging.getLogger("double-failure"),
        "render_reply_bubble_fallback": lambda text: (_ for _ in ()).throw(OSError("PIL unavailable")),
        "send_reply_parts": send_reply_parts,
        "MessageSegment": SimpleNamespace(image=lambda data: ("image", data), text=lambda text: ("text", text)),
    })
    text = "原始答案🚀" * 1000
    result = asyncio.run(namespace["send_agent_answer_message"](SimpleNamespace(send=send), None, text, [], on_text_sent=record))
    assert result.delivery.complete and isinstance(result.delivery.render_error, OSError)
    assert "".join(sent) == "".join(recorded) == text
    assert all(len(chunk.encode("utf-8")) <= 1600 for chunk in sent)


@pytest.mark.parametrize("stop_after", [0, 1, 2, 100])
@pytest.mark.parametrize("double_failure", [False, True])
def test_algorithm_stores_only_accepted_prefix_after_delivery(stop_after, double_failure):
    from test_chat_historical_properties import wrapped_body

    text = "algorithm original body " * 200
    sent = []
    memories = []
    finishes = []

    async def unavailable(*args, **kwargs):
        raise OSError("HTML unavailable")

    async def send(event, part):
        sent.append(part)

    async def finish(message=None):
        finishes.append(message)

    def fallback(body):
        if double_failure:
            raise OSError("PIL unavailable")
        return b"preview", body

    tree = ast.parse(Path("plugins/arteta_chat.py").read_text(encoding="utf-8"))
    handler = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_algo")
    protected = next(node for node in ast.walk(handler) if isinstance(node, ast.Try) and any(
        isinstance(case.type, ast.Name) and case.type.id == "FinishedException" for case in node.handlers
    ))
    namespace = {
        "asyncio": asyncio, "answer": text, "user_text": "question", "event": SimpleNamespace(group_id="group"),
        "tool_context": SimpleNamespace(group_id="group", user_id="user", nickname="player"),
        "memory_store": SimpleNamespace(add_memory=lambda *args, **kwargs: memories.append(args[3])),
        "bot": SimpleNamespace(send=send), "algo_cmd": SimpleNamespace(finish=finish),
        "FinishedException": type("Finished", (Exception,), {}), "Message": str,
        "MessageSegment": SimpleNamespace(image=lambda data: ("image", data), text=lambda text: ("text", text)),
        "style_tags_to_html": lambda text: text, "html_to_image": unavailable,
        "render_reply_bubble_fallback": fallback, "logger": logging.getLogger("algo-double"),
        "is_bot_enabled": lambda: len(sent) < stop_after, "is_muted": lambda group: False,
        "send_reply_parts": send_reply_parts,
        "save_bot_reply_to_daily_messages": AsyncMock(return_value=1),
    }
    wrapper = wrapped_body("run_handler", [protected], asynchronous=True)
    exec(compile(ast.Module(body=[wrapper], type_ignores=[]), "plugins/arteta_chat.py", "exec"), namespace)
    asyncio.run(namespace["run_handler"]())
    expected_parts = ([] if double_failure else [("image", b"preview")]) + [
        ("text", chunk) for chunk in iter_reply_text_chunks(text)
    ]
    assert sent == expected_parts[:stop_after]
    accepted = "".join(payload for kind, payload in sent if kind == "text")
    assert memories == ([accepted] if accepted else [])
    assert finishes == [None]


@pytest.mark.parametrize("failure", ["rejected", "ambiguous"])
@pytest.mark.parametrize("revoked", [False, True])
def test_image_artifact_failure_reaches_scoped_text_without_replaying_image(tmp_path, monkeypatch, failure, revoked):
    from test_chat_historical_properties import run_delayed_chat_case

    case = run_delayed_chat_case(tmp_path, monkeypatch, image_failure=failure,
                                 stop_after=3 if revoked else 100,
                                 main_body="summary", artifact_body="scoped original" * 200)
    assert case["attempts"].count(("image", b"artifact")) == 1
    result = case["ctx"].extra["reply_delivery_result"]
    assert not result.complete
    if revoked:
        assert not case["actual_text"].endswith("未能送达")
        assert len(case["sent"]) == 3
        assert case["saved"] == ["".join(value for kind, value in case["sent"] if kind == "text")]
    else:
        assert case["artifact_body"] in case["actual_text"]
        assert "未能送达" in case["actual_text"]
        assert case["saved"] == ["summary" + case["artifact_body"]]


@pytest.mark.parametrize("cancel_after", [None, 2])
def test_delayed_history_flush_hides_inflight_prefix_and_reassembles_split_styles(tmp_path, monkeypatch, cancel_after):
    from test_chat_historical_properties import run_delayed_chat_case

    path = tmp_path / "accepted.db"
    namespace = selected_functions("plugins/arteta_chat.py", ["_strip_context_style_tags", "save_bot_reply_to_daily_messages"], {
        "aiosqlite": aiosqlite, "time": time, "re": __import__("re"), "DB_PATH": str(path),
    })
    observed = []

    async def reader():
        async with aiosqlite.connect(path) as db:
            cursor = await db.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='daily_messages'")
            exists = (await cursor.fetchone())[0]
            if exists:
                cursor = await db.execute("SELECT COUNT(*) FROM daily_messages")
                observed.append((await cursor.fetchone())[0])
            else:
                observed.append(0)

    text = "x" * 1594 + "[red]" + "body" * 600 + "[/red]"
    case = run_delayed_chat_case(tmp_path, monkeypatch, main_body=text, artifact_body="",
                                 cancel_after=cancel_after,
                                 history_writer=namespace["save_bot_reply_to_daily_messages"], history_reader=reader)
    assert observed and set(observed) == {0}
    assert len(case["saved"]) == 1
    accepted = case["saved"][0]
    assert accepted and (cancel_after is not None or accepted == text)
    with sqlite3.connect(str(path)) as db:
        rows = db.execute("SELECT message FROM daily_messages").fetchall()
    assert rows == [(namespace["_strip_context_style_tags"](accepted, trim=False),)]
    if cancel_after is None:
        assert "[red]" not in rows[0][0] and "[/red]" not in rows[0][0]


def test_history_write_failure_is_truthful_recording_status_without_transport_retry(tmp_path, monkeypatch):
    from test_chat_historical_properties import run_delayed_chat_case

    case = run_delayed_chat_case(tmp_path, monkeypatch, history_error=True)
    result = case["ctx"].extra["reply_delivery_result"]
    assert result.complete and result.error is None
    assert result.recording_failures == 1
    assert case["sent"] == case["attempts"]
    assert case["saved"] == case["memories"] == []
    assert case["actual_text"] == case["main_body"] + case["artifact_body"]
    assert "OSError" in str(case["logs"])
    assert "private database detail" not in str(case["logs"])


@pytest.mark.parametrize("path", ["html", "pil"])
def test_final_compressed_png_budget_is_checked_on_both_render_paths(monkeypatch, path):
    oversized = b"z" * (arteta_render.MAX_REPLY_IMAGE_BYTES + 1)
    monkeypatch.setattr(arteta_render, "_compress_reply_png", lambda image: oversized)
    if path == "pil":
        with pytest.raises(ValueError, match="byte budget"):
            arteta_render.render_reply_bubble_fallback("short reply")
    else:
        page = AsyncMock()
        page.evaluate.side_effect = [640, 200]
        page.locator = lambda selector: SimpleNamespace(screenshot=AsyncMock(return_value=b"within initial budget"))
        browser = AsyncMock()
        browser.new_page.return_value = page
        monkeypatch.setattr(arteta_render, "_get_browser", AsyncMock(return_value=browser))
        with pytest.raises(ValueError, match="byte budget"):
            asyncio.run(arteta_render.html_to_image("body"))
        page.close.assert_awaited_once()


def test_final_png_rejection_uses_text_recovery_with_honest_render_error(monkeypatch):
    from plugins.arteta_reply_delivery import send_cream_reply

    monkeypatch.setattr(arteta_render, "html_to_image", AsyncMock(side_effect=ValueError("size budget")))
    monkeypatch.setattr(arteta_render, "_compress_reply_png", lambda image: b"x" * 512001)
    sent = []

    async def send(segment):
        sent.append(segment)

    text = "preserved original" * 200
    result = asyncio.run(send_cream_reply(send, text))
    assert result.complete and isinstance(result.render_error, ValueError)
    assert all(segment.type == "text" for segment in sent)
    assert "".join(segment.data["text"] for segment in sent) == text


def test_command_transport_and_recovery_failure_are_logged_without_content(monkeypatch, caplog):
    monkeypatch.setattr(arteta_render, "render_cream_reply", AsyncMock(return_value=(b"image", None)))

    async def send(segment):
        raise OSError("secret transport message")

    async def finish():
        return None

    with caplog.at_level(logging.WARNING):
        result = asyncio.run(finish_cream_reply(SimpleNamespace(send=send, finish=finish), "private body"))
    assert not result.complete and isinstance(result.error, OSError)
    assert "Reply delivery incomplete" in caplog.text
    assert "Reply recovery notice incomplete" in caplog.text
    assert "OSError" in caplog.text
    assert "secret transport message" not in caplog.text and "private body" not in caplog.text


def test_chart_preserves_initialized_host_backend_in_fresh_process():
    pytest.importorskip("matplotlib")
    code = """
import io
import matplotlib
matplotlib.use('svg')
import matplotlib.pyplot as plt
from PIL import Image
from plugins.arteta_render import favorability_bar_chart
host = plt.figure()
backend = matplotlib.get_backend()
before = plt.get_fignums()
image = favorability_bar_chart([('player', 10, 'first team', '1')])
assert matplotlib.get_backend() == backend == 'svg'
assert plt.get_fignums() == before
assert host.canvas.__class__.__module__ == 'matplotlib.backends.backend_svg'
with Image.open(io.BytesIO(image)) as png:
    assert png.format == 'PNG' and png.width > 500 and png.height > 200
"""
    subprocess.run([__import__("sys").executable, "-c", code], check=True, capture_output=True)


@pytest.mark.parametrize("revoked", [False, True])
@pytest.mark.parametrize("muted", [False, True])
def test_manual_daily_partial_notice_rechecks_current_permission(tmp_path, revoked, muted):
    from datetime import date, datetime
    from nonebot.adapters.onebot.v11 import MessageSegment
    from plugins.arteta_reply_delivery import ReplyDeliveryResult, report_incomplete_delivery

    enabled = [True]
    sent = []
    muted_groups = []
    partial_calls = []

    async def partial(sender, text, can_send=None, group_id=None):
        partial_calls.append((group_id, can_send()))
        enabled[0] = not revoked
        return ReplyDeliveryResult(complete=False, text_chars=10, error=OSError())

    async def send(name, **kwargs):
        sent.append(kwargs["message"])

    async def generate(rows):
        return "summary original"

    async def finish():
        return None

    path = tmp_path / "daily.db"
    namespace = selected_functions("plugins/arteta_daily.py", ["init_db", "_fetch_human_summary_messages", "handle_manual_summary"], {
        "aiosqlite": aiosqlite, "sqlite3": sqlite3, "DB_PATH": str(path), "date": date, "datetime": datetime,
        "ADMIN_QQ": "admin", "Bot": object, "GroupMessageEvent": object,
        "nonebot": SimpleNamespace(get_bots=lambda: {}),
        "manual_cmd": SimpleNamespace(finish=finish), "generate_summary": generate,
        "send_cream_reply": partial, "report_incomplete_delivery": report_incomplete_delivery,
        "is_bot_enabled": lambda: enabled[0],
        "is_muted": lambda group: muted_groups.append(group) or muted,
        "MessageSegment": MessageSegment, "logger": logging.getLogger("manual-daily-notice"),
    })
    namespace["init_db"]()
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO daily_messages(user_id,group_id,nickname,message,timestamp) VALUES('u','1','p','hello',?)",
                   (int(time.time()),))
    asyncio.run(namespace["handle_manual_summary"](SimpleNamespace(call_api=send),
                SimpleNamespace(group_id=1, get_user_id=lambda: "admin")))
    assert muted_groups and all(group == "1" for group in muted_groups)
    assert partial_calls == [("1", not muted)]
    assert len(sent) == int(not revoked and not muted)
    if sent:
        assert "未能送达" in sent[0].data["text"] and "summary original" not in sent[0].data["text"]
