import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins.arteta_agent import behavior_policy as policy, tool_policy, ui_preferences
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.executor import execute_tool_call_result
from plugins.arteta_agent.policy import store
from plugins.arteta_agent.registry import ToolSpec, build_openai_tools, clear_registry, register_tool
from plugins.arteta_agent.tools import behavior_policy as tools


def context(group="one", admin=False):
    return ToolContext(bot=None, event=None, user_id="user", group_id=group, is_group=True,
                       is_admin=admin, extra={})


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_default_store_is_sqlite_and_adapters_never_create_json(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(tmp_path / "policy.json"))
    ui_preferences.set_group_preference("one", "reply_body", color="red")
    tool_policy.set_group_tool_block("one", "send_mood_emoji", turns=2)

    assert store.sqlite_path() == tmp_path / "policy.db"
    assert store.sqlite_path().read_bytes().startswith(b"SQLite format 3")
    assert list(tmp_path.glob("*.json")) == []
    assert ui_preferences.get_group_preference("two", "reply_body") == {}
    assert tool_policy.get_disabled_tools("two") == set()


def test_three_sources_migrate_once_into_nonempty_store_and_keep_exact_backups(tmp_path, monkeypatch):
    paths = [tmp_path / name for name in ("behavior.json", "ui.json", "tool.json")]
    for variable, path in zip(("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", "ARTETA_AGENT_UI_PREFS_PATH", "ARTETA_AGENT_TOOL_POLICY_PATH"), paths):
        monkeypatch.setenv(variable, str(path))
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", str(tmp_path / "unified.db"))
    policy.set_group_policy("one", "emoji.enabled", True)
    write_json(paths[0], {"groups": {"one": {"policies": {
        "emoji.enabled": {"value": False}, "progress.enabled": {"value": True, "ttl_turns": 2},
    }}}})
    write_json(paths[1], {"groups": {"one": {
        "reply_body": {"color": "#123abc", "font_scale": 5},
        "phrase_styles": [{"phrase": "focus", "bold": True}],
    }}})
    write_json(paths[2], {"groups": {"one": {"tools": {
        "solve_math_question": {"remaining_turns": 1, "reason": "legacy ban"},
        "expired_tool": {"remaining_turns": -1},
    }}}})
    originals = [path.read_bytes() for path in paths]

    assert policy.get_group_policy("one", "emoji.enabled")["value"] is True
    assert ui_preferences.get_group_preference("one", "reply_body")["font_scale"] == 5
    assert policy.get_phrase_styles("one") == [{"phrase": "focus", "bold": True}]
    assert "solve_science_question" in tool_policy.get_disabled_tools("one")
    assert "expired_tool" not in tool_policy.get_disabled_tools("one")
    assert policy.get_group_policy("two", "progress.enabled") == {}
    assert policy.delete_group_policy("one", "progress.enabled")
    policy.consume_group_policy_turn("one")
    for _ in range(2):
        assert policy.get_group_policy("one", "progress.enabled") == {}
        assert tool_policy.get_disabled_tools("one") == set()
    for path, original in zip(paths, originals):
        assert path.read_bytes() == original
        assert path.with_name(path.name + ".bak").read_bytes() == original
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policy_migrations").fetchone()[0] == 3


def test_invalid_legacy_document_retries_without_overwriting_sqlite(tmp_path, monkeypatch):
    source = tmp_path / "policy.json"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    policy.set_group_policy("one", "emoji.enabled", True)
    source.write_text("{broken", encoding="utf-8")
    with pytest.raises(OSError, match="unavailable or malformed"):
        policy.get_group_policy("one", "emoji.enabled")
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT value_json FROM behavior_policies WHERE policy_key='emoji.enabled'").fetchone()[0] == "true"
    assert not source.with_name(source.name + ".bak").exists()
    write_json(source, {"groups": {"one": {"policies": {"progress.enabled": {"value": False}}}}})
    assert policy.get_group_policy("one", "progress.enabled")["value"] is False


def test_backup_failure_rolls_back_import_and_retry_succeeds(tmp_path, monkeypatch):
    source = tmp_path / "policy.json"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    write_json(source, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False}}}}})
    def fail_backup(*args, **kwargs):
        raise PermissionError("forced backup failure")

    with monkeypatch.context() as local_patch:
        local_patch.setattr(store, "preserve_legacy_backup", fail_backup)
        with pytest.raises(PermissionError):
            policy.get_group_policy("one", "emoji.enabled")
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policies").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM behavior_policy_migrations").fetchone()[0] == 0
    assert policy.get_group_policy("one", "emoji.enabled")["value"] is False


