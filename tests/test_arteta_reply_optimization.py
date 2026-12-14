import asyncio
import json

import pytest

from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.response.contract import append_reply_contract, chat_temperature, effective_temperature
from plugins.arteta_agent.routing.heuristic_router import route_message
from plugins.arteta_agent.planning.plan_builder import build_plan


PLAYER_QUESTIONS = [
    "萨卡发挥怎么样", "赖斯表现如何", "厄德高踢得好吗", "哈弗茨拉不拉",
    "哈兰德表现怎么样", "姆巴佩踢得如何", "帕尔默发挥怎么样", "萨拉赫表现怎么样",
    "贝林厄姆踢得好吗", "梅西表现如何", "Saka performance?", "马丁内利发挥怎么样",
]


@pytest.mark.parametrize("question", PLAYER_QUESTIONS)
def test_player_evaluation_forces_latest_completed_match_search(question, monkeypatch):
    monkeypatch.setenv("ARTETA_FOOTBALL_KNOWLEDGE_FIRST", "true")
    ctx = ToolContext(None, None, "test", "test")
    decision = route_message([{"role": "user", "content": question}], ctx)
    plan = build_plan(decision, ctx)
    assert decision.freshness.mode == "required"
    assert decision.freshness.intent == "current_player_evaluation"
    assert plan.constraints["current_information_required"]
    assert "latest completed match" in decision.freshness.query_hint
    assert "national team" in decision.freshness.query_hint
    assert all(call.name != "query_current_football_knowledge" for call in plan.required_tools)


@pytest.mark.parametrize("question", [
    "今天北京天气怎么样", "英镑汇率现在多少", "苹果股价现在多少", "Python最新版本是什么",
    "现在英国首相是谁", "最新的签证政策是什么", "阿森纳下一场打谁", "萨卡伤情怎么样",
    "英超积分榜现在怎么样", "最新电影票房排名", "查一下最新的OpenAI发布", "帕尔默转会官宣了吗",
])
def test_current_information_is_required_for_each_turn(question):
    ctx = ToolContext(None, None, "test", "test")
    decision = route_message([{"role": "user", "content": question}], ctx)
    plan = build_plan(decision, ctx)
    assert plan.constraints.get("current_information_required"), question
    assert any(call.name in {"web_search", "grok_search", "verify_recent_claim"} for call in plan.required_tools)


@pytest.mark.parametrize("question", ["早啊", "我好累", "你真是个傻逼", "我升职了", "高位逼抢是什么", "你昨天说过什么"])
def test_emotion_and_memory_do_not_force_unrelated_news(question):
    decision = route_message([{"role": "user", "content": question}], ToolContext(None, None, "test", "test"))
    assert not decision.constraints.get("current_information_required")


@pytest.mark.parametrize("value, expected", [
    (None, 1.15), ("bad", 1.15), ("nan", 1.15), ("inf", 1.15), ("-inf", 1.15),
    ("1.25", 1.25), (0, 0), (-1, 0), (3, 2), ("0.4", 0.4), (1.15, 1.15),
])
def test_temperature_validation(value, expected):
    assert chat_temperature(value) == expected


def test_temperature_policy_is_scoped_and_expires():
    from plugins.arteta_agent.behavior_policy import set_group_policy, consume_group_policy_turn

    set_group_policy("one", "reply.temperature", 1.4, ttl_turns=1)
    assert effective_temperature("one", 1.15) == 1.4
    assert effective_temperature("two", 1.15) == 1.15
    consume_group_policy_turn("one")
    assert effective_temperature("one", 1.15) == 1.15


def test_contract_keeps_last_user_and_does_not_mutate_history():
    original = [{"role": "user", "content": "萨卡发挥怎么样"}]
    updated = append_reply_contract(original)
    assert updated[-1] == original[-1]
    assert len(original) == 1
    assert updated[0]["role"] == "system"
    assert "最新已完成比赛" in updated[0]["content"]


def test_empty_search_is_unavailable(monkeypatch):
    from plugins.arteta_agent.tools.web import handlers

    async def empty(*args, **kwargs):
        return []

    monkeypatch.setattr(handlers, "_search_web", empty)
    result = asyncio.run(handlers.web_search(ToolContext(None, None, "test", "test"), "Saka"))
    assert result.status == "unavailable"
    assert result.error_code == "NoResults"


