import ast
import asyncio
from datetime import date, timedelta
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import types

import pytest

from plugins import arteta_entertainment as entertainment
from plugins.arteta_agent import behavior_policy
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.tools import qq_actions, behavior_policy as policy_tools


ROOT = Path(__file__).resolve().parents[1]


class Finished(Exception):
    pass


class Matcher:
    def handle(self):
        return lambda function: function

    async def finish(self, text=None):
        raise Finished(text)


class Bot:
    self_id = "999"

    def __init__(self, info=None, fail_at=0, after=None, response=None):
        self.info = info or {}
        self.calls = []
        self.sent = []
        self.likes = 0
        self.fail_at = fail_at
        self.after = after
        self.response = response

    async def call_api(self, name, **kwargs):
        self.calls.append((name, kwargs))
        if name == "get_group_member_info":
            return {"group_id": kwargs["group_id"], "user_id": kwargs["user_id"], **self.info}
        if name == "send_like":
            if self.fail_at == self.likes + 1:
                raise RuntimeError("uncertain protocol failure")
            self.likes += 1
            if self.after:
                self.after()
            return self.response
        assert name == "group_poke"

    async def send_group_msg(self, **kwargs):
        self.sent.append(kwargs)
        if self.after:
            self.after()

    async def send(self, event, message):
        self.sent.append(message)


def event(group=1, user="123", role="member"):
    return types.SimpleNamespace(group_id=group, user_id=user, get_user_id=lambda: user,
                                 sender=types.SimpleNamespace(user_id=user, role=role))


def context(bot=None, group="1", user="123", admin=False, role="member"):
    return ToolContext(bot=bot, event=event(int(group), user, role), group_id=str(group), user_id=user, is_admin=admin)


def argument(text):
    return types.SimpleNamespace(extract_plain_text=lambda: text)


def enabled(capability="pack", group="1", value=True):
    entertainment.set_enabled(context(group=group, admin=True), capability, value)


