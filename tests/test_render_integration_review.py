import ast
import asyncio
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from dashboard.api.services.sqlite_service import SQLiteService
from plugins import arteta_render
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.response import artifacts
from plugins.arteta_reply_delivery import (
    ReplyRateLimited, ReplyRejected, finish_cream_reply,
)
from test_historical_properties import selected_functions


@pytest.mark.parametrize("boundary", ["symlink", "mount"])
def test_quota_scan_skips_external_snapshot_storage_without_platform_symlinks(tmp_path, monkeypatch, boundary):
    root = tmp_path / "agent_tools"
    snapshots = root / "link_snapshots"
    snapshots.mkdir(parents=True)
    unrelated = snapshots / ("link_snapshot_" + "a" * 32 + ".png.txt")
    unrelated.write_text("unowned mounted data", encoding="utf-8")
    os.utime(unrelated, (0, 0))
    original_mode = unrelated.stat().st_mode
    if boundary == "symlink":
        original = Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", lambda path: path == snapshots or original(path))
    else:
        original = os.path.ismount
        monkeypatch.setattr(os.path, "ismount", lambda path: Path(path) == snapshots or original(path))
    monkeypatch.setattr(artifacts, "MAX_RENDER_CONTINUATION_FILES", 1)
    ctx = ToolContext(None, None, "user", "group")

    created = Path(artifacts.write_render_text_artifact(ctx, "current reply", root))

    assert created.read_text(encoding="utf-8") == "current reply"
    assert unrelated.read_text(encoding="utf-8") == "unowned mounted data"
    assert unrelated.stat().st_mtime == 0
    assert unrelated.stat().st_mode == original_mode
    with pytest.raises(OSError, match="local owned directory"):
        artifacts.write_render_text_artifact(ctx, "must not write outside", snapshots)
    assert list(snapshots.iterdir()) == [unrelated]


def test_connection_backfill_excludes_historical_bot_rows_from_dashboard_before_new_reply(tmp_path):
    database = tmp_path / "history.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE players (user_id TEXT, group_id TEXT, nickname TEXT, level TEXT, favorability INTEGER, last_seen TEXT)")
        connection.execute("CREATE TABLE daily_messages (id INTEGER PRIMARY KEY, user_id TEXT, group_id TEXT, nickname TEXT, message TEXT, timestamp INTEGER)")
        connection.executemany("INSERT INTO daily_messages VALUES (?, ?, ?, ?, ?, 1)", [
            (1, "bot-id", "group", "Old bot name", "historical assistant"),
            (2, "human-id", "group", "Arteta", "human message"),
            (3, "bot-id", "other", "Custom name", "other historical assistant"),
        ])
    service = SQLiteService(str(database))
    assert {row["user_id"] for row in service.list_users("group")} == {"bot-id", "human-id"}
    namespace = {"aiosqlite": aiosqlite, "sqlite3": sqlite3, "DB_PATH": str(database)}
    selected_functions("plugins/arteta_daily.py", ["init_db", "record_daily_assistant_identity"], namespace)
    namespace["init_db"]()
    observed = []
    namespace["driver"] = SimpleNamespace(on_bot_connect=lambda callback: observed.append(callback))
    tree = ast.parse(Path("plugins/arteta_daily.py").read_text(encoding="utf-8"))
    hook = next(statement for statement in tree.body if isinstance(statement, ast.If) and any(
        isinstance(node, ast.Attribute) and node.attr == "on_bot_connect"
        for node in ast.walk(statement)
    ))
    exec(compile(ast.Module(body=[hook], type_ignores=[]), "plugins/arteta_daily.py", "exec"), namespace)
    assert observed == [namespace["record_daily_assistant_identity"]]
    for unused in range(2):
        asyncio.run(observed[0](SimpleNamespace(self_id="bot-id")))

    users = service.list_users("group")
    groups = service.list_groups()
    assert [row["user_id"] for row in users] == ["human-id"]
    assert users[0]["nickname"] == "Arteta"
    assert service.list_users("other") == []
    assert [(row["group_id"], row["user_count"]) for row in groups] == [("group", 1)]
    assert groups[0]["message_count"] == 2
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT user_id FROM daily_assistant_ids").fetchall() == [("bot-id",)]
        assert connection.execute("SELECT COUNT(*) FROM daily_messages").fetchone() == (3,)


@pytest.mark.parametrize("rejection", ["false", "protocol", "typed", "rate_limit"])
def test_command_full_text_recovery_is_complete_without_misleading_notice(monkeypatch, rejection):
    body = "original reply " * 300
    monkeypatch.setattr(arteta_render, "render_cream_reply_with_error", AsyncMock(return_value=(b"png", "tail only", None)))
    attempts, accepted = [], []
    error = ReplyRateLimited("not accepted") if rejection == "rate_limit" else ReplyRejected("not accepted")

    async def send(segment):
        attempts.append(segment)
        if segment.type == "image":
            if rejection == "false":
                return False
            if rejection == "protocol":
                return {"status": "failed", "retcode": 1}
            raise error
        accepted.append(str(segment))

    finish = AsyncMock()
    matcher = SimpleNamespace(send=send, finish=finish)
    result = asyncio.run(finish_cream_reply(matcher, body, can_send=lambda: True, group_id="group"))

    assert result.complete and result.images_sent == 0
    assert result.text_chars == len(body) and "".join(accepted) == body
    assert isinstance(result.error, (ReplyRejected, ReplyRateLimited))
    assert result.recovery_error is None
    assert all("未能送达" not in text for text in accepted)
    assert sum(segment.type == "image" for segment in attempts) == (3 if rejection == "rate_limit" else 1)
    finish.assert_awaited_once_with()


def test_summary_same_second_uses_insertion_order_even_with_descending_index(tmp_path):
    database = tmp_path / "same-second.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE daily_messages (id INTEGER PRIMARY KEY, user_id TEXT, group_id TEXT, nickname TEXT, message TEXT, timestamp INTEGER)")
        connection.execute("CREATE TABLE daily_assistant_ids (user_id TEXT PRIMARY KEY)")
        connection.executemany("INSERT INTO daily_messages VALUES (?, 'human', 'group', 'Arteta', ?, 1)", [
            (1, "first"), (2, "second"), (3, "third"),
        ])
        connection.execute("CREATE INDEX reverse_ties ON daily_messages(group_id, timestamp, id DESC)")
        assert connection.execute("SELECT message FROM daily_messages WHERE group_id = 'group' ORDER BY timestamp ASC").fetchall() == [
            ("third",), ("second",), ("first",),
        ]
    namespace = {"aiosqlite": aiosqlite}
    selected_functions("plugins/arteta_daily.py", ["_fetch_human_summary_messages"], namespace)

    async def read_summary():
        async with aiosqlite.connect(str(database)) as connection:
            return await namespace["_fetch_human_summary_messages"](connection, "group", 0, 2, [])

    assert [row[1] for row in asyncio.run(read_summary())] == ["first", "second", "third"]


def test_main_integration_keeps_retired_refresh_entry_out_and_safe_delivery_in():
    source = Path("plugins/arteta_chat.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert not any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "handle_refresh" for node in tree.body)
    assert "refresh_cmd =" not in source
    assert "from plugins.arteta_chat_delivery import deliver_chat_reply" in source
    assert 'snapshot=tool_context.extra.get("render_policy_snapshot")' in source
    assert "send_allowed=can_send, on_text_sent=on_text_sent" in source
    assert "visible_answer=answer" in source
