import asyncio
import hashlib
import json
import sqlite3
import threading
import time

import pytest

from plugins.arteta_agent import behavior_policy as policy, executor, planner, service, ui_preferences
from plugins.arteta_agent.policy import store
from plugins.arteta_agent.registry import clear_registry, get_tool
from plugins.arteta_agent.routing.heuristic_router import route_message
from plugins.arteta_agent.tools import behavior_policy as tools
from test_policy_consolidation import context, write_json


def call(args):
    return {"function": {"name": "update_behavior_policy", "arguments": json.dumps(args)}}


@pytest.mark.parametrize("turns", [None, 0])
def test_compatibility_tool_block_requires_permanent_authority(turns):
    with pytest.raises(PermissionError, match="permanent tool blocks"):
        policy.set_tool_disabled("one", "web_search", turns=turns)
    assert "web_search" not in policy.get_disabled_tools("one")


@pytest.mark.parametrize("flag", ["dashboard_simulation", "public_information_only"])
def test_forbidden_policy_context_does_not_read_storage(flag, monkeypatch):
    clear_registry()
    tools.register_tools()
    ctx = context()
    ctx.extra[flag] = True

    async def forbidden_read(*args, **kwargs):
        pytest.fail("denied update accessed policy storage")

    monkeypatch.setattr(executor, "read_policy", forbidden_read)
    result = asyncio.run(executor.execute_tool_call_result(call({"key": "emoji.enabled", "value_json": "false"}), ctx))
    assert result.content.startswith("[PermissionDenied]")
    assert not executor.check_permission(get_tool("update_behavior_policy"), ctx, {"key": "emoji.enabled"})[0]


def test_long_explicit_behavior_request_preserves_bounded_reason():
    text = "接下来十轮不要发表情" + "。" * policy.MAX_POLICY_METADATA_CHARS
    instruction = policy.parse_behavior_policy_instruction(text)
    assert len(instruction["reason"]) == policy.MAX_POLICY_METADATA_CHARS
    assert "已更新" in tools.update_behavior_policy(context(), **instruction)


def test_color_patch_after_legacy_sqlite_upgrade_preserves_embedded_names():
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        conn.execute("""CREATE TABLE behavior_policies (
            group_id TEXT NOT NULL, policy_key TEXT NOT NULL, value_json TEXT NOT NULL,
            mode TEXT NOT NULL, reason TEXT NOT NULL, source TEXT NOT NULL,
            remaining_turns INTEGER NULL, PRIMARY KEY (group_id, policy_key))""")
        conn.execute("INSERT INTO behavior_policies VALUES (?, ?, ?, ?, ?, ?, ?)", (
            "one", "render.reply_body.name_highlight", json.dumps({"color": "red", "target_names": ["player"]}),
            "soft", "legacy reason", "legacy source", 2,
        ))

    policy.set_render_preference("one", "reply_body.name_highlight", {"color": "blue"})
    selection = policy.get_group_policy("one", "render.reply_body.target_names")
    assert (selection["value"], selection["ttl_turns"], selection["reason"]) == (["player"], 2, "legacy reason")
    assert ui_preferences.apply_text_preferences("player", "one") == "[blue]player[/blue]"
    policy.delete_group_policy("one", "render.reply_body.target_names")
    assert ui_preferences.apply_text_preferences("player", "one") == "player"