@pytest.fixture
def environment(tmp_path, monkeypatch):
    import nonebot

    monkeypatch.setenv("ARTETA_DB_PATH", str(tmp_path / "data.db"))
    monkeypatch.setenv("ARTETA_SWEARS_FILE", str(tmp_path / "oaths.json"))
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", str(tmp_path / "policies.db"))
    state = {"power": True}
    monkeypatch.setattr(entertainment, "is_bot_enabled", lambda: state["power"])
    monkeypatch.setitem(sys.modules, "plugins.arteta_mute", types.SimpleNamespace(is_muted=lambda group: state.get("muted", False)))
    monkeypatch.setattr(nonebot, "on_command", lambda *values, **options: Matcher())
    monkeypatch.setattr(nonebot, "get_driver", lambda: types.SimpleNamespace(config=types.SimpleNamespace(superusers={"555"})))
    modules = []
    for name in ("arteta_like", "arteta_swear"):
        spec = importlib.util.spec_from_file_location("entertainment_test_" + name, ROOT / "plugins" / (name + ".py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        modules.append(module)
    return types.SimpleNamespace(like=modules[0], swear=modules[1], root=tmp_path, state=state)


def quota(user="123"):
    conn = entertainment._connect()
    row = conn.execute("SELECT count FROM daily_likes WHERE user_id=? AND like_date=?", (user, date.today().isoformat())).fetchone()
    held = conn.execute("SELECT COALESCE(SUM(remaining),0) FROM entertainment_like_holds WHERE user_id=?", (user,)).fetchone()[0]
    conn.close()
    return (row[0] if row else 0), held


def test_default_off_and_pack_subfeature_override_group_isolation(environment):
    assert not any(entertainment.capability_enabled("1", feature) for feature in entertainment.CAPABILITIES)
    enabled()
    assert all(entertainment.capability_enabled("1", feature) for feature in entertainment.CAPABILITIES)
    assert not entertainment.capability_enabled("2", "likes")
    enabled("likes", value=False)
    assert not entertainment.capability_enabled("1", "likes")
    assert entertainment.capability_enabled("1", "oaths")
    enabled("pack", value=False)
    enabled("poke")
    assert entertainment.capability_enabled("1", "poke")
    assert not entertainment.capability_enabled("1", "oaths")


def test_disabled_command_and_agent_no_qq_api_or_quota_mutation(environment):
    bot = Bot()
    with pytest.raises(Finished, match="未启用"):
        asyncio.run(environment.like.handle_like_me(bot, event()))
    assert "未启用" in asyncio.run(qq_actions.send_like(context(bot), times=10))
    assert not asyncio.run(entertainment.handle_poke(bot, {"sub_type": "poke", "group_id": 1, "user_id": 123, "target_id": 999}, "admin", lambda: True))
    assert not bot.calls and not bot.sent
    assert quota() == (0, 0)
    assert entertainment.usage_counts("1") == {}


def test_settings_permissions_direct_policy_and_executor(environment):
    from plugins.arteta_agent.executor import execute_tool_call_result
    from plugins.arteta_agent.registry import clear_registry

    clear_registry()
    policy_tools.register_tools()
    for key in ("entertainment.enabled", "entertainment.likes.enabled"):
        with pytest.raises(PermissionError):
            policy_tools.update_behavior_policy(context(), key, value="true")
        result = asyncio.run(execute_tool_call_result({"function": {"name": "update_behavior_policy", "arguments": json.dumps({"key": key, "value": "true"})}}, context()))
        assert result.status == "permission_required" and not result.pending_action_id
    with pytest.raises(PermissionError):
        policy_tools.update_behavior_policy(context(), "reply.default_detail_mode", value="compact", mode=" hard ")
    for user, role in (("456", "owner"), ("444", "admin"), ("555", "member"), ("2648955710", "member")):
        with pytest.raises(Finished, match="likes=true"):
            asyncio.run(environment.like.handle_entertainment_settings(Bot(), event(user=user, role=role), argument("likes true")))
    with pytest.raises(Finished, match="likes=true"):
        asyncio.run(environment.like.handle_entertainment_settings(Bot(), event(), argument("")))
    clear_registry()


@pytest.mark.parametrize("value", [1, "true", None, {}, []])
def test_policy_strict_types_keys_and_scope(environment, value):
    with pytest.raises(ValueError):
        behavior_policy.set_group_policy("1", "entertainment.enabled", value)
    with pytest.raises(ValueError):
        behavior_policy.set_group_policy("1", "entertainment.other.enabled", True)
    with pytest.raises(ValueError):
        behavior_policy.set_group_policy("global", "entertainment.enabled", True)


def test_quota_shared_between_command_agent_and_groups_preserves_old_rows(environment):
    enabled("likes")
    enabled("likes", group="2")
    conn = entertainment._connect()
    with conn:
        conn.execute("INSERT INTO daily_likes VALUES (?,?,?)", ("123", date.today().isoformat(), 7))
    conn.close()
    bot = Bot()
    assert "点赞 2 次" in asyncio.run(qq_actions.send_like(context(bot), times=2))
    with pytest.raises(Finished, match="点赞 1 次"):
        asyncio.run(environment.like.handle_like_me(bot, event(group=2)))
    assert quota() == (10, 0)
    assert entertainment.usage_counts("1") == {"likes": 2}
    assert entertainment.usage_counts("2") == {"likes": 1}
    before = bot.likes
    assert "额度" in asyncio.run(qq_actions.send_like(context(bot), times=10))
    assert bot.likes == before


@pytest.mark.parametrize("info,limit", [({}, 10), ({"is_vip": True}, 50), ({"vip_level": 1}, 50), ({"role": "owner"}, 50)])
def test_like_enabled_limits_and_success_counts(environment, info, limit):
    enabled("likes")
    bot = Bot(info=info)
    with pytest.raises(Finished, match="点赞 {0} 次".format(limit)):
        asyncio.run(environment.like.handle_like_me(bot, event()))
    assert quota() == (limit, 0)
    assert entertainment.usage_counts("1") == {"likes": limit}
    assert all(kwargs["times"] == 1 for name, kwargs in bot.calls if name == "send_like")


def test_uncertain_like_failure_counts_only_acknowledged_success_and_no_retry(environment):
    enabled("likes")
    bot = Bot(fail_at=3)
    result = asyncio.run(entertainment.send_likes(context(bot), times=10))
    assert "点赞 2 次" in result and "不自动重试" in result
    assert len([name for name, kwargs in bot.calls if name == "send_like"]) == 3
    assert quota() == (2, 1)
    assert entertainment.usage_counts("1") == {"likes": 2}


def test_like_rejected_response_never_counted_as_success(environment):
    enabled("likes")
    bot = Bot(response={"status": "failed", "retcode": 10002})
    assert "点赞 0 次" in asyncio.run(entertainment.send_likes(context(bot), times=3))
    assert quota() == (0, 0)
    assert entertainment.usage_counts("1") == {}


def test_likes_concurrent_reservation_and_revocation(environment):
    enabled("likes")
    bot = Bot()

    async def concurrent():
        await asyncio.gather(*(entertainment.send_likes(context(bot), times=10) for index in range(4)))

    asyncio.run(concurrent())
    assert bot.likes == 10 and quota() == (10, 0)
    bot = Bot(after=lambda: enabled("likes", value=False))
    assert "点赞 1 次" in asyncio.run(entertainment.send_likes(context(bot, user="456"), times=10))
    assert quota("456") == (1, 0)


def test_quota_reservation_is_atomic_across_workers(environment):
    from concurrent.futures import ThreadPoolExecutor

    conn = entertainment._connect()
    conn.close()
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda index: entertainment._reserve_likes("789", 10, 10), range(6)))
    assert sum(result[2] for result in results) == 10
    assert quota("789") == (0, 10)
    for token, today, amount in results:
        entertainment._release_hold(token)
    assert quota("789") == (0, 0)


