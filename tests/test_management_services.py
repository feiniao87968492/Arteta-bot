import asyncio
import ast
import importlib.util
import json
import re
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace

import aiosqlite
import httpx
import pytest

from plugins.arteta_agent import management
from plugins.arteta_agent.audit import AuditStore
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.executor import execute_tool_call_result
from plugins.arteta_agent.management_commands import (
    command_context, confirm_management_action, format_management_result, request_management_action,
)
from plugins.arteta_agent.pending import PendingActionStore
from plugins.arteta_agent.registry import clear_registry


@pytest.fixture
def environment(tmp_path, monkeypatch):
    clear_registry()
    db_path = tmp_path / "management.db"
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("""CREATE TABLE players (
            user_id TEXT, group_id TEXT, nickname TEXT, favorability INTEGER,
            level TEXT, last_seen INTEGER, PRIMARY KEY (user_id, group_id))""")
        conn.execute("""CREATE TABLE nicknames (
            user_id TEXT, group_id TEXT, nickname TEXT, first_seen INTEGER, last_seen INTEGER)""")
        conn.executemany("INSERT INTO players VALUES (?, ?, ?, ?, ?, ?)", [
            ("123", "100", "Saka", 205, "核心首发", 1),
            ("123", "200", "Other", 100, "一线队", 1),
        ])
    monkeypatch.setenv("ARTETA_DB_PATH", str(db_path))
    from dashboard.api.services.sqlite_service import SQLiteService

    monkeypatch.setattr(management, "_get_sqlite_service", lambda: SQLiteService(str(db_path)))
    calls = []

    class Bot:
        async def set_group_ban(self, **kwargs):
            calls.append(kwargs)

    memory = {"100": ["one", "two"], "200": ["preserved"]}

    class Memory:
        def clear_group_memories(self, group_id, strict=False):
            assert strict
            return len(memory.pop(group_id, []))

    monkeypatch.setattr(management, "_get_memory_store", lambda: Memory())
    ctx = ToolContext(bot=Bot(), event=None, user_id="2648955710", group_id="100", is_admin=True,
                      extra={"pending_action_db_path": str(db_path), "audit_db_path": str(db_path)})
    return SimpleNamespace(ctx=ctx, db=db_path, calls=calls, memory=memory)


def request(env, tool_name, args):
    return asyncio.run(request_management_action(env.ctx, tool_name, args))


def confirm(env, action_id, ctx=None):
    return asyncio.run(confirm_management_action(ctx or env.ctx, action_id))


def favor(env, group="100"):
    with sqlite3.connect(str(env.db)) as conn:
        return conn.execute("SELECT favorability, level FROM players WHERE user_id='123' AND group_id=?", (group,)).fetchone()


@pytest.mark.parametrize("tool_name,args", [
    ("mute_member", {"user_id": "123", "duration": 600, "deduct_favor": True}),
    ("clear_group_memory", {}),
    ("update_favor", {"user_id": "123", "delta": -10}),
])
def test_management_request_has_no_mutation_and_confirmation_is_one_shot(environment, tool_name, args):
    env = environment
    result = request(env, tool_name, args)
    assert result.status == "permission_required" and result.pending_action_id
    assert "尚未执行" in format_management_result(result)
    assert env.calls == []
    assert favor(env) == (205, "核心首发")
    assert env.memory["100"] == ["one", "two"]
    text = confirm(env, result.pending_action_id)
    assert "PermissionRequired" not in text and "ToolError" not in text
    if tool_name == "clear_group_memory":
        assert "2 条" in text and "100" not in env.memory
    else:
        assert favor(env) == (195, "一线队")
        assert ("执行纪律" if tool_name == "mute_member" else "已更新") in text
    assert env.memory["200"] == ["preserved"]
    assert favor(env, "200") == (100, "一线队")
    before = list(env.calls)
    assert "PermissionRequired" in confirm(env, result.pending_action_id)
    assert env.calls == before
    records = AuditStore(str(env.db)).list_records()
    details = [json.loads(row["detail"]) for row in records if row["detail"].startswith("{")]
    assert any(detail.get("event") == "pending_action_created" for detail in details)
    assert any(detail.get("event") == "management_authorized" for detail in details)
    assert any(detail.get("event") == "confirmed_action_executed" for detail in details)
    assert any(detail.get("event") == "confirmation_failed" for detail in details)
    assert "confirmed_action_id" not in env.ctx.extra


def test_duplicate_mute_request_reuses_pending_action(environment):
    env = environment
    env.ctx.request_id = "onebot-message-451"
    first = request(env, "mute_member", {"user_id": "123", "duration": 600, "deduct_favor": True})
    second = request(env, "mute_member", {"user_id": "123", "duration": 600, "deduct_favor": True})

    assert first.pending_action_id == second.pending_action_id
    assert len(PendingActionStore(str(env.db)).list_actions()) == 1
    assert env.calls == []
    assert "执行纪律" in confirm(env, first.pending_action_id)
    assert "PermissionRequired" in confirm(env, second.pending_action_id)
    redelivered = request(env, "mute_member", {"user_id": "123", "duration": 600, "deduct_favor": True})
    assert redelivered.pending_action_id == first.pending_action_id
    assert "PermissionRequired" in confirm(env, redelivered.pending_action_id)
    assert len(env.calls) == 1 and favor(env) == (195, "一线队")