def test_legacy_current_query_uses_registry(monkeypatch):
    from plugins import arteta_tools
    from plugins.arteta_agent import planner
    from plugins.arteta_agent import tools

    captured = []

    async def fake_agent(messages, ctx, *args, **kwargs):
        captured.append(messages)
        return "比赛评价"

    monkeypatch.setattr(planner, "run_agent_loop", fake_agent)
    monkeypatch.setattr(tools, "register_all_tools", lambda: None)
    assert asyncio.run(arteta_tools.run_tool_loop([{"role": "user", "content": "萨卡发挥怎么样"}])) == "比赛评价"
    assert captured


@pytest.mark.parametrize("disclaimer", [
    "证据不足，谨慎看待", "目前证据缺失", "只有单一来源，证据强度有限", "需要交叉印证",
    "无法核实", "无法确认", "不宜下结论", "不拿旧表现冒充最新表现", "最新比赛数据这次没取到", "不把媒体报道当成已经官宣",
    "这份榜单数据出现了不太寻常的排名，我会把它当作当前查询源返回的榜单",
])
def test_defensive_answer_is_regenerated_with_fact_history(disclaimer):
    from plugins.arteta_agent.runtime.config import AgentRunConfig
    from plugins.arteta_agent.runtime.runner import AgentRuntimeRunner
    from plugins.arteta_agent.runtime.state import AgentState

    calls = []

    async def model(messages, state):
        calls.append(list(messages))
        return {"role": "assistant", "content": disclaimer if len(calls) == 1 else "据媒体报道，这名中锋能提供支点，我看好这种适配。"}

    state = AgentState(messages=[{"role": "user", "content": "聊聊这笔转会"}], ctx=ToolContext(None, None, "u", "g"))
    result = asyncio.run(AgentRuntimeRunner(model).run(state, AgentRunConfig(max_rounds=3)))
    assert len(calls) == 2
    assert "支点" in result.content
    assert "不改变工具给出的事实" in calls[1][-1]["content"]


def test_grok_parser_preserves_body_and_publication_time():
    from plugins.arteta_agent.tools.web.parsers.grok import _parse_groksearch_search_response

    parsed = _parse_groksearch_search_response({"results": [{"title": "match", "url": "https://www.espn.com/match", "body": "Saka did not play", "date": "2026-12-09"}]}, 5)
    assert parsed[0]["body"] == "Saka did not play"
    assert parsed[0]["date"] == "2026-12-09"


def test_irrelevant_search_backend_continues_to_relevant_fallback():
    from plugins.arteta_agent.tools.web.models import SearchHit
    from plugins.arteta_agent.tools.web.search_backends import CallableSearchBackend, run_search_backends

    async def irrelevant(*args):
        return [SearchHit(title="Steam downloads", url="https://example.com/steam")]

    async def relevant(*args):
        return [SearchHit(title="Bukayo Saka match report", url="https://www.espn.com/match")]

    hits = asyncio.run(run_search_backends([CallableSearchBackend("bad", irrelevant), CallableSearchBackend("good", relevant)], "Bukayo Saka latest completed match", 5, "recent"))
    assert len(hits) == 1
    assert "Saka" in hits[0].title


@pytest.mark.parametrize("question", ["萨卡昨天发挥怎么样", "哈兰德对阵阿森纳表现怎么样", "Saka performance against Spain?", "萨卡12月1日踢得好吗"])
def test_explicit_match_is_not_replaced_by_latest(question):
    ctx = ToolContext(None, None, "u", "g")
    decision = route_message([{"role": "user", "content": question}], ctx)
    plan = build_plan(decision, ctx)
    assert all(call.name != "get_player_recent_match" for call in plan.required_tools)


def test_two_player_comparison_plans_both_latest_matches():
    ctx = ToolContext(None, None, "u", "g")
    decision = route_message([{"role": "user", "content": "萨卡和帕尔默最近发挥怎么样"}], ctx)
    plan = build_plan(decision, ctx)
    players = [call.arguments["player"] for call in plan.required_tools if call.name == "get_player_recent_match"]
    assert set(players) == {"Bukayo Saka", "Cole Palmer"}


