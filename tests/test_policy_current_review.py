import asyncio
import ast
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins.arteta_agent import behavior_policy as policy, service, ui_preferences
from plugins.arteta_agent.executor import execute_tool_call_result
from plugins.arteta_agent.permissions import policy_admin_allowed
from plugins.arteta_agent.policy import store
from plugins.arteta_agent.registry import clear_registry
from plugins.arteta_agent.tools import behavior_policy as tools
from test_policy_consolidation import context, event_context, write_json


def execute(ctx, args):
    return asyncio.run(execute_tool_call_result({"function": {
        "name": "update_behavior_policy", "arguments": json.dumps(args),
    }}, ctx))


@pytest.mark.parametrize("key,value", [
    ("render.reply_body", {"bold": True}),
    ("render.phrase_style", {"phrase": "focus", "color": "red"}),
    ("tool.send_mood_emoji.disabled", True),
])
def test_explicit_renewal_via_executor_restores_budget_and_survives_old_request(key, value):
    clear_registry()
    tools.register_tools()
    args = {"key": key, "value_json": json.dumps(value), "ttl_turns": 3}
    assert execute(context(), args).status == "ok"
    policy.consume_group_policy_turn("one")
    policy.consume_group_policy_turn("one")
    prepared = service.prepare_agent_run([], context(), None)
    assert execute(context(), args).status == "ok"
    current = policy.get_phrase_styles("one")[0] if key == "render.phrase_style" else policy.get_group_policy("one", key)
    assert current["ttl_turns"] == 1
    assert execute(context(), dict(args, renew=True)).status == "ok"
    service.finish_agent_run("focus", context(), prepared)
    renewed = policy.get_phrase_styles("one")[0] if key == "render.phrase_style" else policy.get_group_policy("one", key)
    assert renewed["ttl_turns"] == 3
    assert policy.get_group_policy("two", key) == {}


@pytest.mark.parametrize("renew,ttl", [(1, 3), ("true", 3), (None, 3), (True, None), (True, 0), (True, -1), (True, True)])
def test_invalid_renewal_never_persists_raw_rows(renew, ttl):
    clear_registry()
    tools.register_tools()
    args = {"key": "render.reply_body", "value_json": '{"bold":true}', "renew": renew}
    if ttl is not None:
        args["ttl_turns"] = ttl
    with pytest.raises(ValueError):
        tools.update_behavior_policy(context(), **args)
    assert execute(context(), args).status in {"invalid_arguments", "permission_required"}
    with pytest.raises(ValueError):
        policy.set_group_policy("one", "emoji.enabled", False, renew=renew, ttl_turns=ttl)
    with pytest.raises(ValueError):
        policy.set_phrase_style("one", "focus", {"bold": True}, renew=renew, ttl_turns=ttl)
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policies").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM behavior_phrase_styles").fetchone()[0] == 0


def test_renewal_does_not_bypass_hard_or_permanent_block_authority():
    clear_registry()
    tools.register_tools()
    for key, value in [("render.reply_body", {"bold": True}), ("render.phrase_style", {"phrase": "focus", "bold": True})]:
        tools.update_behavior_policy(context(admin=True), key, value_json=json.dumps(value), ttl_turns=2, mode="hard")
        with pytest.raises(PermissionError):
            tools.update_behavior_policy(context(), key, value_json=json.dumps(value), ttl_turns=3, renew=True)
        assert execute(context(), {"key": key, "value_json": json.dumps(value), "ttl_turns": 3, "renew": True}).status != "ok"
        tools.update_behavior_policy(context(admin=True), key, value_json=json.dumps(value), ttl_turns=3, renew=True)
    key = "tool.send_mood_emoji.disabled"
    tools.update_behavior_policy(context(admin=True), key, value_json="true", ttl_turns=0)
    with pytest.raises(PermissionError):
        tools.update_behavior_policy(context(), key, value_json="true", ttl_turns=3, renew=True)
    assert execute(context(), {"key": key, "value_json": "true", "ttl_turns": 3, "renew": True}).status == "permission_required"