def test_old_quota_rows_preserved_and_prior_day_holds_expire(environment):
    conn = entertainment._connect()
    old_date = (date.today() - timedelta(days=1)).isoformat()
    with conn:
        conn.execute("INSERT INTO daily_likes VALUES (?,?,?)", ("123", old_date, 50))
        conn.execute("INSERT INTO entertainment_like_holds VALUES (?,?,?,?)", ("old", "123", old_date, 8))
    conn.close()
    enabled("likes")
    assert "点赞 1 次" in asyncio.run(entertainment.send_likes(context(Bot()), times=1))
    assert quota() == (1, 0)
    conn = entertainment._connect()
    assert conn.execute("SELECT count FROM daily_likes WHERE user_id=? AND like_date=?", ("123", old_date)).fetchone()[0] == 50
    conn.close()


def test_vip_event_role_fallback_and_no_requester_role_for_other_target(environment):
    enabled("likes")

    class NoInfo(Bot):
        async def call_api(self, name, **kwargs):
            if name == "get_group_member_info":
                raise RuntimeError("lookup unavailable")
            return await super().call_api(name, **kwargs)

    assert "上限 50" in asyncio.run(entertainment.send_likes(context(NoInfo(), role="owner"), times=1))
    bot = NoInfo()
    assert "无法确认点赞目标属于本群" in asyncio.run(entertainment.send_likes(context(bot, role="owner"), user_id="456", times=1))
    assert bot.likes == 0 and quota("456") == (0, 0)


def test_like_ids_share_quota_and_tool_disable_blocks_direct_calls(environment):
    enabled("likes")
    bot = Bot()
    ctx = context(bot)
    assert "点赞 9 次" in asyncio.run(entertainment.send_likes(ctx, user_id="000123", times=9))
    assert "点赞 1 次" in asyncio.run(entertainment.send_likes(ctx, user_id="123", times=9))
    assert quota("123") == (10, 0) and quota("000123") == (0, 0)
    behavior_policy.set_tool_disabled("1", "send_like")
    seen = list(bot.calls)
    assert "工具开关" in asyncio.run(qq_actions.send_like(ctx, user_id="456"))
    assert bot.calls == seen


def test_like_batch_stops_at_midnight_and_accounts_the_started_call(environment, monkeypatch):
    enabled("likes")
    first_day = date.today()
    second_day = first_day + timedelta(days=1)
    current = [first_day]
    monkeypatch.setattr(entertainment, "date", types.SimpleNamespace(today=lambda: current[0]))
    async def exercise():
        first_started = asyncio.Event()
        finish_first = asyncio.Event()

        class MidnightBot(Bot):
            async def call_api(self, name, **kwargs):
                if name == "send_like":
                    first_started.set()
                    await finish_first.wait()
                return await super().call_api(name, **kwargs)

        bot = MidnightBot()
        next_bot = Bot()
        batch = asyncio.create_task(entertainment.send_likes(context(bot), times=10))
        await asyncio.wait_for(first_started.wait(), timeout=2)
        current[0] = second_day
        assert "点赞 10 次" in await entertainment.send_likes(context(next_bot), times=10)
        finish_first.set()
        assert "日期已切换" in await batch
        assert bot.likes == 1 and next_bot.likes == 10

    asyncio.run(exercise())
    conn = entertainment._connect()
    try:
        expected = [(first_day.isoformat(), 1), (second_day.isoformat(), 10)]
        assert conn.execute("SELECT like_date,count FROM daily_likes ORDER BY like_date").fetchall() == expected
        assert conn.execute("SELECT usage_date,success_count FROM entertainment_usage ORDER BY usage_date").fetchall() == expected
    finally:
        conn.close()


