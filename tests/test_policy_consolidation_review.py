import asyncio
import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from plugins.arteta_agent import behavior_policy as policy, ui_preferences
from plugins.arteta_agent.executor import execute_tool_call_result
from plugins.arteta_agent.policy import store
from plugins.arteta_agent.registry import clear_registry
from plugins.arteta_agent.routing.heuristic_router import route_message
from plugins.arteta_agent.tools import behavior_policy as tools
from test_policy_consolidation import context, event_context, write_json


@pytest.mark.parametrize("phrase", [False, True])
def test_compatibility_style_setters_refuse_hard_overrides_by_default(phrase):
    key = "render.phrase_style" if phrase else "render.reply_body"
    value = {"color": "red"}
    if phrase:
        value["phrase"] = "focus"
    tools.update_behavior_policy(context(admin=True), key, value_json=json.dumps(value), mode="hard")
    setters = [
        lambda: policy.set_group_policy("one", key, value),
        lambda: policy.set_phrase_style("one", "focus", {"color": "blue"}) if phrase else policy.set_render_preference("one", "reply_body", {"color": "blue"}),
        lambda: ui_preferences.set_phrase_preference("one", "focus", color="blue") if phrase else ui_preferences.set_group_preference("one", "reply_body", color="blue"),
    ]
    for setter in setters:
        with pytest.raises(PermissionError):
            setter()
    if phrase:
        assert policy.get_phrase_styles("one")[0]["mode"] == "hard"
        updated = ui_preferences.set_phrase_preference("one", "focus", color="blue", allow_hard_override=True)
        assert updated["mode"] == "hard"
    else:
        assert policy.get_group_policy("one", key)["mode"] == "hard"
    tools.update_behavior_policy(context(admin=True), key, value_json=json.dumps(dict(value, color="green")), mode="soft")
    result = policy.get_phrase_styles("one")[0] if phrase else policy.get_render_preference("one", "reply_body")
    assert result["color"] == "green"


@pytest.mark.parametrize("stored", ["{malformed", "[]", '{"color":"invalid","bold":true,"font_scale":99}'])
@pytest.mark.parametrize("phrase", [False, True])
def test_soft_style_patches_repair_invalid_fields_and_validate_saved_result(stored, phrase):
    policy.set_group_policy("one", "emoji.enabled", True)
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        if phrase:
            conn.execute("INSERT INTO behavior_phrase_styles (group_id,phrase,value_json) VALUES (?,?,?)", ("one", "focus", stored))
        else:
            conn.execute("INSERT INTO behavior_policies (group_id,policy_key,value_json,mode,reason,source,remaining_turns) VALUES (?,?,?,'soft','','legacy',NULL)", ("one", "render.reply_body", stored))
    if phrase:
        ui_preferences.set_phrase_preference("one", "focus", color="blue")
        result = policy.get_phrase_styles("one")[0]
    else:
        ui_preferences.set_group_preference("one", "reply_body", color="blue")
        result = policy.get_render_preference("one", "reply_body")
    assert result["color"] == "blue"
    assert "font_scale" not in result
    if stored.startswith('{"color"'):
        assert result["bold"] is True
    assert policy.get_phrase_styles("two") == []
    assert policy.get_render_preference("two", "reply_body") == {}


def test_phrase_patch_discards_unsupported_corrupt_field_and_remains_readable():
    policy.list_group_policies("one")
    with sqlite3.connect(str(store.sqlite_path())) as connection:
        connection.execute(
            "INSERT INTO behavior_phrase_styles (group_id,phrase,value_json) VALUES (?,?,?)",
            ("one", "focus", '{"phrase":"focus","color":"red","unexpected":"x"}'),
        )
    policy.set_phrase_style("one", "focus", {"bold": True})
    saved = policy.get_phrase_styles("one")
    assert len(saved) == 1
    assert saved[0]["phrase"] == "focus"
    assert saved[0]["color"] == "red"
    assert saved[0]["bold"] is True
    assert "unexpected" not in saved[0]