def test_recreated_source_cannot_replace_pending_import_or_its_backup(tmp_path, monkeypatch):
    source = tmp_path / "policy.json"
    write_json(source, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False}}}}})
    original = source.read_bytes()
    importer = policy._import_legacy_groups

    def disappear(*args):
        importer(*args)
        source.unlink()
        raise OSError("interrupted")

    with monkeypatch.context() as local:
        local.setattr(policy, "_import_legacy_groups", disappear)
        with pytest.raises(OSError):
            policy.list_group_policies("one")
    write_json(source, {"groups": {"two": {"policies": {"progress.enabled": {"value": True}}}}})
    with pytest.raises(OSError, match="conflicts with pending"):
        policy.list_group_policies("two")
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        backup, digest = conn.execute("SELECT backup_path, content_hash FROM behavior_policy_pending_sources").fetchone()
        assert digest == hashlib.sha256(original).hexdigest()
        assert conn.execute("SELECT COUNT(*) FROM behavior_policy_migrations").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM behavior_policies").fetchone()[0] == 0
    assert store.Path(backup).read_bytes() == original
    source.write_bytes(original)
    assert policy.get_group_policy("one", "emoji.enabled")["value"] is False
    policy.delete_group_policy("one", "emoji.enabled")
    assert policy.list_group_policies("one") == {}
    assert policy.list_group_policies("two") == {}


@pytest.mark.parametrize("message", [
    "飞鸟这个名字显示为深绿吗？", "飞鸟这个名字显示为深绿？", '"飞鸟"显示为绿色吗',
    "为什么飞鸟这个名字显示为深绿？", "把我的名字改成飞鸟",
])
def test_descriptive_style_questions_do_not_force_policy_mutation(message):
    assert ui_preferences.detect_phrase_style_preference(message) == {}
    decision = route_message([{"role": "user", "content": message}], context())
    assert all(item.name != "update_behavior_policy" for item in decision.required_tools)


@pytest.mark.parametrize("message", ["把飞鸟这个名字改成深绿好吗？", "飞鸟这个名字显示为深绿", "飞鸟这个名字改成深绿"])
def test_actual_style_requests_remain_supported(message):
    assert ui_preferences.detect_phrase_style_preference(message) == {"phrase": "飞鸟", "color": "#006400"}


@pytest.mark.parametrize("message", ["我想把飞鸟这个名字改成深绿", "能不能把飞鸟这个名字改成深绿"])
def test_polite_unquoted_style_requests_capture_only_target(message):
    assert ui_preferences.detect_phrase_style_preference(message) == {"phrase": "飞鸟", "color": "#006400"}


@pytest.mark.parametrize("error", [sqlite3.OperationalError("database is locked"), sqlite3.OperationalError("disk I/O error"), OSError("private-path")])
def test_initial_storage_failure_stops_actual_agent_before_provider_or_tools(monkeypatch, caplog, error):
    ctx = context()

    def unavailable(*args):
        raise error

    async def forbidden(*args, **kwargs):
        pytest.fail("provider or tool executed without policy")

    monkeypatch.setattr(service, "snapshot_policy_state", unavailable)
    monkeypatch.setattr(planner, "call_llm_with_tools", forbidden)
    monkeypatch.setattr(service, "run_loop_from_state", forbidden)
    monkeypatch.setattr(service, "run_runtime_loop_from_state", forbidden)
    reply = asyncio.run(planner.run_agent_loop([{"role": "user", "content": "hello"}], ctx, "unused", "unused"))
    assert "策略暂时不可用" in reply
    assert ctx.extra["policy_store_status"] == "unavailable"
    assert "private-path" not in caplog.text


def test_legacy_tool_loop_marks_policy_store_unavailable(monkeypatch):
    from plugins import arteta_tools

    ctx = context()

    def unavailable(*args, **kwargs):
        raise ValueError("bad database path")

    monkeypatch.setattr(service, "load_request_policy_snapshot", unavailable)
    reply = asyncio.run(arteta_tools.run_tool_loop([], ctx=ctx))
    assert "行为策略暂时不可用" in reply
    assert ctx.extra["policy_store_status"] == "unavailable"