def test_invalid_legacy_entries_are_not_activated_and_sources_are_preserved(tmp_path, monkeypatch):
    source = tmp_path / "policy.json"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    write_json(source, {"groups": {"one": {"policies": {
        "tool.developer_mode.enabled": {"value": True},
        "render.reply_body": {"value": {"color": "url(secret)"}},
        "progress.enabled": {"value": True},
    }}}})
    assert list(policy.list_group_policies("one")) == ["progress.enabled"]
    assert source.with_name(source.name + ".bak").read_bytes() == source.read_bytes()
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT rejected_count FROM behavior_policy_migrations").fetchone()[0] == 2


def test_concurrent_first_migration_and_ui_patch_writes_are_atomic(tmp_path, monkeypatch):
    source = tmp_path / "policy.json"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    write_json(source, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False, "ttl_turns": 2}}}}})
    with ThreadPoolExecutor(max_workers=4) as executor:
        values = list(executor.map(lambda _: policy.get_group_policy("one", "emoji.enabled"), range(4)))
    assert all(value["ttl_turns"] == 2 for value in values)
    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(lambda patch: policy.set_render_preference("one", "reply_body", patch), [{"color": "red"}, {"font_scale": 5}]))
    assert policy.get_render_preference("one", "reply_body") == {"color": "red", "font_scale": 5}


@pytest.mark.parametrize("key,value", [
    ("render.not_a_target", {}), ("render.reply_body", {"color": "url(http://evil)"}),
    ("render.reply_body", {"bold": "false"}), ("render.reply_body", {"font_scale": float("nan")}),
    ("render.reply_body", {"font_scale": float("inf")}), ("render.reply_body", {"font_scale": 0}),
    ("render.reply_body", {"font_scale": 11}), ("render.reply_body", {"css": "position:absolute"}),
    ("tool.developer_mode.enabled", True), ("tool.run_shell.enabled", True),
    ("reports.arbitrary.enabled", True), ("reports.daily.subscribed", "true"),
])
def test_invalid_policy_values_never_write(key, value):
    with pytest.raises(ValueError):
        policy.set_group_policy("one", key, value)
    assert policy.list_group_policies("one") == {}
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policies").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM behavior_phrase_styles").fetchone()[0] == 0


@pytest.mark.parametrize("key", sorted(policy.OPERATIONAL_KEYS) + ["progress.enabled"])
def test_operational_keys_and_hard_modes_are_admin_only(key):
    mode = "hard" if key == "progress.enabled" else "soft"
    value = "86400" if key.endswith("_seconds") else "true"
    clear_registry()
    tools.register_tools()
    result = asyncio.run(execute_tool_call_result({"function": {"name": "update_behavior_policy", "arguments": json.dumps({"key": key, "value_json": value, "mode": mode})}}, context()))
    assert result.status == "permission_required"
    assert policy.list_group_policies("one") == {}
    with pytest.raises(PermissionError):
        tools.update_behavior_policy(context(), key, value_json=value, mode=mode)
    tools.update_behavior_policy(context(admin=True), key, value_json=value, mode=mode)
    assert policy.get_group_policy("one", key)
    assert policy.get_group_policy("two", key) == {}


def test_ui_adapter_is_unregistered_and_performs_one_write(monkeypatch):
    from plugins.arteta_agent.tools import register_phase3_tools, ui_preferences as legacy_tools

    clear_registry()
    register_phase3_tools()
    legacy_tools.register_tools()
    names = {item["function"]["name"] for item in build_openai_tools()}
    assert "update_ui_preference" not in names
    assert {"show_behavior_policy", "update_behavior_policy"} <= names
    writes = []
    original = policy._insert_policy

    def capture(*args, **kwargs):
        writes.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(policy, "_insert_policy", capture)
    legacy_tools.update_ui_preference(context(), "reply_body", color="red", font_scale=5)
    assert len(writes) == 1
    assert ui_preferences.apply_text_preferences("body", "one") == "[red][scale=5]body[/scale][/red]"


