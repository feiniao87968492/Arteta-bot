import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins import arteta_tools
from plugins.arteta_agent import behavior_policy as policy, registry, ui_preferences
from plugins.arteta_agent.policy import io, store
from test_policy_consolidation import context, write_json


@pytest.fixture(autouse=True)
def isolated_workers_and_registry(monkeypatch):
    saved = dict(registry._TOOL_REGISTRY)
    registry.clear_registry()
    pool = io.PolicyIO(workers=2)
    monkeypatch.setattr(io, "_IO", pool)
    yield
    pool.executor.shutdown(wait=True)
    registry.clear_registry()
    registry._TOOL_REGISTRY.update(saved)


@pytest.mark.parametrize("query", ["阿森纳最新新闻", "英超最近有什么消息", "足球最新动态"])
def test_retired_direct_news_helpers_have_no_backend_path(monkeypatch, query):
    monkeypatch.setattr(arteta_tools, "_search_news", lambda *args: pytest.fail("retired helper reached backend"))
    assert asyncio.run(arteta_tools.maybe_answer_football_news_directly(query)) == ""
    assert asyncio.run(arteta_tools.maybe_search_football_news_for_prompt(query)) == ""


@pytest.mark.parametrize("message,key,value", [
    ("接下来两轮不要发表情", "emoji.enabled", False),
    ("把回复文字放大五倍", "render.reply_body", {"font_scale": 5.0}),
    ("请帮我把飞鸟这个名字改成深绿", "render.phrase_style", "飞鸟"),
    ("接下来两轮禁用 search_news 工具", "tool.search_news.disabled", True),
])
def test_actual_legacy_loop_dispatches_forced_policy_updates_without_model(monkeypatch, message, key, value):
    monkeypatch.setattr(arteta_tools, "call_deepseek_tool", lambda *args, **kwargs: pytest.fail("legacy model cannot persist policies"))
    ctx = context()
    ctx.raw_message = message
    answer = asyncio.run(arteta_tools.run_tool_loop([{"role": "user", "content": message}], ctx=ctx))
    assert "已更新" in answer
    if key == "render.phrase_style":
        assert policy.get_phrase_styles("one")[0]["phrase"] == value
    else:
        assert policy.get_group_policy("one", key)["value"] == value
    assert policy.list_group_policies("two") == {}
    assert policy.get_phrase_styles("two") == []


@pytest.mark.parametrize("blocked", [False, True])
def test_legacy_forced_update_retains_hard_and_tool_permission_boundaries(monkeypatch, blocked):
    if blocked:
        policy.set_group_policy("one", "render.reply_body", {"bold": True})
        policy.set_group_policy("one", "tool.update_behavior_policy.disabled", True, ttl_turns=2)
    else:
        policy.set_group_policy("one", "render.reply_body", {"bold": True}, mode="hard", allow_hard_override=True)
    monkeypatch.setattr(arteta_tools, "call_deepseek_tool", lambda *args, **kwargs: pytest.fail("denied mutation reached model"))
    answer = asyncio.run(arteta_tools.run_tool_loop([{"role": "user", "content": "把回复文字放大五倍"}], ctx=context()))
    assert "已更新" not in answer
    assert policy.get_group_policy("one", "render.reply_body")["value"] == {"bold": True}
    if blocked:
        from plugins.arteta_agent.executor import execute_tool_call_result
        denied = asyncio.run(execute_tool_call_result({"function": {
            "name": "update_behavior_policy", "arguments": json.dumps({
                "key": "render.reply_body", "value_json": '{"font_scale":5}',
            }),
        }}, context()))
        assert denied.status == "disabled"
    admin_answer = asyncio.run(arteta_tools.run_tool_loop([{"role": "user", "content": "把回复文字放大五倍"}], ctx=context(admin=True)))
    assert "已更新" in admin_answer
    assert policy.get_group_policy("one", "render.reply_body")["value"]["font_scale"] == 5