@pytest.mark.parametrize("error", [sqlite3.OperationalError("attempt to write a readonly database"), OSError("private-path"), ValueError("bad database path")])
def test_completion_failure_preserves_generated_reply_render_snapshot_and_budget(monkeypatch, caplog, error):
    policy.set_group_policy("one", "render.reply_body", {"bold": True}, ttl_turns=1)
    ctx = context()

    async def answer(*args, **kwargs):
        return {"role": "assistant", "content": "complete generated answer"}

    def unavailable(*args, **kwargs):
        raise error

    monkeypatch.setattr(planner, "call_llm_with_tools", answer)
    monkeypatch.setattr(service, "consume_policy_turn_if_needed", unavailable)
    reply = asyncio.run(planner.run_agent_loop([{"role": "user", "content": "hello"}], ctx, "unused", "unused"))
    assert reply == "complete generated answer"
    assert ctx.extra["policy_turn_consumption"] == "not_consumed_unavailable"
    assert ui_preferences.apply_text_preferences(reply, "one", snapshot=ctx.extra["render_policy_snapshot"]) == "[bold]complete generated answer[/bold]"
    assert policy.get_group_policy("one", "render.reply_body")["ttl_turns"] == 1
    assert "private-path" not in caplog.text


def test_color_only_name_highlight_patch_keeps_targets_atomically():
    ctx = context()
    tools.update_behavior_policy(ctx, "render.reply_body.name_highlight", value_json='{"color":"red","target_names":["飞鸟"],"bold":true}')
    tools.update_behavior_policy(ctx, "render.reply_body.name_highlight", value_json='{"color":"green"}')
    assert policy.get_group_policy("one", "render.reply_body.name_highlight")["value"] == {"color": "green", "target_names": ["飞鸟"], "bold": True}
    assert "[color=green]" in ui_preferences.apply_text_preferences("飞鸟", "one")
    assert policy.get_group_policy("two", "render.reply_body.name_highlight") == {}


@pytest.mark.parametrize("mode", ["soft", "hard"])
@pytest.mark.parametrize("stored,expected", [
    ("{malformed", {}),
    ("[]", {}),
    ('{"color":"invalid","bold":true,"font_scale":99,"target_names":["飞鸟"]}', {"bold": True, "target_names": ["飞鸟"]}),
    ('{"color":"red","bold":"invalid","font_scale":2,"target_names":42}', {"font_scale": 2.0}),
    ('"red"', {}),
])
def test_corrupt_combined_highlight_repairs_fields_without_losing_hard_authority(mode, stored, expected):
    clear_registry()
    tools.register_tools()
    key = "render.reply_body.name_highlight"
    tools.update_behavior_policy(context(admin=True), key, value_json='{"color":"red"}', mode=mode, ttl_turns=3)
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        conn.execute("UPDATE behavior_policies SET value_json=? WHERE group_id=? AND policy_key=?", (stored, "one", key))
    args = {"key": key, "value_json": '{"color":"blue"}'}
    if mode == "hard":
        with pytest.raises(PermissionError):
            tools.update_behavior_policy(context(), **args)
        denied = asyncio.run(executor.execute_tool_call_result(call(args), context()))
        assert denied.status == "permission_required"
        with sqlite3.connect(str(store.sqlite_path())) as conn:
            assert conn.execute("SELECT value_json, mode FROM behavior_policies WHERE group_id=? AND policy_key=?", ("one", key)).fetchone() == (stored, "hard")
    repaired = asyncio.run(executor.execute_tool_call_result(call(args), context(admin=mode == "hard")))
    assert repaired.status == "ok"
    item = policy.get_group_policy("one", key)
    assert item["value"] == dict(expected, color="blue")
    assert item["mode"] == mode
    assert item["ttl_turns"] == 3
    assert policy.get_group_policy("two", key) == {}


