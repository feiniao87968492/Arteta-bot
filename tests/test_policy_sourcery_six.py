import asyncio
import json
import sqlite3

import pytest

from plugins.arteta_agent import behavior_policy as policy
from plugins.arteta_agent import executor
from plugins.arteta_agent.policy import store
from test_policy_consolidation import context, write_json


def test_legacy_ui_invalid_nested_target_does_not_shadow_valid_direct_value(tmp_path, monkeypatch):
    source = tmp_path / "ui.json"
    monkeypatch.setenv("ARTETA_AGENT_UI_PREFERENCES_PATH", str(source))
    write_json(source, {"groups": {"one": {
        "targets": {"reply_body": "invalid"},
        "reply_body": {"color": "red", "bold": True},
    }}})
    assert policy.get_render_preference("one", "reply_body") == {"color": "red", "bold": True}


def test_pending_migration_rejects_source_edited_after_backup_publication(tmp_path, monkeypatch):
    source = tmp_path / "policy.json"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    original = b'{"groups":{"one":{"policies":{"emoji.enabled":{"value":false}}}}}'
    source.write_bytes(original)
    preserve = store.preserve_legacy_backup

    def publish_then_edit(path, content):
        backup = preserve(path, content)
        source.write_bytes(b'{"groups":{"one":{"policies":{"emoji.enabled":{"value":true}}}}}')
        return backup

    monkeypatch.setattr(store, "preserve_legacy_backup", publish_then_edit)
    with pytest.raises(OSError, match="conflicts with pending"):
        policy.list_group_policies("one")
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        backup, content_hash, observed_hash = conn.execute(
            "SELECT backup_path,content_hash,observed_hash FROM behavior_policy_pending_sources"
        ).fetchone()
        assert backup and content_hash == observed_hash
        assert conn.execute("SELECT COUNT(*) FROM behavior_policy_migrations").fetchone()[0] == 0
    monkeypatch.setattr(store, "preserve_legacy_backup", preserve)
    with pytest.raises(OSError, match="conflicts with pending"):
        policy.list_group_policies("one")
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policies").fetchone()[0] == 0


def test_existing_generic_phrase_rows_migrate_preserving_metadata_and_ttl():
    conn = store.connect()
    try:
        conn.execute("""INSERT OR REPLACE INTO behavior_policies
            (group_id,policy_key,value_json,mode,reason,source,remaining_turns,revision)
            VALUES (?,?,?,?,?,?,?,?)""",
            ("one", "render.phrase_style", json.dumps({"phrase": "focus", "color": "red"}),
             "hard", "audit", "old", 3, "fixed-revision"))
    finally:
        conn.close()
    rule = policy.get_phrase_styles("one")[0]
    assert rule["phrase"] == "focus" and rule["color"] == "red"
    assert rule["mode"] == "hard" and rule["reason"] == "audit" and rule["source"] == "old"
    assert rule["ttl_turns"] == 3
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT revision FROM behavior_phrase_styles WHERE phrase='focus'").fetchone() == ("fixed-revision",)
        assert conn.execute("SELECT COUNT(*) FROM behavior_policies WHERE policy_key='render.phrase_style'").fetchone()[0] == 0


def test_huge_temperature_is_rejected_as_value_error_not_overflow():
    with pytest.raises(ValueError, match="temperature"):
        policy.validate_policy_value("reply.temperature", 10 ** 3000)
    from plugins.arteta_agent.registry import clear_registry
    from plugins.arteta_agent.tools.behavior_policy import register_tools

    clear_registry()
    register_tools()
    call = {"function": {"name": "update_behavior_policy", "arguments": json.dumps({
        "key": "reply.temperature", "value_json": json.dumps(10 ** 3000),
    })}}
    result = asyncio.run(executor.execute_tool_call_result(call, context()))
    assert result.status == "invalid_arguments"


def test_overlapping_requests_use_their_request_start_ttl_snapshot():
    policy.set_group_policy("one", "emoji.enabled", False, ttl_turns=1)
    first = policy.snapshot_policy_state("one")
    second = policy.snapshot_policy_state("one")
    assert first["items"]["emoji.enabled"]["value"] is False
    assert second["items"]["emoji.enabled"]["value"] is False
    policy.consume_group_policy_turn("one", first["expiring"])
    policy.consume_group_policy_turn("one", second["expiring"])
    assert policy.get_group_policy("one", "emoji.enabled") == {}


def test_dispatch_rechecks_concurrent_tool_disable(monkeypatch):
    calls = []
    reads = iter((set(), {"get_pl_table"}))
    monkeypatch.setattr(executor, "read_policy", lambda call: asyncio.sleep(0, result=next(reads)))
    monkeypatch.setattr(executor, "_run_tool_handler", lambda *args: calls.append(args) or asyncio.sleep(0))
    from plugins.arteta_agent.registry import clear_registry
    from plugins.arteta_agent.tools import register_all_tools

    clear_registry()
    register_all_tools()
    result = asyncio.run(executor.execute_tool_call_result({"function": {
        "name": "get_pl_table", "arguments": "{}",
    }}, context()))
    assert result.status == "disabled"
    assert calls == []