def test_pending_redelivery_is_atomic_across_store_instances(environment):
    db_path = str(environment.db)
    stores = [PendingActionStore(db_path) for index in range(8)]
    ready = Barrier(len(stores))

    def create(store):
        ready.wait(timeout=5)
        return store.create_action("admin", "100", "mute_member", {"user_id": "123"},
                                   idempotency_key="admin:100:mute_member:message-451")

    with ThreadPoolExecutor(max_workers=len(stores)) as workers:
        action_ids = list(workers.map(create, stores))
    assert len(set(action_ids)) == 1
    assert len(stores[0].list_actions()) == 1
    assert stores[0].consume_matching_action(action_ids[0], "admin", "100", "mute_member")
    assert stores[1].create_action("admin", "100", "mute_member", {"user_id": "other"},
                                   idempotency_key="admin:100:mute_member:message-451") == action_ids[0]
    assert stores[1].list_actions() == []


def test_pending_receipts_survive_restart_until_original_expiry(environment, monkeypatch):
    from plugins.arteta_agent import pending

    clock = [1000]
    monkeypatch.setattr(pending.time, "time", lambda: clock[0])
    db_path = str(environment.db)
    store = PendingActionStore(db_path)
    original = store.create_action("admin", "100", "mute_member", {"user_id": "123"},
                                   ttl_seconds=300, idempotency_key="message-451")
    clock[0] = 1299
    restarted = PendingActionStore(db_path)
    assert restarted.create_action("admin", "100", "mute_member", {"user_id": "other"},
                                    idempotency_key="message-451") == original
    assert restarted.get_action(original)["arguments"] == {"user_id": "123"}
    assert restarted.get_action(original)["expires_at"] == 1300
    assert restarted.consume_matching_action(original, "admin", "100", "mute_member")
    clock[0] = 1300
    assert PendingActionStore(db_path).create_action("admin", "100", "mute_member", {},
                                                    idempotency_key="message-451") == original
    clock[0] = 1301
    fresh = restarted.create_action("admin", "100", "mute_member", {"user_id": "other"},
                                    idempotency_key="message-451")
    assert fresh != original
    assert restarted.get_action(fresh)["arguments"] == {"user_id": "other"}


@pytest.mark.parametrize("field,value", [("user_id", "other"), ("group_id", "200")])
def test_wrong_user_or_group_cannot_consume_confirmation(environment, field, value):
    env = environment
    result = request(env, "clear_group_memory", {})
    wrong_ctx = ToolContext(**dict(vars(env.ctx), **{field: value}))
    assert "PermissionRequired" in confirm(env, result.pending_action_id, wrong_ctx)
    assert env.memory["100"] == ["one", "two"]
    assert PendingActionStore(str(env.db)).get_action(result.pending_action_id)
    assert "2 条" in confirm(env, result.pending_action_id)


def test_expired_confirmation_and_wrong_tool_preserve_data(environment):
    env = environment
    result = request(env, "clear_group_memory", {})
    wrong_ctx = ToolContext(**dict(vars(env.ctx), extra=dict(env.ctx.extra, confirmed_action_id=result.pending_action_id)))
    wrong = asyncio.run(execute_tool_call_result({"function": {"name": "mute_member", "arguments": '{"user_id":"123"}'}}, wrong_ctx))
    assert wrong.status == "permission_required"
    assert env.calls == [] and favor(env) == (205, "核心首发")
    assert PendingActionStore(str(env.db)).get_action(result.pending_action_id)
    with sqlite3.connect(str(env.db)) as conn:
        conn.execute("UPDATE pending_agent_actions SET expires_at=0 WHERE id=?", (result.pending_action_id,))
    assert "PermissionRequired" in confirm(env, result.pending_action_id)
    assert env.memory["100"] == ["one", "two"]


@pytest.mark.parametrize("tool_name,args", [
    ("mute_member", {"user_id": "123"}),
    ("clear_group_memory", {}),
    ("update_favor", {"user_id": "123", "delta": 10}),
    ("update_user_profile_by_llm", {"user_id": "other"}),
    ("update_user_profile_by_llm", {"group_id": "200"}),
])
def test_nonadmin_denied_without_pending_action_or_mutation(environment, tool_name, args):
    env = environment
    env.ctx.is_admin = False
    result = request(env, tool_name, args)
    assert result.status == "permission_required" and not result.pending_action_id
    assert not PendingActionStore(str(env.db)).list_actions()
    assert not env.calls and favor(env) == (205, "核心首发")
    assert env.memory["100"] == ["one", "two"]
    assert any(row["status"] == "permission_required" for row in AuditStore(str(env.db)).list_records())