@pytest.mark.parametrize("package_value", [None, True])
def test_cwd_default_behavior_source_migrates_once_with_source_evidence(tmp_path, monkeypatch, package_value):
    for variable in ("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", "ARTETA_AGENT_UI_PREFS_PATH", "ARTETA_AGENT_TOOL_POLICY_PATH"):
        monkeypatch.delenv(variable)
    package = tmp_path / "package"
    monkeypatch.setattr(store, "__file__", str(package / "plugins/arteta_agent/policy/store.py"))
    cwd = tmp_path / "launch"
    (cwd / "config").mkdir(parents=True)
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", str(tmp_path / "shared.db"))
    source = cwd / "config/agent_behavior_policy.json"
    write_json(source, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False, "ttl_turns": 2}}}}})
    original = source.read_bytes()
    if package_value is not None:
        (package / "config").mkdir(parents=True)
        write_json(package / "config/agent_behavior_policy.json", {"groups": {"one": {"policies": {"emoji.enabled": {"value": package_value}}}}})
    assert policy.get_group_policy("one", "emoji.enabled")["value"] is (False if package_value is None else package_value)
    assert source.read_bytes() == source.with_name(source.name + ".bak").read_bytes() == original
    policy.delete_group_policy("one", "emoji.enabled")
    assert policy.list_group_policies("one") == {}
    assert policy.list_group_policies("two") == {}


@pytest.mark.parametrize("placement,active", [("policies", True), ("phrase_styles", False)])
def test_zero_ttl_respects_legacy_behavior_record_versus_phrase_list_contract(tmp_path, monkeypatch, placement, active):
    source = tmp_path / "legacy.json"
    record = {"phrase": "focus", "color": "red"}
    group = {"policies": {"render.phrase_style": {"value": record, "ttl_turns": 0}}} if placement == "policies" else {
        "phrase_styles": [dict(record, ttl_turns=0)]}
    write_json(source, {"groups": {"one": group}})
    original = source.read_bytes()
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    rules = policy.get_phrase_styles("one")
    assert bool(rules) is active
    if active:
        assert rules[0]["phrase"] == "focus" and "ttl_turns" not in rules[0]
        policy.consume_group_policy_turn("one")
        assert policy.get_phrase_styles("one") == rules
    assert source.read_bytes() == source.with_name(source.name + ".bak").read_bytes() == original


@pytest.mark.parametrize("names_ttl", [None, 1, -1])
@pytest.mark.parametrize("names_first", [False, True])
def test_legacy_canonical_names_remain_authoritative_after_expiry_or_delete(tmp_path, monkeypatch, names_ttl, names_first):
    source = tmp_path / "legacy.json"
    names_key = "render.reply_body.target_names"
    highlight_key = "render.reply_body.name_highlight"
    entries = [(highlight_key, {"value": {"color": "red", "target_names": ["stale"]}}),
               (names_key, {"value": ["current"], "ttl_turns": names_ttl})]
    write_json(source, {"groups": {"one": {"policies": dict(reversed(entries) if names_first else entries)}}})
    original = source.read_bytes()
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    rendered = ui_preferences.apply_text_preferences("stale current", "one")
    assert "[red]stale[/red]" not in rendered
    assert ("[red]current[/red]" in rendered) is (names_ttl != -1)
    if names_ttl == 1:
        policy.consume_group_policy_turn("one")
    elif names_ttl is None:
        policy.delete_group_policy("one", names_key)
    assert ui_preferences.apply_text_preferences("stale current", "one") == "stale current"
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        raw = conn.execute("SELECT value_json FROM behavior_policies WHERE policy_key=?", (highlight_key,)).fetchone()
    assert "target_names" not in json.loads(raw[0])
    assert source.read_bytes() == source.with_name(source.name + ".bak").read_bytes() == original


def test_legacy_combined_names_without_canonical_selection_are_preserved(tmp_path, monkeypatch):
    source = tmp_path / "legacy.json"
    write_json(source, {"groups": {"one": {"policies": {"render.reply_body.name_highlight": {
        "value": {"color": "red", "target_names": ["player"]}, "ttl_turns": 2}}}}})
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    assert ui_preferences.apply_text_preferences("player", "one") == "[red]player[/red]"
    assert policy.get_group_policy("one", "render.reply_body.target_names")["ttl_turns"] == 2
    policy.consume_group_policy_turn("one")
    assert ui_preferences.apply_text_preferences("player", "one") == "[red]player[/red]"
    policy.consume_group_policy_turn("one")
    assert ui_preferences.apply_text_preferences("player", "one") == "player"


