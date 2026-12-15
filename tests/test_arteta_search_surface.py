import asyncio
import json

import pytest

from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.result import ToolResult


def context(**kwargs):
    values = dict(bot=None, event=None, user_id="u1", group_id="g1", raw_message="Arsenal news")
    values.update(kwargs)
    return ToolContext(**values)


@pytest.fixture(autouse=True)
def isolated_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(tmp_path / "policy.json"))
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", str(tmp_path / "policy.db"))


def test_only_one_advertised_search_in_both_registries():
    from plugins import arteta_tools
    from plugins.arteta_agent.registry import clear_registry, list_enabled_tools
    from plugins.arteta_agent.tools import football, football_news, web_access
    from plugins.arteta_agent.tools.web.schema import SEARCH_PARAMETERS

    clear_registry()
    football.register_tools()
    football_news.register_tools()
    web_access.register_tools()
    tools = {tool.name: tool for tool in list_enabled_tools()}
    assert {"grok_search", "search_news", "search_football_news"}.isdisjoint(tools)
    assert {"web_search", "web_fetch", "fetch_x_post", "verify_recent_claim", "query_current_football_knowledge"} <= set(tools)
    assert tools["web_search"].permission == "safe_read"
    assert tools["web_search"].parameters == SEARCH_PARAMETERS
    legacy = {item["function"]["name"]: item["function"] for item in arteta_tools.TOOLS}
    assert {"search_news", "grok_search", "search_football_news"}.isdisjoint(legacy)
    assert legacy["web_search"]["parameters"] == SEARCH_PARAMETERS


@pytest.mark.parametrize("source", ["generic", "football", "auto"])
def test_generic_and_football_use_existing_pipeline_with_metadata(monkeypatch, source):
    from plugins.arteta_agent.tools import web_access
    from plugins.arteta_football_intelligence.write_through import should_enqueue_tool_observation

    calls = []

    async def search(query, **kwargs):
        calls.append((query, kwargs))
        return [{"title": "Arsenal update", "href": "https://arsenal.com/news/update",
                 "body": "Club statement", "published_time": "2026-12-13", "_backend": "grok"}]

    monkeypatch.setattr(web_access, "_search_web", search)
    result = asyncio.run(web_access.web_search(context(), "Arsenal latest news", source=source, freshness="day", max_results=2))
    assert result.status == "ok"
    assert result.name == "web_search"
    assert result.metadata["sources"][0]["published_time"] == "2026-12-13"
    assert result.metadata["sources"][0]["backend"] == "grok"
    assert "https://arsenal.com/news/update" in result.content
    assert result.metadata["source"] == ("football" if source == "auto" else source)
    assert calls[0][1] == {"max_results": 2, "freshness": "day", "timelimit": "d",
                            "source": "football" if source == "auto" else source}
    assert not should_enqueue_tool_observation(result, {"is_football": True, "is_group": True})


def test_domain_filters_results_and_never_fetches_search_hits(monkeypatch):
    from plugins.arteta_agent.tools import web_access
    seen = []

    async def search(query, **kwargs):
        seen.append(query)
        return [
            {"title": "lookalike", "href": "https://arsenal.com.evil.example/a"},
            {"title": "unsafe", "href": "http://127.0.0.1/a"},
            {"title": "valid", "href": "https://www.arsenal.com/a", "body": "source"},
        ]

    async def forbidden(*args, **kwargs):
        raise AssertionError("Search never fetches result URLs or creates screenshots")

    monkeypatch.setattr(web_access, "_search_web", search)
    monkeypatch.setattr(web_access, "_fetch_url", forbidden)
    monkeypatch.setattr(web_access, "_grok_source_snapshot_marker", forbidden)
    result = asyncio.run(web_access.web_search(context(), "club news", domain="Arsenal.com", source="generic"))
    assert seen == ["club news site:arsenal.com"]
    assert result.status == "ok"
    assert len(result.metadata["sources"]) == 1
    assert "lookalike" not in result.content
    assert "127.0.0.1" not in result.content
    assert result.metadata["domain"] == "arsenal.com"