def test_phrase_style_has_ttl_and_is_consumed_through_runtime_boundary():
    from plugins.arteta_agent.service import prepare_agent_run, finish_agent_run

    tools.update_behavior_policy(context(), "render.phrase_style", value_json=json.dumps({"phrase": "focus", "color": "red"}), ttl_turns=1)
    shown = tools.show_behavior_policy(context())
    assert '"phrase_style_data": []' in shown and '"phrase": "focus"' not in shown
    assert '"phrase": "focus"' in policy.format_group_policies("one", include_metadata=True)
    assert ui_preferences.apply_text_preferences("focus", "one") == "[red]focus[/red]"
    assert ui_preferences.apply_text_preferences("focus", "two") == "focus"
    prepared = prepare_agent_run([], context(), None, set())
    finish_agent_run("reply", context(), prepared)
    assert ui_preferences.apply_text_preferences("focus", "one") == "focus"


def test_soft_policy_cannot_grant_an_admin_tool_execution():
    clear_registry()
    tools.register_tools()
    called = []
    register_tool(ToolSpec("dangerous_action", "admin only", {"type": "object", "properties": {}},
                           lambda ctx: called.append(True), permission="admin_action"))
    tools.update_behavior_policy(context(), "tool.dangerous_action.disabled", value_json="false")
    result = asyncio.run(execute_tool_call_result({"function": {"name": "dangerous_action", "arguments": "{}"}}, context()))
    assert result.status == "permission_required"
    assert not called


def test_retired_ui_tool_block_applies_to_canonical_tool_until_expiry():
    tool_policy.set_group_tool_block("one", "update_ui_preference", turns=1)
    assert "update_behavior_policy" in tool_policy.get_disabled_tools("one")
    assert tool_policy.get_disabled_tools("two") == set()
    tool_policy.consume_group_policy_turn("one")
    assert tool_policy.get_disabled_tools("one") == set()


@pytest.mark.parametrize("key,bounds", sorted(policy.PROFILE_REFRESH_POLICY_BOUNDS.items()))
def test_profile_refresh_bounds_and_plain_integer_api(key, bounds):
    for value in bounds:
        tools.update_behavior_policy(context(admin=True), key, value=str(value))
        assert policy.get_group_policy("one", key)["value"] == value
    for value in (bounds[0] - 1, bounds[1] + 1, True, False, 3600.0, "3600", None):
        with pytest.raises(ValueError):
            policy.set_group_policy("one", key, value)
    assert policy.get_group_policy("one", key)["value"] == bounds[1]


def test_digit_only_colors_preserve_leading_zeros_except_profile_integer_keys():
    assert policy.parse_policy_value(value="006400") == "006400"
    assert policy.parse_policy_value(value="006400", key="render.reply_body.name_highlight") == "006400"
    assert policy.parse_policy_value(value="003600", key="reply.profile_refresh.interval_seconds") == 3600
    tools.update_behavior_policy(context(), "render.reply_body.name_highlight", value="006400")
    assert policy.get_group_policy("one", "render.reply_body.name_highlight")["value"] == "#006400"


@pytest.mark.parametrize("key,value", [
    ("reply.autonomous_activation.Enabled", True),
    ("reply.profile_refresh.INTERVAL_SECONDS", 3600),
    ("reply.profile_refresh.unknown_seconds", 3600),
    ("reply.autonomous_activation.enabled", 1),
    ("reply.autonomous_activation.enabled", "true"),
    ("render.phrase_style", {"phrase": "focus", "mode": "hard", "color": "red"}),
    ("render.reply_body", {"color": "##fff"}),
])
def test_protected_key_variants_and_injected_phrase_metadata_are_rejected(key, value):
    with pytest.raises(ValueError):
        policy.set_group_policy("one", key, value)
    assert policy.list_group_policies("one") == {}
    assert policy.get_phrase_styles("one") == []
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policies").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM behavior_phrase_styles").fetchone()[0] == 0


def event_context(role="member", event_user="user", sender_user="user", event_group="one"):
    ctx = context()
    ctx.event = SimpleNamespace(user_id=event_user, group_id=event_group,
                                sender=SimpleNamespace(user_id=sender_user, role=role))
    return ctx


@pytest.mark.parametrize("role", ["admin", "owner"])
def test_bound_group_admin_can_update_operational_policies_through_executor(role):
    clear_registry()
    tools.register_tools()
    result = asyncio.run(execute_tool_call_result({"function": {
        "name": "update_behavior_policy",
        "arguments": json.dumps({"key": "reply.autonomous_activation.enabled", "value_json": "true"}),
    }}, event_context(role)))
    assert result.status == "ok"
    assert policy.get_group_policy("one", "reply.autonomous_activation.enabled")["value"] is True
    assert policy.get_group_policy("two", "reply.autonomous_activation.enabled") == {}


