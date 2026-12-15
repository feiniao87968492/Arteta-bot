import asyncio
import ast
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import types
from datetime import date, datetime, timedelta

import pytest

from plugins import arteta_reports as reports
from plugins.arteta_agent import behavior_policy
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.tools import behavior_policy as policy_tools


ROOT = Path(__file__).resolve().parents[1]


class Finished(Exception):
    pass


class Matcher:
    def __init__(self):
        self.replies = []

    def handle(self):
        return lambda function: function

    async def finish(self, text=None):
        self.replies.append(text)
        raise Finished(text)


class FakeBot:
    def __init__(self, groups, after_send=None, broken_list=False):
        self.groups = groups
        self.sent = []
        self.after_send = after_send
        self.broken_list = broken_list

    async def call_api(self, name, **kwargs):
        if name == "get_group_list":
            if self.broken_list:
                raise RuntimeError("offline")
            return [{"group_id": group} for group in self.groups]
        assert name == "send_group_msg"
        assert kwargs["group_id"] in self.groups
        self.sent.append(kwargs)
        if self.after_send:
            self.after_send()


def event(group=1, user="2648955710", role="member"):
    return types.SimpleNamespace(group_id=group, user_id=user,
                                 get_user_id=lambda: user,
                                 sender=types.SimpleNamespace(user_id=user, role=role))


def args(text=""):
    return types.SimpleNamespace(extract_plain_text=lambda: text)


def context(group="1", user="2648955710", admin=True, bot=None):
    return ToolContext(bot=bot, event=event(int(group), user), user_id=user,
                       group_id=str(group), is_admin=admin)