def test_like_and_poke_read_policies_off_the_event_loop(environment, monkeypatch):
    enabled()
    event_thread = threading.get_ident()
    policy_reads = []
    read_capability = entertainment.capability_enabled

    def observed(group_id, capability):
        policy_reads.append((capability, threading.get_ident()))
        return read_capability(group_id, capability)

    monkeypatch.setattr(entertainment, "capability_enabled", observed)
    bot = Bot()
    notice = {"sub_type": "poke", "group_id": 1, "user_id": 123, "target_id": 999}
    assert "点赞 1 次" in asyncio.run(entertainment.send_likes(context(bot), times=1))
    assert asyncio.run(entertainment.handle_poke(bot, notice, "admin", lambda: True))
    assert {name for name, _ in policy_reads} == {"likes", "poke"}
    assert all(thread != event_thread for _, thread in policy_reads)


def test_direct_like_timeout_keeps_only_the_uncertain_unit(environment, monkeypatch):
    enabled("likes")
    monkeypatch.setattr(entertainment, "QQ_API_TIMEOUT_SECONDS", 0.1)

    class Stalled(Bot):
        async def call_api(self, name, **kwargs):
            if name == "send_like":
                self.calls.append((name, kwargs))
                await asyncio.Event().wait()
            return await super().call_api(name, **kwargs)

    bot = Stalled()
    assert "未结算请求保留额度" in asyncio.run(entertainment.send_likes(context(bot), times=5))
    assert [name for name, _ in bot.calls] == ["get_group_member_info", "send_like"]
    assert quota() == (0, 1)


def test_privates_forged_scope_and_power_fail_before_qq_api(environment):
    enabled("likes")
    bot = Bot()
    ctx = context(bot)
    ctx.extra["pending_action_db_path"] = str(environment.root / "pending.db")
    ctx.group_id = "2"
    with pytest.raises(PermissionError):
        asyncio.run(entertainment.send_likes(ctx))
    ctx = context(bot)
    ctx.is_group = False
    with pytest.raises(PermissionError):
        asyncio.run(entertainment.send_likes(ctx))
    environment.state["power"] = False
    assert "电源" in asyncio.run(entertainment.send_likes(context(bot)))
    assert not bot.calls


@pytest.mark.parametrize("key", ["effect_allowed", "send_allowed"])
def test_request_predicate_checked_after_awaited_lookup_and_each_like(environment, key):
    enabled("likes")
    allowed = {"value": True, "checks": 0}

    async def predicate():
        await asyncio.sleep(0)
        allowed["checks"] += 1
        return allowed["value"]

    class LookupRevokes(Bot):
        async def call_api(self, name, **kwargs):
            result = await super().call_api(name, **kwargs)
            if name == "get_group_member_info":
                allowed["value"] = False
            return result

    bot = LookupRevokes()
    ctx = context(bot)
    ctx.extra[key] = predicate
    result = asyncio.run(entertainment.send_likes(ctx, times=3))
    assert "点赞 0 次" in result and bot.likes == 0
    assert allowed["checks"] == 2
    assert quota() == (0, 0)
    allowed["value"] = True
    bot = Bot(after=lambda: allowed.__setitem__("value", False))
    ctx.bot = bot
    assert "点赞 1 次" in asyncio.run(entertainment.send_likes(ctx, times=3))
    assert bot.likes == 1 and quota() == (1, 0)