@pytest.mark.parametrize("ctx", [
    event_context(), event_context("admin", event_user="other"),
    event_context("owner", sender_user="other"), event_context("admin", event_group="other"),
])
def test_forged_or_unprivileged_group_role_cannot_write(ctx):
    from plugins.arteta_agent.permissions import check_permission
    from plugins.arteta_agent.registry import get_tool

    clear_registry()
    tools.register_tools()
    args = {"key": "reports.weekly.subscribed", "value_json": "true"}
    assert not check_permission(get_tool("update_behavior_policy"), ctx, args)[0]
    with pytest.raises(PermissionError):
        tools.update_behavior_policy(ctx, **args)
    assert policy.list_group_policies("one") == {}


def test_nonebot_superuser_is_authorized_without_changing_general_tool_permissions(monkeypatch):
    import nonebot
    from plugins.arteta_agent.permissions import check_permission, policy_admin_allowed

    monkeypatch.setattr(nonebot, "get_driver", lambda: SimpleNamespace(config=SimpleNamespace(superusers={"user"})))
    ctx = event_context()
    assert policy_admin_allowed(ctx)
    tools.update_behavior_policy(ctx, "reply.autonomous_activation.enabled", value_json="true")
    spec = ToolSpec("dangerous_action", "admin only", {"type": "object"}, lambda ctx: None, permission="admin_action")
    assert not check_permission(spec, ctx, {})[0]
    assert not policy_admin_allowed(event_context(event_group="other"))


@pytest.mark.parametrize("key,value", [
    ("render.reply_body", {"color": "red"}),
    ("render.phrase_style", {"phrase": "focus", "color": "red"}),
    ("emoji.enabled", False),
])
def test_soft_update_cannot_overwrite_hard_policy(key, value):
    tools.update_behavior_policy(context(admin=True), key, value_json=json.dumps(value), mode="hard")
    with pytest.raises(PermissionError):
        tools.update_behavior_policy(context(), key, value_json=json.dumps(value))
    if key == "render.phrase_style":
        assert policy.get_phrase_styles("one")[0]["mode"] == "hard"
    else:
        assert policy.get_group_policy("one", key)["mode"] == "hard"


def test_migration_rejects_invalid_intervals_types_and_expiry_and_does_not_retry_records(tmp_path, monkeypatch):
    source = tmp_path / "legacy.json"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    write_json(source, {"groups": {"one": {"policies": {
        "reply.profile_refresh.interval_seconds": {"value": 1},
        "reply.profile_refresh.cooldown_seconds": {"value": True},
        "reply.autonomous_activation.enabled": {"value": "true"},
        "progress.enabled": {"value": False, "ttl_turns": True},
        "trace.enabled": 1,
        "emoji.enabled": {"value": False, "ttl_turns": 1},
    }}}})
    assert list(policy.list_group_policies("one")) == ["emoji.enabled"]
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT rejected_count FROM behavior_policy_migrations").fetchone()[0] == 5
    write_json(source, {"groups": {"one": {"policies": {"progress.enabled": {"value": False}}}}})
    policy.consume_group_policy_turn("one")
    assert policy.list_group_policies("one") == {}


def test_migrated_phrase_policy_and_legacy_phrase_ttls_do_not_resurrect(tmp_path, monkeypatch):
    source = tmp_path / "legacy.json"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    write_json(source, {"groups": {"one": {
        "policies": {"render.phrase_style": {"value": {"phrase": "focus", "bold": True}, "ttl_turns": 1}},
        "phrase_styles": [{"phrase": "extra", "color": "red", "ttl_turns": 1},
                          {"phrase": "expired", "bold": True, "ttl_turns": 0}],
    }}})
    assert {rule["phrase"] for rule in policy.get_phrase_styles("one")} == {"focus", "extra"}
    assert ui_preferences.apply_text_preferences("focus", "one") == "[bold]focus[/bold]"
    policy.consume_group_policy_turn("one")
    assert policy.get_phrase_styles("one") == []
    assert policy.get_phrase_styles("one") == []


