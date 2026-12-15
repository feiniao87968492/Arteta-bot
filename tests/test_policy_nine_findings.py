import asyncio
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins import arteta_tools
from plugins.arteta_agent import behavior_policy as policy, service
from plugins.arteta_agent.context import PublicInformationContext
from plugins.arteta_agent.policy import store
from plugins.arteta_agent.tools import behavior_policy as tools
from plugins.arteta_agent.tools.ui_preferences import update_ui_preference
from test_policy_consolidation import context, write_json


def raw_rows():
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        return [conn.execute("SELECT * FROM " + table + " ORDER BY 1,2").fetchall()
                for table in ("behavior_policies", "behavior_phrase_styles")]


@pytest.mark.parametrize("key,value", [
    ("emoji.enabled", False),
    ("render.phrase_style", {"phrase": "focus", "bold": True}),
    ("render.reply_body.target_names", ["player"]),
    ("render.reply_body.name_highlight", {"color": "red"}),
])
def test_hard_deletion_requires_explicit_authority_atomically(key, value):
    policy.set_group_policy("one", key, value, mode="hard", ttl_turns=2, allow_hard_override=True)
    policy.set_group_policy("two", key, value, mode="hard", allow_hard_override=True)
    if key == "render.phrase_style":
        policy.set_phrase_style("one", "soft", {"bold": True})
    before = raw_rows()
    with pytest.raises(PermissionError):
        policy.delete_group_policy("one", key)
    assert raw_rows() == before
    assert policy.delete_group_policy("one", key, allow_hard_override=True)
    assert policy.get_group_policy("one", key) == {}
    assert policy.get_group_policy("two", key)


@pytest.mark.parametrize("hard_key,deleted", [
    ("render.reply_body.target_names", "render.reply_body.name_highlight"),
    ("render.reply_body.name_highlight", "render.reply_body.target_names"),
])
def test_hard_alias_blocks_destructive_delete(hard_key, deleted):
    policy.set_group_policy("one", "render.reply_body.name_highlight", {"target_names": ["player"], "color": "red"})
    value = ["player"] if hard_key.endswith("target_names") else {"color": "red"}
    policy.set_group_policy("one", hard_key, value, mode="hard", allow_hard_override=True)
    before = raw_rows()
    with pytest.raises(PermissionError):
        policy.delete_group_policy("one", deleted)
    assert raw_rows() == before


def test_soft_delete_stays_available_and_scoped():
    for group in ("one", "two"):
        policy.set_group_policy(group, "emoji.enabled", False)
        policy.set_phrase_style(group, "focus", {"bold": True})
    assert policy.delete_group_policy("one", "emoji.enabled")
    assert policy.delete_group_policy("one", "render.phrase_style")
    assert policy.get_group_policy("two", "emoji.enabled")
    assert policy.get_phrase_styles("two")


@pytest.mark.parametrize("scope", ["public", "group_public", "simulation"])
@pytest.mark.parametrize("handler", ["show", "update", "legacy"])
def test_read_only_direct_handlers_deny_before_any_policy_io(monkeypatch, scope, handler):
    ctx = PublicInformationContext() if scope == "public" else context()
    if scope != "public":
        ctx.extra = {"public_information_only" if scope == "group_public" else "dashboard_simulation": True}
    monkeypatch.setattr(policy, "_with_sqlite", lambda: pytest.fail("read-only handler touched policy storage"))
    with pytest.raises(PermissionError):
        if handler == "show":
            tools.show_behavior_policy(ctx)
        elif handler == "update":
            tools.update_behavior_policy(ctx, "emoji.enabled", value_json="false")
        else:
            update_ui_preference(ctx, "reply_body", color="red")


@pytest.mark.parametrize("patch", [{"color": "blue"}, "blue", {"bold": True}])
def test_every_highlight_patch_respects_hard_canonical_names(patch):
    policy.set_group_policy("one", "render.reply_body.target_names", ["player"], mode="hard", allow_hard_override=True)
    before = raw_rows()
    assert policy.policy_update_requires_admin("one", "render.reply_body.name_highlight", value=patch)
    with pytest.raises(PermissionError):
        tools.update_behavior_policy(context(), "render.reply_body.name_highlight", value_json=json.dumps(patch))
    with pytest.raises(PermissionError):
        policy.set_group_policy("one", "render.reply_body.name_highlight", patch, merge=isinstance(patch, dict))
    assert raw_rows() == before
    policy.set_group_policy("one", "render.reply_body.name_highlight", patch, merge=isinstance(patch, dict), allow_hard_override=True)
    assert policy.get_group_policy("one", "render.reply_body.target_names")["value"] == ["player"]
    policy.set_group_policy("two", "render.reply_body.name_highlight", patch)