def test_phrase_metadata_only_change_keeps_revision_and_remaining_turns():
    policy.set_phrase_style("one", "focus", {"color": "red"}, source="old", ttl_turns=3)
    snapshot = policy.snapshot_policy_state("one")
    policy.consume_group_policy_turn("one")
    policy.set_phrase_style("one", "focus", {}, source="new", reason="new reason", ttl_turns=3)
    current = policy.snapshot_policy_state("one")
    assert current["expiring"] == snapshot["expiring"]
    assert current["phrase_styles"][0]["ttl_turns"] == 2
    policy.consume_group_policy_turn("one", snapshot=snapshot["expiring"])
    assert policy.get_phrase_styles("one")[0]["ttl_turns"] == 1
    policy.set_phrase_style("one", "focus", {}, source="new", ttl_turns=3, renew=True)
    assert policy.snapshot_policy_state("one")["expiring"] != current["expiring"]


@pytest.mark.parametrize("key,value", [("render.reply_body", {"bold": True}), ("render.phrase_style", {"phrase": "focus", "bold": True})])
def test_existing_hard_policies_report_permission_denial_before_handler(monkeypatch, key, value):
    clear_registry()
    tools.register_tools()
    tools.update_behavior_policy(context(admin=True), key, value_json=json.dumps(value), mode="hard")

    async def forbidden(*args, **kwargs):
        pytest.fail("denied update reached handler")

    monkeypatch.setattr(get_tool("update_behavior_policy"), "handler", forbidden)
    result = asyncio.run(executor.execute_tool_call_result(call({"key": key, "value_json": json.dumps(value)}), context()))
    assert result.status == "permission_required"


def test_permission_race_still_denies_atomically_and_maps_to_permission_result(monkeypatch):
    clear_registry()
    tools.register_tools()
    original = tools.update_behavior_policy
    policy.set_group_policy("one", "render.reply_body", {"bold": True}, ttl_turns=3)
    with sqlite3.connect(str(store.sqlite_path())) as connection:
        initial = connection.execute("SELECT * FROM behavior_policies WHERE group_id='one' AND policy_key='render.reply_body'").fetchall()
    assert len(initial) == 1
    assert policy.get_group_policy("one", "render.reply_body")["value"] == {"bold": True}
    before_denied_write = []

    def become_hard(ctx, **args):
        policy.set_group_policy("one", "render.reply_body", {"bold": True}, mode="hard", allow_hard_override=True)
        with sqlite3.connect(str(store.sqlite_path())) as connection:
            before_denied_write.extend(connection.execute("SELECT * FROM behavior_policies WHERE group_id='one' AND policy_key='render.reply_body'").fetchall())
        return original(ctx, **args)

    monkeypatch.setattr(tools, "update_behavior_policy", become_hard)
    result = asyncio.run(executor.execute_tool_call_result(call({"key": "render.reply_body", "value_json": '{"color":"red"}'}), context()))
    assert result.status == "permission_required"
    assert len(before_denied_write) == 1
    with sqlite3.connect(str(store.sqlite_path())) as connection:
        assert connection.execute("SELECT * FROM behavior_policies WHERE group_id='one' AND policy_key='render.reply_body'").fetchall() == before_denied_write
    assert policy.get_group_policy("one", "render.reply_body")["value"] == {"bold": True}


@pytest.mark.parametrize("stage", ["disabled", "authorization"])
def test_storage_permission_failure_is_contained_and_fail_closed(monkeypatch, stage):
    clear_registry()
    tools.register_tools()
    policy.list_group_policies("one")

    def fail(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(executor, "get_disabled_tools" if stage == "disabled" else "check_permission", fail)
    result = asyncio.run(executor.execute_tool_call_result(call({"key": "emoji.enabled", "value_json": "false"}), context()))
    assert result.status == "unavailable"
    assert policy.list_group_policies("one") == {}


def test_actual_first_migration_and_permission_reads_do_not_block_event_loop(monkeypatch, tmp_path):
    clear_registry()
    tools.register_tools()
    write_json(tmp_path / "ui.json", {"groups": {"one": {"reply_body": {"bold": True}}}})
    original = store.preserve_legacy_backup
    permission = executor.check_permission
    ticks = []

    def slow_backup(*args):
        time.sleep(0.1)
        return original(*args)

    def slow_permission(*args):
        time.sleep(0.1)
        return permission(*args)

    monkeypatch.setattr(store, "preserve_legacy_backup", slow_backup)
    monkeypatch.setattr(executor, "check_permission", slow_permission)

    async def run():
        async def heartbeat():
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.005)

        task = asyncio.create_task(heartbeat())
        try:
            return await executor.execute_tool_call_result(call({"key": "emoji.enabled", "value_json": "false"}), context())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert asyncio.run(run()).status == "ok"
    assert len(ticks) > 20
    assert max(later - earlier for earlier, later in zip(ticks, ticks[1:])) < 0.08
    assert policy.get_group_policy("one", "render.reply_body")["value"] == {"bold": True}


