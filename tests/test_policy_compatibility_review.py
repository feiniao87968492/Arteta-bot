import json
import ntpath
import posixpath
import sqlite3

import pytest

from plugins.arteta_agent import behavior_policy as policy, tool_policy
from plugins.arteta_agent.policy import store
from plugins.arteta_agent.tools.ui_preferences import update_ui_preference
from test_policy_consolidation import context


@pytest.mark.parametrize("blocked_name", ["update_ui_preference", "update_behavior_policy"])
def test_compatibility_update_obeys_tool_block_and_expiry(blocked_name):
    policy.set_render_preference("one", "reply_body", {"color": "red"})
    tool_policy.set_group_tool_block("one", blocked_name, turns=1, reason="temporary")
    with pytest.raises(PermissionError, match="ToolDisabled"):
        update_ui_preference(context(), "reply_body", color="blue")
    assert policy.get_render_preference("one", "reply_body") == {"color": "red"}
    update_ui_preference(context(group="two"), "reply_body", color="blue")
    assert policy.get_render_preference("two", "reply_body") == {"color": "blue"}
    policy.consume_group_policy_turn("one")
    update_ui_preference(context(), "reply_body", color="blue")
    assert policy.get_render_preference("one", "reply_body") == {"color": "blue"}


@pytest.mark.parametrize("blocked_name", ["update_ui_preference", "update_behavior_policy"])
def test_compatibility_update_preserves_trusted_admin_recovery(blocked_name):
    tool_policy.set_group_tool_block("one", blocked_name, turns=1)
    update_ui_preference(context(admin=True), "reply_body", color="blue")
    assert policy.get_render_preference("one", "reply_body") == {"color": "blue"}
    assert blocked_name in tool_policy.get_disabled_tools("one")


def test_compatibility_update_fails_closed_when_block_read_fails(monkeypatch):
    policy.set_render_preference("one", "reply_body", {"color": "red"})

    def unavailable(group_id):
        raise OSError("policy read unavailable")

    with monkeypatch.context() as patch:
        patch.setattr("plugins.arteta_agent.tools.ui_preferences.get_disabled_tools", unavailable)
        with pytest.raises(OSError, match="unavailable"):
            update_ui_preference(context(), "reply_body", color="blue")
    assert policy.get_render_preference("one", "reply_body") == {"color": "red"}


def test_compatibility_update_rechecks_block_inside_policy_write(monkeypatch):
    policy.set_render_preference("one", "reply_body", {"color": "red"})
    canonical = __import__("plugins.arteta_agent.tools.behavior_policy", fromlist=["update_behavior_policy"])
    original = canonical.update_behavior_policy

    def block_then_write(ctx, **kwargs):
        tool_policy.set_group_tool_block("one", "update_behavior_policy", turns=2)
        return original(ctx, **kwargs)

    monkeypatch.setattr("plugins.arteta_agent.tools.ui_preferences.update_behavior_policy", block_then_write)
    with pytest.raises(PermissionError, match="ToolDisabled"):
        update_ui_preference(context(), "reply_body", color="blue")
    assert policy.get_render_preference("one", "reply_body") == {"color": "red"}


def test_compatibility_update_normalizes_empty_group_for_global_write_guard(monkeypatch):
    policy.set_render_preference("global", "reply_body", {"color": "red"})
    canonical = __import__("plugins.arteta_agent.tools.behavior_policy", fromlist=["update_behavior_policy"])
    original = canonical.update_behavior_policy

    def block_then_write(ctx, **kwargs):
        tool_policy.set_group_tool_block("global", "update_behavior_policy", turns=2)
        return original(ctx, **kwargs)

    monkeypatch.setattr("plugins.arteta_agent.tools.ui_preferences.update_behavior_policy", block_then_write)
    with pytest.raises(PermissionError, match="ToolDisabled"):
        update_ui_preference(context(group=""), "reply_body", color="blue")
    assert policy.get_render_preference("global", "reply_body") == {"color": "red"}


def test_compatibility_update_acknowledges_its_saved_value_under_followup_write(monkeypatch):
    policy.set_render_preference("one", "reply_body", {"color": "green"})
    canonical = __import__("plugins.arteta_agent.tools.behavior_policy", fromlist=["update_behavior_policy"])
    original = canonical.update_behavior_policy

    def write_then_follow_up(ctx, **kwargs):
        saved = original(ctx, **kwargs)
        policy.set_render_preference("one", "reply_body", {"color": "blue"})
        return saved

    monkeypatch.setattr("plugins.arteta_agent.tools.ui_preferences.update_behavior_policy", write_then_follow_up)
    result = update_ui_preference(context(), "reply_body", color="red")
    assert "color=red" in result
    assert policy.get_render_preference("one", "reply_body")["color"] == "blue"


