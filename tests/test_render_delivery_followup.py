import asyncio
import logging
import os
import sqlite3
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from plugins import arteta_chat_delivery, arteta_render
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.response import artifacts
from plugins.arteta_agent.tools import link_analysis, render
from plugins.arteta_reply_delivery import (
    ReplyDeliveryResult, ReplyRateLimited, ReplyRejected, send_cream_reply,
    send_render_text_artifacts, send_reply_parts,
)
from test_historical_properties import selected_functions


@pytest.mark.parametrize("continuation", [None, "original body" * 200])
@pytest.mark.parametrize("revoked", [False, True])
def test_exhausted_definite_image_rate_limits_recover_text_under_fresh_gate(continuation, revoked):
    attempts, sent, sleeps = [], [], []
    body = continuation or "original body" * 200

    async def image(payload):
        attempts.append(payload)
        raise ReplyRateLimited("definitely not accepted")

    async def send(text):
        sent.append(text)

    async def sleep(delay):
        sleeps.append(delay)

    result = asyncio.run(send_reply_parts(
        image, send, b"png", continuation, image_recovery_text=body,
        can_send=lambda: not (revoked and len(attempts) == 3), sleep=sleep,
    ))
    assert attempts == [b"png"] * 3 and sleeps == [0.1, 0.3]
    assert result.images_sent == 0
    assert result.complete is (not revoked)
    assert result.text_chars == (0 if revoked else len(body))
    assert "".join(sent) == ("" if revoked else body)


@pytest.mark.parametrize("kind", ["daily", "weekly"])
@pytest.mark.parametrize("guard", ["mute", "power"])
def test_scheduled_report_rechecks_permission_between_actual_image_and_chunks(monkeypatch, tmp_path, kind, guard):
    from nonebot.adapters.onebot.v11 import MessageSegment

    root = Path(__file__).resolve().parents[1]
    enabled, muted, sent, attempted = [True], set(), [], []
    body = "report body" * 500

    async def render_reply(text):
        return b"png", body

    diagnostic_renderer = AsyncMock(return_value=(b"png", body, None))
    monkeypatch.setattr(arteta_render, "render_cream_reply_with_error", diagnostic_renderer)

    async def send_group_msg(group_id, message):
        attempted.append((group_id, message))
        assert enabled[0] and str(group_id) not in muted
        sent.append((group_id, message))
        if guard == "power":
            enabled[0] = False
        else:
            muted.add(str(group_id))

    async def call_api(name, **arguments):
        assert name == "send_group_msg"
        return await send_group_msg(**arguments)

    bot = SimpleNamespace(self_id="bot-id", send_group_msg=send_group_msg, call_api=call_api)
    namespace = {
        "nonebot": SimpleNamespace(get_bots=lambda: {"bot": bot}), "date": date,
        "datetime": datetime, "logger": logging.getLogger("scheduled-guard"),
        "is_bot_enabled": lambda: enabled[0], "is_muted": lambda group: group in muted,
        "render_cream_reply": render_reply, "send_reply_parts": send_reply_parts,
        "send_cream_reply": send_cream_reply,
        "MessageSegment": MessageSegment,
    }
    if kind == "weekly":
        selected_functions(str(root / "plugins/arteta_weekly.py"), ["publish_to_groups"], namespace)
        asyncio.run(namespace["publish_to_groups"](body, group_ids=[123]))
    else:
        path = tmp_path / "daily.db"
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TABLE daily_messages (user_id TEXT, group_id TEXT, nickname TEXT, message TEXT, timestamp INTEGER)")
            conn.execute("CREATE TABLE daily_assistant_ids (user_id TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO daily_messages VALUES ('player-id','123','player','hello',?)", (int(time.time()),))
        async def summary(messages):
            return body

        namespace.update({"aiosqlite": aiosqlite, "DB_PATH": str(path), "SUMMARY_ENABLED": True, "generate_summary": summary})
        selected_functions(str(root / "plugins/arteta_daily.py"), ["_fetch_human_summary_messages", "daily_summary_job"], namespace)
        asyncio.run(namespace["daily_summary_job"]())
    assert len(sent) == 1
    assert attempted == sent and len(attempted) == 1
    assert str(sent[0][0]) == "123"
    assert sent[0][1].type == "image"
    if kind == "daily":
        diagnostic_renderer.assert_awaited_once()