@pytest.mark.parametrize("field", ["user_id", "group_id"])
def test_admin_flag_cannot_override_mismatched_event(field):
    clear_registry()
    tools.register_tools()
    ctx = event_context("owner")
    ctx.is_admin = True
    setattr(ctx.event, field, "other")
    assert not policy_admin_allowed(ctx)
    for args in [
        {"key": "reply.autonomous_activation.enabled", "value_json": "true"},
        {"key": "emoji.enabled", "value_json": "false", "mode": "hard"},
        {"key": "tool.send_mood_emoji.disabled", "value_json": "true", "ttl_turns": 0},
    ]:
        with pytest.raises(PermissionError):
            tools.update_behavior_policy(ctx, **args)
        assert execute(ctx, args).status == "permission_required"
    assert policy.list_group_policies("one") == {}


def test_server_constructed_no_event_admin_contract_and_simulation_denial():
    assert policy_admin_allowed(context(admin=True))
    ctx = context(admin=True)
    ctx.extra["dashboard_simulation"] = True
    assert not policy_admin_allowed(ctx)
    ctx = context(admin=True)
    ctx.event = SimpleNamespace()
    assert not policy_admin_allowed(ctx)


def test_zero_legacy_tool_expiry_is_permanent_negative_is_expired(tmp_path, monkeypatch):
    source = tmp_path / "tools.json"
    monkeypatch.setenv("ARTETA_AGENT_TOOL_POLICY_PATH", str(source))
    write_json(source, {"groups": {"one": {"tools": {
        "permanent": {"remaining_turns": 0}, "expired": {"remaining_turns": -1}, "finite": {"remaining_turns": 1},
    }}}})
    assert policy.get_disabled_tools("one") == {"permanent", "finite"}
    policy.consume_group_policy_turn("one")
    assert policy.get_disabled_tools("one") == {"permanent"}
    assert policy.get_disabled_tools("two") == set()
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT remaining_turns FROM behavior_policies WHERE policy_key='tool.permanent.disabled'").fetchone() == (None,)


def test_disappearing_source_retains_durable_pending_evidence_and_recovers(tmp_path, monkeypatch):
    source = tmp_path / "policy.json"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    write_json(source, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False}}}}})
    original_import = policy._import_legacy_groups

    def remove_during_import(*args):
        result = original_import(*args)
        source.unlink()
        return result

    with monkeypatch.context() as local:
        local.setattr(policy, "_import_legacy_groups", remove_during_import)
        with pytest.raises(OSError):
            policy.list_group_policies("one")
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policies").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM behavior_policy_migrations").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM behavior_policy_pending_sources").fetchone()[0] == 1
    assert policy.get_group_policy("one", "emoji.enabled")["value"] is False
    policy.delete_group_policy("one", "emoji.enabled")
    assert policy.list_group_policies("one") == {}


def test_pending_source_with_damaged_backup_fails_closed_until_repaired(tmp_path, monkeypatch):
    source = tmp_path / "policy.json"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    write_json(source, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False}}}}})
    content = source.read_bytes()
    original_import = policy._import_legacy_groups

    def fail_import(*args):
        result = original_import(*args)
        source.unlink()
        raise OSError("source disappeared")

    with monkeypatch.context() as local:
        local.setattr(policy, "_import_legacy_groups", fail_import)
        with pytest.raises(OSError):
            policy.list_group_policies("one")
    backup = source.with_name(source.name + ".bak")
    backup.write_bytes(b"damaged")
    with pytest.raises(OSError, match="backup verification failed"):
        policy.list_group_policies("one")
    backup.write_bytes(content)
    assert policy.get_group_policy("one", "emoji.enabled")["value"] is False


def test_snapshot_filtering_planning_and_ttl_use_same_revisions(monkeypatch):
    policy.set_group_policy("one", "emoji.enabled", False, ttl_turns=2)
    original_snapshot = service.snapshot_policy_state

    def capture_then_write(group):
        result = original_snapshot(group)
        policy.set_tool_disabled(group, "web_search", turns=1)
        policy.set_group_policy(group, "route.public_current_fact.preferred_tool", "grok_search")
        return result

    monkeypatch.setattr(service, "snapshot_policy_state", capture_then_write)
    ctx = context()
    prepared = service.prepare_agent_run([], ctx, None)
    assert "web_search" not in prepared.disabled_tools
    assert all(key != "tool.web_search.disabled" for key, revision in prepared.expiring_policy_snapshot["policies"])
    service.finish_agent_run("reply", ctx, prepared)
    assert policy.get_group_policy("one", "tool.web_search.disabled")["ttl_turns"] == 1
    assert policy.get_group_policy("one", "emoji.enabled")["ttl_turns"] == 1