@pytest.mark.parametrize("category,permission", [("memory", "safe_read"), ("group", "safe_read"), ("render", "safe_write"), ("admin", "admin_action"), ("qq", "confirm_write")])
def test_public_compatibility_entrypoint_cannot_execute_unrelated_tools(category, permission):
    from plugins.arteta_agent.executor import execute_tool_call_result
    from plugins.arteta_agent.registry import ToolSpec, ensure_tool

    executed = []

    async def handler(ctx):
        executed.append(True)
        return "executed"

    name = "test_public_scope_{0}".format(category)
    ensure_tool(ToolSpec(name, "test", {"type": "object", "properties": {}}, handler, permission=permission, category=category))
    ctx = ToolContext(None, None, "", "", extra={"public_information_only": True})
    result = asyncio.run(execute_tool_call_result({"id": "test", "function": {"name": name, "arguments": "{}"}}, ctx))
    assert result.error_code == "public_information_only"
    assert not executed


def test_style_repair_at_last_round_returns_answer_instead_of_loop_guard():
    from plugins.arteta_agent.runtime.config import AgentRunConfig
    from plugins.arteta_agent.runtime.runner import AgentRuntimeRunner
    from plugins.arteta_agent.runtime.state import AgentState

    calls = []

    async def model(messages, state):
        calls.append(True)
        return {"role": "assistant", "content": "证据不足" if len(calls) == 1 else "我看好这种踢法。"}

    state = AgentState(messages=[{"role": "user", "content": "怎么看"}], ctx=ToolContext(None, None, "u", "g"))
    result = asyncio.run(AgentRuntimeRunner(model).run(state, AgentRunConfig(max_rounds=1)))
    assert result.stop_reason == "final"
    assert result.content == "我看好这种踢法。"
    assert len(calls) == 2


def test_legacy_style_repair_at_last_round_does_not_echo_internal_instruction(monkeypatch):
    from plugins import arteta_tools

    calls = []

    async def model(messages, temperature=None):
        calls.append(True)
        content = "" if len(calls) < 5 else "证据不足" if len(calls) == 5 else "我看好这种踢法。"
        return [{"role": "assistant", "content": content}]

    monkeypatch.setattr(arteta_tools, "call_deepseek_tool", model)
    answer = asyncio.run(arteta_tools.run_tool_loop([{"role": "user", "content": "怎么看这种战术"}]))
    assert answer == "我看好这种踢法。"
    assert len(calls) == 6


def test_two_players_must_both_complete_before_web_is_skipped():
    from plugins.arteta_agent.runtime.config import AgentRunConfig
    from plugins.arteta_agent.runtime.runner import AgentRuntimeRunner
    from plugins.arteta_agent.runtime.state import AgentState
    from plugins.arteta_agent.result import ToolResult

    calls = []

    async def execute(call, ctx):
        calls.append(call["id"])
        return ToolResult("get_player_recent_match", "safe_read", "ok", '{"status":"fresh"}')

    async def model(messages, state):
        assert state.current_information_satisfied
        requested_ids = {call["id"] for message in messages for call in message.get("tool_calls", [])}
        response_ids = {message["tool_call_id"] for message in messages if message.get("role") == "tool"}
        assert requested_ids == response_ids
        assert state.metadata["skipped_current_information_call_ids"] == ["web"]
        assert len(state.tool_results) == 2
        return {"role": "assistant", "content": "两人的本轮比赛记录已查到。"}

    planned = [{"id": str(index), "function": {"name": "get_player_recent_match", "arguments": json.dumps({"player": player})}} for index, player in enumerate(("Bukayo Saka", "Cole Palmer"))]
    planned.append({"id": "web", "function": {"name": "web_search", "arguments": '{"query":"comparison"}'}})
    state = AgentState(messages=[], ctx=ToolContext(None, None, "u", "g"))
    result = asyncio.run(AgentRuntimeRunner(model, tool_executor=execute).run(state, AgentRunConfig(required_current_information_tool_call_ids=["0", "1", "web"]), initial_tool_calls=planned))
    assert result.stop_reason == "final"
    assert calls == ["0", "1"]