def test_permission_revocation_between_request_and_confirmation(environment):
    env = environment
    result = request(env, "clear_group_memory", {})
    env.ctx.is_admin = False
    assert "PermissionRequired" in confirm(env, result.pending_action_id)
    assert env.memory["100"] == ["one", "two"]


def test_confirmed_execution_uses_stored_args_not_new_llm_args(environment):
    env = environment
    result = request(env, "mute_member", {"user_id": "123", "duration": 60})
    env.ctx.extra["confirmed_action_id"] = result.pending_action_id
    executed = asyncio.run(execute_tool_call_result({"function": {
        "name": "mute_member", "arguments": '{"user_id":"999","group_id":"200","duration":1,"deduct_favor":true}',
    }}, env.ctx))
    assert executed.status == "ok"
    assert env.calls == [{"group_id": 100, "user_id": 123, "duration": 60}]
    assert favor(env) == (205, "核心首发")


def test_direct_handlers_reject_forged_confirmation_metadata(environment):
    from plugins.arteta_agent.tools import admin, memory_actions, profile_actions

    env = environment
    pending = request(env, "clear_group_memory", {})
    env.ctx.extra.update(confirmed_tool="clear_group_memory", confirmed_action_id=pending.pending_action_id)
    for handler in [
        lambda: asyncio.run(memory_actions.clear_group_memory(env.ctx)),
        lambda: admin.update_favor(env.ctx, user_id="123", delta=-10),
        lambda: asyncio.run(admin.mute_member(env.ctx, "123")),
        lambda: asyncio.run(profile_actions.update_user_profile_by_llm(env.ctx)),
    ]:
        with pytest.raises(PermissionError):
            handler()
    assert not env.calls and favor(env) == (205, "核心首发")
    assert env.memory["100"] == ["one", "two"]
    assert PendingActionStore(str(env.db)).get_action(pending.pending_action_id)


def test_audit_failure_prevents_mutation(environment, monkeypatch):
    env = environment
    result = request(env, "clear_group_memory", {})

    def fail_audit(*args, **kwargs):
        raise sqlite3.OperationalError("audit unavailable")

    monkeypatch.setattr(management, "record_tool_audit", fail_audit)
    assert "ToolError" in confirm(env, result.pending_action_id)
    assert env.memory["100"] == ["one", "two"]


def test_ban_failure_does_not_deduct_favor(environment):
    env = environment

    class BrokenBot:
        async def set_group_ban(self, **kwargs):
            raise RuntimeError("no group permission")

    env.ctx.bot = BrokenBot()
    result = request(env, "mute_member", {"user_id": "123", "deduct_favor": True})
    assert "ToolError" in confirm(env, result.pending_action_id)
    assert favor(env) == (205, "核心首发")


def test_discipline_partial_failure_is_reported_and_cannot_repeat_ban(environment, monkeypatch):
    env = environment

    def fail_favor(*args, **kwargs):
        raise sqlite3.OperationalError("database unavailable")

    monkeypatch.setattr(management, "_update_favor", fail_favor)
    result = request(env, "mute_member", {"user_id": "123", "deduct_favor": True})
    assert "禁言已执行，但扣除10点信任度失败" in confirm(env, result.pending_action_id)
    assert "PermissionRequired" in confirm(env, result.pending_action_id)
    assert len(env.calls) == 1 and favor(env) == (205, "核心首发")
    assert any(row["status"] == "error" for row in AuditStore(str(env.db)).list_records())


def test_clear_memory_failure_is_not_reported_as_empty_success(environment, monkeypatch):
    env = environment

    class BrokenMemory:
        def clear_group_memories(self, group_id, strict=False):
            assert strict
            raise RuntimeError("vector store unavailable")

    monkeypatch.setattr(management, "_get_memory_store", lambda: BrokenMemory())
    result = request(env, "clear_group_memory", {})
    assert "ToolError" in confirm(env, result.pending_action_id)
    assert env.memory["100"] == ["one", "two"]


def test_clear_expiring_before_chroma_starts_does_not_delete(environment, monkeypatch):
    env = environment
    opening_store = Event()
    release_store = Event()
    original_get = management._get_memory_store

    def delayed_store():
        opening_store.set()
        release_store.wait(timeout=5)
        return original_get()

    monkeypatch.setattr(management, "_get_memory_store", delayed_store)
    monkeypatch.setattr(management, "CLEAR_MEMORY_TIMEOUT", 0.15)
    result = request(env, "clear_group_memory", {})

    async def scenario():
        try:
            text = await confirm_management_action(env.ctx, result.pending_action_id)
            assert opening_store.is_set()
            assert "清除尚未返回结果" in text
        finally:
            release_store.set()

    asyncio.run(scenario())
    assert "PermissionRequired" in confirm(env, result.pending_action_id)
    assert env.memory == {"100": ["one", "two"], "200": ["preserved"]}