def test_daily_summary_selection_excludes_bot_by_sender_id_but_keeps_arteta_nickname(tmp_path):
    root = Path(__file__).resolve().parents[1]
    path = tmp_path / "summary.db"
    now = int(time.time())
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE daily_messages (user_id TEXT, group_id TEXT, nickname TEXT, message TEXT, timestamp INTEGER)")
        conn.execute("CREATE TABLE daily_assistant_ids (user_id TEXT PRIMARY KEY)")
        conn.executemany(
            "INSERT INTO daily_messages VALUES (?, 'group', ?, ?, ?)",
            [("human-id", "Arteta", "human message", now), ("bot-id", "Arteta", "assistant reply", now + 1)],
        )
        conn.execute("INSERT INTO daily_assistant_ids VALUES ('bot-id')")

    namespace = {"aiosqlite": aiosqlite}
    selected_functions(str(root / "plugins/arteta_daily.py"), ["_fetch_human_summary_messages"], namespace)

    async def read_summary_input():
        async with aiosqlite.connect(str(path)) as db:
            return await namespace["_fetch_human_summary_messages"](db, "group", now - 1, now + 2, [])

    rows = asyncio.run(read_summary_input())
    assert [tuple(row) for row in rows] == [("Arteta", "human message", now)]


def test_snapshot_reuses_actual_safe_root_and_css_with_private_canonical_and_redirect_denied(monkeypatch, tmp_path):
    from test_arteta_agent_web_security import _FakeStreamResponse, _public_dns
    import socket

    root = "https://public.example/article"
    css = "https://public.example/style.css"
    redirect = "https://public.example/private.css"
    pinned_root = "https://93.184.216.34/article"
    pinned_css = "https://93.184.216.34/style.css"
    pinned_redirect = "https://93.184.216.34/private.css"
    calls, routes = [], []
    handlers = []

    class Client:
        def stream(self, method, url, **arguments):
            calls.append(url)
            if url == pinned_redirect:
                return _FakeStreamResponse(url, 302, {"location": "http://127.0.0.1/private.css"})
            content_type = "text/css; charset=utf-8" if url == pinned_css else "text/html"
            body = b"body { color: green; }" if url == css else b'<html><link rel="canonical" href="http://127.0.0.1/secret"><link rel="stylesheet" href="style.css"><p>root evidence</p></html>'
            return _FakeStreamResponse(url, headers={"content-type": content_type}, body=body)

    page = AsyncMock()
    page.screenshot.return_value = b"png"
    browser = AsyncMock()
    browser.new_page.return_value = page

    async def route(pattern, handler):
        handlers.append(handler)

    async def navigate(url, **arguments):
        assert url == root
        for target in (root, css, redirect):
            request = AsyncMock()
            request.request.url = target
            request.request.method = "GET"
            await handlers[0](request)
            routes.append(request)

    page.route.side_effect = route
    page.goto.side_effect = navigate
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(socket, "getaddrinfo", _public_dns)
    from plugins.arteta_agent.tools.web import fetch
    monkeypatch.setattr(fetch, "_http_client", lambda: Client())
    monkeypatch.setattr(arteta_render, "_get_browser", AsyncMock(return_value=browser))
    result = asyncio.run(link_analysis.analyze_links(ToolContext(None, None, "user", "group"), url=root))
    assert "root evidence" in result
    assert calls == [
        "https://93.184.216.34/article", "https://93.184.216.34/style.css",
        "https://93.184.216.34/private.css",
    ]
    assert routes[0].fulfill.call_args.kwargs["body"].startswith("<html>")
    assert routes[1].fulfill.call_args.kwargs["content_type"] == "text/css; charset=utf-8"
    routes[2].abort.assert_awaited_once()
    assert browser.new_page.call_args.kwargs["java_script_enabled"] is False
    assert browser.new_page.call_args.kwargs["service_workers"] == "block"


