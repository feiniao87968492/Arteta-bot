import asyncio
import ast
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins import arteta_render
from plugins.arteta_agent.tools import render as render_tools
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_reply_delivery import (
    MAX_REPLY_TEXT_BYTES, finish_cream_reply, iter_reply_text_chunks, send_cream_reply, send_reply_parts,
    ReplyDeliveryResult, ReplyRateLimited, ReplyRejected,
    report_incomplete_delivery,
)


def test_unicode_continuation_chunks_are_transport_bounded_and_lossless():
    text = "中文🚀&[CQ:image,foo]\\\n" * 1700 + "RECOVERABLE_END"
    chunks = list(iter_reply_text_chunks(text))
    assert len(chunks) > 2
    assert all(0 < len(chunk.encode("utf-8")) <= MAX_REPLY_TEXT_BYTES for chunk in chunks)
    assert all(
        len(chunk.replace("&", "&amp;").replace("[", "&#91;").replace("]", "&#93;").encode("utf-8")) <= MAX_REPLY_TEXT_BYTES
        for chunk in chunks
    )
    assert "".join(chunks) == text
    with pytest.raises(ValueError):
        list(iter_reply_text_chunks(text, max_bytes=1))
    with pytest.raises(ValueError):
        list(iter_reply_text_chunks("&", max_bytes=4))
    assert list(iter_reply_text_chunks("&[🚀", max_bytes=5)) == ["&", "[", "🚀"]


def test_empty_reply_delivery_is_incomplete_and_does_not_report_success():
    result = asyncio.run(send_reply_parts(None, None))

    assert not result.complete
    assert not result.any_sent
    assert isinstance(result.error, ValueError)


@pytest.mark.parametrize("stop_after", [0, 1, 2, 100])
@pytest.mark.parametrize("async_gate", [False, True])
def test_send_gate_is_rechecked_before_image_and_each_continuation(stop_after, async_gate):
    sent = []
    text = "中文🚀" * 1000

    async def image(payload):
        sent.append(("image", payload))

    async def chunk(payload):
        assert len(payload.encode("utf-8")) <= MAX_REPLY_TEXT_BYTES
        sent.append(("text", payload))

    def gate():
        return len(sent) < stop_after

    async def awaitable_gate():
        return gate()

    result = asyncio.run(send_reply_parts(image, chunk, b"png", text, awaitable_gate if async_gate else gate))
    expected_total = 1 + len(list(iter_reply_text_chunks(text)))
    assert len(sent) == min(stop_after, expected_total)
    assert bool(result) == (stop_after >= expected_total)
    if sent:
        assert sent[0] == ("image", b"png")
    if result:
        assert "".join(payload for kind, payload in sent[1:]) == text


@pytest.mark.parametrize("continuation", [None, "中文🚀" * 2000], ids=["complete-image", "chunked-continuation"])
def test_command_adapter_sends_image_then_bounded_text_before_finish(monkeypatch, continuation):
    sent = []

    async def render(text):
        assert text == "input"
        return b"png", continuation

    async def send(message):
        if message.type == "text":
            assert len(message.data["text"].encode("utf-8")) <= MAX_REPLY_TEXT_BYTES
        sent.append(message)

    async def finish():
        sent.append("finished")

    async def render_with_error(text):
        image, omitted = await render(text)
        return image, omitted, None

    monkeypatch.setattr(arteta_render, "render_cream_reply_with_error", render_with_error)
    asyncio.run(finish_cream_reply(SimpleNamespace(send=send, finish=finish), "input"))
    assert sent[0].type == "image"
    assert sent[-1] == "finished"
    assert "".join(message.data["text"] for message in sent[1:-1]) == (continuation or "")
    if continuation is None:
        assert len(sent) == 2


def test_cream_primary_failure_uses_real_bounded_pil_and_no_browser(monkeypatch):
    primary_attempts = []
    async def unavailable(*args, **kwargs):
        primary_attempts.append((args, kwargs))
        raise RuntimeError("Playwright not installed")

    monkeypatch.setattr(arteta_render, "html_to_image", unavailable)
    monkeypatch.setattr(arteta_render, "_get_browser", lambda: pytest.fail("PIL must not acquire a browser"))
    image, continuation = asyncio.run(arteta_render.render_cream_reply("short reply"))
    assert image.startswith(b"\x89PNG")
    assert continuation is None
    assert len(primary_attempts) == 1
    assert primary_attempts[0][0] == ("short reply",)


