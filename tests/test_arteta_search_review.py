import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from plugins.arteta_agent.context import ToolContext


def context(group_id="g1", **options):
    values = dict(bot=None, event=None, user_id="actual-user", group_id=group_id, raw_message="hello")
    values.update(options)
    return ToolContext(**values)


def tool_call(name="web_search", arguments=None):
    return {"id": "legacy-search", "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments or {"query": "Arsenal"}),
    }}


@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path, monkeypatch):
    from plugins.arteta_agent.registry import clear_registry

    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(tmp_path / "policies.json"))
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", str(tmp_path / "policies.db"))
    clear_registry()
    yield
    clear_registry()


@pytest.mark.parametrize("failure", [False, True])
def test_legacy_loop_consumes_original_policy_ttl_once_on_return_or_failure(monkeypatch, failure):
    from plugins import arteta_tools
    from plugins.arteta_agent import behavior_policy, service, tool_policy
    from plugins.arteta_agent.routing import heuristic_router

    calls = []

    async def model(messages, temperature=None):
        calls.append(messages)
        if failure:
            raise RuntimeError("provider unavailable")
        return [{"role": "assistant", "content": "We keep working together."}]

    monkeypatch.setattr(heuristic_router, "route_message", lambda *values: SimpleNamespace(constraints={}, required_tools=[]))
    monkeypatch.setattr(service, "route_message", heuristic_router.route_message)
    monkeypatch.setattr(arteta_tools, "call_deepseek_tool", model)
    behavior_policy.set_tool_disabled("g1", "search_news", turns=2)
    for remaining in (1, 0):
        if failure:
            with pytest.raises(RuntimeError, match="provider unavailable"):
                asyncio.run(arteta_tools.run_tool_loop([{"role": "user", "content": "hello"}], context()))
        else:
            assert asyncio.run(arteta_tools.run_tool_loop([{"role": "user", "content": "hello"}], context()))
        item = behavior_policy.get_group_policy("g1", "tool.search_news.disabled")
        assert int(item.get("ttl_turns", 0)) == remaining
    assert len(calls) == 2
    assert "web_search" not in tool_policy.get_disabled_tools("g1")