def test_existing_sqlite_phrase_table_is_upgraded_without_losing_data(tmp_path, monkeypatch):
    database = tmp_path / "existing.db"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", str(database))
    with sqlite3.connect(str(database)) as conn:
        conn.execute("""CREATE TABLE behavior_phrase_styles (
            group_id TEXT NOT NULL, phrase TEXT NOT NULL, value_json TEXT NOT NULL,
            PRIMARY KEY (group_id, phrase))""")
        conn.execute("INSERT INTO behavior_phrase_styles VALUES (?, ?, ?)",
                     ("one", "focus", json.dumps({"phrase": "focus", "color": "red"})))
    assert policy.get_phrase_styles("one") == [{"phrase": "focus", "color": "red"}]
    policy.set_group_policy("one", "emoji.enabled", False, ttl_turns=1)
    policy.consume_group_policy_turn("one")
    assert policy.get_phrase_styles("one") == [{"phrase": "focus", "color": "red"}]


def test_sqlite_phrase_collision_preserves_hard_mode_and_complementary_style():
    policy.set_phrase_style("one", "focus", {"bold": True, "color": "blue"})
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        conn.execute(
            "INSERT INTO behavior_policies VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("one", "render.phrase_style", '{"phrase":"focus","color":"red"}', "hard", "legacy", "admin", 3, "old"),
        )

    rule = policy.get_phrase_styles("one")[0]
    assert rule["mode"] == "hard"
    assert rule["ttl_turns"] == 3
    assert rule["color"] == "red"
    assert rule["bold"] is True
    assert rule["reason"] == "legacy"
    assert rule["source"] == "admin"
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policies WHERE policy_key='render.phrase_style'").fetchone()[0] == 0


def test_previous_sqlite_backup_alone_does_not_skip_unimported_source(tmp_path, monkeypatch):
    database = tmp_path / "existing.db"
    source = tmp_path / "policy.json"
    ui_source = tmp_path / "ui.json"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", str(database))
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    monkeypatch.setenv("ARTETA_AGENT_UI_PREFS_PATH", str(ui_source))
    write_json(source, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False, "ttl_turns": 2}}}}})
    source.with_name(source.name + ".bak").write_bytes(source.read_bytes())
    write_json(ui_source, {"groups": {"one": {"reply_body": {"color": "red"}}}})
    with sqlite3.connect(str(database)) as conn:
        conn.execute("""CREATE TABLE behavior_policies (
            group_id TEXT NOT NULL, policy_key TEXT NOT NULL, value_json TEXT NOT NULL,
            mode TEXT NOT NULL, reason TEXT NOT NULL, source TEXT NOT NULL,
            remaining_turns INTEGER NULL, PRIMARY KEY (group_id, policy_key))""")
    assert policy.get_group_policy("one", "emoji.enabled")["value"] is False
    assert policy.get_render_preference("one", "reply_body") == {"color": "red"}
    with sqlite3.connect(str(database)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policy_migrations").fetchone()[0] == 2


@pytest.mark.parametrize("key,value", [
    ("reply.profile_refresh.interval_seconds", 1),
    ("reply.profile_refresh.cooldown_seconds", True),
    ("reply.autonomous_activation.enabled", "true"),
    ("reports.daily.subscribed", 1),
    ("render.reply_body", {"color": "invalid"}),
])
def test_existing_invalid_sqlite_rows_are_preserved_but_not_activated(key, value):
    policy.set_group_policy("one", "emoji.enabled", False)
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        conn.execute("""INSERT INTO behavior_policies
            (group_id, policy_key, value_json, mode, reason, source, remaining_turns)
            VALUES (?, ?, ?, 'soft', '', 'legacy', NULL)""", ("one", key, json.dumps(value)))
    assert policy.get_group_policy("one", key) == {}
    assert list(policy.list_group_policies("one")) == ["emoji.enabled"]
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT value_json FROM behavior_policies WHERE policy_key=?", (key,)).fetchone()[0] == json.dumps(value)


def test_initial_wal_lock_is_retried_and_other_errors_propagate(monkeypatch):
    calls = []

    class Connection:
        def execute(self, statement):
            calls.append(statement)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store.time, "sleep", lambda _: None)
    store._enable_wal(Connection())
    assert calls == ["PRAGMA journal_mode=WAL"] * 2

    class BrokenConnection:
        def execute(self, statement):
            raise sqlite3.OperationalError("readonly database")

    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        store._enable_wal(BrokenConnection())


def test_wal_lock_retry_is_bounded(monkeypatch):
    ticks = iter([0.0, 31.0])
    monkeypatch.setattr(store.time, "monotonic", lambda: next(ticks))

    class LockedConnection:
        def execute(self, statement):
            raise sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        store._enable_wal(LockedConnection())