def test_self_profile_requires_confirmation_and_cannot_borrow_another_target(environment, monkeypatch):
    env = environment
    env.ctx.is_admin = False
    calls = []

    async def update(*args):
        calls.append(args)
        return True

    async def get_profile(user_id, group_id):
        assert (user_id, group_id) == ("2648955710", "100")
        return {"current_nickname": "Stored", "level": "一线队", "favorability": 91}

    monkeypatch.setattr(management, "_get_profile_runtime", lambda: SimpleNamespace(
        get_user_profile=get_profile, update_user_profile=update,
    ))
    result = request(env, "update_user_profile_by_llm", {})
    assert result.pending_action_id and not calls
    assert "已触发" in confirm(env, result.pending_action_id)
    assert calls == [("2648955710", "100", "Stored", "一线队", 91)]


def load_admin(monkeypatch):
    import nonebot
    import nonebot.params

    matchers = {}

    class Matcher:
        def handle(self):
            return lambda function: function

        async def finish(self, message):
            self.message = str(message)

    def on_command(name, **kwargs):
        matcher = Matcher()
        matcher.aliases = kwargs.get("aliases", set())
        matchers[name] = matcher
        return matcher

    monkeypatch.setattr(nonebot, "on_command", on_command)
    monkeypatch.setattr(nonebot.params, "CommandArg", lambda: "")
    spec = importlib.util.spec_from_file_location("task02_admin_test", Path("plugins/arteta_admin.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, matchers


def test_legacy_ban_and_confirmation_matchers_use_canonical_executor(environment, monkeypatch):
    env = environment
    module, matchers = load_admin(monkeypatch)
    event = SimpleNamespace(user_id=2648955710, group_id=100,
                            get_user_id=lambda: "2648955710",
                            get_message=lambda: [SimpleNamespace(type="at", data={"qq": "123"})])
    ctx = command_context(env.ctx.bot, event, module.ADMIN_QQ)
    ctx.extra = env.ctx.extra
    monkeypatch.setattr(module, "command_context", lambda *args: ctx)
    asyncio.run(module.handle_ban(env.ctx.bot, event))
    assert not env.calls and favor(env) == (205, "核心首发")
    actions = PendingActionStore(str(env.db)).list_actions()
    assert len(actions) == 1 and actions[0]["tool_name"] == "mute_member"
    assert actions[0]["arguments"]["deduct_favor"] is True
    assert matchers["下放"].aliases == {"禁言", "红牌"}
    assert matchers["确认"].aliases == {"确认执行", "confirm"}
    asyncio.run(module.handle_confirmation(env.ctx.bot, event, actions[0]["id"]))
    assert "扣除10点" in matchers["确认"].message
    assert len(env.calls) == 1 and favor(env) == (195, "一线队")


@pytest.mark.parametrize("actor,target", [("other", "123"), ("2648955710", "all"), ("2648955710", "")])
def test_legacy_ban_denial_or_invalid_target_preserves_state(environment, monkeypatch, actor, target):
    env = environment
    module, matchers = load_admin(monkeypatch)
    event = SimpleNamespace(user_id=actor, group_id=100, get_user_id=lambda: actor,
                            get_message=lambda: [SimpleNamespace(type="at", data={"qq": target})] if target else [])
    asyncio.run(module.handle_ban(env.ctx.bot, event))
    assert not env.calls and favor(env) == (205, "核心首发")
    assert not PendingActionStore(str(env.db)).list_actions()
    assert ("没有权限" if actor == "other" else "明确艾特") in matchers["下放"].message


def load_clear_handler():
    source = ast.parse(Path("plugins/arteta_chat.py").read_text(encoding="utf-8"))
    names = {"can_clear_group_memory", "handle_clear_memory", "clear_group_memory_for_group"}
    nodes = [node for node in source.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
    for node in nodes:
        node.decorator_list = []
        node.returns = None
        for argument in node.args.args:
            argument.annotation = None
    messages = []

    class Matcher:
        async def finish(self, message):
            messages.append(str(message))

    namespace = {"clear_memory_cmd": Matcher(), "ADMIN_QQ": "2648955710"}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "clear_handler", "exec"), namespace)
    return namespace, messages


def test_legacy_clear_handler_requests_and_confirms_through_shared_service(environment):
    env = environment
    namespace, messages = load_clear_handler()
    event = SimpleNamespace(group_id=100, get_user_id=lambda: "2648955710")
    asyncio.run(namespace["handle_clear_memory"](env.ctx.bot, event))
    assert len(messages) == 1 and "尚未执行" in messages[0]
    assert env.memory["100"] == ["one", "two"]
    actions = PendingActionStore(str(env.db)).list_actions()
    assert len(actions) == 1 and actions[0]["tool_name"] == "clear_group_memory"
    assert "2 条" in confirm(env, actions[0]["id"])
    assert env.memory == {"200": ["preserved"]}
    with pytest.raises(PermissionError):
        namespace["clear_group_memory_for_group"]("200")
    assert env.memory["200"] == ["preserved"]


@pytest.mark.parametrize("group", [False, True])
def test_legacy_clear_denial_has_no_pending_and_is_audited(environment, group):
    env = environment
    namespace, messages = load_clear_handler()

    event = SimpleNamespace(get_user_id=lambda: "other")
    if group:
        event.group_id = 100
    asyncio.run(namespace["handle_clear_memory"](env.ctx.bot, event))
    assert len(messages) == 1 and ("管理员" if group else "群聊") in messages[0]
    assert env.memory["100"] == ["one", "two"]
    assert not PendingActionStore(str(env.db)).list_actions()
    assert any(json.loads(row["detail"]).get("event") == "command_permission_denied"
               for row in AuditStore(str(env.db)).list_records())


def test_parallel_confirmations_execute_only_once(environment):
    env = environment
    result = request(env, "mute_member", {"user_id": "123", "deduct_favor": True})

    def confirm_once(_index):
        ctx = ToolContext(**dict(vars(env.ctx), extra=dict(env.ctx.extra)))
        return confirm(env, result.pending_action_id, ctx)

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(confirm_once, range(2)))
    assert sum("执行纪律" in text for text in replies) == 1
    assert sum("PermissionRequired" in text for text in replies) == 1
    assert len(env.calls) == 1 and favor(env) == (195, "一线队")


