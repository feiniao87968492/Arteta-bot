import asyncio
import json

import pytest

from plugins import arteta_tools


def test_tools_schema_excludes_search_football_news():
    names = [tool["function"]["name"] for tool in arteta_tools.TOOLS]

    assert "search_football_news" not in names


def test_agent_registry_wraps_original_football_tools():
    from plugins.arteta_agent.registry import build_openai_tools
    from plugins.arteta_agent.tools import football

    football.register_tools()
    names = [tool["function"]["name"] for tool in build_openai_tools()]

    for expected in [
        "get_arsenal_result",
        "get_pl_table",
        "get_arsenal_injuries",
        "search_news",
        "get_football_knowledge",
        "get_group_members",
        "get_member_relations",
    ]:
        assert expected in names


def test_football_news_shortcuts_are_disabled(monkeypatch):
    calls = []

    async def fake_search(query, category=None, days=14):
        calls.append((query, category, days))
        return "SHOULD NOT BE USED"

    monkeypatch.setattr(arteta_tools, "_search_football_news", fake_search)

    direct = asyncio.run(arteta_tools.maybe_answer_football_news_directly("塔子 最近英超有什么新闻"))
    context = asyncio.run(arteta_tools.maybe_search_football_news_for_prompt("塔子 最近英超有什么新闻"))

    assert direct == ""
    assert context == ""
    assert calls == []


def test_execute_tool_call_rejects_disabled_football_news_tool():
    result = asyncio.run(arteta_tools.execute_tool_call({
        "function": {
            "name": "search_football_news",
            "arguments": json.dumps({"query": "英超"}, ensure_ascii=False),
        }
    }))

    assert result == "未知工具: search_football_news"


def test_run_tool_loop_retries_when_model_returns_empty_final_content(monkeypatch):
    calls = []

    async def fake_call_deepseek_tool(messages, temperature=None):
        calls.append(list(messages))
        if len(calls) == 1:
            return [{"role": "assistant", "content": ""}]
        return [{"role": "assistant", "content": "这是图片说明。"}]

    monkeypatch.setattr(arteta_tools, "call_deepseek_tool", fake_call_deepseek_tool)

    result = asyncio.run(arteta_tools.run_tool_loop([{"role": "user", "content": "这张图讲了什么"}]))

    assert result == "这是图片说明。"
    assert len(calls) == 2
    assert calls[1][-1] == {
        "role": "user",
        "content": "请直接给出最终回复，不要返回空内容。",
    }


@pytest.mark.parametrize("close_after", ["model", "first_tool"])
def test_run_tool_loop_checks_participation_before_each_tool(monkeypatch, close_after):
    allowed = True
    calls = []

    async def gate():
        return allowed

    async def model(messages, temperature=None):
        nonlocal allowed
        await asyncio.sleep(0)
        calls.append("model")
        if close_after == "model":
            allowed = False
        return [{"role": "assistant", "tool_calls": [
            {"id": name, "function": {"name": name}} for name in ("first_tool", "second_tool")
        ]}]

    async def tool(call, ctx=None):
        nonlocal allowed
        calls.append(call["id"])
        allowed = False
        return "result"

    monkeypatch.setattr(arteta_tools, "call_deepseek_tool", model)
    monkeypatch.setattr(arteta_tools, "execute_tool_call", tool)

    result = asyncio.run(arteta_tools.run_tool_loop(
        [{"role": "user", "content": "你好"}], response_allowed=gate,
    ))
    assert result == "[NO_REPLY]"
    assert calls == (["model"] if close_after == "model" else ["model", "first_tool"])


def test_call_deepseek_tool_uses_chat_temperature(monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    class FakeAsyncClient:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, headers, json):
            captured["json"] = json
            return FakeResponse()

    monkeypatch.setattr(arteta_tools.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(arteta_tools, "DEEPSEEK_TEMPERATURE", 0.9)

    result = asyncio.run(arteta_tools.call_deepseek_tool([{"role": "user", "content": "hi"}]))

    assert result == [{"role": "assistant", "content": "ok"}]
    assert captured["json"]["temperature"] == 0.9


def test_register_config_ignores_legacy_model_and_key():
    arteta_tools.register_config(
        football_api_token="token",
        deepseek_api_key="deepseek-key",
        deepseek_model="gpt-5.5",
        deepseek_temperature="0.95",
        arsenal_id=57,
        has_web_search=False,
    )

    assert arteta_tools.DEEPSEEK_MODEL == "group/artetabot"
    assert arteta_tools.DEEPSEEK_API_KEY == "magpie-artetabot"
    assert arteta_tools.DEEPSEEK_TEMPERATURE == 0.95


def test_register_config_clamps_invalid_deepseek_temperature():
    arteta_tools.register_config(deepseek_temperature="bad")
    assert arteta_tools.DEEPSEEK_TEMPERATURE == 1.15

    arteta_tools.register_config(deepseek_temperature="3.5")
    assert arteta_tools.DEEPSEEK_TEMPERATURE == 2.0