@pytest.mark.parametrize("domain", [".", "...", " . ", "   ", "127.0.0.1", "localhost", "test.local", "https://arsenal.com", "arsenal.com/path", "evil.com site:other.com", "user@arsenal.com", "arsenal.com:22"])
def test_invalid_domains_fail_before_backend(monkeypatch, domain):
    from plugins.arteta_agent.tools import web_access

    calls = []

    async def forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        return []

    monkeypatch.setattr(web_access, "_search_web", forbidden)
    monkeypatch.setattr(web_access, "_groksearch_search", forbidden)
    result = asyncio.run(web_access.web_search(context(), "news", domain=domain))
    assert result.status == "error"
    assert calls == []


@pytest.mark.parametrize("source", ["x", "grok"])
@pytest.mark.parametrize("failure", ["unconfigured", "timeout", "empty", "error"])
def test_strict_sources_fail_closed_without_generic_fallback(monkeypatch, source, failure):
    from plugins.arteta_agent.tools import web_access

    async def backend(*args, **kwargs):
        if failure == "timeout":
            raise asyncio.TimeoutError()
        if failure == "error":
            raise RuntimeError("sensitive backend credential")
        return []

    forbidden_calls = []

    async def forbidden(*args, **kwargs):
        forbidden_calls.append((args, kwargs))
        return []

    monkeypatch.setattr(web_access, "_groksearch_enabled", lambda: failure != "unconfigured")
    monkeypatch.setattr(web_access, "_groksearch_search", backend)
    monkeypatch.setattr(web_access, "_search_web", forbidden)
    result = asyncio.run(web_access.web_search(context(), "latest reporter", source=source))
    assert result.status == {"unconfigured": "unavailable", "timeout": "timeout", "empty": "unavailable", "error": "error"}[failure]
    assert not result.metadata.get("sources")
    assert "sensitive backend credential" not in result.content
    assert forbidden_calls == []


@pytest.mark.parametrize("source,query", [("x", "Arsenal latest"), ("auto", "latest site:x.com")])
def test_x_search_filters_to_real_x_domains(monkeypatch, source, query):
    from plugins.arteta_agent.tools import web_access
    seen = []

    async def backend(query, **kwargs):
        seen.append(query)
        return [
            {"title": "X source", "href": "https://x.com/Arsenal/status/123"},
            {"title": "Twitter source", "href": "https://twitter.com/Arsenal/status/123"},
            {"title": "Fake X", "href": "https://x.com.fake.example/a"},
        ]

    monkeypatch.setattr(web_access, "_groksearch_enabled", lambda: True)
    monkeypatch.setattr(web_access, "_groksearch_search", backend)
    result = asyncio.run(web_access.web_search(context(), query, source=source))
    assert result.status == "ok"
    assert result.metadata["source"] == "x"
    assert len(result.metadata["sources"]) == 2
    assert "Fake X" not in result.content
    assert "site:twitter.com" in seen[0]


def test_legacy_adapters_delegate_without_duplicate_search(monkeypatch):
    from plugins import arteta_tools
    from plugins.arteta_agent.tools import football, web_access
    from plugins.arteta_agent.registry import clear_registry
    clear_registry()
    calls = []

    async def canonical(ctx, query, **kwargs):
        calls.append((query, kwargs))
        return ToolResult(name="web_search", permission="safe_read", status="ok", content="canonical source link")

    monkeypatch.setattr(web_access, "web_search", canonical)
    assert asyncio.run(arteta_tools._search_news("Arsenal")) == "canonical source link"
    assert asyncio.run(football.search_news(context(), "Saka")) == "canonical source link"
    result = asyncio.run(web_access.grok_search(context(), "X latest"))
    assert result.name == "grok_search"
    assert calls[0] == ("Arsenal", {"source": "football"})
    assert calls[1] == ("Saka", {"source": "football"})
    assert calls[2] == ("X latest", {"freshness": "recent", "max_results": 5, "source": "grok"})


