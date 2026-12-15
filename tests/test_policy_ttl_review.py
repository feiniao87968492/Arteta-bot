import json

import pytest

from plugins.arteta_agent import behavior_policy as policy, ui_preferences
from plugins.arteta_agent.service import finish_agent_run, prepare_agent_run
from plugins.arteta_agent.tools import behavior_policy as tools, ui_preferences as legacy_tools
from plugins.arteta_agent.executor import execute_tool_call_result
from plugins.arteta_agent.registry import clear_registry
import asyncio
from test_policy_consolidation import context


@pytest.mark.parametrize("phrase", [False, True])
def test_omitted_mode_preserves_hard_style_through_canonical_and_legacy_tool(phrase):
    key = "render.phrase_style" if phrase else "render.reply_body"
    value = {"phrase": "focus", "color": "red"} if phrase else {"color": "red"}
    admin = context(admin=True)
    tools.update_behavior_policy(admin, key, value_json=json.dumps(value), mode="hard")
    tools.update_behavior_policy(admin, key, value_json=json.dumps(dict(value, bold=True)))
    if not phrase:
        legacy_tools.update_ui_preference(admin, "reply_body", color="blue")
    with pytest.raises(PermissionError):
        tools.update_behavior_policy(context(), key, value_json=json.dumps(value))
    result = policy.get_phrase_styles("one")[0] if phrase else policy.get_group_policy("one", key)
    assert result["mode"] == "hard"
    tools.update_behavior_policy(admin, key, value_json=json.dumps(value), mode="soft")
    tools.update_behavior_policy(context(), key, value_json=json.dumps(value))


@pytest.mark.parametrize("phrase", [False, True])
def test_compatibility_style_patch_preserves_finite_ttl_when_omitted(phrase):
    key = "render.phrase_style" if phrase else "render.reply_body"
    value = {"phrase": "focus", "color": "red"} if phrase else {"color": "red"}
    tools.update_behavior_policy(context(), key, value_json=json.dumps(value), ttl_turns=2)
    policy.consume_group_policy_turn("one")
    if phrase:
        ui_preferences.set_phrase_preference("one", "focus", bold=True)
        assert policy.get_phrase_styles("one")[0]["ttl_turns"] == 1
    else:
        legacy_tools.update_ui_preference(context(), "reply_body", bold=True)
        assert policy.get_group_policy("one", key)["ttl_turns"] == 1
    policy.consume_group_policy_turn("one")
    assert policy.get_group_policy("one", key) == {}


@pytest.mark.parametrize("phrase", [False, True])
def test_repeat_active_temporary_write_does_not_reset_elapsed_turns(phrase):
    key = "render.phrase_style" if phrase else "tool.send_mood_emoji.disabled"
    value = {"phrase": "focus", "color": "red"} if phrase else True
    tools.update_behavior_policy(context(), key, value_json=json.dumps(value), ttl_turns=3)
    policy.consume_group_policy_turn("one")
    tools.update_behavior_policy(context(), key, value_json=json.dumps(value), ttl_turns=3)
    remaining = policy.get_phrase_styles("one")[0] if phrase else policy.get_group_policy("one", key)
    assert remaining["ttl_turns"] == 2
    policy.consume_group_policy_turn("one")
    tools.update_behavior_policy(context(), key, value_json=json.dumps(value), ttl_turns=3)
    remaining = policy.get_phrase_styles("one")[0] if phrase else policy.get_group_policy("one", key)
    assert remaining["ttl_turns"] == 1
    policy.consume_group_policy_turn("one")
    assert policy.get_group_policy("one", key) == {}