@pytest.mark.parametrize("stored", ["{malformed", '{"color":"invalid","mode":"hard"}'])
@pytest.mark.parametrize("phrase", [False, True])
def test_corrupt_style_data_cannot_remove_independent_hard_metadata(stored, phrase):
    key = "render.phrase_style" if phrase else "render.reply_body"
    value = {"phrase": "focus", "color": "red"} if phrase else {"color": "red"}
    tools.update_behavior_policy(context(admin=True), key, value_json=json.dumps(value), mode="hard")
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        if phrase:
            conn.execute("UPDATE behavior_phrase_styles SET value_json=? WHERE group_id=? AND phrase=?", (stored, "one", "focus"))
        else:
            conn.execute("UPDATE behavior_policies SET value_json=? WHERE group_id=? AND policy_key=?", (stored, "one", key))
    with pytest.raises(PermissionError):
        if phrase:
            ui_preferences.set_phrase_preference("one", "focus", color="blue")
        else:
            ui_preferences.set_group_preference("one", "reply_body", color="blue")
    if phrase:
        rule = policy.set_phrase_style("one", "focus", {"color": "blue"}, allow_hard_override=True)
        assert rule["mode"] == "hard"
    else:
        policy.set_render_preference("one", "reply_body", {"color": "blue"}, allow_hard_override=True)
    with pytest.raises(PermissionError):
        tools.update_behavior_policy(context(), key, value_json=json.dumps(value))


def test_old_phrase_schema_carries_hard_mode_even_when_other_fields_are_invalid(tmp_path, monkeypatch):
    database = tmp_path / "old.db"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", str(database))
    with sqlite3.connect(str(database)) as conn:
        conn.execute("CREATE TABLE behavior_phrase_styles (group_id TEXT, phrase TEXT, value_json TEXT, PRIMARY KEY(group_id,phrase))")
        conn.executemany("INSERT INTO behavior_phrase_styles VALUES (?,?,?)", [
            ("one", "focus", '{"mode":"hard","color":"invalid"}'),
            ("one", "broken", "{malformed"),
        ])
    for phrase in ("focus", "broken"):
        with pytest.raises(PermissionError):
            ui_preferences.set_phrase_preference("one", phrase, color="blue")
        policy.set_phrase_style("one", phrase, {"color": "blue"}, allow_hard_override=True)
    assert all(rule["mode"] == "hard" for rule in policy.get_phrase_styles("one"))


@pytest.mark.parametrize("ttl", [None, 0])
def test_permanent_tool_disable_requires_admin_at_handler_and_executor(ttl):
    clear_registry()
    tools.register_tools()
    args = {"key": "tool.update_behavior_policy.disabled", "value_json": "true"}
    if ttl is not None:
        args["ttl_turns"] = ttl
    with pytest.raises(PermissionError):
        tools.update_behavior_policy(context(), **args)
    result = asyncio.run(execute_tool_call_result({"function": {"name": "update_behavior_policy", "arguments": json.dumps(args)}}, context()))
    assert result.status == "permission_required"
    assert policy.list_group_policies("one") == {}
    tools.update_behavior_policy(event_context("owner"), **args)
    assert "ttl_turns" not in policy.get_group_policy("one", args["key"])


@pytest.mark.parametrize("ttl", [True, -1, 1.5, 0.0, "2"])
def test_direct_tool_handler_rejects_invalid_tool_disable_expiry(ttl):
    with pytest.raises(ValueError):
        tools.update_behavior_policy(context(), "tool.send_mood_emoji.disabled", value_json="true", ttl_turns=ttl)
    assert policy.list_group_policies("one") == {}
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policies").fetchone()[0] == 0