@pytest.mark.parametrize("scoped", [True, False])
def test_timed_out_actual_write_rolls_back_after_release_and_cannot_replay(monkeypatch, scoped):
    clear_registry()
    tools.register_tools()
    policy.set_group_policy("one", "render.reply_body", {"bold": True}, ttl_turns=3)
    policy.consume_group_policy_turn("one")
    entered, release = threading.Event(), threading.Event()
    original = policy._insert_policy
    ctx = context()
    args = {"key": "render.reply_body", "value_json": '{"bold":true}', "ttl_turns": 3, "renew": True}
    initial = policy.snapshot_policy_state("one")

    def blocked_insert(*args, **kwargs):
        original(*args, **kwargs)
        entered.set()
        assert release.wait(2)

    monkeypatch.setattr(policy, "_insert_policy", blocked_insert)
    monkeypatch.setattr(get_tool("update_behavior_policy"), "timeout_seconds", 0.05)

    async def run():
        task = asyncio.create_task(executor.execute_tool_call_result(call(args), ctx))
        try:
            for attempt in range(200):
                if entered.is_set():
                    break
                await asyncio.sleep(0.005)
            assert entered.is_set()
            result = await task
            assert result.status == "timeout"
            assert "do not automatically replay" in result.content
        finally:
            release.set()
        guard, worker = next(iter(ctx._policy_write_actions.values()))
        await asyncio.gather(worker, return_exceptions=True)
        assert guard.cancelled.is_set()
        replay = await executor.execute_tool_call_result(call(args), ctx)
        assert replay.status != "ok"

    if scoped:
        with tools.policy_write_scope(ctx, {}):
            asyncio.run(run())
    else:
        asyncio.run(run())
    after = policy.snapshot_policy_state("one")
    assert after["expiring"] == initial["expiring"]
    assert policy.get_group_policy("one", "render.reply_body")["ttl_turns"] == 2


def test_same_logical_renewal_is_not_reapplied_but_new_request_can_renew():
    clear_registry()
    tools.register_tools()
    policy.set_group_policy("one", "render.reply_body", {"bold": True}, ttl_turns=1)
    ctx = context()
    args = {"key": "render.reply_body", "value_json": '{"bold":true}', "ttl_turns": 3, "renew": True}

    async def run():
        assert (await executor.execute_tool_call_result(call(args), ctx)).status == "ok"
        renewed = policy.snapshot_policy_state("one")["expiring"]
        policy.consume_group_policy_turn("one")
        assert (await executor.execute_tool_call_result(call(args), ctx)).status == "ok"
        assert policy.get_group_policy("one", "render.reply_body")["ttl_turns"] == 2
        assert policy.snapshot_policy_state("one")["expiring"] == renewed
        assert (await executor.execute_tool_call_result(call(args), context())).status == "ok"
        assert policy.get_group_policy("one", "render.reply_body")["ttl_turns"] == 3
        assert policy.snapshot_policy_state("one")["expiring"] != renewed

    with tools.policy_write_scope(ctx, {}):
        asyncio.run(run())