def test_mute_during_member_lookup_and_after_like_stops_effects(environment):
    enabled("likes")

    class LookupMutes(Bot):
        async def call_api(self, name, **kwargs):
            result = await super().call_api(name, **kwargs)
            if name == "get_group_member_info":
                environment.state["muted"] = True
            return result

    bot = LookupMutes()
    assert "点赞 0 次" in asyncio.run(entertainment.send_likes(context(bot), times=3))
    assert not bot.likes and quota() == (0, 0)
    environment.state["muted"] = False
    bot = Bot(after=lambda: environment.state.__setitem__("muted", True))
    assert "点赞 1 次" in asyncio.run(entertainment.send_likes(context(bot), times=3))
    assert bot.likes == 1 and quota() == (1, 0)


def test_settlement_failure_reports_accepted_outcome_and_preserves_hold(environment, monkeypatch):
    enabled("likes")
    bot = Bot()

    def failure(*values):
        raise sqlite3.OperationalError("locked settlement")

    monkeypatch.setattr(entertainment, "_settle_like", failure)
    result = asyncio.run(entertainment.send_likes(context(bot), times=3))
    assert "QQ已确认点赞 1 次" in result and "已记账 0 次" in result and "未完全结算" in result
    assert bot.likes == 1 and quota() == (0, 1)
    assert entertainment.usage_counts("1") == {}


def test_release_failure_retains_quota_evidence_and_known_success(environment, monkeypatch):
    enabled("likes")
    bot = Bot(after=lambda: enabled("likes", value=False))

    def failure(*values):
        raise sqlite3.OperationalError("locked release")

    monkeypatch.setattr(entertainment, "_release_hold", failure)
    result = asyncio.run(entertainment.send_likes(context(bot), times=3))
    assert "点赞 1 次" in result and "释放失败" in result
    assert quota() == (1, 2)
    assert entertainment.usage_counts("1") == {"likes": 1}


def test_sqlite_contention_fails_closed_with_short_lock_wait(environment):
    import time

    enabled("likes")
    conn = entertainment._connect()
    conn.execute("BEGIN IMMEDIATE")
    try:
        bot = Bot()
        start = time.monotonic()
        result = asyncio.run(entertainment.send_likes(context(bot), times=3))
        assert time.monotonic() - start < 1.5
        assert "额度暂不可用，未发送点赞" in result and not bot.likes
    finally:
        conn.rollback()
        conn.close()


@pytest.mark.parametrize("response", [False, {"status": "failed", "retcode": 10002}])
def test_failed_poke_text_response_does_not_continue_to_poke(environment, response):
    enabled("poke")

    class RejectedText(Bot):
        async def send_group_msg(self, **kwargs):
            self.sent.append(kwargs)
            return response

    bot = RejectedText()
    raw = {"sub_type": "poke", "group_id": 1, "user_id": 123, "target_id": 999}
    assert not asyncio.run(entertainment.handle_poke(bot, raw, "admin", lambda: True))
    assert len(bot.sent) == 1 and not bot.calls
    assert entertainment.usage_counts("1") == {}


def test_agent_pending_confirmation_retains_gate_and_no_mutation_before_confirmation(environment):
    from plugins.arteta_agent.executor import execute_tool_call_result
    from plugins.arteta_agent.registry import clear_registry

    clear_registry()
    qq_actions.register_tools()
    bot = Bot()
    ctx = context(bot)
    call = {"function": {"name": "send_like", "arguments": '{"times":2}'}}
    result = asyncio.run(execute_tool_call_result(call, ctx))
    assert result.status == "disabled" and not result.pending_action_id and not bot.calls
    enabled("likes")
    result = asyncio.run(execute_tool_call_result(call, ctx))
    assert result.pending_action_id and not bot.calls
    ctx.extra["confirmed_action_id"] = result.pending_action_id
    enabled("likes", value=False)
    assert asyncio.run(execute_tool_call_result(call, ctx)).status == "disabled"
    assert not bot.calls
    enabled("likes")
    assert "点赞 2 次" in asyncio.run(execute_tool_call_result(call, ctx)).content
    assert bot.likes == 2
    delivered = list(bot.calls)
    assert asyncio.run(execute_tool_call_result(call, ctx)).status != "ok"
    assert bot.likes == 2 and bot.calls == delivered
    clear_registry()