def test_ordinary_finite_tool_disable_expires_and_admin_can_recover_self_disabled_policy_tool():
    clear_registry()
    tools.register_tools()
    args = {"key": "tool.update_behavior_policy.disabled", "value_json": "true", "ttl_turns": 2}
    result = asyncio.run(execute_tool_call_result({"function": {"name": "update_behavior_policy", "arguments": json.dumps(args)}}, context()))
    assert result.status == "ok"
    policy.consume_group_policy_turn("one")
    assert policy.get_group_policy("one", args["key"])["ttl_turns"] == 1
    policy.consume_group_policy_turn("one")
    assert policy.get_group_policy("one", args["key"]) == {}
    policy.set_tool_disabled("one", "update_ui_preference", turns=0, allow_permanent=True)
    policy.set_tool_disabled("one", "update_behavior_policy", turns=0, allow_permanent=True)
    recovery = {"function": {"name": "update_behavior_policy", "arguments": json.dumps({"key": args["key"], "value_json": "false"})}}
    assert asyncio.run(execute_tool_call_result(recovery, context())).status == "disabled"
    assert asyncio.run(execute_tool_call_result(recovery, event_context("admin"))).status == "ok"
    recovery["function"]["arguments"] = json.dumps({"key": "tool.update_ui_preference.disabled", "value_json": "false"})
    assert asyncio.run(execute_tool_call_result(recovery, event_context("admin"))).status == "ok"
    assert policy.get_disabled_tools("one") == set()
    assert policy.list_group_policies("two") == {}


def test_admin_policy_recovery_survives_agent_planning_and_cannot_bypass_public_only_boundary(monkeypatch):
    from plugins.arteta_agent import planner

    clear_registry()
    tools.register_tools()
    policy.set_tool_disabled("one", "update_behavior_policy", turns=0, allow_permanent=True)

    async def no_model(*args, **kwargs):
        pytest.fail("explicit style request should execute the forced policy plan")

    monkeypatch.setattr(planner, "call_llm_with_tools", no_model)
    owner = event_context("owner")
    owner.raw_message = "把飞鸟这个名字改成深绿"
    answer = asyncio.run(planner.run_agent_loop(
        [{"role": "user", "content": owner.raw_message}], owner, "unused", "unused",
    ))
    assert "已更新本群行为策略" in answer
    assert policy.get_phrase_styles("one")[0]["color"] == "#006400"
    ctx = event_context("owner")
    ctx.extra["public_information_only"] = True
    result = asyncio.run(execute_tool_call_result({"function": {
        "name": "update_behavior_policy", "arguments": json.dumps({"key": "emoji.enabled", "value_json": "true"}),
    }}, ctx))
    assert result.status == "error"
    assert result.error_code == "public_information_only"
    assert policy.get_group_policy("one", "emoji.enabled") == {}