@pytest.mark.parametrize("selection", ["expired", "absent"])
def test_already_migrated_sqlite_embedded_names_do_not_override_inactive_canonical_selection(selection):
    policy.set_group_policy("one", "render.reply_body.name_highlight", {"color": "red", "target_names": ["current"]})
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        conn.execute("UPDATE behavior_policies SET value_json=? WHERE policy_key='render.reply_body.name_highlight'",
                     (json.dumps({"color": "red", "target_names": ["stale"]}),))
        if selection == "expired":
            conn.execute("UPDATE behavior_policies SET remaining_turns=0 WHERE policy_key='render.reply_body.target_names'")
        else:
            conn.execute("DELETE FROM behavior_policies WHERE policy_key='render.reply_body.target_names'")
        before = conn.execute("SELECT * FROM behavior_policies ORDER BY policy_key").fetchall()
    assert policy.get_group_policy("one", "render.reply_body.name_highlight")["value"] == {"color": "red"}
    assert policy.list_group_policies("one")["render.reply_body.name_highlight"]["value"] == {"color": "red"}
    snapshot = ui_preferences.snapshot_text_preferences("one", policy.snapshot_policy_state("one"))
    assert ui_preferences.apply_text_preferences("stale current", "one", snapshot=snapshot) == "stale current"
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT * FROM behavior_policies ORDER BY policy_key").fetchall() == before
    policy.set_render_preference("one", "reply_body.name_highlight", {"color": "blue"})
    assert ui_preferences.apply_text_preferences("stale current", "one") == "stale current"


@pytest.mark.parametrize("prefix", ["请帮我把", "麻烦帮我把", "请 帮我 将", "劳驾请帮我让"])
def test_stacked_polite_phrase_routes_to_exact_target(prefix):
    from plugins.arteta_agent.routing.heuristic_router import route_message

    route = route_message([{"role": "user", "content": prefix + "飞鸟这个名字改成深绿"}], context())
    call = route.required_tools[0]
    assert call.name == "update_behavior_policy"
    assert json.loads(call.arguments["value_json"]) == {"phrase": "飞鸟", "color": "#006400"}


def test_dashboard_actual_legacy_reply_renders_start_snapshot_without_styling_memory(monkeypatch):
    from dashboard.api.services import bot_chat_service as dashboard

    policy.set_group_policy("one", "render.reply_body", {"bold": True}, ttl_turns=1)
    policy.set_group_policy("one", "render.reply_body.name_highlight", {"color": "red", "target_names": ["player"]})
    policy.set_phrase_style("one", "focus", {"color": "blue"})
    rendered, memories = [], []

    async def model(messages, temperature=None):
        policy.set_group_policy("one", "render.reply_body", {"color": "red"}, ttl_turns=3, renew=True)
        return [{"role": "assistant", "content": "player focus"}]

    async def render(answer):
        rendered.append(answer)
        return "fake-png"

    monkeypatch.setattr(arteta_tools, "call_deepseek_tool", model)
    monkeypatch.setattr(dashboard, "run_tool_loop", arteta_tools.run_tool_loop)
    monkeypatch.setattr(dashboard, "memory_store", SimpleNamespace(add_memory=lambda *args, **kwargs: memories.append(args[3])))
    instance = dashboard.BotChatService.__new__(dashboard.BotChatService)
    instance._get_player_data = lambda *args: ("level", 0)
    instance._build_messages = lambda *args, **kwargs: [{"role": "user", "content": "hello"}]
    instance._apply_favor_change = lambda *args: ("level", 0)
    instance._known_aliases = lambda *args: []
    instance._render_reply_image = render
    result = asyncio.run(instance.reply("hello", "one", "user", "player"))
    assert rendered == ["[bold][red]player[/red] [blue]focus[/blue][/bold]"]
    assert result["reply"] == "player focus" and memories == ["player focus"]
    assert policy.get_group_policy("one", "render.reply_body")["ttl_turns"] == 3