def test_revocation_during_confirmation_lookup_leaves_confirmation_retryable(environment):
    from plugins.arteta_agent.executor import execute_tool_call_result
    from plugins.arteta_agent.pending import store_from_context
    from plugins.arteta_agent.registry import clear_registry

    clear_registry()
    qq_actions.register_tools()
    enabled("likes")
    allowed = [True]

    class RevokingBot(Bot):
        async def call_api(self, name, **kwargs):
            response = await super().call_api(name, **kwargs)
            if name == "get_group_member_info":
                allowed[0] = False
            return response

    async def request_allowed():
        return allowed[0]

    bot = RevokingBot()
    ctx = context(bot)
    ctx.tool_effects_allowed = request_allowed
    ctx.extra["pending_action_db_path"] = str(environment.root / "pending.db")
    call = {"function": {"name": "send_like", "arguments": '{"times":2}'}}
    pending = asyncio.run(execute_tool_call_result(call, ctx)).pending_action_id
    assert pending
    ctx.extra["confirmed_action_id"] = pending
    store = store_from_context(ctx)
    assert "点赞 0 次" in asyncio.run(execute_tool_call_result(call, ctx)).content
    assert not bot.likes and store.get_action(pending) is not None
    ctx.bot = Bot()
    allowed[0] = True
    assert "点赞 2 次" in asyncio.run(execute_tool_call_result(call, ctx)).content
    assert store.get_action(pending) is None
    clear_registry()


@pytest.mark.parametrize("power,allowed", [(False, True), (True, False)])
def test_poke_power_mute_and_disabled_gate(environment, power, allowed):
    enabled("poke")
    environment.state["power"] = power
    bot = Bot()
    raw = {"sub_type": "poke", "group_id": 1, "user_id": 123, "target_id": 999}
    assert not asyncio.run(entertainment.handle_poke(bot, raw, "admin", lambda: allowed))
    assert not bot.calls and not bot.sent


def test_poke_success_revocation_failure_and_echo_loop(environment):
    enabled("poke")
    raw = {"sub_type": "poke", "group_id": 1, "user_id": 123, "target_id": 999}
    bot = Bot()
    assert asyncio.run(entertainment.handle_poke(bot, raw, "admin", lambda: True))
    assert bot.calls == [("group_poke", {"group_id": 1, "user_id": 123})]
    assert entertainment.usage_counts("1") == {"poke": 1}
    bot = Bot(after=lambda: enabled("poke", value=False))
    assert not asyncio.run(entertainment.handle_poke(bot, raw, "admin", lambda: True))
    assert bot.sent and not bot.calls
    enabled("poke")
    assert not asyncio.run(entertainment.handle_poke(bot, dict(raw, user_id=999, target_id=123), "admin", lambda: True))


def test_poke_rejected_or_failed_call_does_not_count_success(environment):
    enabled("poke")

    class BadPoke(Bot):
        async def call_api(self, name, **kwargs):
            self.calls.append((name, kwargs))
            return {"retcode": 10002, "status": "failed"}

    raw = {"sub_type": "poke", "group_id": 1, "user_id": 123, "target_id": 999}
    bot = BadPoke()
    assert not asyncio.run(entertainment.handle_poke(bot, raw, "admin", lambda: True))
    assert bot.calls == [("group_poke", {"group_id": 1, "user_id": 123})]
    assert entertainment.usage_counts("1") == {}


def test_poke_redelivery_does_not_repeat_after_usage_failure(environment, monkeypatch):
    enabled("poke")
    calls = []

    def fail_usage(*args):
        calls.append(args)
        raise sqlite3.OperationalError()

    monkeypatch.setattr(entertainment, "record_usage", fail_usage)
    raw = {"sub_type": "poke", "group_id": 1, "user_id": 123, "target_id": 999, "time": 12345}
    bot = Bot()

    def fail_gate():
        raise RuntimeError("gate unavailable")

    assert not asyncio.run(entertainment.handle_poke(bot, raw, "admin", fail_gate))
    assert not bot.sent and not bot.calls
    assert asyncio.run(entertainment.handle_poke(bot, raw, "admin", lambda: True))
    assert not asyncio.run(entertainment.handle_poke(bot, raw, "admin", lambda: True))
    assert len(bot.sent) == 1 and len(bot.calls) == 1 and calls == [("1", "poke")]