@pytest.mark.parametrize("authorized", [False, True])
def test_runtime_model_schema_can_show_and_restore_canonical_and_retired_policy_blocks(monkeypatch, authorized):
    from plugins.arteta_agent import planner
    from plugins.arteta_agent.providers import chat_completion
    from plugins.arteta_agent.registry import ToolSpec, register_tool
    from plugins.arteta_agent import service

    service_requests = []
    original_service = service.run_agent_request

    async def traced_service(request):
        assert isinstance(request, service.AgentRequest)
        service_requests.append(request)
        return await original_service(request)

    monkeypatch.setattr(planner, "run_agent_request", traced_service)

    clear_registry()
    tools.register_tools()
    called = []
    register_tool(ToolSpec("other_tool", "blocked", {"type": "object"}, lambda ctx: called.append(True), permission="safe_read", category="behavior_policy"))
    for name in ("show_behavior_policy", "update_behavior_policy", "update_ui_preference", "other_tool"):
        policy.set_tool_disabled("one", name, turns=0, allow_permanent=True)
    requests = []
    observations = []

    async def model_chat(self, messages, tools, **kwargs):
        names = {item["function"]["name"] for item in tools}
        requests.append(names)
        assert ("show_behavior_policy" in names) is authorized
        assert ("update_behavior_policy" in names) is authorized
        assert "update_ui_preference" not in names
        assert "other_tool" not in names
        observations.extend(message["content"] for message in messages if message.get("role") == "tool")
        if len(requests) == 1:
            name, args = "show_behavior_policy", {}
        elif len(requests) <= 4:
            key = ("tool.update_behavior_policy.disabled", "tool.update_ui_preference.disabled", "tool.show_behavior_policy.disabled")[len(requests) - 2]
            name, args = "update_behavior_policy", {"key": key, "value_json": "false"}
        else:
            return {"role": "assistant", "content": "已检查本群策略。"}
        return {"role": "assistant", "content": "", "tool_calls": [{
            "id": "policy-" + str(len(requests)), "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }]}

    monkeypatch.setattr(chat_completion.OpenAICompatibleProvider, "chat", model_chat)
    monkeypatch.setattr(chat_completion, "get_shared_async_client", lambda: object())
    ctx = event_context("owner" if authorized else "member")
    answer = asyncio.run(planner.run_agent_loop(
        [{"role": "user", "content": "查看并恢复本群的行为策略"}], ctx, "unused", "unused", max_rounds=6,
    ))
    assert answer == "已检查本群策略。"
    assert len(service_requests) == 1
    assert service_requests[0].ctx is ctx
    assert len(requests) == 5
    if authorized:
        assert any("当前群行为策略" in observation for observation in observations)
        assert any("已更新本群行为策略" in observation for observation in observations)
        assert policy.get_disabled_tools("one") == {"other_tool"}
    else:
        assert all("ToolDisabled" in observation for observation in observations)
        assert policy.get_disabled_tools("one") == {"show_behavior_policy", "update_behavior_policy", "update_ui_preference", "other_tool"}
    denied = asyncio.run(execute_tool_call_result({"function": {"name": "other_tool", "arguments": "{}"}}, ctx))
    assert denied.status == "disabled"
    assert not called


@pytest.mark.parametrize("malformed_source", [False, True])
def test_reads_do_not_acquire_writer_lock_after_schema_and_migration_initialization(tmp_path, monkeypatch, malformed_source):
    source = tmp_path / "policy.json"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    if malformed_source:
        policy.set_group_policy("one", "emoji.enabled", False)
        source.write_text("{malformed", encoding="utf-8")
    else:
        write_json(source, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False}}}}})
    if malformed_source:
        with pytest.raises(OSError, match="unavailable or malformed"):
            policy.get_group_policy("one", "emoji.enabled")
    else:
        assert policy.get_group_policy("one", "emoji.enabled")["value"] is False
    statements = []
    original_connect = policy._connect_sqlite

    def traced_connect():
        conn = original_connect()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(policy, "_connect_sqlite", traced_connect)
    writer = sqlite3.connect(str(store.sqlite_path()), isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("UPDATE behavior_policies SET value_json='true' WHERE policy_key='emoji.enabled'")
    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            future = executor.submit(policy.get_group_policy, "one", "emoji.enabled")
            if malformed_source:
                with pytest.raises(OSError, match="unavailable or malformed"):
                    future.result(timeout=2)
            else:
                assert future.result(timeout=2)["value"] is False
        finally:
            writer.execute("ROLLBACK")
            writer.close()
    assert not any("BEGIN" in statement for statement in statements)


def test_shared_source_imports_each_kind_once_and_old_path_marker_prevents_resurrection(tmp_path, monkeypatch):
    source = tmp_path / "shared.json"
    for variable in ("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", "ARTETA_AGENT_UI_PREFS_PATH", "ARTETA_AGENT_TOOL_POLICY_PATH"):
        monkeypatch.setenv(variable, str(source))
    write_json(source, {"groups": {"one": {
        "policies": {"emoji.enabled": {"value": False, "ttl_turns": 1}},
        "targets": {"reply_body": {"color": "red"}},
        "tools": {"send_mood_emoji": {"remaining_turns": 1}},
    }}})
    assert policy.get_render_preference("one", "reply_body") == {"color": "red"}
    assert policy.get_disabled_tools("one") == {"send_mood_emoji"}
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        identities = {row[0] for row in conn.execute("SELECT source_path FROM behavior_policy_migrations")}
        assert identities == {kind + ":" + str(source.resolve()) for kind in ("behavior", "ui", "tool")}
    policy.consume_group_policy_turn("one")
    assert policy.get_disabled_tools("one") == set()
    assert policy.get_group_policy("one", "emoji.enabled") == {}
    policy.delete_group_policy("one", "render.reply_body")
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        conn.execute("DELETE FROM behavior_policy_migrations")
        conn.execute("INSERT INTO behavior_policy_migrations (source_path) VALUES (?)", (str(source.resolve()),))
    assert policy.list_group_policies("one") == {}


@pytest.mark.parametrize("old_backup", [b"partial", b"unrelated previous evidence"])
def test_stale_backup_is_retained_and_matching_content_addressed_backup_is_preserved(tmp_path, monkeypatch, old_backup):
    source = tmp_path / "policy.json"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    write_json(source, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False}}}}})
    backup = source.with_name(source.name + ".bak")
    backup.write_bytes(old_backup)
    content = source.read_bytes()
    assert policy.get_group_policy("one", "emoji.enabled")["value"] is False
    assert backup.read_bytes() == old_backup
    assert source.with_name(source.name + ".bak." + hashlib.sha256(content).hexdigest()).read_bytes() == content
    assert not list(tmp_path.glob("*.backup-*"))