@pytest.mark.parametrize("tool", ["markdown", "tactical"])
def test_render_artifacts_preserve_full_omitted_text_as_utf8_sidecar(monkeypatch, tmp_path, tool):
    text = "完整文本🚀" * 3000 + "RECOVERABLE_END"
    async def render(body):
        assert body == text
        return b"png", body

    renderer = SimpleNamespace(render_cream_reply=render, render_reply_bubble_fallback=lambda body: (b"png", body))
    monkeypatch.setattr(render_tools, "_get_arteta_render", lambda: renderer)
    monkeypatch.setattr(render_tools, "ARTIFACT_DIR", str(tmp_path))
    if tool == "markdown":
        result = asyncio.run(render_tools.render_markdown_to_image(ToolContext(None, None, "user", "group"), text))
    else:
        result = render_tools.render_text_to_tactical_board(ToolContext(None, None, "user", "group"), text)
    image_path = re.search(r"\[RenderedImage: (.+?)\]", result).group(1)
    text_path = re.search(r"\[TextArtifact: (.+?)\]", result).group(1)
    assert Path(image_path).read_bytes() == b"png"
    assert Path(text_path).read_text(encoding="utf-8") == text


def test_live_qq_senders_do_not_use_preview_only_compatibility_api():
    expected_delivery_calls = {
        ("arteta_chat.py", "send_agent_answer_message"): {"send_reply_parts"},
        ("arteta_chat.py", "process_chat"): {"deliver_chat_reply"},
        ("arteta_help.py", "handle_help"): {"finish_cream_reply"},
        ("arteta_daily.py", "daily_summary_job"): {"send_cream_reply"},
        ("arteta_daily.py", "handle_manual_summary"): {"send_cream_reply"},
        ("arteta_weekly.py", "publish_to_groups"): {"send_reply_parts"},
    }
    for (filename, function_name), expected_calls in expected_delivery_calls.items():
        tree = ast.parse((Path("plugins") / filename).read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function_name
        )
        calls = set()
        for node in ast.walk(function):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Name):
                calls.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                calls.add(node.func.attr)
        assert not {"text_to_tactical_board", "text_to_reply_bubble"}.intersection(calls), (filename, function_name)
        assert expected_calls.intersection(calls), (filename, function_name)


def test_weekly_report_delivers_complete_long_continuation_in_separate_messages():
    import logging
    from datetime import date
    from test_historical_properties import selected_functions

    class FrozenDate(date):
        @classmethod
        def today(cls):
            return cls(2025, 1, 15)

    text = "报告🚀" * 3000 + "REPORT_END"
    today = FrozenDate.today()
    day_name = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"][today.weekday()]
    expected = "[red]阿尔特塔的更衣室周报[/red]\n[blue]%s %s[/blue]\n\n%s" % (today.strftime("%Y年%m月%d日"), day_name, text)
    sent = []

    async def render(body):
        assert body == expected
        return b"png", body

    async def call_api(name, **kwargs):
        assert name == "send_group_msg"
        assert kwargs["group_id"] == 123
        message = kwargs["message"]
        if message[0] == "text":
            assert len(message[1].encode("utf-8")) <= MAX_REPLY_TEXT_BYTES
        sent.append(message)

    namespace = selected_functions("plugins/arteta_weekly.py", ["publish_to_groups"], {
        "nonebot": SimpleNamespace(get_bots=lambda: {"bot": SimpleNamespace(call_api=call_api)}),
        "date": FrozenDate, "logger": logging.getLogger("report-delivery"),
        "is_bot_enabled": lambda: True, "is_muted": lambda group: False,
        "render_cream_reply": render, "send_reply_parts": send_reply_parts,
        "MessageSegment": SimpleNamespace(image=lambda payload: ("image", payload), text=lambda payload: ("text", payload)),
    })
    asyncio.run(namespace["publish_to_groups"](text, group_ids=[123]))
    assert sent[0] == ("image", b"png")
    assert len(sent) > 2
    assert "".join(message[1] for message in sent[1:]) == expected