def test_none_extra_is_normalized_for_actual_runtime(monkeypatch):
    from plugins.arteta_agent import planner

    ctx = context()
    ctx.extra = None

    async def answer(*args, **kwargs):
        return {"role": "assistant", "content": "hello"}

    monkeypatch.setattr(planner, "call_llm_with_tools", answer)
    assert asyncio.run(planner.run_agent_loop([{"role": "user", "content": "hello"}], ctx, "unused", "unused")) == "hello"
    assert isinstance(ctx.extra["render_policy_snapshot"], dict)


@pytest.mark.parametrize("action", ["write", "ttl"])
def test_writer_contention_has_short_budget_and_keeps_wal_reads_available(action):
    policy.set_group_policy("one", "emoji.enabled", False, ttl_turns=2)
    writer = sqlite3.connect(str(store.sqlite_path()), isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            if action == "write":
                policy.set_group_policy("one", "progress.enabled", True)
            else:
                policy.consume_group_policy_turn("one")
        assert time.monotonic() - started < 0.5
        assert policy.get_group_policy("one", "emoji.enabled")["ttl_turns"] == 2
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_actual_chat_style_forwarding_reaches_delivery_with_last_turn_snapshot():
    policy.set_group_policy("one", "render.reply_body", {"bold": True}, ttl_turns=1)
    policy.set_group_policy("one", "render.phrase_style", {"phrase": "focus", "color": "red"}, ttl_turns=1)
    ctx = context()
    prepared = service.prepare_agent_run([], ctx, None)
    reply = service.finish_agent_run("focus", ctx, prepared)
    source = Path("plugins/arteta_chat.py")
    tree = ast.parse(source.read_text(encoding="utf-8"))
    process = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "process_chat")
    delayed = next(node for node in ast.walk(process) if isinstance(node, ast.AsyncFunctionDef) and node.name == "delayed_response")
    calls = [node for node in ast.walk(delayed) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "apply_text_preferences"]
    assert len(calls) == 1
    snapshot = next(keyword for keyword in calls[0].keywords if keyword.arg == "snapshot")
    assert isinstance(snapshot.value, ast.Call)
    assert isinstance(snapshot.value.func, ast.Attribute)
    assert snapshot.value.func.attr == "get"
    assert isinstance(snapshot.value.args[0], ast.Constant)
    assert snapshot.value.args[0].value == "render_policy_snapshot"
    assert ui_preferences.apply_text_preferences(reply, "one", snapshot=ctx.extra["render_policy_snapshot"]) == "[bold][red]focus[/red][/bold]"
    assert policy.get_group_policy("one", "render.reply_body") == {}
    assert policy.get_phrase_styles("one") == []


@pytest.mark.parametrize("admin", [False, True])
def test_sender_identity_mismatch_denies_policy_authority_and_recovery(admin):
    from plugins.arteta_agent.permissions import policy_tool_recovery_allowed

    clear_registry()
    tools.register_tools()
    ctx = event_context("owner")
    ctx.is_admin = admin
    ctx.event.sender.user_id = "other"
    assert not policy_admin_allowed(ctx)
    assert not policy_tool_recovery_allowed(ctx, "update_behavior_policy")
    args = {"key": "reply.autonomous_activation.enabled", "value_json": "true"}
    with pytest.raises(PermissionError):
        tools.update_behavior_policy(ctx, **args)
    assert execute(ctx, args).status == "permission_required"
    assert policy.list_group_policies("one") == {}
    policy.set_group_policy("one", "tool.show_behavior_policy.disabled", True, ttl_turns=2)
    assert "show_behavior_policy" in service.prepare_agent_run([], ctx, None).disabled_tools


@pytest.mark.parametrize("name", ["Send_Mood_Emoji", "SEND_MOOD_EMOJI", "Solve_Math_Question"])
def test_case_variant_tool_keys_are_rejected_without_registry_dependency(name):
    clear_registry()
    tools.register_tools()
    key = "tool." + name + ".disabled"
    with pytest.raises(ValueError):
        tools.update_behavior_policy(context(admin=True), key, value_json="true", ttl_turns=2)
    with pytest.raises(ValueError):
        policy.set_group_policy("one", key, True, ttl_turns=2)
    assert execute(context(admin=True), {"key": key, "value_json": "true", "ttl_turns": 2}).status != "ok"
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policies").fetchone()[0] == 0