def test_invalid_confirmation_input_does_not_create_or_run_actions(environment):
    env = environment
    assert "有效" in confirm(env, "bad!")
    assert not PendingActionStore(str(env.db)).list_actions()
    assert not env.calls


def test_confirmation_registers_qq_actions_from_empty_registry(environment):
    env = environment

    async def call_api(name, **kwargs):
        env.calls.append((name, kwargs))

    env.ctx.bot = SimpleNamespace(call_api=call_api)
    action_id = PendingActionStore(str(env.db)).create_action(
        env.ctx.user_id, env.ctx.group_id, "send_group_message", {"message": "confirmed"},
    )
    confirm(env, action_id)
    assert env.calls == [("send_group_msg", {"group_id": 100, "message": "confirmed"})]


def test_inherited_confirmation_receipt_expires_when_handler_returns(environment):
    from plugins.arteta_agent.registry import ToolSpec, register_tool

    env = environment

    async def scenario():
        release = asyncio.Event()
        tasks = []

        async def later(ctx):
            await release.wait()
            with pytest.raises(PermissionError):
                management.require_confirmation(ctx, "mute_member", "100", "123", admin=True)

        async def handler(ctx, user_id):
            tasks.append(asyncio.create_task(later(ctx)))
            return "scheduled test"

        register_tool(ToolSpec(name="mute_member", description="test receipt lifetime",
                               parameters={"type": "object", "properties": {"user_id": {"type": "string"}}, "required": ["user_id"]},
                               permission="admin_action", handler=handler))
        result = await request_management_action(env.ctx, "mute_member", {"user_id": "123"})
        assert await confirm_management_action(env.ctx, result.pending_action_id) == "scheduled test"
        release.set()
        await asyncio.gather(*tasks)

    asyncio.run(scenario())
    assert not env.calls


def test_management_support_modules_import_without_nonebot_initialization():
    code = (
        "import nonebot\n"
        "calls = []\n"
        "def forbidden(*args, **kwargs):\n"
        "    calls.append('initialization')\n"
        "    raise AssertionError('plugin initialization')\n"
        "nonebot.get_driver = forbidden\n"
        "nonebot.on_command = forbidden\n"
        "import plugins.arteta_agent.management\n"
        "import plugins.arteta_agent.management_commands\n"
        "assert not calls, calls\n"
        "print('pure imports passed')\n"
    )
    result = subprocess.run([sys.executable, "-c", code], check=True, text=True, capture_output=True)
    assert "pure imports passed" in result.stdout


@pytest.mark.parametrize("fail_at,expected_favor", [(2, 205), (3, 195)])
def test_post_mutation_audit_failure_reports_completed_side_effects(environment, monkeypatch, fail_at, expected_favor):
    env = environment
    calls = []
    original_audit = management.record_tool_audit

    def audit(*args, **kwargs):
        calls.append(args)
        if len(calls) == fail_at:
            raise sqlite3.OperationalError("audit unavailable after mutation")
        return original_audit(*args, **kwargs)

    result = request(env, "mute_member", {"user_id": "123", "deduct_favor": True})
    monkeypatch.setattr(management, "record_tool_audit", audit)
    text = confirm(env, result.pending_action_id)
    assert "已执行" in text and "审计结果写入失败" in text
    assert favor(env)[0] == expected_favor and len(env.calls) == 1
    assert "PermissionRequired" in confirm(env, result.pending_action_id)
    assert len(env.calls) == 1


def test_admin_profile_update_uses_target_facts_and_failed_update_is_not_audited_as_success(environment, monkeypatch):
    env = environment
    calls = []

    async def get_profile(user_id, group_id):
        return {"current_nickname": "Target", "level": "一线队", "favorability": 195}

    async def update(*args):
        calls.append(args)
        return False

    monkeypatch.setattr(management, "_get_profile_runtime", lambda: SimpleNamespace(
        get_user_profile=get_profile, update_user_profile=update,
    ))
    env.ctx.extra.update(level="管理员", favorability=9999)
    result = request(env, "update_user_profile_by_llm", {"user_id": "123", "nickname": "Stale"})
    assert not calls
    assert "ToolError" in confirm(env, result.pending_action_id)
    assert calls == [("123", "100", "Target", "一线队", 195)]
    assert not any(row["status"] == "ok" and row["tool_name"] == "update_user_profile_by_llm"
                   for row in AuditStore(str(env.db)).list_records())