def test_retired_search_turns_are_atomic_without_explicit_sqlite_setting(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from plugins.arteta_agent import behavior_policy, tool_policy

    monkeypatch.delenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH")
    behavior_policy.set_tool_disabled("g1", "search_news", turns=8)
    snapshot = behavior_policy.snapshot_expiring_policies("g1")
    ready = Barrier(8)

    def consume():
        ready.wait(timeout=5)
        assert "web_search" in tool_policy.expand_disabled_tools({"search_news"})
        for attempt in range(20):
            try:
                behavior_policy.consume_group_policy_turn("g1", snapshot=snapshot)
                return
            except sqlite3.OperationalError as error:
                if "locked" not in str(error).lower() or attempt == 19:
                    raise
                time.sleep(0.02)

    with ThreadPoolExecutor(max_workers=8) as workers:
        list(workers.map(lambda index: consume(), range(8)))
    assert "web_search" not in tool_policy.get_disabled_tools("g1")
    assert behavior_policy.get_group_policy("g1", "tool.search_news.disabled") == {}


def test_domain_scoped_football_preserves_source_pipeline(monkeypatch):
    from plugins.arteta_agent.tools import web_access

    calls = []

    async def backend(query, **options):
        calls.append((query, options))
        return [{"title": "Club update", "href": "https://arsenal.com/news", "body": "club source"}]

    monkeypatch.setattr(web_access, "_search_web", backend)
    result = asyncio.run(web_access.web_search(context(), "Arsenal news", source="football", domain="arsenal.com"))
    assert result.status == "ok"
    assert calls[0][0] == "Arsenal news site:arsenal.com"
    assert calls[0][1]["source"] == "football"
    assert result.metadata["source"] == "football"


@pytest.mark.parametrize("retired", ["grok_search", "search_news", "search_football_news"])
@pytest.mark.parametrize("name", ["web_search", "search_news", "grok_search"])
def test_legacy_dispatch_enforces_real_group_blocks_and_original_expiry(monkeypatch, retired, name):
    from plugins import arteta_tools
    from plugins.arteta_agent import behavior_policy
    from plugins.arteta_agent.tools import web_access

    calls = []
    handler_contexts = []
    original = web_access.web_search

    async def canonical(ctx, **arguments):
        handler_contexts.append((ctx.group_id, ctx.user_id, ctx.extra.get("public_information_only")))
        return await original(ctx, **arguments)

    async def backend(query, **options):
        calls.append((query, options))
        return [{"title": "real source", "href": "https://x.com/Arsenal/status/123"}]

    monkeypatch.setattr(web_access, "web_search", canonical)
    monkeypatch.setattr(web_access, "_search_web", backend)
    monkeypatch.setattr(web_access, "_groksearch_search", backend)
    monkeypatch.setattr(web_access, "_groksearch_enabled", lambda: True)
    behavior_policy.set_tool_disabled("g1", retired, turns=2)
    arguments = {"q": "Arsenal"} if name == "search_news" else {"query": "Arsenal"}
    call = tool_call(name, arguments)
    for unused in range(2):
        result = asyncio.run(arteta_tools.execute_tool_call(call, ctx=context()))
        assert "ToolDisabled" in result
        assert handler_contexts == [] and calls == []
        behavior_policy.consume_group_policy_turn("g1")
    assert "real source" in asyncio.run(arteta_tools.execute_tool_call(call, ctx=context()))
    assert "real source" in asyncio.run(arteta_tools.execute_tool_call(call, ctx=context("g2")))
    assert handler_contexts == [("g1", "actual-user", None), ("g2", "actual-user", None)]
    assert len(calls) == 2


@pytest.mark.parametrize("arguments", [
    {"query": "a" * 501}, {"query": " a " * 200}, {"query": "news", "max_results": 9},
    {"query": "news", "source": "arbitrary"}, {"query": "news", "domain": "a" * 254},
    {"query": "news", "unknown": True}, {"query": 12}, {"query": "news", "max_results": True},
    {"query": "news", "freshness": "future"}, {}, [],
])
def test_legacy_schema_validation_rejects_before_handler_or_backend(monkeypatch, arguments):
    from plugins import arteta_tools
    from plugins.arteta_agent.tools import web_access

    calls = []

    async def backend(*args, **kwargs):
        calls.append((args, kwargs))
        return []

    monkeypatch.setattr(web_access, "_search_web", backend)
    monkeypatch.setattr(web_access, "_groksearch_search", backend)
    call = tool_call()
    call["function"]["arguments"] = json.dumps(arguments)
    result = asyncio.run(arteta_tools.execute_tool_call(call, ctx=context()))
    assert "InvalidArguments" in result
    assert calls == []


@pytest.mark.parametrize("source", ["generic", "football", "x", "grok"])
def test_direct_search_handler_rejects_query_over_schema_bound(monkeypatch, source):
    from plugins.arteta_agent.tools import web_access
    calls = []

    async def backend(*args, **kwargs):
        calls.append((args, kwargs))
        return []

    monkeypatch.setattr(web_access, "_search_web", backend)
    monkeypatch.setattr(web_access, "_groksearch_search", backend)
    result = asyncio.run(web_access.web_search(context(), "a" * 501, source=source))
    assert result.status == "error" and result.error_code == "InvalidArguments"
    assert calls == []


def test_legacy_loop_passes_real_context_to_dispatch_and_blocks_backend(monkeypatch):
    from plugins import arteta_tools
    from plugins.arteta_agent import behavior_policy
    from plugins.arteta_agent.tools import web_access

    calls = []
    responses = []

    async def model(messages, temperature=None):
        responses.append(list(messages))
        if len(responses) == 1:
            return [{"role": "assistant", "content": "", "tool_calls": [tool_call()]}]
        return [{"role": "assistant", "content": "Search is temporarily disabled."}]

    async def backend(*args, **kwargs):
        calls.append((args, kwargs))
        return []

    behavior_policy.set_tool_disabled("g1", "search_news", turns=2)
    monkeypatch.setattr(arteta_tools, "call_deepseek_tool", model)
    monkeypatch.setattr(web_access, "_search_web", backend)
    result = asyncio.run(arteta_tools.run_tool_loop([{"role": "user", "content": "hello"}], ctx=context()))
    assert result == "Search is temporarily disabled."
    assert calls == []
    assert "ToolDisabled" in responses[1][-1]["content"]


def test_legacy_current_fact_delegation_preserves_scope_and_public_only_boundary(monkeypatch):
    from plugins import arteta_tools
    from plugins.arteta_agent import planner
    captured = []

    async def run_agent(messages, ctx, *args, **kwargs):
        captured.append(ctx)
        return "delegated"

    monkeypatch.setattr(planner, "run_agent_loop", run_agent)
    original = context(is_admin=True, extra={"dashboard_simulation": True})
    result = asyncio.run(arteta_tools.run_tool_loop(
        [{"role": "user", "content": "塔子阿森纳最近转会情况怎么样"}], ctx=original,
    ))
    assert result == "delegated" and len(captured) == 1
    assert captured[0].group_id == "g1" and captured[0].user_id == "actual-user"
    assert captured[0].extra["dashboard_simulation"] is True
    assert captured[0].extra["public_information_only"] is True
    assert "policy_request_snapshot" in captured[0].extra
    assert original.extra["dashboard_simulation"] is True
    assert "public_information_only" not in original.extra


def test_contextless_legacy_search_keeps_public_only_context(monkeypatch):
    from plugins import arteta_tools
    from plugins.arteta_agent.result import ToolResult
    from plugins.arteta_agent.tools import web_access
    contexts = []

    async def canonical(ctx, **arguments):
        contexts.append(ctx)
        return ToolResult("web_search", "safe_read", "ok", "source")

    monkeypatch.setattr(web_access, "web_search", canonical)
    assert asyncio.run(arteta_tools.execute_tool_call(tool_call())) == "source"
    assert len(contexts) == 1
    assert not contexts[0].is_admin and not contexts[0].is_group
    assert contexts[0].group_id == contexts[0].user_id == ""
    assert contexts[0].extra == {"public_information_only": True}


@pytest.mark.parametrize("domain", ["例子.中国", "xn--fsqu00a.xn--fiqs8s"])
def test_idn_search_matches_unicode_and_punycode_subdomains(monkeypatch, domain):
    from plugins.arteta_agent.tools import web_access
    calls = []

    async def backend(query, **options):
        calls.append(query)
        return [
            {"title": "unicode", "href": "https://例子.中国/a"},
            {"title": "subdomain", "href": "https://新闻.例子.中国/b"},
            {"title": "punycode", "href": "https://xn--fsqu00a.xn--fiqs8s/c"},
            {"title": "lookalike", "href": "https://例子.中国.evil.example/d"},
            {"title": "private", "href": "http://127.0.0.1/e"},
        ]

    monkeypatch.setattr(web_access, "_search_web", backend)
    result = asyncio.run(web_access.web_search(context(), "news", domain=domain, source="generic"))
    assert result.status == "ok" and result.metadata["domain"] == "xn--fsqu00a.xn--fiqs8s"
    assert calls == ["news site:xn--fsqu00a.xn--fiqs8s"]
    assert len(result.metadata["sources"]) == 3
    assert "unicode" in result.content and "subdomain" in result.content and "punycode" in result.content
    assert "lookalike" not in result.content and "private" not in result.content


@pytest.mark.parametrize("query,domain", [
    ("search X for Arsenal injury", ""), ("search on X for transfers", ""),
    ("Arsenal updates on X", ""), ("X posts about Arsenal", ""),
    ("x.com/Arsenal", ""), ("mobile.twitter.com/Arsenal", ""),
    ("https://mobile.x.com/Arsenal", ""), ("news", "mobile.x.com"),
    ("news", "mobile.twitter.com"),
])
def test_x_auto_detection_and_subdomain_constraints_use_only_strict_backend(monkeypatch, query, domain):
    from plugins.arteta_agent.tools import web_access
    generic_calls, strict_calls = [], []

    async def generic(*args, **kwargs):
        generic_calls.append((args, kwargs))
        return []

    async def strict(query, **options):
        strict_calls.append(query)
        host = domain or "mobile.x.com"
        return [
            {"title": "X evidence", "href": "https://" + host + "/Arsenal/status/123"},
            {"title": "non-X", "href": "https://arsenal.com/news/a"},
            {"title": "lookalike", "href": "https://x.com.fake.example/a"},
        ] + ([{"title": "Other X host", "href": "https://www.x.com/Arsenal/status/456"}] if domain else [])

    monkeypatch.setattr(web_access, "_search_web", generic)
    monkeypatch.setattr(web_access, "_groksearch_enabled", lambda: True)
    monkeypatch.setattr(web_access, "_groksearch_search", strict)
    result = asyncio.run(web_access.web_search(context(), query, domain=domain))
    assert result.status == "ok" and result.metadata["source"] == "x"
    assert generic_calls == [] and len(strict_calls) == 1
    assert len(result.metadata["sources"]) == 1
    assert "X evidence" in result.content and "non-X" not in result.content and "lookalike" not in result.content
    assert "Other X host" not in result.content


@pytest.mark.parametrize("query", ["solve x + 1", "x axis", "example x variable", "search example", "x.com.evil.example/news"])
def test_arbitrary_x_and_lookalike_domains_do_not_select_x(query):
    from plugins.arteta_agent.routing.search_sources import requests_x_source
    assert not requests_x_source(query)


@pytest.mark.parametrize("intent", ["transfer_status", "injury_status", "breaking_football_news"])
@pytest.mark.parametrize("explicit_x", [False, True])
def test_required_source_survives_verifier_preference_and_disabled_fallback(intent, explicit_x):
    from plugins.arteta_agent import behavior_policy
    from plugins.arteta_agent.planning.plan_builder import build_plan
    from plugins.arteta_agent.routing.heuristic_router import _append_freshness_required_tool
    from plugins.arteta_agent.routing.models import FreshnessDecision, RouteDecision

    behavior_policy.set_group_policy("g1", "route.public_current_fact.preferred_tool", "verify_recent_claim")
    query = "search X for Arsenal " + intent if explicit_x else "Arsenal latest " + intent
    decision = RouteDecision(freshness=FreshnessDecision(
        mode="required", domain="football", intent=intent,
        preferred_web_tools=["web_search"], query_hint=query,
    ))
    _append_freshness_required_tool(decision)
    plan = build_plan(decision, context())
    assert [call.name for call in plan.required_tools] == ["web_search"]
    assert plan.required_tools[0].arguments["source"] == ("x" if explicit_x else "grok")
    blocked = build_plan(decision, context(), disabled_tools={"search_news"})
    assert blocked.required_tools == []
    assert blocked.constraints["current_information_required"]
    assert blocked.constraints["required_current_information_unavailable"]


@pytest.mark.parametrize("mode", ["absent", "disabled", "disabled_spec", "only_generic_verifier"])
def test_required_fact_without_available_verification_fails_before_model_or_backend(monkeypatch, mode):
    from plugins.arteta_agent import behavior_policy, planner
    from plugins.arteta_agent.registry import ToolSpec, register_tool
    from plugins.arteta_agent.tools.web.schema import SEARCH_PARAMETERS
    calls = []

    async def handler(*args, **kwargs):
        calls.append("backend")
        return "unverified"

    if mode in {"disabled", "disabled_spec"}:
        register_tool(ToolSpec("web_search", "search", SEARCH_PARAMETERS, handler, enabled=mode != "disabled_spec", category="web"))
    if mode == "disabled":
        behavior_policy.set_tool_disabled("g1", "search_football_news", turns=2)
        behavior_policy.set_tool_disabled("g1", "verify_recent_claim", turns=2)
    if mode == "only_generic_verifier":
        register_tool(ToolSpec("verify_recent_claim", "verify", {"type": "object"}, handler, category="web"))
        behavior_policy.set_group_policy("g1", "route.public_current_fact.preferred_tool", "verify_recent_claim")

    async def model(*args, **kwargs):
        calls.append("model")
        return {"role": "assistant", "content": "unverified fact"}

    monkeypatch.setattr(planner, "call_llm_with_tools", model)
    result = asyncio.run(planner.run_agent_loop(
        [{"role": "user", "content": "Arsenal latest transfer news"}], context(), "model", "key",
    ))
    assert result == "这次实时数据没取到，比分和近况先不乱报。"
    assert calls == []


def test_direct_public_fact_plan_preserves_explicit_x_and_domain_over_verifier_preference():
    from plugins.arteta_agent import behavior_policy
    from plugins.arteta_agent.planning.plan_builder import build_public_current_fact_planned_call

    behavior_policy.set_group_policy("g1", "route.public_current_fact.preferred_tool", "verify_recent_claim")
    for arguments in (
        {"query": "search X for Arsenal"},
        {"query": "Arsenal", "domain": "mobile.twitter.com"},
    ):
        planned = build_public_current_fact_planned_call(context(), arguments)
        assert planned.name == "web_search" and planned.arguments["source"] == "x"
        if "domain" in arguments:
            assert planned.arguments["domain"] == arguments["domain"]
        assert build_public_current_fact_planned_call(
            context(), arguments, is_tool_available=lambda name: name == "verify_recent_claim",
        ) is None


def test_legacy_search_helpers_enforce_group_disable(monkeypatch):
    from plugins import arteta_tools
    from plugins.arteta_agent import behavior_policy
    from plugins.arteta_agent.tools import football, web_access
    calls = []

    async def backend(*args, **kwargs):
        calls.append((args, kwargs))
        return []

    monkeypatch.setattr(web_access, "_search_web", backend)
    behavior_policy.set_tool_disabled("g1", "search_news", turns=2)
    assert "ToolDisabled" in asyncio.run(arteta_tools._search_news("Arsenal", ctx=context()))
    assert "ToolDisabled" in asyncio.run(football.search_news(context(), "Arsenal"))
    assert calls == []


def test_direct_verifier_and_search_adapters_obey_group_blocks(monkeypatch):
    from plugins import arteta_tools
    from plugins.arteta_agent import behavior_policy
    from plugins.arteta_agent.tools import football_news, web_access

    def unavailable(*args, **kwargs):
        pytest.fail("blocked search reached its backend")

    monkeypatch.setattr(web_access, "_search_web", unavailable)
    monkeypatch.setattr(web_access, "_groksearch_search", unavailable)
    monkeypatch.setattr(arteta_tools, "_search_football_news", unavailable)
    behavior_policy.set_tool_disabled("g1", "search_football_news", turns=2)
    ctx = context()
    assert asyncio.run(web_access.verify_recent_claim(ctx, "Arsenal injury")).status == "disabled"
    assert asyncio.run(web_access.grok_search(ctx, "Arsenal injury")).status == "disabled"
    assert "ToolDisabled" in asyncio.run(football_news.search_football_news(ctx, "Arsenal injury"))


def test_generic_search_skips_specialized_football_sources(monkeypatch):
    from plugins.arteta_agent.tools import player_match, web_access

    async def sources(query):
        return [{"title": "Football source", "href": "https://arsenal.com/news/match"}]

    async def run(backends, **options):
        from plugins.arteta_agent.tools.web.models import SearchHit
        return [SearchHit(title="Generic source", url="https://example.org/news")]

    monkeypatch.setattr(player_match, "current_source_leads", sources)
    monkeypatch.setattr(web_access, "run_search_backends", run)
    assert "Football source" in asyncio.run(web_access.web_search(context(), "Arsenal", source="football")).content
    assert "Generic source" in asyncio.run(web_access.web_search(context(), "Arsenal", source="generic")).content


def test_legacy_public_only_context_cannot_execute_effectful_search_override_even_if_admin():
    from plugins import arteta_tools
    from plugins.arteta_agent.registry import ToolSpec, register_tool
    from plugins.arteta_agent.tools.web.schema import SEARCH_PARAMETERS
    calls = []

    async def forbidden_handler(*args, **kwargs):
        calls.append((args, kwargs))
        return "effectful result"

    register_tool(ToolSpec(
        "web_search", "effectful override", SEARCH_PARAMETERS, forbidden_handler,
        permission="safe_write", category="web",
    ))
    result = asyncio.run(arteta_tools.execute_tool_call(
        tool_call(), ctx=context(is_admin=True, extra={"public_information_only": True}),
    ))
    assert "PermissionDenied" in result and calls == []