def test_actual_dashboard_shared_reply_dispatches_scoped_tool_without_live_ttl_mutation(monkeypatch):
    from dashboard.api.services import bot_chat_service as dashboard

    policy.set_group_policy("one", "emoji.enabled", False, ttl_turns=1)
    policy.set_phrase_style("one", "focus", {"bold": True}, ttl_turns=1)
    policy.set_tool_disabled("one", "send_mood_emoji", turns=1)
    policy.set_tool_disabled("one", "get_arsenal_result", turns=1)
    before = raw_rows()
    contexts, backend_calls = [], []
    scope = "dashboard:" + hashlib.sha256(b"one").hexdigest()
    policy.set_tool_disabled(scope, "get_arsenal_result", turns=1)
    before = raw_rows()

    async def shared_model(messages, *args, **kwargs):
        observations = [item["content"] for item in messages if item["role"] == "tool"]
        if not observations:
            return {"role": "assistant", "tool_calls": [{
                "id": "dashboard-call", "function": {"name": "get_arsenal_result", "arguments": "{}"},
            }]}
        if contexts[-1].group_id == scope:
            assert len(observations) == 1 and "ToolDisabled" in observations[0]
        else:
            assert observations == ["live result"]
        return {"role": "assistant", "content": "dashboard answer"}

    async def backend():
        backend_calls.append(True)
        return "live result"

    run_request = dashboard.run_agent_request

    async def loop(request):
        contexts.append(request.ctx)
        assert request.ctx.group_id.startswith("dashboard:")
        assert request.ctx.capabilities is not None
        return await run_request(request)

    async def render(answer):
        return "fake-png"

    monkeypatch.setattr(arteta_tools, "_get_arsenal_result", backend)
    monkeypatch.setattr(dashboard, "run_agent_request", loop)
    monkeypatch.setattr(dashboard, "memory_store", SimpleNamespace(add_memory=lambda *args, **kwargs: None))
    instance = dashboard.BotChatService(model_call=shared_model)
    instance._get_player_data = lambda *args: ("level", 0)
    instance._build_messages = lambda *args, **kwargs: [{"role": "user", "content": "hello"}]
    instance._apply_favor_change = lambda *args: ("level", "level", 0)
    instance._known_aliases = lambda *args: []
    instance._render_reply_image = render
    result = asyncio.run(instance.reply("hello", "one", "user", "player"))
    assert result["reply"] == "dashboard answer"
    assert policy.get_group_policy(scope, "tool.get_arsenal_result.disabled") == {}
    assert backend_calls == []
    other = asyncio.run(instance.reply("hello", "two", "user", "player"))
    assert other["reply"] == "dashboard answer" and backend_calls == [True]
    assert contexts[1].extra["policy_turn_consumption"] == "not_needed"
    assert [row for row in raw_rows()[0] if row[0] == "one"] == [row for row in before[0] if row[0] == "one"]
    assert raw_rows()[1] == before[1]


def test_sync_completion_compatibility_does_not_consume_simulated_turn():
    policy.set_group_policy("one", "emoji.enabled", False, ttl_turns=1)
    ctx = context()
    ctx.extra["dashboard_simulation"] = True
    prepared = service.prepare_agent_run([], ctx, None)
    assert service.finish_agent_run("answer", ctx, prepared) == "answer"
    assert policy.get_group_policy("one", "emoji.enabled")["ttl_turns"] == 1


def test_deployment_processes_explicitly_share_policy_database_across_cwds(tmp_path):
    source = Path("deploy/deploy_ecs.sh").read_text(encoding="utf-8")
    configured = re.findall(r"^environment=.*?ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH=([^,\s]+)", source, re.MULTILINE)
    assert configured == ["/opt/arteta_bot/data/agent_behavior_policy.db"] * 2
    root = Path.cwd()
    script = "from plugins.arteta_agent import behavior_policy as p; import sys; p.set_group_policy('one','emoji.enabled',False) if sys.argv[1]=='write' else print(p.get_group_policy('one','emoji.enabled')['value'])"
    shared = tmp_path / "shared.db"
    for index, action in enumerate(("write", "read")):
        directory = tmp_path / str(index)
        directory.mkdir()
        environment = dict(os.environ, PYTHONPATH=str(root), ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH=str(shared))
        completed = subprocess.run([sys.executable, "-c", script, action], cwd=str(directory), env=environment, capture_output=True, text=True, check=True)
        if action == "read":
            assert completed.stdout.strip() == "False"


@pytest.mark.parametrize("kind", ["behavior", "ui", "tool"])
def test_oversized_legacy_source_is_unmarked_and_preserved(tmp_path, monkeypatch, kind):
    path = dict(store.legacy_paths())[kind]
    limit = store.LEGACY_SOURCE_MAX_BYTES
    with path.open("wb") as stream:
        stream.write(b" " * (limit + 1))
    monkeypatch.setattr(Path, "read_bytes", lambda *args: pytest.fail("unbounded legacy read"))
    with pytest.raises(OSError, match="unavailable or malformed"):
        policy.list_group_policies("one")
    assert path.stat().st_size == limit + 1
    assert not path.with_name(path.name + ".bak").exists()
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policy_migrations").fetchone()[0] == 0