@pytest.mark.parametrize("stop_after", [0, 1, 2, 100])
def test_chat_public_send_allowed_keyword_gates_image_and_every_chunk(stop_after):
    from plugins.arteta_agent.response.transport import ReplyTransportDecision, choose_reply_transport
    from test_historical_properties import selected_functions

    sent = []
    text = "正文🚀" * 1500 + "END"

    async def unavailable(*args, **kwargs):
        raise RuntimeError("no browser")

    async def send(event, message):
        sent.append(message)

    async def allowed():
        return len(sent) < stop_after

    namespace = selected_functions("plugins/arteta_chat.py", ["send_agent_answer_message"], {
        "asyncio": asyncio, "choose_reply_transport": choose_reply_transport,
        "ReplyTransportDecision": ReplyTransportDecision, "html_to_image": unavailable,
        "style_tags_to_html": lambda value: value,
        "render_reply_bubble_fallback": lambda body: (b"png", body),
        "send_reply_parts": send_reply_parts,
        "open": lambda *args, **kwargs: __import__("io").StringIO(),
        "MessageSegment": SimpleNamespace(image=lambda payload: ("image", payload), text=lambda payload: ("text", payload)),
    })
    decision = asyncio.run(namespace["send_agent_answer_message"](
        SimpleNamespace(send=send), object(), text, [], send_allowed=allowed,
    ))
    assert decision.mode == "image"
    assert bool(decision.delivery) == (stop_after >= 1 + len(list(iter_reply_text_chunks(text))))
    expected_total = 1 + len(list(iter_reply_text_chunks(text)))
    assert len(sent) == min(stop_after, expected_total)
    if sent:
        assert sent[0] == ("image", b"png")
    if stop_after >= expected_total:
        assert "".join(message[1] for message in sent[1:]) == text


@pytest.mark.parametrize("tool", ["render_markdown_to_image", "render_text_to_tactical_board"])
def test_render_tool_result_artifacts_reach_user_as_scoped_bounded_continuation(monkeypatch, tmp_path, tool):
    import json
    from plugins.arteta_agent.executor import execute_tool_call_result
    from plugins.arteta_agent.response.artifacts import extract_render_text_artifacts
    from plugins.arteta_agent.response.composer import compose_final_response
    from plugins.arteta_reply_delivery import send_render_text_artifacts

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(render_tools, "ARTIFACT_DIR", "artifacts/agent_tools")
    text = "完整正文&[CQ:at,qq=all]🚀\r\n" * 1000 + "RECOVERABLE_END"

    async def render(body):
        return b"png", body

    monkeypatch.setattr(render_tools, "_get_arteta_render", lambda: SimpleNamespace(
        render_cream_reply=render, render_reply_bubble_fallback=lambda body: (b"png", body),
    ))
    render_tools.register_tools()
    ctx = ToolContext(None, None, "user", "group", request_id="request")
    argument_name = "markdown" if tool == "render_markdown_to_image" else "text"
    result = asyncio.run(execute_tool_call_result({
        "id": "render", "type": "function",
        "function": {"name": tool, "arguments": json.dumps({argument_name: text})},
    }, ctx))
    assert result.status == "ok"
    assert any(marker.startswith("[TextArtifact:") for marker in result.artifacts)
    answer = compose_final_response("已渲染", artifacts=result.artifacts)
    paths = extract_render_text_artifacts(answer)
    sent = []

    async def send(chunk):
        assert len(chunk.encode("utf-8")) <= MAX_REPLY_TEXT_BYTES
        sent.append(chunk)

    assert asyncio.run(send_render_text_artifacts(send, paths, ctx, send_allowed=lambda: True))
    assert "".join(sent) == text
    assert sent[-1].endswith("RECOVERABLE_END")
    assert not Path(paths[0]).exists()
    result = asyncio.run(execute_tool_call_result({
        "id": "render-again", "type": "function",
        "function": {"name": tool, "arguments": json.dumps({argument_name: text})},
    }, ctx))
    paths = extract_render_text_artifacts(compose_final_response("已渲染", artifacts=result.artifacts))
    sent.clear()
    assert not asyncio.run(send_render_text_artifacts(send, paths, ctx, send_allowed=lambda: len(sent) < 2))
    assert len(sent) == 2