def test_legacy_tool_dispatch_contains_policy_path_value_error(monkeypatch):
    from plugins import arteta_tools

    async def unavailable(ctx):
        raise ValueError("bad database path")

    async def backend_must_not_run():
        pytest.fail("legacy backend ran without a policy decision")

    monkeypatch.setattr(arteta_tools, "_legacy_disabled_tools", unavailable)
    monkeypatch.setattr(arteta_tools, "_get_arsenal_result", backend_must_not_run)
    result = __import__("asyncio").run(arteta_tools.execute_tool_call(
        {"function": {"name": "get_arsenal_result", "arguments": "{}"}}, context(),
    ))
    assert "行为策略暂时不可用" in result


def test_invalid_legacy_ui_target_is_counted_as_rejected(tmp_path, monkeypatch):
    source = tmp_path / "legacy-ui.json"
    source.write_text(json.dumps({"groups": {"one": {"targets": {"not-a-target": {"color": "red"}}}}}), encoding="utf-8")
    monkeypatch.setenv("ARTETA_AGENT_UI_PREFS_PATH", str(source))
    policy.list_group_policies("one")
    with sqlite3.connect(str(store.sqlite_path())) as connection:
        rejected = connection.execute(
            "SELECT rejected_count FROM behavior_policy_migrations WHERE source_path LIKE 'ui:%legacy-ui.json'"
        ).fetchone()
    assert rejected == (1,)
    assert policy.get_render_preference("one", "reply_body") == {}


def test_nul_database_path_returns_bounded_executor_unavailable(monkeypatch):
    from plugins.arteta_agent.executor import execute_tool_call_result
    from plugins.arteta_agent.registry import clear_registry
    from plugins.arteta_agent.tools import behavior_policy as canonical

    clear_registry()
    canonical.register_tools()
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", "bad\x00policy.db")
    result = __import__("asyncio").run(execute_tool_call_result(
        {"function": {"name": "update_behavior_policy", "arguments": '{"key":"emoji.enabled","value_json":"false"}'}},
        context(),
    ))
    assert result.status == "unavailable"
    assert "no tool executed" in result.content


def test_recursive_old_phrase_metadata_does_not_abort_store_upgrade():
    nested_json = "[" * 2000 + "0" + "]" * 2000
    with pytest.raises(RecursionError):
        json.loads(nested_json)
    with sqlite3.connect(str(store.sqlite_path())) as connection:
        connection.execute("""CREATE TABLE behavior_phrase_styles (
            group_id TEXT NOT NULL, phrase TEXT NOT NULL, value_json TEXT NOT NULL,
            PRIMARY KEY (group_id, phrase))""")
        connection.execute("INSERT INTO behavior_phrase_styles VALUES (?,?,?)", ("one", "broken", nested_json))
        connection.execute("INSERT INTO behavior_phrase_styles VALUES (?,?,?)", ("one", "valid", '{"phrase":"valid","color":"red"}'))
    policy.set_group_policy("one", "emoji.enabled", False)
    assert policy.get_group_policy("one", "emoji.enabled")["value"] is False
    assert [rule["phrase"] for rule in policy.get_phrase_styles("one")] == ["valid"]
    with sqlite3.connect(str(store.sqlite_path())) as connection:
        assert connection.execute(
            "SELECT value_json,mode FROM behavior_phrase_styles WHERE phrase='broken'"
        ).fetchone() == (nested_json, "hard")
    with pytest.raises(PermissionError):
        policy.set_phrase_style("one", "broken", {"color": "blue"})
    policy.set_phrase_style("one", "broken", {"color": "blue"}, allow_hard_override=True)
    repaired = next(rule for rule in policy.get_phrase_styles("one") if rule["phrase"] == "broken")
    assert repaired["color"] == "blue" and repaired["mode"] == "hard"


@pytest.mark.parametrize("normalizer,conflicts", [(posixpath.normcase, False), (ntpath.normcase, True)])
def test_database_collision_uses_platform_path_case_rules(tmp_path, monkeypatch, normalizer, conflicts):
    database = tmp_path / "policy.db"
    source = tmp_path / "POLICY.db"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", str(database))
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    monkeypatch.setattr(store.os.path, "normcase", normalizer)
    if conflicts:
        with pytest.raises(OSError, match="conflicts"):
            store.sqlite_path()
    else:
        assert store.sqlite_path() == database


def test_legacy_block_details_report_stored_finite_ttl_without_synthetic_rows():
    tool_policy.set_group_tool_block("one", "update_ui_preference", turns=2, reason="temporary")
    expected = {"update_ui_preference": {"remaining_turns": 2, "reason": "temporary"}}
    assert tool_policy.get_group_tool_blocks("one") == expected
    assert tool_policy.get_disabled_tools("one") == {"update_ui_preference", "update_behavior_policy"}
    assert tool_policy.get_group_tool_blocks("two") == {}
    assert policy.get_group_policy("one", "tool.update_behavior_policy.disabled") == {}
    policy.consume_group_policy_turn("one")
    expected["update_ui_preference"]["remaining_turns"] = 1
    assert tool_policy.get_group_tool_blocks("one") == expected
    policy.consume_group_policy_turn("one")
    assert tool_policy.get_group_tool_blocks("one") == {}
    assert tool_policy.get_disabled_tools("one") == set()