@pytest.fixture
def environment(tmp_path, monkeypatch):
    import nonebot

    monkeypatch.setenv("ARTETA_DB_PATH", str(tmp_path / "messages.db"))
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", str(tmp_path / "policies.db"))
    state = {"power": True}
    monkeypatch.setattr(reports, "is_bot_enabled", lambda: state["power"])
    monkeypatch.setattr(nonebot, "on_command", lambda *values, **options: Matcher())
    monkeypatch.setattr(nonebot, "on_message", lambda *values, **options: Matcher())
    monkeypatch.setattr(nonebot, "get_driver", lambda: types.SimpleNamespace(
        config=types.SimpleNamespace(model_dump=lambda: {}, superusers={"super"})))
    monkeypatch.setitem(sys.modules, "nonebot_plugin_apscheduler", types.SimpleNamespace(
        scheduler=types.SimpleNamespace(scheduled_job=lambda *values, **options: lambda function: function)))
    monkeypatch.setitem(sys.modules, "plugins.arteta_model_gateway", types.SimpleNamespace(
        get_model_gateway=lambda config: types.SimpleNamespace(api_key="", chat_url="", model="")))
    monkeypatch.setitem(sys.modules, "plugins.arteta_knowledge", types.SimpleNamespace(clear_cache=lambda: None))
    monkeypatch.setitem(sys.modules, "plugins.arteta_reply_delivery", None)
    loaded = []
    for name in ("arteta_daily", "arteta_weekly"):
        spec = importlib.util.spec_from_file_location("report_test_" + name, ROOT / "plugins" / (name + ".py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        monkeypatch.setattr(module, "is_bot_enabled", lambda: state["power"])
        loaded.append(module)
    daily, weekly = loaded
    monkeypatch.setattr(weekly, "KNOWLEDGE_BASE_DIR", str(tmp_path / "knowledge"))
    calls = {"daily": [], "weekly": [], "fetch": 0, "cache": 0}

    async def summary(messages):
        calls["daily"].append(messages)
        return "daily-body"

    async def fetch():
        calls["fetch"] += 1
        return [("news", "https://www.bbc.com/sport/article")]

    async def report(articles):
        calls["weekly"].append(articles)
        return "weekly-body"

    monkeypatch.setattr(daily, "generate_summary", summary)
    monkeypatch.setattr(weekly, "fetch_arsenal_news", fetch)
    monkeypatch.setattr(weekly, "generate_weekly_report", report)
    monkeypatch.setattr(weekly, "clear_cache", lambda: calls.__setitem__("cache", calls["cache"] + 1))
    bots = {"first": FakeBot([1, 2]), "second": FakeBot([2, 3])}
    monkeypatch.setattr(nonebot, "get_bots", lambda: bots)
    conn = sqlite3.connect(daily.DB_PATH)
    with conn:
        for group in (1, 2, 3):
            conn.execute("INSERT INTO daily_messages (user_id,group_id,nickname,message,timestamp) VALUES (?,?,?,?,?)",
                         ("u", str(group), "player", "group-" + str(group), reports.day_window()[0] + 60))
    conn.close()
    return types.SimpleNamespace(daily=daily, weekly=weekly, bots=bots, calls=calls, state=state, root=tmp_path)


def subscribe(group, kind, draft=False):
    reports.update_report_setting(context(str(group)), kind, "subscribed", True)
    reports.update_report_setting(context(str(group)), kind, "draft_only", draft)


def test_concurrent_report_settings_without_explicit_sqlite_setting(environment, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.delenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH")
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(environment.root / "policies.json"))
    writes = [(group, kind, setting) for group in (1, 2) for kind in ("daily", "weekly")
              for setting in ("subscribed", "draft_only")]
    ready = threading.Barrier(len(writes))

    def update(target):
        group, kind, setting = target
        ready.wait(timeout=5)
        reports.update_report_setting(context(str(group)), kind, setting, True)

    with ThreadPoolExecutor(max_workers=len(writes)) as workers:
        list(workers.map(update, writes))
    for group in (1, 2):
        for kind in ("daily", "weekly"):
            assert reports.report_settings(str(group), kind) == {"subscribed": True, "draft_only": True}
    assert not (environment.root / "policies.json").exists()


def test_default_off_independent_persisted_group_settings(environment):
    assert reports.report_settings("1", "daily") == {"subscribed": False, "draft_only": True}
    reports.update_report_setting(context(), "daily", "subscribed", True)
    assert reports.report_settings("1", "daily")["subscribed"]
    assert not reports.report_settings("1", "weekly")["subscribed"]
    assert not reports.report_settings("2", "daily")["subscribed"]
    conn = sqlite3.connect(os.environ["ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH"])
    assert conn.execute("SELECT value_json FROM behavior_policies WHERE group_id='1' AND policy_key='reports.daily.subscribed'").fetchone() == ("true",)
    conn.close()
    assert "daily: subscribed=true" in reports.show_report_settings(context(admin=False))


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_scheduled_default_unsubscribed_no_generation_or_send(environment, kind):
    asyncio.run(getattr(environment, kind).__dict__["daily_summary_job" if kind == "daily" else "weekly_news_job"]())
    assert not environment.calls[kind]
    assert not environment.calls["fetch"]
    assert all(not bot.sent for bot in environment.bots.values())


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_scheduled_routes_each_subscribed_group_once_via_member_bot(environment, kind):
    subscribe(1, kind)
    subscribe(2, kind)
    subscribe(3, kind)
    job = environment.daily.daily_summary_job if kind == "daily" else environment.weekly.weekly_news_job
    asyncio.run(job())
    assert [message["group_id"] for message in environment.bots["first"].sent] == [1, 2]
    assert [message["group_id"] for message in environment.bots["second"].sent] == [3]
    if kind == "weekly":
        assert len(environment.calls[kind]) == 1
        assert environment.calls["cache"] == 1
    else:
        assert len(environment.calls[kind]) == 3
        assert {rows[0][1] for rows in environment.calls[kind]} == {"group-1", "group-2", "group-3"}


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_scheduled_draft_only_saves_without_send_or_shared_knowledge(environment, kind):
    subscribe(2, kind, draft=True)
    asyncio.run(environment.daily.daily_summary_job() if kind == "daily" else environment.weekly.weekly_news_job())
    assert reports.load_report_draft("2", kind) == kind + "-body"
    assert reports.load_report_draft("1", kind) == ""
    assert all(not bot.sent for bot in environment.bots.values())
    assert environment.calls["cache"] == 0
    assert not (environment.root / "knowledge" / "weekly-news.md").exists()


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_power_off_prevents_scheduled_and_manual_provider_calls(environment, kind):
    subscribe(1, kind)
    environment.state["power"] = False
    module = getattr(environment, kind)
    asyncio.run(module.daily_summary_job() if kind == "daily" else module.weekly_news_job())
    with pytest.raises(Finished, match="电源已关闭"):
        asyncio.run(module.handle_manual_summary(environment.bots["first"], event(), args()) if kind == "daily"
                    else module.handle_weekly_manual(environment.bots["first"], event(), args()))
    assert not environment.calls[kind]
    assert not environment.calls["fetch"]
    assert all(not bot.sent for bot in environment.bots.values())


@pytest.mark.parametrize("kind", ["daily", "weekly"])
@pytest.mark.parametrize("action", ["", "草稿", "发布"])
def test_manual_admin_current_group_and_draft_publish(environment, kind, action):
    module = getattr(environment, kind)
    bot = environment.bots["first"]
    reports.save_report_draft("2", kind, "other-group-secret")
    if action == "发布":
        reports.save_report_draft("1", kind, "saved-body")
    with pytest.raises(Finished):
        asyncio.run(module.handle_manual_summary(bot, event(), args(action)) if kind == "daily"
                    else module.handle_weekly_manual(bot, event(), args(action)))
    assert [message["group_id"] for message in bot.sent] == ([] if action == "草稿" else [1])
    delivered = "".join(message["message"].data["text"] for message in bot.sent)
    if action != "草稿":
        assert ("saved-body" if action == "发布" else kind + "-body") in delivered
    assert "other-group-secret" not in delivered
    assert all(not other.sent for name, other in environment.bots.items() if name != "first")
    assert reports.load_report_draft("2", kind) == "other-group-secret"
    assert reports.load_report_draft("1", kind) == ("saved-body" if action == "发布" else kind + "-body")
    assert not reports.report_settings("1", kind)["subscribed"]
    if action == "发布":
        assert not environment.calls[kind]
        assert not environment.calls["fetch"]


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_manual_nonadmin_denied_before_generation(environment, kind):
    module = getattr(environment, kind)
    with pytest.raises(Finished, match="只有教练组"):
        asyncio.run(module.handle_manual_summary(environment.bots["first"], event(user="ordinary"), args()) if kind == "daily"
                    else module.handle_weekly_manual(environment.bots["first"], event(user="ordinary"), args()))
    assert not environment.calls[kind]
    assert not environment.calls["fetch"]
    assert not environment.bots["first"].sent


@pytest.mark.parametrize("value", ["true", 1, None, {}, []])
def test_report_policy_rejects_nonbooleans_and_unknown_keys(environment, value):
    with pytest.raises(ValueError):
        behavior_policy.set_group_policy("1", "reports.daily.subscribed", value)
    with pytest.raises(ValueError):
        behavior_policy.set_group_policy("1", "reports.any.broadcast", True)
    with pytest.raises(ValueError):
        behavior_policy.set_group_policy("global", "reports.daily.subscribed", True)


def test_policy_tool_and_executor_deny_nonadmin_report_updates(environment):
    from plugins.arteta_agent.executor import execute_tool_call_result
    from plugins.arteta_agent.registry import clear_registry

    clear_registry()
    policy_tools.register_tools()
    ctx = context(user="ordinary", admin=False)
    for key in ("reports.daily.subscribed", "reports.weekly.draft_only"):
        with pytest.raises(PermissionError):
            policy_tools.update_behavior_policy(ctx, key, value="true")
        result = asyncio.run(execute_tool_call_result({"function": {
            "name": "update_behavior_policy", "arguments": json.dumps({"key": key, "value": "true"})}}, ctx))
        assert result.status == "permission_required"
        assert not result.pending_action_id
    assert not reports.report_settings("1", "daily")["subscribed"]
    with pytest.raises(PermissionError):
        policy_tools.update_behavior_policy(ctx, "reply.default_detail_mode", value="compact", mode=" HARD ")
    clear_registry()


def test_settings_command_permission_group_roles_and_superuser(environment):
    daily = environment.daily
    with pytest.raises(Finished, match="管理员"):
        asyncio.run(daily.handle_report_settings(None, event(user="ordinary"), args("日报 订阅 true")))
    for user, role in (("groupadmin", "admin"), ("owner", "owner"), ("super", "member")):
        with pytest.raises(Finished, match="subscribed=true"):
            asyncio.run(daily.handle_report_settings(None, event(user=user, role=role), args("日报 订阅 true")))
    with pytest.raises(Finished, match="daily: subscribed=true"):
        asyncio.run(daily.handle_report_settings(None, event(user="ordinary"), args()))
    mismatched = context(user="groupadmin", admin=False)
    mismatched.event.sender.role = "admin"
    mismatched.event.sender.user_id = "impostor"
    with pytest.raises(PermissionError):
        reports.update_report_setting(mismatched, "weekly", "subscribed", True)
    mismatched.user_id = "super"
    mismatched.event.user_id = "super"
    with pytest.raises(PermissionError):
        reports.update_report_setting(mismatched, "weekly", "subscribed", True)


def test_legacy_weekly_adapter_no_implicit_unsubscribed_broadcast_or_cross_group(environment):
    weekly = environment.weekly
    assert asyncio.run(weekly.publish_to_groups("body")) == 0
    assert asyncio.run(weekly.publish_to_groups("body", [1])) == 0
    ctx = context(bot=environment.bots["first"])
    with pytest.raises(PermissionError):
        asyncio.run(weekly.publish_to_groups("body", [1, 2], ctx=ctx))
    assert not environment.bots["first"].sent


def test_knowledge_atomic_failure_preserves_previous_and_no_false_success(environment, monkeypatch):
    weekly = environment.weekly
    path = environment.root / "knowledge" / "weekly-news.md"
    path.parent.mkdir()
    path.write_text("previous", encoding="utf-8")
    monkeypatch.setattr(weekly.os, "replace", lambda *values: (_ for _ in ()).throw(OSError("disk failure")))
    subscribe(1, "weekly")
    asyncio.run(weekly.weekly_news_job())
    assert path.read_text(encoding="utf-8") == "previous"
    assert list(path.parent.iterdir()) == [path]
    assert not environment.bots["first"].sent
    assert environment.calls["cache"] == 0
    assert reports.load_report_draft("1", "weekly") == "weekly-body"
    with pytest.raises(Finished, match="知识库更新失败.*未发布"):
        asyncio.run(weekly.handle_weekly_manual(environment.bots["first"], event(), args("发布")))


def test_missing_bot_membership_never_sends_and_other_bot_failure_isolated(environment, caplog):
    environment.bots["first"].broken_list = True
    subscribe(1, "weekly")
    subscribe(3, "weekly")
    asyncio.run(environment.weekly.weekly_news_job())
    assert not environment.bots["first"].sent
    assert [message["group_id"] for message in environment.bots["second"].sent] == [3]
    assert "membership lookup failed for bot first" in caplog.text


def test_fallback_is_escaped_bounded_and_full_text_recoverable(environment):
    bot = environment.bots["first"]
    subscribe(1, "daily")
    body = "[CQ:at,qq=all]中&" * 400
    assert asyncio.run(reports.send_report(bot, "1", "daily", body))
    chunks = [message["message"] for message in bot.sent]
    assert "".join(chunk.data["text"] for chunk in chunks) == body
    assert all(chunk.type == "text" and len(str(chunk).encode("utf-8")) <= 1200 for chunk in chunks)


@pytest.mark.parametrize("change", ["unsubscribe", "draft", "power"])
def test_mid_continuation_revocation_stops_remaining_chunks(environment, monkeypatch, change):
    from nonebot.adapters.onebot.v11 import MessageSegment

    subscribe(1, "weekly")

    async def cream(sender, text, can_send):
        await sender(MessageSegment.image(b"preview"))
        await sender(MessageSegment.text(text))
        return True

    monkeypatch.setitem(sys.modules, "plugins.arteta_reply_delivery", types.SimpleNamespace(send_cream_reply=cream))
    bot = environment.bots["first"]

    def revoke():
        if change == "power":
            environment.state["power"] = False
        else:
            reports.update_report_setting(context(), "weekly", "subscribed" if change == "unsubscribe" else "draft_only",
                                          change == "draft")

    bot.after_send = revoke
    assert not asyncio.run(reports.send_report(bot, "1", "weekly", "full continuation"))
    assert len(bot.sent) == 1


def test_generation_failure_keeps_drafts_and_messages(environment, monkeypatch):
    reports.save_report_draft("1", "daily", "previous-draft")
    subscribe(1, "daily")

    async def failure(messages):
        return ""

    monkeypatch.setattr(environment.daily, "generate_summary", failure)
    asyncio.run(environment.daily.daily_summary_job())
    assert reports.load_report_draft("1", "daily") == "previous-draft"
    conn = sqlite3.connect(environment.daily.DB_PATH)
    assert conn.execute("SELECT COUNT(*) FROM daily_messages").fetchone()[0] == 3
    conn.close()
    assert not environment.bots["first"].sent


@pytest.mark.parametrize("failure", ["source", "provider"])
def test_weekly_generation_failure_keeps_prior_drafts_and_knowledge(environment, monkeypatch, failure):
    weekly = environment.weekly
    reports.save_report_draft("1", "weekly", "prior-draft")
    subscribe(1, "weekly")

    async def empty(*values):
        return [] if failure == "source" else ""

    monkeypatch.setattr(weekly, "fetch_arsenal_news" if failure == "source" else "generate_weekly_report", empty)
    asyncio.run(weekly.weekly_news_job())
    assert reports.load_report_draft("1", "weekly") == "prior-draft"
    assert environment.calls["cache"] == 0
    assert all(not bot.sent for bot in environment.bots.values())


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_power_or_subscription_revoked_during_generation_prevents_delivery(environment, monkeypatch, kind):
    subscribe(1, kind)

    async def revoked(*values):
        environment.state["power"] = False
        reports.update_report_setting(context(), kind, "subscribed", False)
        return "generated-but-not-sent"

    module = getattr(environment, kind)
    monkeypatch.setattr(module, "generate_summary" if kind == "daily" else "generate_weekly_report", revoked)
    asyncio.run(module.daily_summary_job() if kind == "daily" else module.weekly_news_job())
    assert all(not bot.sent for bot in environment.bots.values())
    assert environment.calls["cache"] == 0
    assert not reports.load_report_draft("1", kind)


def test_expired_subscription_and_malformed_policy_cannot_publish(environment):
    behavior_policy.set_group_policy("1", "reports.weekly.subscribed", True, ttl_turns=1)
    behavior_policy.consume_group_policy_turn("1")
    assert not reports.publication_allowed("1", "weekly")
    subscribe(1, "weekly")
    conn = sqlite3.connect(os.environ["ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH"])
    with conn:
        conn.execute("UPDATE behavior_policies SET value_json=? WHERE group_id=? AND policy_key=?",
                     ('"false"', "1", "reports.weekly.draft_only"))
    conn.close()
    assert not reports.publication_allowed("1", "weekly")


def test_current_group_scope_cannot_be_forged_for_settings_or_publication(environment):
    bot = environment.bots["first"]
    ctx = context(bot=bot)
    ctx.group_id = "2"
    with pytest.raises(PermissionError):
        reports.update_report_setting(ctx, "daily", "subscribed", True)
    assert not asyncio.run(reports.send_report(bot, "2", "daily", "body", ctx=ctx))
    ctx = context(bot=bot)
    assert not asyncio.run(reports.send_report(bot, "2", "daily", "body", ctx=ctx))
    ctx.is_group = False
    with pytest.raises(PermissionError):
        reports.show_report_settings(ctx)
    missing_group = event()
    missing_group.group_id = None
    ctx = reports.report_context(bot, missing_group, "2648955710")
    with pytest.raises(PermissionError):
        reports.update_report_setting(ctx, "daily", "subscribed", True)


def test_send_failure_never_restarts_report_as_text_or_through_another_bot(environment, monkeypatch):
    from nonebot.adapters.onebot.v11 import MessageSegment

    subscribe(2, "weekly")
    attempts = []

    async def failing_sender(name, **kwargs):
        if name == "get_group_list":
            return [{"group_id": 2}]
        attempts.append(kwargs)
        raise RuntimeError("uncertain send outcome")

    async def cream(sender, text, can_send):
        await sender(MessageSegment.image(b"preview"))
        await sender(MessageSegment.text(text))
        return True

    monkeypatch.setitem(sys.modules, "plugins.arteta_reply_delivery", types.SimpleNamespace(send_cream_reply=cream))
    monkeypatch.setattr(environment.bots["first"], "call_api", failing_sender)
    assert asyncio.run(environment.weekly.publish_to_groups("body")) == 0
    assert len(attempts) == 1
    assert not environment.bots["second"].sent


def test_agent_drafts_only_save_current_group_and_never_publish(environment, monkeypatch):
    from plugins.arteta_agent.tools import summary

    ctx = context(user="ordinary", admin=False)
    monkeypatch.setattr(summary, "_get_today_group_messages", lambda group, limit, day: [("p", "hello", 1)])
    monkeypatch.setattr(summary, "_get_arteta_daily", lambda: environment.daily)
    monkeypatch.setattr(summary, "_get_arteta_weekly", lambda: environment.weekly)
    result = asyncio.run(summary.generate_today_group_summary(ctx))
    assert "daily-body" in result
    assert asyncio.run(summary.generate_weekly_report(ctx, [{"title": "news", "url": "https://example.org"}])) == "weekly-body"
    assert reports.load_report_draft("1", "daily") == "daily-body"
    assert reports.load_report_draft("1", "weekly") == "weekly-body"
    assert reports.load_report_draft("2", "daily") == ""
    assert reports.load_report_draft("2", "weekly") == ""
    assert not environment.calls["cache"]
    assert all(not bot.sent for bot in environment.bots.values())


def test_calendar_day_boundaries_across_dst(monkeypatch):
    from datetime import datetime, timedelta, tzinfo

    class Eastern2026(tzinfo):
        def utcoffset(self, value):
            summer = datetime(2026, 3, 8, 2) <= value.replace(tzinfo=None) < datetime(2026, 11, 1, 2)
            return timedelta(hours=-4 if summer else -5)

        def dst(self, value):
            return self.utcoffset(value) - timedelta(hours=-5)

    class EasternCalendar:
        min = datetime.min

        @staticmethod
        def combine(day, clock):
            return datetime.combine(day, clock).replace(tzinfo=Eastern2026())

    monkeypatch.setattr(reports, "datetime", EasternCalendar)
    start, end = reports.day_window(date(2026, 3, 8))
    assert end - start == 23 * 3600
    start, end = reports.day_window(date(2026, 11, 1))
    assert end - start == 25 * 3600


def test_calendar_midnights_and_pure_reports_import(environment):
    from datetime import datetime, timedelta

    start, end = reports.day_window(date(2026, 12, 31))
    assert datetime.fromtimestamp(start) == datetime(2026, 12, 31)
    assert datetime.fromtimestamp(end).date() == date(2026, 12, 31) + timedelta(days=1)
    result = subprocess.run([sys.executable, "-c", """
import nonebot
def forbidden(*args, **kwargs):
    raise AssertionError('NoneBot initialization/matcher import')
nonebot.get_driver = forbidden
nonebot.on_command = forbidden
nonebot.on_message = forbidden
import plugins.arteta_reports
"""], cwd=str(ROOT), capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_real_nonebot_report_command_registration(environment):
    result = subprocess.run([sys.executable, "-c", """
import nonebot
nonebot.init(_env_file=None, log_level='CRITICAL')
nonebot.require('nonebot_plugin_apscheduler')
import plugins.arteta_daily as daily
import plugins.arteta_weekly as weekly
assert daily.manual_cmd.handlers and daily.settings_cmd.handlers and weekly.weekly_cmd.handlers
from nonebot_plugin_apscheduler import scheduler
assert scheduler.get_job('daily_summary') is not None
assert scheduler.get_job('weekly_news') is not None
print('report commands and scheduled jobs registered')
"""], cwd=str(ROOT), capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_actual_generators_do_not_call_provider_or_sources_when_power_off(environment, kind):
    module = getattr(environment, kind)
    name = "generate_summary" if kind == "daily" else "generate_weekly_report"
    tree = ast.parse((ROOT / "plugins" / ("arteta_" + kind + ".py")).read_text(encoding="utf-8"))
    function = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == name)
    namespace = dict(module.__dict__)
    calls = []

    def track_client(*args, **kwargs):
        calls.append("client")
        raise AssertionError("provider client started with power off")

    async def track_article(url):
        calls.append("article")
        raise AssertionError("article fetch started with power off")

    namespace["httpx"] = types.SimpleNamespace(AsyncClient=track_client)
    namespace["fetch_article_content"] = track_article
    namespace["DEEPSEEK_API_KEY"] = "fake-provider-key"
    environment.state["power"] = False
    exec(compile(ast.Module(body=[function], type_ignores=[]), "generator-test", "exec"), namespace)
    result = asyncio.run(namespace[name]([("player", "message", 1)] if kind == "daily" else [("news", "https://www.bbc.com/story")]))
    assert not result
    assert calls == []


def test_weekly_article_fetch_only_calls_configured_sources_and_rechecks_redirects(environment, monkeypatch):
    import httpx
    from plugins.arteta_agent.tools.web import fetch

    observed = []
    allowed = "https://www.bbc.com/sport/report"
    other_source = "https://outside.example/story"

    async def respond(request):
        observed.append(str(request.url))
        return httpx.Response(302, headers={"location": other_source})

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            monkeypatch.setattr(fetch, "_http_client", lambda: client)
            monkeypatch.setattr(fetch, "_validate_public_http_url", lambda url: types.SimpleNamespace(url=url))
            assert await environment.weekly.fetch_article_content(other_source) == ""
            assert await environment.weekly.fetch_article_content(allowed) == ""

    asyncio.run(exercise())
    assert observed == [allowed]


def test_manual_daily_publishes_with_saved_calendar_date(environment):
    timestamp = datetime.now() - timedelta(days=2)
    reports.save_report_draft("1", "daily", "older draft", timestamp)
    bot = environment.bots["first"]
    with pytest.raises(Finished, match="日报已发布"):
        asyncio.run(environment.daily.handle_manual_summary(bot, event(), args("发布")))
    assert timestamp.date().isoformat() in bot.sent[0]["message"].data["text"]


def test_scheduled_daily_keeps_its_original_day_after_midnight(environment, monkeypatch):
    daily = environment.daily
    initial = datetime.combine(date.today(), datetime.max.time())
    current = [initial]
    monkeypatch.setattr(daily, "datetime", types.SimpleNamespace(now=lambda: current[0]))
    for group in (1, 2):
        subscribe(group, "daily")

    async def model(messages):
        current[0] = initial + timedelta(seconds=1)
        return messages[0][1]

    monkeypatch.setattr(daily, "generate_summary", model)
    asyncio.run(daily.daily_summary_job())
    sent = environment.bots["first"].sent
    assert [item["group_id"] for item in sent] == [1, 2]
    assert all(initial.date().isoformat() in item["message"].data["text"] for item in sent)


def test_old_run_cannot_replace_a_newer_draft_or_shared_knowledge(environment):
    now = datetime.now()
    old_run = reports.ReportDraft("old report", now - timedelta(days=7))
    newer = reports.ReportDraft("new report", now)
    assert reports.save_report_drafts(["1", "2"], "weekly", newer) == {"1", "2"}
    assert reports.save_report_drafts(["1", "3"], "weekly", old_run) == {"3"}
    assert reports.load_report_draft("1", "weekly") == newer.body
    assert environment.weekly.save_to_knowledge_base(newer)
    assert not environment.weekly.save_to_knowledge_base(old_run)
    path = environment.root / "knowledge" / "weekly-news.md"
    assert newer.body in path.read_text(encoding="utf-8")


def test_batch_draft_save_rolls_back_every_group_on_failure(environment):
    reports.save_report_draft("1", "weekly", "previous")
    conn = sqlite3.connect(os.environ["ARTETA_DB_PATH"])
    with conn:
        conn.execute("""CREATE TRIGGER reject_second BEFORE INSERT ON report_drafts
            WHEN NEW.group_id = '2' BEGIN SELECT RAISE(ABORT, 'test failure'); END""")
    conn.close()
    with pytest.raises(sqlite3.IntegrityError):
        reports.save_report_drafts(["1", "2"], "weekly", reports.ReportDraft("new draft", datetime.now()))
    assert reports.load_report_draft("1", "weekly") == "previous"
    assert reports.load_report_draft("2", "weekly") == ""


def test_weekly_revoked_during_render_does_not_refresh_knowledge(environment, monkeypatch):
    from nonebot.adapters.onebot.v11 import MessageSegment

    subscribe(1, "weekly")

    async def cream(sender, text, can_send):
        await asyncio.sleep(0)
        reports.update_report_setting(context(), "weekly", "draft_only", True)
        await sender(MessageSegment.image(b"preview"))

    monkeypatch.setitem(sys.modules, "plugins.arteta_reply_delivery", types.SimpleNamespace(send_cream_reply=cream))
    asyncio.run(environment.weekly.weekly_news_job())
    assert reports.load_report_draft("1", "weekly") == "weekly-body"
    assert not environment.bots["first"].sent
    assert not (environment.root / "knowledge" / "weekly-news.md").exists()


def test_scheduled_delivery_reads_subscription_off_the_event_loop(environment, monkeypatch):
    subscribe(1, "daily")
    loop_thread = threading.get_ident()
    reads = []
    read_settings = reports.report_settings

    def observe(group, kind):
        reads.append(threading.get_ident())
        return read_settings(group, kind)

    monkeypatch.setattr(reports, "report_settings", observe)
    assert asyncio.run(reports.send_report(environment.bots["first"], "1", "daily", "summary"))
    assert reads and all(thread != loop_thread for thread in reads)


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_agent_drops_provider_result_when_power_closes(environment, monkeypatch, kind):
    from plugins.arteta_agent.tools import summary

    async def provider(inputs):
        environment.state["power"] = False
        return "generated contents"

    ctx = context(user="ordinary", admin=False)
    if kind == "daily":
        monkeypatch.setattr(summary, "_get_today_group_messages", lambda *args: [("p", "hello", 1)])
        monkeypatch.setattr(summary, "_get_arteta_daily", lambda: types.SimpleNamespace(generate_summary=provider))
        call = summary.generate_today_group_summary(ctx)
    else:
        monkeypatch.setattr(summary, "_get_arteta_weekly", lambda: types.SimpleNamespace(generate_weekly_report=provider))
        call = summary.generate_weekly_report(ctx, [{"title": "news", "url": "https://www.bbc.com/story"}])
    assert asyncio.run(call) == "机器人电源已关闭。"
    assert not reports.load_report_draft("1", kind)


@pytest.mark.parametrize("source", ["bbc", "sky", "guardian"])
def test_weekly_listing_redirects_cannot_escape_sources(environment, monkeypatch, source):
    import httpx
    from plugins.arteta_agent.tools.web import fetch

    requested = []

    async def respond(request):
        requested.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://outside.example/private"})

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            monkeypatch.setattr(fetch, "_http_client", lambda: client)
            monkeypatch.setattr(fetch, "_validate_public_http_url", lambda url: types.SimpleNamespace(url=url))
            assert await getattr(environment.weekly, "fetch_" + source + "_news")() == []

    asyncio.run(exercise())
    assert requested == [environment.weekly.SOURCES[source]["url"]]


@pytest.mark.parametrize("change", ["power", "subscription", "draft_only"])
def test_delivery_rechecks_after_preparation_off_event_loop(environment, change):
    subscribe(1, "weekly")
    loop_thread = threading.get_ident()
    preparation_threads = []

    def prepare():
        preparation_threads.append(threading.get_ident())
        if change == "power":
            environment.state["power"] = False
        else:
            reports.update_report_setting(context(), "weekly", "subscribed" if change == "subscription" else "draft_only",
                                          change == "draft_only")

    assert not asyncio.run(reports.send_report(environment.bots["first"], "1", "weekly", "body", before_send=prepare))
    assert not environment.bots["first"].sent
    assert preparation_threads and all(thread != loop_thread for thread in preparation_threads)


@pytest.mark.parametrize("failure", ["revoked", "wrong_group", "unavailable"])
def test_manual_chunks_refresh_current_group_role(environment, monkeypatch, failure):
    bot = environment.bots["first"]
    ctx = context(bot=bot, user="123", admin=False)
    ctx.event.sender.role = "admin"
    calls = []
    original = bot.call_api

    async def lookup(name, **kwargs):
        if name != "get_group_member_info":
            return await original(name, **kwargs)
        calls.append(kwargs)
        assert kwargs == {"group_id": 1, "user_id": 123, "no_cache": True}
        if bot.sent and failure == "unavailable":
            raise RuntimeError("membership unavailable")
        return {"group_id": 2 if bot.sent and failure == "wrong_group" else 1, "user_id": 123,
                "role": "member" if bot.sent else "admin"}

    monkeypatch.setattr(bot, "call_api", lookup)
    assert not asyncio.run(reports.send_report(bot, "1", "daily", "body" * 200, ctx=ctx))
    assert len(bot.sent) == 1
    assert len(calls) >= 3


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_scheduled_draft_checks_subscription_after_lock_acquisition(environment, monkeypatch, kind):
    subscribe(1, kind)
    connect = reports._draft_connection

    def revoked_connection(*values, **options):
        connection = connect(*values, **options)
        reports.update_report_setting(context(), kind, "subscribed", False)
        return connection

    monkeypatch.setattr(reports, "_draft_connection", revoked_connection)
    draft = reports.ReportDraft("not subscribed anymore", datetime.now().astimezone())
    assert not reports.save_report_drafts(["1"], kind, draft, scheduled=True)
    assert not reports.load_report_draft("1", kind)


def test_draft_and_knowledge_order_use_instants_across_clock_rollback(environment):
    from datetime import timezone

    first = reports.ReportDraft("earlier instant", datetime(2026, 11, 1, 1, 50, tzinfo=timezone(timedelta(hours=-4))))
    later = reports.ReportDraft("later instant", datetime(2026, 11, 1, 1, 10, tzinfo=timezone(timedelta(hours=-5))))
    assert reports.save_report_drafts(["1"], "weekly", first) == {"1"}
    assert reports.save_report_drafts(["1"], "weekly", later) == {"1"}
    assert not reports.save_report_drafts(["1"], "weekly", first)
    assert reports.load_report_draft("1", "weekly") == later.body
    assert environment.weekly.save_to_knowledge_base(first)
    assert environment.weekly.save_to_knowledge_base(later)
    assert not environment.weekly.save_to_knowledge_base(first)


def test_weekly_knowledge_legacy_string_and_short_write_contention(environment):
    import time

    connection = reports._draft_connection()
    connection.close()
    locked = threading.Event()

    def briefly_lock():
        connection = sqlite3.connect(os.environ["ARTETA_DB_PATH"])
        try:
            connection.execute("BEGIN IMMEDIATE")
            locked.set()
            time.sleep(0.05)
            connection.commit()
        finally:
            connection.close()

    worker = threading.Thread(target=briefly_lock)
    worker.start()
    assert locked.wait(timeout=2)
    try:
        assert environment.weekly.save_to_knowledge_base("legacy report body")
    finally:
        worker.join(timeout=2)
    assert "legacy report body" in (environment.root / "knowledge" / "weekly-news.md").read_text(encoding="utf-8")