def test_pure_legacy_migration_preserves_retired_aliases_without_registry_import(tmp_path, monkeypatch):
    import builtins
    from plugins.arteta_agent import tool_policy

    source = tmp_path / "tools.json"
    monkeypatch.setenv("ARTETA_AGENT_TOOL_POLICY_PATH", str(source))
    write_json(source, {"groups": {"one": {"tools": {
        "solve_math_question": {"remaining_turns": 2}, "update_ui_preference": {"remaining_turns": 2},
    }}}})
    original_import = builtins.__import__

    def deny_registry(name, *args, **kwargs):
        if "registry" in name:
            raise AssertionError("pure migration imported registry")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", deny_registry)
    assert tool_policy.get_disabled_tools("one") == {
        "solve_math_question", "solve_science_question", "update_ui_preference", "update_behavior_policy",
    }
    assert policy.get_disabled_tools("two") == set()


def test_member_omitted_ttl_preserves_active_finite_block_in_handler_and_executor():
    clear_registry()
    tools.register_tools()
    key = "tool.send_mood_emoji.disabled"
    tools.update_behavior_policy(context(), key, value_json="true", ttl_turns=3)
    policy.consume_group_policy_turn("one")
    tools.update_behavior_policy(context(), key, value_json="true", reason="same finite block")
    assert execute(context(), {"key": key, "value_json": "true"}).status == "ok"
    assert policy.get_group_policy("one", key)["ttl_turns"] == 2
    for args in [{"value_json": "false"}, {"value_json": "true", "ttl_turns": 0},
                 {"value_json": "true", "ttl_turns": 1}]:
        with pytest.raises(PermissionError):
            tools.update_behavior_policy(context(), key, **args)
        assert execute(context(), dict(args, key=key)).status == "permission_required"
    assert policy.get_group_policy("one", key)["ttl_turns"] == 2
    tools.update_behavior_policy(context(admin=True), key, value_json="true", ttl_turns=0)
    assert execute(context(), {"key": key, "value_json": "true"}).status == "permission_required"


@pytest.mark.parametrize("release", [False, True])
def test_actual_agent_completion_retains_answer_and_reports_bounded_ttl_contention(monkeypatch, release):
    from plugins.arteta_agent import planner

    policy.set_group_policy("one", "render.reply_body", {"bold": True}, ttl_turns=2)
    writer = sqlite3.connect(str(store.sqlite_path()), isolation_level=None)
    ctx = context()
    ticks = []

    async def answer(*args, **kwargs):
        writer.execute("BEGIN IMMEDIATE")
        if release:
            asyncio.get_running_loop().call_later(0.09, lambda: writer.execute("ROLLBACK"))
        return {"role": "assistant", "content": "generated reply"}

    async def run():
        async def tick():
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.005)

        task = asyncio.create_task(tick())
        try:
            return await planner.run_agent_loop([{"role": "user", "content": "hello"}], ctx, "unused", "unused")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    monkeypatch.setattr(planner, "call_llm_with_tools", answer)
    try:
        started = time.monotonic()
        assert asyncio.run(run()) == "generated reply"
        assert time.monotonic() - started < 2
        assert len(ticks) >= 5
        assert ctx.extra["policy_turn_consumption"] == ("consumed" if release else "not_consumed_busy")
        assert ctx.extra["render_policy_snapshot"]["body"] == {"bold": True}
        assert policy.get_group_policy("one", "render.reply_body")["ttl_turns"] == (1 if release else 2)
    finally:
        if writer.in_transaction:
            writer.execute("ROLLBACK")
        writer.close()
    next_run = service.prepare_agent_run([], ctx, None)
    assert service.finish_agent_run("next reply", ctx, next_run) == "next reply"
    remaining = policy.get_group_policy("one", "render.reply_body")
    assert remaining == {} if release else remaining["ttl_turns"] == 1