@pytest.mark.parametrize("phrase", [False, True])
def test_finish_consumes_only_start_snapshot_and_does_not_expire_new_policies(phrase):
    policy.set_group_policy("one", "emoji.enabled", False, ttl_turns=2)
    ctx = context()
    prepared = prepare_agent_run([], ctx, None, set())
    key = "render.phrase_style" if phrase else "progress.enabled"
    value = {"phrase": "focus", "color": "red"} if phrase else False
    policy.set_group_policy("one", key, value, ttl_turns=1)
    finish_agent_run("focus", ctx, prepared)
    assert policy.get_group_policy("one", "emoji.enabled")["ttl_turns"] == 1
    remaining = policy.get_phrase_styles("one")[0] if phrase else policy.get_group_policy("one", key)
    assert remaining["ttl_turns"] == 1
    next_run = prepare_agent_run([], ctx, None, set())
    finish_agent_run("focus", ctx, next_run)
    assert policy.get_group_policy("one", key) == {}


@pytest.mark.parametrize("phrase", [False, True])
def test_replacement_after_request_start_is_not_consumed_as_old_revision(phrase):
    key = "render.phrase_style" if phrase else "render.reply_body"
    value = {"phrase": "focus", "color": "red"} if phrase else {"color": "red"}
    policy.set_group_policy("one", key, value, ttl_turns=2)
    ctx = context()
    prepared = prepare_agent_run([], ctx, None, set())
    policy.set_group_policy("one", key, dict(value, color="blue"), ttl_turns=1)
    finish_agent_run("focus", ctx, prepared)
    remaining = policy.get_phrase_styles("one")[0] if phrase else policy.get_group_policy("one", key)
    assert remaining["ttl_turns"] == 1


def test_last_turn_phrase_and_body_style_survive_through_chat_render_snapshot():
    policy.set_group_policy("one", "render.reply_body", {"bold": True}, ttl_turns=1)
    policy.set_group_policy("one", "render.phrase_style", {"phrase": "focus", "color": "red"}, ttl_turns=1)
    ctx = context()
    prepared = prepare_agent_run([], ctx, None, set())
    reply = finish_agent_run("focus", ctx, prepared)
    assert policy.get_phrase_styles("one") == []
    assert policy.get_render_preference("one", "reply_body") == {}
    assert ui_preferences.apply_text_preferences(reply, "one", snapshot=ctx.extra["render_policy_snapshot"]) == "[bold][red]focus[/red][/bold]"
    assert ui_preferences.apply_text_preferences(reply, "two", snapshot=ctx.extra["render_policy_snapshot"]) == "focus"


def test_generic_phrase_read_and_delete_use_group_scoped_phrase_collection():
    for phrase in ("focus", "extra"):
        policy.set_group_policy("one", "render.phrase_style", {"phrase": phrase, "bold": True})
    policy.set_group_policy("two", "render.phrase_style", {"phrase": "other", "bold": True})
    item = policy.get_group_policy("one", "render.phrase_style")
    assert item["key"] == "render.phrase_style"
    assert {rule["phrase"] for rule in item["value"]} == {"focus", "extra"}
    assert policy.delete_group_policy("one", "render.phrase_style")
    assert policy.get_group_policy("one", "render.phrase_style") == {}
    assert not policy.delete_group_policy("one", "render.phrase_style")
    assert policy.get_phrase_styles("two")[0]["phrase"] == "other"


@pytest.mark.parametrize("remaining", [None, 5])
@pytest.mark.parametrize("replacement,ttl", [(False, None), (True, 1)])
def test_member_cannot_remove_or_shorten_an_existing_tool_block(remaining, replacement, ttl):
    clear_registry()
    tools.register_tools()
    key = "tool.send_mood_emoji.disabled"
    tools.update_behavior_policy(context(admin=True), key, value_json="true", ttl_turns=remaining)
    args = {"key": key, "value_json": json.dumps(replacement)}
    if ttl is not None:
        args["ttl_turns"] = ttl
    with pytest.raises(PermissionError):
        tools.update_behavior_policy(context(), **args)
    with pytest.raises(PermissionError):
        policy.set_group_policy("one", key, replacement, ttl_turns=ttl)
    result = asyncio.run(execute_tool_call_result({"function": {"name": "update_behavior_policy", "arguments": json.dumps(args)}}, context()))
    assert result.status == "permission_required"
    tools.update_behavior_policy(context(admin=True), **args)
    assert policy.get_group_policy("one", key)["value"] is replacement