def test_actual_poke_handler_retains_power_mute_predicate(environment):
    tree = ast.parse((ROOT / "plugins" / "arteta_chat.py").read_text(encoding="utf-8"))
    function = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_notices")
    function.decorator_list = []
    namespace = {"Bot": object, "NoticeEvent": object, "entertainment": entertainment,
                 "ADMIN_QQ": "admin", "is_bot_enabled": lambda: True, "is_muted": lambda group: group == "1"}
    exec(compile(ast.Module(body=[function], type_ignores=[]), "poke-handler-test", "exec"), namespace)
    enabled("poke")
    bot = Bot()
    asyncio.run(namespace["handle_notices"](bot, types.SimpleNamespace(dict=lambda: {
        "sub_type": "poke", "group_id": 1, "user_id": 123, "target_id": 999})))
    assert not bot.calls and not bot.sent


def test_disabled_oaths_preserve_history_read_export_and_clear_scope(environment):
    swear = environment.swear
    local = {"group_id": "1", "time": "old", "content": "local"}
    initial = {"123": [{"time": "old", "content": "legacy"}, {"group_id": "2", "time": "old", "content": "other-group"}, local],
               "456": [{"time": "old", "content": "other-user"}]}
    swear.save_swears(initial)
    bot = Bot()
    with pytest.raises(Finished, match="未启用"):
        asyncio.run(swear.handle_swear(bot, event(), argument("new")))
    assert swear.load_swears() == initial
    assert json.loads(swear.export_swears("123", "1")) == [local]
    with pytest.raises(Finished):
        asyncio.run(swear.handle_export_swear(bot, event()))
    assert "local" in "".join(message.data["text"] for message in bot.sent)
    assert "legacy" not in "".join(message.data["text"] for message in bot.sent)
    assert "other-group" not in "".join(message.data["text"] for message in bot.sent)
    with pytest.raises(Finished):
        asyncio.run(swear.handle_swear(bot, event(), argument("/CLEAR")))
    assert swear.load_swears() == {"123": initial["123"][:2], "456": initial["456"]}
    private = types.SimpleNamespace(get_user_id=lambda: "123")
    bot.sent.clear()
    with pytest.raises(Finished):
        asyncio.run(swear.handle_export_swear(bot, private))
    assert "legacy" in "".join(message.data["text"] for message in bot.sent)
    assert "other-group" not in "".join(message.data["text"] for message in bot.sent)
    with pytest.raises(Finished):
        asyncio.run(swear.handle_swear(bot, private, argument("/CLEAR")))
    assert swear.load_swears() == {"123": [initial["123"][1]], "456": initial["456"]}


def test_oath_success_limits_group_scope_and_usage_no_raw_messages(environment):
    enabled("oaths")
    swear = environment.swear
    bot = Bot()
    with pytest.raises(Finished):
        asyncio.run(swear.handle_swear(bot, event(), argument("private-oath-[CQ:at,qq=all]")))
    assert entertainment.usage_counts("1") == {"oaths": 1}
    assert json.loads(swear.export_swears("123", "2")) == []
    data = swear.load_swears()
    data["123"] *= 100
    swear.save_swears(data)
    with pytest.raises(Finished):
        asyncio.run(swear.handle_swear(bot, event(), argument("exceeds-limit")))
    assert len(swear.load_swears()["123"]) == 100
    assert entertainment.usage_counts("1") == {"oaths": 1}
    conn = entertainment._connect()
    columns = [row[1] for row in conn.execute("PRAGMA table_info(entertainment_usage)")]
    assert columns == ["usage_date", "group_id", "capability", "success_count"]
    assert "private-oath" not in str(conn.execute("SELECT * FROM entertainment_usage").fetchall())
    conn.close()


def test_oath_corruption_and_atomic_write_failure_preserve_file(environment, monkeypatch):
    enabled("oaths")
    swear = environment.swear
    swear.SWEARS_FILE.write_text("broken-json", encoding="utf-8")
    with pytest.raises(Finished, match="原文件已保留"):
        asyncio.run(swear.handle_swear(Bot(), event(), argument("new")))
    assert swear.SWEARS_FILE.read_text(encoding="utf-8") == "broken-json"
    swear.save_swears({"123": [{"time": "old", "content": "preserved"}]})
    previous = swear.SWEARS_FILE.read_bytes()
    monkeypatch.setattr(swear.os, "replace", lambda *values: (_ for _ in ()).throw(OSError("disk failure")))
    with pytest.raises(Finished, match="原文件已保留"):
        asyncio.run(swear.handle_swear(Bot(), event(), argument("new")))
    assert swear.SWEARS_FILE.read_bytes() == previous
    assert entertainment.usage_counts("1") == {}
    assert not list(environment.root.glob(".oaths-*.tmp"))