def test_backup_publish_failure_rolls_back_without_partial_published_copy(tmp_path, monkeypatch):
    source = tmp_path / "policy.json"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    write_json(source, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False}}}}})
    with monkeypatch.context() as local:
        local.setattr(store.os, "link", lambda *args: (_ for _ in ()).throw(OSError("publish failure")))
        with pytest.raises(OSError, match="publish failure"):
            policy.list_group_policies("one")
    assert not source.with_name(source.name + ".bak").exists()
    assert not list(tmp_path.glob("*.backup-*"))
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policies").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM behavior_policy_migrations").fetchone()[0] == 0
    assert policy.get_group_policy("one", "emoji.enabled")["value"] is False


@pytest.mark.parametrize("keep_editing", [False, True])
def test_source_changes_before_marker_commit_preserve_pending_evidence(tmp_path, monkeypatch, keep_editing):
    source = tmp_path / "policy.json"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    write_json(source, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False}}}}})
    original = source.read_bytes()
    preserve = store.preserve_legacy_backup
    calls = []

    def edit_after_backup(path, content):
        result = preserve(path, content)
        calls.append(content)
        if keep_editing or len(calls) == 1:
            write_json(path, {"groups": {"one": {"policies": {"progress.enabled": {"value": True, "reason": str(len(calls))}}}}})
        return result

    monkeypatch.setattr(store, "preserve_legacy_backup", edit_after_backup)
    with pytest.raises(OSError, match="conflicts with pending"):
        policy.list_group_policies("one")
    assert len(calls) == 1
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policies").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM behavior_policy_migrations").fetchone()[0] == 0
        assert conn.execute("SELECT content_hash FROM behavior_policy_pending_sources").fetchone()[0] == hashlib.sha256(original).hexdigest()
    assert source.with_name(source.name + ".bak").read_bytes() == original


@pytest.mark.parametrize("message", ["把飞鸟这个名字改成深绿", "将重点这个词设置为红色", "让保持专注这个短语放大五倍"])
def test_unquoted_explicit_phrase_styles_force_canonical_policy_tool(message):
    decision = route_message([{"role": "user", "content": message}], context())
    call = next(call for call in decision.required_tools if call.name == "update_behavior_policy")
    assert call.arguments["key"] == "render.phrase_style"
    assert decision.constraints["execute_single_required_tool"]


@pytest.mark.parametrize("message", [
    "把我的名字改成飞鸟",
    "飞鸟这个名字是绿色的吗？",
    "为什么飞鸟这个名字显示为深绿？",
    "飞鸟这个名字改成深绿吗？",
    "请分析下面这条文案：飞鸟这个名字改成深绿",
])
def test_nonstyle_or_question_wording_does_not_swallow_nickname_requests(message):
    assert ui_preferences.detect_phrase_style_preference(message) == {}


def test_executor_refuses_a_phrase_write_not_requested_by_the_user():
    clear_registry()
    tools.register_tools()
    ctx = context()
    ctx.raw_message = "飞鸟这个名字改成深绿吗？"
    result = asyncio.run(execute_tool_call_result({"function": {
        "name": "update_behavior_policy",
        "arguments": json.dumps({"key": "render.phrase_style", "value_json": '{"phrase":"飞鸟","color":"#006400"}'}),
    }}, ctx))
    assert result.status == "permission_required"
    assert policy.get_phrase_styles("one") == []