def test_text_artifact_resolution_rejects_untrusted_paths_and_wrong_scope(monkeypatch, tmp_path):
    from plugins.arteta_agent.response.artifacts import register_render_text_artifact, resolve_render_text_artifact

    monkeypatch.chdir(tmp_path)
    root = tmp_path / "artifacts" / "agent_tools"
    root.mkdir(parents=True)
    text_path = root / "trusted.txt"
    text_path.write_text("same request", encoding="utf-8")
    forged = root / "forged.txt"
    forged.write_text("other data", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("private", encoding="utf-8")
    ctx = ToolContext(None, None, "user", "group", request_id="request")
    register_render_text_artifact(ctx, text_path, root)
    assert resolve_render_text_artifact(ctx, text_path) == text_path.resolve()
    for path in (forged, outside, root / ".." / ".." / "secret.txt", "C:/Windows/system.ini"):
        assert resolve_render_text_artifact(ctx, path) is None
    other = ToolContext(None, None, "user", "other-group", request_id="request", extra=dict(ctx.extra))
    assert resolve_render_text_artifact(other, text_path) is None
    other.group_id = "group"
    other.request_id = "other-request"
    assert resolve_render_text_artifact(other, text_path) is None
    other.request_id = "request"
    other.user_id = "other-user"
    assert resolve_render_text_artifact(other, text_path) is None
    text_path.unlink()
    assert resolve_render_text_artifact(ctx, text_path) is None


def test_link_snapshot_fallback_continuation_uses_same_scoped_delivery(monkeypatch, tmp_path):
    from plugins.arteta_agent.tools import link_analysis
    from plugins.arteta_agent.response.artifacts import extract_render_text_artifacts
    from plugins.arteta_reply_delivery import send_render_text_artifacts

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(link_analysis, "SNAPSHOT_DIR", "artifacts/agent_tools/link_snapshots")
    title = "超长标题🚀" * 2500

    async def fetch(url):
        return {"text": "<html></html>", "final_url": url, "content_type": "text/html"}

    async def screenshot(url, fetched=None):
        raise RuntimeError("browser unavailable")

    monkeypatch.setattr(link_analysis.web_access, "_fetch_url", fetch)
    monkeypatch.setattr(link_analysis.web_access, "_parse_page", lambda *args: {"title": title, "text": "摘录正文"})
    monkeypatch.setattr(link_analysis, "_capture_page_screenshot", screenshot)
    monkeypatch.setattr(arteta_render, "render_reply_bubble_fallback", lambda text: (b"png", text))
    ctx = ToolContext(None, None, "user", "group", request_id="request")
    result = asyncio.run(link_analysis.analyze_links(ctx, url="https://example.com/article"))
    paths = extract_render_text_artifacts(result)
    assert len(paths) == 1
    sent = []

    async def send(chunk):
        sent.append(chunk)

    assert asyncio.run(send_render_text_artifacts(send, paths, ctx))
    assert title in "".join(sent)
    assert "摘录正文" in "".join(sent)
    assert all(len(chunk.encode("utf-8")) <= MAX_REPLY_TEXT_BYTES for chunk in sent)


@pytest.mark.parametrize("failure_after", [0, 1, 2])
def test_ambiguous_delivery_failure_never_retries_and_reports_accepted_prefix(failure_after):
    accepted = []
    recorded = []
    attempts = []

    async def send(payload):
        attempts.append(payload)
        if len(accepted) == failure_after:
            raise OSError("connection dropped; acceptance unknown")
        accepted.append(payload)

    async def record(text):
        recorded.append(text)

    result = asyncio.run(send_reply_parts(send, send, b"image", "x" * 4000, on_text_sent=record))
    assert not result
    assert isinstance(result.error, OSError)
    assert len(attempts) == failure_after + 1
    assert result.images_sent == int(failure_after > 0)
    assert "".join(recorded) == "".join(accepted[1:])
    assert result.text_chars == sum(len(value) for value in accepted[1:])


@pytest.mark.parametrize("cancel_during_backoff", [False, True])
def test_explicit_rejected_rate_limit_retry_is_bounded_and_rechecks_gate(cancel_during_backoff):
    attempts = []
    waits = []
    allow = [True]

    async def rejected(payload):
        attempts.append(payload)
        raise ReplyRateLimited("adapter explicitly rejected request")

    async def sleep(delay):
        waits.append(delay)
        if cancel_during_backoff:
            allow[0] = False

    result = asyncio.run(send_reply_parts(None, rejected, continuation="body", can_send=lambda: allow[0], sleep=sleep))
    assert not result
    assert not result.any_sent
    assert len(attempts) == (1 if cancel_during_backoff else 3)
    assert waits == ([0.1] if cancel_during_backoff else [0.1, 0.3])
    assert isinstance(result.error, ReplyRateLimited) if not cancel_during_backoff else result.error is None


def test_rejected_rate_limit_recovery_delivers_exact_text_once():
    attempts = []
    sent = []
    waits = []

    async def send(text):
        attempts.append(text)
        if len(attempts) == 1:
            raise ReplyRateLimited("definitely rejected")
        sent.append(text)

    async def sleep(delay):
        waits.append(delay)

    body = "完整内容" * 800
    result = asyncio.run(send_reply_parts(None, send, continuation=body, sleep=sleep))
    assert result.complete
    assert "".join(sent) == body
    assert waits == [0.1]


@pytest.mark.parametrize("failed_part", [0, 1, 2])
def test_report_delivery_failure_does_not_restart_report(monkeypatch, failed_part):
    import logging
    from datetime import date
    from test_historical_properties import selected_functions

    sent = []
    attempts = []
    body = "report" * 1000

    async def render(text):
        return b"image", body

    async def send(name, **kwargs):
        attempts.append(kwargs["message"])
        if len(sent) == failed_part:
            raise OSError("ambiguous send failure")
        sent.append(kwargs["message"])

    namespace = selected_functions("plugins/arteta_weekly.py", ["publish_to_groups"], {
        "nonebot": SimpleNamespace(get_bots=lambda: {"bot": SimpleNamespace(call_api=send)}),
        "date": date, "logger": logging.getLogger("partial-report"),
        "is_bot_enabled": lambda: True, "is_muted": lambda group: False,
        "render_cream_reply": render, "send_reply_parts": send_reply_parts,
        "MessageSegment": SimpleNamespace(image=lambda payload: ("image", payload), text=lambda payload: ("text", payload)),
    })
    asyncio.run(namespace["publish_to_groups"](body, group_ids=[123]))
    assert len(attempts) == failed_part + 1
    assert len(sent) == failed_part
    assert sum(part[0] == "image" for part in attempts) == 1


def test_cream_double_render_failure_falls_back_before_any_send(monkeypatch):
    async def render(text):
        raise RuntimeError("both render paths unavailable")

    sent = []

    async def send(segment):
        sent.append(segment)

    monkeypatch.setattr(arteta_render, "render_cream_reply_with_error", render)
    result = asyncio.run(send_cream_reply(send, "original body"))
    assert result.complete
    assert len(sent) == 1
    assert sent[0].type == "text"
    assert sent[0].data["text"] == "original body"


def test_successful_pil_fallback_keeps_primary_render_error(monkeypatch, caplog):
    primary_error = RuntimeError("HTML renderer unavailable")
    monkeypatch.setattr(arteta_render, "html_to_image", AsyncMock(side_effect=primary_error))
    monkeypatch.setattr(arteta_render, "render_reply_bubble_fallback", lambda text: (b"png", None))

    image, continuation, render_error = asyncio.run(arteta_render.render_cream_reply_with_error("short reply"))

    assert image == b"png"
    assert continuation is None
    assert render_error is primary_error
    assert "using bounded PIL fallback" in caplog.text


@pytest.mark.parametrize("response", [False, {"status": "failed", "retcode": 0}, {"status": "ok", "retcode": 100}])
def test_explicit_rejection_is_never_recorded_or_retried(response):
    attempts = []
    recorded = []

    async def send(payload):
        attempts.append(payload)
        return response

    async def record(text):
        recorded.append(text)

    result = asyncio.run(send_reply_parts(None, send, continuation="rejected", on_text_sent=record))
    assert not result
    assert isinstance(result.error, ReplyRejected)
    assert not result.any_sent
    assert attempts == ["rejected"]
    assert recorded == []


def test_recovery_send_failure_does_not_overwrite_original_image_rejection():
    attempts = []
    original_rejection = ReplyRejected("image rejected")

    async def send_image(_payload):
        attempts.append("image")
        raise original_rejection

    async def send_text(_payload):
        attempts.append("text")
        raise OSError("recovery unavailable")

    result = asyncio.run(send_reply_parts(send_image, send_text, b"preview", continuation="full text"))

    assert not result.complete
    assert result.error is original_rejection
    assert isinstance(result.recovery_error, OSError)
    assert attempts == ["image", "text"]


def test_recording_failure_after_send_is_separate_from_transport_acceptance():
    sent = []

    async def send(payload):
        sent.append(payload)

    async def broken_audit(*args):
        raise OSError("audit store unavailable")

    text = "x" * 3500
    result = asyncio.run(send_reply_parts(
        send, send, b"image", text, on_image_sent=broken_audit, on_text_sent=broken_audit,
    ))
    assert result.complete
    assert result.error is None
    assert result.images_sent == 1
    assert result.text_chars == len(text)
    assert result.recording_failures == len(sent)
    assert sent[0] == b"image"
    assert "".join(sent[1:]) == text


@pytest.mark.parametrize("failure", ["false", "protocol", "network"])
def test_public_transport_partial_rejection_returns_exact_accepted_prefix(failure):
    from plugins.arteta_agent.response.transport import ReplyTransportDecision, choose_reply_transport
    from test_historical_properties import selected_functions

    sent = []
    recorded = []
    attempts = []
    text = "raw code <tag>[red]literal[/red]</tag> & formula $x*2$\r\n" * 80

    async def unavailable(*args, **kwargs):
        raise RuntimeError("no HTML")

    async def send(event, message):
        attempts.append(message)
        if len(sent) == 2:
            if failure == "network":
                raise OSError("acceptance unknown")
            return False if failure == "false" else {"status": "failed", "retcode": 100}
        sent.append(message)

    async def record(body):
        recorded.append(body)

    namespace = selected_functions("plugins/arteta_chat.py", ["send_agent_answer_message"], {
        "asyncio": asyncio, "choose_reply_transport": choose_reply_transport,
        "ReplyTransportDecision": ReplyTransportDecision, "html_to_image": unavailable,
        "style_tags_to_html": lambda body: "rendered preview differs from raw",
        "render_reply_bubble_fallback": lambda body: (b"bounded preview", body),
        "send_reply_parts": send_reply_parts,
        "open": lambda *args, **kwargs: __import__("io").StringIO(),
        "MessageSegment": SimpleNamespace(image=lambda value: ("image", value), text=lambda value: ("text", value)),
    })
    result = asyncio.run(namespace["send_agent_answer_message"](
        SimpleNamespace(send=send), None, text, [], on_text_sent=record,
    ))
    assert result.mode == "image"
    assert not result.delivery.complete
    assert result.delivery.images_sent == 1
    assert len(attempts) == 3
    assert recorded == [sent[1][1]]
    assert text.startswith(recorded[0])
    assert result.delivery.text_chars == len(recorded[0])


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("failure_after", [0, 1, 2])
def test_daily_report_partial_send_never_replays_body(tmp_path, monkeypatch, manual, failure_after):
    import aiosqlite
    import logging
    import sqlite3
    from datetime import date, datetime
    from test_historical_properties import selected_functions

    fixed_day = date(2025, 1, 2)
    fixed_timestamp = int(datetime.combine(fixed_day, datetime.min.time()).timestamp()) + 3600

    class FixedDate(date):
        @classmethod
        def today(cls):
            return fixed_day

    attempts = []
    accepted = []

    async def render(text):
        return b"image", text

    async def send(**kwargs):
        attempts.append(kwargs["message"])
        if len(accepted) == failure_after:
            raise OSError("delivery unknown")
        accepted.append(kwargs["message"])

    async def call_api(name, **kwargs):
        assert name == "send_group_msg"
        return await send(**kwargs)

    async def generate(rows):
        return "report" * 1000

    class Finished(Exception):
        pass

    async def finish(*args):
        raise Finished()

    monkeypatch.setattr(arteta_render, "render_cream_reply", render)
    db_path = str(tmp_path / "daily.db")
    bot = SimpleNamespace(send_group_msg=send, call_api=call_api)
    namespace = selected_functions("plugins/arteta_daily.py", ["init_db", "_fetch_human_summary_messages", "daily_summary_job", "handle_manual_summary"], {
        "aiosqlite": aiosqlite, "sqlite3": sqlite3,
        "time": SimpleNamespace(time=lambda: fixed_timestamp), "date": FixedDate, "datetime": datetime,
        "DB_PATH": db_path, "ADMIN_QQ": "admin", "SUMMARY_ENABLED": True,
        "is_bot_enabled": lambda: True,
        "is_muted": lambda group: False,
        "nonebot": SimpleNamespace(get_bots=lambda: {"bot": bot}),
        "logger": logging.getLogger("daily-partial"), "Bot": object, "GroupMessageEvent": object,
        "manual_cmd": SimpleNamespace(finish=finish), "generate_summary": generate,
        "send_cream_reply": send_cream_reply, "send_reply_parts": send_reply_parts,
        "report_incomplete_delivery": report_incomplete_delivery,
        "MessageSegment": __import__("nonebot.adapters.onebot.v11", fromlist=["MessageSegment"]).MessageSegment,
    })
    namespace["init_db"]()
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO daily_messages(user_id,group_id,nickname,message,timestamp) VALUES ('user','123','player','hello',?)",
            (fixed_timestamp,),
        )
    if manual:
        with pytest.raises(Finished):
            asyncio.run(namespace["handle_manual_summary"](bot, SimpleNamespace(group_id=123, get_user_id=lambda: "admin")))
    else:
        asyncio.run(namespace["daily_summary_job"]())
    assert len(accepted) == failure_after
    assert len(attempts) == failure_after + 1 + int(manual)
    assert sum(segment.type == "image" for segment in attempts) == 1
    if manual:
        notice = attempts[-1]
        assert notice.type == "text"
        assert "未能送达" in notice.data["text"]
        assert "report" not in notice.data["text"]
        if failure_after == 1:
            failed_report_chunk = attempts[1]
            assert failed_report_chunk.type == "text"
            assert attempts.count(failed_report_chunk) == 1
            assert attempts[2] is notice