def test_expired_or_malformed_opt_in_does_not_enable_capability(environment):
    behavior_policy.set_group_policy("1", "entertainment.likes.enabled", True, ttl_turns=1)
    behavior_policy.consume_group_policy_turn("1")
    assert not entertainment.capability_enabled("1", "likes")
    enabled("likes")
    conn = sqlite3.connect(os.environ["ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH"])
    with conn:
        conn.execute("UPDATE behavior_policies SET value_json=? WHERE policy_key=?", ('"true"', "entertainment.likes.enabled"))
    conn.close()
    assert not entertainment.capability_enabled("1", "likes")


def test_usage_retention_row_and_counter_bounds(environment, monkeypatch):
    monkeypatch.setattr(entertainment, "MAX_USAGE_ROWS", 8)
    conn = entertainment._connect()
    with conn:
        conn.execute("INSERT INTO entertainment_usage VALUES (?,?,?,?)",
                     ((date.today() - timedelta(days=31)).isoformat(), "old-group", "likes", 5))
    conn.close()
    for group in range(20):
        entertainment.record_usage(str(group), "likes", entertainment.MAX_USAGE_COUNT)
    entertainment.record_usage("19", "likes", 5)
    conn = entertainment._connect()
    assert conn.execute("SELECT COUNT(*) FROM entertainment_usage").fetchone()[0] == 8
    assert not entertainment.usage_counts("old-group")
    assert entertainment.usage_counts("19") == {"likes": entertainment.MAX_USAGE_COUNT}
    conn.close()


def test_pure_service_and_real_command_registration(environment):
    script = """
import nonebot
def forbidden(*args, **kwargs):
    raise AssertionError('not pure')
original = nonebot.get_driver
nonebot.get_driver = forbidden
import plugins.arteta_entertainment
nonebot.get_driver = original
nonebot.init(_env_file=None, log_level='CRITICAL')
import plugins.arteta_like as likes
import plugins.arteta_swear as oaths
assert likes.like_cmd.handlers and likes.settings_cmd.handlers
assert oaths.swear_cmd.handlers and oaths.check_swear_cmd.handlers and oaths.export_cmd.handlers
"""
    result = subprocess.run([sys.executable, "-c", script], cwd=str(ROOT), capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("predicate", ["tool_effects_allowed", "effect_allowed", "send_allowed"])
def test_request_revoked_during_policy_read_never_sends_likes(environment, monkeypatch, predicate):
    enabled("likes")
    bot = Bot()
    ctx = context(bot)
    state = {"permitted": True}
    evaluations = []

    async def permitted():
        evaluations.append(state["permitted"])
        return state["permitted"]

    def policy(group):
        state["permitted"] = False
        return True

    if predicate == "tool_effects_allowed":
        ctx.tool_effects_allowed = permitted
    else:
        ctx.extra[predicate] = permitted
    monkeypatch.setattr(entertainment, "_likes_policy_enabled", policy)
    assert "阻止" in asyncio.run(entertainment.send_likes(ctx, times=2))
    assert evaluations == [False]
    assert bot.calls == [] and bot.likes == 0
    assert quota() == (0, 0)


@pytest.mark.parametrize("result", [False, "error", "power_off", "revoke_after_text"])
def test_poke_awaits_async_request_gate_and_fails_closed(environment, result):
    enabled("poke")
    bot = Bot()
    evaluations = []

    async def permitted():
        await asyncio.sleep(0)
        evaluations.append(len(bot.sent))
        if result == "error":
            raise RuntimeError("predicate failed")
        if result == "power_off":
            environment.state["power"] = False
            return True
        return result == "revoke_after_text" and not bot.sent

    raw = {"sub_type": "poke", "group_id": 1, "user_id": 123, "target_id": 999}
    assert not asyncio.run(entertainment.handle_poke(bot, raw, "admin", permitted))
    assert evaluations == ([0, 1] if result == "revoke_after_text" else [0])
    assert len(bot.sent) == (1 if result == "revoke_after_text" else 0)
    assert bot.calls == []
    assert entertainment.usage_counts("1") == {}