def test_legacy_bounded_read_checks_growth_after_stat(tmp_path, monkeypatch):
    path = tmp_path / "growing.json"
    path.write_bytes(b"{}")
    monkeypatch.setattr(store, "LEGACY_SOURCE_MAX_BYTES", 4)
    real_open = Path.open

    class Growing(io.BytesIO):
        def fileno(self):
            return descriptor.fileno()

    with real_open(path, "rb") as descriptor:
        monkeypatch.setattr(Path, "open", lambda *args, **kwargs: Growing(b"1234567"))
        with pytest.raises(OSError, match="byte limit"):
            store.read_legacy_bytes(path)


@pytest.mark.parametrize("pending_part", ["source", "backup"])
def test_pending_oversized_evidence_is_not_marked_or_imported(monkeypatch, pending_part):
    path = dict(store.legacy_paths())["behavior"]
    write_json(path, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False}}}}})
    original = policy._import_legacy_groups
    monkeypatch.setattr(policy, "_import_legacy_groups", lambda *args: (_ for _ in ()).throw(OSError("interrupted")))
    with pytest.raises(OSError):
        policy.list_group_policies("one")
    monkeypatch.setattr(policy, "_import_legacy_groups", original)
    evidence = path if pending_part == "source" else path.with_name(path.name + ".bak")
    evidence.write_bytes(b" " * (store.LEGACY_SOURCE_MAX_BYTES + 1))
    with pytest.raises(OSError, match="byte limit"):
        policy.list_group_policies("one")
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policy_migrations").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM behavior_policies").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM behavior_policy_pending_sources").fetchone()[0] == 1


@pytest.mark.parametrize("kind", ["ui", "tool"])
def test_mixed_nested_and_direct_maps_import_once_with_nested_precedence(kind):
    path = dict(store.legacy_paths())[kind]
    if kind == "ui":
        group = {"targets": {"reply_body": {"color": "red"}}, "reply_body": {"color": "blue"}, "agent_trace_title": {"bold": True}}
        expected = {"render.reply_body": {"color": "red"}, "render.agent_trace_title": {"bold": True}}
    else:
        group = {"tools": {"web_search": {"remaining_turns": 2}}, "web_search": {"remaining_turns": 5}, "grok_search": {"remaining_turns": 3}}
        expected = {"tool.web_search.disabled": True, "tool.grok_search.disabled": True}
    assert len(list(policy._legacy_entries(kind, group))) == 2
    write_json(path, {"groups": {"one": group, "two": group}})
    original = path.read_bytes()
    for key, value in expected.items():
        assert policy.get_group_policy("one", key)["value"] == value
        assert policy.get_group_policy("two", key)["value"] == value
    if kind == "tool":
        assert policy.get_group_policy("one", "tool.web_search.disabled")["ttl_turns"] == 2
    assert path.with_name(path.name + ".bak").read_bytes() == original == path.read_bytes()
    for key in expected:
        policy.delete_group_policy("one", key)
    assert policy.list_group_policies("one") == {}
    assert policy.list_group_policies("two")


def test_source_growth_at_final_recheck_rolls_back_import_and_retains_pending_evidence(monkeypatch):
    path = dict(store.legacy_paths())["behavior"]
    write_json(path, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False}}}}})
    original = path.read_bytes()
    real_import = policy._import_legacy_groups

    def grow(*args):
        result = real_import(*args)
        path.write_bytes(b" " * (store.LEGACY_SOURCE_MAX_BYTES + 1))
        return result

    monkeypatch.setattr(policy, "_import_legacy_groups", grow)
    with pytest.raises(OSError, match="byte limit"):
        policy.list_group_policies("one")
    assert path.with_name(path.name + ".bak").read_bytes() == original
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_policy_migrations").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM behavior_policies").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM behavior_policy_pending_sources").fetchone()[0] == 1


@pytest.mark.parametrize("key,value", [
    ("emoji.enabled", False),
    ("render.phrase_style", {"phrase": "focus", "bold": True}),
    ("tool.web_search.disabled", True),
])
@pytest.mark.parametrize("ttl,changed", [(2, True), (5, False), (8, False)])
def test_effective_ttl_changes_get_new_revision_and_old_completion_cannot_consume_them(key, value, ttl, changed):
    policy.set_group_policy("one", key, value, ttl_turns=5)
    snapshot = policy.snapshot_policy_state("one")["expiring"]
    policy.set_group_policy("one", key, value, ttl_turns=ttl, allow_hard_override=True)
    current = policy.snapshot_policy_state("one")["expiring"]
    assert (current != snapshot) is changed
    policy.consume_group_policy_turn("one", snapshot=snapshot)
    item = policy.get_phrase_styles("one")[0] if key == "render.phrase_style" else policy.get_group_policy("one", key)
    assert item["ttl_turns"] == (2 if changed else 4)