def test_primary_image_records_raw_source_after_acceptance_not_html_preview():
    from plugins.arteta_agent.response.transport import ReplyTransportDecision, choose_reply_transport
    from test_historical_properties import selected_functions

    original = "[red]raw <literal> & $x*2$[/red]"
    sent = []
    recorded = []
    attempts = []

    async def render(html, **kwargs):
        attempts.append(html)
        return b"rendered primary image"

    async def send(event, message):
        sent.append(message)

    async def record(text):
        assert sent == [("image", b"rendered primary image")]
        recorded.append(text)

    namespace = selected_functions("plugins/arteta_chat.py", ["send_agent_answer_message"], {
        "choose_reply_transport": choose_reply_transport, "ReplyTransportDecision": ReplyTransportDecision,
        "html_to_image": render, "style_tags_to_html": lambda text: "<span>transformed preview</span>",
        "send_reply_parts": send_reply_parts,
        "MessageSegment": SimpleNamespace(image=lambda value: ("image", value), text=lambda value: ("text", value)),
    })
    result = asyncio.run(namespace["send_agent_answer_message"](
        SimpleNamespace(send=send), None, original, [], on_text_sent=record,
    ))
    assert result.delivery.complete
    assert attempts == ["<span>transformed preview</span>"]
    assert recorded == [original]