def test_mute_call_api_compatibility_and_duration_bound(environment):
    env = environment

    class ApiBot:
        async def call_api(self, name, **kwargs):
            env.calls.append((name, kwargs))

    env.ctx.bot = ApiBot()
    result = request(env, "mute_member", {"user_id": "123", "duration": 999999999})
    assert "已禁言" in confirm(env, result.pending_action_id)
    assert env.calls == [("set_group_ban", {"group_id": 100, "user_id": 123, "duration": 30 * 86400})]


def test_discipline_normalizes_user_id_and_preserves_last_seen(environment):
    env = environment
    result = request(env, "mute_member", {"user_id": " 123 ", "deduct_favor": True})
    assert "执行纪律" in confirm(env, result.pending_action_id)
    assert env.calls == [{"group_id": 100, "user_id": 123, "duration": 600}]
    with sqlite3.connect(str(env.db)) as conn:
        assert conn.execute(
            "SELECT favorability, last_seen FROM players WHERE group_id='100' AND user_id='123'",
        ).fetchone() == (195, 1)


def test_parallel_favor_changes_each_commit_once(environment):
    env = environment
    service = management._get_sqlite_service()

    def deduct(_index):
        return service.update_user_favor("100", "123", delta=-1, include_detail=False)["favorability"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        favor_values = sorted(pool.map(deduct, range(12)))

    assert favor_values == list(range(193, 205))
    assert favor(env) == (193, "一线队")


def test_mute_acknowledgment_timeout_preserves_favor_and_consumes_confirmation(environment, monkeypatch):
    env = environment

    async def set_group_ban(**kwargs):
        env.calls.append(kwargs)
        await asyncio.Event().wait()

    monkeypatch.setattr(management, "QQ_MUTE_TIMEOUT", 0.01)
    env.ctx.bot = SimpleNamespace(set_group_ban=set_group_ban)
    result = request(env, "mute_member", {"user_id": "123", "deduct_favor": True})
    text = confirm(env, result.pending_action_id)
    assert "禁言可能已生效" in text and "好感度未扣除" in text
    assert "PermissionRequired" in confirm(env, result.pending_action_id)
    assert len(env.calls) == 1 and favor(env) == (205, "核心首发")


@pytest.mark.parametrize("tool_name,args,completed", [
    ("update_favor", {"user_id": "123", "delta": -10}, "已更新"),
    ("clear_group_memory", {}, "已清除"),
])
def test_completed_mutation_survives_outcome_audit_failure(environment, monkeypatch, tool_name, args, completed):
    env = environment
    original_audit = management.record_tool_audit

    def audit(ctx, name, status, detail):
        if status == "ok":
            raise sqlite3.OperationalError("outcome audit unavailable")
        return original_audit(ctx, name, status, detail)

    result = request(env, tool_name, args)
    monkeypatch.setattr(management, "record_tool_audit", audit)
    text = confirm(env, result.pending_action_id)
    assert completed in text and "审计结果写入失败" in text
    assert "PermissionRequired" in confirm(env, result.pending_action_id)
    assert (favor(env)[0], "100" in env.memory) == (
        (195, True) if tool_name == "update_favor" else (205, False)
    )


def test_no_bot_confirmation_fails_without_deduction(environment):
    env = environment
    env.ctx.bot = None
    result = request(env, "mute_member", {"user_id": "123", "deduct_favor": True})
    assert "ToolError" in confirm(env, result.pending_action_id)
    assert favor(env) == (205, "核心首发")


def test_discipline_does_not_create_player_record_for_unknown_member(environment):
    env = environment
    result = request(env, "mute_member", {"user_id": "999", "deduct_favor": True})
    assert "扣除10点信任度失败" in confirm(env, result.pending_action_id) and len(env.calls) == 1
    with sqlite3.connect(str(env.db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM players WHERE group_id='100' AND user_id='999'").fetchone()[0] == 0


def test_outer_mute_cancellation_returns_unknown_external_outcome(environment, monkeypatch):
    from plugins.arteta_agent.registry import ToolSpec, register_tool

    env = environment
    monkeypatch.setattr(management, "QQ_MUTE_TIMEOUT", 0.01)

    async def never_finish(**kwargs):
        env.calls.append(kwargs)
        await asyncio.Event().wait()

    env.ctx.bot = SimpleNamespace(set_group_ban=never_finish)

    async def scenario():
        register_tool(ToolSpec(
            name="mute_member", description="cancelled mute", parameters={
                "type": "object", "properties": {
                    "user_id": {"type": "string"}, "deduct_favor": {"type": "boolean"},
                }, "required": ["user_id"],
            }, permission="admin_action", handler=management.mute_member, timeout_seconds=30.0,
        ))
        pending = await request_management_action(env.ctx, "mute_member", {"user_id": "123", "deduct_favor": True})
        return await confirm_management_action(env.ctx, pending.pending_action_id)

    message = asyncio.run(scenario())
    assert ("QQ 可能已执行" in message or "禁言可能已生效" in message) and "好感度未扣除" in message
    assert favor(env) == (205, "核心首发") and len(env.calls) == 1


def test_cross_group_admin_action_requires_original_group_confirmation(environment):
    env = environment
    result = request(env, "clear_group_memory", {"group_id": "200"})
    target_ctx = ToolContext(**dict(vars(env.ctx), group_id="200", extra=dict(env.ctx.extra)))
    assert "PermissionRequired" in confirm(env, result.pending_action_id, target_ctx)
    assert env.memory["200"] == ["preserved"]
    message = confirm(env, result.pending_action_id)
    assert "1 条" in message and "200" in message
    assert env.memory == {"100": ["one", "two"]}


def test_admin_cross_group_profile_denied_before_pending_or_provider(environment, monkeypatch):
    env = environment
    calls = []

    def provider():
        calls.append(True)
        raise AssertionError("cross-group profile must not import runtime or call provider")

    monkeypatch.setattr(management, "_get_profile_runtime", provider)
    result = request(env, "update_user_profile_by_llm", {"user_id": "123", "group_id": "200"})
    assert result.status == "permission_required" and not result.pending_action_id
    assert "跨群" in result.content
    assert not PendingActionStore(str(env.db)).list_actions()
    assert calls == []
    with pytest.raises(PermissionError):
        asyncio.run(management.update_user_profile(env.ctx, "123", "200"))
    assert calls == []


def test_preexisting_admin_cross_group_profile_pending_cannot_bypass_boundary(environment, monkeypatch):
    env = environment
    request(env, "update_favor", {"user_id": "123", "delta": 1})
    action_id = PendingActionStore(str(env.db)).create_action(
        env.ctx.user_id, env.ctx.group_id, "update_user_profile_by_llm", {"user_id": "123", "group_id": "200"},
    )
    calls = []
    monkeypatch.setattr(management, "_get_profile_runtime", lambda: calls.append(True))
    assert "跨群" in confirm(env, action_id)
    assert not calls and favor(env) == (205, "核心首发")


def test_profile_refresh_rejects_stale_snapshot_and_missing_player(environment):
    env = environment
    with sqlite3.connect(str(env.db)) as conn:
        conn.execute("ALTER TABLE players ADD COLUMN profile_json TEXT DEFAULT '{}'")
        conn.execute("CREATE TABLE messages (user_id TEXT, group_id TEXT, message TEXT, timestamp INTEGER)")
        conn.execute("""CREATE TABLE profile_updates (
            id INTEGER PRIMARY KEY, user_id TEXT, group_id TEXT, old_profile TEXT, new_profile TEXT,
            trigger_message TEXT, timestamp INTEGER)""")
        conn.executemany("INSERT INTO messages VALUES (?, ?, 'sample', 1700000000)", [("123", "100"), ("999", "100")])

    source = ast.parse(Path("plugins/arteta_chat.py").read_text(encoding="utf-8"))
    names = {"update_user_profile", "get_message_count"}
    nodes = [node for node in source.body if isinstance(node, ast.AsyncFunctionDef) and node.name in names]

    async def scenario():
        first_request = asyncio.Event()
        release_first = asyncio.Event()
        provider_calls = []

        async def answer(_request):
            provider_calls.append(True)
            if len(provider_calls) == 1:
                first_request.set()
                await release_first.wait()
                profile = '{"personality":"older"}'
            else:
                profile = '{"personality":"newer"}'
            return httpx.Response(200, json={"choices": [{"message": {"content": profile}}]})

        namespace = {
            "DB_PATH": str(env.db), "aiosqlite": aiosqlite, "json": json, "re": re,
            "time": time, "datetime": datetime,
            "httpx": SimpleNamespace(AsyncClient=lambda **kwargs: httpx.AsyncClient(
                transport=httpx.MockTransport(answer), **kwargs,
            )),
            "get_prompt": lambda *args, **kwargs: "profile prompt", "PROFILE_ANALYSIS_PROMPT": "",
            "DEEPSEEK_API_URL": "https://example.test", "DEEPSEEK_API_KEY": "", "DEEPSEEK_MODEL": "test",
        }
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "profile_refresh", "exec"), namespace)
        update = namespace["update_user_profile"]
        assert await update("999", "100", "Missing", "", 0) is False
        assert provider_calls == []
        older = asyncio.create_task(update("123", "100", "Saka", "核心首发", 205))
        try:
            await asyncio.wait_for(first_request.wait(), timeout=2)
            assert await update("123", "100", "Saka", "核心首发", 205) is True
        finally:
            release_first.set()
        assert await older is False

    asyncio.run(scenario())
    with sqlite3.connect(str(env.db)) as conn:
        current = conn.execute("SELECT profile_json FROM players WHERE group_id='100' AND user_id='123'").fetchone()
        history = conn.execute("SELECT new_profile FROM profile_updates").fetchall()
    assert current == ('{"personality":"newer"}',) and history == [current]


def test_outer_mute_deadline_reports_unknown_outcome_without_replaying(environment):
    from plugins.arteta_agent.registry import get_tool

    env = environment

    async def stalled(**kwargs):
        env.calls.append(kwargs)
        await asyncio.Event().wait()

    env.ctx.bot = SimpleNamespace(set_group_ban=stalled)
    pending = request(env, "mute_member", {"user_id": "123", "deduct_favor": True})
    get_tool("mute_member").timeout_seconds = 0.01
    message = confirm(env, pending.pending_action_id)
    assert "QQ 可能已执行" in message and "好感度未扣除" in message
    assert favor(env) == (205, "核心首发")
    assert len(env.calls) == 1
    assert "PermissionRequired" in confirm(env, pending.pending_action_id)
    assert len(env.calls) == 1


def test_discipline_missing_player_preserves_table_and_reports_mute_only(environment):
    env = environment
    pending = request(env, "mute_member", {"user_id": "999", "deduct_favor": True})
    message = confirm(env, pending.pending_action_id)
    assert "禁言已执行" in message and "扣除10点信任度失败" in message
    with sqlite3.connect(str(env.db)) as connection:
        assert connection.execute("SELECT * FROM players WHERE user_id='999'").fetchall() == []
    assert env.calls == [{"group_id": 100, "user_id": 999, "duration": 600}]
    assert "PermissionRequired" in confirm(env, pending.pending_action_id)
    assert len(env.calls) == 1


@pytest.mark.parametrize("deleted", [None, 0, 2])
def test_clear_confirmation_names_target_group(environment, deleted):
    text = management.build_clear_memory_message(deleted, "200")
    assert "200" in text and "本群" not in text


def test_profile_refresh_prefers_live_target_nickname_over_pending_name(environment, monkeypatch):
    calls = []

    async def profile(*args):
        return {"current_nickname": "Live Saka", "level": "一线队", "favorability": 195}

    async def update(*args):
        calls.append(args)
        return True

    monkeypatch.setattr(management, "_get_profile_runtime", lambda: SimpleNamespace(
        get_user_profile=profile, update_user_profile=update))
    pending = request(environment, "update_user_profile_by_llm", {"user_id": "123", "nickname": "Stale Saka"})
    assert "已触发" in confirm(environment, pending.pending_action_id)
    assert calls == [("123", "100", "Live Saka", "一线队", 195)]


@pytest.mark.parametrize("field,value", [("nickname", "New name"), ("level", "一线队"), ("favorability", 194)])
def test_profile_refresh_rejects_changed_player_facts(environment, field, value):
    env = environment
    with sqlite3.connect(str(env.db)) as connection:
        connection.execute("ALTER TABLE players ADD COLUMN profile_json TEXT DEFAULT '{}'")
        connection.execute("CREATE TABLE messages (user_id TEXT, group_id TEXT, message TEXT, timestamp INTEGER)")
        connection.execute("INSERT INTO messages VALUES ('123','100','sample',1700000000)")
        connection.execute("""CREATE TABLE profile_updates (
            id INTEGER PRIMARY KEY, user_id TEXT, group_id TEXT, old_profile TEXT, new_profile TEXT,
            trigger_message TEXT, timestamp INTEGER)""")
    tree = ast.parse(Path("plugins/arteta_chat.py").read_text(encoding="utf-8"))
    nodes = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
             and node.name in {"update_user_profile", "get_message_count"}]

    async def provider(request):
        with sqlite3.connect(str(env.db)) as connection:
            connection.execute("UPDATE players SET " + field + "=? WHERE user_id='123' AND group_id='100'", (value,))
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"personality":"stale"}'}}]})

    prompt_inputs = []

    def prompt(*args, **kwargs):
        prompt_inputs.append(kwargs["variables"])
        return "profile prompt"

    namespace = {"DB_PATH": str(env.db), "aiosqlite": aiosqlite, "json": json, "re": re,
                 "time": time, "datetime": datetime, "PROFILE_ANALYSIS_PROMPT": "",
                 "get_prompt": prompt, "DEEPSEEK_API_KEY": "",
                 "DEEPSEEK_API_URL": "https://example.test", "DEEPSEEK_MODEL": "test",
                 "httpx": SimpleNamespace(AsyncClient=lambda **kwargs: httpx.AsyncClient(
                     transport=httpx.MockTransport(provider), **kwargs))}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "profile-facts", "exec"), namespace)
    assert asyncio.run(namespace["update_user_profile"]("123", "100", "Stale", "预备队", -99)) is False
    assert len(prompt_inputs) == 1
    assert (prompt_inputs[0]["nickname"], prompt_inputs[0]["level"], prompt_inputs[0]["favorability"]) == ("Saka", "核心首发", 205)
    with sqlite3.connect(str(env.db)) as connection:
        assert connection.execute("SELECT profile_json FROM players WHERE user_id='123' AND group_id='100'").fetchone() == ('{}',)
        assert connection.execute("SELECT COUNT(*) FROM profile_updates").fetchone() == (0,)