@pytest.mark.parametrize("retired", ["search_news", "grok_search", "search_football_news"])
@pytest.mark.parametrize("source", ["auto", "generic", "football", "x", "grok"])
def test_old_blocks_protect_canonical_execution_and_planning_until_expiry(monkeypatch, retired, source):
    from plugins.arteta_agent import behavior_policy, tool_policy
    from plugins.arteta_agent.executor import execute_tool_call_result
    from plugins.arteta_agent.planning.execution import available_planned_calls
    from plugins.arteta_agent.planning.models import AgentPlan
    from plugins.arteta_agent.planning.plan_builder import build_public_current_fact_planned_call
    from plugins.arteta_agent.registry import build_openai_tools, clear_registry
    from plugins.arteta_agent.routing.models import PlannedToolCall
    from plugins.arteta_agent.tools import web_access
    calls = []

    async def backend(query, **kwargs):
        calls.append(query)
        return [{"title": "X news", "href": "https://x.com/Arsenal/status/123"}]

    monkeypatch.setattr(web_access, "_search_web", backend)
    monkeypatch.setattr(web_access, "_groksearch_search", backend)
    monkeypatch.setattr(web_access, "_groksearch_enabled", lambda: True)
    clear_registry()
    web_access.register_tools()
    behavior_policy.set_tool_disabled("g1", retired, turns=2)
    args = {"query": "Arsenal news", "source": source}
    call = {"id": "test", "function": {"name": "web_search", "arguments": json.dumps(args)}}
    plan = AgentPlan(required_tools=[PlannedToolCall("web_search", args, forced=True)])
    for turn in range(2):
        disabled = tool_policy.get_disabled_tools("g1")
        assert "web_search" in disabled
        assert "web_search" not in {item["function"]["name"] for item in build_openai_tools(exclude_names=disabled)}
        assert "web_search" not in tool_policy.get_disabled_tools("g2")
        if retired == "search_football_news":
            from plugins.arteta_agent.tools import football_news

            football_news.register_tools()
            assert "query_current_football_knowledge" in disabled
            local = {"id": "local", "function": {"name": "query_current_football_knowledge", "arguments": json.dumps({"query": "news"})}}
            assert asyncio.run(execute_tool_call_result(local, context())).status == "disabled"
        assert available_planned_calls(plan, disabled_tools={retired}) == []
        assert build_public_current_fact_planned_call(context(), args, {retired, "verify_recent_claim"}) is None
        result = asyncio.run(execute_tool_call_result(call, context()))
        assert result.status == "disabled"
        assert calls == []
        behavior_policy.consume_group_policy_turn("g1")
    assert "web_search" not in tool_policy.get_disabled_tools("g1")
    assert "web_search" not in tool_policy.get_disabled_tools("g2")
    assert asyncio.run(execute_tool_call_result(call, context())).status == "ok"
    assert len(calls) == 1


def test_persisted_grok_preference_maps_to_canonical_strict_source():
    from plugins.arteta_agent import behavior_policy
    from plugins.arteta_agent.planning.plan_builder import build_public_current_fact_planned_call

    behavior_policy.set_group_policy("g1", "route.public_current_fact.preferred_tool", "grok_search")
    planned = build_public_current_fact_planned_call(context(), {"query": "latest", "source": "football"})
    assert planned.name == "web_search"
    assert planned.arguments["source"] == "grok"


@pytest.mark.parametrize("args", [
    {"query": "news", "source": "unknown"},
    {"query": "news", "max_results": 9},
    {"query": "news", "domain": "a" * 254},
    {"query": "news", "unexpected": True},
])
def test_executor_rejects_invalid_search_options_before_backend(monkeypatch, args):
    from plugins.arteta_agent.executor import execute_tool_call_result
    from plugins.arteta_agent.registry import clear_registry
    from plugins.arteta_agent.tools import web_access

    async def forbidden(*args, **kwargs):
        raise AssertionError("Invalid arguments must not reach backend")

    clear_registry()
    web_access.register_tools()
    monkeypatch.setattr(web_access, "_search_web", forbidden)
    call = {"id": "invalid", "function": {"name": "web_search", "arguments": json.dumps(args)}}
    assert asyncio.run(execute_tool_call_result(call, context())).status == "invalid_arguments"