@pytest.mark.parametrize("release", [False, True])
def test_runtime_policy_writes_retry_without_blocking_loop_or_leaking_errors(release):
    clear_registry()
    tools.register_tools()
    policy.set_group_policy("one", "emoji.enabled", True)
    writer = sqlite3.connect(str(store.sqlite_path()), isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    ticks = []

    async def run():
        if release:
            asyncio.get_running_loop().call_later(0.09, lambda: writer.execute("ROLLBACK"))

        async def tick():
            while True:
                ticks.append(1)
                await asyncio.sleep(0.005)

        task = asyncio.create_task(tick())
        try:
            return await execute_tool_call_result({"function": {
                "name": "update_behavior_policy", "arguments": '{"key":"emoji.enabled","value_json":"false"}',
            }}, context())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    try:
        result = asyncio.run(run())
        assert len(ticks) >= 5
        assert result.status == ("ok" if release else "error")
        assert str(store.sqlite_path()) not in result.content
        assert policy.get_group_policy("one", "emoji.enabled")["value"] is (not release)
    finally:
        if writer.in_transaction:
            writer.execute("ROLLBACK")
        writer.close()


def test_unix_backup_directory_flush_precedes_migration_marker(tmp_path, monkeypatch):
    source = tmp_path / "policy.json"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    write_json(source, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False}}}}})
    calls = []
    original_import = policy._import_legacy_groups

    def flush(directory):
        assert source.with_name(source.name + ".bak").read_bytes() == source.read_bytes()
        calls.append(directory)

    def check_import(*args):
        assert calls == [source.parent]
        return original_import(*args)

    monkeypatch.setattr(store, "sync_backup_directory", flush)
    monkeypatch.setattr(policy, "_import_legacy_groups", check_import)
    assert policy.get_group_policy("one", "emoji.enabled")["value"] is False


def test_failed_backup_directory_flush_cannot_commit_migration(tmp_path, monkeypatch):
    source = tmp_path / "policy.json"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    write_json(source, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False}}}}})

    def fail_flush(directory):
        raise OSError("directory sync failed")

    with monkeypatch.context() as local:
        local.setattr(store, "sync_backup_directory", fail_flush)
        with pytest.raises(OSError, match="directory sync"):
            policy.list_group_policies("one")
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policy_migrations").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM behavior_policies").fetchone()[0] == 0
    assert policy.get_group_policy("one", "emoji.enabled")["value"] is False


def test_directory_fsync_uses_unix_descriptor_and_closes_on_failure(monkeypatch):
    events = []

    def fail_sync(descriptor):
        events.append(("fsync", descriptor))
        raise OSError("fsync failed")

    monkeypatch.setattr(store, "os", SimpleNamespace(
        name="posix", O_RDONLY=0, open=lambda path, flags: events.append(("open", path)) or 123,
        close=lambda descriptor: events.append(("close", descriptor)), fsync=fail_sync))
    with pytest.raises(OSError, match="fsync failed"):
        store.sync_backup_directory("directory")
    assert events == [("open", "directory"), ("fsync", 123), ("close", 123)]


def test_windows_backup_directory_contract_does_not_open_directory(monkeypatch):
    monkeypatch.setattr(store, "os", SimpleNamespace(name="nt"))
    store.sync_backup_directory("directory")


@pytest.mark.parametrize("message,expected", [
    ("飞鸟这个名字改成深绿", {"phrase": "飞鸟", "color": "#006400"}),
    ("把飞鸟这个名字改成深绿好吗？", {"phrase": "飞鸟", "color": "#006400"}),
    ("请把飞鸟这个名字改成深绿，可以吗？", {"phrase": "飞鸟", "color": "#006400"}),
    ("把abcdef这个词加粗", {"phrase": "abcdef", "bold": True}),
    ("把重点这个词放大100%", {"phrase": "重点", "font_scale": 1.0}),
    ("把重点这个词改成100%", {"phrase": "重点", "font_scale": 1.0}),
    ("把重点这个词改成#abc", {"phrase": "重点", "color": "#abc"}),
    ("把重点这个词改成abc", {"phrase": "重点", "color": "#abc"}),
    ("以后在回复里，飞鸟这个名字改成深绿，颜色是006400", {"phrase": "飞鸟", "color": "#006400"}),
    ("把红色这个词加粗", {"phrase": "红色", "bold": True}),
    ("把5倍这个词加粗", {"phrase": "5倍", "bold": True}),
    ('把“把飞鸟”这个词加粗', {"phrase": "把飞鸟", "bold": True}),
])
def test_phrase_style_intent_separates_target_color_and_scale(message, expected):
    from plugins.arteta_agent.routing.heuristic_router import route_message

    assert ui_preferences.detect_phrase_style_preference(message) == expected
    decision = route_message([{"role": "user", "content": message}], context())
    call = next(call for call in decision.required_tools if call.name == "update_behavior_policy")
    assert json.loads(call.arguments["value_json"]) == expected