@pytest.mark.parametrize("tool", ["markdown", "tactical"])
def test_oversize_continuation_is_rejected_before_render_or_artifact_write(monkeypatch, tmp_path, tool):
    monkeypatch.chdir(tmp_path)
    forbidden = AsyncMock(side_effect=AssertionError("must reject before rendering"))
    monkeypatch.setattr(arteta_render, "render_cream_reply", forbidden)
    monkeypatch.setattr(arteta_render, "render_reply_bubble_fallback", lambda text: pytest.fail("must reject before rendering"))
    ctx = ToolContext(None, None, "user", "group")
    body = "中" * (artifacts.MAX_RENDER_CONTINUATION_BYTES // 3 + 1)
    result = asyncio.run(render.render_markdown_to_image(ctx, body)) if tool == "markdown" else render.render_text_to_tactical_board(ctx, body)
    assert "[RenderContinuationLimit]" in result
    assert "TextArtifact" not in result and "RenderedImage" not in result
    assert not (tmp_path / "artifacts").exists()


def test_owned_continuation_capacity_retains_current_collection_and_only_expires_owned_names(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "artifacts/agent_tools"
    ctx = ToolContext(None, None, "user", "group", request_id="current")
    path = Path(artifacts.write_render_text_artifact(ctx, "current dashboard continuation", root))
    unrelated = root / "user_notes.txt"
    unrelated.write_text("preserve", encoding="utf-8")
    os.utime(unrelated, (0, 0))
    monkeypatch.setattr(artifacts, "MAX_RENDER_CONTINUATION_FILES", 1)
    with pytest.raises(OSError, match="capacity"):
        artifacts.write_render_text_artifact(ToolContext(None, None, "other", "other"), "next", root)
    assert artifacts.resolve_render_text_artifact(ctx, path).read_text() == "current dashboard continuation"
    os.utime(path, (0, 0))
    replacement = artifacts.write_render_text_artifact(ctx, "next", root)
    assert not path.exists()
    assert Path(replacement).read_text() == "next"
    assert unrelated.read_text() == "preserve"


def test_active_continuation_survives_expiry_scan_until_consumed(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "artifacts/agent_tools"
    ctx = ToolContext(None, None, "user", "group", request_id="in-flight")
    path = Path(artifacts.write_render_text_artifact(ctx, "still needed", root))
    assert artifacts.activate_render_text_artifact(ctx, path) == path.resolve()
    os.utime(path, (0, 0))

    replacement = artifacts.write_render_text_artifact(ctx, "new result", root)

    assert path.exists()
    assert artifacts.resolve_render_text_artifact(ctx, path).read_text() == "still needed"
    artifacts.release_render_text_artifact(ctx, path)
    assert not path.exists()
    assert Path(replacement).read_text() == "new result"


def test_quota_scan_does_not_delete_files_in_symlinked_snapshot_directory(tmp_path):
    root = tmp_path / "agent_tools"
    root.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    old_file = external / ("link_snapshot_" + "a" * 32 + ".png.txt")
    old_file.write_text("unowned", encoding="utf-8")
    os.utime(old_file, (0, 0))
    try:
        (root / "link_snapshots").symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable")
    ctx = ToolContext(None, None, "user", "group")
    artifacts.write_render_text_artifact(ctx, "current", root)
    assert old_file.read_text() == "unowned"


def test_release_waits_for_quota_scan_and_does_not_break_concurrent_write(monkeypatch, tmp_path):
    import threading

    monkeypatch.chdir(tmp_path)
    root = tmp_path / "artifacts/agent_tools"
    ctx = ToolContext(None, None, "user", "group", request_id="racing")
    original_path = Path(artifacts.write_render_text_artifact(ctx, "old", root))
    assert artifacts.activate_render_text_artifact(ctx, original_path) == original_path.resolve()
    scan_entered = threading.Event()
    allow_scan = threading.Event()
    original_stat = Path.stat

    def blocked_stat(candidate, *args, **kwargs):
        if candidate == original_path and not scan_entered.is_set():
            scan_entered.set()
            assert allow_scan.wait(2)
        return original_stat(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", blocked_stat)
    outcomes = []

    def write_replacement():
        outcomes.append(artifacts.write_render_text_artifact(ctx, "new", root))

    writer = threading.Thread(target=write_replacement)
    writer.start()
    assert scan_entered.wait(2)
    releaser = threading.Thread(target=artifacts.release_render_text_artifact, args=(ctx, original_path))
    releaser.start()
    allow_scan.set()
    writer.join(2)
    releaser.join(2)

    assert not writer.is_alive() and not releaser.is_alive()
    assert len(outcomes) == 1 and Path(outcomes[0]).read_text() == "new"
    assert not original_path.exists()


def test_owned_continuation_storage_byte_cap_never_evicts_live_scope(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "artifacts/agent_tools"
    ctx = ToolContext(None, None, "user", "group")
    monkeypatch.setattr(artifacts, "MAX_RENDER_CONTINUATION_STORAGE_BYTES", 4)
    path = artifacts.write_render_text_artifact(ctx, "four", root)
    with pytest.raises(OSError, match="capacity"):
        artifacts.write_render_text_artifact(ctx, "x", root)
    assert Path(path).read_bytes() == b"four"
    assert len(list(root.glob("*.txt"))) == 1


def test_owned_continuation_is_retired_after_partial_attempt_without_replay(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    ctx = ToolContext(None, None, "user", "group", request_id="request")
    path = Path(artifacts.write_render_text_artifact(ctx, "original" * 500, "artifacts/agent_tools"))
    sent = []

    async def send(text):
        sent.append(text)

    artifacts.release_render_text_artifact(ToolContext(None, None, "user", "other", request_id="request"), path)
    assert path.exists()
    partial = asyncio.run(send_render_text_artifacts(send, [str(path)], ctx, send_allowed=lambda: len(sent) < 1))
    assert not partial.complete and not path.exists()
    accepted = list(sent)
    sent.clear()
    repeated = asyncio.run(send_render_text_artifacts(send, [str(path)], ctx, notify_incomplete=False))
    assert not repeated.complete and sent == []
    assert accepted == [("original" * 500)[:1600]]


def test_cleanup_failure_is_recording_failure_without_replaying_accepted_text(monkeypatch, tmp_path, caplog):
    monkeypatch.chdir(tmp_path)
    ctx = ToolContext(None, None, "user", "group")
    path = artifacts.write_render_text_artifact(ctx, "private accepted body", "artifacts/agent_tools")
    sent = []

    async def send(text):
        sent.append(text)

    def unavailable(*args):
        raise OSError("private file detail")

    monkeypatch.setattr(artifacts, "release_render_text_artifact", unavailable)
    result = asyncio.run(send_render_text_artifacts(send, [path], ctx))
    assert result.complete and result.recording_failures == 1
    assert sent == ["private accepted body"]
    assert "OSError" in caplog.text and "private file detail" not in caplog.text


def test_partial_text_artifact_attempts_one_bounded_notice_without_body_replay(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    ctx = ToolContext(None, None, "user", "group")
    path = artifacts.write_render_text_artifact(ctx, "body" * 1000, "artifacts/agent_tools")
    sent, attempts = [], []

    async def send(text):
        attempts.append(text)
        if len(attempts) == 2:
            raise OSError("ambiguous acceptance")
        sent.append(text)

    result = asyncio.run(send_render_text_artifacts(send, [path], ctx, send_allowed=lambda: True))
    assert not result.complete
    assert result.text_chars == len(sent[0]) and sent[0] == "body" * 400
    assert len(attempts) == 3 and "未能送达" in sent[-1]
    assert not Path(path).exists()


def test_actual_chat_flush_retains_delivery_start_timestamp_before_interleaved_user(monkeypatch, tmp_path):
    from test_chat_historical_properties import run_delayed_chat_case

    db_path = tmp_path / "history.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE daily_messages (id INTEGER PRIMARY KEY, user_id TEXT, group_id TEXT, nickname TEXT, message TEXT, timestamp INTEGER)")
    clock = [100]
    monkeypatch.setattr(arteta_chat_delivery, "time", SimpleNamespace(time=lambda: clock[0]))
    namespace = selected_functions("plugins/arteta_chat.py", ["_strip_context_style_tags", "save_bot_reply_to_daily_messages", "get_recent_group_messages"], {
        "aiosqlite": aiosqlite, "time": time, "re": __import__("re"), "DB_PATH": str(db_path), "RECENT_GROUP_CONTEXT_LIMIT": 15,
    })

    async def interleave():
        if clock[0] == 100:
            async with aiosqlite.connect(db_path) as conn:
                await conn.execute("INSERT INTO daily_messages VALUES (1,'later-user','group','later','later user message',101)")
                await conn.commit()
            clock[0] = 200

    case = run_delayed_chat_case(tmp_path, monkeypatch, main_body="accepted main" * 300, artifact_body="accepted artifact", history_writer=namespace["save_bot_reply_to_daily_messages"], history_reader=interleave)
    rows = asyncio.run(namespace["get_recent_group_messages"]("group"))
    assert [row["user_id"] for row in rows] == ["bot", "later-user"]
    assert rows[0]["timestamp"] == 100 and rows[1]["timestamp"] == 101
    assert rows[0]["message"] == case["main_body"] + case["artifact_body"]
    assert len(case["saved"]) == 1 and case["ctx"].extra["reply_delivery_result"].complete


def test_chat_history_timestamp_is_captured_after_render_before_transport(monkeypatch):
    from plugins.arteta_chat_delivery import deliver_chat_reply

    clock = [100]
    timestamps = []
    monkeypatch.setattr(arteta_chat_delivery, "time", SimpleNamespace(time=lambda: clock[0]))
    ctx = ToolContext(None, None, "user", "group")

    async def send_main(record_text, delivery_started):
        clock[0] = 150
        result = await send_reply_parts(
            None, AsyncMock(), continuation="answer", on_text_sent=record_text,
            on_delivery_start=delivery_started,
        )
        return SimpleNamespace(delivery=result)

    async def record_history(text, timestamp):
        timestamps.append((text, timestamp))
        return 1

    async def record_memory(_text):
        return None

    result = asyncio.run(deliver_chat_reply(
        ctx, "answer", [], [], send_main, AsyncMock(), AsyncMock(), lambda _path: None,
        lambda: True, record_history, record_memory,
    ))

    assert result.complete
    assert timestamps == [("answer", 150)]


def test_link_artifacts_resolve_from_stable_root_when_cwd_differs(monkeypatch, tmp_path):
    from typing import Optional

    chat = selected_functions("plugins/arteta_chat.py", ["_is_relative_to", "_resolve_agent_image_artifact"], {
        "Path": Path, "Optional": Optional, "agent_artifact_root": lambda: root,
    })

    root = tmp_path / "project" / "artifacts" / "agent_tools"
    link_root = root / "link_snapshots"
    other_cwd = tmp_path / "worker"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    monkeypatch.setattr(artifacts, "agent_artifact_root", lambda: root)
    monkeypatch.setattr(link_analysis, "SNAPSHOT_DIR", str(link_root))
    ctx = ToolContext(None, None, "user", "group", request_id="request")
    image_path = link_root / "link_snapshot_0123456789abcdef0123456789abcdef.png"
    image_path.parent.mkdir(parents=True)
    image_path.write_bytes(b"png")
    text_path = artifacts.write_render_text_artifact(ctx, "continuation", link_root,
                                                      name=image_path.name + ".txt")

    artifacts.register_image_artifact(ctx, image_path, link_root)
    assert chat["_resolve_agent_image_artifact"](str(image_path), ctx) == image_path.resolve()
    assert artifacts.resolve_render_text_artifact(ctx, text_path) == Path(text_path).resolve()


def test_daily_user_event_and_explicit_history_writer_timestamps_are_preserved(tmp_path):
    from test_historical_properties import selected_functions

    path = tmp_path / "same-event.db"
    chat = selected_functions("plugins/arteta_chat.py", ["_strip_context_style_tags", "save_bot_reply_to_daily_messages"], {
        "aiosqlite": aiosqlite, "time": time, "re": __import__("re"), "DB_PATH": str(path),
    })
    daily = selected_functions("plugins/arteta_daily.py", ["record_message"], {
        "aiosqlite": aiosqlite, "time": time, "DB_PATH": str(path), "logger": logging.getLogger("test-daily"),
        "Bot": object, "GroupMessageEvent": object,
    })
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE daily_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, group_id TEXT, nickname TEXT, message TEXT, timestamp INTEGER)")
    event = SimpleNamespace(
        time=100, group_id=123, get_user_id=lambda: "user",
        get_message=lambda: SimpleNamespace(extract_plain_text=lambda: "prompt"),
        sender=SimpleNamespace(card="player", nickname="player"),
    )

    async def store_both():
        await daily["record_message"](None, event)
        await chat["save_bot_reply_to_daily_messages"]("bot", "123", "Arteta", "answer", timestamp=100)

    asyncio.run(store_both())
    with sqlite3.connect(path) as db:
        rows = db.execute("SELECT user_id,message,timestamp FROM daily_messages ORDER BY timestamp,id").fetchall()
        assistant_ids = db.execute("SELECT user_id FROM daily_assistant_ids").fetchall()
    assert rows == [("user", "prompt", 100), ("bot", "answer", 100)]
    assert assistant_ids == [("bot",)]


def test_reversed_generation_completion_keeps_actual_delivery_order_and_association(tmp_path, monkeypatch):
    from plugins.arteta_chat_delivery import deliver_chat_reply

    path = tmp_path / "delivery-order.db"
    clock = [103]
    sent, memories = [], []
    monkeypatch.setattr(arteta_chat_delivery, "time", SimpleNamespace(time=lambda: clock[0]))
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE daily_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, group_id TEXT, nickname TEXT, message TEXT, timestamp INTEGER)")
        db.executemany(
            "INSERT INTO daily_messages(user_id,group_id,nickname,message,timestamp) VALUES(?,?,?,?,?)",
            [("u1", "g", "one", "question one", 101), ("u2", "g", "two", "question two", 102)],
        )

    async def record_history(text, timestamp):
        with sqlite3.connect(path) as db:
            cursor = db.execute(
                "INSERT INTO daily_messages(user_id,group_id,nickname,message,timestamp) VALUES(?,?,?,?,?)",
                ("bot", "g", "Arteta", text, timestamp),
            )
            return cursor.lastrowid

    released = asyncio.Event()

    async def send_text(text):
        sent.append(text)
        if text == "answer two":
            released.set()
        return None

    async def deliver_answer(user_id, timestamp, answer, ready, released):
        context = ToolContext(None, None, user_id, "g", extra={"request_timestamp": timestamp})
        if user_id == "u1":
            ready.set()
            await released.wait()
            clock[0] = 104
        else:
            await ready.wait()

        async def record_memory(text):
            memories.append((user_id, text))

        async def send_main(on_text_sent, on_delivery_start):
            result = await send_reply_parts(
                None, send_text, continuation=answer, on_text_sent=on_text_sent,
                on_delivery_start=on_delivery_start,
            )
            return SimpleNamespace(delivery=result)

        result = await deliver_chat_reply(
            context, answer, [], [], send_main, send_text, send_text, lambda _: None,
            lambda: True, record_history, record_memory,
        )
        return result

    async def run():
        ready = asyncio.Event()
        results = await asyncio.gather(
            deliver_answer("u1", 101, "answer one", ready, released),
            deliver_answer("u2", 102, "answer two", ready, released),
        )
        assert all(result.complete for result in results)

    asyncio.run(run())
    with sqlite3.connect(path) as db:
        rows = db.execute("SELECT user_id,message,timestamp FROM daily_messages ORDER BY timestamp,id").fetchall()
    assert rows == [
        ("u1", "question one", 101), ("u2", "question two", 102),
        ("bot", "answer two", 103), ("bot", "answer one", 104),
    ]
    assert sent == ["answer two", "answer one"]
    assert memories == [("u2", "answer two"), ("u1", "answer one")]


def test_actual_main_partial_delivery_reports_once_without_replay_or_notice_in_memory(monkeypatch, tmp_path):
    from test_chat_historical_properties import run_delayed_chat_case

    case = run_delayed_chat_case(tmp_path, monkeypatch, transport_failure=True, stop_after=2,
                                 fail_once=True, main_body="main" * 1000, artifact_body="tool result")
    result = case["ctx"].extra["reply_delivery_result"]
    assert not result.complete and result.text_chars == 1600 + len(case["artifact_body"])
    assert case["attempts"].count(("image", b"preview")) == 1
    assert len(case["attempts"]) == 5
    assert case["sent"][1] == ("text", case["main_body"][:1600])
    assert "未能送达" in case["sent"][-1][1]
    assert case["saved"] == [case["main_body"][:1600] + case["artifact_body"]]
    assert case["memories"] == [case["main_body"][:1600]]
    assert case["sent"][-2] == ("text", case["artifact_body"])


def test_ambiguous_image_transport_does_not_replay_registered_full_text_sidecar(tmp_path):
    from plugins.arteta_chat_delivery import deliver_chat_reply

    ctx = ToolContext(None, None, "user", "group", request_id="ambiguous-image")
    image_path = tmp_path / "preview.png"
    image_path.write_bytes(b"png")
    continuation = "long source text that may already have been delivered"
    text_path = artifacts.write_render_text_artifact(ctx, continuation, tmp_path)
    artifacts.register_image_artifact(
        ctx, image_path, tmp_path, recovery_text=continuation, recovery_artifact=text_path,
    )
    attempted, text_payloads = [], []

    async def send_main(_record_text, _delivery_started):
        return SimpleNamespace(delivery=ReplyDeliveryResult())

    async def send_image(_payload):
        attempted.append("image")
        raise OSError("acceptance unknown")

    async def send_text(text):
        text_payloads.append(text)

    async def record_history(_text, _timestamp):
        return 1

    async def record_memory(_text):
        return None

    result = asyncio.run(deliver_chat_reply(
        ctx, continuation, [str(image_path)], [text_path], send_main, send_image, send_text,
        lambda path: artifacts.resolve_image_artifact(ctx, path), lambda: True,
        record_history, record_memory,
    ))

    assert not result.complete
    assert attempted == ["image"]
    assert text_payloads
    assert all(continuation not in text for text in text_payloads)
    assert artifacts.resolve_render_text_artifact(ctx, text_path) is None
    assert not Path(text_path).exists()


def test_recovery_cleanup_failure_is_recorded_without_raising_after_acceptance(monkeypatch, tmp_path):
    from plugins.arteta_chat_delivery import deliver_chat_reply

    ctx = ToolContext(None, None, "user", "group", request_id="cleanup-failure")
    image_path = tmp_path / "preview.png"
    image_path.write_bytes(b"png")
    body = "recovered source text"
    sidecar = artifacts.write_render_text_artifact(ctx, "omitted tail", tmp_path)
    artifacts.register_image_artifact(ctx, image_path, tmp_path, recovery_text=body, recovery_artifact=sidecar)
    assert artifacts.resolve_image_recovery(ctx, image_path) == (body, sidecar)
    sent = []

    async def send_main(_record_text, _delivery_started):
        return SimpleNamespace(delivery=ReplyDeliveryResult())

    async def reject_image(_payload):
        raise ReplyRejected("definite rejection")

    async def send_text(text):
        sent.append(text)

    async def record_history(_text, _timestamp):
        return 1

    async def record_memory(_text):
        pass

    monkeypatch.setattr(artifacts, "release_render_text_artifact", lambda *_: (_ for _ in ()).throw(OSError("cleanup failed")))
    result = asyncio.run(deliver_chat_reply(
        ctx, body, [str(image_path)], [sidecar], send_main, reject_image, send_text,
        lambda path: artifacts.resolve_image_artifact(ctx, path), lambda: True,
        record_history, record_memory,
    ))

    assert result.complete and result.images_sent == 0
    assert result.recording_failures == 1
    assert sent == [body]
    assert artifacts.resolve_render_text_artifact(ctx, sidecar) is None


def test_partial_continuation_delivery_retires_unconsumed_request_artifacts(tmp_path):
    from plugins.arteta_chat_delivery import deliver_chat_reply

    ctx = ToolContext(None, None, "user", "group", request_id="retire-all")
    paths = [artifacts.write_render_text_artifact(ctx, text, tmp_path) for text in ("first", "second", "third")]
    attempts = []

    async def send_main(_record_text, _delivery_started):
        return SimpleNamespace(delivery=ReplyDeliveryResult())

    async def send_text(text):
        attempts.append(text)
        return len(attempts) == 1

    async def record_history(_text, _timestamp):
        return 1

    async def record_memory(_text):
        pass

    result = asyncio.run(deliver_chat_reply(
        ctx, "main", [], paths, send_main, send_text, send_text, lambda unused: None,
        lambda: True, record_history, record_memory,
    ))

    assert not result.complete and attempts[:2] == ["first", "second"]
    assert "未能送达" in attempts[-1]
    assert all(artifacts.resolve_render_text_artifact(ctx, path) is None for path in paths)
    assert all(not Path(path).exists() for path in paths)


def test_algorithm_delivery_records_memory_only_after_history_receipt():
    from plugins.arteta_chat_delivery import deliver_algorithm_reply

    async def run(history_result):
        ctx = ToolContext(None, None, "user", "group", request_id="algorithm-history")
        sent, history, memories = [], [], []

        async def send_image(_payload):
            sent.append("image")

        async def send_text(text):
            sent.append(text)

        async def write_history(text, timestamp):
            history.append((text, timestamp))
            return history_result

        async def write_memory(text):
            memories.append(text)

        result = await deliver_algorithm_reply(
            ctx, "answer", b"png", None, send_image, send_text, lambda: True,
            write_memory, image_complete=True, record_history=write_history,
        )
        return result, sent, history, memories

    no_receipt, sent, history, memories = asyncio.run(run(None))
    assert sent == ["image"]
    assert history and history[0][0] == "answer"
    assert memories == []
    assert no_receipt.recording_failures == 0

    persisted, _, history, memories = asyncio.run(run(1))
    assert history and memories == ["answer"]
    assert persisted.recording_failures == 0


def test_private_chat_delivery_records_accepted_memory_without_group_history():
    from plugins.arteta_chat_delivery import deliver_chat_reply

    ctx = ToolContext(None, None, "private-user", "private", request_id="private-memory")
    sent, memories = [], []

    async def send_main(on_text_sent, on_delivery_started):
        result = await send_reply_parts(None, send_text, continuation="accepted private answer",
                                        on_text_sent=on_text_sent,
                                        on_delivery_start=on_delivery_started)
        return SimpleNamespace(delivery=result)

    async def send_text(text):
        sent.append(text)

    async def record_memory(text):
        memories.append(text)

    result = asyncio.run(deliver_chat_reply(
        ctx, "accepted private answer", [], [], send_main, send_text, send_text,
        lambda unused: None, lambda: True, None, record_memory,
    ))

    assert result.complete and sent == ["accepted private answer"]
    assert memories == ["accepted private answer"]


def test_chat_receipt_preserves_separate_recovery_failure():
    from plugins.arteta_chat_delivery import AcceptedReplyReceipt

    ctx = ToolContext(None, None, "user", "group")
    receipt = AcceptedReplyReceipt(ctx, "answer", AsyncMock())
    original = ReplyRateLimited("image rejected")
    recovery = OSError("text recovery failed")
    receipt.include(ReplyDeliveryResult(error=original, recovery_error=recovery))

    assert receipt.result.error is original
    assert receipt.result.recovery_error is recovery


def test_daily_summary_persists_observed_bot_ids_but_does_not_guess_legacy_by_name(tmp_path):
    root = Path(__file__).resolve().parents[1]
    path = tmp_path / "assistant-ids.db"
    now = int(time.time())
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE daily_messages (user_id TEXT, group_id TEXT, nickname TEXT, message TEXT, timestamp INTEGER)")
        conn.execute("CREATE TABLE daily_assistant_ids (user_id TEXT PRIMARY KEY)")
        conn.executemany(
            "INSERT INTO daily_messages VALUES (?, 'group', 'Arteta', ?, ?)",
            [("observed-bot", "known assistant", now), ("unknown-old-id", "unclassified legacy", now + 1),
             ("human-id", "human named Arteta", now + 2)],
        )
    namespace = {"aiosqlite": aiosqlite}
    selected_functions(str(root / "plugins/arteta_daily.py"), ["_fetch_human_summary_messages"], namespace)

    async def query_once(bot_ids):
        async with aiosqlite.connect(str(path)) as db:
            return await namespace["_fetch_human_summary_messages"](db, "group", now - 1, now + 3, bot_ids)

    first = asyncio.run(query_once(["observed-bot"]))
    second = asyncio.run(query_once([]))
    assert [row[1] for row in first] == ["unclassified legacy", "human named Arteta"]
    assert [row[1] for row in second] == ["unclassified legacy", "human named Arteta"]
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT user_id FROM daily_assistant_ids").fetchall() == [("observed-bot",)]


def test_connect_backfills_current_bot_before_summary_selection(tmp_path):
    path = tmp_path / "assistant-backfill.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE daily_messages (id INTEGER PRIMARY KEY, user_id TEXT, group_id TEXT, nickname TEXT, message TEXT, timestamp INTEGER)")
        conn.execute("CREATE TABLE daily_assistant_ids (user_id TEXT PRIMARY KEY)")
        conn.executemany("INSERT INTO daily_messages VALUES (?, ?, 'group', 'Arteta', ?, 1)", [
            (1, "human", "first"), (2, "bot", "historical assistant"), (3, "human", "second"),
        ])
    namespace = {"aiosqlite": aiosqlite, "DB_PATH": str(path)}
    source = str(Path(__file__).resolve().parents[1] / "plugins/arteta_daily.py")
    selected_functions(source, ["record_daily_assistant_identity", "_fetch_human_summary_messages"], namespace)

    async def connected():
        await namespace["record_daily_assistant_identity"](SimpleNamespace(self_id="bot"))
        async with aiosqlite.connect(str(path)) as db:
            return await namespace["_fetch_human_summary_messages"](db, "group", 0, 2, [])

    assert [row[1] for row in asyncio.run(connected())] == ["first", "second"]


def test_daily_summary_query_uses_single_atomic_assistant_filter_with_concurrent_reply(tmp_path):
    root = Path(__file__).resolve().parents[1]
    path = tmp_path / "summary-snapshot.db"
    now = int(time.time())
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE daily_messages (user_id TEXT, group_id TEXT, nickname TEXT, message TEXT, timestamp INTEGER)")
        conn.execute("CREATE TABLE daily_assistant_ids (user_id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO daily_messages VALUES ('human','group','player','hello',?)", (now,))
    namespace = {"aiosqlite": aiosqlite}
    selected_functions(str(root / "plugins/arteta_daily.py"), ["_fetch_human_summary_messages"], namespace)

    class InterleavingDb:
        def __init__(self, db):
            self.db = db
            self.writer = None
            self.writer_done = asyncio.Event()

        async def execute(self, sql, params=()):
            if sql.lstrip().startswith("SELECT") and self.writer is None:
                async def insert_reply():
                    async with aiosqlite.connect(str(path)) as writer:
                        await writer.execute("INSERT INTO daily_assistant_ids VALUES ('late-bot')")
                        await writer.execute(
                            "INSERT INTO daily_messages VALUES ('late-bot','group','Arteta','late reply',?)", (now + 1,),
                        )
                        await writer.commit()
                    self.writer_done.set()

                self.writer = asyncio.create_task(insert_reply())
                await asyncio.sleep(0)
            return await self.db.execute(sql, params)

        async def commit(self):
            return await self.db.commit()

        async def rollback(self):
            return await self.db.rollback()

    async def run_query():
        async with aiosqlite.connect(str(path)) as db:
            wrapped = InterleavingDb(db)
            rows = await namespace["_fetch_human_summary_messages"](
                wrapped, "group", now - 1, now + 2, ["current-bot"],
            )
            await asyncio.wait_for(wrapped.writer_done.wait(), timeout=2)
            await wrapped.writer
            return rows

    rows = asyncio.run(run_query())
    assert [tuple(row) for row in rows] == [("player", "hello", now)]
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT user_id FROM daily_assistant_ids ORDER BY user_id").fetchall() == [
            ("current-bot",), ("late-bot",),
        ]

    async def read_after_writer_commit():
        async with aiosqlite.connect(str(path)) as db:
            return await namespace["_fetch_human_summary_messages"](db, "group", now - 1, now + 2, [])

    assert asyncio.run(read_after_writer_commit()) == [("player", "hello", now)]


def test_chat_receipt_helper_import_is_pure_in_fresh_process():
    script = """
import builtins
original = builtins.__import__
def guarded(name, *args, **kwargs):
    if name.split('.')[0] in {'nonebot', 'playwright', 'matplotlib'}:
        raise AssertionError(name)
    return original(name, *args, **kwargs)
builtins.__import__ = guarded
import plugins.arteta_chat_delivery
"""
    subprocess.run([sys.executable, "-c", script], check=True, capture_output=True)
